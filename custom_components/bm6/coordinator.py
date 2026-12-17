"""
This module contains the BM6DataUpdateCoordinator class, which manages fetching data from the BM6 device.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .utils import convert_temperature
from .battery import Battery
from .battery_curves import get_battery_curve, async_load_battery_curves
from .bm6_connect import BM6Connector, BM6Data, BM6DeviceError
from .const import (
    CONF_TEMPERATURE_UNIT,
    CONF_TARGET_VOLTAGE,
    DEFAULT_UPDATE_INTERVAL,
    DEFAULT_TARGET_VOLTAGE,
    DOMAIN,
    CONF_DEVICE_ADDRESS,
    CONF_UPDATE_INTERVAL,
    CONF_VOLTAGE_OFFSET,
    CONF_TEMPERATURE_OFFSET,
    CONF_BLUETOOTH_SCANNER,
    KEY_BLUETOOTH_SCANNER,
    KEY_CHARGING,
    KEY_CVR_MAX,
    KEY_CVR_MIN,
    KEY_DVR_MAX,
    KEY_DVR_MIN,
    KEY_DEVICE_PERCENTAGE,
    KEY_RAPID_ACCELERATION,
    KEY_RAPID_DECELERATION,
    KEY_RAW_VOLTAGE_WINDOW,
    KEY_STATE_ALGORITHM,
    KEY_PERCENTAGE,
    KEY_POWER_DIRECTION,
    KEY_RSSI,
    KEY_SOC_MAX,
    KEY_SOC_MIN,
    KEY_SOD_MAX,
    KEY_SOD_MIN,
    KEY_SOC_VOLTAGE,
    KEY_STATE,
    KEY_DEVICE_STATE,
    KEY_TEMPERATURE_CORRECTED,
    KEY_TEMPERATURE_DEVICE,
    KEY_TEMPERATURE_UNIT,
    KEY_TARGET_VOLTAGE,
    KEY_VOLTAGE_CORRECTED,
    KEY_VOLTAGE_CHANGE,
    KEY_VOLTAGE_DEVICE,
    KEY_VOLTAGE_TREND,
    KEY_VOLTAGE_TO_TARGET,
)

if TYPE_CHECKING:
    from . import BM6ConfigEntry

_LOGGER = logging.getLogger(__name__)
STORAGE_VERSION = 1
KEY_SOC_ANCHOR_PERCENTAGE = "soc_anchor_percentage"
KEY_SOC_RATE_LIMITED = "soc_rate_limited"
KEY_SOC_LAST_UPDATED_TS = "soc_last_updated_ts"
KEY_SOC_MAX_CHANGE = "soc_max_change"
KEY_AVAILABLE = "available"
KEY_LAST_SUCCESSFUL_UPDATE = "last_successful_update"
KEY_LAST_READ_ERROR = "last_read_error"
KEY_CONSECUTIVE_FAILURES = "consecutive_failures"
KEY_STALE_SECONDS = "stale_seconds"

MAX_DISCHARGE_PERCENT_PER_MINUTE = 0.8
MAX_CHARGE_PERCENT_PER_MINUTE = 1.0
MAX_STEADY_PERCENT_PER_MINUTE = 0.6
MAX_SOC_OUTAGE_INTERVAL_MULTIPLIER = 1.5
STALE_AFTER_SECONDS = 90
MIN_STALE_AFTER_SECONDS = 180
BACKOFF_BASE_SECONDS = 90
BACKOFF_MAX_SECONDS = 300


class BM6DataUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching data from the BM6 device."""

    def __init__(self, hass: HomeAssistant, config_entry: BM6ConfigEntry) -> None:
        """Initialize the coordinator."""
        self.hass = hass
        self.config_entry = config_entry
        self.device_address = config_entry.data[CONF_DEVICE_ADDRESS]
        self._battery = Battery(config_entry.data)
        self._previous_raw_voltage: float | None = None
        self._raw_voltage_window: list[float] = []
        self._consecutive_failures = 0
        self._last_successful_update: float | None = None
        self._next_read_after = 0.0
        self._update_lock = asyncio.Lock()
        self._active_refresh_task: asyncio.Task | None = None
        self._connector = BM6Connector(
            hass=self.hass,
            address=self.device_address,
            bluetooth_scanner=self.preferred_bluetooth_scanner(),
            is_shutdown=lambda: self._shutdown,
        )
        self._snapshot_store = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}_{config_entry.entry_id}_last_data"
        )
        self._shutdown = False
        self._remove_stale_timer = None
        self._settings = dict(config_entry.data) | dict(config_entry.options)
        self._refresh_task: asyncio.Task | None = None
        self._remove_start_listener = None
        self._configured_update_interval = timedelta(
            seconds=self.config_value(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)
        )
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=(
                self._configured_update_interval
                if getattr(hass, "is_running", False)
                else None
            ),
            config_entry=config_entry,
        )
        self._restore_task = self.hass.async_create_task(
            self._async_restore_runtime_snapshot()
        )

        if self.update_interval is None:
            self._remove_start_listener = hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STARTED,
                self._async_enable_polling_after_start,
            )
            config_entry.async_on_unload(self._async_remove_start_listener)

    async def async_shutdown(self) -> None:
        """Stop polling and cancel outstanding refresh work."""
        self._shutdown = True
        self.update_interval = None
        self._async_remove_start_listener()
        if self._refresh_task is not None and not self._refresh_task.done():
            self._refresh_task.cancel()
            try:
                await self._refresh_task
            except asyncio.CancelledError:
                pass
        self._refresh_task = None
        active_refresh_task = self._active_refresh_task
        current_task = asyncio.current_task()
        if (
            active_refresh_task is not None
            and active_refresh_task is not current_task
            and not active_refresh_task.done()
        ):
            active_refresh_task.cancel()
            try:
                await active_refresh_task
            except asyncio.CancelledError:
                pass
        if not self._restore_task.done():
            self._restore_task.cancel()
            try:
                await self._restore_task
            except asyncio.CancelledError:
                pass
        try:
            await self._connector.async_disconnect()
        except Exception:
            self._expire_cached_data(None)
            raise
        if self._remove_stale_timer:
            self._remove_stale_timer()
            self._remove_stale_timer = None
        await super().async_shutdown()

    @callback
    def _async_remove_start_listener(self) -> None:
        """Remove the startup listener only if it has not already fired."""
        if self._remove_start_listener is None:
            return
        remove_start_listener = self._remove_start_listener
        self._remove_start_listener = None
        remove_start_listener()

    @callback
    def _async_enable_polling_after_start(self, _event: Event | None = None) -> None:
        """Enable BLE polling after startup is complete."""
        self._remove_start_listener = None
        if self._shutdown:
            return
        self.update_interval = self._configured_update_interval
        self.config_entry.async_on_unload(
            async_call_later(
                self.hass,
                15,
                self._async_request_delayed_refresh,
            )
        )

    @callback
    def _async_request_delayed_refresh(self, _now) -> None:
        """Request the first BLE refresh after startup from the event loop."""
        if self._shutdown:
            return
        self._refresh_task = self.hass.async_create_task(self.async_request_refresh())

    def config_value(self, key: str, default=None):
        """Return the current config value, allowing number entities to override it."""
        return self.config_entry.options.get(
            key, self.config_entry.data.get(key, default)
        )

    def preferred_bluetooth_scanner(self) -> str | None:
        """Return the configured scanner lock, or automatic routing if unset."""
        return self.config_value(CONF_BLUETOOTH_SCANNER)

    def _refresh_battery_config(self) -> None:
        """Rebuild battery metadata after options/data changes."""
        config = dict(self.config_entry.data)
        config.update(self.config_entry.options)
        self._battery = Battery(config)

    def async_apply_update_interval(self, seconds: int) -> None:
        """Apply a changed BLE polling interval without restarting Home Assistant."""
        self._configured_update_interval = timedelta(seconds=seconds)
        if not self._shutdown and self.update_interval is not None:
            self.update_interval = self._configured_update_interval
        self._arm_stale_timer()

    async def async_apply_options(self) -> None:
        """Apply configuration changes on the existing coordinator."""
        settings = dict(self.config_entry.data) | dict(self.config_entry.options)
        if settings.get(CONF_DEVICE_ADDRESS) != self.device_address:
            await self.hass.config_entries.async_reload(self.config_entry.entry_id)
            return
        self.async_apply_update_interval(
            int(settings.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL))
        )
        changed = {
            key
            for key in settings.keys() | self._settings.keys()
            if settings.get(key) != self._settings.get(key)
        }
        self._settings = settings
        if changed - {CONF_UPDATE_INTERVAL, CONF_BLUETOOTH_SCANNER}:
            self.async_apply_local_settings()

    def data_is_fresh(self) -> bool:
        return (
            self._last_successful_update is not None
            and time.time() - self._last_successful_update < self._stale_after_seconds()
        )

    @callback
    def _arm_stale_timer(self) -> None:
        if self._remove_stale_timer:
            self._remove_stale_timer()
            self._remove_stale_timer = None
        if self._last_successful_update is None or self._shutdown:
            return
        remaining = self._stale_after_seconds() - (
            time.time() - self._last_successful_update
        )
        self._remove_stale_timer = async_call_later(
            self.hass, max(0, remaining), self._expire_cached_data
        )

    @callback
    def _expire_cached_data(self, _now) -> None:
        """Expire states even when Bluetooth polling has not returned."""
        self._remove_stale_timer = None
        if not self._shutdown and self.data_is_fresh():
            self._arm_stale_timer()
            return
        if not isinstance(self.data, dict):
            return
        self.data = dict(self.data) | {
            KEY_AVAILABLE: False,
            KEY_STALE_SECONDS: (
                round(time.time() - self._last_successful_update)
                if self._last_successful_update is not None
                else None
            ),
        }
        self.async_update_listeners()

    def _stale_after_seconds(self) -> int:
        """Return how long cached BM6 data should remain available."""
        interval_seconds = int(self._configured_update_interval.total_seconds())
        return max(MIN_STALE_AFTER_SECONDS, interval_seconds * 3)

    def _failure_backoff_seconds(self) -> int:
        """Return bounded exponential backoff for repeated connection failures."""
        if self._consecutive_failures <= 0:
            return 0
        return min(
            BACKOFF_MAX_SECONDS,
            BACKOFF_BASE_SECONDS * (2 ** min(self._consecutive_failures - 1, 4)),
        )

    async def _async_restore_runtime_snapshot(self) -> None:
        """Restore last good BM6 data without reading Bluetooth during startup."""
        if self._shutdown:
            return
        stored_data = await self._snapshot_store.async_load()
        if (
            self._shutdown
            or self._last_successful_update is not None
            or not isinstance(stored_data, dict)
            or stored_data.get(KEY_VOLTAGE_DEVICE) is None
        ):
            return
        self._previous_raw_voltage = stored_data.get(KEY_VOLTAGE_DEVICE)
        raw_voltage_window = stored_data.get(KEY_RAW_VOLTAGE_WINDOW)
        if isinstance(raw_voltage_window, list):
            self._raw_voltage_window = [
                float(voltage)
                for voltage in raw_voltage_window[-8:]
                if isinstance(voltage, (int, float))
            ]
        elif self._previous_raw_voltage is not None:
            self._raw_voltage_window = [float(self._previous_raw_voltage)]
        self._last_successful_update = stored_data.get(KEY_LAST_SUCCESSFUL_UPDATE)
        stale_seconds = (
            round(time.time() - self._last_successful_update)
            if isinstance(self._last_successful_update, (int, float))
            else None
        )
        stored_data[KEY_AVAILABLE] = (
            stale_seconds is not None and stale_seconds < self._stale_after_seconds()
        )
        stored_data[KEY_LAST_READ_ERROR] = (
            "Restored last BM6 data; waiting for a live Bluetooth read"
        )
        stored_data[KEY_CONSECUTIVE_FAILURES] = 0
        stored_data[KEY_STALE_SECONDS] = stale_seconds
        # Preserve the estimate and its timestamp; loading is not a new sample.
        self.async_set_updated_data(stored_data)
        self._arm_stale_timer()

    @staticmethod
    def _interpolate_voltage_curve(
        voltage: float, curve: tuple[tuple[float, float], ...]
    ) -> float:
        """Return percentage by interpolating between voltage curve points."""
        if voltage >= curve[0][0]:
            return curve[0][1]
        if voltage <= curve[-1][0]:
            return curve[-1][1]

        for (upper_voltage, upper_percent), (
            lower_voltage,
            lower_percent,
        ) in zip(curve, curve[1:]):
            if lower_voltage <= voltage <= upper_voltage:
                voltage_span = upper_voltage - lower_voltage
                if voltage_span <= 0:
                    return lower_percent
                ratio = (voltage - lower_voltage) / voltage_span
                return round(lower_percent + ratio * (upper_percent - lower_percent), 1)

        return 0.0

    def _state_of_charge_curve(self) -> tuple[tuple[float, float], ...] | None:
        """Return the configured voltage curve for the selected battery."""
        return get_battery_curve(
            self._battery.info.voltage.value, self._battery.info.type.value
        )

    def _state_of_charge_anchor_percentage(
        self, voltage: float, target_voltage: float | None
    ) -> float | None:
        """Return the voltage-curve state of charge anchor."""
        if curve := self._state_of_charge_curve():
            percentage = self._interpolate_voltage_curve(voltage, curve)
            return round(
                max(
                    0.0,
                    min(
                        100.0,
                        percentage,
                    ),
                ),
                1,
            )

        return None

    def _state_of_charge_percentage(
        self,
        anchor_percentage: float | None,
        power_direction: str | None,
        updated: dict,
    ) -> float | None:
        """Return a rate-limited SOC estimate from the voltage-curve anchor.

        LiFePO4 terminal voltage moves immediately when a charger or load changes.
        Capacity does not. This keeps the public percentage sensor useful by
        limiting how quickly it can chase the voltage curve.
        """
        if anchor_percentage is None:
            return None

        previous_data = self.data if isinstance(self.data, dict) else {}
        previous_percentage = previous_data.get(KEY_PERCENTAGE)
        if not isinstance(previous_percentage, (int, float)):
            previous_percentage = updated.get(KEY_PERCENTAGE)
        if not isinstance(previous_percentage, (int, float)):
            updated[KEY_SOC_RATE_LIMITED] = False
            updated[KEY_SOC_MAX_CHANGE] = None
            return round(max(0.0, min(100.0, anchor_percentage)), 1)

        now = time.time()
        previous_ts = previous_data.get(KEY_SOC_LAST_UPDATED_TS)
        if not isinstance(previous_ts, (int, float)):
            previous_ts = updated.get(KEY_SOC_LAST_UPDATED_TS)
        if isinstance(previous_ts, (int, float)) and previous_ts > 0:
            elapsed_minutes = max(0.0, (now - previous_ts) / 60.0)
        else:
            elapsed_minutes = self._configured_update_interval.total_seconds() / 60.0
        if previous_data.get(KEY_LAST_READ_ERROR) or updated.get(KEY_LAST_READ_ERROR):
            max_elapsed_minutes = (
                self._configured_update_interval.total_seconds()
                / 60.0
                * MAX_SOC_OUTAGE_INTERVAL_MULTIPLIER
            )
            elapsed_minutes = min(elapsed_minutes, max_elapsed_minutes)

        if elapsed_minutes <= 0:
            updated[KEY_SOC_RATE_LIMITED] = True
            updated[KEY_SOC_MAX_CHANGE] = 0.0
            return round(float(previous_percentage), 1)

        if power_direction == "charging":
            max_change = MAX_CHARGE_PERCENT_PER_MINUTE * elapsed_minutes
        elif power_direction == "discharging":
            max_change = MAX_DISCHARGE_PERCENT_PER_MINUTE * elapsed_minutes
        else:
            max_change = MAX_STEADY_PERCENT_PER_MINUTE * elapsed_minutes

        lower_bound = float(previous_percentage) - max_change
        upper_bound = float(previous_percentage) + max_change
        limited_percentage = max(
            lower_bound, min(float(anchor_percentage), upper_bound)
        )

        updated[KEY_SOC_RATE_LIMITED] = (
            abs(limited_percentage - anchor_percentage) >= 0.05
        )
        updated[KEY_SOC_MAX_CHANGE] = round(max_change, 2)
        return round(max(0.0, min(100.0, limited_percentage)), 1)

    def _state_of_charge_voltage(self, voltage_corrected: float) -> float:
        """Return the current voltage to use for SoC."""
        return voltage_corrected

    def _state_from_voltage(self, voltage: float, target_voltage: float | None) -> str:
        """Return voltage health without guessing charge direction."""
        if voltage > self._battery.range.cvr.max:
            return "over_voltage"
        if voltage < self._battery.range.dvr.min:
            return "under_voltage"
        if voltage < self._battery.range.sod.max:
            return "low_voltage"
        return "ok"

    def _power_direction_from_trend(
        self, device_state: int | None, voltage_change: float | None
    ) -> tuple[str, float | None]:
        """Return charge direction from raw voltage trend, not calibration."""
        if voltage_change is not None:
            if voltage_change <= -0.03:
                return "discharging", None
            if voltage_change >= 0.03:
                return "charging", None

        if len(self._raw_voltage_window) >= 3:
            trend = round(self._raw_voltage_window[-1] - self._raw_voltage_window[0], 2)
            if trend >= 0.03:
                return "charging", trend
            if trend <= -0.03:
                return "discharging", trend
            if device_state == 2 and trend >= -0.02:
                return "charging", trend
            return "steady", trend

        if device_state == 2:
            return "charging", None

        previous_direction = (
            self.data.get(KEY_POWER_DIRECTION) if isinstance(self.data, dict) else None
        )
        if previous_direction in {"charging", "discharging", "steady"}:
            return previous_direction, None

        return "unknown", None

    def async_apply_local_settings(self) -> None:
        """Apply changed settings to the latest data without forcing a BLE read."""
        if self._shutdown or not self.data or self.data.get(KEY_VOLTAGE_DEVICE) is None:
            return

        updated = self._apply_local_calculations(dict(self.data))
        updated[KEY_AVAILABLE] = self.data_is_fresh()
        self.async_set_updated_data(updated)

    def _apply_local_calculations(self, updated: dict) -> dict:
        """Apply local settings and derived battery values to existing data."""
        if updated.get(KEY_VOLTAGE_DEVICE) is None:
            return updated

        self._refresh_battery_config()
        voltage_corrected = round(
            updated[KEY_VOLTAGE_DEVICE] + self.config_value(CONF_VOLTAGE_OFFSET, 0.0),
            2,
        )
        target_voltage = self.config_value(CONF_TARGET_VOLTAGE, DEFAULT_TARGET_VOLTAGE)
        soc_voltage = self._state_of_charge_voltage(voltage_corrected)
        anchor_percentage = self._state_of_charge_anchor_percentage(
            soc_voltage, target_voltage
        )
        power_direction = updated.get(KEY_POWER_DIRECTION)
        percentage = self._state_of_charge_percentage(
            anchor_percentage, power_direction, updated
        )

        self._battery.voltage = voltage_corrected
        updated.update(
            {
                KEY_VOLTAGE_CORRECTED: voltage_corrected,
                KEY_TARGET_VOLTAGE: target_voltage,
                KEY_SOC_VOLTAGE: soc_voltage,
                KEY_VOLTAGE_TO_TARGET: (
                    round(target_voltage - voltage_corrected, 2)
                    if target_voltage is not None
                    else None
                ),
                KEY_PERCENTAGE: percentage,
                KEY_SOC_ANCHOR_PERCENTAGE: anchor_percentage,
                KEY_SOC_LAST_UPDATED_TS: time.time(),
                KEY_STATE: self._state_from_voltage(voltage_corrected, target_voltage),
                KEY_DVR_MIN: self._battery.range.dvr.min,
                KEY_DVR_MAX: self._battery.range.dvr.max,
                KEY_CVR_MIN: self._battery.range.cvr.min,
                KEY_CVR_MAX: self._battery.range.cvr.max,
                KEY_SOD_MIN: self._battery.range.sod.min,
                KEY_SOD_MAX: self._battery.range.sod.max,
                KEY_SOC_MIN: self._battery.range.soc.min,
                KEY_SOC_MAX: self._battery.range.soc.max,
                KEY_STATE_ALGORITHM: self._battery.info.state_algorithm.value,
            }
        )
        return updated

    async def _store_runtime_snapshot(self, data: dict) -> None:
        """Persist enough runtime state to survive restart/Bluetooth warmup."""
        if self._shutdown:
            return
        await self._snapshot_store.async_save(data)

    def _mark_data_stale(self, error: Exception) -> dict | None:
        """Return cached data marked unavailable when BM6 is no longer live."""
        if not isinstance(self.data, dict):
            return None

        self._consecutive_failures += 1
        now = time.time()
        last_success = self._last_successful_update
        if not isinstance(last_success, (int, float)):
            last_success = self.data.get(KEY_LAST_SUCCESSFUL_UPDATE)

        stale_seconds = (
            round(now - last_success)
            if isinstance(last_success, (int, float)) and last_success > 0
            else None
        )
        available = (
            stale_seconds is not None and stale_seconds < self._stale_after_seconds()
        )

        updated = dict(self.data)
        attempted_scanner = getattr(error, "attempted_scanner", None)
        updated.update(
            {
                KEY_AVAILABLE: available,
                KEY_LAST_READ_ERROR: str(error),
                KEY_LAST_SUCCESSFUL_UPDATE: last_success,
                KEY_CONSECUTIVE_FAILURES: self._consecutive_failures,
                KEY_STALE_SECONDS: stale_seconds,
                **(
                    {KEY_BLUETOOTH_SCANNER: attempted_scanner}
                    if attempted_scanner
                    else {}
                ),
            }
        )
        return updated

    def _mark_data_backing_off(self, remaining_seconds: int) -> dict | None:
        """Return cached data while BM6 read attempts are backing off."""
        if not isinstance(self.data, dict):
            return None

        now = time.time()
        last_success = self._last_successful_update
        if not isinstance(last_success, (int, float)):
            last_success = self.data.get(KEY_LAST_SUCCESSFUL_UPDATE)
        stale_seconds = (
            round(now - last_success)
            if isinstance(last_success, (int, float)) and last_success > 0
            else None
        )
        updated = dict(self.data)
        updated.update(
            {
                KEY_AVAILABLE: (
                    stale_seconds is not None
                    and stale_seconds < self._stale_after_seconds()
                ),
                KEY_LAST_READ_ERROR: (
                    f"BM6 Bluetooth read backing off for {remaining_seconds}s"
                ),
                KEY_LAST_SUCCESSFUL_UPDATE: last_success,
                KEY_CONSECUTIVE_FAILURES: self._consecutive_failures,
                KEY_STALE_SECONDS: stale_seconds,
            }
        )
        return updated

    async def _async_update_data(self) -> dict:
        """Fetch data from the BM6 device."""
        if self._shutdown:
            return self.data if isinstance(self.data, dict) else {}
        if self._update_lock.locked():
            _LOGGER.debug("BM6 read already in progress for %s", self.device_address)
            return self.data if isinstance(self.data, dict) else {}
        async with self._update_lock:
            self._active_refresh_task = asyncio.current_task()
            try:
                return await self._async_update_data_locked()
            finally:
                self._active_refresh_task = None

    async def _async_update_data_locked(self) -> dict:
        """Fetch data from the BM6 device with single-flight protection."""
        now = time.time()
        if now < self._next_read_after:
            remaining_seconds = max(1, round(self._next_read_after - now))
            backoff_data = self._mark_data_backing_off(remaining_seconds)
            if backoff_data is not None:
                return backoff_data
            raise UpdateFailed(
                f"BM6 Bluetooth read backing off for {remaining_seconds}s"
            )
        try:
            await async_load_battery_curves(self.hass)
            data: BM6Data = await self._connector.get_data()
            if self._shutdown:
                return self.data if isinstance(self.data, dict) else {}
            temperature_unit = self.config_value(CONF_TEMPERATURE_UNIT)
            temperature_corrected = convert_temperature(
                data.RealTime.Temperature, temperature_unit
            ) + self.config_value(CONF_TEMPERATURE_OFFSET, 0.0)
            voltage_change = (
                round(data.RealTime.Voltage - self._previous_raw_voltage, 2)
                if self._previous_raw_voltage is not None
                else None
            )
            if (
                not math.isfinite(data.RealTime.Voltage)
                or not 1.0 <= data.RealTime.Voltage <= 25.0
            ):
                raise BM6DeviceError(f"Invalid BM6 voltage: {data.RealTime.Voltage}")
            if voltage_change is not None and abs(voltage_change) > 1.0:
                _LOGGER.info(
                    "Accepting large BM6 voltage change at %s: %sV",
                    self.device_address,
                    voltage_change,
                )
                self._raw_voltage_window = []
            self._previous_raw_voltage = data.RealTime.Voltage
            self._raw_voltage_window.append(data.RealTime.Voltage)
            self._raw_voltage_window = self._raw_voltage_window[-8:]
            power_direction, voltage_trend = self._power_direction_from_trend(
                data.RealTime.State, voltage_change
            )
            result = {
                KEY_AVAILABLE: True,
                KEY_LAST_READ_ERROR: None,
                KEY_LAST_SUCCESSFUL_UPDATE: time.time(),
                KEY_CONSECUTIVE_FAILURES: 0,
                KEY_STALE_SECONDS: 0,
                KEY_VOLTAGE_DEVICE: data.RealTime.Voltage,
                KEY_VOLTAGE_CHANGE: voltage_change,
                KEY_VOLTAGE_TREND: voltage_trend,
                KEY_RAW_VOLTAGE_WINDOW: self._raw_voltage_window,
                KEY_POWER_DIRECTION: power_direction,
                KEY_CHARGING: power_direction == "charging",
                KEY_TEMPERATURE_DEVICE: data.RealTime.Temperature,
                KEY_TEMPERATURE_UNIT: temperature_unit,
                KEY_TEMPERATURE_CORRECTED: temperature_corrected,
                KEY_RSSI: data.Advertisement.RSSI if data.Advertisement else None,
                KEY_DEVICE_PERCENTAGE: data.RealTime.Percent,
                KEY_DEVICE_STATE: data.RealTime.State,
                KEY_RAPID_ACCELERATION: data.RealTime.RapidAcceleration,
                KEY_RAPID_DECELERATION: data.RealTime.RapidDeceleration,
                KEY_BLUETOOTH_SCANNER: data.Advertisement.Scanner,
            }
            result = self._apply_local_calculations(result)
            self._last_successful_update = result[KEY_LAST_SUCCESSFUL_UPDATE]
            self._consecutive_failures = 0
            self._next_read_after = 0.0
            self._arm_stale_timer()
            try:
                await self._store_runtime_snapshot(result)
            except Exception:
                _LOGGER.exception("Could not persist BM6 snapshot")
            return result
        except BM6DeviceError as e:
            if self._shutdown:
                return self.data if isinstance(self.data, dict) else {}
            if self.data:
                stale_data = self._mark_data_stale(e)
                self._next_read_after = time.time() + self._failure_backoff_seconds()
                _LOGGER.warning(
                    "BM6 read failed at %s, marking cached data as %s: %s",
                    self.device_address,
                    (
                        "available"
                        if stale_data and stale_data.get(KEY_AVAILABLE)
                        else "unavailable"
                    ),
                    e,
                )
                return stale_data
            _LOGGER.error("BM6 device error at %s: %s", self.device_address, e)
            self._consecutive_failures += 1
            self._next_read_after = time.time() + self._failure_backoff_seconds()
            raise UpdateFailed(f"BM6 device error: {e}") from e
        except Exception as e:
            if self._shutdown:
                return self.data if isinstance(self.data, dict) else {}
            if self.data:
                stale_data = self._mark_data_stale(e)
                self._next_read_after = time.time() + self._failure_backoff_seconds()
                _LOGGER.warning(
                    "Unexpected BM6 read error at %s, marking cached data as %s: %s",
                    self.device_address,
                    (
                        "available"
                        if stale_data and stale_data.get(KEY_AVAILABLE)
                        else "unavailable"
                    ),
                    e,
                )
                return stale_data
            _LOGGER.error(
                "Unexpected error while reading BM6 at %s: %s", self.device_address, e
            )
            self._consecutive_failures += 1
            self._next_read_after = time.time() + self._failure_backoff_seconds()
            raise UpdateFailed(f"Unexpected error: {e}") from e

    def get_diagnostic_data(self) -> dict[str, Any]:
        """Return diagnostic data for the BM6 device."""
        return {
            "device_address": self.device_address,
            "battery": self._battery.get_diagnostic_data(),
            "data": self.data,
            "last_update_success": self.last_update_success,
            "last_exception": self.last_exception,
            "connection": self._connector.get_diagnostic_data(),
            "update_interval": (
                self.update_interval.seconds if self.update_interval else None
            ),
            "shutdown": self._shutdown,
            "microsecond": self._microsecond,
            "runtime_id": id(self),
            "poll_in_progress": self._update_lock.locked(),
            "stale_timer_armed": self._remove_stale_timer is not None,
        }
