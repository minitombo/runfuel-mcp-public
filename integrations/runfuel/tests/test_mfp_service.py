import pytest

from runfuel.providers.myfitnesspal.service import MyFitnessPalService


class FakeVault:
    async def require_read(self, principal, provider):
        assert principal == "user-a"
        assert provider == "myfitnesspal"

    async def run_write(self, principal, provider, operation, key, approved, action):
        assert principal == "user-a"
        assert provider == "myfitnesspal"
        assert operation in {"add_food", "replace_food", "delete_food", "create_exercise", "quick_add", "log_saved_recipe"}
        assert approved is True
        assert len(key) >= 8
        return await action()


class FakeMFPClient:
    def __init__(self, *, include_new_id=True, fail_delete=False):
        self.entries = [{"id": "old-entry", "name": "Old food"}]
        self.include_new_id = include_new_id
        self.fail_delete = fail_delete
        self.deleted = []

    async def get_diary(self, day):
        return {"items": [dict(item) for item in self.entries]}

    async def get_saved_recipes(self, *, limit=100):
        return {"items": [{"id": "recipe-1", "name": "Custard Cheesecake"}][:limit]}

    async def get_saved_recipe(self, recipe_id):
        return {"id": recipe_id, "ingredients": [{"raw_text": "Greek yoghurt"}]}

    async def add_food(self, **kwargs):
        if self.include_new_id:
            self.entries.append({"id": "new-entry", "name": "Replacement food"})
            return {"items": [{"id": "new-entry"}]}
        self.entries.append({"id": "new-entry", "name": "Replacement food"})
        return {"items": [{}]}

    async def delete_food(self, entry_id):
        self.deleted.append(entry_id)
        if self.fail_delete:
            raise RuntimeError("provider delete failed")
        self.entries = [item for item in self.entries if item["id"] != entry_id]


@pytest.mark.asyncio
async def test_saved_recipe_reads_are_read_permission_gated():
    client = FakeMFPClient()
    service = make_service(client)
    listing = await service.get_saved_recipes("user-a", limit=10)
    detail = await service.get_saved_recipe("user-a", "recipe-1")
    assert listing["items"][0]["id"] == "recipe-1"
    assert detail["ingredients"][0]["raw_text"] == "Greek yoghurt"


@pytest.mark.asyncio
async def test_saved_recipe_preview_divides_batch_nutrition_by_servings():
    class RecipeClient:
        async def get_saved_recipe(self, recipe_id):
            return {
                "id": recipe_id,
                "name": "Protein Cake",
                "servings": 16,
                "nutritional_contents": {
                    "energy": {"unit": "calories", "value": 2976},
                    "protein": 320,
                    "carbohydrates": 240,
                    "fat": 96,
                    "fiber": 64,
                    "sugar": 80,
                },
                "ingredients": [{"raw_text": "Ingredient A"}, {"raw_text": "Ingredient B"}],
            }

    result = await make_service(RecipeClient()).preview_saved_recipe(
        "user-a", "recipe-16", servings_to_log=1.5,
    )
    assert result["nutrition_per_recipe_serving"] == {
        "calories": 186.0, "protein": 20.0, "carbohydrates": 15.0,
        "fat": 6.0, "fiber": 4.0, "sugar": 5.0,
    }
    assert result["nutrition_to_log"] == {
        "calories": 279.0, "protein": 30.0, "carbohydrates": 22.5,
        "fat": 9.0, "fiber": 6.0, "sugar": 7.5,
    }
    assert result["read_only"] is True
    assert len(result["ingredients"]) == 2


@pytest.mark.asyncio
async def test_saved_recipe_preview_handles_kilojoules_and_missing_optional_nutrients():
    class RecipeClient:
        async def get_saved_recipe(self, recipe_id):
            return {
                "id": recipe_id, "name": "Energy Test", "servings": 2,
                "nutritional_contents": {
                    "energy": {"unit": "kJ", "value": 836.8},
                    "protein": 20, "carbohydrates": 30, "fat": 10,
                },
            }

    result = await make_service(RecipeClient()).preview_saved_recipe(
        "user-a", "recipe-kj", servings_to_log=1,
    )
    assert result["nutrition_to_log"]["calories"] == 100.0
    assert result["nutrition_to_log"]["protein"] == 10.0
    assert result["nutrition_to_log"]["fiber"] is None
    assert result["nutrition_to_log"]["sugar"] is None


@pytest.mark.asyncio
async def test_saved_recipe_preview_rejects_invalid_serving_count():
    class RecipeClient:
        async def get_saved_recipe(self, recipe_id):
            raise AssertionError("must validate servings before fetching")

    service = make_service(RecipeClient())
    with pytest.raises(ValueError, match="servings_to_log"):
        await service.preview_saved_recipe("user-a", "recipe-1", servings_to_log=0)


def make_service(client):
    service = MyFitnessPalService(FakeVault())

    async def get_client(principal):
        assert principal == "user-a"
        return client

    service._client = get_client
    return service



@pytest.mark.asyncio
async def test_add_food_verifies_diary_entry_and_marks_result_not_retryable():
    client = FakeMFPClient()
    service = make_service(client)

    result = await service.add_food(
        "user-a", day="2026-12-07", meal_name="Lunch", food_id="food-1",
        servings=1, serving_unit="serving", serving_value=1,
        idempotency_key="add-food-verified-001", approved=True,
    )

    assert result["status"] == "verified"
    assert result["verified"] is True
    assert result["entry_id"] == "new-entry"
    assert result["retry_safe"] is False


@pytest.mark.asyncio
async def test_add_food_without_entry_id_is_accepted_unverified_and_not_retryable():
    client = FakeMFPClient(include_new_id=False)
    service = make_service(client)

    result = await service.add_food(
        "user-a", day="2026-12-07", meal_name="Lunch", food_id="food-1",
        servings=1, serving_unit="serving", serving_value=1,
        idempotency_key="add-food-no-id-001", approved=True,
    )

    assert result["status"] == "accepted_unverified"
    assert result["entry_id"] is None
    assert result["retry_safe"] is False
    assert any(entry["id"] == "new-entry" for entry in client.entries)


@pytest.mark.asyncio
async def test_add_food_readback_failure_is_uncertain_and_not_retryable():
    class ReadbackFailureClient(FakeMFPClient):
        async def get_diary(self, day):
            raise TimeoutError("read-back timed out")

    client = ReadbackFailureClient()
    service = make_service(client)

    result = await service.add_food(
        "user-a", day="2026-12-07", meal_name="Lunch", food_id="food-1",
        servings=1, serving_unit="serving", serving_value=1,
        idempotency_key="add-food-readback-001", approved=True,
    )

    assert result["status"] == "uncertain"
    assert result["entry_id"] == "new-entry"
    assert result["retry_safe"] is False


@pytest.mark.asyncio
async def test_replace_food_adds_and_verifies_before_deleting_original():
    client = FakeMFPClient()
    service = make_service(client)

    result = await service.replace_food(
        "user-a", entry_id="old-entry", day="2026-12-01",
        meal_name="Lunch", food_id="food-2", servings=1,
        serving_unit="serving", serving_value=1,
        idempotency_key="replace-food-001", approved=True,
    )

    assert result["status"] == "verified"
    assert result["replacement_verified"] is True
    assert result["old_entry_removed"] is True
    assert client.deleted == ["old-entry"]
    assert [entry["id"] for entry in client.entries] == ["new-entry"]


@pytest.mark.asyncio
async def test_replace_food_retains_original_when_add_response_has_no_entry_id():
    client = FakeMFPClient(include_new_id=False)
    service = make_service(client)

    result = await service.replace_food(
        "user-a", entry_id="old-entry", day="2026-12-01",
        meal_name="Lunch", food_id="food-2", servings=1,
        serving_unit="serving", serving_value=1,
        idempotency_key="replace-food-002", approved=True,
    )

    assert result["status"] == "accepted_unverified"
    assert result["old_entry_retained"] is True
    assert client.deleted == []
    assert any(entry["id"] == "old-entry" for entry in client.entries)


@pytest.mark.asyncio
async def test_replace_food_reports_partial_result_if_original_delete_fails():
    client = FakeMFPClient(fail_delete=True)
    service = make_service(client)

    result = await service.replace_food(
        "user-a", entry_id="old-entry", day="2026-12-01",
        meal_name="Lunch", food_id="food-2", servings=1,
        serving_unit="serving", serving_value=1,
        idempotency_key="replace-food-003", approved=True,
    )

    assert result["status"] == "partial"
    assert result["replacement_verified"] is True
    assert result["old_entry_retained"] is True
    assert client.deleted == ["old-entry"]
    assert {entry["id"] for entry in client.entries} == {"old-entry", "new-entry"}


@pytest.mark.asyncio
async def test_replace_food_add_timeout_retains_original_and_marks_uncertain():
    class AddTimeoutClient(FakeMFPClient):
        async def add_food(self, **kwargs):
            raise TimeoutError("add timed out")

    client = AddTimeoutClient()
    result = await make_service(client).replace_food(
        "user-a", entry_id="old-entry", day="2026-12-01",
        meal_name="Lunch", food_id="food-2", servings=1,
        serving_unit="serving", serving_value=1,
        idempotency_key="replace-add-timeout-01", approved=True,
    )
    assert result["status"] == "uncertain"
    assert result["retry_safe"] is False
    assert result["old_entry_retained"] is True
    assert client.deleted == []
    assert [item["id"] for item in client.entries] == ["old-entry"]


@pytest.mark.asyncio
async def test_replace_food_delete_timeout_is_verified_when_readback_confirms_removal():
    class DeleteAfterApplyClient(FakeMFPClient):
        async def delete_food(self, entry_id):
            self.deleted.append(entry_id)
            self.entries = [item for item in self.entries if item["id"] != entry_id]
            raise TimeoutError("response lost after delete")

    client = DeleteAfterApplyClient()
    result = await make_service(client).replace_food(
        "user-a", entry_id="old-entry", day="2026-12-01",
        meal_name="Lunch", food_id="food-2", servings=1,
        serving_unit="serving", serving_value=1,
        idempotency_key="replace-delete-applied-01", approved=True,
    )
    assert result["status"] == "verified"
    assert result["old_entry_removed"] is True
    assert result["replacement_verified"] is True


@pytest.mark.asyncio
async def test_delete_food_timeout_is_verified_when_readback_confirms_removal():
    class DeleteAfterApplyClient(FakeMFPClient):
        async def delete_food(self, entry_id):
            self.entries = [item for item in self.entries if item["id"] != entry_id]
            raise TimeoutError("response lost after delete")

    result = await make_service(DeleteAfterApplyClient()).delete_food(
        "user-a", entry_id="old-entry", day="2026-12-01",
        idempotency_key="delete-after-apply-01", approved=True,
    )
    assert result["status"] == "verified"
    assert result["deleted"] is True
    assert result["retry_safe"] is False


@pytest.mark.asyncio
async def test_delete_food_timeout_with_entry_still_present_is_uncertain():
    client = FakeMFPClient(fail_delete=True)
    result = await make_service(client).delete_food(
        "user-a", entry_id="old-entry", day="2026-12-01",
        idempotency_key="delete-still-present-01", approved=True,
    )
    assert result["status"] == "uncertain"
    assert result["deleted"] is False
    assert result["retry_safe"] is False
    assert [item["id"] for item in client.entries] == ["old-entry"]


@pytest.mark.asyncio
async def test_delete_food_readback_failure_is_uncertain():
    class ReadbackFailureClient(FakeMFPClient):
        def __init__(self):
            super().__init__()
            self.read_count = 0
        async def get_diary(self, day):
            self.read_count += 1
            if self.read_count == 1:
                return await super().get_diary(day)
            raise TimeoutError("read-back timed out")

    result = await make_service(ReadbackFailureClient()).delete_food(
        "user-a", entry_id="old-entry", day="2026-12-01",
        idempotency_key="delete-readback-fail-01", approved=True,
    )
    assert result["status"] == "uncertain"
    assert result["retry_safe"] is False


@pytest.mark.asyncio
async def test_replace_food_does_not_add_if_original_entry_is_missing():
    client = FakeMFPClient()
    client.entries = []
    service = make_service(client)

    with pytest.raises(ValueError, match="not found"):
        await service.replace_food(
            "user-a", entry_id="old-entry", day="2026-12-01",
            meal_name="Lunch", food_id="food-2", servings=1,
            serving_unit="serving", serving_value=1,
            idempotency_key="replace-food-004", approved=True,
        )

    assert client.entries == []



@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("day", "meal_name"),
    [
        ("20261201", "Lunch"),
        ("2026-02-30", "Lunch"),
        ("2026-12-01T00:00:00", "Lunch"),
        ("2026-12-01", "Supper"),
        ("2026-12-01", ["Lunch"]),
    ],
)
async def test_add_food_rejects_noncanonical_date_or_unknown_meal_before_provider_write(day, meal_name):
    client = FakeMFPClient()
    service = make_service(client)

    with pytest.raises(ValueError):
        await service.add_food(
            "user-a", day=day, meal_name=meal_name, food_id="food-1",
            servings=1, serving_unit="serving", serving_value=1,
            idempotency_key="add-food-invalid-001", approved=True,
        )

    assert [entry["id"] for entry in client.entries] == ["old-entry"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("day", "meal_name"),
    [
        ("20261201", "Lunch"),
        ("2026-02-30", "Lunch"),
        ("2026-12-01", "Supper"),
    ],
)
async def test_replace_food_rejects_noncanonical_date_or_unknown_meal_before_provider_write(day, meal_name):
    client = FakeMFPClient()
    service = make_service(client)

    with pytest.raises(ValueError):
        await service.replace_food(
            "user-a", entry_id="old-entry", day=day, meal_name=meal_name,
            food_id="food-2", servings=1, serving_unit="serving", serving_value=1,
            idempotency_key="replace-food-invalid-001", approved=True,
        )

    assert [entry["id"] for entry in client.entries] == ["old-entry"]
    assert client.deleted == []


@pytest.mark.asyncio
async def test_delete_food_rejects_noncanonical_date_before_provider_write():
    client = FakeMFPClient()
    service = make_service(client)

    with pytest.raises(ValueError):
        await service.delete_food(
            "user-a", entry_id="old-entry", day="20261201",
            idempotency_key="delete-food-invalid-001", approved=True,
        )

    assert [entry["id"] for entry in client.entries] == ["old-entry"]
    assert client.deleted == []

@pytest.mark.asyncio
async def test_create_exercise_reports_accepted_but_unverified():
    class ExerciseClient:
        async def create_exercise(self, **kwargs):
            return {"items": [{"id": "custom-exercise-1"}]}

    service = make_service(ExerciseClient())
    result = await service.create_exercise(
        "user-a", description="Easy spin", exercise_type="cardio", mets=5.0,
        idempotency_key="create-exercise-001", approved=True,
    )

    assert result["status"] == "accepted_unverified"
    assert result["verified"] is False
    assert result["provider_response"]["items"][0]["id"] == "custom-exercise-1"
    assert "no independent custom-exercise readback endpoint" in result["message"]


@pytest.mark.asyncio
async def test_log_saved_recipe_scales_and_writes_all_available_macros_including_sugar():
    class RecipeWriteClient:
        def __init__(self):
            self.entries = []
            self.created_food = None
        async def get_saved_recipe(self, recipe_id):
            return {"id": recipe_id, "name": "Custard Yoghurt Cheesecake", "servings": 1,
                    "nutritional_contents": {"energy": {"unit": "calories", "value": 269.871},
                    "protein": 29.63, "carbohydrates": 24.4546, "fat": 6.76,
                    "fiber": 5.42857, "sugar": 8.618}, "ingredients": []}
        async def create_custom_food(self, **kwargs):
            self.created_food = kwargs
            return {"id": "recipe-food-1"}
        async def add_food(self, **kwargs):
            self.entries.append({"id": "recipe-entry-1"})
            return {"items": [{"id": "recipe-entry-1"}]}
        async def get_diary(self, day):
            food = self.created_food or {}
            return {"items": [{
                "id": "recipe-entry-1",
                "nutritional_contents": {
                    "energy": {"unit": "calories", "value": food.get("calories")},
                    "protein": food.get("protein"),
                    "carbohydrates": food.get("carbohydrates"),
                    "fat": food.get("fat"),
                    "fiber": food.get("fiber"),
                    "sugar": food.get("sugar"),
                },
            }]}

    client = RecipeWriteClient()
    service = make_service(client)
    result = await service.log_saved_recipe(
        "user-a", recipe_id="recipe-1", servings_to_log=1.0,
        day="2026-12-07", meal_name="Snacks",
        idempotency_key="recipe-log-test-001", approved=True,
    )
    assert result["status"] == "verified"
    assert client.created_food["description"] == "Custard Yoghurt Cheesecake"
    assert client.created_food["sugar"] == 8.62
    assert client.created_food["fiber"] == 5.43
    assert result["sugar_included"] is True


@pytest.mark.asyncio
async def test_quick_add_creates_private_food_logs_and_verifies_diary_entry():
    class QuickAddClient:
        def __init__(self):
            self.entries = []
            self.created_food = None
        async def create_custom_food(self, **kwargs):
            self.created_food = kwargs
            return {"id": "custom-food-9"}
        async def add_food(self, **kwargs):
            assert kwargs["food_id"] == "custom-food-9"
            self.entries.append({"id": "diary-entry-9", "nutritional_contents": {"energy": {"unit": "calories", "value": 420}, "protein": 35, "carbohydrates": 28, "fat": 16, "fiber": 6, "sugar": 9.5}})
            return {"items": [{"id": "diary-entry-9"}]}
        async def get_diary(self, day):
            return {"items": list(self.entries)}

    client = QuickAddClient()
    service = make_service(client)
    result = await service.quick_add(
        "user-a", day="2026-12-07", meal_name="Lunch",
        name="Photo-estimated chicken salad", calories=420, protein=35,
        carbohydrates=28, fat=16, fiber=6, sugar=9.5,
        idempotency_key="quick-add-photo-001", approved=True,
    )
    assert result["status"] == "verified"
    assert result["entry_id"] == "diary-entry-9"
    assert result["food_id"] == "custom-food-9"
    assert client.created_food["description"] == "Photo-estimated chicken salad"
    assert client.created_food["calories"] == 420
    assert client.created_food["sugar"] == 9.5
    assert result["nutrition_per_serving"]["sugar"] == 9.5


@pytest.mark.asyncio
async def test_quick_add_normalises_kilojoule_diary_readback_to_kcal():
    class KJClient:
        async def create_custom_food(self, **kwargs):
            return {"id": "kj-food"}
        async def add_food(self, **kwargs):
            return {"items": [{"id": "kj-entry"}]}
        async def get_diary(self, day):
            return {"items": [{
                "id": "kj-entry",
                "nutritional_contents": {
                    "energy": {"unit": "kJ", "value": 1757.28},
                    "protein": 35, "carbohydrates": 28, "fat": 16,
                    "fiber": 6, "sugar": 9.5,
                },
            }]}
    result = await make_service(KJClient()).quick_add(
        "user-a", day="2026-12-07", meal_name="Lunch", name="Test meal",
        calories=420, protein=35, carbohydrates=28, fat=16, fiber=6, sugar=9.5,
        idempotency_key="quick-add-kj-001", approved=True,
    )
    assert result["status"] == "verified"
    assert result["nutrition_readback"]["calories"] == pytest.approx(420)


@pytest.mark.asyncio
async def test_saved_recipe_log_normalises_kilojoule_diary_readback_to_kcal():
    class KJRecipeClient:
        async def get_saved_recipe(self, recipe_id):
            return {
                "id": recipe_id, "name": "KJ recipe", "servings": 1,
                "nutritional_contents": {
                    "energy": {"unit": "calories", "value": 420},
                    "protein": 35, "carbohydrates": 28, "fat": 16,
                    "fiber": 6, "sugar": 9.5,
                },
            }
        async def create_custom_food(self, **kwargs):
            return {"id": "kj-recipe-food"}
        async def add_food(self, **kwargs):
            return {"items": [{"id": "kj-recipe-entry"}]}
        async def get_diary(self, day):
            return {"items": [{
                "id": "kj-recipe-entry",
                "nutritional_contents": {
                    "energy": {"unit": "kilojoules", "value": 1757.28},
                    "protein": 35, "carbohydrates": 28, "fat": 16,
                    "fiber": 6, "sugar": 9.5,
                },
            }]}
    result = await make_service(KJRecipeClient()).log_saved_recipe(
        "user-a", recipe_id="kj-recipe", servings_to_log=1,
        day="2026-12-07", meal_name="Lunch",
        idempotency_key="recipe-kj-001", approved=True,
    )
    assert result["status"] == "verified"
    assert result["nutrition_readback"]["calories"] == pytest.approx(420)


@pytest.mark.asyncio
async def test_quick_add_does_not_claim_verified_when_diary_readback_misses_entry():
    class QuickAddClient:
        async def create_custom_food(self, **kwargs):
            return {"id": "custom-food-10"}
        async def add_food(self, **kwargs):
            return {"items": [{"id": "diary-entry-10"}]}
        async def get_diary(self, day):
            return {"items": []}

    result = await make_service(QuickAddClient()).quick_add(
        "user-a", day="2026-12-07", meal_name="Dinner",
        name="Estimated dinner", calories=600, protein=30,
        carbohydrates=55, fat=25, idempotency_key="quick-add-photo-002",
        approved=True,
    )
    assert result["status"] == "accepted_unverified"
    assert result["verified"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("day", "meal_name"),
    [("2026-02-30", "Snacks"), ("2026-12-07T00:00:00", "Snacks"),
     ("2026-12-07", "Supper")],
)
async def test_saved_recipe_log_rejects_invalid_date_or_meal_before_creating_food(day, meal_name):
    class RecipeWriteClient:
        def __init__(self):
            self.created_food = False
        async def get_saved_recipe(self, recipe_id):
            return {
                "id": recipe_id, "name": "Test recipe", "servings": 1,
                "nutritional_contents": {
                    "energy": {"unit": "calories", "value": 100},
                    "protein": 10, "carbohydrates": 10, "fat": 2,
                },
            }
        async def create_custom_food(self, **kwargs):
            self.created_food = True
            return {"id": "should-not-exist"}
    client = RecipeWriteClient()
    service = make_service(client)
    with pytest.raises(ValueError):
        await service.log_saved_recipe(
            "user-a", recipe_id="recipe-1", servings_to_log=1,
            day=day, meal_name=meal_name,
            idempotency_key="invalid-recipe-log-01", approved=True,
        )
    assert client.created_food is False


@pytest.mark.asyncio
async def test_saved_recipe_log_scales_requested_servings_including_sugar():
    class RecipeWriteClient:
        def __init__(self):
            self.created_food = None
            self.entries = []
        async def get_saved_recipe(self, recipe_id):
            return {
                "id": recipe_id, "name": "Batch recipe", "servings": 4,
                "nutritional_contents": {
                    "energy": {"unit": "calories", "value": 800},
                    "protein": 80, "carbohydrates": 120, "fat": 40,
                    "fiber": 20, "sugar": 32,
                },
            }
        async def create_custom_food(self, **kwargs):
            self.created_food = kwargs
            return {"id": "scaled-food"}
        async def add_food(self, **kwargs):
            self.entries.append({"id": "scaled-entry"})
            return {"items": [{"id": "scaled-entry"}]}
        async def get_diary(self, day):
            food = self.created_food or {}
            return {"items": [{
                "id": "scaled-entry",
                "nutritional_contents": {
                    "energy": {"unit": "calories", "value": food.get("calories")},
                    "protein": food.get("protein"),
                    "carbohydrates": food.get("carbohydrates"),
                    "fat": food.get("fat"),
                    "fiber": food.get("fiber"),
                    "sugar": food.get("sugar"),
                },
            }]}
    client = RecipeWriteClient()
    result = await make_service(client).log_saved_recipe(
        "user-a", recipe_id="batch-1", servings_to_log=2.5,
        day="2026-12-07", meal_name="Lunch",
        idempotency_key="scaled-recipe-log-01", approved=True,
    )
    assert result["status"] == "verified"
    assert client.created_food["calories"] == 500
    assert client.created_food["protein"] == 50
    assert client.created_food["carbohydrates"] == 75
    assert client.created_food["fat"] == 25
    assert client.created_food["fiber"] == 12.5
    assert client.created_food["sugar"] == 20
    assert result["servings_logged"] == 2.5
    assert result["sugar_verified"] is True
    assert result["nutrition_readback"]["sugar"] == 20


@pytest.mark.asyncio
async def test_saved_recipe_log_reports_uncertain_after_diary_add_error_without_retrying():
    class RecipeWriteClient:
        async def get_saved_recipe(self, recipe_id):
            return {
                "id": recipe_id, "name": "Test recipe", "servings": 1,
                "nutritional_contents": {
                    "energy": {"unit": "calories", "value": 100},
                    "protein": 10, "carbohydrates": 10, "fat": 2,
                },
            }
        async def create_custom_food(self, **kwargs):
            return {"id": "created-food-1"}
        async def add_food(self, **kwargs):
            raise TimeoutError("provider response timed out")
    result = await make_service(RecipeWriteClient()).log_saved_recipe(
        "user-a", recipe_id="recipe-uncertain", servings_to_log=1,
        day="2026-12-07", meal_name="Snacks",
        idempotency_key="uncertain-recipe-01", approved=True,
    )
    assert result["status"] == "uncertain"
    assert result["food_id"] == "created-food-1"
    assert result["retry_safe"] is False
    assert "do not retry" in result["message"].lower()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("servings", "energy", "protein"),
    [
        (True, 100, 10),
        (0, 100, 10),
        (2, True, 10),
        (2, 100, True),
        (2, 100, float("nan")),
    ],
)
async def test_saved_recipe_preview_rejects_boolean_and_nonfinite_nutrition(servings, energy, protein):
    class RecipeClient:
        async def get_saved_recipe(self, recipe_id):
            return {
                "id": recipe_id, "name": "Malformed recipe", "servings": servings,
                "nutritional_contents": {
                    "energy": {"unit": "calories", "value": energy},
                    "protein": protein, "carbohydrates": 10, "fat": 2,
                },
            }
    with pytest.raises(ValueError):
        await make_service(RecipeClient()).preview_saved_recipe(
            "user-a", "malformed-recipe", servings_to_log=1,
        )


@pytest.mark.asyncio
async def test_saved_recipe_preview_rejects_values_above_custom_food_limit():
    class RecipeClient:
        async def get_saved_recipe(self, recipe_id):
            return {
                "id": recipe_id, "name": "Oversized recipe", "servings": 1,
                "nutritional_contents": {
                    "energy": {"unit": "calories", "value": 12001},
                    "protein": 10, "carbohydrates": 10, "fat": 2,
                },
            }
    with pytest.raises(ValueError, match="10,000 limit"):
        await make_service(RecipeClient()).preview_saved_recipe(
            "user-a", "oversized-recipe", servings_to_log=1,
        )


@pytest.mark.asyncio
async def test_invalid_saved_recipe_preflight_does_not_claim_write_idempotency_key():
    class RecordingVault(FakeVault):
        def __init__(self):
            self.write_calls = 0
        async def run_write(self, principal, provider, operation, key, approved, action):
            self.write_calls += 1
            return await super().run_write(principal, provider, operation, key, approved, action)

    class InvalidRecipeClient:
        async def get_saved_recipe(self, recipe_id):
            return {
                "id": recipe_id, "name": "Invalid recipe", "servings": 1,
                "nutritional_contents": {
                    "energy": {"unit": "calories", "value": True},
                    "protein": 10, "carbohydrates": 10, "fat": 2,
                },
            }

    vault = RecordingVault()
    service = MyFitnessPalService(vault)
    async def get_client(principal):
        return InvalidRecipeClient()
    service._client = get_client

    with pytest.raises(ValueError, match="energy"):
        await service.log_saved_recipe(
            "user-a", recipe_id="invalid-recipe", servings_to_log=1,
            day="2026-12-07", meal_name="Snacks",
            idempotency_key="invalid-preflight-01", approved=True,
        )
    assert vault.write_calls == 0


@pytest.mark.asyncio
async def test_saved_recipe_log_reports_uncertain_if_custom_food_creation_times_out():
    class RecipeWriteClient:
        async def get_saved_recipe(self, recipe_id):
            return {
                "id": recipe_id, "name": "Test recipe", "servings": 1,
                "nutritional_contents": {
                    "energy": {"unit": "calories", "value": 100},
                    "protein": 10, "carbohydrates": 10, "fat": 2,
                },
            }
        async def create_custom_food(self, **kwargs):
            raise TimeoutError("provider response timed out")
    result = await make_service(RecipeWriteClient()).log_saved_recipe(
        "user-a", recipe_id="recipe-food-timeout", servings_to_log=1,
        day="2026-12-07", meal_name="Snacks",
        idempotency_key="food-timeout-01", approved=True,
    )
    assert result["status"] == "uncertain"
    assert result["food_id"] is None
    assert result["retry_safe"] is False


@pytest.mark.asyncio
async def test_saved_recipe_log_reports_uncertain_if_diary_readback_fails():
    class RecipeWriteClient:
        async def get_saved_recipe(self, recipe_id):
            return {
                "id": recipe_id, "name": "Test recipe", "servings": 1,
                "nutritional_contents": {
                    "energy": {"unit": "calories", "value": 100},
                    "protein": 10, "carbohydrates": 10, "fat": 2,
                },
            }
        async def create_custom_food(self, **kwargs):
            return {"id": "food-readback-timeout"}
        async def add_food(self, **kwargs):
            return {"items": [{"id": "entry-readback-timeout"}]}
        async def get_diary(self, day):
            raise TimeoutError("diary read timed out")
    result = await make_service(RecipeWriteClient()).log_saved_recipe(
        "user-a", recipe_id="recipe-readback-timeout", servings_to_log=1,
        day="2026-12-07", meal_name="Snacks",
        idempotency_key="readback-timeout-01", approved=True,
    )
    assert result["status"] == "uncertain"
    assert result["food_id"] == "food-readback-timeout"
    assert result["entry_id"] == "entry-readback-timeout"
    assert result["retry_safe"] is False


@pytest.mark.asyncio
async def test_saved_recipe_log_does_not_report_success_when_diary_nutrition_differs():
    class RecipeWriteClient:
        async def get_saved_recipe(self, recipe_id):
            return {
                "id": recipe_id, "name": "Nutrition mismatch test", "servings": 1,
                "nutritional_contents": {
                    "energy": {"unit": "calories", "value": 100},
                    "protein": 10, "carbohydrates": 10, "fat": 2,
                    "fiber": 3, "sugar": 4,
                },
            }
        async def create_custom_food(self, **kwargs):
            return {"id": "mismatch-food"}
        async def add_food(self, **kwargs):
            return {"items": [{"id": "mismatch-entry"}]}
        async def get_diary(self, day):
            return {"items": [{
                "id": "mismatch-entry",
                "nutritional_contents": {
                    "energy": {"unit": "calories", "value": 100},
                    "protein": 10, "carbohydrates": 10, "fat": 2,
                    "fiber": 3, "sugar": 0,
                },
            }]}
    result = await make_service(RecipeWriteClient()).log_saved_recipe(
        "user-a", recipe_id="recipe-mismatch", servings_to_log=1,
        day="2026-12-07", meal_name="Snacks",
        idempotency_key="nutrition-mismatch-01", approved=True,
    )
    assert result["entry_verified"] is True
    assert result["nutrition_verified"] is False
    assert result["verified"] is False
    assert result["status"] == "entry_verified_nutrition_mismatch"
    assert result["sugar_verified"] is False


@pytest.mark.asyncio
async def test_meal_preview_aggregates_exact_quantity_nutrition_and_scales_servings():
    class EmptyClient:
        pass
    result = await make_service(EmptyClient()).preview_meal(
        "user-a", name="Chicken rice bowl", servings=2, servings_to_log=1.5,
        ingredients=[
            {"name": "Chicken breast", "quantity": 200, "unit": "g",
             "source": "mfp_catalogue", "food_id": "food-chicken",
             "nutrition": {"calories": 330, "protein": 62, "carbohydrates": 0,
                           "fat": 7.2, "fiber": 0, "sugar": 0}},
            {"name": "Cooked rice", "quantity": 300, "unit": "g",
             "source": "food_label",
             "nutrition": {"calories": 390, "protein": 7.2, "carbohydrates": 84,
                           "fat": 0.9, "fiber": 1.2, "sugar": 0.3}},
        ],
    )
    assert result["nutrition_batch"] == {
        "calories": 720, "protein": 69.2, "carbohydrates": 84,
        "fat": 8.1, "fiber": 1.2, "sugar": 0.3,
    }
    assert result["nutrition_per_serving"] == {
        "calories": 360, "protein": 34.6, "carbohydrates": 42,
        "fat": 4.05, "fiber": 0.6, "sugar": 0.15,
    }
    assert result["nutrition_to_log"] == {
        "calories": 540, "protein": 51.9, "carbohydrates": 63,
        "fat": 6.07, "fiber": 0.9, "sugar": 0.22,
    }
    assert result["read_only"] is True
    assert result["estimated_fields"] is False


@pytest.mark.asyncio
async def test_meal_preview_keeps_unknown_optional_nutrients_unknown():
    class EmptyClient:
        pass
    result = await make_service(EmptyClient()).preview_meal(
        "user-a", name="Simple meal", ingredients=[
            {"name": "Oats", "quantity": 50, "unit": "g", "source": "estimated",
             "nutrition": {"calories": 190, "protein": 6.5, "carbohydrates": 32,
                           "fat": 3.5, "fiber": 5, "sugar": None}},
            {"name": "Milk", "quantity": 100, "unit": "ml", "source": "food_label",
             "nutrition": {"calories": 60, "protein": 3.3, "carbohydrates": 4.8,
                           "fat": 3.2, "fiber": None, "sugar": 4.8}},
        ],
    )
    assert result["nutrition_to_log"]["fiber"] is None
    assert result["nutrition_to_log"]["sugar"] is None
    assert result["estimated_fields"] is True


@pytest.mark.asyncio
async def test_meal_preview_rejects_catalogue_item_without_food_id_and_bad_values():
    class EmptyClient:
        pass
    with pytest.raises(ValueError, match="food_id"):
        await make_service(EmptyClient()).preview_meal(
            "user-a", name="Bad meal", ingredients=[{
                "name": "Chicken", "quantity": 100, "unit": "g",
                "source": "mfp_catalogue",
                "nutrition": {"calories": 100, "protein": 20, "carbohydrates": 0, "fat": 2},
            }],
        )
    with pytest.raises(ValueError, match="quantity"):
        await make_service(EmptyClient()).preview_meal(
            "user-a", name="Bad meal", ingredients=[{
                "name": "Chicken", "quantity": -100, "unit": "g",
                "source": "estimated",
                "nutrition": {"calories": 100, "protein": 20, "carbohydrates": 0, "fat": 2},
            }],
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "food_id", "message"),
    [
        ([], None, "nutrition source"),
        ("mfp_catalogue", True, "food_id"),
        ("mfp_catalogue", "   ", "food_id"),
        ("estimated", 123, "food_id"),
    ],
)
async def test_meal_preview_rejects_malformed_source_and_food_ids(source, food_id, message):
    class EmptyClient:
        pass
    ingredient = {
        "name": "Chicken", "quantity": 100, "unit": "g", "source": source,
        "nutrition": {"calories": 100, "protein": 20, "carbohydrates": 0, "fat": 2},
    }
    if food_id is not None:
        ingredient["food_id"] = food_id
    with pytest.raises(ValueError, match=message):
        await make_service(EmptyClient()).preview_meal(
            "user-a", name="Chicken meal", ingredients=[ingredient],
        )


@pytest.mark.asyncio
async def test_meal_preview_accepts_nz_fibre_spelling():
    class EmptyClient:
        pass
    result = await make_service(EmptyClient()).preview_meal(
        "user-a", name="Oats", ingredients=[{
            "name": "Oats", "quantity": 50, "unit": "g", "source": "food_label",
            "nutrition": {"calories": 190, "protein": 6.5, "carbohydrates": 32,
                          "fat": 3.5, "fibre": 5, "sugar": 1},
        }],
    )
    assert result["nutrition_to_log"]["fiber"] == 5


@pytest.mark.asyncio
async def test_meal_preview_rejects_conflicting_fiber_spellings():
    class EmptyClient:
        pass
    with pytest.raises(ValueError, match="conflicting fiber and fibre"):
        await make_service(EmptyClient()).preview_meal(
            "user-a", name="Oats", ingredients=[{
                "name": "Oats", "quantity": 50, "unit": "g", "source": "food_label",
                "nutrition": {"calories": 190, "protein": 6.5, "carbohydrates": 32,
                              "fat": 3.5, "fiber": 5, "fibre": 6, "sugar": 1},
            }],
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("day", "meal_name"),
    [
        ("20261207", "Lunch"),
        ("2026-12-07T00:00:00", "Lunch"),
        ("2026-02-30", "Lunch"),
        ("2026-12-07", "Supper"),
    ],
)
async def test_quick_add_rejects_noncanonical_date_or_unknown_meal_before_write(day, meal_name):
    class NoWriteClient:
        async def create_custom_food(self, **kwargs):
            raise AssertionError("provider write must not run")
    with pytest.raises(ValueError):
        await make_service(NoWriteClient()).quick_add(
            "user-a", day=day, meal_name=meal_name, name="Test meal",
            calories=100, protein=10, carbohydrates=10, fat=2,
            idempotency_key="quick-add-invalid-01", approved=True,
        )


@pytest.mark.asyncio
async def test_quick_add_rejects_invalid_nutrition_before_any_provider_write():
    class NoWriteClient:
        async def create_custom_food(self, **kwargs):
            raise AssertionError("provider write must not run")
    with pytest.raises(ValueError, match="calories must be between"):
        await make_service(NoWriteClient()).quick_add(
            "user-a", day="2026-12-07", meal_name="Lunch", name="Bad meal",
            calories=-1, protein=20, carbohydrates=10, fat=5,
            idempotency_key="quick-add-invalid-001", approved=True,
        )


@pytest.mark.asyncio
async def test_quick_add_custom_food_creation_timeout_is_uncertain():
    class FoodCreateTimeoutClient:
        async def create_custom_food(self, **kwargs):
            raise TimeoutError("food create response timed out")

    result = await make_service(FoodCreateTimeoutClient()).quick_add(
        "user-a", day="2026-12-07", meal_name="Lunch", name="Chicken bowl",
        calories=400, protein=35, carbohydrates=40, fat=10,
        idempotency_key="quick-add-food-timeout-01", approved=True,
    )
    assert result["status"] == "uncertain"
    assert result["food_id"] is None
    assert result["retry_safe"] is False


@pytest.mark.asyncio
async def test_quick_add_diary_add_timeout_is_uncertain_and_not_retryable():
    class DiaryAddTimeoutClient:
        async def create_custom_food(self, **kwargs):
            return {"id": "quick-food-timeout"}
        async def add_food(self, **kwargs):
            raise TimeoutError("diary add response timed out")

    result = await make_service(DiaryAddTimeoutClient()).quick_add(
        "user-a", day="2026-12-07", meal_name="Lunch", name="Chicken bowl",
        calories=400, protein=35, carbohydrates=40, fat=10,
        idempotency_key="quick-add-diary-timeout-01", approved=True,
    )
    assert result["status"] == "uncertain"
    assert result["food_id"] == "quick-food-timeout"
    assert result["entry_id"] is None
    assert result["retry_safe"] is False


@pytest.mark.asyncio
async def test_quick_add_diary_readback_timeout_is_uncertain_and_not_retryable():
    class DiaryReadbackTimeoutClient:
        async def create_custom_food(self, **kwargs):
            return {"id": "quick-food-readback"}
        async def add_food(self, **kwargs):
            return {"items": [{"id": "quick-entry-readback"}]}
        async def get_diary(self, day):
            raise TimeoutError("diary read response timed out")

    result = await make_service(DiaryReadbackTimeoutClient()).quick_add(
        "user-a", day="2026-12-07", meal_name="Lunch", name="Chicken bowl",
        calories=400, protein=35, carbohydrates=40, fat=10,
        idempotency_key="quick-add-readback-timeout-01", approved=True,
    )
    assert result["status"] == "uncertain"
    assert result["food_id"] == "quick-food-readback"
    assert result["entry_id"] == "quick-entry-readback"
    assert result["retry_safe"] is False


@pytest.mark.asyncio
async def test_quick_add_reports_entry_verified_when_mfp_changes_nutrition():
    class MismatchedClient:
        async def create_custom_food(self, **kwargs):
            return {"id": "custom-food-mismatch"}
        async def add_food(self, **kwargs):
            return {"items": [{"id": "diary-entry-mismatch"}]}
        async def get_diary(self, day):
            return {"items": [{
                "id": "diary-entry-mismatch",
                "nutritional_contents": {
                    "energy": {"value": 400}, "protein": 30,
                    "carbohydrates": 25, "fat": 15, "fiber": 5, "sugar": 8,
                },
            }]}

    result = await make_service(MismatchedClient()).quick_add(
        "user-a", day="2026-12-07", meal_name="Lunch", name="Chicken salad",
        calories=420, protein=30, carbohydrates=25, fat=15, fiber=5, sugar=8,
        idempotency_key="quick-add-mismatch-001", approved=True,
    )
    assert result["status"] == "entry_verified_nutrition_mismatch"
    assert result["entry_verified"] is True
    assert result["nutrition_verified"] is False
    assert result["nutrition_checks"]["calories"] is False
    assert result["retry_safe"] is False


@pytest.mark.asyncio
async def test_quick_add_missing_entry_id_is_explicitly_unsafe_to_retry():
    class MissingIdClient:
        async def create_custom_food(self, **kwargs):
            return {"id": "custom-food-no-entry"}
        async def add_food(self, **kwargs):
            return {"items": []}

    result = await make_service(MissingIdClient()).quick_add(
        "user-a", day="2026-12-07", meal_name="Dinner", name="Estimated meal",
        calories=500, protein=25, carbohydrates=45, fat=20,
        idempotency_key="quick-add-no-entry-001", approved=True,
    )
    assert result["status"] == "accepted_unverified"
    assert result["retry_safe"] is False
    assert result["entry_id"] is None
