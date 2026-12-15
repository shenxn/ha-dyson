"""Tests for discovery connection retries, without Home Assistant fixtures."""

import asyncio
import importlib.util
from pathlib import Path
from unittest.mock import AsyncMock

path = (
    Path(__file__).parents[2]
    / "custom_components"
    / "dyson_local"
    / "connection.py"
)
spec = importlib.util.spec_from_file_location("dyson_connection", path)
connection_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(connection_module)


def test_retries_failed_connection_and_stops_after_success(monkeypatch):
    async def run():
        monkeypatch.setattr(connection_module, "RETRY_INTERVAL", 0.001)
        connect = AsyncMock(side_effect=[False, False, True])
        connection = connection_module.DiscoveredConnection(
            asyncio.get_running_loop(), connect
        )
        connection.discovered("192.0.2.1")
        await asyncio.sleep(0.03)
        await connection.close()
        assert connect.await_count == 3
        connect.assert_awaited_with("192.0.2.1")

    asyncio.run(run())


def test_close_stops_retries_and_ignores_late_discovery(monkeypatch):
    async def run():
        monkeypatch.setattr(connection_module, "RETRY_INTERVAL", 0.01)
        connect = AsyncMock(return_value=False)
        connection = connection_module.DiscoveredConnection(
            asyncio.get_running_loop(), connect
        )
        connection.discovered("192.0.2.1")
        await asyncio.sleep(0.001)
        await connection.close()
        connection.discovered("192.0.2.1")
        await asyncio.sleep(0.03)
        assert connect.await_count == 1

    asyncio.run(run())


def test_close_waits_for_inflight_attempt_and_duplicate_discovery():
    async def run():
        started = asyncio.Event()
        finish = asyncio.Event()

        async def connect(host):
            started.set()
            await finish.wait()
            return True

        connect_mock = AsyncMock(side_effect=connect)
        connection = connection_module.DiscoveredConnection(
            asyncio.get_running_loop(), connect_mock
        )
        connection.discovered("192.0.2.1")
        connection.discovered("192.0.2.1")
        await started.wait()
        closing = asyncio.create_task(connection.close())
        await asyncio.sleep(0)
        assert not closing.done()
        assert connection.stopping
        finish.set()
        await closing
        assert connect_mock.await_count == 1

    asyncio.run(run())


def test_reconnect_refresh_coalesces_messages_and_cleans_up():
    async def run():
        class Device:
            is_connected = True

            def __init__(self):
                self.listeners = []

            def add_message_listener(self, listener):
                self.listeners.append(listener)

            def remove_message_listener(self, listener):
                self.listeners.remove(listener)

            def emit(self, connected):
                self.is_connected = connected
                for listener in list(self.listeners):
                    listener("state")

        device = Device()
        started = asyncio.Event()
        finish = asyncio.Event()

        async def refresh():
            started.set()
            await finish.wait()

        refresh_mock = AsyncMock(side_effect=refresh)
        monitor = connection_module.ReconnectRefresh(
            asyncio.get_running_loop(), device, refresh_mock
        )
        await asyncio.sleep(0)
        device.emit(False)
        device.emit(True)
        await started.wait()
        device.emit(True)
        device.emit(False)
        device.emit(True)
        await asyncio.sleep(0)
        finish.set()
        await asyncio.sleep(0.01)
        assert refresh_mock.await_count == 2
        await monitor.close()
        device.emit(False)
        device.emit(True)
        await asyncio.sleep(0)
        assert refresh_mock.await_count == 2
        assert not device.listeners

    asyncio.run(run())


def test_reconnect_close_waits_for_refresh():
    async def run():
        device = type("Device", (), {})()
        device.is_connected = True
        device.add_message_listener = lambda listener: None
        device.remove_message_listener = lambda listener: None
        started = asyncio.Event()
        finish = asyncio.Event()

        async def refresh():
            started.set()
            await finish.wait()

        monitor = connection_module.ReconnectRefresh(
            asyncio.get_running_loop(), device, refresh
        )
        monitor._state_changed(False)
        monitor._state_changed(True)
        await started.wait()
        closing = asyncio.create_task(monitor.close())
        await asyncio.sleep(0)
        assert not closing.done()
        finish.set()
        await closing

    asyncio.run(run())
