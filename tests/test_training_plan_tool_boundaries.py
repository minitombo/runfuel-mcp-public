import unittest
from unittest import mock

from api import index, request_identity
from runfuel.models.workout import StructuredWorkout
from runfuel.providers.garmin.workout_adapter import to_garmin_dto


def _session(day="2026-12-07", name="Easy Run"):
    return {
        "date": day,
        "workout": {
            "name": name,
            "sport": "running",
            "steps": [{
                "name": "Easy",
                "duration_type": "time",
                "duration_value": 1800,
            }],
        },
    }


class TrainingPlanToolBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.principal_token = request_identity.set_principal("training-plan-tool-principal")
        self.scopes_token = request_identity.set_scopes({"runfuel:read", "runfuel:write"})

    async def asyncTearDown(self):
        request_identity.reset_scopes(self.scopes_token)
        request_identity.reset_principal(self.principal_token)

    async def test_create_plan_only_persists_local_plan_and_never_calls_garmin(self):
        vault = mock.AsyncMock()
        vault.create_training_plan.return_value = {"plan_id": "plan-123", "revision": 1}
        garmin = mock.AsyncMock()
        with mock.patch(
            "api.full_read_write.get_services",
            return_value=(vault, garmin, None, None),
        ):
            result = await index.garmin_create_training_plan("Base plan", [_session()])

        self.assertEqual(result["plan_id"], "plan-123")
        vault.create_training_plan.assert_awaited_once()
        self.assertEqual(vault.create_training_plan.await_args.args[0], "training-plan-tool-principal")
        self.assertEqual(vault.create_training_plan.await_args.args[1]["provider_writes"], 0)
        for method in ("upload_workout", "schedule_workout", "push_workout_to_device"):
            self.assertFalse(getattr(garmin, method).await_count)

    async def test_update_plan_only_persists_local_plan_and_never_calls_garmin(self):
        vault = mock.AsyncMock()
        vault.update_training_plan.return_value = {"plan_id": "plan-123", "revision": 2}
        garmin = mock.AsyncMock()
        with mock.patch(
            "api.full_read_write.get_services",
            return_value=(vault, garmin, None, None),
        ):
            result = await index.garmin_update_training_plan(
                "plan-123", "Updated plan", [_session()], expected_revision=1,
            )

        self.assertEqual(result["revision"], 2)
        vault.update_training_plan.assert_awaited_once()
        self.assertEqual(vault.update_training_plan.await_args.args[2]["provider_writes"], 0)
        for method in ("upload_workout", "schedule_workout", "push_workout_to_device"):
            self.assertFalse(getattr(garmin, method).await_count)

    async def test_preview_session_payload_is_directly_convertible_to_garmin_workout_dto(self):
        preview = await index.garmin_preview_running_plan("Plan conversion", [_session()])
        stored_session = preview["sessions"][0]
        structured = StructuredWorkout.model_validate(stored_session["workout"])
        garmin_dto = to_garmin_dto(structured)

        self.assertEqual(stored_session["date"], "2026-12-07")
        self.assertEqual(garmin_dto["workoutName"], "Easy Run")
        self.assertEqual(garmin_dto["sportType"]["sportTypeKey"], "running")
        self.assertEqual(garmin_dto["workoutSegments"][0]["workoutSteps"][0]["endConditionValue"], 1800.0)
        self.assertEqual(preview["provider_writes"], 0)

    async def test_preview_does_not_initialise_provider_services(self):
        with mock.patch("api.full_read_write.get_services") as get_services:
            result = await index.garmin_preview_running_plan("Preview only", [_session()])
        self.assertEqual(result["provider_writes"], 0)
        get_services.assert_not_called()

    async def test_get_one_saved_plan_session_returns_workout_without_provider_writes(self):
        session = _session()
        vault = mock.AsyncMock()
        vault.get_training_plan.return_value = {
            "plan_id": "plan-123",
            "name": "Base plan",
            "revision": 3,
            "sessions": [session],
        }
        garmin = mock.AsyncMock()
        with mock.patch(
            "api.full_read_write.get_services",
            return_value=(vault, garmin, None, None),
        ):
            result = await index.garmin_get_training_plan_session("plan-123", "2026-12-07")

        self.assertEqual(result["session"], session)
        self.assertEqual(result["plan_revision"], 3)
        self.assertEqual(result["provider_writes"], 0)
        vault.get_training_plan.assert_awaited_once_with("training-plan-tool-principal", "plan-123")
        for method_name in ("upload_workout", "schedule_workout", "push_workout_to_device"):
            self.assertFalse(getattr(garmin, method_name).await_count)

    async def test_get_plan_session_rejects_invalid_or_noncanonical_date_before_storage(self):
        for day in ("2026-2-07", "2026-02-30", 20261207):
            with self.subTest(day=day):
                with mock.patch("api.full_read_write.get_services") as get_services:
                    with self.assertRaisesRegex(ValueError, "YYYY-MM-DD"):
                        await index.garmin_get_training_plan_session("plan-123", day)
                get_services.assert_not_called()

    async def test_get_plan_session_reports_missing_date(self):
        vault = mock.AsyncMock()
        vault.get_training_plan.return_value = {"sessions": [_session()]}
        with mock.patch(
            "api.full_read_write.get_services",
            return_value=(vault, mock.AsyncMock(), None, None),
        ):
            with self.assertRaisesRegex(KeyError, "No session found"):
                await index.garmin_get_training_plan_session("plan-123", "2026-12-08")

    async def test_get_plan_session_rejects_duplicate_date_entries(self):
        session = _session()
        vault = mock.AsyncMock()
        vault.get_training_plan.return_value = {"sessions": [session, session]}
        with mock.patch(
            "api.full_read_write.get_services",
            return_value=(vault, mock.AsyncMock(), None, None),
        ):
            with self.assertRaisesRegex(ValueError, "duplicate sessions"):
                await index.garmin_get_training_plan_session("plan-123", "2026-12-07")

    async def test_get_plan_session_rejects_malformed_workout_payload(self):
        vault = mock.AsyncMock()
        vault.get_training_plan.return_value = {
            "sessions": [{"date": "2026-12-07", "workout": None}],
        }
        with mock.patch(
            "api.full_read_write.get_services",
            return_value=(vault, mock.AsyncMock(), None, None),
        ):
            with self.assertRaisesRegex(ValueError, "no valid structured workout"):
                await index.garmin_get_training_plan_session("plan-123", "2026-12-07")

    async def test_delete_requires_explicit_confirmation_before_storage_access(self):
        with mock.patch("api.full_read_write.get_services") as get_services:
            with self.assertRaisesRegex(PermissionError, "explicit approval"):
                await index.garmin_delete_training_plan(
                    "plan-123", expected_revision=1, approved=False,
                )
        get_services.assert_not_called()

    def test_plan_mutation_tools_advertise_write_semantics(self):
        tools = index.mcp._tool_manager._tools
        for name in ("garmin_create_training_plan", "garmin_update_training_plan"):
            annotations = tools[name].annotations
            self.assertFalse(annotations.readOnlyHint)
            self.assertFalse(annotations.destructiveHint)
        self.assertTrue(tools["garmin_delete_training_plan"].annotations.destructiveHint)
        for name in ("garmin_list_training_plans", "garmin_get_training_plan", "garmin_get_training_plan_session", "garmin_preview_running_plan"):
            self.assertTrue(tools[name].annotations.readOnlyHint)


    async def test_plan_comparison_can_use_immutable_publish_manifest_snapshot(self):
        historical = _session(name="Original Easy Run")
        current = _session(name="Later Edited Tempo")
        vault = mock.AsyncMock()
        vault.get_training_plan.return_value = {
            "plan_id": "plan-123", "revision": 5, "sessions": [current],
        }
        vault.get_training_block_publish_manifest.return_value = {
            "manifest_id": "manifest-123", "plan_id": "plan-123",
            "plan_revision": 4, "start_date": "2026-12-07", "end_date": "2026-12-07",
            "sessions": [{"date": "2026-12-07", "session_snapshot": historical}],
        }
        garmin = mock.AsyncMock()
        garmin.get_calendar.return_value = []
        garmin.read_data.return_value = {"activities": [], "has_more": False}
        with mock.patch(
            "api.full_read_write.get_services",
            return_value=(vault, garmin, None, None),
        ):
            result = await index.garmin_compare_plan(
                "plan-123", "2026-12-07", "2026-12-07",
                publish_manifest_id="manifest-123",
            )
        self.assertEqual(result["plan_source"], "published_manifest_snapshot")
        self.assertEqual(result["source_plan_revision"], 4)
        self.assertEqual(result["publish_manifest_id"], "manifest-123")




    async def test_publish_block_dry_run_never_calls_garmin_writes(self):
        vault = mock.AsyncMock()
        vault.get_training_plan.return_value = {
            "plan_id": "plan-123", "revision": 4,
            "sessions": [_session()],
        }
        garmin = mock.AsyncMock()
        garmin.get_calendar.return_value = []
        with mock.patch("api.full_read_write.get_services", return_value=(vault, garmin, None, None)):
            result = await index.garmin_publish_block(
                "plan-123", "2026-12-07", "2026-12-07", dry_run=True,
            )
        self.assertTrue(result["dry_run"])
        self.assertEqual(result["sessions"][0]["status"], "ready")
        garmin.upload_workout.assert_not_awaited()
        garmin.schedule_workout.assert_not_awaited()

    async def test_publish_block_requires_explicit_approval(self):
        vault = mock.AsyncMock()
        vault.get_training_plan.return_value = {"revision": 1, "sessions": [_session()]}
        garmin = mock.AsyncMock()
        garmin.get_calendar.return_value = []
        settings = {"write_modes": {"garmin": "ask"}}
        with (
            mock.patch("api.full_read_write.get_services", return_value=(vault, garmin, None, None)),
            mock.patch("api.integration_settings.get_settings", new=mock.AsyncMock(return_value=settings)),
            mock.patch("api.request_identity.require_scope"),
        ):
            with self.assertRaisesRegex(PermissionError, "per-publication approval"):
                await index.garmin_publish_block(
                    "plan-123", "2026-12-07", "2026-12-07",
                    dry_run=False, approved=False,
                )
        garmin.upload_workout.assert_not_awaited()
        garmin.schedule_workout.assert_not_awaited()

    async def test_publish_block_always_requires_per_publication_approval_even_in_always_mode(self):
        vault = mock.AsyncMock()
        garmin = mock.AsyncMock()
        settings = {"write_modes": {"garmin": "always"}}
        with (
            mock.patch("api.full_read_write.get_services", return_value=(vault, garmin, None, None)),
            mock.patch("api.integration_settings.get_settings", new=mock.AsyncMock(return_value=settings)),
            mock.patch("api.request_identity.require_scope"),
        ):
            with self.assertRaisesRegex(PermissionError, "per-publication approval"):
                await index.garmin_publish_block(
                    "plan-123", "2026-12-07", "2026-12-07",
                    dry_run=False, approved=False,
                )
        vault.get_training_plan.assert_not_awaited()
        garmin.upload_workout.assert_not_awaited()
        garmin.schedule_workout.assert_not_awaited()


    async def test_publish_block_uploads_and_schedules_with_deterministic_keys(self):
        vault = mock.AsyncMock()
        vault.get_training_plan.return_value = {
            "plan_id": "plan-123", "revision": 4,
            "sessions": [_session()],
        }
        garmin = mock.AsyncMock()
        garmin.get_calendar.return_value = []
        garmin.upload_workout.return_value = {"workout_id": 321, "verified_in_connect": True}
        garmin.schedule_workout.return_value = {"verified": True}
        manifest_store = {}
        async def get_manifest(_principal, manifest_id):
            import copy
            return copy.deepcopy(manifest_store.get(manifest_id))
        async def save_manifest(_principal, manifest_id, record):
            import copy
            manifest_store[manifest_id] = copy.deepcopy(record)
            return record
        vault.get_training_block_publish_manifest.side_effect = get_manifest
        vault.save_training_block_publish_manifest.side_effect = save_manifest
        settings = {"write_modes": {"garmin": "ask"}}
        with (
            mock.patch("api.full_read_write.get_services", return_value=(vault, garmin, None, None)),
            mock.patch("api.integration_settings.get_settings", new=mock.AsyncMock(return_value=settings)),
            mock.patch("api.request_identity.require_scope"),
        ):
            result = await index.garmin_publish_block(
                "plan-123", "2026-12-07", "2026-12-07",
                dry_run=False, approved=True,
            )
            rerun = await index.garmin_publish_block(
                "plan-123", "2026-12-07", "2026-12-07",
                dry_run=False, approved=True,
            )
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["sessions"][0]["workout_id"], 321)
        self.assertEqual(rerun["sessions"][0]["status"], "scheduled")
        self.assertEqual(garmin.upload_workout.await_count, 1)
        self.assertEqual(garmin.schedule_workout.await_count, 1)
        stored_manifest = next(iter(manifest_store.values()))
        self.assertEqual(stored_manifest["sessions"][0]["session_snapshot"], _session())
        upload_kwargs = garmin.upload_workout.await_args.kwargs
        schedule_kwargs = garmin.schedule_workout.await_args.kwargs
        self.assertTrue(upload_kwargs["approved"])
        self.assertTrue(schedule_kwargs["approved"])
        self.assertTrue(upload_kwargs["idempotency_key"].startswith("planpub-upload-"))
        self.assertTrue(schedule_kwargs["idempotency_key"].startswith("planpub-schedule-"))
        vault.save_training_block_publish_manifest.assert_awaited()


    async def test_race_readiness_passes_required_date_range_to_garmin_predictions(self):
        vault = mock.AsyncMock()
        garmin = mock.AsyncMock()
        garmin.read_data.return_value = {"racePredictions": []}
        with mock.patch(
            "api.full_read_write.get_services",
            return_value=(vault, garmin, None, None),
        ), mock.patch("api.index._garmin_activity_range", return_value=[]):
            await index.garmin_race_readiness(
                "2027-03-14", 7200, "2026-11-01", "2026-12-08",
            )
        garmin.read_data.assert_awaited_once_with(
            "training-plan-tool-principal", "get_race_predictions",
            "2026-11-01", "2026-12-08", "daily",
        )


    async def test_capability_catalogue_lists_allowlisted_and_unexposed_public_methods(self):
        class RawGarmin:
            def get_activity(self, activity_id: int):
                return {}
            def update_workout(self, workout_id: int):
                return {}
            def _private_helper(self):
                return None

        class Adapter:
            def __init__(self):
                self.client = RawGarmin()
            def get_activity(self, activity_id: int):
                return self.client.get_activity(activity_id)

        class Context:
            async def __aenter__(self):
                return Adapter()
            async def __aexit__(self, *_args):
                return None

        class Garmin:
            READ_METHODS = {"get_activity"}
            def workout_client(self, _principal):
                return Context()

        with mock.patch(
            "api.full_read_write.get_services",
            return_value=(mock.AsyncMock(), Garmin(), None, None),
        ):
            result = await index.garmin_list_capabilities(include_unexposed=True)

        by_name = {item["name"]: item for item in result["methods"]}
        self.assertEqual(by_name["get_activity"]["status"], "exposed_allowlisted")
        self.assertEqual(by_name["get_activity"]["example"], {"activity_id": 123})
        self.assertEqual(by_name["update_workout"]["status"], "installed_but_not_exposed")
        self.assertEqual(by_name["update_workout"]["category"], "write_or_admin_unexposed")
        self.assertIn("never invoke", by_name["update_workout"]["side_effects"])
        self.assertNotIn("_private_helper", by_name)


if __name__ == "__main__":
    unittest.main()
