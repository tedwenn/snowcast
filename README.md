# snowcast

Probabilistic snowfall forecast for Furano, Rusutsu and Kiroro over a fixed
target window (**Jan 19–20, 2027, JST** — 48 h fresh snow at mid-mountain).

It pulls multi-model ensemble forecasts from the [Open-Meteo ensemble API](https://open-meteo.com/en/docs/ensemble-api)
(ECMWF IFS, ECMWF AIFS, GFS, ICON, GEM), turns each ensemble member into a
48 h snowfall total, and reports the distribution (median, P10–P90, chance of
≥5/10/20/30 cm, powder-day chance). Each run is appended to
`data/history.jsonl` so you can watch the forecast converge as the target gets
closer. A JMA AMeDAS climatology baseline (1991–2025, nearest valley station)
is shown next to the model numbers for context.

## Usage

```bash
python3 snowcast.py update      # fetch ensembles, append a run, rebuild report.html
python3 snowcast.py history     # run-over-run convergence table in the terminal
python3 snowcast.py report      # rebuild report.html from the latest run
python3 snowcast.py climatology # rebuild JMA baseline (cached in data/)
```

Open `report.html` in a browser for the dashboard.

## Refresh on GitHub

The repo is served on GitHub Pages from `main` (root → `index.html`). To refresh
the forecast manually, trigger the workflow from the Actions tab (**Update
snowcast** → *Run workflow*), or:

```bash
git commit -am 'local update' && git push   # after running snowcast.py update locally
gh workflow run update.yml -R tedwenn/snowcast
```

The workflow runs `python3 snowcast.py update`, commits `data/`, `report.html`
and `index.html`, and Pages redeploys automatically. There is no schedule.

## What to expect as Jan 19–20 approaches

Ensembles have different horizons, so coverage grows over time:

| model | horizon | first covers Jan 19–20 |
|---|---|---|
| GEM | 25 days | now (long-range, coarse — rough prior only) |
| ECMWF IFS / AIFS | ~15 days | ~Jan 7 |
| GFS | 10 days | ~Jan 11 |
| ICON | ~7.5 days | ~Jan 14 |

A model is only counted for the pooled distribution when all 48 target hours
are non-null for a member. The spread (P10–P90) naturally narrows as lead time
shrinks — that's the "coalescing".

## Files

- `snowcast.py` — everything (stdlib only; no pip installs)
- `data/history.jsonl` — one JSON snapshot per run
- `data/jma_climatology.json` — baseline stats from JMA daily records
- `data/jma_jan_daily.json` — cache of fetched JMA January tables
- `report.html` — generated dashboard

## Caveats

- Ensemble snowfall is model precipitation partitioned to snow; it is not
  calibrated to resort snow-stake measurements. Use it for relative
  probabilities and trends, not exact centimetres.
- GEM's 25-day forecast is coarse and currently the only one reaching Jan 19–20;
  treat today's numbers as a rough prior until ECMWF joins (~Jan 7).
- JMA baseline numbers are valley gauges (145–264 m); slopes typically get more.
