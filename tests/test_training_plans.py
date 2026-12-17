import asyncio
import unittest
from unittest import mock

from cryptography.fernet import Fernet

from api import full_read_write
from runfuel.security.storage import StorageError


class MemoryRedis:
    def __init__(self):
        self.values = {}
        self.sets = {}
        self.commands = []

    async def command(self, *parts):
        command = str(parts[0]).upper()
        self.commands.append(parts)
        if command == "EXISTS":
            return int(str(parts[1]) in self.values)
        if command == "GET":
            return self.values.get(str(parts[1]))
        if command == "SET":
            key, value = str(parts[1]), str(parts[2])
            if "NX" in parts[3:]:
                if key in self.values:
                    return None
            self.values[key] = value
            return "OK"
        if command == "DEL":
            return int(self.values.pop(str(parts[1]), None) is not None)
        if command == "EVAL":
            script = str(parts[1]).casefold()
            key_count = int(parts[2])
            keys = [str(x) for x in parts[3:3 + key_count]]
            args = parts[3 + key_count:]
            if "training_plan_state_v1" in script:
                if keys[0] in self.values:
                    return -1
                action, record_value, index_value = args
                if action == "create" and keys[1] in self.values:
                    return 0
                if action == "delete":
                    self.values.pop(keys[1], None)
                    self.sets.setdefault(keys[3], set()).discard(keys[1])
                else:
                    self.values[keys[1]] = str(record_value)
                    self.sets.setdefault(keys[3], set()).add(keys[1])
                self.values[keys[2]] = str(index_value)
                self.sets.setdefault(keys[3], set()).add(keys[2])
                return 1
            if "redis.call('exists', keys[1])" in script and "sadd" in script:
                if keys[0] in self.values:
                    return -1
                if len(args) > 1 and args[1] == "NX" and keys[1] in self.values:
                    return 0
                self.values[keys[1]] = str(args[0])
                if len(keys) > 2:
                    self.sets.setdefault(keys[2], set()).add(keys[1])
                return 1
            if "redis.call('get', keys[1])" in script:
                if self.values.get(keys[0]) == str(args[0]):
                    self.values.pop(keys[0], None)
                    return 1
                return 0
            raise AssertionError("Unexpected Redis script")
        raise AssertionError(f"Unexpected Redis command: {command}")


def sample_plan(name="Base building plan"):
    return {
        "plan_name": name,
        "start_date": "2026-12-07",
        "end_date": "2026-12-14",
        "weekly_summary": [{"iso_year": 2026, "iso_week": 50, "sessions": 2,
                            "distance_kilometers": 12.0, "duration_hours": 1.5}],
        "sessions": [
            {"date": "2026-12-07", "workout": {"sport": "running"}, "estimated_distance_meters": 5000},
            {"date": "2026-12-14", "workout": {"sport": "running"}, "estimated_distance_meters": 7000},
        ],
    }


class TrainingPlanCrudTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fernet_patch = mock.patch.object(
            full_read_write.token_manager, "_fernet",
            return_value=Fernet(Fernet.generate_key()),
        )
        self.fernet_patch.start()
        self.addAsyncCleanup(self._cleanup)
        self.vault = full_read_write.RunFuelProviderVault()
        self.vault.redis = MemoryRedis()

    async def _cleanup(self):
        self.fernet_patch.stop()

    async def test_create_list_get_update_and_delete_plan(self):
        created = await self.vault.create_training_plan("principal-a", sample_plan())
        plan_id = created["plan_id"]
        self.assertEqual(created["revision"], 1)
        self.assertEqual(created["session_count"] if "session_count" in created else len(created["sessions"]), 2)

        listed = await self.vault.list_training_plans("principal-a")
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["plan_id"], plan_id)

        fetched = await self.vault.get_training_plan("principal-a", plan_id)
        self.assertEqual(fetched["sessions"], sample_plan()["sessions"])

        updated = await self.vault.update_training_plan(
            "principal-a", plan_id, sample_plan("Updated plan"), expected_revision=1,
        )
        self.assertEqual(updated["revision"], 2)
        self.assertEqual(updated["name"], "Updated plan")

        with self.assertRaisesRegex(ValueError, "changed since it was read"):
            await self.vault.update_training_plan(
                "principal-a", plan_id, sample_plan(), expected_revision=1,
            )

        deleted = await self.vault.delete_training_plan("principal-a", plan_id, expected_revision=2)
        self.assertTrue(deleted["deleted"])
        self.assertEqual(await self.vault.list_training_plans("principal-a"), [])
        atomic_commits = [
            call for call in self.vault.redis.commands
            if call[0] == "EVAL" and "TRAINING_PLAN_STATE_V1" in str(call[1])
        ]
        self.assertEqual(len(atomic_commits), 3)
        with self.assertRaises(KeyError):
            await self.vault.get_training_plan("principal-a", plan_id)

    async def test_training_plans_are_isolated_by_principal(self):
        created = await self.vault.create_training_plan("principal-a", sample_plan())
        self.assertEqual(await self.vault.list_training_plans("principal-b"), [])
        with self.assertRaises(KeyError):
            await self.vault.get_training_plan("principal-b", created["plan_id"])


    async def test_other_principal_cannot_update_or_delete_a_saved_plan(self):
        created = await self.vault.create_training_plan("principal-a", sample_plan())
        with self.assertRaises(KeyError):
            await self.vault.update_training_plan(
                "principal-b", created["plan_id"], sample_plan("Intruder"), expected_revision=1,
            )
        with self.assertRaises(KeyError):
            await self.vault.delete_training_plan(
                "principal-b", created["plan_id"], expected_revision=1,
            )
        owner_copy = await self.vault.get_training_plan("principal-a", created["plan_id"])
        self.assertEqual(owner_copy["name"], "Base building plan")
        self.assertEqual(owner_copy["revision"], 1)


    async def test_create_enforces_fifty_plan_account_limit(self):
        plan_ids = [f"plan-{index:03d}-abcdef" for index in range(50)]
        index = {
            "plan_ids": plan_ids,
            "summaries": {
                plan_id: {"name": f"Plan {index}", "revision": 1}
                for index, plan_id in enumerate(plan_ids)
            },
        }
        self.vault.redis.values[self.vault._plan_index_key("principal-a")] = self.vault._encrypt(index)
        with self.assertRaisesRegex(ValueError, "maximum of 50"):
            await self.vault.create_training_plan("principal-a", sample_plan())
        self.assertEqual(
            len([
                call for call in self.vault.redis.commands
                if call[0] == "EVAL" and "TRAINING_PLAN_STATE_V1" in str(call[1])
            ]),
            0,
        )


    async def test_update_and_delete_reject_boolean_revision_values(self):
        created = await self.vault.create_training_plan("principal-a", sample_plan())
        with self.assertRaisesRegex(ValueError, "positive integer"):
            await self.vault.update_training_plan(
                "principal-a", created["plan_id"], sample_plan("Bad revision"), expected_revision=True,
            )
        with self.assertRaisesRegex(ValueError, "positive integer"):
            await self.vault.delete_training_plan(
                "principal-a", created["plan_id"], expected_revision=False,
            )
        self.assertEqual(
            (await self.vault.get_training_plan("principal-a", created["plan_id"]))["revision"],
            1,
        )


    async def test_training_plan_records_and_index_are_encrypted_at_rest(self):
        created = await self.vault.create_training_plan("principal-a", sample_plan())
        # Plan records and their index deliberately retain the established
        # provider-vault namespace so existing account data remains readable.
        plan_prefix = self.vault._key("training-plan", "garmin", "principal-a").rsplit(":garmin:", 1)[0]
        plan_keys = [
            key for key in self.vault.redis.values
            if key.startswith(plan_prefix)
        ]
        self.assertEqual(len(plan_keys), 2)  # plan record + encrypted index
        stored_values = [self.vault.redis.values[key] for key in plan_keys]
        self.assertTrue(all(value != "" for value in stored_values))
        self.assertTrue(all("Base building plan" not in value for value in stored_values))
        self.assertTrue(all(created["plan_id"] not in key for key in plan_keys))
        self.assertEqual(
            (await self.vault.get_training_plan("principal-a", created["plan_id"]))["name"],
            "Base building plan",
        )

    async def test_concurrent_updates_with_same_revision_allow_only_one_winner(self):
        created = await self.vault.create_training_plan("principal-a", sample_plan())

        async def update(name):
            try:
                result = await self.vault.update_training_plan(
                    "principal-a", created["plan_id"], sample_plan(name), expected_revision=1,
                )
                return ("updated", result["revision"])
            except StorageError as exc:
                return ("busy", str(exc))

        first, second = await asyncio.gather(update("Concurrent A"), update("Concurrent B"))
        outcomes = [first[0], second[0]]
        self.assertCountEqual(outcomes, ["updated", "busy"])
        current = await self.vault.get_training_plan("principal-a", created["plan_id"])
        self.assertEqual(current["revision"], 2)
        self.assertIn(current["name"], {"Concurrent A", "Concurrent B"})
        with self.assertRaisesRegex(ValueError, "changed since it was read"):
            await self.vault.update_training_plan(
                "principal-a", created["plan_id"], sample_plan("Stale retry"), expected_revision=1,
            )

    async def test_list_fails_closed_when_index_references_a_missing_plan_record(self):
        created = await self.vault.create_training_plan("principal-a", sample_plan())
        record_key = self.vault._plan_record_key("principal-a", created["plan_id"])
        self.vault.redis.values.pop(record_key)
        with self.assertRaisesRegex(StorageError, "record is missing or unreadable"):
            await self.vault.list_training_plans("principal-a")


    async def test_list_fails_closed_when_encrypted_plan_index_is_inconsistent(self):
        await self.vault.create_training_plan("principal-a", sample_plan())
        index_key = self.vault._plan_index_key("principal-a")
        self.vault.redis.values[index_key] = self.vault._encrypt({
            "plan_ids": ["duplicate-plan-id", "duplicate-plan-id"],
            "summaries": {"duplicate-plan-id": {"name": "Bad index"}},
        })
        with self.assertRaisesRegex(StorageError, "index is unreadable"):
            await self.vault.list_training_plans("principal-a")


    async def test_redis_outage_fails_closed_without_returning_or_creating_plan_data(self):
        class UnavailableRedis:
            async def command(self, *parts):
                raise StorageError("Persistent storage request failed.")

        self.vault.redis = UnavailableRedis()
        with self.assertRaisesRegex(StorageError, "Persistent storage"):
            await self.vault.create_training_plan("principal-a", sample_plan())
        with self.assertRaisesRegex(StorageError, "Persistent storage"):
            await self.vault.list_training_plans("principal-a")
        with self.assertRaisesRegex(StorageError, "Persistent storage"):
            await self.vault.get_training_plan("principal-a", "abcdefghijklmnop")

    async def test_stale_revision_cannot_delete_updated_plan(self):
        created = await self.vault.create_training_plan("principal-a", sample_plan())
        await self.vault.update_training_plan(
            "principal-a", created["plan_id"], sample_plan("New version"), expected_revision=1,
        )
        with self.assertRaisesRegex(ValueError, "changed since it was read"):
            await self.vault.delete_training_plan(
                "principal-a", created["plan_id"], expected_revision=1,
            )



    async def test_create_fails_without_partial_plan_or_index_when_atomic_commit_unavailable(self):
        class FailingAtomicRedis(MemoryRedis):
            async def command(self, *parts):
                if parts[0] == "EVAL" and "TRAINING_PLAN_STATE_V1" in str(parts[1]):
                    raise StorageError("simulated atomic commit failure")
                return await super().command(*parts)

        self.vault.redis = FailingAtomicRedis()
        with self.assertRaisesRegex(StorageError, "simulated atomic commit failure"):
            await self.vault.create_training_plan("principal-a", sample_plan())
        plan_keys = [
            key for key in self.vault.redis.values
            if key.startswith("runfuel:v1:training-plan")
        ]
        self.assertEqual(plan_keys, [])


    async def test_tombstone_created_at_atomic_commit_prevents_plan_resurrection(self):
        class TombstoneAtCommitRedis(MemoryRedis):
            async def command(self, *parts):
                if parts[0] == "EVAL" and "TRAINING_PLAN_STATE_V1" in str(parts[1]):
                    self.values[str(parts[3])] = '{"state":"deleting"}'
                return await super().command(*parts)

        redis = TombstoneAtCommitRedis()
        self.vault.redis = redis
        with self.assertRaisesRegex(PermissionError, "account has been deleted"):
            await self.vault.create_training_plan("principal-a", sample_plan())
        plan_keys = [
            key for key in redis.values
            if key.startswith("runfuel:v1:training-plan")
        ]
        self.assertEqual(plan_keys, [])
        self.assertEqual(redis.sets, {})


    async def test_plan_commit_registers_both_encrypted_keys_for_account_deletion(self):
        created = await self.vault.create_training_plan("principal-a", sample_plan())
        digest = self.vault._principal_hash("principal-a")
        registry_key = f"rf:principal-keys:v1:{digest}"
        record_key = self.vault._plan_record_key("principal-a", created["plan_id"])
        index_key = self.vault._plan_index_key("principal-a")
        self.assertEqual(self.vault.redis.sets[registry_key], {record_key, index_key})


    async def test_publish_manifest_is_encrypted_persistent_and_principal_scoped(self):
        manifest_id = "d" * 64
        record = {"plan_id": "plan-123456789012", "revision": 2,
                  "sessions": [{"date": "2026-12-07", "status": "scheduled"}]}
        saved = await self.vault.save_training_block_publish_manifest(
            "principal-a", manifest_id, record,
        )
        loaded = await self.vault.get_training_block_publish_manifest(
            "principal-a", manifest_id,
        )
        other = await self.vault.get_training_block_publish_manifest(
            "principal-b", manifest_id,
        )
        self.assertEqual(saved, record)
        self.assertEqual(loaded, record)
        self.assertIsNone(other)
        key = self.vault._publish_manifest_key("principal-a", manifest_id)
        self.assertNotIn("scheduled", self.vault.redis.values[key])
        digest = self.vault._principal_hash("principal-a")
        self.assertIn(key, self.vault.redis.sets[f"rf:principal-keys:v1:{digest}"])


if __name__ == "__main__":
    unittest.main()
