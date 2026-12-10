"""Platform for Remeha Home water heater (DHW zone) integration."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.water_heater import (
    WaterHeaterEntity,
    WaterHeaterEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, PRECISION_WHOLE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import RemehaHomeAPI
from .const import DOMAIN
from .coordinator import RemehaHomeUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

# Home Assistant 2026.x renamed the temperature properties to native_* and
# deprecated the old names (removed in 2027.11). Older versions only know the old
# names, so the entity implements native_* and aliases the old names when needed.
_HAS_NATIVE_TEMPERATURE = hasattr(WaterHeaterEntity, "native_current_temperature")

OPERATION_SCHEDULE = "schedule"
OPERATION_COMFORT = "comfort"
OPERATION_ECO = "eco"
OPERATION_BOOST = "boost"

OPERATION_LIST = [OPERATION_SCHEDULE, OPERATION_COMFORT, OPERATION_ECO]

# Values of dhwZoneMode as reported by the API. Eco mode is set with the
# anti-frost endpoint, but the dashboard reports it as "Off". Unknown modes are
# reported as None and exposed unmodified in the `remeha_mode` attribute.
REMEHA_DHW_MODE_TO_OPERATION = {
    "Scheduling": OPERATION_SCHEDULE,
    "ContinuousComfort": OPERATION_COMFORT,
    "Off": OPERATION_ECO,
    "Boost": OPERATION_BOOST,
}

OPERATION_TO_REMEHA_DHW_MODE = {
    OPERATION_SCHEDULE: "Scheduling",
    OPERATION_COMFORT: "ContinuousComfort",
    OPERATION_ECO: "Off",
    OPERATION_BOOST: "Boost",
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Remeha Home water heater entities from a config entry."""
    api = hass.data[DOMAIN][entry.entry_id]["api"]
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]

    entities = []
    for appliance in coordinator.data["appliances"]:
        for hot_water_zone in appliance["hotWaterZones"]:
            hot_water_zone_id = hot_water_zone["hotWaterZoneId"]
            entities.append(
                RemehaHomeWaterHeaterEntity(api, coordinator, hot_water_zone_id)
            )

    async_add_entities(entities)


class RemehaHomeWaterHeaterEntity(CoordinatorEntity, WaterHeaterEntity):
    """Water heater entity representing a Remeha Home hot water (DHW) zone."""

    _attr_supported_features = (
        WaterHeaterEntityFeature.TARGET_TEMPERATURE
        | WaterHeaterEntityFeature.OPERATION_MODE
    )
    _attr_precision = PRECISION_WHOLE
    _attr_target_temperature_step = 1.0
    _attr_has_entity_name = True
    _attr_name = None

    def __init__(
        self,
        api: RemehaHomeAPI,
        coordinator: RemehaHomeUpdateCoordinator,
        hot_water_zone_id: str,
    ) -> None:
        """Create a Remeha Home water heater entity."""
        super().__init__(coordinator)
        self.api = api
        self.hot_water_zone_id = hot_water_zone_id

        self._attr_unique_id = "_".join([DOMAIN, self.hot_water_zone_id])

    @property
    def _data(self) -> dict:
        """Return the hot water zone information from the coordinator."""
        return self.coordinator.get_by_id(self.hot_water_zone_id)

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info for this device."""
        return self.coordinator.get_device_info(self.hot_water_zone_id)

    @property
    def native_temperature_unit(self) -> str:
        """Return the unit of measurement the entity reports temperatures in."""
        return UnitOfTemperature.CELSIUS

    @property
    def native_current_temperature(self) -> float | None:
        """Return the current water temperature."""
        return self._data.get("dhwTemperature")

    @property
    def native_target_temperature(self) -> float | None:
        """Return the setpoint the zone is currently heating towards."""
        return self._data.get("targetSetpoint")

    if not _HAS_NATIVE_TEMPERATURE:
        # Compatibility with Home Assistant versions before the native_* rename
        temperature_unit = native_temperature_unit
        current_temperature = native_current_temperature
        target_temperature = native_target_temperature

    @property
    def current_operation(self) -> str | None:
        """Return the current operation mode."""
        return REMEHA_DHW_MODE_TO_OPERATION.get(self._data.get("dhwZoneMode"))

    @property
    def operation_list(self) -> list[str]:
        """Return the available operation modes, including boost if supported."""
        if self._data.get("capabilityBoostMode"):
            return [*OPERATION_LIST, OPERATION_BOOST]
        return OPERATION_LIST

    def _active_setpoint_is_reduced(self) -> bool:
        """Return whether the reduced (eco) setpoint is the active one."""
        operation = self.current_operation
        if operation == OPERATION_ECO:
            return True
        if operation in (OPERATION_COMFORT, OPERATION_BOOST):
            # Boost heats the water to the comfort setpoint
            return False

        # In schedule mode, the active setpoint is whichever the target matches
        target = self._data.get("targetSetpoint")
        return (
            target is not None
            and target == self._data.get("reducedSetpoint")
            and target != self._data.get("comfortSetPoint")
        )

    @property
    def min_temp(self) -> float:
        """Return the minimum temperature of the active setpoint."""
        ranges = self._data.get("setPointRanges") or {}
        key = (
            "reducedSetpointMin"
            if self._active_setpoint_is_reduced()
            else "comfortSetpointMin"
        )
        value = ranges.get(key, self._data.get("setPointMin"))
        return value if value is not None else 10.0

    @property
    def max_temp(self) -> float:
        """Return the maximum temperature of the active setpoint."""
        ranges = self._data.get("setPointRanges") or {}
        key = (
            "reducedSetpointMax"
            if self._active_setpoint_is_reduced()
            else "comfortSetpointMax"
        )
        value = ranges.get(key, self._data.get("setPointMax"))
        return value if value is not None else 65.0

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the raw Remeha values that do not map onto water heater state."""
        data = self._data
        return {
            "remeha_mode": data.get("dhwZoneMode"),
            "dhw_status": data.get("dhwStatus"),
            "comfort_setpoint": data.get("comfortSetPoint"),
            "reduced_setpoint": data.get("reducedSetpoint"),
            "next_switch_activity": data.get("nextSwitchActivity"),
            "next_switch_time": data.get("nextSwitchTime"),
            "boost_supported": data.get("capabilityBoostMode"),
            "boost_end_time": data.get("boostModeEndTime"),
        }

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set the active (comfort or reduced) setpoint of the hot water zone."""
        if (temperature := kwargs.get(ATTR_TEMPERATURE)) is None:
            return

        if self._active_setpoint_is_reduced():
            _LOGGER.debug("Setting DHW reduced setpoint to %s", temperature)
            await self.api.async_set_dhw_reduced_setpoint(
                self.hot_water_zone_id, temperature
            )
            self._data["reducedSetpoint"] = temperature
        else:
            _LOGGER.debug("Setting DHW comfort setpoint to %s", temperature)
            await self.api.async_set_dhw_comfort_setpoint(
                self.hot_water_zone_id, temperature
            )
            self._data["comfortSetPoint"] = temperature

        # Temporarily override the coordinator state until the next poll
        self._data["targetSetpoint"] = temperature
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()

    async def async_set_operation_mode(self, operation_mode: str) -> None:
        """Set the operation mode of the hot water zone."""
        _LOGGER.debug("Setting DHW operation mode to %s", operation_mode)

        if operation_mode == OPERATION_SCHEDULE:
            await self.api.async_set_dhw_mode_schedule(self.hot_water_zone_id)
        elif operation_mode == OPERATION_COMFORT:
            await self.api.async_set_dhw_mode_continuous_comfort(
                self.hot_water_zone_id
            )
        elif operation_mode == OPERATION_ECO:
            await self.api.async_set_dhw_mode_anti_frost(self.hot_water_zone_id)
        elif (
            operation_mode == OPERATION_BOOST
            and self._data.get("capabilityBoostMode")
        ):
            await self.api.async_activate_dhw_boost(self.hot_water_zone_id)
        else:
            raise ValueError(f"Unsupported operation mode: {operation_mode}")

        # Temporarily override the coordinator state until the next poll
        self._data["dhwZoneMode"] = OPERATION_TO_REMEHA_DHW_MODE[operation_mode]
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()
