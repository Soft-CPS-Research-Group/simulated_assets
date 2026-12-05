# simulated_assets

FastAPI service that provides simulated battery and grid-meter endpoints to
SoftCPS integrations. Percepta can poll the observations and send kW setpoints
to the simulated battery. See the [agent guide](AGENTS.md) for the source map
and caller contracts.

## MVP scope

This repository currently implements two asset types:

- `home_battery`
- `grid_meter` (read-only)

Runtime API exposes three endpoints per `asset_id`:

- `POST /assets/{asset_id}/actions` to apply a power setpoint (`power_kw`)
- `GET /assets/{asset_id}/observations` to read state and windowed energy metrics
- `POST /assets/{asset_id}/reset` to reset battery SOC (`soc_pct`)

For `grid_meter`, only `GET /observations` is supported. Valid requests to
`actions` or `reset` return `400`. Send `window_seconds` as a query parameter
to override the per-asset observation window.

## Battery behavior

- `power_kw > 0`: charging
- `power_kw < 0`: discharging
- `power_kw = 0`: idle
- applied power persists until a new action, reset or SoC limit
- state advances at each request using server time in UTC
- SOC is represented as percentage (`0..100`)
- charging multiplies applied energy by efficiency and discharging divides it by efficiency when updating stored energy
- window energy integrates applied power at the connection, and net energy equals charged minus discharged energy
- reset stops power and starts a fresh observation history at the requested SoC, within the configured bounds

Battery state and history are held in memory. Run one worker to keep a single
state per asset. Restart restores the configured initial state.

## Configuration

Assets are loaded on startup from `config/assets.json`, relative to the working
directory. Provide an `assets` array in an object or a top-level array. Existing
battery entries can omit `asset_type`.
You can override the file path via:

- `SIMULATED_ASSETS_CONFIG=/path/to/assets.json`

Example config is provided in [config/assets.json](config/assets.json).

### `BatteryConfig` fields

- `asset_id`
- `asset_type` (`home_battery`)
- `capacity_kwh`
- `initial_soc_pct`
- `soc_min_pct`
- `soc_max_pct`
- `max_charge_power_kw`
- `min_charge_power_kw`
- `max_discharge_power_kw`
- `min_discharge_power_kw`
- `efficiency`
- `default_observation_window_seconds`
- `max_observation_window_seconds`

### `GridMeterConfig` fields

- `asset_id`
- `asset_type` (`grid_meter`)
- `default_observation_window_seconds`
- `max_observation_window_seconds`

## Grid meter behavior

The meter integrates a synthetic UTC load profile over the requested window,
limited to the process uptime. The profile uses Portuguese public holidays and
weekends, with workday bands at 08:00, 09:00, 17:00 and 19:00 UTC. A full month
integrates to 13,000 kWh, while the bundled meter accepts windows of up to
24 hours. The response represents window energy in kWh. Its
`energy_in_total` is the import for this window. Total export is zero and
unmodelled per-phase values are null.

Example response:

```json
{
  "GR01": {
    "energy_in_total": 2.2,
    "energy_in_l1": null,
    "energy_in_l2": null,
    "energy_in_l3": null,
    "energy_out_total": 0.0,
    "energy_out_l1": null,
    "energy_out_l2": null,
    "energy_out_l3": null
  }
}
```

In Percepta revision `27ad52b`, the v2 SoftCPS mapping and adapter read
`energy_in_total` and `energy_out_total` at the top level, and the HTTP input
passes the body through. With this service's `GR01` envelope, that combination
skips the meter readings. Keep the existing API shape and verify envelope
handling on the Percepta side before relying on its ingestion. [Percepta
mapping](https://github.com/Soft-CPS-Research-Group/Percepta/blob/27ad52becc9d306ffc1b4a723519907e33c64f18/other_environment_files/environments_v2.json#L484) · [Percepta
adapter](https://github.com/Soft-CPS-Research-Group/Percepta/blob/27ad52becc9d306ffc1b4a723519907e33c64f18/app/extension/telemetry_systems/softcps/softcps_telemetry_adapter.py#L445)

## Run

From a fresh checkout, use Python 3.11 as in CI and the Docker image. Run these
commands at the repository root. If `.venv` already uses another interpreter,
create the new environment at a separate path.

```bash
python3.11 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
python -m uvicorn simulated_assets.main:app --host 127.0.0.1 --port 8000 --timeout-keep-alive 30
```

The routes are unauthenticated. Use the loopback instance for local tests.
The 30-second keep-alive keeps idle pooled connections available for pollers
running at about five-second intervals.

## Test

```bash
python -m pytest -q
```

## CI/CD (GitHub Actions)

The [workflow](.github/workflows/ci-cd.yml) runs tests on branch pushes and pull
requests. A successful push to any branch publishes the shared Docker image
`simulated_assets:latest`. Server operation and the manual deployment profile
are documented in [Infra Services](https://github.com/Soft-CPS-Research-Group/opeva_infra_services/tree/main/simulated_assets).
When Watchtower is enabled for a running service on `latest`, it can pick up
the new image.

Required repository secrets:

- `DOCKERHUB_USERNAME`
- `DOCKERHUB_TOKEN`

## Postman

Import the [Postman collection](postman/simulated_assets.postman_collection.json)
and point `baseUrl` to the local process before running battery action and reset
examples. `assetId` and `gridAssetId` default to the two bundled IDs.
`windowSeconds` and `resetSocPct` control the window and reset examples.
The charge and discharge examples check the sign of the applied power. Start
with the bundled battery away from its SoC limits.
