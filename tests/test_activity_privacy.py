import os
os.environ.setdefault("RUNFUEL_BASE_URL", "https://runfuel-test.example")

import unittest

from api.index import (
    GARMIN_READ_TOOLS,
    MFP_READ_TOOLS,
    PRIVACY_FILTERED_GARMIN_TOOLS,
    _privacy_filtered_tool,
    _sanitize_activity_payload,
    garmin_list_capabilities,
    _normalize_request_path,
    register_upstream_tools,
)


class ActivityPrivacySanitizerTests(unittest.TestCase):
    def test_path_specific_oauth_metadata_is_not_normalized_to_mcp(self):
        metadata_path = "/.well-known/oauth-protected-resource/mcp"
        self.assertEqual(_normalize_request_path(metadata_path), metadata_path)
        self.assertEqual(
            _normalize_request_path("/prefix/.well-known/oauth-protected-resource/mcp"),
            "/prefix/.well-known/oauth-protected-resource/mcp",
        )

    def test_mcp_and_health_paths_still_normalize(self):
        self.assertEqual(_normalize_request_path("/mcp"), "/mcp")
        self.assertEqual(_normalize_request_path("/prefix/mcp"), "/mcp")
        self.assertEqual(_normalize_request_path("/prefix/health"), "/health")

    def test_removes_known_owner_and_profile_fields_case_insensitively(self):
        payload = {
            "activityId": 123,
            "activityName": "Easy Run",
            "distance": 4123.0,
            "userDailySummaryId": 9876,
            "deviceId": "private-device-id",
            "userId": 9876,
            "accountId": 9876,
            "username": "private-user",
            "email": "private@example.invalid",
            "firstName": "Private",
            "lastName": "Person",
            "ownerFullName": "Private Name",
            "ownerDisplayName": "Private Display",
            "ownerId": 456,
            "userProfileId": 9876,
            "metadataDTO": {
                "userInfoDto": {
                    "userProfilePk": 9876,
                    "displayname": "Private Display",
                    "fullname": "Private Full Name",
                    "userPro": True,
                }
            },
            "profileImageUrl": "https://example.invalid/profile.jpg",
            "nested": {
                "OWNER_ID": 789,
                "ownerProfileImageURL": "https://example.invalid/nested.jpg",
                "profile": {"name": "Private Profile"},
                "averageHR": 142,
            },
            "splits": [
                {
                    "distance": 1000,
                    "ownerAvatarUrl": "https://example.invalid/avatar.png",
                    "pace": "5:30",
                }
            ],
        }

        sanitized = _sanitize_activity_payload(payload)

        self.assertEqual(sanitized["activityId"], 123)
        self.assertEqual(sanitized["activityName"], "Easy Run")
        self.assertEqual(sanitized["distance"], 4123.0)
        self.assertEqual(sanitized["nested"]["averageHR"], 142)
        self.assertEqual(sanitized["splits"][0]["distance"], 1000)
        self.assertEqual(sanitized["splits"][0]["pace"], "5:30")
        serialized = repr(sanitized).casefold()
        for forbidden in (
            "ownerfullname", "ownerdisplayname", "ownerid", "profileimageurl",
            "userprofileid", "userinfodto", "userprofilepk", "displayname",
            "fullname", "private full name", "userdailysummaryid", "deviceid",
            "userid", "accountid", "username", "email", "firstname", "lastname",
            "private-device-id", "private-user", "private@example.invalid",
            "userroles", "oauth scope", "userprofilepk", "9876",
            "ownerprofileimageurl", "owneravatarurl", "private name",
            "private display", "private profile", "example.invalid",
        ):
            self.assertNotIn(forbidden, serialized)

    def test_ordinary_garmin_responses_strip_gps_details_recursively(self):
        payload = {
            "activityId": 123,
            "distance": 5000,
            "startLatitude": -37.7,
            "startLongitude": 175.2,
            "splits": [{"pace": 330, "latitude": -37.7, "longitude": 175.2}],
            "map": {"polyline": "route-data", "trackPoints": [{"lat": 1, "lon": 2}]},
        }
        sanitized = _sanitize_activity_payload(payload, strip_gps=True)
        self.assertEqual(sanitized["activityId"], 123)
        self.assertEqual(sanitized["distance"], 5000)
        self.assertEqual(sanitized["splits"], [{"pace": 330}])
        self.assertEqual(sanitized["map"], {})

    def test_explicit_track_tool_can_preserve_gps_coordinates(self):
        payload = {"activityId": 123, "points": [{"lat": -37.7, "lon": 175.2}]}
        self.assertEqual(_sanitize_activity_payload(payload), payload)

    def test_recursively_sanitizes_lists_and_tuples(self):
        sanitized = _sanitize_activity_payload(
            ({"activityId": 7, "ownerId": 8}, [{"ownerDisplayName": "Hidden", "pace": 300}])
        )
        self.assertEqual(sanitized, ({"activityId": 7}, [{"pace": 300}]))

    def test_expected_activity_tools_are_filtered(self):
        self.assertTrue({
            "garmin_get_day",
            "garmin_search_activities",
            "garmin_get_activity",
            "garmin_get_activity_workouts",
            "garmin_get_wellness_activities",
        }.issubset(PRIVACY_FILTERED_GARMIN_TOOLS))

    def test_all_upstream_tool_allowlists_use_privacy_filtering(self):
        from unittest.mock import patch

        registered = {}
        with patch("api.index.mcp.add_tool", side_effect=lambda fn, name, annotations: registered.update({name: fn})):
            register_upstream_tools()

        expected = set(GARMIN_READ_TOOLS) | set(MFP_READ_TOOLS)
        self.assertEqual(set(registered), expected)
        for name, fn in registered.items():
            with self.subTest(tool=name):
                self.assertTrue(hasattr(fn, "__wrapped__"), f"{name} was not privacy-wrapped")

    def test_wrapper_sanitizes_sync_tool_results(self):
        def upstream(activity_id: int):
            return {
                "activityId": activity_id,
                "ownerFullName": "Hidden",
                "distance": 1000,
            }

        import asyncio
        result = asyncio.run(_privacy_filtered_tool(upstream)(42))
        self.assertEqual(result, {"activityId": 42, "distance": 1000})


    def test_sleep_compaction_preserves_summary_and_drops_large_timelines(self):
        from api.index import _compact_sleep_payload
        payload = {
            "dailySleepDTO": {
                "sleepScore": 90,
                "deepSleepSeconds": 3600,
                "sleepLevels": [{"start": 1, "end": 2}] * 100,
                "sleepMovement": [{"timestamp": 1}] * 100,
            },
        }
        compact = _compact_sleep_payload(payload)
        self.assertEqual(compact["dailySleepDTO"]["sleepScore"], 90)
        self.assertEqual(compact["dailySleepDTO"]["deepSleepSeconds"], 3600)
        self.assertNotIn("sleepLevels", compact["dailySleepDTO"])
        self.assertNotIn("sleepMovement", compact["dailySleepDTO"])

    def test_sensitive_garmin_role_and_profile_fields_are_removed(self):
        payload = {
            "activityId": 123,
            "userRoles": ["CONNECT_READ", "CONNECT_WRITE"],
            "userProfilePK": 9876,
            "profileImageName": "private-avatar.jpg",
            "distance": 5000,
        }
        sanitized = _sanitize_activity_payload(payload)
        self.assertEqual(sanitized, {"activityId": 123, "distance": 5000})


    def test_garmin_connect_dispatch_sanitizes_activity_workouts_and_hr_zones(self):
        import asyncio
        from unittest.mock import AsyncMock, patch

        class FakeGarmin:
            async def read_data(self, principal, method, *args, **kwargs):
                return {
                    "activityId": 42,
                    "userProfilePK": 999,
                    "ownerFullName": "Private",
                    "deviceId": "private-device",
                    "routePoints": [{"lat": -37.7, "lon": 175.2}],
                    "zones": [{"zoneNumber": 4, "lowEdge": 161}],
                }

        settings = {
            "providers": {"garmin": True},
            "permissions": {"garmin": {"read": True}},
            "garmin_auth_mode": "garmin_connect",
        }

        async def run_case(tool_name, **kwargs):
            async def fake_tool(**unused):
                return None
            fake_tool.__name__ = tool_name
            wrapped = _privacy_filtered_tool(fake_tool, provider="garmin")
            with patch("api.index.integration_settings.get_settings", new=AsyncMock(return_value=settings)), \
                 patch("api.full_read_write.get_services", return_value=(None, FakeGarmin(), None, None)), \
                 patch("api.request_identity.get_principal", return_value="test-principal"):
                return await wrapped(**kwargs)

        async def run():
            activity = await run_case("garmin_get_activity_workouts", activity_id=42)
            zones = await run_case("garmin_get_heart_rate_zones", generate_defaults=False)
            for result in (activity, zones):
                self.assertNotIn("userProfilePK", repr(result))
                self.assertNotIn("ownerFullName", repr(result))
                self.assertNotIn("deviceId", repr(result))
                self.assertNotIn("routePoints", repr(result))
                self.assertEqual(result["activityId"], 42)
                self.assertEqual(result["zones"][0]["lowEdge"], 161)

        asyncio.run(run())



    def test_all_remaining_legacy_garmin_reads_are_mapped_in_connect_mode(self):
        import asyncio
        from unittest.mock import AsyncMock, patch

        class FakeGarmin:
            def __init__(self):
                self.calls = []

            async def read_data(self, principal, method, *args, **kwargs):
                self.calls.append((method, args, kwargs))
                return {"method": method, "args": list(args), "kwargs": kwargs,
                        "userProfilePK": 987, "ownerFullName": "Private"}

        settings = {
            "providers": {"garmin": True},
            "permissions": {"garmin": {"read": True}},
            "garmin_auth_mode": "garmin_connect",
        }
        fake_garmin = FakeGarmin()

        async def invoke(tool_name, **kwargs):
            async def fake_tool(**unused):
                return None
            fake_tool.__name__ = tool_name
            wrapped = _privacy_filtered_tool(fake_tool, provider="garmin")
            with patch("api.index.integration_settings.get_settings", new=AsyncMock(return_value=settings)), \
                 patch("api.full_read_write.get_services", return_value=(None, fake_garmin, None, None)), \
                 patch("api.request_identity.get_principal", return_value="test-principal"):
                return await wrapped(**kwargs)

        async def run():
            day = await invoke("garmin_get_day", date="2026-12-07")
            heart = await invoke("garmin_get_heart_rate", date="2026-12-07", include_samples=True)
            spo2 = await invoke("garmin_get_spo2", date="2026-12-07")
            wellness = await invoke("garmin_get_wellness_activities", start="2026-12-01", end="2026-12-07")
            goals = await invoke("garmin_get_weight_goals", start="2026-12-01", end="2026-12-07")
            age = await invoke("garmin_get_fitness_age", date="2026-12-07", full_history_scan=False)
            cycle = await invoke("garmin_get_menstrual_cycle", date="2026-12-07")
            cycle_day = await invoke("garmin_get_menstrual_day", date="2026-12-07",
                                     today="2026-12-09", reduced=True)

            self.assertEqual(day["summary"]["method"], "get_daily_summary")
            self.assertEqual(day["sleep"]["method"], "get_sleep")
            self.assertEqual(day["hrv"]["method"], "get_hrv")
            self.assertEqual(day["stress"]["args"], ["2026-12-07", "2026-12-07"])
            self.assertEqual(day["activities"]["method"], "get_activities_by_date")
            self.assertEqual(heart["method"], "get_heart_rate")
            self.assertEqual(spo2["method"], "get_spo2")
            self.assertEqual(wellness["method"], "get_wellness_activities")
            self.assertEqual(goals["method"], "get_weight_goals")
            self.assertEqual(age["method"], "get_fitness_age")
            self.assertEqual(cycle["method"], "get_menstrual_cycle")
            self.assertEqual(cycle_day["method"], "get_menstrual_day")
            for result in (heart, spo2, wellness, goals, age, cycle, cycle_day):
                self.assertNotIn("userProfilePK", repr(result))
                self.assertNotIn("ownerFullName", repr(result))
            self.assertEqual(len(fake_garmin.calls), 13)

        asyncio.run(run())



    def test_capability_catalogue_wrapper_honours_include_unexposed(self):
        import asyncio
        from contextlib import asynccontextmanager
        from unittest.mock import AsyncMock, patch

        class RawGarmin:
            def get_hidden_read(self, day: str):
                return None

        class Client:
            def __init__(self):
                self.client = RawGarmin()

            def get_heart_rate(self, day: str):
                return None

        class FakeGarminService:
            READ_METHODS = {"get_heart_rate"}

            @asynccontextmanager
            async def workout_client(self, principal):
                yield Client()

        settings = {
            "providers": {"garmin": True},
            "permissions": {"garmin": {"read": True}},
            "garmin_auth_mode": "garmin_connect",
        }

        async def run():
            wrapped = _privacy_filtered_tool(garmin_list_capabilities, provider="garmin")
            with patch("api.index.integration_settings.get_settings", new=AsyncMock(return_value=settings)), \
                 patch("api.full_read_write.get_services", return_value=(None, FakeGarminService(), None, None)), \
                 patch("api.request_identity.get_principal", return_value="test-principal"), \
                 patch("importlib.metadata.version", return_value="0.3.20"):
                result = await wrapped(include_unexposed=True)
            by_name = {row["name"]: row for row in result["methods"]}
            self.assertEqual(by_name["get_heart_rate"]["status"], "exposed_allowlisted")
            self.assertEqual(by_name["get_hidden_read"]["status"], "installed_but_not_exposed")
            self.assertEqual(result["generic_read_policy"],
                             "explicit allowlist only; no arbitrary method dispatch")

        asyncio.run(run())
