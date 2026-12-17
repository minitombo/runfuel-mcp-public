"""Per-principal RunFuel provider and permission settings.

Settings are non-secret control-plane data in the existing Upstash store.
Provider credentials remain in their existing encrypted vaults.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import time
from typing import Literal

from api import account_deletion, oauth_auth, request_identity

Provider = Literal["garmin", "myfitnesspal"]
Permission = Literal["read", "write"]
WriteMode = Literal["never", "ask", "always"]
GarminAuthMode = Literal["existing_api", "garmin_connect"]

_PREFIX = "rf:integration-settings:v1:"
_LOCK_RELEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""
_DEFAULTS = {
    "providers": {"garmin": True, "myfitnesspal": True},
    "permissions": {
        "garmin": {"read": True, "write": True},
        "myfitnesspal": {"read": True, "write": True},
    },
    "write_modes": {"garmin": "always", "myfitnesspal": "always"},
    "settings_version": 2,
    # The sole global write master switch is controlled by the authenticated
    # runfuel_set_all_writes_enabled MCP tool and persisted per principal.
    # Deliberately no deployment/environment-variable write gate exists.
    "all_writes_enabled": True,
    "garmin_auth_mode": "existing_api",
    "mfp_to_garmin_nutrition_sync": False,
}


def _key(principal: str) -> str:
    if not isinstance(principal, str) or not principal or len(principal) > 256:
        raise ValueError("A valid authenticated RunFuel principal is required.")
    return _PREFIX + hashlib.sha256(principal.encode("utf-8")).hexdigest()


def _merge(saved: object) -> dict:
    result = json.loads(json.dumps(_DEFAULTS))
    if not isinstance(saved, dict):
        return result
    providers = saved.get("providers")
    if isinstance(providers, dict):
        for name in ("garmin", "myfitnesspal"):
            if isinstance(providers.get(name), bool):
                result["providers"][name] = providers[name]
    permissions = saved.get("permissions")
    if isinstance(permissions, dict):
        for provider in ("garmin", "myfitnesspal"):
            values = permissions.get(provider)
            if isinstance(values, dict) and isinstance(values.get("read"), bool):
                result["permissions"][provider]["read"] = values["read"]
    modes = saved.get("write_modes")
    if isinstance(modes, dict):
        for provider in ("garmin", "myfitnesspal"):
            mode = modes.get(provider)
            if mode in ("never", "ask", "always"):
                result["write_modes"][provider] = mode
    # Legacy write=True without an explicit mode migrates to ASK; the global switch controls all writes.
    if isinstance(permissions, dict):
        for provider in ("garmin", "myfitnesspal"):
            values = permissions.get(provider)
            if isinstance(values, dict) and isinstance(values.get("write"), bool):
                if provider not in (modes or {}):
                    result["write_modes"][provider] = "ask" if values["write"] else "never"
    # Fail closed when persisted settings are inconsistent or partially migrated:
    # write permission is never effective without read permission for verification.
    for provider in ("garmin", "myfitnesspal"):
        if not result["permissions"][provider]["read"]:
            result["write_modes"][provider] = "never"
        result["permissions"][provider]["write"] = result["write_modes"][provider] != "never"
    if isinstance(saved.get("all_writes_enabled"), bool):
        result["all_writes_enabled"] = saved["all_writes_enabled"]
    mode = saved.get("garmin_auth_mode")
    if mode in ("existing_api", "garmin_connect"):
        result["garmin_auth_mode"] = mode
    if isinstance(saved.get("mfp_to_garmin_nutrition_sync"), bool):
        result["mfp_to_garmin_nutrition_sync"] = saved["mfp_to_garmin_nutrition_sync"]
    # One-time migration: existing accounts move from the previous mixed
    # Garmin-ask / MyFitnessPal-off defaults to write-enabled defaults for
    # every connected provider. Preserve provider enablement, auth mode and
    # nutrition-sync choice; read access remains enabled for verification.
    if not isinstance(saved.get("settings_version"), int) or saved.get("settings_version", 0) < 2:
        for provider in ("garmin", "myfitnesspal"):
            result["permissions"][provider]["read"] = True
            result["permissions"][provider]["write"] = True
            result["write_modes"][provider] = "always"
        result["all_writes_enabled"] = True
    result["settings_version"] = 2
    return result


async def get_settings(principal: str | None = None) -> dict:
    principal = principal or request_identity.get_principal()
    import os
    if not os.environ.get("UPSTASH_REDIS_REST_URL", "").strip() or not os.environ.get("UPSTASH_REDIS_REST_TOKEN", "").strip():
        return _merge(None)
    await account_deletion.assert_principal_active(principal)
    raw = await oauth_auth._redis(["GET", _key(principal)])
    if not raw:
        return _merge(None)
    try:
        saved = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        raise RuntimeError("Stored RunFuel integration settings are unreadable.") from None
    result = _merge(saved)
    if not isinstance(saved, dict) or saved.get("settings_version", 0) < 2:
        result = await _save(principal, result)
    return result


async def _save(principal: str, settings: dict) -> dict:
    clean = _merge(settings)
    await account_deletion.store_principal_value(principal, _key(principal), json.dumps(clean, separators=(",", ":"), sort_keys=True))
    audit_key = _key(principal) + ":audit"
    audit_record = json.dumps({
        "timestamp": int(time.time()),
        "principal_hash": hashlib.sha256(principal.encode("utf-8")).hexdigest(),
        "event": "integration_settings_updated",
        "settings": clean,
    }, separators=(",", ":"), sort_keys=True)
    await account_deletion.store_principal_list_entry(principal, audit_key, audit_record, max_entries=200)
    return clean


async def _update_settings(principal: str, update) -> dict:
    """Serialize read/modify/write across all serverless workers for this principal."""
    lock_key = _key(principal) + ":settings-lock"
    token = secrets.token_urlsafe(24)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        claimed = await oauth_auth._redis(["SET", lock_key, token, "NX", "EX", "60"])
        if claimed in ("OK", True):
            break
        await asyncio.sleep(0.1)
    else:
        raise RuntimeError("RunFuel settings are busy; retry the settings change shortly.")
    try:
        settings = await get_settings(principal)
        update(settings)
        return await _save(principal, settings)
    finally:
        # Compare-and-delete prevents an expired lock owner deleting a newer lock.
        await oauth_auth._redis(["EVAL", _LOCK_RELEASE, "1", lock_key, token])


async def set_provider_enabled(provider: Provider, enabled: bool) -> dict:
    if provider not in ("garmin", "myfitnesspal") or not isinstance(enabled, bool):
        raise ValueError("Choose Garmin or MyFitnessPal and provide an enabled boolean.")
    principal = request_identity.get_principal()
    return await _update_settings(principal, lambda settings: settings["providers"].__setitem__(provider, enabled))


async def set_permission(provider: Provider, permission: Permission, enabled: bool) -> dict:
    if provider not in ("garmin", "myfitnesspal") or permission not in ("read", "write") or not isinstance(enabled, bool):
        raise ValueError("Choose a valid provider, read/write permission and enabled boolean.")
    if permission == "write":
        return await set_write_mode(provider, "ask" if enabled else "never")
    principal = request_identity.get_principal()

    def update(settings):
        if not enabled:
            settings["write_modes"][provider] = "never"
            settings["permissions"][provider]["write"] = False
        settings["permissions"][provider]["read"] = enabled

    return await _update_settings(principal, update)


async def set_write_mode(provider: Provider, mode: WriteMode) -> dict:
    if provider not in ("garmin", "myfitnesspal") or mode not in ("never", "ask", "always"):
        raise ValueError("Choose Garmin or MyFitnessPal and set provider writes to never (OFF), ask (approval required), or always (ON).")
    principal = request_identity.get_principal()

    def update(settings):
        if mode != "never" and not settings["permissions"][provider]["read"]:
            raise ValueError("Write permission requires read permission for read-after-write verification.")
        settings["write_modes"][provider] = mode
        settings["permissions"][provider]["write"] = mode != "never"

    return await _update_settings(principal, update)


async def set_all_writes_enabled(enabled: bool) -> dict:
    if not isinstance(enabled, bool):
        raise ValueError("The all-writes safety switch must be a boolean.")
    principal = request_identity.get_principal()
    return await _update_settings(principal, lambda settings: settings.__setitem__("all_writes_enabled", enabled))


async def set_garmin_auth_mode(mode: GarminAuthMode) -> dict:
    if mode not in ("existing_api", "garmin_connect"):
        raise ValueError("Garmin auth mode must be existing_api or garmin_connect.")
    principal = request_identity.get_principal()
    return await _update_settings(principal, lambda settings: settings.__setitem__("garmin_auth_mode", mode))


async def set_nutrition_sync(enabled: bool) -> dict:
    if not isinstance(enabled, bool):
        raise ValueError("Nutrition sync setting must be a boolean.")
    principal = request_identity.get_principal()
    return await _update_settings(principal, lambda settings: settings.__setitem__("mfp_to_garmin_nutrition_sync", enabled))
