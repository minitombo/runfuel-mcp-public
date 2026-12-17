"""Read-only plan-versus-actual comparison helpers.

All matching and completion thresholds are explicit policy; missing provider data
is represented as unknown rather than silently converted to zero or missed.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo


DEFAULT_HR_CAPS = {}
MAX_FIT_GAP_SECONDS = 10


def _date(value: str) -> date:
    return date.fromisoformat(value)


def _num(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _activity_sport(activity: dict) -> str:
    value = activity.get("activityType") or activity.get("activityTypeDTO") or activity.get("sport")
    if isinstance(value, dict):
        value = value.get("typeKey") or value.get("typeName") or value.get("sportTypeKey")
    return str(value or "unknown").casefold()


def _activity_id(activity: dict):
    return activity.get("activityId") or activity.get("activity_id")


def _distance(activity: dict):
    for key in ("distance", "distance_meters", "distanceInMeters"):
        value = activity.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return None


def _duration(activity: dict):
    for key in ("duration", "duration_seconds", "movingDuration"):
        value = activity.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return None


def _local_activity_date(activity: dict, timezone_name: str) -> str | None:
    for key in ("startTimeLocal", "start_time_local", "localStartTime", "startTimeGMT"):
        value = activity.get(key)
        if isinstance(value, str) and value:
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if parsed.tzinfo is not None:
                    parsed = parsed.astimezone(ZoneInfo(timezone_name))
                return parsed.date().isoformat()
            except (ValueError, TypeError):
                continue
    value = activity.get("startDateLocal") or activity.get("calendarDate") or activity.get("date")
    return value[:10] if isinstance(value, str) and len(value) >= 10 else None


def _workout_id(entry: dict):
    workout = entry.get("workout") if isinstance(entry.get("workout"), dict) else {}
    return entry.get("workoutId") or entry.get("workout_id") or workout.get("workoutId")


def _session_name(session: dict) -> str:
    workout = session.get("workout") if isinstance(session.get("workout"), dict) else {}
    return str(session.get("name") or workout.get("name") or workout.get("workoutName") or "").strip()


def _planned_values(session: dict):
    workout = session.get("workout") if isinstance(session.get("workout"), dict) else {}
    distance = session.get("estimated_distance_meters")
    if distance is None:
        distance = workout.get("estimated_distance_meters")
    if distance is None:
        distance = workout.get("estimatedDistanceInMeters")
    duration = session.get("estimated_duration_seconds")
    if duration is None:
        duration = workout.get("estimated_duration_seconds")
    if duration is None:
        duration = workout.get("estimatedDurationInSeconds")
    # Garmin's zero is a missing estimate, not a real zero-length workout.
    distance_value = float(distance) if isinstance(distance, (int, float)) and not isinstance(distance, bool) and distance > 0 else None
    duration_value = float(duration) if isinstance(duration, (int, float)) and not isinstance(duration, bool) and duration > 0 else None
    return distance_value, duration_value


def validate_hr_caps(overrides: dict | None) -> None:
    """Reject unknown override keys and invalid BPM values before any comparison."""
    if overrides is None:
        return
    if not isinstance(overrides, dict):
        raise ValueError("hr_caps must be an object keyed by date, workout ID, sport, or default.")
    for key, value in overrides.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("hr_caps keys must be non-empty strings.")
        normalized = key.strip().casefold()
        is_date = False
        try:
            is_date = date.fromisoformat(key).isoformat() == key
        except ValueError:
            pass
        is_sport = normalized in {"running", "cycling", "swimming", "walking", "hiking", "other"}
        is_default = normalized == "default"
        is_workout_id = key.isdigit()
        if not (is_date or is_sport or is_default or is_workout_id):
            raise ValueError(
                f"Invalid hr_caps key {key!r}; use YYYY-MM-DD, a Garmin workout ID, "
                "a sport key (running/cycling/swimming/walking/hiking/other), or default."
            )
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"hr_caps[{key!r}] must be a numeric heart-rate cap in BPM.")
        if not 30 <= float(value) <= 250:
            raise ValueError(f"hr_caps[{key!r}] must be between 30 and 250 BPM.")


def _cap_for_session(session: dict, sport: str, overrides: dict | None):
    day = session.get("date")
    workout = session.get("workout") if isinstance(session.get("workout"), dict) else {}
    metadata = workout.get("metadata") if isinstance(workout.get("metadata"), dict) else {}
    if overrides:
        for key in (day, str(_workout_id({"workout": workout}) or metadata.get("garmin_workout_id")),
                    sport, "default"):
            if key and key in overrides:
                return overrides[key], "explicit_input"
            if key and str(key).casefold() in {str(k).casefold() for k in overrides}:
                matched_key = next(k for k in overrides if str(k).casefold() == str(key).casefold())
                return overrides[matched_key], "explicit_input"
    for value, source in ((session.get("hr_cap_bpm"), "session"),
                          (metadata.get("hr_cap_bpm"), "session_metadata"),
                          (workout.get("hr_max_bpm"), "workout")):
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value, source
    def iter_steps(items):
        for step in items if isinstance(items, list) else []:
            if not isinstance(step, dict):
                continue
            children = step.get("steps")
            if not isinstance(children, list):
                children = step.get("workoutSteps")
            if isinstance(children, list) and children:
                yield from iter_steps(children)
            else:
                yield step

    steps = workout.get("steps") or workout.get("workoutSteps") or []
    step_caps = [
        step.get("target", {}).get("maximum")
        for step in iter_steps(steps)
        if isinstance(step.get("target"), dict)
        and str(step["target"].get("type", "")).casefold() in {"heart_rate", "heartrate"}
        and isinstance(step["target"].get("maximum"), (int, float))
        and not isinstance(step["target"].get("maximum"), bool)
    ]
    if step_caps:
        return max(step_caps), "workout_step_target"
    return None, "not_available"


def _session_type(session: dict) -> str:
    workout = session.get("workout") if isinstance(session.get("workout"), dict) else {}
    metadata = workout.get("metadata") if isinstance(workout.get("metadata"), dict) else {}
    explicit = metadata.get("session_type") or session.get("session_type") or session.get("type")
    if explicit:
        return str(explicit).casefold()
    # Workout-step intensity describes individual steps, not the purpose of the
    # whole session. Prefer explicit session naming before inspecting steps.
    name = _session_name(session).casefold()
    for token, label in (
        ("recovery", "recovery"), ("easy", "easy"), ("long", "long"),
        ("fartlek", "fartlek"), ("interval", "interval"), ("tempo", "tempo"),
        ("threshold", "threshold"), ("hill", "hills"), ("race", "race"),
        ("speed", "speed"), ("track", "interval"),
    ):
        if token in name:
            return label
    sport = str(workout.get("sport") or session.get("sport") or "").casefold()
    if "cycl" in sport:
        return "cycling"
    if "swim" in sport:
        return "swimming"
    if "walk" in sport:
        return "walking"
    intensities = [str(step.get("intensity", "")).casefold()
                   for step in workout.get("steps", []) if isinstance(step, dict)]
    for kind in ("recovery", "tempo", "threshold"):
        if kind in intensities:
            return kind
    return "unspecified"


def _is_optional(session: dict) -> bool:
    workout = session.get("workout") if isinstance(session.get("workout"), dict) else {}
    metadata = workout.get("metadata") if isinstance(workout.get("metadata"), dict) else {}
    return bool(metadata.get("optional") or session.get("optional") or session.get("is_optional")
                or "optional" in _session_name(session).casefold())


def matched_activity_ids(comparison: dict) -> set[str]:
    """Return only activities attached to planned sessions, never unplanned rows."""
    return {
        str((row.get("actual") or {}).get("activity_id"))
        for row in comparison.get("sessions", [])
        if row.get("actual") and row.get("match") not in (None, "none", "ambiguous")
        and row.get("status") != "unplanned"
        and (row.get("actual") or {}).get("activity_id") is not None
    }


def compact_activity_step_details(payload: dict | None, max_samples: int = 250) -> dict | None:
    """Return a bounded, coordinate-free activity detail series for coaching use."""
    if not isinstance(payload, dict):
        return None
    descriptors = payload.get("metricDescriptors")
    rows = payload.get("activityDetailMetrics")
    if not isinstance(descriptors, list) or not isinstance(rows, list):
        # Unknown provider schemas are not passed through wholesale: that could
        # reintroduce location fields or an unexpectedly large response.
        return {"detailsAvailable": False, "reason": "unsupported_activity_detail_schema"}
    old_to_new_index = {}
    safe_descriptors = []
    for descriptor_position, descriptor in enumerate(descriptors):
        if not isinstance(descriptor, dict):
            continue
        key = str(descriptor.get("key") or descriptor.get("metricKey") or descriptor.get("name") or "").casefold()
        normalized = "".join(ch for ch in key if ch.isalnum())
        is_gps = (normalized in {"lat", "lon"} or "latitude" in normalized
                  or "longitude" in normalized or "positionlat" in normalized
                  or "positionlong" in normalized or "gps" in normalized
                  or "coordinate" in normalized)
        index = descriptor.get("metricsIndex", descriptor.get("index", descriptor_position))
        if is_gps:
            continue
        if isinstance(index, int) and not isinstance(index, bool):
            new_index = len(safe_descriptors)
            old_to_new_index[index] = new_index
            safe_descriptors.append({**descriptor, "metricsIndex": new_index})
        else:
            safe_descriptors.append(descriptor)
    count = len(rows)
    if count > max_samples and max_samples > 1:
        selected = sorted({round(i * (count - 1) / (max_samples - 1)) for i in range(max_samples)})
    else:
        selected = list(range(count))
    safe_rows = []
    for row_index in selected:
        row = rows[row_index]
        if not isinstance(row, dict):
            continue
        clean_row = {key: value for key, value in row.items()
                     if key.casefold() not in {"latitude", "longitude", "lat", "lon", "positionlat", "positionlong"}}
        metrics = row.get("metrics")
        if isinstance(metrics, list):
            if old_to_new_index:
                compact_metrics = [None] * len(safe_descriptors)
                for old_index, new_index in old_to_new_index.items():
                    if old_index < len(metrics):
                        compact_metrics[new_index] = metrics[old_index]
                clean_row["metrics"] = compact_metrics
            else:
                clean_row["metrics"] = metrics
        safe_rows.append(clean_row)
    result = {key: value for key, value in payload.items()
              if key not in {"metricDescriptors", "activityDetailMetrics", "geoPolylineDTO"}
              and "gps" not in key.casefold()
              and "latitude" not in key.casefold()
              and "longitude" not in key.casefold()}
    result.update({
        "metricDescriptors": safe_descriptors,
        "activityDetailMetrics": safe_rows,
        # Keep legacy count fields truthful after descriptor filtering and
        # sample downsampling; preserve provider counts separately for audit.
        "measurementCount": len(safe_descriptors),
        "metricsCount": len(safe_rows),
        "totalMetricsCount": len(safe_rows) * len(safe_descriptors),
        "source_counts": {
            "measurementCount": payload.get("measurementCount"),
            "metricsCount": payload.get("metricsCount"),
            "totalMetricsCount": payload.get("totalMetricsCount"),
        },
        "detailsAvailable": bool(safe_rows and safe_descriptors),
        "sampling": {
            "method": "evenly_spaced",
            "original_sample_count": count,
            "returned_sample_count": len(safe_rows),
            "max_samples": max_samples,
            "gps_metric_count_removed": len(descriptors) - len(safe_descriptors),
            "gps_coordinates_included": False,
        },
    })
    return result


def calculate_hr_cap_time(records: list[dict], cap_bpm: float,
                          timer_events: list[dict] | None = None,
                          max_gap_seconds: int = MAX_FIT_GAP_SECONDS) -> dict:
    """Integrate full-resolution FIT samples, excluding timer pauses and long gaps."""
    parsed = []
    for row in records:
        if not isinstance(row, dict) or not row.get("timestamp"):
            continue
        try:
            stamp = datetime.fromisoformat(str(row["timestamp"]).replace("Z", "+00:00"))
        except ValueError:
            continue
        hr = row.get("heart_rate_bpm")
        parsed.append((stamp, float(hr) if isinstance(hr, (int, float)) else None))
    parsed.sort(key=lambda item: item[0])
    if len(parsed) < 2:
        return {"seconds_above": None, "hr_coverage_pct": None,
                "known_seconds": 0, "unknown_seconds": None,
                "reason": "insufficient_timestamped_hr_samples"}
    pauses = []
    pause_start = None
    for event in sorted(timer_events or [], key=lambda e: str(e.get("timestamp", ""))):
        try:
            stamp = datetime.fromisoformat(str(event["timestamp"]).replace("Z", "+00:00"))
        except (KeyError, ValueError):
            continue
        kind = str(event.get("type", "")).casefold()
        if kind in {"stop", "stop_all"} and pause_start is None:
            pause_start = stamp
        elif kind == "start" and pause_start is not None:
            pauses.append((pause_start, stamp))
            pause_start = None
    if pause_start is not None:
        pauses.append((pause_start, parsed[-1][0]))
    elapsed = (parsed[-1][0] - parsed[0][0]).total_seconds()
    known = above = unknown = 0.0
    for (stamp, hr), (next_stamp, _) in zip(parsed, parsed[1:]):
        seconds = (next_stamp - stamp).total_seconds()
        if seconds <= 0:
            continue
        paused_seconds = sum(
            max(0.0, (min(next_stamp, pause_end) - max(stamp, pause_start)).total_seconds())
            for pause_start, pause_end in pauses
            if stamp < pause_end and next_stamp > pause_start
        )
        active_seconds = max(0.0, seconds - paused_seconds)
        if active_seconds <= 0:
            continue
        if seconds > max_gap_seconds or hr is None:
            unknown += active_seconds
            continue
        known += active_seconds
        # Left-sample hold: each HR sample represents the following interval.
        # This avoids inventing intra-sample threshold crossings.
        if hr > cap_bpm:
            above += active_seconds
    active_observed = known + unknown
    coverage = (known / active_observed * 100.0) if active_observed else None
    return {"seconds_above": round(above, 1), "hr_coverage_pct": round(coverage, 1) if coverage is not None else None,
            "known_seconds": round(known, 1), "unknown_seconds": round(unknown, 1),
            "elapsed_seconds": round(elapsed, 1), "max_gap_seconds": max_gap_seconds,
            "calculation_method": "left_sample_hold", "reason": None}


def compare_plan(plan: dict, scheduled_entries: list[dict], activities: list[dict],
                 records_by_activity: dict | None = None, extras_by_activity: dict | None = None, *, start_date: str,
                 end_date: str, timezone_name: str = "Pacific/Auckland",
                 hr_caps: dict | None = None, done_threshold: float = 0.9,
                 move_window_days: int = 3, today: str | None = None,
                 activity_fetch_failed: bool = False, detail: str = "summary") -> dict:
    if detail not in {"summary", "steps"}:
        raise ValueError("detail must be summary or steps.")
    if not 0 < done_threshold <= 1:
        raise ValueError("done_threshold must be greater than 0 and no more than 1.")
    if not 0 <= move_window_days <= 14:
        raise ValueError("move_window_days must be between 0 and 14.")
    validate_hr_caps(hr_caps)
    zone = ZoneInfo(timezone_name)
    first, last = _date(start_date), _date(end_date)
    local_today = _date(today) if today else datetime.now(zone).date()
    # Load the full Monday-Sunday weeks touched by the requested range. This is
    # necessary to attribute exact workout-ID activities to sessions outside a
    # single-day query and to calculate complete-week planned totals.
    week_first = first - timedelta(days=first.weekday())
    week_last = last + timedelta(days=6 - last.weekday())
    all_plan_sessions = [s for s in plan.get("sessions", [])
                         if week_first <= _date(s["date"]) <= week_last]
    sessions = all_plan_sessions
    activities = [a for a in activities if isinstance(a, dict)]
    activity_dates = {str(_activity_id(a)): _local_activity_date(a, timezone_name) for a in activities}
    used_activities = set()
    ambiguous_activity_ids = set()
    results = []
    for session in sorted(sessions, key=lambda x: x["date"]):
        planned_date = _date(session["date"])
        sport = str((session.get("workout") or {}).get("sport") or "running").casefold()
        name = _session_name(session)
        candidates = []
        for entry in scheduled_entries:
            entry_date = entry.get("date") or entry.get("scheduleDate") or entry.get("calendarDate")
            nested = entry.get("workout") if isinstance(entry.get("workout"), dict) else {}
            entry_name = str(nested.get("workoutName") or entry.get("workoutName") or "").strip()
            try:
                offset = abs((_date(str(entry_date)[:10]) - planned_date).days)
            except (ValueError, TypeError):
                continue
            if offset <= move_window_days and (not name or not entry_name or name.casefold() == entry_name.casefold()):
                candidates.append((offset, entry))
        candidates.sort(key=lambda x: x[0])
        scheduled = candidates[0][1] if candidates else None
        if len(candidates) > 1 and candidates[0][0] == candidates[1][0]:
            scheduled = None
        plan_workout = session.get("workout") if isinstance(session.get("workout"), dict) else {}
        plan_metadata = plan_workout.get("metadata") if isinstance(plan_workout.get("metadata"), dict) else {}
        wid = (plan_metadata.get("garmin_workout_id") or plan_metadata.get("garminWorkoutId")
               or (_workout_id(scheduled) if scheduled else None))
        matches = []
        for activity in activities:
            aid = str(_activity_id(activity))
            if aid in used_activities or aid in ambiguous_activity_ids:
                continue
            metadata = activity.get("metadataDTO") if isinstance(activity.get("metadataDTO"), dict) else {}
            associated = (activity.get("workoutId") or activity.get("associatedWorkoutId")
                          or activity.get("associatedWorkoutID") or metadata.get("associatedWorkoutId"))
            day = activity_dates.get(aid)
            try:
                offset = abs((_date(day) - planned_date).days) if day else 999
            except ValueError:
                offset = 999
            # A Garmin workout ID is a direct relationship, not a date heuristic.
            # Keep it matchable when the caller asks for a single day but the
            # scheduled session is elsewhere in the same reported week.
            if wid is not None and str(associated) == str(wid):
                matches.append((0, offset, activity, "workout_id"))
            elif associated is None and day == session["date"] and _activity_sport(activity).find(sport) >= 0:
                matches.append((1, 0, activity, "probable_same_day_sport"))
        matches.sort(key=lambda x: (
            x[0],
            -(_distance(x[2]) or 0) if x[0] == 0 else x[1],
            -(_duration(x[2]) or 0),
        ))
        # Exact workout-ID evidence always outranks same-day/sport heuristics.
        exact_matches = [item for item in matches if item[0] == 0]
        if exact_matches:
            matches = exact_matches
        ambiguous = len(matches) > 1 and matches[0][0] != 0 and matches[0][:2] == matches[1][:2]
        activity = matches[0][2] if matches and not ambiguous else None
        match_type = "ambiguous" if ambiguous else matches[0][3] if matches else "none"
        additional_attempts = [
            {"activity_id": _activity_id(item[2]), "distance_m": _distance(item[2]),
             "duration_s": _duration(item[2]), "avg_hr": item[2].get("averageHR"),
             "max_hr": item[2].get("maxHR"), "start_local": item[2].get("startTimeLocal")}
            for item in matches[1:]
        ]
        if ambiguous:
            ambiguous_activity_ids.update(str(_activity_id(item[2])) for item in matches)
        if activity:
            # Every exact-ID attempt belongs to this scheduled workout, even though
            # only the best attempt is selected as the primary completion result.
            for matched_attempt in matches:
                used_activities.add(str(_activity_id(matched_attempt[2])))
            actual_distance, actual_duration = _distance(activity), _duration(activity)
            planned_distance, planned_duration = _planned_values(session)
            ratio = None
            if planned_distance and actual_distance is not None:
                ratio = actual_distance / planned_distance
            elif planned_duration and actual_duration is not None:
                ratio = actual_duration / planned_duration
            status = "unknown" if ratio is None else ("done" if ratio >= done_threshold else "partial")
            if match_type == "probable_same_day_sport":
                status = "probable" if status == "done" else status
            cap, cap_source = _cap_for_session(session, sport, hr_caps)
            fit = (records_by_activity or {}).get(str(_activity_id(activity)), {})
            if cap is None:
                hr_result = {"seconds_above": None, "hr_coverage_pct": None,
                             "reason": "no_hr_cap_available"}
            elif isinstance(fit, dict) and fit.get("missing_reason"):
                hr_result = {"seconds_above": None, "hr_coverage_pct": None,
                             "reason": fit["missing_reason"],
                             "error_type": fit.get("error_type")}
            else:
                hr_result = calculate_hr_cap_time(
                    fit.get("records", []) if isinstance(fit, dict) else [],
                    cap, fit.get("timer_events", []) if isinstance(fit, dict) else [],
                )
            moved = activity_dates.get(str(_activity_id(activity))) not in (None, session["date"])
            extras = (extras_by_activity or {}).get(str(_activity_id(activity)), {})
            activity_summary = activity.get("summaryDTO") if isinstance(activity.get("summaryDTO"), dict) else activity
            from api.garmin_analysis import activity_context
            context = activity_context({**activity, **activity_summary}, None, extras.get("gear"))
            raw_splits = extras.get("splits") or {}
            lap_rows = raw_splits.get("lapDTOs", []) if isinstance(raw_splits, dict) else []
            split_paces = []
            for lap in lap_rows if isinstance(lap_rows, list) else []:
                lap_distance = _num(lap.get("distance")) if isinstance(lap, dict) else None
                lap_duration = _num(lap.get("duration")) if isinstance(lap, dict) else None
                if lap_distance and lap_duration:
                    split_paces.append(lap_duration / (lap_distance / 1000))
            split_summary = None
            if split_paces:
                from statistics import mean, pstdev
                average_split_pace = mean(split_paces)
                split_summary = {"count": len(split_paces),
                                 "mean_pace_seconds_per_km": round(average_split_pace, 1),
                                 "pace_variation_cv_pct": round(pstdev(split_paces) / average_split_pace * 100, 1) if average_split_pace else None}
            average_pace = actual_duration / (actual_distance / 1000) if actual_distance and actual_duration else None
            results.append({
                "date": session["date"], "name": name or None, "sport": sport, "status": status,
                "optional": _is_optional(session),
                "session_type": _session_type(session),
                "match": match_type, "moved": moved,
                "planned": {"distance_m": planned_distance, "duration_s": planned_duration},
                "actual": {"activity_id": _activity_id(activity), "distance_m": actual_distance,
                           "duration_s": actual_duration,
                           "average_pace_seconds_per_km": round(average_pace, 1) if average_pace else None,
                           "avg_hr": activity.get("averageHR") or activity_summary.get("averageHR"), "max_hr": activity.get("maxHR") or activity_summary.get("maxHR"),
                           "training_effect": activity.get("trainingEffect") if activity.get("trainingEffect") is not None else activity_summary.get("trainingEffect"),
                           "anaerobic_effect": activity.get("anaerobicTrainingEffect") if activity.get("anaerobicTrainingEffect") is not None else activity_summary.get("anaerobicTrainingEffect"),
                           "feel": activity_summary.get("directWorkoutFeel") if activity_summary.get("directWorkoutFeel") is not None else activity.get("directWorkoutFeel"),
                           "effort": activity_summary.get("directWorkoutRpe") if activity_summary.get("directWorkoutRpe") is not None else activity.get("directWorkoutRpe"),
                           "stamina": context.get("stamina"),
                           "gear": context.get("gear"),
                           "activity_summary": context.get("summary"),
                           "additional_attempts": additional_attempts, "attempt_count": len(matches),
                           "hr_zone_time": extras.get("hr_zones"), "split_summary": split_summary,
                           "splits": lap_rows if detail == "steps" else None,
                           "step_details": extras.get("step_details") if detail == "steps" else None},
                "completion_ratio": round(ratio, 3) if ratio is not None else None,
                "shortened": bool(ratio is not None and ratio < 1.0),
                "extended": bool(ratio is not None and ratio > 1.05),
                "hr_cap": {
                    "bpm": cap, "source": cap_source,
                    "policy": ("highest upper BPM bound across all workout steps; zone-only targets without BPM bounds are ignored"
                               if cap_source == "workout_step_target" else None),
                    **hr_result,
                },
            })
        else:
            if activity_fetch_failed or match_type == "ambiguous":
                status = "unknown"
            elif planned_date > local_today:
                status = "pending"
            elif planned_date < local_today:
                status = "skipped_optional" if _is_optional(session) else "missed"
            else:
                status = "pending"
            planned_distance, planned_duration = _planned_values(session)
            missing_reason = ("ambiguous_match" if match_type == "ambiguous"
                              else "fetch_failed" if activity_fetch_failed else "no_matching_activity")
            results.append({"date": session["date"], "name": name or None, "sport": sport,
                            "status": status, "match": match_type, "missing_reason": missing_reason,
                            "optional": _is_optional(session),
                            "session_type": _session_type(session),
                            "planned": {"distance_m": planned_distance, "duration_s": planned_duration},
                            "actual": None})
    for activity in activities:
        aid = str(_activity_id(activity))
        activity_day = activity_dates.get(aid)
        if aid not in used_activities and aid not in ambiguous_activity_ids and activity_day:
            try:
                unplanned_day = _date(activity_day)
            except ValueError:
                continue
            # Padding is for moved-session matching only. Do not leak activities
            # from adjacent weeks into this week's session list.
            if week_first <= unplanned_day <= week_last:
                results.append({"date": activity_day, "sport": _activity_sport(activity),
                                "status": "unplanned", "match": "none",
                                "actual": {"activity_id": _activity_id(activity),
                                "distance_m": _distance(activity), "duration_s": _duration(activity)}})
    weeks = defaultdict(lambda: {"planned_sessions": 0, "done": 0, "partial": 0, "probable": 0, "missed": 0,
                                 "pending": 0, "unknown": 0, "skipped_optional": 0, "unplanned": 0,
                                 "optional_sessions": 0, "sessions_without_planned_values": 0,
                                 "intensity_distribution": {},
                                 "planned_running_distance_m": 0.0, "planned_running_duration_s": 0.0,
                                 "planned_cycling_distance_m": 0.0, "planned_cycling_duration_s": 0.0,
                                 "running_distance_m": 0.0, "running_duration_s": 0.0,
                                 "cycling_distance_m": 0.0, "cycling_duration_s": 0.0,
                                 "longest_run_m": None})
    # Planned counts and actual training totals both cover complete Auckland weeks
    # touched by the requested range. The response's session list intentionally
    # includes those full-week sessions so single-day queries remain reconcilable.
    for row in results:
        if not row.get("date"):
            continue
        day = _date(row["date"])
        if not (week_first <= day <= week_last):
            continue
        if row.get("status") == "unplanned":
            week_start = (day - timedelta(days=day.weekday())).isoformat()
            weeks[week_start]["unplanned"] += 1
            continue
        week_start = (day - timedelta(days=day.weekday())).isoformat()
        bucket = weeks[week_start]
        status = row["status"]
        bucket["planned_sessions"] += 1
        if status in bucket:
            bucket[status] += 1
        if row.get("optional"):
            bucket["optional_sessions"] += 1
        session_type = row.get("session_type") or "unspecified"
        bucket["intensity_distribution"][session_type] = bucket["intensity_distribution"].get(session_type, 0) + 1
        planned = row.get("planned") or {}
        planned_distance, planned_duration = planned.get("distance_m"), planned.get("duration_s")
        sport_for_plan = row.get("sport") or "unknown"
        plan_prefix = "running" if "run" in sport_for_plan else "cycling" if "cycl" in sport_for_plan else None
        # Count a session as lacking planned values when either key training
        # measure is unavailable. This keeps plan/calendar parity when a
        # duration is known but Garmin has no distance estimate (or vice versa).
        if planned_distance is None or planned_duration is None:
            bucket["sessions_without_planned_values"] += 1
        if plan_prefix:
            if isinstance(planned_distance, (int, float)):
                bucket["planned_" + plan_prefix + "_distance_m"] += planned_distance
            if isinstance(planned_duration, (int, float)):
                bucket["planned_" + plan_prefix + "_duration_s"] += planned_duration

    # Actual training totals cover every complete Auckland-local Monday-Sunday
    # week touched by the requested range, matching the plan-session window above.
    weekly_start = first - timedelta(days=first.weekday())
    weekly_end = last + timedelta(days=6 - last.weekday())
    for activity in activities:
        day_value = activity_dates.get(str(_activity_id(activity)))
        if not day_value:
            continue
        day = _date(day_value)
        if not weekly_start <= day <= weekly_end:
            continue
        week_start = (day - timedelta(days=day.weekday())).isoformat()
        bucket = weeks[week_start]
        sport = _activity_sport(activity)
        prefix = "running" if "run" in sport else "cycling" if "cycl" in sport else None
        if not prefix:
            continue
        distance, duration = _distance(activity), _duration(activity)
        if distance is not None:
            bucket[prefix + "_distance_m"] += distance
            if prefix == "running":
                current = bucket["longest_run_m"]
                bucket["longest_run_m"] = max(current or 0, distance)
        if duration is not None:
            bucket[prefix + "_duration_s"] += duration
    # A zero sum for an individual measure means no estimate was supplied
    # for that measure. Normalize distance and duration independently: a known
    # duration must not turn an unavailable distance into a misleading 0.0.
    for bucket in weeks.values():
        for sport in ("cycling", "running"):
            for measure in ("distance_m", "duration_s"):
                key = f"planned_{sport}_{measure}"
                if bucket[key] == 0:
                    bucket[key] = None
    return {"plan_id": plan.get("plan_id"), "plan_name": plan.get("name") or plan.get("plan_name"),
            "plan_revision": plan.get("revision"), "timezone": timezone_name,
            "start_date": start_date, "end_date": end_date,
            "matching_policy": {"workout_id_first": True, "probable_same_day_sport": True,
                                "done_threshold": done_threshold, "move_window_days": move_window_days},
            "sessions": results, "weeks": [{"week_start": key, **value} for key, value in sorted(weeks.items())]}
