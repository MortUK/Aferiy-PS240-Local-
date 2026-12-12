"""Sensor platform for AECC Battery (Local TCP)."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import time
from collections import deque
from datetime import UTC, datetime, timedelta
from statistics import median
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import MATCH_ALL, PERCENTAGE, UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util.dt import as_local, utcnow

from .const import (
    CONF_DEPENDENCY_HOME_OCCUPANCY,
    CONF_OFF_PEAK_END,
    CONF_OFF_PEAK_START,
    CONF_TARIFF_PRESET,
    DEFAULT_OFF_PEAK_END,
    DEFAULT_OFF_PEAK_START,
    DEFAULT_TARIFF_PRESET,
    DOMAIN,
)
from .coordinator import AeccBatteryCoordinator
from .smart_planner import (
    compose_required_usable_energy_kwh as _compose_required_usable_energy_kwh,
    effective_adaptive_target_adjustment_soc as _effective_adaptive_target_adjustment_soc,
    maximum_cumulative_solar_surplus_kwh as _maximum_cumulative_solar_surplus_kwh,
    morning_handover_accuracy_adjustment_soc as _morning_handover_accuracy_adjustment_soc,
    planned_handover_floor_soc as _planned_handover_floor_soc,
    protected_morning_bridge_usable_energy_kwh as _protected_morning_bridge_usable_energy_kwh,
    solar_to_daily_demand_ratio as _solar_to_daily_demand_ratio,
)
from .smart_outcomes import (
    observed_smart_outcome_adjustment_soc as calculate_observed_smart_outcome_adjustment_soc,
    observed_solar_forecast_shortfall_adjustment_soc as calculate_observed_solar_forecast_shortfall_adjustment_soc,
)

_LOGGER = logging.getLogger(__name__)

_UNRECORDED_ATTRIBUTES = frozenset({MATCH_ALL})
_PRESENCE_MAX_REPORT_AGE = timedelta(hours=48)


class AeccRecorderLeanMixin:
    """Keep live attributes available without storing them in recorder history."""

    _unrecorded_attributes = _UNRECORDED_ATTRIBUTES

# ── Standard power/measurement sensors ────────────────────────────────────────
# (key, name, canonical_key, unit, icon, is_power)
_SENSORS = [
    ("ac_charging_power", "AC Charging Power", "ac_charging_power", UnitOfPower.WATT, "mdi:power-plug", True),
    (
        "system_average_battery_soc",
        "System Average Battery SOC",
        "average_battery_soc",
        PERCENTAGE,
        "mdi:battery-sync",
        False,
    ),
    ("pv_power", "PV Power", "pv_power", UnitOfPower.WATT, "mdi:solar-power", True),
    ("grid_power", "Grid / Meter Power", "grid_power", UnitOfPower.WATT, "mdi:transmission-tower", True),
    (
        "total_grid_output_power",
        "Total Grid Output Power",
        "total_grid_output_power",
        UnitOfPower.WATT,
        "mdi:transmission-tower-export",
        True,
    ),
    (
        "total_charge_power",
        "Total Charge Power",
        "total_charge_power",
        UnitOfPower.WATT,
        "mdi:battery-charging",
        True,
    ),
]

_DIAGNOSTIC_SENSOR_KEYS = {
    "total_grid_output_power",
    "total_charge_power",
}
_DISABLED_BY_DEFAULT_SENSOR_KEYS = set()

# ── Energy counter definitions ────────────────────────────────────────────────
# (key, name, power_keys, icon)
_ENERGY_SENSORS = [
    ("energy_charged", "Energy Charged", ["total_charge_power"], "mdi:battery-charging"),
    (
        "energy_discharged",
        "Energy Discharged",
        ["total_battery_output_power", "battery_discharging_power"],
        "mdi:battery-arrow-down-outline",
    ),
    ("energy_generated", "Energy Generated", ["pv_power"], "mdi:solar-power"),
]

_MAX_GAP_SECONDS = 60
_SOLCAST_DETAILED_FORECAST_PATHS = (
    "solcast_solar/solcast.json",
    "solcast_solar/solcast-undampened.json",
)
_SOLCAST_FILE_REFRESH_INTERVAL = timedelta(minutes=5)
_SOLCAST_TOMORROW_ENTITY = "sensor.solcast_pv_forecast_forecast_tomorrow"
_GRID_METER_POWER_ENTITY_FALLBACK = "sensor.aecc_battery_grid_meter_power"
_HOUSE_DEMAND_DAILY_ENTITY_FALLBACK = "sensor.aecc_battery_house_demand_daily"
_LEGACY_AC_CHARGING_DAILY_ENTITY = "sensor.aferiy_ac_charging_daily"
_HOUSE_OCCUPANCY_ENTITY = "zone.home"
_SOLAR_AVAILABILITY_ENTITY = "select.aecc_battery_solar_availability"
_FORECAST_PERIOD = timedelta(minutes=30)
_RUNTIME_DEMAND_HISTORY_WINDOW = timedelta(hours=3)
_RUNTIME_DEMAND_MIN_HISTORY = timedelta(minutes=15)
_RUNTIME_RECORDER_HISTORY_DAYS = 30
_RUNTIME_RECORDER_RETENTION_DAYS = 35
_RUNTIME_RECORDER_PRIMARY_OCCUPIED_DAYS = 7
_RUNTIME_RECORDER_OLDER_DAY_WEIGHT_FACTOR = 0.1
_RUNTIME_RECORDER_REFRESH_INTERVAL = timedelta(hours=1)
_RUNTIME_PROFILE_HORIZON = timedelta(hours=24)
_RUNTIME_PROFILE_INTERVAL = timedelta(minutes=30)
_RUNTIME_PROFILE_MAX_CYCLES = 14
_RUNTIME_RECORDER_RECENCY_DECAY = 0.9
_RUNTIME_RECORDER_MIN_DAY_WEIGHT = 0.35
_RUNTIME_RECORDER_SAME_WEEKDAY_BOOST = 1.25
_RUNTIME_RECENT_MORNING_DAYS = 3
_RUNTIME_RECENT_MORNING_MIN_DAYS = 2
_RUNTIME_MIN_VALID_DAILY_AVERAGE_W = 150.0
_RUNTIME_MIN_VALID_DAY_MEDIAN_FACTOR = 0.5
_RUNTIME_SOLAR_ACTIVE_THRESHOLD_W = 100.0
_ESTIMATED_HOUSE_DEMAND_ENTITY_FALLBACK = "sensor.aecc_battery_estimated_house_demand"
_PV_POWER_ENTITY_FALLBACK = "sensor.aecc_battery_pv_power"


def _read_solcast_forecast_file(
    paths: list[str],
    cache_path: str | None,
    cache_mtime: float | None,
) -> tuple[str, float, list[dict[str, Any]]] | None:
    """Read the first available Solcast forecast file off the event loop."""
    for path in paths:
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue

        if path == cache_path and mtime == cache_mtime:
            return path, mtime, []

        try:
            with open(path, encoding="utf-8") as forecast_file:
                data = json.load(forecast_file)
        except (OSError, json.JSONDecodeError) as exc:
            _LOGGER.debug("Could not read Solcast forecast file %s: %s", path, exc)
            continue

        return path, mtime, _combine_solcast_site_forecasts(data)

    return None


def _combine_solcast_site_forecasts(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Combine Solcast per-site forecast arrays into one forecast stream."""
    siteinfo = data.get("siteinfo")
    if not isinstance(siteinfo, dict):
        return []

    combined: dict[str, float] = {}
    for site in siteinfo.values():
        if not isinstance(site, dict):
            continue
        forecasts = site.get("forecasts")
        if not isinstance(forecasts, list):
            continue
        for item in forecasts:
            if not isinstance(item, dict):
                continue
            period_start = item.get("period_start")
            forecast_kw = _as_float(item.get("pv_estimate"), 0.0) or 0.0
            if period_start:
                combined[str(period_start)] = combined.get(str(period_start), 0.0) + forecast_kw

    return [
        {"period_start": period_start, "pv_estimate": forecast_kw}
        for period_start, forecast_kw in sorted(combined.items())
    ]
_PV_CHARGING_POWER_ENTITY_FALLBACK = "sensor.aecc_battery_pv_charging_power"
_AC_CHARGING_POWER_ENTITY_FALLBACK = "sensor.aecc_battery_ac_charging_power"
_TOTAL_CHARGE_POWER_ENTITY_FALLBACK = "sensor.aecc_battery_total_charge_power"
_BATTERY_DISCHARGING_POWER_ENTITY_FALLBACK = "sensor.aecc_battery_battery_discharging_power"
_TOTAL_BATTERY_OUTPUT_POWER_ENTITY_FALLBACK = "sensor.aecc_battery_total_battery_output_power"
_FULL_SOC = 100.0
_OVERNIGHT_DEFAULT_BUFFER_SOC = 3.0
_OVERNIGHT_MAX_BUFFER_SOC = 20.0
_OVERNIGHT_LOW_SOLAR_KWH = 4.0
_OVERNIGHT_DISCHARGE_EFFICIENCY = 1.0
_OVERNIGHT_GRID_CHARGE_EFFICIENCY = 0.90
_OVERNIGHT_TARGET_CHANGE_WARNING_SOC = 15
_OVERNIGHT_SOLCAST_STALE_AFTER = timedelta(hours=36)
_OVERNIGHT_CONFIDENCE_CAUTION_ADJUSTMENT_SOC = 5
_OVERNIGHT_CONFIDENCE_LOW_ADJUSTMENT_SOC = 10
_OVERNIGHT_STALE_DATA_MIN_SOC = 50
_OVERNIGHT_EMPTY_HOUSE_STALE_DATA_MIN_SOC = 25
_OVERNIGHT_USEFUL_SOLAR_CONSECUTIVE_PERIODS = 2
_OVERNIGHT_USEFUL_SOLAR_MARGIN_W = 75.0
_OVERNIGHT_USEFUL_SOLAR_DEMAND_FACTOR = 1.1
_OVERNIGHT_MORNING_SUPPORT_SOLAR_MIN_W = 100.0
_OVERNIGHT_MORNING_SUPPORT_DEMAND_FACTOR = 0.20
_OVERNIGHT_PRE_USEFUL_SOLAR_CREDIT_FACTOR = 0.65
_OVERNIGHT_BALANCED_SOLAR_PRE_USEFUL_CREDIT_FACTOR = 0.75
_OVERNIGHT_STRONG_SOLAR_PRE_USEFUL_CREDIT_FACTOR = 0.90
_OVERNIGHT_ADAPTIVE_MORNING_CREDIT_MIN = -0.15
_OVERNIGHT_ADAPTIVE_MORNING_CREDIT_MAX = 0.15
_OVERNIGHT_RECENT_MORNING_UPLIFT_MIN_KWH = 0.15
_OVERNIGHT_RECENT_MORNING_UPLIFT_MAX_KWH = 1.5
_OVERNIGHT_RECENT_MORNING_UPLIFT_CAPACITY_FACTOR = 0.15
_OVERNIGHT_BALANCED_SOLAR_RATIO = 1.0
# Compare solar against full-day demand; require a 25% surplus before treating
# a day as reliably strong, with near-threshold days kept in the close-call path.
_OVERNIGHT_STRONG_SOLAR_RATIO = 1.3
_OVERNIGHT_CLOSE_CALL_SOLAR_RATIO = 1.3
_OVERNIGHT_SOLAR_CAPABLE_RATIO = 0.75
_OVERNIGHT_SOLAR_CAPABLE_MIN_KWH = 6.0
_OVERNIGHT_NO_USEFUL_SOLAR_CREDIT_FACTOR = 0.65
_OCCUPIED_DAILY_DEMAND_FLOOR_KWH = 9.0
_EMPTY_HOUSE_DAILY_DEMAND_FLOOR_KWH = 3.0


def _parse_hhmm(value: Any, default: str) -> tuple[int, int, str]:
    text = str(value or default).strip()
    try:
        hour_text, minute_text = text.split(":", 1)
        hour = int(hour_text)
        minute = int(minute_text)
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour, minute, f"{hour:02d}:{minute:02d}"
    except (TypeError, ValueError):
        pass
    default_hour, default_minute = (int(part) for part in default.split(":", 1))
    return default_hour, default_minute, default


def _as_float(value: Any, default: float | None = None) -> float | None:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _parse_datetime(value: Any) -> datetime | None:
    """Parse a forecast timestamp and normalise it to UTC."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _format_duration(delta: timedelta) -> str:
    """Format a duration compactly for display sensors."""
    total_minutes = max(0, int(round(delta.total_seconds() / 60)))
    days, remainder = divmod(total_minutes, 24 * 60)
    hours, minutes = divmod(remainder, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _state_float(
    hass: HomeAssistant,
    entity_id: str,
    default: float | None = None,
) -> float | None:
    state = hass.states.get(entity_id)
    if state is None or state.state in ("unknown", "unavailable"):
        return default
    return _as_float(state.state, default)


def _house_empty_from_state(state: str | None) -> tuple[bool | None, int | None]:
    if state is None or state in ("unknown", "unavailable"):
        return None, None

    occupants = _as_float(state)
    if occupants is not None:
        return occupants <= 0, int(max(0, occupants))

    if state == "home":
        return False, 1
    if state in ("not_home", "away"):
        return True, 0
    return None, None


def _presence_tracker_is_fresh(state: Any, now: datetime | None = None) -> bool:
    """Return whether a tracker has reported within the last 48 hours."""
    last_reported = getattr(state, "last_reported", None)
    if not isinstance(last_reported, datetime) or last_reported.tzinfo is None:
        return False
    current_time = now or utcnow()
    age = current_time - last_reported.astimezone(UTC)
    return timedelta(minutes=-5) <= age <= _PRESENCE_MAX_REPORT_AGE


def _presence_tracking_available(
    hass: HomeAssistant,
    occupancy_confirmed: bool = False,
) -> bool:
    """Return whether occupancy is opted in and every person has a fresh tracker.

    ``zone.home`` is zero both when everyone is away and when presence tracking
    is missing or partial. Requiring all configured ``person`` entities to have
    a known state backed by a recently reporting ``device_tracker.*`` source
    avoids treating stale or partial tracking as proof that the house is empty.
    """
    if not occupancy_confirmed:
        return False
    people = list(hass.states.async_all("person"))
    if not people:
        return False
    for person in people:
        if person.state in ("unknown", "unavailable"):
            return False
        source = person.attributes.get("source")
        if not isinstance(source, str) or not source.startswith("device_tracker."):
            return False
        tracker = hass.states.get(source)
        if (
            tracker is None
            or tracker.state in ("unknown", "unavailable")
            or not _presence_tracker_is_fresh(tracker)
        ):
            return False
    return True


def _presence_tracking_status(
    hass: HomeAssistant,
    occupancy_confirmed: bool = False,
) -> dict[str, Any]:
    """Return structured presence-coverage diagnostics without leaking PII."""
    people = list(hass.states.async_all("person"))
    total_people = len(people)
    if not occupancy_confirmed:
        return {
            "available": False,
            "status": "disabled_home_occupancy_not_confirmed",
            "total_people": total_people,
            "tracked_people": 0,
            "untracked_people": total_people,
        }
    if total_people == 0:
        return {
            "available": False,
            "status": "disabled_no_persons_configured",
            "total_people": 0,
            "tracked_people": 0,
            "untracked_people": 0,
        }

    tracked_people = 0
    for person in people:
        if person.state in ("unknown", "unavailable"):
            continue
        source = person.attributes.get("source")
        if not isinstance(source, str) or not source.startswith("device_tracker."):
            continue
        tracker = hass.states.get(source)
        if (
            tracker is not None
            and tracker.state not in ("unknown", "unavailable")
            and _presence_tracker_is_fresh(tracker)
        ):
            tracked_people += 1

    untracked_people = total_people - tracked_people
    if untracked_people > 0:
        return {
            "available": False,
            "status": "disabled_incomplete_person_coverage",
            "total_people": total_people,
            "tracked_people": tracked_people,
            "untracked_people": untracked_people,
        }

    zone_state = hass.states.get(_HOUSE_OCCUPANCY_ENTITY)
    house_empty, _occupants = _house_empty_from_state(
        zone_state.state if zone_state is not None else None
    )
    if house_empty is None:
        return {
            "available": False,
            "status": "disabled_zone_home_unavailable",
            "total_people": total_people,
            "tracked_people": tracked_people,
            "untracked_people": 0,
        }

    return {
        "available": True,
        "status": "active_all_persons_tracked",
        "total_people": total_people,
        "tracked_people": tracked_people,
        "untracked_people": 0,
    }


def _state_power_w(hass: HomeAssistant, entity_id: str) -> float | None:
    """Return a power entity state converted to watts."""
    state = hass.states.get(entity_id)
    if state is None or state.state in ("unknown", "unavailable"):
        return None

    value = _as_float(state.state)
    if value is None:
        return None

    scale = {
        "mW": 0.001,
        "W": 1.0,
        "kW": 1000.0,
        "MW": 1_000_000.0,
        "GW": 1_000_000_000.0,
    }.get(state.attributes.get("unit_of_measurement"))
    if scale is None:
        return None
    return value * scale


def _state_energy_kwh(hass: HomeAssistant, entity_id: str) -> float | None:
    """Return an energy entity state converted to kWh."""
    state = hass.states.get(entity_id)
    if state is None or state.state in ("unknown", "unavailable"):
        return None

    value = _as_float(state.state)
    if value is None:
        return None

    scale = {
        "Wh": 0.001,
        "kWh": 1.0,
        "MWh": 1000.0,
        "GWh": 1_000_000.0,
    }.get(state.attributes.get("unit_of_measurement"))
    if scale is None:
        return None
    return value * scale


def _energy_dashboard_additional_solar_w(
    hass: HomeAssistant,
    coordinator: AeccBatteryCoordinator,
) -> tuple[float, dict[str, Any]]:
    """Sum non-AECC live solar power configured in the Energy Dashboard."""
    manager = getattr(coordinator, "energy_dashboard_manager", None)
    preferences = getattr(manager, "data", None)
    if not preferences:
        return 0.0, {
            "status": "energy_dashboard_unavailable",
            "entities": [],
            "skipped_entities": [],
        }

    entity_registry = er.async_get(hass)
    included: dict[str, float] = {}
    skipped: list[str] = []
    excluded_aecc: list[str] = []

    for source in preferences.get("energy_sources", []):
        if source.get("type") != "solar":
            continue
        entity_id = source.get("stat_rate")
        if not entity_id or entity_id in included:
            continue

        registry_entry = entity_registry.async_get(entity_id)
        if (
            registry_entry is not None
            and registry_entry.platform == DOMAIN
            and registry_entry.config_entry_id == coordinator._entry_id
        ):
            excluded_aecc.append(entity_id)
            continue

        power_w = _state_power_w(hass, entity_id)
        if power_w is None:
            skipped.append(entity_id)
            continue
        included[entity_id] = max(0.0, power_w)

    return sum(included.values()), {
        "status": "active" if included else "no_additional_live_solar",
        "entities": [
            {"entity_id": entity_id, "power_w": round(power_w, 1)}
            for entity_id, power_w in included.items()
        ],
        "skipped_entities": skipped,
        "excluded_aecc_entities": excluded_aecc,
    }


def _energy_dashboard_additional_solar_energy_kwh(
    hass: HomeAssistant,
    coordinator: AeccBatteryCoordinator,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Read cumulative energy for non-AECC Energy Dashboard solar sources."""
    manager = getattr(coordinator, "energy_dashboard_manager", None)
    preferences = getattr(manager, "data", None)
    if not preferences:
        return {}, {
            "status": "energy_dashboard_unavailable",
            "entities": [],
            "skipped_entities": [],
        }

    entity_registry = er.async_get(hass)
    included: dict[str, dict[str, Any]] = {}
    skipped: list[str] = []
    excluded_aecc: list[str] = []
    configured: list[str] = []

    for source in preferences.get("energy_sources", []):
        if source.get("type") != "solar":
            continue
        energy_entity_id = source.get("stat_energy")
        power_entity_id = source.get("stat_rate")
        if not energy_entity_id or energy_entity_id in included:
            continue
        configured.append(energy_entity_id)

        registry_entry = entity_registry.async_get(energy_entity_id)
        if (
            registry_entry is not None
            and registry_entry.platform == DOMAIN
            and registry_entry.config_entry_id == coordinator._entry_id
        ):
            excluded_aecc.append(energy_entity_id)
            continue

        energy_kwh = _state_energy_kwh(hass, energy_entity_id)
        if energy_kwh is None:
            skipped.append(energy_entity_id)
            continue
        included[energy_entity_id] = {
            "energy_kwh": max(0.0, energy_kwh),
            "power_entity_id": power_entity_id,
        }

    return included, {
        "status": "active" if included else "no_additional_energy_totals",
        "entities": [
            {
                "entity_id": entity_id,
                "energy_kwh": round(values["energy_kwh"], 3),
                "power_entity_id": values["power_entity_id"],
            }
            for entity_id, values in included.items()
        ],
        "skipped_entities": skipped,
        "excluded_aecc_entities": excluded_aecc,
        "configured_entities": configured,
    }


def _estimate_house_demand_w(
    hass: HomeAssistant,
    coordinator: AeccBatteryCoordinator,
) -> tuple[float, dict[str, Any]]:
    """Estimate live house demand from PV, battery, and AECC grid meter flow."""
    aecc_pv_w = _as_float(coordinator.get_value("pv_power"), 0.0) or 0.0
    additional_pv_w, additional_pv_attrs = _energy_dashboard_additional_solar_w(
        hass,
        coordinator,
    )
    pv_w = aecc_pv_w + additional_pv_w
    total_charge_w = _as_float(coordinator.get_value("total_charge_power"), 0.0) or 0.0
    battery_charging_w = _as_float(coordinator.get_value("battery_charging_power"), 0.0) or 0.0
    pv_charging_w = _as_float(coordinator.get_value("pv_charging_power"), 0.0) or 0.0
    ac_charging_w = _as_float(coordinator.get_value("ac_charging_power"), 0.0) or 0.0
    if total_charge_w > 0:
        charge_w = total_charge_w
        charge_source = "total_charge_power"
    elif pv_charging_w > 0 or ac_charging_w > 0:
        charge_w = pv_charging_w + ac_charging_w
        charge_source = "pv_charging_plus_ac_charging"
    else:
        charge_w = max(battery_charging_w, ac_charging_w)
        charge_source = "battery_charging_fallback"
    discharge_w = max(
        _as_float(coordinator.get_value("total_battery_output_power"), 0.0) or 0.0,
        _as_float(coordinator.get_value("battery_discharging_power"), 0.0) or 0.0,
    )
    grid_w = _as_float(coordinator.get_value("grid_power"), 0.0) or 0.0
    import_w = max(0.0, grid_w)
    export_w = max(0.0, -grid_w)

    raw_house_demand_w = pv_w + import_w + discharge_w - charge_w - export_w
    house_demand_w = max(0.0, raw_house_demand_w)

    attrs = {
        "formula": "pv + grid_import + battery_discharge - battery_charge - grid_export",
        "pv_power_w": round(pv_w, 1),
        "aecc_pv_power_w": round(aecc_pv_w, 1),
        "additional_solar_power_w": round(additional_pv_w, 1),
        "energy_dashboard_solar": additional_pv_attrs,
        "grid_meter_power_w": round(grid_w, 1),
        "grid_import_w": round(import_w, 1),
        "grid_export_w": round(export_w, 1),
        "battery_charge_w": round(charge_w, 1),
        "battery_charge_source": charge_source,
        "total_charge_power_w": round(total_charge_w, 1),
        "pv_charging_power_w": round(pv_charging_w, 1),
        "ac_charging_power_w": round(ac_charging_w, 1),
        "battery_charging_power_w": round(battery_charging_w, 1),
        "battery_discharge_w": round(discharge_w, 1),
        "raw_house_demand_w": round(raw_house_demand_w, 1),
        "source_grid_meter": _GRID_METER_POWER_ENTITY_FALLBACK,
        "status": "estimated" if raw_house_demand_w >= 0 else "clamped_to_zero",
    }
    return round(house_demand_w, 1), attrs


async def async_setup_entry(
    hass: HomeAssistant, config_entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: AeccBatteryCoordinator = hass.data[DOMAIN][config_entry.entry_id]
    try:
        from homeassistant.components.energy import data as energy_data

        coordinator.energy_dashboard_manager = await energy_data.async_get_manager(hass)
    except (ImportError, RuntimeError, OSError):
        _LOGGER.debug(
            "Home Assistant Energy Dashboard preferences are unavailable",
            exc_info=True,
        )
    entities: list[SensorEntity] = []

    for key, name, canonical_key, unit, icon, is_power in _SENSORS:
        entities.append(AeccSensor(coordinator, config_entry, key, name, canonical_key, unit, icon, is_power))

    storage_entries = coordinator.storage_entries
    storage_slot_count = max(len(storage_entries), coordinator.inverter_count)
    entity_registry = er.async_get(hass)
    for slot in range(1, 16):
        if entity_registry.async_get_entity_id(
            "sensor",
            DOMAIN,
            f"{config_entry.entry_id}_battery_{slot}_soc",
        ) is not None:
            storage_slot_count = max(storage_slot_count, slot)

    for index in range(storage_slot_count):
        unit_number = index + 1
        entry = storage_entries[index] if index < len(storage_entries) else {}
        if (
            entry.get("BatterySoc") is not None
            or index < coordinator.inverter_count
            or entity_registry.async_get_entity_id(
                "sensor",
                DOMAIN,
                f"{config_entry.entry_id}_battery_{unit_number}_soc",
            )
            is not None
        ):
            entities.append(
                AeccStorageEntrySensor(
                    coordinator,
                    config_entry,
                    index,
                    f"battery_{unit_number}_soc",
                    f"Battery {unit_number} SOC",
                    "BatterySoc",
                    PERCENTAGE,
                    "mdi:battery-medium",
                    SensorDeviceClass.BATTERY,
                )
            )

    for index, entry in enumerate(storage_entries):
        identity_key = coordinator.storage_identity_key(entry, index)
        unit_number = index + 1
        entities.extend(
            (
                AeccStorageUnitStatusSensor(
                    coordinator,
                    config_entry,
                    identity_key,
                    unit_number,
                ),
                AeccStorageUnitDischargePowerSensor(
                    coordinator,
                    config_entry,
                    identity_key,
                    unit_number,
                ),
            )
        )
    entities.append(AeccStorageTopologyHealthSensor(coordinator, config_entry))
    for key, name, power_keys, icon in _ENERGY_SENSORS:
        entities.append(AeccEnergySensor(coordinator, config_entry, key, name, power_keys, icon))

    entities.append(AeccGridExportSensor(coordinator, config_entry))
    entities.append(AeccTotalBatteryOutputPowerSensor(coordinator, config_entry))
    entities.append(AeccBatteryStatusSensor(coordinator, config_entry))
    entities.append(AeccConnectionStatusSensor(coordinator, config_entry))
    entities.append(AeccConsecutiveFailuresSensor(coordinator, config_entry))
    entities.append(AeccLastCommandResultSensor(coordinator, config_entry))
    entities.append(AeccAutomaticOvernightChargingStatusSensor(coordinator, config_entry))
    entities.append(AeccSmartHistorySensor(coordinator, config_entry))

    entities.append(AeccEstimatedHouseDemandSensor(coordinator, config_entry))
    entities.append(AeccHouseDemandEnergySensor(coordinator, config_entry))
    entities.append(AeccHouseDemandDailySensor(coordinator, config_entry))
    entities.append(AeccRecommendedOvernightSocSensor(coordinator, config_entry))

    entities.append(AeccFirmwareSensor(coordinator, config_entry))
    entities.append(AeccWifiSignalSensor(coordinator, config_entry))

    async_add_entities(entities)


class AeccSensor(CoordinatorEntity[AeccBatteryCoordinator], SensorEntity):
    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        coordinator: AeccBatteryCoordinator,
        config_entry: ConfigEntry,
        key: str,
        name: str,
        canonical_key: str,
        unit: str | None,
        icon: str,
        is_power: bool,
    ) -> None:
        super().__init__(coordinator)
        self._config_entry = config_entry
        self._canonical_key = canonical_key
        self._is_power = is_power
        self._attr_unique_id = f"{config_entry.entry_id}_{key}"
        self._attr_name = name
        self._attr_native_unit_of_measurement = unit
        self._attr_icon = icon
        if is_power:
            self._attr_device_class = SensorDeviceClass.POWER
        elif unit == PERCENTAGE:
            self._attr_device_class = SensorDeviceClass.BATTERY
        if key in _DIAGNOSTIC_SENSOR_KEYS:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
        if key in _DISABLED_BY_DEFAULT_SENSOR_KEYS:
            self._attr_entity_registry_enabled_default = False
        self._last_value = None

    @property
    def device_info(self) -> DeviceInfo:
        return self.coordinator.device_info

    @property
    def native_value(self):
        val = self.coordinator.get_value(self._canonical_key)

        # Some AECC firmwares report total PV correctly but do not populate the
        # separate "PV charging" field. In that case, fall back to total PV power
        # so the dashboard does not show 0 W while the unit is clearly producing.
        if self._canonical_key == "pv_charging_power":
            try:
                pv_total = self.coordinator.get_value("pv_power")
                val_f = float(val or 0)
                pv_f = float(pv_total or 0)
                if val_f <= 0 and pv_f > 0:
                    val = pv_f
            except (TypeError, ValueError):
                pass

        # Some multi-unit AECC systems do not expose per-string PV values via
        # local TCP even though total PV is present. Showing 0 W is misleading,
        # so report unavailable instead when total PV is active but string value
        # is missing/zero.
        if self._canonical_key in ("pv1_power", "pv2_power"):
            try:
                pv_total = self.coordinator.get_value("pv_power")
                val_f = float(val or 0)
                pv_f = float(pv_total or 0)
                if val_f <= 0 and pv_f > 0:
                    return None
            except (TypeError, ValueError):
                pass

        if val is not None:
            self._last_value = val
            return val

        # Cleaner rejected the reading (or it was missing entirely).
        # Fall back to the last accepted value, but only while we're
        # still inside the hybrid "hold last value" window, beyond that
        # we report None so HA marks the entity unavailable rather than
        # publishing indefinitely-stale data.
        if not self._within_hold_window():
            return None
        return self._last_value

    @property
    def available(self) -> bool:
        # If the device is reporting a fresh acceptable value again, recover
        # immediately even if the previous cleaner hold window had expired.
        if self.coordinator.get_value(self._canonical_key) is not None:
            return True
        if self._last_value is None:
            return self.coordinator.last_update_success
        if self._within_hold_window():
            return True
        # Hold window has expired with no fresh accepted reading ,
        # entity goes unavailable until the cleaner accepts again.
        return False

    def _within_hold_window(self) -> bool:
        """True while the entity may keep returning its last accepted value.

        After a cleaner-rejected reading, the entity holds the previous
        good value for ``hold_last_value_seconds`` (per brand profile).
        Beyond that window we surface the failure as unavailable instead
        of continuing to publish stale data, honest signal to users
        and automations that the underlying sensor has stopped working.
        """
        last_accepted_at = self.coordinator.cleaner_last_accepted_at(self._canonical_key)
        if last_accepted_at is None:
            # No cleaner state yet, treat as fresh (don't hide the entity
            # before we've seen any accepted reading).
            return True
        hold_seconds = float(self.coordinator.brand_profile.get("hold_last_value_seconds", 120))
        return (time.time() - last_accepted_at) <= hold_seconds


class AeccStorageEntrySensor(CoordinatorEntity[AeccBatteryCoordinator], RestoreEntity, SensorEntity):
    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        coordinator: AeccBatteryCoordinator,
        config_entry: ConfigEntry,
        index: int,
        key: str,
        name: str,
        field: str,
        unit: str | None,
        icon: str,
        device_class: SensorDeviceClass,
    ) -> None:
        super().__init__(coordinator)
        self._index = index
        self._field = field
        self._last_value: float | None = None
        self._last_accepted_at: float | None = None
        self._attr_unique_id = f"{config_entry.entry_id}_{key}"
        self._attr_name = name
        self._attr_native_unit_of_measurement = unit
        self._attr_icon = icon
        self._attr_device_class = device_class

    @property
    def device_info(self) -> DeviceInfo:
        return self.coordinator.device_info

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state and last_state.state not in ("unknown", "unavailable"):
            try:
                value = round(float(last_state.state), 1)
            except (TypeError, ValueError):
                return
            if 0 <= value <= 100:
                self._last_value = value
                self._last_accepted_at = time.time() - 60

    @property
    def available(self) -> bool:
        if self._raw_value() is not None:
            return super().available
        if self._storage_slot_present() and self._last_value is not None:
            return super().available
        return self._last_value is not None and self._within_hold_window()

    @property
    def native_value(self):
        val = self._clean_value(self._raw_value())
        if val is None:
            if self._storage_slot_present() and self._last_value is not None:
                return self._last_value
            return self._last_value if self._within_hold_window() else None
        self._last_value = val
        self._last_accepted_at = time.time()
        return val

    def _storage_slot_present(self) -> bool:
        """Return true when the master still reports this battery slot."""
        return self._index < len(self.coordinator.storage_entries)

    def _raw_value(self) -> float | None:
        val = self.coordinator.storage_entry_val(self._index, self._field)
        if val is None:
            return None
        try:
            return round(float(val), 1)
        except (TypeError, ValueError):
            return None

    def _clean_value(self, raw: float | None) -> float | None:
        if raw is None or not 0 <= raw <= 100:
            return None

        profile = self.coordinator.brand_profile
        threshold_w = float(profile.get("soc_zero_reject_during_active_w", 100))
        wall_power_w = self.coordinator._wall_power_signal_w()
        if raw == 0 and wall_power_w is not None and abs(wall_power_w) > threshold_w:
            return None

        if self._last_value is not None and self._last_accepted_at is not None:
            now = time.time()
            elapsed_seconds = now - self._last_accepted_at
            if elapsed_seconds >= 1.0:
                elapsed_min = elapsed_seconds / 60.0
                max_rate = float(profile.get("soc_max_rate_pct_per_min", 8.0))
                change_per_min = abs(raw - self._last_value) / elapsed_min
                if change_per_min > max_rate:
                    return None

        return raw

    def _within_hold_window(self) -> bool:
        if self._last_accepted_at is None:
            return False
        hold_seconds = float(self.coordinator.brand_profile.get("hold_last_value_seconds", 120))
        return (time.time() - self._last_accepted_at) <= hold_seconds

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        entry = (
            self.coordinator.storage_entries[self._index]
            if self._index < len(self.coordinator.storage_entries)
            else {}
        )
        serial = str(entry.get("StorageSN") or "").strip() or None
        return {
            "source": f"Storage_list[{self._index}]",
            "source_field": self._field,
            "battery_index": self._index + 1,
            "serial": serial,
            "system_role": self.coordinator.device_role_for_serial(serial),
            "available_unit_count": len(self.coordinator.storage_entries),
            "raw_value": self._raw_value(),
            "last_accepted_value": self._last_value,
        }


class AeccStorageIdentitySensor(CoordinatorEntity[AeccBatteryCoordinator], SensorEntity):
    """Base for diagnostics that follow a physical unit if slots reorder."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: AeccBatteryCoordinator,
        config_entry: ConfigEntry,
        identity_key: str,
        unit_number: int,
        suffix: str,
        name: str,
    ) -> None:
        super().__init__(coordinator)
        self._identity_key = identity_key
        self._unit_number = unit_number
        identity_digest = hashlib.sha256(identity_key.encode("utf-8")).hexdigest()[:12]
        self._attr_unique_id = (
            f"{config_entry.entry_id}_storage_{identity_digest}_{suffix}"
        )
        self._attr_name = name

    @property
    def device_info(self) -> DeviceInfo:
        return self.coordinator.device_info

    def _current_entry(self) -> tuple[int | None, dict[str, Any] | None]:
        return self.coordinator.storage_entry_by_identity(self._identity_key)

    @property
    def available(self) -> bool:
        _index, entry = self._current_entry()
        return entry is not None and super().available

    @staticmethod
    def _raw_health_fields(entry: dict[str, Any]) -> dict[str, Any]:
        """Return scalar status/fault/protection fields without guessing meanings."""
        markers = ("status", "fault", "error", "alarm", "warn", "protect", "temp")
        fields: dict[str, Any] = {}
        for key, value in entry.items():
            if not any(marker in key.lower() for marker in markers):
                continue
            if isinstance(value, (str, int, float, bool)) or value is None:
                fields[key] = value
            if len(fields) >= 24:
                break
        return fields

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        index, entry = self._current_entry()
        if entry is None:
            return {
                "initial_unit_number": self._unit_number,
                "identity_source": self._identity_key.partition(":")[0],
                "currently_reported": False,
            }

        serial = str(
            entry.get("StorageSN")
            or entry.get("deviceSn")
            or entry.get("DeviceSn")
            or ""
        ).strip() or None
        discharge_w = (
            self.coordinator.storage_entry_val(index, "BatteryDischargingPower")
            if index is not None
            else None
        )
        return {
            "initial_unit_number": self._unit_number,
            "current_slot": index + 1 if index is not None else None,
            "currently_reported": True,
            "identity_source": self._identity_key.partition(":")[0],
            "serial": serial,
            "device_address": entry.get("DevAddr"),
            "system_role": self.coordinator.device_role_for_serial(serial),
            "battery_soc": entry.get("BatterySoc"),
            "individual_discharge_power_w": discharge_w,
            "raw_health_fields": self._raw_health_fields(entry),
        }


class AeccStorageUnitStatusSensor(AeccStorageIdentitySensor):
    """Expose the unit's raw status code without unsafe interpretation."""

    _attr_icon = "mdi:battery-heart-variant"

    def __init__(
        self,
        coordinator: AeccBatteryCoordinator,
        config_entry: ConfigEntry,
        identity_key: str,
        unit_number: int,
    ) -> None:
        super().__init__(
            coordinator,
            config_entry,
            identity_key,
            unit_number,
            "raw_status",
            f"Battery {unit_number} Raw Status",
        )

    @property
    def native_value(self) -> Any:
        _index, entry = self._current_entry()
        if entry is None:
            return None
        for field in ("StorageStatus", "status", "deviceStatus"):
            if entry.get(field) is not None:
                return entry[field]
        return "present"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose fault identity without duplicating fast SOC/power history."""
        index, entry = self._current_entry()
        if entry is None:
            return {
                "initial_unit_number": self._unit_number,
                "identity_source": self._identity_key.partition(":")[0],
                "currently_reported": False,
            }

        serial = str(
            entry.get("StorageSN")
            or entry.get("deviceSn")
            or entry.get("DeviceSn")
            or ""
        ).strip() or None
        return {
            "initial_unit_number": self._unit_number,
            "current_slot": index + 1 if index is not None else None,
            "currently_reported": True,
            "identity_source": self._identity_key.partition(":")[0],
            "serial": serial,
            "device_address": entry.get("DevAddr"),
            "system_role": self.coordinator.device_role_for_serial(serial),
            "raw_health_fields": self._raw_health_fields(entry),
        }


class AeccStorageUnitDischargePowerSensor(AeccStorageIdentitySensor):
    """Expose discharge power for one stable physical unit."""

    _attr_icon = "mdi:battery-arrow-down"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT

    def __init__(
        self,
        coordinator: AeccBatteryCoordinator,
        config_entry: ConfigEntry,
        identity_key: str,
        unit_number: int,
    ) -> None:
        super().__init__(
            coordinator,
            config_entry,
            identity_key,
            unit_number,
            "discharge_power",
            f"Battery {unit_number} Discharge Power",
        )

    @property
    def native_value(self) -> float | None:
        index, entry = self._current_entry()
        if index is None or entry is None:
            return None
        value = self.coordinator.storage_entry_val(index, "BatteryDischargingPower")
        try:
            return round(float(value), 1) if value is not None else None
        except (TypeError, ValueError):
            return None


class AeccStorageTopologyHealthSensor(
    CoordinatorEntity[AeccBatteryCoordinator], SensorEntity
):
    """Summarise current bank completeness and retain the latest anomaly."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:transit-connection-variant"

    def __init__(
        self,
        coordinator: AeccBatteryCoordinator,
        config_entry: ConfigEntry,
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{config_entry.entry_id}_storage_topology_health"
        self._attr_name = "Battery Bank Topology"

    @property
    def device_info(self) -> DeviceInfo:
        return self.coordinator.device_info

    @property
    def native_value(self) -> str:
        if self.coordinator.storage_discharge_imbalance_active:
            return "discharge_imbalance"
        return "degraded" if self.coordinator.storage_topology_incomplete else "healthy"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        diagnostics = self.coordinator.diagnostic_state
        return {
            "reported_unit_count": len(self.coordinator.storage_entries),
            "confirmed_unit_count": self.coordinator.confirmed_storage_slot_count,
            "missing_unit_count": diagnostics["storage_topology_missing_unit_count"],
            "incomplete_since": diagnostics["storage_topology_incomplete_since"],
            "last_recovered_at": diagnostics["last_storage_topology_recovered_at"],
            "last_gap_seconds": diagnostics["last_storage_topology_gap_seconds"],
            "anomaly_count": diagnostics["storage_anomaly_count"],
            "last_anomaly_kind": diagnostics["last_storage_anomaly_kind"],
            "last_anomaly_at": diagnostics["last_storage_anomaly_at"],
            "last_anomaly_details": diagnostics["last_storage_anomaly_details"],
            "discharge_imbalance_active": diagnostics[
                "storage_discharge_imbalance_active"
            ],
            "discharge_imbalance_since": diagnostics[
                "storage_discharge_imbalance_since"
            ],
            "last_discharge_imbalance_at": diagnostics[
                "last_storage_discharge_imbalance_at"
            ],
            "last_discharge_recovered_at": diagnostics[
                "last_storage_discharge_recovered_at"
            ],
            "discharge_imbalance_details": diagnostics[
                "storage_discharge_imbalance_details"
            ],
            "last_suspect_reason": diagnostics["last_suspect_frame_reason"],
            "last_suspect_at": diagnostics["last_suspect_frame_at"],
        }


class AeccEnergySensor(CoordinatorEntity[AeccBatteryCoordinator], RestoreEntity, SensorEntity):
    """Accumulated energy (kWh) computed by integrating power over time."""

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 3

    def __init__(
        self,
        coordinator: AeccBatteryCoordinator,
        config_entry: ConfigEntry,
        key: str,
        name: str,
        power_keys: list[str],
        icon: str,
    ) -> None:
        super().__init__(coordinator)
        self._config_entry = config_entry
        self._key = key
        self._power_keys = power_keys
        self._attr_unique_id = f"{config_entry.entry_id}_{key}"
        self._attr_name = name
        self._attr_icon = icon
        self._accumulated_kwh: float = 0.0
        self._last_update_time: datetime | None = None
        self._last_raw_power_w: float | None = None
        self._last_integrated_power_w: float | None = None

    @property
    def device_info(self) -> DeviceInfo:
        return self.coordinator.device_info

    @property
    def native_value(self) -> float:
        return round(self._accumulated_kwh, 3)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state and last_state.state not in ("unknown", "unavailable"):
            try:
                self._accumulated_kwh = float(last_state.state)
            except (TypeError, ValueError):
                self._accumulated_kwh = 0.0

    @callback
    def _handle_coordinator_update(self) -> None:
        now = utcnow()

        total_power_w = 0.0
        any_valid = False
        valid_values: list[float] = []
        for key in self._power_keys:
            val = self.coordinator.get_value(key)
            if val is not None:
                try:
                    value = float(val)
                    valid_values.append(value)
                    total_power_w += value
                    any_valid = True
                except (TypeError, ValueError):
                    pass

        if self._key == "energy_discharged" and valid_values:
            total_power_w = max(valid_values)

        self._last_raw_power_w = total_power_w if any_valid else None
        if any_valid:
            total_power_w = max(0.0, total_power_w)
            self._last_integrated_power_w = total_power_w
        else:
            self._last_integrated_power_w = None

        if any_valid and self._last_update_time is not None:
            delta_seconds = (now - self._last_update_time).total_seconds()
            if 0 < delta_seconds <= _MAX_GAP_SECONDS:
                delta_kwh = total_power_w * delta_seconds / 3_600_000
                self._accumulated_kwh += delta_kwh

        if any_valid:
            self._last_update_time = now

        self.async_write_ha_state()

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "source_power_keys": self._power_keys,
            "raw_source_power_w": self._last_raw_power_w,
            "integrated_power_w": self._last_integrated_power_w,
        }


class AeccGridExportSensor(CoordinatorEntity[AeccBatteryCoordinator], SensorEntity):
    """Grid export power derived from grid_power. Export = negative grid values only."""

    _attr_has_entity_name = True
    _attr_name = "Grid Export Power"
    _attr_icon = "mdi:transmission-tower-export"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT

    def __init__(self, coordinator: AeccBatteryCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._config_entry = config_entry
        self._attr_unique_id = f"{config_entry.entry_id}_grid_export_power"

    @property
    def device_info(self) -> DeviceInfo:
        return self.coordinator.device_info

    @property
    def native_value(self) -> float | None:
        grid = self.coordinator.get_value("grid_power")
        if grid is None:
            return None
        try:
            return max(0, round(-float(grid), 1))
        except (TypeError, ValueError):
            return None


class AeccTotalBatteryOutputPowerSensor(CoordinatorEntity[AeccBatteryCoordinator], SensorEntity):
    """Total battery output power from AECC summary data.

    This tries to expose the combined master/slave output value:
      summary.TotalBatteryOutputPower

    Useful where BatteryDischargingPower only appears to show the current/master unit.
    """

    _attr_has_entity_name = True
    _attr_name = "Battery Output"
    _attr_icon = "mdi:battery-arrow-down"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT

    def __init__(self, coordinator: AeccBatteryCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._config_entry = config_entry
        self._attr_unique_id = f"{config_entry.entry_id}_total_battery_output_power"

    @property
    def device_info(self) -> DeviceInfo:
        return self.coordinator.device_info

    @property
    def native_value(self) -> float | None:
        value = self.coordinator.get_value("total_battery_output_power")

        # Prefer the explicit combined summary field if it exists.
        if value is None:
            try:
                summary = getattr(self.coordinator, "summary", None)
                if isinstance(summary, dict):
                    value = summary.get("TotalBatteryOutputPower")
            except Exception:
                value = None

        # Fallback: try common data dictionaries used by the coordinator.
        if value is None:
            try:
                data = getattr(self.coordinator, "data", None)
                if isinstance(data, dict):
                    summary = data.get("summary")
                    if isinstance(summary, dict):
                        value = summary.get("TotalBatteryOutputPower")
                    if value is None:
                        value = data.get("TotalBatteryOutputPower")
            except Exception:
                value = None

        if value is None:
            return None

        try:
            return round(float(value), 1)
        except (TypeError, ValueError):
            return None


class AeccEstimatedHouseDemandSensor(
    AeccRecorderLeanMixin,
    CoordinatorEntity[AeccBatteryCoordinator],
    SensorEntity,
):
    """Estimated whole-home demand from PV, battery flow, and AECC grid flow."""

    _attr_has_entity_name = True
    _attr_name = "House Demand"
    _attr_icon = "mdi:home-lightning-bolt"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT

    def __init__(self, coordinator: AeccBatteryCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._config_entry = config_entry
        self._attr_unique_id = f"{config_entry.entry_id}_estimated_house_demand"
        self._last_attributes: dict[str, Any] = {}

    @property
    def device_info(self) -> DeviceInfo:
        return self.coordinator.device_info

    @property
    def native_value(self) -> float | None:
        value, attrs = _estimate_house_demand_w(self.hass, self.coordinator)
        self._last_attributes = attrs
        return value

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return dict(self._last_attributes)


class AeccHouseDemandEnergyBase(
    AeccRecorderLeanMixin,
    CoordinatorEntity[AeccBatteryCoordinator],
    RestoreEntity,
    SensorEntity,
):
    """Integrate estimated house demand into kWh."""

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 3
    def __init__(self, coordinator: AeccBatteryCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._config_entry = config_entry
        self._accumulated_kwh = 0.0
        self._last_update_time: datetime | None = None
        self._last_house_demand_w: float | None = None
        self._last_attributes: dict[str, Any] = {}
        self._external_solar_trackers: dict[str, dict[str, Any]] = {}
        self._external_solar_pending_correction_kwh = 0.0

    @property
    def device_info(self) -> DeviceInfo:
        return self.coordinator.device_info

    @property
    def native_value(self) -> float:
        return round(self._accumulated_kwh, 3)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return dict(self._last_attributes)

    @property
    def available(self) -> bool:
        return True

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state and last_state.state not in ("unknown", "unavailable"):
            try:
                self._accumulated_kwh = max(0.0, float(last_state.state))
            except (TypeError, ValueError):
                self._accumulated_kwh = 0.0

    @callback
    def _handle_coordinator_update(self) -> None:
        now = utcnow()
        house_demand_w, attrs = _estimate_house_demand_w(self.hass, self.coordinator)
        self._reset_if_needed(now)

        interval_kwh = 0.0
        reconciliation_attrs: dict[str, Any] = {
            "status": "waiting_for_interval",
            "correction_kwh": 0.0,
        }
        if self._last_update_time is not None:
            delta_seconds = (now - self._last_update_time).total_seconds()
            if 0 < delta_seconds <= _MAX_GAP_SECONDS:
                interval_kwh = max(0.0, house_demand_w) * delta_seconds / 3_600_000
                correction_kwh, reconciliation_attrs = self._external_solar_reconciliation(
                    delta_seconds,
                    attrs,
                )
                self._external_solar_pending_correction_kwh += correction_kwh
                applied_correction_kwh = max(
                    -interval_kwh,
                    self._external_solar_pending_correction_kwh,
                )
                interval_kwh += applied_correction_kwh
                self._external_solar_pending_correction_kwh -= applied_correction_kwh
                reconciliation_attrs.update(
                    {
                        "applied_correction_kwh": round(applied_correction_kwh, 6),
                        "pending_correction_kwh": round(
                            self._external_solar_pending_correction_kwh,
                            6,
                        ),
                    }
                )
                self._accumulated_kwh += interval_kwh

        self._last_update_time = now
        self._last_house_demand_w = house_demand_w
        self._last_attributes = {
            "source": "estimated_house_demand",
            "last_house_demand_w": round(house_demand_w, 1),
            "last_interval_energy_kwh": round(interval_kwh, 6),
            "house_demand": attrs,
            "additional_solar_energy_reconciliation": reconciliation_attrs,
        }
        self.async_write_ha_state()

    def _external_solar_reconciliation(
        self,
        delta_seconds: float,
        house_demand_attrs: dict[str, Any],
    ) -> tuple[float, dict[str, Any]]:
        """Reconcile sampled solar power against cumulative source energy."""
        sources, source_attrs = _energy_dashboard_additional_solar_energy_kwh(
            self.hass,
            self.coordinator,
        )
        live_entities = {
            item.get("entity_id"): max(0.0, float(item.get("power_w", 0.0)))
            for item in house_demand_attrs.get("energy_dashboard_solar", {}).get("entities", [])
            if item.get("entity_id")
        }
        corrections: list[dict[str, Any]] = []
        total_correction_kwh = 0.0

        for energy_entity_id, values in sources.items():
            current_energy_kwh = float(values["energy_kwh"])
            power_entity_id = values.get("power_entity_id")
            tracker = self._external_solar_trackers.get(energy_entity_id)
            if tracker is None:
                self._external_solar_trackers[energy_entity_id] = {
                    "last_energy_kwh": current_energy_kwh,
                    "live_since_checkpoint_kwh": 0.0,
                    "power_entity_id": power_entity_id,
                }
                corrections.append(
                    {
                        "entity_id": energy_entity_id,
                        "status": "baseline_established",
                    }
                )
                continue

            live_power_w = live_entities.get(power_entity_id, 0.0)
            tracker["live_since_checkpoint_kwh"] += (
                live_power_w * delta_seconds / 3_600_000
            )
            previous_energy_kwh = float(tracker["last_energy_kwh"])
            actual_delta_kwh = current_energy_kwh - previous_energy_kwh
            tracker["power_entity_id"] = power_entity_id

            if actual_delta_kwh < 0:
                tracker["last_energy_kwh"] = current_energy_kwh
                tracker["live_since_checkpoint_kwh"] = 0.0
                corrections.append(
                    {
                        "entity_id": energy_entity_id,
                        "status": "counter_reset",
                    }
                )
                continue

            if actual_delta_kwh == 0:
                continue

            sampled_delta_kwh = float(tracker["live_since_checkpoint_kwh"])
            correction_kwh = actual_delta_kwh - sampled_delta_kwh
            total_correction_kwh += correction_kwh
            tracker["last_energy_kwh"] = current_energy_kwh
            tracker["live_since_checkpoint_kwh"] = 0.0
            corrections.append(
                {
                    "entity_id": energy_entity_id,
                    "status": "reconciled",
                    "actual_delta_kwh": round(actual_delta_kwh, 6),
                    "sampled_delta_kwh": round(sampled_delta_kwh, 6),
                    "correction_kwh": round(correction_kwh, 6),
                }
            )

        active_source_ids = set(source_attrs.get("configured_entities", []))
        for stale_entity_id in set(self._external_solar_trackers) - active_source_ids:
            del self._external_solar_trackers[stale_entity_id]

        return total_correction_kwh, {
            **source_attrs,
            "correction_kwh": round(total_correction_kwh, 6),
            "source_results": corrections,
        }

    def _reset_if_needed(self, now: datetime) -> None:
        """Optional reset hook for subclasses."""


class AeccHouseDemandEnergySensor(AeccHouseDemandEnergyBase):
    """Total increasing estimated house demand energy."""

    _attr_name = "House Demand Energy"
    _attr_icon = "mdi:home-lightning-bolt"
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, coordinator: AeccBatteryCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator, config_entry)
        self._attr_unique_id = f"{config_entry.entry_id}_house_demand_energy"


class AeccHouseDemandDailySensor(AeccHouseDemandEnergyBase):
    """Daily estimated house demand energy."""

    _attr_name = "House Demand Daily"
    _attr_icon = "mdi:home-clock"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: AeccBatteryCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator, config_entry)
        self._attr_unique_id = f"{config_entry.entry_id}_house_demand_daily"
        self._local_date: str | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        restored_date = last_state.attributes.get("local_date") if last_state else None
        current_date = as_local(utcnow()).date().isoformat()
        if restored_date != current_date:
            self._accumulated_kwh = 0.0
        self._local_date = current_date

    def _reset_if_needed(self, now: datetime) -> None:
        local_date = as_local(now).date().isoformat()
        if self._local_date is None:
            self._local_date = local_date
        if local_date != self._local_date:
            self._local_date = local_date
            self._accumulated_kwh = 0.0

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            **self._last_attributes,
            "local_date": self._local_date,
        }


class AeccAutomaticOvernightChargingStatusSensor(
    AeccRecorderLeanMixin,
    CoordinatorEntity[AeccBatteryCoordinator],
    SensorEntity,
):
    """Status for the integration-owned local overnight scheduler."""

    _attr_has_entity_name = True
    _attr_name = "Overnight Status"
    _attr_icon = "mdi:calendar-clock"
    def __init__(self, coordinator: AeccBatteryCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._config_entry = config_entry
        self._attr_unique_id = f"{config_entry.entry_id}_automatic_overnight_charging_status"

    @property
    def device_info(self) -> DeviceInfo:
        return self.coordinator.device_info

    @property
    def native_value(self) -> str:
        return str(self.coordinator.overnight_charging_status.get("state", "Off"))

    @property
    def available(self) -> bool:
        return True

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return dict(self.coordinator.overnight_charging_status)


class AeccSmartHistorySensor(
    AeccRecorderLeanMixin,
    CoordinatorEntity[AeccBatteryCoordinator],
    SensorEntity,
):
    """Completeness of the usage history used by SMART overnight charging."""

    _attr_has_entity_name = True
    _attr_name = "SMART History"
    _attr_icon = "mdi:database-clock"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: AeccBatteryCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._config_entry = config_entry
        self._attr_unique_id = f"{config_entry.entry_id}_smart_history"
        self._last_attributes: dict[str, Any] = {}

    @property
    def device_info(self) -> DeviceInfo:
        return self.coordinator.device_info

    @property
    def native_value(self) -> int:
        attrs = self.coordinator.smart_history_status
        percent = self._history_percent(attrs)
        self._last_attributes = self._history_attrs(attrs, percent)
        return percent

    @property
    def available(self) -> bool:
        return True

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return dict(self._last_attributes)

    @staticmethod
    def _history_percent(attrs: dict[str, Any]) -> int:
        lookback_days = int(
            _as_float(
                attrs.get("recorder_history_lookback_days"),
                _RUNTIME_RECORDER_HISTORY_DAYS,
            )
            or _RUNTIME_RECORDER_HISTORY_DAYS
        )
        valid_days = int(_as_float(attrs.get("recorder_history_valid_days"), 0) or 0)
        rejected_days = int(_as_float(attrs.get("recorder_history_rejected_days"), 0) or 0)
        skipped_away_days = attrs.get("recorder_history_skipped_away_days", [])
        if not isinstance(skipped_away_days, list):
            skipped_away_days = []
        if lookback_days <= 0:
            return 0
        observed_days = valid_days + rejected_days + len(skipped_away_days)
        return int(max(0, min(100, round(observed_days / lookback_days * 100))))

    @staticmethod
    def _history_attrs(attrs: dict[str, Any], percent: int) -> dict[str, Any]:
        status = str(attrs.get("recorder_history_status", "warming"))
        valid_days = int(_as_float(attrs.get("recorder_history_valid_days"), 0) or 0)
        lookback_days = int(
            _as_float(
                attrs.get("recorder_history_lookback_days"),
                _RUNTIME_RECORDER_HISTORY_DAYS,
            )
            or _RUNTIME_RECORDER_HISTORY_DAYS
        )
        accepted_days = attrs.get("recorder_history_daily_averages", [])
        rejected_days = attrs.get("recorder_history_rejected_daily_averages", [])
        skipped_away_days = attrs.get("recorder_history_skipped_away_days", [])
        if not isinstance(accepted_days, list):
            accepted_days = []
        if not isinstance(rejected_days, list):
            rejected_days = []
        if not isinstance(skipped_away_days, list):
            skipped_away_days = []
        observed_days = min(
            lookback_days,
            valid_days + len(rejected_days) + len(skipped_away_days),
        )

        if percent >= 100:
            completeness = "complete"
        elif status == "unavailable":
            completeness = "unavailable"
        elif valid_days <= 0:
            completeness = "warming"
        else:
            completeness = "building"

        return {
            "status": completeness,
            "recorder_history_status": status,
            "observed_history_days": observed_days,
            "model_history_days": valid_days,
            "lookback_days": lookback_days,
            "missing_history_days": max(0, lookback_days - observed_days),
            "rejected_days": attrs.get("recorder_history_rejected_days"),
            "skipped_away_days": len(skipped_away_days),
            "accepted_history_days": accepted_days,
            "rejected_history_days": rejected_days,
            "skipped_away_history_days": skipped_away_days,
            "source_entity": attrs.get("recorder_history_source_entity"),
            "last_refresh": attrs.get("recorder_history_last_refresh"),
            "age_minutes": attrs.get("recorder_history_age_minutes"),
            "history_window_hours": attrs.get("recorder_history_window_hours"),
            "profile_buckets": attrs.get("recorder_history_profile_buckets"),
            "history_demand_w": attrs.get("recorder_history_demand_w"),
            "history_energy_kwh": attrs.get("recorder_history_energy_kwh"),
            "recorder_retention_days": _RUNTIME_RECORDER_RETENTION_DAYS,
            "reason": attrs.get("recorder_history_reason"),
            "basis": "observed_days_in_30_day_recorder_history",
            "note": (
                "The latest 14 accepted occupied days receive the strongest weighting; older days provide "
                "lighter fallback coverage. Away and filtered days count as observed history but are not "
                "used in the demand average. Missing source data reduces completeness as it moves through "
                "the 30-day window."
            ),
        }


class AeccBatteryStatusSensor(CoordinatorEntity[AeccBatteryCoordinator], SensorEntity):
    """Battery status derived from live power flow.

    The raw battery status field can report Idle even when the unit is clearly
    charging or discharging. This sensor prioritises measured power values.
    """

    _attr_has_entity_name = True
    _attr_name = "Battery Status"
    _attr_icon = "mdi:battery-heart-variant"

    def __init__(self, coordinator: AeccBatteryCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._config_entry = config_entry
        self._attr_unique_id = f"{config_entry.entry_id}_battery_status"
        self._last_status: str = "Idle"

    @property
    def device_info(self) -> DeviceInfo:
        return self.coordinator.device_info

    @property
    def native_value(self) -> str:
        def _as_float(value, default=0.0):
            try:
                if value is None:
                    return default
                return float(value)
            except (TypeError, ValueError):
                return default

        threshold_w = 20.0

        ac_charge = _as_float(self.coordinator.get_value("ac_charging_power"))
        battery_charge = _as_float(self.coordinator.get_value("battery_charging_power"))
        pv_charge = _as_float(self.coordinator.get_value("pv_charging_power"))
        discharge = _as_float(self.coordinator.get_value("battery_discharging_power"))
        total_output = _as_float(self.coordinator.get_value("total_battery_output_power"))

        # Fallback for combined master/slave output summary field.
        if total_output <= threshold_w:
            try:
                summary = getattr(self.coordinator, "summary", None)
                if isinstance(summary, dict):
                    total_output = _as_float(summary.get("TotalBatteryOutputPower"))
            except Exception:
                pass

        # If PV charging is not exposed separately, use total PV as a weak
        # charging signal only when there is no battery output.
        if pv_charge <= threshold_w:
            try:
                pv_total = _as_float(self.coordinator.get_value("pv_power"))
                if pv_total > threshold_w and total_output <= threshold_w and discharge <= threshold_w:
                    pv_charge = pv_total
            except Exception:
                pass

        if ac_charge > threshold_w or battery_charge > threshold_w or pv_charge > threshold_w:
            status = "Charging"
        elif total_output > threshold_w or discharge > threshold_w:
            status = "Discharging"
        else:
            status = "Idle"

        self._last_status = status
        return status


class AeccConnectionStatusSensor(
    AeccRecorderLeanMixin,
    CoordinatorEntity[AeccBatteryCoordinator],
    SensorEntity,
):
    """Human-readable integration connection status."""

    _attr_has_entity_name = True
    _attr_name = "Connection Status"
    _attr_icon = "mdi:lan-connect"

    def __init__(self, coordinator: AeccBatteryCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._config_entry = config_entry
        self._attr_unique_id = f"{config_entry.entry_id}_connection_status"

    @property
    def device_info(self) -> DeviceInfo:
        return self.coordinator.device_info

    @property
    def native_value(self) -> str:
        if self.coordinator.last_update_success:
            return "Online"
        if self.coordinator.last_successful_update is not None:
            return "Using last good data"
        return "Offline"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        latest_write = self.coordinator.latest_write or {}
        return {
            "host": self.coordinator.client.host,
            "port": self.coordinator.client.port,
            "poll_interval_seconds": (
                int(self.coordinator.update_interval.total_seconds())
                if self.coordinator.update_interval is not None
                else None
            ),
            "last_successful_update": (
                self.coordinator.last_successful_update.isoformat()
                if self.coordinator.last_successful_update is not None
                else None
            ),
            "last_failed_update": (
                self.coordinator.last_failed_update.isoformat()
                if self.coordinator.last_failed_update is not None
                else None
            ),
            "consecutive_failures": self.coordinator._consecutive_failures,
            "last_failure_reason": self.coordinator.last_failure_reason,
            "last_command": latest_write.get("operation"),
            "last_command_at": latest_write.get("timestamp"),
            "last_command_acknowledged": latest_write.get("response_received"),
        }


class AeccConsecutiveFailuresSensor(
    AeccRecorderLeanMixin,
    CoordinatorEntity[AeccBatteryCoordinator],
    SensorEntity,
):
    """Number of consecutive failed local polls."""

    _attr_has_entity_name = True
    _attr_name = "Consecutive Poll Failures"
    _attr_icon = "mdi:counter"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: AeccBatteryCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._config_entry = config_entry
        self._attr_unique_id = f"{config_entry.entry_id}_consecutive_poll_failures"

    @property
    def device_info(self) -> DeviceInfo:
        return self.coordinator.device_info

    @property
    def native_value(self) -> int:
        return self.coordinator._consecutive_failures

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "last_failure_reason": self.coordinator.last_failure_reason,
            "last_failed_update": (
                self.coordinator.last_failed_update.isoformat()
                if self.coordinator.last_failed_update is not None
                else None
            ),
        }


class AeccLastCommandResultSensor(
    AeccRecorderLeanMixin,
    CoordinatorEntity[AeccBatteryCoordinator],
    SensorEntity,
):
    """Result of the last control command sent to the battery."""

    _attr_has_entity_name = True
    _attr_name = "Last Command Result"
    _attr_icon = "mdi:clipboard-check-outline"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: AeccBatteryCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._config_entry = config_entry
        self._attr_unique_id = f"{config_entry.entry_id}_last_command_result"

    @property
    def device_info(self) -> DeviceInfo:
        return self.coordinator.device_info

    @property
    def native_value(self) -> str:
        latest = self.coordinator.latest_write
        if latest is None:
            return "No commands sent"
        result = latest.get("result")
        if result == "skipped_duplicate":
            return "Skipped duplicate"
        if result == "verify_mismatch":
            return "Verify mismatch"
        if result == "no_response":
            return "No response"
        if not latest.get("response_received"):
            return "No response"
        verify = latest.get("verify_result")
        if not verify:
            return "Acknowledged"
        mismatches = [item for item in verify if item.get("match") is False]
        if mismatches:
            return "Verify mismatch"
        return "Verified"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        latest = self.coordinator.latest_write
        if latest is None:
            return {}
        return dict(latest)


class AeccRuntimeAtCurrentHouseDemandSensor(
    AeccRecorderLeanMixin,
    CoordinatorEntity[AeccBatteryCoordinator],
    SensorEntity,
):
    """Estimated runtime until reserve using recent house-demand history."""

    _attr_has_entity_name = True
    _attr_name = "Runtime Left"
    _attr_icon = "mdi:battery-clock"

    def __init__(self, coordinator: AeccBatteryCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._config_entry = config_entry
        self._attr_unique_id = f"{config_entry.entry_id}_runtime_at_current_house_demand"
        self._last_attributes: dict[str, Any] = {}
        self._demand_history: deque[tuple[datetime, float]] = deque(maxlen=5000)
        self._recorder_average_demand_w: float | None = None
        self._recorder_demand_profile: list[dict[str, Any]] = []
        self._recorder_recent_morning_days: list[dict[str, Any]] = []
        self._recorder_profile_start: datetime | None = None
        self._recorder_history_attrs: dict[str, Any] = {
            "recorder_history_status": "warming",
            "recorder_history_lookback_days": _RUNTIME_RECORDER_HISTORY_DAYS,
            "recorder_retention_days": _RUNTIME_RECORDER_RETENTION_DAYS,
            "recorder_history_window_hours": round(_RUNTIME_PROFILE_HORIZON.total_seconds() / 3600, 1),
        }
        self._last_recorder_refresh: datetime | None = None
        self._recorder_refresh_in_progress = False
        self._last_runtime_demand_w: float | None = None

    @property
    def device_info(self) -> DeviceInfo:
        return self.coordinator.device_info

    @property
    def native_value(self) -> str:
        self._record_house_demand_sample()
        state, attrs = self._calculate_runtime()
        self._last_attributes = attrs
        return state

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return dict(self._last_attributes)

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success

    @callback
    def _handle_coordinator_update(self) -> None:
        self._record_house_demand_sample()
        self.async_write_ha_state()

    def _record_house_demand_sample(self) -> None:
        now = datetime.now(UTC)
        if self._solar_active_now():
            self._prune_demand_history(now)
            return

        house_demand_w, _attrs = _estimate_house_demand_w(self.hass, self.coordinator)
        if house_demand_w < 0:
            return

        if self._demand_history:
            last_time, last_value = self._demand_history[-1]
            if (now - last_time).total_seconds() < 30 and abs(last_value - house_demand_w) < 25:
                return

        self._demand_history.append((now, house_demand_w))
        self._prune_demand_history(now)

    def _prune_demand_history(self, now: datetime) -> None:
        cutoff = now - _RUNTIME_DEMAND_HISTORY_WINDOW
        while len(self._demand_history) > 1 and self._demand_history[1][0] < cutoff:
            self._demand_history.popleft()

    def _historical_average_demand_w(self, now: datetime, live_demand_w: float) -> tuple[float, dict[str, Any]]:
        self._schedule_recorder_history_refresh(now)
        self._prune_demand_history(now)
        samples = list(self._demand_history)
        if not samples:
            return self._recorder_or_fallback_demand_w(
                now,
                live_demand_w,
                {
                    "demand_basis": "live",
                    "history_sample_count": 0,
                    "history_duration_minutes": 0,
                },
            )

        cutoff = now - _RUNTIME_DEMAND_HISTORY_WINDOW
        if samples[0][0] > cutoff:
            effective_samples = samples
        else:
            effective_samples = [(cutoff, samples[0][1]), *samples[1:]]

        if effective_samples[-1][0] < now:
            effective_samples.append((now, live_demand_w))

        duration_seconds = (effective_samples[-1][0] - effective_samples[0][0]).total_seconds()
        if duration_seconds < _RUNTIME_DEMAND_MIN_HISTORY.total_seconds():
            return self._recorder_or_fallback_demand_w(
                now,
                live_demand_w,
                {
                    "demand_basis": "live_until_history_warms",
                    "history_sample_count": len(samples),
                    "history_duration_minutes": round(duration_seconds / 60, 1),
                    "minimum_history_minutes": round(_RUNTIME_DEMAND_MIN_HISTORY.total_seconds() / 60, 1),
                },
            )

        watt_seconds = 0.0
        for index in range(1, len(effective_samples)):
            previous_time, previous_watts = effective_samples[index - 1]
            current_time, _current_watts = effective_samples[index]
            interval_seconds = max(0.0, (current_time - previous_time).total_seconds())
            watt_seconds += previous_watts * interval_seconds

        average_w = watt_seconds / duration_seconds if duration_seconds > 0 else live_demand_w
        return self._recorder_or_fallback_demand_w(
            now,
            average_w,
            {
                "demand_basis": "rolling_energy_history",
                "history_window_hours": round(_RUNTIME_DEMAND_HISTORY_WINDOW.total_seconds() / 3600, 1),
                "history_sample_count": len(samples),
                "history_duration_minutes": round(duration_seconds / 60, 1),
                "history_energy_kwh": round(watt_seconds / 3_600_000, 3),
            },
        )

    def _recorder_or_fallback_demand_w(
        self,
        now: datetime,
        fallback_demand_w: float,
        fallback_attrs: dict[str, Any],
    ) -> tuple[float, dict[str, Any]]:
        solar_active = self._solar_active_now()
        attrs = {
            **fallback_attrs,
            **self._current_recorder_history_attrs(now),
            "runtime_assumption": "no_solar_generation",
            "solar_active_now": solar_active,
            "solar_active_threshold_w": _RUNTIME_SOLAR_ACTIVE_THRESHOLD_W,
        }
        if self._recorder_average_demand_w is None:
            if solar_active:
                if self._last_runtime_demand_w is None:
                    self._last_runtime_demand_w = fallback_demand_w
                    attrs["demand_basis"] = f"{fallback_attrs.get('demand_basis', 'live')}_initial_solar_fallback"
                else:
                    attrs["demand_basis"] = "held_no_solar_runtime_baseline"
                attrs["held_runtime_demand_w"] = round(self._last_runtime_demand_w, 1)
                return self._last_runtime_demand_w, attrs

            self._last_runtime_demand_w = fallback_demand_w
            return fallback_demand_w, attrs

        attrs["rolling_demand_w"] = round(fallback_demand_w, 1)
        attrs["rolling_demand_basis"] = fallback_attrs.get("demand_basis")
        attrs["demand_basis"] = "same_time_previous_days"
        self._last_runtime_demand_w = self._recorder_average_demand_w
        return self._recorder_average_demand_w, attrs

    def _solar_active_now(self) -> bool:
        values = (
            _as_float(self.coordinator.get_value("pv_power"), 0.0) or 0.0,
            _as_float(self.coordinator.get_value("pv_charging_power"), 0.0) or 0.0,
        )
        return max(values) > _RUNTIME_SOLAR_ACTIVE_THRESHOLD_W

    def _current_recorder_history_attrs(self, now: datetime) -> dict[str, Any]:
        attrs = dict(self._recorder_history_attrs)
        occupancy_confirmed = bool(
            self._config_entry.options.get(CONF_DEPENDENCY_HOME_OCCUPANCY, False)
        )
        presence_status = _presence_tracking_status(self.hass, occupancy_confirmed)
        attrs["recorder_history_away_detection_status"] = presence_status["status"]
        attrs["recorder_history_presence_total_people"] = presence_status["total_people"]
        attrs["recorder_history_presence_tracked_people"] = presence_status["tracked_people"]
        if self._last_recorder_refresh is not None:
            attrs["recorder_history_age_minutes"] = round(
                (now - self._last_recorder_refresh).total_seconds() / 60,
                1,
            )
        if self._recorder_refresh_in_progress:
            attrs["recorder_history_status"] = "refreshing"
        self.coordinator.set_smart_history_status(attrs)
        return attrs

    def _schedule_recorder_history_refresh(self, now: datetime) -> None:
        if self._recorder_refresh_in_progress:
            return
        if (
            self._last_recorder_refresh is not None
            and now - self._last_recorder_refresh < _RUNTIME_RECORDER_REFRESH_INTERVAL
        ):
            return
        self._recorder_refresh_in_progress = True
        self.hass.async_create_task(self._async_refresh_recorder_history(now))

    async def _async_refresh_recorder_history(self, now: datetime) -> None:
        entity_ids = self._estimated_house_demand_entity_ids()
        energy_entity_ids = self._house_demand_energy_entity_ids()
        entity_id = entity_ids[0]
        try:
            from homeassistant.components.recorder import get_instance
            from homeassistant.components.recorder.history import state_changes_during_period

            recorder = get_instance(self.hass)
            daily_results: list[dict[str, Any]] = []
            skipped_away_days: list[dict[str, Any]] = []
            local_now = as_local(now)
            self._recorder_profile_start = now

            # Each window is a complete rolling 24-hour period ending at the
            # current time of day. Start with the immediately preceding period
            # so SMART History gains one complete day per day retained.
            for days_ago in range(1, _RUNTIME_RECORDER_HISTORY_DAYS + 1):
                window_start_local = local_now - timedelta(days=days_ago)
                window_end_local = window_start_local + _RUNTIME_PROFILE_HORIZON
                start = window_start_local.astimezone(UTC)
                end = window_end_local.astimezone(UTC)
                away_ratio, occupancy_entity_id = await self._async_away_ratio_for_window(
                    recorder,
                    state_changes_during_period,
                    start,
                    end,
                )
                if away_ratio is not None and away_ratio >= 0.5:
                    skipped_away_days.append(
                        {
                            "days_ago": days_ago,
                            "away_ratio": round(away_ratio, 3),
                            "occupancy_entity": occupancy_entity_id,
                            "reason": "house_empty_for_most_of_window",
                        }
                    )
                    continue

                result = None
                history_source = "house_demand_energy"
                history_entity_id = energy_entity_ids[0]
                for candidate_entity_id in energy_entity_ids:
                    history = await recorder.async_add_executor_job(
                        state_changes_during_period,
                        self.hass,
                        start,
                        end,
                        candidate_entity_id,
                        True,
                        False,
                        None,
                        True,
                    )
                    candidate_result = self._demand_profile_from_energy_history(
                        history.get(candidate_entity_id, []),
                        start,
                        end,
                    )
                    if candidate_result is None:
                        continue
                    result = candidate_result
                    history_entity_id = candidate_entity_id
                    history_source = (
                        "house_demand_energy"
                        if candidate_entity_id == energy_entity_ids[0]
                        else "legacy_house_demand_energy"
                    )
                    break
                if result is None:
                    history_source = "estimated_house_demand"
                    history_entity_id = entity_id
                    for candidate_entity_id in entity_ids:
                        history = await recorder.async_add_executor_job(
                            state_changes_during_period,
                            self.hass,
                            start,
                            end,
                            candidate_entity_id,
                            True,
                            False,
                            None,
                            True,
                        )
                        candidate_result = self._demand_profile_from_history(
                            history.get(candidate_entity_id, []),
                            start,
                            end,
                        )
                        if candidate_result is None:
                            continue
                        result = candidate_result
                        history_entity_id = candidate_entity_id
                        history_source = (
                            "estimated_house_demand"
                            if candidate_entity_id == entity_id
                            else "legacy_estimated_house_demand"
                        )
                        break
                if result is None:
                    result = await self._async_raw_power_flow_history(recorder, state_changes_during_period, start, end)
                    history_source = "raw_power_flow"
                    history_entity_id = "raw_power_flow"
                if result is None:
                    continue

                profile_buckets, duration_seconds, watt_seconds = result
                if duration_seconds < _RUNTIME_DEMAND_MIN_HISTORY.total_seconds():
                    continue

                average_w = watt_seconds / duration_seconds
                daily_results.append(
                    {
                        "days_ago": days_ago,
                        "profile_buckets": profile_buckets,
                        "duration_seconds": duration_seconds,
                        "watt_seconds": watt_seconds,
                        "average_w": round(average_w, 1),
                        "energy_kwh": round(watt_seconds / 3_600_000, 3),
                        "source": history_source,
                        "source_entity": history_entity_id,
                    }
                )

            refreshed_at = datetime.now(UTC)
            self._last_recorder_refresh = refreshed_at
            daily_averages, rejected_daily_averages = self._filter_runtime_history_days(daily_results)
            self._apply_history_day_weights(daily_averages, local_now)
            profile_totals: dict[int, dict[str, float]] = {}
            total_duration_seconds = 0.0
            total_watt_seconds = 0.0
            total_history_weight = 0.0
            for day in daily_averages:
                history_weight = max(0.0, float(day.get("history_weight", 1.0)))
                total_history_weight += history_weight
                total_duration_seconds += float(day["duration_seconds"]) * history_weight
                total_watt_seconds += float(day["watt_seconds"]) * history_weight
                for bucket_index, bucket in day["profile_buckets"].items():
                    profile_bucket = profile_totals.setdefault(
                        bucket_index,
                        {"duration_seconds": 0.0, "watt_seconds": 0.0},
                    )
                    profile_bucket["duration_seconds"] += bucket["duration_seconds"] * history_weight
                    profile_bucket["watt_seconds"] += bucket["watt_seconds"] * history_weight

            if total_duration_seconds <= 0:
                self._recorder_average_demand_w = None
                self._recorder_demand_profile = []
                self._recorder_recent_morning_days = []
                self._recorder_history_attrs = {
                    "recorder_history_status": "warming",
                    "recorder_history_source_entity": entity_id,
                    "recorder_history_source_entities": entity_ids,
                    "recorder_history_energy_source_entities": energy_entity_ids,
                    "recorder_history_lookback_days": _RUNTIME_RECORDER_HISTORY_DAYS,
                    "recorder_retention_days": _RUNTIME_RECORDER_RETENTION_DAYS,
                    "recorder_history_window_hours": round(_RUNTIME_PROFILE_HORIZON.total_seconds() / 3600, 1),
                    "recorder_history_valid_days": 0,
                    "recorder_history_rejected_days": len(rejected_daily_averages),
                    "recorder_history_skipped_away_days": skipped_away_days,
                    "recorder_history_rejected_daily_averages": rejected_daily_averages,
                    "recorder_history_last_refresh": refreshed_at.isoformat(),
                    "recorder_history_profile_start": now.isoformat(),
                    "recorder_history_reason": "No plausible forward house-demand history is available yet",
                }
            else:
                average_w = total_watt_seconds / total_duration_seconds
                average_window_energy_kwh = average_w * 24 / 1000
                profile_floor_applied = False
                profile_floor_scale = 1.0
                profile_floor_kwh: float | None = None
                house_empty, _occupants = self._house_empty_state()
                if house_empty is False and 0 < average_window_energy_kwh < _OCCUPIED_DAILY_DEMAND_FLOOR_KWH:
                    profile_floor_kwh = _OCCUPIED_DAILY_DEMAND_FLOOR_KWH
                    profile_floor_scale = profile_floor_kwh / average_window_energy_kwh
                    for bucket in profile_totals.values():
                        bucket["watt_seconds"] *= profile_floor_scale
                    total_watt_seconds *= profile_floor_scale
                    average_w *= profile_floor_scale
                    average_window_energy_kwh = profile_floor_kwh
                    profile_floor_applied = True

                demand_profile = self._profile_from_bucket_totals(profile_totals)
                self._recorder_average_demand_w = average_w
                self._recorder_demand_profile = demand_profile
                self._recorder_recent_morning_days = self._recent_runtime_days(daily_averages)
                self._recorder_history_attrs = {
                    "recorder_history_status": "ready",
                    "recorder_history_source_entity": entity_id,
                    "recorder_history_source_entities": entity_ids,
                    "recorder_history_energy_source_entities": energy_entity_ids,
                    "recorder_history_lookback_days": _RUNTIME_RECORDER_HISTORY_DAYS,
                    "recorder_retention_days": _RUNTIME_RECORDER_RETENTION_DAYS,
                    "recorder_history_window_hours": round(_RUNTIME_PROFILE_HORIZON.total_seconds() / 3600, 1),
                    "recorder_history_interval_minutes": round(_RUNTIME_PROFILE_INTERVAL.total_seconds() / 60, 1),
                    "recorder_history_valid_days": len(daily_averages),
                    "recorder_history_weighting": (
                        "latest_7_occupied_days_prioritised_with_light_30_day_fallback"
                    ),
                    "recorder_history_uses_complete_rolling_days": True,
                    "recorder_history_primary_occupied_days": (
                        _RUNTIME_RECORDER_PRIMARY_OCCUPIED_DAYS
                    ),
                    "recorder_history_older_day_weight_factor": (
                        _RUNTIME_RECORDER_OLDER_DAY_WEIGHT_FACTOR
                    ),
                    "recorder_history_recency_decay": _RUNTIME_RECORDER_RECENCY_DECAY,
                    "recorder_history_min_day_weight": _RUNTIME_RECORDER_MIN_DAY_WEIGHT,
                    "recorder_history_same_weekday_boost": _RUNTIME_RECORDER_SAME_WEEKDAY_BOOST,
                    "recorder_history_total_weight": round(total_history_weight, 3),
                    "recorder_history_rejected_days": len(rejected_daily_averages),
                    "recorder_history_skipped_away_days": skipped_away_days,
                    "recorder_history_demand_w": round(average_w, 1),
                    "recorder_history_energy_kwh": round(average_window_energy_kwh, 3),
                    "recorder_history_floor_applied": profile_floor_applied,
                    "recorder_history_floor_kwh": (
                        round(profile_floor_kwh, 3) if profile_floor_kwh is not None else None
                    ),
                    "recorder_history_floor_scale": round(profile_floor_scale, 3),
                    "recorder_history_floor_reason": (
                        "occupied_house_profile_below_daily_floor_after_low_usage_period"
                        if profile_floor_applied
                        else None
                    ),
                    "recorder_history_profile_buckets": len(demand_profile),
                    "recorder_history_recent_morning_days": len(self._recorder_recent_morning_days),
                    "recorder_history_last_refresh": refreshed_at.isoformat(),
                    "recorder_history_profile_start": now.isoformat(),
                    "recorder_history_daily_averages": self._summarise_runtime_days(daily_averages),
                    "recorder_history_rejected_daily_averages": rejected_daily_averages,
                    "recorder_history_note": "Runtime projects through a 24-hour house-demand profile and assumes no new solar generation.",
                }
        except Exception as exc:  # pragma: no cover - depends on recorder availability.
            self._last_recorder_refresh = datetime.now(UTC)
            _LOGGER.debug("Could not refresh runtime recorder history for %s: %s", entity_id, exc)
            if self._recorder_average_demand_w is None:
                self._recorder_history_attrs = {
                    "recorder_history_status": "unavailable",
                    "recorder_history_source_entity": entity_id,
                    "recorder_history_source_entities": entity_ids,
                    "recorder_history_energy_source_entities": energy_entity_ids,
                    "recorder_history_lookback_days": _RUNTIME_RECORDER_HISTORY_DAYS,
                    "recorder_retention_days": _RUNTIME_RECORDER_RETENTION_DAYS,
                    "recorder_history_window_hours": round(_RUNTIME_PROFILE_HORIZON.total_seconds() / 3600, 1),
                    "recorder_history_skipped_away_days": [],
                    "recorder_history_reason": str(exc),
                }
        finally:
            self._recorder_refresh_in_progress = False
            self.coordinator.set_smart_history_status(
                self._current_recorder_history_attrs(datetime.now(UTC))
            )
            try:
                self.async_write_ha_state()
            except RuntimeError:
                pass

    @staticmethod
    def _apply_history_day_weights(
        daily_results: list[dict[str, Any]],
        target_local: datetime,
    ) -> None:
        """Weight accepted occupied days by recency rank rather than calendar gaps."""
        ordered_days = sorted(
            daily_results,
            key=lambda day: int(day.get("days_ago", 9999)),
        )
        for occupied_rank, day in enumerate(ordered_days, start=1):
            days_ago = int(day.get("days_ago", occupied_rank))
            window_start_local = target_local - timedelta(days=days_ago)
            weight, reasons = AeccRuntimeAtCurrentHouseDemandSensor._history_day_weight(
                occupied_rank,
                window_start_local,
                target_local,
            )
            day["history_weight"] = weight
            day["history_weight_reasons"] = reasons
            day["occupied_history_rank"] = occupied_rank

    @staticmethod
    def _history_day_weight(
        occupied_rank: int,
        window_start_local: datetime,
        target_local: datetime,
    ) -> tuple[float, list[str]]:
        days_back = max(0, occupied_rank - 1)
        weight = max(
            _RUNTIME_RECORDER_MIN_DAY_WEIGHT,
            _RUNTIME_RECORDER_RECENCY_DECAY**days_back,
        )
        reasons = [
            "occupied_day_recency_weighted",
            f"occupied_history_rank_{occupied_rank}",
        ]
        if occupied_rank <= _RUNTIME_RECORDER_PRIMARY_OCCUPIED_DAYS:
            reasons.append("primary_recent_occupied_history")
        else:
            weight *= _RUNTIME_RECORDER_OLDER_DAY_WEIGHT_FACTOR
            reasons.append("older_history_fallback")
        if window_start_local.weekday() == target_local.weekday():
            weight *= _RUNTIME_RECORDER_SAME_WEEKDAY_BOOST
            reasons.append("same_weekday_boost")
        return round(weight, 3), reasons

    @staticmethod
    def _filter_runtime_history_days(
        daily_results: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        if not daily_results:
            return [], []

        average_values = [float(day["average_w"]) for day in daily_results if float(day["average_w"]) > 0]
        if not average_values:
            return [], [
                {
                    "days_ago": day["days_ago"],
                    "average_w": day["average_w"],
                    "energy_kwh": day["energy_kwh"],
                    "source": day["source"],
                    "source_entity": day.get("source_entity"),
                    "reason": "zero_or_missing_average",
                }
                for day in daily_results
            ]

        median_average_w = median(average_values)
        minimum_average_w = max(
            _RUNTIME_MIN_VALID_DAILY_AVERAGE_W,
            median_average_w * _RUNTIME_MIN_VALID_DAY_MEDIAN_FACTOR,
        )
        selected: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        for day in daily_results:
            average_w = float(day["average_w"])
            summary = {
                "days_ago": day["days_ago"],
                "average_w": day["average_w"],
                "energy_kwh": day["energy_kwh"],
                "source": day["source"],
                "source_entity": day.get("source_entity"),
                "history_weight": day.get("history_weight"),
                "history_weight_reasons": day.get("history_weight_reasons"),
            }
            if average_w < minimum_average_w:
                rejected.append(
                    {
                        **summary,
                        "reason": "implausibly_low_average",
                        "minimum_average_w": round(minimum_average_w, 1),
                    }
                )
                continue
            selected.append(day)

        return selected, rejected

    @staticmethod
    def _summarise_runtime_days(daily_results: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {
                "days_ago": day["days_ago"],
                "average_w": day["average_w"],
                "energy_kwh": day["energy_kwh"],
                "source": day["source"],
                "source_entity": day.get("source_entity"),
                "history_weight": day.get("history_weight"),
                "history_weight_reasons": day.get("history_weight_reasons"),
                "occupied_history_rank": day.get("occupied_history_rank"),
            }
            for day in daily_results
        ]

    @staticmethod
    def _recent_runtime_days(daily_results: list[dict[str, Any]]) -> list[dict[str, Any]]:
        recent_days: list[dict[str, Any]] = []
        for day in sorted(daily_results, key=lambda item: int(item.get("days_ago", 9999))):
            if len(recent_days) >= _RUNTIME_RECENT_MORNING_DAYS:
                break
            recent_days.append(
                {
                    "days_ago": day.get("days_ago"),
                    "source": day.get("source"),
                    "source_entity": day.get("source_entity"),
                    "profile_buckets": day.get("profile_buckets", {}),
                }
            )
        return recent_days

    def _estimated_house_demand_entity_id(self) -> str:
        return self._estimated_house_demand_entity_ids()[0]

    def _estimated_house_demand_entity_ids(self) -> list[str]:
        registry = er.async_get(self.hass)
        current_entity_id = registry.async_get_entity_id(
            "sensor",
            DOMAIN,
            f"{self._config_entry.entry_id}_estimated_house_demand",
        )
        candidates = [
            current_entity_id,
            _ESTIMATED_HOUSE_DEMAND_ENTITY_FALLBACK,
        ]
        entity_ids: list[str] = []
        for candidate in candidates:
            if candidate and candidate not in entity_ids:
                entity_ids.append(candidate)
        return entity_ids or [_ESTIMATED_HOUSE_DEMAND_ENTITY_FALLBACK]

    def _house_demand_energy_entity_ids(self) -> list[str]:
        registry = er.async_get(self.hass)
        current_entity_id = registry.async_get_entity_id(
            "sensor",
            DOMAIN,
            f"{self._config_entry.entry_id}_house_demand_energy",
        )
        candidates = [
            current_entity_id,
            "sensor.aecc_battery_house_demand_energy",
        ]
        entity_ids: list[str] = []
        for candidate in candidates:
            if candidate and candidate not in entity_ids:
                entity_ids.append(candidate)
        return entity_ids or ["sensor.aecc_battery_house_demand_energy"]

    async def _async_away_ratio_for_window(
        self,
        recorder: Any,
        state_changes_during_period: Any,
        start: datetime,
        end: datetime,
    ) -> tuple[float | None, str]:
        occupancy_confirmed = bool(
            self._config_entry.options.get(CONF_DEPENDENCY_HOME_OCCUPANCY, False)
        )
        if not _presence_tracking_available(self.hass, occupancy_confirmed):
            return None, _HOUSE_OCCUPANCY_ENTITY
        try:
            history = await recorder.async_add_executor_job(
                state_changes_during_period,
                self.hass,
                start,
                end,
                _HOUSE_OCCUPANCY_ENTITY,
                True,
                False,
                None,
                True,
            )
        except Exception as exc:
            _LOGGER.debug(
                "Could not read home occupancy history for %s: %s",
                _HOUSE_OCCUPANCY_ENTITY,
                exc,
            )
            return None, _HOUSE_OCCUPANCY_ENTITY
        away_ratio = self._away_ratio_from_history(
            history.get(_HOUSE_OCCUPANCY_ENTITY, []),
            start,
            end,
        )
        if away_ratio is None or away_ratio < 0.5:
            return away_ratio, _HOUSE_OCCUPANCY_ENTITY

        # Confirm every person had live presence coverage during this historical
        # window so newly added tracking cannot reclassify older unconfigured
        # days (when zone.home was already "0") as empty-house days.
        for person in self.hass.states.async_all("person"):
            try:
                person_history = await recorder.async_add_executor_job(
                    state_changes_during_period,
                    self.hass,
                    start,
                    end,
                    person.entity_id,
                    True,
                    False,
                    None,
                    True,
                )
            except Exception as exc:
                _LOGGER.debug(
                    "Could not read person presence history for %s: %s",
                    person.entity_id,
                    exc,
                )
                return None, _HOUSE_OCCUPANCY_ENTITY
            valid_ratio = self._valid_presence_ratio_from_history(
                person_history.get(person.entity_id, []),
                start,
                end,
            )
            if valid_ratio is None or valid_ratio <= 0.5:
                return None, _HOUSE_OCCUPANCY_ENTITY

        return away_ratio, _HOUSE_OCCUPANCY_ENTITY

    @staticmethod
    def _away_ratio_from_history(states: list[Any], start: datetime, end: datetime) -> float | None:
        samples: list[tuple[datetime, str]] = []
        for state in states:
            if state.state in ("unknown", "unavailable"):
                continue
            sample_time = state.last_updated.astimezone(UTC)
            if sample_time < start:
                sample_time = start
            if sample_time > end:
                continue
            samples.append((sample_time, state.state))

        if not samples:
            return None

        samples.sort(key=lambda item: item[0])
        if samples[0][0] > start:
            samples.insert(0, (start, "unknown"))
        if samples[-1][0] < end:
            samples.append((end, samples[-1][1]))

        total_seconds = max(0.0, (end - start).total_seconds())
        if total_seconds <= 0:
            return None

        away_seconds = 0.0
        for index in range(len(samples) - 1):
            current_time, current_state = samples[index]
            next_time, _next_state = samples[index + 1]
            house_empty, _occupants = _house_empty_from_state(current_state)
            if house_empty:
                away_seconds += max(0.0, (next_time - current_time).total_seconds())

        return away_seconds / total_seconds

    @staticmethod
    def _valid_presence_ratio_from_history(
        states: list[Any],
        start: datetime,
        end: datetime,
    ) -> float | None:
        samples: list[tuple[datetime, str]] = []
        for state in states:
            sample_time = state.last_updated.astimezone(UTC)
            if sample_time < start:
                sample_time = start
            if sample_time > end:
                continue
            samples.append((sample_time, str(state.state)))

        if not samples:
            return None

        samples.sort(key=lambda item: item[0])
        if samples[0][0] > start:
            samples.insert(0, (start, "unknown"))
        if samples[-1][0] < end:
            samples.append((end, samples[-1][1]))

        total_seconds = max(0.0, (end - start).total_seconds())
        if total_seconds <= 0:
            return None

        valid_seconds = 0.0
        for index in range(len(samples) - 1):
            current_time, current_state = samples[index]
            next_time, _next_state = samples[index + 1]
            if current_state not in ("unknown", "unavailable"):
                valid_seconds += max(0.0, (next_time - current_time).total_seconds())

        return valid_seconds / total_seconds

    async def _async_raw_power_flow_history(
        self,
        recorder: Any,
        state_changes_during_period: Any,
        start: datetime,
        end: datetime,
    ) -> tuple[dict[int, dict[str, float]], float, float] | None:
        histories: dict[str, list[Any]] = {}
        for key, entity_id in self._raw_power_history_entity_ids().items():
            history = await recorder.async_add_executor_job(
                state_changes_during_period,
                self.hass,
                start,
                end,
                entity_id,
                False,
                False,
                None,
                True,
            )
            histories[key] = history.get(entity_id, [])

        return self._demand_profile_from_power_histories(histories, start, end)

    def _raw_power_history_entity_ids(self) -> dict[str, str]:
        return {
            "pv_power": self._history_entity_id("pv_power", _PV_POWER_ENTITY_FALLBACK),
            "pv_charging_power": self._history_entity_id("pv_charging_power", _PV_CHARGING_POWER_ENTITY_FALLBACK),
            "ac_charging_power": self._history_entity_id("ac_charging_power", _AC_CHARGING_POWER_ENTITY_FALLBACK),
            "total_charge_power": self._history_entity_id("total_charge_power", _TOTAL_CHARGE_POWER_ENTITY_FALLBACK),
            "battery_discharging_power": self._history_entity_id(
                "battery_discharging_power",
                _BATTERY_DISCHARGING_POWER_ENTITY_FALLBACK,
            ),
            "total_battery_output_power": self._history_entity_id(
                "total_battery_output_power",
                _TOTAL_BATTERY_OUTPUT_POWER_ENTITY_FALLBACK,
            ),
            "grid_power": self._history_entity_id("grid_power", _GRID_METER_POWER_ENTITY_FALLBACK),
        }

    def _history_entity_id(self, unique_key: str, fallback: str) -> str:
        registry = er.async_get(self.hass)
        entity_id = registry.async_get_entity_id(
            "sensor",
            DOMAIN,
            f"{self._config_entry.entry_id}_{unique_key}",
        )
        return entity_id or fallback

    @classmethod
    def _demand_profile_from_history(
        cls,
        states: list[Any],
        start: datetime,
        end: datetime,
    ) -> tuple[dict[int, dict[str, float]], float, float] | None:
        points: list[tuple[datetime, float]] = []
        for state in states:
            if state.state in ("unknown", "unavailable"):
                continue
            value = _as_float(state.state)
            if value is None or value < 0:
                continue
            points.append((state.last_updated.astimezone(UTC), value))

        if not points:
            return None

        points.sort(key=lambda item: item[0])
        coverage_grace = _RUNTIME_PROFILE_INTERVAL * 2
        if points[0][0] > start + coverage_grace or points[-1][0] < end - coverage_grace:
            return None

        starting_value: float | None = None
        effective_samples: list[tuple[datetime, float]] = []
        for sample_time, watts in points:
            if sample_time <= start:
                starting_value = watts
            elif sample_time < end:
                effective_samples.append((sample_time, watts))

        if starting_value is not None:
            effective_samples.insert(0, (start, starting_value))
        elif effective_samples:
            effective_samples.insert(0, (start, effective_samples[0][1]))
        else:
            return None

        if effective_samples[-1][0] < end:
            effective_samples.append((end, effective_samples[-1][1]))

        buckets = cls._empty_profile_buckets(start, end)
        for index in range(1, len(effective_samples)):
            previous_time, previous_watts = effective_samples[index - 1]
            current_time, _current_watts = effective_samples[index]
            cls._add_profile_segment(buckets, start, end, previous_time, current_time, previous_watts)

        return cls._profile_totals(buckets)

    @classmethod
    def _demand_profile_from_energy_history(
        cls,
        states: list[Any],
        start: datetime,
        end: datetime,
    ) -> tuple[dict[int, dict[str, float]], float, float] | None:
        """Build a demand profile from a cumulative kWh sensor."""
        points: list[tuple[datetime, float]] = []
        for state in states:
            if state.state in ("unknown", "unavailable"):
                continue
            value = _as_float(state.state)
            if value is None or value < 0:
                continue
            points.append((state.last_updated.astimezone(UTC), value))

        if len(points) < 2:
            return None

        points.sort(key=lambda item: item[0])
        coverage_grace = _RUNTIME_PROFILE_INTERVAL * 2
        if points[0][0] > start + coverage_grace or points[-1][0] < end - coverage_grace:
            return None

        baseline: tuple[datetime, float] | None = None
        effective_samples: list[tuple[datetime, float]] = []
        for sample_time, energy_kwh in points:
            if sample_time <= start:
                baseline = (start, energy_kwh)
            elif sample_time <= end:
                effective_samples.append((sample_time, energy_kwh))

        if baseline is None:
            if not effective_samples:
                return None
            first_time, first_energy_kwh = effective_samples.pop(0)
            baseline = (start, first_energy_kwh)
            if first_time > start + coverage_grace:
                return None

        effective_samples.insert(0, baseline)
        if len(effective_samples) < 2:
            return None

        buckets = cls._empty_profile_buckets(start, end)
        for index in range(1, len(effective_samples)):
            previous_time, previous_energy_kwh = effective_samples[index - 1]
            current_time, current_energy_kwh = effective_samples[index]
            interval_seconds = max(0.0, (current_time - previous_time).total_seconds())
            if interval_seconds <= 0:
                continue
            delta_kwh = current_energy_kwh - previous_energy_kwh
            if delta_kwh < 0:
                # A daily/resetting source rolled over inside the window.
                delta_kwh = current_energy_kwh
            average_w = max(0.0, delta_kwh) * 3_600_000 / interval_seconds
            cls._add_profile_segment(
                buckets,
                start,
                end,
                previous_time,
                current_time,
                average_w,
            )

        return cls._profile_totals(buckets)

    @staticmethod
    def _empty_profile_buckets(start: datetime, end: datetime) -> dict[int, dict[str, float]]:
        interval_seconds = _RUNTIME_PROFILE_INTERVAL.total_seconds()
        total_seconds = max(interval_seconds, (end - start).total_seconds())
        bucket_count = max(1, int((total_seconds + interval_seconds - 1) // interval_seconds))
        return {
            bucket_index: {"duration_seconds": 0.0, "watt_seconds": 0.0}
            for bucket_index in range(bucket_count)
        }

    @classmethod
    def _add_profile_segment(
        cls,
        buckets: dict[int, dict[str, float]],
        start: datetime,
        end: datetime,
        segment_start: datetime,
        segment_end: datetime,
        watts: float,
    ) -> None:
        current = max(start, segment_start)
        segment_end = min(end, segment_end)
        interval_seconds = _RUNTIME_PROFILE_INTERVAL.total_seconds()

        while current < segment_end:
            offset_seconds = max(0.0, (current - start).total_seconds())
            bucket_index = int(offset_seconds // interval_seconds)
            if bucket_index not in buckets:
                break

            bucket_end = min(
                segment_end,
                start + timedelta(seconds=(bucket_index + 1) * interval_seconds),
            )
            duration_seconds = max(0.0, (bucket_end - current).total_seconds())
            buckets[bucket_index]["duration_seconds"] += duration_seconds
            buckets[bucket_index]["watt_seconds"] += watts * duration_seconds
            current = bucket_end

    @staticmethod
    def _profile_totals(
        buckets: dict[int, dict[str, float]],
    ) -> tuple[dict[int, dict[str, float]], float, float] | None:
        active_buckets = {
            bucket_index: bucket
            for bucket_index, bucket in buckets.items()
            if bucket["duration_seconds"] > 0
        }
        total_duration_seconds = sum(bucket["duration_seconds"] for bucket in active_buckets.values())
        total_watt_seconds = sum(bucket["watt_seconds"] for bucket in active_buckets.values())
        if total_duration_seconds <= 0:
            return None
        return active_buckets, total_duration_seconds, total_watt_seconds

    @staticmethod
    def _profile_from_bucket_totals(profile_totals: dict[int, dict[str, float]]) -> list[dict[str, Any]]:
        interval_seconds = _RUNTIME_PROFILE_INTERVAL.total_seconds()
        profile: list[dict[str, Any]] = []
        for bucket_index, bucket in sorted(profile_totals.items()):
            duration_seconds = bucket["duration_seconds"]
            if duration_seconds <= 0:
                continue
            profile.append(
                {
                    "bucket": bucket_index,
                    "offset_minutes": round(bucket_index * interval_seconds / 60, 1),
                    "duration_minutes": round(interval_seconds / 60, 1),
                    "average_w": round(bucket["watt_seconds"] / duration_seconds, 1),
                    "sample_days": round(duration_seconds / interval_seconds, 1),
                }
            )
        return profile

    @staticmethod
    def _weighted_demand_from_history(
        states: list[Any],
        start: datetime,
        end: datetime,
    ) -> tuple[float, float] | None:
        points: list[tuple[datetime, float]] = []
        for state in states:
            if state.state in ("unknown", "unavailable"):
                continue
            value = _as_float(state.state)
            if value is None or value < 0:
                continue
            points.append((state.last_updated.astimezone(UTC), value))

        if not points:
            return None

        points.sort(key=lambda item: item[0])
        starting_value: float | None = None
        effective_samples: list[tuple[datetime, float]] = []
        for sample_time, watts in points:
            if sample_time <= start:
                starting_value = watts
            elif sample_time < end:
                effective_samples.append((sample_time, watts))

        if starting_value is not None:
            effective_samples.insert(0, (start, starting_value))
        elif effective_samples:
            effective_samples.insert(0, (start, effective_samples[0][1]))
        else:
            return None

        if effective_samples[-1][0] < end:
            effective_samples.append((end, effective_samples[-1][1]))

        duration_seconds = (effective_samples[-1][0] - effective_samples[0][0]).total_seconds()
        if duration_seconds <= 0:
            return None

        watt_seconds = 0.0
        for index in range(1, len(effective_samples)):
            previous_time, previous_watts = effective_samples[index - 1]
            current_time, _current_watts = effective_samples[index]
            interval_seconds = max(0.0, (current_time - previous_time).total_seconds())
            watt_seconds += previous_watts * interval_seconds

        return duration_seconds, watt_seconds

    @classmethod
    def _demand_profile_from_power_histories(
        cls,
        histories: dict[str, list[Any]],
        start: datetime,
        end: datetime,
    ) -> tuple[dict[int, dict[str, float]], float, float] | None:
        series = {
            key: cls._normalised_power_history(states, start, end, allow_negative=key == "grid_power")
            for key, states in histories.items()
        }
        if not any(series.values()):
            return None

        timeline = {start, end}
        interval_seconds = _RUNTIME_PROFILE_INTERVAL.total_seconds()
        bucket_count = len(cls._empty_profile_buckets(start, end))
        for bucket_index in range(1, bucket_count):
            timeline.add(start + timedelta(seconds=bucket_index * interval_seconds))
        for points in series.values():
            timeline.update(sample_time for sample_time, _watts in points if start <= sample_time <= end)
        ordered_times = sorted(timeline)
        if len(ordered_times) < 2:
            return None

        values = {key: 0.0 for key in histories}
        indexes = {key: 0 for key in histories}
        buckets = cls._empty_profile_buckets(start, end)

        for index in range(len(ordered_times) - 1):
            current_time = ordered_times[index]
            next_time = ordered_times[index + 1]
            for key, points in series.items():
                point_index = indexes[key]
                while point_index < len(points) and points[point_index][0] <= current_time:
                    values[key] = points[point_index][1]
                    point_index += 1
                indexes[key] = point_index

            cls._add_profile_segment(
                buckets,
                start,
                end,
                current_time,
                next_time,
                cls._demand_from_power_values(values),
            )

        return cls._profile_totals(buckets)

    @classmethod
    def _weighted_demand_from_power_histories(
        cls,
        histories: dict[str, list[Any]],
        start: datetime,
        end: datetime,
    ) -> tuple[float, float] | None:
        series = {
            key: cls._normalised_power_history(states, start, end, allow_negative=key == "grid_power")
            for key, states in histories.items()
        }
        if not any(series.values()):
            return None

        timeline = {start, end}
        for points in series.values():
            timeline.update(sample_time for sample_time, _watts in points if start <= sample_time <= end)
        ordered_times = sorted(timeline)
        if len(ordered_times) < 2:
            return None

        values = {key: 0.0 for key in histories}
        indexes = {key: 0 for key in histories}
        watt_seconds = 0.0

        for index in range(len(ordered_times) - 1):
            current_time = ordered_times[index]
            next_time = ordered_times[index + 1]
            for key, points in series.items():
                point_index = indexes[key]
                while point_index < len(points) and points[point_index][0] <= current_time:
                    values[key] = points[point_index][1]
                    point_index += 1
                indexes[key] = point_index

            interval_seconds = max(0.0, (next_time - current_time).total_seconds())
            watt_seconds += cls._demand_from_power_values(values) * interval_seconds

        duration_seconds = (ordered_times[-1] - ordered_times[0]).total_seconds()
        if duration_seconds <= 0:
            return None
        return duration_seconds, watt_seconds

    @staticmethod
    def _normalised_power_history(
        states: list[Any],
        start: datetime,
        end: datetime,
        *,
        allow_negative: bool = False,
    ) -> list[tuple[datetime, float]]:
        points: list[tuple[datetime, float]] = []
        starting_value: float | None = None
        for state in states:
            if state.state in ("unknown", "unavailable"):
                continue
            value = _as_float(state.state)
            if value is None:
                continue

            unit = (state.attributes.get("unit_of_measurement") or "").lower()
            if unit == "kw":
                value *= 1000

            if not allow_negative:
                value = max(0.0, value)
            sample_time = state.last_updated.astimezone(UTC)
            if sample_time <= start:
                starting_value = value
            elif sample_time < end:
                points.append((sample_time, value))

        if starting_value is not None:
            points.insert(0, (start, starting_value))
        elif points:
            points.insert(0, (start, points[0][1]))

        if points and points[-1][0] < end:
            points.append((end, points[-1][1]))

        return sorted(points, key=lambda item: item[0])

    @staticmethod
    def _demand_from_power_values(values: dict[str, float]) -> float:
        total_charge_w = values.get("total_charge_power", 0.0)
        pv_charging_w = values.get("pv_charging_power", 0.0)
        ac_charging_w = values.get("ac_charging_power", 0.0)
        if total_charge_w > 0:
            charge_w = total_charge_w
        elif pv_charging_w > 0 or ac_charging_w > 0:
            charge_w = pv_charging_w + ac_charging_w
        else:
            charge_w = 0.0

        discharge_w = max(
            values.get("total_battery_output_power", 0.0),
            values.get("battery_discharging_power", 0.0),
        )
        grid_power = values.get("grid_power")
        if grid_power is not None:
            grid_import_w = max(0.0, grid_power)
            grid_export_w = max(0.0, -grid_power)
        else:
            grid_import_w = values.get("grid_import", 0.0)
            grid_export_w = values.get("grid_export", 0.0)

        raw_demand_w = (
            values.get("pv_power", 0.0)
            + grid_import_w
            + discharge_w
            - charge_w
            - grid_export_w
        )
        return max(0.0, raw_demand_w)

    def _runtime_from_demand_profile(
        self,
        usable_energy_kwh: float,
        fallback_demand_w: float,
    ) -> tuple[timedelta, dict[str, Any]] | None:
        if not self._recorder_demand_profile:
            return None

        interval_seconds = _RUNTIME_PROFILE_INTERVAL.total_seconds()
        profile_by_bucket = {
            int(entry["bucket"]): float(entry["average_w"])
            for entry in self._recorder_demand_profile
        }
        bucket_count = max(
            1,
            int(_RUNTIME_PROFILE_HORIZON.total_seconds() // interval_seconds),
            max(profile_by_bucket, default=0) + 1,
        )
        default_demand_w = fallback_demand_w
        if default_demand_w <= 20 and self._recorder_average_demand_w is not None:
            default_demand_w = self._recorder_average_demand_w
        if default_demand_w <= 20:
            return None

        first_cycle_energy_kwh = 0.0
        for bucket_index in range(bucket_count):
            demand_w = max(profile_by_bucket.get(bucket_index, default_demand_w), default_demand_w)
            first_cycle_energy_kwh += max(0.0, demand_w) * interval_seconds / 3_600_000

        energy_remaining_kwh = usable_energy_kwh
        elapsed_seconds = 0.0
        fallback_bucket_count = 0
        profile_bucket_count = 0

        for cycle in range(_RUNTIME_PROFILE_MAX_CYCLES):
            for bucket_index in range(bucket_count):
                demand_w = profile_by_bucket.get(bucket_index)
                if demand_w is None:
                    demand_w = default_demand_w
                    fallback_bucket_count += 1
                else:
                    demand_w = max(demand_w, default_demand_w)
                    profile_bucket_count += 1

                if demand_w <= 20:
                    elapsed_seconds += interval_seconds
                    continue

                segment_kwh = demand_w * interval_seconds / 3_600_000
                if segment_kwh >= energy_remaining_kwh:
                    seconds_into_segment = energy_remaining_kwh * 3_600_000 / demand_w
                    runtime = timedelta(seconds=elapsed_seconds + seconds_into_segment)
                    return runtime, {
                        "demand_basis": "forward_time_of_day_history",
                        "runtime_projection_horizon_hours": round(_RUNTIME_PROFILE_HORIZON.total_seconds() / 3600, 1),
                        "runtime_projection_interval_minutes": round(interval_seconds / 60, 1),
                        "runtime_projection_profile_buckets": len(profile_by_bucket),
                        "runtime_projection_cycles_used": cycle + 1,
                        "runtime_projection_fallback_buckets_used": fallback_bucket_count,
                        "runtime_projection_profile_buckets_used": profile_bucket_count,
                        "runtime_projection_first_cycle_energy_kwh": round(first_cycle_energy_kwh, 3),
                        "runtime_projection_min_demand_floor_w": round(default_demand_w, 1),
                        "runtime_projection_average_demand_w": round(
                            first_cycle_energy_kwh * 3_600_000 / (bucket_count * interval_seconds),
                            1,
                        ),
                    }

                energy_remaining_kwh -= segment_kwh
                elapsed_seconds += interval_seconds

        return None

    def _calculate_runtime(self) -> tuple[str, dict[str, Any]]:
        now = datetime.now(UTC)
        soc = _as_float(self.coordinator.get_value("battery_soc"))
        capacity_kwh = _as_float(getattr(self.coordinator, "battery_capacity_kwh", 0.0), 0.0)
        reserve_soc = _as_float(getattr(self.coordinator, "_commanded_min_soc", 10), 10.0)
        live_house_demand_w, house_attrs = _estimate_house_demand_w(self.hass, self.coordinator)
        house_demand_w, demand_history_attrs = self._historical_average_demand_w(now, live_house_demand_w)

        attrs: dict[str, Any] = {
            "calculated_at": now.isoformat(),
            "battery_capacity_kwh": round(capacity_kwh, 3),
            "reserve_soc": reserve_soc,
            "estimated_house_demand_w": round(house_demand_w, 1),
            "live_house_demand_w": round(live_house_demand_w, 1),
            "house_demand": house_attrs,
            **demand_history_attrs,
        }

        if soc is None or capacity_kwh <= 0:
            attrs["status"] = "missing_data"
            attrs["reason"] = "Battery SOC or capacity is unavailable"
            return "Unknown", attrs

        usable_soc = max(0.0, soc - reserve_soc)
        usable_energy_kwh = capacity_kwh * usable_soc / 100.0
        attrs.update(
            {
                "current_soc": round(soc, 1),
                "usable_soc_to_reserve": round(usable_soc, 1),
                "usable_energy_to_reserve_kwh": round(usable_energy_kwh, 2),
            }
        )

        if usable_energy_kwh <= 0.05:
            attrs["status"] = "at_reserve"
            return "At reserve", attrs

        if house_demand_w <= 20:
            attrs["status"] = "no_load"
            return "No demand", attrs

        profile_runtime = self._runtime_from_demand_profile(usable_energy_kwh, house_demand_w)
        if profile_runtime is not None:
            runtime, profile_attrs = profile_runtime
            attrs.update(profile_attrs)
            attrs["estimated_house_demand_w"] = profile_attrs.get(
                "runtime_projection_average_demand_w",
                attrs["estimated_house_demand_w"],
            )
            attrs["status"] = "estimated"
            attrs["hours_to_reserve"] = round(runtime.total_seconds() / 3600, 2)
            attrs["estimated_reserve_at"] = (now + runtime).isoformat()
            return _format_duration(runtime), attrs

        runtime = timedelta(hours=usable_energy_kwh / (house_demand_w / 1000))
        attrs["status"] = "estimated"
        attrs["hours_to_reserve"] = round(runtime.total_seconds() / 3600, 2)
        attrs["estimated_reserve_at"] = (now + runtime).isoformat()
        return _format_duration(runtime), attrs


class AeccRecommendedOvernightSocSensor(AeccRuntimeAtCurrentHouseDemandSensor, RestoreEntity):
    """Recommended overnight charge target from demand history and solar forecast timing."""

    _attr_has_entity_name = True
    _attr_name = "Recommended Overnight SOC"
    _attr_icon = "mdi:battery-charging-80"
    _attr_device_class = SensorDeviceClass.BATTERY
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: AeccBatteryCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator, config_entry)
        self._attr_unique_id = f"{config_entry.entry_id}_recommended_overnight_soc"
        self._forecast_cache_mtime: float | None = None
        self._forecast_cache_path: str | None = None
        self._forecast_cache: list[dict[str, Any]] = []
        self._forecast_cache_loaded_at: datetime | None = None
        self._forecast_cache_refreshing = False
        self._previous_recommended_soc: int | None = None
        self._previous_recommendation_date: str | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is None:
            return
        restored_soc = _as_float(last_state.state)
        if restored_soc is not None:
            self._previous_recommended_soc = int(round(restored_soc))
        restored_date = last_state.attributes.get("recommendation_local_date")
        if isinstance(restored_date, str):
            self._previous_recommendation_date = restored_date

    @property
    def native_value(self) -> int | None:
        self._record_house_demand_sample()
        state, attrs = self._calculate_recommendation()
        self._last_attributes = attrs
        return state

    @property
    def available(self) -> bool:
        return True

    @property
    def icon(self) -> str:
        status = self._last_attributes.get("status")
        if status == "full_capacity_recommended":
            return "mdi:battery-alert"
        if status == "estimated":
            return "mdi:battery-charging-80"
        return "mdi:battery-clock"

    def _calculate_recommendation(self) -> tuple[int | None, dict[str, Any]]:
        now = datetime.now(UTC)
        self._schedule_recorder_history_refresh(now)

        soc = _as_float(self.coordinator.get_value("battery_soc"))
        capacity_kwh = _as_float(getattr(self.coordinator, "battery_capacity_kwh", 0.0), 0.0) or 0.0
        reserve_soc = _as_float(getattr(self.coordinator, "_commanded_min_soc", 10), 10.0) or 10.0
        start, end = self._next_peak_window(now)
        off_peak_start, off_peak_end, tariff_preset = self._off_peak_window_options()
        fallback_daily_kwh, fallback_attrs = self._fallback_daily_demand_kwh()
        fallback_projection_daily_kwh = (
            _as_float(fallback_attrs.get("daily_demand_floor_kwh"), fallback_daily_kwh)
            or fallback_daily_kwh
        )
        fallback_demand_w = fallback_projection_daily_kwh * 1000 / 24
        peak_window_hours = max(0.0, (end - start).total_seconds() / 3600)
        fallback_attrs.update(
            {
                "fallback_projection_daily_demand_kwh": round(fallback_projection_daily_kwh, 3),
                "fallback_projection_peak_window_kwh": round(fallback_demand_w * peak_window_hours / 1000, 3),
                "fallback_projection_peak_window_hours": round(peak_window_hours, 2),
                "fallback_projection_source": "daily_floor_excluding_current_day_meter",
            }
        )
        recorder_history_attrs = self._current_recorder_history_attrs(now)
        solar_unavailable = self._solar_unavailable_override()
        solar_unavailable_entity = self._solar_availability_entity_id()
        attrs: dict[str, Any] = {
            "calculated_at": now.isoformat(),
            "recommendation_local_date": as_local(now).date().isoformat(),
            "tariff_preset": tariff_preset,
            "off_peak_start": off_peak_start,
            "off_peak_end": off_peak_end,
            "target_window_start": start.isoformat(),
            "target_window_end": end.isoformat(),
            "battery_capacity_kwh": round(capacity_kwh, 3),
            "current_soc": round(soc, 1) if soc is not None else None,
            "reserve_soc": round(reserve_soc, 1),
            "solcast_tomorrow_kwh": self._state_energy_kwh(_SOLCAST_TOMORROW_ENTITY),
            "solar_unavailable_override": solar_unavailable,
            "solar_unavailable_entity": solar_unavailable_entity,
            "solar_override_status": "Batteries Only" if solar_unavailable else "Solar forecast active",
            "latest_smart_overnight_outcome": self.coordinator.latest_smart_outcome,
            "smart_overnight_outcome_count": len(self.coordinator.smart_outcome_history),
            **fallback_attrs,
            **recorder_history_attrs,
        }

        if capacity_kwh <= 0:
            attrs["status"] = "missing_data"
            attrs["reason"] = "Battery capacity is unavailable"
            return None, attrs

        projection = self._project_peak_window(start, end, now, fallback_demand_w, solar_unavailable)
        attrs.update(
            {
                key: value
                for key, value in projection.items()
                if not key.startswith("_")
            }
        )
        forecast_health_attrs = self._solar_forecast_health_attrs(projection, now)
        confidence_adjustment_soc, confidence_attrs = self._confidence_adjustment_soc(
            projection,
            recorder_history_attrs,
            forecast_health_attrs,
        )
        stale_guard_min_soc, stale_guard_attrs = self._stale_data_guard_attrs(
            fallback_attrs,
            recorder_history_attrs,
            forecast_health_attrs,
        )

        buffer_soc, buffer_attrs = self._dynamic_buffer_soc(
            capacity_kwh,
            projection,
            fallback_attrs,
            recorder_history_attrs,
        )
        buffer_kwh = capacity_kwh * buffer_soc / 100
        reserve_kwh = capacity_kwh * reserve_soc / 100
        usable_capacity_kwh = capacity_kwh * max(0.0, _FULL_SOC - reserve_soc) / 100
        requested_adaptive_target_adjustment_soc = max(
            -5.0,
            min(
                5.0,
                _as_float(
                    getattr(self.coordinator, "adaptive_overnight_target_adjustment_soc", 0.0),
                    0.0,
                )
                or 0.0,
            ),
        )
        protect_solar_handover_buffer = bool(
            projection.get("useful_solar_start_at")
        )
        observed_smart_outcome_adjustment_soc = (
            calculate_observed_smart_outcome_adjustment_soc(
                self.coordinator.smart_outcome_history
            )
            if protect_solar_handover_buffer
            else 0.0
        )
        combined_adaptive_target_adjustment_soc = max(
            -5.0,
            min(
                5.0,
                requested_adaptive_target_adjustment_soc
                + observed_smart_outcome_adjustment_soc,
            ),
        )
        adaptive_target_adjustment_soc = (
            _effective_adaptive_target_adjustment_soc(
                combined_adaptive_target_adjustment_soc,
                protect_solar_handover_buffer,
            )
        )
        adaptive_target_adjustment_kwh = capacity_kwh * adaptive_target_adjustment_soc / 100
        solar_forecast_shortfall_adjustment_soc = (
            calculate_observed_solar_forecast_shortfall_adjustment_soc(
                self.coordinator.smart_solar_forecast_history
            )
            if not projection.get("solar_unavailable_override")
            and _as_float(projection.get("projected_peak_solar_kwh")) is not None
            else 0.0
        )
        solar_forecast_shortfall_adjustment_kwh = (
            capacity_kwh * solar_forecast_shortfall_adjustment_soc / 100
        )
        morning_handover_accuracy_adjustment_soc = (
            _morning_handover_accuracy_adjustment_soc(
                _as_float(
                    projection.get("adaptive_morning_solar_credit_adjustment"),
                    0.0,
                )
                or 0.0
            )
        )
        morning_handover_accuracy_adjustment_kwh = (
            capacity_kwh * morning_handover_accuracy_adjustment_soc / 100
        )
        base_required_ac_kwh = max(0.0, float(projection["required_start_energy_kwh"]))
        cheap_topup_attrs = self._cheap_rate_topup_attrs(projection, usable_capacity_kwh)
        cheap_topup_target_kwh = _as_float(cheap_topup_attrs.get("cheap_rate_topup_target_kwh"), 0.0) or 0.0
        required_ac_kwh = base_required_ac_kwh
        cheap_topup_attrs["base_required_start_energy_kwh"] = round(base_required_ac_kwh, 3)
        required_battery_kwh = required_ac_kwh / _OVERNIGHT_DISCHARGE_EFFICIENCY
        loss_allowance_kwh = max(0.0, required_battery_kwh - required_ac_kwh)
        confidence_adjustment_kwh = capacity_kwh * confidence_adjustment_soc / 100
        required_usable_kwh = _compose_required_usable_energy_kwh(
            required_battery_kwh,
            buffer_kwh,
            confidence_adjustment_kwh,
            adaptive_target_adjustment_kwh
            + morning_handover_accuracy_adjustment_kwh
            + solar_forecast_shortfall_adjustment_kwh,
        )
        protected_bridge_usable_kwh = _protected_morning_bridge_usable_energy_kwh(
            base_required_ac_kwh / _OVERNIGHT_DISCHARGE_EFFICIENCY,
            buffer_kwh,
            confidence_adjustment_kwh,
            max(0.0, capacity_kwh * requested_adaptive_target_adjustment_soc / 100),
            morning_handover_accuracy_adjustment_kwh,
            solar_forecast_shortfall_adjustment_kwh,
        )
        required_usable_before_bridge_protection_kwh = required_usable_kwh
        # Whole-day learning may reduce optional headroom, never the projected
        # morning bridge, confidence margin, or configured handover buffer.
        required_usable_kwh = max(required_usable_kwh, protected_bridge_usable_kwh)
        required_usable_before_topup_kwh = required_usable_kwh
        if cheap_topup_attrs.get("cheap_rate_topup_active"):
            required_usable_kwh = max(required_usable_kwh, cheap_topup_target_kwh)
        cheap_topup_attrs["cheap_rate_topup_extra_kwh"] = round(
            max(
                0.0,
                min(required_usable_kwh, usable_capacity_kwh)
                - min(required_usable_before_topup_kwh, usable_capacity_kwh),
            ),
            3,
        )
        cheap_topup_attrs["cheap_rate_topup_leaves_solar_headroom_kwh"] = round(
            max(0.0, usable_capacity_kwh - min(required_usable_kwh, usable_capacity_kwh)),
            3,
        )
        projection = {
            **projection,
            **cheap_topup_attrs,
            "required_start_energy_kwh": round(required_ac_kwh, 3),
            "required_energy_basis": (
                "cheap_rate_topup_leaving_forecast_solar_headroom"
                if cheap_topup_attrs["cheap_rate_topup_extra_kwh"] > 0
                else projection.get("required_energy_basis")
            ),
        }
        attrs.update(cheap_topup_attrs)
        planned_handover_floor_soc = _planned_handover_floor_soc(
            reserve_soc,
            buffer_attrs["configured_buffer_soc"],
        )
        uncovered_shortfall_kwh = max(0.0, required_usable_kwh - usable_capacity_kwh)
        required_usable_kwh = min(required_usable_kwh, usable_capacity_kwh)

        raw_target_soc = reserve_soc + (required_usable_kwh / capacity_kwh * 100)
        minimum_target_soc = min(_FULL_SOC, reserve_soc + buffer_soc + confidence_adjustment_soc)
        rounded_target_soc = self._round_soc_up(raw_target_soc, 1)
        rounded_target_soc = int(min(_FULL_SOC, max(minimum_target_soc, rounded_target_soc)))
        target_soc_before_guard = rounded_target_soc
        if stale_guard_min_soc is not None:
            rounded_target_soc = int(min(_FULL_SOC, max(float(stale_guard_min_soc), rounded_target_soc)))

        stored_charge_needed_kwh = None
        estimated_grid_charge_energy_kwh = None
        if soc is not None:
            stored_charge_needed_kwh = capacity_kwh * max(0.0, rounded_target_soc - soc) / 100
            estimated_grid_charge_energy_kwh = stored_charge_needed_kwh / _OVERNIGHT_GRID_CHARGE_EFFICIENCY

        jump_attrs = self._target_jump_guard_attrs(rounded_target_soc, now)
        reason = self._recommendation_reason(
            rounded_target_soc,
            required_ac_kwh,
            loss_allowance_kwh,
            buffer_kwh,
            projection,
            buffer_attrs,
            estimated_grid_charge_energy_kwh,
        )
        target_breakdown_attrs = self._target_breakdown_attrs(
            rounded_target_soc,
            reserve_soc,
            capacity_kwh,
            required_ac_kwh,
            required_battery_kwh,
            loss_allowance_kwh,
            buffer_kwh,
            confidence_adjustment_kwh,
            projection,
            buffer_attrs,
            confidence_attrs,
            stale_guard_attrs,
        )
        expected_end_soc = self._expected_end_soc_from_projection(
            rounded_target_soc,
            reserve_soc,
            capacity_kwh,
            projection,
        )

        attrs.update(
            {
                **forecast_health_attrs,
                **confidence_attrs,
                **stale_guard_attrs,
                **buffer_attrs,
                **target_breakdown_attrs,
                "reserve_energy_kwh": round(reserve_kwh, 3),
                "buffer_energy_kwh": round(buffer_kwh, 3),
                "planned_useful_solar_handover_floor_soc": round(
                    planned_handover_floor_soc,
                    1,
                ),
                "planned_useful_solar_handover_floor_basis": (
                    "reserve_soc_plus_configured_safety_buffer"
                ),
                "confidence_adjustment_energy_kwh": round(confidence_adjustment_kwh, 3),
                "adaptive_overnight_target_adjustment_soc": round(
                    adaptive_target_adjustment_soc,
                    1,
                ),
                "adaptive_overnight_target_requested_adjustment_soc": round(
                    requested_adaptive_target_adjustment_soc,
                    1,
                ),
                "observed_smart_outcome_adjustment_soc": round(
                    observed_smart_outcome_adjustment_soc,
                    1,
                ),
                "adaptive_overnight_target_downward_adjustment_suppressed": (
                    adaptive_target_adjustment_soc < 0
                ),
                "adaptive_overnight_target_adjustment_policy": (
                    "observed_handover_and_whole_day_adaptive_adjustment"
                    if protect_solar_handover_buffer
                    else "whole_day_adaptive_adjustment"
                ),
                "adaptive_overnight_target_adjustment_energy_kwh": round(
                    adaptive_target_adjustment_kwh,
                    3,
                ),
                "learned_morning_handover_adjustment_soc": round(
                    morning_handover_accuracy_adjustment_soc,
                    1,
                ),
                "learned_morning_handover_adjustment_energy_kwh": round(
                    morning_handover_accuracy_adjustment_kwh,
                    3,
                ),
                "observed_solar_forecast_shortfall_adjustment_soc": round(
                    solar_forecast_shortfall_adjustment_soc,
                    1,
                ),
                "observed_solar_forecast_shortfall_adjustment_energy_kwh": round(
                    solar_forecast_shortfall_adjustment_kwh,
                    3,
                ),
                "observed_solar_forecast_shortfall_adjustment_policy": (
                    "two_of_three_uncurtailed_daily_misses_capped_at_3_soc_points"
                ),
                "learned_morning_handover_adjustment_basis": (
                    "completed_morning_soc_accuracy"
                    if morning_handover_accuracy_adjustment_soc > 0
                    else "no_learned_morning_shortfall"
                ),
                "usable_capacity_above_reserve_kwh": round(usable_capacity_kwh, 3),
                "required_ac_energy_kwh": round(required_ac_kwh, 3),
                "battery_discharge_efficiency": _OVERNIGHT_DISCHARGE_EFFICIENCY,
                "grid_charge_efficiency": _OVERNIGHT_GRID_CHARGE_EFFICIENCY,
                "battery_loss_allowance_kwh": round(loss_allowance_kwh, 3),
                "required_battery_energy_before_buffer_kwh": round(required_battery_kwh, 3),
                "required_usable_energy_before_bridge_protection_kwh": round(
                    required_usable_before_bridge_protection_kwh,
                    3,
                ),
                "protected_forecast_bridge_usable_energy_kwh": round(
                    protected_bridge_usable_kwh,
                    3,
                ),
                "observed_outcome_learning_cannot_reduce_forecast_bridge": (
                    observed_smart_outcome_adjustment_soc < 0
                ),
                "adaptive_negative_adjustment_suppressed_by_bridge_floor": (
                    adaptive_target_adjustment_soc < 0
                ),
                "required_usable_energy_before_rounding_kwh": round(required_usable_kwh, 3),
                "uncovered_shortfall_kwh": round(uncovered_shortfall_kwh, 3),
                "stored_charge_needed_to_target_kwh": (
                    round(stored_charge_needed_kwh, 3) if stored_charge_needed_kwh is not None else None
                ),
                "estimated_grid_charge_energy_to_target_kwh": (
                    round(estimated_grid_charge_energy_kwh, 3)
                    if estimated_grid_charge_energy_kwh is not None
                    else None
                ),
                "target_soc_before_rounding": round(raw_target_soc, 1),
                "target_soc_before_stale_data_guard": target_soc_before_guard,
                "target_soc_rounding_step": 1,
                "minimum_target_soc": round(minimum_target_soc, 1),
                "recommended_soc": rounded_target_soc,
                "expected_end_of_peak_soc": (
                    round(expected_end_soc, 1)
                    if expected_end_soc is not None
                    else None
                ),
                "expected_end_of_peak_soc_basis": (
                    "timed_battery_simulation_with_full_battery_clipping"
                    if expected_end_soc is not None
                    else "unavailable_without_timed_forecast"
                ),
                "recommendation_reason": reason,
                "status": "full_capacity_recommended" if rounded_target_soc >= 100 else "estimated",
                **jump_attrs,
                "note": (
                    f"Recommendation covers the peak-rate window after {off_peak_end}, subtracts expected solar "
                    "by forecast period, protects the configured handover buffer, uses confidence and stale-data "
                    "guards, and allows for battery losses."
                ),
            }
        )
        self._previous_recommended_soc = rounded_target_soc
        self._previous_recommendation_date = attrs["recommendation_local_date"]
        return rounded_target_soc, attrs

    @staticmethod
    def _cheap_rate_topup_attrs(
        projection: dict[str, Any],
        usable_capacity_kwh: float,
    ) -> dict[str, Any]:
        """Extra overnight target for low/close-call solar days.

        On strong solar days the target should only cover the morning bridge.
        On low or close-call days, use cheap-rate energy to fill the part of the
        battery that tomorrow's forecast solar is unlikely to fill, while still
        leaving enough headroom for the forecast solar surplus.
        """
        solar_unavailable = bool(projection.get("solar_unavailable_override"))
        source = projection.get("solar_forecast_source")
        solar_ratio = _as_float(projection.get("solar_to_demand_ratio"), 0.0) or 0.0
        solar_surplus_kwh = _as_float(projection.get("projected_solar_surplus_kwh"), 0.0) or 0.0
        timed_solar_headroom_kwh = _maximum_cumulative_solar_surplus_kwh(
            projection.get("_battery_flow_segments")
        )
        solar_headroom_kwh = (
            timed_solar_headroom_kwh
            if timed_solar_headroom_kwh is not None
            else solar_surplus_kwh
        )
        solar_covers_day = bool(projection.get("solar_covers_day"))
        close_call = 0 < solar_ratio < _OVERNIGHT_CLOSE_CALL_SOLAR_RATIO
        apply_topup = (
            not solar_unavailable
            and source == "Solcast detailed forecast file"
            and usable_capacity_kwh > 0
            and (not solar_covers_day or close_call)
        )
        # Use the largest cumulative net surplus in forecast order. Demand
        # before a later solar peak creates battery room, so those intervals
        # must not be counted as if all solar surplus arrives at once.
        target_kwh = max(0.0, usable_capacity_kwh - solar_headroom_kwh) if apply_topup else 0.0
        target_kwh = min(max(0.0, target_kwh), max(0.0, usable_capacity_kwh))
        if not apply_topup:
            reason = "strong_solar_day_or_no_timed_forecast"
        elif not solar_covers_day:
            reason = "forecast_solar_below_projected_house_demand"
        else:
            reason = "close_call_solar_forecast"
        return {
            "cheap_rate_topup_active": apply_topup,
            "cheap_rate_topup_reason": reason,
            "cheap_rate_topup_target_kwh": round(target_kwh, 3),
            "cheap_rate_topup_leaves_solar_headroom_kwh": round(
                solar_headroom_kwh if apply_topup else 0.0,
                3,
            ),
            "cheap_rate_topup_solar_surplus_kwh": round(solar_surplus_kwh, 3),
            "cheap_rate_topup_solar_headroom_basis": (
                "maximum_cumulative_timed_net_solar_surplus"
                if timed_solar_headroom_kwh is not None
                else "total_solar_surplus_fallback"
            ),
            "cheap_rate_topup_required_solar_headroom_kwh": round(
                solar_headroom_kwh if apply_topup else 0.0,
                3,
            ),
            "cheap_rate_topup_close_call_ratio": _OVERNIGHT_CLOSE_CALL_SOLAR_RATIO,
            "cheap_rate_topup_target_basis": (
                "usable_energy_above_reserve_leaving_projected_solar_surplus"
            ),
        }

    def _dynamic_buffer_soc(
        self,
        capacity_kwh: float,
        projection: dict[str, Any],
        fallback_attrs: dict[str, Any],
        recorder_history_attrs: dict[str, Any],
    ) -> tuple[float, dict[str, Any]]:
        configured_buffer_soc = max(
            0.0,
            min(
                _OVERNIGHT_MAX_BUFFER_SOC,
                _as_float(
                    getattr(
                        self.coordinator,
                        "smart_overnight_buffer_soc",
                        _OVERNIGHT_DEFAULT_BUFFER_SOC,
                    ),
                    _OVERNIGHT_DEFAULT_BUFFER_SOC,
                )
                or 0.0,
            ),
        )
        buffer_soc = configured_buffer_soc
        reasons = ["user_configured_handover_safety_buffer"]

        valid_days = int(_as_float(recorder_history_attrs.get("recorder_history_valid_days"), 0) or 0)
        history_status = str(recorder_history_attrs.get("recorder_history_status", "unknown"))
        if history_status != "ready" or valid_days < 2:
            buffer_soc += 1
            reasons.append("limited_house_demand_history")

        if projection.get("solar_forecast_source") != "Solcast detailed forecast file":
            buffer_soc += 1
            reasons.append("daily_forecast_without_timed_solar")

        fallback_buckets = int(_as_float(projection.get("fallback_demand_buckets_used"), 0) or 0)
        profile_buckets = int(_as_float(projection.get("demand_profile_buckets_used"), 0) or 0)
        if fallback_buckets > profile_buckets:
            buffer_soc += 1
            reasons.append("time_of_day_demand_fallback")

        projected_solar_kwh = _as_float(projection.get("projected_peak_solar_kwh"), 0.0) or 0.0
        if projected_solar_kwh < _OVERNIGHT_LOW_SOLAR_KWH:
            buffer_soc += 1
            reasons.append("low_solar_forecast")

        solar_to_demand_ratio = _as_float(projection.get("solar_to_demand_ratio"), 0.0) or 0.0
        if 0 < solar_to_demand_ratio < _OVERNIGHT_CLOSE_CALL_SOLAR_RATIO:
            buffer_soc += 1
            reasons.append("close_call_solar_forecast")

        buffer_soc = min(_OVERNIGHT_MAX_BUFFER_SOC, max(0.0, buffer_soc))
        return buffer_soc, {
            "configured_buffer_soc": configured_buffer_soc,
            "configured_buffer_semantics": (
                "protected_soc_headroom_at_useful_solar_handover"
            ),
            "automatic_buffer_adjustment_soc": round(
                max(0.0, buffer_soc - configured_buffer_soc),
                1,
            ),
            "buffer_soc": buffer_soc,
            "dynamic_buffer_soc": buffer_soc,
            "dynamic_buffer_reasons": reasons,
            "dynamic_buffer_max_soc": _OVERNIGHT_MAX_BUFFER_SOC,
            "dynamic_buffer_energy_kwh": round(capacity_kwh * buffer_soc / 100, 3),
        }

    def _solar_forecast_health_attrs(
        self,
        projection: dict[str, Any],
        now: datetime,
    ) -> dict[str, Any]:
        source = projection.get("solar_forecast_source")
        attrs: dict[str, Any] = {
            "solar_forecast_status": "missing",
            "solar_forecast_stale_after_hours": round(
                _OVERNIGHT_SOLCAST_STALE_AFTER.total_seconds() / 3600,
                1,
            ),
        }

        if source == "Solcast detailed forecast file":
            if self._forecast_cache_mtime is None:
                attrs["solar_forecast_status"] = "missing"
                attrs["solar_forecast_health_reason"] = "Solcast forecast file timestamp unavailable"
                return attrs

            updated_at = datetime.fromtimestamp(self._forecast_cache_mtime, UTC)
            age_hours = (now - updated_at).total_seconds() / 3600
            stale = age_hours > _OVERNIGHT_SOLCAST_STALE_AFTER.total_seconds() / 3600
            attrs.update(
                {
                    "solar_forecast_status": "stale" if stale else "fresh",
                    "solar_forecast_updated_at": updated_at.isoformat(),
                    "solar_forecast_age_hours": round(max(0.0, age_hours), 1),
                    "solar_forecast_health_reason": (
                        "Solcast detailed forecast file is stale"
                        if stale
                        else "Solcast detailed forecast file is fresh"
                    ),
                }
            )
            return attrs

        if source == _SOLCAST_TOMORROW_ENTITY:
            state = self.hass.states.get(_SOLCAST_TOMORROW_ENTITY)
            if state is None or state.state in ("unknown", "unavailable"):
                attrs["solar_forecast_status"] = "missing"
                attrs["solar_forecast_health_reason"] = "Solcast tomorrow sensor unavailable"
                return attrs

            updated_at = state.last_updated.astimezone(UTC)
            age_hours = (now - updated_at).total_seconds() / 3600
            stale = age_hours > _OVERNIGHT_SOLCAST_STALE_AFTER.total_seconds() / 3600
            attrs.update(
                {
                    "solar_forecast_status": "stale" if stale else "daily_sensor",
                    "solar_forecast_updated_at": updated_at.isoformat(),
                    "solar_forecast_age_hours": round(max(0.0, age_hours), 1),
                    "solar_forecast_health_reason": (
                        "Solcast tomorrow sensor is stale"
                        if stale
                        else "Using Solcast tomorrow sensor because no timed forecast file is available"
                    ),
                }
            )
            return attrs

        attrs["solar_forecast_health_reason"] = "No Solcast forecast source was found"
        return attrs

    @staticmethod
    def _confidence_adjustment_soc(
        projection: dict[str, Any],
        recorder_history_attrs: dict[str, Any],
        forecast_health_attrs: dict[str, Any],
    ) -> tuple[float, dict[str, Any]]:
        reasons: list[str] = []
        solar_status = str(forecast_health_attrs.get("solar_forecast_status", "missing"))
        history_status = str(recorder_history_attrs.get("recorder_history_status", "unknown"))
        valid_days = int(_as_float(recorder_history_attrs.get("recorder_history_valid_days"), 0) or 0)
        fallback_buckets = int(_as_float(projection.get("fallback_demand_buckets_used"), 0) or 0)
        profile_buckets = int(_as_float(projection.get("demand_profile_buckets_used"), 0) or 0)
        projected_solar_kwh = _as_float(projection.get("projected_peak_solar_kwh"), 0.0) or 0.0
        pre_sunrise_need_kwh = _as_float(
            projection.get("pre_sunrise_need_kwh", projection.get("morning_pre_solar_shortfall_kwh")),
            0.0,
        ) or 0.0

        if solar_status in ("missing", "stale"):
            reasons.append(f"solar_forecast_{solar_status}")
        if history_status != "ready" or valid_days < 2:
            reasons.append("limited_house_demand_history")

        very_low_solar = projected_solar_kwh < 2.0
        weak_solar_with_morning_need = projected_solar_kwh < _OVERNIGHT_LOW_SOLAR_KWH and pre_sunrise_need_kwh >= 1.5
        if very_low_solar:
            reasons.append("very_low_solar_forecast")
        elif weak_solar_with_morning_need:
            reasons.append("low_solar_with_higher_pre_sunrise_need")

        if reasons:
            level = "low"
            adjustment = float(_OVERNIGHT_CONFIDENCE_LOW_ADJUSTMENT_SOC)
        else:
            caution_reasons: list[str] = []
            if solar_status != "fresh":
                caution_reasons.append("daily_forecast_only")
            if valid_days < 4:
                caution_reasons.append("short_house_demand_history")
            if fallback_buckets > profile_buckets:
                caution_reasons.append("time_of_day_profile_incomplete")
            if projected_solar_kwh < _OVERNIGHT_LOW_SOLAR_KWH:
                caution_reasons.append("low_solar_forecast")

            if caution_reasons:
                level = "caution"
                adjustment = float(_OVERNIGHT_CONFIDENCE_CAUTION_ADJUSTMENT_SOC)
                reasons = caution_reasons
            else:
                level = "normal"
                adjustment = 0.0
                reasons = ["fresh_timed_solar_and_good_history"]

        return adjustment, {
            "forecast_confidence": level,
            "forecast_confidence_adjustment_soc": adjustment,
            "forecast_confidence_reasons": reasons,
        }

    @staticmethod
    def _stale_data_guard_attrs(
        fallback_attrs: dict[str, Any],
        recorder_history_attrs: dict[str, Any],
        forecast_health_attrs: dict[str, Any],
    ) -> tuple[int | None, dict[str, Any]]:
        reasons: list[str] = []
        solar_status = str(forecast_health_attrs.get("solar_forecast_status", "missing"))
        history_status = str(recorder_history_attrs.get("recorder_history_status", "unknown"))
        valid_days = int(_as_float(recorder_history_attrs.get("recorder_history_valid_days"), 0) or 0)
        house_empty = bool(fallback_attrs.get("house_empty_mode"))

        if solar_status in ("missing", "stale"):
            reasons.append(f"solar_forecast_{solar_status}")
        if history_status != "ready" or valid_days < 2:
            reasons.append("limited_house_demand_history")

        min_soc = (
            _OVERNIGHT_EMPTY_HOUSE_STALE_DATA_MIN_SOC
            if house_empty
            else _OVERNIGHT_STALE_DATA_MIN_SOC
        )
        active = bool(reasons)
        return (
            min_soc if active else None,
            {
                "stale_data_guard_active": active,
                "stale_data_guard_min_soc": min_soc if active else None,
                "stale_data_guard_reasons": reasons,
                "stale_data_guard_note": (
                    "Applied a safer minimum target because forecast or demand history is weak."
                    if active
                    else None
                ),
            },
        )

    @staticmethod
    def _target_breakdown_attrs(
        target_soc: int,
        reserve_soc: float,
        capacity_kwh: float,
        required_ac_kwh: float,
        required_battery_kwh: float,
        loss_allowance_kwh: float,
        buffer_kwh: float,
        confidence_adjustment_kwh: float,
        projection: dict[str, Any],
        buffer_attrs: dict[str, Any],
        confidence_attrs: dict[str, Any],
        stale_guard_attrs: dict[str, Any],
    ) -> dict[str, Any]:
        projected_house_kwh = _as_float(projection.get("projected_peak_house_demand_kwh"), 0.0) or 0.0
        projected_daily_house_kwh = _as_float(
            projection.get("projected_daily_house_demand_kwh"),
            projected_house_kwh,
        ) or 0.0
        projected_solar_kwh = _as_float(projection.get("projected_peak_solar_kwh"), 0.0) or 0.0
        pre_sunrise_need_kwh = _as_float(
            projection.get("pre_sunrise_need_kwh", projection.get("morning_pre_solar_shortfall_kwh")),
            0.0,
        ) or 0.0
        pre_sunrise_net_need_kwh = _as_float(projection.get("pre_sunrise_net_need_kwh"), 0.0) or 0.0
        pre_sunrise_credited_solar_kwh = (
            _as_float(projection.get("pre_sunrise_credited_solar_kwh"), 0.0) or 0.0
        )
        post_sunset_need_kwh = _as_float(projection.get("post_sunset_need_kwh"), 0.0) or 0.0
        cheap_rate_topup_target_kwh = _as_float(projection.get("cheap_rate_topup_target_kwh"), 0.0) or 0.0
        cheap_rate_topup_extra_kwh = _as_float(projection.get("cheap_rate_topup_extra_kwh"), 0.0) or 0.0
        solar_surplus_kwh = _as_float(projection.get("projected_solar_surplus_kwh"), 0.0) or 0.0
        buffer_soc = _as_float(buffer_attrs.get("dynamic_buffer_soc"), 0.0) or 0.0
        confidence_soc = _as_float(confidence_attrs.get("forecast_confidence_adjustment_soc"), 0.0) or 0.0
        expected_end_soc = AeccRecommendedOvernightSocSensor._expected_end_soc_from_projection(
            target_soc,
            reserve_soc,
            capacity_kwh,
            projection,
        )

        breakdown = {
            "target_soc": target_soc,
            "expected_end_of_peak_soc": (
                round(expected_end_soc, 1)
                if expected_end_soc is not None
                else None
            ),
            "expected_end_of_peak_soc_basis": (
                "timed_battery_simulation_with_full_battery_clipping"
                if expected_end_soc is not None
                else "unavailable_without_timed_forecast"
            ),
            "reserve_soc": round(reserve_soc, 1),
            "battery_capacity_kwh": round(capacity_kwh, 3),
            "projected_house_demand_kwh": round(projected_house_kwh, 3),
            "projected_daily_house_demand_kwh": round(projected_daily_house_kwh, 3),
            "projected_solar_kwh": round(projected_solar_kwh, 3),
            "configured_buffer_soc": buffer_attrs.get("configured_buffer_soc"),
            "planned_useful_solar_handover_floor_soc": round(
                _planned_handover_floor_soc(
                    reserve_soc,
                    _as_float(buffer_attrs.get("configured_buffer_soc"), 0.0)
                    or 0.0,
                ),
                1,
            ),
            "automatic_buffer_adjustment_soc": buffer_attrs.get(
                "automatic_buffer_adjustment_soc"
            ),
            "projected_solar_surplus_kwh": round(solar_surplus_kwh, 3),
            "pre_sunrise_need_kwh": round(pre_sunrise_need_kwh, 3),
            "pre_sunrise_net_need_kwh": round(pre_sunrise_net_need_kwh, 3),
            "pre_sunrise_credited_solar_kwh": round(pre_sunrise_credited_solar_kwh, 3),
            "pre_sunrise_solar_credit_factor": projection.get("pre_sunrise_solar_credit_factor"),
            "post_sunset_need_kwh": round(post_sunset_need_kwh, 3),
            "post_sunset_start_at": projection.get("post_sunset_start_at"),
            "cheap_rate_topup_active": projection.get("cheap_rate_topup_active"),
            "cheap_rate_topup_reason": projection.get("cheap_rate_topup_reason"),
            "cheap_rate_topup_target_kwh": round(cheap_rate_topup_target_kwh, 3),
            "cheap_rate_topup_extra_kwh": round(cheap_rate_topup_extra_kwh, 3),
            "cheap_rate_topup_leaves_solar_headroom_kwh": projection.get(
                "cheap_rate_topup_leaves_solar_headroom_kwh"
            ),
            "cheap_rate_topup_solar_headroom_basis": projection.get(
                "cheap_rate_topup_solar_headroom_basis"
            ),
            "cheap_rate_topup_required_solar_headroom_kwh": projection.get(
                "cheap_rate_topup_required_solar_headroom_kwh"
            ),
            "no_useful_solar_forecast": projection.get("no_useful_solar_forecast"),
            "solar_credit_mode": projection.get("solar_credit_mode"),
            "solar_unavailable_override": projection.get("solar_unavailable_override"),
            "solar_override_status": projection.get("solar_override_status"),
            "peak_window_need_kwh": round(required_ac_kwh, 3),
            "battery_energy_before_buffer_kwh": round(required_battery_kwh, 3),
            "loss_allowance_kwh": round(loss_allowance_kwh, 3),
            "dynamic_buffer_soc": round(buffer_soc, 1),
            "dynamic_buffer_kwh": round(buffer_kwh, 3),
            "confidence_mode": confidence_attrs.get("forecast_confidence"),
            "confidence_adjustment_soc": round(confidence_soc, 1),
            "confidence_adjustment_kwh": round(confidence_adjustment_kwh, 3),
            "stale_data_guard_active": stale_guard_attrs.get("stale_data_guard_active"),
            "stale_data_guard_min_soc": stale_guard_attrs.get("stale_data_guard_min_soc"),
        }
        summary = (
            f"24-hour demand {projected_daily_house_kwh:.1f} kWh "
            f"(peak window {projected_house_kwh:.1f} kWh) - "
            f"solar {projected_solar_kwh:.1f} kWh; "
            f"Pre-Sunrise Need {pre_sunrise_need_kwh:.2f} kWh; "
            f"losses {loss_allowance_kwh:.2f} kWh; buffer {buffer_soc:.0f}%"
        )
        if projection.get("no_useful_solar_forecast"):
            summary += f"; low-solar credit {pre_sunrise_credited_solar_kwh:.2f} kWh"
        if cheap_rate_topup_extra_kwh > 0:
            summary += f"; cheap-rate top-up +{cheap_rate_topup_extra_kwh:.2f} kWh"
        if projection.get("solar_unavailable_override"):
            summary += "; Solar Unavailable: Batteries Only"
        if confidence_soc:
            summary += f"; confidence +{confidence_soc:.0f}%"
        if stale_guard_attrs.get("stale_data_guard_active"):
            summary += f"; guard floor {stale_guard_attrs.get('stale_data_guard_min_soc')}%"
        summary += f"; target {target_soc}%."

        return {
            "target_breakdown": breakdown,
            "target_breakdown_summary": summary,
            "why_target": summary,
        }

    @staticmethod
    def _expected_end_soc_from_projection(
        target_soc: float,
        reserve_soc: float,
        capacity_kwh: float,
        projection: dict[str, Any],
    ) -> float | None:
        """Simulate SOC through the timed day, including full-battery clipping."""
        segments = projection.get("_battery_flow_segments")
        if not isinstance(segments, list) or capacity_kwh <= 0:
            return None

        reserve_kwh = capacity_kwh * reserve_soc / 100
        stored_kwh = capacity_kwh * target_soc / 100
        for net_energy_kwh in segments:
            net = _as_float(net_energy_kwh)
            if net is None:
                continue
            stored_kwh = min(
                capacity_kwh,
                max(reserve_kwh, stored_kwh + net),
            )
        return stored_kwh / capacity_kwh * 100

    def _target_jump_guard_attrs(self, target_soc: int, now: datetime) -> dict[str, Any]:
        local_date = as_local(now).date().isoformat()
        previous = self._previous_recommended_soc
        if previous is None:
            return {
                "previous_recommended_soc": None,
                "previous_recommendation_date": self._previous_recommendation_date,
                "target_change_soc": None,
                "target_jump_guard": "first_sample",
                "target_jump_guard_threshold_soc": _OVERNIGHT_TARGET_CHANGE_WARNING_SOC,
                "target_jump_guard_action": "warning_only",
            }

        change = target_soc - previous
        large_change = abs(change) >= _OVERNIGHT_TARGET_CHANGE_WARNING_SOC
        return {
            "previous_recommended_soc": previous,
            "previous_recommendation_date": self._previous_recommendation_date,
            "target_change_soc": change,
            "target_jump_guard": "large_change_warning" if large_change else "normal",
            "target_jump_guard_threshold_soc": _OVERNIGHT_TARGET_CHANGE_WARNING_SOC,
            "target_jump_guard_action": "warning_only",
            "target_jump_guard_note": (
                "Large target change flagged for review; the recommendation is not capped."
                if large_change
                else None
            ),
            "target_change_same_local_day": self._previous_recommendation_date == local_date,
        }

    def _solar_unavailable_override(self) -> bool:
        return bool(getattr(self.coordinator, "solar_unavailable_override", False)) or self.hass.states.is_state(
            self._solar_availability_entity_id(),
            "Solar Unavailable",
        )

    def _solar_availability_entity_id(self) -> str:
        registry = er.async_get(self.hass)
        entity_id = registry.async_get_entity_id(
            "select",
            DOMAIN,
            f"{self._config_entry.entry_id}_solar_availability",
        )
        return entity_id or _SOLAR_AVAILABILITY_ENTITY

    @staticmethod
    def _recommendation_reason(
        target_soc: int,
        required_ac_kwh: float,
        loss_allowance_kwh: float,
        buffer_kwh: float,
        projection: dict[str, Any],
        buffer_attrs: dict[str, Any],
        estimated_grid_charge_energy_kwh: float | None,
    ) -> str:
        pre_sunrise_need_kwh = _as_float(
            projection.get("pre_sunrise_need_kwh", projection.get("morning_pre_solar_shortfall_kwh")),
            0.0,
        ) or 0.0
        projected_solar_kwh = _as_float(projection.get("projected_peak_solar_kwh"), 0.0) or 0.0
        cheap_topup_extra_kwh = _as_float(projection.get("cheap_rate_topup_extra_kwh"), 0.0) or 0.0
        grid_text = (
            f", approx {estimated_grid_charge_energy_kwh:.2f} kWh grid charge to reach target"
            if estimated_grid_charge_energy_kwh is not None and estimated_grid_charge_energy_kwh > 0
            else ""
        )
        topup_text = (
            f", cheap-rate top-up {cheap_topup_extra_kwh:.2f} kWh"
            if cheap_topup_extra_kwh > 0
            else ""
        )
        return (
            f"Target {target_soc}%: Pre-Sunrise Need {pre_sunrise_need_kwh:.2f} kWh; "
            f"peak-window need {required_ac_kwh:.2f} kWh, loss allowance {loss_allowance_kwh:.2f} kWh, "
            f"dynamic buffer {buffer_kwh:.2f} kWh ({buffer_attrs.get('dynamic_buffer_soc')}%), "
            f"forecast solar {projected_solar_kwh:.1f} kWh"
            f"{' (Solar Unavailable: Batteries Only)' if projection.get('solar_unavailable_override') else ''}"
            f"{topup_text}"
            f"{grid_text}."
        )

    @staticmethod
    def _round_soc_up(value: float, step: int) -> int:
        return int(math.ceil(max(0.0, value) / step) * step)

    def _off_peak_window_options(self) -> tuple[str, str, str]:
        options = self._config_entry.options
        off_peak_start = getattr(
            self.coordinator,
            "off_peak_start",
            options.get(CONF_OFF_PEAK_START, DEFAULT_OFF_PEAK_START),
        )
        off_peak_end = getattr(
            self.coordinator,
            "off_peak_end",
            options.get(CONF_OFF_PEAK_END, DEFAULT_OFF_PEAK_END),
        )
        _, _, off_peak_start = _parse_hhmm(off_peak_start, DEFAULT_OFF_PEAK_START)
        _, _, off_peak_end = _parse_hhmm(off_peak_end, DEFAULT_OFF_PEAK_END)
        tariff_preset = getattr(
            self.coordinator,
            "smart_tariff_preset",
            options.get(CONF_TARIFF_PRESET, DEFAULT_TARIFF_PRESET),
        )
        return off_peak_start, off_peak_end, tariff_preset

    def _next_peak_window(self, now: datetime) -> tuple[datetime, datetime]:
        off_peak_start, off_peak_end, _tariff_preset = self._off_peak_window_options()
        peak_start_hour, peak_start_minute, _ = _parse_hhmm(off_peak_end, DEFAULT_OFF_PEAK_END)
        peak_end_hour, peak_end_minute, _ = _parse_hhmm(off_peak_start, DEFAULT_OFF_PEAK_START)
        local_now = as_local(now)
        start = local_now.replace(
            hour=peak_start_hour,
            minute=peak_start_minute,
            second=0,
            microsecond=0,
        )
        if local_now >= start:
            start += timedelta(days=1)
        end = start.replace(
            hour=peak_end_hour,
            minute=peak_end_minute,
        )
        if end <= start:
            end += timedelta(days=1)
        return start.astimezone(UTC), end.astimezone(UTC)

    def _fallback_daily_demand_kwh(self) -> tuple[float, dict[str, Any]]:
        house_daily_entity = self._house_demand_daily_entity_id()
        house_daily_kwh = self._state_energy_kwh(house_daily_entity)
        daily_source = "integration_house_demand_daily"
        if house_daily_kwh is None:
            house_daily_kwh = self._state_energy_kwh("sensor.house_demand_daily")
            daily_source = "legacy_external_house_demand_daily"

        ac_daily_kwh = 0.0
        net_meter_kwh: float | None = None
        if house_daily_kwh is not None and house_daily_kwh > 0:
            if daily_source == "legacy_external_house_demand_daily":
                ac_daily_kwh = self._state_energy_kwh(_LEGACY_AC_CHARGING_DAILY_ENTITY) or 0.0
                net_meter_kwh = max(0.0, house_daily_kwh - ac_daily_kwh)
            else:
                net_meter_kwh = house_daily_kwh

        occupancy_confirmed = bool(
            self._config_entry.options.get(CONF_DEPENDENCY_HOME_OCCUPANCY, False)
        )
        presence_status = _presence_tracking_status(self.hass, occupancy_confirmed)
        occupancy_tracking_available = bool(presence_status["available"])
        house_empty, occupants = self._house_empty_state()
        demand_floor_kwh = (
            _EMPTY_HOUSE_DAILY_DEMAND_FLOOR_KWH
            if house_empty
            else _OCCUPIED_DAILY_DEMAND_FLOOR_KWH
        )
        fallback_kwh = demand_floor_kwh
        source = "empty_house_floor" if house_empty else "occupied_house_floor"
        if net_meter_kwh is not None:
            fallback_kwh = max(fallback_kwh, net_meter_kwh)
            source = "daily_meter_with_empty_house_floor" if house_empty else "daily_meter_with_occupied_floor"

        return fallback_kwh, {
            "fallback_daily_demand_kwh": round(fallback_kwh, 3),
            "fallback_daily_demand_source": source,
            "house_empty_mode": house_empty,
            "house_occupants": occupants,
            "house_occupancy_entity": _HOUSE_OCCUPANCY_ENTITY,
            "house_occupancy_tracking_available": occupancy_tracking_available,
            "house_occupancy_tracking_status": presence_status["status"],
            "house_occupancy_person_count": presence_status["total_people"],
            "house_occupancy_tracked_person_count": presence_status["tracked_people"],
            "house_occupancy_untracked_person_count": presence_status["untracked_people"],
            "house_occupancy_confirmed_in_options": bool(
                self._config_entry.options.get(CONF_DEPENDENCY_HOME_OCCUPANCY, False)
            ),
            "house_occupancy_basis": (
                "home_zone_empty_with_all_persons_tracked"
                if occupancy_tracking_available
                else "presence_incomplete_or_unconfigured_assume_occupied"
            ),
            "away_mode": house_empty,
            "away_mode_entity": _HOUSE_OCCUPANCY_ENTITY,
            "away_mode_basis": "deprecated_alias_for_house_empty_mode",
            "daily_demand_floor_kwh": demand_floor_kwh,
            "occupied_daily_demand_floor_kwh": _OCCUPIED_DAILY_DEMAND_FLOOR_KWH,
            "empty_house_daily_demand_floor_kwh": _EMPTY_HOUSE_DAILY_DEMAND_FLOOR_KWH,
            "house_demand_daily_entity": house_daily_entity,
            "house_demand_daily_source": daily_source,
            "house_demand_daily_kwh": round(house_daily_kwh, 3) if house_daily_kwh is not None else None,
            "ac_charging_daily_kwh": round(ac_daily_kwh, 3),
            "net_meter_house_demand_kwh": round(net_meter_kwh, 3) if net_meter_kwh is not None else None,
            "ac_charging_note": (
                "The integration House Demand Daily sensor already subtracts battery charging. "
                "AC charging is only subtracted when using the legacy external daily helper fallback."
            ),
        }

    def _house_demand_daily_entity_id(self) -> str:
        registry = er.async_get(self.hass)
        entity_id = registry.async_get_entity_id(
            "sensor",
            DOMAIN,
            f"{self._config_entry.entry_id}_house_demand_daily",
        )
        return entity_id or _HOUSE_DEMAND_DAILY_ENTITY_FALLBACK

    def _away_mode_active(self) -> bool:
        house_empty, _occupants = self._house_empty_state()
        return house_empty

    def _house_empty_state(self) -> tuple[bool, int | None]:
        occupancy_confirmed = bool(
            self._config_entry.options.get(CONF_DEPENDENCY_HOME_OCCUPANCY, False)
        )
        if not _presence_tracking_available(self.hass, occupancy_confirmed):
            return False, None
        state = self.hass.states.get(_HOUSE_OCCUPANCY_ENTITY)
        if state is None:
            return False, None
        house_empty, occupants = _house_empty_from_state(state.state)
        if house_empty is None:
            return False, None
        return house_empty, occupants

    def _project_peak_window(
        self,
        start: datetime,
        end: datetime,
        now: datetime,
        fallback_demand_w: float,
        solar_unavailable: bool,
    ) -> dict[str, Any]:
        forecasts = [] if solar_unavailable else self._load_solcast_forecasts()
        if forecasts or solar_unavailable:
            return self._simulate_peak_window(
                start,
                end,
                now,
                fallback_demand_w,
                forecasts,
                solar_unavailable,
            )
        return self._fallback_projection_without_timed_forecast(
            start,
            end,
            now,
            fallback_demand_w,
            solar_unavailable,
        )

    def _simulate_peak_window(
        self,
        start: datetime,
        end: datetime,
        now: datetime,
        fallback_demand_w: float,
        forecasts: list[dict[str, Any]],
        solar_unavailable: bool = False,
    ) -> dict[str, Any]:
        profile = self._profile_by_bucket()
        profile_start = self._recorder_profile_start or now
        forecast_periods = self._forecast_periods(forecasts, start, end)
        interval = _RUNTIME_PROFILE_INTERVAL
        current = start
        cumulative_deficit_kwh = 0.0
        maximum_deficit_kwh = 0.0
        maximum_deficit_before_useful_solar_kwh = 0.0
        demand_kwh = 0.0
        solar_kwh = 0.0
        solar_surplus_kwh = 0.0
        pre_sunrise_open = True
        pre_sunrise_net_need_kwh = 0.0
        pre_sunrise_demand_kwh = 0.0
        pre_sunrise_solar_kwh = 0.0
        pre_sunrise_profile_bucket_count = 0
        pre_sunrise_fallback_bucket_count = 0
        segments: list[dict[str, Any]] = []
        first_solar_start_at: datetime | None = None
        morning_support_start_at: datetime | None = None
        morning_support_threshold_w: float | None = None
        useful_solar_start_at: datetime | None = None
        useful_solar_consecutive_periods = 0
        useful_solar_threshold_w: float | None = None
        useful_solar_break_even_threshold_w: float | None = None
        profile_bucket_count = 0
        fallback_bucket_count = 0

        while current < end:
            segment_end = min(end, current + interval)
            hours = (segment_end - current).total_seconds() / 3600
            demand_w, used_profile = self._demand_w_for_time(current, profile_start, profile, fallback_demand_w)
            segment_demand_kwh = demand_w * hours / 1000
            segment_solar_kwh = self._solar_kwh_for_segment(current, segment_end, forecast_periods)
            solar_surplus_kwh += max(0.0, segment_solar_kwh - segment_demand_kwh)
            segment_solar_w = segment_solar_kwh * 1000 / hours if hours > 0 else 0.0
            if first_solar_start_at is None and segment_solar_w >= _RUNTIME_SOLAR_ACTIVE_THRESHOLD_W:
                first_solar_start_at = current
            morning_support_threshold_w = max(
                _OVERNIGHT_MORNING_SUPPORT_SOLAR_MIN_W,
                demand_w * _OVERNIGHT_MORNING_SUPPORT_DEMAND_FACTOR,
            )
            solar_supports_morning = segment_solar_w >= morning_support_threshold_w
            useful_solar_threshold_w = max(
                _RUNTIME_SOLAR_ACTIVE_THRESHOLD_W,
                demand_w + _OVERNIGHT_USEFUL_SOLAR_MARGIN_W,
                demand_w * _OVERNIGHT_USEFUL_SOLAR_DEMAND_FACTOR,
            )
            solar_covers_house = segment_solar_w >= useful_solar_threshold_w
            segments.append(
                {
                    "start": current,
                    "end": segment_end,
                    "demand_kwh": segment_demand_kwh,
                    "solar_kwh": segment_solar_kwh,
                    "solar_supports_load": solar_supports_morning,
                }
            )
            is_pre_sunrise_segment = pre_sunrise_open
            demand_kwh += segment_demand_kwh
            solar_kwh += segment_solar_kwh
            cumulative_deficit_kwh += segment_demand_kwh - segment_solar_kwh
            maximum_deficit_kwh = max(maximum_deficit_kwh, cumulative_deficit_kwh)
            if useful_solar_start_at is None:
                maximum_deficit_before_useful_solar_kwh = max(
                    maximum_deficit_before_useful_solar_kwh,
                    cumulative_deficit_kwh,
                )
            if is_pre_sunrise_segment:
                pre_sunrise_demand_kwh += segment_demand_kwh
                pre_sunrise_solar_kwh += segment_solar_kwh
                pre_sunrise_net_need_kwh = max(
                    pre_sunrise_net_need_kwh,
                    cumulative_deficit_kwh,
                )
                if used_profile:
                    pre_sunrise_profile_bucket_count += 1
                else:
                    pre_sunrise_fallback_bucket_count += 1
            if used_profile:
                profile_bucket_count += 1
            else:
                fallback_bucket_count += 1
            if pre_sunrise_open and solar_supports_morning:
                pre_sunrise_open = False
                morning_support_start_at = current
            if useful_solar_start_at is None:
                if solar_covers_house:
                    useful_solar_consecutive_periods += 1
                    if useful_solar_consecutive_periods >= _OVERNIGHT_USEFUL_SOLAR_CONSECUTIVE_PERIODS:
                        useful_solar_start_at = segment_end
                        useful_solar_break_even_threshold_w = useful_solar_threshold_w
                else:
                    useful_solar_consecutive_periods = 0
            current = segment_end

        no_useful_solar_forecast = useful_solar_start_at is None
        daily_demand_kwh = max(
            0.0,
            (self._recorder_average_demand_w or fallback_demand_w) * 24 / 1000,
        )
        solar_to_demand_ratio = _solar_to_daily_demand_ratio(
            solar_kwh,
            daily_demand_kwh,
            demand_kwh,
        )
        comparable_daily_demand_kwh = max(daily_demand_kwh, demand_kwh)
        if no_useful_solar_forecast:
            base_pre_sunrise_solar_credit_factor = _OVERNIGHT_NO_USEFUL_SOLAR_CREDIT_FACTOR
            solar_credit_mode = "low_solar_day_partial_forecast_credit"
        elif solar_to_demand_ratio >= _OVERNIGHT_STRONG_SOLAR_RATIO:
            base_pre_sunrise_solar_credit_factor = _OVERNIGHT_STRONG_SOLAR_PRE_USEFUL_CREDIT_FACTOR
            solar_credit_mode = "strong_solar_pre_useful_ramp_credit"
        elif solar_to_demand_ratio >= _OVERNIGHT_BALANCED_SOLAR_RATIO:
            base_pre_sunrise_solar_credit_factor = _OVERNIGHT_BALANCED_SOLAR_PRE_USEFUL_CREDIT_FACTOR
            solar_credit_mode = "balanced_solar_pre_useful_ramp_credit"
        else:
            base_pre_sunrise_solar_credit_factor = _OVERNIGHT_PRE_USEFUL_SOLAR_CREDIT_FACTOR
            solar_credit_mode = "pre_useful_solar_ramp_partial_credit"
        adaptive_morning_adjustment = max(
            _OVERNIGHT_ADAPTIVE_MORNING_CREDIT_MIN,
            min(
                _OVERNIGHT_ADAPTIVE_MORNING_CREDIT_MAX,
                _as_float(
                    getattr(
                        self.coordinator,
                        "adaptive_morning_solar_credit_adjustment",
                        0.0,
                    ),
                    0.0,
                )
                or 0.0,
            ),
        )
        pre_sunrise_solar_credit_factor = max(
            0.45,
            min(0.95, base_pre_sunrise_solar_credit_factor + adaptive_morning_adjustment),
        )
        pre_sunrise_credited_solar_kwh = pre_sunrise_solar_kwh * pre_sunrise_solar_credit_factor
        pre_sunrise_guard_need_kwh = max(
            0.0,
            pre_sunrise_demand_kwh - pre_sunrise_credited_solar_kwh,
        )
        recent_morning_end_at = useful_solar_start_at or morning_support_start_at
        recent_morning_attrs = self._recent_morning_demand_uplift(
            start,
            recent_morning_end_at,
            profile_start,
            profile,
            fallback_demand_w,
        )
        recent_morning_uplift_kwh = (
            _as_float(recent_morning_attrs.get("recent_morning_demand_uplift_kwh"), 0.0)
            or 0.0
        )
        pre_sunrise_guard_need_kwh += recent_morning_uplift_kwh
        solar_capable_day = (
            not solar_unavailable
            and not no_useful_solar_forecast
            and solar_kwh >= _OVERNIGHT_SOLAR_CAPABLE_MIN_KWH
            and solar_to_demand_ratio >= _OVERNIGHT_SOLAR_CAPABLE_RATIO
        )
        solar_covers_day = solar_kwh >= comparable_daily_demand_kwh
        if solar_capable_day and solar_covers_day:
            required_start_energy_kwh = max(
                maximum_deficit_before_useful_solar_kwh + recent_morning_uplift_kwh,
                pre_sunrise_guard_need_kwh,
            )
            required_energy_basis = (
                "maximum_deficit_until_useful_solar_on_solar_capable_day"
            )
        else:
            required_start_energy_kwh = max(
                maximum_deficit_kwh + recent_morning_uplift_kwh,
                pre_sunrise_guard_need_kwh,
            )
            required_energy_basis = "maximum_peak_window_deficit"
        post_sunset_start_at: datetime | None = None
        post_sunset_need_kwh = 0.0
        last_solar_support_index: int | None = None
        for idx, segment in enumerate(segments):
            if segment["solar_supports_load"]:
                last_solar_support_index = idx
        if last_solar_support_index is not None and last_solar_support_index + 1 < len(segments):
            post_sunset_start_at = segments[last_solar_support_index]["end"]
            post_sunset_need_kwh = sum(
                max(0.0, segment["demand_kwh"] - segment["solar_kwh"])
                for segment in segments[last_solar_support_index + 1 :]
            )
        pre_sunrise_basis = (
            "no_sustained_useful_solar_forecast_with_partial_day_solar_credit"
            if no_useful_solar_forecast
            else "until_forecast_solar_materially_supports_morning_load_with_partial_early_solar_credit"
        )

        return {
            "method": "timed_solcast_forecast_minus_time_of_day_house_demand",
            "solar_forecast_source": (
                "Solar Unavailable override" if solar_unavailable else "Solcast detailed forecast file"
            ),
            "solar_forecast_path": None if solar_unavailable else self._forecast_cache_path,
            "projected_peak_house_demand_kwh": round(demand_kwh, 3),
            "projected_daily_house_demand_kwh": round(comparable_daily_demand_kwh, 3),
            "projected_peak_solar_kwh": round(solar_kwh, 3),
            "projected_solar_surplus_kwh": round(solar_surplus_kwh, 3),
            "solar_unavailable_override": solar_unavailable,
            "solar_override_status": "Batteries Only" if solar_unavailable else "Solar forecast active",
            "required_start_energy_kwh": round(required_start_energy_kwh, 3),
            "required_energy_basis": required_energy_basis,
            "solar_capable_day": solar_capable_day,
            "solar_covers_day": solar_covers_day,
            "whole_day_net_shortfall_kwh": round(
                max(0.0, comparable_daily_demand_kwh - solar_kwh),
                3,
            ),
            "post_sunset_need_kwh": round(post_sunset_need_kwh, 3),
            "post_sunset_start_at": (
                post_sunset_start_at.isoformat() if post_sunset_start_at else None
            ),
            "solar_capable_ratio": _OVERNIGHT_SOLAR_CAPABLE_RATIO,
            "solar_capable_min_kwh": _OVERNIGHT_SOLAR_CAPABLE_MIN_KWH,
            "maximum_cumulative_deficit_kwh": round(maximum_deficit_kwh, 3),
            "maximum_deficit_before_useful_solar_kwh": round(
                maximum_deficit_before_useful_solar_kwh,
                3,
            ),
            "pre_sunrise_need_kwh": round(pre_sunrise_guard_need_kwh, 3),
            "pre_sunrise_net_need_kwh": round(pre_sunrise_net_need_kwh, 3),
            "pre_sunrise_guard_need_kwh": round(pre_sunrise_guard_need_kwh, 3),
            "pre_sunrise_house_demand_kwh": round(pre_sunrise_demand_kwh, 3),
            "pre_sunrise_solar_kwh": round(pre_sunrise_solar_kwh, 3),
            "pre_sunrise_credited_solar_kwh": round(pre_sunrise_credited_solar_kwh, 3),
            "pre_sunrise_base_solar_credit_factor": base_pre_sunrise_solar_credit_factor,
            "pre_sunrise_solar_credit_factor": pre_sunrise_solar_credit_factor,
            "adaptive_morning_solar_credit_adjustment": round(adaptive_morning_adjustment, 3),
            "adaptive_morning_solar_credit_bounds": [
                _OVERNIGHT_ADAPTIVE_MORNING_CREDIT_MIN,
                _OVERNIGHT_ADAPTIVE_MORNING_CREDIT_MAX,
            ],
            **recent_morning_attrs,
            "recent_morning_demand_window_end_at": (
                recent_morning_end_at.isoformat() if recent_morning_end_at else None
            ),
            "no_useful_solar_forecast": no_useful_solar_forecast,
            "low_solar_day_credit_factor": _OVERNIGHT_NO_USEFUL_SOLAR_CREDIT_FACTOR,
            "balanced_solar_day_credit_factor": _OVERNIGHT_BALANCED_SOLAR_PRE_USEFUL_CREDIT_FACTOR,
            "strong_solar_day_credit_factor": _OVERNIGHT_STRONG_SOLAR_PRE_USEFUL_CREDIT_FACTOR,
            "solar_to_demand_ratio": round(solar_to_demand_ratio, 2),
            "balanced_solar_ratio": _OVERNIGHT_BALANCED_SOLAR_RATIO,
            "strong_solar_ratio": _OVERNIGHT_STRONG_SOLAR_RATIO,
            "solar_credit_mode": solar_credit_mode,
            "pre_sunrise_solar_start_at": (
                first_solar_start_at.isoformat() if first_solar_start_at else None
            ),
            "morning_support_start_at": (
                morning_support_start_at.isoformat() if morning_support_start_at else None
            ),
            "morning_support_threshold_w": (
                round(morning_support_threshold_w, 1)
                if morning_support_threshold_w
                else None
            ),
            "morning_support_solar_min_w": _OVERNIGHT_MORNING_SUPPORT_SOLAR_MIN_W,
            "morning_support_demand_factor": _OVERNIGHT_MORNING_SUPPORT_DEMAND_FACTOR,
            "useful_solar_start_at": useful_solar_start_at.isoformat() if useful_solar_start_at else None,
            "solar_break_even_at": useful_solar_start_at.isoformat() if useful_solar_start_at else None,
            "pre_sunrise_basis": pre_sunrise_basis,
            "useful_solar_consecutive_periods_required": _OVERNIGHT_USEFUL_SOLAR_CONSECUTIVE_PERIODS,
            "useful_solar_margin_w": _OVERNIGHT_USEFUL_SOLAR_MARGIN_W,
            "useful_solar_demand_factor": _OVERNIGHT_USEFUL_SOLAR_DEMAND_FACTOR,
            "useful_solar_threshold_w": (
                round(useful_solar_break_even_threshold_w, 1)
                if useful_solar_break_even_threshold_w
                else None
            ),
            "pre_sunrise_profile_buckets_used": pre_sunrise_profile_bucket_count,
            "pre_sunrise_fallback_buckets_used": pre_sunrise_fallback_bucket_count,
            "pre_sunrise_label": "Pre-Sunrise Need",
            "morning_pre_solar_shortfall_kwh": round(pre_sunrise_guard_need_kwh, 3),
            "morning_solar_start_at": (
                first_solar_start_at.isoformat() if first_solar_start_at else None
            ),
            "morning_solar_break_even_at": useful_solar_start_at.isoformat() if useful_solar_start_at else None,
            "morning_solar_active_threshold_w": _RUNTIME_SOLAR_ACTIVE_THRESHOLD_W,
            "demand_profile_buckets_used": profile_bucket_count,
            "fallback_demand_buckets_used": fallback_bucket_count,
            "fallback_demand_w": round(fallback_demand_w, 1),
            "_battery_flow_segments": [
                round(segment["solar_kwh"] - segment["demand_kwh"], 6)
                for segment in segments
            ],
        }

    def _fallback_projection_without_timed_forecast(
        self,
        start: datetime,
        end: datetime,
        now: datetime,
        fallback_demand_w: float,
        solar_unavailable: bool = False,
    ) -> dict[str, Any]:
        peak_demand_kwh = self._project_demand_energy_kwh(start, end, now, fallback_demand_w)
        morning_end = min(end, start + timedelta(hours=5))
        morning_gap_kwh = self._project_demand_energy_kwh(
            start,
            morning_end,
            now,
            fallback_demand_w,
        )
        raw_forecast_kwh = 0.0 if solar_unavailable else (self._state_energy_kwh(_SOLCAST_TOMORROW_ENTITY) or 0.0)
        forecast_kwh = raw_forecast_kwh
        daily_deficit_kwh = max(0.0, peak_demand_kwh - forecast_kwh)
        required_kwh = max(morning_gap_kwh, daily_deficit_kwh)
        return {
            "method": "daily_solcast_sensor_with_morning_gap_fallback",
            "solar_forecast_source": "Solar Unavailable override" if solar_unavailable else _SOLCAST_TOMORROW_ENTITY,
            "projected_peak_house_demand_kwh": round(peak_demand_kwh, 3),
            "projected_peak_solar_kwh": round(forecast_kwh, 3),
            "raw_projected_peak_solar_kwh": round(raw_forecast_kwh, 3),
            "projected_solar_surplus_kwh": None,
            "solar_unavailable_override": solar_unavailable,
            "solar_override_status": "Batteries Only" if solar_unavailable else "Solar forecast active",
            "pre_sunrise_need_kwh": round(morning_gap_kwh, 3),
            "pre_sunrise_net_need_kwh": round(morning_gap_kwh, 3),
            "pre_sunrise_guard_need_kwh": round(morning_gap_kwh, 3),
            "pre_sunrise_house_demand_kwh": round(morning_gap_kwh, 3),
            "pre_sunrise_solar_kwh": 0.0,
            "pre_sunrise_credited_solar_kwh": 0.0,
            "pre_sunrise_solar_credit_factor": _OVERNIGHT_PRE_USEFUL_SOLAR_CREDIT_FACTOR,
            "no_useful_solar_forecast": None,
            "low_solar_day_credit_factor": _OVERNIGHT_NO_USEFUL_SOLAR_CREDIT_FACTOR,
            "solar_credit_mode": "daily_sensor_fallback",
            "pre_sunrise_solar_start_at": None,
            "useful_solar_start_at": None,
            "solar_break_even_at": None,
            "pre_sunrise_basis": "fixed_morning_gap_without_timed_forecast",
            "useful_solar_consecutive_periods_required": _OVERNIGHT_USEFUL_SOLAR_CONSECUTIVE_PERIODS,
            "useful_solar_margin_w": _OVERNIGHT_USEFUL_SOLAR_MARGIN_W,
            "useful_solar_demand_factor": _OVERNIGHT_USEFUL_SOLAR_DEMAND_FACTOR,
            "useful_solar_threshold_w": None,
            "pre_sunrise_profile_buckets_used": None,
            "pre_sunrise_fallback_buckets_used": None,
            "pre_sunrise_label": "Pre-Sunrise Need",
            "morning_gap_demand_kwh": round(morning_gap_kwh, 3),
            "morning_pre_solar_shortfall_kwh": round(morning_gap_kwh, 3),
            "morning_solar_start_at": None,
            "morning_solar_break_even_at": None,
            "morning_solar_active_threshold_w": _RUNTIME_SOLAR_ACTIVE_THRESHOLD_W,
            "daily_deficit_kwh": round(daily_deficit_kwh, 3),
            "required_start_energy_kwh": round(required_kwh, 3),
            "fallback_demand_w": round(fallback_demand_w, 1),
        }

    def _project_demand_energy_kwh(
        self,
        start: datetime,
        end: datetime,
        now: datetime,
        fallback_demand_w: float,
    ) -> float:
        profile = self._profile_by_bucket()
        profile_start = self._recorder_profile_start or now
        interval = _RUNTIME_PROFILE_INTERVAL
        current = start
        total_kwh = 0.0
        while current < end:
            segment_end = min(end, current + interval)
            hours = (segment_end - current).total_seconds() / 3600
            demand_w, _used_profile = self._demand_w_for_time(current, profile_start, profile, fallback_demand_w)
            total_kwh += demand_w * hours / 1000
            current = segment_end
        return total_kwh

    def _recent_morning_demand_uplift(
        self,
        start: datetime,
        morning_end: datetime | None,
        profile_start: datetime,
        baseline_profile: dict[int, float],
        fallback_demand_w: float,
    ) -> dict[str, Any]:
        if morning_end is None or morning_end <= start:
            return {
                "recent_morning_demand_uplift_kwh": 0.0,
                "recent_morning_demand_status": "no_morning_window",
            }
        if not self._recorder_recent_morning_days:
            return {
                "recent_morning_demand_uplift_kwh": 0.0,
                "recent_morning_demand_status": "waiting_for_recent_history",
                "recent_morning_demand_days_used": 0,
            }

        baseline_kwh = self._profile_energy_between(
            start,
            morning_end,
            profile_start,
            baseline_profile,
            fallback_demand_w,
        )
        recent_values: list[float] = []
        recent_sources: list[dict[str, Any]] = []
        for day in self._recorder_recent_morning_days:
            buckets = day.get("profile_buckets")
            if not isinstance(buckets, dict) or not buckets:
                continue
            recent_kwh = self._profile_bucket_energy_between(start, morning_end, profile_start, buckets)
            if recent_kwh is None:
                continue
            recent_values.append(recent_kwh)
            recent_sources.append(
                {
                    "days_ago": day.get("days_ago"),
                    "source": day.get("source"),
                    "source_entity": day.get("source_entity"),
                    "energy_kwh": round(recent_kwh, 3),
                }
            )

        if len(recent_values) < _RUNTIME_RECENT_MORNING_MIN_DAYS:
            return {
                "recent_morning_demand_uplift_kwh": 0.0,
                "recent_morning_demand_status": "waiting_for_recent_history",
                "recent_morning_demand_days_used": len(recent_values),
                "recent_morning_demand_min_days": _RUNTIME_RECENT_MORNING_MIN_DAYS,
                "recent_morning_demand_baseline_kwh": round(baseline_kwh, 3),
                "recent_morning_demand_recent_days": recent_sources,
            }

        recent_average_kwh = sum(recent_values) / len(recent_values)
        raw_uplift_kwh = max(0.0, recent_average_kwh - baseline_kwh)
        capacity_kwh = _as_float(
            getattr(self.coordinator, "battery_capacity_kwh", 0.0),
            0.0,
        ) or 0.0
        uplift_cap_kwh = min(
            _OVERNIGHT_RECENT_MORNING_UPLIFT_MAX_KWH,
            max(0.0, capacity_kwh * _OVERNIGHT_RECENT_MORNING_UPLIFT_CAPACITY_FACTOR),
        )
        uplift_kwh = min(raw_uplift_kwh, uplift_cap_kwh)
        if uplift_kwh < _OVERNIGHT_RECENT_MORNING_UPLIFT_MIN_KWH:
            uplift_kwh = 0.0

        status = "recent_morning_uplift_applied" if uplift_kwh > 0 else "normal_recent_morning_demand"
        return {
            "recent_morning_demand_uplift_kwh": round(uplift_kwh, 3),
            "recent_morning_demand_raw_uplift_kwh": round(raw_uplift_kwh, 3),
            "recent_morning_demand_status": status,
            "recent_morning_demand_baseline_kwh": round(baseline_kwh, 3),
            "recent_morning_demand_recent_average_kwh": round(recent_average_kwh, 3),
            "recent_morning_demand_days_used": len(recent_values),
            "recent_morning_demand_min_days": _RUNTIME_RECENT_MORNING_MIN_DAYS,
            "recent_morning_demand_cap_kwh": round(uplift_cap_kwh, 3),
            "recent_morning_demand_min_uplift_kwh": _OVERNIGHT_RECENT_MORNING_UPLIFT_MIN_KWH,
            "recent_morning_demand_recent_days": recent_sources,
        }

    def _profile_energy_between(
        self,
        start: datetime,
        end: datetime,
        profile_start: datetime,
        profile: dict[int, float],
        fallback_demand_w: float,
    ) -> float:
        total_kwh = 0.0
        current = start
        while current < end:
            segment_end = min(end, current + _RUNTIME_PROFILE_INTERVAL)
            demand_w, _used_profile = self._demand_w_for_time(
                current,
                profile_start,
                profile,
                fallback_demand_w,
            )
            total_kwh += demand_w * (segment_end - current).total_seconds() / 3_600_000
            current = segment_end
        return max(0.0, total_kwh)

    def _profile_bucket_energy_between(
        self,
        start: datetime,
        end: datetime,
        profile_start: datetime,
        buckets: dict[int, dict[str, float]],
    ) -> float | None:
        total_kwh = 0.0
        matched = False
        current = start
        horizon_seconds = _RUNTIME_PROFILE_HORIZON.total_seconds()
        interval_seconds = _RUNTIME_PROFILE_INTERVAL.total_seconds()
        while current < end:
            segment_end = min(end, current + _RUNTIME_PROFILE_INTERVAL)
            offset_seconds = (current - profile_start).total_seconds() % horizon_seconds
            bucket_index = int(offset_seconds // interval_seconds)
            bucket = buckets.get(bucket_index)
            if bucket is not None and bucket.get("duration_seconds", 0.0) > 0:
                average_w = bucket["watt_seconds"] / bucket["duration_seconds"]
                total_kwh += average_w * (segment_end - current).total_seconds() / 3_600_000
                matched = True
            current = segment_end
        return total_kwh if matched else None

    def _profile_by_bucket(self) -> dict[int, float]:
        profile: dict[int, float] = {}
        for entry in self._recorder_demand_profile:
            try:
                bucket = int(entry["bucket"])
                watts = float(entry["average_w"])
            except (KeyError, TypeError, ValueError):
                continue
            if watts > 0:
                profile[bucket] = watts
        return profile

    def _demand_w_for_time(
        self,
        sample_time: datetime,
        profile_start: datetime,
        profile: dict[int, float],
        fallback_demand_w: float,
    ) -> tuple[float, bool]:
        if profile:
            interval_seconds = _RUNTIME_PROFILE_INTERVAL.total_seconds()
            offset_seconds = (sample_time - profile_start).total_seconds() % _RUNTIME_PROFILE_HORIZON.total_seconds()
            bucket = int(offset_seconds // interval_seconds)
            demand_w = profile.get(bucket)
            if demand_w is not None:
                return max(0.0, demand_w), True
        return max(0.0, fallback_demand_w), False

    def _forecast_periods(
        self,
        forecasts: list[dict[str, Any]],
        start: datetime,
        end: datetime,
    ) -> list[tuple[datetime, datetime, float]]:
        periods: list[tuple[datetime, datetime, float]] = []
        for item in forecasts:
            period_start = _parse_datetime(item.get("period_start"))
            forecast_kw = _as_float(item.get("pv_estimate"), 0.0) or 0.0
            if period_start is None or forecast_kw <= 0:
                continue
            period_end = period_start + _FORECAST_PERIOD
            if period_end <= start or period_start >= end:
                continue
            periods.append((period_start, period_end, forecast_kw))
        return periods

    @staticmethod
    def _solar_kwh_for_segment(
        segment_start: datetime,
        segment_end: datetime,
        forecast_periods: list[tuple[datetime, datetime, float]],
    ) -> float:
        total_kwh = 0.0
        for period_start, period_end, forecast_kw in forecast_periods:
            overlap_start = max(segment_start, period_start)
            overlap_end = min(segment_end, period_end)
            if overlap_end <= overlap_start:
                continue
            total_kwh += forecast_kw * (overlap_end - overlap_start).total_seconds() / 3600
        return total_kwh

    def _load_solcast_forecasts(self) -> list[dict[str, Any]]:
        self._schedule_solcast_forecast_refresh()
        return self._forecast_cache

    def _schedule_solcast_forecast_refresh(self) -> None:
        now = datetime.now(UTC)
        if self._forecast_cache_refreshing:
            return
        if (
            self._forecast_cache_loaded_at is not None
            and now - self._forecast_cache_loaded_at < _SOLCAST_FILE_REFRESH_INTERVAL
        ):
            return
        self._forecast_cache_refreshing = True
        self.hass.async_create_task(self._async_refresh_solcast_forecasts())

    async def _async_refresh_solcast_forecasts(self) -> None:
        paths = [self.hass.config.path(relative_path) for relative_path in _SOLCAST_DETAILED_FORECAST_PATHS]
        try:
            result = await self.hass.async_add_executor_job(
                _read_solcast_forecast_file,
                paths,
                self._forecast_cache_path,
                self._forecast_cache_mtime,
            )
            self._forecast_cache_loaded_at = datetime.now(UTC)
            if result is not None:
                path, mtime, forecasts = result
                self._forecast_cache_path = path
                self._forecast_cache_mtime = mtime
                if forecasts:
                    self._forecast_cache = forecasts
        finally:
            self._forecast_cache_refreshing = False

    def _state_energy_kwh(self, entity_id: str) -> float | None:
        value = _state_float(self.hass, entity_id)
        if value is None:
            return None
        state = self.hass.states.get(entity_id)
        unit = (state.attributes.get("unit_of_measurement") if state else "") or ""
        if unit.lower() == "wh":
            return value / 1000
        return value


class AeccFirmwareSensor(CoordinatorEntity[AeccBatteryCoordinator], SensorEntity):
    """Firmware version from DeviceManagement probe (supported on some AECC devices)."""

    _attr_has_entity_name = True
    _attr_name = "Firmware Version"
    _attr_icon = "mdi:chip"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: AeccBatteryCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._config_entry = config_entry
        self._attr_unique_id = f"{config_entry.entry_id}_firmware_version"

    @property
    def device_info(self) -> DeviceInfo:
        return self.coordinator.device_info

    @property
    def native_value(self) -> str | None:
        return self.coordinator.firmware_version

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "device_serial": self.coordinator.device_serial,
            "model_code": self.coordinator.device_model_code,
            "hardware_version": self.coordinator.device_hardware_version,
            "device_clock": self.coordinator.device_clock,
            "sdk_version": self.coordinator.device_sdk_version,
            "wifi_rssi_dbm": self.coordinator.wifi_rssi_dbm,
            "topology_device_count": self.coordinator.topology_device_count,
            "topology_reported_count": self.coordinator.topology_reported_count,
            "inverter_count": self.coordinator.inverter_count,
            "master_serial": self.coordinator.master_serial,
            "executor_serials": self.coordinator.executor_serials,
            "meter_serial": self.coordinator.meter_serial,
            "meter_name": self.coordinator.meter_name,
            "system_topology": self.coordinator.system_topology,
        }


class AeccWifiSignalSensor(
    CoordinatorEntity[AeccBatteryCoordinator],
    SensorEntity,
):
    """User-friendly Wi-Fi signal strength for the master PS240."""

    _attr_has_entity_name = True
    _attr_name = "Wi-Fi Signal"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: AeccBatteryCoordinator, config_entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._config_entry = config_entry
        self._attr_unique_id = f"{config_entry.entry_id}_wifi_signal"

    @property
    def device_info(self) -> DeviceInfo:
        return self.coordinator.device_info

    @property
    def available(self) -> bool:
        return self.coordinator.wifi_rssi_dbm is not None

    @property
    def native_value(self) -> int | None:
        rssi = self.coordinator.wifi_rssi_dbm
        if rssi is None:
            return None
        return int(max(0, min(100, round((rssi + 100) * 2))))

    @property
    def icon(self) -> str:
        percentage = self.native_value
        if percentage is None or percentage < 25:
            return "mdi:wifi-strength-outline"
        if percentage < 50:
            return "mdi:wifi-strength-1"
        if percentage < 75:
            return "mdi:wifi-strength-2"
        return "mdi:wifi-strength-4"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        rssi = self.coordinator.wifi_rssi_dbm
        if rssi is None:
            quality = "Unavailable"
        elif rssi >= -50:
            quality = "Excellent"
        elif rssi >= -60:
            quality = "Very good"
        elif rssi >= -67:
            quality = "Good"
        elif rssi >= -70:
            quality = "Fair"
        elif rssi >= -80:
            quality = "Weak"
        else:
            quality = "Very weak"
        return {
            "quality": quality,
            "signal_dbm": rssi,
            "device_role": "Master",
            "note": "Percentage is a user-friendly conversion of the raw Wi-Fi signal.",
        }
