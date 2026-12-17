"""
Config flow for BM6 integration.

This module handles the configuration flow for the BM6 integration,
including loading Bluetooth configuration, discovering devices, and
validating user input.
"""

from __future__ import annotations

from enum import Enum
from typing import TYPE_CHECKING, Any
import json
import logging
import re
from bluetooth_adapters import AdapterDetails
from habluetooth import BaseHaScanner
import voluptuous as vol
import aiofiles

from homeassistant.core import HomeAssistant, callback
from homeassistant.config_entries import ConfigFlow, OptionsFlow
from homeassistant.data_entry_flow import FlowResult
from homeassistant.components.bluetooth.api import _get_manager
from homeassistant.components.bluetooth.manager import HomeAssistantBluetoothManager
from homeassistant.components.bluetooth import async_discovered_service_info
from homeassistant.const import UnitOfTemperature
from homeassistant.helpers import selector
from home_assistant_bluetooth import BluetoothServiceInfoBleak

from .const import (
    CONF_BLUETOOTH_SCANNER,
    CONF_TEMPERATURE_OFFSET,
    CONF_TEMPERATURE_UNIT,
    CONF_TARGET_VOLTAGE,
    CONF_VOLTAGE_OFFSET,
    CONF_LAST_DATA,
    DEFAULT_TARGET_VOLTAGE,
    DEFAULT_TEMPERATURE_OFFSET,
    DEFAULT_TEMPERATURE_UNIT,
    DEFAULT_VOLTAGE_OFFSET,
    DOMAIN,
    CONF_DEVICE_ADDRESS,
    CONF_CUSTOM_DVR_MIN,
    CONF_CUSTOM_DVR_MAX,
    CONF_CUSTOM_CVR_MIN,
    CONF_CUSTOM_CVR_MAX,
    CONF_CUSTOM_SOD_MIN,
    CONF_CUSTOM_SOD_MAX,
    CONF_CUSTOM_SOC_MIN,
    CONF_CUSTOM_SOC_MAX,
    CONF_BATTERY_VOLTAGE,
    CONF_BATTERY_TYPE,
    CONF_STATE_ALGORITHM,
    CONF_UPDATE_INTERVAL,
    DEFAULT_UPDATE_INTERVAL,
    ERROR_MAX_LESS_THAN_MIN,
    ERROR_CVR_LESS_THAN_DVR,
    ERROR_SOC_LESS_THAN_SOD,
    TRANSLATION_KEY_BATTERY_STATE_ALGORITHM,
    TRANSLATION_KEY_BATTERY_TYPE,
    TRANSLATION_KEY_BATTERY_VOLTAGE,
    TRANSLATION_KEY_BLUETOOTH_SCANNER,
)
from .battery import (
    battery_voltage_ranges,
    BatteryType,
    BatteryVoltage,
    BatteryStateAlgorithm,
    Battery,
)
from .battery_curves import available_battery_types, available_battery_voltages


if TYPE_CHECKING:
    from . import BM6ConfigEntry

_LOGGER = logging.getLogger(__name__)

MAC_ADDRESS_RE = re.compile(r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")
BM6_LOCAL_NAMES = {"bm6"}
BM6_SERVICE_UUID = "0000fff0-0000-1000-8000-00805f9b34fb"

# Default values
DEFAULT_BATTERY_VOLTAGE = BatteryVoltage.V12
DEFAULT_BATTERY_TYPE = BatteryType.LiFePO4
DEFAULT_STATE_ALGORITHM = BatteryStateAlgorithm.SoC_SoD


def bluetooth_scanner_options(hass: HomeAssistant) -> list[dict[str, str]]:
    """Return selectable Bluetooth scanner sources for BM6 connection pinning."""
    options: list[dict[str, str]] = [{"value": "", "label": "Automatic"}]
    try:
        manager: HomeAssistantBluetoothManager = _get_manager(hass)
        scanners: set[BaseHaScanner] = (
            manager._connectable_scanners | manager._non_connectable_scanners
        )
    except Exception as err:  # pragma: no cover - scanner internals vary by HA build
        _LOGGER.debug("Unable to list Bluetooth scanners: %s", err)
        return options

    seen: set[str] = {""}
    for scanner in sorted(
        scanners,
        key=lambda item: (
            str(getattr(item, "name", "") or ""),
            str(getattr(item, "source", "") or ""),
        ),
    ):
        name = str(getattr(scanner, "name", "") or "")
        source = str(getattr(scanner, "source", "") or "")
        value = source or name
        if not value or value in seen:
            continue
        seen.add(value)
        label = name
        if source and source not in name:
            label = f"{name} ({source})" if name else source
        options.append({"value": value, "label": label or value})
    return options


def default_device_config(device_address: str) -> dict[str, Any]:
    """Return sane defaults for a discovered BM6 on a 12V LiFePO4 battery."""
    return {
        CONF_DEVICE_ADDRESS: device_address,
        CONF_STATE_ALGORITHM: DEFAULT_STATE_ALGORITHM.value,
        CONF_UPDATE_INTERVAL: DEFAULT_UPDATE_INTERVAL,
        CONF_VOLTAGE_OFFSET: DEFAULT_VOLTAGE_OFFSET,
        CONF_TARGET_VOLTAGE: DEFAULT_TARGET_VOLTAGE,
        CONF_TEMPERATURE_OFFSET: DEFAULT_TEMPERATURE_OFFSET,
        CONF_TEMPERATURE_UNIT: DEFAULT_TEMPERATURE_UNIT,
        CONF_BATTERY_VOLTAGE: DEFAULT_BATTERY_VOLTAGE.value,
        CONF_BATTERY_TYPE: DEFAULT_BATTERY_TYPE.value,
    }


class ConfigPage(Enum):
    """Config page for BM6 config flow."""

    MAIN = "main"
    CUSTOM_CALCULATION = "custom_calculation"
    CUSTOM_VOLTAGE = "custom_voltage"


async def build_schema(
    hass: HomeAssistant,
    data: dict[str, Any],
    devices: dict[str, Any] | None,
    is_options_flow: bool,
    config_page: ConfigPage,
) -> vol.Schema:
    """Build the schema for both config and options flow, handling custom voltage."""
    schema_fields = {}
    battery_voltage_options = available_battery_voltages() or [
        DEFAULT_BATTERY_VOLTAGE.value
    ]
    selected_voltage = data.get(CONF_BATTERY_VOLTAGE, DEFAULT_BATTERY_VOLTAGE.value)
    if selected_voltage not in battery_voltage_options:
        selected_voltage = battery_voltage_options[0]
    battery_type_options = available_battery_types(selected_voltage) or [
        DEFAULT_BATTERY_TYPE.value
    ]
    selected_battery_type = data.get(CONF_BATTERY_TYPE, DEFAULT_BATTERY_TYPE.value)
    if selected_battery_type not in battery_type_options:
        selected_battery_type = battery_type_options[0]
    if config_page == ConfigPage.MAIN:
        # manager: HomeAssistantBluetoothManager = _get_manager(hass)
        # scaners: set[BaseHaScanner] = manager._connectable_scanners | manager._non_connectable_scanners
        # _LOGGER.debug("Bluetooth scanners: %s", scaners)
        if not is_options_flow:
            if devices:
                schema_fields[vol.Required(CONF_DEVICE_ADDRESS)] = vol.In(devices)
            else:
                schema_fields[vol.Required(CONF_DEVICE_ADDRESS)] = vol.All(
                    str, vol.Match(MAC_ADDRESS_RE)
                )
        schema_fields.update(
            {
                vol.Required(
                    CONF_STATE_ALGORITHM,
                    default=data.get(CONF_STATE_ALGORITHM, DEFAULT_STATE_ALGORITHM.value),
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[option.value for option in BatteryStateAlgorithm],
                        translation_key=TRANSLATION_KEY_BATTERY_STATE_ALGORITHM
                )),
                vol.Required(
                    CONF_VOLTAGE_OFFSET,
                    default=data.get(CONF_VOLTAGE_OFFSET, DEFAULT_VOLTAGE_OFFSET),
                ): vol.All(vol.Coerce(float)),
                vol.Required(
                    CONF_TEMPERATURE_OFFSET,
                    default=data.get(
                        CONF_TEMPERATURE_OFFSET, DEFAULT_TEMPERATURE_OFFSET
                    ),
                ): vol.All(vol.Coerce(float)),
                vol.Required(
                    CONF_TEMPERATURE_UNIT,
                    default=data.get(CONF_TEMPERATURE_UNIT, DEFAULT_TEMPERATURE_UNIT),
                ): vol.In([UnitOfTemperature.CELSIUS, UnitOfTemperature.FAHRENHEIT]),
                vol.Optional(
                    CONF_BLUETOOTH_SCANNER,
                    default=data.get(CONF_BLUETOOTH_SCANNER, ""),
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=bluetooth_scanner_options(hass),
                        translation_key=TRANSLATION_KEY_BLUETOOTH_SCANNER,
                        custom_value=True,
                    )
                ),
                # vol.Required(
                #     CONF_BLUETOOTH_GATEWAY,
                #     default=data.get(CONF_BLUETOOTH_GATEWAY, gateway_choices),
                # ): vol.All(selector.MultiSelectSelector(
                #             selector.MultiSelectSelectorConfig(
                #                 options=gateway_choices,
                #                 translation_key=TRANSLATION_KEY_BLUETOOTH_GATEWAY
                #             )),vol.Length(min=1)),
            }
        )
        if len(battery_voltage_options) > 1:
            schema_fields[
                vol.Required(CONF_BATTERY_VOLTAGE, default=selected_voltage)
            ] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=battery_voltage_options,
                    translation_key=TRANSLATION_KEY_BATTERY_VOLTAGE,
                )
            )
        if len(battery_type_options) > 1:
            schema_fields[
                vol.Required(CONF_BATTERY_TYPE, default=selected_battery_type)
            ] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=battery_type_options,
                    translation_key=TRANSLATION_KEY_BATTERY_TYPE,
                )
            )
    elif config_page == ConfigPage.CUSTOM_CALCULATION:
        if len(battery_voltage_options) > 1:
            schema_fields[
                vol.Required(CONF_BATTERY_VOLTAGE, default=selected_voltage)
            ] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=battery_voltage_options,
                    translation_key=TRANSLATION_KEY_BATTERY_VOLTAGE,
                )
            )
        if len(battery_type_options) > 1:
            schema_fields[
                vol.Required(CONF_BATTERY_TYPE, default=selected_battery_type)
            ] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=battery_type_options,
                    translation_key=TRANSLATION_KEY_BATTERY_TYPE,
                )
            )
    elif config_page == ConfigPage.CUSTOM_VOLTAGE:
        default_range = battery_voltage_ranges.get(
            (
                BatteryType(data.get(CONF_BATTERY_TYPE, DEFAULT_BATTERY_TYPE.value)),
                BatteryVoltage(
                    data.get(CONF_BATTERY_VOLTAGE, DEFAULT_BATTERY_VOLTAGE.value)
                ),
            ),
            battery_voltage_ranges[(DEFAULT_BATTERY_TYPE, DEFAULT_BATTERY_VOLTAGE)],
        )
        schema_fields.update(
            {
                vol.Required(
                    CONF_CUSTOM_DVR_MIN,
                    default=data.get(CONF_CUSTOM_DVR_MIN, default_range.dvr.min),
                ): vol.All(vol.Coerce(float)),
                vol.Required(
                    CONF_CUSTOM_DVR_MAX,
                    default=data.get(CONF_CUSTOM_DVR_MAX, default_range.dvr.max),
                ): vol.All(vol.Coerce(float)),
                vol.Required(
                    CONF_CUSTOM_CVR_MIN,
                    default=data.get(CONF_CUSTOM_CVR_MIN, default_range.cvr.min),
                ): vol.All(vol.Coerce(float)),
                vol.Required(
                    CONF_CUSTOM_CVR_MAX,
                    default=data.get(CONF_CUSTOM_CVR_MAX, default_range.cvr.max),
                ): vol.All(vol.Coerce(float)),
                vol.Required(
                    CONF_CUSTOM_SOD_MIN,
                    default=data.get(CONF_CUSTOM_SOD_MIN, default_range.sod.min),
                ): vol.All(vol.Coerce(float)),
                vol.Required(
                    CONF_CUSTOM_SOD_MAX,
                    default=data.get(CONF_CUSTOM_SOD_MAX, default_range.sod.max),
                ): vol.All(vol.Coerce(float)),
                vol.Required(
                    CONF_CUSTOM_SOC_MIN,
                    default=data.get(CONF_CUSTOM_SOC_MIN, default_range.soc.min),
                ): vol.All(vol.Coerce(float)),
                vol.Required(
                    CONF_CUSTOM_SOC_MAX,
                    default=data.get(CONF_CUSTOM_SOC_MAX, default_range.soc.max),
                ): vol.All(vol.Coerce(float)),
            }
        )
    return vol.Schema(schema_fields)


def validate_custom_voltage(
    data: dict[str, Any], errors: dict[str, str]
) -> dict[str, str]:
    """Validate custom voltage settings."""
    battery_info = Battery.config_to_battery_info(data)
    if battery_info.type == BatteryType.Custom:
        if not battery_info.custom.dvr.is_valid:
            errors[CONF_CUSTOM_DVR_MAX] = ERROR_MAX_LESS_THAN_MIN
        if not battery_info.custom.cvr.is_valid:
            errors[CONF_CUSTOM_CVR_MAX] = ERROR_MAX_LESS_THAN_MIN
        if not battery_info.custom.sod.is_valid:
            errors[CONF_CUSTOM_SOD_MAX] = ERROR_MAX_LESS_THAN_MIN
        if not battery_info.custom.soc.is_valid:
            errors[CONF_CUSTOM_SOC_MAX] = ERROR_MAX_LESS_THAN_MIN
        if not battery_info.custom.is_dvr_less_cvr:
            errors[CONF_CUSTOM_DVR_MAX] = ERROR_CVR_LESS_THAN_DVR
        if not battery_info.custom.is_sod_less_soc:
            errors[CONF_CUSTOM_SOD_MAX] = ERROR_SOC_LESS_THAN_SOD
    return errors


class BM6ConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for BM6."""

    VERSION = 1

    def __init__(self):
        """Initialize the config flow."""
        self._bluetooth_config: dict[str, Any] = None
        self._data: dict[str, str] = {}

    def _get_name(self, service_info: BluetoothServiceInfoBleak) -> str:
        """Get the name of the device."""
        return f"{service_info.name} {service_info.address}" if service_info.name else f"BM6 {service_info.address}"
    
    async def bluetooth_config(self) -> dict[str, Any]:
        """Return the loaded Bluetooth configuration."""
        if self._bluetooth_config:
            return self._bluetooth_config
        _LOGGER.debug("Loading Bluetooth configuration from manifest.json")
        try:
            async with aiofiles.open(
                f"custom_components/{DOMAIN}/manifest.json", encoding="utf-8"
            ) as f:
                manifest_data = await f.read()
            manifest = json.loads(manifest_data)
            self._bluetooth_config = manifest["bluetooth"]
            _LOGGER.debug("Bluetooth configuration loaded: %s", self._bluetooth_config)
        except FileNotFoundError:
            _LOGGER.error("Bluetooth configuration file not found.")
            raise
        except json.JSONDecodeError:
            _LOGGER.error("Error decoding Bluetooth configuration file.")
            raise
        except KeyError:
            _LOGGER.error("Bluetooth configuration is missing required keys.")
            raise
        except Exception as e:
            _LOGGER.error("Unexpected error loading Bluetooth configuration: %s", e)
            raise
        return self._bluetooth_config

    async def _get_devices(self) -> dict[str, Any]:
        """Get a list of devices filtered by service UUID."""
        _LOGGER.debug("Discovering Bluetooth devices")
        bluetooth_config = await self.bluetooth_config()
        devices: dict[str, Any] = {}
        all_devices: str = ""
        valid_devices: str = ""
        current_addresses = self._async_current_ids()
        for connectable in list(set(item["connectable"] for item in bluetooth_config)):
            _LOGGER.debug(
                "Discovering Bluetooth devices with connectable: %s", connectable
            )
            for service_info in async_discovered_service_info(
                self.hass, connectable=connectable
            ):
                if _LOGGER.isEnabledFor(logging.DEBUG):
                    all_devices += f"\n{self.format_device_info(service_info)}"
                if (
                    service_info.address in current_addresses
                    or service_info.address in devices
                ):
                    continue
                if await self._is_valid_device(service_info):
                    devices[service_info.address] = self._get_name(service_info)
                    valid_devices += f"\n{self.format_device_info(service_info)}"
        cached_devices = await self._get_cached_devices(current_addresses, devices)
        devices.update(cached_devices)
        if cached_devices:
            valid_devices += "\nCached Bluetooth devices:\n" + "\n".join(
                f"{address}: {name}" for address, name in cached_devices.items()
            )
        _LOGGER.debug("All Bluetooth devices:\n%s", all_devices)
        _LOGGER.info("BM6 Bluetooth devices:\n%s", valid_devices)
        _LOGGER.debug("Discovered devices: %s", devices)
        return devices

    async def _get_cached_devices(
        self, current_addresses: set[str], devices: dict[str, Any]
    ) -> dict[str, str]:
        """Get matching devices from Home Assistant's Bluetooth scanner cache."""
        cached_devices: dict[str, str] = {}
        cache_path = self.hass.config.path(".storage/bluetooth.remote_scanners")
        try:
            async with aiofiles.open(cache_path, encoding="utf-8") as f:
                cache = json.loads(await f.read())
        except FileNotFoundError:
            _LOGGER.debug("Bluetooth scanner cache not found at %s", cache_path)
            return cached_devices
        except (OSError, json.JSONDecodeError) as err:
            _LOGGER.warning("Could not read Bluetooth scanner cache: %s", err)
            return cached_devices

        for scanner_data in cache.get("data", {}).values():
            advertisements = scanner_data.get(
                "discovered_device_advertisement_datas", {}
            )
            for address, record in advertisements.items():
                if address in current_addresses or address in devices:
                    continue
                advertisement = record.get("advertisement_data", {})
                name = record.get("device", {}).get("name")
                if self._cached_advertisement_matches(name, advertisement):
                    cached_devices[address] = (
                        f"{name} {address}" if name else f"BM6 {address}"
                    )
        return cached_devices

    @staticmethod
    def _cached_advertisement_matches(
        name: str | None,
        advertisement: dict[str, Any],
    ) -> bool:
        """Return true if a cached advertisement matches the BM6 manifest."""
        local_name = advertisement.get("local_name")
        service_uuids = advertisement.get("service_uuids") or []
        return BM6ConfigFlow._has_bm6_identity(name, local_name, service_uuids)

    @staticmethod
    def _has_bm6_identity(
        name: str | None,
        local_name: str | None,
        service_uuids: list[str],
    ) -> bool:
        """Return true only for adverts that identify as a BM6 device."""
        names = {
            str(candidate).strip().casefold()
            for candidate in (name, local_name)
            if candidate
        }
        normalized_uuids = {str(uuid).casefold() for uuid in service_uuids}
        return bool(names & BM6_LOCAL_NAMES) and BM6_SERVICE_UUID in normalized_uuids

    async def _is_valid_device(self, service_info: BluetoothServiceInfoBleak) -> bool:
        """Check if the device matches the required UUIDs and is not already installed."""
        _LOGGER.debug(
            "Checking if device %s has BM6 identity", service_info
        )
        is_valid = self._has_bm6_identity(
            service_info.name,
            getattr(service_info, "local_name", None),
            service_info.service_uuids,
        )
        _LOGGER.debug("Device %s is valid: %s", service_info.address, is_valid)
        return is_valid

    @staticmethod
    def format_device_info(service_info: BluetoothServiceInfoBleak):
        """Format the device information for logging."""
        return (
            f"\nMAC:{service_info.address} Name:'{service_info.name}'\n"
            f"\tUUID:{','.join(f'({uuid})' for uuid in service_info.service_uuids)}\n"
            f"\tManufacturer:{','.join(f'({item})' for item in service_info.manufacturer_data.items())}\n"
            f"\tData:{','.join(f'({item})' for item in service_info.service_data.items())}\n"
        )

    async def async_step_bluetooth(
        self, 
        discovery_info: BluetoothServiceInfoBleak
    ) -> FlowResult:
        """Handle Bluetooth discovery."""
        _LOGGER.debug("Starting Bluetooth step with discovery info: %s", discovery_info)
        if not await self._is_valid_device(discovery_info):
            return self.async_abort(reason="not_supported")
        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()
        self.context["title_placeholders"] = {"name": self._get_name(discovery_info)}
        data = default_device_config(discovery_info.address)
        return self.async_create_entry(
            title=f"BM6 {discovery_info.address}",
            description="BM6 battery monitor",
            data=data,
        )

    async def async_step_bluetooth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Confirm discovery."""
        _LOGGER.debug("Starting Bluetooth confirm step with input: %s", user_input)
        device_address = self.context["unique_id"]
        data = default_device_config(device_address)
        return self.async_create_entry(
            title=f"BM6 {device_address}",
            description="BM6 battery monitor",
            data=data,
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the initial step."""
        _LOGGER.debug("Starting user step with input: %s", user_input)
        errors: dict[str, str] = {}
        if user_input is not None:
            device_address = user_input[CONF_DEVICE_ADDRESS]
            self._data.update(default_device_config(device_address))
            self._data.update(user_input)
            _LOGGER.debug("Updated data: %s", self._data)
            await self.async_set_unique_id(device_address, raise_on_progress=False)
            self._abort_if_unique_id_configured()
            if BatteryType(self._data[CONF_BATTERY_TYPE]) == BatteryType.Custom:
                return await self.async_step_custom_voltage()
            return self.async_create_entry(
                title=f"BM6 {device_address}",
                description="BM6 battery monitor",
                data=self._data,
            )
        if self.context.get("unique_id"):
            self._data[CONF_DEVICE_ADDRESS] = self.context["unique_id"]
            devices = {self.context["unique_id"]: self.context["title_placeholders"]["name"]}
        else:
            _LOGGER.debug("Getting devices...")
            devices = await self._get_devices()
            if not devices:
                _LOGGER.warning("No devices found, allowing manual MAC entry")
        schema = await build_schema(
            self.hass,
            self._data,
            devices,
            is_options_flow=False,
            config_page=ConfigPage.MAIN,
        )
        _LOGGER.debug("Showing user form with schema: %s", schema)
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_custom_calculation(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the custom calculation step."""
        _LOGGER.debug("Starting custom calculation step with input: %s", user_input)
        errors: dict[str, str] = {}
        if user_input is not None:
            self._data.update(user_input)
            _LOGGER.debug("Updated data: %s", self._data)
            if BatteryType(self._data[CONF_BATTERY_TYPE]) == BatteryType.Custom:
                return await self.async_step_custom_voltage()
            else:
                return self.async_create_entry(
                    title=f"BM6 {self._data[CONF_DEVICE_ADDRESS]}",
                    description="BM6 battery monitor",
                    data=self._data,
                )
        schema = await build_schema(
            self.hass,
            self._data,
            devices=None,
            is_options_flow=False,
            config_page=ConfigPage.CUSTOM_CALCULATION,
        )
        _LOGGER.debug("Showing custom calculation form with schema: %s", schema)
        return self.async_show_form(
            step_id="custom_calculation", data_schema=schema, errors=errors
        )

    async def async_step_custom_voltage(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the custom voltage step."""
        _LOGGER.debug("Starting custom voltage step with input: %s", user_input)
        errors: dict[str, str] = {}
        if user_input is not None:
            self._data.update(user_input)
            _LOGGER.debug("Updated data: %s", self._data)
            errors = validate_custom_voltage(self._data, errors)
            if not errors:
                return self.async_create_entry(
                    title=f"BM6 {self._data[CONF_DEVICE_ADDRESS]}",
                    description="BM6 battery monitor",
                    data=self._data,
                )
        schema = await build_schema(
            self.hass,
            self._data,
            devices=None,
            is_options_flow=False,
            config_page=ConfigPage.CUSTOM_VOLTAGE,
        )
        _LOGGER.debug("Showing custom voltage form with schema: %s", schema)
        return self.async_show_form(
            step_id="custom_voltage", data_schema=schema, errors=errors
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        """Get the options flow for this handler."""
        return BM6OptionsFlow(config_entry)


class BM6OptionsFlow(OptionsFlow):
    """Handle BM6 options."""

    VERSION = 1

    def __init__(self, config_entry: BM6ConfigEntry) -> None:
        """Initialize options flow."""
        self._config_entry = config_entry
        self._data: dict[str, str] = {
            **dict(config_entry.data),
            **{
                key: value
                for key, value in dict(config_entry.options).items()
                if key != CONF_LAST_DATA
            },
        }

    async def async_step_user(self, _user_input=None):
        return await self.async_step_init()

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle options flow."""
        _LOGGER.debug("Starting options flow init step with input: %s", user_input)
        errors: dict[str, str] = {}
        if user_input is not None:
            self._data.update(user_input)
            _LOGGER.debug("Updated data: %s", self._data)
            if BatteryType(self._data[CONF_BATTERY_TYPE]) == BatteryType.Custom:
                return await self.async_step_custom_voltage()
            return self._save_options()
        schema = await build_schema(
            self.hass,
            self._data,
            devices=None,
            is_options_flow=True,
            config_page=ConfigPage.MAIN,
        )
        _LOGGER.debug("Showing options form with schema: %s", schema)
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)

    async def async_step_custom_calculation(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the custom calculation step."""
        _LOGGER.debug("Starting custom calculation step with input: %s", user_input)
        errors: dict[str, str] = {}
        if user_input is not None:
            self._data.update(user_input)
            _LOGGER.debug("Updated data: %s", self._data)
            if BatteryType(self._data[CONF_BATTERY_TYPE]) == BatteryType.Custom:
                return await self.async_step_custom_voltage()
            else:
                return self._save_options()
        schema = await build_schema(
            self.hass,
            self._data,
            devices=None,
            is_options_flow=True,
            config_page=ConfigPage.CUSTOM_CALCULATION,
        )
        _LOGGER.debug("Showing custom calculation form with schema: %s", schema)
        return self.async_show_form(
            step_id="custom_calculation", data_schema=schema, errors=errors
        )

    async def async_step_custom_voltage(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the custom voltage step."""
        _LOGGER.debug("Starting custom voltage step with input: %s", user_input)
        errors: dict[str, str] = {}
        if user_input is not None:
            self._data.update(user_input)
            _LOGGER.debug("Updated data: %s", self._data)
            errors = validate_custom_voltage(self._data, errors)
            if not errors:
                return self._save_options()
        schema = await build_schema(
            self.hass,
            self._data,
            devices=None,
            is_options_flow=True,
            config_page=ConfigPage.CUSTOM_VOLTAGE,
        )
        _LOGGER.debug("Showing custom voltage form with schema: %s", schema)
        return self.async_show_form(
            step_id="custom_voltage", data_schema=schema, errors=errors
        )

    def _save_options(self) -> FlowResult:
        """Persist BM6 settings without dropping the saved runtime snapshot."""
        self.hass.config_entries.async_update_entry(
            self._config_entry, data=self._data
        )
        new_options = dict(self._config_entry.options)
        new_options.update(self._data)
        return self.async_create_entry(
            title=f"BM6 {self._data[CONF_DEVICE_ADDRESS]}",
            description="BM6 battery monitor",
            data=new_options,
        )
