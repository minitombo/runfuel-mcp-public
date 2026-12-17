import pytest

from runfuel import server


class FakeVault:
    def __init__(self, permissions, enabled=True):
        self.permissions = permissions
        self.enabled = enabled

    async def get_permissions(self, principal, provider):
        return self.permissions[provider]

    async def get_nutrition_bridge_enabled(self, principal):
        return self.enabled


class FakeMFP:
    def __init__(self, method="native", connected=True):
        self.method = method
        self.connected = connected

    async def status(self, principal):
        return {
            "connected": self.connected,
            "method": self.method,
            "expires_at": 1234567890,
            "cookie_mode_read_only": self.method == "cookie",
        }


class FakeGarmin:
    async def status(self, principal):
        return {"connected": True, "mfa_pending": False, "region": "international"}


@pytest.mark.asyncio
async def test_connection_status_reports_bridge_ready_without_secrets(monkeypatch):
    permissions = {
        "myfitnesspal": {"read_enabled": True, "write_enabled": False},
        "garmin": {"read_enabled": True, "write_enabled": True},
    }
    vault = FakeVault(permissions)
    monkeypatch.setattr(server, "_services", lambda: (vault, FakeMFP(), FakeGarmin()))
    monkeypatch.setattr(server, "get_principal", lambda: "principal-1")

    result = await server.runfuel_connection_status()

    assert result["myfitnesspal"]["method"] == "native"
    assert result["garmin"]["connected"] is True
    assert result["nutrition_bridge"]["enabled"] is True
    assert result["nutrition_bridge"]["ready_for_preview"] is True
    assert result["nutrition_bridge"]["ready_for_sync"] is True
    assert "password" not in str(result).lower()
    assert "access_token" not in str(result).lower()


@pytest.mark.asyncio
async def test_connection_status_requires_native_mfp_for_bridge(monkeypatch):
    permissions = {
        "myfitnesspal": {"read_enabled": True, "write_enabled": False},
        "garmin": {"read_enabled": True, "write_enabled": True},
    }
    vault = FakeVault(permissions)
    monkeypatch.setattr(server, "_services", lambda: (vault, FakeMFP(method="cookie"), FakeGarmin()))
    monkeypatch.setattr(server, "get_principal", lambda: "principal-1")

    result = await server.runfuel_connection_status()

    assert result["myfitnesspal"]["cookie_mode_read_only"] is True
    assert result["nutrition_bridge"]["ready_for_sync"] is False
    assert result["nutrition_bridge"]["requirements"]["native_myfitnesspal_sign_in"] is False


@pytest.mark.asyncio
async def test_connection_status_requires_garmin_write_permission(monkeypatch):
    permissions = {
        "myfitnesspal": {"read_enabled": True, "write_enabled": False},
        "garmin": {"read_enabled": True, "write_enabled": False},
    }
    vault = FakeVault(permissions)
    monkeypatch.setattr(server, "_services", lambda: (vault, FakeMFP(), FakeGarmin()))
    monkeypatch.setattr(server, "get_principal", lambda: "principal-1")

    result = await server.runfuel_connection_status()

    assert result["nutrition_bridge"]["ready_for_sync"] is False
    assert result["nutrition_bridge"]["requirements"]["garmin_write_enabled"] is False


@pytest.mark.asyncio
async def test_connection_status_does_not_treat_disconnected_native_mfp_as_ready(monkeypatch):
    permissions = {
        "myfitnesspal": {"read_enabled": True, "write_enabled": False},
        "garmin": {"read_enabled": True, "write_enabled": True},
    }
    vault = FakeVault(permissions)
    monkeypatch.setattr(server, "_services", lambda: (vault, FakeMFP(method="native", connected=False), FakeGarmin()))
    monkeypatch.setattr(server, "get_principal", lambda: "principal-1")

    result = await server.runfuel_connection_status()

    assert result["nutrition_bridge"]["ready_for_preview"] is False
    assert result["nutrition_bridge"]["ready_for_sync"] is False
