"""Per-principal MyFitnessPal operations and permission-aware write wrappers."""
from __future__ import annotations

import time

from runfuel.providers.myfitnesspal import native_auth
from runfuel.providers.myfitnesspal.client import MFPClient
from runfuel.security.storage import ProviderVault


def _without_goal_metadata(value):
    if isinstance(value, dict):
        return {key: _without_goal_metadata(child) for key, child in value.items()
                if key not in {"group_id", "groupId"}}
    if isinstance(value, list):
        return [_without_goal_metadata(child) for child in value]
    return value


def _diary_energy_calories(energy):
    """Normalise diary energy to kcal; unknown units stay unverified."""
    if not isinstance(energy, dict):
        return None
    value = energy.get("value")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    import math
    if not math.isfinite(float(value)) or value < 0:
        return None
    unit = str(energy.get("unit", "")).strip().lower()
    if unit in {"calorie", "calories", "kcal", "kilocalorie", "kilocalories"}:
        return float(value)
    if unit in {"kj", "kilojoule", "kilojoules"}:
        return float(value) / 4.184
    return None


def _validate_diary_target(day, meal_name=None):
    """Validate a diary date and, when supplied, a supported food meal slot."""
    from datetime import date

    if not isinstance(day, str):
        raise ValueError("day must be an ISO date (YYYY-MM-DD).")
    try:
        parsed_day = date.fromisoformat(day)
    except ValueError:
        raise ValueError("day must be a valid ISO date (YYYY-MM-DD).")
    if parsed_day.isoformat() != day:
        raise ValueError("day must use the exact YYYY-MM-DD format.")
    if meal_name is not None and (not isinstance(meal_name, str) or meal_name not in {"Breakfast", "Lunch", "Dinner", "Snacks"}):
        raise ValueError("meal_name must be Breakfast, Lunch, Dinner or Snacks.")


class MyFitnessPalService:
    def __init__(self, vault: ProviderVault):
        self.vault = vault

    async def connect(self, principal: str, username: str, password: str) -> dict:
        record = await native_auth.login(username, password)
        await self.vault.save_session(principal, "myfitnesspal", record)
        return {"connected": True, "method": "native", "expires_at": record["expires_at"]}

    async def status(self, principal: str) -> dict:
        record = await self.vault.get_session(principal, "myfitnesspal")
        cookie = await self.vault.get_cookie_session(principal) if record is None else None
        return {
            "connected": bool(record or cookie),
            "method": "native" if record else ("cookie" if cookie else None),
            "expires_at": record.get("expires_at") if record else None,
            "expires_in_seconds": max(0, int(record["expires_at"] - time.time())) if record else None,
            "cookie_mode_read_only": bool(cookie and not record),
        }

    async def disconnect(self, principal: str) -> dict:
        await self.vault.delete_session(principal, "myfitnesspal")
        await self.vault.delete_cookie_session(principal)
        return {"connected": False}

    async def _client(self, principal: str) -> MFPClient:
        record = await self.vault.get_session(principal, "myfitnesspal")
        if record is None:
            raise RuntimeError("MyFitnessPal is not connected.")
        if float(record.get("expires_at", 0)) <= time.time() + 60:
            async with self.vault.refresh_lock(principal, "myfitnesspal"):
                # Another request may have renewed the rotating refresh token while
                # this request waited; always reload before attempting a refresh.
                record = await self.vault.get_session(principal, "myfitnesspal")
                if record is None:
                    raise RuntimeError("MyFitnessPal is not connected.")
                if float(record.get("expires_at", 0)) <= time.time() + 60:
                    record = await native_auth.refresh(record)
                    await self.vault.save_session(principal, "myfitnesspal", record)
        return MFPClient(record["access_token"], record["domain_user_id"])

    async def get_diary(self, principal: str, day: str, types: str = "food_entry") -> dict:
        await self.vault.require_read(principal, "myfitnesspal")
        native = await self.vault.get_session(principal, "myfitnesspal")
        if native is None and types == "food_entry":
            from runfuel.providers.myfitnesspal import cookie_auth
            fallback = await cookie_auth.get_diary(self.vault, principal, day)
            if fallback is not None:
                return fallback
        return await (await self._client(principal)).get_diary(day, types)

    async def search_foods(self, principal: str, query: str, limit: int = 20) -> dict:
        await self.vault.require_read(principal, "myfitnesspal")
        return await (await self._client(principal)).search_foods(query, limit=limit)

    async def get_food(self, principal: str, food_id: str) -> dict:
        await self.vault.require_read(principal, "myfitnesspal")
        return await (await self._client(principal)).get_food(food_id)

    async def get_saved_recipes(self, principal: str, limit: int = 100) -> dict:
        await self.vault.require_read(principal, "myfitnesspal")
        return await (await self._client(principal)).get_saved_recipes(limit=limit)

    async def get_saved_recipe(self, principal: str, recipe_id: str) -> dict:
        await self.vault.require_read(principal, "myfitnesspal")
        return await (await self._client(principal)).get_saved_recipe(recipe_id)

    async def preview_saved_recipe(self, principal: str, recipe_id: str,
                                   servings_to_log: float = 1.0) -> dict:
        """Calculate a read-only diary-ready nutrition preview from a saved recipe.

        MyFitnessPal's recipe nutritional_contents represent the whole batch;
        divide by the recipe's declared serving count, then multiply by the
        requested servings. Ingredient ordering is intentionally irrelevant.
        """
        import math

        def finite_nonnegative(value, field):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"Saved recipe has invalid {field} nutrition.")
            number = float(value)
            if not math.isfinite(number) or number < 0:
                raise ValueError(f"Saved recipe has invalid {field} nutrition.")
            return number

        if isinstance(servings_to_log, bool) or not isinstance(servings_to_log, (int, float)):
            raise ValueError("servings_to_log must be a positive number.")
        servings_to_log = float(servings_to_log)
        if not math.isfinite(servings_to_log) or not 0 < servings_to_log <= 100:
            raise ValueError("servings_to_log must be greater than 0 and no more than 100.")
        if not isinstance(recipe_id, str) or not recipe_id.strip():
            raise ValueError("recipe_id is required.")

        await self.vault.require_read(principal, "myfitnesspal")
        recipe = await (await self._client(principal)).get_saved_recipe(recipe_id)
        try:
            raw_servings = recipe["servings"]
            contents = recipe["nutritional_contents"]
        except (KeyError, TypeError) as exc:
            raise ValueError("Saved recipe is missing its serving count or nutrition data.") from exc
        batch_servings = finite_nonnegative(raw_servings, "serving count")
        if batch_servings <= 0 or not isinstance(contents, dict):
            raise ValueError("Saved recipe has invalid serving or nutrition data.")

        energy = contents.get("energy")
        if not isinstance(energy, dict) or "value" not in energy:
            raise ValueError("Saved recipe has no usable energy value.")
        energy_unit = str(energy.get("unit", "")).strip().lower()
        energy_value = finite_nonnegative(energy["value"], "energy")
        if energy_unit in {"calorie", "calories", "kcal", "kilocalorie", "kilocalories"}:
            calories = energy_value
        elif energy_unit in {"kj", "kilojoule", "kilojoules"}:
            calories = energy_value / 4.184
        else:
            raise ValueError(f"Unsupported MyFitnessPal energy unit: {energy_unit or 'missing'}.")

        per_batch = {
            "calories": calories,
            "protein": contents.get("protein"),
            "carbohydrates": contents.get("carbohydrates"),
            "fat": contents.get("fat"),
            "fiber": contents.get("fiber"),
            "sugar": contents.get("sugar"),
        }
        per_serving = {}
        for key, value in per_batch.items():
            if value is None:
                per_serving[key] = None
                continue
            number = finite_nonnegative(value, key)
            per_serving[key] = round(number / batch_servings, 2)
        to_log = {
            key: (round(value * servings_to_log, 2) if value is not None else None)
            for key, value in per_serving.items()
        }
        # MFP's custom-food endpoint accepts nutrient values only up to 10,000.
        # Fail in preview, before any write could create an orphaned food.
        for key, value in to_log.items():
            if value is not None and value > 10000:
                raise ValueError(f"Requested servings produce {key} above MyFitnessPal's 10,000 limit.")
        return {
            "recipe_id": str(recipe.get("id", recipe_id)),
            "name": recipe.get("name", ""),
            "recipe_servings": batch_servings,
            "servings_to_log": servings_to_log,
            "nutrition_per_recipe_serving": per_serving,
            "nutrition_to_log": to_log,
            "ingredients": recipe.get("ingredients", []),
            "read_only": True,
            "message": "Preview only. No MyFitnessPal diary or recipe data was changed.",
        }

    async def get_goals(self, principal: str) -> dict:
        await self.vault.require_read(principal, "myfitnesspal")
        return await (await self._client(principal)).get_goals()

    async def get_weight(self, principal: str, start_date: str | None = None,
                         end_date: str | None = None) -> dict:
        await self.vault.require_read(principal, "myfitnesspal")
        return await (await self._client(principal)).get_weight(start_date=start_date, end_date=end_date)

    async def get_water(self, principal: str, day: str) -> dict:
        await self.vault.require_read(principal, "myfitnesspal")
        return await (await self._client(principal)).get_water(day)

    async def log_saved_recipe(self, principal: str, *, recipe_id: str, servings_to_log: float,
                              day: str, meal_name: str, idempotency_key: str,
                              approved: bool) -> dict:
        """Log a saved MFP recipe as one custom food, including available sugar, then verify it."""
        # Validate and calculate the read-only recipe snapshot before claiming
        # the write idempotency key. A malformed recipe must not leave a
        # permanent "pending" marker that blocks a corrected attempt.
        from datetime import date as date_type
        if not isinstance(day, str):
            raise ValueError("day must be an ISO date in YYYY-MM-DD format.")
        try:
            parsed_day = date_type.fromisoformat(day)
        except ValueError as exc:
            raise ValueError("day must be a valid ISO date in YYYY-MM-DD format.") from exc
        if parsed_day.isoformat() != day:
            raise ValueError("day must use the exact YYYY-MM-DD format.")
        if not isinstance(meal_name, str) or meal_name not in {"Breakfast", "Lunch", "Dinner", "Snacks"}:
            raise ValueError("meal_name must be Breakfast, Lunch, Dinner or Snacks.")
        if not isinstance(recipe_id, str) or not recipe_id.strip():
            raise ValueError("recipe_id is required.")
        preview = await self.preview_saved_recipe(principal, recipe_id, servings_to_log)
        nutrition = preview["nutrition_to_log"]
        name = str(preview.get("name") or "").strip()[:120] or "Saved MyFitnessPal recipe"

        async def action():
            client = await self._client(principal)
            try:
                food = await client.create_custom_food(
                    description=name,
                    calories=nutrition["calories"],
                    protein=nutrition["protein"] or 0,
                    carbohydrates=nutrition["carbohydrates"] or 0,
                    fat=nutrition["fat"] or 0,
                    serving_unit="serving", serving_value=1.0,
                    fiber=nutrition.get("fiber"), sugar=nutrition.get("sugar"),
                )
                food_id = str(food["id"])
            except Exception as exc:
                return {
                    "status": "uncertain", "verified": False, "food_id": None,
                    "entry_id": None, "nutrition": nutrition, "retry_safe": False,
                    "error": type(exc).__name__,
                    "message": "MyFitnessPal did not provide a confirmed custom-food ID. The request may have reached the provider; inspect the food/diary history before trying again. Do not retry with a new idempotency key yet.",
                }
            try:
                saved = await client.add_food(
                    day=day, meal_name=meal_name, food_id=food_id, servings=1.0,
                    serving_unit="serving", serving_value=1.0,
                )
            except Exception as exc:
                return {
                    "status": "uncertain", "verified": False, "food_id": food_id,
                    "entry_id": None, "nutrition": nutrition, "retry_safe": False,
                    "error": type(exc).__name__,
                    "message": "The private custom food was created, but the diary-add request did not return normally. It may already be logged. Check the selected date and meal before any retry; do not retry with a new idempotency key.",
                }
            entry_id = (saved.get("items") or [{}])[0].get("id")
            if not entry_id:
                return {"status": "accepted_unverified", "food_id": food_id,
                        "entry_id": None, "nutrition": nutrition, "retry_safe": False,
                        "message": "MyFitnessPal accepted the recipe food/add request without an entry ID. Check the selected date and meal before retrying; do not retry with a new idempotency key."}
            try:
                diary = await client.get_diary(day)
            except Exception as exc:
                return {
                    "status": "uncertain", "verified": False, "food_id": food_id,
                    "entry_id": entry_id, "nutrition": nutrition, "retry_safe": False,
                    "error": type(exc).__name__,
                    "message": "The diary-add request returned an entry ID, but read-back failed. The entry may already exist. Check the diary before any retry; do not retry with a new idempotency key.",
                }
            matched_entry = next(
                (item for item in diary.get("items", [])
                 if str(item.get("id")) == str(entry_id)),
                None,
            )
            entry_verified = matched_entry is not None
            # Confirm both the diary entry and each nutrient that was supplied.
            # An entry-ID match alone must not be reported as a complete success
            # if MyFitnessPal silently drops or changes nutrition fields.
            readback = None
            if entry_verified:
                contents = matched_entry.get("nutritional_contents")
                if isinstance(contents, dict):
                    energy = contents.get("energy")
                    readback = {
                        "calories": _diary_energy_calories(energy),
                        "protein": contents.get("protein"),
                        "carbohydrates": contents.get("carbohydrates"),
                        "fat": contents.get("fat"),
                        "fiber": contents.get("fiber"),
                        "sugar": contents.get("sugar"),
                    }
            nutrition_checks = {}
            for nutrient, expected in nutrition.items():
                if expected is None:
                    nutrition_checks[nutrient] = None
                    continue
                actual = readback.get(nutrient) if isinstance(readback, dict) else None
                try:
                    nutrition_checks[nutrient] = (
                        actual is not None
                        and abs(float(actual) - float(expected)) <= 0.05
                    )
                except (TypeError, ValueError):
                    nutrition_checks[nutrient] = False
            checked_nutrients = [value for value in nutrition_checks.values() if value is not None]
            nutrition_verified = bool(checked_nutrients) and all(checked_nutrients)
            verified = entry_verified and nutrition_verified
            if verified:
                status = "verified"
                message = "Saved recipe diary entry and all supplied nutrition values were confirmed by read-back."
            elif entry_verified:
                status = "entry_verified_nutrition_mismatch"
                message = "The diary entry exists, but one or more nutrition values could not be confirmed. Review the returned nutrition checks; do not retry."
            else:
                status = "accepted_unverified"
                message = "MyFitnessPal accepted the recipe log, but diary read-back did not confirm the entry. Check before retrying."
            return {
                "status": status,
                "verified": verified, "entry_verified": entry_verified,
                "nutrition_verified": nutrition_verified,
                "nutrition_checks": nutrition_checks,
                "recipe_id": recipe_id, "recipe_name": name,
                "servings_logged": servings_to_log, "date": day, "meal": meal_name,
                "food_id": food_id, "entry_id": entry_id, "nutrition": nutrition,
                "retry_safe": False,
                "nutrition_readback": readback,
                "sugar_included": nutrition.get("sugar") is not None,
                "sugar_verified": nutrition_checks.get("sugar"),
                "message": message,
            }
        return await self.vault.run_write(
            principal, "myfitnesspal", "log_saved_recipe", idempotency_key, approved, action,
        )

    async def preview_meal(self, principal: str, *, name: str, ingredients: list,
                           servings: float = 1.0, servings_to_log: float = 1.0) -> dict:
        """Validate and total Claude's meal interpretation for MyFitnessPal; read-only.

        Claude owns image/text interpretation, food selection, quantity estimates,
        and nutrition sourcing. This method does not identify foods or search a
        nutrition database. Each ingredient's nutrition describes the exact
        quantity listed, not per 100g; this method validates and totals those
        supplied values for the requested serving count.
        """
        import math

        await self.vault.require_read(principal, "myfitnesspal")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120:
            raise ValueError("Meal name must contain 1–120 characters.")
        def valid_positive(value, field):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{field} must be a number.")
            value = float(value)
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{field} must be greater than zero and finite.")
            return value
        batch_servings = valid_positive(servings, "servings")
        log_servings = valid_positive(servings_to_log, "servings_to_log")
        if batch_servings > 1000 or log_servings > 100:
            raise ValueError("Serving counts exceed supported limits.")
        if not isinstance(ingredients, list) or not 1 <= len(ingredients) <= 50:
            raise ValueError("Provide between 1 and 50 meal ingredients.")
        totals = {key: 0.0 for key in ("calories", "protein", "carbohydrates", "fat", "fiber", "sugar")}
        prepared = []
        sources = set()
        optional_complete = {"fiber": True, "sugar": True}
        for index, ingredient in enumerate(ingredients):
            if not isinstance(ingredient, dict):
                raise ValueError(f"Ingredient {index + 1} must be an object.")
            ingredient_name = ingredient.get("name")
            unit = ingredient.get("unit")
            if not isinstance(ingredient_name, str) or not ingredient_name.strip() or len(ingredient_name) > 120:
                raise ValueError(f"Ingredient {index + 1} needs a valid name.")
            if not isinstance(unit, str) or not unit.strip() or len(unit) > 32:
                raise ValueError(f"Ingredient {ingredient_name} needs a quantity unit.")
            quantity = valid_positive(ingredient.get("quantity"), f"{ingredient_name} quantity")
            nutrition = ingredient.get("nutrition")
            if not isinstance(nutrition, dict):
                raise ValueError(f"Ingredient {ingredient_name} needs nutrition for its exact quantity.")
            # Accept both international API spelling ("fiber") and NZ/UK
            # spelling ("fibre") from Claude, while keeping MFP's canonical
            # output field as "fiber".
            if "fiber" in nutrition and "fibre" in nutrition and nutrition["fiber"] != nutrition["fibre"]:
                raise ValueError(f"Ingredient {ingredient_name} supplies conflicting fiber and fibre values.")
            normalized_nutrition = dict(nutrition)
            if "fiber" not in normalized_nutrition and "fibre" in normalized_nutrition:
                normalized_nutrition["fiber"] = normalized_nutrition["fibre"]
            item_nutrition = {}
            for key in totals:
                value = normalized_nutrition.get(key)
                if value is None and key in {"fiber", "sugar"}:
                    optional_complete[key] = False
                    item_nutrition[key] = None
                    continue
                if value is None:
                    raise ValueError(f"Ingredient {ingredient_name} is missing {key}.")
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise ValueError(f"Ingredient {ingredient_name} has invalid {key}.")
                value = float(value)
                if not math.isfinite(value) or value < 0 or value > 10000:
                    raise ValueError(f"Ingredient {ingredient_name} has invalid {key}; expected 0–10,000.")
                item_nutrition[key] = value
                totals[key] += value
            source = ingredient.get("source", "estimated")
            if not isinstance(source, str) or source not in {"mfp_catalogue", "food_label", "estimated"}:
                raise ValueError(f"Ingredient {ingredient_name} has an unsupported nutrition source.")
            food_id = ingredient.get("food_id")
            if food_id is not None and (
                not isinstance(food_id, str) or not food_id.strip() or len(food_id) > 128
            ):
                raise ValueError(f"Ingredient {ingredient_name} has an invalid food_id.")
            if source == "mfp_catalogue" and food_id is None:
                raise ValueError(f"Ingredient {ingredient_name} marked as MFP catalogue must include food_id.")
            sources.add(source)
            prepared.append({
                "name": ingredient_name.strip(), "quantity": quantity, "unit": unit.strip(),
                "source": source, "nutrition": item_nutrition,
                "food_id": food_id.strip() if food_id is not None else None,
            })
        for optional_key, complete in optional_complete.items():
            if not complete:
                totals[optional_key] = None
        per_serving = {
            key: (round(value / batch_servings, 2) if value is not None else None)
            for key, value in totals.items()
        }
        to_log = {
            key: (round(value * log_servings, 2) if value is not None else None)
            for key, value in per_serving.items()
        }
        for key, value in to_log.items():
            if value is not None and value > 10000:
                raise ValueError(f"Requested servings produce {key} above MyFitnessPal's 10,000 limit.")
        return {
            "name": name.strip(), "ingredients": prepared,
            "recipe_servings": batch_servings, "servings_to_log": log_servings,
            "nutrition_batch": {key: round(value, 2) if value is not None else None for key, value in totals.items()},
            "nutrition_per_serving": per_serving, "nutrition_to_log": to_log,
            "nutrition_sources": sorted(sources),
            "estimated_fields": any(source == "estimated" for source in sources),
            "read_only": True,
            "message": "Preview only. No MyFitnessPal diary or custom-food data was changed. Ingredient nutrition must describe each listed quantity exactly; estimated values are approximate.",
        }

    async def quick_add(self, principal: str, *, day: str, meal_name: str, name: str,
                        calories: float, protein: float, carbohydrates: float, fat: float,
                        fiber: float | None = None, sugar: float | None = None,
                        idempotency_key: str, approved: bool) -> dict:
        """Log an estimated meal as a private one-serving custom food, then verify it."""
        import math
        from datetime import date

        for field, value in (("calories", calories), ("protein", protein),
                             ("carbohydrates", carbohydrates), ("fat", fat),
                             ("fiber", fiber), ("sugar", sugar)):
            if value is None:
                if field in {"fiber", "sugar"}:
                    continue
                raise ValueError(f"{field} is required.")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{field} must be a number.")
            if not math.isfinite(float(value)) or value < 0 or value > 10000:
                raise ValueError(f"{field} must be between 0 and 10,000.")
        for field, value, limit in (("name", name, 120), ("meal_name", meal_name, 64)):
            if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
                raise ValueError(f"{field} must contain 1–{limit} characters.")
        if not isinstance(day, str):
            raise ValueError("day must be an ISO date (YYYY-MM-DD).")
        try:
            parsed_day = date.fromisoformat(day)
        except ValueError:
            raise ValueError("day must be a valid ISO date (YYYY-MM-DD).")
        if parsed_day.isoformat() != day:
            raise ValueError("day must use the exact YYYY-MM-DD format.")
        if meal_name not in {"Breakfast", "Lunch", "Dinner", "Snacks"}:
            raise ValueError("meal_name must be Breakfast, Lunch, Dinner or Snacks.")
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise ValueError("A non-empty idempotency_key is required.")

        async def action():
            client = await self._client(principal)
            try:
                food = await client.create_custom_food(
                    description=name, calories=calories, protein=protein,
                    carbohydrates=carbohydrates, fat=fat, serving_unit="serving",
                    serving_value=1.0, fiber=fiber, sugar=sugar,
                )
                food_id = str(food["id"])
            except Exception as exc:
                return {
                    "status": "uncertain", "verified": False,
                    "entry_verified": False, "nutrition_verified": False,
                    "retry_safe": False, "food_id": None, "entry_id": None,
                    "error": type(exc).__name__,
                    "message": "The custom-food creation request may have reached MyFitnessPal, but no confirmed food ID was returned. Check your MyFitnessPal foods before retrying; do not use a new idempotency key.",
                }
            try:
                saved = await client.add_food(
                    day=day, meal_name=meal_name, food_id=food_id, servings=1.0,
                    serving_unit="serving", serving_value=1.0,
                )
            except Exception as exc:
                return {
                    "status": "uncertain", "verified": False,
                    "entry_verified": False, "nutrition_verified": False,
                    "retry_safe": False, "food_id": food_id, "entry_id": None,
                    "error": type(exc).__name__,
                    "message": "The private custom food was created, but the diary-add request may already have reached MyFitnessPal. Check the selected date and meal before retrying; do not use a new idempotency key.",
                }
            created = (saved.get("items") or [{}])[0]
            entry_id = created.get("id")
            if not entry_id:
                return {
                    "status": "accepted_unverified", "verified": False,
                    "entry_verified": False, "nutrition_verified": False,
                    "retry_safe": False, "food_id": food_id, "entry_id": None,
                    "message": "MyFitnessPal accepted the food creation/add request without an entry ID. Check the diary before retrying; the private custom food remains in your account.",
                }
            nutrition = {"calories": calories, "protein": protein,
                "carbohydrates": carbohydrates, "fat": fat, "fiber": fiber, "sugar": sugar}
            try:
                diary = await client.get_diary(day)
            except Exception as exc:
                return {
                    "status": "uncertain", "verified": False,
                    "entry_verified": False, "nutrition_verified": False,
                    "retry_safe": False, "food_id": food_id, "entry_id": entry_id,
                    "error": type(exc).__name__,
                    "message": "The diary-add request returned an entry ID, but read-back failed. The meal may already be logged. Check the diary before retrying; do not use a new idempotency key.",
                }
            matched_entry = next(
                (item for item in diary.get("items", []) if str(item.get("id")) == str(entry_id)), None
            )
            entry_verified = matched_entry is not None
            readback = None
            if entry_verified:
                contents = matched_entry.get("nutritional_contents")
                if isinstance(contents, dict):
                    readback = {
                        "calories": _diary_energy_calories(contents.get("energy")),
                        "protein": contents.get("protein"),
                        "carbohydrates": contents.get("carbohydrates"),
                        "fat": contents.get("fat"),
                        "fiber": contents.get("fiber"),
                        "sugar": contents.get("sugar"),
                    }
            nutrition_checks = {}
            for nutrient, expected in nutrition.items():
                if expected is None:
                    nutrition_checks[nutrient] = None
                    continue
                actual = readback.get(nutrient) if isinstance(readback, dict) else None
                try:
                    nutrition_checks[nutrient] = (
                        actual is not None and abs(float(actual) - float(expected)) <= 0.05
                    )
                except (TypeError, ValueError):
                    nutrition_checks[nutrient] = False
            checked = [value for value in nutrition_checks.values() if value is not None]
            nutrition_verified = bool(checked) and all(checked)
            verified = entry_verified and nutrition_verified
            status = ("verified" if verified else
                      "entry_verified_nutrition_mismatch" if entry_verified else
                      "accepted_unverified")
            if verified:
                message = "Estimated meal diary entry and all supplied nutrition values were confirmed by read-back."
            elif entry_verified:
                message = "The diary entry exists, but one or more nutrition values could not be confirmed. Review the returned checks; do not retry."
            else:
                message = "MyFitnessPal accepted the log request, but diary read-back did not confirm it. Check before retrying."
            return {
                "status": status, "verified": verified, "entry_verified": entry_verified,
                "nutrition_verified": nutrition_verified, "nutrition_checks": nutrition_checks,
                "nutrition_readback": readback, "retry_safe": False,
                "food_id": food_id, "entry_id": entry_id,
                "name": name, "meal": meal_name, "date": day,
                "nutrition_per_serving": nutrition, "message": message,
            }
        return await self.vault.run_write(
            principal, "myfitnesspal", "quick_add", idempotency_key, approved, action,
        )

    async def add_food(self, principal: str, *, day: str, meal_name: str, food_id: str,
                       servings: float, serving_unit: str, serving_value: float,
                       idempotency_key: str, approved: bool) -> dict:
        _validate_diary_target(day, meal_name)

        async def action():
            client = await self._client(principal)
            try:
                saved = await client.add_food(
                    day=day, meal_name=meal_name, food_id=food_id, servings=servings,
                    serving_unit=serving_unit, serving_value=serving_value,
                )
            except Exception as exc:
                return {
                    "status": "uncertain", "verified": False, "entry_id": None,
                    "retry_safe": False, "error": type(exc).__name__,
                    "message": "The food-add request did not return normally and may already have reached MyFitnessPal. Inspect the selected diary date before retrying; do not use a new idempotency key.",
                }

            created = (saved.get("items") or [{}])[0]
            entry_id = created.get("id")
            if not entry_id:
                return {
                    "saved": saved, "verified": False, "status": "accepted_unverified",
                    "entry_id": None, "retry_safe": False,
                    "message": "MyFitnessPal accepted the food-add request without returning an entry ID. Check the selected date and meal before retrying; do not use a new idempotency key.",
                }

            try:
                diary = await client.get_diary(day)
            except Exception as exc:
                return {
                    "saved": saved, "verified": False, "status": "uncertain",
                    "entry_id": entry_id, "retry_safe": False, "error": type(exc).__name__,
                    "message": "MyFitnessPal returned an entry ID, but diary read-back failed. The entry may already exist. Check the diary before retrying; do not use a new idempotency key.",
                }

            verified = any(
                str(item.get("id")) == str(entry_id)
                for item in diary.get("items", [])
            )
            return {
                "saved": saved, "verified": verified,
                "status": "verified" if verified else "accepted_unverified",
                "entry_id": entry_id, "retry_safe": False,
                "message": "Food diary entry was confirmed by read-back." if verified else "MyFitnessPal accepted the food entry, but it was not found in the diary read-back. Check the diary before retrying; do not use a new idempotency key.",
            }

        return await self.vault.run_write(
            principal, "myfitnesspal", "add_food", idempotency_key, approved, action,
        )

    async def replace_food(self, principal: str, *, entry_id: str, day: str,
                           meal_name: str, food_id: str, servings: float,
                           serving_unit: str, serving_value: float,
                           idempotency_key: str, approved: bool) -> dict:
        """Add and verify a replacement before attempting to remove the old diary entry."""
        _validate_diary_target(day, meal_name)
        async def action():
            client = await self._client(principal)
            before = await client.get_diary(day)
            if not any(item.get("id") == entry_id for item in before.get("items", [])):
                raise ValueError("Food diary entry was not found for the selected date.")

            try:
                saved = await client.add_food(
                    day=day, meal_name=meal_name, food_id=food_id, servings=servings,
                    serving_unit=serving_unit, serving_value=serving_value,
                )
            except Exception as exc:
                return {
                    "status": "uncertain",
                    "replacement_entry_id": None,
                    "old_entry_retained": True,
                    "retry_safe": False,
                    "error": type(exc).__name__,
                    "message": "The replacement-add request may have reached MyFitnessPal, but no confirmation was returned. The original entry was retained; inspect the diary before retrying.",
                }
            created = (saved.get("items") or [{}])[0]
            replacement_id = created.get("id")
            if not replacement_id:
                return {
                    "status": "accepted_unverified",
                    "replacement_entry_id": None,
                    "old_entry_retained": True,
                    "message": "MyFitnessPal accepted the add request without returning an entry ID; the original entry was retained.",
                    "saved": saved,
                }

            try:
                after_add = await client.get_diary(day)
            except Exception as exc:
                return {
                    "status": "accepted_unverified",
                    "replacement_entry_id": replacement_id,
                    "old_entry_retained": True,
                    "error": type(exc).__name__,
                    "message": "The replacement may have been added, but diary verification failed. The original entry was retained; inspect the diary before retrying.",
                }

            replacement_verified = any(
                item.get("id") == replacement_id for item in after_add.get("items", [])
            )
            if not replacement_verified:
                return {
                    "status": "accepted_unverified",
                    "replacement_entry_id": replacement_id,
                    "old_entry_retained": True,
                    "message": "The replacement entry could not be verified. The original entry was retained.",
                }

            try:
                await client.delete_food(entry_id)
            except Exception as exc:
                try:
                    after_delete = await client.get_diary(day)
                    old_retained = any(item.get("id") == entry_id for item in after_delete.get("items", []))
                except Exception:
                    old_retained = None
                if old_retained is False:
                    return {
                        "status": "verified",
                        "replacement_verified": True,
                        "replacement_entry_id": replacement_id,
                        "old_entry_removed": True,
                        "retry_safe": False,
                        "message": "The delete request returned an error, but read-back confirms the original entry is gone and the replacement is present.",
                    }
                return {
                    "status": "partial" if old_retained is True else "uncertain",
                    "replacement_verified": True,
                    "replacement_entry_id": replacement_id,
                    "old_entry_retained": old_retained,
                    "retry_safe": False,
                    "error": type(exc).__name__,
                    "message": "The replacement was verified, but the original-entry deletion could not be fully confirmed. Inspect the diary before taking further action.",
                }

            try:
                final_diary = await client.get_diary(day)
            except Exception as exc:
                return {
                    "status": "uncertain",
                    "replacement_verified": True,
                    "replacement_entry_id": replacement_id,
                    "old_entry_retained": None,
                    "error": type(exc).__name__,
                    "message": "The replacement was verified before deletion, but the final diary read failed. Inspect the diary before taking further action.",
                }

            old_removed = not any(item.get("id") == entry_id for item in final_diary.get("items", []))
            return {
                "status": "verified" if old_removed else "partial",
                "replacement_verified": True,
                "replacement_entry_id": replacement_id,
                "old_entry_removed": old_removed,
                "message": "Replacement verified and original removed." if old_removed else "Replacement verified, but the original entry is still present.",
            }

        return await self.vault.run_write(
            principal, "myfitnesspal", "replace_food", idempotency_key, approved, action,
        )

    async def delete_food(self, principal: str, *, entry_id: str, day: str,
                          idempotency_key: str, approved: bool) -> dict:
        _validate_diary_target(day)
        async def action():
            client = await self._client(principal)
            before = await client.get_diary(day)
            if not any(item.get("id") == entry_id for item in before.get("items", [])):
                raise ValueError("Food diary entry was not found for the selected date.")
            delete_error = None
            try:
                await client.delete_food(entry_id)
            except Exception as exc:
                # A timeout can occur after the provider has applied the delete.
                # Read back before deciding whether the operation is still uncertain.
                delete_error = type(exc).__name__
            try:
                after = await client.get_diary(day)
            except Exception as exc:
                return {
                    "deleted": False, "verified": False, "status": "uncertain",
                    "entry_id": entry_id, "retry_safe": False,
                    "error": delete_error or type(exc).__name__,
                    "message": "The delete request may have reached MyFitnessPal, but diary read-back failed. Check the selected date before retrying; do not use a new idempotency key.",
                }
            verified = not any(item.get("id") == entry_id for item in after.get("items", []))
            if verified:
                return {
                    "deleted": True, "verified": True, "status": "verified",
                    "entry_id": entry_id, "retry_safe": False,
                    "message": "Food entry removal was confirmed by read-back.",
                }
            return {
                "deleted": False, "verified": False,
                "status": "uncertain" if delete_error else "accepted_unverified",
                "entry_id": entry_id, "retry_safe": False,
                "error": delete_error,
                "message": "The food entry is still present after the delete request. Inspect the diary before retrying; do not use a new idempotency key.",
            }
        return await self.vault.run_write(
            principal, "myfitnesspal", "delete_food", idempotency_key, approved, action,
        )

    async def add_weight(self, principal: str, *, day: str, value: float, unit: str,
                         idempotency_key: str, approved: bool) -> dict:
        async def action():
            client = await self._client(principal)
            saved = await client.add_weight(day=day, value=value, unit=unit)
            readback = await client.get_weight(start_date=day, end_date=day)
            entries = readback.get("items", [])
            verified = any(
                item.get("date") == day
                and abs(float(item.get("value", -1)) - float(value)) < 0.01
                and str(item.get("unit", "")).lower().rstrip("s") == unit.lower().rstrip("s")
                for item in entries
            )
            return {"saved": saved, "verified": verified, "status": "verified" if verified else "accepted_unverified", "readback": entries,
                    "message": "Weight entry was confirmed by read-back." if verified else "MyFitnessPal accepted the weigh-in, but the requested value was not confirmed. Check measurements before retrying."}
        return await self.vault.run_write(
            principal, "myfitnesspal", "add_weight", idempotency_key, approved, action,
        )

    async def add_water(self, principal: str, *, day: str, milliliters: float,
                        idempotency_key: str, approved: bool) -> dict:
        async def action():
            result = await (await self._client(principal)).add_water(day=day, milliliters=milliliters)
            return {**result, "status": "verified", "verified": True,
                    "message": "Water total was confirmed by read-back."}
        return await self.vault.run_write(
            principal, "myfitnesspal", "add_water", idempotency_key, approved, action,
        )

    async def set_water_total(self, principal: str, *, day: str, milliliters: float,
                              idempotency_key: str, approved: bool) -> dict:
        async def action():
            client = await self._client(principal)
            saved = await client.set_water(day=day, milliliters=milliliters)
            readback = await client.get_water(day)
            actual = (readback.get("item") or {}).get("milliliters")
            verified = actual is not None and abs(float(actual) - milliliters) <= 1
            return {"saved": saved, "verified": verified, "status": "verified" if verified else "accepted_unverified", "milliliters": actual,
                    "message": "Water total was confirmed by read-back." if verified else "MyFitnessPal accepted the water update, but the requested total was not confirmed. Check the diary before retrying."}
        return await self.vault.run_write(
            principal, "myfitnesspal", "set_water_total", idempotency_key, approved, action,
        )

    async def update_goals(self, principal: str, *, item: dict,
                           idempotency_key: str, approved: bool) -> dict:
        async def action():
            client = await self._client(principal)
            saved = await client.update_goals(item)
            readback = await client.get_goals()
            actual_items = readback.get("items") if isinstance(readback, dict) else None
            actual = actual_items[0] if isinstance(actual_items, list) and actual_items else None
            expected = _without_goal_metadata(item)
            actual = _without_goal_metadata(actual) if isinstance(actual, dict) else None
            verified = isinstance(actual, dict) and all(
                key in actual and actual[key] == value for key, value in expected.items()
            )
            if not verified:
                raise RuntimeError(
                    "MyFitnessPal accepted the goal update, but the requested goal fields "
                    "did not fully match the first goal item on read-back."
                )
            return {"saved": saved, "verified": True, "readback": readback}
        return await self.vault.run_write(
            principal, "myfitnesspal", "update_goals", idempotency_key, approved, action,
        )

    async def create_exercise(self, principal: str, *, description: str, exercise_type: str,
                              mets: float, idempotency_key: str, approved: bool) -> dict:
        async def action():
            saved = await (await self._client(principal)).create_exercise(
                description=description, exercise_type=exercise_type, mets=mets,
            )
            return {
                "status": "accepted_unverified",
                "verified": False,
                "provider_response": saved,
                "message": (
                    "MyFitnessPal accepted the custom exercise creation request, but this API "
                    "integration has no independent custom-exercise readback endpoint. "
                    "Confirm it appears in MyFitnessPal before relying on it."
                ),
            }
        return await self.vault.run_write(
            principal, "myfitnesspal", "create_exercise", idempotency_key, approved, action,
        )

    async def log_exercise(self, principal: str, *, day: str, exercise_id: str,
                           duration_seconds: int, calories: float, idempotency_key: str,
                           approved: bool) -> dict:
        async def action():
            client = await self._client(principal)
            saved = await client.log_exercise(
                day=day, exercise_id=exercise_id, duration_seconds=duration_seconds, calories=calories,
            )
            diary = await client.get_diary(day, types="exercise_entry")
            entry_id = (saved.get("items") or [{}])[0].get("id")
            verified = any(item.get("id") == entry_id for item in diary.get("items", [])) if entry_id else False
            return {"saved": saved, "verified": verified, "status": "verified" if verified else "accepted_unverified", "entry_id": entry_id,
                    "message": "Exercise entry was confirmed by read-back." if verified else "MyFitnessPal accepted the exercise entry, but it was not found in the diary read-back. Check the diary before retrying."}
        return await self.vault.run_write(
            principal, "myfitnesspal", "log_exercise", idempotency_key, approved, action,
        )

    async def delete_exercise(self, principal: str, *, entry_id: str, day: str,
                              idempotency_key: str, approved: bool) -> dict:
        async def action():
            client = await self._client(principal)
            before = await client.get_diary(day, types="exercise_entry")
            if not any(item.get("id") == entry_id for item in before.get("items", [])):
                raise ValueError("Exercise diary entry was not found for the selected date.")
            await client.delete_exercise(entry_id)
            diary = await client.get_diary(day, types="exercise_entry")
            verified = not any(item.get("id") == entry_id for item in diary.get("items", []))
            return {"deleted": bool(verified), "verified": verified, "status": "verified" if verified else "accepted_unverified", "entry_id": entry_id,
                    "message": "Exercise entry removal was confirmed by read-back." if verified else "MyFitnessPal accepted the delete request, but removal was not confirmed. Check the diary before retrying."}
        return await self.vault.run_write(
            principal, "myfitnesspal", "delete_exercise", idempotency_key, approved, action,
        )
