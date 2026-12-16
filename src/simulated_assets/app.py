from __future__ import annotations

import os
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, Field

from simulated_assets import __version__
from simulated_assets.domain import ApplyPowerAction, GridMeterObservationResult, ResetSocAction
from simulated_assets.errors import (
    AssetNotFoundError,
    InvalidSocError,
    InvalidWindowError,
    UnsupportedOperationError,
)
from simulated_assets.registry import AssetRegistry
from simulated_assets.simulators.site import Balance, BalanceRequest

Clock = Callable[[], datetime]


class ApplyActionRequest(BaseModel):
    power_kw: float = Field(strict=True, allow_inf_nan=False)
    valid_until: AwareDatetime | None = None


class ApplyActionResponse(BaseModel):
    requested_power_kw: float
    applied_power_kw: float
    was_saturated: bool
    saturation_reasons: list[str]
    soc_pct: float
    stored_energy_kwh: float
    timestamp: datetime


class ObservationResponse(BaseModel):
    supports_expiry: bool = True
    instantaneous_power_kw: float
    mode: str
    soc_pct: float
    stored_energy_kwh: float
    window_seconds_requested: int
    window_seconds_effective: int
    energy_charged_kwh_window: float
    energy_discharged_kwh_window: float
    net_energy_kwh_window: float
    timestamp: datetime


class GridMeterSampleResponse(BaseModel):
    energy_in_total: float
    energy_in_l1: float | None
    energy_in_l2: float | None
    energy_in_l3: float | None
    energy_out_total: float
    energy_out_l1: float | None
    energy_out_l2: float | None
    energy_out_l3: float | None


class GridMeterObservationResponse(BaseModel):
    GR01: GridMeterSampleResponse


class ResetSocRequest(BaseModel):
    soc_pct: float = Field(ge=0, le=100, strict=True, allow_inf_nan=False)


class ResetSocResponse(BaseModel):
    requested_soc_pct: float
    soc_pct: float
    stored_energy_kwh: float
    applied_power_kw: float
    timestamp: datetime


def utc_now() -> datetime:
    return datetime.now(tz=timezone.utc)


def create_app(
    registry: AssetRegistry | None = None,
    clock: Clock | None = None,
) -> FastAPI:
    clock_fn = clock or utc_now

    if registry is None:
        config_path = Path(os.getenv("SIMULATED_ASSETS_CONFIG", "config/assets.json"))
        registry = AssetRegistry.from_config_file(config_path=config_path, start_time=clock_fn())

    app = FastAPI(title="Simulated Assets API", version=__version__)

    @app.exception_handler(RequestValidationError)
    async def invalid_input(_: Request, exc: RequestValidationError) -> JSONResponse:
        # Never echo telemetry or non-JSON numbers (NaN, Infinity) in error details.
        return JSONResponse(
            status_code=422,
            content={
                "detail": [
                    {"loc": error["loc"], "msg": error["msg"], "type": error["type"]}
                    for error in exc.errors()[:10]
                ]
            },
        )

    @app.post("/sites/{site_id}/balance")
    async def balance(site_id: str, request: BalanceRequest) -> Balance:
        try:
            return registry.balance(site_id, request, clock_fn())
        except AssetNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Unknown site") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/assets/{asset_id}/actions", response_model=ApplyActionResponse)
    async def apply_action(asset_id: str, request: ApplyActionRequest) -> ApplyActionResponse:
        try:
            result = registry.apply_action(
                asset_id=asset_id,
                now=clock_fn(),
                action=ApplyPowerAction(power_kw=request.power_kw, valid_until=request.valid_until),
            )
        except AssetNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (UnsupportedOperationError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        return ApplyActionResponse(
            requested_power_kw=result.requested_power_kw,
            applied_power_kw=result.applied_power_kw,
            was_saturated=result.was_saturated,
            saturation_reasons=result.saturation_reasons,
            soc_pct=result.soc_pct,
            stored_energy_kwh=result.stored_energy_kwh,
            timestamp=result.timestamp,
        )

    @app.get(
        "/assets/{asset_id}/observations",
        response_model=ObservationResponse | GridMeterObservationResponse | GridMeterSampleResponse,
    )
    async def get_observation(
        asset_id: str,
        window_seconds: int | None = Query(default=None),
        flat: bool = False,
    ) -> ObservationResponse | GridMeterObservationResponse | GridMeterSampleResponse:
        try:
            result = registry.get_observation(
                asset_id=asset_id,
                now=clock_fn(),
                window_seconds=window_seconds,
            )
        except AssetNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (InvalidWindowError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if isinstance(result, GridMeterObservationResult):
            sample = GridMeterSampleResponse.model_validate(result, from_attributes=True)
            return sample if flat else GridMeterObservationResponse(GR01=sample)

        return ObservationResponse(
            instantaneous_power_kw=result.instantaneous_power_kw,
            mode=result.mode,
            soc_pct=result.soc_pct,
            stored_energy_kwh=result.stored_energy_kwh,
            window_seconds_requested=result.window_seconds_requested,
            window_seconds_effective=result.window_seconds_effective,
            energy_charged_kwh_window=result.energy_charged_kwh_window,
            energy_discharged_kwh_window=result.energy_discharged_kwh_window,
            net_energy_kwh_window=result.net_energy_kwh_window,
            timestamp=result.timestamp,
        )

    @app.post("/assets/{asset_id}/reset", response_model=ResetSocResponse)
    async def reset_soc(asset_id: str, request: ResetSocRequest) -> ResetSocResponse:
        try:
            result = registry.reset_soc(
                asset_id=asset_id,
                now=clock_fn(),
                action=ResetSocAction(soc_pct=request.soc_pct),
            )
        except AssetNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except InvalidSocError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except (UnsupportedOperationError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        return ResetSocResponse(
            requested_soc_pct=result.requested_soc_pct,
            soc_pct=result.soc_pct,
            stored_energy_kwh=result.stored_energy_kwh,
            applied_power_kw=result.applied_power_kw,
            timestamp=result.timestamp,
        )

    return app
