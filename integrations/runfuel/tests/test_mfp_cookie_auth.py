import os
from types import SimpleNamespace

# The OAuth module validates deployment configuration at import time.
os.environ.setdefault("RUNFUEL_BASE_URL", "https://example.test")

from runfuel.providers.myfitnesspal.cookie_auth import normalize_diary


def test_cookie_diary_preserves_matching_raw_diary_entry_ids():
    entry = SimpleNamespace(
        name="Custard Yoghurt Cheesecake, 1 serving",
        totals={"calories": 270, "protein": 29.6, "carbohydrates": 24.5, "fat": 6.8},
    )
    meal = SimpleNamespace(name="Breakfast", entries=[entry])
    record = SimpleNamespace(
        totals={"calories": 270, "protein": 29.6, "carbohydrates": 24.5, "fat": 6.8},
        goals={},
        meals=[meal],
    )

    result = normalize_diary(
        "2026-12-02",
        record,
        [{
            "entry_id": "diary-row-123",
            "meal": "breakfast",
            "name": "Custard Yoghurt Cheesecake, 1 serving",
        }],
    )

    logged = result["meals"][0]["entries"][0]
    assert logged["entry_id"] == "diary-row-123"
    assert logged["name"] == "Custard Yoghurt Cheesecake, 1 serving"
    assert logged["nutrients"]["calories"] == 270


def test_cookie_diary_does_not_guess_entry_id_when_names_do_not_match():
    entry = SimpleNamespace(name="Custard Yoghurt Cheesecake", totals={"calories": 270})
    meal = SimpleNamespace(name="Breakfast", entries=[entry])
    record = SimpleNamespace(totals={}, goals={}, meals=[meal])

    result = normalize_diary(
        "2026-12-02",
        record,
        [{
            "entry_id": "unrelated-row",
            "meal": "Breakfast",
            "name": "Different food",
        }],
    )

    assert "entry_id" not in result["meals"][0]["entries"][0]
