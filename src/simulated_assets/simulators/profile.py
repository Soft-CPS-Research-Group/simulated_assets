"""Minute-average building demand, excluding EVs, generation and storage."""

from datetime import datetime, timedelta, timezone
from functools import lru_cache
from math import fsum
from zoneinfo import ZoneInfo

import holidays

from simulated_assets.config import LoadProfileConfig

LISBON = ZoneInfo("Europe/Lisbon")
UTC = timezone.utc


@lru_cache(maxsize=8)
def _holidays(year: int) -> frozenset:
    return frozenset(holidays.country_holidays("PT", years=year))


def is_closed(local: datetime) -> bool:
    return local.weekday() >= 5 or local.date() in _holidays(local.year)


class LoadProfile:
    def __init__(self, config: LoadProfileConfig):
        self.config = config
        self._peaks: dict[tuple[int, int], float] = {}

    def _weight(self, local: datetime, minute: float) -> float:
        curve = self.config.closed if is_closed(local) else self.config.workday
        start = curve[local.hour]
        end = curve[(local.hour + 1) % 24]
        return start + (end - start) * minute / 60

    def _peak_kw(self, year: int, month: int) -> float:
        key = (year, month)
        if key not in self._peaks:
            # Traverse elapsed hours. Spring skips one local hour, autumn repeats one.
            first = datetime(year, month, 1, tzinfo=LISBON)
            following = (first + timedelta(days=32)).replace(day=1)
            start = first.astimezone(UTC)
            hours = (following.astimezone(UTC) - start) // timedelta(hours=1)
            weight_hours = fsum(
                self._weight((start + timedelta(hours=i)).astimezone(LISBON), 30)
                for i in range(hours)
            )
            if len(self._peaks) >= 24:
                self._peaks.clear()
            self._peaks[key] = self.config.monthly_base_kwh / weight_hours
        return self._peaks[key]

    def minute_kw(self, start: datetime) -> float:
        if start.utcoffset() is None or start.second or start.microsecond:
            raise ValueError("Expected the start of an aware whole minute")
        local = start.astimezone(LISBON)
        return self._weight(local, local.minute + 0.5) * self._peak_kw(local.year, local.month)
