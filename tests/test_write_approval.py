import unittest
from unittest import mock

from api import index, request_identity


class ProviderWriteGateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.principal_token = request_identity.set_principal("approval-principal-a")
        self.scope_token = request_identity.set_scopes({"runfuel:read", "runfuel:write"})
        self.redis_store = {}

        async def redis(command):
            operation = command[0].upper()
            if operation == "SET":
                key, value = command[1], command[2]
                if "NX" in command:
                    if key in self.redis_store:
                        return None
                self.redis_store[key] = value
                return "OK"
            if operation == "GETDEL":
                return self.redis_store.pop(command[1], None)
            if operation == "EVAL":
                if "SADD" in command[1] and "SET" in command[1]:
                    if command[3] in self.redis_store:
                        return -1
                    self.redis_store[command[4]] = command[6]
                    return 1
                return 1
            raise AssertionError(f"Unexpected Redis operation: {operation}")

        self.redis_patch = mock.patch.object(index.oauth_auth, "_redis", side_effect=redis)
        self.redis_patch.start()
        self.settings_patch = mock.patch.object(
            index.integration_settings,
            "get_settings",
            new=mock.AsyncMock(return_value={
                "all_writes_enabled": True,
                "providers": {"garmin": True, "myfitnesspal": True},
                "permissions": {
                    "garmin": {"read": True, "write": True},
                    "myfitnesspal": {"read": True, "write": True},
                },
                "write_modes": {"garmin": "always", "myfitnesspal": "always"},
                "garmin_auth_mode": "garmin_connect",
            }),
        )
        self.settings_patch.start()

        self.calls = []

        async def write_example(value: str, approved: bool = False):
            self.calls.append((value, approved))
            return {"written": value, "approved": approved}

        self.add_tool_patch = mock.patch.object(index.mcp, "add_tool")
        self.add_tool = self.add_tool_patch.start()
        index._register_write_tool(
            write_example, name="test_write_example", provider="myfitnesspal",
        )
        self.guarded = self.add_tool.call_args.args[0]

    async def asyncTearDown(self):
        self.redis_patch.stop()
        self.settings_patch.stop()
        self.add_tool_patch.stop()
        request_identity.reset_scopes(self.scope_token)
        request_identity.reset_principal(self.principal_token)

    async def test_write_runs_without_chat_token_when_switches_are_on(self):
        result = await self.guarded(value="exact-value")
        self.assertEqual(result, {"written": "exact-value", "approved": True})
        self.assertEqual(self.calls, [("exact-value", True)])
        self.assertNotIn("operation_approval_token", str(self.guarded.__signature__))

    async def test_read_only_oauth_scope_blocks_before_provider_call(self):
        read_only_token = request_identity.set_scopes({"runfuel:read"})
        try:
            with self.assertRaisesRegex(PermissionError, "requires the OAuth scope 'runfuel:write'"):
                await self.guarded(value="exact-value")
        finally:
            request_identity.reset_scopes(read_only_token)
        self.assertEqual(self.calls, [])

    async def test_global_write_switch_off_blocks_before_provider_call(self):
        index.integration_settings.get_settings.return_value = {
            "all_writes_enabled": False,
            "providers": {"garmin": True, "myfitnesspal": True},
            "permissions": {
                "garmin": {"read": True, "write": True},
                "myfitnesspal": {"read": True, "write": True},
            },
            "write_modes": {"garmin": "always", "myfitnesspal": "always"},
            "garmin_auth_mode": "garmin_connect",
        }
        with self.assertRaisesRegex(PermissionError, "global write switch is OFF"):
            await self.guarded(value="exact-value")
        self.assertEqual(self.calls, [])

    async def test_provider_write_permission_off_blocks_before_provider_call(self):
        index.integration_settings.get_settings.return_value = {
            "all_writes_enabled": True,
            "providers": {"garmin": True, "myfitnesspal": True},
            "permissions": {
                "garmin": {"read": True, "write": True},
                "myfitnesspal": {"read": True, "write": False},
            },
            "write_modes": {"garmin": "always", "myfitnesspal": "never"},
            "garmin_auth_mode": "garmin_connect",
        }
        with self.assertRaisesRegex(PermissionError, "write permission is OFF"):
            await self.guarded(value="exact-value")
        self.assertEqual(self.calls, [])

    async def test_disabled_provider_blocks_before_provider_call(self):
        index.integration_settings.get_settings.return_value = {
            "all_writes_enabled": True,
            "providers": {"garmin": True, "myfitnesspal": False},
            "permissions": {
                "garmin": {"read": True, "write": True},
                "myfitnesspal": {"read": True, "write": True},
            },
            "write_modes": {"garmin": "always", "myfitnesspal": "always"},
            "garmin_auth_mode": "garmin_connect",
        }
        with self.assertRaisesRegex(PermissionError, "myfitnesspal is disabled"):
            await self.guarded(value="exact-value")
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()


class EffectiveProviderPermissionTests(unittest.IsolatedAsyncioTestCase):
    async def test_master_switch_off_is_reflected_in_effective_permissions(self):
        from api.full_read_write import RunFuelProviderVault

        settings = {
            "all_writes_enabled": False,
            "providers": {"garmin": True, "myfitnesspal": True},
            "permissions": {
                "garmin": {"read": True, "write": True},
                "myfitnesspal": {"read": True, "write": True},
            },
            "garmin_auth_mode": "garmin_connect",
        }
        vault = object.__new__(RunFuelProviderVault)
        with mock.patch(
            "api.integration_settings.get_settings",
            new=mock.AsyncMock(return_value=settings),
        ):
            result = await vault.get_permissions("principal-a", "garmin")

        self.assertTrue(result["read_enabled"])
        self.assertFalse(result["write_enabled"])

    async def test_master_switch_on_preserves_provider_write_permission(self):
        from api.full_read_write import RunFuelProviderVault

        settings = {
            "all_writes_enabled": True,
            "providers": {"garmin": True, "myfitnesspal": True},
            "permissions": {
                "garmin": {"read": True, "write": True},
                "myfitnesspal": {"read": True, "write": True},
            },
            "garmin_auth_mode": "garmin_connect",
        }
        vault = object.__new__(RunFuelProviderVault)
        with mock.patch(
            "api.integration_settings.get_settings",
            new=mock.AsyncMock(return_value=settings),
        ):
            result = await vault.get_permissions("principal-a", "garmin")

        self.assertTrue(result["read_enabled"])
        self.assertTrue(result["write_enabled"])
