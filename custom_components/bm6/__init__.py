"""
This module sets up the BM6 component for Home Assistant.
"""

from __future__ import annotations

from dataclasses import dataclass
from importlib import import_module, reload
from typing import TYPE_CHECKING
import logging
from awesomeversion import AwesomeVersion

from homeassistant.const import __version__ as HA_VERSION

from .const import (
    MIN_REQUIRED_HA_VERSION,
    PLATFORMS,
)
from .coordinator import BM6DataUpdateCoordinator

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.config_entries import ConfigEntry


@dataclass
class BM6Data:
    """Holds runtime data for a BM6 config entry."""

    coordinator: BM6DataUpdateCoordinator


type BM6ConfigEntry = ConfigEntry[BM6Data]

_LOGGER = logging.getLogger(__name__)
LIFECYCLE_VERSION = 2


_BM6_RELOAD_MODULES = (
    "const",
    "battery",
    "battery_curves",
    "bm6_connect",
    "utils",
    "coordinator",
    "config_flow",
    "sensor",
    "number",
    "select",
    "binary_sensor",
    "device_trigger",
    "diagnostics",
)


def _reload_bm6_modules() -> None:
    """Reload BM6 implementation modules so config-entry reload picks up code edits."""
    for module_name in _BM6_RELOAD_MODULES:
        module = import_module(f"{__package__}.{module_name}")
        reload(module)


def is_ha_supported() -> bool:
    """Return True, if current HA version is supported."""
    if AwesomeVersion(HA_VERSION) >= MIN_REQUIRED_HA_VERSION:
        return True
    _LOGGER.error(
        'Unsupported HA version! Please upgrade home assistant at least to "%s"',
        MIN_REQUIRED_HA_VERSION,
    )
    return False


async def async_setup(
    hass: HomeAssistant,
    config: dict,
):
    """Set up the BM6 component."""
    _LOGGER.debug("BM6 component is set up")
    return True


async def async_setup_entry(
    hass: HomeAssistant,
    entry: BM6ConfigEntry,
) -> bool:
    """Set up BM6 from a config entry."""
    await hass.async_add_executor_job(_reload_bm6_modules)
    from .battery_curves import async_load_battery_curves
    from .const import PLATFORMS
    from .coordinator import BM6DataUpdateCoordinator

    if not is_ha_supported():
        return False

    await async_load_battery_curves(hass)
    coordinator = BM6DataUpdateCoordinator(hass, entry)
    entry.runtime_data = BM6Data(coordinator)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))
    return True


async def async_unload_entry(
    hass: HomeAssistant,
    entry: BM6ConfigEntry,
) -> bool:
    """Unload a config entry and stop all BM6 runtime work."""
    runtime_data = getattr(entry, "runtime_data", None)
    if runtime_data is not None:
        try:
            await runtime_data.coordinator.async_shutdown()
        except Exception:
            _LOGGER.exception("BM6 unload blocked until Bluetooth teardown completes")
            return False

    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if not unload_ok:
        return False
    entry.runtime_data = None

    return True


async def async_reload_entry(
    hass: HomeAssistant,
    entry: BM6ConfigEntry,
) -> None:
    """Apply local settings without disconnecting a healthy Bluetooth client."""
    if entry.runtime_data is not None:
        await entry.runtime_data.coordinator.async_apply_options()
