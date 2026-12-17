import hashlib
import unittest
from unittest import mock

from api import garmin_connect_routes, oauth_auth


class GarminConnectLinkTests(unittest.IsolatedAsyncioTestCase):
    async def test_link_ticket_is_hashed_and_short_lived(self):
        commands = []
        async def redis(command):
            commands.append(command)
            return 1 if command[0] == "EVAL" else "OK"
        with (
            mock.patch.object(oauth_auth, "_redis", side_effect=redis),
            mock.patch.object(oauth_auth, "BASE_URL", "https://runfuel.example"),
        ):
            url = await garmin_connect_routes.create_connect_link("principal-123")
        self.assertTrue(url.startswith("https://runfuel.example/garmin/connect?ticket="))
        ticket = url.split("ticket=", 1)[1]
        self.assertGreaterEqual(len(ticket), 32)
        self.assertEqual(commands[0][0], "EVAL")
        self.assertEqual(commands[0][4], garmin_connect_routes.LINK_PREFIX + hashlib.sha256(ticket.encode()).hexdigest())
        self.assertNotIn(ticket, commands[0][4])
        self.assertEqual(commands[0][-2:], ["principal-123", str(garmin_connect_routes.LINK_TTL_SECONDS)])

    async def test_connect_page_is_no_store_and_does_not_contain_credentials(self):
        ticket = "t" * 40
        async def redis(command):
            return "principal-123"
        with mock.patch.object(oauth_auth, "_redis", side_effect=redis):
            from starlette.requests import Request
            request = Request({
                "type": "http", "method": "GET", "path": "/garmin/connect",
                "headers": [], "query_string": ("ticket=" + ticket).encode(),
                "server": ("test", 443), "client": ("127.0.0.1", 1234), "scheme": "https",
            })
            response = await garmin_connect_routes.connect_page(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.headers["referrer-policy"], "no-referrer")
        self.assertIn(b'type="password"', response.body)
        self.assertIn(b'textContent="Show"', response.body)
        self.assertIn("script-src 'nonce-", response.headers["content-security-policy"])
        self.assertNotIn(b"password=", response.body)

    async def test_mfa_challenge_returns_a_new_single_use_browser_ticket(self):
        from starlette.requests import Request
        from urllib.parse import urlencode
        body = urlencode({"ticket": "t" * 40, "email": "runner@example.com", "password": "not-logged"}).encode()
        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}
        request = Request({
            "type": "http", "method": "POST", "path": "/garmin/connect",
            "headers": [
                (b"content-type", b"application/x-www-form-urlencoded"),
                (b"content-length", str(len(body)).encode()),
            ],
            "query_string": b"", "server": ("test", 443),
            "client": ("127.0.0.1", 1234), "scheme": "https",
        }, receive)
        commands = []
        async def redis(command):
            commands.append(command)
            return "principal-123" if command[0] == "GETDEL" else (1 if command[0] == "EVAL" else "OK")
        garmin = mock.AsyncMock()
        garmin.connect.return_value = {"connected": False, "mfa_required": True}
        with (
            mock.patch.object(garmin_connect_routes.oauth_auth, "_redis", side_effect=redis),
            mock.patch.object(garmin_connect_routes.oauth_auth, "_allow_login_attempt", new=mock.AsyncMock(return_value=True)),
            mock.patch("api.full_read_write.get_services", return_value=(None, garmin, None, None)),
            mock.patch.dict("os.environ", {"VERCEL_URL": "runfuel-preview.example"}),
        ):
            response = await garmin_connect_routes.connect_submit(request)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'name="mfa_code"', response.body)
        self.assertTrue(any(command[0] == "EVAL" and command[4].startswith(garmin_connect_routes.LINK_PREFIX) for command in commands))
        garmin.connect.assert_awaited_once_with("principal-123", email="runner@example.com", password="not-logged", mfa_code=None)

    async def test_successful_login_switches_auth_mode_only_after_session_is_saved(self):
        from starlette.requests import Request
        from urllib.parse import urlencode
        body = urlencode({"ticket": "t" * 40, "email": "runner@example.com", "password": "not-logged"}).encode()
        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}
        request = Request({
            "type": "http", "method": "POST", "path": "/garmin/connect",
            "headers": [
                (b"content-type", b"application/x-www-form-urlencoded"),
                (b"content-length", str(len(body)).encode()),
            ],
            "query_string": b"", "server": ("test", 443),
            "client": ("127.0.0.1", 1234), "scheme": "https",
        }, receive)
        async def redis(command):
            return "principal-123" if command[0] == "GETDEL" else "OK"
        garmin = mock.AsyncMock()
        garmin.connect.return_value = {"connected": True, "mfa_required": False}
        set_mode = mock.AsyncMock()
        with (
            mock.patch.object(garmin_connect_routes.oauth_auth, "_redis", side_effect=redis),
            mock.patch.object(garmin_connect_routes.oauth_auth, "_allow_login_attempt", new=mock.AsyncMock(return_value=True)),
            mock.patch("api.full_read_write.get_services", return_value=(None, garmin, None, None)),
            mock.patch.object(garmin_connect_routes.integration_settings, "set_garmin_auth_mode", new=set_mode),
        ):
            response = await garmin_connect_routes.connect_submit(request)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Garmin connected", response.body)
        set_mode.assert_awaited_once_with("garmin_connect")


if __name__ == "__main__":
    unittest.main()
