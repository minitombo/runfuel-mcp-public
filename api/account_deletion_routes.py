"""Browser-only, re-authenticated account deletion confirmation flow.

This module is intentionally not mounted in the ASGI router until the final
security review and explicit release approval are complete.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from urllib.parse import parse_qs, urlsplit

from starlette.requests import Request
from starlette.responses import HTMLResponse

from api import account_deletion, oauth_auth

CHALLENGE_PREFIX = "rf:account-delete-challenge:v1:"
CHALLENGE_TTL_SECONDS = 600
CONFIRMATION_PHRASE = "DELETE MY RUNFUEL DATA"
MAX_FORM_BYTES = 4096


def _principal_from_request(request: Request) -> str | None:
    browser_id = request.cookies.get("rf_browser_id", "")
    if not isinstance(browser_id, str) or not 32 <= len(browser_id) <= 128:
        return None
    return "browser:" + hashlib.sha256(browser_id.encode("utf-8")).hexdigest()


def _response(body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(body, status_code=status, headers={
        "Cache-Control": "no-store",
        "Pragma": "no-cache",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
    })


def _origin_is_same_site(request: Request) -> bool:
    origin = request.headers.get("origin", "")
    expected = urlsplit(oauth_auth.BASE_URL)
    supplied = urlsplit(origin)
    return (
        supplied.scheme == "https"
        and supplied.netloc.lower() == expected.netloc.lower()
        and supplied.path in ("", "/")
        and not supplied.query
        and not supplied.fragment
    )


async def delete_page(request: Request) -> HTMLResponse:
    """Render a one-time deletion challenge only for the existing browser identity."""
    principal = _principal_from_request(request)
    if not principal:
        return _response(
            "<h1>RunFuel browser-identity data deletion</h1><p>Open this page in the same browser where you signed in to RunFuel. We cannot identify this browser identity without its saved cookie.</p>",
            401,
        )
    try:
        if not await oauth_auth._allow_login_attempt(request):
            return _response("<h1>Too many attempts</h1><p>Wait before requesting another deletion confirmation.</p>", 429)
        tombstone = await oauth_auth._redis(["GET", account_deletion.tombstone_key(principal)])
        if tombstone:
            state = json.loads(tombstone).get("state")
            if state == "deleted":
                response = _response("<h1>RunFuel data deletion complete</h1><p>Data for this RunFuel browser identity has been deleted. Garmin and MyFitnessPal data held by those services is not affected.</p>")
                response.delete_cookie("rf_browser_id", path="/", secure=True, httponly=True, samesite="lax")
                return response
            if state != "deleting":
                return _response("<h1>Deletion unavailable</h1><p>Account lifecycle state needs operator review. No further action was taken.</p>", 503)
        challenge = secrets.token_urlsafe(32)
        key = CHALLENGE_PREFIX + hashlib.sha256(challenge.encode("utf-8")).hexdigest()
        value = json.dumps({
            "principal_hash": account_deletion.principal_hash(principal),
            "created_at": int(time.time()),
        }, separators=(",", ":"), sort_keys=True)
        stored = await oauth_auth._redis(["SET", key, value, "NX", "EX", str(CHALLENGE_TTL_SECONDS)])
        if stored not in ("OK", True):
            raise RuntimeError("Could not create a deletion challenge.")
    except Exception:
        return _response("<h1>Deletion temporarily unavailable</h1><p>RunFuel could not securely prepare the confirmation. Please try again later.</p>", 503)

    body = f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Delete data for this RunFuel browser identity</title></head>
<body style="font:16px system-ui;max-width:520px;margin:40px auto;padding:0 18px">
<h1>Delete data for this RunFuel browser identity</h1>
<p><strong>This action is irreversible.</strong> It removes RunFuel-held records attached to this browser identity, including stored Garmin/MyFitnessPal connection credentials, settings, sync history, workout drafts, OAuth tokens and audit records.</p>
<p>If you signed in from another browser or device, that browser may have a separate RunFuel identity; its data is not included here. This does not delete data held by Garmin or MyFitnessPal, and it cannot erase deployment logs, backups or other operator-retained copies.</p>
<p>To continue, re-enter the RunFuel access password and type the exact confirmation phrase shown below. The confirmation is tied to this browser's existing RunFuel identity and expires in ten minutes.</p>
<form method="post" action="/account/delete">
<input type="hidden" name="challenge" value="{challenge}">
<label>RunFuel access password<br><input type="password" name="password" required autocomplete="current-password" maxlength="1024" style="box-sizing:border-box;width:100%;padding:12px;margin:8px 0 16px"></label>
<label>Type <code>{CONFIRMATION_PHRASE}</code><br><input name="confirmation" required autocomplete="off" maxlength="64" style="box-sizing:border-box;width:100%;padding:12px;margin:8px 0 18px"></label>
<button type="submit" style="padding:12px 18px">Permanently delete RunFuel data</button>
</form>
<p style="color:#666;font-size:13px">If you do not want to delete this browser identity's RunFuel data, close this page. Nothing is deleted by opening this page.</p>
</body></html>"""
    return _response(body)


async def delete_submit(request: Request) -> HTMLResponse:
    """Consume the browser challenge and perform only the confirmed RunFuel erasure."""
    if not _origin_is_same_site(request):
        return _response("<h1>Request rejected</h1><p>Restart deletion from the RunFuel account page.</p>", 403)
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/x-www-form-urlencoded":
        return _response("<h1>Invalid request</h1>", 415)
    try:
        declared = int(request.headers.get("content-length", "0") or "0")
    except ValueError:
        return _response("<h1>Invalid request</h1>", 400)
    if declared <= 0 or declared > MAX_FORM_BYTES:
        return _response("<h1>Invalid request</h1>", 413)
    raw = await request.body()
    if len(raw) > MAX_FORM_BYTES:
        return _response("<h1>Invalid request</h1>", 413)
    try:
        form = {key: values[0] for key, values in parse_qs(raw.decode("utf-8"), keep_blank_values=True).items()}
    except (UnicodeDecodeError, ValueError):
        return _response("<h1>Invalid request</h1>", 400)

    principal = _principal_from_request(request)
    challenge = form.get("challenge", "")
    if not principal or not isinstance(challenge, str) or not 32 <= len(challenge) <= 128:
        return _response("<h1>Confirmation expired</h1><p>Reload the account deletion page and try again.</p>", 400)

    if not await oauth_auth._allow_login_attempt(request):
        return _response("<h1>Too many attempts</h1><p>Wait before trying again.</p>", 429)

    challenge_key = CHALLENGE_PREFIX + hashlib.sha256(challenge.encode("utf-8")).hexdigest()
    try:
        saved = await oauth_auth._redis(["GETDEL", challenge_key])
        record = json.loads(saved) if saved else None
    except Exception:
        return _response("<h1>Deletion temporarily unavailable</h1><p>Reload the page to request a new confirmation.</p>", 503)
    expected_hash = account_deletion.principal_hash(principal)
    if (
        not isinstance(record, dict)
        or not hmac.compare_digest(str(record.get("principal_hash", "")), expected_hash)
        or not isinstance(record.get("created_at"), int)
        or int(time.time()) - record["created_at"] > CHALLENGE_TTL_SECONDS
    ):
        return _response("<h1>Confirmation expired</h1><p>Reload the account deletion page and try again.</p>", 400)

    configured = os.environ.get("RUNFUEL_OAUTH_PASSWORD", "")
    supplied = form.get("password", "")
    if not configured or not hmac.compare_digest(supplied, configured):
        return _response("<h1>Re-authentication failed</h1><p>The RunFuel access password was not accepted. Reload the page to request a new confirmation.</p>", 401)
    if not hmac.compare_digest(form.get("confirmation", ""), CONFIRMATION_PHRASE):
        return _response("<h1>Confirmation did not match</h1><p>No deletion was performed. Reload the page to try again.</p>", 400)

    try:
        await account_deletion.delete_registered_data(principal, confirmed=True)
    except Exception:
        # The coordinator leaves a persistent tombstone if deletion has started;
        # the same browser can reload and retry a resumable deletion.
        return _response("<h1>Deletion needs another attempt</h1><p>RunFuel has blocked further sign-in while it protects this account. Reload this page to resume deletion, or contact the RunFuel operator if the problem continues.</p>", 503)

    response = _response(
        "<h1>RunFuel data deletion complete</h1><p>Data held by RunFuel for this browser identity has been deleted. Garmin and MyFitnessPal data held by those services is not affected.</p>"
    )
    response.delete_cookie("rf_browser_id", path="/", secure=True, httponly=True, samesite="lax")
    return response
