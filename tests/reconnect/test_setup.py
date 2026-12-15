"""Exercise integration setup with simulated discovery and MQTT failures."""

import asyncio
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.mark.parametrize("configured_host", [None, "192.0.2.1"])
@pytest.mark.parametrize("is_fan", [False, True])
def test_connection_retry_recovery_and_unload(monkeypatch, configured_host, is_fan):
    async def run():
        def module(name, **attributes):
            result = ModuleType(name)
            result.__dict__.update(attributes)
            monkeypatch.setitem(sys.modules, name, result)
            return result

        class DysonException(Exception):
            pass

        class FakeDevice:
            serial = "test-serial"

            def __init__(self):
                self.connect = Mock(
                    side_effect=[DysonException(), None]
                    if configured_host is None
                    else None
                )
                self.disconnect = Mock()
                self.is_connected = True
                self.request_current_status = Mock()
                self.request_environmental_data = Mock()
                self.listeners = []

            def add_message_listener(self, listener):
                self.listeners.append(listener)

            def remove_message_listener(self, listener):
                self.listeners.remove(listener)

            def emit(self, connected):
                self.is_connected = connected
                for listener in list(self.listeners):
                    listener("state")

        class Dyson360Eye(FakeDevice):
            pass

        class DysonFan(FakeDevice):
            pass

        class Discovery:
            def start_discovery(self, zeroconf):
                pass

            def register_device(self, device, callback):
                callback("192.0.2.1")

        device = DysonFan() if is_fan else Dyson360Eye()
        module(
            "libdyson",
            Dyson360Eye=Dyson360Eye,
            Dyson360Heurist=type("Dyson360Heurist", (), {}),
            DysonPureHotCool=type("DysonPureHotCool", (), {}),
            DysonPureHotCoolLink=type("DysonPureHotCoolLink", (), {}),
            DysonPureHumidifyCool=type("DysonPureHumidifyCool", (), {}),
            DysonPurifierHumidifyCoolFormaldehyde=type("Formaldehyde", (), {}),
            MessageType=SimpleNamespace(STATE="state"),
            get_device=Mock(return_value=device),
        )
        module("libdyson.discovery", DysonDiscovery=Discovery)
        module("libdyson.dyson_device", DysonDevice=Dyson360Eye)
        module("libdyson.exceptions", DysonException=DysonException)
        module("homeassistant")
        module("homeassistant.components")
        module("homeassistant.components.zeroconf", async_get_instance=AsyncMock())
        module("homeassistant.config_entries", ConfigEntry=object)
        module(
            "homeassistant.const",
            CONF_HOST="host",
            EVENT_HOMEASSISTANT_STOP="stop",
        )
        module("homeassistant.core", HomeAssistant=object, callback=lambda fn: fn)
        module("homeassistant.exceptions", ConfigEntryNotReady=type("NotReady", (Exception,), {}))
        module("homeassistant.helpers")
        module("homeassistant.helpers.entity", Entity=object)
        module(
            "homeassistant.helpers.update_coordinator",
            DataUpdateCoordinator=Mock(),
            UpdateFailed=type("UpdateFailed", (Exception,), {}),
        )

        path = Path(__file__).parents[2] / "custom_components" / "dyson_local"
        spec = importlib.util.spec_from_file_location(
            "dyson_retry_test", path / "__init__.py", submodule_search_locations=[str(path)]
        )
        integration = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, integration)
        spec.loader.exec_module(integration)
        monkeypatch.setattr(sys.modules["dyson_retry_test.connection"], "RETRY_INTERVAL", 0.001)
        entry_data = {"serial": "test-serial", "credential": "test", "device_type": "test"}
        if configured_host:
            entry_data["host"] = configured_host
        entry = SimpleNamespace(
            entry_id="test-entry",
            data=entry_data,
        )
        config_entries = SimpleNamespace(
            async_forward_entry_setup=AsyncMock(return_value=True),
            async_forward_entry_unload=AsyncMock(return_value=True),
        )

        async def executor(func, *args):
            return await asyncio.to_thread(func, *args)

        hass = SimpleNamespace(
            data={},
            loop=asyncio.get_running_loop(),
            bus=SimpleNamespace(async_listen_once=Mock()),
            config_entries=config_entries,
            async_add_executor_job=executor,
        )
        await integration.async_setup(hass, {})
        assert await integration.async_setup_entry(hass, entry)
        platform_count = 4 if is_fan else 3
        for _ in range(100):
            if config_entries.async_forward_entry_setup.await_count == platform_count:
                break
            await asyncio.sleep(0.01)
        assert device.connect.call_count == (2 if configured_host is None else 1)
        assert config_entries.async_forward_entry_setup.await_count == platform_count

        entity = integration.DysonEntity(device, "test")
        entity.schedule_update_ha_state = Mock()
        await entity.async_added_to_hass()
        environmental = integration.DysonEntity(device, "test environmental")
        environmental._MESSAGE_TYPE = "environmental"
        environmental.schedule_update_ha_state = Mock()
        await environmental.async_added_to_hass()
        await asyncio.to_thread(device.emit, False)
        assert not entity.available
        assert not environmental.available
        await asyncio.sleep(0)
        await asyncio.to_thread(device.emit, True)
        for _ in range(100):
            if device.request_current_status.called and (
                not is_fan or device.request_environmental_data.called
            ):
                break
            await asyncio.sleep(0.01)
        assert entity.available
        assert entity.schedule_update_ha_state.call_count == 2
        assert environmental.available
        assert environmental.schedule_update_ha_state.call_count == 2
        device.request_current_status.assert_called_once()
        assert device.request_environmental_data.call_count == (1 if is_fan else 0)
        device.remove_message_listener(entity._on_message)
        device.remove_message_listener(environmental._on_message)
        assert await integration.async_unload_entry(hass, entry)
        device.disconnect.assert_called_once()
        assert not device.listeners
        assert not hass.data["dyson_local"]["devices"]

    asyncio.run(run())
