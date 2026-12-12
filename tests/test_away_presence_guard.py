"""Regression tests for fail-safe household presence detection."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]
SENSOR = ROOT / "custom_components" / "aecc_battery" / "sensor.py"
UTC = timezone.utc
NOW = datetime(2026, 12, 12, 8, 0, tzinfo=UTC)
MAX_REPORT_AGE = timedelta(hours=48)


def _load_sensor_symbol(name: str, extra_namespace: dict[str, object] | None = None):
    tree = ast.parse(SENSOR.read_text())
    function = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == name
    )
    function.decorator_list = []
    function.returns = None
    for argument in (*function.args.posonlyargs, *function.args.args):
        argument.annotation = None
    namespace: dict[str, object] = dict(extra_namespace or {})
    exec(
        compile(ast.Module(body=[function], type_ignores=[]), str(SENSOR), "exec"),
        namespace,
    )
    return namespace[name]


def _load_presence_helper():
    return _load_sensor_symbol("_presence_tracking_available", _presence_namespace())


def _presence_namespace():
    is_fresh = _load_sensor_symbol(
        "_presence_tracker_is_fresh",
        {
            "UTC": UTC,
            "datetime": datetime,
            "timedelta": timedelta,
            "utcnow": lambda: NOW,
            "_PRESENCE_MAX_REPORT_AGE": MAX_REPORT_AGE,
        },
    )
    return {
        "_presence_tracker_is_fresh": is_fresh,
        "_PRESENCE_MAX_REPORT_AGE": MAX_REPORT_AGE,
        "utcnow": lambda: NOW,
    }


def _load_presence_status_helper():
    house_empty = _load_sensor_symbol(
        "_house_empty_from_state",
        {"_as_float": lambda v: float(v) if str(v).replace(".", "", 1).isdigit() else None},
    )
    return _load_sensor_symbol(
        "_presence_tracking_status",
        {
            "_HOUSE_OCCUPANCY_ENTITY": "zone.home",
            "_house_empty_from_state": house_empty,
            **_presence_namespace(),
        },
    )


def _load_sensor_method(name: str):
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
        if isinstance(node, ast.FunctionDef) and node.name == name
    )
    method.decorator_list = []
    method.returns = None
    for argument in (*method.args.posonlyargs, *method.args.args):
        argument.annotation = None
    house_empty = _load_sensor_symbol(
        "_house_empty_from_state",
        {"_as_float": lambda v: float(v) if str(v).replace(".", "", 1).isdigit() else None},
    )
    namespace: dict[str, object] = {
        "UTC": UTC,
        "_house_empty_from_state": house_empty,
    }
    exec(
        compile(ast.Module(body=[method], type_ignores=[]), str(SENSOR), "exec"),
        namespace,
    )
    return namespace[name]


class _FakeStates:
    def __init__(self, people: list[object], trackers: dict[str, object]) -> None:
        self.people = people
        self.trackers = trackers

    def async_all(self, domain: str) -> list[object]:
        assert domain == "person"
        return self.people

    def get(self, entity_id: str) -> object | None:
        return self.trackers.get(entity_id)


def _state(state: str, **attributes: object) -> SimpleNamespace:
    last_reported = attributes.pop("last_reported", NOW)
    return SimpleNamespace(state=state, attributes=attributes, last_reported=last_reported)


def test_presence_tracking_is_disabled_when_no_persons_are_configured() -> None:
    has_tracker = _load_presence_helper()
    hass = SimpleNamespace(states=_FakeStates([], {}))

    assert has_tracker(hass) is False


def test_person_with_a_live_phone_or_router_tracker_enables_away_detection() -> None:
    has_tracker = _load_presence_helper()
    person = _state("not_home", source="device_tracker.household_phone")
    tracker = _state("not_home")
    hass = SimpleNamespace(
        states=_FakeStates([person], {"device_tracker.household_phone": tracker})
    )

    assert has_tracker(hass, True) is True


def test_missing_or_unavailable_person_tracker_does_not_enable_away_detection() -> None:
    has_tracker = _load_presence_helper()
    untracked_person = _state("unknown")
    unavailable_person = _state(
        "home",
        source="device_tracker.household_phone",
    )
    unavailable_tracker = _state("unavailable")
    hass = SimpleNamespace(
        states=_FakeStates(
            [untracked_person, unavailable_person],
            {"device_tracker.household_phone": unavailable_tracker},
        )
    )

    assert has_tracker(hass, True) is False


def test_unconfigured_presence_disables_current_and_historical_away_logic() -> None:
    source = SENSOR.read_text()
    current_state = source.split("def _house_empty_state", 1)[1].split(
        "\n    def ", 1
    )[0]
    history_check = source.split("async def _async_away_ratio_for_window", 1)[1].split(
        "\n    @staticmethod", 1
    )[0]

    assert "if not _presence_tracking_available(self.hass, occupancy_confirmed):" in current_state
    assert "if not _presence_tracking_available(self.hass, occupancy_confirmed):" in history_check
    assert "return False, None" in current_state
    assert "return None, _HOUSE_OCCUPANCY_ENTITY" in history_check


def test_partial_household_tracking_disables_away_detection() -> None:
    has_tracker = _load_presence_helper()
    status_helper = _load_presence_status_helper()
    tracked_person = _state("not_home", source="device_tracker.person_a_phone")
    untracked_person = _state("unknown")
    hass = SimpleNamespace(
        states=_FakeStates(
            [tracked_person, untracked_person],
            {
                "device_tracker.person_a_phone": _state("not_home"),
                "zone.home": _state("0"),
            },
        )
    )

    assert has_tracker(hass, True) is False
    status = status_helper(hass, True)
    assert status["available"] is False
    assert status["status"] == "disabled_incomplete_person_coverage"
    assert status["total_people"] == 2
    assert status["tracked_people"] == 1
    assert status["untracked_people"] == 1


def test_all_persons_tracked_and_valid_zone_enables_away_detection() -> None:
    has_tracker = _load_presence_helper()
    status_helper = _load_presence_status_helper()
    person_a = _state("not_home", source="device_tracker.person_a_phone")
    person_b = _state("not_home", source="device_tracker.person_b_phone")
    hass = SimpleNamespace(
        states=_FakeStates(
            [person_a, person_b],
            {
                "device_tracker.person_a_phone": _state("not_home"),
                "device_tracker.person_b_phone": _state("not_home"),
                "zone.home": _state("0"),
            },
        )
    )

    assert has_tracker(hass, True) is True
    status = status_helper(hass, True)
    assert status["available"] is True
    assert status["status"] == "active_all_persons_tracked"


def test_unavailable_zone_home_reports_disabled_zone_status() -> None:
    status_helper = _load_presence_status_helper()
    person = _state("not_home", source="device_tracker.person_a_phone")
    hass = SimpleNamespace(
        states=_FakeStates(
            [person],
            {
                "device_tracker.person_a_phone": _state("not_home"),
                "zone.home": _state("unavailable"),
            },
        )
    )

    status = status_helper(hass, True)
    assert status["available"] is False
    assert status["status"] == "disabled_zone_home_unavailable"


def test_presence_tracking_requires_home_occupancy_confirmation() -> None:
    has_tracker = _load_presence_helper()
    status_helper = _load_presence_status_helper()
    person = _state("home", source="device_tracker.household_phone")
    hass = SimpleNamespace(
        states=_FakeStates(
            [person],
            {
                "device_tracker.household_phone": _state("home"),
                "zone.home": _state("1"),
            },
        )
    )

    assert has_tracker(hass) is False
    status = status_helper(hass)
    assert status["available"] is False
    assert status["status"] == "disabled_home_occupancy_not_confirmed"


def test_stale_person_tracker_disables_current_and_historical_away_logic() -> None:
    has_tracker = _load_presence_helper()
    person = _state("not_home", source="device_tracker.household_phone")
    tracker = _state(
        "not_home",
        last_reported=NOW - timedelta(hours=49),
    )
    hass = SimpleNamespace(
        states=_FakeStates(
            [person],
            {
                "device_tracker.household_phone": tracker,
                "zone.home": _state("0"),
            },
        )
    )

    assert has_tracker(hass, True) is False


def test_historical_away_and_person_coverage_do_not_backfill_leading_gaps() -> None:
    away_ratio_fn = _load_sensor_method("_away_ratio_from_history")
    valid_ratio_fn = _load_sensor_method("_valid_presence_ratio_from_history")
    start = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    end = start + timedelta(hours=24)

    late_zero = [SimpleNamespace(state="0", last_updated=start + timedelta(hours=20))]
    assert round(away_ratio_fn(late_zero, start, end), 3) == round(4 / 24, 3)

    unconfigured_person = [SimpleNamespace(state="unknown", last_updated=start)]
    assert valid_ratio_fn(unconfigured_person, start, end) == 0.0
    assert valid_ratio_fn([], start, end) is None

    away_person = [SimpleNamespace(state="not_home", last_updated=start)]
    assert valid_ratio_fn(away_person, start, end) == 1.0
