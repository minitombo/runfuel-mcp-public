import unittest
from unittest import mock

from cryptography.fernet import Fernet
from api import request_identity
from api.full_read_write import RunFuelProviderVault
from api import token_manager
from runfuel.security.storage import ProviderVault


class RunFuelProviderVaultGateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.principal_token = request_identity.set_principal("vault-gate-principal")
        self.scope_token = request_identity.set_scopes({"runfuel:read"})
        self.settings = {
            "all_writes_enabled": True,
            "providers": {"garmin": True, "myfitnesspal": True},
            "permissions": {
                "garmin": {"read": True, "write": True},
                "myfitnesspal": {"read": True, "write": True},
            },
            "write_modes": {"garmin": "ask", "myfitnesspal": "ask"},
            "garmin_auth_mode": "garmin_connect",
        }
        self.settings_patch = mock.patch(
            "api.full_read_write.integration_settings.get_settings",
            new=mock.AsyncMock(side_effect=lambda principal=None: self.settings),
        )
        self.settings_patch.start()
        self.fernet_patch = mock.patch.object(
            token_manager, "_fernet", return_value=Fernet(Fernet.generate_key()),
        )
        self.fernet_patch.start()
        self.base_gate = mock.AsyncMock()
        self.base_gate_patch = mock.patch.object(
            ProviderVault, "require_write", new=self.base_gate,
        )
        self.base_gate_patch.start()
        try:
            self.vault = RunFuelProviderVault()
        except Exception:
            self.base_gate_patch.stop()
            self.fernet_patch.stop()
            self.settings_patch.stop()
            request_identity.reset_scopes(self.scope_token)
            request_identity.reset_principal(self.principal_token)
            raise

    async def asyncTearDown(self):
        self.settings_patch.stop()
        self.fernet_patch.stop()
        self.base_gate_patch.stop()
        request_identity.reset_scopes(self.scope_token)
        request_identity.reset_principal(self.principal_token)

    async def test_provider_vault_rejects_missing_oauth_write_scope(self):
        with self.assertRaisesRegex(PermissionError, "runfuel:write"):
            await self.vault.require_write("vault-gate-principal", "myfitnesspal")
        self.base_gate.assert_not_awaited()

    async def test_provider_vault_enforces_master_switch_before_provider_gate(self):
        scope = request_identity.set_scopes({"runfuel:read", "runfuel:write"})
        try:
            self.settings["all_writes_enabled"] = False
            with self.assertRaisesRegex(PermissionError, "master write safety switch"):
                await self.vault.require_write("vault-gate-principal", "myfitnesspal")
            self.base_gate.assert_not_awaited()
        finally:
            request_identity.reset_scopes(scope)

    async def test_provider_vault_checks_scope_and_master_before_delegating(self):
        scope = request_identity.set_scopes({"runfuel:read", "runfuel:write"})
        try:
            await self.vault.require_write("vault-gate-principal", "myfitnesspal")
            self.base_gate.assert_awaited_once_with(
                "vault-gate-principal", "myfitnesspal",
            )
        finally:
            request_identity.reset_scopes(scope)

    async def test_provider_vault_rejects_settings_mutation_for_another_principal(self):
        with mock.patch(
            "api.full_read_write.integration_settings.set_permission",
            new=mock.AsyncMock(),
        ) as set_permission:
            with self.assertRaisesRegex(PermissionError, "authenticated RunFuel principal"):
                await self.vault.set_permissions(
                    "different-principal", "garmin",
                    read_enabled=True, write_enabled=True,
                )
            set_permission.assert_not_awaited()

        with mock.patch(
            "api.full_read_write.integration_settings.set_nutrition_sync",
            new=mock.AsyncMock(),
        ) as set_sync:
            with self.assertRaisesRegex(PermissionError, "authenticated RunFuel principal"):
                await self.vault.set_nutrition_bridge_enabled("different-principal", True)
            set_sync.assert_not_awaited()

    async def test_provider_vault_rejects_non_boolean_nutrition_sync_switch(self):
        with mock.patch(
            "api.full_read_write.integration_settings.set_nutrition_sync",
            new=mock.AsyncMock(),
        ) as set_sync:
            with self.assertRaisesRegex(ValueError, "must be boolean"):
                await self.vault.set_nutrition_bridge_enabled(
                    "vault-gate-principal", "false",
                )
            set_sync.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
