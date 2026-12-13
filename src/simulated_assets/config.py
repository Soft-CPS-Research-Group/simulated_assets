from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Config(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid", str_strip_whitespace=True)


class BatteryConfig(Config):
    asset_id: str = Field(min_length=1)
    asset_type: Literal["home_battery"] = "home_battery"
    capacity_kwh: float = Field(gt=0)
    initial_soc_pct: float = Field(ge=0, le=100)
    soc_min_pct: float = Field(ge=0, le=100)
    soc_max_pct: float = Field(ge=0, le=100)
    max_charge_power_kw: float = Field(gt=0)
    min_charge_power_kw: float = Field(ge=0)
    min_discharge_power_kw: float = Field(ge=0)
    max_discharge_power_kw: float = Field(gt=0)
    efficiency: float = Field(gt=0, le=1)
    default_observation_window_seconds: int = Field(gt=0)
    max_observation_window_seconds: int = Field(gt=0)

    @model_validator(mode="after")
    def validate_ranges(self) -> BatteryConfig:
        if self.soc_min_pct >= self.soc_max_pct:
            raise ValueError("soc_min_pct must be less than soc_max_pct")
        if not (self.soc_min_pct <= self.initial_soc_pct <= self.soc_max_pct):
            raise ValueError("initial_soc_pct must be inside [soc_min_pct, soc_max_pct]")
        if self.min_charge_power_kw > self.max_charge_power_kw:
            raise ValueError("min_charge_power_kw must be <= max_charge_power_kw")
        if self.min_discharge_power_kw > self.max_discharge_power_kw:
            raise ValueError("min_discharge_power_kw must be <= max_discharge_power_kw")
        if self.default_observation_window_seconds > self.max_observation_window_seconds:
            raise ValueError(
                "default_observation_window_seconds must be <= max_observation_window_seconds"
            )
        return self


class GridMeterConfig(Config):
    asset_id: str = Field(min_length=1)
    asset_type: Literal["grid_meter"] = "grid_meter"
    default_observation_window_seconds: int = Field(gt=0)
    max_observation_window_seconds: int = Field(gt=0)

    @model_validator(mode="after")
    def validate_ranges(self) -> GridMeterConfig:
        if self.default_observation_window_seconds > self.max_observation_window_seconds:
            raise ValueError(
                "default_observation_window_seconds must be <= max_observation_window_seconds"
            )
        return self


AssetConfig = BatteryConfig | GridMeterConfig


Weight = Annotated[float, Field(ge=0, le=1, strict=True)]


class GrossBudget(Config):
    """Expected total before solar. Only the EV allowance is used to estimate other load."""

    monthly_kwh: float = Field(gt=0, le=1e9, strict=True)
    workday_ev_kwh: float = Field(ge=0, strict=True)
    closed_ev_kwh: float = Field(ge=0, strict=True)

    @model_validator(mode="after")
    def check_budget(self) -> GrossBudget:
        # A local calendar month has at most 23 weekdays.
        high = max(self.closed_ev_kwh, self.workday_ev_kwh)
        if 23 * high + 8 * self.closed_ev_kwh >= self.monthly_kwh:
            raise ValueError("Charger allowance could exhaust the monthly gross budget")
        return self


class LoadProfileConfig(Config):
    # Weights at the start of each Lisbon hour. The next midnight closes the curve.
    workday: list[Weight] = Field(min_length=24, max_length=24)
    closed: list[Weight] = Field(min_length=24, max_length=24)
    monthly_base_kwh: float | None = Field(default=None, gt=0, le=1e9, strict=True)
    gross_budget: GrossBudget | None = None

    @model_validator(mode="after")
    def check_curve(self) -> LoadProfileConfig:
        if (self.monthly_base_kwh is None) == (self.gross_budget is None):
            raise ValueError("Specify exactly one of monthly_base_kwh and gross_budget")
        if max(self.workday + self.closed) != 1 or self.workday[0] != self.closed[0]:
            raise ValueError("Profile peak must be 1 and midnight weights must match")
        return self


class SiteConfig(Config):
    site_id: str = Field(pattern=r"^[a-zA-Z0-9._-]+$")
    connector_count: int = Field(strict=True, ge=1, le=256)
    battery_id: str | None = Field(default=None, min_length=1)
    profile: LoadProfileConfig | None = None


class AssetsFile(Config):
    assets: list[dict]
    sites: list[SiteConfig] = Field(default_factory=list)


def _parse_asset_config(item: dict) -> AssetConfig:
    asset_type = item.get("asset_type", "home_battery")
    if asset_type == "home_battery":
        return BatteryConfig.model_validate(item)
    if asset_type == "grid_meter":
        return GridMeterConfig.model_validate(item)
    raise ValueError(f"Unsupported asset_type: {asset_type}")


def load_config(config_path: Path) -> tuple[list[AssetConfig], list[SiteConfig]]:
    if not config_path.exists():
        raise FileNotFoundError(f"Config file not found: {config_path}")

    raw = json.loads(config_path.read_text(encoding="utf-8"))
    parsed = AssetsFile.model_validate({"assets": raw} if isinstance(raw, list) else raw)
    configs = [_parse_asset_config(item) for item in parsed.assets]
    if not configs:
        raise ValueError("At least one asset config is required")

    return configs, parsed.sites


def load_asset_configs(config_path: Path) -> list[AssetConfig]:
    return load_config(config_path)[0]


def load_battery_configs(config_path: Path) -> list[BatteryConfig]:
    configs = load_asset_configs(config_path)
    batteries = [config for config in configs if isinstance(config, BatteryConfig)]
    if not batteries:
        raise ValueError("At least one battery asset config is required")
    return batteries
