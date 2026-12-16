# simulated_assets

FastAPI service for simulating a battery and grid exchange. The site calculator accepts
minute averages from a caller. It neither contacts a broker nor writes readings to a site.
Keep simulated results separate from measured history, real KPIs and physical control.

## Run

Use Python 3.11 and run from the repository root.

```bash
python3.11 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
python -m pytest -q
python -m uvicorn simulated_assets.main:app --host 127.0.0.1 --port 8000 --workers 1 --timeout-keep-alive 30
```

The API has no built-in authentication. Bind it to loopback or use a trusted network
with authenticated ingress. Restrict access to battery actions and resets. Use one worker
per simulated state. A restart restores the configured initial charge and clears history.
See the [Postman collection](postman/simulated_assets.postman_collection.json) for local
requests, including ones that change the simulated battery. Keep its target on loopback.

## Site balances

Use `POST /sites/{site_id}/balance` for a read-only calculation. The caller supplies
1 to 1,440 consecutive, completed minutes, oldest first. Each `end` has a time zone and
identifies the end of the preceding minute. All powers are AC averages in kW. Supply
one nonnegative entry per monitored connector and one nonnegative solar total.
Zero is a valid observation. Missing, generated or stale readings must stay out of the
request. The [Runtime adapter](src/simulated_assets/runtime.py) checks this before
stripping channel identifiers. The endpoint itself accepts hypothetical scenarios too.

| Site | Inputs in the bundled example | Building demand |
| --- | --- | --- |
| `hq` | 19 EV channels, solar | Provisional Lisbon profile, replaceable by reference data |
| `sao-mamede` | 3 monitored EV channels, solar, `sao-mamede-battery` | Supply reference data or configure a separate profile |

For example, replay one office minute with a single active plug.

```bash
curl -fsS http://127.0.0.1:8000/sites/hq/balance -H 'Content-Type: application/json' -d '{
  "minutes": [{
    "end": "2026-03-25T12:01:00Z",
    "chargers_kw": [4,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0],
    "solar_kw": 8
  }]
}'
```

Use one source of building demand throughout a request.

- `base_load_kw` supplies other consumption, excluding EVs, PV and the virtual battery.
- `grid_without_battery_kw` supplies signed net power at the connection before adding
  the simulated battery. Import is positive. Demand is reconstructed by subtracting
  EV charging and adding solar. A negative inferred demand is rejected.
- Omit both to use the site's profile. When no profile exists, `base_source` is
  `unavailable`. Building and grid totals are null and `flexible_net_kw` reports just
  EV plus battery minus solar. An equipment rating cannot establish building load.

```text
grid kW = building kW + EV kW - PV kW + battery AC kW
```

The calculation splits each minute at battery transitions and integrates import and
export separately. It holds EV, PV and building averages constant inside each minute.
Faster changes in those channels cannot be reconstructed. The battery history must
cover the entire request, including the first minute. After startup or reset, wait for
a complete minute. For older replays use an isolated registry with an injected clock
and replay the battery commands first. Unknown history returns HTTP 400.

Every site response has `simulated: true`, `base_source`, the interval bounds, and a
`timestamp` matching `period_end`. The two `energy_*_total` fields are window kWh and
`power_*_total` are directional mean kW. Component powers are window averages.
Battery totals are AC kWh. Phase measurements are unavailable. A caller must preserve
the simulation label even if a downstream adapter only extracts energy values.

### Runtime input

Run the converter on the trusted caller. Feed it a reviewed Runtime response containing
`messages`. Supply the expected end, cycle count, PV entity and all connector keys
from the same installation. For example, with `CONNECTORS` defined as a Bash array
and the other variables set by the caller, pipe the result to the local calculator.

```bash
set -o pipefail
python -m simulated_assets.runtime --end "$END" --minutes "$COUNT" \
  --solar "$PV" --connectors "${CONNECTORS[@]}" < "$RUNTIME_RESPONSE" |
  curl -fsS -H 'Content-Type: application/json' --data-binary @- \
    "http://127.0.0.1:8000/sites/$SITE/balance"
```

This checks channel identity, kW units, original source time, cycle bounds, freshness
and completeness. No vehicle identity, token or connector key is sent to the simulator.
A change to the set of chargers, panels, meters or batteries requires a mapping review.
A short response is rejected even when its included minutes are consecutive.

### Profile and calibration

The office scenario provisionally assigns **13,000 kWh per month to building load
alone**. Verify the accounting boundary before interpreting absolute demand. If the
original energy already includes EV charging, adding EVs again overstates demand.
The initial hourly shapes are assumptions. Weekends and Portuguese public holidays use
the closed curve. The profile interpolates hourly weights in Europe/Lisbon and normalizes
the actual elapsed hours of each local month, including daylight saving changes.

If the reference is gross consumption **including EVs before solar**, replace
`monthly_base_kwh` with `gross_budget`. Its three fields are `monthly_kwh`,
`workday_ev_kwh` and `closed_ev_kwh`. The latter two are expected charger energy
per local calendar day. The simulator removes that monthly allowance from the target
once, then adds measured charger power every minute, including on closed days.
Actual gross consumption is free to depart from the estimate. The response exposes
`profile_basis`. A net utility bill after PV requires independent generation and
export data before it can serve as a gross reference.

For either site, fit a replacement [profile](src/simulated_assets/calibrate.py) from a
complete local calendar month of independent readings. Stream one minute object per
line with the same fields as above, including the building or pre-battery grid reference.
Use verified, aligned measurements only. The tool has no way to detect fabricated
zeros in a raw numeric series. A simulated meter must never be its own reference.

```bash
python -m simulated_assets.calibrate --connector-count 19 < "$REFERENCE_NDJSON"
```

This prints a candidate `profile`. It retains measured monthly energy, estimates workday
and closed hourly shapes from medians, and refuses gaps or changes of source. Review
it against a separate period before placing it in the site's configuration. The profile
repeats its target each month and does not infer weather, seasonality or individual
equipment cycles.

## Battery behavior

Battery observations advertise `supports_expiry`. Include an optional timezone-aware
`valid_until` in the power request to stop integration at an absolute deadline
within 65 seconds. A new accepted request replaces the deadline, even when power
is unchanged. Without this field, the legacy setpoint persists until replaced
or saturated. Site balances include `battery_soc_pct` at the interval end for
battery-backed sites, including when a later command has already arrived.

Use `sao-mamede-battery` as the bundled asset ID.

- `POST /assets/{asset_id}/actions` applies `power_kw`. Positive charges, negative
  discharges. Commands persist until changed, reset or the SoC limit is reached.
- `GET /assets/{asset_id}/observations?window_seconds=60` reports instantaneous
  applied power, SoC, stored kWh and energy on the AC side over complete seconds.
- `POST /assets/{asset_id}/reset` sets `soc_pct` within configured limits, stops power
  and starts a fresh observation history.

The 125 kWh example allows 10–95% SoC (106.25 kWh usable), 5–50 kW in each direction
and 96% efficiency **per direction**. An ideal full cycle draws 110.68 kWh and returns
102 kWh, giving 92.16% round-trip efficiency. Losses apply to stored energy once.
This constant-efficiency model omits ageing, self-discharge, temperature and taper.

## Grid meter behavior

The legacy `GET /assets/hq-grid-meter/observations` remains a standalone UTC profile.
It integrates to 13,000 kWh per UTC month, clips the window to uptime, keeps zero export,
null phase values and the original `GR01` envelope. Its workday boundaries are 08:00,
09:00, 17:00 and 19:00 UTC. Use `?window_seconds=60&flat=true` to expose the same energy
fields at the top level for the [SoftCPS adapter](https://github.com/Soft-CPS-Research-Group/Percepta/blob/27ad52becc9d306ffc1b4a723519907e33c64f18/app/extension/telemetry_systems/softcps/softcps_telemetry_adapter.py#L445).
This GET never reads the last site calculation. The site route processes live inputs
only when the caller provides them. Avoid adding both results to the same balance.

## Configuration and release

[config/assets.json](config/assets.json) loads once at startup. Override its path with
`SIMULATED_ASSETS_CONFIG`. Both a plain array of assets and an object with `assets`
and optional `sites` are supported. An omitted asset type selects a battery. IDs must
be unique and a battery may supply one site. See [configuration](src/simulated_assets/config.py)
for validation and [AGENTS.md](AGENTS.md) for contributor guidance.

The [workflow](.github/workflows/ci-cd.yml) runs tests on branches and pull requests.
A successful main push publishes Docker tags for the commit SHA and `latest` using
`DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN`. Review the selected image, Watchtower
and battery reset implications before a [deployment](https://github.com/Soft-CPS-Research-Group/opeva_infra_services/tree/main/simulated_assets).
