import pytest
from starlette.requests import Request

import importlib


def test_oauth_redirect_allowlist(monkeypatch):
    monkeypatch.setenv("RUNFUEL_BASE_URL", "https://runfuel.example")
    from runfuel.auth import oauth
    importlib.reload(oauth)

    assert oauth._redirect_allowed("https://claude.ai/api/mcp/auth_callback")
    assert oauth._redirect_allowed("https://chatgpt.com/connector_platform_oauth_redirect")
    assert oauth._redirect_allowed("https://chatgpt.com/connector/oauth/Abcdefgh123")
    assert oauth._redirect_allowed("http://127.0.0.1:43123/callback")
    assert not oauth._redirect_allowed("https://attacker.example/callback")
    assert not oauth._redirect_allowed("http://192.168.1.2:43123/callback")

    assert oauth._valid_resource("https://runfuel.example")
    assert oauth._valid_resource("https://runfuel.example/mcp")
    assert not oauth._valid_resource("https://attacker.example")


@pytest.mark.asyncio
async def test_deleted_principal_cannot_be_used_for_oauth(monkeypatch):
    monkeypatch.setenv("RUNFUEL_BASE_URL", "https://runfuel.example")
    from runfuel.auth import oauth
    importlib.reload(oauth)

    async def deleted_redis(command):
        assert command[0] == "EXISTS"
        assert command[1].startswith("rf:principal-deleted:v1:")
        return 1

    monkeypatch.setattr(oauth, "_redis", deleted_redis)
    with pytest.raises(oauth.OAuthError) as error:
        await oauth._assert_principal_active("browser:deleted-account")
    assert error.value.error == "invalid_grant"


@pytest.mark.asyncio
async def test_access_token_is_rejected_after_principal_tombstone(monkeypatch):
    monkeypatch.setenv("RUNFUEL_BASE_URL", "https://runfuel.example")
    from runfuel.auth import oauth
    importlib.reload(oauth)

    async def get_record(key):
        return {"principal": "browser:deleted-account", "resource": oauth.RESOURCE}

    async def deleted_redis(command):
        assert command[0] == "EXISTS"
        return 1

    monkeypatch.setattr(oauth, "_get", get_record)
    monkeypatch.setattr(oauth, "_redis", deleted_redis)
    assert await oauth.get_access_principal("old-access-token") is None


@pytest.mark.asyncio
async def test_refresh_token_cannot_mint_credentials_after_deletion(monkeypatch):
    monkeypatch.setenv("RUNFUEL_BASE_URL", "https://runfuel.example")
    from runfuel.auth import oauth
    importlib.reload(oauth)

    async def get_record(key):
        return {"client_id": "client-a"} if key == "ig:client:client-a" else None

    async def consume(key):
        return {
            "client_id": "client-a",
            "resource": oauth.RESOURCE,
            "principal": "browser:deleted-account",
        }

    commands = []
    async def deleted_redis(command):
        commands.append(command)
        if command[0] == "EXISTS":
            return 1
        raise AssertionError(f"Unexpected Redis command: {command}")

    writes = []
    async def unexpected_set(key, value, ttl):
        writes.append(key)

    monkeypatch.setattr(oauth, "_get", get_record)
    monkeypatch.setattr(oauth, "_getdel", consume)
    monkeypatch.setattr(oauth, "_redis", deleted_redis)
    monkeypatch.setattr(oauth, "_set", unexpected_set)

    body = b"grant_type=refresh_token&client_id=client-a&resource=" + oauth.RESOURCE.encode() + b"&refresh_token=old-refresh"
    sent = False
    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    request = Request({
        "type": "http", "method": "POST", "path": "/token", "raw_path": b"/token",
        "query_string": b"", "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
        "scheme": "https", "server": ("runfuel.example", 443),
        "client": ("127.0.0.1", 12345), "http_version": "1.1",
    }, receive)

    response = await oauth.token(request)
    assert response.status_code == 400
    assert commands and commands[-1][0] == "EXISTS"
    assert writes == []


@pytest.mark.asyncio
async def test_new_runfuel_oauth_records_are_atomically_indexed(monkeypatch):
    monkeypatch.setenv("RUNFUEL_BASE_URL", "https://runfuel.example")
    from runfuel.auth import oauth
    importlib.reload(oauth)

    commands = []
    async def redis(command):
        commands.append(command)
        return 1

    monkeypatch.setattr(oauth, "_redis", redis)
    principal = "browser:active-account"
    key = "ig:access:" + "a" * 64
    await oauth._set_principal(
        key, {"principal": principal, "client_id": "client-a", "resource": oauth.RESOURCE},
        oauth.ACCESS_TTL, principal,
    )
    assert len(commands) == 1
    command = commands[0]
    assert command[0] == "EVAL"
    assert "EXISTS" in command[1] and "SADD" in command[1]
    assert command[3] == "rf:principal-deleted:v1:" + oauth._hash(principal)
    assert command[4] == key
    assert command[5] == "rf:principal-keys:v1:" + oauth._hash(principal)


@pytest.mark.asyncio
async def test_new_runfuel_oauth_record_cannot_be_created_after_tombstone(monkeypatch):
    monkeypatch.setenv("RUNFUEL_BASE_URL", "https://runfuel.example")
    from runfuel.auth import oauth
    importlib.reload(oauth)

    async def deleted_redis(command):
        assert command[0] == "EVAL"
        return -1

    monkeypatch.setattr(oauth, "_redis", deleted_redis)
    principal = "browser:deleted-account"
    with pytest.raises(oauth.OAuthError) as error:
        await oauth._set_principal(
            "ig:refresh:" + "f" * 64,
            {"principal": principal, "client_id": "client-a", "resource": oauth.RESOURCE},
            oauth.REFRESH_TTL, principal,
        )
    assert error.value.error == "invalid_grant"


@pytest.mark.asyncio
async def test_authorize_rejects_tombstoned_browser_before_creating_auth_request(monkeypatch):
    monkeypatch.setenv("RUNFUEL_BASE_URL", "https://runfuel.example")
    from runfuel.auth import oauth
    importlib.reload(oauth)

    async def client_record(key):
        return {"client_name": "Test client", "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"]}

    async def deleted(principal):
        raise oauth.OAuthError("invalid_grant", 400, "deleted")

    writes = []
    async def save(key, value, ttl, principal):
        writes.append(key)

    monkeypatch.setattr(oauth, "_get", client_record)
    monkeypatch.setattr(oauth, "_assert_principal_active", deleted)
    monkeypatch.setattr(oauth, "_set_principal", save)

    query = (
        "client_id=client-a&redirect_uri=https%3A%2F%2Fclaude.ai%2Fapi%2Fmcp%2Fauth_callback"
        "&response_type=code&resource=https%3A%2F%2Frunfuel.example"
        "&code_challenge=challenge&code_challenge_method=S256"
    ).encode()
    request = Request({
        "type": "http", "method": "GET", "path": "/authorize", "raw_path": b"/authorize",
        "query_string": query,
        "headers": [(b"cookie", b"rf_browser_id=" + b"b" * 32)],
        "scheme": "https", "server": ("runfuel.example", 443),
        "client": ("127.0.0.1", 12345), "http_version": "1.1",
    })

    response = await oauth.authorize(request)
    assert response.status_code == 400
    assert writes == []


@pytest.mark.asyncio
async def test_login_rejects_tombstoned_principal_before_consuming_auth_request(monkeypatch):
    monkeypatch.setenv("RUNFUEL_BASE_URL", "https://runfuel.example")
    monkeypatch.setenv("RUNFUEL_OAUTH_PASSWORD", "test-password")
    from runfuel.auth import oauth
    importlib.reload(oauth)

    async def allow_login(_request):
        return True

    async def get_record(key):
        return {
            "principal": "browser:deleted-account",
            "client_id": "client-a",
            "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
            "state": "state",
        }

    async def deleted(principal):
        raise oauth.OAuthError("invalid_grant", 400, "deleted")

    consumed = []
    async def consume(key):
        consumed.append(key)
        return None

    monkeypatch.setattr(oauth, "_allow_login_attempt", allow_login)
    monkeypatch.setattr(oauth, "_get", get_record)
    monkeypatch.setattr(oauth, "_assert_principal_active", deleted)
    monkeypatch.setattr(oauth, "_getdel", consume)

    body = b"password=test-password&nonce=auth-nonce"
    sent = False
    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    request = Request({
        "type": "http", "method": "POST", "path": "/login", "raw_path": b"/login",
        "query_string": b"", "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
        "scheme": "https", "server": ("runfuel.example", 443),
        "client": ("127.0.0.1", 12345), "http_version": "1.1",
    }, receive)

    response = await oauth.login(request)
    assert response.status_code == 400
    assert consumed == []
