import json
import os
import time
import unittest
from urllib.parse import urlencode
from unittest import mock

os.environ.setdefault("RUNFUEL_BASE_URL", "https://runfuel-test.example")

from starlette.requests import Request

from api import account_deletion, account_deletion_routes


def make_request(method, path, *, cookie=None, headers=None, query=b"", body=b""):
    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    request_headers = list(headers or [])
    if cookie:
        request_headers.append((b"cookie", f"rf_browser_id={cookie}".encode()))
    if body:
        request_headers.append((b"content-length", str(len(body)).encode()))
    scope = {
        "type": "http", "method": method, "path": path,
        "headers": request_headers, "query_string": query,
        "server": ("runfuel-test.example", 443),
        "client": ("127.0.0.1", 1234), "scheme": "https",
    }
    return Request(scope, receive)


class AccountDeletionRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_page_requires_the_existing_browser_identity(self):
        request = make_request("GET", "/account/delete")
        response = await account_deletion_routes.delete_page(request)
        self.assertEqual(response.status_code, 401)
        self.assertIn(b"same browser", response.body)

    async def test_page_issues_a_short_lived_hashed_challenge(self):
        commands = []

        async def redis(command):
            commands.append(command)
            return None if command[0] == "GET" else "OK"

        request = make_request("GET", "/account/delete", cookie="b" * 48)
        with (
            mock.patch.object(account_deletion_routes.oauth_auth, "_redis", side_effect=redis),
            mock.patch.object(account_deletion_routes.oauth_auth, "_allow_login_attempt", new=mock.AsyncMock(return_value=True)),
        ):
            response = await account_deletion_routes.delete_page(request)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"DELETE MY RUNFUEL DATA", response.body)
        self.assertEqual(commands[0][0], "GET")
        self.assertEqual(commands[1][0], "SET")
        self.assertTrue(commands[1][1].startswith(account_deletion_routes.CHALLENGE_PREFIX))
        self.assertNotIn(b"b" * 48, commands[1][2].encode())
        self.assertEqual(commands[1][-2:], ["EX", str(account_deletion_routes.CHALLENGE_TTL_SECONDS)])

    async def test_page_rate_limits_challenge_issuance(self):
        request = make_request("GET", "/account/delete", cookie="b" * 48)
        with (
            mock.patch.object(
                account_deletion_routes.oauth_auth, "_allow_login_attempt",
                new=mock.AsyncMock(return_value=False),
            ) as limiter,
            mock.patch.object(
                account_deletion_routes.oauth_auth, "_redis",
                new=mock.AsyncMock(),
            ) as redis,
        ):
            response = await account_deletion_routes.delete_page(request)
        self.assertEqual(response.status_code, 429)
        limiter.assert_awaited_once_with(request)
        redis.assert_not_awaited()

    async def test_post_rejects_cross_origin_before_consuming_challenge(self):
        body = urlencode({
            "challenge": "c" * 48, "password": "secret",
            "confirmation": account_deletion_routes.CONFIRMATION_PHRASE,
        }).encode()
        request = make_request(
            "POST", "/account/delete", cookie="b" * 48,
            headers=[(b"content-type", b"application/x-www-form-urlencoded"),
                     (b"origin", b"https://attacker.example")],
            body=body,
        )
        with mock.patch.object(account_deletion_routes.account_deletion, "delete_registered_data", new=mock.AsyncMock()) as deletion:
            response = await account_deletion_routes.delete_submit(request)
        self.assertEqual(response.status_code, 403)
        deletion.assert_not_awaited()

    async def test_post_requires_matching_browser_challenge_password_and_phrase(self):
        browser_id = "b" * 48
        principal = "browser:" + __import__("hashlib").sha256(browser_id.encode()).hexdigest()
        challenge_record = json.dumps({
            "principal_hash": account_deletion.principal_hash(principal),
            "created_at": int(time.time()),
        })
        commands = []

        async def redis(command):
            commands.append(command)
            if command[0] == "GETDEL":
                return challenge_record
            return "OK"

        body = urlencode({
            "challenge": "c" * 48, "password": "runfuel-secret",
            "confirmation": account_deletion_routes.CONFIRMATION_PHRASE,
        }).encode()
        request = make_request(
            "POST", "/account/delete", cookie=browser_id,
            headers=[(b"content-type", b"application/x-www-form-urlencoded"),
                     (b"origin", b"https://runfuel-test.example")],
            body=body,
        )
        deletion = mock.AsyncMock(return_value={"status": "deleted"})
        with (
            mock.patch.object(account_deletion_routes.oauth_auth, "_redis", side_effect=redis),
            mock.patch.object(account_deletion_routes.oauth_auth, "_allow_login_attempt", new=mock.AsyncMock(return_value=True)),
            mock.patch.object(account_deletion_routes.account_deletion, "delete_registered_data", new=deletion),
            mock.patch.dict(os.environ, {"RUNFUEL_OAUTH_PASSWORD": "runfuel-secret"}),
        ):
            response = await account_deletion_routes.delete_submit(request)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"deletion complete", response.body)
        self.assertIn("rf_browser_id=", response.headers.get("set-cookie", ""))
        deletion.assert_awaited_once_with(principal, confirmed=True)
        self.assertEqual(commands[0][0], "GETDEL")

    async def test_wrong_password_or_confirmation_phrase_never_deletes(self):
        browser_id = "b" * 48
        principal = "browser:" + __import__("hashlib").sha256(browser_id.encode()).hexdigest()
        challenge_record = json.dumps({
            "principal_hash": account_deletion.principal_hash(principal),
            "created_at": int(time.time()),
        })

        async def redis(command):
            return challenge_record if command[0] == "GETDEL" else "OK"

        for supplied_password, phrase, expected_status in (
            ("wrong-password", account_deletion_routes.CONFIRMATION_PHRASE, 401),
            ("runfuel-secret", "DELETE EVERYTHING", 400),
        ):
            body = urlencode({
                "challenge": "c" * 48, "password": supplied_password,
                "confirmation": phrase,
            }).encode()
            request = make_request(
                "POST", "/account/delete", cookie=browser_id,
                headers=[(b"content-type", b"application/x-www-form-urlencoded"),
                         (b"origin", b"https://runfuel-test.example")],
                body=body,
            )
            with (
                mock.patch.object(account_deletion_routes.oauth_auth, "_redis", side_effect=redis),
                mock.patch.object(account_deletion_routes.oauth_auth, "_allow_login_attempt", new=mock.AsyncMock(return_value=True)),
                mock.patch.object(account_deletion_routes.account_deletion, "delete_registered_data", new=mock.AsyncMock()) as deletion,
                mock.patch.dict(os.environ, {"RUNFUEL_OAUTH_PASSWORD": "runfuel-secret"}),
            ):
                response = await account_deletion_routes.delete_submit(request)
            self.assertEqual(response.status_code, expected_status)
            deletion.assert_not_awaited()

    async def test_wrong_browser_identity_cannot_redeem_challenge(self):
        other_principal = "browser:someone-else"
        challenge_record = json.dumps({
            "principal_hash": account_deletion.principal_hash(other_principal),
            "created_at": int(time.time()),
        })
        async def redis(command):
            return challenge_record if command[0] == "GETDEL" else "OK"

        body = urlencode({
            "challenge": "c" * 48, "password": "runfuel-secret",
            "confirmation": account_deletion_routes.CONFIRMATION_PHRASE,
        }).encode()
        request = make_request(
            "POST", "/account/delete", cookie="b" * 48,
            headers=[(b"content-type", b"application/x-www-form-urlencoded"),
                     (b"origin", b"https://runfuel-test.example")],
            body=body,
        )
        with (
            mock.patch.object(account_deletion_routes.oauth_auth, "_redis", side_effect=redis),
            mock.patch.object(account_deletion_routes.oauth_auth, "_allow_login_attempt", new=mock.AsyncMock(return_value=True)),
            mock.patch.object(account_deletion_routes.account_deletion, "delete_registered_data", new=mock.AsyncMock()) as deletion,
            mock.patch.dict(os.environ, {"RUNFUEL_OAUTH_PASSWORD": "runfuel-secret"}),
        ):
            response = await account_deletion_routes.delete_submit(request)
        self.assertEqual(response.status_code, 400)
        deletion.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
