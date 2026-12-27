"""Offline regression tests for the AiDot coordinator error and cleanup paths."""

import importlib
import json
import sys
import types
import unittest
from pathlib import Path

import aiohttp
from aidot.exceptions import AidotAuthFailed


COMPONENT = Path(__file__).parents[1] / "custom_components" / "aidot"


class ConfigEntryAuthFailed(Exception):
    """Home Assistant auth failure stub."""


class UpdateFailed(Exception):
    """Home Assistant coordinator failure stub."""


def module(name, **attributes):
    result = types.ModuleType(name)
    for key, value in attributes.items():
        setattr(result, key, value)
    sys.modules[name] = result
    if "." in name:
        parent, child = name.rsplit(".", 1)
        parent_module = sys.modules.get(parent) or module(parent)
        setattr(parent_module, child, result)
    return result


class CoordinatorBase:
    def __init__(self, *args, **kwargs):
        pass

    def __class_getitem__(cls, item):
        return cls

    async def _async_setup(self):
        pass


def install_home_assistant_stubs():
    for name in list(sys.modules):
        if name.startswith("homeassistant"):
            sys.modules.pop(name)
    module("homeassistant")
    module("homeassistant.config_entries", ConfigEntry=type("ConfigEntry", (), {}))
    module("homeassistant.core", HomeAssistant=type("HomeAssistant", (), {}), callback=lambda func: func)
    module("homeassistant.exceptions", ConfigEntryAuthFailed=ConfigEntryAuthFailed)
    module("homeassistant.helpers")
    module("homeassistant.helpers.device_registry", async_entries_for_config_entry=lambda registry, entry_id: [])
    module("homeassistant.helpers.aiohttp_client", async_get_clientsession=lambda hass: None)
    module("homeassistant.helpers.update_coordinator", DataUpdateCoordinator=CoordinatorBase, UpdateFailed=UpdateFailed)


class FakeClient:
    def __init__(self, error):
        self.error = error

    async def async_get_all_device(self):
        raise self.error


class TestCoordinatorOffline(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        install_home_assistant_stubs()
        package = types.ModuleType("aidot_offline")
        package.__path__ = [str(COMPONENT)]
        sys.modules["aidot_offline"] = package
        source = importlib.import_module("aidot_offline.coordinator")
        cls.coordinator = source.AidotDeviceManagerCoordinator

    def instance(self, error):
        result = self.coordinator.__new__(self.coordinator)
        result.client = FakeClient(error)
        result.device_coordinators = {}
        result.config_entry = types.SimpleNamespace(entry_id="entry")
        result.hass = types.SimpleNamespace()
        return result

    async def test_auth_failure_requires_reauthentication(self):
        with self.assertRaises(ConfigEntryAuthFailed):
            await self.instance(AidotAuthFailed("expired"))._async_update_data()

    async def test_401_requires_reauthentication(self):
        request = aiohttp.RequestInfo(url="https://offline.invalid", method="GET", headers={}, real_url="https://offline.invalid")
        error = aiohttp.ClientResponseError(request_info=request, history=(), status=401)
        with self.assertRaises(ConfigEntryAuthFailed):
            await self.instance(error)._async_update_data()

    async def test_non_auth_http_failure_is_update_failure(self):
        request = aiohttp.RequestInfo(url="https://offline.invalid", method="GET", headers={}, real_url="https://offline.invalid")
        error = aiohttp.ClientResponseError(request_info=request, history=(), status=500)
        with self.assertRaises(UpdateFailed):
            await self.instance(error)._async_update_data()

    def test_manifest_and_unique_identifier_contract(self):
        manifest = json.loads((COMPONENT / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], "1.1.62")
        self.assertEqual(manifest["requirements"], ["python-aidot==0.3.60"])
        light = (COMPONENT / "light.py").read_text(encoding="utf-8")
        self.assertIn("self._attr_unique_id = coordinator.device_client.info.dev_id", light)

    def test_component_sources_compile_on_python_3(self):
        for source in COMPONENT.rglob("*.py"):
            compile(source.read_text(encoding="utf-8"), str(source), "exec")

    def test_removed_devices_keep_shared_registry_entries(self):
        source = (COMPONENT / "coordinator.py").read_text(encoding="utf-8")
        self.assertIn("async_update_device(", source)
        self.assertIn("remove_config_entry_id=self.config_entry.entry_id", source)
        self.assertNotIn("async_remove_device(device.id)", source)


if __name__ == "__main__":
    unittest.main()
