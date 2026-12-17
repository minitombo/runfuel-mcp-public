import asyncio
import base64
import hashlib
import json
import os
import re
import unittest
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, urlencode
from starlette.datastructures import QueryParams

from api import oauth_auth


class OAuthWriteScopeTests(unittest.TestCase):
    def setUp(self):
        self.store = {}
        self.counters = {}
        self.original_password = os.environ.get("RUNFUEL_OAUTH_PASSWORD")
        os.environ["RUNFUEL_OAUTH_PASSWORD"] = "unit-test-only-password"

        async def redis(command):
            op = command[0].upper()
            if op == "SET":
                self.store[command[1]] = command[2]
                return "OK"
            if op == "GET":
                return self.store.get(command[1])
            if op == "EXISTS":
                return int(command[1] in self.store)
            if op == "GETDEL":
                return self.store.pop(command[1], None)
            if op == "INCR":
                key = command[1]
                self.counters[key] = self.counters.get(key, 0) + 1
                return self.counters[key]
            if op == "EXPIRE":
                return 1
            if op == "EVAL":
                if "SADD" in command[1] and "SET" in command[1]:
                    if command[3] in self.store: return -1
                    self.store[command[4]] = command[6]
                    return 1
                return 1
            raise AssertionError(op)

        self.patcher = mock.patch.object(oauth_auth, "_redis", side_effect=redis)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        if self.original_password is None:
            os.environ.pop("RUNFUEL_OAUTH_PASSWORD", None)
        else:
            os.environ["RUNFUEL_OAUTH_PASSWORD"] = self.original_password

    def _authorize(self):
        redirect = "https://claude.ai/api/mcp/auth_callback"
        registration = SimpleNamespace(json=mock.AsyncMock(return_value={
            "client_name": "Claude", "redirect_uris": [redirect],
            "token_endpoint_auth_method": "none",
        }))
        registered = asyncio.run(oauth_auth.register(registration))
        client_id = json.loads(registered.body)["client_id"]
        verifier = "w" * 43
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        request = SimpleNamespace(query_params=QueryParams({
            "client_id": client_id, "redirect_uri": redirect, "response_type": "code",
            "code_challenge": challenge, "code_challenge_method": "S256",
            "scope": "runfuel:read runfuel:write", "resource": oauth_auth.RESOURCE,
        }))
        response = asyncio.run(oauth_auth.authorize(request))
        nonce = re.search(r'name="nonce" value="([^"]+)"', response.body.decode()).group(1)
        return redirect, client_id, verifier, nonce, response

    def test_write_scope_requires_explicit_checkbox_and_is_preserved_on_refresh(self):
        redirect, client_id, verifier, nonce, page = self._authorize()
        self.assertIn(b"allow_write", page.body)
        self.assertIn(b"explicitly allow", page.body.lower())
        self.assertNotIn(b'name="allow_write" value="1" required', page.body)
        login_request = SimpleNamespace(
            headers={"x-forwarded-for": "192.0.2.201"},
            body=mock.AsyncMock(return_value=urlencode({
                "nonce": nonce, "password": "unit-test-only-password", "allow_write": "1",
            }).encode()),
        )
        login = asyncio.run(oauth_auth.login(login_request))
        self.assertEqual(login.status_code, 200)
        callback_href = re.search(r'<a href="([^"]+)"', login.body.decode()).group(1)
        code = parse_qs(callback_href.split("?", 1)[1])["code"][0]
        exchange = SimpleNamespace(body=mock.AsyncMock(return_value=urlencode({
            "grant_type": "authorization_code", "client_id": client_id,
            "redirect_uri": redirect, "code": code, "code_verifier": verifier,
            "resource": oauth_auth.RESOURCE,
        }).encode()))
        token_response = asyncio.run(oauth_auth.token(exchange))
        tokens = json.loads(token_response.body)
        self.assertEqual(tokens["scope"], "runfuel:read runfuel:write")
        context = asyncio.run(oauth_auth.get_access_context(tokens["access_token"]))
        self.assertIn("runfuel:write", context["scopes"])
        refresh = SimpleNamespace(body=mock.AsyncMock(return_value=urlencode({
            "grant_type": "refresh_token", "client_id": client_id,
            "refresh_token": tokens["refresh_token"], "resource": oauth_auth.RESOURCE,
        }).encode()))
        refreshed = json.loads(asyncio.run(oauth_auth.token(refresh)).body)
        self.assertEqual(refreshed["scope"], "runfuel:read runfuel:write")
        self.assertIn("runfuel:write", asyncio.run(oauth_auth.get_access_context(refreshed["access_token"]))["scopes"])

    def test_oauth_metadata_advertises_read_and_write_scopes(self):
        authorization = json.loads(asyncio.run(oauth_auth.metadata(None)).body)
        resource = json.loads(asyncio.run(oauth_auth.protected_resource(None)).body)
        self.assertIn("runfuel:read", authorization["scopes_supported"])
        self.assertIn("runfuel:write", authorization["scopes_supported"])
        self.assertIn("runfuel:read", resource["scopes_supported"])
        self.assertIn("runfuel:write", resource["scopes_supported"])

    def test_user_can_decline_write_and_still_authorize_read_only(self):
        redirect, client_id, verifier, nonce, _ = self._authorize()
        login_request = SimpleNamespace(
            headers={"x-forwarded-for": "192.0.2.202"},
            body=mock.AsyncMock(return_value=urlencode({
                "nonce": nonce, "password": "unit-test-only-password",
            }).encode()),
        )
        response = asyncio.run(oauth_auth.login(login_request))
        self.assertEqual(response.status_code, 200, response.body)
        callback_href = re.search(r'<a href="([^"]+)"', response.body.decode()).group(1)
        code = parse_qs(callback_href.split("?", 1)[1])["code"][0]
        exchange = SimpleNamespace(body=mock.AsyncMock(return_value=urlencode({
            "grant_type": "authorization_code", "client_id": client_id,
            "redirect_uri": redirect, "code": code, "code_verifier": verifier,
            "resource": oauth_auth.RESOURCE,
        }).encode()))
        tokens = json.loads(asyncio.run(oauth_auth.token(exchange)).body)
        self.assertEqual(tokens["scope"], "runfuel:read")
        context = asyncio.run(oauth_auth.get_access_context(tokens["access_token"]))
        self.assertEqual(context["scopes"], ["runfuel:read"])


if __name__ == "__main__":
    unittest.main()
