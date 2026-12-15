"""Verify recovery against libdyson's real MQTT callbacks."""

import asyncio
import importlib.util
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

dyson_device = pytest.importorskip("libdyson.dyson_device")
mqtt = pytest.importorskip("paho.mqtt.client")

path = (
    Path(__file__).parents[2]
    / "custom_components"
    / "dyson_local"
    / "connection.py"
)
spec = importlib.util.spec_from_file_location("dyson_connection_real", path)
connection_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(connection_module)


def test_real_library_disconnect_and_reconnect_requests_state():
    class Device(dyson_device.DysonDevice):
        device_type = "455"
        _status_topic = "455/test/status/current"

        def _update_status(self, payload):
            pass

    async def run():
        device = Device("test", "credential")
        client = Mock()
        device._mqtt_client = client
        device._connected.set()

        async def refresh():
            await asyncio.to_thread(device.request_current_status)

        monitor = connection_module.ReconnectRefresh(
            asyncio.get_running_loop(), device, refresh
        )
        await asyncio.to_thread(device._on_disconnect, client, None, 1)
        assert not device.is_connected
        await asyncio.to_thread(device._on_connect, client, None, None, 0)
        for _ in range(100):
            if client.publish.called:
                break
            await asyncio.sleep(0.01)
        assert device.is_connected
        client.subscribe.assert_called_once_with(device._status_topic)
        assert json.loads(client.publish.call_args.args[1])["msg"] == "REQUEST-CURRENT-STATE"
        await monitor.close()

    asyncio.run(run())


def test_real_mqtt_client_recovers_after_connection_drop(monkeypatch):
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
                        payload = body[2 + topic_length :]
                        if json.loads(payload)["msg"] == "REQUEST-CURRENT-STATE":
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

        def connect_to_test_broker(client, host, *args, **kwargs):
            return original_connect(client, host, port=port)

        monkeypatch.setattr(mqtt.Client, "connect_async", connect_to_test_broker)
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
            assert len(connections) >= 2
            assert device.is_connected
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
