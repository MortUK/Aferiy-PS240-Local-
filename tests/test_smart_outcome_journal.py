"""Regression tests for the compact SMART overnight outcome journal."""

from __future__ import annotations

import ast
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
COORDINATOR = ROOT / "custom_components" / "aecc_battery" / "coordinator.py"
OUTCOMES = ROOT / "custom_components" / "aecc_battery" / "smart_outcomes.py"
SENSOR = ROOT / "custom_components" / "aecc_battery" / "sensor.py"
DIAGNOSTICS = ROOT / "custom_components" / "aecc_battery" / "diagnostics.py"
FRONTEND = (
    ROOT
    / "custom_components"
    / "aecc_battery"
    / "frontend"
    / "aferiy-overnight-plan-card.js"
)
UTC = timezone.utc


def _outcome_function():
    tree = ast.parse(OUTCOMES.read_text())
    function = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "smart_outcome_result"
    )
    namespace: dict[str, object] = {
        "Any": object,
        "datetime": datetime,
        "math": math,
        "SOLAR_FORECAST_MIN_COMPARABLE_KWH": 4.0,
        "SOLAR_FORECAST_SHORTFALL_THRESHOLD": 0.15,
        "SOLAR_FORECAST_ADJUSTMENT_RATIO_SCALE": 20.0,
        "SOLAR_FORECAST_ADJUSTMENT_MAX_SOC": 3.0,
    }
    compiled = compile(
        ast.Module(body=[function], type_ignores=[]),
        str(OUTCOMES),
        "exec",
    )
    exec(compiled, namespace)
    return namespace["smart_outcome_result"]


def test_late_solar_explains_a_low_handover() -> None:
    classify = _outcome_function()
    forecast = datetime(2026, 8, 8, 7, 30, tzinfo=UTC)
    actual = forecast + timedelta(minutes=45)

    result = classify(13.0, 10.0, 40.0, 40.0, forecast, actual)

    assert result["result"] == "too_low"
    assert result["likely_cause"] == "useful_solar_later_than_forecast"
    assert result["handover_difference_soc"] == -3.0
    assert result["forecast_error_minutes"] == 45.0


def test_missed_locked_target_takes_priority() -> None:
    classify = _outcome_function()
    forecast = datetime(2026, 8, 8, 7, 30, tzinfo=UTC)

    result = classify(13.0, 9.0, 35.0, 40.0, forecast, forecast)

    assert result["result"] == "too_low"
    assert result["likely_cause"] == "locked_target_not_reached"
    assert result["locked_target_shortfall_at_off_peak_end_soc"] == 5.0


def test_handover_within_two_percent_is_about_right() -> None:
    classify = _outcome_function()
    handover = datetime(2026, 8, 8, 8, 0, tzinfo=UTC)

    result = classify(13.0, 12.0, 40.0, 40.0, handover, handover)

    assert result["result"] == "about_right"
    assert result["likely_cause"] == "within_tolerance"


def test_forecast_shortfall_learning_is_repeated_bounded_and_curtailment_aware() -> None:
    tree = ast.parse(OUTCOMES.read_text())
    function = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "observed_solar_forecast_shortfall_adjustment_soc"
    )
    namespace: dict[str, object] = {
        "Any": object,
        "math": math,
        "SOLAR_FORECAST_MIN_COMPARABLE_KWH": 4.0,
        "SOLAR_FORECAST_SHORTFALL_THRESHOLD": 0.15,
        "SOLAR_FORECAST_ADJUSTMENT_RATIO_SCALE": 20.0,
        "SOLAR_FORECAST_ADJUSTMENT_MAX_SOC": 3.0,
    }
    exec(
        compile(ast.Module(body=[function], type_ignores=[]), str(OUTCOMES), "exec"),
        namespace,
    )
    adjust = namespace["observed_solar_forecast_shortfall_adjustment_soc"]
    miss = {
        "status": "complete",
        "curtailed": False,
        "forecast_kwh": 10.0,
        "actual_kwh": 7.8,
    }

    assert adjust([miss]) == 0.0
    assert adjust([miss, miss]) == 1.4
    assert adjust([miss, miss, {**miss, "forecast_kwh": 10.0, "actual_kwh": 0.0}]) == 3.0
    assert adjust([miss, {**miss, "curtailed": True}]) == 0.0
    assert adjust([miss, {**miss, "status": "skipped_incomplete_day"}]) == 0.0


def test_journal_is_persisted_capped_and_diagnostic_only() -> None:
    coordinator_source = COORDINATOR.read_text()
    sensor_source = SENSOR.read_text()
    diagnostics_source = DIAGNOSTICS.read_text()
    frontend_source = FRONTEND.read_text()

    outcome_source = OUTCOMES.read_text()
    assert "SMART_OUTCOME_HISTORY_LIMIT = 60" in outcome_source
    assert '"smart_outcome_history": self._smart_outcome_history' in coordinator_source
    assert "SMART_OUTCOME_SOLAR_CONFIRM_SECONDS = 60" in outcome_source
    assert "_smart_outcome_solar_candidate_soc" in outcome_source
    assert "class SmartOutcomeTrackingMixin" in outcome_source
    assert "latest_smart_overnight_outcome" in sensor_source
    assert '"smart_overnight_outcomes": smart_outcomes_section' in diagnostics_source
    assert '"smart_solar_forecast_history": self._smart_solar_forecast_history' in coordinator_source
    assert '"skipped_likely_curtailment"' in outcome_source
    assert '"observed_solar_forecast_shortfall_adjustment_soc"' in sensor_source
    assert '"solar_forecast_history": coordinator.smart_solar_forecast_history' in diagnostics_source
    assert "Last SMART morning" in frontend_source
    assert "latest_smart_overnight_outcome" in frontend_source
    assert "soc_at_actual_useful_solar == null" in frontend_source
