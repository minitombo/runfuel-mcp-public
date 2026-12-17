from contextlib import asynccontextmanager

import pytest

from runfuel.providers.garmin import auth as garmin_auth


class FakeVault:
    def __init__(self):
        self.pending = None
        self.session = None

    @asynccontextmanager
    async def refresh_lock(self, *args, **kwargs):
        yield

    async def save_pending_auth(self, principal, provider, record, ttl_seconds):
        self.pending = record

    async def get_pending_auth(self, principal, provider):
        return self.pending

    async def delete_pending_auth(self, principal, provider):
        self.pending = None

    async def save_session(self, principal, provider, record):
        self.session = record


class FakeGarmin:
    instances = []
    def __init__(self, email=None, password=None, is_cn=False, return_on_mfa=False):
        self.email = email
        self.password = password
        self.is_cn = is_cn
        self.return_on_mfa = return_on_mfa
        self.resumed = None
        FakeGarmin.instances.append(self)

    def login(self):
        return "needs_mfa", {"cookies": {"session": "sensitive-cookie"}}

    def resume_login(self, client_state, code):
        self.resumed = (client_state, code)


@pytest.mark.asyncio
async def test_garmin_mfa_state_is_saved_and_resumed_without_resending_password(monkeypatch):
    vault = FakeVault()
    FakeGarmin.instances.clear()
    monkeypatch.setattr(garmin_auth, "Garmin", FakeGarmin)
    monkeypatch.setattr(garmin_auth, "_archive_tokens", lambda client: "encrypted-token-archive")
    service = garmin_auth.GarminService(vault)

    first = await service.connect("principal-a", "runner@example.com", "not-persisted")
    assert first["mfa_required"] is True
    assert vault.pending["client_state"]["cookies"]["session"] == "sensitive-cookie"
    assert vault.session is None

    second = await service.connect("principal-a", mfa_code="123456")
    assert second == {"connected": True, "mfa_required": False}
    assert FakeGarmin.instances[-1].resumed == (
        {"cookies": {"session": "sensitive-cookie"}}, "123456",
    )
    assert vault.session["token_archive"] == "encrypted-token-archive"
    assert vault.pending is None
