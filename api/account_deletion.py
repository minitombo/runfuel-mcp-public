"""Principal lifecycle fencing and account-owned Redis key registry.

This module is intentionally not exposed as an HTTP/MCP deletion endpoint yet.
Persistent account-owned writes must use one of the atomic registry helpers. The tombstone is persistent and denies re-creation.
"""
from __future__ import annotations

import hashlib
import json
import secrets
from typing import Any

from api import oauth_auth

_LEGACY_PROVIDER_NAMESPACE = bytes.fromhex("696e7465726761726669743a7631").decode("ascii")

REGISTRY_PREFIX = "rf:principal-keys:v1:"
TOMBSTONE_PREFIX = "rf:principal-deleted:v1:"
LOCK_PREFIX = "rf:principal-lifecycle-lock:v1:"

# Redis executes the tombstone check, write, and index registration atomically.
_STORE_SCRIPT = """
if redis.call('EXISTS', KEYS[1]) == 1 then
  return -1
end
if ARGV[2] == '' then
  redis.call('SET', KEYS[2], ARGV[1])
else
  redis.call('SET', KEYS[2], ARGV[1], 'EX', ARGV[2])
end
redis.call('SADD', KEYS[3], KEYS[2])
return 1
"""

_LIST_STORE_SCRIPT = """
if redis.call('EXISTS', KEYS[1]) == 1 then return -1 end
redis.call('LPUSH', KEYS[2], ARGV[1])
redis.call('LTRIM', KEYS[2], '0', ARGV[2])
redis.call('SADD', KEYS[3], KEYS[2])
return 1
"""

_RELEASE_LOCK_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""

_RENEW_LOCK_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('EXPIRE', KEYS[1], ARGV[2])
end
return 0
"""

LIFECYCLE_LOCK_TTL_SECONDS = 900


class PrincipalDeletedError(PermissionError):
    """Raised when an account has entered irreversible deletion state."""


class PrincipalDeletionError(RuntimeError):
    """Raised when account deletion cannot be completed and verified."""


def principal_hash(principal: str) -> str:
    if not isinstance(principal, str) or not principal or len(principal) > 256:
        raise ValueError("A valid authenticated RunFuel principal is required.")
    return hashlib.sha256(principal.encode("utf-8")).hexdigest()


def registry_key(principal: str) -> str:
    return REGISTRY_PREFIX + principal_hash(principal)


def tombstone_key(principal: str) -> str:
    return TOMBSTONE_PREFIX + principal_hash(principal)


def lifecycle_lock_key(principal: str) -> str:
    return LOCK_PREFIX + principal_hash(principal)



def _provider_key_matches(key: str, digest: str, kinds: set[str]) -> bool:
    if not isinstance(key, str):
        return False
    parts = key.split(":")
    if (
        len(parts) < 5 or parts[0:2] != _LEGACY_PROVIDER_NAMESPACE.split(":")
        or parts[2] not in kinds or parts[3] not in ("garmin", "myfitnesspal")
        or parts[4] != digest
    ):
        return False
    kind = parts[2]
    if kind in {"session", "pending-auth", "cookie-session", "permissions", "audit",
                "training-plan-index"}:
        return len(parts) == 5
    if kind == "setting":
        return len(parts) == 6 and parts[5] == "mfp-to-garmin-nutrition"
    if kind in {"nutrition-sync", "workout-draft", "idempotency", "training-plan", "training-block-publish"}:
        suffix = parts[5] if len(parts) == 6 else ""
        return len(suffix) == 64 and all(char in "0123456789abcdef" for char in suffix)
    return False


def _api_hash_key_matches(key: str, digest: str) -> bool:
    return key in (
        "rf:integration-settings:v1:" + digest,
        "rf:mfp-native:v2:tokens:" + digest,
        "rf:mfp-cookie:v1:records:" + digest,
    )


async def assert_principal_active(principal: str) -> None:
    """Fail closed when a principal has been deleted or lifecycle state is unavailable."""
    if await oauth_auth._redis(["EXISTS", tombstone_key(principal)]):
        raise PrincipalDeletedError("This RunFuel account has been deleted and cannot be used.")


async def store_principal_value(
    principal: str, key: str, value: str, ttl_seconds: int | None = None,
) -> None:
    """Atomically write and index one account-owned key, fenced by its tombstone."""
    digest = principal_hash(principal)
    allowed_kinds = {"setting", "nutrition-sync", "workout-draft", "session",
                     "pending-auth", "cookie-session", "permissions", "audit", "idempotency",
                     "training-plan", "training-plan-index", "training-block-publish"}
    if not isinstance(key, str) or len(key) > 512 or not (
        _provider_key_matches(key, digest, allowed_kinds) or _api_hash_key_matches(key, digest)
    ):
        raise ValueError("Account-owned key is outside the exact principal-scoped namespaces.")
    if not isinstance(value, str):
        raise ValueError("Account-owned storage values must be serialized strings.")
    if ttl_seconds is not None and (isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or ttl_seconds < 1):
        raise ValueError("Storage TTL must be a positive integer.")
    ttl = "" if ttl_seconds is None else str(ttl_seconds)
    result = await oauth_auth._redis([
        "EVAL", _STORE_SCRIPT, "3",
        tombstone_key(principal), key, registry_key(principal),
        value, ttl,
    ])
    if result == -1:
        raise PrincipalDeletedError("This RunFuel account has been deleted and cannot be used.")
    if result != 1:
        raise PrincipalDeletionError("Account-owned data could not be safely registered.")





def _ticket_key_matches(key: str) -> bool:
    """Accept only token-hash keys from the three supported connection flows."""
    prefixes = (
        "rf:mfp-cookie:v1:link:",
        "rf:mfp-native:v2:link:",
        "rf:garmin-connect:v1:link:",
    )
    if not isinstance(key, str):
        return False
    prefix = next((item for item in prefixes if key.startswith(item)), None)
    if prefix is None:
        return False
    suffix = key[len(prefix):]
    return len(suffix) == 64 and all(char in "0123456789abcdef" for char in suffix)


async def unregister_principal_key(principal: str, key: str) -> None:
    """Remove a consumed ephemeral key from the principal index without touching its value."""
    if not (_opaque_key_matches(key) or _ticket_key_matches(key)):
        raise ValueError("Only exact opaque OAuth and connect-ticket keys may be unregistered.")
    await oauth_auth._redis(["SREM", registry_key(principal), key])


async def store_principal_ticket(principal: str, key: str, ttl_seconds: int) -> None:
    """Index a short-lived hashed connect ticket without storing its raw bearer token."""
    if not isinstance(key, str) or len(key) > 512 or not _ticket_key_matches(key):
        raise ValueError("Connect ticket key must use an exact supported namespace and SHA-256 token digest.")
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or not 1 <= ttl_seconds <= 1800:
        raise ValueError("Connect ticket TTL is outside supported bounds.")
    principal_hash(principal)  # validate the authenticated identity before storage
    result = await oauth_auth._redis([
        "EVAL", _STORE_SCRIPT, "3",
        tombstone_key(principal), key, registry_key(principal),
        principal, str(ttl_seconds),
    ])
    if result == -1:
        raise PrincipalDeletedError("This RunFuel account has been deleted and cannot be used.")
    if result != 1:
        raise PrincipalDeletionError("Connect ticket could not be safely registered.")


def _opaque_key_matches(key: str) -> bool:
    if not isinstance(key, str):
        return False
    parts = key.split(":")
    if len(parts) == 3 and parts[0] == "rf":
        family, suffix = parts[1], parts[2]
        if family == "authreq":
            alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
            return len(suffix) == 32 and all(char in alphabet for char in suffix)
        if family in {"access", "refresh", "code"}:
            return len(suffix) == 64 and all(char in "0123456789abcdef" for char in suffix)
        return False
    if len(parts) == 4 and parts[:3] == ["rf", "write-approval", "v1"]:
        suffix = parts[3]
        return len(suffix) == 64 and all(char in "0123456789abcdef" for char in suffix)
    return False

def _runfuel_opaque_key_matches(key: str) -> bool:
    """Match only hashed RunFuel OAuth credentials and bounded auth nonces."""
    if not isinstance(key, str):
        return False
    parts = key.split(":")
    if len(parts) != 3 or parts[0] != "ig":
        return False
    family, suffix = parts[1], parts[2]
    if family == "authreq":
        alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"
        return len(suffix) == 32 and all(char in alphabet for char in suffix)
    if family in {"access", "refresh", "code"}:
        return len(suffix) == 64 and all(char in "0123456789abcdef" for char in suffix)
    return False


async def store_principal_opaque_value(
    principal: str, key: str, value: str, ttl_seconds: int,
) -> None:
    """Index a token-hash key only when its serialized metadata names this principal."""
    digest = principal_hash(principal)
    allowed = ("rf:access:", "rf:refresh:", "rf:code:", "rf:authreq:", "rf:write-approval:v1:")
    if not isinstance(key, str) or not key.startswith(allowed) or len(key) > 512 or not _opaque_key_matches(key):
        raise ValueError("Opaque account-owned key is outside the exact OAuth key families.")
    if not isinstance(value, str) or isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or ttl_seconds < 1:
        raise ValueError("Opaque account-owned value and TTL are required.")
    try:
        record = json.loads(value)
    except (TypeError, ValueError):
        raise ValueError("Opaque account-owned value must be serialized JSON.") from None
    if not isinstance(record, dict) or record.get("principal") != principal:
        raise ValueError("Opaque account-owned value is not bound to the authenticated principal.")
    if "principal_hash" in record and record["principal_hash"] != digest:
        raise ValueError("Opaque account-owned value has an inconsistent principal hash.")
    ttl = str(ttl_seconds)
    result = await oauth_auth._redis([
        "EVAL", _STORE_SCRIPT, "3",
        tombstone_key(principal), key, registry_key(principal), value, ttl,
    ])
    if result == -1:
        raise PrincipalDeletedError("This RunFuel account has been deleted and cannot be used.")
    if result != 1:
        raise PrincipalDeletionError("Opaque account-owned data could not be safely registered.")


async def store_principal_list_entry(
    principal: str, key: str, value: str, *, max_entries: int,
) -> None:
    """Atomically append, cap, and register an account-owned Redis list."""
    digest = principal_hash(principal)
    settings_audit = key == "rf:integration-settings:v1:" + digest + ":audit"
    provider_audit = _provider_key_matches(key, digest, {"audit"})
    if not isinstance(key, str) or len(key) > 512 or not (settings_audit or provider_audit):
        raise ValueError("Account-owned list key is outside the exact audit namespaces.")
    if not isinstance(value, str) or isinstance(max_entries, bool) or not isinstance(max_entries, int) or not 1 <= max_entries <= 10000:
        raise ValueError("A serialized value and valid list limit are required.")
    result = await oauth_auth._redis([
        "EVAL", _LIST_STORE_SCRIPT, "3",
        tombstone_key(principal), key, registry_key(principal),
        value, str(max_entries - 1),
    ])
    if result == -1:
        raise PrincipalDeletedError("This RunFuel account has been deleted and cannot be used.")
    if result != 1:
        raise PrincipalDeletionError("Account-owned list data could not be safely registered.")



async def _renew_lifecycle_lock(lock: str, owner: str) -> None:
    """Renew only the lease still owned by this deletion attempt."""
    renewed = await oauth_auth._redis([
        "EVAL", _RENEW_LOCK_SCRIPT, "1", lock, owner,
        str(LIFECYCLE_LOCK_TTL_SECONDS),
    ])
    if renewed != 1:
        raise PrincipalDeletionError("The account lifecycle lock was lost; deletion stopped safely.")


async def _scan_pattern(
    pattern: str, *, lock: str | None = None, owner: str | None = None,
) -> list[str]:
    """Read one exact Redis key family with bounded cursor pagination."""
    cursor = "0"
    found: set[str] = set()
    for _ in range(1000):
        if lock is not None and owner is not None:
            await _renew_lifecycle_lock(lock, owner)
        page = await oauth_auth._redis(["SCAN", cursor, "MATCH", pattern, "COUNT", "100"])
        if not isinstance(page, (list, tuple)) or len(page) != 2:
            raise PrincipalDeletionError("Legacy key reconciliation returned an invalid SCAN response.")
        cursor_value, keys = page
        if not isinstance(keys, (list, tuple)) or any(not isinstance(key, str) for key in keys):
            raise PrincipalDeletionError("Legacy key reconciliation returned invalid key data.")
        found.update(keys)
        cursor = str(cursor_value)
        if cursor == "0":
            return sorted(found)
    raise PrincipalDeletionError("Legacy key reconciliation exceeded its safe pagination limit.")


async def _reconcile_legacy_keys(principal: str, *, lock: str, lock_owner: str) -> int:
    """Index pre-registry records found only through narrow, ownership-checked scans."""
    digest = principal_hash(principal)
    patterns = (
        f"{_LEGACY_PROVIDER_NAMESPACE}:*:{digest}*",
        f"rf:integration-settings:v1:{digest}*",
        f"rf:mfp-native:v2:tokens:{digest}",
        f"rf:mfp-cookie:v1:records:{digest}",
        "rf:access:*", "rf:refresh:*", "rf:code:*", "rf:authreq:*",
        "rf:write-approval:v1:*",
        "ig:access:*", "ig:refresh:*", "ig:code:*", "ig:authreq:*",
        "rf:mfp-cookie:v1:link:*", "rf:mfp-native:v2:link:*",
        "rf:garmin-connect:v1:link:*",
    )
    owned: set[str] = set()
    for pattern in patterns:
        scanned_keys = await _scan_pattern(pattern, lock=lock, owner=lock_owner)
        for key_index, key in enumerate(scanned_keys):
            if key_index % 50 == 0:
                await _renew_lifecycle_lock(lock, lock_owner)
            # These counters and locks are ephemeral coordination state, not
            # durable account records. Leave them to expire naturally.
            if any(part in key for part in (":rate:", ":refresh-lock:", ":write-lock:", ":settings-lock")):
                continue
            if digest in key:
                owned.add(key)
                continue
            raw = await oauth_auth._redis(["GET", key])
            if not raw:
                continue
            if key.startswith(("rf:mfp-cookie:v1:link:", "rf:mfp-native:v2:link:", "rf:garmin-connect:v1:link:")):
                if not isinstance(raw, str) or not raw.startswith("browser:"):
                    raise PrincipalDeletionError("A legacy connect ticket has no verifiable principal owner.")
                if raw == principal:
                    owned.add(key)
                continue
            try:
                record = json.loads(raw)
            except (TypeError, ValueError):
                raise PrincipalDeletionError("A legacy OAuth record cannot be parsed for ownership verification.") from None
            if not isinstance(record, dict):
                raise PrincipalDeletionError("A legacy OAuth record has no verifiable ownership metadata.")
            owner = record.get("principal")
            owner_hash = record.get("principal_hash")
            if owner is None and owner_hash is None:
                raise PrincipalDeletionError("A legacy OAuth record has no verifiable owner.")
            if owner is not None and owner_hash is not None:
                if owner != principal and owner_hash == digest or owner == principal and owner_hash != digest:
                    raise PrincipalDeletionError("A legacy OAuth record contains conflicting principal ownership metadata.")
            if owner == principal or owner_hash == digest:
                owned.add(key)
    if owned:
        # The tombstone is already set and the lifecycle lease is held by the
        # caller, so this registration cannot race a legitimate account write.
        for offset in range(0, len(owned), 100):
            await _renew_lifecycle_lock(lock, lock_owner)
            batch = sorted(owned)[offset:offset + 100]
            await oauth_auth._redis(["SADD", registry_key(principal), *batch])
    return len(owned)


async def registered_keys(principal: str) -> list[str]:
    values = await oauth_auth._redis(["SMEMBERS", registry_key(principal)])
    if values is None:
        return []
    if not isinstance(values, list) or any(not isinstance(item, str) for item in values):
        raise PrincipalDeletionError("The account key registry is unreadable.")
    return sorted(set(values))


async def delete_registered_data(principal: str, *, confirmed: bool = False) -> dict[str, Any]:
    """Delete only explicitly indexed keys for one principal; leave a permanent tombstone.

    This coordinator remains deliberately unexposed until the browser confirmation
    module is mounted after final security review and explicit release approval.
    It must only be called with a principal derived from the authenticated browser
    identity after single-use challenge and re-authentication checks.
    """
    if confirmed is not True:
        raise ValueError("Explicit account-deletion confirmation is required.")
    digest = principal_hash(principal)
    lock = lifecycle_lock_key(principal)
    lock_owner = secrets.token_urlsafe(32)
    claimed = await oauth_auth._redis(["SET", lock, lock_owner, "NX", "EX", str(LIFECYCLE_LOCK_TTL_SECONDS)])
    if claimed not in ("OK", True):
        raise PrincipalDeletionError("Another account lifecycle operation is in progress.")
    try:
        # Tombstone is set before enumerating keys. Every migrated writer checks it
        # atomically in its store script, so a stale request cannot recreate data.
        await oauth_auth._redis([
            "SET", tombstone_key(principal),
            json.dumps({"principal_hash": digest, "state": "deleting"}, separators=(",", ":")),
            "NX",
        ])
        await _renew_lifecycle_lock(lock, lock_owner)
        await _reconcile_legacy_keys(principal, lock=lock, lock_owner=lock_owner)
        await _renew_lifecycle_lock(lock, lock_owner)
        keys = await registered_keys(principal)
        if registry_key(principal) in keys or tombstone_key(principal) in keys:
            raise PrincipalDeletionError("Registry contains a protected lifecycle key.")
        settings_key = "rf:integration-settings:v1:" + digest
        native_key = "rf:mfp-native:v2:tokens:" + digest
        cookie_key = "rf:mfp-cookie:v1:records:" + digest
        provider_kinds = {"setting", "nutrition-sync", "workout-draft", "session",
                          "pending-auth", "cookie-session", "permissions", "audit", "idempotency",
                          "training-plan", "training-plan-index", "training-block-publish"}
        for key_index, key in enumerate(keys):
            if key_index % 50 == 0:
                await _renew_lifecycle_lock(lock, lock_owner)
            if key == registry_key(principal):
                raise PrincipalDeletionError("Registry contains a protected lifecycle key.")
            parts = key.split(":")
            provider_owned = _provider_key_matches(key, digest, provider_kinds)
            api_owned = key in (settings_key, settings_key + ":audit", native_key, cookie_key)
            if provider_owned or api_owned:
                continue
            if _ticket_key_matches(key):
                owner = await oauth_auth._redis(["GET", key])
                if owner != principal:
                    raise PrincipalDeletionError("A connect ticket has missing or conflicting principal ownership.")
                continue
            if _opaque_key_matches(key) or _runfuel_opaque_key_matches(key):
                raw = await oauth_auth._redis(["GET", key])
                if raw:
                    try:
                        record = json.loads(raw)
                        owner = record.get("principal")
                        owner_hash = record.get("principal_hash")
                    except (TypeError, ValueError, AttributeError):
                        raise PrincipalDeletionError("An opaque OAuth record cannot be ownership-verified.") from None
                    if (owner is not None and owner != principal) or (owner_hash is not None and owner_hash != digest):
                        raise PrincipalDeletionError("An opaque OAuth record belongs to another principal.")
                    if owner is None and owner_hash != digest:
                        raise PrincipalDeletionError("An opaque OAuth record has no verifiable owner.")
                continue
            raise PrincipalDeletionError("Registry contains a key outside the exact account-owned namespaces.")
        deleted = 0
        for offset in range(0, len(keys), 100):
            await _renew_lifecycle_lock(lock, lock_owner)
            batch = keys[offset:offset + 100]
            if batch:
                deleted += int(await oauth_auth._redis(["DEL", *batch]) or 0)
                await oauth_auth._redis(["SREM", registry_key(principal), *batch])
        await _renew_lifecycle_lock(lock, lock_owner)
        remaining = await registered_keys(principal)
        if remaining:
            raise PrincipalDeletionError("Some account-owned data remains registered after deletion.")
        await oauth_auth._redis(["DEL", registry_key(principal)])
        await _renew_lifecycle_lock(lock, lock_owner)
        await oauth_auth._redis([
            "SET", tombstone_key(principal),
            json.dumps({"principal_hash": digest, "state": "deleted"}, separators=(",", ":")),
        ])
        return {"status": "deleted", "principal_hash": digest, "deleted_key_count": deleted,
                "tombstone_retained": True}
    finally:
        await oauth_auth._redis(["EVAL", _RELEASE_LOCK_SCRIPT, "1", lock, lock_owner])
