"""Fit an offline profile from an independently metered, complete local month."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterable
from datetime import timedelta
from math import fsum
from statistics import median

from simulated_assets.config import LoadProfileConfig
from simulated_assets.simulators.profile import LISBON, UTC, is_closed
from simulated_assets.simulators.site import MINUTE, Minute


def calibrate(rows: Iterable[Minute], connector_count: int) -> LoadProfileConfig:
    # Each hourly bin is centred on hh:30. Use the median to reduce sensitivity
    # to exceptional demand. Monthly energy still accounts for every real kWh.
    bins = [[[] for _ in range(24)] for _ in range(2)]
    expected = end = None
    for row in rows:
        local = (row.end - MINUTE).astimezone(LISBON)
        if expected is None:
            first = local.replace(day=1, hour=0, minute=0)
            end = (first + timedelta(days=32)).replace(day=1).astimezone(UTC)
            expected = first.astimezone(UTC) + MINUTE
            use_grid = row.grid_without_battery_kw is not None
        if row.end != expected or row.end > end:
            raise ValueError("Expected one contiguous Lisbon calendar month")
        if len(row.chargers_kw) != connector_count or (
            (row.grid_without_battery_kw is not None) != use_grid
        ):
            raise ValueError("Inconsistent scope or source in the reference month")
        bins[is_closed(local)][local.hour].append(row.supplied_load())
        expected += MINUTE

    if end is None or expected != end + MINUTE:
        raise ValueError("Incomplete month")
    total = fsum(kw for day in bins for hour in day for kw in hour) / 60
    curves = []
    for day in bins:
        centres = [median(hour) for hour in day]
        curves.append([(centres[i - 1] + centres[i]) / 2 for i in range(24)])
    # Shared midnight knot prevents a step at the start/end of a weekend.
    curves[0][0] = curves[1][0] = (curves[0][0] + curves[1][0]) / 2
    peak = max(map(max, curves))
    if peak <= 0:
        raise ValueError("No representative nonzero load in reference month")
    return LoadProfileConfig(
        monthly_base_kwh=total,
        workday=[kw / peak for kw in curves[0]],
        closed=[kw / peak for kw in curves[1]],
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--connector-count", type=int, required=True)
    args = parser.parse_args()
    try:
        profile = calibrate(
            (Minute.model_validate_json(line) for line in sys.stdin), args.connector_count
        )
    except (ValueError, OverflowError):
        parser.error("Incomplete or invalid reference month. No profile emitted.")
    print(profile.model_dump_json(indent=2, exclude_none=True))


if __name__ == "__main__":
    main()
