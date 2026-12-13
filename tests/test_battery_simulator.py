from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from simulated_assets.config import BatteryConfig, load_battery_configs
from simulated_assets.domain import ApplyPowerAction, ResetSocAction
from simulated_assets.errors import InvalidSocError, InvalidWindowError
from simulated_assets.simulators import BatterySimulator
from simulated_assets.simulators.battery import PowerSegment


def make_config(asset_id: str = "battery-1", **overrides: float | str) -> BatteryConfig:
    data: dict[str, float | int | str] = {
        "asset_id": asset_id,
        "asset_type": "home_battery",
        "capacity_kwh": 10.0,
        "initial_soc_pct": 50.0,
        "soc_min_pct": 0.0,
        "soc_max_pct": 100.0,
        "max_charge_power_kw": 5.0,
        "min_charge_power_kw": 0.5,
        "max_discharge_power_kw": 5.0,
        "min_discharge_power_kw": 0.5,
        "efficiency": 1.0,
        "default_observation_window_seconds": 300,
        "max_observation_window_seconds": 7200,
    }
    data.update(overrides)
    return BatteryConfig.model_validate(data)


def ts(base: datetime, seconds: int) -> datetime:
    return base + timedelta(seconds=seconds)


def test_charge_increases_soc() -> None:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    simulator = BatterySimulator(make_config(), start_time=start)

    simulator.apply_action(start, ApplyPowerAction(power_kw=2.0))
    observation = simulator.get_observation(ts(start, 3600), window_seconds=3600)

    assert observation.soc_pct == pytest.approx(70.0)
    assert observation.energy_charged_kwh_window == pytest.approx(2.0)
    assert observation.energy_discharged_kwh_window == pytest.approx(0.0)
    assert observation.instantaneous_power_kw == pytest.approx(2.0)


def test_discharge_decreases_soc() -> None:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    simulator = BatterySimulator(make_config(initial_soc_pct=80.0), start_time=start)

    simulator.apply_action(start, ApplyPowerAction(power_kw=-2.0))
    observation = simulator.get_observation(ts(start, 3600), window_seconds=3600)

    assert observation.soc_pct == pytest.approx(60.0)
    assert observation.energy_charged_kwh_window == pytest.approx(0.0)
    assert observation.energy_discharged_kwh_window == pytest.approx(2.0)
    assert observation.instantaneous_power_kw == pytest.approx(-2.0)


def test_efficiency_affects_stored_energy() -> None:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    simulator = BatterySimulator(make_config(efficiency=0.8), start_time=start)

    simulator.apply_action(start, ApplyPowerAction(power_kw=1.0))
    first_hour = simulator.get_observation(ts(start, 3600), window_seconds=3600)
    assert first_hour.soc_pct == pytest.approx(58.0)

    simulator.apply_action(ts(start, 3600), ApplyPowerAction(power_kw=-1.0))
    second_hour = simulator.get_observation(ts(start, 7200), window_seconds=3600)

    assert second_hour.soc_pct == pytest.approx(45.5)
    assert second_hour.energy_discharged_kwh_window == pytest.approx(1.0)


def test_saturates_when_reaching_soc_max() -> None:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    simulator = BatterySimulator(
        make_config(initial_soc_pct=95.0, soc_min_pct=0.0, soc_max_pct=100.0),
        start_time=start,
    )

    simulator.apply_action(start, ApplyPowerAction(power_kw=5.0))
    observation = simulator.get_observation(ts(start, 3600), window_seconds=3600)

    assert observation.soc_pct == pytest.approx(100.0)
    assert observation.energy_charged_kwh_window == pytest.approx(0.5)
    assert observation.instantaneous_power_kw == pytest.approx(0.0)
    assert observation.mode == "idle"


def test_saturates_when_reaching_soc_min() -> None:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    simulator = BatterySimulator(
        make_config(initial_soc_pct=15.0, soc_min_pct=10.0, soc_max_pct=100.0),
        start_time=start,
    )

    simulator.apply_action(start, ApplyPowerAction(power_kw=-5.0))
    observation = simulator.get_observation(ts(start, 3600), window_seconds=3600)

    assert observation.soc_pct == pytest.approx(10.0)
    assert observation.energy_discharged_kwh_window == pytest.approx(0.5)
    assert observation.instantaneous_power_kw == pytest.approx(0.0)
    assert observation.mode == "idle"


def test_deadband_for_minimum_charge_power() -> None:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    simulator = BatterySimulator(make_config(min_charge_power_kw=1.5), start_time=start)

    result = simulator.apply_action(start, ApplyPowerAction(power_kw=1.0))

    assert result.applied_power_kw == pytest.approx(0.0)
    assert result.was_saturated is True
    assert "below_min_charge_power_deadband" in result.saturation_reasons


def test_setpoint_persists_until_new_action() -> None:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    simulator = BatterySimulator(make_config(), start_time=start)

    simulator.apply_action(start, ApplyPowerAction(power_kw=2.0))

    half_hour = simulator.get_observation(ts(start, 1800), window_seconds=1800)
    one_hour = simulator.get_observation(ts(start, 3600), window_seconds=1800)

    assert half_hour.soc_pct == pytest.approx(60.0)
    assert one_hour.soc_pct == pytest.approx(70.0)


def test_dt_zero_does_not_change_state() -> None:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    simulator = BatterySimulator(make_config(), start_time=start)

    simulator.apply_action(start, ApplyPowerAction(power_kw=2.0))
    observation = simulator.get_observation(start, window_seconds=10)

    assert observation.soc_pct == pytest.approx(50.0)
    assert observation.energy_charged_kwh_window == pytest.approx(0.0)


def test_window_accumulates_partial_overlap_only() -> None:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    simulator = BatterySimulator(make_config(), start_time=start)

    simulator.apply_action(start, ApplyPowerAction(power_kw=2.0))
    simulator.apply_action(ts(start, 1800), ApplyPowerAction(power_kw=0.0))
    simulator.apply_action(ts(start, 3600), ApplyPowerAction(power_kw=-1.0))

    observation = simulator.get_observation(ts(start, 5400), window_seconds=3600)

    assert observation.energy_charged_kwh_window == pytest.approx(0.0)
    assert observation.energy_discharged_kwh_window == pytest.approx(0.5)
    assert observation.net_energy_kwh_window == pytest.approx(-0.5)
    assert observation.soc_pct == pytest.approx(55.0)


def test_window_larger_than_uptime_is_reported_as_effective_window() -> None:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    simulator = BatterySimulator(make_config(max_observation_window_seconds=2000), start_time=start)

    observation = simulator.get_observation(ts(start, 100), window_seconds=1000)

    assert observation.window_seconds_requested == 1000
    assert observation.window_seconds_effective == 100


def test_invalid_window_raises_error() -> None:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    simulator = BatterySimulator(make_config(max_observation_window_seconds=300), start_time=start)

    with pytest.raises(InvalidWindowError):
        simulator.get_observation(ts(start, 10), window_seconds=301)

    with pytest.raises(InvalidWindowError):
        simulator.get_observation(ts(start, 10), window_seconds=0)


def test_reset_soc_sets_requested_state_and_clears_power_history() -> None:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    simulator = BatterySimulator(make_config(), start_time=start)

    simulator.apply_action(start, ApplyPowerAction(power_kw=2.0))
    result = simulator.reset_soc(ts(start, 1800), ResetSocAction(soc_pct=30.0))

    assert result.requested_soc_pct == pytest.approx(30.0)
    assert result.soc_pct == pytest.approx(30.0)
    assert result.stored_energy_kwh == pytest.approx(3.0)
    assert result.applied_power_kw == pytest.approx(0.0)

    observation = simulator.get_observation(ts(start, 1800), window_seconds=1800)
    assert observation.soc_pct == pytest.approx(30.0)
    assert observation.instantaneous_power_kw == pytest.approx(0.0)
    assert observation.energy_charged_kwh_window == pytest.approx(0.0)
    assert observation.energy_discharged_kwh_window == pytest.approx(0.0)
    assert observation.window_seconds_effective == 0


def test_reset_soc_rejects_outside_allowed_range() -> None:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    simulator = BatterySimulator(
        make_config(initial_soc_pct=50.0, soc_min_pct=10.0, soc_max_pct=90.0),
        start_time=start,
    )

    with pytest.raises(InvalidSocError):
        simulator.reset_soc(start, ResetSocAction(soc_pct=5.0))

    with pytest.raises(InvalidSocError):
        simulator.reset_soc(start, ResetSocAction(soc_pct=95.0))


@pytest.mark.parametrize("power, target", [(5.0, 100.0), (-5.0, 0.0)])
def test_exact_limit_ends_power_at_instant_of_saturation(power: float, target: float) -> None:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    sim = BatterySimulator(make_config(), start)
    sim.apply_action(start, ApplyPowerAction(power))
    end = ts(start, 3600)
    full = sim.get_observation(end, 3600)

    assert full.soc_pct == target
    assert full.instantaneous_power_kw == 0
    assert full.mode == "idle"
    assert full.net_energy_kwh_window == power
    assert sim.get_observation(ts(end, 60), 60).net_energy_kwh_window == 0
    assert sim.power_segments(start, ts(end, 60), ts(end, 60)) == [PowerSegment(start, end, power)]


def test_sao_mamede_ac_round_trip_includes_both_conversion_losses() -> None:
    path = Path(__file__).resolve().parents[1] / "config" / "assets.json"
    cfg = next(c for c in load_battery_configs(path) if c.asset_id == "sao-mamede-battery")
    start = datetime(2026, 12, 14, tzinfo=timezone.utc)
    sim = BatterySimulator(cfg, start)
    sim.reset_soc(start, ResetSocAction(10.0))
    assert sim.apply_action(start, ApplyPowerAction(4.99)).applied_power_kw == 0.0
    assert sim.apply_action(start, ApplyPowerAction(75.0)).applied_power_kw == 50.0
    # Usable capacity is 106.25 kWh. At 48 kW stored power this takes 7968.75 s.
    charged_at = start + timedelta(seconds=7968.75)
    full = sim.get_observation(charged_at, 9000)
    assert full.stored_energy_kwh == 118.75
    assert full.soc_pct == 95.0
    assert full.mode == "idle"

    result = sim.apply_action(charged_at, ApplyPowerAction(-75.0))
    assert result.applied_power_kw == -50.0
    assert result.saturation_reasons == ["clamped_to_max_discharge_power"]
    end = ts(start, 16000)
    empty = sim.get_observation(end, 16000)
    assert empty.mode == "idle"
    assert empty.stored_energy_kwh == 12.5
    assert empty.energy_charged_kwh_window == pytest.approx(106.25 / 0.96)
    assert empty.energy_discharged_kwh_window == pytest.approx(102.0)
    ratio = empty.energy_discharged_kwh_window / empty.energy_charged_kwh_window
    assert ratio == pytest.approx(0.96**2)
    assert sim.power_segments(start, end, end) == [
        PowerSegment(start, charged_at, 50.0),
        PowerSegment(charged_at, ts(charged_at, 7344), -50.0),
    ]


def test_partial_second_uptime_matches_energy_window_but_soc_includes_all_elapsed_time() -> None:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    sim = BatterySimulator(make_config(), start)
    sim.apply_action(start, ApplyPowerAction(3.6))
    first = sim.get_observation(start + timedelta(milliseconds=750), 60)
    assert first.window_seconds_effective == 0
    assert first.net_energy_kwh_window == 0
    assert first.stored_energy_kwh == pytest.approx(5.00075)
    second = sim.get_observation(start + timedelta(seconds=15.5), 60)
    assert second.window_seconds_effective == 15
    assert second.net_energy_kwh_window == pytest.approx(0.015)
    assert second.stored_energy_kwh == pytest.approx(5.0155)


def test_segments_clip_both_ends_normalize_utc_and_exclude_idle_intervals() -> None:
    start = datetime(2026, 7, 1, 10, tzinfo=timezone.utc)
    sim = BatterySimulator(make_config(), start)
    sim.apply_action(start, ApplyPowerAction(4.0))
    sim.apply_action(ts(start, 20), ApplyPowerAction(0.0))
    sim.apply_action(ts(start, 25), ApplyPowerAction(-3.0))
    now = ts(start, 60)
    local_start = ts(start, 10).astimezone(timezone(timedelta(hours=1)))
    segments = sim.power_segments(local_start, ts(start, 40), now)
    assert segments == [
        PowerSegment(ts(start, 10), ts(start, 20), 4.0),
        PowerSegment(ts(start, 25), ts(start, 40), -3.0),
    ]
    assert segments[0].start.tzinfo == timezone.utc
    assert sim.power_segments(ts(start, 20), ts(start, 25), now) == []
    segments[0].power_kw = 0.0
    assert sim.power_segments(start, ts(start, 20), now) == [
        PowerSegment(start, ts(start, 20), 4.0)
    ]


def test_unavailable_history_is_distinct_from_an_idle_battery() -> None:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    sim = BatterySimulator(make_config(max_observation_window_seconds=300), start)
    sim.apply_action(start, ApplyPowerAction(2.0))
    now = ts(start, 600)
    for lower, upper in [(299, 300), (600, 601), (400, 400), (500, 300)]:
        with pytest.raises(ValueError):
            sim.power_segments(ts(start, lower), ts(start, upper), now)
    assert sim.power_segments(ts(start, 300), now, now) == [PowerSegment(ts(start, 300), now, 2.0)]
    sim.reset_soc(now, ResetSocAction(50))
    with pytest.raises(ValueError):
        sim.power_segments(ts(now, -1), now, now)
    assert sim.power_segments(now, ts(now, 60), ts(now, 60)) == []


def test_reading_does_not_change_physics_or_split_a_continuous_setpoint() -> None:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    cfg = make_config(initial_soc_pct=90.0, efficiency=0.93)
    sparse, frequent = BatterySimulator(cfg, start), BatterySimulator(cfg, start)
    for sim in (sparse, frequent):
        sim.apply_action(start, ApplyPowerAction(4.1))
    for tick in range(1, 1500):
        at = start + timedelta(seconds=tick * 0.71)
        frequent.get_observation(at, 300)
        frequent.power_segments(start, at, at)
    end = ts(start, 1200)
    assert sparse.power_segments(start, end, end) == frequent.power_segments(start, end, end)
    assert sparse.get_observation(end, 1200) == frequent.get_observation(end, 1200)
    assert frequent.get_observation(end, 1200).net_energy_kwh_window == pytest.approx(1 / 0.93)


@pytest.mark.parametrize("invalid", [float("inf"), float("-inf"), float("nan"), True])
def test_invalid_requests_do_not_advance_the_simulation(invalid: float) -> None:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    sim = BatterySimulator(make_config(), start)
    sim.apply_action(start, ApplyPowerAction(2.0))
    with pytest.raises(ValueError):
        sim.apply_action(ts(start, 300), ApplyPowerAction(invalid))
    with pytest.raises(ValueError):
        sim.reset_soc(ts(start, 300), ResetSocAction(invalid))
    with pytest.raises(InvalidWindowError):
        sim.get_observation(ts(start, 300), 0)
    assert sim.get_observation(ts(start, 60), 60).instantaneous_power_kw == 2.0


def test_clock_regression_cannot_rewrite_power_or_reset_history() -> None:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    sim = BatterySimulator(make_config(), start)
    sim.apply_action(start, ApplyPowerAction(3.0))
    sim.get_observation(ts(start, 600), 600)
    with pytest.raises(ValueError):
        sim.apply_action(start, ApplyPowerAction(-3.0))
    with pytest.raises(ValueError):
        sim.reset_soc(start, ResetSocAction(10.0))
    with pytest.raises(ValueError):
        sim.get_observation(start, 600)
    with pytest.raises(ValueError):
        sim.power_segments(start, ts(start, 300), ts(start, 300))
    assert sim.get_observation(ts(start, 1200), 1200).net_energy_kwh_window == pytest.approx(1.0)
