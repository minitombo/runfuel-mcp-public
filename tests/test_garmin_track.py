import io
import unittest
import zipfile
from datetime import datetime
from unittest.mock import patch

from api.garmin_track import _fit_bytes_from_archive, _parse_fit_track, _sample_points


class FakeField:
    def __init__(self, name, value):
        self.name = name
        self.value = value


class FakeMessage:
    def __init__(self, **fields):
        self.fields = [FakeField(name, value) for name, value in fields.items()]

    def __iter__(self):
        return iter(self.fields)


class GarminTrackTests(unittest.TestCase):
    def test_fit_archive_extracts_fit_file_in_memory(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("activity.fit", b"fit-payload")
            archive.writestr("metadata.json", b"{}")
        self.assertEqual(_fit_bytes_from_archive(buffer.getvalue()), b"fit-payload")

    def test_raw_fit_payload_is_accepted(self):
        # FIT header: 12-byte header followed by the .FIT signature.
        raw_fit = bytes([12, 0x10, 0, 0]) + (4).to_bytes(4, "little") + b".FIT" + b"data"
        self.assertEqual(_fit_bytes_from_archive(raw_fit), raw_fit)

    def test_non_zip_non_fit_response_has_safe_diagnostic(self):
        with self.assertRaisesRegex(RuntimeError, "neither a ZIP archive nor a raw FIT file"):
            _fit_bytes_from_archive(b"unauthorized: please log in")

    def test_download_error_includes_safe_http_metadata_without_body(self):
        response = {
            "__garmin_download_response__": True,
            "body": b"<html>private provider response</html>",
            "http_status": 403,
            "content_type": "text/html",
            "body_length": 37,
            "url_path": "/download-service/files/activity/123",
            "auth_mode": "garmin_connect",
            "body_prefix_hex": "3c68746d6c3e",
            "redirected": True,
            "redirect_count": 1,
            "content_encoding": "identity",
        }
        with self.assertRaises(RuntimeError) as caught:
            _fit_bytes_from_archive(response)
        message = str(caught.exception)
        self.assertIn("HTTP status: 403", message)
        self.assertIn("Content-Type: text/html", message)
        self.assertIn("body length: 37 bytes", message)
        self.assertIn("/download-service/files/activity/123", message)
        self.assertIn("auth mode: garmin_connect", message)
        self.assertIn("first 8 bytes (hex): 3c68746d6c3e", message)
        self.assertIn("redirected: True", message)
        self.assertIn("redirect count: 1", message)
        self.assertIn("Content-Encoding: identity", message)
        self.assertNotIn("private provider response", message)

    def test_empty_download_has_safe_diagnostic(self):
        with self.assertRaisesRegex(RuntimeError, "neither a ZIP archive nor a raw FIT file"):
            _fit_bytes_from_archive(b"")

    def test_fit_archive_rejects_archive_without_fit_file(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("metadata.json", b"{}")
        with self.assertRaisesRegex(RuntimeError, "No FIT file"):
            _fit_bytes_from_archive(buffer.getvalue())

    def test_track_preserves_coordinates_and_optional_metrics(self):
        records = [
            FakeMessage(
                position_lat=40.7128 * (2**31 / 180),
                position_long=-74.0060 * (2**31 / 180),
                enhanced_altitude=42.5,
                timestamp=datetime(2026, 10, 30, 8, 0, 0),
            ),
            FakeMessage(position_lat=-37.81 * (2**31 / 180), position_long=175.31 * (2**31 / 180)),
        ]
        fake_fit = type("FakeFit", (), {"get_messages": lambda self, name: records})()
        with patch("api.garmin_track.FitFile", return_value=fake_fit):
            result = _parse_fit_track(b"fake fit", 100)
        self.assertEqual(result["point_count"], 2)
        self.assertEqual(result["returned_point_count"], 2)
        self.assertFalse(result["sampled"])
        self.assertAlmostEqual(result["points"][0]["lat"], 40.7128)
        self.assertAlmostEqual(result["points"][0]["lon"], -74.0060)
        self.assertEqual(result["points"][0]["altitude_m"], 42.5)
        self.assertEqual(result["points"][0]["timestamp"], "2026-10-30T08:00:00")

    def test_track_includes_available_fit_running_metrics(self):
        records = [
            FakeMessage(
                position_lat=40.7128 * (2**31 / 180),
                position_long=-74.0060 * (2**31 / 180),
                heart_rate=152,
                cadence=86,
                enhanced_speed=3.2,
                distance=1250.5,
                power=245,
                temperature=18,
            )
        ]
        fake_fit = type("FakeFit", (), {"get_messages": lambda self, name: records})()
        with patch("api.garmin_track.FitFile", return_value=fake_fit):
            result = _parse_fit_track(b"fake fit", 100)
        point = result["points"][0]
        self.assertEqual(point["heart_rate_bpm"], 152.0)
        self.assertEqual(point["cadence_rpm"], 86.0)
        self.assertEqual(point["speed_mps"], 3.2)
        self.assertAlmostEqual(point["pace_sec_per_km"], 312.5)
        self.assertEqual(point["distance_m"], 1250.5)
        self.assertEqual(point["power_w"], 245.0)
        self.assertEqual(point["temperature_c"], 18.0)

    def test_records_without_coordinates_are_skipped(self):
        records = [FakeMessage(heart_rate=120), FakeMessage(position_lat=None, position_long=175 * (2**31 / 180))]
        fake_fit = type("FakeFit", (), {"get_messages": lambda self, name: records})()
        with patch("api.garmin_track.FitFile", return_value=fake_fit):
            result = _parse_fit_track(b"fake fit", 100)
        self.assertEqual(result["point_count"], 0)
        self.assertEqual(result["points"], [])
        self.assertEqual(result["record_count"], 1)
        self.assertEqual(result["records"][0]["heart_rate_bpm"], 120.0)
        self.assertIn("no GPS record points", result["message"])

    def test_full_record_series_is_sampled_independently_of_gps(self):
        records = [
            FakeMessage(timestamp=datetime(2026, 12, 5, 8, minute, 0), heart_rate=140 + minute)
            for minute in range(5)
        ]
        fake_fit = type("FakeFit", (), {"get_messages": lambda self, name: records})()
        with patch("api.garmin_track.FitFile", return_value=fake_fit):
            result = _parse_fit_track(b"fake fit", 3)
        self.assertEqual(result["record_count"], 5)
        self.assertEqual(result["returned_record_count"], 3)
        self.assertTrue(result["records_sampled"])
        self.assertEqual(
            [record["heart_rate_bpm"] for record in result["records"]],
            [140.0, 142.0, 144.0],
        )
        self.assertEqual(result["point_count"], 0)

    def test_sampling_keeps_first_and_last_points(self):
        points = [{"lat": i, "lon": i} for i in range(10)]
        sampled = _sample_points(points, 4)
        self.assertEqual(len(sampled), 4)
        self.assertEqual(sampled[0], points[0])
        self.assertEqual(sampled[-1], points[-1])

    def test_running_cadence_includes_fractional_component_and_step_conversion(self):
        records = [
            FakeMessage(cadence=73, fractional_cadence=0.5, heart_rate=150),
        ]
        sessions = [FakeMessage(sport="running")]
        fake_fit = type(
            "FakeFit",
            (),
            {"get_messages": lambda self, name: sessions if name == "session" else records},
        )()
        with patch("api.garmin_track.FitFile", return_value=fake_fit):
            result = _parse_fit_track(b"fake fit", 100)
        record = result["records"][0]
        self.assertEqual(result["sport"], "running")
        self.assertEqual(record["cadence_rpm"], 73.0)
        self.assertEqual(record["cadence_fractional_rpm"], 0.5)
        self.assertEqual(record["step_cadence_spm"], 147.0)

    def test_non_running_cadence_is_not_doubled(self):
        records = [FakeMessage(cadence=80, fractional_cadence=0.25)]
        sessions = [FakeMessage(sport="cycling")]
        fake_fit = type(
            "FakeFit",
            (),
            {"get_messages": lambda self, name: sessions if name == "session" else records},
        )()
        with patch("api.garmin_track.FitFile", return_value=fake_fit):
            result = _parse_fit_track(b"fake fit", 100)
        record = result["records"][0]
        self.assertEqual(record["cadence_rpm"], 80.0)
        self.assertEqual(record["cadence_fractional_rpm"], 0.25)
        self.assertNotIn("step_cadence_spm", record)

    def test_no_gps_records_keep_full_metrics_series(self):
        records = [
            FakeMessage(timestamp=datetime(2026, 12, 5, 8, 0, second), heart_rate=130 + second)
            for second in range(4)
        ]
        fake_fit = type("FakeFit", (), {"get_messages": lambda self, name: records})()
        with patch("api.garmin_track.FitFile", return_value=fake_fit):
            result = _parse_fit_track(b"fake fit", 10)
        self.assertEqual(result["record_count"], 4)
        self.assertEqual(result["point_count"], 0)
        self.assertEqual([r["heart_rate_bpm"] for r in result["records"]], [130, 131, 132, 133])
        self.assertEqual(result["points"], [])
        self.assertIn("no GPS record points", result["message"])


if __name__ == "__main__":
    unittest.main()
