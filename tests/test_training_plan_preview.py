import unittest

from api.index import garmin_preview_running_plan


def session(day, name="Easy run", distance=5000):
    return {
        "date": day,
        "workout": {
            "name": name,
            "sport": "running",
            "steps": [{
                "name": "Run",
                "intensity": "easy",
                "duration_type": "distance",
                "duration_value": distance,
            }],
        },
    }


class TrainingPlanPreviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_preview_sorts_sessions_and_never_writes_to_provider(self):
        result = await garmin_preview_running_plan(
            "  Base building  ",
            [session("2026-12-14", "Long run", 10000), session("2026-12-07")],
        )

        self.assertTrue(result["valid"])
        self.assertEqual(result["plan_name"], "Base building")
        self.assertEqual(result["session_count"], 2)
        self.assertEqual(
            [item["date"] for item in result["sessions"]],
            ["2026-12-07", "2026-12-14"],
        )
        self.assertEqual(result["weekly_summary"][0]["sessions"], 1)
        self.assertEqual(result["provider_writes"], 0)
        self.assertIn("No Garmin workouts were created", result["message"])

    async def test_preview_preserves_repeat_groups_and_counts_repeated_volume(self):
        interval_session = {
            "date": "2026-12-07",
            "workout": {
                "name": "3 x 1 km",
                "sport": "running",
                "steps": [{
                    "name": "Three repeats",
                    "intensity": "interval",
                    "duration_type": "repetitions",
                    "repetitions": 3,
                    "steps": [
                        {
                            "name": "1 km hard",
                            "intensity": "threshold",
                            "duration_type": "distance",
                            "duration_value": 1000,
                        },
                        {
                            "name": "2 min recovery",
                            "intensity": "recovery",
                            "duration_type": "time",
                            "duration_value": 120,
                        },
                    ],
                }],
            },
        }
        easy_session = session("2026-12-10", "Easy run", 5000)
        easy_session["workout"]["estimated_duration_seconds"] = 1800

        result = await garmin_preview_running_plan(
            "Intervals plus easy", [easy_session, interval_session],
        )
        first = result["sessions"][0]
        self.assertEqual(first["estimated_distance_meters"], 3000.0)
        self.assertEqual(first["estimated_duration_seconds"], 360.0)
        repeat = first["workout"]["steps"][0]
        self.assertEqual(repeat["repetitions"], 3)
        self.assertEqual(len(repeat["steps"]), 2)
        self.assertEqual(result["weekly_summary"][0]["sessions"], 2)
        self.assertEqual(result["weekly_summary"][0]["distance_kilometers"], 8.0)
        self.assertEqual(result["weekly_summary"][0]["duration_hours"], 0.6)
        self.assertEqual(result["provider_writes"], 0)


    async def test_preview_rejects_duplicate_dates_before_any_provider_write(self):
        with self.assertRaisesRegex(ValueError, "more than one session"):
            await garmin_preview_running_plan(
                "Duplicate day",
                [session("2026-12-07"), session("2026-12-07", "Second run")],
            )

    async def test_preview_rejects_noncanonical_dates(self):
        for bad_date in ("2026-2-07", "not-a-date", "2026-02-30"):
            with self.subTest(date=bad_date):
                with self.assertRaisesRegex(ValueError, "YYYY-MM-DD"):
                    await garmin_preview_running_plan("Bad date", [session(bad_date)])

    async def test_preview_rejects_empty_and_oversized_plan(self):
        with self.assertRaisesRegex(ValueError, "between 1 and 84"):
            await garmin_preview_running_plan("Empty", [])
        sessions = [
            session(f"2027-{(index // 28) + 1:02d}-{(index % 28) + 1:02d}")
            for index in range(85)
        ]
        with self.assertRaisesRegex(ValueError, "between 1 and 84"):
            await garmin_preview_running_plan("Too large", sessions)


if __name__ == "__main__":
    unittest.main()
