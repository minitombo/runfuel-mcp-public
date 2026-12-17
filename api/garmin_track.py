"""Read-only retrieval of GPS track points from Garmin activity files, in memory."""
from __future__ import annotations

import asyncio
import io
import zipfile
from datetime import datetime
from typing import Any

from fitparse import FitFile
from mcp.types import ToolAnnotations
from garmin_personal_mcp import server as garmin_server

MAX_TRACK_POINTS = 2000


def _field_values(message: Any) -> dict[str, Any]:
    return {field.name: field.value for field in message}


def _sample_points(points: list[dict], max_points: int) -> list[dict]:
    """Evenly sample a track while preserving its first and last valid points."""
    if len(points) <= max_points:
        return points
    if max_points == 1:
        return [points[0]]
    last = len(points) - 1
    indices = sorted({round(i * last / (max_points - 1)) for i in range(max_points)})
    return [points[i] for i in indices]


def _fit_sport(fit_file: Any) -> str | None:
    """Return a normalized FIT session sport when the file declares one."""
    try:
        for message in fit_file.get_messages("session"):
            sport = _field_values(message).get("sport")
            if sport is not None:
                return str(sport).lower().split(".")[-1]
    except (AttributeError, TypeError):
        return None
    return None


def _parse_fit_track(fit_bytes: bytes, max_points: int) -> dict:
    """Parse full FIT record metrics and a separately sampled GPS polyline."""
    records: list[dict] = []
    points: list[dict] = []
    fit_file = FitFile(io.BytesIO(fit_bytes))
    sport = _fit_sport(fit_file)
    is_running = sport in {"running", "trail_running", "treadmill_running"}
    for message in fit_file.get_messages("record"):
        fields = _field_values(message)
        record: dict[str, Any] = {}

        timestamp = fields.get("timestamp")
        if isinstance(timestamp, datetime):
            record["timestamp"] = timestamp.isoformat()
        elif timestamp is not None:
            record["timestamp"] = str(timestamp)

        metric_fields = (
            ("heart_rate_bpm", "heart_rate"),
            ("cadence_rpm", "cadence"),
            ("cadence_fractional_rpm", "fractional_cadence"),
            ("power_w", "power"),
            ("temperature_c", "temperature"),
            ("distance_m", "distance"),
        )
        for output_name, fit_name in metric_fields:
            value = fields.get(fit_name)
            if value is not None:
                try:
                    record[output_name] = float(value)
                except (TypeError, ValueError):
                    pass

        # FIT running cadence stores whole revolutions/minute; one running
        # revolution represents one step from each leg. Convert to steps/minute only when
        # the FIT session explicitly identifies a running sport. Preserve the
        # raw cadence and fractional component for other sports/consumers.
        if is_running and "cadence_rpm" in record:
            fractional = record.get("cadence_fractional_rpm", 0.0)
            record["step_cadence_spm"] = (record["cadence_rpm"] + fractional) * 2.0

        speed = fields.get("enhanced_speed")
        if speed is None:
            speed = fields.get("speed")
        if speed is not None:
            try:
                speed_mps = float(speed)
                record["speed_mps"] = speed_mps
                if speed_mps > 0:
                    record["pace_sec_per_km"] = 1000.0 / speed_mps
            except (TypeError, ValueError):
                pass

        altitude = fields.get("enhanced_altitude")
        if altitude is None:
            altitude = fields.get("altitude")
        if altitude is not None:
            try:
                record["altitude_m"] = float(altitude)
            except (TypeError, ValueError):
                pass

        latitude = fields.get("position_lat")
        longitude = fields.get("position_long")
        if latitude is not None and longitude is not None:
            try:
                latitude = float(latitude) * (180.0 / (2**31))
                longitude = float(longitude) * (180.0 / (2**31))
                if -90 <= latitude <= 90 and -180 <= longitude <= 180:
                    record["lat"] = latitude
                    record["lon"] = longitude
            except (TypeError, ValueError):
                pass

        # Keep all time-series records, including indoor/tunnel samples without
        # coordinates. The route is a filtered view of the same FIT stream.
        if record:
            records.append(record)
            if "lat" in record and "lon" in record:
                points.append({
                    key: value for key, value in record.items()
                    if key in {
                        "lat", "lon", "timestamp", "altitude_m",
                        "heart_rate_bpm", "cadence_rpm", "cadence_fractional_rpm",
                        "step_cadence_spm", "power_w",
                        "temperature_c", "distance_m", "speed_mps",
                        "pace_sec_per_km",
                    }
                })

    sampled_records = _sample_points(records, max_points)
    sampled_points = _sample_points(points, max_points)
    result = {
        "record_count": len(records),
        "returned_record_count": len(sampled_records),
        "records_sampled": len(sampled_records) < len(records),
        "records": sampled_records,
        "sport": sport,
        "point_count": len(points),
        "returned_point_count": len(sampled_points),
        "sampled": len(sampled_points) < len(points),
        "coordinate_format": "latitude/longitude in decimal degrees",
        "points": sampled_points,
    }
    if not records:
        result["message"] = "The activity file contained no usable FIT record data."
    elif not points:
        result["message"] = "FIT metrics were found, but the activity file contained no GPS record points."
    return result


def _fit_bytes_from_archive(archive_bytes: bytes | dict) -> bytes:
    """Extract FIT bytes and report safe HTTP metadata for invalid downloads."""
    download_metadata = None
    if isinstance(archive_bytes, dict) and archive_bytes.get("__garmin_download_response__"):
        download_metadata = archive_bytes
        archive_bytes = archive_bytes.get("body")
    if not isinstance(archive_bytes, (bytes, bytearray)):
        raise RuntimeError("Garmin did not return an activity-file archive.")
    # Garmin Connect clients may return either the documented ZIP archive or
    # the FIT payload itself, depending on endpoint/client version.
    if len(archive_bytes) >= 12 and archive_bytes[8:12] == b".FIT":
        return bytes(archive_bytes)
    if not zipfile.is_zipfile(io.BytesIO(archive_bytes)):
        if download_metadata is not None:
            status = download_metadata.get("http_status")
            content_type = download_metadata.get("content_type") or "unavailable"
            body_length = download_metadata.get("body_length")
            if body_length is None:
                body_length = len(archive_bytes)
            path = download_metadata.get("url_path") or "unavailable"
            auth_mode = download_metadata.get("auth_mode") or "unavailable"
            prefix_hex = download_metadata.get("body_prefix_hex") or "unavailable"
            redirected = download_metadata.get("redirected")
            redirect_count = download_metadata.get("redirect_count")
            content_encoding = download_metadata.get("content_encoding") or "unavailable"
            redirect_summary = (
                f"redirected: {bool(redirected)}; redirect count: {redirect_count}; "
                if redirected is not None else "redirect status: unavailable; "
            )
            raise RuntimeError(
                "Garmin activity download was neither a ZIP archive nor a raw FIT file. "
                f"HTTP status: {status if status is not None else 'unavailable'}; "
                f"Content-Type: {content_type}; Content-Encoding: {content_encoding}; "
                f"body length: {body_length} bytes; URL path: {path}; "
                f"{redirect_summary}first 8 bytes (hex): {prefix_hex}; "
                f"auth mode: {auth_mode}. Response content and credentials were not logged."
            )
        raise RuntimeError(
            "Garmin activity download was neither a ZIP archive nor a raw FIT file. "
            "HTTP status, Content-Type and URL path were unavailable; no file content was logged."
        )
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
        fit_names = [
            name for name in archive.namelist()
            if name.lower().endswith(".fit") and not name.endswith("/")
        ]
        if not fit_names:
            raise RuntimeError("No FIT file was found in the Garmin activity archive.")
        return archive.read(fit_names[0])


def _download_fit_bytes(activity_id: int) -> bytes:
    """Download the Garmin activity archive without writing it to disk."""
    archive_bytes = garmin_server.garmin_client.call(
        lambda client: client.download_activity(activity_id)
    )
    return _fit_bytes_from_archive(archive_bytes)


async def garmin_get_activity_track(activity_id: int, max_points: int = 2000) -> dict:
    """Read GPS track points for a Garmin activity without saving its file to disk.

    Returns a sampled time series of available FIT record metrics, including
    heart rate, cadence, speed/pace, distance, power, temperature and altitude,
    including records without GPS. Also returns a separately sampled GPS route
    in decimal degrees. Each series is capped at max_points (default and maximum
    2000) to keep responses manageable. This tool returns only activity data;
    use garmin_get_activity for the activity summary and splits.
    """
    if activity_id <= 0:
        raise ValueError("activity_id must be a positive integer")
    if not 1 <= max_points <= MAX_TRACK_POINTS:
        raise ValueError(f"max_points must be between 1 and {MAX_TRACK_POINTS}")
    fit_bytes = await asyncio.to_thread(_download_fit_bytes, activity_id)
    result = await asyncio.to_thread(_parse_fit_track, fit_bytes, max_points)
    return {"activity_id": activity_id, **result}


READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True)
