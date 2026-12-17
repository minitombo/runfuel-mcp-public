"""Authenticated Android endpoints for Garmin Connect account management."""
from __future__ import annotations

import logging

from starlette.requests import Request
from starlette.responses import JSONResponse

from api import garmin_connect_routes, integration_settings, oauth_auth, request_identity

logger = logging.getLogger(__name__)


def _response(payload: dict, status: int = 200) -> JSONResponse:
    return JSONResponse(payload, status_code=status, headers={
        "Cache-Control": "no-store", "Pragma": "no-cache",
    })


async def _principal(request: Request) -> str | None:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    try:
        return await oauth_auth.get_access_principal(token)
    except Exception:
        return None


async def status(request: Request):
    principal = await _principal(request)
    if not principal:
        return _response({"error": "Unauthorized"}, 401)
    try:
        from api.full_read_write import get_services
        _, garmin, _, _ = get_services()
        connection = await garmin.status(principal)
        settings = await integration_settings.get_settings(principal)
        return _response({
            **connection,
            "auth_mode": settings["garmin_auth_mode"],
            "provider_enabled": settings["providers"]["garmin"],
            "read_enabled": settings["permissions"]["garmin"]["read"],
        })
    except Exception as exc:
        logger.warning("Mobile Garmin status failed (type=%s)", type(exc).__name__)
        return _response({"error": "Garmin connection status is temporarily unavailable."}, 503)


async def connect_link(request: Request):
    principal = await _principal(request)
    if not principal:
        return _response({"error": "Unauthorized"}, 401)
    try:
        url = await garmin_connect_routes.create_connect_link(principal)
        return _response({
            "connect_url": url,
            "expires_in_seconds": garmin_connect_routes.LINK_TTL_SECONDS,
        })
    except Exception as exc:
        logger.warning("Mobile Garmin connect-link creation failed (type=%s)", type(exc).__name__)
        return _response({"error": "Could not start Garmin connection. Please try again."}, 503)


async def disconnect(request: Request):
    principal = await _principal(request)
    if not principal:
        return _response({"error": "Unauthorized"}, 401)
    identity = request_identity.set_principal(principal)
    try:
        from api.full_read_write import get_services
        _, garmin, _, _ = get_services()
        result = await garmin.disconnect(principal)
        await integration_settings.set_garmin_auth_mode("existing_api")
        return _response(result)
    except Exception as exc:
        logger.warning("Mobile Garmin disconnect failed (type=%s)", type(exc).__name__)
        return _response({"error": "Could not disconnect Garmin right now."}, 503)
    finally:
        request_identity.reset_principal(identity)
