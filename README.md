# snowcast

**Will it be a good ski day?** — probability dials for **Furano, Rusutsu,
Kiroro and Niseko**, with a start/stop date picker (defaults to the trip,
Jan 19–20, 2027; shows every day in between — currently the available window is
**Dec 29, 2026 – Jan 31, 2027**).

## What the dials show

The page is a matrix: **dates are columns (left → right)** and **resorts are
rows (stacked top → bottom)**, so for any day you can read each resort's three
measurements directly above/below the others. Each cell has **three numeric
dials**, each with a median needle and a probabilistic spread (shaded P10–P90
wedge, darker inner P25–P75):

- **Fresh snow · 24 h to 9 a.m.** — 0–10 in scale. Calibrated modelled snowfall
  in the 24 h ending 09:00 JST at mid-mountain (previous 10 a.m. through 9 a.m.
  — previous afternoon + overnight). "Fresh" = newly fallen depth in that
  window, not whether it's untracked/packed.
- **Wind · summit daytime max** — 0–60 km/h scale. Daytime (09–16) maximum
  10 m wind at the summit; lower is better (snow stays light, lifts run).
- **Temp · 9 a.m. mid-mountain** — −20 to +40 °F scale. Colder is drier powder
  down to about 0 °F; near 32 °F is wet; above 34 °F risks rain.

Wind and temp show raw ensemble quantiles; fresh snow is calibrated (below).
Under each row we print the lead time and the calibrated chance of each tier
(**Good day / Powder day / Perfect powder**):

| tier | fresh snow | 09:00 temp (mid) | daytime max temp (mid) | daytime max wind (summit) |
|---|---|---|---|---|
| **Good day** | ≥ 1.2 in (3 cm) | ≤ 25 °F | < 34 °F | ≤ 30 km/h |
| **Powder day** | ≥ 3.9 in (10 cm) | ≤ 25 °F | < 34 °F | ≤ 30 km/h |
| **Perfect powder** | ≥ 7.9 in (20 cm) | ≤ 18 °F | < 34 °F | ≤ 25 km/h |

## Calibration (why 0% isn't zero)

Raw ensembles are biased and underdispersed, and 3 weeks out a specific day has
almost no skill (NOAA: ~90% accurate at 5 days, ~80% at 7, ~50% at 10; skill
fades by ~2 weeks). So each tier's raw ensemble frequency is:

1. **shrunk toward a climatology prior** — 4 pseudo-members; prior from JMA
   station daily snowfall 1991–2025, valley values ×1.5 for the approximate
   mid-mountain uplift, Jeffreys-smoothed;
2. **weighted by lead-time skill** — weight on the ensemble 1.0 at ≤3 days, 0.9
   at 5, 0.72 at 7, 0.35 at 10, 0.05 at 14, 0 beyond 16 days (today's 22–23 day
   lead is pure climatology; the ensemble takes over around Jan 6–10).

The fresh-snow dial blends the corresponding quantiles the same way. Raw
ensemble numbers are shown in the report's details tables.

## Data & model coverage

Open-Meteo ensemble API — ECMWF IFS (51), ECMWF AIFS (51), GEFS 0.5° (31,
35-day range), ICON (40), GEM (21, 36-day range). Fields: `snowfall` and
`temperature_2m` at mid-mountain, `wind_speed_10m` at summit (gusts aren't
published for GEM/ICON, so sustained wind is used for consistency). Requests are
trimmed via `start_date`/`end_date` to the available window (Dec 1–Jan 31
intersect tomorrow … +34 days), and the page renders every day in it; the date
inputs just filter the rows. The selected range is kept in the URL
(`?start=2026-12-29&stop=2026-12-31`), so links are shareable and reload-safe.

| model | horizon | first covers Jan 19–20 |
|---|---|---|
| GEM | 36 days | now ✓ |
| GFS 0.5° (GEFS) | 35 days | now ✓ |
| ECMWF IFS / AIFS | ~15 days | ~Jan 7 |
| ICON | ~7.5 days | ~Jan 14 |

Climatology: JMA daily records for **December and January** (nearest station per
resort: Furano 174 m, Kimobetsu 264 m for Rusutsu, Akaigawa 145 m for Kiroro,
Kutchan 176 m for Niseko), 1991–2025, cached in `data/jma_jan_daily.json`
(month-tagged keys so Dec and Jan days don't collide).

## Usage

```bash
python3 snowcast.py update      # fetch ensembles, append a run, rebuild report.html + index.html
python3 snowcast.py history     # run-over-run calibrated needle table
python3 snowcast.py report      # rebuild the report from the latest snapshot
python3 snowcast.py climatology # rebuild JMA baseline (cached in data/)
```

## Hosting / refresh

- Repo: https://github.com/tedwenn/snowcast (public)
- Site: https://tedwenn.github.io/snowcast/ (GitHub Pages from `main` root →
  `index.html`)
- **Manual refresh only** (no schedule): Actions tab → *Update snowcast* →
  *Run workflow*, or `gh workflow run update.yml -R tedwenn/snowcast`. The
  workflow runs `python3 snowcast.py update` and commits `data/`, `report.html`
  and `index.html`; Pages redeploys automatically.
- If updating locally: `git pull` first, then `python3 snowcast.py update`,
  `git commit -am 'update' && git push`.

## Files

- `snowcast.py` — everything (stdlib only)
- `data/history.jsonl` — one JSON snapshot per run
- `data/jma_climatology.json`, `data/jma_jan_daily.json` — JMA baseline + cache
- `report.html` / `index.html` — generated needle report

## Caveats

- Ensemble snowfall is model precipitation partitioned to snow on a coarse
  grid — not calibrated to snow stakes; orographic enhancement in Hokkaido is
  often under-represented.
- The ×1.5 elevation uplift is an assumption (valley gauge → mid-mountain); exact
  uplift varies by resort and event. The climatology prior uses snowfall only
  (January is nearly always cold and calm).
- Tier thresholds live in `TIERS`, elevation uplift in `ELEV_FACTOR`, and the
  skill-weight curve in `SKILL_POINTS` at the top of `snowcast.py`.
- Resort-reported base depth and open lifts/terrain are not auto-fetched — check
  the resort dashboards for those (SnowJapan, Kiroro dashboard, Rusutsu snow
  report).
