"""Regression tests for overnight scheduler, register readback, and TCP hygiene."""

from __future__ import annotations

import ast
import asyncio
from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
import textwrap


ROOT = Path(__file__).resolve().parents[1]
COORDINATOR = ROOT / "custom_components" / "aecc_battery" / "coordinator.py"
SENSOR = ROOT / "custom_components" / "aecc_battery" / "sensor.py"
TCP_CLIENT = ROOT / "custom_components" / "aecc_battery" / "tcp_client.py"
UTC = timezone.utc


def _coordinator_subject():
    tree = ast.parse(COORDINATOR.read_text())
    coordinator = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "AeccBatteryCoordinator"
    )
    method_names = {
        "_overnight_charge_to_target",
        "_overnight_restore",
        "_clear_overnight_locked_target",
        "_remember_overnight_plan",
        "_ensure_morning_accuracy_tracker",
        "_start_smart_outcome",
        "_set_overnight_status",
        "_record_overnight_accuracy_if_due",
        "_update_adaptive_overnight_target",
        "_reserve_floor_soc_for_plan",
        "_safe_float",
        "_clamp_float",
    }
    methods = [
        node
        for node in coordinator.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name in method_names
    ]
    class_body = "\n\n".join(textwrap.indent(ast.unparse(node), "    ") for node in methods)
    namespace: dict[str, object] = {}
    exec(
        "from __future__ import annotations\n"
        "from datetime import datetime, timezone\n"
        "UTC = timezone.utc\n"
        "from typing import Any\n"
        "DEFAULT_CHARGE_POWER_W = 800\n"
        "_ADAPTIVE_TARGET_SOC_MIN = -5.0\n"
        "_ADAPTIVE_TARGET_SOC_MAX = 5.0\n"
        "_ADAPTIVE_TARGET_SOC_STEP = 1.0\n"
        "_ADAPTIVE_TARGET_SOC_DECAY = 0.98\n"
        f"class Subject:\n{class_body}\n",
        namespace,
    )
    return namespace["Subject"]


def test_rolled_target_increase_resends_charge_command_with_new_soc() -> None:
    subject_cls = _coordinator_subject()
    subject = subject_cls()
    subject._overnight_last_action = None
    subject._overnight_last_action_at = None
    subject._overnight_last_charge_target_soc = None
    subject._overnight_scheduler_started_charge = False
    subject._overnight_locked_target_charged_during_window = False
    subject._overnight_status = {}
    subject.commanded_charge_power = 800
    subject.commanded_operating_mode = "Self-Gen/Zero Export"

    sent_targets: list[int] = []

    async def fake_set_battery_control(direction: str, power: int, *, charge_soc: int) -> bool:
        assert direction == "Charge"
        assert power == 800
        sent_targets.append(charge_soc)
        return True

    subject.async_set_battery_control = fake_set_battery_control

    asyncio.run(subject._overnight_charge_to_target(40, {}))
    asyncio.run(subject._overnight_charge_to_target(40, {}))
    asyncio.run(subject._overnight_charge_to_target(50, {}))

    assert sent_targets == [40, 50]
    assert subject._overnight_last_charge_target_soc == 50


def test_missed_end_of_window_restore_is_preserved_across_window_rollover() -> None:
    source = COORDINATOR.read_text()

    assert "self._overnight_pending_restore_window_key = previous_window_key" in source
    assert "pending_restore_key = self._overnight_pending_restore_window_key" in source
    assert "self._overnight_last_restored_window_key != pending_restore_key" in source


def test_cheap_rate_topup_surplus_does_not_penalize_adaptive_target() -> None:
    subject_cls = _coordinator_subject()
    subject = subject_cls()
    subject._commanded_min_soc = 10
    subject.off_peak_start = "23:30"
    subject.off_peak_end = "05:30"
    subject.adaptive_overnight_target_adjustment_soc = 0.0
    subject._overnight_morning_accuracy = {}
    subject._overnight_accuracy_recorded_window_key = None
    subject._overnight_accuracy_status = {}
    subject._overnight_locked_target_soc = None
    subject._overnight_locked_target_window_key = None
    subject.async_update_listeners = lambda: None
    subject._save_runtime_preferences_later = lambda: None
    subject.get_value = lambda key: 55.0 if key == "average_battery_soc" else None

    subject._overnight_last_completed_plan = {
        "window_key": "2026-12-06",
        "target_soc": 80,
        "target_source": "recommended_overnight_soc",
        "dynamic_buffer_soc": 3.0,
        "whole_day_net_shortfall_kwh": 2.0,
        "cheap_rate_topup_active": True,
        "cheap_rate_topup_extra_kwh": 3.5,
        "started_above_target": False,
        "charged_during_window": True,
        "reached_or_below_target": True,
    }
    now = datetime(2026, 12, 7, 23, 35, tzinfo=UTC)
    next_window = {
        "key": "2026-12-07",
        "effective_start": now - timedelta(minutes=4),
    }

    subject._record_overnight_accuracy_if_due(now, next_window)

    assert subject._overnight_accuracy_status["result"] == "not_scored_cheap_rate_topup"
    assert subject._overnight_accuracy_status["scored"] is False
    assert subject.adaptive_overnight_target_adjustment_soc == 0.0


def test_zero_register_values_are_not_treated_as_missing() -> None:
    source = COORDINATOR.read_text()

    assert "actual_val = actual[reg] if reg in actual else actual.get(int(reg))" in source
    assert "val = params[key] if key in params else params.get(int(key))" in source


def test_device_management_probe_closes_socket_on_timeout_or_error() -> None:
    source = TCP_CLIENT.read_text()
    method = source.split("async def get_device_management_info", 1)[1].split(
        "\n    # ── Low-level", 1
    )[0]

    assert method.count("await self._close_failed_connection()") == 4


def test_device_management_connect_timeout_is_ignored() -> None:
    tree = ast.parse(TCP_CLIENT.read_text())
    client_class = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "AeccTcpClient"
    )
    method = next(
        node for node in client_class.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "get_device_management_info"
    )
    module = ast.Module(
        body=[
            ast.ImportFrom(
                module="__future__",
                names=[ast.alias(name="annotations")],
                level=0,
            ),
            ast.ClassDef(
                name="Subject",
                bases=[],
                keywords=[],
                body=[method],
                decorator_list=[],
            ),
        ],
        type_ignores=[],
    )
    ast.fix_missing_locations(module)
    namespace = {
        "asyncio": asyncio,
        "json": __import__("json"),
        "logging": logging,
        "_LOGGER": logging.getLogger(__name__),
        "_SAFE_DEVICE_MANAGEMENT_REGISTERS": [],
    }
    exec(compile(module, str(TCP_CLIENT), "exec"), namespace)
    subject = namespace["Subject"]()
    subject._connected = True
    subject._next_serial = lambda: 1
    close_calls = 0

    async def fail_to_connect():
        raise TimeoutError("connect timed out")

    async def close_failed_connection():
        nonlocal close_calls
        close_calls += 1

    subject._manager = type("Manager", (), {})()
    subject._manager.get_reader_writer = fail_to_connect
    subject._close_failed_connection = close_failed_connection

    async def run_probe():
        subject._io_lock = asyncio.Lock()
        return await subject.get_device_management_info()

    assert asyncio.run(run_probe()) is None
    assert subject._connected is False
    assert close_calls == 1


def test_sensor_uses_ha_local_timezone_and_propagates_morning_uplift() -> None:
    source = SENSOR.read_text()

    assert "from homeassistant.util.dt import as_local, utcnow" in source
    assert ".astimezone()" not in source
    assert "maximum_deficit_before_useful_solar_kwh + recent_morning_uplift_kwh" in source
    assert "maximum_deficit_kwh + recent_morning_uplift_kwh" in source
