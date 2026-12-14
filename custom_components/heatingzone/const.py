"""DataUpdateCoordinator for Heating Zone integration."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (
    DEFAULT_HEAT_LOSS_COEFFICIENT,
    DEFAULT_HEATING_ONLY_LOW_COST,
    DEFAULT_HEATING_DEMAND_BINARY_SENSOR,
    DEFAULT_TUV_CURRENT_TEMP_SENSOR,
    DEFAULT_TUV_DAY_END_HOUR,
    DEFAULT_TUV_DAY_START_HOUR,
    DEFAULT_TUV_DEMAND_BINARY_SENSOR,
    DEFAULT_MANAGE_FVE_GRID_SWITCH,
    DEFAULT_FVE_GRID_SOC_SENSOR,
    DEFAULT_FVE_GRID_SOC_THRESHOLD,
    DEFAULT_FVE_GRID_SOC_HYSTERESIS,
    DEFAULT_FVE_GRID_POWER_FVE_SENSOR,
    DEFAULT_FVE_GRID_POWER_GRID_SENSOR,
    DEFAULT_FVE_GRID_POWER_LIMIT_W,
    DEFAULT_FVE_GRID_POWER_STABLE_SECONDS,
    DEFAULT_FVE_GRID_POWER_MAX_AGE_SECONDS,
    DEFAULT_TUV_SETPOINT_ENTITY,
    DEFAULT_TUV_TARGET_TEMP,
    DEFAULT_TUV_TEMP_DIFF_ENTITY,
    DEFAULT_TUV_HEATER_DELAY_ENTITY,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)


class HeatingZoneCoordinator(DataUpdateCoordinator):
    """Heating Zone coordinator."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=30),
        )
        self.entry = entry
        self._settings_store = Store(
            hass, 1, f"{DOMAIN}_{entry.entry_id}_settings"
        )
        self._heating_only_low_cost = bool(
            entry.data.get("heating_only_low_cost", DEFAULT_HEATING_ONLY_LOW_COST)
        )
        self.heat_source_lock = asyncio.Lock()
        self.last_heat_source_on = None
        self.last_heat_source_off = None
        self._tuv_nt_completion_active = False
        self._manual_tuv_until = None
        self._manual_tuv_timer_cancel = None
        self._manual_tuv_generation = 0
        self._manual_tuv_original_parameters: dict[str, float] = {}
        self._source_requested_fve: bool | None = None
        self._source_low_power_since = None
        self._boost_until = None
        self._boost_ready = False
        self._boost_timer_cancel = None
        self._boost_generation = 0
        self._boost_prepare_task = None
        self.zone_entities: dict[str, Any] = {}
        self._boost_previous_zone_states: dict[str, tuple[Any, bool]] = {}

    @property
    def boost_active(self) -> bool:
        """Return whether the timed all-zone boost is currently active."""
        return bool(self._boost_until and dt_util.utcnow() < self._boost_until)

    @property
    def manual_tuv_active(self) -> bool:
        """Return whether a timed manual TUV request is active."""
        return bool(self._manual_tuv_until and dt_util.utcnow() < self._manual_tuv_until)

    def _cancel_manual_tuv_timer(self) -> None:
        """Cancel the current manual TUV expiration callback."""
        self._manual_tuv_generation += 1
        if self._manual_tuv_timer_cancel:
            self._manual_tuv_timer_cancel()
            self._manual_tuv_timer_cancel = None

    async def _async_prepare_manual_tuv_parameters(self) -> None:
        """Temporarily relax TUV thresholds so manual heat demand starts promptly."""
        if self._manual_tuv_original_parameters:
            return

        parameters = {
            "temp_diff": (
                self._get_existing_entity_id(
                    self.entry.data.get("tuv_temp_diff_entity"),
                    DEFAULT_TUV_TEMP_DIFF_ENTITY,
                ),
                2.0,
            ),
            "heater_delay": (
                self._get_existing_entity_id(
                    None,
                    DEFAULT_TUV_HEATER_DELAY_ENTITY,
                ),
                1.0,
            ),
        }

        for key, (entity_id, forced_value) in parameters.items():
            if not entity_id:
                continue
            original_value = self._get_float_state(entity_id)
            if original_value is not None:
                self._manual_tuv_original_parameters[key] = original_value
            attrs = self.hass.states.get(entity_id).attributes if self.hass.states.get(entity_id) else {}
            minimum = float(attrs.get("min", forced_value))
            maximum = float(attrs.get("max", forced_value))
            target_value = min(maximum, max(minimum, forced_value))
            await self.hass.services.async_call(
                "number",
                "set_value",
                {"entity_id": entity_id, "value": target_value},
                blocking=True,
            )

    async def _async_restore_manual_tuv_parameters(self) -> None:
        """Restore TUV thresholds saved before the manual heating request."""
        if not self._manual_tuv_original_parameters:
            return

        parameters = {
            "temp_diff": self._get_existing_entity_id(
                self.entry.data.get("tuv_temp_diff_entity"),
                DEFAULT_TUV_TEMP_DIFF_ENTITY,
            ),
            "heater_delay": self._get_existing_entity_id(
                None,
                DEFAULT_TUV_HEATER_DELAY_ENTITY,
            ),
        }
        for key, entity_id in parameters.items():
            original_value = self._manual_tuv_original_parameters.get(key)
            if entity_id is None or original_value is None:
                continue
            await self.hass.services.async_call(
                "number",
                "set_value",
                {"entity_id": entity_id, "value": original_value},
                blocking=True,
            )

        self._manual_tuv_original_parameters.clear()

    async def async_start_manual_tuv(self, duration_minutes: int = 120) -> None:
        """Request TUV heating outside tariff/time rules for a limited duration."""
        if not 1 <= duration_minutes <= 240:
            raise ValueError("Manual TUV duration must be between 1 and 240 minutes")
        if not self._is_direct_heat_source_control_enabled() or not self._get_heat_source_switch():
            raise ValueError("Direct heat source control is not configured")

        self._cancel_manual_tuv_timer()
        await self._async_prepare_manual_tuv_parameters()
        self._manual_tuv_until = dt_util.utcnow() + timedelta(minutes=duration_minutes)
        generation = self._manual_tuv_generation
        self._manual_tuv_timer_cancel = async_call_later(
            self.hass,
            duration_minutes * 60,
            lambda now: self._async_expire_manual_tuv(now, generation),
        )
        await self.async_request_refresh()

    async def async_stop_manual_tuv(self) -> None:
        """Stop the timed manual TUV request and return to normal control."""
        self._cancel_manual_tuv_timer()
        self._manual_tuv_until = None
        await self._async_restore_manual_tuv_parameters()
        await self.async_request_refresh()

    @callback
    def _async_expire_manual_tuv(self, _now, generation: int) -> None:
        """Clear the manual TUV request and restore normal TUV parameters."""
        if generation != self._manual_tuv_generation:
            return
        self._manual_tuv_timer_cancel = None
        self._manual_tuv_until = None
        self.hass.async_create_task(self._async_finish_manual_tuv_expiry())

    async def _async_finish_manual_tuv_expiry(self) -> None:
        await self._async_restore_manual_tuv_parameters()
        await self.async_request_refresh()

    def register_zone_entity(self, entity: Any) -> None:
        """Register a climate zone so boost can immediately update its outputs."""
        zone_name = entity._zone_config["name"]
        self.zone_entities[zone_name] = entity
        if self.boost_active and zone_name not in self._boost_previous_zone_states:
            self._boost_previous_zone_states[zone_name] = (
                entity._hvac_mode,
                entity._is_heating,
            )

    def unregister_zone_entity(self, entity: Any) -> None:
        """Remove a climate zone from boost coordination."""
        zone_name = entity._zone_config["name"]
        if self.zone_entities.get(zone_name) is entity:
            self.zone_entities.pop(zone_name, None)

    def _cancel_boost_timer(self) -> None:
        """Cancel the current boost expiration callback, if any."""
        self._boost_generation += 1
        if self._boost_timer_cancel:
            self._boost_timer_cancel()
            self._boost_timer_cancel = None

    def _cancel_boost_preparation(self) -> None:
        """Cancel an unfinished valve-opening preparation task."""
        task = self._boost_prepare_task
        self._boost_prepare_task = None
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()

    async def _apply_boost_state_to_zones(self) -> None:
        """Apply boost state to every loaded climate zone and wait for its outputs."""
        entities = tuple(self.zone_entities.values())
        if entities:
            results = await asyncio.gather(
                *(entity.async_apply_boost_state() for entity in entities),
                return_exceptions=True,
            )
            for entity, result in zip(entities, results):
                if isinstance(result, Exception):
                    _LOGGER.error(
                        "Failed to apply boost state to zone %s: %s",
                        entity._zone_config.get("name"),
                        result,
                    )

    async def async_start_boost(self, duration_minutes: int) -> None:
        """Start (or extend) a boost for every zone for the requested duration."""
        if not 1 <= duration_minutes <= 720:
            raise ValueError("Boost duration must be between 1 and 720 minutes")

        boost_was_active = self.boost_active
        self._cancel_boost_timer()
        if not boost_was_active:
            self._boost_previous_zone_states = {
                zone_name: (entity._hvac_mode, entity._is_heating)
                for zone_name, entity in self.zone_entities.items()
            }
        self._boost_until = dt_util.utcnow() + timedelta(minutes=duration_minutes)
        generation = self._boost_generation
        self._boost_timer_cancel = async_call_later(
            self.hass,
            duration_minutes * 60,
            lambda now: self._async_expire_boost(now, generation),
        )
        if not boost_was_active:
            self._boost_ready = False
            self._boost_prepare_task = self.hass.async_create_task(self._async_prepare_boost())
        # Publish boost demand, but the heat source remains held until valve opening
        # delays have completed and at least one configured valve is actually on.
        await self.async_request_refresh()

    async def async_stop_boost(self) -> None:
        """Stop the boost and return each zone to its saved thermostat mode."""
        self._cancel_boost_timer()
        self._boost_until = None
        self._boost_ready = False
        await self._apply_boost_state_to_zones()
        self._cancel_boost_preparation()
        self._boost_previous_zone_states.clear()
        await self.async_request_refresh()

    async def _async_prepare_boost(self) -> None:
        """Open zone valves and start eligible circulation pumps before heat demand."""
        entities = tuple(self.zone_entities.values())
        if not entities:
            return

        results = await asyncio.gather(
            *(entity.async_apply_boost_state() for entity in entities),
            return_exceptions=True,
        )
        boost_has_open_zone = False
        for entity, result in zip(entities, results):
            if isinstance(result, Exception):
                _LOGGER.error(
                    "Boost preparation failed for zone %s: %s",
                    entity._zone_config.get("name"),
                    result,
                )
            elif result:
                boost_has_open_zone = True

        if not self.boost_active:
            return

        self._boost_ready = boost_has_open_zone
        await self.async_request_refresh()

    @callback
    def _async_expire_boost(self, _now, generation: int) -> None:
        """Expire boost and asynchronously restore normal zone control."""
        if generation != self._boost_generation:
            return
        self._boost_timer_cancel = None
        self._boost_until = None
        self._boost_ready = False
        self.hass.async_create_task(self._async_finish_boost_expiry())

    async def _async_finish_boost_expiry(self) -> None:
        """Wait for zone outputs to return to thermostat control after expiry."""
        await self._apply_boost_state_to_zones()
        self._cancel_boost_preparation()
        self._boost_previous_zone_states.clear()
        await self.async_request_refresh()

    @callback
    def async_shutdown(self) -> None:
        """Cancel boost and manual TUV timers when this config entry unloads."""
        self._cancel_boost_timer()
        self._cancel_manual_tuv_timer()
        self._manual_tuv_until = None
        if self._manual_tuv_original_parameters:
            self.hass.async_create_task(self._async_restore_manual_tuv_parameters())
        self._cancel_boost_preparation()
        self._boost_until = None
        self._boost_ready = False
        self._boost_previous_zone_states.clear()

    def _get_heat_source_switch(self) -> str | None:
        """Return configured heat source switch with backward compatibility."""
        return self.entry.data.get("heat_source_switch") or self.entry.data.get("boiler_switch")

    def _get_heat_mode_entity(self) -> str | None:
        """Return configured heat mode select entity."""
        return self.entry.data.get("heat_mode_entity")

    def _is_direct_heat_source_control_enabled(self) -> bool:
        """Return whether shared heat source control is enabled."""
        return self.entry.data.get("control_heat_source", True)

    async def async_load_settings(self) -> None:
        """Restore persistent dashboard-controlled settings."""
        settings = await self._settings_store.async_load()
        if settings and "heating_only_low_cost" in settings:
            self._heating_only_low_cost = bool(settings["heating_only_low_cost"])

    @property
    def heating_only_low_cost(self) -> bool:
        """Return whether heating is restricted to NT or FVE."""
        return self._heating_only_low_cost

    async def async_set_heating_only_low_cost(self, enabled: bool) -> None:
        """Change and persist the dashboard-controlled NT/FVE heating rule."""
        enabled = bool(enabled)
        if self._heating_only_low_cost == enabled:
            return

        self._heating_only_low_cost = enabled
        await self._settings_store.async_save(
            {"heating_only_low_cost": enabled}
        )

        entities = tuple(self.zone_entities.values())
        if entities:
            results = await asyncio.gather(
                *(entity.async_update_heating_permission() for entity in entities),
                return_exceptions=True,
            )
            for entity, result in zip(entities, results):
                if isinstance(result, Exception):
                    _LOGGER.error(
                        "Failed to update tariff permission for zone %s: %s",
                        entity._zone_config.get("name"),
                        result,
                    )
        await self.async_request_refresh()

    @property
    def heating_allowed(self) -> bool:
        """Return whether zone heating is allowed by the optional NT/FVE rule."""
        if not self.heating_only_low_cost:
            return True

        nt_active = bool(self._get_bool_state(self.entry.data.get("nt_binary_sensor")))
        return nt_active or self._is_fve_active()

    def _get_fve_grid_switch(self) -> str | None:
        """Return the optional switch indicating whether the heat pump runs from FVE or grid."""
        return self.entry.data.get("fve_grid_switch")

    def _is_fve_active(self) -> bool:
        """Return whether the heat pump is currently supplied from FVE."""
        fve_grid_switch = self._get_fve_grid_switch()
        switch_state = self._get_bool_state(fve_grid_switch)
        if switch_state is None:
            return False

        if self.entry.data.get("fve_active_when_on", True):
            return bool(switch_state)
        return not bool(switch_state)

    def _get_source_switch_power_w(self, entity_id: str | None) -> float | None:
        """Return a configured source power sensor normalized to watts."""
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if not state or state.state in ("unknown", "unavailable"):
            return None
        reported_at = getattr(state, "last_reported", None) or state.last_updated
        age_seconds = (dt_util.utcnow() - reported_at).total_seconds()
        if age_seconds < -5 or age_seconds > DEFAULT_FVE_GRID_POWER_MAX_AGE_SECONDS:
            return None
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return None

        unit = str(state.attributes.get("unit_of_measurement", "")).lower()
        if unit in {"kw", "kilowatt", "kilowatts"}:
            value *= 1000
        elif unit not in {"w", "watt", "watts"}:
            return None
        return max(0.0, value)

    def _get_fresh_source_soc(self, entity_id: str | None) -> float | None:
        """Return battery SOC only while its sensor has reported within five minutes."""
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if not state or state.state in ("unknown", "unavailable"):
            return None
        reported_at = getattr(state, "last_reported", None) or state.last_updated
        age_seconds = (dt_util.utcnow() - reported_at).total_seconds()
        if age_seconds < -5 or age_seconds > 300:
            return None
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return None
        return value if 0 <= value <= 100 else None

    async def _async_manage_fve_grid_switch(self) -> dict[str, Any]:
        """Switch the physical heat-pump source on SOC demand only in a low-load window."""
        enabled = bool(
            self.entry.data.get(
                "manage_fve_grid_switch", DEFAULT_MANAGE_FVE_GRID_SWITCH
            )
        )
        switch_entity = self._get_fve_grid_switch()
        soc_entity = self.entry.data.get(
            "fve_grid_soc_sensor", DEFAULT_FVE_GRID_SOC_SENSOR
        )
        power_limit_w = float(
            self.entry.data.get(
                "fve_grid_power_limit_w", DEFAULT_FVE_GRID_POWER_LIMIT_W
            )
        )
        stable_seconds = max(
            0,
            int(
                self.entry.data.get(
                    "fve_grid_power_stable_seconds",
                    DEFAULT_FVE_GRID_POWER_STABLE_SECONDS,
                )
            ),
        )
        result: dict[str, Any] = {
            "source_switch_control_enabled": enabled,
            "source_switch_soc_sensor": soc_entity,
            "source_switch_soc": self._get_fresh_source_soc(soc_entity),
            "source_switch_power_limit_w": power_limit_w,
            "source_switch_power_w": None,
            "source_switch_target": None,
            "source_switch_waiting": False,
            "source_switch_wait_reason": None,
        }

        if not enabled:
            self._source_low_power_since = None
            return result
        if not switch_entity:
            result["source_switch_waiting"] = True
            result["source_switch_wait_reason"] = "switch_not_configured"
            return result

        switch_is_on = self._get_bool_state(switch_entity)
        soc = result["source_switch_soc"]
        if switch_is_on is None:
            result["source_switch_waiting"] = True
            result["source_switch_wait_reason"] = "switch_unavailable"
            self._source_low_power_since = None
            return result

        fve_active_when_on = bool(
            self.entry.data.get("fve_active_when_on", True)
        )
        current_fve = switch_is_on if fve_active_when_on else not switch_is_on
        if self._source_requested_fve is None:
            self._source_requested_fve = current_fve

        if soc is None:
            result["source_switch_waiting"] = True
            result["source_switch_wait_reason"] = "soc_unavailable"
            self._source_low_power_since = None
            return result

        soc_limit = float(
            self.entry.data.get(
                "fve_grid_soc_threshold", DEFAULT_FVE_GRID_SOC_THRESHOLD
            )
        )
        soc_hysteresis = max(
            0.0,
            float(
                self.entry.data.get(
                    "fve_grid_soc_hysteresis", DEFAULT_FVE_GRID_SOC_HYSTERESIS
                )
            ),
        )
        if soc <= soc_limit:
            self._source_requested_fve = False
        elif soc >= min(100.0, soc_limit + soc_hysteresis):
            self._source_requested_fve = True

        target_fve = self._source_requested_fve
        target_switch_on = target_fve if fve_active_when_on else not target_fve
        result["source_switch_target"] = "fve" if target_fve else "grid"
        fve_power = self._get_source_switch_power_w(
            self.entry.data.get(
                "fve_grid_power_fve_sensor", DEFAULT_FVE_GRID_POWER_FVE_SENSOR
            )
        )
        grid_power = self._get_source_switch_power_w(
            self.entry.data.get(
                "fve_grid_power_grid_sensor", DEFAULT_FVE_GRID_POWER_GRID_SENSOR
            )
        )
        if fve_power is not None and grid_power is not None:
            result["source_switch_power_w"] = round(fve_power + grid_power, 1)

        if switch_is_on == target_switch_on:
            self._source_low_power_since = None
            return result

        if fve_power is None or grid_power is None:
            self._source_low_power_since = None
            result["source_switch_waiting"] = True
            result["source_switch_wait_reason"] = "power_sensor_unavailable"
            return result

        total_power_w = fve_power + grid_power
        if total_power_w > power_limit_w:
            self._source_low_power_since = None
            result["source_switch_waiting"] = True
            result["source_switch_wait_reason"] = "power_above_limit"
            return result

        now = dt_util.utcnow()
        if self._source_low_power_since is None:
            self._source_low_power_since = now
        stable_for = (now - self._source_low_power_since).total_seconds()
        if stable_for < stable_seconds:
            result["source_switch_waiting"] = True
            result["source_switch_wait_reason"] = "power_stabilizing"
            return result

        service = "turn_on" if target_switch_on else "turn_off"
        _LOGGER.info(
            "Switching heat-pump source to %s: SOC %.1f%%, measured input %.1f W <= %.1f W",
            result["source_switch_target"].upper(),
            soc,
            total_power_w,
            power_limit_w,
        )
        await self.hass.services.async_call(
            "switch", service, {"entity_id": switch_entity}, blocking=True
        )
        self._source_low_power_since = None
        result["source_switch_waiting"] = False
        result["source_switch_wait_reason"] = None
        return result

    def _get_zone_climate_state(self, zone_name: str):
        """Return the matching climate state for a configured zone."""
        for state in self.hass.states.async_all("climate"):
            if state.attributes.get("zone_name") == zone_name:
                return state
        return None

    def _get_indoor_average_temp(self) -> tuple[float | None, dict[str, dict[str, float]]]:
        """Return weighted average indoor temperature from configured room sensors."""
        zone_temperatures: dict[str, dict[str, float]] = {}
        weighted_sum = 0.0
        total_area = 0.0

        for zone in self.entry.options.get("zones", []):
            zone_name = zone.get("name", "Neznama zona")
            current_temp = self._get_float_state(zone.get("room_sensor"))
            if current_temp is None:
                continue
            area_m2 = zone.get("area_m2", 1.0)
            try:
                area_weight = float(area_m2)
            except (TypeError, ValueError):
                area_weight = 1.0

            if area_weight <= 0:
                area_weight = 1.0

            weighted_sum += current_temp * area_weight
            total_area += area_weight
            zone_temperatures[zone_name] = {
                "temperature": round(current_temp, 2),
                "area_m2": round(area_weight, 2),
            }

        if not zone_temperatures or total_area <= 0:
            return None, {}

        average_temp = weighted_sum / total_area
        return average_temp, zone_temperatures

    def _get_float_state(self, entity_id: str | None) -> float | None:
        """Return a numeric entity state when available."""
        if not entity_id:
            return None

        state = self.hass.states.get(entity_id)
        if not state or state.state in ("unknown", "unavailable"):
            return None

        try:
            return float(state.state)
        except (TypeError, ValueError):
            return None

    def _get_bool_state(self, entity_id: str | None) -> bool | None:
        """Return a boolean entity state when available."""
        if not entity_id:
            return None

        state = self.hass.states.get(entity_id)
        if not state or state.state in ("unknown", "unavailable"):
            return None

        if state.state == "on":
            return True
        if state.state == "off":
            return False
        return None

    def _get_existing_entity_id(self, configured_entity_id: str | None, fallback_entity_id: str) -> str | None:
        """Return configured entity id or a known fallback when it exists in HA."""
        if configured_entity_id:
            return configured_entity_id
        if self.hass.states.get(fallback_entity_id):
            return fallback_entity_id
        return None

    def _get_tuv_demand_binary_sensor(self) -> str | None:
        """Return the TUV demand binary sensor entity."""
        return self._get_existing_entity_id(
            self.entry.data.get("tuv_demand_binary_sensor"),
            DEFAULT_TUV_DEMAND_BINARY_SENSOR,
        )

    def _get_heating_demand_binary_sensor(self) -> str | None:
        """Return the heating demand binary sensor entity."""
        return self._get_existing_entity_id(
            self.entry.data.get("heating_demand_binary_sensor"),
            DEFAULT_HEATING_DEMAND_BINARY_SENSOR,
        )

    def _get_tuv_setpoint_entity(self) -> str | None:
        """Return the TUV setpoint entity."""
        return self._get_existing_entity_id(
            self.entry.data.get("tuv_setpoint_entity"),
            DEFAULT_TUV_SETPOINT_ENTITY,
        )

    def _get_tuv_current_temp_sensor(self) -> str | None:
        """Return the current TUV temperature sensor entity."""
        return self._get_existing_entity_id(
            self.entry.data.get("tuv_current_temp_sensor"),
            DEFAULT_TUV_CURRENT_TEMP_SENSOR,
        )

    def _get_tuv_temp_diff_entity(self) -> str | None:
        """Return the TUV hysteresis entity from the heat pump."""
        return self._get_existing_entity_id(
            self.entry.data.get("tuv_temp_diff_entity"),
            DEFAULT_TUV_TEMP_DIFF_ENTITY,
        )

    def _get_tuv_heater_delay_entity(self) -> str | None:
        """Return the TUV heater delay entity."""
        return self._get_existing_entity_id(
            self.entry.data.get("tuv_heater_delay_entity"),
            DEFAULT_TUV_HEATER_DELAY_ENTITY,
        )

    def _get_outdoor_temp_sensor(self) -> str | None:
        """Return the configured outdoor temperature sensor."""
        return self.entry.data.get("outdoor_temp_sensor")

    def _get_weather_temperature(self) -> tuple[float | None, str | None]:
        """Return temperature from the first weather entity that exposes one."""
        for state in self.hass.states.async_all("weather"):
            temperature = state.attributes.get("temperature")
            try:
                if temperature is not None:
                    return float(temperature), state.entity_id
            except (TypeError, ValueError):
                continue
        return None, None

    def _get_auto_outdoor_temp_sensor(self) -> tuple[str | None, float | None]:
        """Return an inferred outdoor temperature entity and its current value."""
        keyword_pairs = (
            ("venkov", "tepl"),
            ("outdoor", "temp"),
            ("external", "temp"),
            ("outside", "temp"),
        )

        for state in self.hass.states.async_all("sensor"):
            entity_id_lower = state.entity_id.lower()
            friendly_name = str(state.attributes.get("friendly_name", "")).lower()
            combined = f"{entity_id_lower} {friendly_name}"
            if not any(all(keyword in combined for keyword in pair) for pair in keyword_pairs):
                continue

            if state.attributes.get("device_class") != "temperature":
                continue

            try:
                return state.entity_id, float(state.state)
            except (TypeError, ValueError):
                continue

        return None, None

    def _resolve_outdoor_temperature(self) -> tuple[str | None, float | None, str]:
        """Resolve outdoor temperature from configured or inferred sources."""
        configured_sensor = self._get_outdoor_temp_sensor()
        if configured_sensor:
            configured_value = self._get_float_state(configured_sensor)
            if configured_value is not None:
                return configured_sensor, configured_value, "configured_sensor"
            return configured_sensor, None, "configured_sensor_unavailable"

        weather_temperature, weather_entity_id = self._get_weather_temperature()
        if weather_temperature is not None:
            return weather_entity_id, weather_temperature, "weather"

        auto_sensor, auto_value = self._get_auto_outdoor_temp_sensor()
        if auto_value is not None:
            return auto_sensor, auto_value, "auto_sensor"

        return None, None, "missing"

    def _uses_heat_pump_tuv_demand(self) -> bool:
        """Return whether TUV demand should follow the heat pump entities."""
        return self._get_tuv_demand_binary_sensor() is not None

    def _get_tuv_target_temp(self) -> float:
        """Return TUV target temperature from the heat pump or configured fallback."""
        setpoint_entity = self._get_tuv_setpoint_entity()
        setpoint = self._get_float_state(setpoint_entity)
        if setpoint is not None:
            return float(setpoint)
        return float(self.entry.data.get("tuv_target_temp", DEFAULT_TUV_TARGET_TEMP))

    def _get_tuv_temp_diff(self, tuv_target_temp: float, tuv_min_ready_temp: float) -> float:
        """Return TUV hysteresis from the heat pump or a derived fallback."""
        temp_diff = self._get_float_state(self._get_tuv_temp_diff_entity())
        if temp_diff is not None:
            return max(0.0, float(temp_diff))
        return max(0.0, float(tuv_target_temp) - float(tuv_min_ready_temp))

    def _get_average_temperature(self, *values: float | None) -> float | None:
        """Return an average from available temperature values."""
        available_values = [value for value in values if value is not None]
        if not available_values:
            return None
        return sum(available_values) / len(available_values)

    def _liters_delta_to_kwh(self, volume_liters: float, delta_temp: float) -> float:
        """Convert water volume and temperature delta to stored energy in kWh."""
        if delta_temp <= 0 or volume_liters <= 0:
            return 0.0
        return volume_liters * 0.001163 * delta_temp

    def _is_zone_enabled(self, zone_name: str) -> bool:
        """Return whether the matching climate zone is enabled."""
        state = self._get_zone_climate_state(zone_name)
        if state is not None:
            return state.state != "off"
        return True

    def _get_zone_heating_requests(self) -> tuple[bool, list[str]]:
        """Return whether any configured zone currently requests heating."""
        requesting_zones: list[str] = []

        for zone in self.entry.options.get("zones", []):
            zone_name = zone.get("name", "Neznama zona")
            climate_state = self._get_zone_climate_state(zone_name)
            if climate_state is not None and climate_state.state == "off":
                continue
            if (
                not self.boost_active
                and climate_state is not None
                and climate_state.attributes.get("boost_active")
            ):
                continue
            if climate_state is None and not self._is_zone_enabled(zone_name):
                continue

            current_temp = self._get_float_state(zone.get("room_sensor"))
            if current_temp is None:
                continue

            target_temp = climate_state.attributes.get("temperature") if climate_state else None
            if target_temp is None and climate_state:
                target_temp = climate_state.attributes.get("target_temp")
            if target_temp is None:
                target_temp = zone.get("target_temp", 21.0)

            try:
                target_temp = float(target_temp)
            except (TypeError, ValueError):
                target_temp = float(zone.get("target_temp", 21.0))

            hysteresis = float(zone.get("hysteresis", 0.5))
            zone_is_heating = bool(climate_state and climate_state.attributes.get("heating"))
            threshold = target_temp + hysteresis if zone_is_heating else target_temp - hysteresis
            if current_temp < threshold:
                requesting_zones.append(zone_name)

        return bool(requesting_zones), requesting_zones

    def _has_any_active_heating_zone(self) -> bool:
        """Return whether a configured zone is actively heating or its valve is open."""
        for zone in self.entry.options.get("zones", []):
            zone_name = zone.get("name", "Neznama zona")
            climate_state = self._get_zone_climate_state(zone_name)
            if climate_state is None or climate_state.state == "off":
                continue

            attributes = climate_state.attributes
            if attributes.get("boost_active"):
                # The boost request is represented separately; don't keep a stale
                # boost-forced valve state alive after its deadline.
                continue
            if attributes.get("heating") or attributes.get("hvac_action") == "heating":
                return True

            valve_states = attributes.get("valve_states", {})
            if isinstance(valve_states, dict) and any(
                str(valve_state).lower() == "on" for valve_state in valve_states.values()
            ):
                return True

        return False

    async def _async_set_heat_mode(self, mode_value: str | None) -> None:
        """Set the heat source mode when configured."""
        heat_mode_entity = self._get_heat_mode_entity()
        if not heat_mode_entity or not mode_value:
            return

        current_state = self.hass.states.get(heat_mode_entity)
        if current_state and current_state.state == mode_value:
            return

        await self.hass.services.async_call(
            "select",
            "select_option",
            {"entity_id": heat_mode_entity, "option": mode_value},
            blocking=True,
        )

    async def _async_sync_tuv_setpoint(self, data: dict[str, Any]) -> None:
        """Ensure the TUV setpoint matches the configured target."""
        if self._uses_heat_pump_tuv_demand():
            return

        tuv_setpoint_entity = self._get_tuv_setpoint_entity()
        tuv_target_temp = data.get("tuv_target_temp")
        if not tuv_setpoint_entity or tuv_target_temp is None:
            return

        current_setpoint = self._get_float_state(tuv_setpoint_entity)
        if current_setpoint is not None and abs(current_setpoint - float(tuv_target_temp)) < 0.01:
            return

        await self.hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": tuv_setpoint_entity, "value": float(tuv_target_temp)},
            blocking=True,
        )

    async def _async_turn_on_heat_source(self, heat_source_switch: str, mode_value: str | None) -> None:
        """Turn on shared heat source, respecting anti-cycling settings."""
        async with self.heat_source_lock:
            heat_source_state = self.hass.states.get(heat_source_switch)
            heat_source_is_on = bool(heat_source_state and heat_source_state.state == "on")

            if heat_source_is_on:
                await self._async_set_heat_mode(mode_value)
                return

            min_off_time = timedelta(minutes=self.entry.data.get("min_off_time", 10))
            last_off = self.last_heat_source_off
            if last_off and datetime.now() - last_off < min_off_time:
                remaining = (min_off_time - (datetime.now() - last_off)).total_seconds()
                _LOGGER.info(
                    "Heat source %s start delayed for %.0fs by min_off_time",
                    heat_source_switch,
                    remaining,
                )
                return

            await self._async_set_heat_mode(mode_value)

            _LOGGER.info("Turning ON heat source %s", heat_source_switch)
            await self.hass.services.async_call(
                "switch", "turn_on", {"entity_id": heat_source_switch}, blocking=True
            )
            self.last_heat_source_on = datetime.now()

    async def _async_turn_off_heat_source(self, heat_source_switch: str) -> None:
        """Turn off shared heat source, respecting minimum runtime."""
        async with self.heat_source_lock:
            heat_source_state = self.hass.states.get(heat_source_switch)
            if not heat_source_state or heat_source_state.state != "on":
                return

            min_run_time = timedelta(minutes=self.entry.data.get("min_run_time", 15))
            last_on = self.last_heat_source_on
            if last_on and datetime.now() - last_on < min_run_time:
                remaining = (min_run_time - (datetime.now() - last_on)).total_seconds()
                _LOGGER.info(
                    "Heat source %s stop delayed for %.0fs by min_run_time",
                    heat_source_switch,
                    remaining,
                )
                return

            _LOGGER.info("Turning OFF heat source %s", heat_source_switch)
            await self.hass.services.async_call(
                "switch", "turn_off", {"entity_id": heat_source_switch}, blocking=True
            )

            idle_mode_value = self.entry.data.get("idle_mode_value")
            if idle_mode_value:
                await self._async_set_heat_mode(idle_mode_value)

            self.last_heat_source_off = datetime.now()

    async def async_control_heat_source(self, data: dict[str, Any]) -> None:
        """Apply shared heat source control for TUV and zone heating."""
        if not self._is_direct_heat_source_control_enabled():
            return

        heat_source_switch = self._get_heat_source_switch()
        if not heat_source_switch:
            _LOGGER.warning("No heat source switch configured")
            return

        if data.get("tuv_should_heat"):
            await self._async_sync_tuv_setpoint(data)
            await self._async_turn_on_heat_source(
                heat_source_switch,
                self.entry.data.get("tuv_mode_value"),
            )
            return

        if (
            data.get("boost_active")
            and not data.get("boost_ready")
            and not data.get("normal_heating_request_active")
            and not data.get("heating_cycle_active")
        ):
            # Do not start the heat pump while configured valves are still opening.
            return

        has_heating_request = bool(
            data.get("heating_request_active") or data.get("heating_cycle_active")
        )
        if has_heating_request and not data.get("heating_allowed", True):
            await self._async_turn_off_heat_source(heat_source_switch)
            return

        if data.get("heating_request_active"):
            await self._async_turn_on_heat_source(
                heat_source_switch,
                self.entry.data.get("heating_mode_value", "Heating Only"),
            )
            return

        if data.get("heating_cycle_active"):
            await self._async_turn_on_heat_source(
                heat_source_switch,
                self.entry.data.get("heating_mode_value", "Heating Only"),
            )
            return

        await self._async_turn_off_heat_source(heat_source_switch)

    async def _async_update_data(self) -> dict[str, Any]:
        """Return shared runtime data for heating source, TUV, NT, and buffer state."""
        entry_data = self.entry.data

        nt_binary_sensor = entry_data.get("nt_binary_sensor")
        nt_state = self.hass.states.get(nt_binary_sensor) if nt_binary_sensor else None
        nt_active = bool(nt_state and nt_state.state == "on")
        fve_active = self._is_fve_active()
        low_cost_power_active = bool(nt_active or fve_active)
        heating_allowed = bool(
            not self.heating_only_low_cost or low_cost_power_active
        )

        tuv_current_temp = self._get_float_state(self._get_tuv_current_temp_sensor())
        tuv_top_temp = self._get_float_state(entry_data.get("tuv_top_temp_sensor"))
        tuv_bottom_temp = self._get_float_state(entry_data.get("tuv_bottom_temp_sensor"))
        tuv_target_temp = self._get_tuv_target_temp()
        tuv_min_ready_temp = float(entry_data.get("tuv_min_ready_temp", 45.0))
        tuv_emergency_min_temp = float(entry_data.get("tuv_emergency_min_temp", 40.0))
        tuv_temp_diff = self._get_tuv_temp_diff(tuv_target_temp, tuv_min_ready_temp)
        tuv_restart_temp = max(0.0, tuv_target_temp - tuv_temp_diff)
        tuv_volume_liters = float(entry_data.get("tuv_volume_liters", 200))
        tuv_avg_temp = None
        if tuv_top_temp is not None and tuv_bottom_temp is not None:
            tuv_avg_temp = (tuv_top_temp + tuv_bottom_temp) / 2
        elif tuv_top_temp is not None:
            tuv_avg_temp = tuv_top_temp
        elif tuv_bottom_temp is not None:
            tuv_avg_temp = tuv_bottom_temp

        buffer_top_temp = self._get_float_state(entry_data.get("buffer_top_temp_sensor"))
        buffer_mid_temp = self._get_float_state(entry_data.get("buffer_mid_temp_sensor"))
        buffer_bottom_temp = self._get_float_state(entry_data.get("buffer_bottom_temp_sensor"))
        buffer_volume_liters = float(entry_data.get("buffer_volume_liters", 500))
        buffer_min_usable_temp = float(entry_data.get("buffer_min_usable_temp", 30.0))

        buffer_usable_energy_kwh = 0.0
        if buffer_top_temp is not None and buffer_mid_temp is not None and buffer_bottom_temp is not None:
            quarter_volume = buffer_volume_liters * 0.25
            half_volume = buffer_volume_liters * 0.5
            buffer_usable_energy_kwh = round(
                self._liters_delta_to_kwh(quarter_volume, buffer_top_temp - buffer_min_usable_temp)
                + self._liters_delta_to_kwh(quarter_volume, buffer_mid_temp - buffer_min_usable_temp)
                + self._liters_delta_to_kwh(
                    half_volume,
                    ((buffer_mid_temp + buffer_bottom_temp) / 2) - buffer_min_usable_temp,
                ),
                3,
            )
        elif buffer_top_temp is not None and buffer_bottom_temp is not None:
            avg_temp = (buffer_top_temp + buffer_bottom_temp) / 2
            buffer_usable_energy_kwh = round(
                self._liters_delta_to_kwh(buffer_volume_liters, avg_temp - buffer_min_usable_temp),
                3,
            )

        buffer_ready_for_heating = True

        normal_heating_request_active, normal_heating_requesting_zones = (
            self._get_zone_heating_requests()
        )
        boost_active = self.boost_active
        heating_requesting_zones = list(normal_heating_requesting_zones)
        if boost_active:
            heating_requesting_zones = [
                zone.get("name", "Neznama zona")
                for zone in self.entry.options.get("zones", [])
            ]
        heating_request_active = bool(heating_requesting_zones)
        any_zone_actively_heating = self._has_any_active_heating_zone()
        heating_cycle_active = bool(
            any_zone_actively_heating
            and self._get_bool_state(self._get_heating_demand_binary_sensor())
        )
        tuv_control_temp = self._get_average_temperature(tuv_current_temp, tuv_top_temp)
        if tuv_control_temp is None:
            tuv_control_temp = tuv_current_temp
        if tuv_control_temp is None:
            tuv_control_temp = tuv_top_temp
        if tuv_control_temp is None:
            tuv_control_temp = tuv_bottom_temp

        tuv_ready_temp = tuv_current_temp
        if tuv_ready_temp is None:
            tuv_ready_temp = tuv_control_temp

        tuv_ready = bool(tuv_ready_temp is not None and tuv_ready_temp >= tuv_min_ready_temp)
        tuv_emergency = bool(tuv_control_temp is not None and tuv_control_temp < tuv_emergency_min_temp)
        hp_tuv_demand = self._get_bool_state(self._get_tuv_demand_binary_sensor())
        tuv_recharge_needed = bool(tuv_control_temp is not None and tuv_control_temp <= tuv_restart_temp)

        manual_tuv_active = self.manual_tuv_active
        if manual_tuv_active and tuv_control_temp is not None and tuv_control_temp >= tuv_target_temp:
            self._cancel_manual_tuv_timer()
            self._manual_tuv_until = None
            await self._async_restore_manual_tuv_parameters()
            manual_tuv_active = False

        if not low_cost_power_active or tuv_ready:
            self._tuv_nt_completion_active = False
        elif tuv_recharge_needed or tuv_emergency or bool(hp_tuv_demand):
            self._tuv_nt_completion_active = True

        tuv_nt_completion_needed = bool(self._tuv_nt_completion_active and not tuv_ready)
        tuv_demand = bool(tuv_recharge_needed or tuv_emergency or tuv_nt_completion_needed)
        has_nt_config = bool(nt_binary_sensor)
        tuv_cycle_active = bool(hp_tuv_demand)
        tuv_day_start_hour = int(entry_data.get("tuv_day_start_hour", DEFAULT_TUV_DAY_START_HOUR))
        tuv_day_end_hour = int(entry_data.get("tuv_day_end_hour", DEFAULT_TUV_DAY_END_HOUR))
        current_hour = dt_util.now().hour
        if tuv_day_start_hour < tuv_day_end_hour:
            tuv_daytime = tuv_day_start_hour <= current_hour < tuv_day_end_hour
        else:
            tuv_daytime = current_hour >= tuv_day_start_hour or current_hour < tuv_day_end_hour

        # Routine TUV heating is allowed only in the configured daytime window.
        # Emergency minimum temperature overrides both time and tariff limits.
        if manual_tuv_active:
            tuv_should_heat = True
        elif tuv_emergency:
            tuv_should_heat = True
        elif tuv_daytime and has_nt_config:
            tuv_should_heat = bool(low_cost_power_active and (tuv_cycle_active or tuv_demand))
        elif tuv_daytime:
            tuv_should_heat = bool(tuv_cycle_active or tuv_demand)
        else:
            tuv_should_heat = False

        if tuv_should_heat:
            system_demand_state = "ohrev_tuv"
        elif heating_request_active or heating_cycle_active:
            system_demand_state = "topeni"
        else:
            system_demand_state = "nic"

        if manual_tuv_active:
            system_recommended_action = "manualni_ohrev_tuv"
        elif tuv_should_heat:
            system_recommended_action = "ohrivat_tuv"
        elif tuv_demand and not low_cost_power_active and has_nt_config and not heating_request_active and not heating_cycle_active:
            system_recommended_action = "cekat_na_nt_s_tuv"
        elif heating_request_active or heating_cycle_active:
            system_recommended_action = "topit_zony"
        else:
            system_recommended_action = "nic"

        indoor_average_temp, indoor_zone_temperatures = self._get_indoor_average_temp()
        outdoor_temp_sensor, outdoor_temp, outdoor_temp_source = self._resolve_outdoor_temperature()
        indoor_outdoor_delta = None
        if indoor_average_temp is not None and outdoor_temp is not None:
            indoor_outdoor_delta = indoor_average_temp - outdoor_temp

        heat_loss_coefficient = float(
            entry_data.get("heat_loss_coefficient", DEFAULT_HEAT_LOSS_COEFFICIENT)
        )
        estimated_heat_loss_kw = None
        if indoor_outdoor_delta is not None:
            estimated_heat_loss_kw = max(0.0, (heat_loss_coefficient * indoor_outdoor_delta) / 1000)

        heat_loss_state = "topeni" if (heating_request_active or heating_cycle_active) else "netopeni"
        boost_remaining_minutes = 0
        if self.boost_active and self._boost_until:
            remaining_seconds = max(
                0,
                (self._boost_until - dt_util.utcnow()).total_seconds(),
            )
            boost_remaining_minutes = int((remaining_seconds + 59) // 60)
        manual_tuv_remaining_minutes = 0
        if manual_tuv_active and self._manual_tuv_until:
            remaining_seconds = max(
                0,
                (self._manual_tuv_until - dt_util.utcnow()).total_seconds(),
            )
            manual_tuv_remaining_minutes = int((remaining_seconds + 59) // 60)

        data = {
            "nt_active": nt_active,
            "fve_grid_switch": self._get_fve_grid_switch(),
            "fve_active": fve_active,
            "low_cost_power_active": low_cost_power_active,
            "nt_remaining_time": self.hass.states.get(entry_data.get("nt_remaining_time_sensor")).state
            if entry_data.get("nt_remaining_time_sensor") and self.hass.states.get(entry_data.get("nt_remaining_time_sensor"))
            else None,
            "heating_demand_binary_sensor": self._get_heating_demand_binary_sensor(),
            "tuv_current_temp_sensor": self._get_tuv_current_temp_sensor(),
            "tuv_current_temp": tuv_current_temp,
            "tuv_control_temp": round(tuv_control_temp, 2) if tuv_control_temp is not None else None,
            "tuv_ready_temp": round(tuv_ready_temp, 2) if tuv_ready_temp is not None else None,
            "tuv_top_temp": tuv_top_temp,
            "tuv_bottom_temp": tuv_bottom_temp,
            "tuv_avg_temp": round(tuv_avg_temp, 2) if tuv_avg_temp is not None else None,
            "tuv_target_temp": tuv_target_temp,
            "tuv_min_ready_temp": tuv_min_ready_temp,
            "tuv_temp_diff": tuv_temp_diff,
            "tuv_restart_temp": round(tuv_restart_temp, 2),
            "tuv_emergency_min_temp": tuv_emergency_min_temp,
            "tuv_daytime": tuv_daytime,
            "tuv_day_start_hour": tuv_day_start_hour,
            "tuv_day_end_hour": tuv_day_end_hour,
            "tuv_night_blocked": bool(not tuv_daytime and not tuv_emergency and tuv_demand),
            "tuv_ready": tuv_ready,
            "tuv_emergency": tuv_emergency,
            "tuv_demand": tuv_demand,
            "tuv_recharge_needed": tuv_recharge_needed,
            "tuv_nt_completion_needed": tuv_nt_completion_needed,
            "tuv_cycle_active": tuv_cycle_active,
            "tuv_should_heat": tuv_should_heat,
            "manual_tuv_active": manual_tuv_active,
            "manual_tuv_until": self._manual_tuv_until.isoformat() if manual_tuv_active else None,
            "manual_tuv_remaining_minutes": manual_tuv_remaining_minutes,
            "tuv_demand_binary_sensor": self._get_tuv_demand_binary_sensor(),
            "tuv_setpoint_entity": self._get_tuv_setpoint_entity(),
            "tuv_temp_diff_entity": self._get_tuv_temp_diff_entity(),
            "tuv_heater_delay_entity": self._get_tuv_heater_delay_entity(),
            "tuv_energy_to_target_kwh": round(
                self._liters_delta_to_kwh(tuv_volume_liters, tuv_target_temp - (tuv_avg_temp or tuv_target_temp)),
                3,
            ),
            "buffer_top_temp": buffer_top_temp,
            "buffer_mid_temp": buffer_mid_temp,
            "buffer_bottom_temp": buffer_bottom_temp,
            "buffer_min_usable_temp": buffer_min_usable_temp,
            "buffer_ready_for_heating": buffer_ready_for_heating,
            "buffer_usable_energy_kwh": buffer_usable_energy_kwh,
            "indoor_average_temp": round(indoor_average_temp, 2) if indoor_average_temp is not None else None,
            "indoor_zone_temperatures": indoor_zone_temperatures,
            "outdoor_temp_sensor": outdoor_temp_sensor,
            "outdoor_temp_source": outdoor_temp_source,
            "outdoor_temp": round(outdoor_temp, 2) if outdoor_temp is not None else None,
            "indoor_outdoor_delta": round(indoor_outdoor_delta, 2) if indoor_outdoor_delta is not None else None,
            "heat_loss_coefficient": round(heat_loss_coefficient, 2),
            "estimated_heat_loss_kw": round(estimated_heat_loss_kw, 2) if estimated_heat_loss_kw is not None else None,
            "heat_loss_state": heat_loss_state,
            "heating_request_active": heating_request_active,
            "normal_heating_request_active": normal_heating_request_active,
            "heating_allowed": heating_allowed,
            "heating_waiting_for_low_cost": bool(
                not heating_allowed
                and (heating_request_active or heating_cycle_active)
            ),
            "heating_demand_active": heating_request_active,
            "heating_cycle_active": heating_cycle_active,
            "boost_active": boost_active,
            "boost_ready": self._boost_ready,
            "boost_until": self._boost_until.isoformat() if self.boost_active else None,
            "boost_remaining_minutes": boost_remaining_minutes,
            "heating_requesting_zones": heating_requesting_zones,
            "heating_requesting_zone_count": len(heating_requesting_zones),
            "system_demand_state": system_demand_state,
            "system_recommended_action": system_recommended_action,
        }

        try:
            data.update(await self._async_manage_fve_grid_switch())
        except Exception:
            _LOGGER.exception("Failed to apply SOC-based FVE/GRID source control")

        try:
            await self.async_control_heat_source(data)
        except Exception:
            _LOGGER.exception("Failed to apply shared heat source control")

        return data
