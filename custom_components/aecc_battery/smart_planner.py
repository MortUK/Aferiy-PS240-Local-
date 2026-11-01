"""Pure energy and SOC calculations used by the SMART overnight planner."""

from __future__ import annotations

import math

FULL_SOC = 100.0
MORNING_CREDIT_TO_HANDOVER_SOC = 20.0
MORNING_HANDOVER_ADJUSTMENT_MAX_SOC = 5.0


def compose_required_usable_energy_kwh(
    required_battery_kwh: float,
    buffer_kwh: float,
    confidence_adjustment_kwh: float,
    adaptive_target_adjustment_kwh: float,
) -> float:
    """Apply adaptive corrections to demand without consuming safety headroom."""
    adjusted_demand_kwh = max(
        0.0,
        required_battery_kwh + adaptive_target_adjustment_kwh,
    )
    return max(
        0.0,
        adjusted_demand_kwh + buffer_kwh + confidence_adjustment_kwh,
    )


def protected_morning_bridge_usable_energy_kwh(
    base_required_battery_kwh: float,
    buffer_kwh: float,
    confidence_adjustment_kwh: float,
    positive_target_adjustment_kwh: float,
    morning_handover_adjustment_kwh: float,
    solar_forecast_shortfall_kwh: float,
) -> float:
    """Keep downward learning from consuming the bridge or its safety margin."""
    return sum(
        max(0.0, value)
        for value in (
            base_required_battery_kwh,
            buffer_kwh,
            confidence_adjustment_kwh,
            positive_target_adjustment_kwh,
            morning_handover_adjustment_kwh,
            solar_forecast_shortfall_kwh,
        )
    )


def solar_to_daily_demand_ratio(
    solar_forecast_kwh: float,
    daily_house_demand_kwh: float,
    peak_window_demand_kwh: float,
) -> float:
    """Compare a full-day solar forecast with a matching full-day demand estimate."""
    comparable_demand_kwh = max(
        0.0,
        daily_house_demand_kwh,
        peak_window_demand_kwh,
    )
    if comparable_demand_kwh <= 0:
        return 0.0
    return max(0.0, solar_forecast_kwh) / comparable_demand_kwh


def maximum_cumulative_solar_surplus_kwh(
    net_energy_segments: object,
) -> float | None:
    """Return the most battery headroom solar needs at any point in a timed forecast.

    Each segment is solar generation minus house demand. Deficit periods can
    create battery room before later surplus periods, so summing every positive
    segment would overstate the headroom needed at the start of the day.
    """
    if not isinstance(net_energy_segments, list):
        return None

    cumulative_net_kwh = 0.0
    maximum_cumulative_surplus_kwh = 0.0
    for segment_kwh in net_energy_segments:
        try:
            value = float(segment_kwh)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value):
            continue
        cumulative_net_kwh += value
        maximum_cumulative_surplus_kwh = max(
            maximum_cumulative_surplus_kwh,
            cumulative_net_kwh,
        )
    return maximum_cumulative_surplus_kwh


def planned_handover_floor_soc(
    reserve_soc: float,
    configured_buffer_soc: float,
) -> float:
    """Return the intended minimum SOC when useful solar takes over."""
    return min(
        FULL_SOC,
        max(0.0, reserve_soc) + max(0.0, configured_buffer_soc),
    )


def effective_adaptive_target_adjustment_soc(
    requested_adjustment_soc: float,
    _protect_solar_handover_buffer: bool,
) -> float:
    """Apply adaptive target learning; the explicit handover floor stays separate."""
    # The caller independently enforces reserve plus configured buffer, so an
    # adaptive correction can never consume the user's protected SOC floor.
    return requested_adjustment_soc


def morning_handover_accuracy_adjustment_soc(
    adaptive_morning_solar_credit_adjustment: float,
) -> float:
    """Convert learned morning under-runs into protected target headroom."""
    return min(
        MORNING_HANDOVER_ADJUSTMENT_MAX_SOC,
        max(
            0.0,
            -adaptive_morning_solar_credit_adjustment * MORNING_CREDIT_TO_HANDOVER_SOC,
        ),
    )
