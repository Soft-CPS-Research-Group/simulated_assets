from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import isclose, isfinite
from operator import attrgetter

from simulated_assets.config import BatteryConfig
from simulated_assets.domain import (
    ActionResult,
    ApplyPowerAction,
    AssetSimulator,
    ObservationResult,
    ResetResult,
    ResetSocAction,
)
from simulated_assets.errors import InvalidSocError, InvalidWindowError

EPSILON = 1e-9


@dataclass
class PowerSegment:
    start: datetime
    end: datetime
    power_kw: float


class BatterySimulator(AssetSimulator):
    def __init__(self, config: BatteryConfig, start_time: datetime) -> None:
        self._config = config
        self._started_at = self._ensure_aware(start_time)
        self._last_update_ts = self._started_at

        self._energy_min_kwh = self._config.capacity_kwh * self._config.soc_min_pct / 100.0
        self._energy_max_kwh = self._config.capacity_kwh * self._config.soc_max_pct / 100.0

        self._stored_energy_kwh = self._config.capacity_kwh * self._config.initial_soc_pct / 100.0
        self._soc_pct = self._config.initial_soc_pct

        self._setpoint_started_at = self._started_at
        self._setpoint_energy_kwh = self._stored_energy_kwh
        self._current_applied_power_kw = 0.0
        self._history: list[PowerSegment] = []
        self._valid_until: datetime | None = None

    def apply_action(self, now: datetime, action: ApplyPowerAction) -> ActionResult:
        now = self._ensure_aware(now)
        requested_power = action.power_kw
        if isinstance(requested_power, bool) or not isfinite(requested_power):
            raise ValueError("power_kw must be a finite number")
        expiry = action.valid_until
        if expiry is not None:
            if expiry.utcoffset() is None or not now < expiry <= now + timedelta(seconds=65):
                raise ValueError("A timed request must expire in the next 65 seconds")
            expiry = expiry.astimezone(timezone.utc)
        self._advance_to(now)
        self._valid_until = expiry

        reasons: list[str] = []

        setpoint_power = self._sanitize_requested_power(requested_power, reasons)
        applied_power = self._clamp_by_soc_boundaries(setpoint_power, reasons)

        if applied_power != self._current_applied_power_kw:
            self._setpoint_started_at = now
            self._setpoint_energy_kwh = self._stored_energy_kwh
            self._current_applied_power_kw = applied_power

        was_saturated = (not isclose(requested_power, applied_power, abs_tol=EPSILON)) or bool(
            reasons
        )

        return ActionResult(
            requested_power_kw=requested_power,
            applied_power_kw=applied_power,
            was_saturated=was_saturated,
            saturation_reasons=reasons,
            soc_pct=self._soc_pct,
            stored_energy_kwh=self._stored_energy_kwh,
            timestamp=now,
        )

    def get_observation(
        self,
        now: datetime,
        window_seconds: int | None,
    ) -> ObservationResult:
        now = self._ensure_aware(now)
        resolved_window = self._resolve_window_seconds(window_seconds)
        self._advance_to(now)

        # The legacy API reports the effective window in complete seconds.
        uptime_seconds = int((now - self._started_at).total_seconds())
        effective_window = min(resolved_window, uptime_seconds)
        charged_kwh, discharged_kwh = self._window_energies(now, effective_window)

        return ObservationResult(
            instantaneous_power_kw=self._current_applied_power_kw,
            mode=self._mode_for_power(self._current_applied_power_kw),
            soc_pct=self._soc_pct,
            stored_energy_kwh=self._stored_energy_kwh,
            window_seconds_requested=resolved_window,
            window_seconds_effective=effective_window,
            energy_charged_kwh_window=charged_kwh,
            energy_discharged_kwh_window=discharged_kwh,
            net_energy_kwh_window=charged_kwh - discharged_kwh,
            timestamp=now,
        )

    def reset_soc(self, now: datetime, action: ResetSocAction) -> ResetResult:
        now = self._ensure_aware(now)
        requested_soc_pct = action.soc_pct
        if isinstance(requested_soc_pct, bool) or not isfinite(requested_soc_pct):
            raise ValueError("soc_pct must be a finite number")
        if not self._config.soc_min_pct <= requested_soc_pct <= self._config.soc_max_pct:
            raise InvalidSocError(
                requested_soc_pct,
                self._config.soc_min_pct,
                self._config.soc_max_pct,
            )

        self._advance_to(now)
        self._stored_energy_kwh = self._config.capacity_kwh * requested_soc_pct / 100.0
        self._soc_pct = requested_soc_pct

        self._setpoint_started_at = now
        self._setpoint_energy_kwh = self._stored_energy_kwh
        self._current_applied_power_kw = 0.0
        self._history.clear()
        self._valid_until = None
        self._started_at = now
        self._last_update_ts = now

        return ResetResult(
            requested_soc_pct=requested_soc_pct,
            soc_pct=self._soc_pct,
            stored_energy_kwh=self._stored_energy_kwh,
            applied_power_kw=self._current_applied_power_kw,
            timestamp=now,
        )

    def power_segments(self, start: datetime, end: datetime, now: datetime) -> list[PowerSegment]:
        """Get independent copies of nonzero AC power segments clipped to [start, end).

        An empty list means the battery was idle. Reject incomplete history so that a
        grid meter never silently substitutes zero for unknown battery power.
        """
        start = self._ensure_aware(start)
        end = self._ensure_aware(end)
        now = self._ensure_aware(now)
        if not start < end <= now:
            raise ValueError("Expected start < end <= now")
        if (
            start < self._started_at
            or (now - start).total_seconds() > self._config.max_observation_window_seconds
        ):
            raise ValueError("Battery history unavailable for the requested interval")
        self._advance_to(now)
        return list(self._overlaps(start, end))

    def soc_at(self, end: datetime, now: datetime) -> float:
        """Recover SoC at the end of an available meter interval, even on a late read."""
        self._advance_to(now)
        if end == now:
            return self._soc_pct
        later = self.power_segments(end, now, now)
        energy = self._stored_energy_kwh
        for segment in later:
            kwh = segment.power_kw * (segment.end - segment.start).total_seconds() / 3600
            energy -= kwh * self._config.efficiency if kwh > 0 else kwh / self._config.efficiency
        return 100 * energy / self._config.capacity_kwh

    def _resolve_window_seconds(self, window_seconds: int | None) -> int:
        if window_seconds is None:
            return self._config.default_observation_window_seconds
        if (
            type(window_seconds) is not int
            or not 1 <= window_seconds <= self._config.max_observation_window_seconds
        ):
            raise InvalidWindowError(window_seconds, self._config.max_observation_window_seconds)
        return window_seconds

    def _sanitize_requested_power(self, requested_power: float, reasons: list[str]) -> float:
        if requested_power > 0:
            if requested_power < self._config.min_charge_power_kw:
                self._append_reason(reasons, "below_min_charge_power_deadband")
                return 0.0
            if requested_power > self._config.max_charge_power_kw:
                self._append_reason(reasons, "clamped_to_max_charge_power")
                return self._config.max_charge_power_kw
            return requested_power

        if requested_power < 0:
            discharge_power = abs(requested_power)
            if discharge_power < self._config.min_discharge_power_kw:
                self._append_reason(reasons, "below_min_discharge_power_deadband")
                return 0.0
            if discharge_power > self._config.max_discharge_power_kw:
                self._append_reason(reasons, "clamped_to_max_discharge_power")
                return -self._config.max_discharge_power_kw
            return requested_power

        return 0.0

    def _clamp_by_soc_boundaries(self, power_kw: float, reasons: list[str]) -> float:
        if power_kw > 0 and self._stored_energy_kwh >= self._energy_max_kwh - EPSILON:
            self._append_reason(reasons, "soc_max_reached")
            return 0.0

        if power_kw < 0 and self._stored_energy_kwh <= self._energy_min_kwh + EPSILON:
            self._append_reason(reasons, "soc_min_reached")
            return 0.0

        return power_kw

    def _advance_to(self, now: datetime) -> None:
        if now < self._last_update_ts:
            raise ValueError("Battery time cannot move backwards")
        if self._valid_until is not None and now >= self._valid_until:
            cutoff, self._valid_until = self._valid_until, None
            self._advance_to(cutoff)
            self._current_applied_power_kw = 0.0
        if now == self._last_update_ts:
            return

        power_kw = self._current_applied_power_kw
        if power_kw:
            # Anchor integration at the last change of power. Repeated reads must
            # never change the cutoff timestamp, SoC, or cumulative energy.
            if power_kw > 0:
                stored_rate_kw = power_kw * self._config.efficiency
                limit = self._energy_max_kwh
            else:
                stored_rate_kw = power_kw / self._config.efficiency
                limit = self._energy_min_kwh
            energy = self._setpoint_energy_kwh
            elapsed = now - self._setpoint_started_at
            seconds_to_limit = (limit - energy) / stored_rate_kw * 3600.0
            # Round the cutoff once to datetime resolution before comparing.
            # Tiny powers can put the limit beyond timedelta's range.
            duration = timedelta(seconds=min(seconds_to_limit, timedelta.max.days * 86400))
            if duration <= elapsed:
                end = self._setpoint_started_at + duration
                self._stored_energy_kwh = limit
                self._soc_pct = (
                    self._config.soc_max_pct if power_kw > 0 else self._config.soc_min_pct
                )
                self._current_applied_power_kw = 0.0
            else:
                end = now
                self._stored_energy_kwh = energy + stored_rate_kw * (
                    elapsed.total_seconds() / 3600.0
                )
                self._soc_pct = self._stored_energy_kwh / self._config.capacity_kwh * 100.0
            self._record_segment(self._last_update_ts, end, power_kw)

        self._last_update_ts = now
        self._prune_history(now)

    def _overlaps(self, start: datetime, end: datetime) -> Iterator[PowerSegment]:
        first = bisect_right(self._history, start, key=attrgetter("end"))
        for index in range(first, len(self._history)):
            segment = self._history[index]
            if segment.start >= end:
                break
            yield PowerSegment(max(start, segment.start), min(end, segment.end), segment.power_kw)

    def _window_energies(self, now: datetime, window_seconds: int) -> tuple[float, float]:
        charged_kwh = 0.0
        discharged_kwh = 0.0
        for segment in self._overlaps(now - timedelta(seconds=window_seconds), now):
            energy = segment.power_kw * (segment.end - segment.start).total_seconds() / 3600.0
            if energy > 0:
                charged_kwh += energy
            else:
                discharged_kwh -= energy
        return charged_kwh, discharged_kwh

    def _record_segment(self, start: datetime, end: datetime, power_kw: float) -> None:
        if start >= end:
            return
        last = self._history[-1] if self._history else None
        if last and last.power_kw == power_kw and last.end == start:
            last.end = end
        else:
            self._history.append(PowerSegment(start=start, end=end, power_kw=power_kw))

    def _prune_history(self, now: datetime) -> None:
        if (now - self._started_at).total_seconds() <= self._config.max_observation_window_seconds:
            return
        cutoff = now - timedelta(seconds=self._config.max_observation_window_seconds)
        first = bisect_right(self._history, cutoff, key=attrgetter("end"))
        if first:
            del self._history[:first]
        if self._history and self._history[0].start < cutoff:
            self._history[0].start = cutoff

    @staticmethod
    def _mode_for_power(power_kw: float) -> str:
        if power_kw > 0:
            return "charging"
        if power_kw < 0:
            return "discharging"
        return "idle"

    @staticmethod
    def _append_reason(reasons: list[str], reason: str) -> None:
        if reason not in reasons:
            reasons.append(reason)

    @staticmethod
    def _ensure_aware(value: datetime) -> datetime:
        if value.utcoffset() is None:
            raise ValueError("Datetime must be timezone-aware")
        return value.astimezone(timezone.utc)
