"""One-way, per-principal MyFitnessPal to Garmin Nutrition bridge.

MFP is the source of truth. Garmin quick-add is an unofficial provider endpoint;
all transfers are explicit, sequential and recorded in the encrypted sync ledger.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
from datetime import date


MEAL_TIMES = {
    "breakfast": "08:00:00",
    "lunch": "12:00:00",
    "dinner": "18:00:00",
    "snacks": "15:00:00",
}


def _numeric(value):
    if isinstance(value, dict):
        value = value.get("value")
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) and result >= 0 else None



def _nutrient_value(value, field: str):
    unit = None
    if isinstance(value, dict):
        unit = value.get("unit")
        value = value.get("value")
    number = _numeric(value)
    if number is None:
        return None
    if unit is None:
        return number
    unit = str(unit).strip().lower().replace(" ", "_")
    if field == "calories":
        if unit in {"calorie", "calories", "kcal", "kilocalorie", "kilocalories"}:
            return number
        if unit in {"kj", "kilojoule", "kilojoules"}:
            return number / 4.184
        return None
    if unit in {"g", "gram", "grams"}:
        return number
    return None


def _food_name(item: dict) -> str | None:
    food = item.get("food")
    if isinstance(food, dict):
        name = food.get("name") or food.get("description")
    else:
        name = food if isinstance(food, str) else None
    name = name or item.get("name") or item.get("description")
    return name.strip()[:120] if isinstance(name, str) and name.strip() else None


def normalize_diary_item(item: dict) -> dict:
    if not isinstance(item, dict):
        raise ValueError("Diary entry is not an object.")
    entry_id = item.get("id")
    if entry_id is None or not str(entry_id).strip():
        raise ValueError("Diary entry has no stable MyFitnessPal entry ID.")
    contents = item.get("nutritional_contents")
    if not isinstance(contents, dict):
        raise ValueError("Diary entry has no nutritional_contents object.")
    values = {}
    for target, aliases in {
        "calories": ("calories", "energy"),
        "carbs": ("carbohydrates", "carbs", "total_carbohydrates"),
        "protein": ("protein",),
        "fat": ("fat", "total_fat"),
    }.items():
        raw = next((contents[key] for key in aliases if key in contents), None)
        parsed = _nutrient_value(raw, target)
        if parsed is None or parsed > 100000:
            raise ValueError(f"Diary entry is missing a valid {target} value or exceeds the safe transfer limit.")
        values[target] = parsed
    name = _food_name(item)
    if not name:
        raise ValueError("Diary entry has no food name.")
    if not any(values.values()):
        raise ValueError("Diary entry has no non-zero nutrition values to transfer.")
    meal_raw = item.get("meal_name") or "Snacks"
    meal = str(meal_raw).strip().lower()
    if meal not in MEAL_TIMES:
        meal = "snacks"
    return {
        "source_entry_id": str(entry_id), "name": name, "meal_name": meal.title(),
        "meal_time": MEAL_TIMES[meal], **values,
    }


def _walk_entries(value):
    if isinstance(value, dict):
        has_name = isinstance(value.get("name") or value.get("foodName"), str)
        has_nutrients = any(key in value for key in ("calories", "carbs", "protein", "fat"))
        if has_name and has_nutrients:
            yield value
        for child in value.values():
            yield from _walk_entries(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_entries(child)


def _count_matching_garmin_entries(raw_log, entry: dict) -> int:
    """Count conservative exact matches; a count is evidence, not provider identity."""
    count = 0
    for item in _walk_entries(raw_log):
        name = item.get("name") or item.get("foodName")
        if not isinstance(name, str) or name.strip().casefold() != entry["name"].casefold():
            continue
        if all(
            _numeric(item.get(field)) is not None
            and abs(_numeric(item.get(field)) - entry[field]) <= 0.01
            for field in ("calories", "carbs", "protein", "fat")
        ):
            count += 1
    return count


def _same_existing_garmin_entry(raw_log, entry: dict) -> bool:
    # Conservative exact match only. A matching manually logged food is treated
    # as a duplicate candidate and is never written again automatically.
    for item in _walk_entries(raw_log):
        name = item.get("name") or item.get("foodName")
        if not isinstance(name, str) or name.strip().casefold() != entry["name"].casefold():
            continue
        matches = True
        for field in ("calories", "carbs", "protein", "fat"):
            actual = _numeric(item.get(field))
            if actual is None or abs(actual - entry[field]) > 0.01:
                matches = False
                break
        if matches:
            return True
    return False


class NutritionBridgeService:
    def __init__(self, vault, mfp_service, garmin_service):
        self.vault = vault
        self.mfp = mfp_service
        self.garmin = garmin_service

    @staticmethod
    def _validate_day(day: str) -> str:
        import re
        if not isinstance(day, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise ValueError("Nutrition date must use YYYY-MM-DD.")
        try:
            return date.fromisoformat(day).isoformat()
        except ValueError:
            raise ValueError("Nutrition date must use YYYY-MM-DD.") from None

    async def _source_entries(self, principal: str, day: str):
        diary = await self.mfp.get_diary(principal, day, "food_entry")
        if isinstance(diary, dict) and diary.get("source") == "cookie_compatibility":
            raise RuntimeError(
                "The MyFitnessPal cookie compatibility connection only provides meal summaries, "
                "not individual food entries with stable diary IDs. Connect using native "
                "MyFitnessPal sign-in before using the Garmin Nutrition bridge."
            )
        raw_items = diary.get("items") if isinstance(diary, dict) else None
        if not isinstance(raw_items, list):
            raise RuntimeError("MyFitnessPal diary response did not contain an items list.")
        entries, skipped = [], []
        for index, item in enumerate(raw_items):
            try:
                entries.append(normalize_diary_item(item))
            except ValueError as exc:
                skipped.append({"index": index, "reason": str(exc)})
        return entries, skipped

    async def preview(self, principal: str, day: str) -> dict:
        day = self._validate_day(day)
        await self.vault.require_read(principal, "myfitnesspal")
        await self.vault.require_read(principal, "garmin")
        entries, skipped = await self._source_entries(principal, day)
        garmin_log = await self.garmin.read_data(principal, "get_nutrition_food_log", day)
        raw_log = garmin_log.get("raw") if isinstance(garmin_log, dict) else None
        if not isinstance(raw_log, dict) or not isinstance(raw_log.get("foodLogItems"), list):
            raise RuntimeError(
                "Garmin food-log response was empty or malformed; refusing duplicate review or sync. "
                "No nutrition entries were written."
            )
        preview = []
        for entry in entries:
            ledger = await self.vault.get_nutrition_sync_entry(principal, entry["source_entry_id"])
            existing = _same_existing_garmin_entry(raw_log, entry)
            preview.append({
                **entry,
                "status": "already_synced" if ledger and ledger.get("status") == "verified"
                          else "previous_attempt_needs_review" if ledger
                          else "possible_existing_duplicate" if existing
                          else "ready",
                "ledger": ledger,
            })
        totals = {key: round(sum(entry[key] for entry in entries), 2)
                  for key in ("calories", "carbs", "protein", "fat")}
        approval_payload = {
            # Bind the preview approval to the authenticated principal as well as
            # the exact source data and destination duplicate-review snapshot.
            "principal_hash": hashlib.sha256(principal.encode("utf-8")).hexdigest(),
            "date": day, "entries": entries, "skipped": skipped,
            "destination_review": [
                {"source_entry_id": item["source_entry_id"], "status": item["status"]}
                for item in preview
            ],
        }
        approval_token = hashlib.sha256(json.dumps(approval_payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return {
            "date": day, "approval_token": approval_token,
            "source": "MyFitnessPal", "destination": "Garmin Connect Nutrition",
            "mfp_is_source_of_truth": True, "entry_count": len(entries), "nutrition_totals": totals,
            "ready_count": sum(item["status"] == "ready" for item in preview),
            "skipped_count": len(skipped), "entries": preview, "skipped": skipped,
            "meal_time_note": "MyFitnessPal diary response does not provide a reliable consumed-at time here. Transfers use explicit default meal times (08:00 breakfast, 12:00 lunch, 18:00 dinner, 15:00 snacks) in the Garmin account timezone; these are categorisation defaults, not actual eating times.",
            "duplicate_note": "Existing Garmin entries are only flagged on a conservative exact name-and-macros match. Review possible duplicates before syncing.",
        }

    async def reconcile(self, principal: str, day: str, source_entry_ids: list[str]) -> dict:
        """Read-only review of selected ledger entries against current MFP and Garmin data.

        Exact macro/name matches are only candidates: Garmin's food log does not
        expose a stable source-entry link, so this method never upgrades ledger
        state or treats a missing match as proof that a prior write failed.
        """
        day = self._validate_day(day)
        if not isinstance(source_entry_ids, list) or not 1 <= len(source_entry_ids) <= 50:
            raise ValueError("Provide between 1 and 50 MyFitnessPal source entry IDs.")
        if any(
            not isinstance(item, str) or not item.strip() or len(item) > 256
            for item in source_entry_ids
        ):
            raise ValueError("Each source entry ID must be a non-empty string of at most 256 characters.")
        if len(set(source_entry_ids)) != len(source_entry_ids):
            raise ValueError("Source entry IDs must be unique.")
        await self.vault.require_read(principal, "myfitnesspal")
        await self.vault.require_read(principal, "garmin")
        entries, _ = await self._source_entries(principal, day)
        by_id = {entry["source_entry_id"]: entry for entry in entries}
        garmin_log = await self.garmin.read_data(principal, "get_nutrition_food_log", day)
        raw_log = garmin_log.get("raw") if isinstance(garmin_log, dict) else None
        if not isinstance(raw_log, dict) or not isinstance(raw_log.get("foodLogItems"), list):
            raise RuntimeError(
                "Garmin food-log response was empty or malformed; refusing reconciliation. "
                "No ledger changes or provider writes were made."
            )
        results = []
        for source_id in source_entry_ids:
            ledger = await self.vault.get_nutrition_sync_entry(principal, source_id)
            entry = by_id.get(source_id)
            if entry is None:
                status = "source_entry_not_found"
                match_count = None
                message = "This source ID is not present in the selected MyFitnessPal diary; no conclusion about Garmin was made."
            else:
                match_count = _count_matching_garmin_entries(raw_log, entry)
                if match_count > 1:
                    status = "multiple_garmin_candidates"
                    message = "Multiple exact name-and-macros matches exist. Manual review is required."
                elif match_count == 1:
                    status = "garmin_candidate_present"
                    message = "One exact name-and-macros candidate exists, but Garmin does not expose a source-entry link. Review manually; ledger was not changed."
                else:
                    status = "not_seen_in_garmin_log"
                    message = "No exact candidate was found in this read. This is not proof the prior write failed; do not retry automatically."
            results.append({
                "source_entry_id": source_id,
                "date": day,
                "reconciliation_status": status,
                "garmin_exact_candidate_count": match_count,
                "ledger_status": ledger.get("status") if isinstance(ledger, dict) else "no_ledger_record",
                "message": message,
            })
        return {
            "date": day,
            "source": "MyFitnessPal",
            "destination": "Garmin Connect Nutrition",
            "read_only": True,
            "ledger_modified": False,
            "provider_writes": 0,
            "results": results,
            "message": "Reconciliation is evidence for manual review only. It never changes ledger records or retries writes.",
        }

    async def sync(self, principal: str, day: str, *, approval_token: str, approved: bool) -> dict:
        if not await self.vault.get_nutrition_bridge_enabled(principal):
            raise PermissionError("MFP → Garmin Nutrition bridge is disabled. Enable it in mfp_garmin_nutrition_settings first.")
        if approved is not True:
            raise PermissionError("Review the preview, then explicitly approve the nutrition sync.")
        if not isinstance(approval_token, str) or len(approval_token) != 64:
            raise ValueError("A valid preview approval token is required.")
        # Fail before reserving any source-entry ledger records if Garmin writes
        # are disabled. The adapter re-checks permission inside run_write too,
        # protecting against a permission change between preflight and mutation.
        garmin_permissions = await self.vault.get_permissions(principal, "garmin")
        if not garmin_permissions.get("write_enabled"):
            raise PermissionError(
                "Garmin write access is disabled. Enable Garmin write permission "
                "before approving a Nutrition sync; no sync ledger entries were reserved."
            )
        preview = await self.preview(principal, day)
        if not hmac.compare_digest(approval_token, preview["approval_token"]):
            raise PermissionError("The diary changed after preview. Generate a new preview and approve that exact transfer.")
        results = []
        for entry in preview["entries"]:
            status = entry["status"]
            if status != "ready":
                results.append({"source_entry_id": entry["source_entry_id"], "status": status})
                continue
            fingerprint = hashlib.sha256(
                (entry["source_entry_id"] + "|" + day).encode()
            ).hexdigest()
            ledger_record = {
                "status": "pending", "date": day, "source": "myfitnesspal",
                "destination": "garmin", "fingerprint": fingerprint,
                "food_name": entry["name"],
            }
            reserved = await self.vault.reserve_nutrition_sync_entry(
                principal, entry["source_entry_id"], ledger_record,
            )
            if not reserved:
                results.append({
                    "source_entry_id": entry["source_entry_id"],
                    "status": "previous_attempt_needs_review",
                    "message": "A sync ledger record already exists; refusing an automatic retry.",
                })
                continue
            try:
                result = await self.garmin.quick_add_nutrition_food(
                    principal, day=day, meal_time=entry["meal_time"], name=entry["name"],
                    calories=entry["calories"], carbs=entry["carbs"],
                    protein=entry["protein"], fat=entry["fat"],
                    idempotency_key="mfp-garmin-" + fingerprint[:48], approved=True,
                )
                final_status = result.get("status", "accepted_unverified")
                await self.vault.update_nutrition_sync_entry(principal, entry["source_entry_id"], {
                    **ledger_record, "status": final_status,
                    "garmin_log_id": result.get("provider_log_id"),
                })
                results.append({
                    "source_entry_id": entry["source_entry_id"],
                    "status": final_status, "garmin": result,
                })
            except Exception as exc:
                # Keep a durable pending marker: a provider timeout can occur
                # after Garmin committed the item. Never retry blindly.
                await self.vault.update_nutrition_sync_entry(principal, entry["source_entry_id"], {
                    **ledger_record, "status": "uncertain", "error_type": type(exc).__name__,
                })
                results.append({
                    "source_entry_id": entry["source_entry_id"], "status": "uncertain",
                    "error_type": type(exc).__name__,
                    "message": "The write outcome is uncertain. Check Garmin Connect before attempting any retry.",
                })
        return {
            "date": day, "source": "MyFitnessPal", "destination": "Garmin Connect Nutrition",
            "results": results,
            "verified_count": sum(item["status"] == "verified" for item in results),
            "uncertain_count": sum(item["status"] == "uncertain" for item in results),
            "accepted_unverified_count": sum(item["status"] == "accepted_unverified" for item in results),
            "previous_attempt_count": sum(item["status"] == "previous_attempt_needs_review" for item in results),
            "possible_duplicate_count": sum(item["status"] == "possible_existing_duplicate" for item in results),
            "message": "Only entries marked verified have confirmed read-back. Accepted-unverified and uncertain entries must be checked in Garmin Connect before any retry.",
        }
