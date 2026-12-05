# Working on Simulator Assets

`simulated_assets` is a FastAPI service that provides simulated battery actuation and telemetry and a synthetic grid meter to the SoftCPS integration. Percepta's [telemetry launcher](https://github.com/Soft-CPS-Research-Group/Percepta/blob/main/app/extension/telemetry_systems/softcps/softcps_telemetry_launcher.py) uses the polling interval as `window_seconds`. Check the [telemetry adapter](https://github.com/Soft-CPS-Research-Group/Percepta/blob/main/app/extension/telemetry_systems/softcps/softcps_telemetry_adapter.py) for payload extraction and units. The [target adapter](https://github.com/Soft-CPS-Research-Group/Percepta/blob/main/app/extension/target_systems/softcps/softcps_target_adapter.py) sends battery `power_kw` to `/actions`. This service updates simulated state in its own process. Community inventory, live dispatch authorization and training environments belong to their respective services.

## Find the owning path

| Change | Entry points and tests |
| --- | --- |
| Startup, route, payload or asset type | [ASGI entry point](src/simulated_assets/main.py), [API factory and models](src/simulated_assets/app.py), [configuration](src/simulated_assets/config.py), [registry](src/simulated_assets/registry.py) and [domain models](src/simulated_assets/domain/models.py). A new asset type needs config parsing, registry construction and an API mapping for its observation. Check [HTTP tests](tests/test_api.py) and update the [Postman collection](postman/simulated_assets.postman_collection.json) when the contract changes. |
| Battery simulation | [Battery model](src/simulated_assets/simulators/battery.py) and [tests](tests/test_battery_simulator.py). Keep time integration in the simulator. |
| Grid telemetry profile | [Grid meter model](src/simulated_assets/simulators/grid_meter.py) and [tests](tests/test_grid_meter_simulator.py). Confirm Percepta's expected wire shape and units. |

## Preserve these contracts

- The registry loads once from `SIMULATED_ASSETS_CONFIG` or `config/assets.json` relative to the working directory. Keep both supported JSON layouts (an array or an object with `assets`) and the legacy battery default for entries without `asset_type`. The bundled IDs `sao-mamede-battery` and `hq-grid-meter` appear in [Percepta mappings](https://github.com/Soft-CPS-Research-Group/Percepta/blob/main/other_environment_files/environments_v2.json). Coordinate ID, route and payload changes with those consumers.
- Keep one service process for each intended state. Battery state and power-segment history are in memory. Restart restores the configured initial state, and multiple workers would hold independent states. The injected clock lets tests advance deterministically. Keep timezone-aware input normalized to UTC.
- Battery commands use positive kW for charging and negative kW for discharging. Preserve deadbands, power/SoC bounds, requested vs applied power and saturation reasons. Integrate the prior applied power before a new action or read. Apply efficiency to stored energy, and compute window totals from the applied kW at the connection. A reset clears the setpoint, integration history and window uptime.
- The grid meter is read-only. Preserve `GR01`, per-window kWh, zero total export and null phase fields. Normalize the profile to 13,000 kWh over a full UTC calendar month with the current workday and Portuguese holiday rules. Both paths use the configured window bounds. The meter clips to startup uptime. The battery reports requested and effective windows and measures uptime since its last reset or startup. See the envelope compatibility note for Percepta `27ad52b`. [Meter behavior and integration](README.md#grid-meter-behavior)
- Unknown asset IDs return 404, invalid windows or unsupported operations return 400, and malformed inputs return 422.

## Run, verify and publish

- Follow [local setup](README.md#run) and use Python 3.11 to match CI and Docker. Use the existing injected clocks in tests and run `python -m pytest -q`. The routes are unauthenticated. For an HTTP check, point Postman to a disposable loopback process. The collection includes mutating battery requests.
- Preserve the 30-second keep-alive for Percepta polling. The [workflow](.github/workflows/ci-cd.yml) tests branch pushes and pull requests, and every successful branch push can publish the shared `simulated_assets:latest` tag. In the Infra manual profile, an enabled Watchtower can update a running service using that tag. Use [Infra Services](https://github.com/Soft-CPS-Research-Group/opeva_infra_services/tree/main/simulated_assets) for deployment and installed image selection.
