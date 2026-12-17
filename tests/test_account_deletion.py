import asyncio
import fnmatch
import json
import os
import unittest
from unittest import mock

os.environ.setdefault("RUNFUEL_BASE_URL", "https://runfuel-test.example")

from api import account_deletion


class PrincipalDeletionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.values = {}
        self.sets = {}
        self.original = account_deletion.oauth_auth._redis

        async def fake_redis(command):
            op = command[0].upper()
            if op == "EXISTS":
                return int(command[1] in self.values)
            if op == "SCAN":
                pattern = command[command.index("MATCH") + 1]
                return ["0", sorted(key for key in self.values if fnmatch.fnmatch(key, pattern))]
            if op == "SADD":
                self.sets.setdefault(command[1], set()).update(command[2:])
                return len(self.sets[command[1]])
            if op == "GET":
                return self.values.get(command[1])
            if op == "SET":
                key, value = command[1], command[2]
                if "NX" in command and key in self.values:
                    return None
                self.values[key] = value
                return "OK"
            if op == "EVAL":
                script = command[1]
                if "EXPIRE" in script:
                    lock, owner = command[3:5]
                    return 1 if self.values.get(lock) == owner else 0
                if "SADD" in script:
                    tombstone, data_key, registry = command[3:6]
                    if tombstone in self.values:
                        return -1
                    value, ttl = command[6:8]
                    self.values[data_key] = value
                    self.sets.setdefault(registry, set()).add(data_key)
                    self.values[registry] = "registry"
                    return 1
                lock, owner = command[3:5]
                if self.values.get(lock) == owner:
                    self.values.pop(lock, None)
                    return 1
                return 0
            if op == "SMEMBERS":
                return sorted(self.sets.get(command[1], set()))
            if op == "DEL":
                removed = 0
                for key in command[1:]:
                    if key in self.values:
                        self.values.pop(key)
                        removed += 1
                    for members in self.sets.values():
                        members.discard(key)
                return removed
            if op == "SREM":
                for key in command[2:]:
                    self.sets.setdefault(command[1], set()).discard(key)
                return 1
            raise AssertionError(f"Unexpected Redis command: {command}")

        self.patch = mock.patch.object(account_deletion.oauth_auth, "_redis", side_effect=fake_redis)
        self.patch.start()

    async def asyncTearDown(self):
        self.patch.stop()

    async def test_registry_writes_are_principal_bound_and_atomic(self):
        principal = "browser:account-a"
        digest = account_deletion.principal_hash(principal)
        key = f"rf:integration-settings:v1:{digest}"
        await account_deletion.store_principal_value(principal, key, json.dumps({"safe": True}))
        self.assertEqual(self.values[key], json.dumps({"safe": True}))
        self.assertIn(key, self.sets[account_deletion.registry_key(principal)])
        with self.assertRaises(ValueError):
            await account_deletion.store_principal_value(principal, "rf:shared:credential", "secret")
        with self.assertRaises(ValueError):
            await account_deletion.store_principal_value(principal, key, "secret", ttl_seconds=True)

    async def test_deleted_principal_cannot_recreate_indexed_data(self):
        principal = "browser:account-a"
        digest = account_deletion.principal_hash(principal)
        await account_deletion.oauth_auth._redis([
            "SET", account_deletion.tombstone_key(principal), '{"state":"deleted"}',
        ])
        with self.assertRaises(account_deletion.PrincipalDeletedError):
            await account_deletion.store_principal_value(
                principal, f"rf:integration-settings:v1:{digest}", '{"write":true}',
            )


    async def test_training_plan_records_and_index_are_deleted_with_the_principal(self):
        principal = "browser:training-plan-owner"
        digest = account_deletion.principal_hash(principal)
        plan_id_hash = "a" * 64
        index_key = f"{account_deletion._LEGACY_PROVIDER_NAMESPACE}:training-plan-index:garmin:{digest}"
        record_key = f"{account_deletion._LEGACY_PROVIDER_NAMESPACE}:training-plan:garmin:{digest}:{plan_id_hash}"
        await account_deletion.store_principal_value(principal, index_key, "encrypted-index")
        await account_deletion.store_principal_value(principal, record_key, "encrypted-plan")
        self.assertIn(index_key, self.sets[account_deletion.registry_key(principal)])
        self.assertIn(record_key, self.sets[account_deletion.registry_key(principal)])

        result = await account_deletion.delete_registered_data(principal, confirmed=True)

        self.assertEqual(result["status"], "deleted")
        self.assertNotIn(index_key, self.values)
        self.assertNotIn(record_key, self.values)
        self.assertIn(account_deletion.tombstone_key(principal), self.values)

    async def test_training_block_publish_manifests_are_deleted_with_the_principal(self):
        principal = "browser:training-block-publish-owner"
        digest = account_deletion.principal_hash(principal)
        manifest_key = f"{account_deletion._LEGACY_PROVIDER_NAMESPACE}:training-block-publish:garmin:{digest}:" + "c" * 64
        await account_deletion.store_principal_value(principal, manifest_key, "encrypted-manifest")
        self.assertIn(manifest_key, self.sets[account_deletion.registry_key(principal)])
        result = await account_deletion.delete_registered_data(principal, confirmed=True)
        self.assertEqual(result["status"], "deleted")
        self.assertNotIn(manifest_key, self.values)

    async def test_training_plan_registry_key_shapes_are_strict(self):
        digest = account_deletion.principal_hash("browser:training-plan-shapes")
        index_key = f"{account_deletion._LEGACY_PROVIDER_NAMESPACE}:training-plan-index:garmin:{digest}"
        record_key = f"{account_deletion._LEGACY_PROVIDER_NAMESPACE}:training-plan:garmin:{digest}:" + "b" * 64
        malformed_record = f"{account_deletion._LEGACY_PROVIDER_NAMESPACE}:training-plan:garmin:{digest}:short"
        self.assertTrue(account_deletion._provider_key_matches(
            index_key, digest, {"training-plan-index"},
        ))
        self.assertTrue(account_deletion._provider_key_matches(
            record_key, digest, {"training-plan"},
        ))
        self.assertFalse(account_deletion._provider_key_matches(
            malformed_record, digest, {"training-plan"},
        ))

    async def test_delete_removes_only_one_principals_registered_keys(self):
        a, b = "browser:account-a", "browser:account-b"
        da, db = account_deletion.principal_hash(a), account_deletion.principal_hash(b)
        key_a = f"{account_deletion._LEGACY_PROVIDER_NAMESPACE}:session:garmin:{da}"
        key_b = f"{account_deletion._LEGACY_PROVIDER_NAMESPACE}:session:garmin:{db}"
        await account_deletion.store_principal_value(a, key_a, "encrypted-a")
        await account_deletion.store_principal_value(b, key_b, "encrypted-b")

        result = await account_deletion.delete_registered_data(a, confirmed=True)

        self.assertEqual(result["status"], "deleted")
        self.assertTrue(result["tombstone_retained"])
        self.assertNotIn(key_a, self.values)
        self.assertEqual(self.values[key_b], "encrypted-b")
        self.assertIn(account_deletion.tombstone_key(a), self.values)
        self.assertNotIn(account_deletion.tombstone_key(b), self.values)
        with self.assertRaises(account_deletion.PrincipalDeletedError):
            await account_deletion.store_principal_value(a, key_a, "recreated")


    async def test_opaque_key_shapes_are_strict(self):
        self.assertTrue(account_deletion._opaque_key_matches("rf:access:" + "a" * 64))
        self.assertTrue(account_deletion._opaque_key_matches("rf:refresh:" + "b" * 64))
        self.assertTrue(account_deletion._opaque_key_matches("rf:code:" + "c" * 64))
        self.assertTrue(account_deletion._opaque_key_matches("rf:authreq:" + "A" * 32))
        self.assertTrue(account_deletion._opaque_key_matches("rf:write-approval:v1:" + "d" * 64))
        self.assertFalse(account_deletion._opaque_key_matches("rf:access:short"))
        self.assertFalse(account_deletion._opaque_key_matches("rf:write-approval:v1:short"))
        self.assertFalse(account_deletion._opaque_key_matches("rf:shared:" + "e" * 64))
        self.assertFalse(account_deletion._opaque_key_matches("rf:authreq:" + "é" * 32))

    async def test_opaque_oauth_records_are_principal_verified_and_indexed(self):
        principal = "browser:oauth-a"
        key = "rf:access:" + "a" * 64
        value = json.dumps({"principal": principal, "scope": "runfuel:read"})
        await account_deletion.store_principal_opaque_value(principal, key, value, 3600)
        self.assertIn(key, self.sets[account_deletion.registry_key(principal)])
        with self.assertRaises(ValueError):
            await account_deletion.store_principal_opaque_value(
                principal, "rf:access:" + "b" * 64,
                json.dumps({"principal": "browser:other"}), 3600,
            )
        result = await account_deletion.delete_registered_data(principal, confirmed=True)
        self.assertEqual(result["status"], "deleted")
        self.assertNotIn(key, self.values)

    async def test_connect_tickets_are_indexed_and_removed(self):
        principal = "browser:ticket-a"
        key = "rf:mfp-native:v2:link:" + "c" * 64
        await account_deletion.store_principal_ticket(principal, key, 600)
        self.assertIn(key, self.sets[account_deletion.registry_key(principal)])
        result = await account_deletion.delete_registered_data(principal, confirmed=True)
        self.assertEqual(result["status"], "deleted")
        self.assertNotIn(key, self.values)


    async def test_registered_connect_ticket_with_missing_owner_fails_closed(self):
        principal = "browser:ticket-owner-missing"
        key = "rf:mfp-native:v2:link:" + "7" * 64
        await account_deletion.store_principal_ticket(principal, key, 600)
        self.values[key] = None
        with self.assertRaises(account_deletion.PrincipalDeletionError):
            await account_deletion.delete_registered_data(principal, confirmed=True)
        self.assertIn(key, self.sets[account_deletion.registry_key(principal)])
        self.assertIn(account_deletion.tombstone_key(principal), self.values)

    async def test_garmin_connect_tickets_are_indexed_and_removed(self):
        principal = "browser:garmin-ticket"
        key = "rf:garmin-connect:v1:link:" + "9" * 64
        await account_deletion.store_principal_ticket(principal, key, 600)
        self.assertIn(key, self.sets[account_deletion.registry_key(principal)])
        result = await account_deletion.delete_registered_data(principal, confirmed=True)
        self.assertEqual(result["status"], "deleted")
        self.assertNotIn(key, self.values)

    async def test_legacy_garmin_connect_ticket_is_reconciled_without_touching_other_principals(self):
        principal = "browser:legacy-garmin-ticket"
        other = "browser:other-garmin-ticket"
        key = "rf:garmin-connect:v1:link:" + "8" * 64
        other_key = "rf:garmin-connect:v1:link:" + "9" * 64
        self.values[key] = principal
        self.values[other_key] = other
        result = await account_deletion.delete_registered_data(principal, confirmed=True)
        self.assertEqual(result["status"], "deleted")
        self.assertNotIn(key, self.values)
        self.assertEqual(self.values[other_key], other)

    async def test_legacy_runfuel_oauth_records_are_reconciled_by_owner(self):
        principal_a, principal_b = "browser:ig-legacy-a", "browser:ig-legacy-b"
        records = {
            "ig:access:" + "a" * 64: {"principal": principal_a, "client_id": "shared-client"},
            "ig:refresh:" + "b" * 64: {"principal": principal_a, "client_id": "shared-client"},
            "ig:code:" + "c" * 64: {"principal": principal_a, "client_id": "shared-client"},
            "ig:authreq:" + "A" * 32: {"principal": principal_a, "client_id": "shared-client"},
            "ig:access:" + "d" * 64: {"principal": principal_b, "client_id": "shared-client"},
        }
        for key, record in records.items():
            self.values[key] = json.dumps(record)
        result = await account_deletion.delete_registered_data(principal_a, confirmed=True)
        self.assertEqual(result["status"], "deleted")
        for key in list(records)[:4]:
            self.assertNotIn(key, self.values)
        self.assertIn("ig:access:" + "d" * 64, self.values)

    async def test_legacy_runfuel_oauth_record_without_owner_fails_closed(self):
        principal = "browser:ig-legacy-unowned"
        key = "ig:refresh:" + "e" * 64
        self.values[key] = json.dumps({"client_id": "shared-client"})
        with self.assertRaises(account_deletion.PrincipalDeletionError):
            await account_deletion.delete_registered_data(principal, confirmed=True)
        self.assertIn(key, self.values)

    async def test_runfuel_oauth_key_shapes_are_strict(self):
        self.assertTrue(account_deletion._runfuel_opaque_key_matches("ig:access:" + "a" * 64))
        self.assertTrue(account_deletion._runfuel_opaque_key_matches("ig:refresh:" + "b" * 64))
        self.assertTrue(account_deletion._runfuel_opaque_key_matches("ig:code:" + "c" * 64))
        self.assertTrue(account_deletion._runfuel_opaque_key_matches("ig:authreq:" + "A" * 32))
        self.assertFalse(account_deletion._runfuel_opaque_key_matches("ig:client:shared"))
        self.assertFalse(account_deletion._runfuel_opaque_key_matches("ig:access:short"))

    async def test_legacy_oauth_keys_are_scanned_and_verified_by_owner(self):
        principal_a, principal_b = "browser:legacy-a", "browser:legacy-b"
        key_a = "rf:access:" + "a" * 64
        key_b = "rf:access:" + "b" * 64
        self.values[key_a] = json.dumps({"principal": principal_a, "scope": "runfuel:read"})
        self.values[key_b] = json.dumps({"principal": principal_b, "scope": "runfuel:read"})
        result = await account_deletion.delete_registered_data(principal_a, confirmed=True)
        self.assertEqual(result["status"], "deleted")
        self.assertNotIn(key_a, self.values)
        self.assertIn(key_b, self.values)


    async def test_consumed_opaque_key_can_be_pruned_without_deleting_its_value(self):
        principal = "browser:consumed-approval"
        key = "rf:write-approval:v1:" + "a" * 64
        await account_deletion.store_principal_opaque_value(
            principal, key, json.dumps({"principal": principal}), 120,
        )
        await account_deletion.unregister_principal_key(principal, key)
        self.assertNotIn(key, self.sets[account_deletion.registry_key(principal)])
        self.assertIn(key, self.values)
        with self.assertRaises(ValueError):
            await account_deletion.unregister_principal_key(principal, "rf:shared:credential")

    async def test_lifecycle_lock_renewal_requires_the_same_owner(self):
        principal = "browser:lease-owner"
        lock = account_deletion.lifecycle_lock_key(principal)
        self.values[lock] = "owner-a"
        await account_deletion._renew_lifecycle_lock(lock, "owner-a")
        with self.assertRaises(account_deletion.PrincipalDeletionError):
            await account_deletion._renew_lifecycle_lock(lock, "owner-b")

    async def test_deletion_resumes_after_data_delete_but_registry_cleanup_failure(self):
        principal = "browser:resume-after-srem-failure"
        digest = account_deletion.principal_hash(principal)
        keys = [
            f"{account_deletion._LEGACY_PROVIDER_NAMESPACE}:session:garmin:{digest}",
            f"{account_deletion._LEGACY_PROVIDER_NAMESPACE}:permissions:garmin:{digest}",
        ]
        for key in keys:
            await account_deletion.store_principal_value(principal, key, "encrypted-data")
        original_redis = account_deletion.oauth_auth._redis
        failed = False

        async def fail_first_registry_cleanup(command):
            nonlocal failed
            if command[0].upper() == "SREM" and not failed:
                failed = True
                raise RuntimeError("simulated registry cleanup interruption")
            return await original_redis(command)

        with mock.patch.object(
            account_deletion.oauth_auth, "_redis", side_effect=fail_first_registry_cleanup,
        ):
            with self.assertRaises(RuntimeError):
                await account_deletion.delete_registered_data(principal, confirmed=True)

        self.assertTrue(failed)
        for key in keys:
            self.assertNotIn(key, self.values)
        self.assertEqual(
            json.loads(self.values[account_deletion.tombstone_key(principal)])["state"],
            "deleting",
        )

        result = await account_deletion.delete_registered_data(principal, confirmed=True)
        self.assertEqual(result["status"], "deleted")
        self.assertEqual(
            json.loads(self.values[account_deletion.tombstone_key(principal)])["state"],
            "deleted",
        )
        self.assertEqual(await account_deletion.registered_keys(principal), [])

    async def test_deletion_aborts_if_lifecycle_lease_is_replaced_mid_scan(self):
        principal = "browser:lease-replaced"
        digest = account_deletion.principal_hash(principal)
        data_key = f"{account_deletion._LEGACY_PROVIDER_NAMESPACE}:session:garmin:{digest}"
        await account_deletion.store_principal_value(principal, data_key, "encrypted-data")
        original_redis = account_deletion.oauth_auth._redis

        async def replace_lease_on_scan(command):
            if command[0].upper() == "SCAN":
                self.values[account_deletion.lifecycle_lock_key(principal)] = "successor-owner"
            return await original_redis(command)

        with mock.patch.object(
            account_deletion.oauth_auth, "_redis", side_effect=replace_lease_on_scan,
        ):
            with self.assertRaises(account_deletion.PrincipalDeletionError):
                await account_deletion.delete_registered_data(principal, confirmed=True)

        self.assertEqual(self.values[data_key], "encrypted-data")
        self.assertEqual(
            self.values[account_deletion.lifecycle_lock_key(principal)],
            "successor-owner",
        )
        self.assertIn(account_deletion.tombstone_key(principal), self.values)

    async def test_deletion_refuses_to_race_an_active_provider_side_effect(self):
        principal = "browser:active-write"
        lock = account_deletion.lifecycle_lock_key(principal)
        self.values[lock] = "provider-write-owner"
        with self.assertRaises(account_deletion.PrincipalDeletionError):
            await account_deletion.delete_registered_data(principal, confirmed=True)
        self.assertNotIn(account_deletion.tombstone_key(principal), self.values)

    async def test_deletion_rejects_unrecognized_registry_key(self):
        principal = "browser:corrupt-registry"
        digest = account_deletion.principal_hash(principal)
        registry = account_deletion.registry_key(principal)
        unsafe_key = f"rf:shared:credential:{digest}"
        self.sets.setdefault(registry, set()).add(unsafe_key)
        self.values[unsafe_key] = "shared-secret"
        with self.assertRaises(account_deletion.PrincipalDeletionError):
            await account_deletion.delete_registered_data(principal, confirmed=True)
        self.assertEqual(self.values[unsafe_key], "shared-secret")
        self.assertIn(account_deletion.tombstone_key(principal), self.values)


    async def test_deletion_rejects_malformed_token_and_connect_ticket_keys(self):
        principal = "browser:malformed-keys"
        registry = account_deletion.registry_key(principal)
        malformed = {
            "rf:access:short",
            "rf:garmin-connect:v1:link:not-a-sha256-digest",
        }
        self.sets.setdefault(registry, set()).update(malformed)
        for key in malformed:
            self.values[key] = json.dumps({"principal": principal})
        with self.assertRaises(account_deletion.PrincipalDeletionError):
            await account_deletion.delete_registered_data(principal, confirmed=True)
        for key in malformed:
            self.assertIn(key, self.values)

    async def test_legacy_opaque_record_without_owner_metadata_fails_closed(self):
        principal = "browser:legacy-unowned"
        key = "rf:access:" + "6" * 64
        self.values[key] = json.dumps({"scope": "runfuel:read"})
        with self.assertRaises(account_deletion.PrincipalDeletionError):
            await account_deletion.delete_registered_data(principal, confirmed=True)
        self.assertIn(key, self.values)

    async def test_legacy_oauth_record_with_conflicting_owner_metadata_fails_closed(self):
        principal = "browser:legacy-conflict"
        other = "browser:someone-else"
        digest = account_deletion.principal_hash(principal)
        key = "rf:write-approval:v1:" + "7" * 64
        self.values[key] = json.dumps({
            "principal": other,
            "principal_hash": digest,
            "tool_name": "garmin_create_workout",
        })
        with self.assertRaises(account_deletion.PrincipalDeletionError):
            await account_deletion.delete_registered_data(principal, confirmed=True)
        self.assertIn(key, self.values)
        self.assertEqual(
            json.loads(self.values[key])["principal"],
            other,
        )

    async def test_legacy_provider_vault_and_approval_records_are_reconciled(self):
        principal = "browser:legacy-vault"
        digest = account_deletion.principal_hash(principal)
        provider_key = f"{account_deletion._LEGACY_PROVIDER_NAMESPACE}:workout-draft:garmin:{digest}:" + "d" * 64
        approval_key = "rf:write-approval:v1:" + "e" * 64
        self.values[provider_key] = "encrypted-legacy-draft"
        self.values[approval_key] = json.dumps({
            "principal_hash": digest,
            "tool_name": "garmin_create_workout",
            "payload_hash": "legacy-payload-hash",
        })
        result = await account_deletion.delete_registered_data(principal, confirmed=True)
        self.assertEqual(result["status"], "deleted")
        self.assertNotIn(provider_key, self.values)
        self.assertNotIn(approval_key, self.values)

    async def test_legacy_connect_ticket_is_reconciled_by_exact_principal_value(self):
        principal = "browser:legacy-ticket"
        ticket_key = "rf:mfp-cookie:v1:link:" + "f" * 64
        self.values[ticket_key] = principal
        result = await account_deletion.delete_registered_data(principal, confirmed=True)
        self.assertEqual(result["status"], "deleted")
        self.assertNotIn(ticket_key, self.values)

    async def test_confirmation_is_mandatory(self):
        with self.assertRaises(ValueError):
            await account_deletion.delete_registered_data("browser:account-a", confirmed=False)


if __name__ == "__main__":
    unittest.main()
