"""Encrypted per-principal provider storage and guarded write execution.

The Redis interface uses Upstash's REST command API. Provider sessions are
encrypted before persistence; Garmin and MyFitnessPal use separate keys.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from typing import Any, Awaitable, Callable

import httpx
from cryptography.fernet import Fernet, InvalidToken


logger = logging.getLogger(__name__)
_LEGACY_ENCRYPTION_ENV = bytes.fromhex("494e5445524741524649545f454e4352595054494f4e5f4b4559").decode("ascii")
_LEGACY_PROVIDER_KEY_PREFIX = bytes.fromhex("696e7465726761726669743a76313a").decode("ascii")

PROVIDERS = frozenset({"garmin", "myfitnesspal"})
DEFAULT_PERMISSIONS = {"read_enabled": False, "write_enabled": False}
_RELEASE_LOCK = (
    "if redis.call('get', KEYS[1]) == ARGV[1] "
    "then return redis.call('del', KEYS[1]) else return 0 end"
)
_RENEW_LIFECYCLE_LOCK = (
    "if redis.call('get', KEYS[1]) == ARGV[1] "
    "then return redis.call('expire', KEYS[1], ARGV[2]) else return 0 end"
)
_LIFECYCLE_LOCK_TTL_SECONDS = 900
_LIFECYCLE_LOCK_RENEW_INTERVAL_SECONDS = 60

_PRINCIPAL_STORE_SCRIPT = """
if redis.call('EXISTS', KEYS[1]) == 1 then return -1 end
if ARGV[2] == 'NX' then
  local result
  if ARGV[3] == '' then result = redis.call('SET', KEYS[2], ARGV[1], 'NX')
  else result = redis.call('SET', KEYS[2], ARGV[1], 'NX', 'EX', ARGV[3]) end
  if not result then return 0 end
elseif ARGV[3] == '' then
  redis.call('SET', KEYS[2], ARGV[1])
else
  redis.call('SET', KEYS[2], ARGV[1], 'EX', ARGV[3])
end
redis.call('SADD', KEYS[3], KEYS[2])
return 1
"""
_PRINCIPAL_LIST_SCRIPT = """
if redis.call('EXISTS', KEYS[1]) == 1 then return -1 end
redis.call('LPUSH', KEYS[2], ARGV[1])
redis.call('LTRIM', KEYS[2], '0', ARGV[2])
redis.call('SADD', KEYS[3], KEYS[2])
return 1
"""


class StorageError(RuntimeError):
    pass


class WritePermissionError(PermissionError):
    pass


class DuplicateWriteError(RuntimeError):
    pass


class RateLimitError(RuntimeError):
    pass


class RedisREST:
    def __init__(self, url: str | None = None, token: str | None = None):
        self.url = (url or os.getenv("UPSTASH_REDIS_REST_URL", "")).rstrip("/")
        self.token = token or os.getenv("UPSTASH_REDIS_REST_TOKEN", "")
        if not self.url or not self.token:
            raise StorageError("Persistent storage is not configured.")

    async def command(self, *parts: Any) -> Any:
        operation = str(parts[0]).upper() if parts and isinstance(parts[0], str) else "UNKNOWN"
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.post(
                    self.url, json=list(parts),
                    headers={"Authorization": f"Bearer {self.token}"},
                )
                response.raise_for_status()
                payload = response.json()
        except httpx.HTTPStatusError as exc:
            logger.error(
                "RunFuel Redis HTTP failure (command=%s status=%s)",
                operation, exc.response.status_code,
            )
            raise StorageError("Persistent storage request failed.") from None
        except httpx.TimeoutException:
            logger.error("RunFuel Redis timeout (command=%s)", operation)
            raise StorageError("Persistent storage request timed out.") from None
        except httpx.RequestError as exc:
            logger.error(
                "RunFuel Redis connection failure (command=%s type=%s)",
                operation, type(exc).__name__,
            )
            raise StorageError("Persistent storage connection failed.") from None
        except ValueError:
            logger.error("RunFuel Redis invalid JSON (command=%s)", operation)
            raise StorageError("Persistent storage returned an invalid response.") from None
        if not isinstance(payload, dict):
            logger.error("RunFuel Redis unexpected response format (command=%s)", operation)
            raise StorageError("Persistent storage returned an invalid response.")
        if payload.get("error"):
            redis_error = payload.get("error")
            if isinstance(redis_error, str):
                error_code = redis_error.split(None, 1)[0].split(":", 1)[0][:32]
            else:
                error_code = type(redis_error).__name__
            logger.error(
                "RunFuel Redis command rejected (command=%s error_code=%s)",
                operation, error_code,
            )
            raise StorageError("Persistent storage rejected the operation.")
        return payload.get("result")


class ProviderVault:
    def __init__(self, redis: RedisREST | Any | None = None, encryption_key: str | None = None,
                 cipher: Fernet | None = None):
        self.redis = redis or RedisREST()
        if cipher is not None:
            self.cipher = cipher
            return
        key = encryption_key or os.getenv("RUNFUEL_ENCRYPTION_KEY") or os.getenv(_LEGACY_ENCRYPTION_ENV, "")
        if not key:
            raise StorageError("RUNFUEL_ENCRYPTION_KEY is required.")
        try:
            self.cipher = Fernet(key.encode("ascii"))
        except (ValueError, UnicodeEncodeError):
            raise StorageError("RUNFUEL_ENCRYPTION_KEY must be a valid Fernet key.") from None

    @staticmethod
    def _principal_hash(principal: str) -> str:
        if not isinstance(principal, str) or not principal or len(principal) > 256:
            raise ValueError("A valid authenticated RunFuel principal is required.")
        return hashlib.sha256(principal.encode("utf-8")).hexdigest()

    def _key(self, kind: str, provider: str, principal: str) -> str:
        if provider not in PROVIDERS:
            raise ValueError("Unknown provider.")
        return f"{_LEGACY_PROVIDER_KEY_PREFIX}{kind}:{provider}:{self._principal_hash(principal)}"


    async def _assert_active(self, principal: str) -> str:
        digest = self._principal_hash(principal)
        deleted = await self.redis.command("EXISTS", f"rf:principal-deleted:v1:{digest}")
        if deleted:
            raise WritePermissionError("This RunFuel account has been deleted and cannot be used.")
        return digest

    async def _store(self, principal: str, key: str, value: str, *,
                     ttl_seconds: int | None = None, nx: bool = False) -> bool:
        digest = await self._assert_active(principal)
        if digest not in key:
            raise StorageError("Account-owned storage key is not bound to its principal.")
        ttl = "" if ttl_seconds is None else str(ttl_seconds)
        result = await self.redis.command(
            "EVAL", _PRINCIPAL_STORE_SCRIPT, "3",
            f"rf:principal-deleted:v1:{digest}", key,
            f"rf:principal-keys:v1:{digest}", value,
            "NX" if nx else "", ttl,
        )
        if result == -1:
            raise WritePermissionError("This RunFuel account has been deleted and cannot be used.")
        return result == 1

    async def _store_audit(self, principal: str, key: str, entry: str) -> None:
        digest = await self._assert_active(principal)
        result = await self.redis.command(
            "EVAL", _PRINCIPAL_LIST_SCRIPT, "3",
            f"rf:principal-deleted:v1:{digest}", key,
            f"rf:principal-keys:v1:{digest}", entry, "999",
        )
        if result == -1:
            raise WritePermissionError("This RunFuel account has been deleted and cannot be used.")

    def _encrypt(self, record: dict) -> str:
        return self.cipher.encrypt(json.dumps(record, separators=(",", ":"), sort_keys=True).encode()).decode("ascii")

    def _decrypt(self, value: Any) -> dict | None:
        if not value:
            return None
        try:
            decoded = self.cipher.decrypt(str(value).encode("ascii"))
            result = json.loads(decoded.decode("utf-8"))
        except (InvalidToken, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            raise StorageError("Stored provider data could not be decrypted.") from None
        if not isinstance(result, dict):
            raise StorageError("Stored provider data has an invalid format.")
        return result



    async def get_nutrition_bridge_enabled(self, principal: str) -> bool:
        await self._assert_active(principal)
        key = self._key("setting", "garmin", principal) + ":mfp-to-garmin-nutrition"
        value = await self.redis.command("GET", key)
        record = self._decrypt(value)
        return bool(record and record.get("enabled") is True)

    async def set_nutrition_bridge_enabled(self, principal: str, enabled: bool) -> bool:
        if not isinstance(enabled, bool):
            raise ValueError("Nutrition bridge setting must be a boolean.")
        key = self._key("setting", "garmin", principal) + ":mfp-to-garmin-nutrition"
        await self._store(principal, key, self._encrypt({"enabled": enabled}))
        return enabled

    async def get_nutrition_sync_entry(self, principal: str, source_entry_id: str) -> dict | None:
        await self._assert_active(principal)
        if not isinstance(source_entry_id, str) or not source_entry_id or len(source_entry_id) > 256:
            raise ValueError("Invalid source diary entry identifier.")
        suffix = hashlib.sha256(source_entry_id.encode()).hexdigest()
        value = await self.redis.command("GET", self._key("nutrition-sync", "garmin", principal) + ":" + suffix)
        return self._decrypt(value)

    async def reserve_nutrition_sync_entry(self, principal: str, source_entry_id: str,
                                           record: dict) -> bool:
        if not isinstance(source_entry_id, str) or not source_entry_id or len(source_entry_id) > 256:
            raise ValueError("Invalid source diary entry identifier.")
        if not isinstance(record, dict) or not record:
            raise ValueError("A non-empty nutrition sync record is required.")
        suffix = hashlib.sha256(source_entry_id.encode()).hexdigest()
        key = self._key("nutrition-sync", "garmin", principal) + ":" + suffix
        result = await self._store(principal, key, self._encrypt(record), ttl_seconds=31536000, nx=True)
        return result in ("OK", True)

    async def update_nutrition_sync_entry(self, principal: str, source_entry_id: str,
                                          record: dict) -> None:
        if not isinstance(source_entry_id, str) or not source_entry_id or len(source_entry_id) > 256:
            raise ValueError("Invalid source diary entry identifier.")
        if not isinstance(record, dict) or not record:
            raise ValueError("A non-empty nutrition sync record is required.")
        suffix = hashlib.sha256(source_entry_id.encode()).hexdigest()
        key = self._key("nutrition-sync", "garmin", principal) + ":" + suffix
        await self._store(principal, key, self._encrypt(record), ttl_seconds=31536000)

    async def save_workout_draft(self, principal: str, draft_id: str, record: dict,
                                 ttl_seconds: int = 60 * 60 * 24 * 90) -> None:
        if not isinstance(draft_id, str) or not 16 <= len(draft_id) <= 128:
            raise ValueError("Invalid workout draft identifier.")
        if not isinstance(record, dict) or not record:
            raise ValueError("A non-empty workout draft record is required.")
        if not 60 <= ttl_seconds <= 60 * 60 * 24 * 365:
            raise ValueError("Workout draft retention must be between one minute and one year.")
        key = self._key("workout-draft", "garmin", principal) + ":" + hashlib.sha256(draft_id.encode()).hexdigest()
        await self._store(principal, key, self._encrypt(record), ttl_seconds=ttl_seconds)

    async def get_workout_draft(self, principal: str, draft_id: str) -> dict | None:
        await self._assert_active(principal)
        if not isinstance(draft_id, str) or not 16 <= len(draft_id) <= 128:
            raise ValueError("Invalid workout draft identifier.")
        key = self._key("workout-draft", "garmin", principal) + ":" + hashlib.sha256(draft_id.encode()).hexdigest()
        value = await self.redis.command("GET", key)
        return self._decrypt(value)

    async def save_session(self, principal: str, provider: str, record: dict) -> None:
        if not isinstance(record, dict) or not record:
            raise ValueError("A non-empty provider session record is required.")
        await self._store(principal, self._key("session", provider, principal), self._encrypt(record))

    async def get_session(self, principal: str, provider: str) -> dict | None:
        await self._assert_active(principal)
        value = await self.redis.command("GET", self._key("session", provider, principal))
        return self._decrypt(value)

    async def delete_session(self, principal: str, provider: str) -> None:
        await self.redis.command("DEL", self._key("session", provider, principal))

    async def save_pending_auth(self, principal: str, provider: str, record: dict,
                                ttl_seconds: int = 600) -> None:
        if not isinstance(record, dict) or not record or not 60 <= ttl_seconds <= 1800:
            raise ValueError("A valid pending authentication state and TTL are required.")
        await self._store(principal, self._key("pending-auth", provider, principal), self._encrypt(record), ttl_seconds=ttl_seconds)

    async def get_pending_auth(self, principal: str, provider: str) -> dict | None:
        await self._assert_active(principal)
        value = await self.redis.command("GET", self._key("pending-auth", provider, principal))
        return self._decrypt(value)

    async def delete_pending_auth(self, principal: str, provider: str) -> None:
        await self.redis.command("DEL", self._key("pending-auth", provider, principal))

    async def save_cookie_session(self, principal: str, record: dict) -> None:
        if not isinstance(record, dict) or not isinstance(record.get("cookie"), str) or not record["cookie"]:
            raise ValueError("A valid MyFitnessPal cookie record is required.")
        if len(record["cookie"]) > 12000 or not isinstance(record.get("username"), str):
            raise ValueError("MyFitnessPal cookie record is outside supported bounds.")
        await self._store(principal, self._key("cookie-session", "myfitnesspal", principal), self._encrypt(record))

    async def get_cookie_session(self, principal: str) -> dict | None:
        await self._assert_active(principal)
        value = await self.redis.command("GET", self._key("cookie-session", "myfitnesspal", principal))
        return self._decrypt(value)

    async def delete_cookie_session(self, principal: str) -> None:
        await self.redis.command("DEL", self._key("cookie-session", "myfitnesspal", principal))

    async def get_permissions(self, principal: str, provider: str) -> dict:
        await self._assert_active(principal)
        value = await self.redis.command("GET", self._key("permissions", provider, principal))
        record = self._decrypt(value) if value else dict(DEFAULT_PERMISSIONS)
        return {key: bool(record.get(key, False)) for key in DEFAULT_PERMISSIONS}

    async def set_permissions(self, principal: str, provider: str, *,
                              read_enabled: bool, write_enabled: bool) -> dict:
        if not isinstance(read_enabled, bool) or not isinstance(write_enabled, bool):
            raise ValueError("Permission switches must be boolean.")
        if write_enabled and not read_enabled:
            raise ValueError("Write permission requires read permission for verification.")
        record = {"read_enabled": read_enabled, "write_enabled": write_enabled}
        await self._store(principal, self._key("permissions", provider, principal), self._encrypt(record))
        return record

    async def enforce_rate_limit(self, principal: str, provider: str, operation_class: str,
                                 *, limit: int, window_seconds: int = 60) -> None:
        if operation_class not in {"read", "write"} or not 1 <= limit <= 1000:
            raise ValueError("Invalid provider rate-limit configuration.")
        key = self._key("rate", provider, principal) + ":" + operation_class
        # Avoid Lua/EVAL on the Upstash REST path. INCR and EXPIRE are native
        # REST commands; setting expiry only for the first increment preserves
        # a fixed window and keeps every provider read on the supported path.
        count = await self.redis.command("INCR", key)
        if count == 1:
            await self.redis.command("EXPIRE", key, str(window_seconds))
        if not isinstance(count, int) or count > limit:
            raise RateLimitError(f"{provider} {operation_class} rate limit exceeded; retry after the current window.")

    async def require_read(self, principal: str, provider: str) -> None:
        await self._assert_active(principal)
        if not (await self.get_permissions(principal, provider))["read_enabled"]:
            raise WritePermissionError(f"{provider} read access is disabled.")
        await self.enforce_rate_limit(principal, provider, "read", limit=120)

    async def require_write(self, principal: str, provider: str) -> None:
        await self._assert_active(principal)
        if not (await self.get_permissions(principal, provider))["write_enabled"]:
            raise WritePermissionError(f"{provider} write access is disabled.")
        await self.enforce_rate_limit(principal, provider, "write", limit=20)

    async def audit(self, principal: str, provider: str, operation: str, status: str,
                    idempotency_key: str | None = None) -> None:
        entry = json.dumps({
            "timestamp": int(time.time()), "principal_hash": self._principal_hash(principal),
            "provider": provider, "operation": operation, "status": status,
            "idempotency_key_hash": hashlib.sha256(idempotency_key.encode()).hexdigest()
            if idempotency_key else None,
        }, separators=(",", ":"))
        key = self._key("audit", provider, principal)
        await self._store_audit(principal, key, entry)


    @asynccontextmanager
    async def principal_lifecycle_lock(self, principal: str):
        """Serialize provider-side effects against account deletion.

        The lease is renewed while the operation is active. If renewal fails or
        ownership changes, cancel the operation rather than allowing it to run
        beyond the deletion fence.
        """
        digest = await self._assert_active(principal)
        key = f"rf:principal-lifecycle-lock:v1:{digest}"
        token = secrets.token_urlsafe(32)
        ttl = _LIFECYCLE_LOCK_TTL_SECONDS
        claimed = await self.redis.command("SET", key, token, "NX", "EX", str(ttl))
        if claimed not in ("OK", True):
            raise StorageError("An account lifecycle operation is already in progress; retry shortly.")

        owner = asyncio.current_task()

        async def renew_lease():
            while True:
                await asyncio.sleep(_LIFECYCLE_LOCK_RENEW_INTERVAL_SECONDS)
                try:
                    renewed = await self.redis.command(
                        "EVAL", _RENEW_LIFECYCLE_LOCK, "1", key, token, str(ttl),
                    )
                except Exception:
                    if owner is not None:
                        owner.cancel()
                    return
                if renewed != 1:
                    if owner is not None:
                        owner.cancel()
                    return

        renewal_task = asyncio.create_task(renew_lease())
        try:
            await self._assert_active(principal)
            yield
        finally:
            renewal_task.cancel()
            await asyncio.gather(renewal_task, return_exceptions=True)
            try:
                await self.redis.command("EVAL", _RELEASE_LOCK, "1", key, token)
            except StorageError:
                # The lease expires automatically if storage is unavailable.
                pass

    @asynccontextmanager
    async def refresh_lock(self, principal: str, provider: str, *, timeout: float = 45.0):
        key = self._key("refresh-lock", provider, principal)
        token = secrets.token_urlsafe(24)
        deadline = time.monotonic() + timeout
        acquired = False
        while time.monotonic() < deadline:
            result = await self.redis.command("SET", key, token, "NX", "EX", "90")
            if result in ("OK", True):
                acquired = True
                break
            await asyncio.sleep(0.2)
        if not acquired:
            raise StorageError("Provider session renewal is busy; retry shortly.")
        try:
            yield
        finally:
            await self.redis.command("EVAL", _RELEASE_LOCK, "1", key, token)

    @asynccontextmanager
    async def write_lock(self, principal: str, provider: str, *, timeout: float = 20.0):
        key = self._key("write-lock", provider, principal)
        token = secrets.token_urlsafe(24)
        deadline = time.monotonic() + timeout
        acquired = False
        while time.monotonic() < deadline:
            result = await self.redis.command("SET", key, token, "NX", "EX", "300")
            if result in ("OK", True):
                acquired = True
                break
            await asyncio.sleep(0.2)
        if not acquired:
            raise StorageError("Another provider write is in progress; try again later.")
        try:
            yield
        finally:
            await self.redis.command("EVAL", _RELEASE_LOCK, "1", key, token)

    async def run_write(self, principal: str, provider: str, operation: str,
                        idempotency_key: str, approved: bool,
                        action: Callable[[], Awaitable[Any]]) -> Any:
        if approved is not True:
            raise WritePermissionError("This write requires explicit boolean operation approval (approved=true).")
        if not isinstance(idempotency_key, str) or not 8 <= len(idempotency_key) <= 128:
            raise ValueError("A caller-supplied idempotency key of 8–128 characters is required.")
        marker = self._key("idempotency", provider, principal) + ":" + hashlib.sha256(idempotency_key.encode()).hexdigest()
        # Hold the same principal-wide lease used by deletion for the complete
        # provider side effect, not just the Redis marker write.
        async with self.principal_lifecycle_lock(principal):
            await self.require_write(principal, provider)
            async with self.write_lock(principal, provider):
                claimed = await self._store(principal, marker, "pending", ttl_seconds=604800, nx=True)
                if not claimed:
                    raise DuplicateWriteError("This write key has already been used or is still pending.")
                await self.audit(principal, provider, operation, "started", idempotency_key)
                try:
                    result = await action()
                except Exception:
                    # Keep the pending marker: a timeout may have happened after the
                    # provider applied the write. Retrying blindly could duplicate it.
                    await self.audit(principal, provider, operation, "uncertain_or_failed", idempotency_key)
                    raise
                await self._store(principal, marker, "completed", ttl_seconds=604800)
                await self.audit(principal, provider, operation, "completed", idempotency_key)
                return result
