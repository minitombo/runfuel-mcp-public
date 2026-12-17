import asyncio

import pytest
from cryptography.fernet import Fernet

from runfuel.security import storage
from runfuel.security.storage import (
    ProviderVault, WritePermissionError,
)


class MemoryRedis:
    def __init__(self):
        self.values = {}
        self.lists = {}
        self.sets = {}
        self.renewals = 0

    async def command(self, *parts):
        op = parts[0]
        if op == "SET":
            key, value = parts[1], parts[2]
            if "NX" in parts and key in self.values:
                return None
            self.values[key] = value
            return "OK"
        if op == "GET":
            return self.values.get(parts[1])
        if op == "INCR":
            self.values[parts[1]] = int(self.values.get(parts[1], 0)) + 1
            return self.values[parts[1]]
        if op == "EXPIRE":
            return int(parts[1] in self.values)
        if op == "EXISTS":
            return int(parts[1] in self.values)
        if op == "SADD":
            self.sets.setdefault(parts[1], set()).update(parts[2:])
            return len(self.sets[parts[1]])
        if op == "SMEMBERS":
            return list(self.sets.get(parts[1], set()))
        if op == "SREM":
            self.sets.setdefault(parts[1], set()).difference_update(parts[2:])
            return 1
        if op == "EXISTS":
            return int(parts[1] in self.values)
        if op == "SADD":
            self.sets.setdefault(parts[1], set()).update(parts[2:])
            return len(self.sets[parts[1]])
        if op == "SMEMBERS":
            return list(self.sets.get(parts[1], set()))
        if op == "SREM":
            self.sets.setdefault(parts[1], set()).difference_update(parts[2:])
            return 1
        if op == "DEL":
            self.values.pop(parts[1], None)
            return 1
        if op == "LPUSH":
            self.lists.setdefault(parts[1], []).insert(0, parts[2])
            return len(self.lists[parts[1]])
        if op == "LTRIM":
            self.lists[parts[1]] = self.lists.get(parts[1], [])[int(parts[2]):int(parts[3])+1]
            return "OK"
        if op == "EVAL":
            script, nkeys = parts[1], int(parts[2])
            keys = parts[3:3+nkeys]
            args = parts[3+nkeys:]
            if "expire" in script and "get" in script:
                if self.values.get(keys[0]) == args[0]:
                    self.renewals += 1
                    return 1
                return 0
            if "del" in script and "get" in script:
                if self.values.get(keys[0]) == args[0]:
                    self.values.pop(keys[0], None)
                    return 1
                return 0
            if "INCR" in script:
                key = keys[0]
                count = self.values.get(key, 0) + 1
                self.values[key] = count
                return count
            if "SADD" in script and "LPUSH" in script:
                if keys[0] in self.values:
                    return -1
                self.lists.setdefault(keys[1], []).insert(0, args[0])
                self.lists[keys[1]] = self.lists[keys[1]][:int(args[1])+1]
                self.sets.setdefault(keys[2], set()).add(keys[1])
                return 1
            if "SADD" in script and "SET" in script:
                if keys[0] in self.values:
                    return -1
                value, mode, ttl = args
                if mode == "NX" and keys[1] in self.values:
                    return 0
                self.values[keys[1]] = value
                self.sets.setdefault(keys[2], set()).add(keys[1])
                return 1
            self.values.pop(keys[0], None)
            return 1
        raise AssertionError(op)


def test_principal_store_lua_uses_the_supplied_eval_argument_positions():
    from runfuel.security import storage as storage_module

    script = storage_module._PRINCIPAL_STORE_SCRIPT
    # EVAL receives three ARGV values: value, NX mode, and TTL.
    assert "if ARGV[2] == 'NX' then" in script
    assert "ARGV[3]" in script
    assert "ARGV[4]" not in script


@pytest.mark.asyncio
async def test_provider_sessions_are_separate_and_encrypted():
    redis = MemoryRedis()
    vault = ProviderVault(redis, Fernet.generate_key().decode())
    await vault.save_session("principal-a", "garmin", {"token": "garmin-secret"})
    await vault.save_session("principal-a", "myfitnesspal", {"token": "mfp-secret"})
    assert await vault.get_session("principal-a", "garmin") == {"token": "garmin-secret"}
    assert await vault.get_session("principal-a", "myfitnesspal") == {"token": "mfp-secret"}
    assert await vault.get_session("principal-b", "garmin") is None
    assert b"garmin-secret" not in str(redis.values).encode()


@pytest.mark.asyncio
async def test_writes_are_disabled_by_default():
    vault = ProviderVault(MemoryRedis(), Fernet.generate_key().decode())
    with pytest.raises(WritePermissionError):
        await vault.require_write("principal-a", "garmin")


@pytest.mark.asyncio
async def test_write_requires_read_permission():
    vault = ProviderVault(MemoryRedis(), Fernet.generate_key().decode())
    with pytest.raises(ValueError):
        await vault.set_permissions("principal-a", "garmin", read_enabled=False, write_enabled=True)

@pytest.mark.asyncio
async def test_cookie_compatibility_session_is_separate_and_encrypted():
    redis = MemoryRedis()
    vault = ProviderVault(redis, Fernet.generate_key().decode())
    await vault.save_cookie_session("principal-a", {
        "cookie": "__Secure-next-auth.session-token=secret-cookie", "username": "mfp-user",
    })
    assert await vault.get_cookie_session("principal-a") == {
        "cookie": "__Secure-next-auth.session-token=secret-cookie", "username": "mfp-user",
    }
    assert await vault.get_session("principal-a", "myfitnesspal") is None
    assert await vault.get_cookie_session("principal-b") is None
    assert b"secret-cookie" not in str(redis.values).encode()

@pytest.mark.asyncio
async def test_provider_reads_and_writes_are_rate_limited_separately():
    from runfuel.security.storage import RateLimitError
    redis = MemoryRedis()
    vault = ProviderVault(redis, Fernet.generate_key().decode())
    await vault.set_permissions("principal-a", "garmin", read_enabled=True, write_enabled=True)
    for _ in range(120):
        await vault.require_read("principal-a", "garmin")
    with pytest.raises(RateLimitError):
        await vault.require_read("principal-a", "garmin")
    for _ in range(20):
        await vault.require_write("principal-a", "garmin")
    with pytest.raises(RateLimitError):
        await vault.require_write("principal-a", "garmin")

@pytest.mark.asyncio
async def test_workout_drafts_are_encrypted_and_isolated_by_principal():
    redis = MemoryRedis()
    vault = ProviderVault(redis, Fernet.generate_key().decode())
    draft = {"draft_id": "draft_1234567890123456", "workout": {"name": "Easy run"}, "upload_status": "draft"}
    await vault.save_workout_draft("principal-a", draft["draft_id"], draft)
    assert await vault.get_workout_draft("principal-a", draft["draft_id"]) == draft
    assert await vault.get_workout_draft("principal-b", draft["draft_id"]) is None
    assert b"Easy run" not in str(redis.values).encode()


@pytest.mark.asyncio
async def test_nutrition_sync_ledger_is_encrypted_isolated_and_reserved_once():
    redis = MemoryRedis()
    vault = ProviderVault(redis, Fernet.generate_key().decode())
    record = {"status": "pending", "food_name": "Banana"}
    assert await vault.reserve_nutrition_sync_entry("principal-a", "mfp-entry-1", record) is True
    assert await vault.reserve_nutrition_sync_entry("principal-a", "mfp-entry-1", record) is False
    assert await vault.get_nutrition_sync_entry("principal-a", "mfp-entry-1") == record
    assert await vault.get_nutrition_sync_entry("principal-b", "mfp-entry-1") is None
    assert b"Banana" not in str(redis.values).encode()


@pytest.mark.asyncio
async def test_nutrition_bridge_setting_is_disabled_by_default_and_principal_scoped():
    vault = ProviderVault(MemoryRedis(), Fernet.generate_key().decode())
    assert await vault.get_nutrition_bridge_enabled("principal-a") is False
    assert await vault.set_nutrition_bridge_enabled("principal-a", True) is True
    assert await vault.get_nutrition_bridge_enabled("principal-a") is True
    assert await vault.get_nutrition_bridge_enabled("principal-b") is False


@pytest.mark.asyncio
async def test_concurrent_nutrition_ledger_reservations_only_allow_one_writer():
    import asyncio

    vault = ProviderVault(MemoryRedis(), Fernet.generate_key().decode())
    record = {"status": "pending", "food_name": "Banana"}
    outcomes = await asyncio.gather(*[
        vault.reserve_nutrition_sync_entry("principal-a", "same-mfp-entry", record)
        for _ in range(12)
    ])
    assert sum(outcomes) == 1
    assert await vault.get_nutrition_sync_entry("principal-a", "same-mfp-entry") == record




@pytest.mark.asyncio
async def test_provider_lifecycle_lease_is_renewed_during_long_operation(monkeypatch):
    redis = MemoryRedis()
    vault = ProviderVault(redis, Fernet.generate_key().decode())
    monkeypatch.setattr(storage, "_LIFECYCLE_LOCK_RENEW_INTERVAL_SECONDS", 0.002)

    async with vault.principal_lifecycle_lock("principal-a"):
        await asyncio.sleep(0.012)
        digest = vault._principal_hash("principal-a")
        lock_key = f"rf:principal-lifecycle-lock:v1:{digest}"
        assert lock_key in redis.values
        assert redis.renewals >= 1

    assert lock_key not in redis.values


@pytest.mark.asyncio
async def test_lost_provider_lifecycle_lease_cancels_operation_and_preserves_successor():
    class ReplacedLeaseRedis(MemoryRedis):
        async def command(self, *parts):
            if parts[0] == "EVAL" and "expire" in parts[1]:
                self.values[parts[3]] = "successor-owner"
                return 0
            return await super().command(*parts)

    redis = ReplacedLeaseRedis()
    vault = ProviderVault(redis, Fernet.generate_key().decode())
    monkeypatch_interval = 0.002
    from runfuel.security import storage as storage_module
    original_interval = storage_module._LIFECYCLE_LOCK_RENEW_INTERVAL_SECONDS
    storage_module._LIFECYCLE_LOCK_RENEW_INTERVAL_SECONDS = monkeypatch_interval
    try:
        with pytest.raises(asyncio.CancelledError):
            async with vault.principal_lifecycle_lock("principal-a"):
                await asyncio.sleep(0.05)
    finally:
        storage_module._LIFECYCLE_LOCK_RENEW_INTERVAL_SECONDS = original_interval

    digest = vault._principal_hash("principal-a")
    lock_key = f"rf:principal-lifecycle-lock:v1:{digest}"
    assert redis.values[lock_key] == "successor-owner"


@pytest.mark.asyncio
async def test_provider_side_effect_waits_behind_account_lifecycle_lock():
    from runfuel.security.storage import StorageError

    redis = MemoryRedis()
    vault = ProviderVault(redis, Fernet.generate_key().decode())
    digest = vault._principal_hash("principal-a")
    redis.values[f"rf:principal-lifecycle-lock:v1:{digest}"] = "deletion-in-progress"
    calls = []

    async def action():
        calls.append("provider-write")
        return {"saved": True}

    with pytest.raises(StorageError):
        await vault.run_write(
            "principal-a", "garmin", "create_workout",
            "lifecycle-lock-test-123", True, action,
        )
    assert calls == []


@pytest.mark.asyncio
async def test_run_write_executes_once_and_rejects_replay():
    from runfuel.security.storage import DuplicateWriteError

    redis = MemoryRedis()
    vault = ProviderVault(redis, Fernet.generate_key().decode())
    await vault.set_permissions("principal-a", "garmin", read_enabled=True, write_enabled=True)
    calls = []

    async def action():
        calls.append("provider-write")
        return {"saved": True}

    result = await vault.run_write(
        "principal-a", "garmin", "create_workout",
        "same-operation-key-123", True, action,
    )
    assert result == {"saved": True}
    assert calls == ["provider-write"]
    with pytest.raises(DuplicateWriteError):
        await vault.run_write(
            "principal-a", "garmin", "create_workout",
            "same-operation-key-123", True, action,
        )
    assert calls == ["provider-write"]


@pytest.mark.asyncio
async def test_run_write_keeps_pending_marker_after_uncertain_provider_failure():
    from runfuel.security.storage import DuplicateWriteError

    redis = MemoryRedis()
    vault = ProviderVault(redis, Fernet.generate_key().decode())
    await vault.set_permissions("principal-a", "garmin", read_enabled=True, write_enabled=True)
    calls = []

    async def uncertain_action():
        calls.append("provider-write")
        raise TimeoutError("provider response timed out")

    with pytest.raises(TimeoutError):
        await vault.run_write(
            "principal-a", "garmin", "create_workout",
            "uncertain-operation-key", True, uncertain_action,
        )
    assert calls == ["provider-write"]
    with pytest.raises(DuplicateWriteError):
        await vault.run_write(
            "principal-a", "garmin", "create_workout",
            "uncertain-operation-key", True, uncertain_action,
        )
    assert calls == ["provider-write"]


@pytest.mark.asyncio
async def test_run_write_idempotency_is_scoped_to_principal_and_provider():
    redis = MemoryRedis()
    vault = ProviderVault(redis, Fernet.generate_key().decode())
    for principal, provider in (
        ("principal-a", "garmin"),
        ("principal-b", "garmin"),
        ("principal-a", "myfitnesspal"),
    ):
        await vault.set_permissions(principal, provider, read_enabled=True, write_enabled=True)

    calls = []

    async def action():
        calls.append("write")
        return {"saved": True}

    for principal, provider in (
        ("principal-a", "garmin"),
        ("principal-b", "garmin"),
        ("principal-a", "myfitnesspal"),
    ):
        await vault.run_write(
            principal, provider, "test_operation",
            "shared-caller-key-123", True, action,
        )
    assert calls == ["write", "write", "write"]


@pytest.mark.asyncio
async def test_account_owned_provider_data_is_registered_and_tombstone_fences_writes():
    redis = MemoryRedis()
    vault = ProviderVault(redis, Fernet.generate_key().decode())
    await vault.save_session("principal-a", "garmin", {"token": "secret"})
    digest = vault._principal_hash("principal-a")
    registry = f"rf:principal-keys:v1:{digest}"
    session_key = vault._key("session", "garmin", "principal-a")
    assert session_key in redis.sets[registry]
    redis.values[f"rf:principal-deleted:v1:{digest}"] = '{"state":"deleting"}'
    with pytest.raises(WritePermissionError):
        await vault.save_session("principal-a", "garmin", {"token": "resurrect"})
    with pytest.raises(WritePermissionError):
        await vault.get_session("principal-a", "garmin")
    assert await vault.get_session("principal-b", "garmin") is None


class _FakeRedisHTTPResponse:
    def __init__(self, *, status=200, payload=None, json_error=None):
        self.status = status
        self._payload = payload
        self._json_error = json_error

    def raise_for_status(self):
        if self.status >= 400:
            request = storage.httpx.Request("POST", "https://redis.invalid")
            response = storage.httpx.Response(self.status, request=request)
            raise storage.httpx.HTTPStatusError("sensitive response body", request=request, response=response)

    def json(self):
        if self._json_error:
            raise self._json_error
        return self._payload


@pytest.mark.asyncio
async def test_redis_rest_logs_http_status_without_exposing_response_body(monkeypatch, caplog):
    class Client:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def post(self, *args, **kwargs):
            return _FakeRedisHTTPResponse(status=403)

    monkeypatch.setattr(storage.httpx, "AsyncClient", Client)
    redis = storage.RedisREST("https://redis.invalid", "redis-secret-token")
    with pytest.raises(storage.StorageError, match="request failed"):
        await redis.command("GET", "private-key")
    assert "status=403" in caplog.text
    assert "redis-secret-token" not in caplog.text
    assert "private-key" not in caplog.text
    assert "sensitive response body" not in caplog.text


@pytest.mark.asyncio
async def test_redis_rest_classifies_timeout_without_exposing_request(monkeypatch, caplog):
    class Client:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def post(self, *args, **kwargs):
            raise storage.httpx.ReadTimeout("redis-secret-token private-key")

    monkeypatch.setattr(storage.httpx, "AsyncClient", Client)
    redis = storage.RedisREST("https://redis.invalid", "redis-secret-token")
    with pytest.raises(storage.StorageError, match="timed out"):
        await redis.command("GET", "private-key")
    assert "command=GET" in caplog.text
    assert "redis-secret-token" not in caplog.text
    assert "private-key" not in caplog.text


@pytest.mark.asyncio
async def test_redis_rest_classifies_connection_failure_without_exposing_request(monkeypatch, caplog):
    class Client:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def post(self, *args, **kwargs):
            request = storage.httpx.Request("POST", "https://redis.invalid/private-key")
            raise storage.httpx.ConnectError("redis-secret-token", request=request)

    monkeypatch.setattr(storage.httpx, "AsyncClient", Client)
    redis = storage.RedisREST("https://redis.invalid", "redis-secret-token")
    with pytest.raises(storage.StorageError, match="connection failed"):
        await redis.command("GET", "private-key")
    assert "ConnectError" in caplog.text
    assert "redis-secret-token" not in caplog.text
    assert "private-key" not in caplog.text


@pytest.mark.asyncio
async def test_redis_rest_classifies_redis_rejection_without_logging_error_text(monkeypatch, caplog):
    class Client:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def post(self, *args, **kwargs):
            return _FakeRedisHTTPResponse(payload={"error": "WRONGTYPE secret-value private-key"})

    monkeypatch.setattr(storage.httpx, "AsyncClient", Client)
    redis = storage.RedisREST("https://redis.invalid", "redis-secret-token")
    with pytest.raises(storage.StorageError, match="rejected"):
        await redis.command("GET", "private-key")
    assert "error_code=WRONGTYPE" in caplog.text
    assert "secret-value" not in caplog.text
    assert "private-key" not in caplog.text
    assert "redis-secret-token" not in caplog.text


@pytest.mark.asyncio
async def test_redis_rest_rejects_invalid_json(monkeypatch, caplog):
    class Client:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def post(self, *args, **kwargs):
            return _FakeRedisHTTPResponse(json_error=ValueError("invalid"))

    monkeypatch.setattr(storage.httpx, "AsyncClient", Client)
    redis = storage.RedisREST("https://redis.invalid", "redis-secret-token")
    with pytest.raises(storage.StorageError, match="invalid response"):
        await redis.command("GET", "private-key")
    assert "invalid JSON" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("approval", [False, 1, "true", {"approved": True}, None])
async def test_run_write_requires_literal_boolean_true(approval):
    redis = MemoryRedis()
    vault = ProviderVault(redis, Fernet.generate_key().decode())
    calls = []

    async def action():
        calls.append("provider-write")
        return {"saved": True}

    with pytest.raises(WritePermissionError, match="explicit boolean operation approval"):
        await vault.run_write(
            "principal-a", "myfitnesspal", "quick_add",
            "approval-check-123", approval, action,
        )
    assert calls == []
