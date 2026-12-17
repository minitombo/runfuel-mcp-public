"""Per-principal Garmin Connect login and encrypted token archive handling."""
from __future__ import annotations

import asyncio
import base64
import io
import os
import secrets
import time
import tarfile
import tempfile
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from garminconnect import Garmin

from runfuel.security.storage import ProviderVault
from runfuel.providers.garmin.workout_adapter import GarminWorkoutClient
from runfuel.providers.garmin.activity_track import _fit_bytes_from_archive, parse_fit_activity, MAX_TRACK_POINTS


class GarminAuthError(RuntimeError):
    pass


def _download_activity_with_diagnostics(client, activity_id: int) -> dict:
    """Download the original Garmin FIT archive and capture safe HTTP metadata.

    garminconnect 0.3.20 defaults download_activity() to TCX, not ORIGINAL.
    Explicitly request ORIGINAL so the parser receives Garmin's ZIP archive.
    Observe the authenticated Requests session used by garminconnect; do not
    log response content, headers, query strings, cookies or credentials.
    """
    garmin_client = getattr(client, "client", None)
    transport = getattr(garmin_client, "client", None)
    session = getattr(transport, "_api_session", None)
    original_request = getattr(session, "request", None)
    captured: dict = {}
    patched = False

    if callable(original_request):
        def capture_request(*args, **kwargs):
            response = original_request(*args, **kwargs)
            headers = getattr(response, "headers", {}) or {}
            response_url = getattr(response, "url", None)
            response_path = urlsplit(str(response_url)).path if response_url else None
            content = getattr(response, "content", b"")
            history = getattr(response, "history", None) or []
            captured.update({
                "http_status": getattr(response, "status_code", None),
                "content_type": headers.get("Content-Type") or headers.get("content-type"),
                "content_encoding": headers.get("Content-Encoding") or headers.get("content-encoding"),
                "body_length": len(content) if content is not None else None,
                "body_prefix_hex": bytes(content[:8]).hex() if content is not None else None,
                "url_path": response_path,
                "redirected": bool(history),
                "redirect_count": len(history),
            })
            return response

        try:
            session.request = capture_request
            patched = True
        except (AttributeError, TypeError):
            pass

    try:
        body = client.download_activity(
            int(activity_id),
            dl_fmt=Garmin.ActivityDownloadFormat.ORIGINAL,
        )
    finally:
        if patched:
            session.request = original_request

    return {
        "__garmin_download_response__": True,
        "body": body,
        "auth_mode": "garmin_connect",
        **captured,
    }

def _archive_tokens(client) -> str:
    with tempfile.TemporaryDirectory(prefix="runfuel-garmin-") as folder:
        client.client.dump(folder)
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for root, _, files in os.walk(folder):
                for name in files:
                    path = os.path.join(root, name)
                    archive.add(path, arcname=os.path.relpath(path, folder), recursive=False)
        return base64.b64encode(buffer.getvalue()).decode("ascii")


def _restore_tokens(archive_data: str, folder: str) -> None:
    try:
        raw = base64.b64decode(archive_data, validate=True)
        if len(raw) > 1_000_000:
            raise ValueError("Token archive is too large.")
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
            members = archive.getmembers()
            for member in members:
                if not member.isfile() or member.name.startswith("/") or ".." in member.name.split("/"):
                    raise ValueError("Invalid token archive entry.")
            archive.extractall(folder, members=members, filter="data")
    except (ValueError, tarfile.TarError):
        raise GarminAuthError("Stored Garmin session could not be loaded.") from None


class GarminService:
    READ_METHODS = {
        "get_devices", "get_workout_types", "get_activities", "get_activities_by_date", "search_activities", "get_activity", "get_activity_splits",
        "get_activity_gps", "download_activity", "get_activity_details", "get_activity_hr_in_timezones",
        "get_activity_workouts", "get_heart_rate_zones",
        "get_heart_rate", "get_spo2", "get_weight_goals", "get_wellness_activities",
        "get_fitness_age", "get_menstrual_cycle", "get_menstrual_day",
        "get_lactate_threshold", "get_race_predictions", "get_personal_record",
        "get_gear_list", "get_gear_details", "get_gear_stats", "get_gear_activities",
        "get_activity_weather",
        "get_max_metrics_range", "get_endurance_score", "get_running_tolerance",
        "get_hill_score", "get_training_readiness_range", "get_weekly_training_status",
        "get_heat_altitude_acclimation_range", "get_cycling_ability_range",
        "get_running_economy_range", "get_stamina_curve", "get_critical_swim_speed_range",
        "get_power_curve", "get_fitness_age_daily", "get_fitness_age_weekly",
        "get_training_load_activities", "get_weekly_activity_stats", "get_fastest_splits",
        "get_activity_typed_splits", "get_activity_step_details", "get_activity_laps",
        "get_activity_power_in_timezones", "get_activity_exercise_sets", "get_available_metrics",
        "get_activity_gear", "get_activity_gear_v2", "get_calendar_events", "get_upcoming_events",
        "get_active_training_plans", "get_training_plans", "get_training_plan_by_id",
        "get_training_plan_tasks", "get_max_metrics_latest", "get_current_biometrics",
        "get_calendar_week", "get_calendar_year", "get_calendar_event", "get_primary_event",
        "get_courses", "get_course", "get_course_favorites", "get_pace_bands",
        "get_fitnessage_data", "get_fitness_age_details", "get_heat_altitude_acclimation",
        "get_cycling_ability", "get_running_economy", "get_critical_swim_speed",
        "get_one_rep_max", "get_one_rep_max_history", "get_activity_power_curve",
        "get_progress_summary_between_dates",
        "get_daily_summary", "get_daily_summaries", "get_sleep", "get_sleep_summaries",
        "get_hrv", "get_hrv_summaries", "get_training_status",
        "get_training_readiness", "get_steps", "get_body_battery", "get_resting_hr",
        "get_stress", "get_weight", "get_hydration", "get_body_composition",
        "get_nutrition_food_log", "get_nutrition_meals",
    }

    def __init__(self, vault: ProviderVault, *, is_cn: bool = False):
        self.vault = vault
        self.is_cn = is_cn

    async def connect(self, principal: str, email: str | None = None, password: str | None = None,
                      mfa_code: str | None = None) -> dict:
        if not mfa_code:
            if not isinstance(email, str) or not email.strip() or len(email) > 256:
                raise ValueError("A valid Garmin email is required.")
            if not isinstance(password, str) or not password or len(password) > 1024:
                raise ValueError("A valid Garmin password is required.")

        async with self.vault.refresh_lock(principal, "garmin"):
            if mfa_code:
                pending = await self.vault.get_pending_auth(principal, "garmin")
                if pending is None:
                    raise GarminAuthError("No pending Garmin MFA challenge exists. Start Garmin sign-in again.")
                client = Garmin(is_cn=self.is_cn)
                try:
                    await asyncio.to_thread(client.resume_login, pending["client_state"], mfa_code)
                except Exception:
                    # Keep the encrypted challenge state so a valid code can be retried.
                    raise GarminAuthError("Garmin did not accept that MFA code. Check the current code and retry.") from None
            else:
                client = Garmin(
                    email=email.strip(), password=password, is_cn=self.is_cn,
                    return_on_mfa=True,
                )
                try:
                    status, client_state = await asyncio.to_thread(client.login)
                except Exception:
                    raise GarminAuthError("Garmin sign-in failed. Check credentials or connection.") from None
                if status == "needs_mfa":
                    await self.vault.save_pending_auth(principal, "garmin", {
                        "client_state": client_state, "is_cn": self.is_cn,
                    }, ttl_seconds=600)
                    return {
                        "connected": False, "mfa_required": True, "expires_in_seconds": 600,
                        "message": "Garmin sent an MFA challenge. Submit the current code using garmin_connect_account.",
                    }

            archive = await asyncio.to_thread(_archive_tokens, client)
            await self.vault.save_session(principal, "garmin", {
                "token_archive": archive, "is_cn": self.is_cn,
            })
            await self.vault.delete_pending_auth(principal, "garmin")
        return {"connected": True, "mfa_required": False}

    async def status(self, principal: str) -> dict:
        record = await self.vault.get_session(principal, "garmin")
        pending = await self.vault.get_pending_auth(principal, "garmin")
        return {
            "connected": bool(record), "mfa_pending": bool(pending),
            "region": "china" if record and record.get("is_cn") else "international",
        }

    async def disconnect(self, principal: str) -> dict:
        await self.vault.delete_session(principal, "garmin")
        await self.vault.delete_pending_auth(principal, "garmin")
        return {"connected": False}

    @asynccontextmanager
    async def workout_client(self, principal: str):
        record = await self.vault.get_session(principal, "garmin")
        if record is None:
            raise GarminAuthError("Garmin Connect is not connected.")
        async with self.vault.refresh_lock(principal, "garmin", timeout=60.0):
            # Reload after acquiring the lock so the client sees any token rotation
            # saved by the previous request.
            record = await self.vault.get_session(principal, "garmin")
            if record is None:
                raise GarminAuthError("Garmin Connect is not connected.")
            with tempfile.TemporaryDirectory(prefix="runfuel-garmin-") as folder:
                await asyncio.to_thread(_restore_tokens, record["token_archive"], folder)
                client = Garmin(is_cn=bool(record.get("is_cn", self.is_cn)))
                try:
                    await asyncio.to_thread(client.login, folder)
                except Exception:
                    raise GarminAuthError("Garmin session expired or was rejected. Reconnect Garmin.") from None
                try:
                    yield GarminWorkoutClient(client)
                finally:
                    # Persist refreshed OAuth tokens even if the requested read/write failed.
                    archive = await asyncio.to_thread(_archive_tokens, client)
                    await self.vault.save_session(principal, "garmin", {
                        "token_archive": archive, "is_cn": bool(record.get("is_cn", self.is_cn)),
                    })

    async def read_data(self, principal: str, method: str, *args, **kwargs):
        await self.vault.require_read(principal, "garmin")
        if method not in self.READ_METHODS:
            raise ValueError("Unsupported Garmin read operation.")
        async with self.workout_client(principal) as client:
            if method == "download_activity":
                activity_id = args[0] if args else kwargs.get("activity_id")
                return await asyncio.to_thread(
                    _download_activity_with_diagnostics, client, activity_id,
                )
            function = getattr(client, method)
            return await asyncio.to_thread(function, *args, **kwargs)

    async def get_activity_fit_records(self, principal: str, activity_id: int) -> dict:
        """Return full-resolution FIT metrics internally for derived analysis; never include GPS points."""
        if isinstance(activity_id, bool) or not isinstance(activity_id, int) or activity_id <= 0:
            raise ValueError("activity_id must be a positive integer.")
        await self.vault.require_read(principal, "garmin")
        async with self.workout_client(principal) as client:
            download = await asyncio.to_thread(
                _download_activity_with_diagnostics, client, activity_id,
            )
        fit_bytes = _fit_bytes_from_archive(download)
        result = await asyncio.to_thread(
            parse_fit_activity, fit_bytes, None, include_points=False,
        )
        return {"activity_id": activity_id, **result}

    async def get_activity_track(self, principal: str, activity_id: int,
                                 max_points: int = MAX_TRACK_POINTS) -> dict:
        """Read original FIT metrics and GPS points; indoor records remain available."""
        if isinstance(activity_id, bool) or not isinstance(activity_id, int) or activity_id <= 0:
            raise ValueError("activity_id must be a positive integer.")
        if isinstance(max_points, bool) or not isinstance(max_points, int) or not 1 <= max_points <= MAX_TRACK_POINTS:
            raise ValueError(f"max_points must be between 1 and {MAX_TRACK_POINTS}.")
        await self.vault.require_read(principal, "garmin")
        async with self.workout_client(principal) as client:
            download = await asyncio.to_thread(
                _download_activity_with_diagnostics, client, activity_id,
            )
        fit_bytes = _fit_bytes_from_archive(download)
        result = await asyncio.to_thread(parse_fit_activity, fit_bytes, max_points)
        return {"activity_id": activity_id, **result}

    async def get_workout(self, principal: str, workout_id: int) -> dict:
        await self.vault.require_read(principal, "garmin")
        async with self.workout_client(principal) as client:
            return await asyncio.to_thread(client.get_workout, workout_id)

    async def get_workouts(self, principal: str, start: int = 0, limit: int = 100, *,
                            order_by: str | None = None, order_seq: str | None = None,
                            include_atp: bool | None = None) -> list[dict]:
        await self.vault.require_read(principal, "garmin")
        async with self.workout_client(principal) as client:
            return await asyncio.to_thread(
                client.get_workouts, start, limit,
                order_by=order_by, order_seq=order_seq, include_atp=include_atp,
            )

    async def get_workout_count(self, principal: str, include_atp: bool = False) -> dict:
        await self.vault.require_read(principal, "garmin")
        async with self.workout_client(principal) as client:
            return await asyncio.to_thread(client.get_workout_count, include_atp)

    async def get_all_workouts(self, principal: str, *, limit: int = 100,
                               include_atp: bool = False, overlap: int = 20,
                               max_passes: int = 3) -> dict:
        await self.vault.require_read(principal, "garmin")
        async with self.workout_client(principal) as client:
            return await asyncio.to_thread(
                client.get_all_workouts, limit=limit, include_atp=include_atp,
                overlap=overlap, max_passes=max_passes,
            )

    async def get_calendar(self, principal: str, start_date: str, end_date: str,
                          compact: bool = False) -> list[dict]:
        await self.vault.require_read(principal, "garmin")
        async with self.workout_client(principal) as client:
            return await asyncio.to_thread(
                client.get_calendar, start_date, end_date, compact=compact,
            )


    async def quick_add_nutrition_food(self, principal: str, *, day: str, meal_time: str,
                                       name: str, calories: float, carbs: float,
                                       protein: float, fat: float, idempotency_key: str,
                                       approved: bool) -> dict:
        async def action():
            async with self.workout_client(principal) as client:
                return await asyncio.to_thread(
                    client.quick_add_nutrition_food, day=day, meal_time=meal_time,
                    name=name, calories=calories, carbs=carbs, protein=protein, fat=fat,
                )
        return await self.vault.run_write(
            principal, "garmin", "quick_add_nutrition_food",
            idempotency_key, approved, action,
        )

    async def add_body_composition(self, principal: str, composition: dict,
                                   timestamp: str | None, *, idempotency_key: str,
                                   approved: bool) -> dict:
        async def action():
            async with self.workout_client(principal) as client:
                return await asyncio.to_thread(client.add_body_composition, composition, timestamp)
        return await self.vault.run_write(
            principal, "garmin", "add_body_composition", idempotency_key, approved, action,
        )

    async def add_weight(self, principal: str, value: float, unit: str, timestamp: str | None,
                         *, idempotency_key: str, approved: bool) -> dict:
        async def action():
            async with self.workout_client(principal) as client:
                return await asyncio.to_thread(client.add_weight, value, unit, timestamp)
        return await self.vault.run_write(
            principal, "garmin", "add_weight", idempotency_key, approved, action,
        )

    async def add_hydration(self, principal: str, milliliters: float, day: str, *,
                            idempotency_key: str, approved: bool) -> dict:
        async def action():
            async with self.workout_client(principal) as client:
                return await asyncio.to_thread(client.add_hydration, milliliters, day)
        return await self.vault.run_write(
            principal, "garmin", "add_hydration", idempotency_key, approved, action,
        )

    async def update_activity(self, principal: str, activity_id: int, *,
                              title: str | None, description: str | None,
                              idempotency_key: str, approved: bool) -> dict:
        async def action():
            async with self.workout_client(principal) as client:
                return await asyncio.to_thread(
                    client.update_activity, activity_id, title=title, description=description,
                )
        return await self.vault.run_write(
            principal, "garmin", "update_activity", idempotency_key, approved, action,
        )

    async def push_workout_to_device(self, principal: str, workout_id: int,
                                     device_id: int | None, *, idempotency_key: str,
                                     approved: bool) -> dict:
        async def action():
            async with self.workout_client(principal) as client:
                return await asyncio.to_thread(client.push_workout_to_device, workout_id, device_id)
        return await self.vault.run_write(
            principal, "garmin", "push_workout_to_device", idempotency_key, approved, action,
        )

    async def update_workout(self, principal: str, workout_id: int, workout, *,
                             idempotency_key: str, approved: bool) -> dict:
        async def action():
            async with self.workout_client(principal) as client:
                return await asyncio.to_thread(client.update_workout, workout_id, workout)
        return await self.vault.run_write(
            principal, "garmin", "update_workout", idempotency_key, approved, action,
        )

    async def delete_workout(self, principal: str, workout_id: int, *,
                             idempotency_key: str, approved: bool) -> dict:
        async def action():
            async with self.workout_client(principal) as client:
                return await asyncio.to_thread(client.delete_workout, workout_id)
        return await self.vault.run_write(
            principal, "garmin", "delete_workout", idempotency_key, approved, action,
        )

    async def unschedule_workout(self, principal: str, scheduled_workout_id: int, *,
                                 idempotency_key: str, approved: bool) -> dict:
        async def action():
            async with self.workout_client(principal) as client:
                return await asyncio.to_thread(client.unschedule_workout, scheduled_workout_id)
        return await self.vault.run_write(
            principal, "garmin", "unschedule_workout", idempotency_key, approved, action,
        )

    async def create_workout_draft(self, principal: str, workout, *,
                                   idempotency_key: str, approved: bool) -> dict:
        async def action():
            draft_id = secrets.token_urlsafe(24)
            record = {
                "draft_id": draft_id,
                "workout": workout.model_dump(mode="json"),
                "upload_status": "draft",
                "created_at": int(time.time()),
            }
            await self.vault.save_workout_draft(principal, draft_id, record)
            return record
        return await self.vault.run_write(
            principal, "garmin", "create_workout_draft",
            idempotency_key, approved, action,
        )

    async def get_workout_draft(self, principal: str, draft_id: str) -> dict:
        record = await self.vault.get_workout_draft(principal, draft_id)
        if record is None:
            raise LookupError("Workout draft was not found or has expired.")
        return record

    async def reschedule_workout(self, principal: str, scheduled_workout_id: int, new_date: str, *,
                                 idempotency_key: str, approved: bool) -> dict:
        async def action():
            async with self.workout_client(principal) as client:
                return await asyncio.to_thread(client.reschedule_workout, scheduled_workout_id, new_date)
        return await self.vault.run_write(
            principal, "garmin", "reschedule_workout", idempotency_key, approved, action,
        )

    async def update_heart_rate_zones(self, principal: str, zones: list[dict], *,
                                      idempotency_key: str, approved: bool) -> dict:
        async def action():
            async with self.workout_client(principal) as client:
                return await asyncio.to_thread(client.update_heart_rate_zones, zones)
        return await self.vault.run_write(
            principal, "garmin", "update_heart_rate_zones", idempotency_key, approved, action,
        )

    async def link_gear_to_activity(self, principal: str, gear_uuid: str, activity_id: int, *,
                                    idempotency_key: str, approved: bool) -> dict:
        async def action():
            async with self.workout_client(principal) as client:
                return await asyncio.to_thread(client.link_gear_to_activity, gear_uuid, activity_id)
        return await self.vault.run_write(
            principal, "garmin", "link_gear_to_activity", idempotency_key, approved, action,
        )

    async def create_calendar_note(self, principal: str, calendar_date: str, name: str, content: str = "", *,
                                   idempotency_key: str, approved: bool) -> dict:
        async def action():
            async with self.workout_client(principal) as client:
                return await asyncio.to_thread(client.create_calendar_note, calendar_date, name, content)
        return await self.vault.run_write(
            principal, "garmin", "create_calendar_note", idempotency_key, approved, action,
        )

    async def update_calendar_note(self, principal: str, note_id: int, calendar_date: str,
                                   name: str, content: str = "", *,
                                   idempotency_key: str, approved: bool) -> dict:
        async def action():
            async with self.workout_client(principal) as client:
                return await asyncio.to_thread(client.update_calendar_note, note_id, calendar_date, name, content)
        return await self.vault.run_write(
            principal, "garmin", "update_calendar_note", idempotency_key, approved, action,
        )

    async def delete_calendar_note(self, principal: str, note_id: int, calendar_date: str, *,
                                   idempotency_key: str, approved: bool) -> dict:
        async def action():
            async with self.workout_client(principal) as client:
                return await asyncio.to_thread(client.delete_calendar_note, note_id, calendar_date)
        return await self.vault.run_write(
            principal, "garmin", "delete_calendar_note", idempotency_key, approved, action,
        )

    async def upload_workout(self, principal: str, workout, *, idempotency_key: str, approved: bool) -> dict:
        async def action():
            async with self.workout_client(principal) as client:
                return await asyncio.to_thread(client.upload, workout)
        return await self.vault.run_write(
            principal, "garmin", "upload_workout", idempotency_key, approved, action,
        )

    async def schedule_workout(self, principal: str, workout_id: int, calendar_date: str,
                               *, idempotency_key: str, approved: bool) -> dict:
        async def action():
            async with self.workout_client(principal) as client:
                return await asyncio.to_thread(client.schedule, workout_id, calendar_date)
        return await self.vault.run_write(
            principal, "garmin", "schedule_workout", idempotency_key, approved, action,
        )
