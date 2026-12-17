from api.garmin_plan_compare import _local_activity_date, calculate_hr_cap_time, compare_plan, compact_activity_step_details, matched_activity_ids


def _record(second, hr):
    return {"timestamp": f"2026-12-07T08:00:{second:02d}+13:00", "heart_rate_bpm": hr}


def test_hr_cap_time_uses_full_resolution_samples_and_reports_coverage():
    result = calculate_hr_cap_time(
        [_record(0, 160), _record(5, 165), _record(10, 170), _record(15, 160)],
        164,
    )
    assert result["seconds_above"] == 10
    assert result["hr_coverage_pct"] == 100
    assert result["unknown_seconds"] == 0


def test_hr_cap_time_excludes_timer_pause_and_long_gaps():
    records = [
        _record(0, 170), _record(5, 170), _record(10, 170),
        _record(30, 170), _record(35, None), _record(40, 170),
    ]
    result = calculate_hr_cap_time(
        records, 164,
        [{"timestamp": "2026-12-07T08:00:05+13:00", "type": "stop"},
         {"timestamp": "2026-12-07T08:00:10+13:00", "type": "start"}],
    )
    assert result["seconds_above"] == 10
    assert result["unknown_seconds"] == 25
    assert result["hr_coverage_pct"] == 28.6


def test_plan_comparison_matches_workout_id_and_reports_sample_session():
    plan = {
        "plan_id": "plan-1", "name": "Half Marathon",
        "revision": 2,
        "sessions": [{
            "date": "2026-10-15", "name": "Sample Week 2 Monday Easy Run",
            "estimated_distance_meters": 5000,
            "estimated_duration_seconds": 1800,
            "session_type": "easy",
            "workout": {"sport": "running", "name": "Sample Week 2 Monday Easy Run"},
        }],
    }
    calendar = [{
        "date": "2026-10-15", "workoutId": 9876543212,
        "workout": {"workoutId": 9876543212, "workoutName": "Sample Week 2 Monday Easy Run"},
    }]
    activities = [{
        "activityId": 9876543211, "associatedWorkoutId": 9876543212,
        "startTimeLocal": "2026-10-15T08:00:00+13:00",
        "distance": 5050, "duration": 1810, "averageHR": 135, "maxHR": 152,
        "activityType": {"typeKey": "running"},
        "directWorkoutFeel": 2, "directWorkoutRpe": 3,
    }]
    fit = {"9876543211": {"records": [
        {"timestamp": f"2026-10-15T08:00:{sec:02d}+13:00", "heart_rate_bpm": hr}
        for sec, hr in ((0, 130), (5, 135), (10, 145), (15, 150), (20, 135))
    ], "timer_events": []}}
    result = compare_plan(
        plan, calendar, activities, fit,
        start_date="2026-10-15", end_date="2026-10-15",
        hr_caps={"easy": 140}, today="2026-10-16",
    )
    row = result["sessions"][0]
    assert row["status"] == "done"
    assert row["match"] == "workout_id"
    assert row["actual"]["distance_m"] == 5050
    assert row["hr_cap"]["bpm"] == 140
    assert row["hr_cap"]["source"] == "session_type_override"
    assert row["hr_cap"]["seconds_above"] == 10
    assert result["weeks"][0]["running_distance_m"] == 5050


def test_plan_comparison_marks_failed_fetch_unknown_and_unmatched_activity_unplanned():
    plan = {"sessions": [{"date": "2026-12-01", "workout": {"sport": "running"}}]}
    result = compare_plan(
        plan, [], [], start_date="2026-12-01", end_date="2026-12-01",
        today="2026-12-10", activity_fetch_failed=True,
    )
    assert result["sessions"][0]["status"] == "unknown"
    assert result["sessions"][0]["missing_reason"] == "fetch_failed"


def test_same_day_sport_match_is_probable_not_confirmed():
    plan = {"sessions": [{"date": "2026-12-07", "estimated_distance_meters": 5000,
                          "workout": {"sport": "running"}}]}
    activities = [{"activityId": 1, "startTimeLocal": "2026-12-07T08:00:00+13:00",
                   "distance": 5000, "duration": 1500,
                   "activityType": {"typeKey": "running"}}]
    result = compare_plan(plan, [], activities, start_date="2026-12-07",
                          end_date="2026-12-07", today="2026-12-08")
    assert result["sessions"][0]["status"] == "probable"
    assert result["sessions"][0]["match"] == "probable_same_day_sport"
    assert result["weeks"][0]["probable"] == 1


def test_plan_comparison_includes_hr_zones_split_pace_and_variation():
    plan = {"sessions": [{"date": "2026-12-07", "name": "Easy",
                          "estimated_distance_meters": 5000,
                          "workout": {"sport": "running", "name": "Easy"}}]}
    calendar = [{"date": "2026-12-07", "workoutId": 77,
                 "workout": {"workoutId": 77, "workoutName": "Easy"}}]
    activities = [{"activityId": 88, "associatedWorkoutId": 77,
                   "startTimeLocal": "2026-12-07T08:00:00+13:00",
                   "distance": 5000, "duration": 1500,
                   "activityType": {"typeKey": "running"}}]
    extras = {"88": {"hr_zones": {"zones": [{"zoneNumber": 4, "secsInZone": 120}]},
                     "step_details": {"steps": [{"stepIndex": 1, "duration": 600}]},
                     "splits": {"lapDTOs": [
                         {"distance": 1000, "duration": 300},
                         {"distance": 1000, "duration": 310},
                     ]}}}
    result = compare_plan(plan, calendar, activities, extras_by_activity=extras,
                          start_date="2026-12-07", end_date="2026-12-07",
                          today="2026-12-08", detail="steps")
    actual = result["sessions"][0]["actual"]
    assert actual["average_pace_seconds_per_km"] == 300
    assert actual["hr_zone_time"]["zones"][0]["secsInZone"] == 120
    assert actual["split_summary"]["count"] == 2
    assert actual["splits"][1]["duration"] == 310
    assert actual["step_details"]["steps"][0]["stepIndex"] == 1


def test_ambiguous_same_day_activity_matches_are_unknown_not_arbitrarily_selected():
    plan = {"sessions": [{"date": "2026-12-07", "estimated_distance_meters": 5000,
                          "workout": {"sport": "running"}}]}
    activities = [
        {"activityId": 1, "startTimeLocal": "2026-12-07T08:00:00+13:00",
         "distance": 5000, "duration": 1500, "activityType": {"typeKey": "running"}},
        {"activityId": 2, "startTimeLocal": "2026-12-07T09:00:00+13:00",
         "distance": 5000, "duration": 1500, "activityType": {"typeKey": "running"}},
    ]
    result = compare_plan(plan, [], activities, start_date="2026-12-07",
                          end_date="2026-12-07", today="2026-12-08")
    assert result["sessions"][0]["status"] == "unknown"
    assert result["sessions"][0]["missing_reason"] == "ambiguous_match"
    assert not any(row["status"] == "unplanned" for row in result["sessions"])


def test_hr_cap_time_subtracts_partial_timer_pause_without_losing_active_seconds():
    records = [
        {"timestamp": "2026-12-07T08:00:00+13:00", "heart_rate_bpm": 170},
        {"timestamp": "2026-12-07T08:00:05+13:00", "heart_rate_bpm": 170},
    ]
    events = [
        {"timestamp": "2026-12-07T08:00:02+13:00", "type": "stop"},
        {"timestamp": "2026-12-07T08:00:04+13:00", "type": "start"},
    ]
    result = calculate_hr_cap_time(records, 164, events)
    assert result["seconds_above"] == 3
    assert result["known_seconds"] == 3
    assert result["calculation_method"] == "left_sample_hold"


def test_plan_comparison_preserves_fit_fetch_failure_reason():
    plan = {"sessions": [{"date": "2026-12-07", "estimated_distance_meters": 5000,
                          "session_type": "easy", "workout": {"sport": "running", "name": "Easy"}}]}
    calendar = [{"date": "2026-12-07", "workoutId": 77,
                 "workout": {"workoutId": 77, "workoutName": "Easy"}}]
    activities = [{"activityId": 88, "associatedWorkoutId": 77,
                   "startTimeLocal": "2026-12-07T08:00:00+13:00",
                   "distance": 5000, "duration": 1500,
                   "activityType": {"typeKey": "running"}}]
    result = compare_plan(
        plan, calendar, activities,
        {"88": {"records": [], "timer_events": [], "missing_reason": "fetch_failed",
                "error_type": "TimeoutError"}},
        start_date="2026-12-07", end_date="2026-12-07",
        hr_caps={"easy": 164}, today="2026-12-08",
    )
    assert result["sessions"][0]["hr_cap"]["seconds_above"] is None
    assert result["sessions"][0]["hr_cap"]["reason"] == "fetch_failed"
    assert result["sessions"][0]["hr_cap"]["error_type"] == "TimeoutError"


def test_activity_local_date_respects_nz_dst_transition_and_perth_timezone():
    activity = {"startTimeLocal": "2026-09-26T14:30:00+00:00"}
    assert _local_activity_date(activity, "Pacific/Auckland") == "2026-09-27"
    assert _local_activity_date(activity, "Australia/Perth") == "2026-09-26"


def test_unplanned_activities_contribute_to_weekly_running_and_cycling_totals():
    activities = [
        {"activityId": 101, "startTimeLocal": "2026-12-07T08:00:00+13:00",
         "distance": 5000, "duration": 1500,
         "activityType": {"typeKey": "running"}},
        {"activityId": 102, "startTimeLocal": "2026-12-08T08:00:00+13:00",
         "distance": 12000, "duration": 1800,
         "activityType": {"typeKey": "cycling"}},
    ]
    result = compare_plan(
        {"plan_id": "empty-plan", "sessions": []}, [], activities,
        start_date="2026-12-07", end_date="2026-12-08", today="2026-12-09",
    )
    week = result["weeks"][0]
    assert week["unplanned"] == 2
    assert week["running_distance_m"] == 5000
    assert week["running_duration_s"] == 1500
    assert week["cycling_distance_m"] == 12000
    assert week["cycling_duration_s"] == 1800



def test_weekly_duration_is_counted_when_activity_distance_is_missing():
    activities = [
        {"activityId": 103, "startTimeLocal": "2026-12-07T08:00:00+13:00",
         "distance": None, "duration": 2400,
         "activityType": {"typeKey": "running"}},
    ]
    result = compare_plan(
        {"plan_id": "empty-plan", "sessions": []}, [], activities,
        start_date="2026-12-07", end_date="2026-12-07", today="2026-12-08",
    )
    week = result["weeks"][0]
    assert week["unplanned"] == 1
    assert week["running_distance_m"] == 0
    assert week["running_duration_s"] == 2400


def test_exact_plan_workout_id_selects_longest_attempt_and_retains_other_attempts():
    plan = {"plan_id": "p", "sessions": [{
        "date": "2026-10-16", "name": "Sample Intervals 5.9 km", "estimated_distance_meters": 5900,
        "workout": {"sport": "running", "name": "Sample Intervals 5.9 km",
                    "metadata": {"garmin_workout_id": 9876543210}},
    }]}
    calendar = [{"date": "2026-10-16", "workoutId": 9876543210,
                 "workout": {"workoutId": 9876543210, "workoutName": "Sample Intervals 5.9 km"}}]
    activities = [
        {"activityId": 9876543213, "workoutId": 9876543210,
         "startTimeLocal": "2026-10-16T12:22:00+13:00", "distance": 800.0,
         "duration": 300.0, "activityType": {"typeKey": "running"}},
        {"activityId": 9876543214, "metadataDTO": {"associatedWorkoutId": 9876543210},
         "startTimeLocal": "2026-10-16T12:31:00+13:00", "distance": 4000.0,
         "duration": 1500.0, "averageHR": 138, "maxHR": 160,
         "activityType": {"typeKey": "running"}},
    ]
    result = compare_plan(plan, calendar, activities,
                          start_date="2026-10-16", end_date="2026-10-16",
                          today="2026-10-17")
    row = result["sessions"][0]
    assert row["match"] == "workout_id"
    assert row["actual"]["activity_id"] == 9876543214
    assert row["status"] == "partial"
    assert row["actual"]["attempt_count"] == 2
    assert row["actual"]["additional_attempts"][0]["activity_id"] == 9876543213
    assert not any(item.get("status") == "unplanned" for item in result["sessions"])


def test_weekly_actual_totals_cover_full_monday_sunday_week_not_adjacent_week():
    plan = {"sessions": []}
    activities = [
        {"activityId": 1, "startTimeLocal": "2026-12-05T08:00:00+13:00",
         "distance": 10013, "duration": 3600, "activityType": {"typeKey": "running"}},
        {"activityId": 2, "startTimeLocal": "2026-12-04T08:00:00+13:00",
         "distance": 7000, "duration": 2500, "activityType": {"typeKey": "running"}},
        {"activityId": 3, "startTimeLocal": "2026-12-07T08:00:00+13:00",
         "distance": 9000, "duration": 2700, "activityType": {"typeKey": "running"}},
    ]
    result = compare_plan(plan, [], activities, start_date="2026-12-05",
                          end_date="2026-12-06", today="2026-12-10")
    # 4 and 5 December belong to the complete 30 Nov-6 Dec week.
    # 7 December belongs to the following week and must not leak in.
    assert result["weeks"][0]["running_distance_m"] == 17013
    assert result["weeks"][0]["running_duration_s"] == 6100
    assert result["weeks"][0]["unplanned"] == 2


def test_hr_cap_and_optional_are_derived_from_workout_metadata_and_steps():
    plan = {"sessions": [{
        "date": "2026-12-07", "name": "Optional recovery run",
        "workout": {"sport": "running", "name": "Optional recovery run",
                    "steps": [{"intensity": "recovery",
                               "target": {"type": "heart_rate", "minimum": 120, "maximum": 164}}]},
    }]}
    activities = [{"activityId": 9, "startTimeLocal": "2026-12-07T08:00:00+13:00",
                   "distance": 5000, "duration": 1500,
                   "activityType": {"typeKey": "running"}}]
    result = compare_plan(plan, [], activities, start_date="2026-12-07",
                          end_date="2026-12-07", today="2026-12-08")
    row = result["sessions"][0]
    assert row["optional"] is True
    assert row["session_type"] == "recovery"
    assert row["hr_cap"]["bpm"] == 164
    assert row["hr_cap"]["source"] == "workout_step_target"



def test_hr_cap_includes_nested_repeat_group_children():
    plan = {"sessions": [{
        "date": "2026-10-16",
        "workout": {
            "sport": "running",
            "name": "Sample Interval Workout",
            "steps": [
                {"type": "ExecutableStepDTO",
                 "target": {"type": "heart_rate", "minimum": 125, "maximum": 164}},
                {"type": "RepeatGroupDTO", "steps": [
                    {"type": "ExecutableStepDTO",
                     "target": {"type": "heart_rate", "minimum": 160, "maximum": 172}},
                    {"type": "ExecutableStepDTO",
                     "target": {"type": "heart_rate", "minimum": 110, "maximum": 150}},
                ]},
            ],
        },
    }]}
    result = compare_plan(plan, [], [], start_date="2026-10-16",
                          end_date="2026-10-16", today="2026-10-17")
    assert result["sessions"][0]["hr_cap"]["bpm"] == 172
    assert result["sessions"][0]["hr_cap"]["source"] == "workout_step_target"


def test_hr_cap_overrides_reject_unknown_keys_and_non_numeric_values():
    plan = {"sessions": [{"date": "2026-12-07", "workout": {"sport": "running"}}]}
    for overrides, expected in (
        ({"foo": 150}, "Invalid hr_caps key"),
        ({"default": "abc"}, "must be a numeric"),
        ({"default": True}, "must be a numeric"),
        ({"default": 300}, "between 30 and 250"),
    ):
        try:
            compare_plan(plan, [], [], start_date="2026-12-07",
                         end_date="2026-12-07", hr_caps=overrides)
        except ValueError as exc:
            assert expected in str(exc)
        else:
            raise AssertionError(f"Expected ValueError for {overrides!r}")


def test_session_type_uses_session_name_not_step_intensity():
    cases = [
        ("Easy 7 km run", "easy"),
        ("Long 11 km run", "long"),
        ("Recovery 5 km", "recovery"),
        ("Fartlek", "fartlek"),
        ("Track intervals", "interval"),
    ]
    for name, expected in cases:
        session = {"name": name, "workout": {
            "name": name, "sport": "running",
            "steps": [{"intensity": "interval"}, {"intensity": "recovery"}],
        }}
        from api.garmin_plan_compare import _session_type
        assert _session_type(session) == expected


def test_single_day_comparison_includes_full_week_plan_sessions_and_planned_totals():
    plan = {"sessions": [
        {"date": "2026-12-07", "name": "Easy 7 km", "estimated_distance_meters": 7000,
         "workout": {"sport": "running", "name": "Easy 7 km",
                     "metadata": {"garmin_workout_id": 1001}}},
        {"date": "2026-12-09", "name": "Intervals 5.9 km", "estimated_distance_meters": 5900,
         "workout": {"sport": "running", "name": "Intervals 5.9 km",
                     "metadata": {"garmin_workout_id": 1002}}},
        {"date": "2026-12-12", "name": "Long 11 km", "estimated_distance_meters": 11000,
         "workout": {"sport": "running", "name": "Long 11 km",
                     "metadata": {"garmin_workout_id": 1003}}},
    ]}
    activities = [
        {"activityId": 11, "workoutId": 1001, "startTimeLocal": "2026-12-07T08:00:00+13:00",
         "distance": 7000, "duration": 2400, "activityType": {"typeKey": "running"}},
        {"activityId": 12, "workoutId": 1002, "startTimeLocal": "2026-12-09T08:00:00+13:00",
         "distance": 5000, "duration": 1900, "activityType": {"typeKey": "running"}},
    ]
    result = compare_plan(plan, [], activities, start_date="2026-12-07",
                          end_date="2026-12-07", move_window_days=0, today="2026-12-10")
    week = result["weeks"][0]
    assert week["planned_running_distance_m"] == 23900
    assert week["running_distance_m"] == 12000
    assert not any(row.get("status") == "unplanned" for row in result["sessions"])
    assert {row["date"] for row in result["sessions"] if row.get("planned")} == {
        "2026-12-07", "2026-12-09", "2026-12-12"
    }



def test_exact_workout_id_matches_across_single_day_query_even_with_zero_move_window():
    plan = {"sessions": [
        {"date": "2026-12-07", "name": "Easy 7 km",
         "estimated_distance_meters": 7000,
         "workout": {"sport": "running", "name": "Easy 7 km",
                     "metadata": {"garmin_workout_id": 1001}}},
        {"date": "2026-12-09", "name": "Sample Interval Workout 5.9 km",
         "estimated_distance_meters": 5900,
         "workout": {"sport": "running", "name": "Sample Interval Workout 5.9 km",
                     "metadata": {"garmin_workout_id": 1002}}},
    ]}
    activities = [
        {"activityId": 11, "workoutId": 1001,
         "startTimeLocal": "2026-12-07T08:00:00+13:00", "distance": 7000,
         "duration": 2400, "activityType": {"typeKey": "running"}},
        {"activityId": 12, "workoutId": 1002,
         "startTimeLocal": "2026-12-09T08:00:00+13:00", "distance": 5000,
         "duration": 1900, "activityType": {"typeKey": "running"}},
    ]
    result = compare_plan(plan, [], activities, start_date="2026-12-07",
                          end_date="2026-12-07", move_window_days=0,
                          today="2026-12-10")
    scheduled = [row for row in result["sessions"] if row.get("planned")]
    assert len(scheduled) == 2
    assert all(row["match"] == "workout_id" for row in scheduled)
    assert not any(row.get("status") == "unplanned" for row in result["sessions"])
    assert result["weeks"][0]["planned_running_distance_m"] == 12900


def test_cycling_session_type_does_not_inherit_interval_step_label():
    from api.garmin_plan_compare import _session_type
    session = {"name": "Bike endurance", "workout": {
        "name": "Bike endurance", "sport": "cycling",
        "steps": [{"intensity": "interval"}, {"intensity": "recovery"}],
    }}
    assert _session_type(session) == "cycling"



def test_move_window_padding_does_not_add_adjacent_week_unplanned_sessions():
    activities = [
        {"activityId": 201, "startTimeLocal": "2026-12-06T08:00:00+13:00",
         "distance": 4000, "duration": 1200,
         "activityType": {"typeKey": "running"}},
        {"activityId": 202, "startTimeLocal": "2026-12-07T08:00:00+13:00",
         "distance": 5000, "duration": 1500,
         "activityType": {"typeKey": "running"}},
    ]
    result = compare_plan(
        {"plan_id": "empty-plan", "sessions": []}, [], activities,
        start_date="2026-12-07", end_date="2026-12-07",
        move_window_days=3, today="2026-12-08",
    )
    assert [row["actual"]["activity_id"] for row in result["sessions"]] == [202]
    assert result["weeks"][0]["running_distance_m"] == 5000


def test_optional_missed_session_is_counted_as_skipped_optional_not_missed():
    plan = {"sessions": [{
        "date": "2026-12-08", "name": "Optional recovery run",
        "workout": {"sport": "running", "name": "Optional recovery run",
                    "metadata": {"optional": True}},
    }]}
    result = compare_plan(plan, [], [], start_date="2026-12-08",
                          end_date="2026-12-08", today="2026-12-11")
    row = result["sessions"][0]
    assert row["optional"] is True
    assert row["status"] == "skipped_optional"
    assert result["weeks"][0]["missed"] == 0
    assert result["weeks"][0]["skipped_optional"] == 1


def test_step_details_remove_gps_metrics_and_bound_sample_count():
    descriptors = [
        {"metricsIndex": 0, "key": "directTimestamp"},
        {"metricsIndex": 1, "key": "directLatitude"},
        {"metricsIndex": 2, "key": "directLongitude"},
        {"metricsIndex": 3, "key": "directHeartRate"},
    ]
    rows = [{"metrics": [index, 41.0, -72.0, 140 + index % 10]}
            for index in range(1000)]
    result = compact_activity_step_details({
        "activityId": 42, "metricDescriptors": descriptors,
        "activityDetailMetrics": rows,
        "measurementCount": 4,
        "metricsCount": 1000,
        "totalMetricsCount": 4000,
    }, max_samples=100)
    assert result["detailsAvailable"] is True
    assert len(result["activityDetailMetrics"]) == 100
    assert [item["key"] for item in result["metricDescriptors"]] == [
        "directTimestamp", "directHeartRate"
    ]
    assert [item["metricsIndex"] for item in result["metricDescriptors"]] == [0, 1]
    assert result["activityDetailMetrics"][0]["metrics"] == [0, 140]
    assert result["sampling"]["gps_coordinates_included"] is False
    assert result["sampling"]["gps_metric_count_removed"] == 2
    assert result["measurementCount"] == 2
    assert result["metricsCount"] == 100
    assert result["totalMetricsCount"] == 200
    assert result["source_counts"] == {
        "measurementCount": 4, "metricsCount": 1000, "totalMetricsCount": 4000
    }


def test_matched_activity_selector_excludes_unplanned_rows():
    comparison = {"sessions": [
        {"match": "workout_id", "status": "done", "actual": {"activity_id": 1}},
        {"match": "none", "status": "unplanned", "actual": {"activity_id": 2}},
        {"match": "none", "status": "missed", "actual": None},
    ]}
    assert matched_activity_ids(comparison) == {"1"}


def test_comparison_includes_activity_summary_stamina_and_linked_gear():
    plan = {"sessions": [{
        "date": "2026-10-16", "name": "Sample Easy Run",
        "estimated_distance_meters": 5000,
        "workout": {"sport": "running", "name": "Sample Easy Run",
                    "metadata": {"garmin_workout_id": 77}},
    }]}
    calendar = [{"date": "2026-10-16", "workoutId": 77,
                 "workout": {"workoutId": 77, "workoutName": "Sample Easy Run"}}]
    activities = [{
        "activityId": 88, "workoutId": 77,
        "startTimeLocal": "2026-10-16T08:00:00+13:00",
        "distance": 5000, "duration": 1800,
        "activityType": {"typeKey": "running"},
        "summaryDTO": {"beginPotentialStamina": 88, "endPotentialStamina": 70,
                       "minAvailableStamina": 65,
                       "directWorkoutFeel": 12, "directWorkoutRpe": 30,
                       "averageHR": 132, "maxHR": 150},
    }]
    extras = {"88": {"gear": [{"uuid": "gear-1", "brand": "SampleBrand", "model": "Daily Trainer"}]}}
    result = compare_plan(plan, calendar, activities, extras_by_activity=extras,
                          start_date="2026-10-16", end_date="2026-10-16",
                          today="2026-12-10")
    actual = result["sessions"][0]["actual"]
    assert actual["stamina"] == {"start": 88, "end": 70, "minimum_available": 65}
    assert actual["gear"]["name"] == "SampleBrand Daily Trainer"
    assert actual["gear"]["gear_id"] == "gear-1"
    assert actual["activity_summary"]["distance_m"] == 5000
    assert actual["activity_summary"]["average_hr_bpm"] == 132


def test_zero_planned_duration_is_reported_as_missing_not_zero():
    plan = {"sessions": [{
        "date": "2026-12-12", "name": "Long run",
        "estimated_distance_meters": 11000, "estimated_duration_seconds": 0,
        "workout": {"sport": "running", "name": "Long run"},
    }]}
    result = compare_plan(plan, [], [], start_date="2026-12-12",
                          end_date="2026-12-12", today="2026-12-11")
    row = result["sessions"][0]
    assert row["planned"]["distance_m"] == 11000
    assert row["planned"]["duration_s"] is None
    assert result["weeks"][0]["sessions_without_planned_values"] == 0



def test_weekly_planned_metrics_normalize_missing_distance_independently_and_count_incomplete_sessions():
    plan = {
        "plan_id": "cycling-plan",
        "sessions": [
            {
                "date": "2026-12-07",
                "name": "Bike endurance",
                "estimated_duration_seconds": 2100,
                "workout": {"sport": "cycling", "name": "Bike endurance"},
            },
            {
                "date": "2026-12-09",
                "name": "Bike recovery",
                "estimated_duration_seconds": 1800,
                "workout": {"sport": "cycling", "name": "Bike recovery"},
            },
        ],
    }
    result = compare_plan(
        plan, [], [],
        start_date="2026-12-07", end_date="2026-12-09", today="2026-12-11",
    )
    week = result["weeks"][0]
    assert week["planned_cycling_distance_m"] is None
    assert week["planned_cycling_duration_s"] == 3900
    assert week["sessions_without_planned_values"] == 2
