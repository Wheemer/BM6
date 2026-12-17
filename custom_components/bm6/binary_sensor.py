"""Binary sensor platform for BM6 integration."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.helpers.entity_platform import AddEntitiesCallback


if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from . import BM6ConfigEntry


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: BM6ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up BM6 binary sensors."""
    async_add_entities([])
