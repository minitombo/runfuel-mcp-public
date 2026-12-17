"""Evidence-labelled Garmin training analytics. No diagnostic or invented readiness scores."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from statistics import mean
from zoneinfo import ZoneInfo


def _num(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _week(day: str) -> str:
    parsed = date.fromisoformat(day[:10])
    return (parsed - timedelta(days=parsed.weekday())).isoformat()


def _activity_day(activity: dict, timezone_name: str) -> str | None:
    value = activity.get("startTimeLocal") or activity.get("startDateLocal") or activity.get("calendarDate")
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(ZoneInfo(timezone_name))
        return parsed.date().isoformat()
    except ValueError:
        return value[:10]


def training_load_review(activities: list[dict], daily: list[dict], *,
                         timezone_name: str = "Pacific/Auckland") -> dict:
    weeks = defaultdict(lambda: {"running_distance_m": 0.0, "running_duration_s": 0.0,
                                 "cycling_distance_m": 0.0, "cycling_duration_s": 0.0,
                                 "activity_count": 0, "aerobic_effect_values": [],
                                 "anaerobic_effect_values": []})
    for activity in activities:
        day = _activity_day(activity, timezone_name)
        if not day:
            continue
        bucket = weeks[_week(day)]
        sport = str((activity.get("activityType") or {}).get("typeKey")
                    if isinstance(activity.get("activityType"), dict) else activity.get("sport") or "").casefold()
        prefix = "running" if "run" in sport else "cycling" if "cycl" in sport else None
        bucket["activity_count"] += 1
        if prefix:
            distance = _num(activity.get("distance"))
            duration = _num(activity.get("duration"))
            if distance is not None:
                bucket[prefix + "_distance_m"] += distance
            if duration is not None:
                bucket[prefix + "_duration_s"] += duration
        aerobic = _num(activity.get("trainingEffect") or activity.get("aerobicTrainingEffect"))
        anaerobic = _num(activity.get("anaerobicTrainingEffect"))
        if aerobic is not None:
            bucket["aerobic_effect_values"].append(aerobic)
        if anaerobic is not None:
            bucket["anaerobic_effect_values"].append(anaerobic)
    weekly = []
    for key, value in sorted(weeks.items()):
        weekly.append({
            "week_start": key, "running_distance_m": round(value["running_distance_m"]),
            "running_duration_s": round(value["running_duration_s"]),
            "cycling_distance_m": round(value["cycling_distance_m"]),
            "cycling_duration_s": round(value["cycling_duration_s"]),
            "activity_count": value["activity_count"],
            "mean_aerobic_effect": round(mean(value["aerobic_effect_values"]), 2) if value["aerobic_effect_values"] else None,
            "mean_anaerobic_effect": round(mean(value["anaerobic_effect_values"]), 2) if value["anaerobic_effect_values"] else None,
        })
    return {"weekly": weekly, "daily_recovery": daily,
            "provenance": {"activity_load_effects": "Garmin activity summary where present",
                           "weekly_distances": "calculated from activity summaries",
                           "recovery": "Garmin daily reads; no causal relationship inferred"}}


def performance_trends(lactate_threshold: dict | None, race_predictions: dict | None,
                       personal_records: list | dict | None) -> dict:
    return {
        "lactate_threshold": {"data": lactate_threshold, "source": "Garmin", "status": "available" if lactate_threshold else "not_recorded"},
        "race_predictions": {"data": race_predictions, "source": "Garmin", "status": "available" if race_predictions else "not_recorded"},
        "personal_records": {"data": personal_records, "source": "Garmin", "status": "available" if personal_records else "not_recorded"},
        "limitations": ["Garmin estimates are not laboratory measurements.", "History depth depends on Garmin account data."],
    }


def efficiency_trend(activities: list[dict], *, timezone_name: str = "Pacific/Auckland",
                     max_hr_variation_bpm: float = 12) -> dict:
    rows = []
    for activity in activities:
        day = _activity_day(activity, timezone_name)
        sport = (activity.get("activityType") or {}).get("typeKey", "") if isinstance(activity.get("activityType"), dict) else ""
        name = str(activity.get("activityName") or "").casefold()
        if not day or "run" not in str(sport).casefold():
            continue
        distance, duration, hr = _num(activity.get("distance")), _num(activity.get("duration")), _num(activity.get("averageHR"))
        if not distance or not duration or not hr or hr <= 0:
            continue
        pace = duration / (distance / 1000)
        rows.append({"date": day, "activity_id": activity.get("activityId"),
                     "distance_m": distance, "pace_seconds_per_km": round(pace, 1),
                     "average_hr_bpm": hr, "speed_per_heartbeat_proxy": round((distance / duration) / hr, 5),
                     "activity_name": activity.get("activityName"),
                     "is_easy_candidate": any(word in name for word in ("easy", "recovery", "long"))})
    comparable = [row for row in rows if row["is_easy_candidate"]]
    return {"activities": rows, "easy_run_proxy": comparable,
            "definition": "speed (m/s) divided by average HR (bpm); a comparison proxy, not laboratory running economy",
            "limitations": ["Heat, terrain, elevation, fatigue and wind confound comparisons.",
                            "Only compare similar easy runs; missing weather or terrain reduces comparability."]}


def long_run_progression(activities: list[dict], *, timezone_name: str = "Pacific/Auckland",
                         minimum_distance_m: float = 8000) -> dict:
    weeks = defaultdict(list)
    for activity in activities:
        day = _activity_day(activity, timezone_name)
        if not day:
            continue
        distance = _num(activity.get("distance"))
        if distance is None or distance < minimum_distance_m:
            continue
        weeks[_week(day)].append({"date": day, "activity_id": activity.get("activityId"),
                                  "distance_m": distance, "duration_s": _num(activity.get("duration"))})
    result = []
    for key, runs in sorted(weeks.items()):
        longest = max(runs, key=lambda item: item["distance_m"])
        result.append({"week_start": key, "long_run": longest, "qualifying_runs": len(runs)})
    for index, item in enumerate(result):
        previous = result[index - 1]["long_run"]["distance_m"] if index else None
        current = item["long_run"]["distance_m"]
        item["change_from_previous_m"] = round(current - previous) if previous is not None else None
    return {"minimum_distance_m": minimum_distance_m, "weeks": result,
            "definition": f"long run is the longest recorded run of at least {minimum_distance_m:g} m in each Monday-start week"}


def race_readiness(event_date: str, goal_time_seconds: int | None, *,
                   predictions: dict | None, long_runs: dict, training_load: dict) -> dict:
    target = date.fromisoformat(event_date)
    return {"event_date": target.isoformat(), "goal_time_seconds": goal_time_seconds,
            "evidence": {"garmin_race_predictions": predictions,
                         "long_run_progression": long_runs.get("weeks", []),
                         "recent_training_load": training_load.get("weekly", [])},
            "assessment": "evidence_checklist_only",
            "limitations": ["No single race-readiness score is calculated.",
                            "Training history and Garmin predictions do not guarantee race performance."]}


def _first_numeric(value, paths):
    direct = _num(value)
    if direct is not None:
        return direct
    for path in paths:
        current = value
        for key in path.split("."):
            current = current.get(key) if isinstance(current, dict) else None
        number = _num(current)
        if number is not None:
            return number
    return None


def load_change_flags(weekly: list[dict], daily: list[dict] | None = None, *,
                      thresholds: dict | None = None) -> dict:
    limits = {"running_distance_pct": 25.0, "cycling_distance_pct": 30.0,
              "resting_hr_bpm": 5.0, "hrv_pct": 15.0, "sleep_duration_pct": 15.0}
    if thresholds:
        limits.update(thresholds)
    flags = []
    for previous, current in zip(weekly, weekly[1:]):
        for metric, limit_key in (("running_distance_m", "running_distance_pct"),
                                  ("cycling_distance_m", "cycling_distance_pct")):
            before, after = _num(previous.get(metric)), _num(current.get(metric))
            if before and after is not None:
                change = (after - before) / before * 100.0
                if abs(change) >= float(limits[limit_key]):
                    flags.append({"week_start": current.get("week_start"), "metric": metric,
                                  "previous": before, "current": after, "change_pct": round(change, 1),
                                  "threshold_pct": limits[limit_key], "type": "observed_change"})
    recovery_trends = {}
    daily = daily or []
    metrics = {
        "resting_hr_bpm": (("resting_hr", "restingHeartRate", "restingHR"),
                           ("restingHeartRate", "restingHR", "value")),
        "hrv": (("hrv", "hrvSummary.lastNightAvg", "lastNightAvg"),
                ("hrvSummary.lastNightAvg", "lastNightAvg", "weeklyAvg")),
        "sleep_duration_seconds": (("sleep", "dailySleepDTO.sleepTimeSeconds", "sleepTimeSeconds"),
                                   ("dailySleepDTO.sleepTimeSeconds", "sleepTimeSeconds", "totalSleepSeconds")),
    }
    for metric, (top_keys, paths) in metrics.items():
        values = []
        for row in daily:
            source = next((row.get(key) for key in top_keys if row.get(key) is not None), row)
            number = _first_numeric(source, paths)
            if number is not None:
                values.append(number)
        if len(values) >= 4:
            midpoint = max(1, len(values) // 2)
            first_avg, last_avg = mean(values[:midpoint]), mean(values[midpoint:])
            change_pct = (last_avg - first_avg) / first_avg * 100 if first_avg else None
            recovery_trends[metric] = {"first_period_average": round(first_avg, 2),
                                       "second_period_average": round(last_avg, 2),
                                       "change_pct": round(change_pct, 1) if change_pct is not None else None,
                                       "observations": len(values)}
            threshold_key = "resting_hr_bpm" if metric == "resting_hr_bpm" else "hrv_pct" if metric == "hrv" else "sleep_duration_pct"
            if change_pct is not None and abs(change_pct) >= limits[threshold_key]:
                flags.append({"metric": metric, "change_pct": round(change_pct, 1),
                              "threshold": limits[threshold_key], "type": "observed_recovery_change"})
    return {"flags": flags, "thresholds": limits, "recovery_trends": recovery_trends,
            "warning": "Observational changes only; not injury prediction, diagnosis or probability."}


def compare_periods(period_a: dict, period_b: dict) -> dict:
    metrics = ("running_distance_m", "running_duration_s", "cycling_distance_m",
               "cycling_duration_s", "activity_count")
    differences = {}
    for metric in metrics:
        a, b = _num(period_a.get(metric)), _num(period_b.get(metric))
        differences[metric] = {"period_a": a, "period_b": b,
                               "change": b - a if a is not None and b is not None else None,
                               "change_pct": round((b - a) / a * 100, 1) if a not in (None, 0) and b is not None else None}
    return {"metrics": differences, "same_definitions_required": True}


def gear_report(gear_items: list[dict], gear_stats: dict[str, dict],
                limits_km: dict[str, float] | None = None,
                activities_by_gear: dict[str, list[dict]] | None = None) -> dict:
    reports = []
    for gear in gear_items:
        gear_id = gear.get("uuid") or gear.get("gearUUID")
        stats = gear_stats.get(str(gear_id), {})
        linked = (activities_by_gear or {}).get(str(gear_id))
        distance = None
        source = None
        complete = None
        if isinstance(linked, list):
            values = [_num(item.get("distance")) for item in linked if isinstance(item, dict)]
            distance = sum(value for value in values if value is not None) / 1000
            source = "sum_of_linked_activity_distances"
            complete = len(linked) < 1000 and all(value is not None for value in values)
        elif _num(stats.get("totalDistanceInMeters")) is not None:
            distance = _num(stats["totalDistanceInMeters"]) / 1000
            source = "Garmin totalDistanceInMeters"
            complete = None
        elif _num(stats.get("totalDistanceMeters")) is not None:
            distance = _num(stats["totalDistanceMeters"]) / 1000
            source = "Garmin totalDistanceMeters"
            complete = None
        limit = (limits_km or {}).get(str(gear_id))
        reports.append({"gear_id": gear_id, "name": gear.get("displayName") or gear.get("name"),
                        "brand": gear.get("brand"), "model": gear.get("model"),
                        "distance_km": round(distance, 1) if distance is not None else None,
                        "distance_source": source, "linked_activity_count": len(linked) if isinstance(linked, list) else None,
                        "missing_activity_distance_count": sum(1 for value in values if value is None) if isinstance(linked, list) else None,
                        "history_complete": complete, "user_set_limit_km": limit,
                        "limit_reached": bool(distance is not None and limit is not None and distance >= limit) if limit is not None else None,
                        "missing_reason": None if distance is not None else "distance_unit_unverified_or_not_recorded"})
    return {"gear": reports, "limitations": ["Only activities linked to Garmin gear count.",
            "Wear condition is not measured; replacement limits are user-defined."]}


def activity_context(activity: dict, weather: dict | None, gear: list | dict | None = None) -> dict:
    """Normalize Garmin activity context without dropping alternate provider field names."""
    def first_present(*keys):
        for key in keys:
            value = activity.get(key)
            if value is not None:
                return value
        return None

    feel = first_present("directWorkoutFeel", "activityFeel", "feel", "feelValue")
    effort = first_present(
        "directWorkoutRpe", "activityRpe", "perceivedEffort", "rpe", "effort",
    )
    stamina = first_present("stamina", "staminaValues", "activityStamina")
    if stamina is None:
        start_stamina = first_present(
            "beginPotentialStamina", "beginningPotentialStamina", "startStamina", "staminaStart",
            "startingStamina", "minStamina",
        )
        end_stamina = first_present(
            "endPotentialStamina", "endingPotentialStamina", "endStamina", "staminaEnd",
            "endingStamina", "maxStamina",
        )
        minimum_available = first_present(
            "minAvailableStamina", "minimumAvailableStamina", "minimumStamina",
        )
        if start_stamina is not None or end_stamina is not None or minimum_available is not None:
            stamina = {"start": start_stamina, "end": end_stamina,
                       "minimum_available": minimum_available}

    linked_gear = gear
    if isinstance(linked_gear, list):
        linked_gear = linked_gear[0] if linked_gear else None
    if isinstance(linked_gear, dict):
        gear_id = linked_gear.get("uuid") or linked_gear.get("gearPk") or linked_gear.get("gear_id")
        # Keep the user's assigned gear name when Garmin supplies one;
        # brand/model is a fallback, not a replacement for that label.
        gear_name = (linked_gear.get("name") or linked_gear.get("displayName")
                     or linked_gear.get("customMakeModel")
                     or " ".join(str(part) for part in (linked_gear.get("brand"), linked_gear.get("model")) if part))
        linked_gear = {**linked_gear, "gear_id": gear_id, "name": gear_name or None}
    if linked_gear is None:
        gear_id = first_present("gearUuid", "gearUUID", "gearId", "equipmentId")
        gear_name = first_present("gearName", "equipmentName")
        if gear_id is not None or gear_name is not None:
            linked_gear = {"gear_id": gear_id, "name": gear_name}

    weather_data = weather
    if isinstance(weather_data, dict):
        weather_data = {
            **weather_data,
            "temperature_unit": weather_data.get("temperatureUnit") or weather_data.get("tempUnit") or "not_supplied_by_provider",
            "wind_speed_unit": weather_data.get("windSpeedUnit") or "not_supplied_by_provider",
            "precipitation_unit": weather_data.get("precipitationUnit") or "not_supplied_by_provider",
        }
    summary = {
        "name": activity.get("activityName") or activity.get("name"),
        "distance_m": _num(activity.get("distance")),
        "duration_s": _num(activity.get("duration")),
        "average_hr_bpm": _num(activity.get("averageHR") or activity.get("avgHR")),
        "max_hr_bpm": _num(activity.get("maxHR")),
        "average_speed_m_s": _num(activity.get("averageSpeed")),
    }
    return {
        "activity_id": activity.get("activityId") or activity.get("activity_id"),
        "summary": summary,
        "weather": weather_data,
        "feel": feel,
        "effort": effort,
        "gear": linked_gear,
        "stamina": stamina,
        "source": "Garmin activity and weather endpoints",
        "field_provenance": {
            "feel": next((key for key in ("directWorkoutFeel", "activityFeel", "feel", "feelValue") if activity.get(key) is not None), None),
            "effort": next((key for key in ("directWorkoutRpe", "activityRpe", "perceivedEffort", "rpe", "effort") if activity.get(key) is not None), None),
        },
        "limitations": [
            "Watch temperature is not ambient air temperature.",
            "Weather units are reported as supplied by Garmin; no unit is inferred when Garmin omits it.",
            "Feel and effort scale meanings require account-specific interpretation.",
        ],
    }
