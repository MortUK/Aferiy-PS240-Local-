"""Pure SMART overnight outcome scoring and learning policy."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .const import DOMAIN

SMART_OUTCOME_HISTORY_LIMIT = 60
SMART_OUTCOME_SOLAR_CONFIRM_SECONDS = 60
SMART_OUTCOME_SOLAR_MIN_W = 100.0
SMART_OUTCOME_SOLAR_MARGIN_W = 75.0
SMART_OUTCOME_SOLAR_DEMAND_FACTOR = 1.1
SMART_OUTCOME_TRACKING_FALLBACK_HOURS = 12
SMART_OUTCOME_TRACKING_AFTER_FORECAST_HOURS = 6
SMART_OUTCOME_MIN_SOC_UPDATE = 0.2
SOLAR_FORECAST_HISTORY_LIMIT = 30
SOLAR_FORECAST_SHORTFALL_THRESHOLD = 0.15
SOLAR_FORECAST_MIN_COMPARABLE_KWH = 4.0
SOLAR_FORECAST_ADJUSTMENT_MAX_SOC = 3.0
SOLAR_FORECAST_ADJUSTMENT_RATIO_SCALE = 20.0
SOLAR_FORECAST_CURTAILMENT_SOC = 99.0
SOLAR_FORECAST_CURTAILMENT_POWER_W = 100.0
SOLAR_FORECAST_TRACKING_MAX_GAP_SECONDS = 60.0


def observed_solar_forecast_shortfall_adjustment_soc(history: Any) -> float:
    """Add a small target margin only after repeated, uncensored forecast misses."""
    if not isinstance(history, list):
        return 0.0

    comparable: list[float] = []
    for record in history:
        if (
            not isinstance(record, dict)
            or record.get("status") != "complete"
            or record.get("curtailed") is not False
        ):
            continue
        try:
            forecast_kwh = float(record.get("forecast_kwh"))
            actual_kwh = float(record.get("actual_kwh"))
        except (TypeError, ValueError):
            continue
        if (
            not math.isfinite(forecast_kwh)
            or not math.isfinite(actual_kwh)
            or forecast_kwh < SOLAR_FORECAST_MIN_COMPARABLE_KWH
            or actual_kwh < 0
        ):
            continue
        comparable.append(max(0.0, (forecast_kwh - actual_kwh) / forecast_kwh))

    recent = comparable[-3:]
    shortfalls = [
        ratio for ratio in recent if ratio >= SOLAR_FORECAST_SHORTFALL_THRESHOLD
    ]
    if len(shortfalls) < 2:
        return 0.0

    average_shortfall = sum(shortfalls[-2:]) / 2
    adjustment = (
        average_shortfall - SOLAR_FORECAST_SHORTFALL_THRESHOLD
    ) * SOLAR_FORECAST_ADJUSTMENT_RATIO_SCALE
    return round(
        min(SOLAR_FORECAST_ADJUSTMENT_MAX_SOC, max(0.0, adjustment)),
        1,
    )


def observed_smart_outcome_adjustment_soc(outcomes: Any) -> float:
    """Learn gradually only from two consecutive, uncharged over-target mornings."""
    if not isinstance(outcomes, list) or len(outcomes) < 2:
        return 0.0

    corrections: list[float] = []
    for outcome in outcomes[-2:]:
        if (
            not isinstance(outcome, dict)
            or outcome.get("result") != "too_high"
            or outcome.get("charged_during_window") is not False
        ):
            return 0.0
        try:
            handover_difference_soc = float(outcome.get("handover_difference_soc"))
            forecast_error_minutes = float(outcome.get("forecast_error_minutes"))
        except (TypeError, ValueError):
            return 0.0
        if (
            not math.isfinite(handover_difference_soc)
            or not math.isfinite(forecast_error_minutes)
            or handover_difference_soc <= 2.0
            or forecast_error_minutes > -15.0
        ):
            return 0.0
        corrections.append(min(2.0, max(0.5, (handover_difference_soc - 2.0) * 0.1)))

    # A qualifying pair can trim at most 2 SOC points. Only the latest pair
    # counts, so a single anomalous forecast cannot lower the target.
    return -round(sum(corrections) / len(corrections), 1)


def smart_outcome_result(
    planned_floor_soc: float,
    actual_handover_soc: float | None,
    off_peak_end_soc: float | None,
    locked_target_soc: float | None,
    forecast_useful_solar_at: datetime | None,
    actual_useful_solar_at: datetime | None,
) -> dict[str, Any]:
    """Explain one SMART morning outcome without changing future targets."""
    tolerance_soc = 2.0
    difference_soc = (
        round(actual_handover_soc - planned_floor_soc, 1)
        if actual_handover_soc is not None
        else None
    )
    forecast_error_minutes = (
        round(
            (actual_useful_solar_at - forecast_useful_solar_at).total_seconds() / 60,
            1,
        )
        if forecast_useful_solar_at is not None
        and actual_useful_solar_at is not None
        else None
    )
    target_shortfall_soc = (
        round(locked_target_soc - off_peak_end_soc, 1)
        if locked_target_soc is not None and off_peak_end_soc is not None
        else None
    )

    if actual_handover_soc is None or actual_useful_solar_at is None:
        result = "no_useful_solar_observed"
        likely_cause = "useful_solar_not_observed"
        reason = (
            "Live solar did not remain above the useful-solar threshold before "
            "the morning outcome window closed."
        )
    elif difference_soc is not None and difference_soc < -tolerance_soc:
        result = "too_low"
        if target_shortfall_soc is not None and target_shortfall_soc > 1.0:
            likely_cause = "locked_target_not_reached"
            reason = (
                f"SOC ended off-peak {target_shortfall_soc:.1f}% below the locked target "
                "and was below the planned floor when useful solar arrived."
            )
        elif forecast_error_minutes is not None and forecast_error_minutes > 15:
            likely_cause = "useful_solar_later_than_forecast"
            reason = (
                f"Useful solar arrived {forecast_error_minutes:.0f} minutes later than forecast "
                "and SOC finished below the planned handover floor."
            )
        else:
            likely_cause = "morning_demand_or_capacity_assumption"
            reason = (
                "The locked target was reached closely enough, but morning battery use was "
                "greater than the plan allowed before useful solar arrived."
            )
    elif difference_soc is not None and difference_soc > tolerance_soc:
        result = "too_high"
        likely_cause = "more_soc_than_required"
        reason = "SOC remained above the planned handover floor when useful solar arrived."
    else:
        result = "about_right"
        likely_cause = "within_tolerance"
        reason = "SOC reached useful-solar handover within 2% of the planned floor."

    return {
        "result": result,
        "reason": reason,
        "likely_cause": likely_cause,
        "handover_difference_soc": difference_soc,
        "forecast_error_minutes": forecast_error_minutes,
        "locked_target_shortfall_at_off_peak_end_soc": target_shortfall_soc,
        "tolerance_soc": tolerance_soc,
    }


class SmartOutcomeTrackingMixin:
    """SMART cycle journal lifecycle, mixed into the battery coordinator.

    The host coordinator supplies the current telemetry, timing helpers,
    runtime persistence, and outcome state. Keeping this class duck-typed
    avoids a module cycle while giving the journal its own focused home.
    """

    def _start_smart_outcome(self, plan: dict[str, Any]) -> None:
        """Start one compact, persisted plan-versus-result observation."""
        window_key = str(plan.get("window_key") or "")
        if not window_key:
            return
        if any(item.get("window_key") == window_key for item in self._smart_outcome_history):
            return
        if self._smart_outcome_pending is not None:
            if self._smart_outcome_pending.get("window_key") == window_key:
                return
            self._finalize_smart_outcome(
                actual_useful_solar_at=None,
                actual_handover_soc=None,
                pv_power_w=None,
                house_demand_w=None,
                useful_solar_threshold_w=None,
            )

        locked_at = self._plan_datetime(plan.get("locked_at")) or datetime.now(UTC)
        local_locked_at = dt_util.as_local(locked_at)
        window = self._overnight_window(local_locked_at)
        window_end_at = window["end"]
        forecast_at = self._plan_datetime(plan.get("useful_solar_start_at"))
        tracking_base = max(window_end_at, forecast_at) if forecast_at else window_end_at
        tracking_hours = (
            SMART_OUTCOME_TRACKING_AFTER_FORECAST_HOURS
            if forecast_at
            else SMART_OUTCOME_TRACKING_FALLBACK_HOURS
        )
        planned_floor = self._safe_float(
            plan.get("planned_useful_solar_handover_floor_soc")
        )
        if planned_floor is None:
            _minimum_soc, _buffer_soc, planned_floor = self._reserve_floor_soc_for_plan(plan)

        self._smart_outcome_pending = {
            "window_key": window_key,
            "started_at": datetime.now(UTC).isoformat(),
            "off_peak_start": self.off_peak_start,
            "off_peak_end": self.off_peak_end,
            "off_peak_end_at": window_end_at.isoformat(),
            "tracking_deadline_at": (tracking_base + timedelta(hours=tracking_hours)).isoformat(),
            "recommended_soc_at_lock": plan.get("recommended_soc_at_lock", plan.get("target_soc")),
            "locked_target_soc": plan.get("target_soc"),
            "locked_target_at": plan.get("locked_at"),
            "rolling_recheck_count": plan.get("rolling_recheck_count", 0),
            "soc_at_target_lock": plan.get("soc_at_target_lock"),
            "charged_during_window": bool(plan.get("charged_during_window")),
            "planned_handover_floor_soc": round(planned_floor, 1),
            "minimum_soc": int(self._commanded_min_soc),
            "configured_buffer_soc": plan.get("configured_buffer_soc"),
            "forecast_useful_solar_at": forecast_at.isoformat() if forecast_at else None,
            "solar_forecast_date": window_end_at.date().isoformat(),
            "solar_forecast_kwh": plan.get("projected_solar_kwh"),
            "projected_house_demand_kwh": plan.get("projected_house_demand_kwh"),
            "projected_solar_kwh": plan.get("projected_solar_kwh"),
            "pre_sunrise_need_kwh": plan.get("pre_sunrise_need_kwh"),
            "confidence_mode": plan.get("confidence_mode"),
            "soc_at_off_peak_end": None,
            "lowest_soc_before_actual_useful_solar": None,
            "lowest_soc_at": None,
        }
        self._smart_outcome_solar_candidate_at = None
        self._smart_outcome_solar_candidate_soc = None
        self._save_runtime_preferences_later()

    def _solar_energy_generated_kwh(self) -> float | None:
        """Read this entry's cumulative PV energy counter in kWh."""
        if not self._entry_id:
            return None
        registry = er.async_get(self.hass)
        entity_id = registry.async_get_entity_id(
            "sensor",
            DOMAIN,
            f"{self._entry_id}_energy_generated",
        )
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None or state.state in ("unknown", "unavailable"):
            return None
        value = self._safe_float(state.state)
        if value is None:
            return None
        unit = state.attributes.get("unit_of_measurement", "kWh")
        if unit == "Wh":
            return value / 1000
        if unit == "MWh":
            return value * 1000
        if unit == "kWh":
            return value
        return None

    def _solar_forecast_curtailment_seen(self) -> bool:
        """Detect likely PV clipping while the battery bank is effectively full."""
        soc = self._safe_float(self.get_value("average_battery_soc"))
        if soc is None or soc < SOLAR_FORECAST_CURTAILMENT_SOC:
            return False
        forecast_power = self.hass.states.get("sensor.solcast_pv_forecast_power_now")
        if forecast_power is None or forecast_power.state in ("unknown", "unavailable"):
            return False
        value = self._safe_float(forecast_power.state)
        if value is None:
            return False
        unit = forecast_power.attributes.get("unit_of_measurement", "W")
        if unit == "kW":
            value *= 1000
        return value >= SOLAR_FORECAST_CURTAILMENT_POWER_W

    def _track_solar_forecast_accuracy(self, now: datetime) -> None:
        """Compare a locked daily forecast with same-source completed PV yield."""
        actual_counter = self._solar_energy_generated_kwh()
        if actual_counter is None:
            return

        local_now = dt_util.as_local(now)
        local_date = local_now.date().isoformat()
        tracker = self._smart_solar_forecast_day
        if tracker is None:
            self._smart_solar_forecast_day = {
                "local_date": local_date,
                "baseline_kwh": actual_counter,
                "last_kwh": actual_counter,
                "last_sample_at": now.isoformat(),
                "valid_from_midnight": local_now.hour == 0 and local_now.minute < 5,
                "continuous": True,
                "curtailed": self._solar_forecast_curtailment_seen(),
            }
            return

        previous_date = str(tracker.get("local_date") or "")
        previous_sample_at = self._plan_datetime(tracker.get("last_sample_at"))
        previous_energy = self._safe_float(tracker.get("last_kwh"))
        sample_gap = (
            (now - previous_sample_at).total_seconds()
            if previous_sample_at is not None
            else float("inf")
        )
        if previous_date != local_date:
            if sample_gap > SOLAR_FORECAST_TRACKING_MAX_GAP_SECONDS:
                tracker["continuous"] = False
            if previous_date and previous_energy is not None:
                baseline = self._safe_float(tracker.get("baseline_kwh"))
                if baseline is not None:
                    self._finish_solar_forecast_day(
                        previous_date,
                        max(0.0, previous_energy - baseline),
                        valid=bool(tracker.get("valid_from_midnight"))
                        and bool(tracker.get("continuous")),
                        curtailed=bool(tracker.get("curtailed")),
                    )
            self._smart_solar_forecast_day = {
                "local_date": local_date,
                "baseline_kwh": actual_counter,
                "last_kwh": actual_counter,
                "last_sample_at": now.isoformat(),
                "valid_from_midnight": local_now.hour == 0 and local_now.minute < 5,
                "continuous": True,
                "curtailed": self._solar_forecast_curtailment_seen(),
            }
            self._save_runtime_preferences_later()
            return

        if sample_gap > SOLAR_FORECAST_TRACKING_MAX_GAP_SECONDS:
            tracker["continuous"] = False
        if previous_energy is not None and actual_counter < previous_energy:
            tracker["continuous"] = False
        if self._solar_forecast_curtailment_seen() and not tracker.get("curtailed"):
            tracker["curtailed"] = True
            self._save_runtime_preferences_later()
        tracker["last_kwh"] = actual_counter
        tracker["last_sample_at"] = now.isoformat()

    def _finish_solar_forecast_day(
        self,
        forecast_date: str,
        actual_kwh: float,
        *,
        valid: bool,
        curtailed: bool,
    ) -> None:
        """Attach completed PV yield to its matching SMART forecast cycle."""
        outcome = next(
            (
                item
                for item in reversed(self._smart_outcome_history)
                if item.get("solar_forecast_date") == forecast_date
            ),
            None,
        )
        if outcome is None and self._smart_outcome_pending is not None:
            if self._smart_outcome_pending.get("solar_forecast_date") == forecast_date:
                outcome = self._smart_outcome_pending
        if outcome is None:
            return

        forecast_kwh = self._safe_float(outcome.get("solar_forecast_kwh"))
        if forecast_kwh is None or forecast_kwh <= 0:
            status = "skipped_missing_forecast"
        elif not valid:
            status = "skipped_incomplete_day"
        elif curtailed:
            status = "skipped_likely_curtailment"
        else:
            status = "complete"

        record = {
            "forecast_date": forecast_date,
            "forecast_kwh": round(forecast_kwh, 3) if forecast_kwh is not None else None,
            "actual_kwh": round(actual_kwh, 3),
            "status": status,
            "curtailed": bool(curtailed),
        }
        self._smart_solar_forecast_history = [
            item
            for item in self._smart_solar_forecast_history
            if item.get("forecast_date") != forecast_date
        ]
        self._smart_solar_forecast_history.append(record)
        self._smart_solar_forecast_history = self._smart_solar_forecast_history[
            -SOLAR_FORECAST_HISTORY_LIMIT:
        ]
        outcome["solar_forecast_actual_kwh"] = record["actual_kwh"]
        outcome["solar_forecast_comparison_status"] = status
        self._save_runtime_preferences_later()
        self.async_update_listeners()

    def _estimated_house_demand_entity_id(self) -> str:
        """Resolve the integration-owned live House Demand entity."""
        if not self._entry_id:
            return "sensor.aecc_battery_estimated_house_demand"
        registry = er.async_get(self.hass)
        entity_id = registry.async_get_entity_id(
            "sensor",
            DOMAIN,
            f"{self._entry_id}_estimated_house_demand",
        )
        return entity_id or "sensor.aecc_battery_estimated_house_demand"

    def _live_useful_solar_snapshot(
        self,
    ) -> tuple[bool, float | None, float | None, float | None]:
        """Compare current total PV with the same whole-house demand estimate."""
        state = self.hass.states.get(self._estimated_house_demand_entity_id())
        if state is None or state.state in ("unknown", "unavailable"):
            return False, None, None, None
        house_demand_w = self._safe_float(state.state)
        if house_demand_w is None:
            return False, None, None, None
        pv_power_w = self._safe_float(state.attributes.get("pv_power_w"))
        if pv_power_w is None:
            pv_power_w = self._safe_float(self.get_value("pv_power"))
        if pv_power_w is None:
            return False, None, round(house_demand_w, 1), None
        threshold_w = max(
            SMART_OUTCOME_SOLAR_MIN_W,
            house_demand_w + SMART_OUTCOME_SOLAR_MARGIN_W,
            house_demand_w * SMART_OUTCOME_SOLAR_DEMAND_FACTOR,
        )
        return (
            pv_power_w >= threshold_w,
            round(pv_power_w, 1),
            round(house_demand_w, 1),
            round(threshold_w, 1),
        )

    def _track_smart_outcome(self, now: datetime) -> None:
        """Finish the pending journal entry when live solar truly covers demand."""
        self._track_solar_forecast_accuracy(now)
        pending = self._smart_outcome_pending
        if not pending:
            return
        off_peak_end_at = self._plan_datetime(pending.get("off_peak_end_at"))
        deadline_at = self._plan_datetime(pending.get("tracking_deadline_at"))
        if off_peak_end_at is None or deadline_at is None or now < off_peak_end_at:
            return

        current_soc = self._safe_float(self.get_value("average_battery_soc"))
        if current_soc is None:
            return
        current_soc = round(current_soc, 1)
        if pending.get("soc_at_off_peak_end") is None:
            pending["soc_at_off_peak_end"] = current_soc
            pending["soc_at_off_peak_end_recorded_at"] = datetime.now(UTC).isoformat()
            self._save_runtime_preferences_later()

        lowest_soc = self._safe_float(pending.get("lowest_soc_before_actual_useful_solar"))
        if lowest_soc is None or current_soc < lowest_soc - SMART_OUTCOME_MIN_SOC_UPDATE:
            pending["lowest_soc_before_actual_useful_solar"] = current_soc
            pending["lowest_soc_at"] = datetime.now(UTC).isoformat()

        useful, pv_power_w, house_demand_w, threshold_w = self._live_useful_solar_snapshot()
        if useful:
            if self._smart_outcome_solar_candidate_at is None:
                self._smart_outcome_solar_candidate_at = now
                self._smart_outcome_solar_candidate_soc = current_soc
            elif (
                now - self._smart_outcome_solar_candidate_at
            ).total_seconds() >= SMART_OUTCOME_SOLAR_CONFIRM_SECONDS:
                self._finalize_smart_outcome(
                    actual_useful_solar_at=self._smart_outcome_solar_candidate_at,
                    actual_handover_soc=(
                        self._smart_outcome_solar_candidate_soc
                        if self._smart_outcome_solar_candidate_soc is not None
                        else current_soc
                    ),
                    pv_power_w=pv_power_w,
                    house_demand_w=house_demand_w,
                    useful_solar_threshold_w=threshold_w,
                )
                return
        else:
            self._smart_outcome_solar_candidate_at = None
            self._smart_outcome_solar_candidate_soc = None

        if now >= deadline_at:
            self._finalize_smart_outcome(
                actual_useful_solar_at=None,
                actual_handover_soc=None,
                pv_power_w=pv_power_w,
                house_demand_w=house_demand_w,
                useful_solar_threshold_w=threshold_w,
            )

    def _finalize_smart_outcome(
        self,
        *,
        actual_useful_solar_at: datetime | None,
        actual_handover_soc: float | None,
        pv_power_w: float | None,
        house_demand_w: float | None,
        useful_solar_threshold_w: float | None,
    ) -> None:
        """Append one compact outcome, deduplicated and capped at 60 nights."""
        pending = self._smart_outcome_pending
        if not pending:
            return
        planned_floor_soc = self._safe_float(pending.get("planned_handover_floor_soc")) or 0.0
        forecast_at = self._plan_datetime(pending.get("forecast_useful_solar_at"))
        explanation = smart_outcome_result(
            planned_floor_soc,
            actual_handover_soc,
            self._safe_float(pending.get("soc_at_off_peak_end")),
            self._safe_float(pending.get("locked_target_soc")),
            forecast_at,
            actual_useful_solar_at,
        )
        record = {
            **pending,
            **explanation,
            "actual_useful_solar_at": (
                actual_useful_solar_at.isoformat() if actual_useful_solar_at else None
            ),
            "soc_at_actual_useful_solar": (
                round(actual_handover_soc, 1) if actual_handover_soc is not None else None
            ),
            "pv_power_w_at_handover": pv_power_w,
            "house_demand_w_at_handover": house_demand_w,
            "useful_solar_threshold_w": useful_solar_threshold_w,
            "completed_at": datetime.now(UTC).isoformat(),
        }
        record.pop("tracking_deadline_at", None)
        self._smart_outcome_history = [
            item
            for item in self._smart_outcome_history
            if item.get("window_key") != record.get("window_key")
        ]
        self._smart_outcome_history.append(record)
        self._smart_outcome_history = self._smart_outcome_history[-SMART_OUTCOME_HISTORY_LIMIT:]
        self._smart_outcome_pending = None
        self._smart_outcome_solar_candidate_at = None
        self._smart_outcome_solar_candidate_soc = None
        self._save_runtime_preferences_later()
        self.async_update_listeners()
