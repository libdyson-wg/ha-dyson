"""Exercise setup and unload against simulated Home Assistant services."""

import asyncio
import importlib
import importlib.util
from pathlib import Path
import sys
import threading
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.mark.parametrize(
    ("submitted", "expected"), [(" 192.0.2.10 ", "192.0.2.10"), ("", None)]
)
def test_reconfigure_preserves_entry_and_changes_host(monkeypatch, submitted, expected):
    pytest.importorskip("libdyson")
    pytest.importorskip("voluptuous")

    def module(name, **attributes):
        result = ModuleType(name)
        result.__dict__.update(attributes)
        monkeypatch.setitem(sys.modules, name, result)
        return result

    class ConfigFlow:
        def __init_subclass__(cls, **kwargs):
            super().__init_subclass__()

    config_entries = module(
        "homeassistant.config_entries", ConfigFlow=ConfigFlow, CONN_CLASS_LOCAL_PUSH="local"
    )
    module("homeassistant", config_entries=config_entries)
    module("homeassistant.components")
    module("homeassistant.components.zeroconf", async_get_instance=AsyncMock())
    module(
        "homeassistant.const",
        CONF_HOST="host", CONF_NAME="name", CONF_EMAIL="email",
        CONF_PASSWORD="password", CONF_USERNAME="username",
    )
    module("homeassistant.exceptions", HomeAssistantError=type("HAError", (Exception,), {}))

    path = Path(__file__).parents[1] / "custom_components" / "dyson_local"
    module("dyson_flow_test", __path__=[str(path)])
    module("dyson_flow_test.cloud", __path__=[str(path / "cloud")])
    flow_module = importlib.import_module("dyson_flow_test.config_flow")
    flow = flow_module.DysonLocalConfigFlow()
    flow.context = {}
    original = {
        "serial": "serial", "credential": "credential",
        "device_type": "455", "host": "192.0.2.1",
    }
    entry = SimpleNamespace(title="Test Dyson", data=original.copy())
    flow._get_reconfigure_entry = Mock(return_value=entry)
    flow.async_show_form = Mock(side_effect=lambda **kwargs: kwargs)
    flow.async_update_reload_and_abort = Mock(return_value={"type": "abort"})

    form = asyncio.run(flow.async_step_reconfigure())
    assert form["data_schema"]({}) == {"host": "192.0.2.1"}
    assert flow.context["title_placeholders"] == {"name": "Test Dyson", "serial": "serial"}
    invalid = asyncio.run(flow.async_step_reconfigure({"host": "192.0.2.999"}))
    assert invalid["errors"] == {"base": "invalid_host"}
    assert invalid["data_schema"]({}) == {"host": "192.0.2.999"}
    flow.async_update_reload_and_abort.assert_not_called()
    assert asyncio.run(flow.async_step_reconfigure({"host": submitted})) == {"type": "abort"}
    flow.async_update_reload_and_abort.assert_called_once_with(
        entry, data_updates={"host": expected}
    )
    assert entry.data == original

    flow.async_update_reload_and_abort.reset_mock()
    entry.data = {**original, "host": "dyson.local"}
    asyncio.run(flow.async_step_reconfigure({"host": "dyson.local"}))
    flow.async_update_reload_and_abort.assert_called_once_with(
        entry, data_updates={"host": "dyson.local"}
    )

    entry.data = {"region": "US"}
    flow.async_abort = Mock(return_value={"reason": "not_a_device"})
    assert asyncio.run(flow.async_step_reconfigure()) == {"reason": "not_a_device"}
    flow.async_abort.assert_called_once_with(reason="not_a_device")


@pytest.mark.parametrize("discovered", [False, True])
@pytest.mark.parametrize("is_fan", [False, True])
def test_discovery_retry_and_unload(monkeypatch, discovered, is_fan):
    pytest.importorskip("libdyson")

    async def run():
        def module(name, **attributes):
            result = ModuleType(name)
            result.__dict__.update(attributes)
            monkeypatch.setitem(sys.modules, name, result)
            return result

        class FakeEntity:
            pass

        class FakeCoordinatorEntity(FakeEntity):
            def __init__(self, coordinator):
                self.coordinator = coordinator

            @property
            def available(self):
                return self.coordinator.last_update_success

        module("homeassistant")
        module("homeassistant.components")
        module(
            "homeassistant.components.sensor",
            SensorDeviceClass=SimpleNamespace(
                BATTERY="battery", HUMIDITY="humidity", TEMPERATURE="temperature",
                PM25="pm25", PM10="pm10", AQI="aqi", CO2="co2",
            ),
            SensorStateClass=SimpleNamespace(MEASUREMENT="measurement"),
            SensorEntity=type("SensorEntity", (FakeEntity,), {}),
        )
        module("homeassistant.components.zeroconf", async_get_instance=AsyncMock())
        module("homeassistant.config_entries", ConfigEntry=object, SOURCE_DISCOVERY="discovery")
        module(
            "homeassistant.const",
            CONF_HOST="host", CONF_NAME="name", EVENT_HOMEASSISTANT_STOP="stop",
            CONCENTRATION_MICROGRAMS_PER_CUBIC_METER="ug",
            CONCENTRATION_MILLIGRAMS_PER_CUBIC_METER="mg",
            CONCENTRATION_PARTS_PER_MILLION="ppm",
            PERCENTAGE="%", STATE_OFF="off",
            UnitOfTemperature=SimpleNamespace(CELSIUS="C"),
            UnitOfTime=SimpleNamespace(HOURS="h"),
        )
        module("homeassistant.core", HomeAssistant=object, callback=lambda fn: fn)
        module("homeassistant.exceptions", ConfigEntryNotReady=type("NotReady", (Exception,), {}))
        module("homeassistant.helpers")
        module(
            "homeassistant.helpers.entity",
            Entity=FakeEntity, EntityCategory=SimpleNamespace(DIAGNOSTIC="diagnostic"),
        )
        module(
            "homeassistant.helpers.update_coordinator",
            DataUpdateCoordinator=Mock(
                return_value=SimpleNamespace(async_shutdown=AsyncMock())
            ),
            CoordinatorEntity=FakeCoordinatorEntity,
            UpdateFailed=type("UpdateFailed", (Exception,), {}),
        )

        path = Path(__file__).parents[1] / "custom_components" / "dyson_local"
        spec = importlib.util.spec_from_file_location(
            "dyson_wg_test", path / "__init__.py", submodule_search_locations=[str(path)]
        )
        integration = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, integration)
        spec.loader.exec_module(integration)
        monkeypatch.setattr(sys.modules["dyson_wg_test.connection"], "RETRY_INTERVAL", 0.001)

        class Device:
            serial = "test-serial"
            is_connected = False

            def __init__(self):
                self.attempts = 0
                self.hosts = []
                self.listeners = []
                self.request_current_status = Mock()
                self.request_environmental_data = Mock()

            def connect(self, host):
                self.attempts += 1
                self.hosts.append(host)
                if self.attempts in (1, 3):
                    raise integration.DysonException("unavailable")
                self.is_connected = True

            def disconnect(self):
                self.is_connected = False

            def add_message_listener(self, listener):
                self.listeners.append(listener)

            def remove_message_listener(self, listener):
                self.listeners.remove(listener)

            def emit(self, connected):
                self.is_connected = connected
                for listener in list(self.listeners):
                    listener(integration.MessageType.STATE)

        class Discovery:
            def __init__(self):
                self._lock = threading.Lock()
                self._discovered = {}
                self._registered = {}
                self.stopped = False

            def start_discovery(self, zeroconf):
                pass

            def stop_discovery(self):
                self.stopped = True

            def register_device(self, device, callback):
                self._registered[device.serial] = callback
                if discovered:
                    callback("192.0.2.1")

        device = Device()
        discovery = Discovery()
        monkeypatch.setattr(integration, "get_device", lambda *_args: device)
        monkeypatch.setattr(
            integration, "Dyson360Eye", type("Eye", (), {}) if is_fan else Device
        )
        monkeypatch.setattr(integration, "UpdatingDysonDiscovery", lambda: discovery)
        monkeypatch.setattr(integration, "_async_get_platforms", lambda _device: ["fan"])
        entry = SimpleNamespace(
            entry_id="test-entry",
            data={"serial": device.serial, "credential": "test", "device_type": "test"},
        )
        config_entries = SimpleNamespace(
            async_forward_entry_setups=AsyncMock(),
            async_unload_platforms=AsyncMock(return_value=True),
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
        if discovered:
            hass.data[integration.DOMAIN]["device_ips"][device.serial] = "192.0.2.2"
        assert await integration.async_setup_entry(hass, entry)
        if discovered:
            for _ in range(100):
                if device.listeners:
                    break
                await asyncio.sleep(0.01)
            assert device.attempts == 2
            assert device.hosts == ["192.0.2.1", "192.0.2.1"]
            assert config_entries.async_forward_entry_setups.await_count == 1
            await asyncio.to_thread(device.emit, False)
            await asyncio.sleep(0)
            await asyncio.to_thread(device.emit, True)
            for _ in range(100):
                if device.request_current_status.called and (
                    not is_fan or device.request_environmental_data.called
                ):
                    break
                await asyncio.sleep(0.01)
            device.request_current_status.assert_called_once()
            assert device.request_environmental_data.call_count == (1 if is_fan else 0)
            if is_fan:
                sensor_module = importlib.import_module("dyson_wg_test.sensor")
                coordinator = SimpleNamespace(last_update_success=True)
                device.humidity = 50
                device.time_until_next_clean = 100
                humidity = sensor_module.DysonHumiditySensor(coordinator, device, "test")
                deep_clean = sensor_module.DysonNextDeepCleanSensor(device, "test")
                assert humidity.available and deep_clean.available
                device.is_connected = False
                assert not humidity.available and not deep_clean.available
                device.is_connected = True
                coordinator.last_update_success = False
                assert not humidity.available
                coordinator.last_update_success = True
                device.humidity = "OFF"
                assert not humidity.available

            discovery._registered[device.serial]("192.0.2.3")
            for _ in range(100):
                if device.attempts >= 4 and device.is_connected:
                    break
                await asyncio.sleep(0.01)
            assert device.hosts[-2:] == ["192.0.2.3", "192.0.2.3"]
            assert device.is_connected
            assert config_entries.async_forward_entry_setups.await_count == 1
            assert len(device.listeners) == 1

        assert await integration.async_unload_entry(hass, entry)
        assert not device.listeners
        assert not discovery._registered
        assert discovery.stopped
        assert hass.data[integration.DOMAIN]["discovery_count"] == 0
        assert not hass.data[integration.DOMAIN][integration.DATA_CONNECTIONS]

    asyncio.run(run())
