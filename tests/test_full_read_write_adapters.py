import time
import unittest
from unittest import mock

from cryptography.fernet import Fernet

from api import full_read_write, integration_settings, request_identity


class FullReadWriteAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_mfp_service_reuses_existing_runfuel_native_token_vault(self):
        record = {
            "access_token": "existing-access-token",
            "refresh_token": "existing-refresh-token",
            "expires_at": time.time() + 3600,
            "domain_user_id": "existing-mfp-user",
        }
        with (
            mock.patch.object(full_read_write.mfp_native_vault, "get_token_record",
                              new=mock.AsyncMock(return_value=record)) as get_record,
            mock.patch.object(full_read_write, "MFPClient") as client,
        ):
            service = full_read_write.RunFuelMyFitnessPalService(mock.Mock())
            result = await service._client("principal-a")
        get_record.assert_awaited_once_with("principal-a")
        client.assert_called_once_with("existing-access-token", "existing-mfp-user")
        self.assertIs(result, client.return_value)


    async def test_changing_permissions_does_not_reenable_a_disabled_provider(self):
        principal_token = request_identity.set_principal("principal-a")
        try:
            set_provider = mock.AsyncMock()
            set_permission = mock.AsyncMock()
            with (
                mock.patch.object(full_read_write.token_manager, "_fernet",
                                  return_value=Fernet(Fernet.generate_key())),
                mock.patch.object(integration_settings, "set_provider_enabled",
                                  new=set_provider),
                mock.patch.object(integration_settings, "set_permission",
                                  new=set_permission),
            ):
                vault = full_read_write.RunFuelProviderVault()
                result = await vault.set_permissions(
                    "principal-a", "garmin", read_enabled=True, write_enabled=False,
                )
            set_provider.assert_not_awaited()
            self.assertEqual(set_permission.await_count, 2)
            self.assertEqual(result, {"read_enabled": True, "write_enabled": False})
        finally:
            request_identity.reset_principal(principal_token)

    async def test_garmin_permissions_require_selected_connect_mode(self):
        settings = {
            "all_writes_enabled": True,
            "providers": {"garmin": True, "myfitnesspal": True},
            "permissions": {
                "garmin": {"read": True, "write": True},
                "myfitnesspal": {"read": True, "write": False},
            },
            "garmin_auth_mode": "existing_api",
            "mfp_to_garmin_nutrition_sync": False,
        }
        with (
            mock.patch.object(full_read_write.token_manager, "_fernet",
                              return_value=__import__("cryptography.fernet", fromlist=["Fernet"]).Fernet(Fernet.generate_key())),
            mock.patch.object(integration_settings, "get_settings",
                              new=mock.AsyncMock(return_value=settings)),
        ):
            vault = full_read_write.RunFuelProviderVault()
            permissions = await vault.get_permissions("principal-a", "garmin")
        self.assertFalse(permissions["read_enabled"])
        self.assertFalse(permissions["write_enabled"])

    async def test_garmin_permissions_enable_after_explicit_mode_selection(self):
        settings = {
            "all_writes_enabled": True,
            "providers": {"garmin": True, "myfitnesspal": True},
            "permissions": {
                "garmin": {"read": True, "write": True},
                "myfitnesspal": {"read": True, "write": False},
            },
            "garmin_auth_mode": "garmin_connect",
            "mfp_to_garmin_nutrition_sync": False,
        }
        with (
            mock.patch.object(full_read_write.token_manager, "_fernet",
                              return_value=__import__("cryptography.fernet", fromlist=["Fernet"]).Fernet(Fernet.generate_key())),
            mock.patch.object(integration_settings, "get_settings",
                              new=mock.AsyncMock(return_value=settings)),
        ):
            vault = full_read_write.RunFuelProviderVault()
            permissions = await vault.get_permissions("principal-a", "garmin")
        self.assertTrue(permissions["read_enabled"])
        self.assertTrue(permissions["write_enabled"])


if __name__ == "__main__":
    unittest.main()
