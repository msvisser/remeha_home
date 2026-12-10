"""Platform for Remeha Home number integration."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import logging

from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import RemehaHomeAPI
from .const import DOMAIN
from .coordinator import RemehaHomeUpdateCoordinator

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class RemehaHomeSetpointDescription(NumberEntityDescription):
    """Describes a Remeha Home hot water setpoint number entity."""

    min_key: str
    max_key: str
    default_min: float
    default_max: float
    set_fn: Callable[[RemehaHomeAPI, str, float], Awaitable[None]]


# Note: the dashboard uses "comfortSetPoint" and "reducedSetpoint" (sic)
HOT_WATER_ZONE_SETPOINT_TYPES = [
    RemehaHomeSetpointDescription(
        key="comfortSetPoint",
        name="Comfort Setpoint",
        icon="mdi:water-thermometer",
        device_class=NumberDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        native_step=1.0,
        mode=NumberMode.BOX,
        min_key="comfortSetpointMin",
        max_key="comfortSetpointMax",
        default_min=40.0,
        default_max=65.0,
        set_fn=lambda api, zone_id, value: api.async_set_dhw_comfort_setpoint(
            zone_id, value
        ),
    ),
    RemehaHomeSetpointDescription(
        key="reducedSetpoint",
        name="Reduced Setpoint",
        icon="mdi:water-thermometer-outline",
        device_class=NumberDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        native_step=1.0,
        mode=NumberMode.BOX,
        min_key="reducedSetpointMin",
        max_key="reducedSetpointMax",
        default_min=10.0,
        default_max=60.0,
        set_fn=lambda api, zone_id, value: api.async_set_dhw_reduced_setpoint(
            zone_id, value
        ),
    ),
]


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the Remeha Home number entities from a config entry."""
    api = hass.data[DOMAIN][entry.entry_id]["api"]
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]

    entities = []
    for appliance in coordinator.data["appliances"]:
        for hot_water_zone in appliance["hotWaterZones"]:
            hot_water_zone_id = hot_water_zone["hotWaterZoneId"]
            for entity_description in HOT_WATER_ZONE_SETPOINT_TYPES:
                if entity_description.key in hot_water_zone:
                    entities.append(
                        RemehaHomeSetpointNumber(
                            api, coordinator, hot_water_zone_id, entity_description
                        )
                    )

    async_add_entities(entities)


class RemehaHomeSetpointNumber(CoordinatorEntity, NumberEntity):
    """Number entity for a Remeha Home hot water zone setpoint."""

    _attr_has_entity_name = True
    entity_description: RemehaHomeSetpointDescription

    def __init__(
        self,
        api: RemehaHomeAPI,
        coordinator: RemehaHomeUpdateCoordinator,
        hot_water_zone_id: str,
        entity_description: RemehaHomeSetpointDescription,
    ) -> None:
        """Create a Remeha Home setpoint number entity."""
        super().__init__(coordinator)
        self.api = api
        self.hot_water_zone_id = hot_water_zone_id
        self.entity_description = entity_description
        self._attr_unique_id = "_".join(
            [DOMAIN, self.hot_water_zone_id, entity_description.key]
        )

    @property
    def _data(self) -> dict:
        """Return the hot water zone information from the coordinator."""
        return self.coordinator.get_by_id(self.hot_water_zone_id)

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info for this device."""
        return self.coordinator.get_device_info(self.hot_water_zone_id)

    def _range_value(self, key: str, default: float) -> float:
        value = (self._data.get("setPointRanges") or {}).get(key)
        return value if value is not None else default

    @property
    def native_min_value(self) -> float:
        """Return the minimum setpoint."""
        return self._range_value(
            self.entity_description.min_key, self.entity_description.default_min
        )

    @property
    def native_max_value(self) -> float:
        """Return the maximum setpoint."""
        return self._range_value(
            self.entity_description.max_key, self.entity_description.default_max
        )

    @property
    def native_value(self) -> float | None:
        """Return the current setpoint."""
        return self._data.get(self.entity_description.key)

    async def async_set_native_value(self, value: float) -> None:
        """Set a new setpoint."""
        _LOGGER.debug("Setting DHW %s to %s", self.entity_description.key, value)
        await self.entity_description.set_fn(self.api, self.hot_water_zone_id, value)

        # Temporarily override the coordinator state until the next poll
        self._data[self.entity_description.key] = value
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()
