"""This module implements communication with BM6 device."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
import logging
from enum import Enum
from typing import Optional
from bleak import BleakClient
from bleak.backends.scanner import AdvertisementData
from bleak_retry_connector import establish_connection
from Crypto.Cipher import AES

from habluetooth import BaseHaScanner
from homeassistant.core import HomeAssistant
from homeassistant.components.bluetooth import (
    async_ble_device_from_address,
)

from .const import (
    CHARACTERISTIC_UUID_NOTIFY,
    CHARACTERISTIC_UUID_WRITE,
    CRYPT_KEY,
    BLEAK_CLIENT_TIMEOUT,
    GATT_DATA_REALTIME,
    GATT_NOTIFY_REALTIME_PREFIX,
)

_LOGGER = logging.getLogger(__name__)
CONNECT_TIMEOUT = 30
READ_TIMEOUT = 15
DISCONNECT_TIMEOUT = 10
ADVERTISEMENT_MAX_AGE = 120


class BM6RealTimeState(Enum):
    """Enumeration for BM6 device status."""

    BatteryOk = 0
    LowVoltage = 1
    Charging = 2


@dataclass
class BM6RealTimeData:
    """Class to store the real-time data read from the BM6 device."""

    Voltage: float = 0.0  # Battery voltage in V
    Temperature: int = 0  # Temperature in °C
    Percent: int = 0  # Percentage of power in %
    RapidAcceleration: int = 0
    RapidDeceleration: int = 0
    State: BM6RealTimeState = BM6RealTimeState.BatteryOk  # Status of the battery

    def __init__(self, data: str):
        """Initialize BM6ReadTimeData from a hex string."""
        self.Voltage = int(data[14:18], 16) / 100
        temperature_sign = int(data[6:8], 16)
        self.Temperature = int(data[8:10], 16)
        if temperature_sign == 1:
            self.Temperature = -self.Temperature
        self.Percent = int(data[12:14], 16)
        self.RapidAcceleration = int(data[18:22], 16)
        self.RapidDeceleration = int(data[22:26], 16)
        self.State = int(data[10:12], 16)


@dataclass
class BM6Firmware:
    """Class to store the firmware version of the BM6 device."""

    Version: str = None

    def __init__(self, data: str):
        """Initialize BM6Firmware with version data."""
        self.Version = data


@dataclass
class BM6Advertisement:
    """Class to store the advertisement data of the BM6 device."""

    RSSI: int = None
    Scanner: str = None

    def __init__(
        self,
        advertisement_data: Optional[AdvertisementData],
        ha_scanner: Optional[BaseHaScanner],
    ):
        """Initialize BM6Advertisement with advertisement data."""
        self.RSSI = advertisement_data.rssi if advertisement_data else None
        self.Scanner = ha_scanner.name if ha_scanner else None


@dataclass
class BM6Data:
    """Class to store all data read from the BM6 device."""

    Firmware: Optional[BM6Firmware] = None
    RealTime: Optional[BM6RealTimeData] = None
    Advertisement: Optional[BM6Advertisement] = None

    def __init__(
        self,
        advertisement_data: Optional[AdvertisementData],
        ha_scanner: Optional[BaseHaScanner],
    ):
        """Initialize BM6Data with advertisement data."""
        self.Advertisement = BM6Advertisement(advertisement_data, ha_scanner)


class BM6DeviceError(RuntimeError):
    """Raised when BM6 data cannot be read."""

    def __init__(
        self,
        message: str,
        *,
        attempted_scanner: str | None = None,
        candidate_scanners: list[str] | None = None,
    ) -> None:
        """Initialize a BM6 device error with Bluetooth routing diagnostics."""
        super().__init__(message)
        self.attempted_scanner = attempted_scanner
        self.candidate_scanners = candidate_scanners or []


class BM6InvalidDataError(BM6DeviceError): ...


class BM6Connector:
    """Own one persistent connection, including incomplete teardown."""

    def __init__(
        self,
        hass: HomeAssistant,
        address: str,
        bluetooth_scanner: str | None = None,
        is_shutdown: Callable[[], bool] | None = None,
    ):
        self.hass = hass
        self._address = address
        self._is_shutdown = is_shutdown or (lambda: False)
        self._client: BleakClient | None = None
        self._notify_started = False
        self._closing = False
        self._connection_count = 0
        self._connection_lock = asyncio.Lock()
        self._last_attempted_scanner: str | None = None
        self._response: asyncio.Future | None = None
        self._session = 0

    def _disconnected_callback(self, client: BleakClient) -> None:
        if self._client is not client:
            return
        self._notify_started = False
        if self._response is not None and not self._response.done():
            self._response.set_exception(BM6DeviceError("BM6 disconnected during read"))

    async def async_disconnect(self) -> None:
        async with self._connection_lock:
            await self._async_drop_client()

    async def _async_drop_client(self) -> None:
        """Keep ownership until teardown confirms that the link is down."""
        client = self._client
        if client is None:
            return
        self._closing = True
        self._session += 1
        self._notify_started = False
        try:
            async with asyncio.timeout(DISCONNECT_TIMEOUT):
                await client.disconnect()
        except Exception as err:
            if client.is_connected:
                raise BM6DeviceError(
                    "BM6 disconnect did not finish; replacement connection blocked"
                ) from err
        if client.is_connected:
            raise BM6DeviceError("BM6 link remains connected after disconnect")
        if self._client is client:
            self._client = None
        self._closing = False

    def _new_client(self, *args, **kwargs) -> BleakClient:
        """Capture ownership before establish_connection starts awaiting I/O."""
        if self._client is not None:
            raise BM6DeviceError("Previous BM6 client has not been released")
        self._client = BleakClient(*args, **kwargs)
        return self._client

    def _connection_metadata(self) -> BM6Advertisement:
        metadata = BM6Advertisement(None, None)
        # HA currently exposes the selected route only on its wrapper. This
        # guarded read is diagnostic only; it never affects connection routing.
        scanner = getattr(self._client, "_connected_scanner", None)
        if scanner is None:
            return metadata
        metadata.Scanner = scanner.name
        self._last_attempted_scanner = scanner.name
        timestamps = getattr(scanner, "discovered_device_timestamps", {})
        seen = timestamps.get(self._address)
        if seen is not None and 0 <= time.monotonic() - seen < ADVERTISEMENT_MAX_AGE:
            advertisement = scanner.get_discovered_device_advertisement_data(
                self._address
            )
            if advertisement:
                rssi = advertisement[1].rssi
                metadata.RSSI = rssi if rssi != -127 else None
        return metadata

    async def _async_connected_client(self) -> BleakClient:
        if self._closing:
            await self._async_drop_client()
        if self._client is not None:
            if self._client.is_connected:
                return self._client
            await self._async_drop_client()
        if self._is_shutdown():
            raise BM6DeviceError("BM6 is shutting down")
        device = async_ble_device_from_address(
            self.hass, self._address, connectable=True
        )
        if device is None:
            raise BM6DeviceError(f"Bluetooth device {self._address} not found")
        self._last_attempted_scanner = None
        async with asyncio.timeout(CONNECT_TIMEOUT):
            client = await establish_connection(
                self._new_client,
                device,
                f"BM6 {self._address}",
                disconnected_callback=self._disconnected_callback,
                max_attempts=1,
                timeout=BLEAK_CLIENT_TIMEOUT,
                use_services_cache=False,
            )
        if not client.is_connected:
            raise BM6DeviceError("BM6 disconnected while connecting")
        self._session += 1
        self._connection_count += 1
        metadata = self._connection_metadata()
        _LOGGER.info(
            "Established persistent BM6 connection to %s via %s (connection %s)",
            self._address,
            metadata.Scanner or "HA-selected route",
            self._connection_count,
        )
        return client

    def _encrypt(self, data: bytearray) -> bytes:
        return AES.new(CRYPT_KEY, AES.MODE_CBC, 16 * b"\0").encrypt(data)

    def _notify_callback(self, session: int, sender, data: bytearray) -> None:
        response = self._response
        if (
            self._is_shutdown()
            or session != self._session
            or response is None
            or response.done()
        ):
            return
        try:
            if not data or len(data) % 16:
                raise ValueError("Invalid encrypted BM6 packet length")
            message = AES.new(CRYPT_KEY, AES.MODE_CBC, 16 * b"\0").decrypt(data).hex()
            if not message.startswith(GATT_NOTIFY_REALTIME_PREFIX):
                return
            realtime = BM6RealTimeData(message)
            if not 1.0 <= realtime.Voltage <= 25.0:
                raise ValueError(f"Invalid BM6 voltage: {realtime.Voltage}")
        except (ValueError, IndexError) as err:
            # BM6 can echo a zero-filled response before its real sample.
            # Ignore invalid packets without extending the read deadline.
            _LOGGER.debug("Ignoring invalid BM6 packet from %s: %s", self._address, err)
            return
        response.set_result(realtime)

    async def _read(self) -> BM6Data:
        client = await self._async_connected_client()
        async with asyncio.timeout(READ_TIMEOUT):
            if not self._notify_started:
                session = self._session
                await client.start_notify(
                    CHARACTERISTIC_UUID_NOTIFY,
                    lambda sender, data: self._notify_callback(session, sender, data),
                )
                self._notify_started = True
            response = self._response = asyncio.get_running_loop().create_future()
            try:
                await client.write_gatt_char(
                    CHARACTERISTIC_UUID_WRITE,
                    self._encrypt(bytearray.fromhex(GATT_DATA_REALTIME)),
                    response=True,
                )
                realtime = await response
            finally:
                self._response = None
                if not response.done():
                    response.cancel()
                elif not response.cancelled():
                    response.exception()
        result = BM6Data(None, None)
        result.RealTime = realtime
        result.Advertisement = self._connection_metadata()
        return result

    async def get_data(self) -> BM6Data:
        async with self._connection_lock:
            if self._is_shutdown():
                raise BM6DeviceError("BM6 is shutting down")
            for attempt in range(2):
                try:
                    return await self._read()
                except asyncio.CancelledError:
                    # Unload will await disconnect under this same lock.
                    self._closing = self._client is not None
                    raise
                except Exception as err:
                    await self._async_drop_client()
                    if self._is_shutdown() or attempt:
                        raise BM6DeviceError(
                            f"BM6 read failed: {type(err).__name__}: {err}",
                            attempted_scanner=self._last_attempted_scanner,
                        ) from err
                    _LOGGER.info(
                        "BM6 read failed at %s; requesting a fresh HA route",
                        self._address,
                    )
        raise BM6DeviceError("BM6 read did not complete")

    def get_diagnostic_data(self) -> dict:
        metadata = self._connection_metadata()
        return {
            "connected": bool(self._client and self._client.is_connected),
            "cleanup_pending": self._closing,
            "connection_count": self._connection_count,
            "scanner": metadata.Scanner,
            "rssi": metadata.RSSI,
            "notifications_started": self._notify_started,
            "read_in_progress": self._connection_lock.locked(),
        }
