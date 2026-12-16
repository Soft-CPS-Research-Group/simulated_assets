import itertools
from datetime import datetime, timedelta, timezone
from math import fsum
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from simulated_assets.app import create_app
from simulated_assets.config import SiteConfig, load_config
from simulated_assets.registry import AssetRegistry
from simulated_assets.simulators.profile import LISBON, LoadProfile

CONFIG = Path("config/assets.json")
UTC = timezone.utc
T0 = datetime(2026, 12, 14, 8, 0, tzinfo=UTC)
FACTORY = "/sites/sao-mamede/balance"
HQ = "/sites/hq/balance"
BATTERY = "/assets/sao-mamede-battery"


@pytest.fixture
def service():
    clock = [T0]
    app = create_app(AssetRegistry.from_config_file(CONFIG, T0), clock=lambda: clock[0])
    with TestClient(app) as client:
        yield client, clock


def minute(offset=1, **fields):
    end = T0 + timedelta(minutes=offset)
    return {"end": end.isoformat(), "chargers_kw": [0] * 3, "solar_kw": 0} | fields


def calculate(client, *rows, uri=FACTORY):
    result = client.post(uri, json={"minutes": rows})
    assert result.status_code == 200, result.text
    value = result.json()
    assert value["simulated"] is True
    assert value["timestamp"] == value["period_end"]
    assert value["window_seconds"] == 60 * len(rows)
    if value["base_load_kw"] is not None:
        for flow in ("in", "out"):
            assert value[f"power_{flow}_total"] == pytest.approx(
                value[f"energy_{flow}_total"] * 60 / len(rows)
            )
        assert value["power_in_total"] - value["power_out_total"] == pytest.approx(
            value["base_load_kw"] + value["flexible_net_kw"]
        )
    return value


def test_import_export_are_split_per_minute_and_retry_is_idempotent(service):
    client, clock = service
    clock[0] += timedelta(minutes=2)
    rows = (
        minute(1, chargers_kw=[4, 10, 0], base_load_kw=6),
        minute(2, solar_kw=26, base_load_kw=6),
    )
    result = calculate(client, *rows)
    assert result == calculate(client, *rows)
    assert result["power_in_total"] == pytest.approx(10)
    assert result["power_out_total"] == pytest.approx(10)
    assert result["energy_out_total"] == pytest.approx(20 / 60)
    assert result["base_source"] == "provided_load"


def test_reversal_inside_one_minute_uses_applied_ac_segments(service):
    client, clock = service
    assert client.post(BATTERY + "/actions", json={"power_kw": 90}).json()["applied_power_kw"] == 50
    clock[0] += timedelta(seconds=24)
    assert client.post(BATTERY + "/actions", json={"power_kw": -20}).is_success
    clock[0] += timedelta(seconds=36)
    result = calculate(client, minute(base_load_kw=5))
    assert result["power_in_total"] == pytest.approx(55 * 0.4)
    assert result["power_out_total"] == pytest.approx(15 * 0.6)
    assert result["battery_charged_kwh"] == pytest.approx(50 * 24 / 3600)
    assert result["battery_discharged_kwh"] == pytest.approx(20 * 36 / 3600)
    # Site demand cannot leak into the independently simulated battery.
    observed = client.get(BATTERY + "/observations?window_seconds=60").json()
    assert observed["net_energy_kwh_window"] == pytest.approx(8 / 60)


def test_discharge_saturates_during_minute(service):
    client, clock = service
    # Reserve 30 s at -36 kW AC above minimum SoC.
    soc = 10 + (36 * 30 / 3600 / 0.96) / 125 * 100
    assert client.post(BATTERY + "/reset", json={"soc_pct": soc}).is_success
    assert client.post(BATTERY + "/actions", json={"power_kw": -36}).is_success
    clock[0] += timedelta(minutes=1)
    result = calculate(client, minute(base_load_kw=10))
    assert result["power_in_total"] == pytest.approx(5)
    assert result["power_out_total"] == pytest.approx(13)


def test_supplied_grid_includes_pv_and_evs_and_replaces_estimate(service):
    client, clock = service
    clock[0] += timedelta(minutes=1)
    result = calculate(
        client, minute(grid_without_battery_kw=-4, chargers_kw=[5] + [0] * 18, solar_kw=20), uri=HQ
    )
    assert result["base_source"] == "provided_grid"
    assert result["base_load_kw"] == 11
    assert result["power_out_total"] == pytest.approx(4)
    assert result["power_in_total"] == 0


def test_unmetered_factory_only_reports_partial_result(service):
    client, clock = service
    clock[0] += timedelta(minutes=1)
    result = calculate(client, minute(chargers_kw=[1, 0, 3], solar_kw=30))
    assert result["base_source"] == "unavailable"
    assert result["flexible_net_kw"] == -26
    for key in (
        "base_load_kw",
        "energy_in_total",
        "power_in_total",
        "energy_out_total",
        "power_out_total",
    ):
        assert result[key] is None


def test_hq_supplied_load_replaces_profile_and_can_export(service):
    client, clock = service
    clock[0] += timedelta(minutes=15)
    rows = [minute(i, chargers_kw=[0] * 19, solar_kw=10) for i in range(1, 16)]
    default = calculate(client, *rows, uri=HQ)
    assert default["base_source"] == "profile"
    assert default["base_load_kw"] > 10
    other = calculate(client, *(r | {"base_load_kw": 0} for r in rows), uri=HQ)
    assert other["power_out_total"] == pytest.approx(10)
    assert other["energy_out_total"] == pytest.approx(2.5)


def test_unavailable_battery_history_never_becomes_zero(service):
    client, clock = service
    clock[0] += timedelta(seconds=30)
    assert client.post(BATTERY + "/reset", json={"soc_pct": 45}).is_success
    clock[0] += timedelta(seconds=30)
    response = client.post(FACTORY, json={"minutes": [minute(base_load_kw=60)]})
    assert response.status_code == 400
    assert "history" in response.json()["detail"]


@pytest.mark.parametrize(
    "rows,code",
    [
        ([], 422),
        ([minute(4)], 400),
        ([minute(1), minute(3)], 422),
        ([minute(2), minute(1)], 422),
        ([minute(1), minute(1)], 422),
        ([minute(1), minute(2, base_load_kw=0)], 422),
        ([minute(end="2026-12-14T08:01:00")], 422),
        ([minute(end="2026-12-14T08:01:03Z")], 422),
        ([minute(chargers_kw=[0, 0])], 400),
        ([minute(chargers_kw=[False, 0, 0])], 422),
        ([minute(solar_kw=-1)], 422),
        ([minute(solar_kw=None)], 422),
        ([minute(base_load_kw=0, grid_without_battery_kw=0)], 422),
        ([minute(grid_without_battery_kw=-1)], 400),
        ([minute(battery_kw=-1)], 422),
    ],
)
def test_bad_windows(service, rows, code):
    client, clock = service
    clock[0] += timedelta(minutes=3)
    assert client.post(FACTORY, json={"minutes": rows}).status_code == code


def test_legacy_flat_opt_in_and_unknown_sites(service):
    client, clock = service
    clock[0] += timedelta(minutes=1)
    path = "/assets/hq-grid-meter/observations?window_seconds=60"
    nested = client.get(path).json()
    flat = client.get(path + "&flat=true").json()
    assert flat == nested["GR01"]
    assert flat["energy_in_total"] > 0
    assert flat["energy_in_l1"] is None
    assert client.post("/sites/nope/balance", json={"minutes": [minute()]}).status_code == 404


@pytest.mark.parametrize("bad_number", ["NaN", "Infinity", "1e400", "true"])
def test_invalid_power_rejected_without_state_change(service, bad_number):
    client, _clock = service
    response = client.post(
        BATTERY + "/actions",
        content='{"power_kw":' + bad_number + "}",
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422
    assert "input" not in response.json()["detail"][0]
    assert client.get(BATTERY + "/observations").json()["instantaneous_power_kw"] == 0


def test_bindings_reject_reused_battery_and_unknown_asset():
    assets, sites = load_config(CONFIG)
    for extra in (
        sites[0],
        SiteConfig(site_id="x", connector_count=1, battery_id="not-here"),
        sites[1].model_copy(update={"site_id": "another"}),
    ):
        with pytest.raises(ValueError):
            AssetRegistry.from_configs(assets, T0, sites + [extra])


@pytest.mark.parametrize(
    "year,month,days,hours",
    [(2024, 2, 29, 696), (2026, 3, 31, 743), (2026, 10, 31, 745), (2026, 12, 31, 744)],
)
def test_local_calendar_energy_including_dst_and_leap_year(year, month, days, hours):
    profile = LoadProfile(load_config(CONFIG)[1][0].profile)
    local_start = datetime(year, month, 1, tzinfo=LISBON)
    start = local_start.astimezone(UTC)
    end = (local_start + timedelta(days=days)).astimezone(UTC)
    assert end - start == timedelta(hours=hours)
    kwh = fsum(profile.minute_kw(start + timedelta(minutes=i)) for i in range(hours * 60)) / 60
    assert kwh == pytest.approx(13000, abs=1e-8)


def test_holiday_weekend_ramp_and_timezone():
    profile = LoadProfile(load_config(CONFIG)[1][0].profile)
    holiday = datetime(2026, 12, 8, 10, tzinfo=UTC)
    assert profile.minute_kw(holiday) == pytest.approx(
        profile.minute_kw(holiday + timedelta(days=5))
    )
    morning = [profile.minute_kw(T0 + timedelta(minutes=i)) for i in range(60)]
    assert all(a < b for a, b in itertools.pairwise(morning))
    assert profile.minute_kw(holiday) < min(morning)
    summer = datetime(2026, 7, 6, 8, tzinfo=UTC)
    assert profile.minute_kw(summer) == profile.minute_kw(summer.astimezone(LISBON))
    assert profile.minute_kw(summer) > 2 * profile.minute_kw(summer - timedelta(hours=1))


def test_gross_budget_counts_portuguese_holidays_and_keeps_real_charging():
    assets, sites = load_config(CONFIG)
    profile = sites[0].profile.model_dump(exclude_none=True)
    del profile["monthly_base_kwh"]
    profile["gross_budget"] = {"monthly_kwh": 13000, "workday_ev_kwh": 200, "closed_ev_kwh": 5}
    site = SiteConfig(site_id="example", connector_count=1, profile=profile)
    model = LoadProfile(site.profile)
    # 8 weekend days and 3 weekday holidays (1, 8 and 25 December).
    assert model.base_target_kwh(2026, 12) == 13000 - 20 * 200 - 11 * 5
    start = datetime(2026, 12, 8, 12, tzinfo=UTC)
    registry = AssetRegistry.from_configs(assets, start, [site])
    with TestClient(create_app(registry, clock=lambda: T0)) as client:
        for kw in [0, 7]:
            row = minute(end=(start + timedelta(minutes=1)).isoformat(), chargers_kw=[kw])
            result = calculate(client, row, uri="/sites/example/balance")
            assert result["profile_basis"] == "gross_before_solar"
            assert result["power_in_total"] == pytest.approx(model.minute_kw(start) + kw)
        supplied = calculate(client, row | {"base_load_kw": 2}, uri="/sites/example/balance")
        assert supplied["profile_basis"] is None
        assert supplied["power_in_total"] == pytest.approx(9)


def test_refuse_ambiguous_or_exhausted_budget():
    profile = load_config(CONFIG)[1][0].profile.model_dump(exclude_none=True)
    profile["gross_budget"] = {"monthly_kwh": 13000, "workday_ev_kwh": 200, "closed_ev_kwh": 5}
    with pytest.raises(ValueError, match="exactly one"):
        SiteConfig(site_id="x", connector_count=1, profile=profile)
    del profile["monthly_base_kwh"]
    profile["gross_budget"]["monthly_kwh"] = 4000
    with pytest.raises(ValueError, match="exhaust"):
        SiteConfig(site_id="x", connector_count=1, profile=profile)


def test_expiring_battery_integrates_only_until_deadline_and_preserves_past_soc(service):
    client, clock = service

    def send(power, offset):
        expiry = (clock[0] + timedelta(seconds=offset)).isoformat()
        return client.post(BATTERY + "/actions", json={"power_kw": power, "valid_until": expiry})

    assert send(25, 0).status_code == 400
    assert send(25, 66).status_code == 400
    assert send(25, 40).status_code == 200
    clock[0] += timedelta(seconds=30)
    assert send(25, 35).status_code == 200
    clock[0] += timedelta(seconds=50)
    assert send(-12, 20).status_code == 200
    clock[0] += timedelta(seconds=40)
    first, second = calculate(client, minute()), calculate(client, minute(2))
    assert first["battery_charged_kwh"] == pytest.approx(25 / 60)
    assert second["battery_charged_kwh"] == pytest.approx(25 * 5 / 3600)
    assert second["battery_discharged_kwh"] == pytest.approx(12 * 20 / 3600)
    assert first["battery_soc_pct"] == pytest.approx(50 + 25 / 60 * 0.96 * 100 / 125)
    status = client.get(BATTERY + "/observations").json()
    assert status["supports_expiry"] and status["instantaneous_power_kw"] == 0
    assert second["battery_soc_pct"] == pytest.approx(status["soc_pct"])
