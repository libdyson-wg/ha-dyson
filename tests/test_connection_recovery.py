"""Tests for discovery retries and MQTT recovery."""

import asyncio
import importlib.util
import json
from pathlib import Path
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

path = Path(__file__).parents[1] / "custom_components" / "dyson_local" / "connection.py"
spec = importlib.util.spec_from_file_location("dyson_recovery", path)
connection_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(connection_module)


def test_discovery_updates_registered_devices_and_keeps_shared_zeroconf(monkeypatch, caplog):
    pytest.importorskip("libdyson")
    path = Path(__file__).parents[1] / "custom_components" / "dyson_local" / "discovery.py"
    spec = importlib.util.spec_from_file_location("dyson_discovery_test", path)
    discovery_module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(discovery_module)

    browser = Mock()
    browser_factory = Mock(return_value=browser)
    monkeypatch.setattr(discovery_module, "ServiceBrowser", browser_factory)
    zeroconf = Mock()
    discovery = discovery_module.UpdatingDysonDiscovery()
    discovery.start_discovery(zeroconf)
    listener = browser_factory.call_args.args[2]
    device = SimpleNamespace(serial="test-serial")
    callback = Mock()
    discovery.register_device(device, callback)
    service_type = discovery_module.TYPE_DYSON_FAN
    name = "455_test-serial._dyson_mqtt._tcp.local."

    zeroconf.get_service_info.return_value = None
    listener.add_service(zeroconf, service_type, name)
    assert "Unable to resolve" in caplog.text
    callback.assert_not_called()

    zeroconf.get_service_info.return_value = SimpleNamespace(
        type=service_type, name=name, addresses=[socket.inet_aton("192.0.2.1")]
    )
    listener.update_service(zeroconf, service_type, name)
    zeroconf.get_service_info.return_value.addresses = [socket.inet_aton("192.0.2.2")]
    listener.update_service(zeroconf, service_type, name)
    listener.update_service(zeroconf, service_type, name)
    assert [call.args[0] for call in callback.call_args_list] == [
        "192.0.2.1", "192.0.2.2"
    ]

    second_callback = Mock()
    discovery.register_device(device, second_callback)
    second_callback.assert_called_once_with("192.0.2.2")
    discovery.stop_discovery()
    browser.cancel.assert_called_once()
    zeroconf.close.assert_not_called()


def test_retry_uses_new_discovered_address_and_stops_on_close(monkeypatch):
    async def run():
        monkeypatch.setattr(connection_module, "RETRY_INTERVAL", 60)
        first_attempt = asyncio.Event()
        finish_attempt = asyncio.Event()

        async def connect(host):
            if host == "192.0.2.1":
                first_attempt.set()
                await finish_attempt.wait()
                return False
            return True

        connect_mock = AsyncMock(side_effect=connect)
        connection = connection_module.DiscoveredConnection(
            asyncio.get_running_loop(), connect_mock
        )
        connection.discovered("192.0.2.1")
        await first_attempt.wait()
        connection.discovered("192.0.2.2")
        await asyncio.sleep(0)
        finish_attempt.set()
        for _ in range(100):
            if connect_mock.await_count == 2:
                break
            await asyncio.sleep(0.01)
        assert [call.args[0] for call in connect_mock.await_args_list] == [
            "192.0.2.1",
            "192.0.2.2",
        ]
        await connection.close()
        connection.discovered("192.0.2.3")
        await asyncio.sleep(0)
        assert connect_mock.await_count == 2

    asyncio.run(run())


def test_close_waits_for_inflight_connection():
    async def run():
        started = asyncio.Event()
        finish = asyncio.Event()

        async def connect(_host):
            started.set()
            await finish.wait()
            return False

        connection = connection_module.DiscoveredConnection(
            asyncio.get_running_loop(), connect
        )
        connection.discovered("192.0.2.1")
        await started.wait()
        closing = asyncio.create_task(connection.close())
        await asyncio.sleep(0)
        assert connection.stopping and not closing.done()
        finish.set()
        await closing

    asyncio.run(run())


def test_new_address_during_successful_connection_is_not_lost():
    async def run():
        started = asyncio.Event()
        finish = asyncio.Event()

        async def connect(host):
            if host == "192.0.2.1":
                started.set()
                await finish.wait()
            return True

        connect_mock = AsyncMock(side_effect=connect)
        connection = connection_module.DiscoveredConnection(
            asyncio.get_running_loop(), connect_mock
        )
        connection.discovered("192.0.2.1")
        await started.wait()
        connection.discovered("192.0.2.2")
        await asyncio.sleep(0)
        finish.set()
        for _ in range(100):
            if connect_mock.await_count == 2:
                break
            await asyncio.sleep(0.01)
        assert [call.args[0] for call in connect_mock.await_args_list] == [
            "192.0.2.1", "192.0.2.2"
        ]
        await connection.close()

    asyncio.run(run())


def test_real_mqtt_client_recovers_and_requests_state(monkeypatch):
    dyson_device = pytest.importorskip("libdyson.dyson_device")
    mqtt = pytest.importorskip("paho.mqtt.client")

    class Device(dyson_device.DysonDevice):
        device_type = "455"
        _status_topic = "455/test/status/current"

        def _update_status(self, payload):
            pass

        def _request_first_data(self):
            return True

    async def run():
        connections = []
        request_received = asyncio.Event()

        async def broker(reader, writer):
            connections.append(writer)
            try:
                while True:
                    first = (await reader.readexactly(1))[0]
                    length = 0
                    multiplier = 1
                    while True:
                        byte = (await reader.readexactly(1))[0]
                        length += (byte & 127) * multiplier
                        multiplier *= 128
                        if not byte & 128:
                            break
                    body = await reader.readexactly(length)
                    packet_type = first >> 4
                    if packet_type == 1:
                        writer.write(b"\x20\x02\x00\x00")
                    elif packet_type == 8:
                        writer.write(b"\x90\x03" + body[:2] + b"\x00")
                    elif packet_type == 3:
                        topic_length = int.from_bytes(body[:2], "big")
                        if json.loads(body[2 + topic_length :])["msg"] == "REQUEST-CURRENT-STATE":
                            request_received.set()
                    elif packet_type == 12:
                        writer.write(b"\xd0\x00")
                    elif packet_type == 14:
                        break
                    await writer.drain()
            except asyncio.IncompleteReadError:
                pass
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(broker, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        original_connect = mqtt.Client.connect_async
        monkeypatch.setattr(
            mqtt.Client,
            "connect_async",
            lambda client, host, *args, **kwargs: original_connect(client, host, port=port),
        )
        device = Device("test", "credential")
        monitor = None
        try:
            await asyncio.to_thread(device.connect, "127.0.0.1")

            async def refresh():
                await asyncio.to_thread(device.request_current_status)

            monitor = connection_module.ReconnectRefresh(
                asyncio.get_running_loop(), device, refresh
            )
            connections[0].close()
            await asyncio.wait_for(request_received.wait(), timeout=10)
            assert len(connections) >= 2 and device.is_connected
        finally:
            if monitor is not None:
                await monitor.close()
            if device._mqtt_client is not None:
                await asyncio.to_thread(device.disconnect)
            server.close()
            await server.wait_closed()
            for writer in connections:
                writer.close()
                await writer.wait_closed()

    asyncio.run(run())
