import asyncio
import json
import os
import unittest
from unittest import mock

from api import integration_settings, request_identity


class IntegrationSettingsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.identity_token = request_identity.set_principal("principal-one")

    async def asyncTearDown(self):
        request_identity.reset_principal(self.identity_token)

    async def test_unconfigured_storage_enables_all_provider_writes_by_default(self):
        # A similarly named deployment variable must not control write access;
        # the only master switch is the per-principal MCP setting.
        with mock.patch.dict(os.environ, {"RUNFUEL_ALL_WRITES_ENABLED": "false"}, clear=True):
            result = await integration_settings.get_settings()
        self.assertTrue(result["providers"]["garmin"])
        self.assertTrue(result["providers"]["myfitnesspal"])
        self.assertTrue(result["permissions"]["garmin"]["read"])
        self.assertTrue(result["permissions"]["myfitnesspal"]["read"])
        self.assertTrue(result["permissions"]["garmin"]["write"])
        self.assertTrue(result["permissions"]["myfitnesspal"]["write"])
        self.assertEqual(result["write_modes"], {"garmin": "always", "myfitnesspal": "always"})
        self.assertTrue(result["all_writes_enabled"])
        self.assertFalse(result["mfp_to_garmin_nutrition_sync"])
        self.assertEqual(result["garmin_auth_mode"], "existing_api")

    async def test_settings_are_scoped_by_hashed_principal(self):
        commands = []
        store = {}
        lists = {}
        async def redis(command):
            commands.append(command)
            if command[0] == "EXISTS":
                return int(command[1] in store)
            if command[0] == "EXISTS":
                return int(command[1] in store)
            if command[0] == "GET":
                return store.get(command[1])
            if command[0] == "SET":
                store[command[1]] = command[2]
                return "OK"
            if command[0] == "LPUSH":
                lists.setdefault(command[1], []).insert(0, command[2])
                return len(lists[command[1]])
            if command[0] == "LTRIM":
                lists[command[1]] = lists.get(command[1], [])[:200]
                return "OK"
            if command[0] == "EVAL":
                script = command[1]
                if "SADD" in script and "LPUSH" in script:
                    lists.setdefault(command[4], []).insert(0, command[6])
                    return 1
                if "SADD" in script and "SET" in script:
                    if command[3] in store:
                        return -1
                    store[command[4]] = command[6]
                    return 1
                if store.get(command[3]) == command[4]:
                    store.pop(command[3], None)
                return 1
            if command[0] == "EVAL":
                script = command[1]
                if "SADD" in script and "LPUSH" in script:
                    lists.setdefault(command[4], []).insert(0, command[6])
                    return 1
                if "SADD" in script and "SET" in script:
                    if command[3] in store:
                        return -1
                    store[command[4]] = command[6]
                    return 1
                if store.get(command[3]) == command[4]:
                    store.pop(command[3], None)
                return 1
            raise AssertionError(command)
        with (
            mock.patch.dict(os.environ, {"UPSTASH_REDIS_REST_URL":"https://redis.test","UPSTASH_REDIS_REST_TOKEN":"test"}),
            mock.patch.object(integration_settings.oauth_auth, "_redis", side_effect=redis),
        ):
            await integration_settings.set_permission("garmin", "write", True)
            one = await integration_settings.get_settings()
            two = await integration_settings.get_settings("principal-two")
        self.assertTrue(one["permissions"]["garmin"]["write"])
        self.assertEqual(one["write_modes"]["garmin"], "ask")
        self.assertTrue(two["permissions"]["garmin"]["write"])
        self.assertEqual(two["write_modes"]["garmin"], "always")
        self.assertEqual(len(store), 1)
        self.assertNotIn("principal-one", next(iter(store)))
        self.assertNotIn("principal-two", next(iter(store)))
        self.assertEqual(len(lists), 1)

    async def test_permissions_persist_across_new_request_contexts(self):
        store = {}
        lists = {}
        commands = []
        async def redis(command):
            commands.append(command)
            if command[0] == "EXISTS":
                return int(command[1] in store)
            if command[0] == "GET":
                return store.get(command[1])
            if command[0] == "SET":
                store[command[1]] = command[2]
                return "OK"
            if command[0] == "LPUSH":
                lists.setdefault(command[1], []).insert(0, command[2])
                return len(lists[command[1]])
            if command[0] == "LTRIM":
                return "OK"
            if command[0] == "EVAL":
                script = command[1]
                if "SADD" in script and "LPUSH" in script:
                    lists.setdefault(command[4], []).insert(0, command[6])
                    return 1
                if "SADD" in script and "SET" in script:
                    if command[3] in store:
                        return -1
                    store[command[4]] = command[6]
                    return 1
                if store.get(command[3]) == command[4]:
                    store.pop(command[3], None)
                return 1
            if command[0] == "EVAL":
                script = command[1]
                if "SADD" in script and "LPUSH" in script:
                    lists.setdefault(command[4], []).insert(0, command[6])
                    return 1
                if "SADD" in script and "SET" in script:
                    if command[3] in store:
                        return -1
                    store[command[4]] = command[6]
                    return 1
                if store.get(command[3]) == command[4]:
                    store.pop(command[3], None)
                return 1
            raise AssertionError(command)

        with (
            mock.patch.dict(os.environ, {"UPSTASH_REDIS_REST_URL":"https://redis.test","UPSTASH_REDIS_REST_TOKEN":"test"}),
            mock.patch.object(integration_settings.oauth_auth, "_redis", side_effect=redis),
        ):
            await integration_settings.set_write_mode("garmin", "always")
            await integration_settings.set_all_writes_enabled(False)
            # Simulate a later request/process using the same authenticated principal.
            request_identity.reset_principal(self.identity_token)
            self.identity_token = request_identity.set_principal("principal-one")
            restored = await integration_settings.get_settings()

        self.assertEqual(restored["write_modes"]["garmin"], "always")
        self.assertTrue(restored["permissions"]["garmin"]["write"])
        self.assertFalse(restored["all_writes_enabled"])
        # Settings are persisted with atomic tombstone check and registry indexing.
        indexed_writes = [command for command in commands if command[0] == "EVAL" and "SADD" in command[1] and "SET" in command[1]]
        self.assertTrue(indexed_writes)


    async def test_provider_switch_and_nutrition_switch_are_independent(self):
        store = {}
        lists = {}
        async def redis(command):
            if command[0] == "EXISTS":
                return int(command[1] in store)
            if command[0] == "GET":
                return store.get(command[1])
            if command[0] == "SET":
                store[command[1]] = command[2]
                return "OK"
            if command[0] == "LPUSH":
                lists.setdefault(command[1], []).insert(0, command[2])
                return len(lists[command[1]])
            if command[0] == "LTRIM":
                lists[command[1]] = lists.get(command[1], [])[:200]
                return "OK"
            if command[0] == "EVAL":
                script = command[1]
                if "SADD" in script and "LPUSH" in script:
                    lists.setdefault(command[4], []).insert(0, command[6])
                    return 1
                if "SADD" in script and "SET" in script:
                    if command[3] in store:
                        return -1
                    store[command[4]] = command[6]
                    return 1
                if store.get(command[3]) == command[4]:
                    store.pop(command[3], None)
                return 1
            if command[0] == "EVAL":
                script = command[1]
                if "SADD" in script and "LPUSH" in script:
                    lists.setdefault(command[4], []).insert(0, command[6])
                    return 1
                if "SADD" in script and "SET" in script:
                    if command[3] in store:
                        return -1
                    store[command[4]] = command[6]
                    return 1
                if store.get(command[3]) == command[4]:
                    store.pop(command[3], None)
                return 1
            raise AssertionError(command)
        with (
            mock.patch.dict(os.environ, {"UPSTASH_REDIS_REST_URL":"https://redis.test","UPSTASH_REDIS_REST_TOKEN":"test"}),
            mock.patch.object(integration_settings.oauth_auth, "_redis", side_effect=redis),
        ):
            await integration_settings.set_provider_enabled("myfitnesspal", False)
            await integration_settings.set_nutrition_sync(True)
            result = await integration_settings.get_settings()
        self.assertFalse(result["providers"]["myfitnesspal"])
        self.assertTrue(result["providers"]["garmin"])
        self.assertTrue(result["mfp_to_garmin_nutrition_sync"])

    async def test_write_requires_read_and_disabling_read_also_disables_write(self):
        store = {}
        lists = {}
        async def redis(command):
            if command[0] == "EXISTS":
                return int(command[1] in store)
            if command[0] == "GET":
                return store.get(command[1])
            if command[0] == "SET":
                store[command[1]] = command[2]
                return "OK"
            if command[0] == "LPUSH":
                lists.setdefault(command[1], []).insert(0, command[2])
                return len(lists[command[1]])
            if command[0] == "LTRIM":
                return "OK"
            if command[0] == "EVAL":
                script = command[1]
                if "SADD" in script and "LPUSH" in script:
                    lists.setdefault(command[4], []).insert(0, command[6])
                    return 1
                if "SADD" in script and "SET" in script:
                    if command[3] in store:
                        return -1
                    store[command[4]] = command[6]
                    return 1
                if store.get(command[3]) == command[4]:
                    store.pop(command[3], None)
                return 1
            if command[0] == "EVAL":
                script = command[1]
                if "SADD" in script and "LPUSH" in script:
                    lists.setdefault(command[4], []).insert(0, command[6])
                    return 1
                if "SADD" in script and "SET" in script:
                    if command[3] in store:
                        return -1
                    store[command[4]] = command[6]
                    return 1
                if store.get(command[3]) == command[4]:
                    store.pop(command[3], None)
                return 1
            raise AssertionError(command)
        with (
            mock.patch.dict(os.environ, {"UPSTASH_REDIS_REST_URL":"https://redis.test","UPSTASH_REDIS_REST_TOKEN":"test"}),
            mock.patch.object(integration_settings.oauth_auth, "_redis", side_effect=redis),
        ):
            await integration_settings.set_permission("garmin", "write", True)
            result = await integration_settings.set_permission("garmin", "read", False)
        self.assertFalse(result["permissions"]["garmin"]["read"])
        self.assertFalse(result["permissions"]["garmin"]["write"])

    async def test_write_modes_and_master_safety_switch(self):
        store = {}
        lists = {}
        async def redis(command):
            if command[0] == "EXISTS":
                return int(command[1] in store)
            if command[0] == "EXISTS": return int(command[1] in store)
            if command[0] == "GET": return store.get(command[1])
            if command[0] == "SET": store[command[1]] = command[2]; return "OK"
            if command[0] == "LPUSH": return 1
            if command[0] == "LTRIM": return "OK"
            if command[0] == "EVAL":
                script = command[1]
                if "SADD" in script and "LPUSH" in script:
                    lists.setdefault(command[4], []).insert(0, command[6])
                    return 1
                if "SADD" in script and "SET" in script:
                    if command[3] in store:
                        return -1
                    store[command[4]] = command[6]
                    return 1
                if store.get(command[3]) == command[4]:
                    store.pop(command[3], None)
                return 1
            if command[0] == "EVAL":
                script = command[1]
                if "SADD" in script and "LPUSH" in script:
                    lists.setdefault(command[4], []).insert(0, command[6])
                    return 1
                if "SADD" in script and "SET" in script:
                    if command[3] in store:
                        return -1
                    store[command[4]] = command[6]
                    return 1
                if store.get(command[3]) == command[4]:
                    store.pop(command[3], None)
                return 1
            raise AssertionError(command)
        with (
            mock.patch.dict(os.environ, {"UPSTASH_REDIS_REST_URL":"https://redis.test","UPSTASH_REDIS_REST_TOKEN":"test"}),
            mock.patch.object(integration_settings.oauth_auth, "_redis", side_effect=redis),
        ):
            ask_garmin = await integration_settings.set_write_mode("garmin", "ask")
            always_garmin = await integration_settings.set_write_mode("garmin", "always")
            always = await integration_settings.set_write_mode("myfitnesspal", "always")
            killed = await integration_settings.set_all_writes_enabled(False)
            restored = await integration_settings.set_all_writes_enabled(True)
        self.assertEqual(ask_garmin["write_modes"]["garmin"], "ask")
        self.assertEqual(always_garmin["write_modes"]["garmin"], "always")
        self.assertEqual(always["write_modes"]["myfitnesspal"], "always")
        self.assertTrue(always["permissions"]["myfitnesspal"]["write"])
        self.assertFalse(killed["all_writes_enabled"])
        self.assertEqual(killed["write_modes"]["myfitnesspal"], "always")
        self.assertTrue(restored["all_writes_enabled"])

    async def test_concurrent_updates_preserve_both_setting_changes(self):
        store = {}
        lists = {}
        async def redis(command):
            op = command[0]
            if op == "EXISTS":
                return int(command[1] in store)
            if op == "GET":
                return store.get(command[1])
            if op == "SET":
                key, value = command[1], command[2]
                if "NX" in command and key in store:
                    return None
                store[key] = value
                return "OK"
            if op == "EVAL":
                script = command[1]
                if "SADD" in script and "LPUSH" in script:
                    lists.setdefault(command[4], []).insert(0, command[6])
                    return 1
                if "SADD" in script and "SET" in script:
                    if command[3] in store:
                        return -1
                    store[command[4]] = command[6]
                    return 1
                if store.get(command[3]) == command[4]:
                    store.pop(command[3], None)
                return 1
            if op == "LPUSH":
                lists.setdefault(command[1], []).insert(0, command[2])
                return len(lists[command[1]])
            if op == "LTRIM":
                lists[command[1]] = lists.get(command[1], [])[:200]
                return "OK"
            raise AssertionError(command)

        with (
            mock.patch.dict(os.environ, {"UPSTASH_REDIS_REST_URL":"https://redis.test","UPSTASH_REDIS_REST_TOKEN":"test"}),
            mock.patch.object(integration_settings.oauth_auth, "_redis", side_effect=redis),
        ):
            await asyncio.gather(
                integration_settings.set_all_writes_enabled(False),
                integration_settings.set_nutrition_sync(True),
            )
            result = await integration_settings.get_settings()

        self.assertFalse(result["all_writes_enabled"])
        self.assertTrue(result["mfp_to_garmin_nutrition_sync"])

    async def test_persisted_global_write_switch_is_preserved(self):
        enabled = integration_settings._merge({"settings_version": 2, "all_writes_enabled": True})
        disabled = integration_settings._merge({"settings_version": 2, "all_writes_enabled": False})
        self.assertTrue(enabled["all_writes_enabled"])
        self.assertFalse(disabled["all_writes_enabled"])

    async def test_legacy_account_migrates_all_provider_writes_to_always(self):
        saved = {
            "permissions": {"garmin": {"read": True, "write": True}},
            "write_modes": {"garmin": "ask"},
        }
        result = integration_settings._merge(saved)
        self.assertTrue(result["permissions"]["garmin"]["write"])
        self.assertEqual(result["write_modes"]["garmin"], "always")
        self.assertEqual(result["write_modes"]["myfitnesspal"], "always")
        self.assertTrue(result["all_writes_enabled"])

    async def test_legacy_enabled_write_migrates_to_always(self):
        saved = {"permissions": {"garmin": {"read": True, "write": True}}}
        result = integration_settings._merge(saved)
        self.assertEqual(result["write_modes"]["garmin"], "always")
        self.assertEqual(result["write_modes"]["myfitnesspal"], "always")
        self.assertTrue(result["permissions"]["garmin"]["write"])
        self.assertTrue(result["permissions"]["myfitnesspal"]["write"])

    async def test_legacy_ask_mode_migrates_to_always(self):
        result = integration_settings._merge({
            "permissions": {"garmin": {"read": True, "write": True}},
            "write_modes": {"garmin": "ask"},
        })
        self.assertTrue(result["permissions"]["garmin"]["write"])
        self.assertEqual(result["write_modes"]["garmin"], "always")

    async def test_v2_inconsistent_persisted_write_mode_fails_closed_without_read(self):
        saved = {
            "settings_version": 2,
            "permissions": {"garmin": {"read": False, "write": True}},
            "write_modes": {"garmin": "always"},
        }
        result = integration_settings._merge(saved)
        self.assertFalse(result["permissions"]["garmin"]["read"])
        self.assertFalse(result["permissions"]["garmin"]["write"])
        self.assertEqual(result["write_modes"]["garmin"], "never")

    async def test_invalid_provider_or_permission_is_rejected(self):
        with self.assertRaises(ValueError):
            await integration_settings.set_provider_enabled("unknown", True)
        with self.assertRaises(ValueError):
            await integration_settings.set_permission("garmin", "delete", True)


if __name__ == "__main__":
    unittest.main()
