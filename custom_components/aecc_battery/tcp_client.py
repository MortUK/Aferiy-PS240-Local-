"""AECC battery TCP protocol client."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from .tcp_manager import TCPClientManager

_LOGGER = logging.getLogger(__name__)

_GET_TIMEOUT = 10

_SAFE_DEVICE_MANAGEMENT_REGISTERS = [
    8,    # Master serial
    20,   # Model code
    21,   # Firmware version
    22,   # Hardware/protocol version
    31,   # Device clock
    61,   # ESP-IDF version
    76,   # Wi-Fi RSSI
    102,  # Paired device topology
    120,  # Third-party meter identity
    121,  # Third-party meter connection
]


class AeccTcpClient:
    def __init__(self, host: str, port: int, timeout: float = 5.0) -> None:
        self.host = host
        self.port = port
        self._manager = TCPClientManager.get_instance(host, port, timeout)
        self._serial = 0
        self._connected = False
        self._io_lock = asyncio.Lock()

    async def async_connect(self) -> None:
        # Reuse a healthy shared socket. Setup and coordinator initialization
        # both call async_connect, so opening unconditionally creates a second
        # connection to the same device.
        await self._manager.get_reader_writer()
        self._connected = True

    async def async_disconnect(self) -> None:
        await self._manager.close()
        self._connected = False

    async def async_reconnect(self) -> None:
        """Force a fresh TCP socket after a stale/empty response."""
        await self._manager.reconnect()
        self._connected = True

    # ── Public API ─────────────────────────────────────────────────────────

    async def get_energy_parameters(self) -> dict[str, Any] | None:
        return await self._get("EnergyParameter")

    async def get_control_parameters(self, register_addrs: list[int]) -> dict[str, Any] | None:
        return await self._get("Energycontrolparameters", {"RegControlAddr": register_addrs})

    async def set_control_parameters(self, register_values: dict[str, str]) -> dict[str, Any] | None:
        return await self._set("Energycontrolparameters", {"SetControlInfo": register_values})

    async def send_get(self, command: str, extra: dict | None = None) -> dict[str, Any] | None:
        return await self._get(command, extra)

    async def send_set(self, command: str, extra: dict | None = None) -> dict[str, Any] | None:
        return await self._set(command, extra)

    async def get_ems_register(self, reg_addr: Any) -> dict[str, Any] | None:
        return await self._get("DeviceManagement", {"RegDeviceManagementAddr": reg_addr})

    async def get_device_management_info(self) -> dict[str, Any] | None:
        """Read a fixed, non-sensitive DeviceManagement diagnostic set.

        Works on some AECC devices (e.g. Sunpura); times out on others (e.g. Lunergy).
        The allowlist intentionally excludes Wi-Fi name, password and local key
        registers. Uses a short timeout to avoid blocking setup.
        """
        payload: dict[str, Any] = {
            "Get": "DeviceManagement",
            "SerialNumber": self._next_serial(),
            "CommandSource": "HA",
            "RegDeviceManagementAddr": _SAFE_DEVICE_MANAGEMENT_REGISTERS,
        }
        async with self._io_lock:
            # The manager can time out while opening the socket, before the
            # response buffer is created. Keep the optional probe safe to
            # ignore in that case too.
            buffer = b""
            try:
                reader, writer = await self._manager.get_reader_writer()
                self._connected = True
                writer.write((json.dumps(payload) + "\n").encode("utf-8"))
                await writer.drain()
                async with asyncio.timeout(5):
                    while True:
                        chunk = await reader.read(4096)
                        if not chunk:
                            self._connected = False
                            await self._close_failed_connection()
                            return None
                        buffer += chunk
                        try:
                            return json.loads(buffer.decode("utf-8"))
                        except json.JSONDecodeError:
                            await asyncio.sleep(0.05)
            except TimeoutError:
                _LOGGER.debug(
                    "DeviceManagement probe timed out (%d bytes received): %.200s",
                    len(buffer),
                    buffer.decode("utf-8", errors="replace") if buffer else "(empty)",
                )
                self._connected = False
                await self._close_failed_connection()
                return None
            except (ConnectionResetError, OSError, asyncio.IncompleteReadError) as exc:
                _LOGGER.debug("DeviceManagement probe connection error: %s", exc)
                self._connected = False
                await self._close_failed_connection()
                return None
            except (json.JSONDecodeError, UnicodeDecodeError, ValueError, KeyError) as exc:
                _LOGGER.debug("DeviceManagement probe error: %s", exc)
                self._connected = False
                await self._close_failed_connection()
                return None

    # ── Low-level ──────────────────────────────────────────────────────────

    def _next_serial(self) -> int:
        self._serial += 1
        return self._serial

    async def _get(self, command: str, extra: dict | None = None) -> dict[str, Any] | None:
        payload: dict[str, Any] = {
            "Get": command,
            "SerialNumber": self._next_serial(),
            "CommandSource": "HA",
            **(extra or {}),
        }
        _LOGGER.debug("TX GET -> %s", command)
        async with self._io_lock:
            try:
                reader, writer = await self._manager.get_reader_writer()
                self._connected = True
                writer.write((json.dumps(payload) + "\n").encode("utf-8"))
                await writer.drain()
                result = await self._read_json(reader)
                if result is None:
                    _LOGGER.warning("GET %s returned no data - closing stale connection", command)
                    self._connected = False
                    await self._close_failed_connection()
                return result
            except (ConnectionResetError, OSError, asyncio.IncompleteReadError) as exc:
                _LOGGER.warning("GET %s connection error: %s - closing stale connection", command, exc)
                self._connected = False
                await self._close_failed_connection()
                return None
            except (json.JSONDecodeError, UnicodeDecodeError, ValueError, KeyError) as exc:
                _LOGGER.error("GET %s error: %s", command, exc, exc_info=True)
                return None

    async def _set(self, command: str, extra: dict | None = None) -> dict[str, Any] | None:
        """Send SET command and wait for acknowledgement from the battery."""
        payload: dict[str, Any] = {
            "Set": command,
            "SerialNumber": self._next_serial(),
            "CommandSource": "HA",
            **(extra or {}),
        }
        _LOGGER.debug("TX SET -> %s", json.dumps(payload))
        async with self._io_lock:
            try:
                reader, writer = await self._manager.get_reader_writer()
                self._connected = True
                writer.write((json.dumps(payload) + "\n").encode("utf-8"))
                await writer.drain()
                response = await self._read_json(reader)
                if response is None:
                    # The command may already have reached the device. Drop
                    # the stream, but never resend a SET automatically.
                    self._connected = False
                    await self._close_failed_connection()
                _LOGGER.debug("RX SET <- %s", response)
                return response
            except (ConnectionResetError, OSError, asyncio.IncompleteReadError) as exc:
                _LOGGER.warning("SET %s connection error: %s - closing stale connection", command, exc)
                self._connected = False
                await self._close_failed_connection()
                return None
            except (json.JSONDecodeError, UnicodeDecodeError, ValueError, KeyError) as exc:
                _LOGGER.error("SET %s error: %s", command, exc, exc_info=True)
                return None

    async def _close_failed_connection(self) -> None:
        """Discard a failed socket; the next request reconnects with backoff."""
        try:
            await self._manager.close()
        except (OSError, ConnectionError) as exc:
            _LOGGER.debug("Closing failed battery connection also failed: %s", exc)

    async def _read_json(self, reader: asyncio.StreamReader) -> dict[str, Any] | None:
        buffer = b""
        try:
            async with asyncio.timeout(_GET_TIMEOUT):
                while True:
                    chunk = await reader.read(4096)
                    if not chunk:
                        raise ConnectionResetError("Battery closed connection")
                    buffer += chunk
                    try:
                        data = json.loads(buffer.decode("utf-8"))
                        _LOGGER.debug("RX <- %s", data)
                        return data
                    except json.JSONDecodeError:
                        await asyncio.sleep(0.05)
        except TimeoutError:
            _LOGGER.warning(
                "GET timed out waiting for response (%d bytes received): %.300s",
                len(buffer),
                buffer.decode("utf-8", errors="replace") if buffer else "(empty)",
            )
            return None
