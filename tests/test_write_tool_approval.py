import inspect
import unittest
from unittest import mock
from unittest.mock import AsyncMock

from api import index


class WriteToolApprovalTests(unittest.IsolatedAsyncioTestCase):
    def _registered(self, provider="myfitnesspal"):
        captured = []

        async def fake_write(item: str, approved: bool = False):
            return {"item": item, "approved": approved}

        with mock.patch.object(index.mcp, "add_tool",
                               side_effect=lambda fn, **kwargs: captured.append(fn)):
            index._register_write_tool(
                fake_write, name="test_provider_write", provider=provider
            )
        self.assertEqual(len(captured), 1)
        return captured[0]

    def _settings(self, mode):
        return {
            "all_writes_enabled": True,
            "providers": {"garmin": True, "myfitnesspal": True},
            "permissions": {
                "garmin": {"read": True, "write": mode != "never"},
                "myfitnesspal": {"read": True, "write": mode != "never"},
            },
            "write_modes": {"garmin": mode, "myfitnesspal": mode},
            "garmin_auth_mode": "garmin_connect",
        }

    async def test_ask_mode_exposes_approval_and_requires_literal_true(self):
        wrapped = self._registered()
        self.assertIn("approved", inspect.signature(wrapped).parameters)
        with (
            mock.patch.object(index.request_identity, "require_scope") as require_scope,
            mock.patch.object(index.request_identity, "get_principal", return_value="principal"),
            mock.patch.object(index.integration_settings, "get_settings",
                              new=AsyncMock(return_value=self._settings("ask"))),
        ):
            with self.assertRaisesRegex(PermissionError, "ASK"):
                await wrapped(item="banana")
            with self.assertRaisesRegex(PermissionError, "ASK"):
                await wrapped(item="banana", approved=1)
            result = await wrapped(item="banana", approved=True)

        self.assertEqual(result, {"item": "banana", "approved": True})
        self.assertEqual(require_scope.call_args_list, [mock.call("runfuel:write")] * 3)

    async def test_always_mode_supplies_approval_after_owner_enabled_it(self):
        wrapped = self._registered()
        with (
            mock.patch.object(index.request_identity, "require_scope"),
            mock.patch.object(index.request_identity, "get_principal", return_value="principal"),
            mock.patch.object(index.integration_settings, "get_settings",
                              new=AsyncMock(return_value=self._settings("always"))),
        ):
            result = await wrapped(item="banana")
        self.assertEqual(result, {"item": "banana", "approved": True})

    async def test_never_mode_and_global_kill_switch_block_provider_writes(self):
        wrapped = self._registered()
        never = self._settings("never")
        with (
            mock.patch.object(index.request_identity, "require_scope"),
            mock.patch.object(index.request_identity, "get_principal", return_value="principal"),
            mock.patch.object(index.integration_settings, "get_settings",
                              new=AsyncMock(return_value=never)),
        ):
            with self.assertRaises(PermissionError):
                await wrapped(item="banana", approved=True)

        killed = self._settings("always")
        killed["all_writes_enabled"] = False
        with (
            mock.patch.object(index.request_identity, "require_scope"),
            mock.patch.object(index.request_identity, "get_principal", return_value="principal"),
            mock.patch.object(index.integration_settings, "get_settings",
                              new=AsyncMock(return_value=killed)),
        ):
            with self.assertRaisesRegex(PermissionError, "global write switch"):
                await wrapped(item="banana")


if __name__ == "__main__":
    unittest.main()
