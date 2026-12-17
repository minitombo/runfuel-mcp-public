from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from runfuel import server


@pytest.mark.asyncio
async def test_create_workout_draft_forwards_idempotency_and_approval(monkeypatch):
    service = SimpleNamespace(create_workout_draft=AsyncMock(return_value={
        "draft_id": "mock-draft-id", "upload_status": "draft",
    }))
    monkeypatch.setattr(server, "_services", lambda: (None, None, service))
    monkeypatch.setattr(server, "get_principal", lambda: "test-principal")

    result = await server.garmin_create_workout(
        {
            "name": "Mock easy run",
            "sport": "running",
            "steps": [{
                "name": "Easy",
                "duration_type": "time",
                "duration_value": 600,
            }],
        },
        idempotency_key="mock-draft-key-0001",
        approved=True,
    )

    assert result["valid"] is True
    assert result["draft_id"] == "mock-draft-id"
    service.create_workout_draft.assert_awaited_once()
    args, kwargs = service.create_workout_draft.await_args
    assert args[0] == "test-principal"
    assert kwargs["idempotency_key"] == "mock-draft-key-0001"
    assert kwargs["approved"] is True
