"""Sensor platform for BM6 integration."""

# TODO: Acceleration and deceleration sensors are not implemented yet.

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, Optional, final
import logging
import sys
from importlib import reload

from homeassistant.core import HomeAssistant
from homeassistant.components.sensor import (
    SensorEntity,
    SensorDeviceClass,
    SensorStateClass,
)
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.const import (
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    UnitOfElectricPotential,
    UnitOfTemperature,
    PERCENTAGE,
)

from .const import (
    DOMAIN,
    KEY_BLUETOOTH_SCANNER,
    KEY_CVR_MAX,
    KEY_CVR_MIN,
    KEY_DVR_MAX,
    KEY_DVR_MIN,
    KEY_STATE_ALGORITHM,
    KEY_SOC_MAX,
    KEY_SOC_MIN,
    KEY_SOD_MAX,
    KEY_SOD_MIN,
    KEY_VOLTAGE_CHANGE,
    KEY_VOLTAGE_TREND,
    KEY_POWER_DIRECTION,
    KEY_TARGET_VOLTAGE,
    KEY_VOLTAGE_CORRECTED,
    KEY_VOLTAGE_DEVICE,
    KEY_VOLTAGE_TO_TARGET,
    KEY_TEMPERATURE_CORRECTED,
    KEY_TEMPERATURE_DEVICE,
    KEY_TEMPERATURE_UNIT,
    KEY_PERCENTAGE,
    KEY_SOC_VOLTAGE,
    KEY_STATE,
    KEY_RSSI,
    KEY_DEVICE_PERCENTAGE,
    KEY_DEVICE_STATE,
    KEY_RAPID_ACCELERATION,
    KEY_RAPID_DECELERATION,
    TRANSLATION_KEY_BLUETOOTH_SCANNER,
    TRANSLATION_KEY_VOLTAGE,
    TRANSLATION_KEY_TEMPERATURE,
    TRANSLATION_KEY_PERCENTAGE,
    TRANSLATION_KEY_POWER_DIRECTION,
    TRANSLATION_KEY_STATE,
    TRANSLATION_KEY_RSSI,
    TRANSLATION_KEY_DEVICE_PERCENTAGE,
    TRANSLATION_KEY_DEVICE_STATE,
    TRANSLATION_KEY_RAPID_ACCELERATION,
    TRANSLATION_KEY_RAPID_DECELERATION,
)
from .bm6_connect import BM6RealTimeState
from .battery import Battery, BatteryState

if TYPE_CHECKING:
    from . import BM6ConfigEntry
    from .coordinator import BM6DataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)
KEY_AVAILABLE = "available"
KEY_LAST_SUCCESSFUL_UPDATE = "last_successful_update"
KEY_LAST_READ_ERROR = "last_read_error"
KEY_CONSECUTIVE_FAILURES = "consecutive_failures"
KEY_STALE_SECONDS = "stale_seconds"


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: BM6ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up BM6 sensors based on a config entry."""
    # Migrate the legacy package's already-imported lifecycle once. Future
    # loads use version 2 directly; only our own package is reloaded.
    package = sys.modules[__package__]
    if getattr(package, "LIFECYCLE_VERSION", 0) < 2:
        await hass.async_add_executor_job(reload, package)
    coordinator = config_entry.runtime_data.coordinator

    entities = [
        BM6VoltageSensor(coordinator),
        BM6TemperatureSensor(coordinator),
        BM6PercentageSensor(coordinator),
        BM6StateSensor(coordinator),
        BM6PowerDirectionSensor(coordinator),
        BM6RssiSensor(coordinator),
        BM6DevicePercentageSensor(coordinator),
        BM6DeviceStateSensor(coordinator),
        BM6RapidAccelerationSensor(coordinator),
        BM6RapidDecelerationSensor(coordinator),
        BM6BluetoothScannerSensor(coordinator),
    ]
    async_add_entities(entities)


class BM6SensorEntity(CoordinatorEntity, SensorEntity):
    """Base class for BM6 sensor entities."""

    def __init__(self, coordinator: BM6DataUpdateCoordinator) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._attr_extra_state_attributes = {}
        self._device_address = coordinator.device_address

    @property
    def device_info(self) -> DeviceInfo:
        """Return device information."""
        return DeviceInfo(
            identifiers={(DOMAIN, self._device_address)},
            name=f"BM6 {self._device_address}",
            manufacturer="BM6",
            model="Battery Monitor BM6",
        )

    @property
    def unique_id(self) -> str:
        """Return a unique ID for the sensor."""
        return f"{DOMAIN}_{self._attr_translation_key.lower()}_{self._device_address}"

    def _handle_coordinator_update(self) -> None:
        """Write the entity state when coordinator data changes."""
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        """Return false when BM6 data is only a stale cached value."""
        data = self.coordinator.data
        return (
            super().available
            and isinstance(data, dict)
            and data.get(KEY_AVAILABLE) is True
            and self.coordinator.data_is_fresh()
        )

    def _liveness_attributes(self) -> Dict[str, Any]:
        """Return attributes that explain whether the BM6 value is live."""
        data = self.coordinator.data or {}
        return {
            key: data.get(key)
            for key in [
                KEY_AVAILABLE,
                KEY_LAST_SUCCESSFUL_UPDATE,
                KEY_STALE_SECONDS,
                KEY_CONSECUTIVE_FAILURES,
                KEY_LAST_READ_ERROR,
            ]
        }


@final
class BM6VoltageSensor(BM6SensorEntity):
    """Voltage sensor."""

    _attr_has_entity_name = True
    _attr_translation_key = TRANSLATION_KEY_VOLTAGE
    _attr_unit_of_measurement = UnitOfElectricPotential.VOLT
    _attr_native_unit_of_measurement = UnitOfElectricPotential.VOLT
    _attr_device_class = SensorDeviceClass.VOLTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:car-battery"
    _attr_suggested_display_precision = 2

    @property
    def native_value(self):
        if self.coordinator.data is None:
            return None
        return self.coordinator.data.get(KEY_VOLTAGE_CORRECTED)

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        data = self.coordinator.data or {}
        return {
            key: data.get(key)
            for key in [
                KEY_VOLTAGE_DEVICE,
                KEY_VOLTAGE_CORRECTED,
                KEY_TARGET_VOLTAGE,
                KEY_VOLTAGE_TO_TARGET,
                KEY_VOLTAGE_CHANGE,
            ]
        } | self._liveness_attributes()


@final
class BM6TemperatureSensor(BM6SensorEntity):
    """Temperature sensor."""

    _attr_has_entity_name = True
    _attr_translation_key = TRANSLATION_KEY_TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:thermometer"

    @property
    def native_value(self):
        if self.coordinator.data is None:
            return None
        return self.coordinator.data.get(KEY_TEMPERATURE_CORRECTED)

    @property
    def unit_of_measurement(self):
        if self.coordinator.data is None:
            return None
        return self.coordinator.data.get(KEY_TEMPERATURE_UNIT)

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        data = self.coordinator.data or {}
        return {
            key: data.get(key)
            for key in [
                KEY_TEMPERATURE_DEVICE,
                KEY_TEMPERATURE_CORRECTED,
                KEY_TEMPERATURE_UNIT,
            ]
        } | self._liveness_attributes()


@final
class BM6PercentageSensor(BM6SensorEntity):
    """Percentage sensor."""

    _attr_has_entity_name = True
    _attr_translation_key = TRANSLATION_KEY_PERCENTAGE
    _attr_unit_of_measurement = PERCENTAGE
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> Optional[float]:
        if self.coordinator.data is None:
            return None
        return self.coordinator.data.get(KEY_PERCENTAGE)

    @property
    def icon(self) -> str:
        return Battery.percent_to_icon(self.native_value)

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        data = self.coordinator.data or {}
        return (
            {
                key: data.get(key)
                for key in [
                    KEY_VOLTAGE_CORRECTED,
                    KEY_SOC_VOLTAGE,
                    KEY_TARGET_VOLTAGE,
                    KEY_VOLTAGE_TO_TARGET,
                ]
            }
            | {
                key: data.get(key)
                for key in [
                    "soc_anchor_percentage",
                    "soc_rate_limited",
                    "soc_max_change",
                    "soc_last_updated_ts",
                ]
            }
            | self._liveness_attributes()
        )


@final
class BM6StateSensor(BM6SensorEntity):
    """State sensor."""

    _attr_has_entity_name = True
    _attr_translation_key = TRANSLATION_KEY_STATE

    @property
    def native_value(self) -> str:
        """Return the state of the sensor."""
        if self.coordinator.data is None:
            return BatteryState.Unknown.value
        state_str = self.coordinator.data.get(KEY_STATE)
        if state_str in BatteryState._value2member_map_:
            return state_str
        return BatteryState.Unknown.value

    @property
    def icon(self) -> str:
        """Return the icon of the sensor based on the BatteryState."""
        state = self.native_value
        if state == BatteryState.Unknown.value:
            return "mdi:battery-unknown"
        elif state == BatteryState.Ok.value:
            return "mdi:car-battery"
        elif state == BatteryState.LowVoltage.value:
            return "mdi:battery-alert"
        elif state == BatteryState.UnderVoltage.value:
            return "mdi:alert-octagon"
        elif state == BatteryState.Charging.value:
            return "mdi:battery-charging"
        elif state == BatteryState.Idle.value:
            return "mdi:battery-check"
        elif state == BatteryState.Discharging.value:
            return "mdi:battery-arrow-down"
        elif state == BatteryState.OverVoltage.value:
            return "mdi:flash-triangle"
        else:
            return "mdi:battery-unknown"


@final
class BM6PowerDirectionSensor(BM6SensorEntity):
    """Raw-voltage trend sensor."""

    _attr_has_entity_name = True
    _attr_translation_key = TRANSLATION_KEY_POWER_DIRECTION
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["charging", "discharging", "steady", "unknown"]

    @property
    def native_value(self) -> str:
        """Return whether battery voltage is rising, falling, or steady."""
        if self.coordinator.data is None:
            return "unknown"
        direction = self.coordinator.data.get(KEY_POWER_DIRECTION)
        if direction in self._attr_options:
            return direction
        return "unknown"

    @property
    def icon(self) -> str:
        """Return the icon for the current power direction."""
        if self.native_value == "charging":
            return "mdi:battery-charging"
        if self.native_value == "discharging":
            return "mdi:battery-arrow-down"
        if self.native_value == "steady":
            return "mdi:battery-check"
        return "mdi:battery-unknown"

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        data = self.coordinator.data or {}
        return {
            key: data.get(key)
            for key in [
                KEY_VOLTAGE_DEVICE,
                KEY_VOLTAGE_CORRECTED,
                KEY_VOLTAGE_CHANGE,
                KEY_VOLTAGE_TREND,
            ]
        } | self._liveness_attributes()


@final
class BM6RssiSensor(BM6SensorEntity):
    """Signal Strength RSSI sensor."""

    _attr_has_entity_name = True
    _attr_translation_key = TRANSLATION_KEY_RSSI
    _attr_native_unit_of_measurement = SIGNAL_STRENGTH_DECIBELS_MILLIWATT
    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:wifi"

    @property
    def native_value(self) -> Optional[int]:
        if self.coordinator.data is None:
            return None
        return self.coordinator.data.get(KEY_RSSI)


@final
class BM6DevicePercentageSensor(BM6SensorEntity):
    """Device Percentage sensor."""

    _attr_has_entity_name = True
    _attr_translation_key = TRANSLATION_KEY_DEVICE_PERCENTAGE
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    @property
    def native_value(self) -> Optional[int]:
        if self.coordinator.data is None:
            return None
        return self.coordinator.data.get(KEY_DEVICE_PERCENTAGE)

    @property
    def icon(self) -> str:
        return Battery.percent_to_icon(self.native_value)


@final
class BM6DeviceStateSensor(BM6SensorEntity):
    """Device State sensor."""

    _attr_has_entity_name = True
    _attr_translation_key = TRANSLATION_KEY_DEVICE_STATE
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    @property
    def native_value(self) -> Optional[int]:
        if self.coordinator.data is None:
            return None
        return self.coordinator.data.get(KEY_DEVICE_STATE)

    @property
    def state(self) -> str:
        if self.native_value is not None:
            try:
                device_state: BM6RealTimeState = BM6RealTimeState(self.native_value)
                if device_state == BM6RealTimeState.BatteryOk:
                    return BatteryState.Ok.value
                elif device_state == BM6RealTimeState.LowVoltage:
                    return BatteryState.LowVoltage.value
                elif device_state == BM6RealTimeState.Charging:
                    return BatteryState.Charging.value
                elif isinstance(device_state, int):
                    return str(device_state)
            except ValueError:
                if isinstance(device_state, int):
                    return str(device_state)
        return BatteryState.Unknown.value

    @property
    def icon(self) -> str:
        if self.native_value is not None:
            try:
                device_state: BM6RealTimeState = BM6RealTimeState(self.native_value)
                if device_state == BM6RealTimeState.BatteryOk:
                    return "mdi:battery-check"
                elif device_state == BM6RealTimeState.LowVoltage:
                    return "mdi:alert-octagon"
                elif device_state == BM6RealTimeState.Charging:
                    return "mdi:battery-charging"
            except ValueError:
                pass
        return "mdi:battery-unknown"


@final
class BM6BluetoothScannerSensor(BM6SensorEntity):
    """Bluetooth Scanner sensor."""

    _attr_has_entity_name = True
    _attr_translation_key = TRANSLATION_KEY_BLUETOOTH_SCANNER
    _attr_icon = "mdi:bluetooth"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self) -> Optional[str]:
        return self.coordinator._connector.get_diagnostic_data()["scanner"]

    @property
    def available(self) -> bool:
        return self.native_value is not None

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        return (
            self.coordinator._connector.get_diagnostic_data()
            | self._liveness_attributes()
        )


@final
class BM6RapidAccelerationSensor(BM6SensorEntity):
    """Rapid Acceleration sensor."""

    _attr_has_entity_name = True
    _attr_translation_key = TRANSLATION_KEY_RAPID_ACCELERATION
    # _attr_unit_of_measurement = "mV/s"
    # _attr_device_class = SensorDeviceClass.ACCELERATION
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    @property
    def native_value(self) -> Optional[int]:
        if self.coordinator.data is None:
            return None
        return self.coordinator.data.get(KEY_RAPID_ACCELERATION)


@final
class BM6RapidDecelerationSensor(BM6SensorEntity):
    """Rapid Deceleration sensor."""

    _attr_has_entity_name = True
    _attr_translation_key = TRANSLATION_KEY_RAPID_DECELERATION
    # _attr_unit_of_measurement = "mV/s"
    # _attr_device_class = SensorDeviceClass.ACCELERATION
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    @property
    def native_value(self) -> Optional[int]:
        if self.coordinator.data is None:
            return None
        return self.coordinator.data.get(KEY_RAPID_DECELERATION)
