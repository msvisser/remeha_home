"""Coordinator for fetching the Remeha Home data."""

from datetime import datetime, timedelta
import logging

import asyncio
from aiohttp import ClientError
from aiohttp.client_exceptions import ClientResponseError

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.exceptions import ConfigEntryAuthFailed

from .api import RemehaHomeAPI
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# Number of consecutive failed polls (60 s each) during which the last known
# data is kept. The Remeha cloud times out a few times a day; without this the
# entities flap to "unavailable" and energy counters report "unknown".
MAX_TOLERATED_FAILURES = 5

EMPTY_CONSUMPTION = {
    "heatingEnergyConsumed": 0.0,
    "hotWaterEnergyConsumed": 0.0,
    "coolingEnergyConsumed": 0.0,
    "heatingEnergyDelivered": 0.0,
    "hotWaterEnergyDelivered": 0.0,
    "coolingEnergyDelivered": 0.0,
}


class RemehaHomeUpdateCoordinator(DataUpdateCoordinator):
    """Remeha Home update coordinator."""

    config_entry: ConfigEntry

    def __init__(
        self, hass: HomeAssistant, config_entry: ConfigEntry, api: RemehaHomeAPI
    ) -> None:
        """Initialize Remeha Home update coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=60),
        )
        self.api = api
        self.items = {}
        self.device_info = {}
        self.technical_info = {}
        self.appliance_consumption_data = {}
        self.appliance_last_consumption_data_update = {}
        # Device registry ids of the appliances, used as via_device_id of the zones
        self._appliance_device_ids: dict[str, str] = {}
        self._consecutive_failures = 0

    async def _async_update_data(self):
        """Fetch data from API endpoint.

        Short cloud outages are bridged with the last known data for up to
        MAX_TOLERATED_FAILURES polls. Authentication errors are never bridged.
        """
        try:
            return await self._async_fetch()
        except ConfigEntryAuthFailed:
            raise
        except (TimeoutError, ClientError, UpdateFailed) as err:
            self._consecutive_failures += 1
            if self.data is not None and (
                self._consecutive_failures <= MAX_TOLERATED_FAILURES
            ):
                _LOGGER.debug(
                    "Remeha Home update failed (%s/%s), keeping last data: %r",
                    self._consecutive_failures,
                    MAX_TOLERATED_FAILURES,
                    err,
                )
                return self.data
            if isinstance(err, UpdateFailed):
                raise
            raise UpdateFailed(
                f"Error communicating with Remeha Home: {err!r}"
            ) from err

    async def _async_fetch(self):
        """Fetch and pre-process the dashboard data."""
        try:
            # Note: asyncio.TimeoutError and aiohttp.ClientError are already
            # handled by the data update coordinator.
            async with asyncio.timeout(30):
                data = await self.api.async_get_dashboard()
                _LOGGER.debug("Requested dashboard information: %s", data)
        except ClientResponseError as err:
            # Raising ConfigEntryAuthFailed will cancel future updates
            # and start a config flow with SOURCE_REAUTH (async_step_reauth)
            if err.status == 401:
                raise ConfigEntryAuthFailed from err

            raise UpdateFailed from err

        # Save the current time for appliance usage data updates
        now = datetime.now()

        for appliance in data["appliances"]:
            appliance_id = appliance["applianceId"]
            self.items[appliance_id] = appliance

            # Request appliance technical information the first time it is discovered
            if appliance_id not in self.technical_info:
                self.technical_info[appliance_id] = (
                    await self.api.async_get_appliance_technical_information(
                        appliance_id
                    )
                )
                _LOGGER.debug(
                    "Requested technical information for appliance %s: %s",
                    appliance_id,
                    self.technical_info[appliance_id],
                )

            # Only update appliance usage data every 15 minutes
            if (appliance_id not in self.appliance_last_consumption_data_update) or (
                now - self.appliance_last_consumption_data_update[appliance_id]
                >= timedelta(minutes=14, seconds=45)
            ):
                try:
                    consumption_data = (
                        await self.api.async_get_consumption_data_for_today(
                            appliance_id
                        )
                    )
                    _LOGGER.debug(
                        "Requested consumption data for appliance %s: %s",
                        appliance_id,
                        consumption_data,
                    )

                    if len(consumption_data["data"]) > 0:
                        self.appliance_consumption_data[appliance_id] = (
                            consumption_data["data"][0]
                        )
                    else:
                        # Normal shortly after midnight, before the first
                        # consumption of the new day is reported.
                        _LOGGER.debug(
                            "No consumption data found for appliance %s", appliance_id
                        )
                        self.appliance_consumption_data[appliance_id] = dict(
                            EMPTY_CONSUMPTION
                        )

                    self.appliance_last_consumption_data_update[appliance_id] = now
                except (ClientResponseError, ClientError, TimeoutError) as err:
                    _LOGGER.warning(
                        "Failed to request consumption data for appliance %s: %r",
                        appliance_id,
                        err,
                    )

            # Get the cached consumption data for the appliance or use default values
            appliance["consumptionData"] = self.appliance_consumption_data.get(
                appliance_id, dict(EMPTY_CONSUMPTION)
            )

            self.device_info[appliance_id] = DeviceInfo(
                identifiers={(DOMAIN, appliance_id)},
                name=appliance["houseName"],
                manufacturer="Remeha",
                model=self.technical_info[appliance_id]["applianceName"],
            )
            appliance_device_id = self._async_get_appliance_device_id(appliance_id)

            for climate_zone in appliance["climateZones"]:
                climate_zone_id = climate_zone["climateZoneId"]
                # This assumes that all climate zones for an appliance share the same gateway
                gateways = self.technical_info[appliance_id][
                    "internetConnectedGateways"
                ]

                if len(gateways) > 1:
                    _LOGGER.warning(
                        "Appliance %s has more than one gateway, using technical information from the first one",
                        appliance_id,
                    )

                if len(gateways) > 0:
                    gateway_info = gateways[0]
                else:
                    _LOGGER.warning(
                        "Appliance %s has no gateways, using unknown values",
                        appliance_id,
                    )
                    gateway_info = {
                        "name": "Unknown",
                        "hardwareVersion": "Unknown",
                        "softwareVersion": "Unknown",
                    }

                self.items[climate_zone_id] = climate_zone
                self.device_info[climate_zone_id] = DeviceInfo(
                    identifiers={(DOMAIN, climate_zone_id)},
                    name=climate_zone["name"],
                    manufacturer="Remeha",
                    model=gateway_info["name"],
                    hw_version=gateway_info["hardwareVersion"],
                    sw_version=gateway_info["softwareVersion"],
                    via_device_id=appliance_device_id,
                )

            for hot_water_zone in appliance["hotWaterZones"]:
                hot_water_zone_id = hot_water_zone["hotWaterZoneId"]
                self.items[hot_water_zone_id] = hot_water_zone
                self.device_info[hot_water_zone_id] = DeviceInfo(
                    identifiers={(DOMAIN, hot_water_zone_id)},
                    name=hot_water_zone["name"],
                    manufacturer="Remeha",
                    model="Hot Water Zone",
                    via_device_id=appliance_device_id,
                )

        self._consecutive_failures = 0
        return data

    def _async_get_appliance_device_id(self, appliance_id: str) -> str:
        """Register the appliance device and return its device registry id.

        via_device_id must reference an existing device, so the appliance is
        registered before the zone devices that link to it.
        """
        if (device_id := self._appliance_device_ids.get(appliance_id)) is None:
            info = self.device_info[appliance_id]
            # DeviceInfo is a dataclass with as_dict() since HA 2026.12; older
            # versions use a TypedDict.
            fields = info.as_dict() if hasattr(info, "as_dict") else dict(info)
            device = dr.async_get(self.hass).async_get_or_create(
                config_entry_id=self.config_entry.entry_id, **fields
            )
            device_id = self._appliance_device_ids[appliance_id] = device.id
        return device_id

    def get_by_id(self, item_id: str):
        """Return item with the specified item id."""
        return self.items.get(item_id)

    def get_device_info(self, item_id: str):
        """Return device info for the item with the specified id."""
        return self.device_info.get(item_id)
