"""Manage discovered connections and refresh recovered devices."""

import asyncio
import logging

_LOGGER = logging.getLogger(__name__)
RETRY_INTERVAL = 30


class DiscoveredConnection:
    """Retry a discovered address until setup succeeds or the entry unloads."""

    def __init__(self, loop, connect):
        self._loop = loop
        self._connect = connect
        self._host = None
        self._stopping = False
        self._wake = asyncio.Event()
        self._task = None

    def discovered(self, host):
        """Receive an address from the discovery thread."""
        self._loop.call_soon_threadsafe(self._start, host)

    def _start(self, host):
        if self._stopping:
            return
        changed = self._host != host
        self._host = host
        if self._task is None or (self._task.done() and changed):
            self._task = self._loop.create_task(self._run())
            self._task.add_done_callback(self._finished)
        elif changed and not self._task.done():
            self._wake.set()

    def _finished(self, task):
        if not task.cancelled() and (error := task.exception()) is not None:
            _LOGGER.error(
                "Unexpected error setting up discovered Dyson device",
                exc_info=(type(error), error, error.__traceback__),
            )

    async def _run(self):
        while not self._stopping:
            host = self._host
            self._wake.clear()
            if await self._connect(host):
                if self._host == host or self._stopping:
                    return
                continue
            if self._stopping:
                return
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=RETRY_INTERVAL)
            except asyncio.TimeoutError:
                pass

    async def close(self):
        """Stop retries and wait for an in-flight connection attempt."""
        self._stopping = True
        self._wake.set()
        if self._task is not None:
            await self._task

    @property
    def stopping(self):
        """Whether the entry is being unloaded."""
        return self._stopping

    @property
    def has_address(self):
        """Whether discovery has already supplied an address."""
        return self._host is not None


class ReconnectRefresh:
    """Refresh state after an established connection recovers."""

    def __init__(self, loop, device, refresh):
        self._loop = loop
        self._device = device
        self._refresh = refresh
        self._connected = device.is_connected
        self._closed = False
        self._pending = False
        self._task = None
        device.add_message_listener(self._on_message)
        self._on_message(None)

    def _on_message(self, _message):
        self._loop.call_soon_threadsafe(self._state_changed, self._device.is_connected)

    def _state_changed(self, connected):
        if self._closed:
            return
        reconnected = connected and not self._connected
        self._connected = connected
        if not reconnected:
            return
        self._pending = True
        if self._task is None or self._task.done():
            self._task = self._loop.create_task(self._run())
            self._task.add_done_callback(self._finished)

    async def _run(self):
        while self._pending and not self._closed:
            self._pending = False
            if self._device.is_connected:
                await self._refresh()

    def _finished(self, task):
        if not task.cancelled() and (error := task.exception()) is not None:
            _LOGGER.error(
                "Unexpected error refreshing reconnected Dyson device",
                exc_info=(type(error), error, error.__traceback__),
            )

    async def close(self):
        """Remove the listener and wait for any active refresh."""
        self._closed = True
        self._device.remove_message_listener(self._on_message)
        if self._task is not None:
            await self._task
