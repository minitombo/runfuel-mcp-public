"""MyFitnessPal native REST client.

Endpoints and payloads are based on Rift-Walker's mfp-api reference. This API
is unofficial and can change. Mutations are explicit; callers must apply the
RunFuel permission gate, per-user serialization and read-after-write checks.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
import httpx

API_BASE = "https://api.myfitnesspal.com"
WEB_BASE = "https://www.myfitnesspal.com"
CLIENT_HEADER = "mfp-mobile-android-google"


class MFPAPIError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class MFPClient:
    def __init__(self, access_token: str, domain_user_id: str, *, timeout: float = 20.0):
        if not isinstance(access_token, str) or not access_token or len(access_token) > 16384:
            raise ValueError("A valid MyFitnessPal access token is required.")
        if not isinstance(domain_user_id, str) or not domain_user_id or len(domain_user_id) > 256:
            raise ValueError("A valid MyFitnessPal account link is required.")
        self.access_token = access_token
        self.domain_user_id = domain_user_id
        self.timeout = timeout

    @property
    def headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.access_token}", "Accept": "application/json",
            "mfp-user-id": self.domain_user_id, "mfp-client-id": CLIENT_HEADER,
            "User-Agent": "RunFuel/0.1",
        }

    @staticmethod
    def _day(value: str | date | None) -> str:
        if value is None:
            return date.today().isoformat()
        return value.isoformat() if isinstance(value, date) else date.fromisoformat(value).isoformat()

    async def _request(self, method: str, path: str, *, params=None, json=None, web=False) -> dict:
        base = WEB_BASE if web else API_BASE
        try:
            async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=False) as client:
                response = await client.request(method, f"{base}{path}", params=params, json=json, headers=self.headers)
        except httpx.TimeoutException:
            raise MFPAPIError("MyFitnessPal request timed out.") from None
        except httpx.RequestError:
            raise MFPAPIError("Could not connect to MyFitnessPal.") from None
        if response.status_code in (401, 403):
            raise MFPAPIError("MyFitnessPal rejected the session. Reconnect the account.", response.status_code)
        if response.status_code == 429:
            raise MFPAPIError("MyFitnessPal rate-limited the request.", 429)
        if response.status_code >= 500:
            raise MFPAPIError("MyFitnessPal service is temporarily unavailable.", response.status_code)
        if not 200 <= response.status_code < 300:
            raise MFPAPIError(f"MyFitnessPal rejected the {method} {path} request.", response.status_code)
        if response.status_code == 204 or not response.content:
            return {}
        if len(response.content) > 2_000_000:
            raise MFPAPIError("MyFitnessPal response exceeded the 2 MB safety limit.")
        try:
            data = response.json()
        except ValueError:
            raise MFPAPIError("MyFitnessPal returned an unreadable response.") from None
        if not isinstance(data, dict):
            raise MFPAPIError("MyFitnessPal returned an unexpected response format.")
        return data

    async def get_diary(self, day: str | date, types: str = "food_entry") -> dict:
        entry_date = self._day(day)
        if types == "food_entry":
            fields = ["id", "food", "nutritional_contents", "serving_size", "meal_name", "servings"]
        elif types == "exercise_entry":
            fields = ["exercise", "duration", "energy", "sets", "reps_per_set", "weight_per_set"]
        else:
            raise ValueError("Diary types must be food_entry or exercise_entry.")
        params = [("entry_date", entry_date), ("types", types)]
        params.extend(("fields[]", field) for field in fields)
        return await self._request("GET", "/v2/diary", params=params)

    async def search_foods(self, query: str, *, limit: int = 20) -> dict:
        if not isinstance(query, str) or not query.strip() or len(query) > 200:
            raise ValueError("Food search query must contain 1–200 characters.")
        if not 1 <= limit <= 50:
            raise ValueError("limit must be between 1 and 50.")
        return await self._request("GET", "/v2/search/nutrition", params={"q": query.strip(), "scope": "all", "max_items": limit, "resource[]": "foods", "fields[]": ["id", "nutritional_contents", "serving_sizes", "version", "brand_name", "description"]})

    async def get_food(self, food_id: str, version: str | None = None) -> dict:
        params = {"version": version} if version else None
        data = await self._request("GET", f"/v2/foods/{self._safe_id(food_id)}", params=params)
        return data.get("item", data)

    async def get_saved_recipes(self, *, limit: int = 100) -> dict:
        """List the authenticated user's saved MyFitnessPal recipes."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("limit must be between 1 and 100.")
        data = await self._request("GET", "/v2/recipes", params={"limit": limit})
        items = data.get("items")
        if not isinstance(items, list):
            raise MFPAPIError("MyFitnessPal returned an unexpected saved-recipe list.")
        return {"items": items[:limit]}

    async def get_saved_recipe(self, recipe_id: str) -> dict:
        """Fetch one saved recipe, including per-ingredient food and serving data."""
        safe_id = self._safe_id(recipe_id)
        params = [("fields[]", field) for field in
                  ("nutritional_contents", "ingredients", "country_code", "user_id", "version")]
        data = await self._request("GET", f"/v2/recipes/{safe_id}", params=params)
        item = data.get("item", data)
        if not isinstance(item, dict):
            raise MFPAPIError("MyFitnessPal returned an unexpected saved-recipe detail.")
        return item

    async def create_custom_food(self, *, description: str, calories: float, protein: float,
                                 carbohydrates: float, fat: float, serving_unit: str = "serving",
                                 serving_value: float = 1.0, fiber: float | None = None,
                                 sugar: float | None = None, brand_name: str = "Generic") -> dict:
        """Create a private custom food using MFP's native v2 food endpoint."""
        if not isinstance(description, str) or not description.strip() or len(description) > 120:
            raise ValueError("Food description must contain 1–120 characters.")
        values = {"calories": calories, "protein": protein, "carbohydrates": carbohydrates, "fat": fat}
        for name, value in values.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 10000:
                raise ValueError(f"{name} must be a number between 0 and 10,000.")
        for name, value in (("fiber", fiber), ("sugar", sugar)):
            if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 10000):
                raise ValueError(f"{name} must be a number between 0 and 10,000.")
        if not isinstance(serving_unit, str) or not serving_unit.strip() or len(serving_unit) > 64:
            raise ValueError("A valid serving unit is required.")
        if isinstance(serving_value, bool) or not isinstance(serving_value, (int, float)) or not 0 < serving_value <= 100000:
            raise ValueError("serving_value must be greater than 0 and at most 100,000.")
        nutrition = {
            "energy": {"unit": "calories", "value": float(calories)},
            "protein": float(protein), "carbohydrates": float(carbohydrates), "fat": float(fat),
        }
        if fiber is not None:
            nutrition["fiber"] = float(fiber)
        if sugar is not None:
            nutrition["sugar"] = float(sugar)
        unit = serving_unit.strip()
        gram_factors = {"g": 1.0, "gram": 1.0, "grams": 1.0, "kg": 1000.0, "mg": 0.001,
                        "oz": 28.3495, "lb": 453.592}
        if unit.casefold() in gram_factors:
            nutrition["grams"] = float(serving_value) * gram_factors[unit.casefold()]
        item = {
            "user_id": self.domain_user_id,
            "brand_name": (brand_name or "Generic")[:80],
            "description": description.strip(),
            "nutritional_contents": nutrition,
            "serving_sizes": [{
                "value": float(serving_value), "unit": unit,
                "nutrition_multiplier": 1.0,
                **({"gram_weight": float(serving_value) * gram_factors[unit.casefold()]}
                   if unit.casefold() in gram_factors else {}),
            }],
        }
        data = await self._request("POST", "/v2/foods", json={"item": item})
        items = data.get("items") or ([data["item"]] if isinstance(data.get("item"), dict) else [])
        if not items or not items[0].get("id"):
            raise MFPAPIError("MyFitnessPal accepted custom food creation without returning a food ID.")
        return items[0]

    async def add_food(self, *, day, meal_name: str, food_id: str, servings: float,
                       serving_unit: str, serving_value: float, nutrition_multiplier: float = 1.0) -> dict:
        if meal_name not in {"Breakfast", "Lunch", "Dinner", "Snacks"}:
            raise ValueError("meal_name must be Breakfast, Lunch, Dinner or Snacks.")
        if not 0 < servings <= 100 or not 0 < serving_value <= 100000 or not 0 < nutrition_multiplier <= 1000:
            raise ValueError("Food serving quantities are outside supported bounds.")
        if not isinstance(serving_unit, str) or not serving_unit or len(serving_unit) > 64:
            raise ValueError("A valid serving unit is required.")
        payload = {"items": [{
            "type": "food", "date": self._day(day), "meal_name": meal_name,
            "servings": float(servings), "food": {"id": self._safe_id(food_id)},
            "serving_size": {"unit": serving_unit, "value": float(serving_value),
                             "nutrition_multiplier": float(nutrition_multiplier)},
        }]}
        return await self._request("POST", "/v2/diary", json=payload)

    async def delete_food(self, entry_id: str) -> dict:
        return await self._request("DELETE", f"/v2/diary/{self._safe_id(entry_id)}")

    async def get_weight(self, *, start_date: str | None = None, end_date: str | None = None) -> dict:
        data = await self._request("GET", "/v2/measurements", params={"type": "Weight"})
        items = data.get("items", [])
        start = self._day(start_date) if start_date else None
        end = self._day(end_date) if end_date else None
        data["items"] = [
            item for item in items
            if (start is None or str(item.get("date", "")) >= start)
            and (end is None or str(item.get("date", "")) <= end)
        ]
        return data

    async def add_weight(self, *, day, value: float, unit: str = "kilograms") -> dict:
        if not 1 <= value <= 1000:
            raise ValueError("Weight must be between 1 and 1000.")
        if unit not in {"kilograms", "pounds"}:
            raise ValueError("Weight unit must be kilograms or pounds.")
        return await self._request("POST", "/v2/measurements", json={"items": [{
            "type": "Weight", "value": float(value), "date": self._day(day), "unit": unit,
        }]})

    async def get_water(self, day: str | date) -> dict:
        return await self._request("GET", "/food/water", params={"date": self._day(day)}, web=True)

    async def set_water(self, *, day, milliliters: float) -> dict:
        if not 0 <= milliliters <= 20000:
            raise ValueError("Water total must be between 0 and 20,000 ml.")
        # This endpoint REPLACES the day's total; callers should use add_water
        # when they intend to increment existing consumption.
        return await self._request("POST", "/v2/diary/water", json={
            "date": self._day(day), "units": "milliliters", "value": round(milliliters),
        })

    async def add_water(self, *, day, milliliters: float) -> dict:
        if not 0 < milliliters <= 10000:
            raise ValueError("Water addition must be between 1 and 10,000 ml.")
        # Read-modify-write; this must execute under a per-user write lock.
        current = await self.get_water(day)
        item = current.get("item") or {}
        existing = item.get("milliliters")
        if existing is None:
            raise MFPAPIError("Current water total is unavailable; refusing to overwrite it.")
        updated = float(existing) + milliliters
        result = await self.set_water(day=day, milliliters=updated)
        verified = await self.get_water(day)
        actual = (verified.get("item") or {}).get("milliliters")
        if actual is None or abs(float(actual) - updated) > 1:
            raise MFPAPIError("Water update could not be verified after saving.")
        return {"saved": result, "verified_milliliters": actual, "previous_milliliters": existing}

    async def get_goals(self) -> dict:
        return await self._request("GET", "/v2/nutrient-goals")

    async def update_goals(self, item: dict) -> dict:
        if not isinstance(item, dict) or not isinstance(item.get("default_goal"), dict):
            raise ValueError("A complete nutrient-goal item is required.")
        # Group IDs are read metadata and are not accepted on writes.
        clean = dict(item)
        clean["daily_goals"] = [
            {k: v for k, v in goal.items() if k != "group_id"}
            for goal in item.get("daily_goals", [])
        ]
        return await self._request("POST", "/v2/nutrient-goals", json={"item": clean})

    async def create_exercise(self, *, description: str, exercise_type: str = "cardio", mets: float = 8.0) -> dict:
        if not description.strip() or len(description) > 120:
            raise ValueError("Exercise description must contain 1–120 characters.")
        if exercise_type not in {"cardio", "strength"} or not 0.1 <= mets <= 30:
            raise ValueError("Exercise type or MET value is invalid.")
        return await self._request("POST", "/v2/exercises", json={"items": [{
            "description": description.strip(), "type": exercise_type, "mets": float(mets),
        }]})

    async def log_exercise(self, *, day, exercise_id: str, duration_seconds: int,
                           calories: float, start_time: datetime | None = None) -> dict:
        if not 1 <= duration_seconds <= 86400 or not 0 <= calories <= 20000:
            raise ValueError("Exercise duration or calories are outside supported bounds.")
        start = (start_time or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        return await self._request("POST", "/v2/diary/exercises", json={"items": [{
            "type": "exercise_entry", "date": self._day(day),
            "exercise": {"id": self._safe_id(exercise_id), "version": self._safe_id(exercise_id)},
            "duration": int(duration_seconds), "energy": {"unit": "calories", "value": float(calories)},
            "start_time": start,
        }]})

    async def delete_exercise(self, entry_id: str) -> dict:
        return await self._request("DELETE", f"/v2/diary/exercises/{self._safe_id(entry_id)}")

    @staticmethod
    def _safe_id(value: str) -> str:
        if not isinstance(value, (str, int)) or not str(value) or len(str(value)) > 256:
            raise ValueError("Invalid provider record identifier.")
        text = str(value)
        if any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for ch in text):
            raise ValueError("Invalid provider record identifier.")
        return text
