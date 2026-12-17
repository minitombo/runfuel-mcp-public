"""Read-only Garmin original FIT activity parsing, including no-GPS time series."""
from __future__ import annotations

import io
import zipfile
from datetime import datetime
from typing import Any

from fitparse import FitFile

MAX_TRACK_POINTS = 2000


def _field_values(message: Any) -> dict[str, Any]:
    return {field.name: field.value for field in message}


def _sample(items: list[dict], limit: int) -> list[dict]:
    if len(items) <= limit:
        return items
    if limit == 1:
        return [items[0]]
    last = len(items) - 1
    indices = sorted({round(i * last / (limit - 1)) for i in range(limit)})
    return [items[i] for i in indices]


def _fit_bytes_from_archive(value: bytes | bytearray | dict) -> bytes:
    metadata = None
    if isinstance(value, dict) and value.get("__garmin_download_response__"):
        metadata = value
        value = value.get("body")
    if not isinstance(value, (bytes, bytearray)):
        raise RuntimeError("Garmin did not return an activity-file archive.")
    if len(value) >= 12 and value[8:12] == b".FIT":
        return bytes(value)
    if not zipfile.is_zipfile(io.BytesIO(value)):
        if metadata is not None:
            status = metadata.get("http_status")
            content_type = metadata.get("content_type") or "unavailable"
            length = metadata.get("body_length")
            path = metadata.get("url_path") or "unavailable"
            prefix = metadata.get("body_prefix_hex") or "unavailable"
            raise RuntimeError(
                "Garmin activity download was neither a ZIP archive nor a raw FIT file. "
                f"HTTP status: {status if status is not None else 'unavailable'}; "
                f"Content-Type: {content_type}; body length: "
                f"{length if length is not None else len(value)} bytes; URL path: {path}; "
                f"first 8 bytes (hex): {prefix}. Response content and credentials were not logged."
            )
        raise RuntimeError(
            "Garmin activity download was neither a ZIP archive nor a raw FIT file; "
            "no response content was logged."
        )
    with zipfile.ZipFile(io.BytesIO(value)) as archive:
        names = [n for n in archive.namelist() if n.lower().endswith(".fit") and not n.endswith("/")]
        if not names:
            raise RuntimeError("No FIT file was found in the Garmin activity archive.")
        return archive.read(names[0])


def parse_fit_activity(fit_bytes: bytes, max_points: int | None = MAX_TRACK_POINTS,
                      include_points: bool = True) -> dict:
    """Parse FIT metrics; None retains full-resolution records for internal analysis."""
    if max_points is not None and not 1 <= max_points <= MAX_TRACK_POINTS:
        raise ValueError(f"max_points must be between 1 and {MAX_TRACK_POINTS}.")
    fit = FitFile(io.BytesIO(fit_bytes))
    sport = None
    sub_sport = None
    try:
        for message in fit.get_messages("session"):
            session_fields = _field_values(message)
            candidate = session_fields.get("sport")
            sub_candidate = session_fields.get("sub_sport")
            if candidate is not None:
                sport = str(candidate).lower().split(".")[-1]
            if sub_candidate is not None:
                sub_sport = str(sub_candidate).lower().split(".")[-1]
            if sport is not None and sub_sport is not None:
                break
    except (AttributeError, TypeError):
        pass
    is_running = sport in {"running", "trail_running", "treadmill_running"}
    records: list[dict] = []
    points: list[dict] = []
    events: list[dict] = []
    try:
        for message in fit.get_messages("event"):
            event_fields = _field_values(message)
            if str(event_fields.get("event", "")).lower().split(".")[-1] != "timer":
                continue
            event_time = event_fields.get("timestamp")
            event_type = str(event_fields.get("event_type", "")).lower().split(".")[-1]
            if event_time is not None and event_type in {"start", "stop", "stop_all"}:
                events.append({"timestamp": event_time.isoformat() if isinstance(event_time, datetime) else str(event_time),
                               "type": event_type})
    except (AttributeError, TypeError):
        pass
    for message in fit.get_messages("record"):
        fields = _field_values(message)
        record: dict[str, Any] = {}
        timestamp = fields.get("timestamp")
        if isinstance(timestamp, datetime):
            record["timestamp"] = timestamp.isoformat()
        elif timestamp is not None:
            record["timestamp"] = str(timestamp)
        for output, source in (
            ("heart_rate_bpm", "heart_rate"), ("cadence_rpm", "cadence"),
            ("cadence_fractional_rpm", "fractional_cadence"), ("power_w", "power"),
            ("temperature_c", "temperature"), ("distance_m", "distance"),
        ):
            value = fields.get(source)
            if value is not None:
                try:
                    record[output] = float(value)
                except (TypeError, ValueError):
                    pass
        if is_running and "cadence_rpm" in record:
            record["step_cadence_spm"] = (
                record["cadence_rpm"] + record.get("cadence_fractional_rpm", 0.0)
            ) * 2.0
        speed = fields.get("enhanced_speed")
        if speed is None:
            speed = fields.get("speed")
        if speed is not None:
            try:
                speed = float(speed)
                record["speed_mps"] = speed
                # Pace is meaningful for running; for cycling, expose speed only.
                if is_running and speed > 0:
                    record["pace_sec_per_km"] = 1000.0 / speed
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
        lat, lon = fields.get("position_lat"), fields.get("position_long")
        if lat is not None and lon is not None:
            try:
                lat, lon = float(lat) * (180.0 / (2**31)), float(lon) * (180.0 / (2**31))
                if -90 <= lat <= 90 and -180 <= lon <= 180:
                    record.update(lat=lat, lon=lon)
            except (TypeError, ValueError):
                pass
        if record:
            records.append(record)
            if include_points and "lat" in record and "lon" in record:
                points.append({k: v for k, v in record.items() if k in {
                    "lat", "lon", "timestamp", "altitude_m", "heart_rate_bpm",
                    "cadence_rpm", "cadence_fractional_rpm", "step_cadence_spm",
                    "power_w", "temperature_c", "distance_m", "speed_mps", "pace_sec_per_km",
                }})
    sampled_records = records if max_points is None else _sample(records, max_points)
    sampled_points = points if max_points is None else _sample(points, max_points)
    result = {
        "sport": sport,
        "sub_sport": sub_sport,
        "record_count": len(records),
        "returned_record_count": len(sampled_records),
        "records_sampled": len(sampled_records) < len(records),
        "records": sampled_records,
        "timer_events": events,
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
