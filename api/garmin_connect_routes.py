"""Short-lived, single-use browser flow for Garmin Connect credentials and MFA."""
from __future__ import annotations

import hashlib
import html
import logging
import os
import secrets
from urllib.parse import parse_qs

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse

from api import account_deletion, integration_settings, oauth_auth, request_identity

logger = logging.getLogger(__name__)
LINK_PREFIX = "rf:garmin-connect:v1:link:"
LINK_TTL_SECONDS = 600


def _no_store(body: str, status: int = 200, script_nonce: str | None = None) -> HTMLResponse:
    csp = "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    if script_nonce:
        csp += f"; script-src 'nonce-{script_nonce}'"
    return HTMLResponse(body, status_code=status, headers={
        "Cache-Control": "no-store", "Pragma": "no-cache",
        "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": csp,
    })


async def create_connect_link(principal: str) -> str:
    ticket = secrets.token_urlsafe(32)
    key = LINK_PREFIX + hashlib.sha256(ticket.encode("utf-8")).hexdigest()
    await account_deletion.store_principal_ticket(principal, key, LINK_TTL_SECONDS)
    # OAuth resource identity may intentionally be the production canonical
    # URL on a protected preview so the user's existing principal is reused.
    # The credential form itself must still open on the deployment running
    # this new route, not on production.
    deployment_host = os.environ.get("VERCEL_URL", "").strip()
    base_url = f"https://{deployment_host}" if deployment_host else oauth_auth.BASE_URL
    return f"{base_url}/garmin/connect?ticket={ticket}"


async def connect_page(request: Request):
    ticket = request.query_params.get("ticket", "")
    if not isinstance(ticket, str) or len(ticket) < 32 or len(ticket) > 128:
        return _no_store("<h1>Invalid connection link</h1><p>Return to RunFuel and request a new Garmin connection link.</p>", 400)
    key = LINK_PREFIX + hashlib.sha256(ticket.encode("utf-8")).hexdigest()
    try:
        principal = await oauth_auth._redis(["GET", key])
    except Exception:
        return _no_store("<h1>Temporarily unavailable</h1><p>Please request a new link shortly.</p>", 503)
    if not principal:
        return _no_store("<h1>Connection link expired</h1><p>Return to RunFuel and request a new Garmin connection link.</p>", 410)
    script_nonce = secrets.token_urlsafe(18)
    return _no_store(f"""<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"><title>Connect Garmin to RunFuel</title></head>
<body style="font:16px system-ui;max-width:420px;margin:48px auto;padding:0 18px">
<h1>Connect Garmin Connect</h1>
<p>Your Garmin credentials are used only for the sign-in exchange. They are not stored by RunFuel.</p>
<form method="post" action="/garmin/connect">
<input type="hidden" name="ticket" value="{html.escape(ticket, quote=True)}">
<label>Garmin email or username<br><input name="email" required maxlength="256" autocomplete="username" autocapitalize="off" style="box-sizing:border-box;width:100%;padding:12px;margin:8px 0 18px"></label>
<label>Garmin password<br><input type="password" name="password" required maxlength="1024" autocomplete="current-password" style="box-sizing:border-box;width:100%;padding:12px;margin:8px 0 18px"></label>
<button style="padding:12px 18px">Connect Garmin</button></form>
<script nonce="{script_nonce}">document.querySelectorAll('input[type="password"]').forEach(input=>{{const toggle=document.createElement("button");toggle.type="button";toggle.textContent="Show";toggle.setAttribute("aria-label","Show password");toggle.setAttribute("aria-pressed","false");toggle.style.cssText="margin:0 0 14px 8px;padding:8px 12px;border:1px solid #888;border-radius:8px;background:transparent;color:inherit;font:inherit";toggle.addEventListener("click",()=>{{const visible=input.type==="password";input.type=visible?"text":"password";toggle.textContent=visible?"Hide":"Show";toggle.setAttribute("aria-label",visible?"Hide password":"Show password");toggle.setAttribute("aria-pressed",visible?"true":"false");}});input.insertAdjacentElement("afterend",toggle);}});</script>
<p style="color:#666;font-size:13px">Your session is encrypted and stored against your RunFuel account. MFA may be requested in the next step.</p>
</body></html>""", script_nonce=script_nonce)


async def connect_submit(request: Request):
    try:
        if not await oauth_auth._allow_login_attempt(request):
            return _no_store("<h1>Too many attempts</h1><p>Wait a while and request a new link from RunFuel.</p>", 429)
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/x-www-form-urlencoded":
            return _no_store("<h1>Invalid request</h1><p>Use the connection form and try again.</p>", 415)
        length = int(request.headers.get("content-length", "0") or "0")
        if length <= 0 or length > 8192:
            return _no_store("<h1>Invalid request</h1><p>The submitted form is too large.</p>", 413)
        body = await request.body()
        # Do not rely solely on Content-Length: clients can under-report it.
        if len(body) > 8192:
            return _no_store("<h1>Invalid request</h1><p>The submitted form is too large.</p>", 413)
        form = parse_qs(body.decode("utf-8"), keep_blank_values=True)
        ticket = (form.get("ticket") or [""])[0]
        if not isinstance(ticket, str) or len(ticket) < 32 or len(ticket) > 128:
            return _no_store("<h1>Invalid connection link</h1><p>Request a new link from RunFuel.</p>", 400)
        key = LINK_PREFIX + hashlib.sha256(ticket.encode("utf-8")).hexdigest()
        principal = await oauth_auth._redis(["GETDEL", key])
        if principal:
            try:
                await account_deletion.unregister_principal_key(str(principal), key)
            except Exception:
                pass
        if not principal:
            return _no_store("<h1>Connection link expired</h1><p>Request a new link from RunFuel.</p>", 410)

        from api.full_read_write import get_services
        _, garmin, _, _ = get_services()
        email = (form.get("email") or [None])[0]
        password = (form.get("password") or [None])[0]
        mfa_code = (form.get("mfa_code") or [None])[0]
        result = await garmin.connect(principal, email=email, password=password, mfa_code=mfa_code)
        if result.get("mfa_required"):
            next_link = await create_connect_link(principal)
            next_ticket = next_link.split("ticket=", 1)[1]
            return _no_store(f"""<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"><title>Garmin MFA</title></head>
<body style="font:16px system-ui;max-width:420px;margin:48px auto;padding:0 18px">
<h1>Garmin verification required</h1><p>Enter the current MFA code from Garmin. This verification link expires in {LINK_TTL_SECONDS // 60} minutes.</p>
<form method="post" action="/garmin/connect"><input type="hidden" name="ticket" value="{html.escape(next_ticket, quote=True)}">
<label>Verification code<br><input name="mfa_code" required maxlength="12" inputmode="numeric" autocomplete="one-time-code" style="box-sizing:border-box;width:100%;padding:12px;margin:8px 0 18px"></label>
<button style="padding:12px 18px">Verify Garmin</button></form></body></html>""")
        identity = request_identity.set_principal(principal)
        try:
            await integration_settings.set_garmin_auth_mode("garmin_connect")
        finally:
            request_identity.reset_principal(identity)
        return _no_store("<h1>Garmin connected</h1><p>Your Garmin Connect session is saved securely. You can close this page and return to RunFuel.</p>")
    except Exception as exc:
        logger.warning("Garmin Connect browser sign-in failed (type=%s)", type(exc).__name__)
        return _no_store("<h1>Garmin sign-in failed</h1><p>No password was saved. Return to RunFuel and request a new connection link. If Garmin requested MFA, start the sign-in again.</p>", 401)
