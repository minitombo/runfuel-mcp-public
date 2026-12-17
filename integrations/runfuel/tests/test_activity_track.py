import io
import zipfile
from datetime import datetime
from unittest.mock import patch

from runfuel.providers.garmin.activity_track import (
    _fit_bytes_from_archive, parse_fit_activity,
)


class Field:
    def __init__(self, name, value):
        self.name, self.value = name, value


class Message:
    def __init__(self, **fields):
        self.fields = [Field(name, value) for name, value in fields.items()]

    def __iter__(self):
        return iter(self.fields)


def fake_fit(records, sport, sub_sport=None):
    session = [Message(sport=sport, sub_sport=sub_sport)] if sport else []
    return type("FakeFit", (), {
        "get_messages": lambda self, name: session if name == "session" else records,
    })()


def test_extracts_fit_from_garmin_zip():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("activity.fit", b"fit-data")
    assert _fit_bytes_from_archive(buffer.getvalue()) == b"fit-data"


def test_indoor_cycling_keeps_metrics_without_gps_and_does_not_double_cadence():
    records = [
        Message(timestamp=datetime(2026, 11, 26, 8, 0, second),
                heart_rate=98, cadence=64, fractional_cadence=0.5,
                power=139, enhanced_speed=2.1, distance=second * 10)
        for second in range(4)
    ]
    with patch(
        "runfuel.providers.garmin.activity_track.FitFile",
        return_value=fake_fit(records, "cycling", "indoor_cycling"),
    ):
        result = parse_fit_activity(b"fake-fit", 10)
    assert result["sport"] == "cycling"
    assert result["sub_sport"] == "indoor_cycling"
    assert result["record_count"] == 4
    assert result["point_count"] == 0
    assert result["records"][0]["heart_rate_bpm"] == 98.0
    assert result["records"][0]["power_w"] == 139.0
    assert result["records"][0]["cadence_rpm"] == 64.0
    assert "step_cadence_spm" not in result["records"][0]
    assert "pace_sec_per_km" not in result["records"][0]
    assert result["records"][0]["speed_mps"] == 2.1
    assert "no GPS record points" in result["message"]


def test_running_cadence_is_converted_and_fractional_component_retained():
    records = [Message(cadence=73, fractional_cadence=0.5, enhanced_speed=2.0)]
    with patch(
        "runfuel.providers.garmin.activity_track.FitFile",
        return_value=fake_fit(records, "running"),
    ):
        result = parse_fit_activity(b"fake-fit", 10)
    assert result["records"][0]["cadence_rpm"] == 73.0
    assert result["records"][0]["cadence_fractional_rpm"] == 0.5
    assert result["records"][0]["step_cadence_spm"] == 147.0
    assert result["sub_sport"] is None
    assert result["records"][0]["pace_sec_per_km"] > 0


def test_metric_series_is_sampled_independently_of_route():
    records = [
        Message(timestamp=datetime(2026, 11, 26, 8, 0, second), heart_rate=100 + second,
                position_lat=40.7128 * (2**31 / 180), position_long=-74.0060 * (2**31 / 180))
        for second in range(5)
    ]
    with patch(
        "runfuel.providers.garmin.activity_track.FitFile",
        return_value=fake_fit(records, "running"),
    ):
        result = parse_fit_activity(b"fake-fit", 3)
    assert result["record_count"] == 5
    assert result["returned_record_count"] == 3
    assert result["point_count"] == 5
    assert result["returned_point_count"] == 3
    assert result["records"][0]["timestamp"].endswith("08:00:00")
    assert result["records"][-1]["timestamp"].endswith("08:00:04")


def test_full_resolution_internal_parse_keeps_all_records_and_timer_events_without_gps():
    records = [
        Message(timestamp=datetime(2026, 12, 7, 8, 0, second), heart_rate=160 + second)
        for second in range(5)
    ]
    events = [
        Message(event="timer", event_type="stop", timestamp=datetime(2026, 12, 7, 8, 0, 1)),
        Message(event="timer", event_type="start", timestamp=datetime(2026, 12, 7, 8, 0, 3)),
    ]
    fake = type("FakeFit", (), {
        "get_messages": lambda self, name: (
            [Message(sport="running")] if name == "session" else
            events if name == "event" else records
        ),
    })()
    with patch("runfuel.providers.garmin.activity_track.FitFile", return_value=fake):
        result = parse_fit_activity(b"fake-fit", None, include_points=False)
    assert result["record_count"] == 5
    assert result["returned_record_count"] == 5
    assert result["records_sampled"] is False
    assert result["point_count"] == 0
    assert [event["type"] for event in result["timer_events"]] == ["stop", "start"]
