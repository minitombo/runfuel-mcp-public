"""Unified RunFuel MCP tool server.

The current executable is local stdio mode. Remote HTTP transport must be
wrapped in the OAuth 2.1 resource-server middleware before it is exposed.
"""
from __future__ import annotations

import os
import inspect
from importlib.metadata import PackageNotFoundError, version
from datetime import date, timedelta

from mcp.server.fastmcp import FastMCP

from runfuel.identity import get_principal, set_principal
from runfuel.models.workout import StructuredWorkout
from runfuel.providers.garmin.auth import GarminService
from runfuel.providers.garmin.workout_adapter import from_garmin_dto
from runfuel.providers.myfitnesspal.service import MyFitnessPalService
from runfuel.providers.nutrition_bridge import NutritionBridgeService
from runfuel.security.storage import ProviderVault

mcp = FastMCP("RunFuel", host="0.0.0.0", streamable_http_path="/", json_response=True, stateless_http=True)
_vault = None
_mfp = None
_garmin = None


def _services():
    global _vault, _mfp, _garmin
    if _vault is None:
        _vault = ProviderVault()
        _mfp = MyFitnessPalService(_vault)
        _garmin = GarminService(_vault, is_cn=os.getenv("GARMIN_IS_CN", "false").lower() in {"1", "true", "yes"})
    return _vault, _mfp, _garmin


@mcp.tool()
async def mfp_connect_account(username: str, password: str) -> dict:
    """Connect this user's MyFitnessPal account using native mobile sign-in."""
    _, service, _ = _services()
    return await service.connect(get_principal(), username, password)


@mcp.tool()
async def mfp_connection_status() -> dict:
    """Return MyFitnessPal connection status without exposing credentials."""
    _, service, _ = _services()
    return await service.status(get_principal())


@mcp.tool()
async def mfp_create_cookie_link() -> dict:
    """Create a one-time browser link for read-only MyFitnessPal cookie compatibility."""
    from runfuel.providers.myfitnesspal.cookie_auth import create_connect_link
    return {"url": await create_connect_link(get_principal()), "expires_in_seconds": 600,
            "mode": "read_only_compatibility"}


@mcp.tool()
async def mfp_disconnect_account() -> dict:
    """Delete this user's stored MyFitnessPal session."""
    _, service, _ = _services()
    return await service.disconnect(get_principal())


@mcp.tool()
async def garmin_connect_account(email: str | None = None, password: str | None = None,
                                 mfa_code: str | None = None) -> dict:
    """Connect Garmin Connect. If MFA is requested, submit the current code with the login details."""
    _, _, service = _services()
    return await service.connect(get_principal(), email, password, mfa_code)


@mcp.tool()
async def garmin_connection_status() -> dict:
    """Return Garmin connection status without exposing tokens."""
    _, _, service = _services()
    return await service.status(get_principal())


@mcp.tool()
async def garmin_disconnect_account() -> dict:
    """Delete this user's stored Garmin session."""
    _, _, service = _services()
    return await service.disconnect(get_principal())


@mcp.tool()
async def runfuel_connection_status() -> dict:
    """Show both provider connection states and Nutrition bridge readiness without exposing credentials."""
    vault, mfp, garmin = _services()
    principal = get_principal()
    mfp_status = await mfp.status(principal)
    garmin_status = await garmin.status(principal)
    mfp_permissions = await vault.get_permissions(principal, "myfitnesspal")
    garmin_permissions = await vault.get_permissions(principal, "garmin")
    bridge_enabled = await vault.get_nutrition_bridge_enabled(principal)
    native_mfp = bool(mfp_status.get("connected") and mfp_status.get("method") == "native")
    mfp_read = bool(mfp_permissions.get("read_enabled"))
    garmin_connected = bool(garmin_status.get("connected"))
    garmin_read = bool(garmin_permissions.get("read_enabled"))
    garmin_write = bool(garmin_permissions.get("write_enabled"))
    ready_for_preview = native_mfp and garmin_connected and mfp_read and garmin_read
    ready_for_sync = ready_for_preview and garmin_write and bridge_enabled
    return {
        "myfitnesspal": mfp_status,
        "garmin": garmin_status,
        "permissions": {
            "myfitnesspal": mfp_permissions,
            "garmin": garmin_permissions,
        },
        "nutrition_bridge": {
            "enabled": bridge_enabled,
            "ready_for_preview": ready_for_preview,
            "ready_for_sync": ready_for_sync,
            "requirements": {
                "native_myfitnesspal_sign_in": native_mfp,
                "myfitnesspal_connected": bool(mfp_status.get("connected")),
                "garmin_connected": garmin_connected,
                "myfitnesspal_read_enabled": mfp_read,
                "garmin_read_enabled": garmin_read,
                "garmin_write_enabled": garmin_write,
            },
        },
    }

@mcp.tool()
async def provider_permissions(provider: str, read_enabled: bool | None = None,
                               write_enabled: bool | None = None) -> dict:
    """Read or deliberately change independent provider read/write switches. Writes default off."""
    vault, _, _ = _services()
    principal = get_principal()
    if read_enabled is None and write_enabled is None:
        return {"provider": provider, "permissions": await vault.get_permissions(principal, provider)}
    if read_enabled is None or write_enabled is None:
        raise ValueError("Set both read_enabled and write_enabled together.")
    return {"provider": provider, "permissions": await vault.set_permissions(
        principal, provider, read_enabled=read_enabled, write_enabled=write_enabled,
    )}


@mcp.tool()
async def mfp_get_diary(day: str, types: str = "food_entry") -> dict:
    """Read a selected MyFitnessPal diary date. Supports food_entry and exercise_entry."""
    _, service, _ = _services()
    return await service.get_diary(get_principal(), day, types)


@mcp.tool()
async def mfp_get_exercise(day: str) -> dict:
    """Read MyFitnessPal exercise diary entries for a selected date."""
    _, service, _ = _services()
    return await service.get_diary(get_principal(), day, types="exercise_entry")


@mcp.tool()
async def mfp_search_foods(query: str, limit: int = 20) -> dict:
    """Search MyFitnessPal foods and serving-size choices."""
    _, service, _ = _services()
    return await service.search_foods(get_principal(), query, limit)


@mcp.tool()
async def mfp_get_food(food_id: str) -> dict:
    """Retrieve full nutrition and serving-size details for a MyFitnessPal food."""
    _, service, _ = _services()
    return await service.get_food(get_principal(), food_id)


@mcp.tool()
async def mfp_get_goals() -> dict:
    """Read current MyFitnessPal nutrient goals."""
    _, service, _ = _services()
    return await service.get_goals(get_principal())


@mcp.tool()
async def mfp_get_weight(start_date: str | None = None, end_date: str | None = None) -> dict:
    """Read MyFitnessPal weight measurements, optionally filtered by date."""
    _, service, _ = _services()
    return await service.get_weight(get_principal(), start_date, end_date)


@mcp.tool()
async def mfp_get_water(day: str) -> dict:
    """Read the selected day's MyFitnessPal water total in millilitres."""
    _, service, _ = _services()
    return await service.get_water(get_principal(), day)


@mcp.tool()
async def mfp_quick_add(day: str, meal_name: str, name: str, calories: float,
                        protein: float, carbohydrates: float, fat: float,
                        idempotency_key: str, fiber: float | None = None,
                        approved: bool = False) -> dict:
    """Log an estimated meal without searching individual foods.

    Use when the meal is homemade, restaurant food, photo-estimated, or too
    complicated to break into reliable catalogue ingredients. Claude should
    estimate calories AND protein/carbohydrates/fat, state uncertainty to the
    user, and obtain approval before calling this tool. This creates a private
    one-serving custom food in MyFitnessPal and logs it as one diary entry;
    it is not a native MFP Quick Add record. The custom food remains reusable.
    """
    _, service, _ = _services()
    return await service.quick_add(
        get_principal(), day=day, meal_name=meal_name, name=name,
        calories=calories, protein=protein, carbohydrates=carbohydrates, fat=fat,
        fiber=fiber, idempotency_key=idempotency_key, approved=approved,
    )


@mcp.tool()
async def mfp_add_food(day: str, meal_name: str, food_id: str, servings: float,
                       serving_unit: str, serving_value: float,
                       idempotency_key: str, approved: bool = False) -> dict:
    """Add a food diary entry. Requires write permission, explicit approval and a unique idempotency key."""
    _, service, _ = _services()
    return await service.add_food(
        get_principal(), day=day, meal_name=meal_name, food_id=food_id, servings=servings,
        serving_unit=serving_unit, serving_value=serving_value,
        idempotency_key=idempotency_key, approved=approved,
    )


@mcp.tool()
async def mfp_replace_food(entry_id: str, day: str, meal_name: str, food_id: str,
                           servings: float, serving_unit: str, serving_value: float,
                           idempotency_key: str, approved: bool = False) -> dict:
    """Replace a diary food safely: add and verify the new entry before deleting the old one."""
    _, service, _ = _services()
    return await service.replace_food(
        get_principal(), entry_id=entry_id, day=day, meal_name=meal_name,
        food_id=food_id, servings=servings, serving_unit=serving_unit,
        serving_value=serving_value, idempotency_key=idempotency_key, approved=approved,
    )


@mcp.tool()
async def mfp_delete_food(entry_id: str, day: str, idempotency_key: str,
                          approved: bool = False) -> dict:
    """Delete a food diary entry. Destructive; requires explicit approval and write permission."""
    _, service, _ = _services()
    return await service.delete_food(
        get_principal(), entry_id=entry_id, day=day,
        idempotency_key=idempotency_key, approved=approved,
    )


@mcp.tool()
async def mfp_add_weight(day: str, value: float, unit: str,
                         idempotency_key: str, approved: bool = False) -> dict:
    """Add or update a weight measurement for a date."""
    _, service, _ = _services()
    return await service.add_weight(
        get_principal(), day=day, value=value, unit=unit,
        idempotency_key=idempotency_key, approved=approved,
    )


@mcp.tool()
async def mfp_add_water(day: str, milliliters: float, idempotency_key: str,
                        approved: bool = False) -> dict:
    """Add water to the existing daily total without replacing prior consumption."""
    _, service, _ = _services()
    return await service.add_water(
        get_principal(), day=day, milliliters=milliliters,
        idempotency_key=idempotency_key, approved=approved,
    )


@mcp.tool()
async def mfp_update_goals(item: dict, idempotency_key: str, approved: bool = False) -> dict:
    """Update nutrient goals. MyFitnessPal stamps the effective start date at write time."""
    _, service, _ = _services()
    return await service.update_goals(
        get_principal(), item=item, idempotency_key=idempotency_key, approved=approved,
    )


@mcp.tool()
async def mfp_create_exercise(description: str, exercise_type: str = "cardio", mets: float = 8.0,
                              idempotency_key: str = "", approved: bool = False) -> dict:
    """Create a custom MyFitnessPal exercise catalogue item."""
    _, service, _ = _services()
    return await service.create_exercise(
        get_principal(), description=description, exercise_type=exercise_type, mets=mets,
        idempotency_key=idempotency_key, approved=approved,
    )


@mcp.tool()
async def mfp_log_exercise(day: str, exercise_id: str, duration_seconds: int, calories: float,
                           idempotency_key: str, approved: bool = False) -> dict:
    """Log an exercise diary entry using an existing MyFitnessPal exercise ID."""
    _, service, _ = _services()
    return await service.log_exercise(
        get_principal(), day=day, exercise_id=exercise_id, duration_seconds=duration_seconds,
        calories=calories, idempotency_key=idempotency_key, approved=approved,
    )


@mcp.tool()
async def mfp_delete_exercise(entry_id: str, day: str, idempotency_key: str,
                              approved: bool = False) -> dict:
    """Delete an exercise diary entry. Destructive; requires explicit approval."""
    _, service, _ = _services()
    return await service.delete_exercise(
        get_principal(), entry_id=entry_id, day=day,
        idempotency_key=idempotency_key, approved=approved,
    )


@mcp.tool()
async def garmin_create_workout(workout: dict, idempotency_key: str,
                                 approved: bool = False) -> dict:
    """Validate and save an encrypted provider-neutral workout draft without uploading it."""
    _, _, service = _services()
    parsed = StructuredWorkout.model_validate(workout)
    record = await service.create_workout_draft(
        get_principal(), parsed, idempotency_key=idempotency_key, approved=approved,
    )
    return {"valid": True, **record}


@mcp.tool()
async def garmin_get_workout_draft(draft_id: str) -> dict:
    """Retrieve this user's encrypted internal workout draft and its upload status."""
    _, _, service = _services()
    return await service.get_workout_draft(get_principal(), draft_id)


@mcp.tool()
async def garmin_upload_saved_workout(draft_id: str, idempotency_key: str,
                                      approved: bool = False) -> dict:
    """Upload a previously saved internal workout draft and update its status after verification."""
    _, _, service = _services()
    record = await service.get_workout_draft(get_principal(), draft_id)
    parsed = StructuredWorkout.model_validate(record["workout"])
    result = await service.upload_workout(
        get_principal(), parsed, idempotency_key=idempotency_key, approved=approved,
    )
    record["upload_status"] = "uploaded_and_verified" if result.get("verified_in_connect") else "upload_unverified"
    record["garmin_workout_id"] = result.get("workout_id")
    record["last_upload_result"] = result
    await service.vault.save_workout_draft(get_principal(), draft_id, record)
    return {"draft_id": draft_id, **result, "upload_status": record["upload_status"]}


@mcp.tool()
async def garmin_upload_workout(workout: dict, idempotency_key: str,
                                approved: bool = False) -> dict:
    """Upload a structured workout to Garmin Connect and verify retrieval.

    Each ordinary step must include duration_type and duration_value, for
    example: {"name": "Easy", "duration_type": "time", "duration_value": 300}.
    Use duration_type="open" without duration_value for an open-ended step.
    Repeat groups use duration_type="repetitions", repetitions, and nested steps.
    """
    _, _, service = _services()
    parsed = StructuredWorkout.model_validate(workout)
    return await service.upload_workout(
        get_principal(), parsed, idempotency_key=idempotency_key, approved=approved,
    )


@mcp.tool()
async def garmin_get_body_composition(start_date: str, end_date: str) -> dict:
    """Read Garmin body-composition measurements for a date range up to 366 days."""
    _, _, service = _services()
    return await service.read_data(get_principal(), "get_body_composition", start_date, end_date)


@mcp.tool()
async def garmin_add_body_composition(composition: dict, idempotency_key: str,
                                     timestamp: str | None = None,
                                     approved: bool = False) -> dict:
    """Upload a body-composition measurement FIT file and retrieve the date's read-back."""
    _, _, service = _services()
    return await service.add_body_composition(
        get_principal(), composition, timestamp,
        idempotency_key=idempotency_key, approved=approved,
    )


@mcp.tool()
async def garmin_add_weight(value: float, idempotency_key: str, unit: str = "kg",
                            timestamp: str | None = None, approved: bool = False) -> dict:
    """Add a Garmin weigh-in and retrieve the date's weigh-in history."""
    _, _, service = _services()
    return await service.add_weight(
        get_principal(), value, unit, timestamp,
        idempotency_key=idempotency_key, approved=approved,
    )


@mcp.tool()
async def garmin_add_hydration(milliliters: float, day: str, idempotency_key: str,
                               approved: bool = False) -> dict:
    """Add water to Garmin hydration for a date and retrieve the daily read-back."""
    _, _, service = _services()
    return await service.add_hydration(
        get_principal(), milliliters, day,
        idempotency_key=idempotency_key, approved=approved,
    )


@mcp.tool()
async def garmin_update_activity(activity_id: int, idempotency_key: str,
                                 title: str | None = None,
                                 description: str | None = None,
                                 approved: bool = False) -> dict:
    """Update a Garmin activity title and/or description; verifies saved fields by reading back."""
    _, _, service = _services()
    return await service.update_activity(
        get_principal(), activity_id, title=title, description=description,
        idempotency_key=idempotency_key, approved=approved,
    )


@mcp.tool()
async def garmin_update_workout(workout_id: int, workout: dict, idempotency_key: str,
                                approved: bool = False) -> dict:
    """Replace a saved Garmin workout in place. Requires explicit approval and read-back verification."""
    _, _, service = _services()
    parsed = StructuredWorkout.model_validate(workout)
    return await service.update_workout(
        get_principal(), workout_id, parsed,
        idempotency_key=idempotency_key, approved=approved,
    )


@mcp.tool()
async def garmin_get_workout(workout_id: int) -> dict:
    """Retrieve a saved Garmin Connect workout by ID."""
    _, _, service = _services()
    return await service.get_workout(get_principal(), workout_id)


@mcp.tool()
async def garmin_get_workout_structured(workout_id: int) -> dict:
    """Retrieve a Garmin workout as an editable structured draft plus explicit conversion-loss report.

    Only use the returned structured_workout for updates when conversion_report.editable is true.
    The original Garmin DTO is retained in metadata for audit and preservation.
    """
    _, _, service = _services()
    raw = await service.get_workout(get_principal(), workout_id)
    converted = from_garmin_dto(raw)
    return {
        "workout_id": workout_id,
        "structured_workout": converted["workout"],
        "conversion_report": converted["conversion_report"],
    }


@mcp.tool()
async def garmin_get_workout_types() -> dict:
    """Read Garmin's live workout step, target, duration and sport type catalogue."""
    _, _, service = _services()
    return await service.read_data(get_principal(), "get_workout_types")


@mcp.tool()
async def garmin_get_devices() -> list[dict]:
    """List Garmin devices registered to this account so a device ID can be selected."""
    _, _, service = _services()
    return await service.read_data(get_principal(), "get_devices")


@mcp.tool()
async def garmin_push_workout_to_device(workout_id: int, idempotency_key: str,
                                        device_id: int | None = None,
                                        approved: bool = False) -> dict:
    """Request a Garmin workout push to a selected device. Physical sync is not independently confirmed."""
    _, _, service = _services()
    return await service.push_workout_to_device(
        get_principal(), workout_id, device_id,
        idempotency_key=idempotency_key, approved=approved,
    )


@mcp.tool()
async def garmin_get_activities(start: int = 0, limit: int = 20) -> list[dict]:
    """Read recent Garmin activities. GPS tracks are not included."""
    _, _, service = _services()
    return await service.read_data(get_principal(), "get_activities", start, limit)


@mcp.tool()
async def garmin_get_activities_by_date(start_date: str, end_date: str, page: int = 0,
                                        page_size: int = 100, activity_type: str = "") -> dict:
    """Read paginated Garmin activity history for a date range."""
    _, _, service = _services()
    return await service.read_data(
        get_principal(), "get_activities_by_date", start_date, end_date, page, page_size, activity_type,
    )


@mcp.tool()
async def garmin_get_activity(activity_id: int) -> dict:
    """Read detailed Garmin activity metrics and summary."""
    _, _, service = _services()
    return await service.read_data(get_principal(), "get_activity", activity_id)


@mcp.tool()
async def garmin_get_activity_track(activity_id: int, max_points: int = 2000) -> dict:
    """Read original FIT time-series metrics and GPS route points when available.

    Returns sport/sub-sport, heart rate, cadence, power, speed, distance,
    temperature and altitude records even when an indoor activity has no GPS.
    Running cadence is additionally converted to steps/minute and running pace
    is derived from speed; cycling cadence remains RPM and cycling pace is omitted.
    Each series is independently sampled.
    """
    _, _, service = _services()
    return await service.get_activity_track(get_principal(), activity_id, max_points)


@mcp.tool()
async def garmin_get_activity_splits(activity_id: int) -> dict:
    """Read Garmin activity laps and splits."""
    _, _, service = _services()
    return await service.read_data(get_principal(), "get_activity_splits", activity_id)


@mcp.tool()
async def garmin_get_activity_gps(activity_id: int, max_points: int = 10000) -> dict:
    """Explicitly retrieve GPS route points for one activity. May return a large response."""
    _, _, service = _services()
    return await service.read_data(get_principal(), "get_activity_gps", activity_id, max_points)


@mcp.tool()
async def garmin_get_daily_summary(day: str) -> dict:
    """Read Garmin daily summary metrics."""
    _, _, service = _services()
    return await service.read_data(get_principal(), "get_daily_summary", day)


@mcp.tool()
async def garmin_get_sleep(day: str) -> dict:
    """Read Garmin sleep data for a date."""
    _, _, service = _services()
    return await service.read_data(get_principal(), "get_sleep", day)


@mcp.tool()
async def garmin_get_hrv(day: str) -> dict:
    """Read Garmin's daily HRV summary for a date. The pinned client does not expose a time-series flag."""
    _, _, service = _services()
    return await service.read_data(get_principal(), "get_hrv", day)


@mcp.tool()
async def garmin_get_readiness(start_date: str, end_date: str, snapshot: str = "morning") -> dict:
    """Read Garmin training-readiness snapshots for a date range (maximum 31 days).

    snapshot is morning, latest, or all. Dates use YYYY-MM-DD.
    """
    first, last = date.fromisoformat(start_date), date.fromisoformat(end_date)
    if first > last or (last - first).days >= 31:
        raise ValueError("Readiness range must be ordered and no longer than 31 days.")
    if snapshot not in {"morning", "latest", "all"}:
        raise ValueError("snapshot must be morning, latest, or all.")
    _, _, service = _services()
    rows = []
    current = first
    while current <= last:
        day = current.isoformat()
        try:
            data = await service.read_data(get_principal(), "get_training_readiness", day)
        except LookupError:
            data = None
        if data is None:
            rows.append({"date": day, "data": None, "missing_reason": "no_history"})
        else:
            entries = data if isinstance(data, list) else data.get("trainingReadinessList", data.get("readiness", [data])) if isinstance(data, dict) else []
            if not isinstance(entries, list):
                entries = [entries]
            if snapshot == "morning":
                morning = [item for item in entries if isinstance(item, dict) and item.get("inputContext") == "AFTER_WAKEUP_RESET"]
                selected = morning[:1]
            elif snapshot == "latest":
                selected = entries[-1:] if entries else []
            else:
                selected = entries
            rows.append({"date": day, "data": selected if selected else None,
                         "missing_reason": None if selected else "not_recorded"})
        current += timedelta(days=1)
    return {"start_date": start_date, "end_date": end_date, "snapshot": snapshot, "results": rows}


@mcp.tool()
async def garmin_list_capabilities(category: str | None = None, include_unexposed: bool = False) -> dict:
    """List Garmin methods available in the installed adapter and explicitly allowlisted reads.

    Method signatures are inspected at runtime. Generic access remains restricted to the explicit read allowlist.
    """
    _, _, service = _services()
    try:
        installed_version = version("garminconnect")
    except PackageNotFoundError:
        installed_version = None
    metadata = {
        "get_activity": ("activities", "read", "activity_id"),
        "get_activity_splits": ("activities", "read", "activity_id"),
        "get_activity_gps": ("activities", "sensitive_read", "activity_id, max_points"),
        "get_activity_details": ("activities", "read", "activity_id, maxchart, maxpoly"),
        "get_activity_hr_in_timezones": ("heart_rate", "read", "activity_id"),
        "get_activity_workouts": ("activities", "read", "activity_id"),
        "get_heart_rate_zones": ("heart_rate", "read", "generate_defaults"),
        "get_training_readiness": ("training", "read", "day"),
        "get_training_status": ("training", "read", "day"),
        "get_hrv": ("recovery", "read", "day"),
        "get_sleep": ("recovery", "read", "day"),
        "get_body_battery": ("recovery", "read", "start_date, end_date"),
        "get_lactate_threshold": ("performance", "upstream_unverified", "latest, start_date, end_date"),
        "get_race_predictions": ("performance", "upstream_unverified", "startdate, enddate, _type"),
        "get_personal_record": ("records", "upstream_unverified", "include_history, months"),
        "get_gear_list": ("gear", "upstream_unverified", "start, limit, gear_statuses, gear_type, sort_order"),
        "get_activity_weather": ("activities", "upstream_unverified", "activity_id"),
    }
    rows = []
    async with service.workout_client(get_principal()) as client:
        raw = getattr(client, "client", None)
        for name in sorted(service.READ_METHODS):
            target = getattr(client, name, None)
            if target is None:
                continue
            try:
                signature = inspect.signature(target)
                args = [{"name": p.name, "type": str(p.annotation) if p.annotation is not inspect.Parameter.empty else "unknown",
                         "required": p.default is inspect.Parameter.empty,
                         "default": None if p.default is inspect.Parameter.empty else repr(p.default)}
                        for p in signature.parameters.values()]
            except (TypeError, ValueError):
                args = []
            cat, side_effect, example = metadata.get(name, ("other", "read", name))
            rows.append({"name": name, "category": cat, "arguments": args,
                         "example_arguments": example, "side_effects": side_effect,
                         "status": "exposed_allowlisted", "source": "RunFuel adapter"})
        if include_unexposed and raw is not None:
            for name in sorted(n for n in dir(raw) if n.startswith("get_") and callable(getattr(raw, n, None))):
                if name in service.READ_METHODS:
                    continue
                try:
                    signature = inspect.signature(getattr(raw, name))
                    args = [{"name": p.name, "type": str(p.annotation) if p.annotation is not inspect.Parameter.empty else "unknown",
                             "required": p.default is inspect.Parameter.empty,
                             "default": None if p.default is inspect.Parameter.empty else repr(p.default)}
                            for p in signature.parameters.values()]
                except (TypeError, ValueError):
                    args = []
                rows.append({"name": name, "arguments": args, "side_effects": "not_allowlisted",
                             "status": "installed_but_not_exposed", "source": "installed Garmin client"})
    if category:
        rows = [row for row in rows if row.get("category") == category]
    return {"installed_version": installed_version, "count": len(rows), "methods": rows,
            "generic_read_policy": "explicit allowlist only; no arbitrary method dispatch"}


@mcp.tool()
async def garmin_get_training_status(day: str | None = None, start_date: str | None = None,
                                     end_date: str | None = None) -> dict:
    """Read Garmin training status for one day (legacy day argument) or a date range."""
    _, _, service = _services()
    if day is not None:
        if start_date is not None or end_date is not None:
            raise ValueError("Use day or start_date/end_date, not both.")
        return await service.read_data(get_principal(), "get_training_status", day)
    if not start_date or not end_date:
        raise ValueError("Provide day or both start_date and end_date.")
    first, last = date.fromisoformat(start_date), date.fromisoformat(end_date)
    if first > last or (last - first).days >= 31:
        raise ValueError("Training-status range must be ordered and no longer than 31 days.")
    rows = []
    current = first
    while current <= last:
        current_day = current.isoformat()
        try:
            data = await service.read_data(get_principal(), "get_training_status", current_day)
            rows.append({"date": current_day, "data": data, "missing_reason": None if data else "not_recorded"})
        except Exception as exc:
            rows.append({"date": current_day, "data": None, "missing_reason": "fetch_failed",
                         "error_type": type(exc).__name__})
        current += timedelta(days=1)
    return {"start_date": start_date, "end_date": end_date, "results": rows}


@mcp.tool()
async def garmin_get_training_readiness(day: str) -> dict:
    """Read Garmin training readiness."""
    _, _, service = _services()
    return await service.read_data(get_principal(), "get_training_readiness", day)


@mcp.tool()
async def garmin_get_lactate_threshold(latest: bool = True, start_date: str | None = None,
                                       end_date: str | None = None, aggregation: str = "daily") -> dict:
    """Read Garmin lactate threshold heart rate, speed and power, latest or historical range."""
    _, _, service = _services()
    return await service.read_data(get_principal(), "get_lactate_threshold", latest, start_date, end_date, aggregation)


@mcp.tool()
async def garmin_get_race_predictions(startdate: str | None = None, enddate: str | None = None,
                                      prediction_type: str | None = None) -> dict:
    """Read Garmin race predictions; use no dates for latest or provide a complete range and daily/monthly type."""
    _, _, service = _services()
    return await service.read_data(get_principal(), "get_race_predictions", startdate, enddate, prediction_type)


@mcp.tool()
async def garmin_get_personal_records(include_history: bool | None = None, months: int | None = None) -> dict:
    """Read Garmin personal records, optionally including historical record holders."""
    _, _, service = _services()
    return await service.read_data(get_principal(), "get_personal_record", include_history, months)


@mcp.tool()
async def garmin_get_gear_list(start: int = 0, limit: int = 20) -> list:
    """List linked Garmin gear such as running shoes, with pagination."""
    _, _, service = _services()
    return await service.read_data(get_principal(), "get_gear_list", start, limit)


@mcp.tool()
async def garmin_get_gear_details(gear_uuid: str) -> dict:
    """Read details for one linked Garmin gear item."""
    _, _, service = _services()
    return await service.read_data(get_principal(), "get_gear_details", gear_uuid)


@mcp.tool()
async def garmin_get_gear_stats(gear_uuid: str) -> dict:
    """Read distance and usage statistics for one linked Garmin gear item."""
    _, _, service = _services()
    return await service.read_data(get_principal(), "get_gear_stats", gear_uuid)


@mcp.tool()
async def garmin_get_gear_activities(gear_uuid: str, limit: int = 1000) -> list:
    """Read activities linked to one Garmin gear item."""
    _, _, service = _services()
    return await service.read_data(get_principal(), "get_gear_activities", gear_uuid, limit)


@mcp.tool()
async def garmin_get_activity_weather(activity_id: int) -> dict:
    """Read Garmin's recorded weather for one completed activity."""
    _, _, service = _services()
    return await service.read_data(get_principal(), "get_activity_weather", activity_id)


@mcp.tool()
async def garmin_get_steps(day: str) -> dict:
    """Read Garmin steps for a date."""
    _, _, service = _services()
    return await service.read_data(get_principal(), "get_steps", day)


@mcp.tool()
async def garmin_get_body_battery(start_date: str, end_date: str) -> dict:
    """Read Garmin Body Battery for up to 93 days."""
    _, _, service = _services()
    return await service.read_data(get_principal(), "get_body_battery", start_date, end_date)


@mcp.tool()
async def garmin_get_resting_hr(day: str) -> dict:
    """Read Garmin resting heart rate for a date."""
    _, _, service = _services()
    return await service.read_data(get_principal(), "get_resting_hr", day)


@mcp.tool()
async def garmin_get_stress(day: str) -> dict:
    """Read Garmin stress data for a date."""
    _, _, service = _services()
    return await service.read_data(get_principal(), "get_stress", day)


@mcp.tool()
async def garmin_get_weight(start_date: str, end_date: str) -> dict:
    """Read Garmin weigh-ins for a date range."""
    _, _, service = _services()
    return await service.read_data(get_principal(), "get_weight", start_date, end_date)


@mcp.tool()
async def garmin_get_hydration(day: str) -> dict:
    """Read Garmin hydration for a date."""
    _, _, service = _services()
    return await service.read_data(get_principal(), "get_hydration", day)





@mcp.tool()
async def mfp_garmin_nutrition_settings(enabled: bool | None = None) -> dict:
    """Read or set the per-user MFP-to-Garmin Nutrition switch. It is disabled by default."""
    vault, _, _ = _services()
    principal = get_principal()
    if enabled is None:
        return {"enabled": await vault.get_nutrition_bridge_enabled(principal)}
    return {"enabled": await vault.set_nutrition_bridge_enabled(principal, enabled)}


@mcp.tool()
async def mfp_garmin_preview_nutrition(day: str) -> dict:
    """Preview one MyFitnessPal diary day for transfer into Garmin Nutrition; performs no writes."""
    vault, mfp, garmin = _services()
    return await NutritionBridgeService(vault, mfp, garmin).preview(get_principal(), day)


@mcp.tool()
async def mfp_garmin_sync_nutrition(day: str, approval_token: str, approved: bool = False) -> dict:
    """Transfer a reviewed MyFitnessPal diary day into Garmin Nutrition. Requires explicit approval."""
    vault, mfp, garmin = _services()
    return await NutritionBridgeService(vault, mfp, garmin).sync(
        get_principal(), day, approval_token=approval_token, approved=approved,
    )


@mcp.tool()
async def garmin_get_nutrition_food_log(day: str) -> dict:
    """Read Garmin Connect's native food log for a selected date."""
    _, _, service = _services()
    return await service.read_data(get_principal(), "get_nutrition_food_log", day)


@mcp.tool()
async def garmin_get_nutrition_meals(day: str) -> dict:
    """Read Garmin Nutrition meal windows and meal identifiers for a selected date."""
    _, _, service = _services()
    return await service.read_data(get_principal(), "get_nutrition_meals", day)


@mcp.tool()
async def garmin_quick_add_nutrition_food(day: str, meal_time: str, name: str,
                                          calories: float, carbs: float, protein: float,
                                          fat: float, idempotency_key: str,
                                          approved: bool = False) -> dict:
    """Explicitly approved Garmin Nutrition quick-add. meal_time is local Garmin account time HH:MM:SS."""
    _, _, service = _services()
    return await service.quick_add_nutrition_food(
        get_principal(), day=day, meal_time=meal_time, name=name,
        calories=calories, carbs=carbs, protein=protein, fat=fat,
        idempotency_key=idempotency_key, approved=approved,
    )


@mcp.tool()
async def garmin_get_workouts(start: int = 0, limit: int = 100) -> list[dict]:
    """List one page of Garmin workouts; start is a zero-based offset and limit is 1–100.

    Request subsequent pages by increasing start by the previous page's result count.
    """
    if isinstance(start, bool) or not isinstance(start, int) or not 0 <= start <= 100000:
        raise ValueError("Workout pagination start must be an integer from 0 to 100000.")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValueError("Workout pagination limit must be an integer from 1 to 100.")
    _, _, service = _services()
    return await service.get_workouts(get_principal(), start, limit)


@mcp.tool()
async def garmin_get_calendar(start_date: str, end_date: str,
                              compact: bool = False) -> list[dict]:
    """Read Garmin calendar entries for up to 93 days; compact=true returns IDs and summary fields only."""
    _, _, service = _services()
    return await service.get_calendar(get_principal(), start_date, end_date, compact=compact)


@mcp.tool()
async def mfp_set_water_total(day: str, milliliters: float, idempotency_key: str,
                              approved: bool = False) -> dict:
    """Replace the selected day's water total explicitly; prefer mfp_add_water for increments."""
    _, service, _ = _services()
    return await service.set_water_total(
        get_principal(), day=day, milliliters=milliliters,
        idempotency_key=idempotency_key, approved=approved,
    )


@mcp.tool()
async def garmin_delete_workout(workout_id: int, idempotency_key: str,
                                approved: bool = False) -> dict:
    """Permanently delete a Garmin workout from the library. Destructive; requires explicit approval."""
    _, _, service = _services()
    return await service.delete_workout(
        get_principal(), workout_id, idempotency_key=idempotency_key, approved=approved,
    )


@mcp.tool()
async def garmin_unschedule_workout(scheduled_workout_id: int, idempotency_key: str,
                                    approved: bool = False) -> dict:
    """Remove a calendar entry without deleting its workout template. Requires explicit approval."""
    _, _, service = _services()
    return await service.unschedule_workout(
        get_principal(), scheduled_workout_id, idempotency_key=idempotency_key, approved=approved,
    )


@mcp.tool()
async def garmin_schedule_workout(workout_id: int, calendar_date: str,
                                  idempotency_key: str, approved: bool = False) -> dict:
    """Schedule an existing Garmin workout on the Connect calendar."""
    _, _, service = _services()
    return await service.schedule_workout(
        get_principal(), workout_id, calendar_date,
        idempotency_key=idempotency_key, approved=approved,
    )


def main() -> None:
    """Run the local single-user stdio server. Remote mode requires OAuth middleware."""
    principal = os.getenv("RUNFUEL_LOCAL_PRINCIPAL", "").strip()
    if not principal:
        raise SystemExit("Set RUNFUEL_LOCAL_PRINCIPAL to a local user identifier before starting stdio mode.")
    set_principal(principal)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
