"""One-time-link MyFitnessPal browser-cookie compatibility mode.

This is a read-only fallback. Native MFP sign-in remains the preferred method.
Cookies are encrypted per principal and never returned to MCP tool responses.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import secrets
from datetime import date
from urllib.parse import parse_qs

from starlette.requests import Request
from starlette.responses import HTMLResponse

from runfuel.auth import oauth
from runfuel.security.storage import ProviderVault


logger = logging.getLogger(__name__)
LINK_PREFIX = "ig:mfp-cookie:link:"
LINK_TTL_SECONDS = 600
SESSION_COOKIE = "__Secure-next-auth.session-token"


def _response(body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(body, status_code=status, headers={
        "Cache-Control": "no-store", "Pragma": "no-cache",
        "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
    })


async def create_connect_link(principal: str) -> str:
    ticket = secrets.token_urlsafe(32)
    key = LINK_PREFIX + hashlib.sha256(ticket.encode()).hexdigest()
    await oauth._redis(["SET", key, principal, "EX", str(LINK_TTL_SECONDS)])
    return f"{oauth.BASE_URL}/mfp/cookie/connect?ticket={ticket}"


async def connect_page(request: Request):
    ticket = request.query_params.get("ticket", "")
    if not isinstance(ticket, str) or not 32 <= len(ticket) <= 128:
        return _response("<h1>Invalid connection link</h1><p>Request a fresh link from your MCP client.</p>", 400)
    key = LINK_PREFIX + hashlib.sha256(ticket.encode()).hexdigest()
    try:
        principal = await oauth._redis(["GET", key])
    except Exception:
        return _response("<h1>Temporarily unavailable</h1><p>Try again shortly.</p>", 503)
    if not principal:
        return _response("<h1>Connection link expired</h1><p>Request a fresh link from your MCP client.</p>", 410)
    body = f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Connect MyFitnessPal</title></head>
<body style="font:16px system-ui;max-width:460px;margin:40px auto;padding:0 18px">
<h1>Connect MyFitnessPal</h1>
<p>This is the read-only compatibility sign-in. Native sign-in is preferred. Your cookie is encrypted for this RunFuel account only and is never returned to the AI client.</p>
<form method="post" action="/mfp/cookie/connect">
<input type="hidden" name="ticket" value="{html.escape(ticket, quote=True)}">
<label>Session cookie or full Cookie header<br><textarea name="cookie" required maxlength="12000" rows="5" autocomplete="off" autocapitalize="off" spellcheck="false" style="box-sizing:border-box;width:100%;padding:10px;margin:8px 0 16px"></textarea></label>
<label>MyFitnessPal username<br><input name="username" required maxlength="256" autocomplete="off" autocapitalize="off" style="box-sizing:border-box;width:100%;padding:10px;margin:8px 0 16px"></label>
<button style="padding:12px 18px">Connect MyFitnessPal</button>
</form><p style="color:#666;font-size:13px">Use only a cookie from your own account. The one-time link expires in 10 minutes.</p>
</body></html>"""
    return _response(body)


async def connect_submit(request: Request):
    try:
        if not await oauth._allow_login_attempt(request):
            return _response("<h1>Too many attempts</h1><p>Wait before requesting a fresh link.</p>", 429)
        if "application/x-www-form-urlencoded" not in request.headers.get("content-type", "").lower():
            return _response("<h1>Unsupported form submission</h1>", 415)
        body = await request.body()
        if len(body) > 16384:
            return _response("<h1>Form submission too large</h1>", 413)
        form = {k: v[0] for k, v in parse_qs(body.decode("utf-8"), keep_blank_values=True).items()}
        ticket, raw_cookie = form.get("ticket", ""), form.get("cookie", "").strip()
        username = form.get("username", "").strip()
        if not 32 <= len(ticket) <= 128 or not raw_cookie or len(raw_cookie) > 12000 or not username or len(username) > 256:
            return _response("<h1>Enter a valid session cookie and username</h1>", 400)
        from myfitnesspal_mcp import auth, mfp_client
        cookies = auth.parse_cookie_input(raw_cookie)
        if not cookies.get(SESSION_COOKIE):
            return _response("<h1>Session cookie not found</h1><p>Paste the __Secure-next-auth.session-token value or the full Cookie header.</p>", 400)
        key = LINK_PREFIX + hashlib.sha256(ticket.encode()).hexdigest()
        principal = await oauth._redis(["GETDEL", key])
        if not principal:
            return _response("<h1>Connection link expired or already used</h1><p>Request a fresh link.</p>", 410)
        client = await asyncio.to_thread(mfp_client.build_client, cookies, username=username)
        await asyncio.to_thread(client.get_date, date.today())
        await ProviderVault().save_cookie_session(str(principal), {"cookie": raw_cookie, "username": username})
        return _response("<h1>MyFitnessPal connected</h1><p>Your compatibility session is encrypted. Return to your MCP client and retry the diary read.</p>")
    except Exception as exc:
        logger.warning("MFP cookie compatibility connection failed (type=%s)", type(exc).__name__)
        return _response("<h1>Connection failed</h1><p>MyFitnessPal did not accept that session. No cookie was saved. Request a fresh link and try again.</p>", 401)


def _mapping(value):
    if isinstance(value, dict):
        return value
    if hasattr(value, "items"):
        try:
            return dict(value.items())
        except Exception:
            pass
    return {}


def _number(values, *keys):
    source = _mapping(values)
    for key in keys:
        value = source.get(key)
        if isinstance(value, dict):
            value = value.get("value")
        try:
            if value is not None:
                return float(value)
        except (TypeError, ValueError):
            continue
    return 0.0


def _entry_id_lookup(records):
    """Index raw diary-row IDs by normalized meal and exact visible entry name."""
    lookup = {}
    for item in records or ():
        if not isinstance(item, dict):
            continue
        meal = " ".join(str(item.get("meal") or "").casefold().split())
        name = " ".join(str(item.get("name") or "").casefold().split())
        entry_id = item.get("entry_id")
        if meal and name and entry_id is not None:
            lookup.setdefault((meal, name), []).append(str(entry_id))
    return lookup


def normalize_diary(day: str, record, diary_records=None) -> dict:
    fields = {
        "calories": ("calories", "energy"), "protein": ("protein",),
        "carbohydrates": ("carbohydrates", "carbs"), "fat": ("fat",),
        "fiber": ("fiber",), "sugar": ("sugar",),
    }
    totals = {name: _number(getattr(record, "totals", {}), *aliases) for name, aliases in fields.items()}
    goals_source = _mapping(getattr(record, "goals", {}))
    goals = {name: _number(goals_source, *aliases) for name, aliases in fields.items()
             if any(key in goals_source for key in aliases)}
    meals = []
    entry_ids = _entry_id_lookup(diary_records)
    for meal in getattr(record, "meals", ()) or ():
        entries = []
        meal_name = str(getattr(meal, "name", None) or "Other")
        meal_key = " ".join(meal_name.casefold().split())
        for entry in getattr(meal, "entries", ()) or ():
            entry_name = str(getattr(entry, "name", None) or "Food")
            entry_key = " ".join(entry_name.casefold().split())
            item = {
                "name": entry_name,
                "nutrients": {name: _number(getattr(entry, "totals", {}), *aliases)
                              for name, aliases in fields.items()},
            }
            ids = entry_ids.get((meal_key, entry_key), [])
            if ids:
                item["entry_id"] = ids.pop(0)
            entries.append(item)
        meals.append({"meal": meal_name, "entries": entries})
    return {"day": day, "totals": totals, "goals": goals, "meals": meals, "source": "cookie_compatibility"}


async def get_diary(vault: ProviderVault, principal: str, day: str) -> dict | None:
    record = await vault.get_cookie_session(principal)
    if record is None:
        return None
    from myfitnesspal_mcp import auth, mfp_client
    cookies = auth.parse_cookie_input(record["cookie"])
    client = await asyncio.to_thread(mfp_client.build_client, cookies, username=record.get("username"))
    diary_date = date.fromisoformat(day)
    diary_record = await asyncio.to_thread(client.get_date, diary_date)
    # python-myfitnesspal's Entry model discards the underlying diary row ID.
    # Read the same authenticated diary page through mfp-mcp's parser so we can
    # preserve the stable data-food-entry-id for matching historical entries.
    from myfitnesspal_mcp import diary as diary_page
    document, _csrf = await asyncio.to_thread(diary_page.diary_page, client, diary_date)
    raw_entries = diary_page.diary_entries(document)
    return normalize_diary(day, diary_record, raw_entries)
