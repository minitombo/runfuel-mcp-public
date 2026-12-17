"""Minimal OAuth 2.1 authorization service for RunFuel (Claude custom connector).

Uses Upstash Redis REST for cross-instance state. Public clients use PKCE S256;
OAuth access tokens are opaque and only accepted by this RunFuel resource server.
"""
from __future__ import annotations

import hashlib
import html as html_module
import hmac
import json
import logging
import os
import secrets
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse

logger = logging.getLogger(__name__)


def _resolve_base_url(environ: dict[str, str] | None = None) -> str:
    """Resolve the canonical OAuth issuer without letting Preview inherit Production.

    Vercel's branch URL is stable across deployments and matches the branch alias
    used by the MCP connector. Production continues to use RUNFUEL_BASE_URL.
    """
    env = os.environ if environ is None else environ
    if env.get("VERCEL_ENV", "").strip().lower() == "preview":
        branch_host = env.get("VERCEL_BRANCH_URL", "").strip().rstrip("/")
        if not branch_host:
            raise RuntimeError(
                "VERCEL_BRANCH_URL is required for Preview OAuth; refusing to use the Production issuer."
            )
        return branch_host if "://" in branch_host else f"https://{branch_host}"

    configured = env.get("RUNFUEL_BASE_URL", "").strip().rstrip("/")
    if configured:
        return configured

    vercel_host = env.get("VERCEL_URL", "").strip().rstrip("/")
    if vercel_host:
        return vercel_host if "://" in vercel_host else f"https://{vercel_host}"

    raise RuntimeError(
        "RUNFUEL_BASE_URL is required outside Vercel; configure your own canonical HTTPS URL."
    )


BASE_URL = _resolve_base_url()
CLAUDE_CALLBACKS = {"https://claude.ai/api/mcp/auth_callback"}
# Generated Android package ID: --org com.runfuel.app --project-name runfuel.
ANDROID_CALLBACK = "com.runfuel.app.runfuel://oauth2redirect"
ALLOWED_CALLBACKS = CLAUDE_CALLBACKS | {ANDROID_CALLBACK}
RESOURCE = f"{BASE_URL}/mcp"
ACCESS_TTL = 3600
REFRESH_TTL = 60 * 60 * 24 * 30
CODE_TTL = 300
AUTH_REQUEST_TTL = 900
LOGIN_RATE_WINDOW = 15 * 60
LOGIN_RATE_LIMIT = 10


class OAuthError(Exception):
    def __init__(self, error: str, status: int = 400, description: str = ""):
        super().__init__(description or error)
        self.error, self.status, self.description = error, status, description


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _redis_http_error_code(response: httpx.Response) -> str:
    """Return a safe, non-secret classification for an Upstash HTTP error."""
    try:
        payload = response.json()
        error = payload.get("error") if isinstance(payload, dict) else None
    except (ValueError, TypeError):
        error = None
    if not isinstance(error, str):
        return "UNPARSEABLE"
    normalized = error.upper()
    if "NOPERM" in normalized or "NOAUTH" in normalized or "WRONGPASS" in normalized:
        return "PERMISSION_DENIED"
    if "UNKNOWN COMMAND" in normalized or "UNSUPPORTED COMMAND" in normalized:
        return "UNSUPPORTED_COMMAND"
    if "WRONG NUMBER OF ARGUMENTS" in normalized:
        return "WRONG_NUMBER_OF_ARGUMENTS"
    if "COMPIL" in normalized and "SCRIPT" in normalized:
        return "SCRIPT_COMPILE_ERROR"
    if "SCRIPT" in normalized and ("ERROR" in normalized or "FAILED" in normalized):
        return "SCRIPT_EXECUTION_ERROR"
    if normalized.startswith("ERR"):
        return "REDIS_COMMAND_ERROR"
    return "UPSTASH_COMMAND_ERROR"


async def _redis(command: list[str]):
    url = os.environ.get("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
    token = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")
    operation = str(command[0]).upper() if command and isinstance(command[0], str) else "UNKNOWN"
    if not url or not token:
        logger.error(
            "RunFuel OAuth Redis is not configured (url_present=%s token_present=%s command=%s)",
            bool(url), bool(token), operation,
        )
        raise OAuthError("server_error", 503, "OAuth storage is not configured.")
    try:
        parsed_url = urlsplit(url)
        logger.info(
            "RunFuel Redis URL shape: https=%s host_present=%s whitespace=%s "
            "surrounding_quote=%s env_assignment_prefix=%s",
            parsed_url.scheme == "https", bool(parsed_url.netloc),
            any(char.isspace() for char in url),
            url.startswith(('"', "'")) or url.endswith(('"', "'")),
            url.startswith("UPSTASH_REDIS_REST_URL="),
        )
        async with httpx.AsyncClient(timeout=8.0) as client:
            response = await client.post(url, headers={"Authorization": f"Bearer {token}"}, json=command)
            response.raise_for_status()
            result = response.json()
    except httpx.HTTPStatusError as exc:
        # Upstash uses HTTP 400 for Redis command errors as well as malformed
        # requests. Extract only a bounded classification; never log its raw
        # response because provider errors can contain key names or values.
        error_code = _redis_http_error_code(exc.response)
        logger.error(
            "RunFuel OAuth Redis HTTP failure (command=%s status=%s error_code=%s)",
            operation, exc.response.status_code, error_code,
        )
        raise OAuthError("server_error", 503, "OAuth storage request failed.") from None
    except httpx.TimeoutException:
        logger.error("RunFuel OAuth Redis timeout (command=%s)", operation)
        raise OAuthError("server_error", 503, "OAuth storage request timed out.") from None
    except httpx.RequestError as exc:
        logger.error(
            "RunFuel OAuth Redis connection failure (command=%s type=%s)",
            operation, type(exc).__name__,
        )
        raise OAuthError("server_error", 503, "OAuth storage connection failed.") from None
    except ValueError:
        logger.error("RunFuel OAuth Redis invalid JSON (command=%s)", operation)
        raise OAuthError("server_error", 503, "OAuth storage returned an invalid response.") from None
    if not isinstance(result, dict):
        logger.error("RunFuel OAuth Redis unexpected response format (command=%s)", operation)
        raise OAuthError("server_error", 503, "OAuth storage returned an invalid response.")
    if result.get("error"):
        redis_error = result.get("error")
        if isinstance(redis_error, str):
            error_code = redis_error.split(None, 1)[0].split(":", 1)[0][:32]
        else:
            error_code = type(redis_error).__name__
        logger.error(
            "RunFuel OAuth Redis command rejected (command=%s error_code=%s)",
            operation, error_code,
        )
        raise OAuthError("server_error", 503, "OAuth storage request failed.")
    return result.get("result")


async def _get(key: str):
    value = await _redis(["GET", key])
    return json.loads(value) if value else None


async def _set(key: str, value, ttl: int, *, principal: str | None = None):
    serialized = json.dumps(value, separators=(",", ":"))
    if principal is not None:
        from api import account_deletion
        await account_deletion.store_principal_opaque_value(principal, key, serialized, ttl)
        return
    await _redis(["SET", key, serialized, "EX", str(ttl)])


async def _getdel(key: str):
    value = await _redis(["GETDEL", key])
    record = json.loads(value) if value else None
    if isinstance(record, dict) and isinstance(record.get("principal"), str):
        # GETDEL has already consumed the credential. Registry pruning is
        # best-effort: a stale member is harmless and deletion removes it.
        try:
            from api import account_deletion
            await account_deletion.unregister_principal_key(record["principal"], key)
        except Exception:
            pass
    return record


async def _allow_login_attempt(request: Request) -> bool:
    """Apply a Redis-backed fixed-window limit without requiring Redis Lua/EVAL."""
    headers = getattr(request, "headers", {})
    # Prefer the platform-provided single-IP header when available.
    client_ip = headers.get("x-real-ip", "").strip()
    if not client_ip:
        forwarded = headers.get("x-forwarded-for", "")
        client_ip = forwarded.split(",", 1)[0].strip()
    if not client_ip:
        client = getattr(request, "client", None)
        client_ip = getattr(client, "host", "") or "unknown"
    # Store only a hash of the IP, not the raw address.
    key = f"rf:login-rate:{_hash(client_ip)}"
    count = int(await _redis(["INCR", key]))
    # Upstash REST deployments can reject EVAL even while ordinary commands
    # work. INCR plus EXPIRE keeps the same fixed-window behavior without Lua.
    # Set expiry only on the first increment so later attempts do not extend
    # the window indefinitely.
    if count == 1:
        await _redis(["EXPIRE", key, str(LOGIN_RATE_WINDOW)])
    return count <= LOGIN_RATE_LIMIT


def _json_error(error: OAuthError) -> JSONResponse:
    return JSONResponse(
        {"error": error.error, **({"error_description": error.description} if error.description else {})},
        status_code=error.status,
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


async def metadata(_: Request):
    return JSONResponse({
        "issuer": BASE_URL, "authorization_endpoint": f"{BASE_URL}/authorize",
        "token_endpoint": f"{BASE_URL}/token", "registration_endpoint": f"{BASE_URL}/register",
        "response_types_supported": ["code"], "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"], "token_endpoint_auth_methods_supported": ["none"], "scopes_supported": ["runfuel:read", "runfuel:write"],
        "client_id_metadata_document_supported": False,
    }, headers={"Cache-Control": "public, max-age=300"})


async def protected_resource(_: Request):
    return JSONResponse({
        "resource": RESOURCE, "authorization_servers": [BASE_URL],
        "scopes_supported": ["runfuel:read", "runfuel:write"], "bearer_methods_supported": ["header"],
    }, headers={"Cache-Control": "public, max-age=300"})


async def register(request: Request):
    try:
        body = await request.json()
        redirects = body.get("redirect_uris")
        if not isinstance(redirects, list) or not redirects or any(u not in ALLOWED_CALLBACKS for u in redirects):
            raise OAuthError("invalid_client_metadata", 400, "Only the registered Claude or official RunFuel Android callback URI is allowed.")
        if body.get("token_endpoint_auth_method", "none") != "none":
            raise OAuthError("invalid_client_metadata", 400, "Only public PKCE clients are supported.")
        client_id = secrets.token_urlsafe(24)
        client = {
            "client_id": client_id, "client_name": str(body.get("client_name", "RunFuel client"))[:100],
            "redirect_uris": redirects, "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
        }
        await _set(f"rf:client:{client_id}", client, 60 * 60 * 24 * 365)
        return JSONResponse(client, status_code=201, headers={"Cache-Control": "no-store"})
    except OAuthError as e:
        return _json_error(e)
    except Exception:
        return _json_error(OAuthError("invalid_client_metadata", 400))


async def authorize(request: Request):
    try:
        q = request.query_params
        client_id, redirect_uri = q.get("client_id", ""), q.get("redirect_uri", "")
        client = await _get(f"rf:client:{client_id}")
        if not client or redirect_uri not in client["redirect_uris"]:
            raise OAuthError("invalid_request", 400, "Unknown client or redirect URI.")
        if q.get("response_type") != "code":
            raise OAuthError("unsupported_response_type", 400)
        resource = q.get("resource", "").strip()
        if resource != RESOURCE:
            raise OAuthError("invalid_target", 400, "The resource parameter must identify this RunFuel MCP server.")
        requested_scopes = q.get("scope", "runfuel:read").split()
        if not requested_scopes or "runfuel:read" not in requested_scopes or any(
            item not in {"runfuel:read", "runfuel:write"} for item in requested_scopes
        ):
            raise OAuthError("invalid_scope", 400, "RunFuel requires runfuel:read and optionally runfuel:write.")
        scope = " ".join(item for item in ("runfuel:read", "runfuel:write") if item in requested_scopes)
        challenge, method = q.get("code_challenge", ""), q.get("code_challenge_method", "")
        if not challenge or method != "S256":
            raise OAuthError("invalid_request", 400, "PKCE S256 is required.")
        nonce = secrets.token_urlsafe(24)
        # Keep a stable, unguessable browser identity across OAuth re-authorizations.
        # Never derive a data-owner identity from the public OAuth client_id: that
        # value can be shared by multiple people using the same client application.
        browser_id = getattr(request, "cookies", {}).get("rf_browser_id", "")
        if not isinstance(browser_id, str) or not (32 <= len(browser_id) <= 128):
            browser_id = secrets.token_urlsafe(32)
        principal = "browser:" + _hash(browser_id)
        if await _redis(["EXISTS", f"rf:principal-deleted:v1:{_hash(principal)}"]):
            raise OAuthError("access_denied", 403, "This RunFuel account has been deleted. Clear the saved RunFuel browser identity to start a new account.")
        auth_request = {
            "client_id": client_id, "client_name": client.get("client_name", "RunFuel client"),
            "redirect_uri": redirect_uri, "state": q.get("state", ""),
            "code_challenge": challenge, "resource": resource,
            "scope": scope, "created": int(time.time()),
            "principal": principal,
        }
        await _set(f"rf:authreq:{nonce}", auth_request, AUTH_REQUEST_TTL, principal=principal)
        scope_description = "read your Garmin and MyFitnessPal data"
        script_nonce = secrets.token_urlsafe(18)
        write_consent = ""
        if "runfuel:write" in requested_scopes:
            scope_description += " and make approved changes to your Garmin and MyFitnessPal data"
            write_consent = '<label style="display:block;margin:16px 0"><input type="checkbox" name="allow_write" value="1"> I explicitly allow this connected client to make changes when I enable write permissions in RunFuel.</label>'
        html = f"""<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"><title>RunFuel sign in</title></head>
<body style="font:16px system-ui;max-width:420px;margin:48px auto;padding:0 18px">
<h1>Sign in to RunFuel</h1><p>Approve {html_module.escape(auth_request["client_name"])} to {scope_description}.</p>
<form method="post" action="/login">
{write_consent}
<input type="hidden" name="nonce" value="{nonce}">
<label>RunFuel access password<br><input type="password" name="password" required autocomplete="current-password" style="box-sizing:border-box;width:100%;padding:12px;margin:8px 0 18px"></label>
<hr style="border:0;border-top:1px solid #ddd;margin:18px 0">
<h2 style="font-size:18px">Connect Garmin Connect</h2>
<p style="color:#555">Optional: connect Garmin here as part of the main setup. Your Garmin password is used only to sign in; RunFuel stores the encrypted session tokens, not your password. If Garmin asks for MFA, you can enter the code on the next screen.</p>
<label>Garmin email or username<br><input name="garmin_email" maxlength="256" autocomplete="username" autocapitalize="off" style="box-sizing:border-box;width:100%;padding:12px;margin:8px 0 14px"></label>
<label>Garmin password<br><input type="password" name="garmin_password" maxlength="1024" autocomplete="current-password" style="box-sizing:border-box;width:100%;padding:12px;margin:8px 0 18px"></label>
<hr style="border:0;border-top:1px solid #ddd;margin:18px 0">
<h2 style="font-size:18px">Connect MyFitnessPal</h2>
<p style="color:#555">Optional: enter your MyFitnessPal sign-in here too. Leave both fields blank to connect later.</p>
<label>MyFitnessPal email or username<br><input name="mfp_username" maxlength="256" autocomplete="username" autocapitalize="off" style="box-sizing:border-box;width:100%;padding:12px;margin:8px 0 14px"></label>
<label>MyFitnessPal password<br><input type="password" name="mfp_password" maxlength="1024" autocomplete="current-password" style="box-sizing:border-box;width:100%;padding:12px;margin:8px 0 18px"></label>
<button type="submit" style="padding:12px 18px">Authorize RunFuel</button></form>
<p id="submit-status" role="status" aria-live="polite" style="color:#555"></p>
<script nonce="{script_nonce}">document.querySelectorAll("input[type=password]").forEach((input,index)=>{{const toggle=document.createElement("button");toggle.type="button";toggle.textContent="Show";toggle.setAttribute("aria-label","Show password");toggle.setAttribute("aria-pressed","false");toggle.style.cssText="margin:0 0 14px 8px;padding:8px 12px;border:1px solid #888;border-radius:8px;background:transparent;color:inherit;font:inherit";toggle.addEventListener("click",()=>{{const visible=input.type==="password";input.type=visible?"text":"password";toggle.textContent=visible?"Hide":"Show";toggle.setAttribute("aria-label",visible?"Hide password":"Show password");toggle.setAttribute("aria-pressed",visible?"true":"false");}});input.insertAdjacentElement("afterend",toggle);}});document.querySelectorAll("form").forEach(form=>form.addEventListener("submit",()=>{{const button=form.querySelector("button[type=submit]");if(button){{button.disabled=true;button.textContent="Signing in…";}}const status=document.getElementById("submit-status");if(status)status.textContent="Signing in securely. Keep this page open while RunFuel connects your accounts…";}}));</script>
<p style="color:#666;font-size:13px">Passwords are used only for sign-in and are not stored or shared with Claude. Garmin MFA stays in this browser setup flow. If Garmin setup fails, you can use the separate Garmin connection action in RunFuel chat as a fallback.</p></body></html>"""
        response = HTMLResponse(html, headers={"Cache-Control": "no-store", "Pragma": "no-cache", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff", "Content-Security-Policy": f"default-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-{script_nonce}'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"})
        response.set_cookie(
            "rf_browser_id", browser_id, max_age=60 * 60 * 24 * 365,
            secure=True, httponly=True, samesite="lax", path="/",
        )
        return response
    except OAuthError as e:
        return _json_error(e)
    except Exception as exc:
        logger.error("RunFuel OAuth authorize failed (type=%s)", type(exc).__name__)
        return _json_error(OAuthError("server_error", 503))


async def _oauth_login_form(nonce: str, *, mfa: bool = False, allow_write: bool = False, message: str = "") -> HTMLResponse:
    """Render the browser-only setup/MFA continuation without exposing credentials to MCP."""
    safe_message = f"<p>{html_module.escape(message)}</p>" if message else ""
    script_nonce = secrets.token_urlsafe(18)
    write_consent = '<input type="hidden" name="allow_write" value="1">' if allow_write else ""
    if mfa:
        fields = """
<h2 style="font-size:18px">Garmin verification</h2>
<p>Enter the current code from Garmin. This step stays in the setup browser; you do not need to send the code in chat.</p>
<label>Garmin MFA code<br><input name="garmin_mfa_code" required maxlength="12" inputmode="numeric" autocomplete="one-time-code" style="box-sizing:border-box;width:100%;padding:12px;margin:8px 0 18px"></label>
<hr style="border:0;border-top:1px solid #ddd;margin:18px 0">
<h2 style="font-size:18px">MyFitnessPal (optional)</h2>
<label>MyFitnessPal email or username<br><input name="mfp_username" maxlength="256" autocomplete="username" autocapitalize="off" style="box-sizing:border-box;width:100%;padding:12px;margin:8px 0 14px"></label>
<label>MyFitnessPal password<br><input type="password" name="mfp_password" maxlength="1024" autocomplete="current-password" style="box-sizing:border-box;width:100%;padding:12px;margin:8px 0 18px"></label>
"""
    else:
        fields = """
<h2 style="font-size:18px">Connect Garmin Connect</h2>
<label>Garmin email or username<br><input name="garmin_email" maxlength="256" autocomplete="username" autocapitalize="off" style="box-sizing:border-box;width:100%;padding:12px;margin:8px 0 14px"></label>
<label>Garmin password<br><input type="password" name="garmin_password" maxlength="1024" autocomplete="current-password" style="box-sizing:border-box;width:100%;padding:12px;margin:8px 0 18px"></label>
<h2 style="font-size:18px">MyFitnessPal (optional)</h2>
<label>MyFitnessPal email or username<br><input name="mfp_username" maxlength="256" autocomplete="username" autocapitalize="off" style="box-sizing:border-box;width:100%;padding:12px;margin:8px 0 14px"></label>
<label>MyFitnessPal password<br><input type="password" name="mfp_password" maxlength="1024" autocomplete="current-password" style="box-sizing:border-box;width:100%;padding:12px;margin:8px 0 18px"></label>
"""
    body = f"""<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"><title>RunFuel setup</title></head>
<body style="font:16px system-ui;max-width:420px;margin:48px auto;padding:0 18px">
<h1>Complete RunFuel setup</h1>{safe_message}
<form method="post" action="/login">
<input type="hidden" name="nonce" value="{html_module.escape(nonce, quote=True)}">
{write_consent}
<label>RunFuel access password<br><input type="password" name="password" required autocomplete="current-password" style="box-sizing:border-box;width:100%;padding:12px;margin:8px 0 18px"></label>
{fields}
<button type="submit" style="padding:12px 18px">Continue</button></form>
<p id="submit-status" role="status" aria-live="polite" style="color:#555"></p>
<script nonce="{script_nonce}">document.querySelectorAll("form").forEach(form=>form.addEventListener("submit",()=>{{const button=form.querySelector("button[type=submit]");if(button){{button.disabled=true;button.textContent="Signing in…";}}const status=document.getElementById("submit-status");if(status)status.textContent="Signing in securely. Keep this page open while RunFuel connects your accounts…";}}));</script>
<p style="color:#666;font-size:13px">Your provider passwords are exchanged only for sign-in and are not saved. Your Garmin session is stored encrypted against your RunFuel account. If Garmin setup fails, use the Garmin connection action in RunFuel chat as a fallback.</p></body></html>"""
    return HTMLResponse(body, headers={"Cache-Control": "no-store", "Pragma": "no-cache", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff", "Content-Security-Policy": f"default-src 'none'; style-src 'unsafe-inline'; script-src 'nonce-{script_nonce}'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"})


async def login(request: Request):
    try:
        if not await _allow_login_attempt(request):
            return HTMLResponse(
                "<h1>Too many sign-in attempts</h1><p>Please wait 15 minutes before trying again.</p>",
                status_code=429, headers={"Retry-After": str(LOGIN_RATE_WINDOW), "Cache-Control": "no-store"},
            )
        body = await request.body()
        if len(body) > 8192:
            return HTMLResponse("<h1>Invalid request</h1><p>The submitted form is too large.</p>", status_code=413, headers={"Cache-Control": "no-store"})
        raw = body.decode("utf-8")
        form = {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items()}
        configured = os.environ.get("RUNFUEL_OAUTH_PASSWORD", "")
        if not configured or not hmac.compare_digest(form.get("password", ""), configured):
            return HTMLResponse(
                "<h1>Sign-in failed</h1><p>Check the RunFuel access password and try again.</p>",
                status_code=401, headers={"Cache-Control": "no-store"},
            )
        nonce = form.get("nonce", "")
        auth_request = await _get(f"rf:authreq:{nonce}")
        if not auth_request:
            raise OAuthError("invalid_request", 400, "Sign-in request expired. Return to the app or connected client and start again.")
        stored_auth_request = auth_request
        principal_hash = auth_request.get("principal")
        if not isinstance(principal_hash, str) or not principal_hash:
            raise OAuthError("invalid_request", 400, "The sign-in request has no valid account identity.")
        if await _redis(["EXISTS", f"rf:principal-deleted:v1:{_hash(principal_hash)}"]):
            raise OAuthError("access_denied", 403, "This RunFuel account has been deleted. Clear the saved RunFuel browser identity to start a new account.")
        requested_scopes = set(str(auth_request.get("scope", "runfuel:read")).split())
        if "runfuel:write" in requested_scopes and form.get("allow_write") != "1":
            auth_request = dict(auth_request)
            auth_request["scope"] = "runfuel:read"

        # Garmin is connected here in the same first-party setup page as MFP.
        # Credentials are used only for the login exchange; MFA continues in this
        # browser flow and is never requested through chat.
        garmin_email = form.get("garmin_email", "").strip()
        garmin_password = form.get("garmin_password", "")
        garmin_mfa_code = form.get("garmin_mfa_code", "").strip()
        if bool(garmin_email) != bool(garmin_password):
            return await _oauth_login_form(nonce, allow_write=(form.get("allow_write") == "1"), message="Enter both Garmin fields or leave both blank.")
        if garmin_mfa_code or (garmin_email and garmin_password):
            try:
                from api.full_read_write import get_services
                from api import integration_settings, request_identity
                _, garmin, _, _ = get_services()
                if garmin_mfa_code:
                    garmin_result = await garmin.connect(
                        auth_request["principal"], mfa_code=garmin_mfa_code,
                    )
                else:
                    garmin_result = await garmin.connect(
                        auth_request["principal"], email=garmin_email,
                        password=garmin_password,
                    )
                if garmin_result.get("mfa_required"):
                    return await _oauth_login_form(nonce, mfa=True, allow_write=(form.get("allow_write") == "1"))
                if garmin_result.get("connected"):
                    identity = request_identity.set_principal(auth_request["principal"])
                    try:
                        await integration_settings.set_garmin_auth_mode("garmin_connect")
                    finally:
                        request_identity.reset_principal(identity)
                else:
                    return await _oauth_login_form(nonce, allow_write=(form.get("allow_write") == "1"), message="Garmin did not confirm a completed connection. Try again or use the Garmin connection fallback in chat.")
            except Exception as exc:
                logger.warning("Garmin sign-in during OAuth setup failed (type=%s)", type(exc).__name__)
                return await _oauth_login_form(nonce, allow_write=(form.get("allow_write") == "1"), message="Garmin sign-in failed. Check your credentials and try again, or use the Garmin connection fallback in chat.")

        # Optional native MFP sign-in is also part of this setup flow.
        mfp_username = form.get("mfp_username", "").strip()
        mfp_password = form.get("mfp_password", "")
        if bool(mfp_username) != bool(mfp_password):
            return await _oauth_login_form(nonce, allow_write=(form.get("allow_write") == "1"), message="Enter both MyFitnessPal fields or leave both blank.")
        if mfp_username and mfp_password:
            if os.environ.get("MFP_AUTH_MODE", "native").strip().lower() != "native":
                return await _oauth_login_form(nonce, allow_write=(form.get("allow_write") == "1"), message="This setup screen supports native MyFitnessPal sign-in. Leave both fields blank and connect MFP later.")
            try:
                from api import mfp_native_auth, mfp_native_vault
                mfp_record = await mfp_native_auth.login(mfp_username, mfp_password)
                await mfp_native_vault.save_token_record(auth_request["principal"], mfp_record)
            except mfp_native_auth.NativeMFPAuthError as exc:
                safe_message = html_module.escape(str(exc))
                return await _oauth_login_form(nonce, allow_write=(form.get("allow_write") == "1"), message=f"MyFitnessPal sign-in failed: {safe_message}")
            except Exception as exc:
                logger.warning("MFP sign-in during OAuth failed (type=%s)", type(exc).__name__)
                return await _oauth_login_form(nonce, allow_write=(form.get("allow_write") == "1"), message="MyFitnessPal sign-in unavailable. Leave it blank to connect later.")

        consumed = await _getdel(f"rf:authreq:{nonce}")
        if not consumed or consumed != stored_auth_request:
            raise OAuthError("invalid_request", 400, "This sign-in request was already used. Start again from your connected client.")
        code = secrets.token_urlsafe(32)
        await _set(f"rf:code:{_hash(code)}", auth_request, CODE_TTL, principal=auth_request["principal"])
        params = {"code": code}
        if auth_request.get("state"):
            params["state"] = auth_request["state"]
        logger.info("RunFuel OAuth login completed; rendering registered client handoff")
        callback_url = auth_request["redirect_uri"] + "?" + urlencode(params)
        callback_json = json.dumps(callback_url).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
        callback_html = html_module.escape(callback_url, quote=True)
        handoff_nonce = secrets.token_urlsafe(18)
        handoff_html = f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="refresh" content="0;url={callback_html}"><title>Return to Claude</title></head>
<body style="font:16px system-ui;max-width:420px;margin:48px auto;padding:0 18px">
<h1>RunFuel connected</h1><p>Your sign-in is complete. Continue back to Claude to finish connecting RunFuel.</p>
<p><a href="{callback_html}" rel="noreferrer">Continue to Claude</a></p>
<script nonce="{handoff_nonce}">window.location.replace({callback_json});</script>
</body></html>"""
        return HTMLResponse(
            handoff_html,
            headers={
                "Cache-Control": "no-store", "Pragma": "no-cache",
                "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": f"default-src 'none'; script-src 'nonce-{handoff_nonce}'; base-uri 'none'; frame-ancestors 'none'",
            },
        )
    except OAuthError as e:
        return _json_error(e)
    except Exception:
        return _json_error(OAuthError("server_error", 503))


async def token(request: Request):
    try:
        raw = (await request.body()).decode("utf-8")
        form = {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items()}
        grant, client_id = form.get("grant_type", ""), form.get("client_id", "")
        resource = form.get("resource", "").strip()
        if resource != RESOURCE:
            raise OAuthError("invalid_target", 400, "The resource parameter must identify this RunFuel MCP server.")
        client = await _get(f"rf:client:{client_id}")
        if not client:
            raise OAuthError("invalid_client", 401)
        if grant == "authorization_code":
            code = form.get("code", "")
            key = f"rf:code:{_hash(code)}"
            saved = await _get(key)
            if (not saved or saved["client_id"] != client_id
                    or saved["redirect_uri"] != form.get("redirect_uri")
                    or saved.get("resource") != resource):
                raise OAuthError("invalid_grant", 400)
            verifier = form.get("code_verifier", "")
            expected = __import__("base64").urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            if not verifier or not hmac.compare_digest(expected, saved["code_challenge"]):
                raise OAuthError("invalid_grant", 400, "PKCE verification failed.")
            consumed = await _getdel(key)
            if not consumed or consumed != saved:
                raise OAuthError("invalid_grant", 400)
            principal = saved.get("principal") or secrets.token_urlsafe(24)
        elif grant == "refresh_token":
            refresh = form.get("refresh_token", "")
            saved = await _getdel(f"rf:refresh:{_hash(refresh)}")
            if (not saved or saved["client_id"] != client_id
                    or saved.get("resource") != resource):
                raise OAuthError("invalid_grant", 400)
            principal = saved["principal"]
        else:
            raise OAuthError("unsupported_grant_type", 400)
        if await _redis(["EXISTS", f"rf:principal-deleted:v1:{_hash(principal)}"]):
            raise OAuthError("invalid_grant", 400, "This RunFuel account has been deleted.")
        scope = saved.get("scope", "runfuel:read")
        if not isinstance(scope, str) or "runfuel:read" not in scope.split():
            raise OAuthError("invalid_grant", 400, "The saved RunFuel authorization scope is invalid.")
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(40)
        token_record = {"principal": principal, "client_id": client_id, "resource": resource, "scope": scope}
        await _set(f"rf:access:{_hash(access)}", token_record, ACCESS_TTL, principal=principal)
        await _set(f"rf:refresh:{_hash(refresh)}", token_record, REFRESH_TTL, principal=principal)
        return JSONResponse({
            "access_token": access, "token_type": "Bearer", "expires_in": ACCESS_TTL,
            "refresh_token": refresh, "scope": scope,
        }, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})
    except OAuthError as e:
        return _json_error(e)
    except Exception:
        return _json_error(OAuthError("server_error", 503))


async def get_access_context(token: str) -> dict | None:
    """Resolve a bearer token to its isolated principal and granted OAuth scopes."""
    if not token:
        return None
    saved = await _get(f"rf:access:{_hash(token)}")
    if not isinstance(saved, dict) or saved.get("resource") != RESOURCE:
        return None
    principal = saved.get("principal")
    if not isinstance(principal, str) or not principal:
        return None
    if await _redis(["EXISTS", f"rf:principal-deleted:v1:{_hash(principal)}"]):
        return None
    raw_scope = saved.get("scope", "runfuel:read")
    scopes = raw_scope.split() if isinstance(raw_scope, str) else ["runfuel:read"]
    if "runfuel:read" not in scopes or any(
        item not in {"runfuel:read", "runfuel:write"} for item in scopes
    ):
        return None
    return {"principal": principal, "scopes": scopes}


async def get_access_principal(token: str) -> str | None:
    """Resolve a bearer token to its isolated RunFuel data principal."""
    context = await get_access_context(token)
    return context["principal"] if context else None


async def validate_access_token(token: str) -> bool:
    return bool(await get_access_principal(token))