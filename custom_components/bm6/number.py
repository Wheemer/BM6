"""Number platform for BM6 integration."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CONF_UPDATE_INTERVAL,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    MIN_UPDATE_INTERVAL,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from . import BM6ConfigEntry
    from .coordinator import BM6DataUpdateCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: BM6ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up BM6 number entities."""
    coordinator = config_entry.runtime_data.coordinator
    async_add_entities(
        [
            BM6UpdateIntervalNumber(coordinator, config_entry),
        ]
    )


class BM6NumberEntity(CoordinatorEntity, NumberEntity):
    """Base class for BM6 number entities."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator: BM6DataUpdateCoordinator,
        config_entry: BM6ConfigEntry,
        key: str,
        default: float,
    ) -> None:
        """Initialize the number entity."""
        super().__init__(coordinator)
        self._config_entry = config_entry
        self._device_address = coordinator.device_address
        self._key = key
        self._default = default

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
        """Return a unique ID for the number entity."""
        return f"{DOMAIN}_{self._key}_{self._device_address}"

    @property
    def native_value(self) -> float:
        """Return the current setting."""
        return self.coordinator.config_value(self._key, self._default)

    async def async_set_native_value(self, value: float) -> None:
        """Update the setting."""
        new_options = dict(self._config_entry.options)
        step = float(self.native_step or 0.01)
        new_options[self._key] = round(round(float(value) / step) * step, 2)
        self.hass.config_entries.async_update_entry(
            self._config_entry, options=new_options
        )
        self.async_write_ha_state()
        self.coordinator.async_apply_local_settings()


class BM6UpdateIntervalNumber(BM6NumberEntity):
    """BLE polling interval in seconds."""

    _attr_name = "Update interval"
    _attr_device_class = None
    _attr_icon = "mdi:timer-sync-outline"
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = MIN_UPDATE_INTERVAL
    _attr_native_max_value = 300
    _attr_native_step = 5
    _attr_native_unit_of_measurement = "s"
    _attr_suggested_display_precision = 0

    @property
    def available(self) -> bool:
        return not self.coordinator._shutdown

    def __init__(
        self,
        coordinator: BM6DataUpdateCoordinator,
        config_entry: BM6ConfigEntry,
    ) -> None:
        """Initialize the update interval number."""
        super().__init__(
            coordinator, config_entry, CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL
        )

    async def async_set_native_value(self, value: float) -> None:
        """Update the polling interval."""
        new_options = dict(self._config_entry.options)
        step = int(self.native_step or 1)
        interval = max(
            int(self.native_min_value or MIN_UPDATE_INTERVAL),
            round(round(float(value) / step) * step),
        )
        new_options[self._key] = interval
        self.hass.config_entries.async_update_entry(
            self._config_entry, options=new_options
        )
        self.async_write_ha_state()
        self.coordinator.async_apply_update_interval(interval)
