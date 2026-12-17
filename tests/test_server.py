import os
os.environ.setdefault("RUNFUEL_BASE_URL", "https://runfuel-test.example")

import asyncio
import os
import time
import unittest
from http.cookiejar import Cookie
from types import SimpleNamespace
from unittest import mock

from api import index, request_identity
from api.index import BLOCKED_MFP_TOOLS, GARMIN_READ_TOOLS, MFP_READ_TOOLS, authorized



class ManagedMfpSessionPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.original_cookie = os.environ.get("MFP_COOKIE")
        self.original_last_cookie = index._last_mfp_cookie
        self.client = SimpleNamespace(
            saved_cookies={"__Secure-next-auth.session-token": "old-session"},
            loaded_cookies={"__Secure-next-auth.session-token": "old-session"},
        )
        self.client_patch = mock.patch.object(index.mfp_client, "_client", self.client)
        self.client_patch.start()

    def tearDown(self):
        self.client_patch.stop()
        index._last_mfp_cookie = self.original_last_cookie
        if self.original_cookie is None:
            os.environ.pop("MFP_COOKIE", None)
        else:
            os.environ["MFP_COOKIE"] = self.original_cookie

    def test_rotated_session_cookie_is_saved_to_encrypted_managed_storage(self):
        rotated = {"__Secure-next-auth.session-token": "new-session"}
        save = mock.AsyncMock()
        with (
            mock.patch.object(index, "_managed_session_cookies", return_value=rotated),
            mock.patch.object(index.token_manager, "save_credential", save),
        ):
            persisted = asyncio.run(index.persist_managed_mfp_session())

        self.assertTrue(persisted)
        save.assert_awaited_once_with(
            "MFP_COOKIE", "__Secure-next-auth.session-token=new-session"
        )
        self.assertEqual(os.environ["MFP_COOKIE"], "__Secure-next-auth.session-token=new-session")
        self.assertEqual(self.client.saved_cookies, rotated)
        self.assertEqual(self.client.loaded_cookies, rotated)
        self.assertEqual(index._last_mfp_cookie, os.environ["MFP_COOKIE"])

    def test_unchanged_session_cookie_is_not_rewritten(self):
        unchanged = dict(self.client.saved_cookies)
        save = mock.AsyncMock()
        with (
            mock.patch.object(index, "_managed_session_cookies", return_value=unchanged),
            mock.patch.object(index.token_manager, "save_credential", save),
        ):
            persisted = asyncio.run(index.persist_managed_mfp_session())

        self.assertFalse(persisted)
        save.assert_not_awaited()

    def test_missing_session_cookie_is_not_saved(self):
        save = mock.AsyncMock()
        with (
            mock.patch.object(index, "_managed_session_cookies", return_value={"other": "value"}),
            mock.patch.object(index.token_manager, "save_credential", save),
        ):
            persisted = asyncio.run(index.persist_managed_mfp_session())

        self.assertFalse(persisted)
        save.assert_not_awaited()


class ManagedMfpWarmSessionRenewalTests(unittest.TestCase):
    def test_cached_client_is_renewed_before_reuse(self):
        client = SimpleNamespace(session_renewed=False)
        with (
            mock.patch.object(index.mfp_client, "_client", client),
            mock.patch.object(index, "_renew_mfp_client_session", return_value=True) as renew,
        ):
            result = asyncio.run(index.renew_managed_mfp_session())

        self.assertTrue(result)
        self.assertTrue(client.session_renewed)
        renew.assert_called_once_with(client)

    def test_cold_worker_initializes_client_before_renewal(self):
        client = SimpleNamespace(session_renewed=False)
        with (
            mock.patch.object(index.mfp_client, "_client", None),
            mock.patch.object(index.mfp_client, "get_client", return_value=client),
            mock.patch.object(index, "_renew_mfp_client_session", return_value=True) as renew,
        ):
            result = asyncio.run(index.renew_managed_mfp_session())

        self.assertTrue(result)
        self.assertTrue(client.session_renewed)
        renew.assert_called_once_with(client)

    def test_failed_cached_renewal_is_safe_and_recorded(self):
        client = SimpleNamespace(session_renewed=True)
        with (
            mock.patch.object(index.mfp_client, "_client", client),
            mock.patch.object(index, "_renew_mfp_client_session", return_value=False),
        ):
            result = asyncio.run(index.renew_managed_mfp_session())

        self.assertFalse(result)
        self.assertFalse(client.session_renewed)


class ManagedMfpCookieJarTests(unittest.TestCase):
    @staticmethod
    def _cookie(name, value, *, domain=".myfitnesspal.com", expires=None):
        return Cookie(
            version=0, name=name, value=value, port=None, port_specified=False,
            domain=domain, domain_specified=True, domain_initial_dot=domain.startswith("."),
            path="/", path_specified=True, secure=True, expires=expires,
            discard=expires is None, comment=None, comment_url=None, rest={},
            rfc2109=False,
        )

    def test_keeps_unchanged_session_and_extracts_rotated_session(self):
        old = "old-session"
        client = SimpleNamespace(
            session=SimpleNamespace(cookies=SimpleNamespace(jar=[
                self._cookie("__Secure-next-auth.session-token", old, expires=None),
                self._cookie("csrf-token", "rotated-csrf", expires=int(time.time()) + 3600),
                self._cookie("unrelated", "ignore", domain=".example.com", expires=int(time.time()) + 3600),
            ])),
            loaded_cookies={"__Secure-next-auth.session-token": old},
        )
        self.assertEqual(
            index._managed_session_cookies(client),
            {
                "__Secure-next-auth.session-token": old,
                "csrf-token": "rotated-csrf",
            },
        )

    def test_extracts_rotated_session_cookie_without_expiry_attribute(self):
        client = SimpleNamespace(
            session=SimpleNamespace(cookies=SimpleNamespace(jar=[
                self._cookie(
                    "__Secure-next-auth.session-token",
                    "rotated-session",
                    expires=None,
                ),
            ])),
            loaded_cookies={"__Secure-next-auth.session-token": "old-session"},
        )
        self.assertEqual(
            index._managed_session_cookies(client),
            {"__Secure-next-auth.session-token": "rotated-session"},
        )

    def test_drops_expired_cookie(self):
        client = SimpleNamespace(
            session=SimpleNamespace(cookies=SimpleNamespace(jar=[
                self._cookie("__Secure-next-auth.session-token", "expired", expires=int(time.time()) - 60),
            ])),
            loaded_cookies={},
        )
        self.assertEqual(index._managed_session_cookies(client), {})



    def test_shared_cookie_credentials_are_not_loaded_into_mcp_runtime(self):
        old_cookie = os.environ.get("MFP_COOKIE")
        old_username = os.environ.get("MFP_USERNAME")
        os.environ["MFP_COOKIE"] = "shared-cookie-must-not-be-loaded"
        os.environ["MFP_USERNAME"] = "shared-user"
        try:
            with (
                mock.patch.object(index.token_manager, "get_credential", new=mock.AsyncMock(return_value=None)),
                mock.patch.object(index.mfp_client, "reset") as reset,
            ):
                asyncio.run(index.apply_managed_credentials())
            self.assertNotIn("MFP_COOKIE", os.environ)
            self.assertNotIn("MFP_USERNAME", os.environ)
        finally:
            if old_cookie is None:
                os.environ.pop("MFP_COOKIE", None)
            else:
                os.environ["MFP_COOKIE"] = old_cookie
            if old_username is None:
                os.environ.pop("MFP_USERNAME", None)
            else:
                os.environ["MFP_USERNAME"] = old_username

class AuthenticationTests(unittest.TestCase):
    def test_missing_config_fails_closed(self):
        self.assertFalse(authorized([(b"authorization", b"Bearer token")], None))

    def test_missing_header_is_rejected(self):
        self.assertFalse(authorized([], "secret"))

    def test_wrong_token_is_rejected(self):
        self.assertFalse(authorized([(b"authorization", b"Bearer wrong")], "secret"))

    def test_valid_bearer_token_is_accepted(self):
        self.assertTrue(authorized([(b"authorization", b"Bearer secret")], "secret"))

    def test_non_bearer_scheme_is_rejected(self):
        self.assertFalse(authorized([(b"authorization", b"Basic secret")], "secret"))


class ReadOnlyAllowlistTests(unittest.TestCase):
    def test_known_mutating_mfp_tools_are_not_allowlisted(self):
        self.assertTrue(set(MFP_READ_TOOLS).isdisjoint(BLOCKED_MFP_TOOLS))

    def test_download_tool_is_not_exposed(self):
        self.assertNotIn("garmin_download_activity", GARMIN_READ_TOOLS)

    def test_profile_tool_is_not_exposed_but_activity_detail_remains_available(self):
        self.assertNotIn("garmin_get_profile", GARMIN_READ_TOOLS)
        self.assertIn("garmin_get_activity", GARMIN_READ_TOOLS)
        self.assertIn("garmin_search_activities", GARMIN_READ_TOOLS)


    def test_only_per_user_native_mfp_tools_are_registered(self):
        registered = set(index.mcp._tool_manager._tools)
        expected = {
            "mfp_connect_account", "mfp_connection_status", "mfp_disconnect_account",
            "mfp_get_diary", "mfp_get_goals", "mfp_get_report",
        }
        self.assertTrue(expected.issubset(registered))
        self.assertTrue({
            "mfp_search_foods", "mfp_get_food", "mfp_preview_meal",
            "mfp_preview_saved_recipe", "mfp_write_quick_add",
            "mfp_write_log_saved_recipe",
        }.issubset(registered))
        self.assertTrue({
            "fitness_check_connection", "fitness_get_day",
            "fitness_get_nutrition_details", "fitness_bulk_export",
            "fitness_search_food", "fitness_get_trends", "fitness_list_food_pins",
        }.isdisjoint(registered))
    def test_expected_read_tools_are_allowlisted(self):
        self.assertEqual(set(MFP_READ_TOOLS), set())

    def test_mfp_exercise_tools_are_not_allowlisted(self):
        self.assertNotIn("fitness_get_exercise", MFP_READ_TOOLS)
        self.assertNotIn("fitness_get_exercise_entries", MFP_READ_TOOLS)



class PerUserNativeMfpToolTests(unittest.TestCase):
    def test_connection_status_uses_only_current_principal(self):
        principal_token = request_identity.set_principal("principal-a")
        record = {"expires_at": 1900000000}
        try:
            with mock.patch.object(index.mfp_native_routes.mfp_native_vault, "get_token_record", new=mock.AsyncMock(return_value=record)) as get_record:
                result = asyncio.run(index.mfp_connection_status())
            self.assertTrue(result["connected"])
            get_record.assert_awaited_once_with("principal-a")
        finally:
            request_identity.reset_principal(principal_token)

    def test_disconnect_deletes_only_current_principal(self):
        principal_token = request_identity.set_principal("principal-b")
        scopes_token = request_identity.set_scopes({"runfuel:read", "runfuel:write"})
        try:
            with (
                mock.patch.object(index.mfp_native_routes.mfp_native_vault, "delete_token_record", new=mock.AsyncMock()) as delete_record,
                mock.patch.object(index.mfp_cookie_vault, "delete_record", new=mock.AsyncMock()) as delete_cookie,
            ):
                result = asyncio.run(index.mfp_disconnect_account())
            self.assertFalse(result["connected"])
            delete_record.assert_awaited_once_with("principal-b")
            delete_cookie.assert_awaited_once_with("principal-b")
        finally:
            request_identity.reset_scopes(scopes_token)
            request_identity.reset_principal(principal_token)

    def test_goals_tool_returns_only_native_user_goals(self):
        principal_token = request_identity.set_principal("principal-c")
        try:
            with mock.patch.object(index, "mfp_get_diary", new=mock.AsyncMock(return_value={
                "connected": True, "day": "2026-11-02", "goals": {"calories": 2100}
            })) as diary:
                result = asyncio.run(index.mfp_get_goals("2026-11-02"))
            diary.assert_awaited_once_with("2026-11-02")
            self.assertEqual(result["goals"], {"calories": 2100})
        finally:
            request_identity.reset_principal(principal_token)


    def test_legacy_bulk_sync_flag_is_rejected_not_silently_ignored(self):
        principal_token = request_identity.set_principal("principal-f")
        try:
            with self.assertRaisesRegex(ValueError, "sync_first is not supported"):
                asyncio.run(index.fitness_bulk_export_native(sync_first=True))
        finally:
            request_identity.reset_principal(principal_token)
    def test_report_rejects_more_than_31_days(self):
        principal_token = request_identity.set_principal("principal-d")
        try:
            with self.assertRaises(ValueError):
                asyncio.run(index.mfp_get_report(start="2026-01-01", end="2026-02-01"))
        finally:
            request_identity.reset_principal(principal_token)

    def test_report_reads_each_day_for_current_principal(self):
        principal_token = request_identity.set_principal("principal-e")
        try:
            with mock.patch.object(index.mfp_native_routes, "native_nutrition", new=mock.AsyncMock(return_value={"day": "2026-11-01", "totals": {}})) as read_day:
                result = asyncio.run(index.mfp_get_report(start="2026-11-01", end="2026-11-03"))
            self.assertTrue(result["connected"])
            self.assertEqual(len(result["days"]), 3)
            self.assertEqual(read_day.await_args_list, [
                mock.call("principal-e", "2026-11-01"),
                mock.call("principal-e", "2026-11-02"),
                mock.call("principal-e", "2026-11-03"),
            ])
        finally:
            request_identity.reset_principal(principal_token)


class GarminConnectReadPrivacyTests(unittest.IsolatedAsyncioTestCase):
    async def _read(self, method):
        principal_token = request_identity.set_principal("privacy-test-principal")
        settings = {
            "garmin_auth_mode": "garmin_connect",
            "providers": {"garmin": True, "myfitnesspal": True},
            "permissions": {"garmin": {"read": True, "write": False},
                            "myfitnesspal": {"read": True, "write": False}},
        }
        payload = {
            "activityId": 123,
            "ownerName": "Private Owner",
            "userProfileId": "private-profile",
            "summary": {"distance": 5000, "latitude": 0.0, "longitude": 0.0},
            "trackpoints": [{"lat": 0.0, "lon": 0.0}],
        }
        garmin = mock.AsyncMock()
        garmin.read_data.return_value = payload
        try:
            with (
                mock.patch.object(index.integration_settings, "get_settings",
                                  new=mock.AsyncMock(return_value=settings)),
                mock.patch("api.full_read_write.get_services",
                           return_value=(None, garmin, None, None)),
            ):
                result = await index.garmin_connect_read_data(method, {})
            garmin.read_data.assert_awaited_once_with("privacy-test-principal", method)
            return result
        finally:
            request_identity.reset_principal(principal_token)

    async def test_generic_garmin_connect_reads_strip_profile_and_gps_fields(self):
        result = await self._read("get_activity_details")
        self.assertEqual(result["activityId"], 123)
        self.assertNotIn("ownerName", result)
        self.assertNotIn("userProfileId", result)
        self.assertNotIn("latitude", result["summary"])
        self.assertNotIn("longitude", result["summary"])
        self.assertNotIn("trackpoints", result)


    async def test_generic_read_respects_provider_and_read_permission_switches(self):
        principal_token = request_identity.set_principal("privacy-test-principal")
        garmin = mock.AsyncMock()
        try:
            for provider_enabled, read_enabled in ((False, True), (True, False)):
                settings = {
                    "garmin_auth_mode": "garmin_connect",
                    "providers": {"garmin": provider_enabled, "myfitnesspal": True},
                    "permissions": {"garmin": {"read": read_enabled, "write": False},
                                   "myfitnesspal": {"read": True, "write": False}},
                }
                with (
                    mock.patch.object(index.integration_settings, "get_settings",
                                     new=mock.AsyncMock(return_value=settings)),
                    mock.patch("api.full_read_write.get_services",
                               return_value=(None, garmin, None, None)),
                ):
                    with self.assertRaises(PermissionError):
                        await index.garmin_connect_read_data("get_activity_details", {})
            garmin.read_data.assert_not_awaited()
        finally:
            request_identity.reset_principal(principal_token)

    async def test_explicit_gps_read_keeps_track_but_strips_profile_fields(self):
        result = await self._read("get_activity_gps")
        self.assertEqual(result["trackpoints"], [{"lat": 0.0, "lon": 0.0}])
        self.assertNotIn("ownerName", result)
        self.assertNotIn("userProfileId", result)


if __name__ == "__main__":
    unittest.main()


class GarminWorkoutPaginationApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_workout_list_passes_requested_page_to_service(self):
        garmin = SimpleNamespace(get_workouts=mock.AsyncMock(return_value=[{"workoutId": 123}]))
        with (
            mock.patch("api.full_read_write.get_services", return_value=(None, garmin, None, None)),
            mock.patch.object(request_identity, "get_principal", return_value="principal-a"),
        ):
            result = await index.garmin_connect_get_workouts(start=100, limit=50)
        self.assertEqual(result, [{"workoutId": 123}])
        garmin.get_workouts.assert_awaited_once_with("principal-a", start=100, limit=50, order_by=None, order_seq=None, include_atp=None)

    async def test_workout_count_calls_service_for_current_principal(self):
        garmin = SimpleNamespace(get_workout_count=mock.AsyncMock(return_value={"totalCount": 42}))
        with (
            mock.patch("api.full_read_write.get_services", return_value=(None, garmin, None, None)),
            mock.patch.object(request_identity, "get_principal", return_value="principal-a"),
        ):
            result = await index.garmin_connect_get_workout_count(include_atp=True)
        self.assertEqual(result, {"totalCount": 42})
        garmin.get_workout_count.assert_awaited_once_with("principal-a", include_atp=True)


    async def test_full_workout_library_uses_current_principal_and_is_registered(self):
        from unittest import mock
        import api.index as index

        expected = {"workouts": [{"workoutId": 123}], "totalCount": 1}
        garmin = mock.AsyncMock()
        garmin.get_all_workouts.return_value = expected
        settings = {
            "providers": {"garmin": True, "myfitnesspal": True},
            "permissions": {"garmin": {"read": True, "write": False},
                            "myfitnesspal": {"read": True, "write": False}},
            "garmin_auth_mode": "garmin_connect",
        }
        with (
            mock.patch.object(index.integration_settings, "get_settings",
                              new=mock.AsyncMock(return_value=settings)),
            mock.patch("api.full_read_write.get_services",
                       return_value=(None, garmin, None, None)),
            mock.patch.object(index.request_identity, "get_principal",
                              return_value="principal-a"),
        ):
            result = await index.garmin_connect_get_all_workouts(
                limit=50, include_atp=True, overlap=15, max_passes=2,
            )
        self.assertEqual(result, expected)
        garmin.get_all_workouts.assert_awaited_once_with(
            "principal-a", limit=50, include_atp=True, overlap=15, max_passes=2,
        )
        self.assertIn("garmin_connect_get_all_workouts", index.mcp._tool_manager._tools)

    async def test_full_workout_library_respects_garmin_read_permission(self):
        from unittest import mock
        import api.index as index

        settings = {
            "providers": {"garmin": True, "myfitnesspal": True},
            "permissions": {"garmin": {"read": False, "write": False},
                            "myfitnesspal": {"read": True, "write": False}},
            "garmin_auth_mode": "garmin_connect",
        }
        with (
            mock.patch.object(index.integration_settings, "get_settings",
                              new=mock.AsyncMock(return_value=settings)),
            mock.patch("api.full_read_write.get_services",
                       side_effect=AssertionError("services must not initialise when reads are disabled")),
        ):
            guarded_tool = index._privacy_filtered_tool(
                index.garmin_connect_get_all_workouts, provider="garmin",
            )
            with self.assertRaises(PermissionError):
                await guarded_tool()


class WriteToolAnnotationTests(unittest.TestCase):
    def test_mfp_replace_food_is_marked_destructive(self):
        tool = index.mcp._tool_manager._tools["mfp_write_replace_food"]
        self.assertTrue(tool.annotations.destructiveHint)


class WriteApprovalTokenTests(unittest.IsolatedAsyncioTestCase):
    async def test_provider_write_tool_has_no_chat_approval_parameter(self):
        import inspect

        async def fake_write(value: str, idempotency_key: str, approved: bool = False):
            return {"value": value, "approved": approved}

        capture = {}
        principal_token = request_identity.set_principal("simple-write-principal")
        scopes_token = request_identity.set_scopes({"runfuel:read", "runfuel:write"})
        settings = {
            "providers": {"garmin": True, "myfitnesspal": True},
            "permissions": {
                "garmin": {"read": True, "write": True},
                "myfitnesspal": {"read": True, "write": True},
            },
            "garmin_auth_mode": "garmin_connect",
            "write_modes": {"garmin": "always", "myfitnesspal": "always"},
            "all_writes_enabled": True,
        }
        try:
            with (
                mock.patch.object(index.mcp, "add_tool",
                                  side_effect=lambda fn, **kwargs: capture.setdefault("fn", fn)),
                mock.patch.object(index.integration_settings, "get_settings",
                                  new=mock.AsyncMock(return_value=settings)),
            ):
                index._register_write_tool(fake_write, name="test_simple_write", provider="garmin")
                tool = capture["fn"]
                self.assertNotIn("operation_approval_token", inspect.signature(tool).parameters)
                self.assertEqual(
                    await tool(value="ready", idempotency_key="simple-write-key"),
                    {"value": "ready", "approved": True},
                )
        finally:
            request_identity.reset_scopes(scopes_token)
            request_identity.reset_principal(principal_token)

    async def test_global_write_switch_blocks_before_provider_call(self):
        calls = []

        async def fake_write(value: str, idempotency_key: str, approved: bool = False):
            calls.append(value)
            return {"saved": True}

        settings = {
            "providers": {"garmin": True, "myfitnesspal": True},
            "permissions": {
                "garmin": {"read": True, "write": True},
                "myfitnesspal": {"read": True, "write": False},
            },
            "garmin_auth_mode": "garmin_connect",
            "write_modes": {"garmin": "always", "myfitnesspal": "never"},
            "all_writes_enabled": False,
        }
        capture = {}
        principal_token = request_identity.set_principal("master-switch-principal")
        scopes_token = request_identity.set_scopes({"runfuel:read", "runfuel:write"})
        try:
            with (
                mock.patch.object(index.mcp, "add_tool",
                                  side_effect=lambda fn, **kwargs: capture.setdefault("fn", fn)),
                mock.patch.object(index.integration_settings, "get_settings",
                                  new=mock.AsyncMock(return_value=settings)),
            ):
                index._register_write_tool(fake_write, name="test_master_switch_write", provider="garmin")
                with self.assertRaisesRegex(PermissionError, "global write switch is OFF"):
                    await capture["fn"](value="blocked", idempotency_key="master-off-test")
                self.assertEqual(calls, [])
        finally:
            request_identity.reset_scopes(scopes_token)
            request_identity.reset_principal(principal_token)


class GarminConnectBrowserRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_oversized_body_is_rejected_even_if_content_length_underreports(self):
        request = SimpleNamespace(
            headers={
                "content-type": "application/x-www-form-urlencoded",
                "content-length": "32",
            },
            body=mock.AsyncMock(return_value=b"x" * 8193),
        )
        with (
            mock.patch.object(index.oauth_auth, "_allow_login_attempt", new=mock.AsyncMock(return_value=True)),
            mock.patch.object(index.oauth_auth, "_redis", new=mock.AsyncMock()) as redis,
        ):
            response = await index.garmin_connect_routes.connect_submit(request)
        self.assertEqual(response.status_code, 413)
        redis.assert_not_awaited()


class GarminConnectRunningSummaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_running_summary_uses_garmin_connect_activity_reads(self):
        principal_token = request_identity.set_principal("running-summary-principal")
        settings = {
            "garmin_auth_mode": "garmin_connect",
            "providers": {"garmin": True, "myfitnesspal": True},
            "permissions": {"garmin": {"read": True, "write": False},
                            "myfitnesspal": {"read": True, "write": False}},
        }
        activity_rows = [
            {
                "activityId": 987,
                "activityName": "Morning Run",
                "startTimeLocal": "2026-12-02 07:00:00",
                "distance": 5000,
                "duration": 1800,
                "averageHR": 145,
                "elevationGain": 25,
                "averageSpeed": 2.78,
                "ownerName": "Private Owner",
                "startLatitude": 0.0,
                "startLongitude": 0.0,
            }
        ]
        garmin = mock.AsyncMock()
        garmin.read_data.return_value = {"activities": activity_rows}
        try:
            with (
                mock.patch.object(index.integration_settings, "get_settings",
                                  new=mock.AsyncMock(return_value=settings)),
                mock.patch("api.full_read_write.get_services",
                           return_value=(None, garmin, None, None)),
            ):
                wrapped = index._privacy_filtered_tool(
                    index.garmin_get_running_summary, provider="garmin",
                )
                result = await wrapped(start="2026-12-02", end="2026-12-02")
            garmin.read_data.assert_awaited_once_with(
                "running-summary-principal", "get_activities_by_date",
                "2026-12-02", "2026-12-02", 0, 100, "running",
            )
            self.assertEqual(result["activity_count"], 1)
            self.assertEqual(result["total_distance_km"], 5.0)
            self.assertEqual(result["average_pace_min_per_km"], 6.0)
            self.assertNotIn("ownerName", result["activities"][0])
            self.assertNotIn("startLatitude", result["activities"][0])
        finally:
            request_identity.reset_principal(principal_token)

    async def test_running_summary_rejects_reversed_dates_without_provider_read(self):
        principal_token = request_identity.set_principal("running-summary-principal")
        settings = {
            "garmin_auth_mode": "garmin_connect",
            "providers": {"garmin": True, "myfitnesspal": True},
            "permissions": {"garmin": {"read": True, "write": False},
                            "myfitnesspal": {"read": True, "write": False}},
        }
        garmin = mock.AsyncMock()
        try:
            with (
                mock.patch.object(index.integration_settings, "get_settings",
                                  new=mock.AsyncMock(return_value=settings)),
                mock.patch("api.full_read_write.get_services",
                           return_value=(None, garmin, None, None)),
            ):
                wrapped = index._privacy_filtered_tool(
                    index.garmin_get_running_summary, provider="garmin",
                )
                with self.assertRaisesRegex(ValueError, "start must be on or before end"):
                    await wrapped(start="2026-12-03", end="2026-12-02")
            garmin.read_data.assert_not_awaited()
        finally:
            request_identity.reset_principal(principal_token)


class RunFuelProviderVaultMasterSwitchTests(unittest.IsolatedAsyncioTestCase):
    async def test_master_switch_blocks_service_layer_writes(self):
        from api.full_read_write import RunFuelProviderVault
        from runfuel.security.storage import ProviderVault

        vault = object.__new__(RunFuelProviderVault)
        scopes_token = request_identity.set_scopes({"runfuel:write"})
        settings = {"all_writes_enabled": False}
        base_require_write = mock.AsyncMock()
        try:
            with (
                mock.patch.object(index.integration_settings, "get_settings",
                                  new=mock.AsyncMock(side_effect=lambda principal: settings)),
                mock.patch.object(ProviderVault, "require_write", new=base_require_write),
            ):
                with self.assertRaisesRegex(PermissionError, "master write safety switch"):
                    await vault.require_write("master-switch-principal", "garmin")
                base_require_write.assert_not_awaited()

                settings["all_writes_enabled"] = True
                await vault.require_write("master-switch-principal", "garmin")
                base_require_write.assert_awaited_once_with(
                    "master-switch-principal", "garmin",
                )
        finally:
            request_identity.reset_scopes(scopes_token)



class GarminConnectWeightCompatibilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_weight_tool_is_routed_to_connect_read_adapter(self):
        settings = {
            "garmin_auth_mode": "garmin_connect",
            "providers": {"garmin": True, "myfitnesspal": True},
            "permissions": {"garmin": {"read": True, "write": False},
                            "myfitnesspal": {"read": True, "write": False}},
        }
        garmin = mock.AsyncMock()
        garmin.read_data.return_value = {
            "dateWeightList": [{"calendarDate": "2026-12-02", "weight": 72.4, "unitKey": "kg"}]
        }
        principal_token = request_identity.set_principal("weight-read-principal")
        try:
            with (
                mock.patch.object(index.integration_settings, "get_settings",
                                  new=mock.AsyncMock(return_value=settings)),
                mock.patch("api.full_read_write.get_services",
                           return_value=(None, garmin, None, None)),
            ):
                wrapped = index._privacy_filtered_tool(
                    index.garmin_server.garmin_get_weight, provider="garmin",
                )
                result = await wrapped(start="2026-12-02", end="2026-12-02")
            garmin.read_data.assert_awaited_once_with(
                "weight-read-principal", "get_weight", "2026-12-02", "2026-12-02", False,
            )
            self.assertEqual(result["dateWeightList"][0]["weight"], 72.4)
        finally:
            request_identity.reset_principal(principal_token)



class GarminWorkoutPrivacyTests(unittest.IsolatedAsyncioTestCase):
    async def test_workout_list_strips_owner_and_profile_metadata(self):
        principal_token = request_identity.set_principal("workout-privacy-principal")
        garmin = mock.AsyncMock()
        garmin.get_workouts.return_value = [{
            "workoutId": 123,
            "workoutName": "Easy Run",
            "ownerName": "Private Owner",
            "author": {"userProfileId": "private-profile", "displayName": "Private Name"},
        }]
        try:
            with mock.patch(
                "api.full_read_write.get_services",
                return_value=(None, garmin, None, None),
            ):
                result = await index.garmin_connect_get_workouts(start=0, limit=50)
            self.assertEqual(result[0]["workoutId"], 123)
            self.assertNotIn("ownerName", result[0])
            self.assertNotIn("userProfileId", result[0]["author"])
            self.assertNotIn("displayName", result[0]["author"])
        finally:
            request_identity.reset_principal(principal_token)

    async def test_workout_calendar_strips_owner_and_profile_metadata(self):
        principal_token = request_identity.set_principal("calendar-privacy-principal")
        garmin = mock.AsyncMock()
        garmin.get_calendar.return_value = [{
            "scheduledWorkoutId": 456,
            "date": "2026-12-04",
            "ownerId": "private-owner",
            "workout": {
                "workoutId": 123,
                "workoutName": "Easy Run",
                "userProfileImageUrl": "https://example.invalid/private.png",
            },
        }]
        try:
            with mock.patch(
                "api.full_read_write.get_services",
                return_value=(None, garmin, None, None),
            ):
                result = await index.garmin_connect_get_calendar(
                    "2026-12-04", "2026-12-04",
                )
            self.assertEqual(result[0]["scheduledWorkoutId"], 456)
            self.assertNotIn("ownerId", result[0])
            self.assertNotIn("userProfileImageUrl", result[0]["workout"])
        finally:
            request_identity.reset_principal(principal_token)


    async def test_workout_calendar_normalises_empty_single_and_multiple_entry_shapes(self):
        principal_token = request_identity.set_principal("calendar-shape-principal")
        garmin = mock.AsyncMock()
        try:
            with mock.patch(
                "api.full_read_write.get_services",
                return_value=(None, garmin, None, None),
            ):
                garmin.get_calendar.return_value = {}
                self.assertEqual(
                    await index.garmin_connect_get_calendar("2026-12-04", "2026-12-04"),
                    [],
                )

                garmin.get_calendar.return_value = {
                    "scheduledWorkoutId": 456,
                    "date": "2026-12-04",
                    "workout": {"workoutId": 123, "workoutName": "Easy Run"},
                }
                single = await index.garmin_connect_get_calendar("2026-12-04", "2026-12-04")
                self.assertEqual(len(single), 1)
                self.assertEqual(single[0]["scheduledWorkoutId"], 456)

                garmin.get_calendar.return_value = [
                    {"scheduledWorkoutId": 456, "date": "2026-12-04"},
                    {"scheduledWorkoutId": 457, "date": "2026-12-04"},
                ]
                multiple = await index.garmin_connect_get_calendar("2026-12-04", "2026-12-04")
                self.assertEqual([item["scheduledWorkoutId"] for item in multiple], [456, 457])
        finally:
            request_identity.reset_principal(principal_token)

    async def test_workout_calendar_rejects_malformed_provider_shape(self):
        principal_token = request_identity.set_principal("calendar-malformed-principal")
        garmin = mock.AsyncMock()
        garmin.get_calendar.return_value = [{"scheduledWorkoutId": 456}, "not-an-entry"]
        try:
            with mock.patch(
                "api.full_read_write.get_services",
                return_value=(None, garmin, None, None),
            ):
                with self.assertRaisesRegex(RuntimeError, "malformed entry"):
                    await index.garmin_connect_get_calendar("2026-12-04", "2026-12-04")
        finally:
            request_identity.reset_principal(principal_token)


class GarminWorkoutToolSurfaceTests(unittest.TestCase):
    def test_complete_workout_management_tools_are_registered(self):
        registered = set(index.mcp._tool_manager._tools)
        expected_reads = {
            "garmin_preview_running_plan",
            "garmin_connect_get_workout",
            "garmin_connect_get_devices",
            "garmin_connect_get_workout_types",
            "garmin_connect_get_workouts",
            "garmin_connect_get_all_workouts",
            "garmin_connect_get_calendar",
        }
        expected_writes = {
            "garmin_create_workout_draft",
            "garmin_write_upload_workout",
            "garmin_write_update_workout",
            "garmin_write_schedule_workout",
            "garmin_write_unschedule_workout",
            "garmin_write_delete_workout",
            "garmin_write_push_workout_to_device",
        }
        self.assertTrue(expected_reads.issubset(registered))
        self.assertTrue(expected_writes.issubset(registered))
        self.assertNotIn("runfuel_prepare_write_approval", registered)

    def test_update_workout_tool_validates_and_forwards_structured_workout(self):
        principal_token = request_identity.set_principal("workout-principal")
        garmin = SimpleNamespace(update_workout=mock.AsyncMock(return_value={
            "workout_id": 123, "updated": True, "verified_in_connect": True,
        }))
        workout = {
            "name": "Updated easy run",
            "sport": "running",
            "steps": [{
                "name": "Easy",
                "intensity": "easy",
                "duration_type": "time",
                "duration_value": 1800,
            }],
        }
        try:
            with mock.patch("api.full_read_write.get_services", return_value=(None, garmin, None, None)):
                result = asyncio.run(index.garmin_write_update_workout(
                    workout_id=123, workout=workout,
                    idempotency_key="update-workout-test", approved=True,
                ))
            self.assertTrue(result["verified_in_connect"])
            garmin.update_workout.assert_awaited_once()
            args = garmin.update_workout.await_args
            self.assertEqual(args.args[0], "workout-principal")
            self.assertEqual(args.args[1], 123)
            self.assertEqual(args.args[2].name, "Updated easy run")
        finally:
            request_identity.reset_principal(principal_token)

    def test_device_push_tool_forwards_selected_device_and_idempotency(self):
        principal_token = request_identity.set_principal("workout-principal")
        garmin = SimpleNamespace(push_workout_to_device=mock.AsyncMock(return_value={
            "workout_id": 123, "device_id": 999,
            "push_requested": True, "device_sync_confirmed": False,
        }))
        try:
            with mock.patch("api.full_read_write.get_services", return_value=(None, garmin, None, None)):
                result = asyncio.run(index.garmin_write_push_workout_to_device(
                    workout_id=123, device_id=999,
                    idempotency_key="push-workout-test", approved=True,
                ))
            self.assertTrue(result["push_requested"])
            self.assertFalse(result["device_sync_confirmed"])
            garmin.push_workout_to_device.assert_awaited_once_with(
                "workout-principal", 123, 999,
                idempotency_key="push-workout-test", approved=True,
            )
        finally:
            request_identity.reset_principal(principal_token)


    def test_device_listing_preserves_only_fields_needed_for_workout_push(self):
        principal_token = request_identity.set_principal("workout-principal")
        garmin = SimpleNamespace(read_data=mock.AsyncMock(return_value=[
            {
                "deviceId": 999,
                "displayName": "Forerunner",
                "productDisplayName": "Generic Running Watch",
                "deviceType": "WATCH",
                "serialNumber": "must-not-leak",
                "ownerId": 12345,
            },
            {"displayName": "Malformed device without ID"},
        ]))
        try:
            with mock.patch("api.full_read_write.get_services", return_value=(None, garmin, None, None)):
                result = asyncio.run(index.garmin_connect_get_devices())
            self.assertEqual(result, [{
                "device_id": 999,
                "device_name": "Forerunner",
                "device_type": "WATCH",
                "model": "Generic Running Watch",
            }])
            self.assertNotIn("serialNumber", str(result))
            self.assertNotIn("ownerId", str(result))
        finally:
            request_identity.reset_principal(principal_token)


class GarminRunningPlanPreviewTests(unittest.TestCase):
    def test_plan_preview_validates_sessions_and_calculates_weekly_training_load(self):
        plan = asyncio.run(index.garmin_preview_running_plan(
            "Four week 10k build",
            [
                {
                    "date": "2026-12-07",
                    "workout": {
                        "name": "Intervals",
                        "sport": "running",
                        "steps": [
                            {"name": "Warm up", "intensity": "warmup",
                             "duration_type": "time", "duration_value": 600},
                            {"name": "4 x 1 km", "intensity": "interval",
                             "duration_type": "repetitions", "repetitions": 4,
                             "steps": [
                                 {"name": "1 km", "intensity": "threshold",
                                  "duration_type": "distance", "duration_value": 1000},
                                 {"name": "Recovery", "intensity": "recovery",
                                  "duration_type": "time", "duration_value": 120},
                             ]},
                            {"name": "Cool down", "intensity": "cooldown",
                             "duration_type": "time", "duration_value": 600},
                        ],
                    },
                },
                {
                    "date": "2026-12-09",
                    "workout": {
                        "name": "Easy run",
                        "sport": "running",
                        "estimated_distance_meters": 5000,
                        "steps": [{"name": "Easy", "duration_type": "open"}],
                    },
                },
            ],
        ))
        self.assertTrue(plan["valid"])
        self.assertEqual(plan["session_count"], 2)
        self.assertEqual(plan["weekly_summary"][0]["distance_kilometers"], 9.0)
        self.assertEqual(plan["provider_writes"], 0)
        self.assertEqual(plan["sessions"][0]["date"], "2026-12-07")

    def test_plan_preview_rejects_duplicate_dates(self):
        session = {
            "date": "2026-12-07",
            "workout": {
                "name": "Easy run", "sport": "running",
                "steps": [{"name": "Easy", "duration_type": "open"}],
            },
        }
        with self.assertRaisesRegex(ValueError, "more than one session"):
            asyncio.run(index.garmin_preview_running_plan("Duplicate day", [session, session]))

    def test_plan_preview_rejects_invalid_workout_before_any_provider_write(self):
        with self.assertRaises(Exception):
            asyncio.run(index.garmin_preview_running_plan(
                "Invalid plan",
                [{
                    "date": "2026-12-07",
                    "workout": {
                        "name": "Bad pace", "sport": "running",
                        "steps": [{
                            "name": "Fast", "duration_type": "time",
                            "duration_value": 600,
                            "target": {"type": "pace", "minimum": 300,
                                       "maximum": 280, "unit": "seconds_per_km"},
                        }],
                    },
                }],
            ))





def test_calendar_workout_steps_normalize_direct_bpm_and_zone_labelled_bpm_ranges():
    steps = index._calendar_workout_steps({
        "workoutSegments": [{
            "workoutSteps": [
                {"targetType": {"workoutTargetTypeKey": "heart.rate"},
                 "targetValueOne": 145, "targetValueTwo": 164},
                {"targetType": {"workoutTargetTypeKey": "heart.rate.zone"},
                 "targetValueOne": 125, "targetValueTwo": 172,
                 "zoneNumber": None, "targetValueUnit": None},
                {"targetType": {"workoutTargetTypeKey": "heart.rate.zone"},
                 "targetValueOne": 3, "targetValueTwo": 4,
                 "zoneNumber": 3, "targetValueUnit": None},
            ],
        }],
    }, {})
    assert steps[0]["target"] == {"type": "heart_rate", "minimum": 145, "maximum": 164}
    assert steps[1]["target"] == {"type": "heart_rate", "minimum": 125, "maximum": 172}
    assert "target" not in steps[2]


def test_calendar_workout_steps_recursively_flatten_repeat_groups():
    steps = index._calendar_workout_steps({
        "workoutSegments": [{
            "workoutSteps": [
                {"type": "ExecutableStepDTO", "targetType": {"workoutTargetTypeKey": "heart.rate"},
                 "targetValueOne": 125, "targetValueTwo": 164},
                {"type": "RepeatGroupDTO", "numberOfIterations": 6,
                 "workoutSteps": [
                     {"type": "ExecutableStepDTO", "stepId": 12345678901,
                      "targetType": {"workoutTargetTypeKey": "heart.rate.zone"},
                      "targetValueOne": 160, "targetValueTwo": 172,
                      "zoneNumber": None, "targetValueUnit": None},
                     {"type": "ExecutableStepDTO",
                      "targetType": {"workoutTargetTypeKey": "heart.rate.zone"},
                      "targetValueOne": 110, "targetValueTwo": 150,
                      "zoneNumber": None, "targetValueUnit": None},
                 ]},
            ],
        }],
    }, {})
    assert [step["target"]["maximum"] for step in steps] == [164, 172, 150]
    assert all(step.get("type") != "RepeatGroupDTO" for step in steps)
