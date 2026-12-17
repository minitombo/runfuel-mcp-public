import pytest

from runfuel.providers.nutrition_bridge import (
    NutritionBridgeService, normalize_diary_item,
)


class FakeVault:
    def __init__(self):
        self.records = {}
        self.enabled = False
        self.garmin_write_enabled = True

    async def get_nutrition_bridge_enabled(self, principal):
        return self.enabled

    async def get_permissions(self, principal, provider):
        assert provider == "garmin"
        return {"read_enabled": True, "write_enabled": self.garmin_write_enabled}

    async def require_read(self, principal, provider):
        assert principal == "user-1"
        assert provider in {"myfitnesspal", "garmin"}

    async def get_nutrition_sync_entry(self, principal, entry_id):
        return self.records.get(entry_id)

    async def reserve_nutrition_sync_entry(self, principal, entry_id, record):
        if entry_id in self.records:
            return False
        self.records[entry_id] = dict(record)
        return True

    async def update_nutrition_sync_entry(self, principal, entry_id, record):
        self.records[entry_id] = dict(record)


class FakeMFP:
    async def get_diary(self, principal, day, types):
        assert types == "food_entry"
        return {"items": [
            {
                "id": "mfp-1", "food": {"name": "Banana"}, "meal_name": "Lunch",
                "nutritional_contents": {
                    "calories": {"value": 105}, "carbohydrates": {"value": 27},
                    "protein": {"value": 1.3}, "fat": {"value": 0.4},
                },
            },
            {"id": "mfp-incomplete", "food": {"name": "Unknown"}, "nutritional_contents": {}},
        ]}


class FakeGarmin:
    def __init__(self):
        self.writes = []

    async def read_data(self, principal, method, day):
        assert method == "get_nutrition_food_log"
        return {"raw": {"foodLogItems": []}}

    async def quick_add_nutrition_food(self, principal, **kwargs):
        self.writes.append(kwargs)
        return {"status": "verified", "provider_log_id": "garmin-1", "verified": True}


@pytest.mark.asyncio
async def test_preview_normalizes_food_and_reports_incomplete_items_without_writing():
    vault, mfp, garmin = FakeVault(), FakeMFP(), FakeGarmin()
    bridge = NutritionBridgeService(vault, mfp, garmin)
    result = await bridge.preview("user-1", "2026-12-01")
    assert result["entry_count"] == 1
    assert result["ready_count"] == 1
    assert result["skipped_count"] == 1
    assert result["nutrition_totals"] == {"calories": 105.0, "carbs": 27.0, "protein": 1.3, "fat": 0.4}
    assert result["entries"][0]["meal_time"] == "12:00:00"
    assert garmin.writes == []
    assert "not actual eating times" in result["meal_time_note"]


@pytest.mark.asyncio
async def test_preview_explains_cookie_mode_cannot_supply_individual_food_ids():
    class CookieModeMFP:
        async def get_diary(self, principal, day, types):
            return {
                "day": day, "source": "cookie_compatibility",
                "totals": {"calories": 1800}, "meals": [],
            }

    bridge = NutritionBridgeService(FakeVault(), CookieModeMFP(), FakeGarmin())
    with pytest.raises(RuntimeError, match="native MyFitnessPal sign-in"):
        await bridge.preview("user-1", "2026-12-01")


@pytest.mark.asyncio
async def test_sync_writes_one_entry_and_persists_verified_ledger():
    vault, mfp, garmin = FakeVault(), FakeMFP(), FakeGarmin()
    vault.enabled = True
    bridge = NutritionBridgeService(vault, mfp, garmin)
    preview = await bridge.preview("user-1", "2026-12-01")
    result = await bridge.sync("user-1", "2026-12-01", approval_token=preview["approval_token"], approved=True)
    assert result["verified_count"] == 1
    assert len(garmin.writes) == 1
    assert garmin.writes[0]["name"] == "Banana"
    assert vault.records["mfp-1"]["status"] == "verified"
    assert vault.records["mfp-1"]["garmin_log_id"] == "garmin-1"



@pytest.mark.asyncio
async def test_sync_checks_garmin_write_permission_before_reserving_ledger():
    vault, mfp, garmin = FakeVault(), FakeMFP(), FakeGarmin()
    vault.enabled = True
    bridge = NutritionBridgeService(vault, mfp, garmin)
    preview = await bridge.preview("user-1", "2026-12-01")
    # The bridge is enabled, but Garmin write permission is deliberately off.
    vault.garmin_write_enabled = False
    with pytest.raises(PermissionError, match="Garmin write access is disabled"):
        await bridge.sync(
            "user-1", "2026-12-01",
            approval_token=preview["approval_token"], approved=True,
        )
    assert vault.records == {}
    assert garmin.writes == []


@pytest.mark.asyncio
async def test_sync_refuses_automatic_retry_when_ledger_entry_exists():
    vault, mfp, garmin = FakeVault(), FakeMFP(), FakeGarmin()
    vault.enabled = True
    vault.records["mfp-1"] = {"status": "pending"}
    bridge = NutritionBridgeService(vault, mfp, garmin)
    preview = await bridge.preview("user-1", "2026-12-01")
    result = await bridge.sync("user-1", "2026-12-01", approval_token=preview["approval_token"], approved=True)
    assert result["results"][0]["status"] == "previous_attempt_needs_review"
    assert garmin.writes == []


@pytest.mark.asyncio
async def test_sync_requires_explicit_approval():
    vault = FakeVault()
    vault.enabled = True
    bridge = NutritionBridgeService(vault, FakeMFP(), FakeGarmin())
    with pytest.raises(PermissionError, match="explicitly approve"):
        preview = await bridge.preview("user-1", "2026-12-01")
        await bridge.sync("user-1", "2026-12-01", approval_token=preview["approval_token"], approved=False)


@pytest.mark.asyncio
async def test_sync_is_disabled_by_default_even_with_explicit_approval():
    bridge = NutritionBridgeService(FakeVault(), FakeMFP(), FakeGarmin())
    with pytest.raises(PermissionError, match="disabled"):
        preview = await bridge.preview("user-1", "2026-12-01")
        await bridge.sync("user-1", "2026-12-01", approval_token=preview["approval_token"], approved=True)


def test_normalizer_rejects_missing_stable_id_and_nutrients():
    with pytest.raises(ValueError, match="stable"):
        normalize_diary_item({"food": {"name": "Banana"}})
    with pytest.raises(ValueError, match="calories"):
        normalize_diary_item({
            "id": "x", "food": {"name": "Banana"},
            "nutritional_contents": {"protein": 1, "carbohydrates": 2, "fat": 3},
        })

def test_normalizer_converts_energy_kilojoules_to_kilocalories():
    entry = normalize_diary_item({
        "id": "mfp-kj", "food": {"name": "Test food"},
        "nutritional_contents": {
            "calories": {"value": 418.4, "unit": "kilojoules"},
            "carbohydrates": {"value": 10, "unit": "grams"},
            "protein": {"value": 5, "unit": "grams"},
            "fat": {"value": 2, "unit": "grams"},
        },
    })
    assert entry["calories"] == pytest.approx(100)
    assert entry["carbs"] == 10


def test_normalizer_rejects_unknown_macro_units():
    with pytest.raises(ValueError, match="carbs"):
        normalize_diary_item({
            "id": "mfp-bad-unit", "food": {"name": "Test food"},
            "nutritional_contents": {
                "calories": 100, "carbohydrates": {"value": 10, "unit": "ounces"},
                "protein": 5, "fat": 2,
            },
        })

@pytest.mark.asyncio
async def test_sync_marks_provider_exception_uncertain_and_keeps_ledger():
    class FailingGarmin(FakeGarmin):
        async def quick_add_nutrition_food(self, principal, **kwargs):
            self.writes.append(kwargs)
            raise TimeoutError("simulated timeout after request")

    vault, mfp, garmin = FakeVault(), FakeMFP(), FailingGarmin()
    vault.enabled = True
    bridge = NutritionBridgeService(vault, mfp, garmin)
    preview = await bridge.preview("user-1", "2026-12-01")
    result = await bridge.sync("user-1", "2026-12-01", approval_token=preview["approval_token"], approved=True)
    assert result["uncertain_count"] == 1
    assert vault.records["mfp-1"]["status"] == "uncertain"
    assert result["results"][0]["status"] == "uncertain"

@pytest.mark.asyncio
async def test_sync_rejects_stale_preview_if_diary_changes():
    class MutableMFP(FakeMFP):
        def __init__(self):
            self.changed = False

        async def get_diary(self, principal, day, types):
            data = await super().get_diary(principal, day, types)
            if self.changed:
                data["items"][0]["nutritional_contents"]["calories"]["value"] = 999
            return data

    vault, mfp, garmin = FakeVault(), MutableMFP(), FakeGarmin()
    vault.enabled = True
    bridge = NutritionBridgeService(vault, mfp, garmin)
    preview = await bridge.preview("user-1", "2026-12-01")
    mfp.changed = True
    with pytest.raises(PermissionError, match="diary changed"):
        await bridge.sync(
            "user-1", "2026-12-01",
            approval_token=preview["approval_token"], approved=True,
        )
    assert garmin.writes == []

def test_normalizer_rejects_zero_nutrition_entry():
    with pytest.raises(ValueError, match="non-zero"):
        normalize_diary_item({
            "id": "empty", "food": {"name": "Empty item"},
            "nutritional_contents": {
                "calories": 0, "carbohydrates": 0, "protein": 0, "fat": 0,
            },
        })


def test_normalizer_rejects_values_above_provider_safety_limit():
    with pytest.raises(ValueError, match="safe transfer limit"):
        normalize_diary_item({
            "id": "oversized", "food": {"name": "Invalid item"},
            "nutritional_contents": {
                "calories": 100001, "carbohydrates": 1, "protein": 1, "fat": 1,
            },
        })

@pytest.mark.asyncio
async def test_preview_flags_matching_existing_garmin_entry_even_without_log_id():
    class ExistingFoodGarmin(FakeGarmin):
        async def read_data(self, principal, method, day):
            return {"raw": {"foodLogItems": [{
                "foodName": "Banana", "calories": "105", "carbs": "27",
                "protein": "1.3", "fat": "0.4",
            }]}}

    result = await NutritionBridgeService(
        FakeVault(), FakeMFP(), ExistingFoodGarmin(),
    ).preview("user-1", "2026-12-01")
    assert result["entries"][0]["status"] == "possible_existing_duplicate"

@pytest.mark.asyncio
async def test_sync_rejects_if_garmin_duplicate_state_changes_after_preview():
    class MutableGarmin(FakeGarmin):
        def __init__(self):
            super().__init__()
            self.food_added_elsewhere = False

        async def read_data(self, principal, method, day):
            if self.food_added_elsewhere:
                return {"raw": {"foodLogItems": [{
                    "foodName": "Banana", "calories": "105", "carbs": "27",
                    "protein": "1.3", "fat": "0.4",
                }]}}
            return {"raw": {"foodLogItems": []}}

    vault, mfp, garmin = FakeVault(), FakeMFP(), MutableGarmin()
    vault.enabled = True
    bridge = NutritionBridgeService(vault, mfp, garmin)
    preview = await bridge.preview("user-1", "2026-12-01")
    garmin.food_added_elsewhere = True
    with pytest.raises(PermissionError, match="diary changed"):
        await bridge.sync(
            "user-1", "2026-12-01",
            approval_token=preview["approval_token"], approved=True,
        )
    assert garmin.writes == []


@pytest.mark.asyncio
async def test_preview_requires_exact_iso_calendar_date():
    bridge = NutritionBridgeService(FakeVault(), FakeMFP(), FakeGarmin())
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        await bridge.preview("user-1", "20261201")


def test_normalizer_accepts_native_mfp_energy_field_and_gram_units():
    entry = normalize_diary_item({
        "id": "mfp-native-shape", "food": {"name": "Oats"},
        "meal_name": "Breakfast",
        "nutritional_contents": {
            "energy": {"unit": "calories", "value": 150.5},
            "carbohydrates": {"unit": "grams", "value": 27.2},
            "protein": {"unit": "grams", "value": 5.1},
            "fat": {"unit": "grams", "value": 2.8},
        },
    })
    assert entry["calories"] == 150.5
    assert entry["carbs"] == 27.2
    assert entry["protein"] == 5.1
    assert entry["fat"] == 2.8
    assert entry["meal_name"] == "Breakfast"
    assert entry["meal_time"] == "08:00:00"


@pytest.mark.asyncio
async def test_sync_records_accepted_unverified_without_claiming_success():
    class UnverifiedGarmin(FakeGarmin):
        async def quick_add_nutrition_food(self, principal, **kwargs):
            self.writes.append(kwargs)
            return {"status": "accepted_unverified", "provider_log_id": None, "verified": False}

    vault, mfp, garmin = FakeVault(), FakeMFP(), UnverifiedGarmin()
    vault.enabled = True
    bridge = NutritionBridgeService(vault, mfp, garmin)
    preview = await bridge.preview("user-1", "2026-12-01")
    result = await bridge.sync(
        "user-1", "2026-12-01",
        approval_token=preview["approval_token"], approved=True,
    )
    assert result["verified_count"] == 0
    assert result["uncertain_count"] == 0
    assert result["accepted_unverified_count"] == 1
    assert vault.records["mfp-1"]["status"] == "accepted_unverified"
    assert vault.records["mfp-1"]["garmin_log_id"] is None


@pytest.mark.asyncio
async def test_preview_approval_token_is_bound_to_principal():
    class MultiUserVault(FakeVault):
        async def require_read(self, principal, provider):
            assert principal in {"user-1", "user-2"}
            assert provider in {"myfitnesspal", "garmin"}

    bridge = NutritionBridgeService(MultiUserVault(), FakeMFP(), FakeGarmin())
    one = await bridge.preview("user-1", "2026-12-01")
    two = await bridge.preview("user-2", "2026-12-01")
    assert one["approval_token"] != two["approval_token"]


@pytest.mark.asyncio
async def test_reconcile_reports_exact_candidate_without_mutating_ledger_or_writing():
    class ExistingFoodGarmin(FakeGarmin):
        async def read_data(self, principal, method, day):
            return {"raw": {"foodLogItems": [{
                "foodName": "Banana", "calories": "105", "carbs": "27",
                "protein": "1.3", "fat": "0.4",
            }]}}

    vault, garmin = FakeVault(), ExistingFoodGarmin()
    vault.records["mfp-1"] = {"status": "uncertain", "date": "2026-12-01"}
    before = dict(vault.records["mfp-1"])
    result = await NutritionBridgeService(vault, FakeMFP(), garmin).reconcile(
        "user-1", "2026-12-01", ["mfp-1"],
    )
    item = result["results"][0]
    assert result["read_only"] is True
    assert result["ledger_modified"] is False
    assert result["provider_writes"] == 0
    assert item["reconciliation_status"] == "garmin_candidate_present"
    assert item["garmin_exact_candidate_count"] == 1
    assert item["ledger_status"] == "uncertain"
    assert vault.records["mfp-1"] == before
    assert garmin.writes == []


@pytest.mark.asyncio
async def test_reconcile_missing_match_is_not_claimed_as_absent_or_safe_to_retry():
    vault, garmin = FakeVault(), FakeGarmin()
    vault.records["mfp-1"] = {"status": "pending", "date": "2026-12-01"}
    result = await NutritionBridgeService(vault, FakeMFP(), garmin).reconcile(
        "user-1", "2026-12-01", ["mfp-1"],
    )
    item = result["results"][0]
    assert item["reconciliation_status"] == "not_seen_in_garmin_log"
    assert "not proof" in item["message"]
    assert vault.records["mfp-1"]["status"] == "pending"
    assert garmin.writes == []


@pytest.mark.asyncio
async def test_reconcile_reports_multiple_candidates_and_unknown_source_ids():
    class DuplicateGarmin(FakeGarmin):
        async def read_data(self, principal, method, day):
            entry = {
                "foodName": "Banana", "calories": "105", "carbs": "27",
                "protein": "1.3", "fat": "0.4",
            }
            return {"raw": {"foodLogItems": [entry, dict(entry)]}}

    bridge = NutritionBridgeService(FakeVault(), FakeMFP(), DuplicateGarmin())
    result = await bridge.reconcile("user-1", "2026-12-01", ["mfp-1", "unknown"])
    assert result["results"][0]["reconciliation_status"] == "multiple_garmin_candidates"
    assert result["results"][0]["garmin_exact_candidate_count"] == 2
    assert result["results"][1]["reconciliation_status"] == "source_entry_not_found"
    assert result["results"][1]["garmin_exact_candidate_count"] is None


@pytest.mark.asyncio
async def test_reconcile_validates_bounded_unique_source_ids():
    bridge = NutritionBridgeService(FakeVault(), FakeMFP(), FakeGarmin())
    with pytest.raises(ValueError, match="between 1 and 50"):
        await bridge.reconcile("user-1", "2026-12-01", [])
    with pytest.raises(ValueError, match="unique"):
        await bridge.reconcile("user-1", "2026-12-01", ["mfp-1", "mfp-1"])
    with pytest.raises(ValueError, match="at most 256"):
        await bridge.reconcile("user-1", "2026-12-01", ["x" * 257])


@pytest.mark.asyncio
async def test_preview_fails_closed_when_garmin_food_log_is_missing_or_malformed():
    class MissingLogGarmin(FakeGarmin):
        async def read_data(self, principal, method, day):
            return {"raw": None}

    bridge = NutritionBridgeService(FakeVault(), FakeMFP(), MissingLogGarmin())
    with pytest.raises(RuntimeError, match="empty or malformed"):
        await bridge.preview("user-1", "2026-12-01")


@pytest.mark.asyncio
async def test_reconcile_fails_closed_when_garmin_food_log_shape_is_unknown():
    class UnknownLogGarmin(FakeGarmin):
        async def read_data(self, principal, method, day):
            return {"raw": {"unexpected": []}}

    vault, garmin = FakeVault(), UnknownLogGarmin()
    vault.records["mfp-1"] = {"status": "uncertain"}
    before = dict(vault.records["mfp-1"])
    bridge = NutritionBridgeService(vault, FakeMFP(), garmin)
    with pytest.raises(RuntimeError, match="empty or malformed"):
        await bridge.reconcile("user-1", "2026-12-01", ["mfp-1"])
    assert vault.records["mfp-1"] == before
    assert garmin.writes == []
