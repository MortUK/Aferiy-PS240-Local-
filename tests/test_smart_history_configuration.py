"""Regression tests for SMART History duration and weighting."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SENSOR = ROOT / "custom_components" / "aecc_battery" / "sensor.py"
COORDINATOR = ROOT / "custom_components" / "aecc_battery" / "coordinator.py"


def _module_constants(source_path: Path) -> dict[str, object]:
    constants: dict[str, object] = {}
    tree = ast.parse(source_path.read_text())
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Name):
            continue
        try:
            constants[target.id] = ast.literal_eval(node.value)
        except (TypeError, ValueError):
            continue
    return constants


def test_smart_history_uses_30_day_model_with_35_day_retention() -> None:
    constants = _module_constants(SENSOR)

    assert constants["_RUNTIME_RECORDER_HISTORY_DAYS"] == 30
    assert constants["_RUNTIME_RECORDER_RETENTION_DAYS"] == 35
    assert constants["_RUNTIME_RECORDER_PRIMARY_OCCUPIED_DAYS"] == 7
    assert constants["_RUNTIME_RECORDER_OLDER_DAY_WEIGHT_FACTOR"] == 0.1


def test_smart_history_initial_status_uses_30_day_lookback() -> None:
    source = COORDINATOR.read_text()

    assert '"recorder_history_lookback_days": 30' in source
    assert '"recorder_retention_days": 35' in source


def test_smart_history_weights_accepted_days_after_filtering() -> None:
    source = SENSOR.read_text()
    filter_position = source.index(
        "daily_averages, rejected_daily_averages = self._filter_runtime_history_days"
    )
    weighting_position = source.index(
        "self._apply_history_day_weights(daily_averages, local_now)"
    )

    assert weighting_position > filter_position


def test_recent_week_dominates_history_from_the_reported_away_period() -> None:
    tree = ast.parse(SENSOR.read_text())
    sensor_class = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef)
        and node.name == "AeccRuntimeAtCurrentHouseDemandSensor"
    )
    method = next(
        node
        for node in sensor_class.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "_history_day_weight"
    )
    method.decorator_list = []
    namespace = {
        "_RUNTIME_RECORDER_MIN_DAY_WEIGHT": 0.35,
        "_RUNTIME_RECORDER_RECENCY_DECAY": 0.9,
        "_RUNTIME_RECORDER_PRIMARY_OCCUPIED_DAYS": 7,
        "_RUNTIME_RECORDER_OLDER_DAY_WEIGHT_FACTOR": 0.1,
        "_RUNTIME_RECORDER_SAME_WEEKDAY_BOOST": 1.25,
    }
    exec(compile(ast.Module(body=[method], type_ignores=[]), str(SENSOR), "exec"), namespace)
    weight_day = namespace["_history_day_weight"]
    target = datetime(2026, 10, 29, tzinfo=timezone.utc)

    recent_weight, _ = weight_day(7, target - timedelta(days=7), target)
    older_weight, reasons = weight_day(8, target - timedelta(days=8), target)

    assert recent_weight == 0.664
    assert older_weight == 0.048
    assert "older_history_fallback" in reasons


def test_occupied_history_profile_is_lifted_to_daily_floor_after_low_usage_period() -> None:
    source = SENSOR.read_text()

    assert "recorder_history_floor_applied" in source
    assert "occupied_house_profile_below_daily_floor_after_low_usage_period" in source
    assert "average_window_energy_kwh < _OCCUPIED_DAILY_DEMAND_FLOOR_KWH" in source


def test_smart_history_includes_the_latest_complete_rolling_day() -> None:
    source = SENSOR.read_text()

    assert "range(1, _RUNTIME_RECORDER_HISTORY_DAYS + 1)" in source
    assert '"recorder_history_uses_complete_rolling_days": True' in source
    assert '"recorder_history_excludes_current_day": True' not in source


def test_house_demand_daily_prefers_the_config_entry_entity() -> None:
    source = SENSOR.read_text()
    method = source.split("def _house_demand_daily_entity_id", 1)[1].split(
        "\n    def ",
        1,
    )[0]

    assert "registry.async_get_entity_id" in method
    assert 'f"{self._config_entry.entry_id}_house_demand_daily"' in method
    assert "return entity_id or _HOUSE_DEMAND_DAILY_ENTITY_FALLBACK" in method
