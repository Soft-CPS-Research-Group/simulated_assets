import io
import json
import sys
from datetime import datetime, timedelta, timezone

import pytest

from simulated_assets.calibrate import calibrate
from simulated_assets.runtime import main, runtime_window
from simulated_assets.simulators.profile import LISBON, LoadProfile
from simulated_assets.simulators.site import Minute

UTC = timezone.utc


def runtime_cycle(end=1):
    stamp = f"2026-12-13T10:{end:02d}:00Z"
    bounds = {
        "period_start": f"2026-12-13 10:{end - 1:02d}:00 +0000",
        "period_end": f"2026-12-13 10:{end:02d}:00 +0000",
    }

    def entity(kind, field, value):
        return {
            "entity_type_id": kind,
            "parameters": {
                "p": {
                    "measurement_unit": "kW",
                    "parameter_type_id": field,
                    "generated": False,
                    "source_reading": {"at": stamp, "status": "fresh"},
                    "final_values": [{**bounds, "value": value}],
                },
                "id": {
                    "parameter_type_id": "electric_vehicle",
                    "final_values": [{"value": "private"}],
                },
            },
        }

    return {
        "timestamp": stamp,
        "truncated": False,
        "payload": {
            **bounds,
            "entities": {
                "plug": entity("ev_charger", "power_in_total", 0),
                "pv": entity("pv_panel", "power_out_total", 5),
            },
        },
    }


def test_read_native_zero_ignore_session_and_sort():
    window = runtime_window([runtime_cycle(2), runtime_cycle(1)], ["plug"], "pv")
    assert [row.end.minute for row in window.minutes] == [1, 2]
    assert window.minutes[0].chargers_kw == [0]
    assert window.minutes[0].solar_kw == 5
    assert "private" not in window.model_dump_json()


@pytest.mark.parametrize(
    "change",
    [
        {"generated": True},
        {"measurement_unit": "kWh"},
        {"source_reading": {"at": "2026-12-13T10:01:00Z", "status": "missing"}},
        {"source_reading": {"at": "2026-12-13T10:02:00Z", "status": "fresh"}},
        {"final_values": []},
        {
            "final_values": [
                {
                    "period_start": "2026-12-13T09:00:00Z",
                    "period_end": "2026-12-13T10:01:00Z",
                    "value": 2,
                }
            ]
        },
    ],
)
def test_generated_stale_or_unaligned_cycles_rejected(change):
    row = runtime_cycle()
    row["payload"]["entities"]["plug"]["parameters"]["p"].update(change)
    with pytest.raises(ValueError):
        runtime_window([row], ["plug"], "pv")


def test_unknown_or_duplicated_channels_and_truncation_rejected():
    row = runtime_cycle()
    for connectors in (["plug", "plug"], ["unknown"], []):
        with pytest.raises(ValueError):
            runtime_window([row], connectors, "pv")
    with pytest.raises(ValueError):
        runtime_window([row | {"truncated": True}], ["plug"], "pv")
    params = row["payload"]["entities"]["pv"]["parameters"]
    params["copy"] = params["p"]
    with pytest.raises(ValueError):
        runtime_window([row], ["plug"], "pv")


@pytest.mark.parametrize(
    "count,end,ok", [("1", "01", True), ("2", "01", False), ("1", "02", False)]
)
def test_cli_checks_whole_requested_window(monkeypatch, capsys, count, end, ok):
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"messages": [runtime_cycle()]})))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "runtime",
            "--minutes",
            count,
            "--end",
            f"2026-12-13T10:{end}:00Z",
            "--connectors",
            "plug",
            "--solar",
            "pv",
        ],
    )
    if ok:
        main()
        assert json.loads(capsys.readouterr().out)["minutes"][0]["solar_kw"] == 5
    else:
        with pytest.raises(SystemExit):
            main()
        output = capsys.readouterr()
        assert not output.out
        assert "private" not in output.err


@pytest.mark.parametrize("month,hours", [(3, 743), (10, 745)])
def test_calibrate_full_month_excludes_ev_and_pv_and_preserves_kwh(month, hours):
    start = datetime(2026, month, 1, tzinfo=LISBON).astimezone(UTC)

    def readings():
        for i in range(hours * 60):
            yield Minute(
                end=start + timedelta(minutes=i + 1),
                chargers_kw=[8],
                solar_kw=17,
                grid_without_battery_kw=-3,
            )

    fitted = calibrate(readings(), 1)
    assert fitted.monthly_base_kwh == pytest.approx(6 * hours)
    assert LoadProfile(fitted).minute_kw(start) == pytest.approx(6)


def test_refuse_incomplete_month_source_switches_and_feedback():
    row = Minute(end="2026-02-01T00:01:00Z", chargers_kw=[0], solar_kw=1, base_load_kw=12)
    with pytest.raises(ValueError, match="Incomplete month"):
        calibrate([row], 1)
    with pytest.raises(ValueError, match="contiguous"):
        calibrate([row, row], 1)
    with pytest.raises(ValueError, match="scope"):
        calibrate([row], 2)
    with pytest.raises(ValueError, match="reference minute"):
        calibrate([row.model_copy(update={"base_load_kw": None})], 1)
    with pytest.raises(ValueError, match="scope"):
        calibrate(
            [
                row,
                Minute(
                    end="2026-02-01T00:02:00Z",
                    chargers_kw=[0],
                    solar_kw=1,
                    grid_without_battery_kw=11,
                ),
            ],
            1,
        )
