# snowcast

**Will it be a good ski day?** — probability needles for Furano, Rusutsu and
Kiroro on **Tue Jan 19 and Wed Jan 20, 2027**.

## What the dials show

Each day row has two dials:

- **Fresh snow · 24 h to 9 a.m.** — numeric 0–10 in dial (no category labels).
  Needle = calibrated median modelled snowfall in the 24 h ending 09:00 JST at
  mid-mountain (previous 10 a.m. through 9 a.m. — previous afternoon +
  overnight); shaded wedge = P10–P90, darker inner wedge = P25–P75. "Fresh"
  means newly fallen depth in that window, not whether it is untracked/packed.
- **Quality · temp × wind** — per-member 0–100 score combining temperature and
  wind, shown Bad → Perfect: temperature score peaks at −13 °C (dendritic
  growth zone) and falls to 0 above +2.5 °C, multiplied by a wind factor
  (1.0 calm, 0.7 at 30 km/h, 0.22 at 50 km/h). Needle = ensemble median,
  wedge = P10–P90. Bands: Bad <25 · Poor 25–45 · OK 45–70 · Good 70–90 ·
  Perfect 90+. Crude proxy — no humidity, sun, visibility or snowpack layers —
  and uses the raw ensemble distribution (no climatology prior for wind).

The caption under each row is the ensemble median 9 a.m. temperature and summit
wind. Each card footer also shows the calibrated chance of at least one
**Good day / Powder day / Perfect powder** across the two days:

| tier | fresh snow | 09:00 temp (mid) | daytime max temp (mid) | daytime max wind (summit) |
|---|---|---|---|---|
| **Good day** | ≥ 1.2 in (3 cm) | ≤ -4 °C | < +1 °C | ≤ 30 km/h |
| **Powder day** | ≥ 3.9 in (10 cm) | ≤ -4 °C | < +1 °C | ≤ 30 km/h |
| **Perfect powder** | ≥ 7.9 in (20 cm) | ≤ -8 °C | < +1 °C | ≤ 25 km/h |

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
trimmed to Jan 18–20 via `start_date`/`end_date`.

| model | horizon | first covers Jan 19–20 |
|---|---|---|
| GEM | 36 days | now ✓ |
| GFS 0.5° (GEFS) | 35 days | now ✓ |
| ECMWF IFS / AIFS | ~15 days | ~Jan 7 |
| ICON | ~7.5 days | ~Jan 14 |

Climatology: JMA AMeDAS daily records (nearest station per resort: Furano 174 m,
Kimobetsu 264 m for Rusutsu, Akaigawa 145 m for Kiroro), 1991–2025, cached in
`data/jma_jan_daily.json`.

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
