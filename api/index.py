"""RunFuel MCP: authenticated Garmin and MyFitnessPal read/write gateway.

Existing read-only compatibility tools remain available alongside per-user,
permission-gated provider writes. Provider credentials and integration settings are
stored per principal; Vercel uses stateless HTTP between requests.
"""
from __future__ import annotations

import asyncio
import functools
import hmac
import inspect
import importlib
import logging
import os
import re
import sys
from pathlib import Path

# The extension is vendored in the repository rather than installed as a wheel.
# Add it at process startup so every cold Vercel worker can import it, including
# read-only tools that do not initialise api.full_read_write first.
_RUNFUEL_SRC = Path(__file__).resolve().parents[1] / "integrations" / "runfuel" / "src"
if str(_RUNFUEL_SRC) not in sys.path:
    sys.path.insert(0, str(_RUNFUEL_SRC))
from urllib.parse import parse_qs, urlparse

# Vercel's function filesystem is read-only outside /tmp. The upstream Garmin
# and MyFitnessPal clients use platformdirs for token/config/cache files, so
# redirect their writable locations before importing either package.
os.environ["HOME"] = "/tmp"
os.environ["XDG_CONFIG_HOME"] = "/tmp/.config"
os.environ["XDG_DATA_HOME"] = "/tmp/.local/share"
os.environ["XDG_CACHE_HOME"] = "/tmp/.cache"
os.environ.setdefault("MFP_MCP_DATA_DIR", "/tmp/runfuel-mfp")
Path("/tmp/.config").mkdir(parents=True, exist_ok=True)
Path("/tmp/.local/share").mkdir(parents=True, exist_ok=True)
Path("/tmp/.cache").mkdir(parents=True, exist_ok=True)
Path(os.environ["MFP_MCP_DATA_DIR"]).mkdir(parents=True, exist_ok=True)
from contextlib import asynccontextmanager

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from api import oauth_auth, token_manager, mfp_native_routes, mfp_cookie_routes, mfp_cookie_vault, request_identity, integration_settings, garmin_connect_routes, garmin_mobile_routes, account_deletion
from api.nutrition_metrics import fitness_get_nutrition_details
from api.mfp_compat import mfp_bulk_export_bounded, mfp_get_goals, mfp_get_measurements
from api.mfp_diagnostics import fitness_check_connection
from api.garmin_metrics import garmin_get_running_summary
from api.garmin_track import READ_ONLY as TRACK_READ_ONLY, garmin_get_activity_track
from mcp.types import ToolAnnotations
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger(__name__)

from garmin_personal_mcp import server as garmin_server
from myfitnesspal_mcp import server as mfp_server, mfp_client

GARMIN_READ_TOOLS = (
    "garmin_get_day", "garmin_get_daily_summary", "garmin_get_daily_summaries",
    "garmin_get_steps", "garmin_get_stress", "garmin_get_hydration",
    "garmin_get_body_battery", "garmin_get_heart_rate", "garmin_get_spo2",
    "garmin_get_wellness_activities", "garmin_get_sleep_summaries",
    "garmin_get_hrv", "garmin_get_hrv_summaries", "garmin_get_weight",
    "garmin_get_weight_goals", "garmin_get_food_log", "garmin_search_activities",
    "garmin_get_activity", "garmin_get_activity_workouts",
    "garmin_get_heart_rate_zones", "garmin_get_fitness_age",
    "garmin_get_menstrual_cycle", "garmin_get_menstrual_day",
)
# MFP tools backed by the old shared-cookie client are intentionally disabled.
# Native MFP tools below resolve a per-RunFuel-principal encrypted token record.
MFP_READ_TOOLS = ()
BLOCKED_MFP_TOOLS = (
    "fitness_draft_food", "fitness_log_food", "fitness_delete_food",
    "fitness_modify_food", "fitness_log_weight", "fitness_log_water",
    "fitness_delete_exercise", "fitness_log_note", "fitness_log_feel",
    "fitness_clear_food_pin",
)
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True)

# Apply the same recursive privacy boundary to every exposed Garmin response.
# The name is retained for compatibility with existing regression tests.
PRIVACY_FILTERED_GARMIN_TOOLS = frozenset(GARMIN_READ_TOOLS)

# These tools are implemented by RunFuel itself and require the per-principal
# Garmin Connect service; they are not assumed to exist in garmin-personal-mcp.
CONNECT_ONLY_GARMIN_TOOLS = frozenset({
    "garmin_get_readiness", "garmin_get_training_status", "garmin_list_capabilities",
    "garmin_get_lactate_threshold", "garmin_get_race_predictions", "garmin_get_personal_records",
    "garmin_get_gear_list", "garmin_get_gear_details", "garmin_get_gear_stats",
    "garmin_get_gear_activities", "garmin_get_activity_weather", "garmin_compare_plan",
    "garmin_training_load_review", "garmin_performance_trends", "garmin_efficiency_trend",
    "garmin_long_run_progression", "garmin_race_readiness", "garmin_load_change_flags",
    "garmin_compare_periods", "garmin_gear_report", "garmin_get_activity_context", "garmin_compare_calendar",
    "garmin_compare_plan",
    "garmin_get_performance_metrics",
})

CUSTOM_GARMIN_CONNECT_DISPATCH = CONNECT_ONLY_GARMIN_TOOLS | {"garmin_get_sleep"}

_PRIVATE_EXACT_KEYS = frozenset({
    "owner", "ownerinfo", "ownerprofile", "ownerfullname",
    "ownerdisplayname", "ownerid", "owneravatar", "owneravatarurl",
    "ownerimage", "ownerimageurl", "ownerprofileimage",
    "ownerprofileimageurl", "ownerprofilepicture", "ownerprofilepictureurl",
    "ownerprofilephoto", "ownerprofilephotourl", "profile", "profileimage",
    "profileimageurl", "profilepicture", "profilepictureurl",
    "profilephoto", "profilephotourl", "avatar", "avatarurl",
    "userprofile", "userprofileid", "userinfodto", "displayname", "fullname",
    "userroles", "userprofilepk", "profileimagename", "userprofileimagename",
    "userprofileimagefilename",
    "userdailysummaryid", "userid", "accountid", "deviceid", "username",
    "email", "emailaddress", "firstname", "lastname", "profileid",
    "useravatar", "useravatarurl", "userimage", "userimageurl",
    "userphoto", "userphotourl", "profileurl",
})


def _is_private_activity_metadata_key(key: object) -> bool:
    """Recognize owner identifiers and profile/avatar image fields by key."""
    normalized = re.sub(r"[^a-z0-9]", "", str(key).casefold())
    if normalized in _PRIVATE_EXACT_KEYS:
        return True
    # Garmin detail payloads use these variants instead of owner* fields.
    # IDs tied to an account/profile/device are not required for coaching.
    # Preserve activityId, foodId, and other domain-specific record identifiers.
    if (normalized.startswith("user") and normalized.endswith("id")) or (
        normalized.startswith("account") and normalized.endswith("id")
    ):
        return True
    if normalized.startswith("device") and normalized.endswith("id"):
        return True
    if normalized.startswith("userprofile") or normalized in {"displayname", "fullname"}:
        return True
    if "owner" in normalized and any(
        part in normalized for part in ("name", "id", "avatar", "image", "photo", "picture", "profile")
    ):
        return True
    if "profile" in normalized and any(
        part in normalized for part in ("image", "avatar", "photo", "picture", "url")
    ):
        return True
    return False


_GPS_DETAIL_KEYS = frozenset({
    "lat", "lon", "latitude", "longitude", "positionlat", "positionlong",
    "startlat", "startlon", "startlatitude", "startlongitude",
    "endlat", "endlon", "endlatitude", "endlongitude",
    "coordinates", "coordinate", "polyline", "trackpoints", "gpspoints",
    "routepoints", "trackcoordinates", "routecoordinates", "activitytrack",
    "gpx", "fitfile",
})


def _is_gps_detail_key(key: object) -> bool:
    """Recognize coordinate arrays and route geometry in ordinary data responses."""
    normalized = re.sub(r"[^a-z0-9]", "", str(key).casefold())
    return normalized in _GPS_DETAIL_KEYS


def _sanitize_activity_payload(value, *, strip_gps: bool = False):
    """Remove identity metadata and, unless explicitly requested, detailed GPS fields."""
    if isinstance(value, dict):
        return {
            key: _sanitize_activity_payload(item, strip_gps=strip_gps)
            for key, item in value.items()
            if not _is_private_activity_metadata_key(key)
            and not (strip_gps and _is_gps_detail_key(key))
        }
    if isinstance(value, list):
        return [_sanitize_activity_payload(item, strip_gps=strip_gps) for item in value]
    if isinstance(value, tuple):
        return tuple(_sanitize_activity_payload(item, strip_gps=strip_gps) for item in value)
    return value


async def renew_managed_mfp_session() -> bool:
    """Initialize the MFP client and refresh its session before each read.

    The pinned upstream package does not perform this session check itself.
    Initialize on cold workers, then call the harmless NextAuth session
    endpoint for both new and warm clients. The synchronous HTTP operations
    run off the event loop.
    """
    try:
        client = await asyncio.to_thread(mfp_client.get_client)
    except Exception as exc:
        logger.warning("Couldn't initialize MyFitnessPal client (%s)", type(exc).__name__)
        return False
    try:
        renewed = bool(await asyncio.to_thread(_renew_mfp_client_session, client))
        client.session_renewed = renewed
        return renewed
    except Exception as exc:
        logger.warning("Couldn't renew MyFitnessPal session (%s)", type(exc).__name__)
        client.session_renewed = False
        return False

def _privacy_filtered_tool(fn, *, strip_gps: bool = True, persist_mfp: bool = False, provider: str | None = None):
    """Wrap a tool with per-user provider/read checks, privacy filtering and optional MFP persistence."""
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        if provider:
            settings = await integration_settings.get_settings()
            if not settings["providers"][provider] or not settings["permissions"][provider]["read"]:
                raise PermissionError(f"{provider} reads are disabled for this RunFuel account.")
            tool_name = getattr(fn, "__name__", "")
            if provider == "garmin" and tool_name in CONNECT_ONLY_GARMIN_TOOLS and settings["garmin_auth_mode"] != "garmin_connect":
                raise RuntimeError(f"{tool_name} requires garmin_connect authentication mode.")
            if provider == "garmin" and settings["garmin_auth_mode"] == "garmin_connect":
                from api.full_read_write import get_services
                _, garmin, _, _ = get_services()

                async def _safe_garmin_read(*read_args, **read_kwargs):
                    result = await garmin.read_data(*read_args, **read_kwargs)
                    return _sanitize_activity_payload(result, strip_gps=strip_gps)

                def _nz_today_date():
                    from datetime import datetime
                    from zoneinfo import ZoneInfo
                    return datetime.now(ZoneInfo("Pacific/Auckland")).date()

                def _nz_today():
                    return _nz_today_date().isoformat()


                tool_name = getattr(fn, "__name__", "")
                if tool_name == "garmin_get_activity_track":
                    activity_id = kwargs.get("activity_id", args[0] if args else None)
                    max_points = kwargs.get("max_points", args[1] if len(args) > 1 else 2000)
                    if isinstance(activity_id, bool) or not isinstance(activity_id, int) or activity_id <= 0:
                        raise ValueError("activity_id must be a positive integer")
                    if isinstance(max_points, bool) or not isinstance(max_points, int) or not 1 <= max_points <= 2000:
                        raise ValueError("max_points must be between 1 and 2000")
                    # Route Garmin Connect mode through the RunFuel service.
                    # The legacy api.garmin_track parser is retained for the
                    # older auth mode, but must not bypass the FIT parser used
                    # by the per-principal Garmin Connect service.
                    return await garmin.get_activity_track(
                        request_identity.get_principal(), activity_id, max_points,
                    )
                if tool_name == "garmin_connect_get_all_workouts":
                    limit = kwargs.get("limit", 100)
                    include_atp = kwargs.get("include_atp", False)
                    overlap = kwargs.get("overlap", 20)
                    max_passes = kwargs.get("max_passes", 3)
                    # Keep the full-library read on the same per-principal
                    # Garmin Connect service path as the paginated workout
                    # reads. The wrapper has already enforced provider/read
                    # permissions; sanitize the result before returning it.
                    result = await garmin.get_all_workouts(
                        request_identity.get_principal(),
                        limit=limit,
                        include_atp=include_atp,
                        overlap=overlap,
                        max_passes=max_passes,
                    )
                    return _sanitize_activity_payload(result, strip_gps=strip_gps)
                if tool_name == "garmin_search_activities":
                    start_value, end_value = kwargs.get("start"), kwargs.get("end")

                    def _parse_search_date(value, field):
                        if value is None:
                            return None
                        if not isinstance(value, str):
                            raise ValueError(f"{field} must use canonical YYYY-MM-DD.")
                        # Avoid closing over the dispatcher's later local `date` import.
                        # The search branch can execute before that import statement runs.
                        from datetime import date as _search_date
                        try:
                            parsed = _search_date.fromisoformat(value)
                        except ValueError:
                            raise ValueError(f"{field} must use canonical YYYY-MM-DD.") from None
                        if parsed.isoformat() != value:
                            raise ValueError(f"{field} must use canonical YYYY-MM-DD.")
                        return parsed

                    start_day = _parse_search_date(start_value, "start")
                    end_day = _parse_search_date(end_value, "end")
                    if start_day is None and end_day is not None:
                        start_day = end_day - timedelta(days=6)
                    elif start_day is not None and end_day is None:
                        end_day = _nz_today_date()
                    if start_day is not None and end_day is not None:
                        if start_day > end_day:
                            raise ValueError("start must be on or before end.")
                        if (end_day - start_day).days >= 366:
                            raise ValueError("Activity search date ranges are limited to 366 days.")

                    filter_names = (
                        "search", "activity_type", "activity_subtype",
                        "excluded_activity_subtypes", "event_type", "favorite",
                        "exclude_children", "sort_by", "sort_order", "min_distance",
                        "max_distance", "min_duration", "max_duration",
                        "min_elapsed_duration", "max_elapsed_duration", "min_elevation",
                        "max_elevation", "min_avg_power", "north", "south", "east",
                        "west", "min_max_depth", "max_max_depth", "deco_dive",
                        "min_bottom_time", "max_bottom_time", "required_fields",
                    )
                    filters = {name: kwargs[name] for name in filter_names if name in kwargs}
                    filters["exclude_children"] = kwargs.get("exclude_children", True)
                    if start_day is not None and end_day is not None:
                        filters["start"] = start_day.isoformat()
                        filters["end"] = end_day.isoformat()

                    limit = kwargs.get("limit", 10)
                    offset = kwargs.get("offset", 0)
                    result = await _safe_garmin_read(
                        request_identity.get_principal(), "search_activities",
                        filters, limit, offset,
                    )
                    if isinstance(result, dict):
                        result = result.get("activities", result.get("activityList", result))
                    return _sanitize_activity_payload(result, strip_gps=strip_gps)
                if tool_name == "garmin_get_activity":
                    activity_id = kwargs.get("activity_id", args[0] if args else None)
                    result = await _safe_garmin_read(
                        request_identity.get_principal(), "get_activity", activity_id,
                    )
                    return _sanitize_activity_payload(result, strip_gps=strip_gps)
                if tool_name == "garmin_get_running_summary":
                    from datetime import date, timedelta
                    from api.garmin_metrics import summarize_running_activity_result
                    end_day = date.fromisoformat(kwargs["end"]) if kwargs.get("end") else _nz_today_date()
                    start_day = date.fromisoformat(kwargs["start"]) if kwargs.get("start") else end_day - timedelta(days=6)
                    if start_day > end_day:
                        raise ValueError("start must be on or before end")
                    result = await _safe_garmin_read(
                        request_identity.get_principal(), "get_activities_by_date",
                        start_day.isoformat(), end_day.isoformat(), 0, 100, "running",
                    )
                    summary = summarize_running_activity_result(result, start_day, end_day)
                    return _sanitize_activity_payload(summary, strip_gps=True)
                principal = request_identity.get_principal()
                from datetime import date, timedelta

                def _day_range(start_value, end_value, max_days=31):
                    last = date.fromisoformat(end_value) if end_value else _nz_today_date()
                    first = date.fromisoformat(start_value) if start_value else last - timedelta(days=6)
                    if first > last:
                        raise ValueError("start must be on or before end")
                    if (last - first).days >= max_days:
                        raise ValueError(f"Garmin Connect date ranges are limited to {max_days} days per request.")
                    return first, last

                if tool_name == "garmin_get_weight":
                    first, last = _day_range(kwargs.get("start"), kwargs.get("end"), max_days=94)
                    result = await _safe_garmin_read(
                        principal, "get_weight", first.isoformat(), last.isoformat(),
                        kwargs.get("include_all", False),
                    )
                    return _sanitize_activity_payload(result, strip_gps=True)
                if tool_name == "garmin_get_daily_summary":
                    day_value = kwargs.get("date") or _nz_today()
                    return await _safe_garmin_read(principal, "get_daily_summary", day_value)
                if tool_name == "garmin_get_daily_summaries":
                    first, last = _day_range(kwargs.get("start"), kwargs.get("end"), max_days=366)
                    return await _safe_garmin_read(
                        principal, "get_daily_summaries", first.isoformat(), last.isoformat(),
                    )
                if tool_name in {"garmin_get_steps", "garmin_get_stress", "garmin_get_hydration"}:
                    method = {
                        "garmin_get_steps": "get_steps",
                        "garmin_get_stress": "get_stress",
                        "garmin_get_hydration": "get_hydration",
                    }[tool_name]
                    first, last = _day_range(kwargs.get("start"), kwargs.get("end"), max_days=366)
                    return await _safe_garmin_read(
                        principal, method, first.isoformat(), last.isoformat(),
                    )
                if tool_name == "garmin_get_body_battery":
                    first, last = _day_range(kwargs.get("start"), kwargs.get("end"), max_days=94)
                    return await _safe_garmin_read(
                        principal, "get_body_battery", first.isoformat(), last.isoformat(),
                        kwargs.get("chunks"),
                    )
                if tool_name == "garmin_get_sleep":
                    day_value = kwargs.get("day") or _nz_today()
                    detail = kwargs.get("detail", "summary")
                    if detail not in {"summary", "full"}:
                        raise ValueError("detail must be 'summary' or 'full'.")
                    result = await _safe_garmin_read(principal, "get_sleep", day_value)
                    return result if detail == "full" else _compact_sleep_payload(result)
                if tool_name == "garmin_get_sleep_summaries":
                    first, last = _day_range(kwargs.get("start"), kwargs.get("end"), max_days=366)
                    return await _safe_garmin_read(
                        principal, "get_sleep_summaries", first.isoformat(), last.isoformat(),
                    )
                if tool_name == "garmin_get_hrv":
                    day_value = kwargs.get("date") or _nz_today()
                    return await _safe_garmin_read(principal, "get_hrv", day_value)
                if tool_name == "garmin_get_hrv_summaries":
                    first, last = _day_range(kwargs.get("start"), kwargs.get("end"), max_days=366)
                    return await _safe_garmin_read(
                        principal, "get_hrv_summaries", first.isoformat(), last.isoformat(),
                    )
                if tool_name == "garmin_get_readiness":
                    first, last = _day_range(kwargs.get("start_date"), kwargs.get("end_date"), max_days=31)
                    snapshot = kwargs.get("snapshot", "morning")
                    if snapshot not in {"morning", "latest", "all"}:
                        raise ValueError("snapshot must be morning, latest, or all.")
                    data = await _safe_garmin_read(
                        principal, "get_training_readiness_range", first.isoformat(), last.isoformat(),
                    )
                    if isinstance(data, list):
                        entries = data
                    elif isinstance(data, dict):
                        entries = next(
                            (data[key] for key in ("trainingReadinessList", "readiness", "data")
                             if isinstance(data.get(key), list)),
                            [data],
                        )
                    else:
                        entries = []
                    by_day = {}
                    unassigned = []
                    for item in entries:
                        day_value = (
                            item.get("calendarDate") or item.get("date") or item.get("calendar_date")
                            if isinstance(item, dict) else None
                        )
                        if isinstance(day_value, str):
                            try:
                                if date.fromisoformat(day_value).isoformat() == day_value:
                                    by_day.setdefault(day_value, []).append(item)
                                    continue
                            except ValueError:
                                pass
                        unassigned.append(item)
                    rows = []
                    current = first
                    while current <= last:
                        day_value = current.isoformat()
                        day_entries = by_day.get(day_value, [])
                        if snapshot == "morning":
                            selected = [
                                item for item in day_entries
                                if isinstance(item, dict) and item.get("inputContext") == "AFTER_WAKEUP_RESET"
                            ][:1]
                        elif snapshot == "latest":
                            selected = day_entries[-1:] if day_entries else []
                        else:
                            selected = day_entries
                        rows.append({
                            "date": day_value,
                            "data": selected or None,
                            "missing_reason": None if selected else "not_recorded",
                        })
                        current += timedelta(days=1)
                    return {
                        "start_date": first.isoformat(), "end_date": last.isoformat(),
                        "snapshot": snapshot, "results": rows,
                        "unassigned_readings": unassigned or None,
                    }
                if tool_name == "garmin_get_training_status":
                    if kwargs.get("day"):
                        return await _safe_garmin_read(principal, "get_training_status", kwargs["day"])
                    first, last = _day_range(kwargs.get("start_date"), kwargs.get("end_date"), max_days=31)
                    rows = []
                    current = first
                    while current <= last:
                        day_value = current.isoformat()
                        try:
                            data = await _safe_garmin_read(principal, "get_training_status", day_value)
                            rows.append({
                                "date": day_value, "data": data,
                                "missing_reason": None if data else "not_recorded",
                            })
                        except Exception as exc:
                            rows.append({
                                "date": day_value, "data": None,
                                "missing_reason": "fetch_failed",
                                "error_type": type(exc).__name__,
                            })
                        current += timedelta(days=1)
                    return {
                        "start_date": first.isoformat(), "end_date": last.isoformat(),
                        "results": rows,
                    }
                if tool_name in CUSTOM_GARMIN_CONNECT_DISPATCH:
                    result = await fn(*args, **kwargs)
                    return _sanitize_activity_payload(result, strip_gps=strip_gps)
                if tool_name == "garmin_get_activity_workouts":
                    return await _safe_garmin_read(
                        principal, "get_activity_workouts", kwargs.get("activity_id"),
                    )
                if tool_name == "garmin_get_day":
                    from datetime import date as _date
                    day_value = kwargs.get("date") or _nz_today()
                    if _date.fromisoformat(day_value).isoformat() != day_value:
                        raise ValueError("date must use canonical YYYY-MM-DD.")
                    sections = (
                        ("summary", "get_daily_summary", (day_value,)),
                        ("sleep", "get_sleep", (day_value,)),
                        ("hrv", "get_hrv", (day_value,)),
                        ("body_battery", "get_body_battery", (day_value, day_value)),
                        ("stress", "get_stress", (day_value, day_value)),
                        ("activities", "get_activities_by_date", (day_value, day_value, 0, 20, None)),
                    )
                    overview = {"date": day_value}
                    for section, method, read_args in sections:
                        try:
                            value = await _safe_garmin_read(principal, method, *read_args)
                            overview[section] = _compact_sleep_payload(value) if section == "sleep" else value
                        except PermissionError:
                            raise
                        except Exception as exc:
                            status = getattr(exc, "status_code", None)
                            response = getattr(exc, "response", None)
                            if status is None and response is not None:
                                status = getattr(response, "status_code", None)
                            if status == 401 or "auth" in type(exc).__name__.lower():
                                raise
                            overview[section] = {
                                "error": type(exc).__name__,
                                "message": str(exc)[:300],
                            }
                    return overview
                if tool_name == "garmin_get_heart_rate":
                    day_value = kwargs.get("date") or _nz_today()
                    return await _safe_garmin_read(
                        principal, "get_heart_rate", day_value,
                        kwargs.get("include_samples", False),
                    )
                if tool_name == "garmin_get_spo2":
                    day_value = kwargs.get("date") or _nz_today()
                    return await _safe_garmin_read(
                        principal, "get_spo2", day_value,
                        kwargs.get("include_samples", False),
                    )
                if tool_name == "garmin_get_wellness_activities":
                    first, last = _day_range(kwargs.get("start"), kwargs.get("end"), max_days=31)
                    return await _safe_garmin_read(
                        principal, "get_wellness_activities", first.isoformat(), last.isoformat(),
                    )
                if tool_name == "garmin_get_weight_goals":
                    first, last = _day_range(kwargs.get("start"), kwargs.get("end"), max_days=366)
                    return await _safe_garmin_read(
                        principal, "get_weight_goals", first.isoformat(), last.isoformat(),
                    )
                if tool_name == "garmin_get_fitness_age":
                    day_value = kwargs.get("date") or _nz_today()
                    return await _safe_garmin_read(
                        principal, "get_fitness_age", day_value,
                        kwargs.get("full_history_scan", True),
                    )
                if tool_name == "garmin_get_menstrual_cycle":
                    day_value = kwargs.get("date") or _nz_today()
                    return await _safe_garmin_read(principal, "get_menstrual_cycle", day_value)
                if tool_name == "garmin_get_menstrual_day":
                    day_value = kwargs.get("date") or _nz_today()
                    today_value = kwargs.get("today") or _nz_today()
                    return await _safe_garmin_read(
                        principal, "get_menstrual_day", day_value, today_value,
                        kwargs.get("reduced", False),
                        kwargs.get("skip_baby_movement", False),
                        kwargs.get("include_analysis", False),
                    )
                if tool_name == "garmin_get_heart_rate_zones":
                    return await _safe_garmin_read(
                        principal, "get_heart_rate_zones",
                        generate_defaults=kwargs.get("generate_defaults", True),
                    )
                if tool_name == "garmin_get_lactate_threshold":
                    return await _safe_garmin_read(
                        principal, "get_lactate_threshold", kwargs.get("latest", True),
                        kwargs.get("start_date"), kwargs.get("end_date"), kwargs.get("aggregation", "daily"),
                    )
                if tool_name == "garmin_get_race_predictions":
                    return await _safe_garmin_read(
                        principal, "get_race_predictions", kwargs.get("startdate"),
                        kwargs.get("enddate"), kwargs.get("prediction_type"),
                    )
                if tool_name == "garmin_get_personal_records":
                    return await _safe_garmin_read(
                        principal, "get_personal_record", kwargs.get("include_history"), kwargs.get("months"),
                    )
                if tool_name == "garmin_get_gear_list":
                    return await _safe_garmin_read(
                        principal, "get_gear_list", kwargs.get("start", 0), kwargs.get("limit", 20),
                    )
                if tool_name == "garmin_get_gear_details":
                    return await _safe_garmin_read(principal, "get_gear_details", kwargs.get("gear_uuid"))
                if tool_name == "garmin_get_gear_stats":
                    return await _safe_garmin_read(principal, "get_gear_stats", kwargs.get("gear_uuid"))
                if tool_name == "garmin_get_gear_activities":
                    return await _safe_garmin_read(
                        principal, "get_gear_activities", kwargs.get("gear_uuid"), kwargs.get("limit", 1000),
                    )
                if tool_name == "garmin_get_activity_weather":
                    return await _safe_garmin_read(principal, "get_activity_weather", kwargs.get("activity_id"))
                if tool_name == "garmin_get_food_log":
                    day_value = kwargs.get("date") or _nz_today()
                    return await _safe_garmin_read(
                        principal,
                        "get_nutrition_food_log",
                        day_value,
                        kwargs.get("meal_id"),
                        kwargs.get("include_goals", True),
                        kwargs.get("include_nutrition", True),
                        kwargs.get("include_media", False),
                    )
                raise RuntimeError(
                    f"{tool_name} is not yet mapped to Garmin Connect. "
                    "Use garmin_connect_read_data for other allowlisted reads."
                )
        if persist_mfp:
            await renew_managed_mfp_session()
        try:
            result = fn(*args, **kwargs)
            if inspect.isawaitable(result):
                result = await result
            return _sanitize_activity_payload(result, strip_gps=strip_gps)
        finally:
            if persist_mfp:
                await persist_managed_mfp_session()
    return wrapper

# Derive the allowed host from the canonical deployment URL. This supports
# self-hosters while retaining FastMCP's DNS-rebinding protection.
_BASE_HOST = urlparse(oauth_auth.BASE_URL).hostname
if not _BASE_HOST:
    raise RuntimeError("RUNFUEL_BASE_URL must contain a valid hostname")
_ALLOWED_MCP_HOSTS = {_BASE_HOST, f"{_BASE_HOST}:*"}
# A preview can share the production OAuth resource/principal namespace so
# existing per-user provider sessions remain reusable, while still accepting
# the preview's own Vercel deployment hostname for MCP transport.
for _deployment_host in (os.environ.get("VERCEL_URL"), os.environ.get("VERCEL_BRANCH_URL")):
    if _deployment_host:
        _hostname = urlparse("https://" + _deployment_host).hostname
        if _hostname:
            _ALLOWED_MCP_HOSTS.update({_hostname, f"{_hostname}:*"})
mcp = FastMCP(
    "runfuel",
    stateless_http=True,
    transport_security=TransportSecuritySettings(
        allowed_hosts=sorted(_ALLOWED_MCP_HOSTS),
    ),
)


def register_upstream_tools() -> None:
    """Register the explicitly allowlisted functions with read-only annotations."""
    for name in GARMIN_READ_TOOLS:
        fn = getattr(garmin_server, name, None)
        if fn is None:
            raise RuntimeError(f"Expected Garmin upstream tool is missing: {name}")
        # Ordinary Garmin reads return coaching metrics only. Detailed GPS
        # coordinates are reserved for the separately invoked track tool.
        fn = _privacy_filtered_tool(fn, strip_gps=True, provider="garmin")
        mcp.add_tool(fn, name=name, annotations=READ_ONLY)
    for name in MFP_READ_TOOLS:
        fn = (
            mfp_bulk_export_bounded
            if name == "fitness_bulk_export"
            else getattr(mfp_server, name, None)
        )
        if fn is None:
            raise RuntimeError(f"Expected MyFitnessPal upstream tool is missing: {name}")
        fn = _privacy_filtered_tool(fn, persist_mfp=True, provider="myfitnesspal")
        mcp.add_tool(fn, name=name, annotations=READ_ONLY)


register_upstream_tools()
mcp.add_tool(
    _privacy_filtered_tool(garmin_get_running_summary, provider="garmin"),
    name="garmin_get_running_summary",
    annotations=READ_ONLY,
)
mcp.add_tool(
    _privacy_filtered_tool(garmin_get_activity_track, provider="garmin"),
    name="garmin_get_activity_track",
    annotations=TRACK_READ_ONLY,
)

async def garmin_connect_get_all_workouts(
    limit: int = 100,
    include_atp: bool = False,
    overlap: int = 20,
    max_passes: int = 3,
) -> dict:
    """Retrieve the complete Garmin Connect workout library with overlap pagination and count reconciliation.

    This is a read-only operation. Set include_atp=True to include Garmin adaptive-training-plan workouts.
    """
    settings = await integration_settings.get_settings()
    if not settings["providers"]["garmin"] or not settings["permissions"]["garmin"]["read"]:
        raise PermissionError("Garmin reads are disabled for this RunFuel account.")
    if settings["garmin_auth_mode"] != "garmin_connect":
        raise RuntimeError("Select Garmin Connect as the Garmin authentication mode before reading the full workout library.")
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    return await garmin.get_all_workouts(
        request_identity.get_principal(),
        limit=limit,
        include_atp=include_atp,
        overlap=overlap,
        max_passes=max_passes,
    )


def _mfp_auth_mode() -> str:
    """Select one backend-wide auth mode; native remains the safe default."""
    mode = os.environ.get("MFP_AUTH_MODE", "native").strip().lower()
    if mode not in {"native", "cookie"}:
        raise RuntimeError("MFP_AUTH_MODE must be either 'native' or 'cookie'.")
    return mode


async def _mfp_create_connect_link(principal: str) -> tuple[str, int, str]:
    if _mfp_auth_mode() == "cookie":
        return (await mfp_cookie_routes.create_connect_link(principal), mfp_cookie_routes.LINK_TTL_SECONDS, "cookie")
    return (await mfp_native_routes.create_connect_link(principal), mfp_native_routes.LINK_TTL_SECONDS, "native")


async def mfp_connect_account() -> dict:
    """Create a secure, short-lived link for this RunFuel user's selected MFP sign-in method."""
    request_identity.require_scope("runfuel:write")
    principal = request_identity.get_principal()
    url, ttl, method = await _mfp_create_connect_link(principal)
    instructions = "Paste your own MyFitnessPal session cookie using this single-use link." if method == "cookie" else "Sign in to your own MyFitnessPal account using this single-use link."
    return {"connected": False, "method": method, "connect_url": url, "expires_in_seconds": ttl, "instructions": instructions}


async def _mfp_unconnected(principal: str) -> dict:
    url, _, method = await _mfp_create_connect_link(principal)
    instructions = "Connect your own MyFitnessPal account using this single-use link, then call this tool again." if method == "native" else "Connect your own MyFitnessPal session cookie using this single-use link, then call this tool again."
    return {"connected": False, "method": method, "connect_url": url, "instructions": instructions}


async def mfp_get_diary(date: str | None = None) -> dict:
    """Read this RunFuel user's MyFitnessPal diary using their encrypted native session."""
    settings = await integration_settings.get_settings()
    if not settings["providers"]["myfitnesspal"] or not settings["permissions"]["myfitnesspal"]["read"]:
        raise PermissionError("MyFitnessPal reads are disabled for this RunFuel account.")
    from datetime import date as date_type
    from zoneinfo import ZoneInfo
    principal = request_identity.get_principal()
    day = date_type.fromisoformat(date).isoformat() if date else __import__("datetime").datetime.now(ZoneInfo("Pacific/Auckland")).date().isoformat()
    nutrition = (
        await mfp_cookie_routes.cookie_nutrition(principal, day)
        if _mfp_auth_mode() == "cookie"
        else await mfp_native_routes.native_nutrition(principal, day)
    )
    if nutrition is None:
        return await _mfp_unconnected(principal)
    return {"connected": True, "method": _mfp_auth_mode(), **nutrition}


async def mfp_connection_status() -> dict:
    """Check whether this RunFuel user has connected a MyFitnessPal account."""
    principal = request_identity.get_principal()
    mode = _mfp_auth_mode()
    if mode == "cookie":
        record = await mfp_cookie_vault.get_record(principal)
        if record is None:
            return await _mfp_unconnected(principal)
        return {"connected": True, "method": "cookie"}
    record = await mfp_native_routes.mfp_native_vault.get_token_record(principal)
    if record is None:
        return await _mfp_unconnected(principal)
    return {"connected": True, "method": "native", "expires_at": record["expires_at"]}


async def mfp_disconnect_account() -> dict:
    """Disconnect only this RunFuel user's MyFitnessPal account."""
    request_identity.require_scope("runfuel:write")
    principal = request_identity.get_principal()
    await mfp_native_routes.mfp_native_vault.delete_token_record(principal)
    await mfp_cookie_vault.delete_record(principal)
    return {"connected": False, "message": "Your MyFitnessPal account has been disconnected from this RunFuel connection."}


async def mfp_get_goals(date: str | None = None) -> dict:
    """Read this user's MyFitnessPal nutrition goals for a diary date."""
    result = await mfp_get_diary(date)
    if not result.get("connected"):
        return result
    return {"connected": True, "day": result.get("day"), "goals": result.get("goals", {})}


async def mfp_get_report(start: str | None = None, end: str | None = None) -> dict:
    """Read a bounded daily nutrition history for this user's connected MyFitnessPal account (maximum 31 days)."""
    settings = await integration_settings.get_settings()
    if not settings["providers"]["myfitnesspal"] or not settings["permissions"]["myfitnesspal"]["read"]:
        raise PermissionError("MyFitnessPal reads are disabled for this RunFuel account.")
    from datetime import date as date_type, timedelta
    from zoneinfo import ZoneInfo
    principal = request_identity.get_principal()
    end_day = date_type.fromisoformat(end) if end else __import__("datetime").datetime.now(ZoneInfo("Pacific/Auckland")).date()
    start_day = date_type.fromisoformat(start) if start else end_day - timedelta(days=6)
    if start_day > end_day:
        raise ValueError("start must be on or before end")
    span = (end_day - start_day).days + 1
    if span > 31:
        raise ValueError("Date range exceeds 31 days; request smaller date windows.")
    days = []
    for offset in range(span):
        day = (start_day + timedelta(days=offset)).isoformat()
        nutrition = (
            await mfp_cookie_routes.cookie_nutrition(principal, day)
            if _mfp_auth_mode() == "cookie"
            else await mfp_native_routes.native_nutrition(principal, day)
        )
        if nutrition is None:
            return await _mfp_unconnected(principal)
        days.append(nutrition)
    return {"connected": True, "start": start_day.isoformat(), "end": end_day.isoformat(), "days": days}


async def fitness_bulk_export_native(start: str | None = None, end: str | None = None, sync_first: bool = False) -> dict:
    """Compatibility name for the native-auth, read-only bounded diary export."""
    if sync_first:
        raise ValueError("sync_first is not supported by the native MyFitnessPal API; diary data is fetched directly.")
    return await mfp_get_report(start=start, end=end)


mcp.add_tool(mfp_connect_account, name="mfp_connect_account", annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False))
mcp.add_tool(mfp_connection_status, name="mfp_connection_status", annotations=READ_ONLY)
mcp.add_tool(mfp_disconnect_account, name="mfp_disconnect_account", annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False))
mcp.add_tool(mfp_get_diary, name="mfp_get_diary", annotations=READ_ONLY)
mcp.add_tool(mfp_get_goals, name="mfp_get_goals", annotations=READ_ONLY)

mcp.add_tool(mfp_get_report, name="mfp_get_report", annotations=READ_ONLY)


async def runfuel_get_integration_settings() -> dict:
    """Get this user's provider switches, permissions and safe connection-status details."""
    settings = await integration_settings.get_settings()
    principal = request_identity.get_principal()
    from api import mfp_native_vault
    try:
        mfp_record = await mfp_native_vault.get_token_record(principal)
        mfp_connected = bool(mfp_record)
    except Exception:
        mfp_connected = None
    try:
        credentials = await token_manager.credential_status()
        api_status = credentials.get("GARMIN_PERSONAL_API_KEY", "Unknown")
    except Exception:
        api_status = "Status unavailable"
    try:
        from api.full_read_write import get_services
        _, garmin, _, _ = get_services()
        garmin_status = await garmin.status(principal)
    except Exception:
        garmin_status = {"connected": None, "status": "Unavailable"}
    settings["connection_status"] = {
        "garmin_connect": garmin_status,
        "garmin_existing_api_credential": api_status,
        "myfitnesspal_native_connected": mfp_connected,
    }
    return settings


async def runfuel_set_provider_enabled(provider: str, enabled: bool) -> dict:
    """Enable or disable Garmin or MyFitnessPal for this RunFuel user."""
    request_identity.require_scope("runfuel:write")
    return await integration_settings.set_provider_enabled(provider, enabled)


async def runfuel_set_provider_permission(provider: str, permission: str, enabled: bool) -> dict:
    """Enable or disable Garmin or MyFitnessPal read/write permission."""
    request_identity.require_scope("runfuel:write")
    return await integration_settings.set_permission(provider, permission, enabled)


async def runfuel_set_provider_write_mode(provider: str, mode: str) -> dict:
    """Set provider writes to OFF (never), ASK (per-operation approval), or ALWAYS."""
    request_identity.require_scope("runfuel:write")
    return await integration_settings.set_write_mode(provider, mode)


async def runfuel_set_all_writes_enabled(enabled: bool) -> dict:
    """Turn all provider writes ON or OFF without changing individual provider permissions."""
    request_identity.require_scope("runfuel:write")
    return await integration_settings.set_all_writes_enabled(enabled)


async def runfuel_set_garmin_auth_mode(mode: str) -> dict:
    """Select existing_api or garmin_connect as this user's Garmin authentication route."""
    request_identity.require_scope("runfuel:write")
    if mode == "garmin_connect":
        from api.full_read_write import get_services
        _, garmin, _, _ = get_services()
        status = await garmin.status(request_identity.get_principal())
        if not status.get("connected"):
            raise RuntimeError("Connect Garmin Connect first. The existing API route remains selected until the new login succeeds.")
    return await integration_settings.set_garmin_auth_mode(mode)


async def runfuel_set_mfp_garmin_nutrition_sync(enabled: bool) -> dict:
    """Enable or disable this user's MyFitnessPal-to-Garmin nutrition sync switch."""
    request_identity.require_scope("runfuel:write")
    return await integration_settings.set_nutrition_sync(enabled)


mcp.add_tool(runfuel_get_integration_settings, name="runfuel_get_integration_settings", annotations=READ_ONLY)
mcp.add_tool(runfuel_set_provider_enabled, name="runfuel_set_provider_enabled", annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False))
mcp.add_tool(runfuel_set_provider_permission, name="runfuel_set_provider_permission", annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False))
mcp.add_tool(runfuel_set_provider_write_mode, name="runfuel_set_provider_write_mode", annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False))
mcp.add_tool(runfuel_set_all_writes_enabled, name="runfuel_set_all_writes_enabled", annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False))
mcp.add_tool(runfuel_set_garmin_auth_mode, name="runfuel_set_garmin_auth_mode", annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False))
mcp.add_tool(runfuel_set_mfp_garmin_nutrition_sync, name="runfuel_set_mfp_garmin_nutrition_sync", annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False))

# Full Read/Write provider operations. All writes default to disabled in the
# per-principal settings store and are checked again in the provider service.
WRITE_ANNOTATION = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
DESTRUCTIVE_WRITE_ANNOTATION = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True)


def _register_write_tool(fn, *, name: str, provider: str, annotations=WRITE_ANNOTATION) -> None:
    """Register a provider write with OFF, ASK and ALWAYS account-level modes.

    The global all-writes switch is the emergency kill switch. ASK exposes the
    operation's approved flag and requires literal true for that invocation.
    ALWAYS supplies approval after the account owner has selected that mode.
    OAuth write scope and provider read/write permissions remain mandatory.
    """
    original_signature = inspect.signature(fn)
    if "approved" not in original_signature.parameters:
        raise TypeError(f"Provider write tool {name} must declare approved: bool = False.")

    @functools.wraps(fn)
    async def guarded(*args, **kwargs):
        request_identity.require_scope("runfuel:write")
        bound = original_signature.bind(*args, **kwargs)
        bound.apply_defaults()
        settings = await integration_settings.get_settings(request_identity.get_principal())
        if not settings["all_writes_enabled"]:
            raise PermissionError("RunFuel's global write switch is OFF. Enable it with runfuel_set_all_writes_enabled.")
        if not settings["providers"][provider]:
            raise PermissionError(f"{provider} is disabled for this RunFuel account.")
        if not settings["permissions"][provider]["write"]:
            raise PermissionError(f"{provider} write permission is OFF. Enable it in RunFuel integration settings.")
        if not settings["permissions"][provider]["read"]:
            raise PermissionError(f"{provider} read permission is required for write verification.")
        if provider == "garmin" and settings["garmin_auth_mode"] != "garmin_connect":
            raise PermissionError("Select and connect Garmin Connect before using Garmin write tools.")

        mode = settings.get("write_modes", {}).get(provider, "ask")
        if mode == "never":
            raise PermissionError(f"{provider} writes are OFF for this RunFuel account.")
        if mode == "ask" and bound.arguments.get("approved") is not True:
            raise PermissionError(
                f"{provider} write mode is ASK. Obtain user approval for this specific "
                "operation, then call again with approved=true."
            )
        if mode == "always":
            bound.arguments["approved"] = True
        elif mode != "ask":
            raise PermissionError(f"Unknown {provider} write mode; refusing to write.")

        return await fn(**dict(bound.arguments))

    # Keep approved in the exposed tool schema so ASK mode can require a
    # per-operation confirmation rather than silently converting it to true.
    guarded.__signature__ = original_signature
    guarded.__doc__ = (
        (fn.__doc__ or "")
        + "\n\nApproval policy: OFF rejects this write. ASK requires explicit "
          "approved=true after the user confirms this specific operation. "
          "ALWAYS uses the account owner's previously selected standing approval."
    )
    mcp.add_tool(guarded, name=name, annotations=annotations)


async def garmin_connect_account() -> dict:
    """Fallback only: create a secure browser link if Garmin could not be connected on the main RunFuel setup page."""
    request_identity.require_scope("runfuel:write")
    settings = await integration_settings.get_settings()
    if not settings["providers"]["garmin"]:
        raise PermissionError("Garmin is disabled for this RunFuel account.")
    principal = request_identity.get_principal()
    url = await garmin_connect_routes.create_connect_link(principal)
    return {"connected": False, "connect_url": url, "expires_in_seconds": garmin_connect_routes.LINK_TTL_SECONDS,
            "instructions": "Use this only if Garmin sign-in failed during the main RunFuel setup. Open the single-use link to enter Garmin credentials securely; complete any MFA on the follow-up browser page. The existing API route remains selected until login succeeds."}


async def garmin_connect_status() -> dict:
    """Verify the stored Garmin session with a harmless provider read."""
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    principal = request_identity.get_principal()
    status = await garmin.status(principal)
    settings = await integration_settings.get_settings()
    status["selected_auth_mode"] = settings["garmin_auth_mode"]
    if not status.get("connected"):
        status.update({
            "operational": False,
            "verification": "not_connected",
        })
        return status
    try:
        # A stored encrypted session alone is not proof that Garmin is usable.
        # Fetching the device list is read-only and exercises Redis, decryption,
        # Garmin token restoration/login, and a real upstream API request.
        devices = await garmin.read_data(principal, "get_devices")
        status.update({
            "connected": True,
            "operational": True,
            "verification": "passed",
            "device_count": len(devices) if isinstance(devices, list) else None,
        })
    except Exception as exc:
        logger.warning(
            "Garmin connection verification failed (type=%s)",
            type(exc).__name__,
        )
        status.update({
            "connected": False,
            "operational": False,
            "session_present": True,
            "verification": "failed",
            "verification_error": (
                "storage_unavailable" if "storage" in str(exc).lower()
                else "provider_read_failed"
            ),
        })
    return status


async def garmin_connect_disconnect() -> dict:
    """Disconnect only this user's Garmin Connect login; the existing API credential remains intact."""
    request_identity.require_scope("runfuel:write")
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    result = await garmin.disconnect(request_identity.get_principal())
    settings = await integration_settings.get_settings()
    if settings["garmin_auth_mode"] == "garmin_connect":
        await integration_settings.set_garmin_auth_mode("existing_api")
    return result


async def garmin_connect_read_data(method: str, arguments: dict | None = None) -> dict:
    """Read an allowlisted Garmin Connect method with profile fields removed and GPS opt-in."""
    from api.full_read_write import get_services
    settings = await integration_settings.get_settings()
    if not settings["providers"]["garmin"] or not settings["permissions"]["garmin"]["read"]:
        raise PermissionError("Garmin reads are disabled for this RunFuel account.")
    if settings["garmin_auth_mode"] != "garmin_connect":
        raise RuntimeError("Select garmin_connect mode before using this Garmin Connect read tool.")
    _, garmin, _, _ = get_services()
    result = await garmin.read_data(request_identity.get_principal(), method, **(arguments or {}))
    # Generic Connect reads must preserve RunFuel's privacy boundary. Detailed
    # GPS is returned only when the caller explicitly requests the GPS method.
    return _sanitize_activity_payload(result, strip_gps=(method != "get_activity_gps"))


async def garmin_get_activity_splits(activity_id: int) -> dict:
    """Read Garmin activity lap/split records using the selected Garmin authentication mode."""
    settings = await integration_settings.get_settings()
    if not settings["providers"]["garmin"] or not settings["permissions"]["garmin"]["read"]:
        raise PermissionError("garmin reads are disabled for this RunFuel account.")
    if isinstance(activity_id, bool) or not isinstance(activity_id, int) or activity_id <= 0:
        raise ValueError("activity_id must be a positive integer.")
    if settings["garmin_auth_mode"] == "garmin_connect":
        from api.full_read_write import get_services
        _, garmin, _, _ = get_services()
        result = await garmin.read_data(
            request_identity.get_principal(), "get_activity_splits", activity_id,
        )
    else:
        result = await asyncio.to_thread(
            lambda: garmin_server.garmin_client.call(
                lambda client: client.get_activity_splits(activity_id)
            )
        )
    return _sanitize_activity_payload(result, strip_gps=True)


async def mfp_write_add_food(day: str, meal_name: str, food_id: str, servings: float,
                             serving_unit: str, serving_value: float,
                             idempotency_key: str, approved: bool = False) -> dict:
    """Add a MyFitnessPal diary food when global and MFP write switches are ON."""
    from api.full_read_write import get_services
    _, _, mfp, _ = get_services()
    return await mfp.add_food(request_identity.get_principal(), day=day, meal_name=meal_name,
        food_id=food_id, servings=servings, serving_unit=serving_unit, serving_value=serving_value,
        idempotency_key=idempotency_key, approved=approved)


async def mfp_write_log_saved_recipe(recipe_id: str, servings_to_log: float,
                                     day: str, meal_name: str,
                                     idempotency_key: str, approved: bool = False) -> dict:
    """Log a saved MFP recipe when the user directly asks to log it. A direct instruction is authorization; do not ask for a second confirmation. If the user asks only to preview or stage it, do not call this tool. Ask only if the date, meal slot, or serving quantity is genuinely unclear. Never retry an uncertain result."""
    from api.full_read_write import get_services
    _, _, mfp, _ = get_services()
    return await mfp.log_saved_recipe(
        request_identity.get_principal(), recipe_id=recipe_id,
        servings_to_log=servings_to_log, day=day, meal_name=meal_name,
        idempotency_key=idempotency_key, approved=approved,
    )


async def mfp_preview_meal(name: str, ingredients: list[dict],
                         servings: float = 1.0, servings_to_log: float = 1.0) -> dict:
    """Preview a meal Claude interpreted from a photo or text; read-only, no diary writes.

    Claude identifies foods, estimates quantities, and sources nutrition. For each
    ingredient send nutrition for the exact quantity eaten (not per 100g unless
    that is the quantity), plus source=mfp_catalogue, food_label, or estimated.
    Use mfp_search_foods/mfp_get_food when a catalogue match is helpful. Keep
    unknown fibre/sugar null. This tool totals and scales; it does not identify
    foods or write to the diary. Accepts fiber or fibre.
    """
    from api.full_read_write import get_services
    _, _, mfp, _ = get_services()
    return await mfp.preview_meal(
        request_identity.get_principal(), name=name, ingredients=ingredients,
        servings=servings, servings_to_log=servings_to_log,
    )


async def mfp_write_quick_add(day: str, meal_name: str, name: str, calories: float,
                              protein: float, carbohydrates: float, fat: float,
                              idempotency_key: str, fiber: float | None = None,
                              sugar: float | None = None, approved: bool = False) -> dict:
    """Write one reviewed meal as a single private custom food and diary entry.

    A direct user instruction to log/add this meal is authorization; do not request a second confirmation. If the user asked only for a preview or said not to write yet, do not call this tool. Ask only if a required date or meal slot is genuinely unclear. Use the preview's nutrition_to_log values and supply a fresh unique
    idempotency_key. Do not pass an approved argument: the registration guard
    injects approval only after checking RunFuel's global and provider write settings.
    Never retry after an uncertain or unverified result; inspect the diary first.
    This does not log ingredients separately.
    """
    from api.full_read_write import get_services
    _, _, mfp, _ = get_services()
    return await mfp.quick_add(request_identity.get_principal(), day=day, meal_name=meal_name,
        name=name, calories=calories, protein=protein, carbohydrates=carbohydrates, fat=fat,
        fiber=fiber, sugar=sugar, idempotency_key=idempotency_key, approved=approved)


async def mfp_write_replace_food(entry_id: str, day: str, meal_name: str, food_id: str,
                                 servings: float, serving_unit: str, serving_value: float,
                                 idempotency_key: str, approved: bool = False) -> dict:
    """Replace an MFP diary entry safely: verify the replacement before deleting the original."""
    from api.full_read_write import get_services
    _, _, mfp, _ = get_services()
    return await mfp.replace_food(request_identity.get_principal(), entry_id=entry_id, day=day,
        meal_name=meal_name, food_id=food_id, servings=servings, serving_unit=serving_unit,
        serving_value=serving_value, idempotency_key=idempotency_key, approved=approved)


async def mfp_write_delete_food(entry_id: str, day: str, idempotency_key: str,
                                approved: bool = False) -> dict:
    """Delete an MFP diary food. Destructive; requires global and MFP write switches ON."""
    from api.full_read_write import get_services
    _, _, mfp, _ = get_services()
    return await mfp.delete_food(request_identity.get_principal(), entry_id=entry_id, day=day,
        idempotency_key=idempotency_key, approved=approved)


async def mfp_write_add_weight(day: str, value: float, unit: str,
                               idempotency_key: str, approved: bool = False) -> dict:
    """Write a MyFitnessPal weight measurement with read-after-write verification."""
    from api.full_read_write import get_services
    _, _, mfp, _ = get_services()
    return await mfp.add_weight(request_identity.get_principal(), day=day, value=value, unit=unit,
        idempotency_key=idempotency_key, approved=approved)


async def mfp_write_add_water(day: str, milliliters: float, idempotency_key: str,
                              approved: bool = False) -> dict:
    """Add water to the existing MFP daily total; does not replace previous consumption."""
    from api.full_read_write import get_services
    _, _, mfp, _ = get_services()
    return await mfp.add_water(request_identity.get_principal(), day=day, milliliters=milliliters,
        idempotency_key=idempotency_key, approved=approved)


async def mfp_write_update_goals(item: dict, idempotency_key: str,
                                 approved: bool = False) -> dict:
    """Update MFP nutrient goals when global and MFP write switches are ON."""
    from api.full_read_write import get_services
    _, _, mfp, _ = get_services()
    return await mfp.update_goals(request_identity.get_principal(), item=item,
        idempotency_key=idempotency_key, approved=approved)


async def garmin_write_add_weight(value: float, unit: str, timestamp: str | None,
                                  idempotency_key: str, approved: bool = False) -> dict:
    """Write a Garmin weight measurement. Garmin write permission is OFF by default."""
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    return await garmin.add_weight(request_identity.get_principal(), value, unit, timestamp,
        idempotency_key=idempotency_key, approved=approved)


async def garmin_write_add_hydration(milliliters: float, day: str,
                                     idempotency_key: str, approved: bool = False) -> dict:
    """Write Garmin hydration. Garmin write permission is OFF by default."""
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    return await garmin.add_hydration(request_identity.get_principal(), milliliters, day,
        idempotency_key=idempotency_key, approved=approved)


async def garmin_write_quick_add_nutrition(day: str, meal_time: str, name: str,
                                           calories: float, carbs: float, protein: float,
                                           fat: float, idempotency_key: str,
                                           approved: bool = False) -> dict:
    """Write a food summary to Garmin Nutrition when global and Garmin write switches are ON."""
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    return await garmin.quick_add_nutrition_food(request_identity.get_principal(), day=day,
        meal_time=meal_time, name=name, calories=calories, carbs=carbs, protein=protein, fat=fat,
        idempotency_key=idempotency_key, approved=approved)


async def mfp_garmin_nutrition_preview(day: str) -> dict:
    """Preview MyFitnessPal diary entries eligible for Garmin Nutrition sync; makes no changes."""
    from api.full_read_write import get_services
    _, _, _, bridge = get_services()
    return await bridge.preview(request_identity.get_principal(), day)


async def mfp_garmin_nutrition_reconcile(day: str, source_entry_ids: list[str]) -> dict:
    """Read-only review of selected prior MFP-to-Garmin nutrition sync entries; never retries or changes ledger state."""
    from api.full_read_write import get_services
    _, _, _, bridge = get_services()
    return await bridge.reconcile(request_identity.get_principal(), day, source_entry_ids)


async def mfp_garmin_nutrition_sync(day: str, approval_token: str,
                                    approved: bool = False) -> dict:
    """Transfer approved MyFitnessPal food entries to Garmin Nutrition with duplicate checks."""
    from api.full_read_write import get_services
    _, _, _, bridge = get_services()
    return await bridge.sync(request_identity.get_principal(), day,
        approval_token=approval_token, approved=approved)


mcp.add_tool(garmin_connect_account, name="garmin_connect_account", annotations=WRITE_ANNOTATION)
mcp.add_tool(garmin_connect_status, name="garmin_connect_status", annotations=READ_ONLY)
mcp.add_tool(garmin_connect_disconnect, name="garmin_connect_disconnect", annotations=DESTRUCTIVE_WRITE_ANNOTATION)
mcp.add_tool(garmin_connect_read_data, name="garmin_connect_read_data", annotations=READ_ONLY)
mcp.add_tool(garmin_get_activity_splits, name="garmin_get_activity_splits", annotations=READ_ONLY)
_register_write_tool(mfp_write_add_food, name="mfp_write_add_food", provider="myfitnesspal")
_register_write_tool(mfp_write_quick_add, name="mfp_write_quick_add", provider="myfitnesspal")
_register_write_tool(mfp_write_log_saved_recipe, name="mfp_write_log_saved_recipe", provider="myfitnesspal")
_register_write_tool(mfp_write_replace_food, name="mfp_write_replace_food", provider="myfitnesspal", annotations=DESTRUCTIVE_WRITE_ANNOTATION)
_register_write_tool(mfp_write_delete_food, name="mfp_write_delete_food", provider="myfitnesspal", annotations=DESTRUCTIVE_WRITE_ANNOTATION)
_register_write_tool(mfp_write_add_weight, name="mfp_write_add_weight", provider="myfitnesspal")
_register_write_tool(mfp_write_add_water, name="mfp_write_add_water", provider="myfitnesspal")
_register_write_tool(mfp_write_update_goals, name="mfp_write_update_goals", provider="myfitnesspal")
_register_write_tool(garmin_write_add_weight, name="garmin_write_add_weight", provider="garmin")
_register_write_tool(garmin_write_add_hydration, name="garmin_write_add_hydration", provider="garmin")
_register_write_tool(garmin_write_quick_add_nutrition, name="garmin_write_quick_add_nutrition", provider="garmin")
mcp.add_tool(mfp_garmin_nutrition_preview, name="mfp_garmin_nutrition_preview", annotations=READ_ONLY)
mcp.add_tool(mfp_garmin_nutrition_reconcile, name="mfp_garmin_nutrition_reconcile", annotations=READ_ONLY)
_register_write_tool(mfp_garmin_nutrition_sync, name="mfp_garmin_nutrition_sync", provider="garmin")

async def mfp_search_foods(query: str, limit: int = 20) -> dict:
    """Search MyFitnessPal foods when a close catalogue match is useful. Compare names and serving units; do not assume a search result is the right food without checking its details."""
    from api.full_read_write import get_services
    _, _, mfp, _ = get_services()
    return await mfp.search_foods(request_identity.get_principal(), query, limit)


async def mfp_get_food(food_id: str) -> dict:
    """Read a selected MyFitnessPal food, including its nutrition basis and serving sizes. Convert its per-serving or per-100g values to the exact amount eaten before meal preview."""
    from api.full_read_write import get_services
    _, _, mfp, _ = get_services()
    return await mfp.get_food(request_identity.get_principal(), food_id)


async def mfp_get_saved_recipes(limit: int = 100) -> dict:
    """List saved recipes in the connected MyFitnessPal account (read-only)."""
    from api.full_read_write import get_services
    _, _, mfp, _ = get_services()
    return await mfp.get_saved_recipes(request_identity.get_principal(), limit)


async def mfp_get_saved_recipe(recipe_id: str) -> dict:
    """Read one saved MyFitnessPal recipe with ingredient quantities and nutrition (read-only)."""
    from api.full_read_write import get_services
    _, _, mfp, _ = get_services()
    return await mfp.get_saved_recipe(request_identity.get_principal(), recipe_id)


async def mfp_preview_saved_recipe(recipe_id: str, servings_to_log: float = 1.0) -> dict:
    """Calculate a diary-ready nutrition preview from a saved recipe; never writes."""
    from api.full_read_write import get_services
    _, _, mfp, _ = get_services()
    return await mfp.preview_saved_recipe(
        request_identity.get_principal(), recipe_id, servings_to_log,
    )


async def mfp_get_weight(start_date: str | None = None, end_date: str | None = None) -> dict:
    """Read MyFitnessPal weight measurements from the existing native connection."""
    from api.full_read_write import get_services
    _, _, mfp, _ = get_services()
    return await mfp.get_weight(request_identity.get_principal(), start_date, end_date)


async def mfp_get_water(day: str) -> dict:
    """Read the selected day's MyFitnessPal water total."""
    from api.full_read_write import get_services
    _, _, mfp, _ = get_services()
    return await mfp.get_water(request_identity.get_principal(), day)


async def mfp_write_add_exercise(description: str, idempotency_key: str,
                                 exercise_type: str = "cardio", mets: float = 8.0,
                                 approved: bool = False) -> dict:
    """Create a custom MyFitnessPal exercise catalogue item."""
    from api.full_read_write import get_services
    _, _, mfp, _ = get_services()
    return await mfp.create_exercise(request_identity.get_principal(), description=description,
        exercise_type=exercise_type, mets=mets, idempotency_key=idempotency_key, approved=approved)


async def mfp_write_log_exercise(day: str, exercise_id: str, duration_seconds: int,
                                 calories: float, idempotency_key: str,
                                 approved: bool = False) -> dict:
    """Log an exercise entry in MyFitnessPal with permission and duplicate protection."""
    from api.full_read_write import get_services
    _, _, mfp, _ = get_services()
    return await mfp.log_exercise(request_identity.get_principal(), day=day,
        exercise_id=exercise_id, duration_seconds=duration_seconds, calories=calories,
        idempotency_key=idempotency_key, approved=approved)


async def garmin_preview_running_plan(plan_name: str, sessions: list[dict]) -> dict:
    """Validate and summarise a dated multi-session running plan without writing to Garmin."""
    from datetime import date
    from collections import defaultdict
    from runfuel.models.workout import StructuredWorkout

    if not isinstance(plan_name, str) or not plan_name.strip() or len(plan_name.strip()) > 100:
        raise ValueError("Plan name must contain 1–100 characters.")
    if not isinstance(sessions, list) or not 1 <= len(sessions) <= 84:
        raise ValueError("A running plan must contain between 1 and 84 training sessions.")

    seen_dates = set()
    validated = []
    weekly = defaultdict(lambda: {"sessions": 0, "distance_meters": 0.0, "duration_seconds": 0.0})

    def totals(steps):
        distance = duration = 0.0
        for step in steps:
            if step.repetitions is not None:
                child_distance, child_duration = totals(step.steps)
                distance += child_distance * step.repetitions
                duration += child_duration * step.repetitions
            elif step.duration_type == "distance" and step.duration_value is not None:
                distance += float(step.duration_value)
            elif step.duration_type == "time" and step.duration_value is not None:
                duration += float(step.duration_value)
        return distance, duration

    for index, item in enumerate(sessions, start=1):
        if not isinstance(item, dict) or set(item) != {"date", "workout"}:
            raise ValueError(f"Session {index} must contain exactly 'date' and 'workout'.")
        day_value = item["date"]
        if not isinstance(day_value, str):
            raise ValueError(f"Session {index} date must use YYYY-MM-DD.")
        try:
            day = date.fromisoformat(day_value)
        except ValueError:
            raise ValueError(f"Session {index} date must use YYYY-MM-DD.") from None
        if day.isoformat() != day_value:
            raise ValueError(f"Session {index} date must use YYYY-MM-DD.")
        if day_value in seen_dates:
            raise ValueError(f"Running plan contains more than one session on {day_value}.")
        seen_dates.add(day_value)
        workout = StructuredWorkout.model_validate(item["workout"])
        if workout.sport not in {"running", "cycling", "strength", "swimming", "walking"}:
            raise ValueError(f"Session {index} uses an unsupported training-plan sport.")
        step_distance, step_duration = totals(workout.steps)
        distance = float(workout.estimated_distance_meters) if workout.estimated_distance_meters is not None else step_distance
        duration = float(workout.estimated_duration_seconds) if workout.estimated_duration_seconds is not None else step_duration
        year, week, _ = day.isocalendar()
        bucket = weekly[(year, week)]
        bucket["sessions"] += 1
        bucket["distance_meters"] += distance
        bucket["duration_seconds"] += duration
        validated.append({
            "date": day_value,
            "workout": workout.model_dump(mode="json"),
            "estimated_distance_meters": round(distance, 1),
            "estimated_duration_seconds": round(duration, 1),
        })

    validated.sort(key=lambda entry: entry["date"])
    weekly_summary = [
        {
            "iso_year": year, "iso_week": week,
            "sessions": values["sessions"],
            "distance_kilometers": round(values["distance_meters"] / 1000.0, 2),
            "duration_hours": round(values["duration_seconds"] / 3600.0, 2),
        }
        for (year, week), values in sorted(weekly.items())
    ]
    return {
        "valid": True,
        "plan_name": plan_name.strip(),
        "session_count": len(validated),
        "start_date": validated[0]["date"],
        "end_date": validated[-1]["date"],
        "weekly_summary": weekly_summary,
        "sessions": validated,
        "provider_writes": 0,
        "message": "Plan validated only. No Garmin workouts were created, uploaded or scheduled. Create and approve each session separately.",
    }


async def garmin_create_training_plan(plan_name: str, sessions: list[dict]) -> dict:
    """Validate and save a private training plan; this does not create Garmin workouts."""
    request_identity.require_scope("runfuel:write")
    from api.full_read_write import get_services
    preview = await garmin_preview_running_plan(plan_name, sessions)
    vault, _, _, _ = get_services()
    return await vault.create_training_plan(request_identity.get_principal(), preview)


async def garmin_list_training_plans() -> list[dict]:
    """List saved training plans belonging only to the authenticated RunFuel account."""
    from api.full_read_write import get_services
    vault, _, _, _ = get_services()
    return await vault.list_training_plans(request_identity.get_principal())


async def garmin_publish_block(plan_id: str, start_date: str, end_date: str,
                            dry_run: bool = True, approved: bool = False) -> dict:
    """Preview or publish a saved training block. Dry-run is default.

    Actual publication respects the account's Garmin write mode and always
    requires approved=true for this specific block publication, including when
    the account uses ALWAYS for ordinary writes. A durable encrypted manifest
    and deterministic per-session idempotency keys make reruns safe. Existing
    Garmin calendar entries are never overwritten or deleted.
    """
    import hashlib
    import json
    from datetime import date
    from runfuel.models.workout import StructuredWorkout
    from api.full_read_write import get_services
    if not isinstance(dry_run, bool) or not isinstance(approved, bool):
        raise ValueError("dry_run and approved must be booleans.")
    first, last = date.fromisoformat(start_date), date.fromisoformat(end_date)
    if first > last or (last - first).days > 84:
        raise ValueError("Publish range must be ordered and no longer than 85 days.")
    principal = request_identity.get_principal()
    if not dry_run:
        request_identity.require_scope("runfuel:write")
        settings = await integration_settings.get_settings(principal)
        write_mode = settings.get("write_modes", {}).get("garmin", "ask")
        if write_mode == "never":
            raise PermissionError("Garmin writes are OFF for this RunFuel account.")
        if write_mode not in {"ask", "always"}:
            raise PermissionError("Unknown Garmin write mode; refusing to publish.")
    if not dry_run and approved is not True:
        raise PermissionError(
            "Publishing a training block always requires explicit per-publication "
            "approval. Confirm this specific block and call again with approved=true."
        )
    vault, garmin, _, _ = get_services()
    plan = await vault.get_training_plan(principal, plan_id)
    sessions = [item for item in plan.get("sessions", [])
                if first <= date.fromisoformat(item["date"]) <= last]
    if not sessions:
        raise ValueError("No saved plan sessions fall within the requested date range.")
    calendar = await garmin.get_calendar(principal, start_date, end_date, compact=True)
    if calendar is None or calendar == {}:
        calendar = []
    elif isinstance(calendar, dict):
        calendar = [calendar]
    if not isinstance(calendar, list):
        raise RuntimeError("Garmin calendar returned an unexpected response.")
    previews, prepared, manifest_hashes = [], [], []
    for session in sorted(sessions, key=lambda item: item["date"]):
        workout_data = session.get("workout")
        workout = StructuredWorkout.model_validate(workout_data)
        name = str(getattr(workout, "name", "") or workout_data.get("name") or "").strip()
        same_date = [entry for entry in calendar
                     if str(entry.get("date") or entry.get("scheduleDate") or entry.get("calendarDate") or "")[:10] == session["date"]]
        same_name = [entry for entry in same_date
                     if str((entry.get("workout") or {}).get("workoutName") or entry.get("workoutName") or "").strip().casefold() == name.casefold()]
        canonical = json.dumps(workout_data, sort_keys=True, separators=(",", ":"), default=str)
        digest = hashlib.sha256(f"{plan_id}|{plan.get('revision')}|{session['date']}|{canonical}".encode()).hexdigest()
        manifest_hashes.append(digest)
        item = {"date": session["date"], "name": name,
                "status": "calendar_conflict" if same_date and not same_name else "already_scheduled" if same_name else "ready",
                "existing_entries": len(same_date), "content_hash": digest}
        previews.append(item)
        prepared.append((session, workout, digest, item))
    manifest_id = hashlib.sha256(
        f"{plan_id}|{plan.get('revision')}|{start_date}|{end_date}|{'|'.join(manifest_hashes)}".encode()
    ).hexdigest()
    if dry_run:
        existing_manifest = await vault.get_training_block_publish_manifest(principal, manifest_id)
        return {"plan_id": plan_id, "plan_revision": plan.get("revision"),
                "manifest_id": manifest_id, "existing_manifest": existing_manifest,
                "dry_run": True, "approved": False, "sessions": previews,
                "message": "Preview only. No Garmin workouts or publish manifest were written."}
    request_identity.require_scope("runfuel:write")
    await vault.require_write(principal, "garmin")
    manifest = await vault.get_training_block_publish_manifest(principal, manifest_id) or {
        "manifest_id": manifest_id, "plan_id": plan_id, "plan_revision": plan.get("revision"),
        "start_date": start_date, "end_date": end_date, "status": "publishing",
        "created_at": int(__import__("time").time()), "sessions": [],
    }
    if (manifest.get("plan_id") != plan_id or manifest.get("plan_revision") != plan.get("revision")
            or manifest.get("start_date") != start_date or manifest.get("end_date") != end_date):
        raise RuntimeError("Existing publish manifest does not match the saved plan revision and date range.")
    manifest_rows = {row.get("date"): row for row in manifest.get("sessions", []) if isinstance(row, dict)}
    receipts = []
    for session, workout, digest, item in prepared:
        prior = manifest_rows.get(session["date"])
        if prior and prior.get("content_hash") != digest:
            raise RuntimeError("Publish manifest content hash mismatch; refusing to overwrite prior publish state.")
        if prior and not prior.get("session_snapshot"):
            # The content hash above proves this legacy receipt belongs to the same saved session.
            prior["session_snapshot"] = json.loads(json.dumps(session, sort_keys=True, default=str))
            manifest_rows[session["date"]] = prior
        if prior and prior.get("status") in {"scheduled", "already_scheduled"}:
            receipts.append({**item, **prior, "write_attempted": False})
            manifest["sessions"] = [manifest_rows[k] for k in sorted(manifest_rows)]
            await vault.save_training_block_publish_manifest(principal, manifest_id, manifest)
            continue
        if prior and prior.get("status") == "uploaded_pending_verification":
            receipts.append({**item, **prior, "write_attempted": False,
                             "message": "Upload is not verified; inspect Garmin before taking further action."})
            manifest["sessions"] = [manifest_rows[k] for k in sorted(manifest_rows)]
            await vault.save_training_block_publish_manifest(principal, manifest_id, manifest)
            continue
        if item["status"] != "ready":
            receipt = {**item, "status": item["status"], "write_attempted": False}
            receipts.append(receipt)
            manifest_rows[session["date"]] = {k: v for k, v in receipt.items() if k not in {"existing_entries"}}
            manifest_rows[session["date"]]["session_snapshot"] = json.loads(json.dumps(session, sort_keys=True, default=str))
            manifest["sessions"] = [manifest_rows[k] for k in sorted(manifest_rows)]
            await vault.save_training_block_publish_manifest(principal, manifest_id, manifest)
            continue
        upload_key = f"planpub-upload-{digest}"
        schedule_key = f"planpub-schedule-{digest}"
        workout_id = prior.get("workout_id") if prior else None
        try:
            if workout_id is None:
                upload = await garmin.upload_workout(
                    principal, workout, idempotency_key=upload_key, approved=True,
                )
                workout_id = upload.get("workout_id") or upload.get("workoutId")
                if not isinstance(workout_id, int) or workout_id <= 0:
                    raise RuntimeError("Upload did not return a Garmin workout ID.")
                upload_verified = upload.get("verified_in_connect") is True
                prior = {"date": session["date"], "name": item["name"], "content_hash": digest,
                         "session_snapshot": json.loads(json.dumps(session, sort_keys=True, default=str)),
                         "status": "uploaded_verified_pending_schedule" if upload_verified else "uploaded_pending_verification",
                         "workout_id": workout_id, "upload_idempotency_key": upload_key,
                         "schedule_idempotency_key": schedule_key, "upload": upload}
                manifest_rows[session["date"]] = prior
                manifest["sessions"] = [manifest_rows[k] for k in sorted(manifest_rows)]
                await vault.save_training_block_publish_manifest(principal, manifest_id, manifest)
                if not upload_verified:
                    receipt = {**item, **prior, "write_attempted": True,
                               "message": "Upload accepted but Garmin read-back did not verify it; scheduling was withheld."}
                    receipts.append(receipt)
                    continue
            scheduled = await garmin.schedule_workout(
                principal, workout_id, session["date"],
                idempotency_key=schedule_key, approved=True,
            )
            if scheduled.get("verified") is not True:
                raise RuntimeError("Garmin schedule read-back did not verify the calendar entry.")
            receipt = {**item, "status": "scheduled", "write_attempted": True,
                       "workout_id": workout_id, "upload_idempotency_key": upload_key,
                       "schedule_idempotency_key": schedule_key,
                       "upload": prior.get("upload") if prior else None, "schedule": scheduled}
            manifest_rows[session["date"]] = {k: v for k, v in receipt.items() if k != "existing_entries"}
            manifest_rows[session["date"]]["session_snapshot"] = json.loads(json.dumps(session, sort_keys=True, default=str))
            receipts.append(receipt)
            manifest["sessions"] = [manifest_rows[k] for k in sorted(manifest_rows)]
            await vault.save_training_block_publish_manifest(principal, manifest_id, manifest)
        except Exception as exc:
            receipt = {**item, "status": "failed_or_uncertain", "write_attempted": True,
                       "workout_id": workout_id, "upload_idempotency_key": upload_key,
                       "schedule_idempotency_key": schedule_key,
                       "error_type": type(exc).__name__, "message": str(exc)[:240]}
            manifest_rows[session["date"]] = {k: v for k, v in receipt.items() if k != "existing_entries"}
            manifest_rows[session["date"]]["session_snapshot"] = json.loads(json.dumps(session, sort_keys=True, default=str))
            receipts.append(receipt)
            manifest["sessions"] = [manifest_rows[k] for k in sorted(manifest_rows)]
            await vault.save_training_block_publish_manifest(principal, manifest_id, manifest)
    failures = sum(1 for row in receipts if row["status"] in {"failed_or_uncertain", "calendar_conflict", "uploaded_pending_verification"})
    manifest["status"] = "partial" if failures else "completed"
    manifest["updated_at"] = int(__import__("time").time())
    await vault.save_training_block_publish_manifest(principal, manifest_id, manifest)
    return {"plan_id": plan_id, "plan_revision": plan.get("revision"),
            "manifest_id": manifest_id, "dry_run": False, "approved": True,
            "status": manifest["status"], "sessions": receipts,
            "failed_or_conflicting_sessions": failures, "manifest": manifest,
            "message": "Encrypted manifest persisted after each session. Upload and schedule use deterministic idempotency keys and provider read-back. No unrelated calendar entries were deleted or overwritten."}


async def garmin_get_training_plan(plan_id: str) -> dict:
    """Read one saved training plan, including its complete dated workout sessions."""
    from api.full_read_write import get_services
    vault, _, _, _ = get_services()
    return await vault.get_training_plan(request_identity.get_principal(), plan_id)


def _compact_sleep_payload(value):
    """Remove bulky per-sample sleep timelines while preserving daily summary metrics."""
    if isinstance(value, dict):
        omitted = {"sleeplevels", "sleepmovement", "sleepheartrate", "sleeprespiration",
                   "sleepstress", "sleepbodybattery", "sleeppulseox", "sleeprestlessmoments",
                   "sleepbreathingdisturbances", "sleepstagesamples"}
        return {key: _compact_sleep_payload(item) for key, item in value.items()
                if re.sub(r"[^a-z0-9]", "", str(key).casefold()) not in omitted}
    if isinstance(value, list):
        return [_compact_sleep_payload(item) for item in value]
    return value


async def garmin_get_sleep(day: str, detail: str = "summary") -> dict:
    """Read Garmin sleep data. Summary is compact by default; use detail='full' for timelines."""
    if detail not in {"summary", "full"}:
        raise ValueError("detail must be summary or full.")
    settings = await integration_settings.get_settings()
    if settings["garmin_auth_mode"] == "garmin_connect":
        from api.full_read_write import get_services
        _, garmin, _, _ = get_services()
        result = await garmin.read_data(request_identity.get_principal(), "get_sleep", day)
    else:
        result = await garmin_server.garmin_get_sleep(day)
    return result if detail == "full" else _compact_sleep_payload(result)


async def garmin_get_readiness(start_date: str, end_date: str,
                                snapshot: str = "morning") -> dict:
    """Read Garmin training readiness over a bounded date range."""
    from datetime import date, timedelta
    from api.full_read_write import get_services
    first, last = date.fromisoformat(start_date), date.fromisoformat(end_date)
    if first > last or (last - first).days >= 31:
        raise ValueError("Readiness range must be ordered and no longer than 31 days.")
    if snapshot not in {"morning", "latest", "all"}:
        raise ValueError("snapshot must be morning, latest, or all.")
    _, garmin, _, _ = get_services()
    principal = request_identity.get_principal()
    rows, current = [], first
    while current <= last:
        day = current.isoformat()
        try:
            data = await garmin.read_data(principal, "get_training_readiness", day)
            entries = data if isinstance(data, list) else data.get("trainingReadinessList", data.get("readiness", [data])) if isinstance(data, dict) else []
            if not isinstance(entries, list):
                entries = [entries]
            if snapshot == "morning":
                selected = [item for item in entries if isinstance(item, dict) and item.get("inputContext") == "AFTER_WAKEUP_RESET"][:1]
            elif snapshot == "latest":
                selected = entries[-1:] if entries else []
            else:
                selected = entries
            rows.append({"date": day, "data": selected or None,
                         "missing_reason": None if selected else "not_recorded"})
        except Exception as exc:
            rows.append({"date": day, "data": None, "missing_reason": "fetch_failed",
                         "error_type": type(exc).__name__})
        current += timedelta(days=1)
    return {"start_date": start_date, "end_date": end_date, "snapshot": snapshot, "results": rows}


async def garmin_get_training_status(day: str | None = None, start_date: str | None = None,
                                     end_date: str | None = None) -> dict:
    """Read one training-status day (legacy day argument) or a date range."""
    from datetime import date, timedelta
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    principal = request_identity.get_principal()
    if day:
        if start_date or end_date:
            raise ValueError("Use day or start_date/end_date, not both.")
        return await garmin.read_data(principal, "get_training_status", day)
    if not start_date or not end_date:
        raise ValueError("Provide day or both start_date and end_date.")
    first, last = date.fromisoformat(start_date), date.fromisoformat(end_date)
    if first > last or (last - first).days >= 31:
        raise ValueError("Training-status range must be ordered and no longer than 31 days.")
    rows, current = [], first
    while current <= last:
        value = current.isoformat()
        try:
            data = await garmin.read_data(principal, "get_training_status", value)
            rows.append({"date": value, "data": data, "missing_reason": None if data else "not_recorded"})
        except Exception as exc:
            rows.append({"date": value, "data": None, "missing_reason": "fetch_failed",
                         "error_type": type(exc).__name__})
        current += timedelta(days=1)
    return {"start_date": start_date, "end_date": end_date, "results": rows}


def _garmin_capability_category(method_name: str) -> str:
    name = method_name.casefold()
    if name.startswith(("add_", "create_", "delete_", "update_", "set_", "post_", "put_",
                        "remove_", "upload_", "schedule_", "unschedule_", "push_", "send_")):
        return "write_or_admin_unexposed"
    rules = (
        (("activity", "activities", "split", "lap", "step"), "activities"),
        (("readiness", "training_status", "training_load", "training_effect"), "training"),
        (("lactate", "race_prediction", "personal_record", "max_metric", "endurance", "stamina"), "performance"),
        (("gear",), "gear"),
        (("calendar", "event"), "calendar"),
        (("course",), "courses"),
        (("sleep", "hrv", "stress", "body_battery", "resting_hr"), "recovery"),
        (("weight", "hydration", "body_composition", "nutrition", "steps"), "wellness"),
        (("power", "cycling", "swim"), "power"),
        (("device",), "devices"),
        (("workout",), "workouts"),
    )
    for needles, category in rules:
        if any(needle in name for needle in needles):
            return category
    return "other"


def _garmin_capability_example(method_name: str, signature) -> dict:
    """Build a typed, clearly templated minimal example when no reviewed example exists."""
    import inspect
    values = {
        "day": "2026-12-08", "date": "2026-12-08", "cdate": "2026-12-08",
        "start_date": "2026-12-01", "end_date": "2026-12-08",
        "startdate": "2026-12-01", "enddate": "2026-12-08",
        "activity_id": 123456789, "activityid": 123456789,
        "workout_id": 12345, "workoutid": 12345,
        "event_id": 12345, "course_id": 12345, "year": 2026,
        "gear_uuid": "GEAR_UUID", "gearuuid": "GEAR_UUID",
        "start": 0, "limit": 20, "page": 0, "page_size": 50,
        "max_points": 2000, "maxchart": 1000, "maxpoly": 0,
        "first_day_of_week": 1, "months": 12, "days": 7,
        "activity_types": ["running"], "activity_type": "running",
        "sport": "running", "type": "running",
        "latest": True, "include_history": False, "return_timeseries": False,
    }
    if method_name == "get_max_metrics_range":
        # Garmin expects ISO date strings here, not numeric activity offsets.
        return {"start": "2026-12-01", "end": "2026-12-08"}
    example = {}
    for parameter in signature.parameters.values():
        name = parameter.name
        if name in {"self", "cls"}:
            continue
        if parameter.default is not inspect.Parameter.empty:
            if isinstance(parameter.default, (str, int, float, bool)) or parameter.default is None:
                continue
        if name in values:
            example[name] = values[name]
        elif parameter.annotation in (int, "int"):
            example[name] = 1
        elif parameter.annotation in (float, "float"):
            example[name] = 1.0
        elif parameter.annotation in (bool, "bool"):
            example[name] = False
        elif parameter.annotation in (list, "list"):
            example[name] = []
        elif parameter.annotation in (dict, "dict"):
            example[name] = {}
        else:
            example[name] = "<" + name + ">"
    return example


async def garmin_list_capabilities(category: str | None = None,
                                   include_unexposed: bool = False) -> dict:
    """List installed Garmin adapter signatures and explicit allowlist status."""
    import inspect
    from importlib.metadata import PackageNotFoundError, version
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    principal = request_identity.get_principal()
    try:
        installed_version = version("garminconnect")
    except PackageNotFoundError:
        installed_version = None
    metadata = {
        "get_activities": {"category": "activities", "example": {"start": 0, "limit": 20},
                           "returns": "activity summaries", "raw_or_processed": "raw",
                           "device_requirement": "recorded activities", "pagination": "start/limit",
                           "max_range": None, "limitations": "Use date search for bounded historical ranges."},
        "get_activities_by_date": {"category": "activities", "example": {"start_date": "2026-11-01", "end_date": "2026-11-30", "page": 0, "page_size": 50},
                                   "returns": "paged activity summaries", "raw_or_processed": "raw",
                                   "device_requirement": "recorded activities", "pagination": "page/page_size",
                                   "max_range": "RunFuel limits date range to 366 inclusive days per call.",
                                   "limitations": "Use local activity date for matching."},
        "get_body_battery": {"category": "recovery", "example": {"start_date": "2026-11-01", "end_date": "2026-11-30"},
                             "returns": "daily Body Battery values", "raw_or_processed": "raw",
                             "device_requirement": "Body Battery-capable device", "pagination": None,
                             "max_range": "RunFuel adapter limit 93 days.",
                             "limitations": "Historical availability varies."},
        "get_weight": {"category": "wellness", "example": {"start_date": "2026-11-01", "end_date": "2026-11-30"},
                       "returns": "recorded weigh-ins", "raw_or_processed": "raw",
                       "device_requirement": "Garmin Connect weight history", "pagination": None,
                       "max_range": "RunFuel range validation applies.", "limitations": "Missing dates remain absent."},
        "get_calendar_events": {"category": "calendar", "example": {"start": "2026-11-01", "end": "2026-12-01"},
                                "returns": "Garmin calendar events in a date range", "raw_or_processed": "raw",
                                "device_requirement": "Garmin Connect calendar", "limitations": "Event schema and historical depth vary."},
        "get_calendar_week": {"category": "calendar", "example": {"cdate": "2026-12-07", "first_day_of_week": 1},
                              "returns": "weekly Garmin calendar entries", "raw_or_processed": "raw",
                              "device_requirement": "Garmin Connect calendar", "limitations": "Can contain workout definitions; use compact mode when available."},
        "get_calendar_year": {"category": "calendar", "example": {"year": 2026},
                              "returns": "annual Garmin calendar summary", "raw_or_processed": "raw",
                              "device_requirement": "Garmin Connect calendar", "limitations": "Summary, not a substitute for detailed event reads."},
        "get_calendar_event": {"category": "calendar", "example": {"event_id": 123},
                               "returns": "one Garmin calendar event", "raw_or_processed": "raw",
                               "device_requirement": "Garmin Connect calendar", "limitations": "Event must exist in the account."},
        "get_primary_event": {"category": "calendar", "example": {},
                              "returns": "Garmin primary event", "raw_or_processed": "raw",
                              "device_requirement": "Garmin Connect calendar", "limitations": "May return no event."},
        "get_upcoming_events": {"category": "calendar", "example": {"days_forward": 90, "limit": 10},
                                "returns": "upcoming Garmin events", "raw_or_processed": "raw",
                                "device_requirement": "Garmin Connect calendar", "limitations": "Bounded by days_forward and limit."},
        "get_courses": {"category": "courses", "example": {},
                         "returns": "Garmin Connect courses/routes", "raw_or_processed": "raw",
                         "device_requirement": "courses saved in Garmin Connect", "limitations": "Route geometry may be sensitive; do not include unless requested."},
        "get_course": {"category": "courses", "example": {"course_id": 123},
                       "returns": "one Garmin course", "raw_or_processed": "raw",
                       "device_requirement": "course saved in Garmin Connect", "limitations": "May include GPS route data."},
        "get_course_favorites": {"category": "courses", "example": {},
                                 "returns": "favorite Garmin courses", "raw_or_processed": "raw",
                                 "device_requirement": "courses saved in Garmin Connect", "limitations": "May include GPS route data."},
        "get_pace_bands": {"category": "performance", "example": {},
                           "returns": "Garmin pace bands", "raw_or_processed": "raw",
                           "device_requirement": "Garmin profile", "limitations": "Not equivalent to a lactate-threshold test."},
        "get_activity": {"category": "activities", "example": {"activity_id": 123},
                         "returns": "Garmin activity summary plus normalized pace/distance", "raw_or_processed": "raw_and_normalized",
                         "device_requirement": "recorded Garmin activity", "limitations": "Fields vary by activity and device."},
        "get_activity_splits": {"category": "activities", "example": {"activity_id": 123},
                                "returns": "Garmin lap/split DTOs", "raw_or_processed": "raw",
                                "device_requirement": "recorded activity", "limitations": "Split availability depends on activity."},
        "get_activity_gps": {"category": "activities", "example": {"activity_id": 123, "max_points": 2000},
                             "returns": "sampled GPS route points", "raw_or_processed": "processed",
                             "device_requirement": "activity file with GPS", "limitations": "Sensitive GPS; use only on explicit request."},
        "get_activity_details": {"category": "activities", "example": {"activity_id": 123, "maxchart": 2000, "maxpoly": 0},
                                 "returns": "bounded HR, pace, cadence and power series", "raw_or_processed": "raw",
                                 "device_requirement": "recorded activity", "limitations": "Series may be absent for some sports/devices."},
        "get_activity_workouts": {"category": "activities", "example": {"activity_id": 123},
                                  "returns": "structured workout linked to completed activity", "raw_or_processed": "raw",
                                  "device_requirement": "activity completed from a structured workout", "limitations": "May return empty when not linked."},
        "get_activity_weather": {"category": "activities", "example": {"activity_id": 123},
                                 "returns": "Garmin-recorded activity weather", "raw_or_processed": "raw",
                                 "device_requirement": "activity with weather data", "limitations": "Watch temperature is not necessarily ambient air temperature."},
        "get_activity_hr_in_timezones": {"category": "heart_rate", "example": {"activity_id": 123},
                                         "returns": "time spent in Garmin HR zones", "raw_or_processed": "raw",
                                         "device_requirement": "activity with HR samples", "limitations": "Only answers time above cap when cap equals a zone boundary."},
        "get_heart_rate_zones": {"category": "heart_rate", "example": {"generate_defaults": False},
                                 "returns": "configured HR zone floors by sport", "raw_or_processed": "raw",
                                 "device_requirement": "Garmin profile", "limitations": "Current profile only; not historical zone configuration."},
        "get_training_readiness": {"category": "training", "example": {"day": "2026-12-07"},
                                   "returns": "daily readiness snapshots and factors", "raw_or_processed": "raw",
                                   "device_requirement": "compatible Garmin device and recorded readiness", "limitations": "Can contain multiple snapshots per day."},
        "get_training_status": {"category": "training", "example": {"day": "2026-12-07"},
                                "returns": "training status, load balance and related metrics", "raw_or_processed": "raw",
                                "device_requirement": "compatible Garmin device", "limitations": "Garmin may omit historical days."},
        "get_hrv": {"category": "recovery", "example": {"day": "2026-12-07"},
                    "returns": "daily HRV summary", "raw_or_processed": "raw",
                    "device_requirement": "HRV-capable device and overnight recording", "limitations": "Pinned client exposes daily summary, not return_timeseries."},
        "get_sleep": {"category": "recovery", "example": {"day": "2026-12-07"},
                      "returns": "sleep summary and optional timeline", "raw_or_processed": "raw",
                      "device_requirement": "compatible Garmin sleep tracking", "limitations": "Compact tool strips large timeline arrays by default."},
        "get_lactate_threshold": {"category": "performance", "example": {"latest": False, "start_date": "2026-11-01", "end_date": "2026-12-08", "aggregation": "daily"},
                                  "returns": "lactate threshold HR, speed and power", "raw_or_processed": "raw",
                                  "device_requirement": "compatible running device and Garmin threshold estimate", "limitations": "May not be available for all users or dates."},
        "get_race_predictions": {"category": "performance", "example": {"startdate": "2026-11-01", "enddate": "2026-12-08", "_type": "daily"},
                                 "returns": "Garmin race time predictions", "raw_or_processed": "raw",
                                 "device_requirement": "Garmin performance metrics", "limitations": "Estimates, not race guarantees."},
        "get_personal_record": {"category": "records", "example": {"include_history": True, "months": 12},
                                "returns": "personal record entries", "raw_or_processed": "raw",
                                "device_requirement": "recorded activities", "limitations": "History depth depends on Garmin account."},
        "get_gear_list": {"category": "gear", "example": {"start": 0, "limit": 20},
                          "returns": "linked Garmin gear list", "raw_or_processed": "raw",
                          "device_requirement": "gear registered in Garmin Connect", "pagination": "start/limit, max limit 100",
                          "limitations": "Only user-linked gear appears."},
        "get_gear_details": {"category": "gear", "example": {"gear_uuid": "uuid"},
                             "returns": "one gear item", "raw_or_processed": "raw",
                             "device_requirement": "gear registered in Garmin Connect", "limitations": "Uses v2 dashed UUID."},
        "get_gear_stats": {"category": "gear", "example": {"gear_uuid": "uuid"},
                           "returns": "Garmin gear usage statistics", "raw_or_processed": "raw",
                           "device_requirement": "gear linked to activities", "limitations": "Unlinked activity mileage is not included."},
        "get_gear_activities": {"category": "gear", "example": {"gear_uuid": "uuid", "limit": 1000},
                               "returns": "activities linked to gear", "raw_or_processed": "raw",
                               "device_requirement": "gear linked to activities", "pagination": "limit, max 1000",
                               "limitations": "Bounded to 1000 activities per call."},
        "get_running_economy_range": {"category": "performance", "example": {"start": "2026-11-01", "end": "2026-12-01", "aggregation": "weekly"},
                                      "returns": "Garmin running-economy history", "raw_or_processed": "Garmin_metric",
                                      "device_requirement": "compatible running device and supported data", "limitations": "Account/device availability varies."},
        "get_endurance_score": {"category": "performance", "example": {"startdate": "2026-11-01", "enddate": "2026-12-01", "aggregation": "weekly"},
                                "returns": "Garmin endurance score history", "raw_or_processed": "Garmin_metric",
                                "device_requirement": "compatible Garmin device", "limitations": "Account/device availability varies."},
        "get_running_tolerance": {"category": "performance", "example": {"startdate": "2026-11-01", "enddate": "2026-12-01", "aggregation": "weekly"},
                                  "returns": "Garmin running-tolerance history", "raw_or_processed": "Garmin_metric",
                                  "device_requirement": "compatible Garmin device", "limitations": "Not an injury-risk diagnosis."},
        "get_hill_score": {"category": "performance", "example": {"startdate": "2026-11-01", "enddate": "2026-12-01"},
                           "returns": "Garmin hill score", "raw_or_processed": "Garmin_metric",
                           "device_requirement": "compatible Garmin device and hill activity data", "limitations": "May be absent for some accounts."},
        "get_training_readiness_range": {"category": "training", "example": {"start": "2026-11-01", "end": "2026-11-30"},
                                         "returns": "Garmin readiness history including snapshots", "raw_or_processed": "raw",
                                         "device_requirement": "compatible device", "limitations": "Can include multiple snapshots per day."},
        "get_weekly_training_status": {"category": "training", "example": {"start": "2026-11-01", "end": "2026-12-01"},
                                       "returns": "Garmin weekly training status/load history", "raw_or_processed": "Garmin_metric",
                                       "device_requirement": "compatible device", "limitations": "Garmin history depth varies."},
        "get_heat_altitude_acclimation_range": {"category": "acclimation", "example": {"start": "2026-11-01", "end": "2026-11-30", "aggregation": "daily"},
                                                "returns": "Garmin heat and altitude acclimation history", "raw_or_processed": "Garmin_metric",
                                                "device_requirement": "compatible device and environmental exposure", "limitations": "Not available for every day."},
        "get_cycling_ability_range": {"category": "cycling", "example": {"start": "2026-11-01", "end": "2026-11-30", "aggregation": "DAILY"},
                                      "returns": "Garmin cycling ability history", "raw_or_processed": "Garmin_metric",
                                      "device_requirement": "compatible cycling device", "limitations": "Cycling-only capability."},
        "get_stamina_curve": {"category": "performance", "example": {"cdate": "2026-12-07", "sport_type": "running"},
                              "returns": "Garmin stamina curve", "raw_or_processed": "Garmin_metric",
                              "device_requirement": "compatible stamina-capable device and activity", "limitations": "May be missing for older activities."},
        "get_critical_swim_speed_range": {"category": "swimming", "example": {"start": "2026-11-01", "end": "2026-11-30"},
                                          "returns": "Garmin critical swim speed history", "raw_or_processed": "Garmin_metric",
                                          "device_requirement": "compatible swim tracking", "limitations": "Swimming-only capability."},
        "get_power_curve": {"category": "power", "example": {"start": "2026-11-01", "end": "2026-11-30", "sport": "cycling"},
                            "returns": "Garmin power curve", "raw_or_processed": "Garmin_metric",
                            "device_requirement": "power-meter or compatible power source", "limitations": "Requires power data."},
        "get_fitness_age_daily": {"category": "wellness", "example": {"start": "2026-11-01", "end": "2026-11-30"},
                                  "returns": "Garmin fitness-age daily history", "raw_or_processed": "Garmin_metric",
                                  "device_requirement": "compatible Garmin profile/device", "limitations": "Availability varies."},
        "get_fitness_age_weekly": {"category": "wellness", "example": {"end": "2026-12-07", "weeks": 52},
                                   "returns": "Garmin fitness-age weekly history", "raw_or_processed": "Garmin_metric",
                                   "device_requirement": "compatible Garmin profile/device", "limitations": "Availability varies."},
        "get_training_load_activities": {"category": "training", "example": {"startdate": "2026-11-01", "enddate": "2026-11-30", "metrics": ["aerobicTrainingEffect"]},
                                         "returns": "activity training-load metrics", "raw_or_processed": "raw",
                                         "device_requirement": "activities with load metrics", "limitations": "Metric names are Garmin-defined."},
        "get_weekly_activity_stats": {"category": "activities", "example": {"start": "2026-11-01", "end": "2026-11-30", "group_by_activity_type": True},
                                      "returns": "weekly activity aggregates", "raw_or_processed": "Garmin_aggregate",
                                      "device_requirement": "recorded activities", "limitations": "Aggregation definitions are Garmin-owned."},
        "get_fastest_splits": {"category": "records", "example": {"start": "2026-01-01", "end": "2026-12-01", "activity_type": "running", "number_of_bests": 10},
                               "returns": "fastest Garmin split performances", "raw_or_processed": "Garmin_aggregate",
                               "device_requirement": "recorded activities with split data", "limitations": "Split distances are Garmin-defined."},
        "get_activity_typed_splits": {"category": "activities", "example": {"activity_id": 123},
                                      "returns": "typed activity split details", "raw_or_processed": "raw",
                                      "device_requirement": "activity with split detail", "limitations": "May be absent for some sports."},
        "get_activity_step_details": {"category": "activities", "example": {"activity_id": 123},
                                      "returns": "activity step details", "raw_or_processed": "raw",
                                      "device_requirement": "activity recorded from structured steps", "limitations": "May be empty when no step detail exists."},
        "get_activity_laps": {"category": "activities", "example": {"activity_id": 123},
                              "returns": "activity lap data", "raw_or_processed": "raw",
                              "device_requirement": "activity with laps", "limitations": "Lap definitions vary by sport."},
        "get_activity_power_in_timezones": {"category": "power", "example": {"activity_id": 123},
                                            "returns": "activity power-zone time totals", "raw_or_processed": "raw",
                                            "device_requirement": "activity with power data", "limitations": "Requires power zones."},
        "get_activity_exercise_sets": {"category": "strength", "example": {"activity_id": 123},
                                       "returns": "strength exercise sets", "raw_or_processed": "raw",
                                       "device_requirement": "strength activity", "limitations": "Strength-only data."},
        "get_available_metrics": {"category": "activities", "example": {"start": "2026-11-01", "end": "2026-11-30", "activity_types": ["running"]},
                                  "returns": "metrics available for selected activity types", "raw_or_processed": "raw",
                                  "device_requirement": "recorded activities", "limitations": "Describes available metrics; does not retrieve their samples."},
    }
    rows = []
    async with garmin.workout_client(principal) as client:
        for name in sorted(garmin.READ_METHODS):
            target = getattr(client, name, None)
            if target is None:
                continue
            signature = None
            try:
                signature = inspect.signature(target)
                arguments = [{"name": p.name,
                              "type": (getattr(p.annotation, "__name__", str(p.annotation))
                                      if p.annotation is not inspect.Parameter.empty else "unknown"),
                              "required": p.default is inspect.Parameter.empty,
                              "default": None if p.default is inspect.Parameter.empty else repr(p.default)}
                             for p in signature.parameters.values()]
            except (TypeError, ValueError):
                arguments = []
            details = metadata.get(name, {})
            example = details.get("example")
            if example is None:
                example = _garmin_capability_example(name, signature) if signature is not None else {}
            rows.append({"name": name, "description": details.get("description") or (
                             f"Read {details.get('returns')} from Garmin Connect."
                             if details.get("returns") else
                             f"Read Garmin Connect {name.replace('_', ' ')} data; inspect the returned fields."
                         ), "description_quality": "reviewed" if details.get("description") else "generated_summary",
                         "category": details.get("category") or _garmin_capability_category(name),
                         "arguments": arguments, "example": example,
                         "example_is_template": name not in metadata or details.get("example") is None,
                         "returns": details.get("returns") or "Garmin Connect response; inspect returned fields",
                         "raw_or_processed": details.get("raw_or_processed") or "raw",
                         "side_effects": "read", "device_requirement": details.get("device_requirement") or "Account/device dependent; availability may be absent",
                         "pagination": details.get("pagination"), "max_range": details.get("max_range"),
                         "limitations": details.get("limitations") or "Not live-verified; response and history depth vary by account, device and date.",
                         "status": "exposed_allowlisted",
                         "installed_version": installed_version, "last_live_check": None,
                         "source": "RunFuel adapter"})
        if include_unexposed:
            raw = getattr(client, "client", None)
            if raw is not None:
                for name in sorted(n for n in dir(raw)
                                   if not n.startswith("_") and callable(getattr(raw, n, None))):
                    if name in garmin.READ_METHODS:
                        continue
                    signature = None
                    try:
                        signature = inspect.signature(getattr(raw, name))
                        arguments = [{"name": p.name,
                                      "type": (getattr(p.annotation, "__name__", str(p.annotation))
                                      if p.annotation is not inspect.Parameter.empty else "unknown"),
                                      "required": p.default is inspect.Parameter.empty,
                                      "default": None if p.default is inspect.Parameter.empty else repr(p.default)}
                                     for p in signature.parameters.values()]
                    except (TypeError, ValueError):
                        arguments = []
                    rows.append({"name": name, "description": "Installed Garmin client method; not reviewed or exposed by RunFuel.",
                                 "description_quality": "unreviewed", "category": _garmin_capability_category(name), "arguments": arguments,
                                 "example": _garmin_capability_example(name, signature) if signature is not None else {},
                                 "example_is_template": True, "returns": "Garmin Connect response; inspect returned fields",
                                 "raw_or_processed": "raw",
                                 "side_effects": "unreviewed; may read, write or administer account state; never invoke through generic read",
                                 "device_requirement": None,
                                 "pagination": None, "max_range": None, "limitations": "Not reviewed; do not invoke generically.",
                                 "status": "installed_but_not_exposed", "installed_version": installed_version,
                                 "last_live_check": None, "source": "installed Garmin client"})
    if category:
        rows = [row for row in rows if row.get("category") == category]
    return {"installed_version": installed_version, "count": len(rows), "methods": rows,
            "generic_read_policy": "explicit allowlist only; no arbitrary method dispatch"}


async def garmin_get_lactate_threshold(latest: bool = True, start_date: str | None = None,
                                       end_date: str | None = None, aggregation: str = "daily") -> dict:
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    return await garmin.read_data(request_identity.get_principal(), "get_lactate_threshold",
                                  latest, start_date, end_date, aggregation)


async def garmin_get_race_predictions(startdate: str | None = None, enddate: str | None = None,
                                      prediction_type: str | None = None) -> dict:
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    return await garmin.read_data(request_identity.get_principal(), "get_race_predictions",
                                  startdate, enddate, prediction_type)


async def garmin_get_personal_records(include_history: bool | None = None,
                                      months: int | None = None) -> dict:
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    return await garmin.read_data(request_identity.get_principal(), "get_personal_record",
                                  include_history, months)


async def garmin_get_gear_list(start: int = 0, limit: int = 20) -> list:
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    return await garmin.read_data(request_identity.get_principal(), "get_gear_list", start, limit)


async def garmin_get_gear_details(gear_uuid: str) -> dict:
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    return await garmin.read_data(request_identity.get_principal(), "get_gear_details", gear_uuid)


async def garmin_get_gear_stats(gear_uuid: str) -> dict:
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    return await garmin.read_data(request_identity.get_principal(), "get_gear_stats", gear_uuid)


async def garmin_get_gear_activities(gear_uuid: str, limit: int = 1000) -> list:
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    return await garmin.read_data(request_identity.get_principal(), "get_gear_activities", gear_uuid, limit)


async def garmin_get_activity_weather(activity_id: int) -> dict:
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    return await garmin.read_data(request_identity.get_principal(), "get_activity_weather", activity_id)


async def garmin_compare_plan(plan_id: str, start_date: str, end_date: str,
                            timezone: str = "Pacific/Auckland", hr_caps: dict | None = None,
                            done_threshold: float = 0.9, move_window_days: int = 3,
                            detail: str = "summary",
                            publish_manifest_id: str | None = None) -> dict:
    """Compare a saved plan with Garmin calendar entries, activities and full-resolution FIT HR samples.

    Pass publish_manifest_id to compare against the immutable session snapshots captured during block publishing.

    Read-only. A matching workout ID is strong evidence; same-day sport-only matches are labelled probable.
    """
    from datetime import date, timedelta
    from api.full_read_write import get_services
    from api.garmin_plan_compare import compare_plan, matched_activity_ids
    if detail not in {"summary", "steps"}:
        raise ValueError("detail must be summary or steps.")
    first, last = date.fromisoformat(start_date), date.fromisoformat(end_date)
    if first > last or (last - first).days > 84:
        raise ValueError("Plan comparison range must be ordered and no longer than 85 days.")
    week_start = first - timedelta(days=first.weekday())
    week_end = last + timedelta(days=6 - last.weekday())
    principal = request_identity.get_principal()
    vault, garmin, _, _ = get_services()
    plan = await vault.get_training_plan(principal, plan_id)
    plan_source = "current_saved_plan"
    source_revision = plan.get("revision")
    if publish_manifest_id:
        manifest = await vault.get_training_block_publish_manifest(principal, publish_manifest_id)
        if not manifest or manifest.get("plan_id") != plan_id:
            raise KeyError("Publish manifest not found for this plan.")
        manifest_start = date.fromisoformat(manifest["start_date"])
        manifest_end = date.fromisoformat(manifest["end_date"])
        if first < manifest_start or last > manifest_end:
            raise ValueError("Comparison range must be within the publish manifest date range.")
        snapshots = [
            row.get("session_snapshot") for row in manifest.get("sessions", [])
            if isinstance(row, dict) and row.get("session_snapshot")
            and week_start <= date.fromisoformat(row["date"]) <= week_end
        ]
        if not snapshots:
            raise ValueError("Publish manifest contains no historical session snapshots for this range.")
        if any(not isinstance(item, dict) or not isinstance(item.get("workout"), dict) for item in snapshots):
            raise ValueError("Publish manifest contains an incomplete historical session snapshot.")
        plan = {**plan, "revision": manifest.get("plan_revision"), "sessions": snapshots}
        plan_source = "published_manifest_snapshot"
        source_revision = manifest.get("plan_revision")
    expanded_start = min(first - timedelta(days=move_window_days), week_start).isoformat()
    expanded_end = max(last + timedelta(days=move_window_days), week_end).isoformat()
    if (date.fromisoformat(expanded_end) - date.fromisoformat(expanded_start)).days > 92:
        raise ValueError("Comparison range plus weekly coverage and move window exceeds Garmin's 93-day calendar limit.")
    calendar_failed = False
    activity_failed = False
    try:
        calendar = await garmin.get_calendar(principal, expanded_start, expanded_end, compact=False)
        if calendar is None or calendar == {}:
            calendar = []
        elif isinstance(calendar, dict):
            calendar = [calendar]
        if not isinstance(calendar, list):
            raise RuntimeError("Garmin calendar returned an unexpected response.")
    except Exception:
        calendar = []
        calendar_failed = True
    activities = []
    page = 0
    try:
        while page < 10:
            result = await garmin.read_data(
                principal, "get_activities_by_date", expanded_start, expanded_end,
                page, 200, "",
            )
            items = result.get("activities", []) if isinstance(result, dict) else []
            activities.extend(items)
            if not isinstance(result, dict) or not result.get("has_more"):
                break
            page += 1
        else:
            raise RuntimeError("Activity pagination exceeded the safe page limit.")
    except Exception:
        activity_failed = True
    # Activity-list endpoints do not consistently include workout linkage or context.
    # Enrich rows from the detail endpoint so exact workout IDs and summaryDTO fields
    # are available to the comparison engine.
    if not activity_failed:
        for activity in activities:
            if not isinstance(activity, dict):
                continue
            aid = activity.get("activityId") or activity.get("activity_id")
            if aid is None:
                continue
            if activity.get("workoutId") is None or not activity.get("summaryDTO"):
                try:
                    detail_row = await garmin.read_data(principal, "get_activity", aid)
                    if isinstance(detail_row, dict):
                        activity["metadataDTO"] = detail_row.get("metadataDTO") or {}
                        activity["summaryDTO"] = detail_row.get("summaryDTO") or {}
                        if activity.get("workoutId") is None:
                            activity["workoutId"] = activity["metadataDTO"].get("associatedWorkoutId")
                except Exception:
                    pass
    base_comparison = compare_plan(
        plan, calendar, activities, start_date=start_date, end_date=end_date,
        timezone_name=timezone, hr_caps=hr_caps, done_threshold=done_threshold,
        move_window_days=move_window_days, activity_fetch_failed=activity_failed or calendar_failed,
    )
    matched_ids = matched_activity_ids(base_comparison)
    records_by_activity = {}
    extras_by_activity = {}
    if not activity_failed:
        for activity in activities:
            activity_id = activity.get("activityId") or activity.get("activity_id")
            if not isinstance(activity_id, int) or str(activity_id) not in matched_ids:
                continue
            try:
                records_by_activity[str(activity_id)] = await garmin.get_activity_fit_records(principal, activity_id)
            except Exception as exc:
                records_by_activity[str(activity_id)] = {"records": [], "timer_events": [],
                    "missing_reason": "fetch_failed", "error_type": type(exc).__name__}
            extras = {}
            try:
                extras["hr_zones"] = await garmin.read_data(principal, "get_activity_hr_in_timezones", activity_id)
            except Exception:
                extras["hr_zones"] = None
            try:
                extras["splits"] = await garmin.read_data(principal, "get_activity_splits", activity_id)
            except Exception:
                extras["splits"] = None
            try:
                extras["gear"] = await garmin.read_data(principal, "get_activity_gear_v2", activity_id)
            except Exception:
                extras["gear"] = None
            if not extras["gear"]:
                try:
                    extras["gear"] = await garmin.read_data(principal, "get_activity_gear", activity_id)
                except Exception:
                    extras["gear"] = None
            if detail == "steps":
                try:
                    from api.garmin_plan_compare import compact_activity_step_details
                    raw_details = await garmin.read_data(
                        principal, "get_activity_details", activity_id, 2000, 0,
                    )
                    extras["step_details"] = compact_activity_step_details(raw_details)
                except Exception:
                    extras["step_details"] = None
            extras_by_activity[str(activity_id)] = extras
    result = compare_plan(
        plan, calendar, activities, records_by_activity, extras_by_activity,
        start_date=start_date, end_date=end_date, timezone_name=timezone,
        hr_caps=hr_caps, done_threshold=done_threshold,
        move_window_days=move_window_days, activity_fetch_failed=activity_failed or calendar_failed,
        detail=detail,
    )
    result["plan_source"] = plan_source
    result["source_plan_revision"] = source_revision
    result["publish_manifest_id"] = publish_manifest_id
    result["data_coverage"] = {
        "calendar": "fetch_failed" if calendar_failed else "available",
        "activities": "fetch_failed" if activity_failed else "available",
        "fit_activities": len(records_by_activity),
        "fit_fetch_failures": sum(1 for item in records_by_activity.values() if item.get("missing_reason")),
    }
    return result


def _calendar_workout_steps(workout: dict, entry: dict) -> list[dict]:
    """Normalize Garmin calendar workout steps into the comparison HR-cap shape."""
    raw_steps = workout.get("steps") or workout.get("workoutSteps") or entry.get("steps") or []
    if not raw_steps:
        segments = workout.get("workoutSegments") or entry.get("workoutSegments") or []
        raw_steps = []
        for segment in segments if isinstance(segments, list) else []:
            if isinstance(segment, dict):
                segment_steps = segment.get("workoutSteps") or []
                if isinstance(segment_steps, list):
                    raw_steps.extend(segment_steps)
    # Flatten Garmin repeat groups recursively. RepeatGroupDTO children can
    # be nested under workoutSteps (calendar DTO) or steps (structured DTO).
    # Keep leaf steps only so a group container cannot mask its child targets.
    def flatten_steps(items):
        flattened = []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            children = item.get("workoutSteps")
            if not isinstance(children, list):
                children = item.get("steps")
            if isinstance(children, list) and children:
                flattened.extend(flatten_steps(children))
            else:
                flattened.append(item)
        return flattened

    normalized = []
    for raw in flatten_steps(raw_steps):
        step = dict(raw)
        target = step.get("target") if isinstance(step.get("target"), dict) else None
        target_type = step.get("targetType") if isinstance(step.get("targetType"), dict) else {}
        target_key = str(target_type.get("workoutTargetTypeKey") or target_type.get("typeKey") or "").casefold()
        unit = step.get("targetValueUnit")
        unit_key = (unit.get("unitKey") or unit.get("unitName") or "") if isinstance(unit, dict) else str(unit or "")
        # Garmin can label a numeric BPM range as heart.rate.zone while
        # leaving zoneNumber and targetValueUnit null. Treat it as BPM only
        # when there is no zone number and the numeric bounds are plausible.
        zone_number = step.get("zoneNumber")
        values = [value for value in (step.get("targetValueOne"), step.get("targetValueTwo"))
                  if isinstance(value, (int, float)) and not isinstance(value, bool)
                  and 30 <= float(value) <= 250]
        bpm_range = ("heart" in target_key and bool(values) and zone_number is None
                     and ("zone" not in target_key or not unit_key))
        direct_hr = "heart.rate" in target_key and "zone" not in target_key
        bpm_hr = "heart" in target_key and "bpm" in unit_key.casefold()
        if target is None and (direct_hr or bpm_hr or bpm_range) and values:
            target = {"type": "heart_rate", "minimum": min(values), "maximum": max(values)}
        if target is not None:
            step["target"] = target
        normalized.append(step)
    return normalized


async def garmin_compare_calendar(start_date: str, end_date: str,
                                timezone: str = "Pacific/Auckland",
                                hr_caps: dict | None = None,
                                done_threshold: float = 0.9,
                                move_window_days: int = 0,
                                detail: str = "summary") -> dict:
    """Compare Garmin calendar-scheduled workouts with activities without requiring a saved RunFuel plan."""
    from datetime import date, timedelta
    from api.full_read_write import get_services
    from api.garmin_plan_compare import compare_plan, matched_activity_ids
    if detail not in {"summary", "steps"}:
        raise ValueError("detail must be summary or steps.")
    first, last = date.fromisoformat(start_date), date.fromisoformat(end_date)
    if first > last or (last - first).days > 84:
        raise ValueError("Calendar comparison range must be ordered and no longer than 85 days.")
    if not 0 <= move_window_days <= 14:
        raise ValueError("move_window_days must be between 0 and 14.")
    _, garmin, _, _ = get_services()
    principal = request_identity.get_principal()
    week_start = first - timedelta(days=first.weekday())
    week_end = last + timedelta(days=6 - last.weekday())
    fetch_start = min(first - timedelta(days=move_window_days), week_start).isoformat()
    fetch_end = max(last + timedelta(days=move_window_days), week_end).isoformat()
    if (date.fromisoformat(fetch_end) - date.fromisoformat(fetch_start)).days > 92:
        raise ValueError("Calendar comparison range plus weekly coverage and move window exceeds Garmin's 93-day calendar limit.")
    calendar = await garmin.get_calendar(principal, fetch_start, fetch_end, compact=False)
    if calendar is None or calendar == {}:
        calendar = []
    elif isinstance(calendar, dict):
        calendar = [calendar]
    if not isinstance(calendar, list):
        raise RuntimeError("Garmin calendar returned an unexpected response.")
    activities = await _garmin_activity_range(principal, garmin, fetch_start, fetch_end)
    # Enrich activity-list rows with the detail metadata that contains the linked workout ID.
    for activity in activities:
        if not isinstance(activity, dict):
            continue
        aid = activity.get("activityId") or activity.get("activity_id")
        if aid is None:
            continue
        try:
            detail_row = await garmin.read_data(principal, "get_activity", aid)
            if isinstance(detail_row, dict):
                activity["metadataDTO"] = detail_row.get("metadataDTO") or activity.get("metadataDTO") or {}
                activity["summaryDTO"] = detail_row.get("summaryDTO") or activity.get("summaryDTO") or {}
                # Preserve Garmin's summary-level context for comparison output.
                for key in ("trainingEffect", "anaerobicTrainingEffect", "directWorkoutFeel", "directWorkoutRpe",
                            "beginPotentialStamina", "endPotentialStamina"):
                    if activity.get(key) is None and detail_row.get(key) is not None:
                        activity[key] = detail_row[key]
        except Exception:
            continue
    sessions = []
    for entry in calendar:
        if not isinstance(entry, dict):
            continue
        workout = entry.get("workout") if isinstance(entry.get("workout"), dict) else entry
        day = entry.get("calendarDate") or entry.get("date") or entry.get("scheduleDate")
        if not isinstance(day, str) or not week_start <= date.fromisoformat(day[:10]) <= week_end:
            continue
        workout_id = workout.get("workoutId") or entry.get("workoutId")
        name = workout.get("workoutName") or entry.get("workoutName") or workout.get("name")
        sport = workout.get("sport") or workout.get("sportType") or entry.get("sport") or "running"
        if isinstance(sport, dict):
            sport = sport.get("sportTypeKey") or sport.get("sportTypeName") or "unknown"
        sessions.append({
            "date": day[:10], "name": name,
            "workout": {
                "name": name, "sport": sport,
                "estimated_distance_meters": workout.get("estimatedDistanceInMeters") or entry.get("estimatedDistanceInMeters"),
                "estimated_duration_seconds": workout.get("estimatedDurationInSecs") or entry.get("estimatedDurationInSecs"),
                "steps": _calendar_workout_steps(workout, entry),
                "hr_max_bpm": workout.get("hr_max_bpm") or workout.get("hrMaxBpm"),
                "metadata": {"garmin_workout_id": workout_id,
                             "optional": bool("optional" in str(name or "").casefold())},
            },
        })
    plan = {"plan_id": None, "name": "Garmin calendar", "revision": None, "sessions": sessions}
    # Match first using summary data, then download full-resolution FIT only
    # for selected activities. This avoids downloading every activity in a long
    # calendar range and keeps the steps detail mode consistent with saved plans.
    preliminary = compare_plan(
        plan, calendar, activities, start_date=start_date, end_date=end_date,
        timezone_name=timezone, hr_caps=hr_caps,
        done_threshold=done_threshold, move_window_days=move_window_days,
        detail=detail,
    )
    matched_ids = matched_activity_ids(preliminary)
    records_by_activity = {}
    extras_by_activity = {}
    for activity in activities:
        aid = activity.get("activityId") or activity.get("activity_id")
        if aid is None or str(aid) not in matched_ids:
            continue
        try:
            records_by_activity[str(aid)] = await garmin.get_activity_fit_records(principal, aid)
        except Exception as exc:
            records_by_activity[str(aid)] = {
                "records": [], "timer_events": [],
                "missing_reason": "fetch_failed", "error_type": type(exc).__name__,
            }
        extras = {}
        try:
            extras["hr_zones"] = await garmin.read_data(principal, "get_activity_hr_in_timezones", aid)
        except Exception:
            extras["hr_zones"] = None
        try:
            extras["splits"] = await garmin.read_data(principal, "get_activity_splits", aid)
        except Exception:
            extras["splits"] = None
        try:
            extras["gear"] = await garmin.read_data(principal, "get_activity_gear_v2", aid)
        except Exception:
            extras["gear"] = None
        if not extras["gear"]:
            try:
                extras["gear"] = await garmin.read_data(principal, "get_activity_gear", aid)
            except Exception:
                extras["gear"] = None
        if detail == "steps":
            try:
                from api.garmin_plan_compare import compact_activity_step_details
                raw_details = await garmin.read_data(
                    principal, "get_activity_details", aid, 2000, 0,
                )
                extras["step_details"] = compact_activity_step_details(raw_details)
            except Exception:
                extras["step_details"] = None
        extras_by_activity[str(aid)] = extras
    result = compare_plan(
        plan, calendar, activities, records_by_activity, extras_by_activity,
        start_date=start_date, end_date=end_date,
        timezone_name=timezone, hr_caps=hr_caps,
        done_threshold=done_threshold, move_window_days=move_window_days,
        detail=detail,
    )
    result["plan_source"] = "garmin_calendar"
    result["provider_writes"] = 0
    result["data_coverage"] = {"calendar": "available", "activities": "available",
                               "fit_activities": len(records_by_activity),
                               "fit_fetch_failures": sum(1 for row in records_by_activity.values()
                                                         if row.get("missing_reason"))}
    return result


async def _garmin_activity_range(principal: str, garmin, start_date: str, end_date: str) -> list[dict]:
    from datetime import date
    first, last = date.fromisoformat(start_date), date.fromisoformat(end_date)
    if first > last or (last - first).days > 365:
        raise ValueError("Activity range must be ordered and no longer than 366 days.")
    rows = []
    page = 0
    while page < 10:
        result = await garmin.read_data(principal, "get_activities_by_date",
                                        first.isoformat(), last.isoformat(), page, 200, "")
        items = result.get("activities", []) if isinstance(result, dict) else []
        rows.extend(items)
        if not isinstance(result, dict) or not result.get("has_more"):
            return rows
        page += 1
    raise RuntimeError("Activity pagination exceeded the safe page limit.")


async def garmin_get_performance_metrics(start_date: str, end_date: str,
                                      sport: str = "running") -> dict:
    """Read Garmin performance, acclimation and sport-specific metric histories."""
    from datetime import date
    from api.full_read_write import get_services
    first, last = date.fromisoformat(start_date), date.fromisoformat(end_date)
    if first > last or (last - first).days > 366:
        raise ValueError("Performance metric range must be ordered and no longer than 367 days.")
    if sport not in {"running", "cycling", "swimming"}:
        raise ValueError("sport must be running, cycling, or swimming.")
    _, garmin, _, _ = get_services()
    principal = request_identity.get_principal()
    requests = {
        "max_metrics": ("get_max_metrics_range", (start_date, end_date, "daily", sport.upper())),
        "endurance_score": ("get_endurance_score", (start_date, end_date, "weekly")),
        "weekly_training_status": ("get_weekly_training_status", (start_date, end_date)),
        "heat_altitude_acclimation": ("get_heat_altitude_acclimation_range", (start_date, end_date, "daily")),
        "fitness_age": ("get_fitness_age_daily", (start_date, end_date)),
    }
    if sport == "running":
        requests.update({
            "running_tolerance": ("get_running_tolerance", (start_date, end_date, "weekly")),
            "hill_score": ("get_hill_score", (start_date, end_date)),
            "running_economy": ("get_running_economy_range", (start_date, end_date, "daily")),
            "stamina_curve": ("get_stamina_curve", (end_date, "running")),
            "lactate_threshold": ("get_lactate_threshold", (False, start_date, end_date, "daily")),
        })
    elif sport == "cycling":
        requests.update({
            "cycling_ability": ("get_cycling_ability_range", (start_date, end_date, "DAILY")),
            "power_curve": ("get_power_curve", (start_date, end_date, "cycling")),
        })
    else:
        requests["critical_swim_speed"] = ("get_critical_swim_speed_range", (start_date, end_date, "daily"))
    results = {}
    for key, (method, args) in requests.items():
        try:
            results[key] = {"data": await garmin.read_data(principal, method, *args),
                            "status": "available", "source": "Garmin"}
        except Exception as exc:
            results[key] = {"data": None, "status": "unavailable_or_not_recorded",
                            "error_type": type(exc).__name__}
    return {"sport": sport, "start_date": start_date, "end_date": end_date,
            "metrics": results,
            "limitations": ["Metric availability depends on Garmin device, account, sport and history.",
                            "No missing metric is estimated or replaced with a synthetic score."]}


async def garmin_training_load_review(start_date: str, end_date: str,
                                      timezone: str = "Pacific/Auckland") -> dict:
    """Review Garmin activity load, weekly sport totals and daily recovery data."""
    from datetime import date, timedelta
    from api.full_read_write import get_services
    from api.garmin_analysis import training_load_review
    first, last = date.fromisoformat(start_date), date.fromisoformat(end_date)
    if first > last or (last - first).days >= 31:
        raise ValueError("Training-load review range must be ordered and no longer than 31 days.")
    _, garmin, _, _ = get_services()
    principal = request_identity.get_principal()
    activities = await _garmin_activity_range(principal, garmin, start_date, end_date)
    daily = []
    current = first
    while current <= last:
        day = current.isoformat()
        row = {"date": day}
        for key, method in (("training_status", "get_training_status"), ("readiness", "get_training_readiness"),
                            ("hrv", "get_hrv"), ("sleep", "get_sleep"), ("resting_hr", "get_resting_hr")):
            try:
                row[key] = await garmin.read_data(principal, method, day)
                if key == "sleep":
                    row[key] = _compact_sleep_payload(row[key])
            except Exception as exc:
                row[key] = {"value": None, "missing_reason": "fetch_failed", "error_type": type(exc).__name__}
        daily.append(row)
        current += timedelta(days=1)
    return training_load_review(activities, daily, timezone_name=timezone)


async def garmin_performance_trends(start_date: str, end_date: str) -> dict:
    """Read Garmin lactate-threshold history, race predictions and personal records."""
    from api.full_read_write import get_services
    from api.garmin_analysis import performance_trends
    _, garmin, _, _ = get_services()
    principal = request_identity.get_principal()
    threshold = predictions = records = None
    try:
        threshold = await garmin.read_data(principal, "get_lactate_threshold",
                                           False, start_date, end_date, "daily")
    except Exception:
        pass
    try:
        predictions = await garmin.read_data(principal, "get_race_predictions",
                                              start_date, end_date, "daily")
    except Exception:
        pass
    try:
        records = await garmin.read_data(principal, "get_personal_record", True, 12)
    except Exception:
        pass
    return performance_trends(threshold, predictions, records)


async def garmin_efficiency_trend(start_date: str, end_date: str,
                                  timezone: str = "Pacific/Auckland") -> dict:
    """Calculate a comparable-run speed-per-heartbeat proxy; not a lab economy test."""
    from api.full_read_write import get_services
    from api.garmin_analysis import efficiency_trend
    _, garmin, _, _ = get_services()
    activities = await _garmin_activity_range(request_identity.get_principal(), garmin, start_date, end_date)
    return efficiency_trend(activities, timezone_name=timezone)


async def garmin_long_run_progression(start_date: str, end_date: str,
                                      timezone: str = "Pacific/Auckland",
                                      minimum_distance_m: float = 8000) -> dict:
    """Report the longest recorded run above the explicit weekly distance threshold."""
    from api.full_read_write import get_services
    from api.garmin_analysis import long_run_progression
    _, garmin, _, _ = get_services()
    activities = await _garmin_activity_range(request_identity.get_principal(), garmin, start_date, end_date)
    return long_run_progression(activities, timezone_name=timezone, minimum_distance_m=minimum_distance_m)


async def garmin_race_readiness(event_date: str, goal_time_seconds: int | None,
                                start_date: str, end_date: str,
                                timezone: str = "Pacific/Auckland") -> dict:
    """Build a race-evidence checklist; deliberately does not calculate a readiness score."""
    from api.full_read_write import get_services
    from api.garmin_analysis import race_readiness, long_run_progression, training_load_review
    _, garmin, _, _ = get_services()
    principal = request_identity.get_principal()
    activities = await _garmin_activity_range(principal, garmin, start_date, end_date)
    long_runs = long_run_progression(activities, timezone_name=timezone)
    load = training_load_review(activities, [], timezone_name=timezone)
    try:
        predictions = await garmin.read_data(
            principal, "get_race_predictions", start_date, end_date, "daily",
        )
    except Exception:
        predictions = None
    return race_readiness(event_date, goal_time_seconds, predictions=predictions,
                          long_runs=long_runs, training_load=load)


async def garmin_load_change_flags(start_date: str, end_date: str,
                                   timezone: str = "Pacific/Auckland",
                                   thresholds: dict | None = None) -> dict:
    """Flag configurable observed weekly volume changes only; not injury risk."""
    from api.full_read_write import get_services
    from api.garmin_analysis import training_load_review, load_change_flags
    _, garmin, _, _ = get_services()
    activities = await _garmin_activity_range(request_identity.get_principal(), garmin, start_date, end_date)
    review = training_load_review(activities, [], timezone_name=timezone)
    return load_change_flags(review["weekly"], review["daily"], thresholds=thresholds)


async def garmin_compare_periods(start_a: str, end_a: str, start_b: str, end_b: str,
                                 timezone: str = "Pacific/Auckland") -> dict:
    """Compare running/cycling volume over two periods using identical definitions."""
    from api.full_read_write import get_services
    from api.garmin_analysis import training_load_review, compare_periods
    _, garmin, _, _ = get_services()
    principal = request_identity.get_principal()
    activities_a = await _garmin_activity_range(principal, garmin, start_a, end_a)
    activities_b = await _garmin_activity_range(principal, garmin, start_b, end_b)
    review_a = training_load_review(activities_a, [], timezone_name=timezone)
    review_b = training_load_review(activities_b, [], timezone_name=timezone)
    def aggregate(weekly):
        keys = ("running_distance_m", "running_duration_s", "cycling_distance_m",
                "cycling_duration_s", "activity_count")
        return {key: sum(row.get(key, 0) or 0 for row in weekly) for key in keys}
    return {"period_a": {"start": start_a, "end": end_a},
            "period_b": {"start": start_b, "end": end_b},
            **compare_periods(aggregate(review_a["weekly"]), aggregate(review_b["weekly"]))}


async def garmin_gear_report(limits_km: dict | None = None) -> dict:
    """Report Garmin-linked gear distance against optional user-defined limits."""
    from api.full_read_write import get_services
    from api.garmin_analysis import gear_report
    _, garmin, _, _ = get_services()
    principal = request_identity.get_principal()
    items = await garmin.read_data(principal, "get_gear_list", 0, 100)
    stats, linked_activities = {}, {}
    for item in items if isinstance(items, list) else []:
        gear_id = item.get("uuid") or item.get("gearUUID")
        if gear_id:
            try:
                stats[str(gear_id)] = await garmin.read_data(principal, "get_gear_stats", gear_id)
            except Exception:
                stats[str(gear_id)] = {}
            try:
                linked_activities[str(gear_id)] = await garmin.read_data(
                    principal, "get_gear_activities", gear_id, 1000,
                )
            except Exception:
                linked_activities[str(gear_id)] = None
    return gear_report(items if isinstance(items, list) else [], stats, limits_km, linked_activities)


async def garmin_get_activity_context(activity_id: int) -> dict:
    """Join activity summary, Garmin-recorded weather, feel, effort and linked gear metadata."""
    from api.full_read_write import get_services
    from api.garmin_analysis import activity_context
    _, garmin, _, _ = get_services()
    principal = request_identity.get_principal()
    raw_activity = await garmin.read_data(principal, "get_activity", activity_id)
    activity = dict(raw_activity) if isinstance(raw_activity, dict) else {}
    summary = activity.get("summaryDTO") if isinstance(activity.get("summaryDTO"), dict) else {}
    # Garmin places feel, RPE and stamina in summaryDTO, not the activity-list row.
    activity.update(summary)
    activity.setdefault("activityId", activity_id)
    try:
        weather = await garmin.read_data(principal, "get_activity_weather", activity_id)
    except Exception:
        weather = None

    linked_gear = activity.get("gear") or raw_activity.get("gear")
    try:
        gear_rows = await garmin.read_data(principal, "get_activity_gear_v2", activity_id)
        if isinstance(gear_rows, list):
            linked_gear = gear_rows[0] if gear_rows else linked_gear
        elif isinstance(gear_rows, dict):
            linked_gear = gear_rows
    except Exception:
        pass
    if not linked_gear and isinstance(raw_activity, dict):
        gear_rows = raw_activity.get("activityGear") or raw_activity.get("gear")
        if isinstance(gear_rows, (dict, list)):
            linked_gear = gear_rows[0] if isinstance(gear_rows, list) and gear_rows else gear_rows
    return activity_context(activity, weather, linked_gear)


async def garmin_get_training_plan_session(plan_id: str, session_date: str) -> dict:
    """Read one dated session from a saved plan for review and separate Garmin workout creation."""
    from datetime import date
    from api.full_read_write import get_services

    if not isinstance(session_date, str):
        raise ValueError("session_date must use YYYY-MM-DD.")
    try:
        parsed_date = date.fromisoformat(session_date)
    except ValueError:
        raise ValueError("session_date must be a valid YYYY-MM-DD date.") from None
    if parsed_date.isoformat() != session_date:
        raise ValueError("session_date must use canonical YYYY-MM-DD format.")

    vault, _, _, _ = get_services()
    plan = await vault.get_training_plan(request_identity.get_principal(), plan_id)
    matches = [
        session for session in plan.get("sessions", [])
        if isinstance(session, dict) and session.get("date") == session_date
    ]
    if not matches:
        raise KeyError(f"No session found for {session_date} in this training plan.")
    if len(matches) != 1:
        raise ValueError("Saved plan contains duplicate sessions for this date.")
    session = matches[0]
    workout = session.get("workout")
    if not isinstance(workout, dict):
        raise ValueError("Saved plan session has no valid structured workout.")
    return {
        "plan_id": plan_id,
        "plan_name": plan.get("name"),
        "plan_revision": plan.get("revision"),
        "session": session,
        "provider_writes": 0,
        "message": "Read-only session retrieval. No Garmin workout was created, uploaded or scheduled.",
    }


async def garmin_update_training_plan(plan_id: str, plan_name: str, sessions: list[dict],
                                      expected_revision: int) -> dict:
    """Replace a saved plan using optimistic revision checking; does not mutate Garmin."""
    request_identity.require_scope("runfuel:write")
    from api.full_read_write import get_services
    preview = await garmin_preview_running_plan(plan_name, sessions)
    vault, _, _, _ = get_services()
    return await vault.update_training_plan(
        request_identity.get_principal(), plan_id, preview, expected_revision,
    )


async def garmin_delete_training_plan(plan_id: str, expected_revision: int,
                                      approved: bool = False) -> dict:
    """Delete a saved local training plan; requires write scope and explicit approved=true confirmation."""
    request_identity.require_scope("runfuel:write")
    if approved is not True:
        raise PermissionError("Deleting a training plan requires explicit approval.")
    from api.full_read_write import get_services
    vault, _, _, _ = get_services()
    return await vault.delete_training_plan(
        request_identity.get_principal(), plan_id, expected_revision,
    )


async def garmin_connect_get_workouts(start: int = 0, limit: int = 100,
                                   order_by: str | None = None, order_seq: str | None = None,
                                   include_atp: bool | None = None) -> list[dict]:
    """List Garmin workouts with offset pagination and optional stable sorting.

    order_by: WORKOUT_NAME, WORKOUT_SPORT_PK, CREATED_DATE, UPDATE_DATE or WORKOUT_PROVIDER.
    order_seq: ASC or DESC. include_atp optionally includes adaptive training plan workouts.
    """
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    result = await garmin.get_workouts(
        request_identity.get_principal(), start=start, limit=limit,
        order_by=order_by, order_seq=order_seq, include_atp=include_atp,
    )
    return _sanitize_activity_payload(result)


async def garmin_connect_get_workout_count(include_atp: bool = False) -> dict:
    """Return Garmin's workout library counts by sport to calculate total pages."""
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    return await garmin.get_workout_count(request_identity.get_principal(), include_atp=include_atp)


async def garmin_connect_get_workout(workout_id: int) -> dict:
    """Read one complete Garmin workout definition by its provider workout ID."""
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    result = await garmin.get_workout(request_identity.get_principal(), workout_id)
    return _sanitize_activity_payload(result)


async def garmin_connect_get_workout_structured(workout_id: int) -> dict:
    """Read a Garmin workout as a structured draft and report any conversion loss.

    Only use structured_workout for editing when conversion_report.editable is true.
    """
    from api.full_read_write import get_services
    from runfuel.providers.garmin.workout_adapter import from_garmin_dto
    _, garmin, _, _ = get_services()
    raw = await garmin.get_workout(request_identity.get_principal(), workout_id)
    converted = from_garmin_dto(_sanitize_activity_payload(raw))
    return {
        "workout_id": workout_id,
        "structured_workout": converted["workout"],
        "conversion_report": converted["conversion_report"],
    }


async def garmin_connect_get_devices() -> list[dict]:
    """List this account's Garmin devices with only the identifiers needed for workout push."""
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    result = await garmin.read_data(request_identity.get_principal(), "get_devices")
    if not isinstance(result, list):
        raise RuntimeError("Garmin returned an unexpected device-list response.")
    devices = []
    for item in result:
        if not isinstance(item, dict) or item.get("deviceId") is None:
            continue
        try:
            device_id = int(item["deviceId"])
        except (TypeError, ValueError):
            continue
        if device_id <= 0:
            continue
        devices.append({
            "device_id": device_id,
            "device_name": item.get("displayName") or item.get("deviceName") or item.get("productDisplayName"),
            "device_type": item.get("deviceType") or item.get("type"),
            "model": item.get("productDisplayName") or item.get("model"),
        })
    return devices


async def garmin_connect_get_workout_types() -> dict:
    """Read Garmin's workout sport/type catalogue."""
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    result = await garmin.read_data(request_identity.get_principal(), "get_workout_types")
    return _sanitize_activity_payload(result)


async def garmin_connect_get_all_workouts(limit: int = 100, include_atp: bool = False,
                                          overlap: int = 20, max_passes: int = 3) -> dict:
    """Retrieve the complete Garmin workout library with overlap, ID de-duplication and count verification."""
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    return await garmin.get_all_workouts(
        request_identity.get_principal(), limit=limit, include_atp=include_atp,
        overlap=overlap, max_passes=max_passes,
    )


async def garmin_connect_get_calendar(start_date: str, end_date: str,
                                         compact: bool = False) -> list[dict]:
    """Read Garmin Connect's scheduled workout calendar for a bounded date range.

    Set compact=true to return only schedule IDs, workout IDs, date and summary
    fields instead of the full nested Garmin workout payload.
    """
    if not isinstance(compact, bool):
        raise ValueError("compact must be a boolean.")
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    result = await garmin.get_calendar(
        request_identity.get_principal(), start_date, end_date, compact=compact,
    )
    # Keep the MCP return type stable for clients: Garmin/provider adapters may
    # surface a lone calendar entry as an object, while the tool contract is a list.
    if result is None or result == {}:
        result = []
    elif isinstance(result, dict):
        result = [result]
    elif not isinstance(result, list):
        raise RuntimeError("Garmin calendar returned an unexpected response shape.")
    if any(not isinstance(entry, dict) for entry in result):
        raise RuntimeError("Garmin calendar returned a malformed entry.")
    return _sanitize_activity_payload(result)


async def garmin_write_add_body_composition(composition: dict, timestamp: str | None,
                                            idempotency_key: str,
                                            approved: bool = False) -> dict:
    """Write Garmin body composition data when global and Garmin write switches are ON."""
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    return await garmin.add_body_composition(request_identity.get_principal(), composition,
        timestamp, idempotency_key=idempotency_key, approved=approved)


async def garmin_write_update_activity(activity_id: int, idempotency_key: str,
                                       title: str | None = None, description: str | None = None,
                                       approved: bool = False) -> dict:
    """Update a Garmin activity title or description when global and Garmin write switches are ON."""
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    return await garmin.update_activity(request_identity.get_principal(), activity_id,
        title=title, description=description, idempotency_key=idempotency_key, approved=approved)


async def garmin_create_workout_draft(workout: dict, idempotency_key: str,
                                      approved: bool = False) -> dict:
    """Validate and save an idempotent structured Garmin workout draft without uploading it."""
    from api.full_read_write import get_services
    from runfuel.models.workout import StructuredWorkout
    _, garmin, _, _ = get_services()
    validated = StructuredWorkout.model_validate(workout)
    return await garmin.create_workout_draft(
        request_identity.get_principal(), validated,
        idempotency_key=idempotency_key, approved=approved,
    )


async def garmin_get_workout_draft(draft_id: str) -> dict:
    """Read back a previously saved RunFuel Garmin workout draft without uploading it."""
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    return await garmin.get_workout_draft(request_identity.get_principal(), draft_id)


async def garmin_write_upload_workout(workout: dict, idempotency_key: str,
                                      approved: bool = False) -> dict:
    """Upload and verify a Garmin workout; return a compact receipt, not the full echoed DTO. Use Garmin read tools only when full details are needed."""
    from api.full_read_write import get_services
    from runfuel.models.workout import StructuredWorkout
    _, garmin, _, _ = get_services()
    validated = StructuredWorkout.model_validate(workout)
    return await garmin.upload_workout(request_identity.get_principal(), validated,
        idempotency_key=idempotency_key, approved=approved)


async def garmin_write_update_workout(workout_id: int, workout: dict,
                                      idempotency_key: str,
                                      approved: bool = False) -> dict:
    """Replace and verify a Garmin workout; return a compact receipt. Retrieve full details separately only when needed."""
    from api.full_read_write import get_services
    from runfuel.models.workout import StructuredWorkout
    _, garmin, _, _ = get_services()
    validated = StructuredWorkout.model_validate(workout)
    return await garmin.update_workout(request_identity.get_principal(), workout_id, validated,
        idempotency_key=idempotency_key, approved=approved)


async def garmin_create_calendar_note(calendar_date: str, name: str, content: str,
                                   idempotency_key: str, approved: bool = False) -> dict:
    request_identity.require_scope("runfuel:write")
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    return await garmin.create_calendar_note(
        request_identity.get_principal(), calendar_date, name, content,
        idempotency_key=idempotency_key, approved=approved,
    )


async def garmin_update_calendar_note(note_id: int, calendar_date: str, name: str,
                                   content: str, idempotency_key: str,
                                   approved: bool = False) -> dict:
    request_identity.require_scope("runfuel:write")
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    return await garmin.update_calendar_note(
        request_identity.get_principal(), note_id, calendar_date, name, content,
        idempotency_key=idempotency_key, approved=approved,
    )


async def garmin_delete_calendar_note(note_id: int, calendar_date: str,
                                   idempotency_key: str, approved: bool = False) -> dict:
    request_identity.require_scope("runfuel:write")
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    return await garmin.delete_calendar_note(
        request_identity.get_principal(), note_id, calendar_date,
        idempotency_key=idempotency_key, approved=approved,
    )


async def garmin_reschedule_session(scheduled_workout_id: int, new_date: str,
                                   idempotency_key: str, approved: bool = False) -> dict:
    """Move an existing Garmin scheduled workout; reads back the new date before reporting verified."""
    request_identity.require_scope("runfuel:write")
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    return await garmin.reschedule_workout(
        request_identity.get_principal(), scheduled_workout_id, new_date,
        idempotency_key=idempotency_key, approved=approved,
    )


async def garmin_update_hr_zones(zones: list[dict], idempotency_key: str,
                                 approved: bool = False) -> dict:
    """Update Garmin heart-rate zones. Supply complete edited per-sport v2 zone objects."""
    request_identity.require_scope("runfuel:write")
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    return await garmin.update_heart_rate_zones(
        request_identity.get_principal(), zones,
        idempotency_key=idempotency_key, approved=approved,
    )


async def garmin_link_gear(activity_id: int, gear_uuid: str,
                           idempotency_key: str, approved: bool = False) -> dict:
    """Link an existing Garmin gear item to an activity and verify by read-back."""
    request_identity.require_scope("runfuel:write")
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    return await garmin.link_gear_to_activity(
        request_identity.get_principal(), gear_uuid, activity_id,
        idempotency_key=idempotency_key, approved=approved,
    )


async def garmin_write_schedule_workout(workout_id: int, calendar_date: str,
                                        idempotency_key: str,
                                        approved: bool = False) -> dict:
    """Schedule and verify a Garmin workout; return only the date and calendar-entry receipt, not the embedded workout JSON."""
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    return await garmin.schedule_workout(request_identity.get_principal(), workout_id,
        calendar_date, idempotency_key=idempotency_key, approved=approved)


async def garmin_write_push_workout_to_device(workout_id: int, idempotency_key: str,
                                               device_id: int | None = None,
                                               approved: bool = False) -> dict:
    """Request a Garmin workout push to a selected device; does not claim physical sync."""
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    return await garmin.push_workout_to_device(request_identity.get_principal(), workout_id,
        device_id, idempotency_key=idempotency_key, approved=approved)


async def garmin_write_delete_workout(workout_id: int, idempotency_key: str,
                                      approved: bool = False) -> dict:
    """Delete a Garmin workout. Destructive; requires global and Garmin write switches ON."""
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    return await garmin.delete_workout(request_identity.get_principal(), workout_id,
        idempotency_key=idempotency_key, approved=approved)


async def garmin_write_unschedule_workout(scheduled_workout_id: int, idempotency_key: str,
                                          approved: bool = False) -> dict:
    """Remove a scheduled Garmin workout. Destructive; requires global and Garmin write switches ON."""
    from api.full_read_write import get_services
    _, garmin, _, _ = get_services()
    return await garmin.unschedule_workout(request_identity.get_principal(), scheduled_workout_id,
        idempotency_key=idempotency_key, approved=approved)


mcp.add_tool(mfp_search_foods, name="mfp_search_foods", annotations=READ_ONLY)
mcp.add_tool(mfp_get_food, name="mfp_get_food", annotations=READ_ONLY)
mcp.add_tool(mfp_get_saved_recipes, name="mfp_get_saved_recipes", annotations=READ_ONLY)
mcp.add_tool(mfp_get_saved_recipe, name="mfp_get_saved_recipe", annotations=READ_ONLY)
mcp.add_tool(mfp_preview_saved_recipe, name="mfp_preview_saved_recipe", annotations=READ_ONLY)
mcp.add_tool(mfp_preview_meal, name="mfp_preview_meal", annotations=READ_ONLY)
mcp.add_tool(mfp_get_weight, name="mfp_get_weight", annotations=READ_ONLY)
mcp.add_tool(mfp_get_water, name="mfp_get_water", annotations=READ_ONLY)
_register_write_tool(mfp_write_add_exercise, name="mfp_write_add_exercise", provider="myfitnesspal")
_register_write_tool(mfp_write_log_exercise, name="mfp_write_log_exercise", provider="myfitnesspal")
mcp.add_tool(garmin_create_training_plan, name="garmin_create_training_plan", annotations=WRITE_ANNOTATION)
mcp.add_tool(garmin_list_training_plans, name="garmin_list_training_plans", annotations=READ_ONLY)
mcp.add_tool(garmin_publish_block, name="garmin_publish_block", annotations=WRITE_ANNOTATION)
mcp.add_tool(garmin_get_training_plan, name="garmin_get_training_plan", annotations=READ_ONLY)
mcp.add_tool(garmin_get_training_plan_session, name="garmin_get_training_plan_session", annotations=READ_ONLY)
mcp.add_tool(_privacy_filtered_tool(garmin_compare_plan, provider="garmin"), name="garmin_compare_plan", annotations=READ_ONLY)
mcp.add_tool(_privacy_filtered_tool(garmin_compare_calendar, provider="garmin"), name="garmin_compare_calendar", annotations=READ_ONLY)
mcp.add_tool(_privacy_filtered_tool(garmin_get_sleep, provider="garmin"), name="garmin_get_sleep", annotations=READ_ONLY)
mcp.add_tool(_privacy_filtered_tool(garmin_get_readiness, provider="garmin"), name="garmin_get_readiness", annotations=READ_ONLY)
mcp.add_tool(_privacy_filtered_tool(garmin_get_training_status, provider="garmin"), name="garmin_get_training_status", annotations=READ_ONLY)
mcp.add_tool(_privacy_filtered_tool(garmin_list_capabilities, provider="garmin"), name="garmin_list_capabilities", annotations=READ_ONLY)
mcp.add_tool(_privacy_filtered_tool(garmin_get_lactate_threshold, provider="garmin"), name="garmin_get_lactate_threshold", annotations=READ_ONLY)
mcp.add_tool(_privacy_filtered_tool(garmin_get_race_predictions, provider="garmin"), name="garmin_get_race_predictions", annotations=READ_ONLY)
mcp.add_tool(_privacy_filtered_tool(garmin_get_personal_records, provider="garmin"), name="garmin_get_personal_records", annotations=READ_ONLY)
mcp.add_tool(_privacy_filtered_tool(garmin_get_gear_list, provider="garmin"), name="garmin_get_gear_list", annotations=READ_ONLY)
mcp.add_tool(_privacy_filtered_tool(garmin_get_gear_details, provider="garmin"), name="garmin_get_gear_details", annotations=READ_ONLY)
mcp.add_tool(_privacy_filtered_tool(garmin_get_gear_stats, provider="garmin"), name="garmin_get_gear_stats", annotations=READ_ONLY)
mcp.add_tool(_privacy_filtered_tool(garmin_get_gear_activities, provider="garmin"), name="garmin_get_gear_activities", annotations=READ_ONLY)
mcp.add_tool(_privacy_filtered_tool(garmin_get_activity_weather, provider="garmin"), name="garmin_get_activity_weather", annotations=READ_ONLY)
mcp.add_tool(_privacy_filtered_tool(garmin_get_performance_metrics, provider="garmin"), name="garmin_get_performance_metrics", annotations=READ_ONLY)
mcp.add_tool(_privacy_filtered_tool(garmin_training_load_review, provider="garmin"), name="garmin_training_load_review", annotations=READ_ONLY)
mcp.add_tool(_privacy_filtered_tool(garmin_performance_trends, provider="garmin"), name="garmin_performance_trends", annotations=READ_ONLY)
mcp.add_tool(_privacy_filtered_tool(garmin_efficiency_trend, provider="garmin"), name="garmin_efficiency_trend", annotations=READ_ONLY)
mcp.add_tool(_privacy_filtered_tool(garmin_long_run_progression, provider="garmin"), name="garmin_long_run_progression", annotations=READ_ONLY)
mcp.add_tool(_privacy_filtered_tool(garmin_race_readiness, provider="garmin"), name="garmin_race_readiness", annotations=READ_ONLY)
mcp.add_tool(_privacy_filtered_tool(garmin_load_change_flags, provider="garmin"), name="garmin_load_change_flags", annotations=READ_ONLY)
mcp.add_tool(_privacy_filtered_tool(garmin_compare_periods, provider="garmin"), name="garmin_compare_periods", annotations=READ_ONLY)
mcp.add_tool(_privacy_filtered_tool(garmin_gear_report, provider="garmin"), name="garmin_gear_report", annotations=READ_ONLY)
mcp.add_tool(_privacy_filtered_tool(garmin_get_activity_context, provider="garmin"), name="garmin_get_activity_context", annotations=READ_ONLY)
mcp.add_tool(garmin_update_training_plan, name="garmin_update_training_plan", annotations=WRITE_ANNOTATION)
mcp.add_tool(garmin_delete_training_plan, name="garmin_delete_training_plan", annotations=DESTRUCTIVE_WRITE_ANNOTATION)

mcp.add_tool(garmin_preview_running_plan, name="garmin_preview_running_plan", annotations=READ_ONLY)
mcp.add_tool(garmin_connect_get_workouts, name="garmin_connect_get_workouts", annotations=READ_ONLY)
mcp.add_tool(garmin_connect_get_workout, name="garmin_connect_get_workout", annotations=READ_ONLY)
mcp.add_tool(garmin_connect_get_workout_structured, name="garmin_connect_get_workout_structured", annotations=READ_ONLY)
mcp.add_tool(garmin_connect_get_workout_count, name="garmin_connect_get_workout_count", annotations=READ_ONLY)
mcp.add_tool(garmin_connect_get_devices, name="garmin_connect_get_devices", annotations=READ_ONLY)
mcp.add_tool(garmin_connect_get_workout_types, name="garmin_connect_get_workout_types", annotations=READ_ONLY)
mcp.add_tool(_privacy_filtered_tool(garmin_connect_get_all_workouts, provider="garmin"), name="garmin_connect_get_all_workouts", annotations=READ_ONLY)
mcp.add_tool(garmin_connect_get_calendar, name="garmin_connect_get_calendar", annotations=READ_ONLY)
_register_write_tool(garmin_write_add_body_composition, name="garmin_write_add_body_composition", provider="garmin")
_register_write_tool(garmin_write_update_activity, name="garmin_write_update_activity", provider="garmin")
_register_write_tool(garmin_create_workout_draft, name="garmin_create_workout_draft", provider="garmin")
mcp.add_tool(garmin_get_workout_draft, name="garmin_get_workout_draft", annotations=READ_ONLY)
_register_write_tool(garmin_write_upload_workout, name="garmin_write_upload_workout", provider="garmin")
_register_write_tool(garmin_write_update_workout, name="garmin_write_update_workout", provider="garmin")
_register_write_tool(garmin_write_schedule_workout, name="garmin_write_schedule_workout", provider="garmin")
_register_write_tool(garmin_reschedule_session, name="garmin_reschedule_session", provider="garmin")
_register_write_tool(garmin_update_hr_zones, name="garmin_update_hr_zones", provider="garmin")
_register_write_tool(garmin_link_gear, name="garmin_link_gear", provider="garmin")
_register_write_tool(garmin_create_calendar_note, name="garmin_create_calendar_note", provider="garmin")
_register_write_tool(garmin_update_calendar_note, name="garmin_update_calendar_note", provider="garmin")
_register_write_tool(garmin_delete_calendar_note, name="garmin_delete_calendar_note", provider="garmin", annotations=DESTRUCTIVE_WRITE_ANNOTATION)
_register_write_tool(garmin_write_push_workout_to_device, name="garmin_write_push_workout_to_device", provider="garmin")
_register_write_tool(garmin_write_delete_workout, name="garmin_write_delete_workout", provider="garmin", annotations=DESTRUCTIVE_WRITE_ANNOTATION)
_register_write_tool(garmin_write_unschedule_workout, name="garmin_write_unschedule_workout", provider="garmin", annotations=DESTRUCTIVE_WRITE_ANNOTATION)





_last_mfp_cookie: str | None = None


async def apply_managed_credentials() -> None:
    """Load encrypted credentials concurrently; never persist them to local disk."""
    global _last_mfp_cookie
    # MFP_COOKIE and MFP_USERNAME belong to the retired shared-cookie flow.
    # Never load another user's legacy MFP credentials into MCP worker state.
    names = tuple(
        name for name in token_manager.SECRET_NAMES
        if name not in {"MFP_COOKIE", "MFP_USERNAME"}
    )
    os.environ.pop("MFP_COOKIE", None)
    os.environ.pop("MFP_USERNAME", None)

    async def load(name: str) -> tuple[str, str | None]:
        try:
            value = await token_manager.get_credential(name)
        except Exception:
            # Preserve env-based operation if managed storage is unavailable.
            value = os.environ.get(name)
        return name, value

    # Redis reads are independent. Running them together reduces the time this
    # serverless invocation waits on credential storage.
    loaded = await asyncio.gather(*(load(name) for name in names))
    credentials = dict(loaded)
    for name, value in credentials.items():
        if value:
            os.environ[name] = value
        else:
            os.environ.pop(name, None)

    # Reset the upstream client only when its cookie actually changes. This
    # preserves its in-process session/cache between warm invocations while
    # still picking up credential updates on the next request.
    current_cookie = credentials.get("MFP_COOKIE")
    if current_cookie != _last_mfp_cookie:
        mfp_client.reset()
        _last_mfp_cookie = current_cookie


MFP_SESSION_COOKIE = "__Secure-next-auth.session-token"
MFP_SESSION_URL = "https://www.myfitnesspal.com/api/auth/session"


def _renew_mfp_client_session(client) -> bool:
    """Ask MFP's NextAuth session endpoint to refresh a still-valid session."""
    try:
        response = client.session.get(
            MFP_SESSION_URL, headers={"Accept": "application/json"}
        )
        return bool(response.json().get("expires"))
    except Exception as exc:
        # Exception text can contain request details; log only the class.
        logger.warning("Couldn't renew MyFitnessPal session (%s)", type(exc).__name__)
        return False


def _managed_session_cookies(client) -> dict[str, str]:
    """Extract only durable MFP cookies, including a newly issued session token."""
    kept: dict[str, str] = {}
    jar = getattr(getattr(getattr(client, "session", None), "cookies", None), "jar", ())
    loaded = getattr(client, "loaded_cookies", {})
    for cookie in jar:
        if not cookie.domain.endswith("myfitnesspal.com") or cookie.name == "__cf_bm":
            continue
        untouched = (
            cookie.expires is None
            and cookie.domain.startswith(".")
            and loaded.get(cookie.name) == cookie.value
        )
        if untouched:
            kept.setdefault(cookie.name, cookie.value)
        elif cookie.name == MFP_SESSION_COOKIE and not cookie.is_expired():
            # Some session-cookie responses omit an explicit expiry attribute.
            # Preserve a changed primary session cookie even in that case.
            kept[cookie.name] = cookie.value
        elif cookie.expires is not None and not cookie.is_expired():
            kept[cookie.name] = cookie.value
    return kept


async def persist_managed_mfp_session() -> bool:
    """Persist a rotated MFP session cookie into encrypted managed storage."""
    global _last_mfp_cookie
    client = getattr(mfp_client, "_client", None)
    if client is None:
        return False
    try:
        cookies = _managed_session_cookies(client)
        if MFP_SESSION_COOKIE not in cookies:
            return False
        if cookies == getattr(client, "saved_cookies", {}):
            return False
        cookie_header = "; ".join(f"{name}={value}" for name, value in cookies.items())
        await token_manager.save_credential("MFP_COOKIE", cookie_header)
        os.environ["MFP_COOKIE"] = cookie_header
        client.loaded_cookies = dict(cookies)
        client.saved_cookies = dict(cookies)
        _last_mfp_cookie = cookie_header
        logger.info("Persisted a rotated MyFitnessPal session cookie to encrypted storage")
        return True
    except Exception as exc:
        logger.warning("Couldn't persist rotated MyFitnessPal session (%s)", type(exc).__name__)
        return False


def authorized(headers: list[tuple[bytes, bytes]], expected_token: str | None) -> bool:
    """Constant-time bearer-token comparison; missing configuration fails closed."""
    if not expected_token:
        return False
    header_value = next(
        (value.decode("latin-1") for key, value in headers if key.lower() == b"authorization"),
        "",
    )
    scheme, _, supplied = header_value.partition(" ")
    return scheme.lower() == "bearer" and bool(supplied) and hmac.compare_digest(supplied, expected_token)


async def health(_: Request) -> JSONResponse:
    return JSONResponse({"ok": True, "service": "runfuel-mcp"})


mcp_asgi = mcp.streamable_http_app()


def _normalize_request_path(requested_path: str) -> str:
    """Normalize Vercel-mounted paths without capturing OAuth metadata routes."""
    # The path-specific OAuth metadata URL ends in "/mcp" too. It must remain
    # a public metadata route rather than being treated as an MCP protocol call.
    if requested_path.endswith("/.well-known/oauth-protected-resource/mcp"):
        return requested_path
    if requested_path.endswith("/health"):
        return "/health"
    if requested_path.endswith("/mcp"):
        return "/mcp"
    return requested_path


class BearerAuth:
    """ASGI wrapper protecting all MCP protocol requests."""
    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self._credential_lock = asyncio.Lock()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        original_path = scope.get("path", "")
        query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
        requested_path = query.get("__runfuel_path", [original_path])[0]
        path = _normalize_request_path(requested_path)
        normalized_scope = dict(scope)
        normalized_scope["path"] = path
        if path != "/mcp":
            await self.app(normalized_scope, receive, send)
            return

        headers = scope.get("headers", [])
        header_value = next(
            (value.decode("latin-1") for key, value in headers if key.lower() == b"authorization"),
            "",
        )
        scheme, _, supplied = header_value.partition(" ")
        oauth_configured = bool(
            os.environ.get("UPSTASH_REDIS_REST_URL") and os.environ.get("UPSTASH_REDIS_REST_TOKEN")
        )
        oauth_valid = False
        oauth_principal = None
        oauth_scopes = ["runfuel:read"]
        if scheme.lower() == "bearer" and supplied and oauth_configured:
            try:
                oauth_context = await oauth_auth.get_access_context(supplied)
                oauth_principal = oauth_context.get("principal") if oauth_context else None
                oauth_scopes = oauth_context.get("scopes", ["runfuel:read"]) if oauth_context else ["runfuel:read"]
                oauth_valid = bool(oauth_principal)
            except Exception:
                oauth_valid = False
        legacy_valid = authorized(headers, os.environ.get("RUNFUEL_ACCESS_TOKEN"))
        if not (oauth_valid or legacy_valid) and scheme.lower() == "bearer" and supplied:
            # A managed legacy token is stored encrypted in Redis, not in source/env.
            try:
                managed_legacy = await token_manager.get_credential("RUNFUEL_ACCESS_TOKEN")
                legacy_valid = authorized(headers, managed_legacy)
            except Exception:
                legacy_valid = False
        if not (oauth_valid or legacy_valid):
            metadata_url = f"{oauth_auth.BASE_URL}/.well-known/oauth-protected-resource/mcp"
            response = JSONResponse(
                {"error": "Unauthorized"}, status_code=401,
                headers={"WWW-Authenticate": f'Bearer resource_metadata="{metadata_url}", scope="runfuel:read runfuel:write"'},
            )
            await response(scope, receive, send)
            return
        # Avoid two simultaneous requests swapping process-wide credentials mid-call.
        async with self._credential_lock:
            # Bind the authenticated OAuth principal to this request only.
            # MCP tools use this ContextVar to select that user's encrypted MFP vault.
            principal_token = request_identity.set_principal(oauth_principal)
            scopes_token = request_identity.set_scopes(oauth_scopes if oauth_valid else ["runfuel:read"])
            try:
                await apply_managed_credentials()
                await self.app(normalized_scope, receive, send)
            finally:
                request_identity.reset_scopes(scopes_token)
                request_identity.reset_principal(principal_token)


async def mobile_sync(request: Request) -> JSONResponse:
    """Authenticated, compact read-only sync payload for the selected RunFuel day.

    The Android app supplies an ISO date when the user navigates to a previous
    day. Keep the Garmin summary window anchored to that selected day and fetch
    the matching MyFitnessPal diary rather than silently returning today's data.
    """
    header = request.headers.get("authorization", "")
    scheme, _, bearer = header.partition(" ")
    if scheme.lower() != "bearer" or not bearer:
        return JSONResponse({"error": "Unauthorized"}, status_code=401,
                            headers={"Cache-Control": "no-store"})
    try:
        principal = await oauth_auth.get_access_principal(bearer)
        if not principal:
            return JSONResponse({"error": "Unauthorized"}, status_code=401,
                                headers={"Cache-Control": "no-store"})
    except Exception:
        return JSONResponse({"error": "Authentication service unavailable"}, status_code=503,
                            headers={"Cache-Control": "no-store"})

    from datetime import date as date_type, datetime, timedelta, timezone
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo("Pacific/Auckland")).date()
    requested_date = request.query_params.get("date")
    if requested_date is None:
        selected_day = today
    else:
        try:
            selected_day = date_type.fromisoformat(requested_date)
        except (TypeError, ValueError):
            return JSONResponse(
                {"error": "Invalid date. Use YYYY-MM-DD."},
                status_code=400,
                headers={"Cache-Control": "no-store"},
            )
        if selected_day.isoformat() != requested_date:
            return JSONResponse(
                {"error": "Invalid date. Use YYYY-MM-DD."},
                status_code=400,
                headers={"Cache-Control": "no-store"},
            )
        if selected_day > today:
            return JSONResponse(
                {"error": "Future dates cannot be synced."},
                status_code=400,
                headers={"Cache-Control": "no-store"},
            )

    end = selected_day.isoformat()
    start = (selected_day - timedelta(days=6)).isoformat()
    payload = {
        "synced_at": datetime.now(timezone.utc).isoformat(),
        "date": end,
        "garmin": {"status": "error"},
        "myfitnesspal": {"status": "error"},
    }
    try:
        # MCP and app sync share process-wide credential environment variables.
        # Serialize the whole read so concurrent requests cannot swap credentials.
        async with app._credential_lock:
            await apply_managed_credentials()
            try:
                running = await garmin_get_running_summary(start=start, end=end)
                payload["garmin"] = {"status": "ok", "running_summary": running}
                # Wellness calls are read-only and deliberately omit high-volume
                # all-day samples and GPS/route data. Each metric is isolated so
                # one unavailable Garmin endpoint cannot block activity or MFP sync.
                wellness = {}
                wellness_errors = []
                for metric, tool_name in (
                    ("daily_summary", "garmin_get_daily_summary"),
                    ("sleep", "garmin_get_sleep"),
                    ("hrv", "garmin_get_hrv"),
                ):
                    try:
                        tool = getattr(garmin_server, tool_name)
                        result = await tool(date=end)
                        wellness[metric] = _sanitize_activity_payload(result)
                    except Exception as metric_exc:
                        logger.warning("Mobile Garmin %s failed (type=%s)", metric, type(metric_exc).__name__)
                        wellness_errors.append(metric)
                payload["garmin"]["health"] = {
                    "status": "ok" if wellness else "error",
                    "daily_summary": wellness.get("daily_summary"),
                    "sleep": wellness.get("sleep"),
                    "hrv": wellness.get("hrv"),
                    "unavailable_metrics": wellness_errors,
                }
            except Exception as exc:
                logger.warning("Mobile Garmin sync failed (type=%s)", type(exc).__name__)
                payload["garmin"] = {"status": "error", "message": "Garmin data could not be retrieved"}
            # Never fall back to the shared cookie store for an authenticated
            # OAuth principal: that could disclose another user's diary.
            try:
                native_nutrition = await mfp_native_routes.native_nutrition(principal, end)
                if native_nutrition is None:
                    payload["myfitnesspal"] = {
                        "status": "not_connected",
                        "message": "Connect your own MyFitnessPal account to this RunFuel connection.",
                        "auth_method": "native",
                        "session_check_succeeded": False,
                    }
                else:
                    payload["myfitnesspal"] = {
                        "status": "ok",
                        "nutrition": native_nutrition,
                        "auth_method": "native",
                        "session_check_succeeded": True,
                    }
            except Exception as exc:
                logger.warning("Mobile native MyFitnessPal sync failed (type=%s)", type(exc).__name__)
                payload["myfitnesspal"] = {
                    "status": "error",
                    "message": "MyFitnessPal data could not be retrieved",
                    "auth_method": "native",
                    "session_check_succeeded": False,
                }
    except Exception:
        return JSONResponse({"error": "Could not load connected data credentials"}, status_code=503,
                            headers={"Cache-Control": "no-store"})
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


async def not_found(_: Request) -> JSONResponse:
    return JSONResponse({"error": "Not found"}, status_code=404)


from starlette.applications import Starlette


@asynccontextmanager
async def mcp_lifespan(_app: Starlette):
    """Start the MCP Streamable HTTP session manager for the app lifetime."""
    async with mcp.session_manager.run():
        yield


inner_app = Starlette(
    lifespan=mcp_lifespan,
    routes=[
        Route("/health", health, methods=["GET"]),
        Route("/api/mobile/sync", mobile_sync, methods=["GET"]),
        Route("/api/mobile/garmin/status", garmin_mobile_routes.status, methods=["GET"]),
        Route("/api/mobile/garmin/connect", garmin_mobile_routes.connect_link, methods=["POST"]),
        Route("/api/mobile/garmin/disconnect", garmin_mobile_routes.disconnect, methods=["DELETE"]),
        Route("/api/mobile/mfp/connect", mfp_native_routes.connect, methods=["POST"]),
        Route("/api/mobile/mfp/status", mfp_native_routes.status, methods=["GET"]),
        Route("/api/mobile/mfp/disconnect", mfp_native_routes.disconnect, methods=["DELETE"]),
        Route("/mfp/connect", mfp_native_routes.connect_page, methods=["GET"]),
        Route("/mfp/connect", mfp_native_routes.connect_submit, methods=["POST"]),
        Route("/mfp/cookie/connect", mfp_cookie_routes.connect_page, methods=["GET"]),
        Route("/mfp/cookie/connect", mfp_cookie_routes.connect_submit, methods=["POST"]),
        Route("/garmin/connect", garmin_connect_routes.connect_page, methods=["GET"]),
        Route("/garmin/connect", garmin_connect_routes.connect_submit, methods=["POST"]),
        Route("/settings", token_manager.settings_page, methods=["GET"]),
        Route("/settings", token_manager.save_settings, methods=["POST"]),
        Route("/.well-known/oauth-authorization-server", oauth_auth.metadata, methods=["GET"]),
        Route("/.well-known/oauth-protected-resource", oauth_auth.protected_resource, methods=["GET"]),
        Route("/.well-known/oauth-protected-resource/mcp", oauth_auth.protected_resource, methods=["GET"]),
        Route("/register", oauth_auth.register, methods=["POST"]),
        Route("/authorize", oauth_auth.authorize, methods=["GET"]),
        Route("/login", oauth_auth.login, methods=["POST"]),
        Route("/token", oauth_auth.token, methods=["POST"]),
        Mount("/", app=mcp_asgi),
        Route("/{path:path}", not_found, methods=["GET", "POST", "PUT", "PATCH", "DELETE"]),
    ],
)
app = BearerAuth(inner_app)
