import httpx
import pytest
import respx

from runfuel.providers.myfitnesspal.client import MFPClient


@pytest.mark.asyncio
@respx.mock
async def test_food_search_uses_native_query_parameters():
    route = respx.get("https://api.myfitnesspal.com/v2/search/nutrition").mock(
        return_value=httpx.Response(200, json={"items": []})
    )
    client = MFPClient("access", "domain-user")
    await client.search_foods("banana", limit=12)
    assert route.called
    assert route.calls[0].request.url.params["q"] == "banana"
    assert route.calls[0].request.url.params["max_items"] == "12"


@pytest.mark.asyncio
@respx.mock
async def test_saved_recipe_list_and_detail_use_native_v2_endpoints():
    listing = respx.get("https://api.myfitnesspal.com/v2/recipes").mock(
        return_value=httpx.Response(200, json={"items": [{"id": "recipe-1", "name": "Custard Cheesecake", "servings": 4}]})
    )
    detail = respx.get("https://api.myfitnesspal.com/v2/recipes/recipe-1").mock(
        return_value=httpx.Response(200, json={"item": {
            "id": "recipe-1", "name": "Custard Cheesecake", "servings": 4,
            "nutritional_contents": {"energy": {"unit": "calories", "value": 1080}, "sugar": 34},
            "ingredients": [{"raw_text": "Greek yoghurt", "food": {"id": "food-1"},
                             "serving_size": {"value": 200, "unit": "g", "nutrition_multiplier": 1}, "servings": 1}],
        }})
    )
    client = MFPClient("access", "domain-user")
    recipes = await client.get_saved_recipes(limit=25)
    recipe = await client.get_saved_recipe("recipe-1")
    assert listing.calls[0].request.url.params["limit"] == "25"
    assert recipes["items"][0]["id"] == "recipe-1"
    assert "ingredients" in detail.calls[0].request.url.params.get_list("fields[]")
    assert recipe["ingredients"][0]["food"]["id"] == "food-1"
    assert recipe["nutritional_contents"]["sugar"] == 34


@pytest.mark.asyncio
@respx.mock
async def test_add_food_uses_documented_nested_food_and_serving_shape():
    route = respx.post("https://api.myfitnesspal.com/v2/diary").mock(
        return_value=httpx.Response(201, json={"items": [{"id": "entry-1"}]})
    )
    client = MFPClient("access", "domain-user")
    await client.add_food(
        day="2026-11-04", meal_name="Breakfast", food_id="food-1",
        servings=1.5, serving_unit="g", serving_value=120,
    )
    body = route.calls[0].request.content.decode()
    assert '"food":{"id":"food-1"}' in body
    assert '"serving_size":{"unit":"g","value":120.0,"nutrition_multiplier":1.0}' in body
    assert '"food_id"' not in body


@pytest.mark.asyncio
@respx.mock
async def test_add_water_reads_then_increments_and_verifies():
    reads = respx.get("https://www.myfitnesspal.com/food/water").mock(
        side_effect=[
            httpx.Response(200, json={"item": {"date": "2026-11-04", "milliliters": 500}}),
            httpx.Response(200, json={"item": {"date": "2026-11-04", "milliliters": 750}}),
        ]
    )
    write = respx.post("https://api.myfitnesspal.com/v2/diary/water").mock(
        return_value=httpx.Response(201, json={"milliliters": 750})
    )
    result = await MFPClient("access", "domain-user").add_water(
        day="2026-11-04", milliliters=250,
    )
    assert reads.call_count == 2
    assert write.calls[0].request.content == b'{"date":"2026-11-04","units":"milliliters","value":750}'
    assert result["verified_milliliters"] == 750


@pytest.mark.asyncio
@respx.mock
async def test_add_water_fails_closed_if_existing_total_is_missing():
    respx.get("https://www.myfitnesspal.com/food/water").mock(
        return_value=httpx.Response(200, json={"item": {"date": "2026-11-04"}})
    )
    with pytest.raises(Exception, match="Current water total is unavailable"):
        await MFPClient("access", "domain-user").add_water(
            day="2026-11-04", milliliters=250,
        )

@pytest.mark.asyncio
@respx.mock
async def test_exercise_diary_uses_exercise_fields():
    route = respx.get("https://api.myfitnesspal.com/v2/diary").mock(
        return_value=httpx.Response(200, json={"items": []})
    )
    await MFPClient("access", "domain-user").get_diary("2026-11-04", "exercise_entry")
    params = route.calls[0].request.url.params
    assert params["types"] == "exercise_entry"
    assert "exercise" in params.get_list("fields[]")
    assert "duration" in params.get_list("fields[]")
    assert "nutritional_contents" not in params.get_list("fields[]")


@pytest.mark.asyncio
@respx.mock
async def test_delete_food_uses_diary_entry_resource():
    route = respx.delete("https://api.myfitnesspal.com/v2/diary/entry-1").mock(
        return_value=httpx.Response(204)
    )
    await MFPClient("access", "domain-user").delete_food("entry-1")
    assert route.called


@pytest.mark.asyncio
@respx.mock
async def test_add_weight_uses_measurement_items_envelope():
    route = respx.post("https://api.myfitnesspal.com/v2/measurements").mock(
        return_value=httpx.Response(201, json={"items": [{"id": "weight-1"}]})
    )
    await MFPClient("access", "domain-user").add_weight(
        day="2026-11-04", value=90.5, unit="kilograms",
    )
    import json
    payload = json.loads(route.calls[0].request.content)
    assert payload == {"items": [{
        "type": "Weight", "value": 90.5, "date": "2026-11-04", "unit": "kilograms",
    }]}


@pytest.mark.asyncio
@respx.mock
async def test_update_goals_strips_read_only_group_ids():
    route = respx.post("https://api.myfitnesspal.com/v2/nutrient-goals").mock(
        return_value=httpx.Response(200, json={"item": {"default_goal": {"energy": {"value": 2200}}}})
    )
    await MFPClient("access", "domain-user").update_goals({
        "valid_from": "2026-11-04",
        "default_goal": {"energy": {"value": 2200}},
        "daily_goals": [{"day_of_week": 1, "group_id": "read-only", "protein": {"value": 150}}],
    })
    import json
    payload = json.loads(route.calls[0].request.content)
    assert payload["item"]["default_goal"]["energy"]["value"] == 2200
    assert "group_id" not in payload["item"]["daily_goals"][0]


@pytest.mark.asyncio
@respx.mock
async def test_create_exercise_uses_items_envelope_and_lowercase_type():
    route = respx.post("https://api.myfitnesspal.com/v2/exercises").mock(
        return_value=httpx.Response(201, json={"items": [{"id": "exercise-1"}]})
    )
    await MFPClient("access", "domain-user").create_exercise(
        description="RunFuel test run", exercise_type="cardio", mets=8.0,
    )
    import json
    payload = json.loads(route.calls[0].request.content)
    assert payload == {"items": [{
        "description": "RunFuel test run", "type": "cardio", "mets": 8.0,
    }]}


@pytest.mark.asyncio
@respx.mock
async def test_log_exercise_uses_required_nested_reference_and_start_time():
    route = respx.post("https://api.myfitnesspal.com/v2/diary/exercises").mock(
        return_value=httpx.Response(201, json={"items": [{"id": "exercise-entry-1"}]})
    )
    await MFPClient("access", "domain-user").log_exercise(
        day="2026-11-04", exercise_id="exercise-1",
        duration_seconds=1800, calories=250,
    )
    import json
    payload = json.loads(route.calls[0].request.content)
    entry = payload["items"][0]
    assert entry["type"] == "exercise_entry"
    assert entry["date"] == "2026-11-04"
    assert entry["exercise"] == {"id": "exercise-1", "version": "exercise-1"}
    assert entry["duration"] == 1800
    assert entry["energy"] == {"unit": "calories", "value": 250.0}
    assert entry["start_time"].endswith("Z")


@pytest.mark.asyncio
@respx.mock
async def test_delete_exercise_uses_exercise_diary_resource():
    route = respx.delete(
        "https://api.myfitnesspal.com/v2/diary/exercises/exercise-entry-1"
    ).mock(return_value=httpx.Response(204))
    await MFPClient("access", "domain-user").delete_exercise("exercise-entry-1")
    assert route.called

@pytest.mark.asyncio
@respx.mock
async def test_food_diary_requests_stable_entry_ids_for_sync_ledger():
    route = respx.get("https://api.myfitnesspal.com/v2/diary").mock(
        return_value=httpx.Response(200, json={"items": [{"id": "entry-123"}]})
    )
    result = await MFPClient("access", "domain-user").get_diary("2026-12-01", "food_entry")
    fields = route.calls[0].request.url.params.get_list("fields[]")
    assert "id" in fields
    assert "food" in fields
    assert result["items"][0]["id"] == "entry-123"


@pytest.mark.asyncio
@respx.mock
async def test_create_custom_food_uses_private_v2_food_payload():
    import json
    route = respx.post("https://api.myfitnesspal.com/v2/foods").mock(
        return_value=httpx.Response(201, json={"items": [{"id": "custom-food-1"}]})
    )
    food = await MFPClient("access", "domain-user").create_custom_food(
        description="Estimated lunch", calories=420, protein=32,
        carbohydrates=45, fat=12, serving_unit="serving", serving_value=1,
        fiber=7, sugar=8.62,
    )
    payload = json.loads(route.calls[0].request.content)
    item = payload["item"]
    assert food["id"] == "custom-food-1"
    assert item["user_id"] == "domain-user"
    assert item["description"] == "Estimated lunch"
    assert item["nutritional_contents"]["energy"] == {"unit": "calories", "value": 420.0}
    assert item["nutritional_contents"]["fiber"] == 7.0
    assert item["nutritional_contents"]["sugar"] == 8.62
    assert "public" not in item
    assert item["serving_sizes"] == [{"value": 1.0, "unit": "serving", "nutrition_multiplier": 1.0}]


@pytest.mark.asyncio
@respx.mock
async def test_recipe_logging_client_flow_preserves_fiber_and_sugar_through_diary():
    import json

    create = respx.post("https://api.myfitnesspal.com/v2/foods").mock(
        return_value=httpx.Response(201, json={"items": [{"id": "recipe-custom-food"}]})
    )
    add = respx.post("https://api.myfitnesspal.com/v2/diary").mock(
        return_value=httpx.Response(201, json={"items": [{"id": "recipe-diary-entry"}]})
    )
    read = respx.get("https://api.myfitnesspal.com/v2/diary").mock(
        return_value=httpx.Response(200, json={"items": [{
            "id": "recipe-diary-entry",
            "nutritional_contents": {
                "energy": {"unit": "calories", "value": 269.87},
                "protein": 29.63, "carbohydrates": 24.45, "fat": 6.76,
                "fiber": 5.43, "sugar": 8.62,
            },
        }]}),
    )

    client = MFPClient("access", "domain-user")
    food = await client.create_custom_food(
        description="Custard Yoghurt Cheesecake",
        calories=269.87, protein=29.63, carbohydrates=24.45, fat=6.76,
        serving_unit="serving", serving_value=1, fiber=5.43, sugar=8.62,
    )
    saved = await client.add_food(
        day="2026-12-07", meal_name="Snacks", food_id=food["id"],
        servings=1, serving_unit="serving", serving_value=1,
    )
    diary = await client.get_diary("2026-12-07")

    food_payload = json.loads(create.calls[0].request.content)["item"]
    diary_payload = json.loads(add.calls[0].request.content)["items"][0]
    assert food["id"] == "recipe-custom-food"
    assert food_payload["nutritional_contents"]["fiber"] == 5.43
    assert food_payload["nutritional_contents"]["sugar"] == 8.62
    assert diary_payload["food"] == {"id": "recipe-custom-food"}
    assert diary_payload["date"] == "2026-12-07"
    assert diary_payload["meal_name"] == "Snacks"
    assert diary_payload["servings"] == 1.0
    assert saved["items"][0]["id"] == "recipe-diary-entry"
    assert read.called
    assert diary["items"][0]["nutritional_contents"]["sugar"] == 8.62
    assert diary["items"][0]["nutritional_contents"]["fiber"] == 5.43
