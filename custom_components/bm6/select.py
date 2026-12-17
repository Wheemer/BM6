"""Select platform for BM6 integration."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.components.select import SelectEntity
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .battery_curves import available_battery_types
from .const import (
    CONF_BATTERY_VOLTAGE,
    CONF_BATTERY_TYPE,
    DOMAIN,
    TRANSLATION_KEY_BATTERY_TYPE,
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
    """Set up BM6 select entities."""
    coordinator = config_entry.runtime_data.coordinator
    battery_type_options = available_battery_types(
        coordinator.config_value(CONF_BATTERY_VOLTAGE)
    )
    if len(battery_type_options) <= 1:
        async_add_entities([])
        return
    async_add_entities([BM6BatteryTypeSelect(coordinator, config_entry)])


class BM6BatteryTypeSelect(CoordinatorEntity, SelectEntity):
    """Battery chemistry selector."""

    _attr_has_entity_name = True
    _attr_translation_key = TRANSLATION_KEY_BATTERY_TYPE
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:car-battery"

    def __init__(
        self,
        coordinator: BM6DataUpdateCoordinator,
        config_entry: BM6ConfigEntry,
    ) -> None:
        """Initialize the battery type selector."""
        super().__init__(coordinator)
        self._config_entry = config_entry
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
        """Return a unique ID for the select entity."""
        return f"{DOMAIN}_{CONF_BATTERY_TYPE}_{self._device_address}"

    @property
    def options(self) -> list[str]:
        """Return battery types that have a configured curve."""
        voltage = self.coordinator.config_value(CONF_BATTERY_VOLTAGE)
        return available_battery_types(voltage)

    @property
    def current_option(self) -> str | None:
        """Return the configured battery chemistry."""
        current = self.coordinator.config_value(CONF_BATTERY_TYPE)
        if current in self.options:
            return current
        return None

    @property
    def available(self) -> bool:
        """Keep the config selector usable even when BLE data is stale."""
        return self.current_option is not None and len(self.options) > 1

    async def async_select_option(self, option: str) -> None:
        """Update battery chemistry and recalculate local BM6 data."""
        if option not in self.options:
            raise ValueError(f"Unsupported BM6 battery type: {option}")

        new_options = dict(self._config_entry.options)
        new_options[CONF_BATTERY_TYPE] = option
        self.hass.config_entries.async_update_entry(
            self._config_entry, options=new_options
        )
        self.async_write_ha_state()
        self.coordinator.async_apply_local_settings()
