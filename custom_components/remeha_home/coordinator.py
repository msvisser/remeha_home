"""Coordinator for fetching the Remeha Home data."""

from __future__ import annotations

from collections import Counter
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, nullcontext
from datetime import date, datetime, timedelta
import logging

from aiohttp.client_exceptions import ClientError, ClientResponseError

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.redact import async_redact_data
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.exceptions import ConfigEntryAuthFailed

from .api import RemehaHomeAPI
from .const import DAY_COMPLETE_TIME, DOMAIN, TO_REDACT
from .producer_ids import ProducerIdResolver, is_valid_producer
from .util import detect_dhw_setpoint_activity, get_consumption_day, solar_thermals

_LOGGER = logging.getLogger(__name__)

MAX_FAILED_UPDATES = 3

# How long a pre-heat setting written from Home Assistant wins over the dashboard.
# The read right after a write can still answer with the setting from before it, and
# a change of another zone of the appliance, which sends every zone, would send that
# old setting back. This covers the read right after the write and the update a
# minute later. After it the dashboard wins, so a setting the appliance didn't take
# doesn't show for long.
PRE_HEAT_SETTLE_TIME = timedelta(minutes=2)

PRODUCER_TYPE_NAMES = {
    "HeatPumpAirSource": "Heat Pump (Air Source)",
    "HeatPumpGroundSource": "Heat Pump (Ground Source)",
    "HeatPumpWaterSource": "Heat Pump (Water Source)",
    "GasBoiler": "Gas Boiler",
    "OilBoiler": "Oil Boiler",
    "ElectricBoiler": "Electric Boiler",
    "CHP": "CHP",
    "SolarThermal": "Solar Thermal",
}

PRODUCER_STATS = [
    "energyConsumptionCH",
    "energyConsumptionDHW",
    "energyConsumptionCooling",
    "energyConsumptionTotal",
    "energyProductionCH",
    "energyProductionDHW",
    "energyProductionCooling",
    "energyProductionTotal",
]

APPLIANCE_CONSUMPTION_DEFAULT_DATA = {
    "heatingEnergyConsumed": 0.0,
    "hotWaterEnergyConsumed": 0.0,
    "coolingEnergyConsumed": 0.0,
    "heatingEnergyDelivered": 0.0,
    "hotWaterEnergyDelivered": 0.0,
    "coolingEnergyDelivered": 0.0,
}


def get_producers(consumption: dict) -> list[dict]:
    """Return the producers (heat sources) in the consumption data of an appliance."""
    producer_stats = consumption.get("producerPerformanceStatistics")
    return (producer_stats or {}).get("producers") or []


def get_energy_figures(consumption: dict) -> list:
    """Return the energy figures of an appliance and its producers, to compare them.

    Only the energy: the other fields, such as the time of the latest data and the
    seasonal efficiency, can change while the energy doesn't.
    """
    return [
        [consumption.get(key) for key in APPLIANCE_CONSUMPTION_DEFAULT_DATA],
        *(
            [producer.get(stat) for stat in PRODUCER_STATS]
            for producer in get_producers(consumption)
        ),
    ]


def has_lower_energy(consumption: dict, previous: dict) -> bool:
    """Return whether an energy figure is lower than in the previous consumption.

    The energy of a day only goes up, so lower figures belong to another day. The
    producers are compared by heat source. A producer that had energy and is missing
    counts as lower: its sensors would go to 0.
    """

    def figures(data: dict) -> dict:
        result = {key: data.get(key) for key in APPLIANCE_CONSUMPTION_DEFAULT_DATA}
        for producer in get_producers(data):
            source = (
                producer.get("instanceWithinDevice"),
                producer.get("producerType"),
                producer.get("energyType"),
            )
            for stat in PRODUCER_STATS:
                result[(*source, stat)] = producer.get(stat)
        return result

    before = figures(previous)
    after = figures(consumption)

    def is_lower(key, value) -> bool:
        if not isinstance(value, int | float):
            return False
        if key not in after:
            # Only a producer can be missing
            return value > 0
        return isinstance(after[key], int | float) and after[key] < value

    return any(is_lower(key, value) for key, value in before.items())


def is_reported(consumption_data: dict) -> bool:
    """Return whether the response has figures, not only the empty start of a day."""
    data = consumption_data["data"]
    return len(data) > 0 and data[0].get("isDataReported") is True


class RemehaHomeUpdateCoordinator(DataUpdateCoordinator):
    """Remeha Home update coordinator."""

    def __init__(
        self, hass: HomeAssistant, api: RemehaHomeAPI, config_entry: ConfigEntry
    ) -> None:
        """Initialize Remeha Home update coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=60),
        )
        self.holiday_zone_command: (
            Callable[[str, bool], AbstractAsyncContextManager[None]] | None
        ) = None
        self.api = api
        self.items = {}
        self.device_info = {}
        self.technical_info = {}
        self.appliance_consumption_data = {}
        self.appliance_last_consumption_data_update = {}
        # The day whose figures the sensors show: today, or yesterday until Remeha
        # has finished it (see _async_update_consumption). Also tells an empty
        # response during the day apart from the start of a new day. Unknown after a
        # start until Remeha reports figures.
        self.appliance_consumption_data_date: dict[str, date] = {}
        self.appliance_producer_ids: dict[str, set[str]] = {}
        self.producer_id_resolver = ProducerIdResolver()
        self.on_producer_ids_changed = None
        self.dhw_activity_cache = {}
        self.heating_curve_data: dict[str, dict] = {}
        self.heating_curve_last_update: dict[str, datetime] = {}
        self.heating_curve_unsupported: set[str] = set()
        self.activities_data: dict[str, list] = {}
        self.activities_last_update: dict[str, datetime] = {}
        # The switching points of the active clock program of each zone
        self.time_program_data: dict[str, dict] = {}
        # The details of each solar thermal system: temperatures and pump speed
        self.solar_thermal_data: dict[str, object] = {}
        self.solar_thermal_last_update: dict[str, datetime] = {}
        self.time_program_last_update: dict[str, datetime] = {}
        # The pre-heat settings written from Home Assistant that the dashboard doesn't
        # report yet, with the time of the write, see _keep_written_pre_heat
        self.pre_heat_written: dict[str, tuple[bool, datetime]] = {}
        # Failed updates in a row, see _async_update_data
        self.failed_updates = 0

    async def _async_update_data(self):
        """Fetch the data, and keep the previous data when an update fails once.

        The Remeha API regularly times out for a minute or two. Keeping the
        previous data for a few updates stops the entities from becoming
        unavailable every time that happens.
        """
        try:
            data = await self._async_fetch_data()
        except ClientResponseError as err:
            # Raising ConfigEntryAuthFailed will cancel future updates
            # and start a config flow with SOURCE_REAUTH (async_step_reauth)
            if err.status == 401:
                raise ConfigEntryAuthFailed from err
            reason = f"{err.status}, {err.message}"
            error = err
        except TimeoutError as err:
            reason = "timeout"
            error = err
        except ClientError as err:
            reason = str(err) or type(err).__name__
            error = err
        else:
            self.failed_updates = 0
            return data

        self.failed_updates += 1
        if self.data is not None and self.failed_updates < MAX_FAILED_UPDATES:
            _LOGGER.debug(
                "Failed to update the data (%s), keeping the previous data", reason
            )
            return self.data
        raise UpdateFailed(f"Failed to update the data: {reason}") from error

    async def _async_fetch_data(self):
        """Fetch data from API endpoint.

        This is the place to pre-process the data to lookup tables
        so entities can quickly look up their data.
        """
        data = await self.api.async_get_dashboard()
        _LOGGER.debug(
            "Requested dashboard information: %s", async_redact_data(data, TO_REDACT)
        )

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
                    async_redact_data(self.technical_info[appliance_id], TO_REDACT),
                )

            # Only update appliance usage data every 15 minutes
            if (appliance_id not in self.appliance_last_consumption_data_update) or (
                now - self.appliance_last_consumption_data_update[appliance_id]
                >= timedelta(minutes=14, seconds=45)
            ):
                try:
                    await self._async_update_consumption(appliance, now)
                except ClientResponseError as err:
                    _LOGGER.warning(
                        "Failed to request consumption data for appliance %s: %s",
                        appliance_id,
                        err,
                    )
                except Exception:
                    # Consumption data is optional, so a problem with it must never
                    # fail the whole update and make the climate entities unavailable.
                    # Keep the previous data and retry at the next consumption interval.
                    _LOGGER.exception(
                        "Failed to update consumption data for appliance %s",
                        appliance_id,
                    )
                    self.appliance_last_consumption_data_update[appliance_id] = now

            # Get the cached consumption data for the appliance or use default values
            if appliance_id in self.appliance_consumption_data:
                appliance["consumptionData"] = self.appliance_consumption_data[
                    appliance_id
                ]
            else:
                appliance["consumptionData"] = dict(APPLIANCE_CONSUMPTION_DEFAULT_DATA)

            appliance_device = {
                "identifiers": {(DOMAIN, appliance_id)},
                "name": appliance["houseName"],
                "manufacturer": "Remeha",
                "model": self.technical_info[appliance_id]["applianceName"],
            }
            self.device_info[appliance_id] = DeviceInfo(**appliance_device)
            # Register the appliance first: its zones and producers are linked to
            # it by its device id. The fields are passed on their own, because
            # Home Assistant 2027.12 can no longer unpack a DeviceInfo.
            appliance_device_id = (
                dr.async_get(self.hass)
                .async_get_or_create(
                    config_entry_id=self.config_entry.entry_id,
                    **appliance_device,
                )
                .id
            )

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

                await self._async_update_heating_curve(climate_zone_id, now)
                climate_zone["heatingCurve"] = self.heating_curve_data.get(
                    climate_zone_id, {}
                )
                self._keep_written_pre_heat(climate_zone, now)
                self.items[climate_zone_id] = climate_zone

                await self._async_update_activities(climate_zone_id, now)
                await self._async_update_time_program(
                    climate_zone_id,
                    climate_zone.get("activeHeatingClimateTimeProgramNumber"),
                    self.api.async_get_heating_time_program,
                    now,
                )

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
                hot_water_zone["dhwCurrentActivity"] = self._derive_dhw_activity(
                    hot_water_zone
                )
                await self._async_update_time_program(
                    hot_water_zone_id,
                    hot_water_zone.get("activeDwhTimeProgramNumber"),
                    self.api.async_get_hot_water_time_program,
                    now,
                )

                self.items[hot_water_zone_id] = hot_water_zone
                self.device_info[hot_water_zone_id] = DeviceInfo(
                    identifiers={(DOMAIN, hot_water_zone_id)},
                    name=hot_water_zone["name"],
                    manufacturer="Remeha",
                    model="Hot Water Zone",
                    via_device_id=appliance_device_id,
                )

            for solar_thermal in solar_thermals(appliance):
                solar_thermal_id = solar_thermal["solarThermalId"]
                await self._async_update_solar_thermal(solar_thermal_id, now)
                # The temperatures and pump speed for the sensors of the device
                solar_thermal["details"] = self.solar_thermal_data.get(solar_thermal_id)
                self.items[solar_thermal_id] = solar_thermal
                self.device_info[solar_thermal_id] = DeviceInfo(
                    identifiers={(DOMAIN, solar_thermal_id)},
                    name="Solar Thermal System",
                    manufacturer="Remeha",
                    model="Solar Thermal System",
                    via_device_id=appliance_device_id,
                )

            self._update_producers(
                appliance_id,
                appliance_device_id,
                get_producers(appliance["consumptionData"]),
            )
        return data

    async def _async_update_consumption(self, appliance: dict, now: datetime) -> None:
        """Request the energy consumption of an appliance.

        The sensors show the figures of today, but Remeha reports energy about 2
        hours late and keeps adding the last hours of a day after midnight. So after
        midnight the sensors show yesterday's figures until yesterday is complete:
        when Remeha reports today and yesterday's figures no longer change, or at
        DAY_COMPLETE_TIME. Then they go to 0 for one update, the reset that Home
        Assistant needs to count today's figures from 0 again.
        """
        appliance_id = appliance["applianceId"]
        today = now.date()
        yesterday = today - timedelta(days=1)
        shown_day = self.appliance_consumption_data_date.get(appliance_id)

        consumption_data = await self.api.async_get_consumption_data_for_today(
            appliance_id
        )
        _LOGGER.debug(
            "Requested consumption data for appliance %s: %s",
            appliance_id,
            async_redact_data(consumption_data, TO_REDACT),
        )

        if shown_day == yesterday and now.time() < DAY_COMPLETE_TIME:
            # Finishing yesterday. Not after a start (shown_day unknown): the sensors
            # may have shown today's figures before it, and yesterday's figures after
            # those would count yesterday twice.
            previous = self.appliance_consumption_data[appliance_id]
            consumption = await self._async_get_consumption_of_day(
                appliance, yesterday
            )
            if consumption is not None and has_lower_energy(consumption, previous):
                # A safety net: lower figures are not yesterday's, and showing them
                # would count yesterday twice
                _LOGGER.debug(
                    "Consumption data of %s for appliance %s is lower than before",
                    yesterday,
                    appliance_id,
                )
                consumption = None
            if consumption is None:
                _LOGGER.debug(
                    "No consumption data of %s found for appliance %s, keeping its values",
                    yesterday,
                    appliance_id,
                )
                consumption = previous
            elif is_reported(consumption_data) and get_energy_figures(
                consumption
            ) == get_energy_figures(previous):
                # Remeha reports the energy in order, so once today is reported and
                # yesterday's figures stay the same, yesterday is complete
                self._start_new_day(appliance_id, today)
                return
        elif len(consumption_data["data"]) > 0:
            if shown_day is not None and shown_day < today:
                # The sensors still show an earlier day, after DAY_COMPLETE_TIME
                self._start_new_day(appliance_id, today)
                return
            consumption = self._process_consumption_data(
                appliance, consumption_data["data"][0]
            )
            if shown_day == today and has_lower_energy(
                consumption, self.appliance_consumption_data[appliance_id]
            ):
                # Not today's figures: a drop would be seen as a reset and count
                # the day twice, for example right after midnight when the process
                # runs in another time zone than Home Assistant
                _LOGGER.debug(
                    "Consumption data for appliance %s is lower than before, keeping today's values",
                    appliance_id,
                )
                consumption = self.appliance_consumption_data[appliance_id]
            self.appliance_consumption_data_date[appliance_id] = today
        elif shown_day == today:
            # Empty response during the day: keep today's values, a drop to 0
            # would be seen as a reset and double count the day's consumption
            _LOGGER.debug(
                "No consumption data found for appliance %s, keeping today's values",
                appliance_id,
            )
            consumption = self.appliance_consumption_data[appliance_id]
        else:
            # Normal right after midnight after a start, or at DAY_COMPLETE_TIME,
            # before the API has data for today
            _LOGGER.debug(
                "No consumption data found for appliance %s", appliance_id
            )
            consumption = dict(APPLIANCE_CONSUMPTION_DEFAULT_DATA)

        self.appliance_consumption_data[appliance_id] = consumption
        self.appliance_last_consumption_data_update[appliance_id] = now

    async def _async_get_consumption_of_day(
        self, appliance: dict, day: date
    ) -> dict | None:
        """Request the consumption of an appliance on an earlier day, None if missing."""
        appliance_id = appliance["applianceId"]
        consumption_data = await self.api.async_get_consumption_data_for_range(
            appliance_id, day, day
        )
        _LOGGER.debug(
            "Requested consumption data of %s for appliance %s: %s",
            day,
            appliance_id,
            async_redact_data(consumption_data, TO_REDACT),
        )
        for item in consumption_data["data"]:
            # An item without figures counts as missing: its zeros would be a reset,
            # and the day's figures after it would be counted twice. Zeros can also
            # come with isDataReported true; has_lower_energy catches those.
            if item.get("isDataReported") is False:
                continue
            # Right after midnight the item of the new day can carry yesterday's date
            if get_consumption_day(item) == day:
                return self._process_consumption_data(appliance, item)
        return None

    def _start_new_day(self, appliance_id: str, today: date) -> None:
        """Show today's figures from 0, after those of an earlier day.

        The figures go to 0 first, also those of the producers, which aren't
        listed: Home Assistant sees a reset, also when today's figures are close to
        yesterday's. The update time isn't recorded, so the next update, a minute
        later, reads today's figures.
        """
        _LOGGER.debug("Starting a new day for appliance %s", appliance_id)
        self.appliance_consumption_data[appliance_id] = dict(
            APPLIANCE_CONSUMPTION_DEFAULT_DATA
        )
        self.appliance_consumption_data_date[appliance_id] = today

    async def _async_update_heating_curve(
        self, climate_zone_id: str, now: datetime
    ) -> None:
        """Request the heating curve of a climate zone every 15 minutes.

        A write from Home Assistant counts as an update (see set_heating_curve): like
        for the activities, the read right after a write can answer with the values
        from before it.
        """
        if climate_zone_id in self.heating_curve_unsupported:
            return

        last_update = self.heating_curve_last_update.get(climate_zone_id)
        if last_update is not None and now - last_update < timedelta(
            minutes=14, seconds=45
        ):
            return

        self.heating_curve_last_update[climate_zone_id] = now
        try:
            self.heating_curve_data[climate_zone_id] = (
                await self.api.async_get_heating_curve(climate_zone_id)
            )
            _LOGGER.debug(
                "Requested heating curve data for climate zone %s: %s",
                climate_zone_id,
                self.heating_curve_data[climate_zone_id],
            )
        except ClientResponseError as err:
            # A client error before any successful request means the zone has no heating curve
            if (
                climate_zone_id not in self.heating_curve_data
                and 400 <= err.status < 500
            ):
                self.heating_curve_unsupported.add(climate_zone_id)
                _LOGGER.info(
                    "Heating curve is not available for climate zone %s: %s",
                    climate_zone_id,
                    err,
                )
            else:
                _LOGGER.warning(
                    "Failed to request heating curve data for climate zone %s: %s",
                    climate_zone_id,
                    err,
                )
        except (ClientError, TimeoutError) as err:
            # Optional: requested again at the next interval
            _LOGGER.warning(
                "Failed to request heating curve data for climate zone %s: %r",
                climate_zone_id,
                err,
            )

    async def _async_update_activities(
        self, climate_zone_id: str, now: datetime
    ) -> None:
        """Request the activities of a climate zone every 15 minutes.

        Until the first request succeeds, they are requested at every update. After
        that every 15 minutes, so changes made in the Remeha Home app show up. A write
        from Home Assistant counts as an update (see set_activities): the read right
        after a write has answered with values from before it.
        """
        last_update = self.activities_last_update.get(climate_zone_id)
        if (
            climate_zone_id in self.activities_data
            and last_update is not None
            and now - last_update < timedelta(minutes=14, seconds=45)
        ):
            return

        try:
            activities = await self.api.async_get_activities(climate_zone_id)
        except (ClientError, TimeoutError) as err:
            # Optional: the last known activities are kept, and requested again at
            # the next update
            _LOGGER.warning(
                "Failed to request activities data for climate zone %s: %r",
                climate_zone_id,
                err,
            )
            return

        _LOGGER.debug(
            "Requested activities data for climate zone %s: %s",
            climate_zone_id,
            async_redact_data(activities, TO_REDACT),
        )
        self.set_activities(climate_zone_id, activities, now)

    async def _async_update_solar_thermal(
        self, solar_thermal_id: str, now: datetime
    ) -> None:
        """Request the details of a solar thermal system every 5 minutes.

        They have the collector and tank temperature and the pump speed, which
        change quickly when the sun comes out. A failed request keeps the last
        details and is tried again after 5 minutes as well, so an appliance without
        these details doesn't cause a request every minute.
        """
        last_update = self.solar_thermal_last_update.get(solar_thermal_id)
        if last_update is not None and now - last_update < timedelta(
            minutes=4, seconds=45
        ):
            return
        self.solar_thermal_last_update[solar_thermal_id] = now
        try:
            details = await self.api.async_get_solar_thermal(solar_thermal_id)
        except (ClientError, TimeoutError) as err:
            _LOGGER.debug(
                "Failed to request the details of solar thermal system %s: %r",
                solar_thermal_id,
                err,
            )
            return
        _LOGGER.debug(
            "Requested the details of solar thermal system %s: %s",
            solar_thermal_id,
            async_redact_data(details, TO_REDACT),
        )
        self.solar_thermal_data[solar_thermal_id] = details

    async def _async_update_time_program(
        self,
        zone_id: str,
        program: object,
        request: Callable[[str, int], Awaitable[dict]],
        now: datetime,
    ) -> None:
        """Request the active clock program of a zone.

        It is requested when it isn't known yet, when another program becomes
        active, and every 15 minutes, so changes made in the Remeha Home app show
        up. A failed request keeps the last known program and is tried again at the
        next update.
        """
        if isinstance(program, bool) or not isinstance(program, int):
            return
        known = self.time_program_data.get(zone_id)
        last_update = self.time_program_last_update.get(zone_id)
        if (
            known is not None
            and known["program"] == program
            and last_update is not None
            and now - last_update < timedelta(minutes=14, seconds=45)
        ):
            return

        try:
            time_program = await request(zone_id, program)
        except (ClientError, TimeoutError) as err:
            _LOGGER.warning(
                "Failed to request clock program %s of zone %s: %r",
                program,
                zone_id,
                err,
            )
            return

        _LOGGER.debug(
            "Requested clock program %s of zone %s: %s", program, zone_id, time_program
        )
        self.time_program_data[zone_id] = {"program": program, "data": time_program}
        self.time_program_last_update[zone_id] = now

    def get_time_program(self, zone_id: str, program: object) -> dict | None:
        """Return the clock program of a zone, None when another one is known."""
        known = self.time_program_data.get(zone_id)
        if known is None or known["program"] != program:
            return None
        return known["data"]

    def set_activities(
        self, climate_zone_id: str, activities: list, now: datetime | None = None
    ) -> None:
        """Store the activities of a climate zone, read or just written."""
        self.activities_data[climate_zone_id] = activities
        self.activities_last_update[climate_zone_id] = now or datetime.now()

    def set_heating_curve(
        self,
        climate_zone_id: str,
        slope: float,
        base_setpoint: float,
        now: datetime | None = None,
    ) -> None:
        """Store the slope and base setpoint just written for a climate zone.

        The stored heating curve is changed in place: the climate zone in the
        dashboard holds the same dict in its heatingCurve.
        """
        self.heating_curve_data.setdefault(climate_zone_id, {}).update(
            slope=slope, baseSetpoint=base_setpoint
        )
        self.heating_curve_last_update[climate_zone_id] = now or datetime.now()

    def set_pre_heat(
        self, climate_zone_id: str, enabled: bool, now: datetime | None = None
    ) -> None:
        """Remember a pre-heat setting just written, see _keep_written_pre_heat."""
        self.pre_heat_written[climate_zone_id] = (enabled, now or datetime.now())

    def _keep_written_pre_heat(self, climate_zone: dict, now: datetime) -> None:
        """Keep a pre-heat setting just written while the dashboard reports the old one.

        The setting is kept for PRE_HEAT_SETTLE_TIME at most. It is forgotten as soon
        as the dashboard reports it, so a later change in the Remeha Home app shows.
        """
        climate_zone_id = climate_zone["climateZoneId"]
        written = self.pre_heat_written.get(climate_zone_id)
        if written is None:
            return
        enabled, written_at = written
        pre_heat = climate_zone.get("preHeat") or {}
        reported = pre_heat.get("enabled")
        # The write can be newer than now: it can land while this update waits for the
        # requests after the dashboard, and then this dashboard is from before it
        settling = now - written_at < PRE_HEAT_SETTLE_TIME
        if reported == enabled or not settling:
            del self.pre_heat_written[climate_zone_id]
        elif isinstance(reported, bool):
            _LOGGER.debug(
                "Pre-heat of climate zone %s is still reported as %s, keeping %s",
                climate_zone_id,
                reported,
                enabled,
            )
            pre_heat["enabled"] = enabled

    def _update_producers(
        self, appliance_id: str, appliance_device_id: str, producers: list[dict]
    ) -> None:
        """Register the producers (heat sources) of an appliance as devices."""
        # A hybrid may initially report only its boiler. If an electric entity
        # already owns that instance's legacy ID, don't reassign it to gas.
        existing_electric_legacy_ids = set()
        if self.items[appliance_id].get("applianceType") == "HeatPump":
            entity_registry = er.async_get(self.hass)
            for producer in producers:
                if not is_valid_producer(producer):
                    continue
                if producer.get("energyType") != "NaturalGas":
                    continue
                legacy = f"{appliance_id}_{producer['instanceWithinDevice']}"
                if entity_registry.async_get_entity_id(
                    "sensor", DOMAIN, f"{DOMAIN}_{legacy}_seasonalEfficiency"
                ):
                    existing_electric_legacy_ids.add(legacy)

        resolved, changed = self.producer_id_resolver.resolve(
            appliance_id,
            producers,
            appliance_type=self.items[appliance_id].get("applianceType"),
            existing_electric_legacy_ids=existing_electric_legacy_ids,
        )
        type_counts = Counter(producer.get("producerType") for producer, _ in resolved)
        current_ids = set()

        for producer, producer_id in resolved:
            current_ids.add(producer_id)
            self.items[producer_id] = producer

            producer_type = producer.get("producerType", "Producer")
            producer_label = PRODUCER_TYPE_NAMES.get(producer_type, producer_type)
            # Only number the producers when there are several of the same type
            if type_counts[producer_type] > 1:
                name = f"{producer_label} {producer['instanceWithinDevice']}"
            else:
                name = producer_label
            self.device_info[producer_id] = DeviceInfo(
                identifiers={(DOMAIN, producer_id)},
                name=name,
                manufacturer="Remeha",
                model=producer_label,
                via_device_id=appliance_device_id,
            )

        # Right after midnight the API doesn't list the producers until the data
        # for the new day is reported. Their values for the new day are 0, not the
        # values of yesterday. The seasonal efficiency is kept, it's a running value.
        known_ids = self.appliance_producer_ids.setdefault(appliance_id, set())
        for producer_id in known_ids - current_ids:
            self.items[producer_id] = {
                **self.items[producer_id],
                **dict.fromkeys(PRODUCER_STATS, 0.0),
            }
        known_ids |= current_ids
        if changed and self.on_producer_ids_changed is not None:
            self.on_producer_ids_changed()

    def _process_consumption_data(self, appliance: dict, consumption: dict) -> dict:
        """Prepare the consumption data of an appliance and its producers."""
        # Start from the defaults so a missing appliance total is 0.0 instead of unknown
        consumption = {**APPLIANCE_CONSUMPTION_DEFAULT_DATA, **consumption}

        for producer in get_producers(consumption):
            # The API reports null for energy a producer doesn't use or deliver, e.g.
            # hot water for a heat pump when the boiler heats the water
            for producer_stat in PRODUCER_STATS:
                if not isinstance(producer.get(producer_stat), int | float):
                    producer[producer_stat] = 0.0

            if producer.get("energyType") == "NaturalGas":
                # Recalculate energy values back to gas values when Gas device
                calorific_value = float(appliance["gasCalorificValue"])
                for key in ("energyConsumptionCH", "energyConsumptionDHW"):
                    producer[key] = round(producer[key] / calorific_value, 2)

        return consumption

    def async_holiday_zone_command(
        self, zone_id: str, preserve_during_holiday: bool = True
    ) -> AbstractAsyncContextManager[None]:
        """Serialize a zone mode change with pending holiday recovery."""
        if self.holiday_zone_command is None:
            return nullcontext()
        return self.holiday_zone_command(zone_id, preserve_during_holiday)

    def get_by_id(self, item_id: str):
        """Return item with the specified item id."""
        return self.items.get(item_id)

    def get_device_info(self, item_id: str):
        """Return device info for the item with the specified id."""
        return self.device_info.get(item_id)

    def get_heating_curve(self, climate_zone_id: str) -> dict | None:
        """Return heating curve data for the specified climate zone."""
        return self.heating_curve_data.get(climate_zone_id)

    def get_activities(self, climate_zone_id: str) -> list | None:
        """Return activities data for the specified climate zone."""
        return self.activities_data.get(climate_zone_id)

    def _derive_dhw_activity(self, zone: dict) -> str | None:
        """Derive a human-friendly DHW activity label."""
        mode = zone.get("dhwZoneMode")
        if mode in ("ContinuousComfort", "Boost"):
            activity = "Comfort"
            self.dhw_activity_cache[zone.get("hotWaterZoneId")] = activity
            return activity
        if mode == "Scheduling":
            activity = detect_dhw_setpoint_activity(
                zone.get("targetSetpoint"),
                zone.get("comfortSetPoint"),
                zone.get("reducedSetpoint"),
            )
            if activity is not None:
                self.dhw_activity_cache[zone.get("hotWaterZoneId")] = activity
                return activity
            return self.dhw_activity_cache.get(zone.get("hotWaterZoneId"))
        if mode == "Off":
            # Called Eco in the Remeha Home app, the reduced setpoint applies
            activity = "Eco"
            self.dhw_activity_cache[zone.get("hotWaterZoneId")] = activity
            return activity
        return None
