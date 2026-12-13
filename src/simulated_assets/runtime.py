"""Convert reviewed Runtime cycles to anonymous balance inputs on the caller's side."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone

from simulated_assets.simulators.site import MINUTE, BalanceRequest, Minute


def _utc(value: str) -> datetime:
    if not isinstance(value, str):
        raise TypeError("Missing timestamp")
    # Runtime includes both ISO timestamps and '... HH:MM:SS +0000'.
    instant = datetime.fromisoformat(value.replace("Z", "+00:00").replace(" +0000", "+00:00"))
    if instant.utcoffset() is None:
        raise ValueError("Missing timezone")
    return instant.astimezone(timezone.utc)


def _kw(entity: dict, kind: str, end: datetime) -> float:
    candidates = [p for p in entity["parameters"].values() if p["parameter_type_id"] == kind]
    if len(candidates) != 1:
        raise ValueError("Missing or duplicate total power")
    parameter = candidates[0]
    source = parameter["source_reading"]
    values = parameter["final_values"]
    if (
        parameter["measurement_unit"] != "kW"
        or parameter["generated"] is not False
        or source["status"] != "fresh"
        or _utc(source["at"]) != end
        or len(values) != 1
        or _utc(values[0]["period_start"]) != end - MINUTE
        or _utc(values[0]["period_end"]) != end
    ):
        raise ValueError("Expected one native, aligned kW reading per channel")
    return values[0]["value"]


def runtime_window(messages: list[dict], connectors: list[str], solar: str) -> BalanceRequest:
    """Reject partial cycles, unknown installations and changes to the metering boundary."""
    if len(set(connectors)) != len(connectors) or solar in connectors:
        raise ValueError("Invalid channel mapping")
    minutes = []
    for message in messages:
        payload = message["payload"]
        end = _utc(payload["period_end"])
        if (
            message["truncated"] is not False
            or _utc(message["timestamp"]) != end
            or _utc(payload["period_start"]) != end - MINUTE
        ):
            raise ValueError("Truncated or misaligned cycle")
        entities = payload["entities"]
        assets = {
            key: entity["entity_type_id"]
            for key, entity in entities.items()
            if entity["entity_type_id"] in {"ev_charger", "pv_panel", "grid_meter", "battery"}
        }
        expected = dict.fromkeys(connectors, "ev_charger")
        expected[solar] = "pv_panel"
        if assets != expected:
            raise ValueError("Runtime inventory changed or belongs to a different site")
        minutes.append(
            Minute(
                end=end,
                chargers_kw=[_kw(entities[key], "power_in_total", end) for key in connectors],
                solar_kw=_kw(entities[solar], "power_out_total", end),
            )
        )
    return BalanceRequest(minutes=sorted(minutes, key=lambda row: row.end))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--minutes", type=int, required=True, help="Expected number of cycles")
    parser.add_argument("--end", required=True, help="Expected final cycle end with timezone")
    parser.add_argument("--solar", required=True, help="Reviewed PV entity key")
    parser.add_argument("--connectors", nargs="+", required=True, help="Reviewed EV entity keys")
    args = parser.parse_args()
    try:
        request = runtime_window(json.load(sys.stdin)["messages"], args.connectors, args.solar)
        if len(request.minutes) != args.minutes or request.minutes[-1].end != _utc(args.end):
            raise ValueError("Unexpected coverage")
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, OverflowError):
        # Do not echo raw values, vehicle identifiers or other private fields.
        parser.error("Incomplete, invalid or mismatched Runtime data. No window emitted.")
    print(request.model_dump_json(exclude_none=True))


if __name__ == "__main__":
    main()
