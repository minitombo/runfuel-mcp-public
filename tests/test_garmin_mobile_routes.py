import unittest
from unittest import mock

from starlette.requests import Request

from api import garmin_mobile_routes, request_identity


def _request(method="GET"):
    return Request({
        "type": "http", "method": method, "path": "/api/mobile/garmin/status",
        "headers": [(b"authorization", b"Bearer mobile-token")],
        "query_string": b"", "server": ("test", 443),
        "client": ("127.0.0.1", 1234), "scheme": "https",
    })


class GarminMobileRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_status_requires_bearer_authentication(self):
        request = Request({
            "type": "http", "method": "GET", "path": "/api/mobile/garmin/status",
            "headers": [], "query_string": b"", "server": ("test", 443),
            "client": ("127.0.0.1", 1234), "scheme": "https",
        })
        response = await garmin_mobile_routes.status(request)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.headers["cache-control"], "no-store")

    async def test_status_returns_only_connection_metadata(self):
        garmin = mock.AsyncMock()
        garmin.status.return_value = {
            "connected": True, "mfa_pending": False, "region": "international",
        }
        settings = {
            "garmin_auth_mode": "garmin_connect",
            "providers": {"garmin": True},
            "permissions": {"garmin": {"read": True}},
        }
        with (
            mock.patch.object(garmin_mobile_routes.oauth_auth, "get_access_principal", new=mock.AsyncMock(return_value="principal")),
            mock.patch("api.full_read_write.get_services", return_value=(None, garmin, None, None)),
            mock.patch.object(garmin_mobile_routes.integration_settings, "get_settings", new=mock.AsyncMock(return_value=settings)),
        ):
            response = await garmin_mobile_routes.status(_request())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.body, b'{"connected":true,"mfa_pending":false,"region":"international","auth_mode":"garmin_connect","provider_enabled":true,"read_enabled":true}')

    async def test_connect_link_is_created_for_authenticated_principal(self):
        with (
            mock.patch.object(garmin_mobile_routes.oauth_auth, "get_access_principal", new=mock.AsyncMock(return_value="principal")),
            mock.patch.object(garmin_mobile_routes.garmin_connect_routes, "create_connect_link", new=mock.AsyncMock(return_value="https://preview.example/garmin/connect?ticket=one-time")),
        ):
            response = await garmin_mobile_routes.connect_link(_request("POST"))
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"https://preview.example/garmin/connect?ticket=one-time", response.body)
        self.assertIn(b'"expires_in_seconds":600', response.body)

    async def test_disconnect_removes_only_garmin_session_and_resets_auth_mode(self):
        garmin = mock.AsyncMock()
        garmin.disconnect.return_value = {"connected": False}
        set_mode = mock.AsyncMock()
        with (
            mock.patch.object(garmin_mobile_routes.oauth_auth, "get_access_principal", new=mock.AsyncMock(return_value="principal")),
            mock.patch("api.full_read_write.get_services", return_value=(None, garmin, None, None)),
            mock.patch.object(garmin_mobile_routes.integration_settings, "set_garmin_auth_mode", new=set_mode),
        ):
            response = await garmin_mobile_routes.disconnect(_request("DELETE"))
        self.assertEqual(response.status_code, 200)
        garmin.disconnect.assert_awaited_once_with("principal")
        set_mode.assert_awaited_once_with("existing_api")
        self.assertIsNone(request_identity._current_principal.get())


if __name__ == "__main__":
    unittest.main()
