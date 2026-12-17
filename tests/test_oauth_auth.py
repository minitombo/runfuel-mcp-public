import os
os.environ.setdefault("RUNFUEL_BASE_URL", "https://runfuel-test.example")

import asyncio
import base64
import hashlib
import html
import json
import os
import re
import unittest
from unittest import mock
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode

from starlette.datastructures import QueryParams
from api import oauth_auth

class OAuthFlowTests(unittest.TestCase):
    def setUp(self):
        self.store = {}
        self.counters = {}
        self.original_password = os.environ.get('RUNFUEL_OAUTH_PASSWORD')
        os.environ['RUNFUEL_OAUTH_PASSWORD'] = 'unit-test-only-password'
        async def fake_redis(command):
            op = command[0].upper()
            if op == 'SET':
                self.store[command[1]] = command[2]; return 'OK'
            if op == 'GET': return self.store.get(command[1])
            if op == 'EXISTS': return int(command[1] in self.store)
            if op == 'GETDEL': return self.store.pop(command[1], None)
            if op == 'DEL': return 1 if self.store.pop(command[1], None) is not None else 0
            if op == 'INCR':
                key = command[1]
                self.counters[key] = self.counters.get(key, 0) + 1
                return self.counters[key]
            if op == 'EXPIRE': return 1
            if op == 'EVAL':
                if 'SADD' in command[1] and 'SET' in command[1]:
                    if command[3] in self.store: return -1
                    self.store[command[4]] = command[6]
                    return 1
                key = command[3]; self.counters[key] = self.counters.get(key, 0) + 1; return self.counters[key]
            raise AssertionError(f'Unexpected Redis command: {op}')
        self.redis_patcher = mock.patch.object(oauth_auth, '_redis', side_effect=fake_redis)
        self.redis_patcher.start()
    def tearDown(self):
        self.redis_patcher.stop()
        if self.original_password is None: os.environ.pop('RUNFUEL_OAUTH_PASSWORD', None)
        else: os.environ['RUNFUEL_OAUTH_PASSWORD'] = self.original_password
    def test_preview_uses_stable_branch_url_over_production_base_url(self):
        resolved = oauth_auth._resolve_base_url({
            "VERCEL_ENV": "preview",
            "VERCEL_BRANCH_URL": "runfuel-mcp-git-feature-runfuel-full-read-write-mcp-health.vercel.app",
            "RUNFUEL_BASE_URL": "https://runfuel-example.vercel.app",
            "VERCEL_URL": "runfuel-deployment-specific.vercel.app",
        })
        self.assertEqual(
            resolved,
            "https://runfuel-mcp-git-feature-runfuel-full-read-write-mcp-health.vercel.app",
        )

    def test_production_keeps_configured_canonical_base_url(self):
        resolved = oauth_auth._resolve_base_url({
            "VERCEL_ENV": "production",
            "RUNFUEL_BASE_URL": "https://runfuel-example.vercel.app",
            "VERCEL_BRANCH_URL": "should-not-be-used.vercel.app",
        })
        self.assertEqual(resolved, "https://runfuel-example.vercel.app")

    def test_preview_fails_closed_without_branch_url(self):
        with self.assertRaisesRegex(RuntimeError, "VERCEL_BRANCH_URL"):
            oauth_auth._resolve_base_url({
                "VERCEL_ENV": "preview",
                "RUNFUEL_BASE_URL": "https://runfuel-example.vercel.app",
            })

    def test_metadata_advertises_pkce_and_dynamic_registration(self):
        response = asyncio.run(oauth_auth.metadata(None)); data = json.loads(response.body)
        self.assertEqual(response.status_code, 200); self.assertEqual(data['issuer'], oauth_auth.BASE_URL)
        self.assertIn('S256', data['code_challenge_methods_supported'])
        self.assertIn('authorization_code', data['grant_types_supported'])
    def test_registration_rejects_untrusted_redirect(self):
        request = SimpleNamespace(json=mock.AsyncMock(return_value={'redirect_uris':['https://attacker.example/callback'],'token_endpoint_auth_method':'none'}))
        response = asyncio.run(oauth_auth.register(request))
        self.assertEqual(response.status_code, 400); self.assertIn(b'invalid_client_metadata', response.body)
    def test_registration_accepts_only_the_official_android_callback(self):
        callback = oauth_auth.ANDROID_CALLBACK
        request = SimpleNamespace(json=mock.AsyncMock(return_value={
            'client_name': 'RunFuel Android',
            'redirect_uris': [callback],
            'token_endpoint_auth_method': 'none',
        }))
        response = asyncio.run(oauth_auth.register(request))
        self.assertEqual(response.status_code, 201)
        registered = json.loads(response.body)
        self.assertEqual(registered['redirect_uris'], [callback])
        self.assertEqual(registered['client_name'], 'RunFuel Android')

    def test_login_rate_limit_is_enforced(self):
        request = SimpleNamespace(headers={'x-forwarded-for':'192.0.2.123'}, body=mock.AsyncMock(return_value=urlencode({'nonce':'unused','password':'wrong-password'}).encode()))
        responses = [asyncio.run(oauth_auth.login(request)) for _ in range(oauth_auth.LOGIN_RATE_LIMIT + 1)]
        self.assertTrue(all(r.status_code == 401 for r in responses[:oauth_auth.LOGIN_RATE_LIMIT]))
        self.assertEqual(responses[-1].status_code, 429)
        self.assertEqual(responses[-1].headers['Retry-After'], str(oauth_auth.LOGIN_RATE_WINDOW))
    def test_complete_pkce_login_token_and_refresh_flow(self):
        redirect_uri = 'https://claude.ai/api/mcp/auth_callback'
        registration = SimpleNamespace(json=mock.AsyncMock(return_value={'client_name':'Claude','redirect_uris':[redirect_uri],'token_endpoint_auth_method':'none'}))
        registered = asyncio.run(oauth_auth.register(registration)); self.assertEqual(registered.status_code, 201)
        client_id = json.loads(registered.body)['client_id']; verifier = 'a' * 43
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
        auth_request = SimpleNamespace(query_params=QueryParams({'client_id':client_id,'redirect_uri':redirect_uri,'response_type':'code','code_challenge':challenge,'code_challenge_method':'S256','state':'test-state','scope':'runfuel:read','resource':oauth_auth.RESOURCE}))
        authorized = asyncio.run(oauth_auth.authorize(auth_request)); self.assertEqual(authorized.status_code, 200)
        nonce = re.search(r'name="nonce" value="([^"]+)"', authorized.body.decode()).group(1)
        login_request = SimpleNamespace(headers={'x-forwarded-for':'192.0.2.10'}, body=mock.AsyncMock(return_value=urlencode({'nonce':nonce,'password':'unit-test-only-password'}).encode()))
        login = asyncio.run(oauth_auth.login(login_request)); self.assertEqual(login.status_code, 200)
        callback_href = html.unescape(re.search(r'<a href="([^"]+)"', login.body.decode()).group(1))
        callback = parse_qs(callback_href.split('?',1)[1]); self.assertEqual(callback['state'], ['test-state'])
        self.assertIn(b"window.location.replace", login.body)
        self.assertIn(b"Continue to Claude", login.body)
        self.assertEqual(login.headers["cache-control"], "no-store")
        exchange = SimpleNamespace(body=mock.AsyncMock(return_value=urlencode({'grant_type':'authorization_code','client_id':client_id,'redirect_uri':redirect_uri,'code':callback['code'][0],'code_verifier':verifier,'resource':oauth_auth.RESOURCE}).encode()))
        token = asyncio.run(oauth_auth.token(exchange)); self.assertEqual(token.status_code, 200); tokens = json.loads(token.body)
        self.assertTrue(asyncio.run(oauth_auth.validate_access_token(tokens['access_token'])))
        principal = asyncio.run(oauth_auth.get_access_principal(tokens['access_token']))
        self.assertTrue(principal)
        self.assertNotEqual(principal, "owner")
        refresh = SimpleNamespace(body=mock.AsyncMock(return_value=urlencode({'grant_type':'refresh_token','client_id':client_id,'refresh_token':tokens['refresh_token'],'resource':oauth_auth.RESOURCE}).encode()))
        refreshed = asyncio.run(oauth_auth.token(refresh)); self.assertEqual(refreshed.status_code, 200); new_tokens = json.loads(refreshed.body)
        self.assertNotEqual(tokens['refresh_token'], new_tokens['refresh_token'])
        self.assertEqual(
            asyncio.run(oauth_auth.get_access_principal(new_tokens['access_token'])),
            principal,
        )
        replay = SimpleNamespace(body=mock.AsyncMock(return_value=urlencode({'grant_type':'refresh_token','client_id':client_id,'refresh_token':tokens['refresh_token'],'resource':oauth_auth.RESOURCE}).encode()))
        replay_response = asyncio.run(oauth_auth.token(replay)); self.assertEqual(replay_response.status_code, 400)
        self.assertIn(b'invalid_grant', replay_response.body)

    def test_separate_oauth_authorizations_receive_distinct_user_principals(self):
        redirect_uri = "https://claude.ai/api/mcp/auth_callback"
        registration = SimpleNamespace(json=mock.AsyncMock(return_value={
            "client_name": "Claude", "redirect_uris": [redirect_uri],
            "token_endpoint_auth_method": "none",
        }))
        registered = asyncio.run(oauth_auth.register(registration))
        client_id = json.loads(registered.body)["client_id"]
        verifier = "b" * 43
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()
        ).rstrip(b"=").decode()
        principals = []
        for state in ("first", "second"):
            auth_request = SimpleNamespace(query_params=QueryParams({
                "client_id": client_id, "redirect_uri": redirect_uri,
                "response_type": "code", "code_challenge": challenge,
                "code_challenge_method": "S256", "state": state,
                "scope": "runfuel:read", "resource": oauth_auth.RESOURCE,
            }))
            authorized = asyncio.run(oauth_auth.authorize(auth_request))
            nonce = re.search(
                r'name="nonce" value="([^"]+)"', authorized.body.decode()
            ).group(1)
            login_request = SimpleNamespace(
                headers={"x-forwarded-for": "192.0.2.44"},
                body=mock.AsyncMock(return_value=urlencode({
                    "nonce": nonce, "password": "unit-test-only-password",
                }).encode()),
            )
            login = asyncio.run(oauth_auth.login(login_request))
            callback_href = html.unescape(re.search(r'<a href="([^"]+)"', login.body.decode()).group(1))
            code = parse_qs(callback_href.split("?", 1)[1])["code"][0]
            exchange = SimpleNamespace(body=mock.AsyncMock(return_value=urlencode({
                "grant_type": "authorization_code", "client_id": client_id,
                "redirect_uri": redirect_uri, "code": code,
                "code_verifier": verifier, "resource": oauth_auth.RESOURCE,
            }).encode()))
            token = asyncio.run(oauth_auth.token(exchange))
            tokens = json.loads(token.body)
            principals.append(asyncio.run(
                oauth_auth.get_access_principal(tokens["access_token"])
            ))
        self.assertTrue(all(principals))
        self.assertNotEqual(principals[0], principals[1])

    def test_deleted_principal_revokes_existing_access_token(self):
        access = "pre-deletion-access-token"
        principal = "browser:deleted-account"
        self.store[f"rf:access:{oauth_auth._hash(access)}"] = json.dumps({
            "principal": principal, "client_id": "client",
            "resource": oauth_auth.RESOURCE, "scope": "runfuel:read",
        })
        self.store[f"rf:principal-deleted:v1:{oauth_auth._hash(principal)}"] = json.dumps({
            "principal_hash": oauth_auth._hash(principal), "state": "deleted",
        })
        self.assertIsNone(asyncio.run(oauth_auth.get_access_context(access)))
        self.assertFalse(asyncio.run(oauth_auth.validate_access_token(access)))

    def test_login_rejects_wrong_password(self):
        request = SimpleNamespace(headers={'x-forwarded-for':'192.0.2.55'}, body=mock.AsyncMock(return_value=urlencode({'nonce':'unused','password':'wrong-password'}).encode()))
        response = asyncio.run(oauth_auth.login(request)); self.assertEqual(response.status_code, 401)


    def test_browser_identity_survives_oauth_reauthorization(self):
        redirect_uri = "https://claude.ai/api/mcp/auth_callback"
        registration = SimpleNamespace(json=mock.AsyncMock(return_value={
            "client_name": "Claude", "redirect_uris": [redirect_uri],
            "token_endpoint_auth_method": "none",
        }))
        registered = asyncio.run(oauth_auth.register(registration))
        client_id = json.loads(registered.body)["client_id"]
        verifier = "c" * 43
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()
        ).rstrip(b"=").decode()

        def authorize_with(cookies):
            request = SimpleNamespace(
                cookies=cookies,
                query_params=QueryParams({
                    "client_id": client_id, "redirect_uri": redirect_uri,
                    "response_type": "code", "code_challenge": challenge,
                    "code_challenge_method": "S256", "state": "stable",
                    "scope": "runfuel:read", "resource": oauth_auth.RESOURCE,
                }),
            )
            return asyncio.run(oauth_auth.authorize(request))

        first = authorize_with({})
        self.assertEqual(first.status_code, 200)
        cookie_header = first.headers["set-cookie"]
        browser_id = re.search(r"rf_browser_id=([^;]+)", cookie_header).group(1)
        first_nonce = re.search(r'name="nonce" value="([^"]+)"', first.body.decode()).group(1)
        first_request = json.loads(self.store[f"rf:authreq:{first_nonce}"])

        second = authorize_with({"rf_browser_id": browser_id})
        second_nonce = re.search(r'name="nonce" value="([^"]+)"', second.body.decode()).group(1)
        second_request = json.loads(self.store[f"rf:authreq:{second_nonce}"])

        self.assertEqual(first_request["principal"], second_request["principal"])
        self.assertIn("HttpOnly", cookie_header)
        self.assertIn("Secure", cookie_header)
        self.assertIn("SameSite=lax", cookie_header)


    def test_oauth_setup_can_connect_mfp_before_redirecting_to_claude(self):
        from api import mfp_native_auth, mfp_native_vault
        nonce = "oauth-test-nonce"
        auth_request = {
            "client_id": "claude-client",
            "client_name": "Claude",
            "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
            "state": "mfp-setup",
            "code_challenge": "challenge",
            "resource": oauth_auth.RESOURCE,
            "scope": "runfuel:read",
            "created": 1,
            "principal": "browser:stable-principal",
        }
        self.store[f"rf:authreq:{nonce}"] = json.dumps(auth_request)
        body = urlencode({
            "nonce": nonce,
            "password": "unit-test-only-password",
            "mfp_username": "person@example.test",
            "mfp_password": "mfp-private-password",
        }).encode()
        request = SimpleNamespace(
            headers={"x-forwarded-for": "192.0.2.77"},
            body=mock.AsyncMock(return_value=body),
        )
        mfp_record = {
            "access_token": "access-test",
            "refresh_token": "refresh-test",
            "expires_at": 1900000000,
            "domain_user_id": "mfp-user",
        }
        with (
            mock.patch.dict(os.environ, {"MFP_AUTH_MODE": "native"}),
            mock.patch.object(mfp_native_auth, "login", new=mock.AsyncMock(return_value=mfp_record)) as mfp_login,
            mock.patch.object(mfp_native_vault, "save_token_record", new=mock.AsyncMock()) as save_record,
        ):
            response = asyncio.run(oauth_auth.login(request))
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Continue to Claude", response.body)
        mfp_login.assert_awaited_once_with("person@example.test", "mfp-private-password")
        save_record.assert_awaited_once_with("browser:stable-principal", mfp_record)
        self.assertNotIn(b"mfp-private-password", response.body)
        self.assertNotIn(f"rf:authreq:{nonce}", self.store)



    def test_oauth_setup_page_offers_garmin_and_mfp_together(self):
        redirect_uri = "https://claude.ai/api/mcp/auth_callback"
        registration = SimpleNamespace(json=mock.AsyncMock(return_value={
            "client_name": "Claude", "redirect_uris": [redirect_uri],
            "token_endpoint_auth_method": "none",
        }))
        registered = asyncio.run(oauth_auth.register(registration))
        client_id = json.loads(registered.body)["client_id"]
        request = SimpleNamespace(
            cookies={},
            query_params=QueryParams({
                "client_id": client_id, "redirect_uri": redirect_uri,
                "response_type": "code", "code_challenge": "challenge",
                "code_challenge_method": "S256", "state": "setup",
                "scope": "runfuel:read", "resource": oauth_auth.RESOURCE,
            }),
        )
        response = asyncio.run(oauth_auth.authorize(request))
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'name="garmin_email"', response.body)
        self.assertIn(b'name="garmin_password"', response.body)
        self.assertIn(b'name="mfp_username"', response.body)
        self.assertIn(b'name="mfp_password"', response.body)
        self.assertIn(b"main setup", response.body)
        self.assertIn(b"Signing in securely", response.body)

    def test_oauth_setup_completes_garmin_login_without_chat_flow(self):
        nonce = "garmin-setup-test-nonce"
        auth_request = {
            "client_id": "claude-client",
            "client_name": "Claude",
            "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
            "state": "garmin-setup",
            "code_challenge": "challenge",
            "resource": oauth_auth.RESOURCE,
            "scope": "runfuel:read",
            "created": 1,
            "principal": "browser:stable-principal",
        }
        self.store[f"rf:authreq:{nonce}"] = json.dumps(auth_request)
        body = urlencode({
            "nonce": nonce, "password": "unit-test-only-password",
            "garmin_email": "runner@example.test",
            "garmin_password": "garmin-private-password",
        }).encode()
        request = SimpleNamespace(
            headers={"x-forwarded-for": "192.0.2.78"},
            body=mock.AsyncMock(return_value=body),
        )
        garmin = mock.AsyncMock()
        garmin.connect.return_value = {"connected": True, "mfa_required": False}
        with (
            mock.patch("api.full_read_write.get_services", return_value=(None, garmin, None, None)),
            mock.patch("api.integration_settings.set_garmin_auth_mode", new=mock.AsyncMock()) as set_mode,
        ):
            response = asyncio.run(oauth_auth.login(request))
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Continue to Claude", response.body)
        garmin.connect.assert_awaited_once_with(
            "browser:stable-principal", email="runner@example.test",
            password="garmin-private-password",
        )
        set_mode.assert_awaited_once_with("garmin_connect")
        self.assertNotIn(b"garmin-private-password", response.body)

    def test_garmin_mfa_stays_in_setup_browser_and_preserves_write_consent(self):
        nonce = "garmin-mfa-test-nonce"
        auth_request = {
            "client_id": "claude-client",
            "client_name": "Claude",
            "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
            "state": "garmin-mfa",
            "code_challenge": "challenge",
            "resource": oauth_auth.RESOURCE,
            "scope": "runfuel:read runfuel:write",
            "created": 1,
            "principal": "browser:stable-principal",
        }
        self.store[f"rf:authreq:{nonce}"] = json.dumps(auth_request)
        garmin = mock.AsyncMock()
        garmin.connect.side_effect = [
            {"connected": False, "mfa_required": True},
            {"connected": True, "mfa_required": False},
        ]
        def request_for(values, ip):
            return SimpleNamespace(
                headers={"x-forwarded-for": ip},
                body=mock.AsyncMock(return_value=urlencode(values).encode()),
            )
        with (
            mock.patch("api.full_read_write.get_services", return_value=(None, garmin, None, None)),
            mock.patch("api.integration_settings.set_garmin_auth_mode", new=mock.AsyncMock()) as set_mode,
        ):
            first = asyncio.run(oauth_auth.login(request_for({
                "nonce": nonce, "password": "unit-test-only-password",
                "allow_write": "1", "garmin_email": "runner@example.test",
                "garmin_password": "garmin-private-password",
            }, "192.0.2.79")))
            self.assertEqual(first.status_code, 200)
            self.assertIn(b'name="garmin_mfa_code"', first.body)
            self.assertIn(b'name="allow_write" value="1"', first.body)
            self.assertNotIn(b"garmin-private-password", first.body)
            second = asyncio.run(oauth_auth.login(request_for({
                "nonce": nonce, "password": "unit-test-only-password",
                "allow_write": "1", "garmin_mfa_code": "123456",
            }, "192.0.2.80")))
        self.assertEqual(second.status_code, 200)
        self.assertIn(b"Continue to Claude", second.body)
        self.assertEqual(garmin.connect.await_count, 2)
        self.assertEqual(
            garmin.connect.await_args_list[1].kwargs,
            {"mfa_code": "123456"},
        )
        set_mode.assert_awaited_once_with("garmin_connect")
        callback_href = re.search(r'<a href="([^"]+)"', second.body.decode()).group(1)
        code = parse_qs(callback_href.split("?", 1)[1])["code"][0]
        saved = json.loads(self.store[f"rf:code:{oauth_auth._hash(code)}"])
        self.assertEqual(saved["scope"], "runfuel:read runfuel:write")


    def test_consumed_oauth_record_is_pruned_from_account_registry(self):
        from api import account_deletion
        key = "rf:authreq:" + ("a" * 32)
        record = {"principal": "browser:stable-principal"}
        unregister = mock.AsyncMock()
        async def redis(command):
            self.assertEqual(command, ["GETDEL", key])
            return json.dumps(record)
        with (
            mock.patch.object(oauth_auth, "_redis", side_effect=redis),
            mock.patch.object(account_deletion, "unregister_principal_key", new=unregister),
        ):
            consumed = asyncio.run(oauth_auth._getdel(key))
        self.assertEqual(consumed, record)
        unregister.assert_awaited_once_with(record["principal"], key)

    def test_consumed_oauth_record_survives_registry_prune_failure(self):
        from api import account_deletion
        key = "rf:refresh:" + ("b" * 64)
        record = {"principal": "browser:stable-principal"}
        async def redis(command):
            self.assertEqual(command, ["GETDEL", key])
            return json.dumps(record)
        with (
            mock.patch.object(oauth_auth, "_redis", side_effect=redis),
            mock.patch.object(
                account_deletion, "unregister_principal_key",
                new=mock.AsyncMock(side_effect=RuntimeError("Redis unavailable")),
            ),
        ):
            consumed = asyncio.run(oauth_auth._getdel(key))
        self.assertEqual(consumed, record)

    def test_consumed_legacy_record_without_principal_skips_registry_prune(self):
        from api import account_deletion
        key = "rf:code:" + ("c" * 64)
        async def redis(command):
            return json.dumps({"client_id": "legacy-client"})
        unregister = mock.AsyncMock()
        with (
            mock.patch.object(oauth_auth, "_redis", side_effect=redis),
            mock.patch.object(account_deletion, "unregister_principal_key", new=unregister),
        ):
            consumed = asyncio.run(oauth_auth._getdel(key))
        self.assertEqual(consumed, {"client_id": "legacy-client"})
        unregister.assert_not_awaited()


if __name__ == '__main__': unittest.main()
