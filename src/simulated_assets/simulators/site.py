"""Read-only, time-aligned site balances. Never publish or cache client data."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from math import fsum
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, computed_field, model_validator

from simulated_assets.config import SiteConfig
from simulated_assets.simulators.battery import BatterySimulator
from simulated_assets.simulators.profile import LoadProfile

MINUTE = timedelta(minutes=1)
Power = Annotated[float, Field(strict=True, allow_inf_nan=False, ge=0, le=1e6)]
SignedPower = Annotated[float, Field(strict=True, allow_inf_nan=False, ge=-1e6, le=1e6)]


class Minute(BaseModel):
    """AC averages in kW. EVs and PV are unsigned and refer to the same minute."""

    model_config = ConfigDict(extra="forbid")
    end: AwareDatetime
    chargers_kw: list[Power] = Field(min_length=1, max_length=256)
    solar_kw: Power
    base_load_kw: Power | None = None
    grid_without_battery_kw: SignedPower | None = None

    def supplied_load(self) -> float:
        if self.base_load_kw is not None:
            return self.base_load_kw
        if self.grid_without_battery_kw is None:
            raise ValueError("A reference minute requires load or pre-battery grid power")
        load = self.grid_without_battery_kw - fsum(self.chargers_kw) + self.solar_kw
        if load < -1e-9:
            raise ValueError("Grid, EV and PV readings imply a negative building load")
        return max(0.0, load)

    @model_validator(mode="after")
    def check_inputs(self) -> Minute:
        self.end = self.end.astimezone(timezone.utc)
        if self.end.second or self.end.microsecond or not 2 <= self.end.year <= 9998:
            raise ValueError("Expected a complete minute ending on the UTC minute grid")
        if self.base_load_kw is not None and self.grid_without_battery_kw is not None:
            raise ValueError("Supply either building load or grid power, never both")
        return self


class BalanceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    minutes: list[Minute] = Field(min_length=1, max_length=1440)

    @model_validator(mode="after")
    def check_continuity(self) -> BalanceRequest:
        first = self.minutes[0]
        for offset, row in enumerate(self.minutes):
            if row.end - first.end != offset * MINUTE:
                raise ValueError("Supply consecutive minutes in ascending order, without gaps")
            if (row.base_load_kw is None) != (first.base_load_kw is None) or (
                (row.grid_without_battery_kw is None) != (first.grid_without_battery_kw is None)
            ):
                raise ValueError("Use one baseline source throughout each window")
        return self


class Balance(BaseModel):
    site_id: str
    simulated: Literal[True] = True
    base_source: Literal["profile", "provided_load", "provided_grid", "unavailable"]
    profile_basis: Literal["gross_before_solar", "building_only"] | None = None
    period_start: datetime
    period_end: datetime
    window_seconds: int
    base_load_kw: float | None
    chargers_kw: float
    solar_kw: float
    battery_charged_kwh: float
    battery_discharged_kwh: float
    battery_soc_pct: float | None = None
    # EV + battery - PV. Incomplete when the building load is unknown.
    flexible_net_kw: float
    power_in_total: float | None
    power_out_total: float | None
    energy_in_total: float | None
    energy_out_total: float | None

    @computed_field
    @property
    def timestamp(self) -> datetime:
        """The SoftCPS adapter otherwise falls back to request time."""
        return self.period_end


class SiteMeter:
    def __init__(self, config: SiteConfig, battery: BatterySimulator | None):
        self.config = config
        self.battery = battery
        self.profile = LoadProfile(config.profile) if config.profile else None

    def calculate(self, request: BalanceRequest, now: datetime) -> Balance:
        minutes = request.minutes
        first, last = minutes[0], minutes[-1]
        start, end = first.end - MINUTE, last.end
        if end > now:
            raise ValueError("Future or unfinished minutes cannot be used")
        if any(len(row.chargers_kw) != self.config.connector_count for row in minutes):
            raise ValueError(f"Expected {self.config.connector_count} charger channels per minute")

        ev = [fsum(row.chargers_kw) for row in minutes]
        if first.grid_without_battery_kw is not None or first.base_load_kw is not None:
            source = (
                "provided_grid" if first.grid_without_battery_kw is not None else "provided_load"
            )
            base = [row.supplied_load() for row in minutes]
        elif self.profile:
            source = "profile"
            base = [self.profile.minute_kw(row.end - MINUTE) for row in minutes]
        else:
            source = "unavailable"
            base = []

        segments = self.battery.power_segments(start, end, now) if self.battery else []
        seg = 0
        imported = exported = charged = discharged = 0.0
        for index, row in enumerate(minutes):
            # Keep minute means fixed. Split at every AC power transition, including
            # saturation. Summing a signed net before splitting would erase exports.
            grid_kw = ev[index] - row.solar_kw + (base[index] if base else 0)
            cursor = row.end - MINUTE
            while cursor < row.end:
                stop = row.end
                battery_kw = 0.0
                if seg < len(segments):
                    part = segments[seg]
                    if cursor < part.start:
                        stop = min(stop, part.start)
                    else:
                        stop = min(stop, part.end)
                        battery_kw = part.power_kw
                        if stop == part.end:
                            seg += 1
                hours = (stop - cursor).total_seconds() / 3600
                charged += max(battery_kw, 0) * hours
                discharged += max(-battery_kw, 0) * hours
                imported += max(grid_kw + battery_kw, 0) * hours
                exported += max(-grid_kw - battery_kw, 0) * hours
                cursor = stop

        n = len(minutes)
        ev_kw = fsum(ev) / n
        solar_kw = fsum(row.solar_kw for row in minutes) / n
        return Balance(
            site_id=self.config.site_id,
            base_source=source,
            profile_basis=(
                "gross_before_solar" if self.config.profile.gross_budget else "building_only"
            )
            if source == "profile"
            else None,
            period_start=start,
            period_end=end,
            window_seconds=n * 60,
            base_load_kw=fsum(base) / n if base else None,
            chargers_kw=ev_kw,
            solar_kw=solar_kw,
            battery_charged_kwh=charged,
            battery_discharged_kwh=discharged,
            battery_soc_pct=self.battery.soc_at(end, now) if self.battery else None,
            flexible_net_kw=ev_kw - solar_kw + (charged - discharged) * 60 / n,
            power_in_total=imported * 60 / n if base else None,
            power_out_total=exported * 60 / n if base else None,
            energy_in_total=imported if base else None,
            energy_out_total=exported if base else None,
        )
