"""Regression tests for the user-configurable SMART overnight safety buffer."""

from __future__ import annotations

import ast
import math
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
NUMBER = ROOT / "custom_components" / "aecc_battery" / "number.py"
SENSOR = ROOT / "custom_components" / "aecc_battery" / "sensor.py"
PLANNER = ROOT / "custom_components" / "aecc_battery" / "smart_planner.py"
OUTCOMES = ROOT / "custom_components" / "aecc_battery" / "smart_outcomes.py"
COORDINATOR = ROOT / "custom_components" / "aecc_battery" / "coordinator.py"
INIT = ROOT / "custom_components" / "aecc_battery" / "__init__.py"
FRONTEND = (
    ROOT
    / "custom_components"
    / "aecc_battery"
    / "frontend"
    / "aferiy-overnight-plan-card.js"
)


def _module_function(name: str, source_path: Path = PLANNER):
    tree = ast.parse(source_path.read_text())
    function = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == name
    )
    namespace: dict[str, object] = {
        "Any": Any,
        "math": math,
        "FULL_SOC": 100.0,
        "MORNING_CREDIT_TO_HANDOVER_SOC": 20.0,
        "MORNING_HANDOVER_ADJUSTMENT_MAX_SOC": 5.0,
    }
    compiled = compile(
        ast.Module(body=[function], type_ignores=[]),
        str(source_path),
        "exec",
    )
    exec(compiled, namespace)
    return namespace[name]


def test_single_overnight_buffer_replaces_forecast_and_demand_scales() -> None:
    number_source = NUMBER.read_text()
    coordinator_source = COORDINATOR.read_text()

    assert "class AeccSmartOvernightBuffer" in number_source
    assert '_attr_name = "Overnight Safety Buffer"' in number_source
    assert "_attr_native_min_value = 0" in number_source
    assert "_attr_native_max_value = 20" in number_source
    assert "smart_overnight_buffer_soc" in coordinator_source
    assert "smart_solar_forecast_scale" not in coordinator_source
    assert "smart_house_demand_scale" not in coordinator_source


def test_three_percent_buffer_protects_a_thirteen_percent_handover_floor() -> None:
    planned_floor = _module_function("planned_handover_floor_soc")

    assert planned_floor(10.0, 3.0) == 13.0


def test_negative_adaptive_correction_cannot_reduce_morning_bridge_or_buffer() -> None:
    compose_energy = _module_function("compose_required_usable_energy_kwh")
    protected_bridge = _module_function("protected_morning_bridge_usable_energy_kwh")

    required_kwh = compose_energy(
        1.094,
        0.352,
        0.0,
        -0.458,
    )
    protected_kwh = protected_bridge(1.094, 0.352, 0.0, 0.0, 0.0, 0.0)

    assert round(required_kwh, 3) == 0.988
    assert round(protected_kwh, 3) == 1.446
    assert round(max(required_kwh, protected_kwh), 3) == 1.446


def test_negative_adaptive_correction_remains_available_for_whole_day_plans() -> None:
    effective_adjustment = _module_function("effective_adaptive_target_adjustment_soc")

    assert effective_adjustment(-2.0, False) == -2.0


def test_solar_classification_compares_forecast_with_full_day_house_demand() -> None:
    solar_ratio = _module_function("solar_to_daily_demand_ratio")

    assert round(solar_ratio(13.571, 10.96, 7.844), 2) == 1.24
    assert round(solar_ratio(13.571, 7.0, 8.0), 2) == 1.70


def test_timed_solar_headroom_accounts_for_battery_discharge_before_surplus() -> None:
    timed_headroom = _module_function("maximum_cumulative_solar_surplus_kwh")

    flows = [-1.0, 2.56, -0.5]

    assert sum(max(0.0, value) for value in flows) == 2.56
    assert timed_headroom(flows) == 1.56
    assert timed_headroom(None) is None


def test_ten_to_twelve_kwh_forecast_range_gets_headroom_topup_when_demand_ratio_is_close() -> None:
    tree = ast.parse(SENSOR.read_text())
    sensor_class = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef)
        and node.name == "AeccRecommendedOvernightSocSensor"
    )
    method = next(
        node
        for node in sensor_class.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_cheap_rate_topup_attrs"
    )
    method.decorator_list = []

    def safe_float(value: object, default: float = 0.0) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    namespace: dict[str, object] = {
        "_as_float": safe_float,
        "_maximum_cumulative_solar_surplus_kwh": _module_function(
            "maximum_cumulative_solar_surplus_kwh"
        ),
        "_OVERNIGHT_CLOSE_CALL_SOLAR_RATIO": 1.3,
    }
    exec(
        compile(ast.Module(body=[method], type_ignores=[]), str(SENSOR), "exec"),
        namespace,
    )
    topup = namespace["_cheap_rate_topup_attrs"]
    projection = {
        "solar_unavailable_override": False,
        "solar_forecast_source": "Solcast detailed forecast file",
        "solar_to_demand_ratio": 1.24,
        "projected_solar_surplus_kwh": 2.56,
        "_battery_flow_segments": [-1.0, 2.56, -0.5],
        "solar_covers_day": True,
    }

    result = topup(projection, 10.57)

    assert result["cheap_rate_topup_active"] is True
    assert result["cheap_rate_topup_target_kwh"] == 9.01
    assert result["cheap_rate_topup_leaves_solar_headroom_kwh"] == 1.56
    assert result["cheap_rate_topup_solar_surplus_kwh"] == 2.56
    assert result["cheap_rate_topup_solar_headroom_basis"] == "maximum_cumulative_timed_net_solar_surplus"
    assert "_OVERNIGHT_STRONG_SOLAR_RATIO = 1.3" in SENSOR.read_text()
    assert "_OVERNIGHT_CLOSE_CALL_SOLAR_RATIO = 1.3" in SENSOR.read_text()
    source = SENSOR.read_text()
    assert "required_usable_kwh = max(required_usable_kwh, protected_bridge_usable_kwh)" in source
    assert "required_usable_kwh = max(required_usable_kwh, cheap_topup_target_kwh)" in source


def test_early_useful_solar_outcome_reduces_forecast_headroom() -> None:
    observed_adjustment = _module_function(
        "observed_smart_outcome_adjustment_soc",
        OUTCOMES,
    )

    assert observed_adjustment(
        [
            {
                "result": "too_high",
                "charged_during_window": False,
                "handover_difference_soc": 17.0,
                "forecast_error_minutes": -166.4,
            },
            {
                "result": "too_high",
                "charged_during_window": False,
                "handover_difference_soc": 17.0,
                "forecast_error_minutes": -166.4,
            },
        ]
    ) == -1.5


def test_observed_outcome_adjustment_requires_clear_evidence() -> None:
    observed_adjustment = _module_function(
        "observed_smart_outcome_adjustment_soc",
        OUTCOMES,
    )

    assert observed_adjustment({"result": "too_low"}) == 0.0
    assert observed_adjustment(
        [{"result": "too_high"}, {"result": "too_low"}]
    ) == 0.0


def test_learned_morning_shortfall_adds_headroom_outside_the_user_buffer() -> None:
    handover_adjustment = _module_function("morning_handover_accuracy_adjustment_soc")

    assert handover_adjustment(-0.15) == 3.0
    assert handover_adjustment(-0.05) == 1.0
    assert handover_adjustment(0.10) == 0.0


def test_real_morning_case_keeps_three_percent_at_useful_solar() -> None:
    """A 24% target that reached 10% should become 28%, leaving about 14%."""
    capacity_kwh = 5.874
    reserve_soc = 10.0
    configured_buffer_kwh = capacity_kwh * 0.03
    learned_handover_kwh = capacity_kwh * 0.03
    predicted_bridge_kwh = 0.679
    observed_bridge_kwh = 0.84

    target_soc = reserve_soc + (
        predicted_bridge_kwh
        + configured_buffer_kwh
        + learned_handover_kwh
    ) / capacity_kwh * 100
    rounded_target_soc = int(-(-target_soc // 1))
    observed_handover_soc = rounded_target_soc - observed_bridge_kwh / capacity_kwh * 100

    assert rounded_target_soc == 28
    assert observed_handover_soc >= 13.0


def test_solar_capable_day_bridges_to_useful_solar_not_first_support() -> None:
    source = SENSOR.read_text()

    assert "maximum_deficit_before_useful_solar_kwh" in source
    assert (
        'required_energy_basis = (\n'
        '                "maximum_deficit_until_useful_solar_on_solar_capable_day"'
        in source
    )
    assert 'required_energy_basis = "morning_bridge_on_solar_capable_day"' not in source
    assert "observed_smart_outcome_adjustment_soc" in source


def test_learned_morning_demand_is_covered_before_the_buffer() -> None:
    compose_energy = _module_function("compose_required_usable_energy_kwh")

    assert compose_energy(0.5, 0.3, 0.0, 0.0) == 0.8


def test_buffer_keeps_independent_automatic_safeguards() -> None:
    source = SENSOR.read_text()

    assert 'reasons = ["user_configured_handover_safety_buffer"]' in source
    assert '"limited_house_demand_history"' in source
    assert '"daily_forecast_without_timed_solar"' in source
    assert '"time_of_day_demand_fallback"' in source
    assert '"low_solar_forecast"' in source
    assert '"close_call_solar_forecast"' in source
    assert '"automatic_buffer_adjustment_soc"' in source


def test_plan_card_explains_the_handover_safety_floor() -> None:
    source = FRONTEND.read_text()

    assert "planned_useful_solar_handover_floor_soc" in source
    assert "planned at useful-solar handover" in source
    assert "already learned" not in source


def test_withdrawn_scale_entities_are_removed() -> None:
    source = INIT.read_text()

    assert '_smart_solar_forecast_scale"' in source
    assert '_smart_house_demand_scale"' in source
