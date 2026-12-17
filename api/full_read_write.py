"""RunFuel adapters for the staged Full Read/Write provider services.

All sessions use the existing RunFuel principal, Upstash database and Fernet
key. MyFitnessPal reuses the existing native token vault and sign-in flow.
"""
from __future__ import annotations

import sys
from pathlib import Path

_INTEGRATION_SRC = Path(__file__).resolve().parents[1] / "integrations" / "runfuel" / "src"
if str(_INTEGRATION_SRC) not in sys.path:
    sys.path.insert(0, str(_INTEGRATION_SRC))

from api import integration_settings, mfp_native_auth, mfp_native_vault, oauth_auth, token_manager
from runfuel.providers.garmin.auth import GarminService
from runfuel.providers.myfitnesspal.client import MFPClient
from runfuel.providers.myfitnesspal.service import MyFitnessPalService
from runfuel.providers.nutrition_bridge import NutritionBridgeService
from runfuel.security.storage import ProviderVault, StorageError, WritePermissionError


_TRAINING_PLAN_STATE_SCRIPT = """
-- TRAINING_PLAN_STATE_V1
if redis.call('EXISTS', KEYS[1]) == 1 then return -1 end
local record_type = redis.call('TYPE', KEYS[2]).ok
local index_type = redis.call('TYPE', KEYS[3]).ok
local registry_type = redis.call('TYPE', KEYS[4]).ok
if (record_type ~= 'none' and record_type ~= 'string')
  or (index_type ~= 'none' and index_type ~= 'string')
  or (registry_type ~= 'none' and registry_type ~= 'set') then
  return -2
end
if ARGV[1] == 'create' and record_type ~= 'none' then return 0 end
if ARGV[1] == 'delete' then
  redis.call('DEL', KEYS[2])
  redis.call('SREM', KEYS[4], KEYS[2])
else
  redis.call('SET', KEYS[2], ARGV[2])
  redis.call('SADD', KEYS[4], KEYS[2])
end
redis.call('SET', KEYS[3], ARGV[3])
redis.call('SADD', KEYS[4], KEYS[3])
return 1
"""


class RunFuelRedisAdapter:
    """Expose the existing RunFuel Upstash REST command function to the extension."""

    async def command(self, *parts):
        return await oauth_auth._redis(list(parts))


class RunFuelProviderVault(ProviderVault):
    """ProviderVault using RunFuel's existing Redis, encryption and permission store."""

    def __init__(self):
        super().__init__(redis=RunFuelRedisAdapter(), cipher=token_manager._fernet())

    async def require_write(self, principal: str, provider: str) -> None:
        from api import request_identity
        request_identity.require_scope("runfuel:write")
        settings = await integration_settings.get_settings(principal)
        if not settings["all_writes_enabled"]:
            raise PermissionError("RunFuel's master write safety switch is disabled.")
        await super().require_write(principal, provider)

    async def get_permissions(self, principal: str, provider: str) -> dict:
        settings = await integration_settings.get_settings(principal)
        enabled = settings["providers"][provider]
        permissions = settings["permissions"][provider]
        if provider == "garmin" and settings["garmin_auth_mode"] != "garmin_connect":
            enabled = False
        # Report effective permissions, not just the provider-local toggle.
        # The nutrition bridge uses this preflight before reserving ledger rows;
        # it must see the global kill switch as OFF before any reservation.
        writes_globally_enabled = settings["all_writes_enabled"]
        return {
            "read_enabled": bool(enabled and permissions["read"]),
            "write_enabled": bool(
                writes_globally_enabled and enabled and permissions["write"]
            ),
        }

    @staticmethod
    def _require_request_principal(principal: str) -> None:
        from api import request_identity
        if request_identity.get_principal() != principal:
            raise PermissionError("Provider settings can only be changed for the authenticated RunFuel principal.")

    async def set_permissions(self, principal: str, provider: str, *,
                              read_enabled: bool, write_enabled: bool) -> dict:
        self._require_request_principal(principal)
        if provider not in ("garmin", "myfitnesspal"):
            raise ValueError("Unknown provider.")
        if not isinstance(read_enabled, bool) or not isinstance(write_enabled, bool):
            raise ValueError("Permission switches must be boolean.")
        if write_enabled and not read_enabled:
            raise ValueError("Write permission requires read permission for verification.")
        # Provider availability is an independent switch; changing permissions
        # must never silently re-enable a provider the user disabled.
        await integration_settings.set_permission(provider, "read", read_enabled)
        await integration_settings.set_permission(provider, "write", write_enabled)
        return {"read_enabled": read_enabled, "write_enabled": write_enabled}

    async def get_nutrition_bridge_enabled(self, principal: str) -> bool:
        return (await integration_settings.get_settings(principal))["mfp_to_garmin_nutrition_sync"]

    async def set_nutrition_bridge_enabled(self, principal: str, enabled: bool) -> bool:
        self._require_request_principal(principal)
        if not isinstance(enabled, bool):
            raise ValueError("Nutrition sync switch must be boolean.")
        await integration_settings.set_nutrition_sync(enabled)
        return enabled


    @staticmethod
    def _plan_id(plan_id: str) -> str:
        import re
        if not isinstance(plan_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{12,128}", plan_id):
            raise ValueError("Invalid training plan identifier.")
        return plan_id

    def _plan_index_key(self, principal: str) -> str:
        return self._key("training-plan-index", "garmin", principal)

    def _plan_record_key(self, principal: str, plan_id: str) -> str:
        import hashlib
        return self._key("training-plan", "garmin", principal) + ":" + hashlib.sha256(
            self._plan_id(plan_id).encode()
        ).hexdigest()

    async def _commit_training_plan_state(
        self, principal: str, plan_id: str, *, action: str,
        record_value: str | None, index_value: str,
    ) -> None:
        """Atomically commit a plan record and its encrypted account index."""
        if action not in {"create", "update", "delete"}:
            raise ValueError("Unknown training-plan storage action.")
        digest = self._principal_hash(principal)
        record_key = self._plan_record_key(principal, plan_id)
        index_key = self._plan_index_key(principal)
        registry_key = f"rf:principal-keys:v1:{digest}"
        result = await self.redis.command(
            "EVAL", _TRAINING_PLAN_STATE_SCRIPT, "4",
            f"rf:principal-deleted:v1:{digest}", record_key, index_key, registry_key,
            action, record_value or "", index_value,
        )
        if result == -1:
            raise WritePermissionError("This RunFuel account has been deleted and cannot be used.")
        if result == 0:
            raise StorageError("Training-plan identifier collision; retry the create operation.")
        if result != 1:
            raise StorageError("Training-plan storage keys have incompatible types.")

    async def _load_plan_index(self, principal: str) -> dict:
        await self._assert_active(principal)
        value = await self.redis.command("GET", self._plan_index_key(principal))
        if not value:
            return {"plan_ids": [], "summaries": {}}
        record = self._decrypt(value)
        if not isinstance(record, dict) or not isinstance(record.get("plan_ids"), list):
            raise RuntimeError("Stored training-plan index is unreadable.")
        summaries = record.get("summaries")
        plan_ids = record["plan_ids"]
        if (
            not isinstance(summaries, dict)
            or len(plan_ids) > 50
            or any(not isinstance(item, str) for item in plan_ids)
            or len(set(plan_ids)) != len(plan_ids)
            or set(summaries) != set(plan_ids)
        ):
            raise StorageError("Stored training-plan index is unreadable.")
        try:
            for item in plan_ids:
                self._plan_id(item)
        except ValueError:
            raise StorageError("Stored training-plan index contains an invalid identifier.") from None
        return record

    async def list_training_plans(self, principal: str) -> list[dict]:
        async with self.write_lock(principal, "garmin"):
            index = await self._load_plan_index(principal)
            plans = []
            for plan_id in index["plan_ids"]:
                value = await self.redis.command("GET", self._plan_record_key(principal, plan_id))
                record = self._decrypt(value)
                if (
                    not isinstance(record, dict)
                    or not isinstance(record.get("name"), str)
                    or isinstance(record.get("revision"), bool)
                    or not isinstance(record.get("revision"), int)
                    or record["revision"] < 1
                    or not isinstance(record.get("sessions"), list)
                    or not 1 <= len(record["sessions"]) <= 84
                    or not isinstance(record.get("start_date"), str)
                    or not isinstance(record.get("end_date"), str)
                    or not isinstance(record.get("updated_at"), int)
                ):
                    raise StorageError("Stored training-plan record is missing or unreadable.")
                plans.append({
                    "plan_id": plan_id,
                    "name": record["name"],
                    "revision": record["revision"],
                    "session_count": len(record["sessions"]),
                    "start_date": record["start_date"],
                    "end_date": record["end_date"],
                    "updated_at": record["updated_at"],
                })
            return plans

    async def get_training_plan(self, principal: str, plan_id: str) -> dict:
        plan_id = self._plan_id(plan_id)
        await self._assert_active(principal)
        value = await self.redis.command("GET", self._plan_record_key(principal, plan_id))
        record = self._decrypt(value)
        if not isinstance(record, dict):
            raise KeyError("Training plan not found.")
        return {"plan_id": plan_id, **record}

    async def create_training_plan(self, principal: str, plan: dict) -> dict:
        import secrets
        import time
        if not isinstance(plan, dict) or not isinstance(plan.get("plan_name"), str):
            raise ValueError("A validated training plan is required.")
        sessions = plan.get("sessions")
        if not isinstance(sessions, list) or not 1 <= len(sessions) <= 84:
            raise ValueError("A training plan must contain 1–84 validated sessions.")
        plan_id = secrets.token_urlsafe(18)
        now = int(time.time())
        record = {
            "name": plan["plan_name"],
            "revision": 1,
            "created_at": now,
            "updated_at": now,
            "start_date": plan["start_date"],
            "end_date": plan["end_date"],
            "weekly_summary": plan["weekly_summary"],
            "sessions": sessions,
        }
        async with self.principal_lifecycle_lock(principal):
            async with self.write_lock(principal, "garmin"):
                index = await self._load_plan_index(principal)
                if len(index["plan_ids"]) >= 50:
                    raise ValueError("A maximum of 50 saved training plans is supported per account.")
                index["plan_ids"].append(plan_id)
                index["summaries"][plan_id] = {
                    "name": record["name"], "revision": 1,
                    "session_count": len(sessions), "start_date": record["start_date"],
                    "end_date": record["end_date"], "updated_at": now,
                }
                await self._commit_training_plan_state(
                    principal, plan_id, action="create",
                    record_value=self._encrypt(record), index_value=self._encrypt(index),
                )
        return {"plan_id": plan_id, **record}

    async def update_training_plan(self, principal: str, plan_id: str, plan: dict,
                                   expected_revision: int) -> dict:
        import time
        plan_id = self._plan_id(plan_id)
        if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 1:
            raise ValueError("expected_revision must be a positive integer.")
        sessions = plan.get("sessions") if isinstance(plan, dict) else None
        if not isinstance(sessions, list) or not 1 <= len(sessions) <= 84:
            raise ValueError("A training plan must contain 1–84 validated sessions.")
        async with self.principal_lifecycle_lock(principal):
            async with self.write_lock(principal, "garmin"):
                current = await self.get_training_plan(principal, plan_id)
                if current["revision"] != expected_revision:
                    raise ValueError("Training plan changed since it was read; refresh it before updating.")
                now = int(time.time())
                record = {
                    "name": plan["plan_name"],
                    "revision": expected_revision + 1,
                    "created_at": current["created_at"],
                    "updated_at": now,
                    "start_date": plan["start_date"],
                    "end_date": plan["end_date"],
                    "weekly_summary": plan["weekly_summary"],
                    "sessions": sessions,
                }
                index = await self._load_plan_index(principal)
                index["summaries"][plan_id] = {
                    "name": record["name"], "revision": record["revision"],
                    "session_count": len(sessions), "start_date": record["start_date"],
                    "end_date": record["end_date"], "updated_at": now,
                }
                await self._commit_training_plan_state(
                    principal, plan_id, action="update",
                    record_value=self._encrypt(record), index_value=self._encrypt(index),
                )
        return {"plan_id": plan_id, **record}

    async def delete_training_plan(self, principal: str, plan_id: str,
                                   expected_revision: int) -> dict:
        plan_id = self._plan_id(plan_id)
        if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 1:
            raise ValueError("expected_revision must be a positive integer.")
        async with self.principal_lifecycle_lock(principal):
            async with self.write_lock(principal, "garmin"):
                current = await self.get_training_plan(principal, plan_id)
                if current["revision"] != expected_revision:
                    raise ValueError("Training plan changed since it was read; refresh it before deleting.")
                index = await self._load_plan_index(principal)
                index["plan_ids"] = [item for item in index["plan_ids"] if item != plan_id]
                index["summaries"].pop(plan_id, None)
                await self._commit_training_plan_state(
                    principal, plan_id, action="delete",
                    record_value=None, index_value=self._encrypt(index),
                )
        return {"deleted": True, "plan_id": plan_id}

    @staticmethod
    def _publish_manifest_id(manifest_id: str) -> str:
        import re
        if not isinstance(manifest_id, str) or not re.fullmatch(r"[0-9a-f]{64}", manifest_id):
            raise ValueError("Invalid training-block publish manifest identifier.")
        return manifest_id

    def _publish_manifest_key(self, principal: str, manifest_id: str) -> str:
        return self._key("training-block-publish", "garmin", principal) + ":" + self._publish_manifest_id(manifest_id)

    async def get_training_block_publish_manifest(self, principal: str, manifest_id: str) -> dict | None:
        await self._assert_active(principal)
        value = await self.redis.command("GET", self._publish_manifest_key(principal, manifest_id))
        return self._decrypt(value)

    async def save_training_block_publish_manifest(self, principal: str, manifest_id: str,
                                                   record: dict) -> dict:
        if not isinstance(record, dict) or not record:
            raise ValueError("A non-empty publish manifest is required.")
        key = self._publish_manifest_key(principal, manifest_id)
        async with self.principal_lifecycle_lock(principal):
            async with self.write_lock(principal, "garmin"):
                await self._store(principal, key, self._encrypt(record))
        return record


class RunFuelMyFitnessPalService(MyFitnessPalService):
    """Use RunFuel's already-connected native MFP token pair, not a second vault."""

    async def _client(self, principal: str) -> MFPClient:
        record = await mfp_native_vault.get_token_record(principal)
        if record is None:
            raise RuntimeError("MyFitnessPal native account is not connected. Connect it through the existing RunFuel MFP sign-in.")
        if float(record.get("expires_at", 0)) <= __import__("time").time() + 60:
            async with mfp_native_vault.refresh_lock(principal):
                record = await mfp_native_vault.get_token_record(principal)
                if record is None:
                    raise RuntimeError("MyFitnessPal native account is not connected.")
                if float(record.get("expires_at", 0)) <= __import__("time").time() + 60:
                    record = await mfp_native_auth.refresh(record)
                    await mfp_native_vault.save_token_record(principal, record)
        return MFPClient(record["access_token"], record["domain_user_id"])

    async def status(self, principal: str) -> dict:
        record = await mfp_native_vault.get_token_record(principal)
        return {
            "connected": bool(record),
            "method": "native" if record else None,
            "expires_at": record.get("expires_at") if record else None,
        }

    async def disconnect(self, principal: str) -> dict:
        await mfp_native_vault.delete_token_record(principal)
        return {"connected": False}




_vault = None
_garmin = None
_mfp = None
_bridge = None


def get_services():
    global _vault, _garmin, _mfp, _bridge
    if _vault is None:
        _vault = RunFuelProviderVault()
        _garmin = GarminService(_vault)
        _mfp = RunFuelMyFitnessPalService(_vault)
        _bridge = NutritionBridgeService(_vault, _mfp, _garmin)
    return _vault, _garmin, _mfp, _bridge
