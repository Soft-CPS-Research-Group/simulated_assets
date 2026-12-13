from __future__ import annotations

from datetime import datetime
from pathlib import Path

from simulated_assets.config import (
    AssetConfig,
    BatteryConfig,
    GridMeterConfig,
    SiteConfig,
    load_config,
)
from simulated_assets.domain import (
    ActionResult,
    ApplyPowerAction,
    AssetSimulator,
    GridMeterObservationResult,
    ObservationResult,
    ResetResult,
    ResetSocAction,
)
from simulated_assets.errors import AssetNotFoundError
from simulated_assets.simulators import BatterySimulator, GridMeterSimulator
from simulated_assets.simulators.site import Balance, BalanceRequest, SiteMeter


class AssetRegistry:
    def __init__(
        self, simulators: dict[str, AssetSimulator], sites: list[SiteConfig] | None = None
    ) -> None:
        if not simulators:
            raise ValueError("AssetRegistry requires at least one simulator")
        self._simulators = simulators
        self._sites: dict[str, SiteMeter] = {}
        linked = set()
        for site in sites or ():
            if site.site_id in self._sites:
                raise ValueError(f"Duplicate site_id: {site.site_id}")
            battery = None
            if site.battery_id is not None:
                battery = simulators.get(site.battery_id)
                if not isinstance(battery, BatterySimulator) or site.battery_id in linked:
                    raise ValueError(f"Missing, invalid or shared battery: {site.battery_id}")
                linked.add(site.battery_id)
            self._sites[site.site_id] = SiteMeter(site, battery)

    def balance(self, site_id: str, request: BalanceRequest, now: datetime) -> Balance:
        if site_id not in self._sites:
            raise AssetNotFoundError(site_id)
        return self._sites[site_id].calculate(request, now)

    @classmethod
    def from_config_file(cls, config_path: Path, start_time: datetime) -> AssetRegistry:
        configs, sites = load_config(config_path)
        return cls.from_configs(configs, start_time=start_time, sites=sites)

    @classmethod
    def from_configs(
        cls,
        configs: list[AssetConfig],
        start_time: datetime,
        sites: list[SiteConfig] | None = None,
    ) -> AssetRegistry:
        simulators: dict[str, AssetSimulator] = {}
        for config in configs:
            if config.asset_id in simulators:
                raise ValueError(f"Duplicate asset_id found: {config.asset_id}")

            if isinstance(config, BatteryConfig):
                simulators[config.asset_id] = BatterySimulator(config, start_time=start_time)
                continue

            if isinstance(config, GridMeterConfig):
                simulators[config.asset_id] = GridMeterSimulator(config, start_time=start_time)
                continue

            raise ValueError(f"Unsupported asset config: {type(config).__name__}")

        return cls(simulators, sites)

    def apply_action(
        self,
        asset_id: str,
        now: datetime,
        action: ApplyPowerAction,
    ) -> ActionResult:
        simulator = self._simulators.get(asset_id)
        if simulator is None:
            raise AssetNotFoundError(asset_id)
        return simulator.apply_action(now=now, action=action)

    def get_observation(
        self,
        asset_id: str,
        now: datetime,
        window_seconds: int | None,
    ) -> ObservationResult | GridMeterObservationResult:
        simulator = self._simulators.get(asset_id)
        if simulator is None:
            raise AssetNotFoundError(asset_id)
        return simulator.get_observation(now=now, window_seconds=window_seconds)

    def reset_soc(
        self,
        asset_id: str,
        now: datetime,
        action: ResetSocAction,
    ) -> ResetResult:
        simulator = self._simulators.get(asset_id)
        if simulator is None:
            raise AssetNotFoundError(asset_id)
        return simulator.reset_soc(now=now, action=action)
