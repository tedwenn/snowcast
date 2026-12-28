# snowcast

**Will it be a good ski day?** — three probability needles for Furano, Rusutsu
and Kiroro on **Tue Jan 19 and Wed Jan 20, 2027**.

For each ski day, every ensemble member (a perturbed forecast run) is scored
against three nested tiers:

| tier | fresh snow (24 h to 09:00 JST, mid-mountain) | 09:00 temp (mid) | daytime max temp (mid) | daytime max wind (summit, 10 m) |
|---|---|---|---|---|
| **Good day** | ≥ 3 cm | ≤ -4 °C | < +1 °C | ≤ 30 km/h |
| **Powder day** | ≥ 10 cm | ≤ -4 °C | < +1 °C | ≤ 30 km/h |
| **Perfect powder** | ≥ 20 cm | ≤ -8 °C | < +1 °C | ≤ 25 km/h |

Each day row has four dials:

- **Fresh snow** — needle = median member's fresh snow (0–20 cm scale, clamped);
  shaded wedge = the P10–P90 range (darker inner wedge = P25–P75). This is the
  spread of what the ensemble thinks will fall.
- **Good / Powder / Perfect powder** — the % of ensemble members that pass the
  tier's tests.

A caption under each row gives the median member's 9 a.m. temperature and summit
wind. Each resort card also shows the chance of at least one good / powder /
perfect day across the two days.

Data: Open-Meteo ensemble API — ECMWF IFS (51), ECMWF AIFS (51), GFS (31),
ICON (40), GEM (21). Fields: `snowfall` + `temperature_2m` at mid-mountain,
`wind_speed_10m` at the summit (gusts are not published for GEM/ICON, so wind
uses sustained 10 m wind for consistency across models). A JMA AMeDAS
climatology (1991–2025, valley stations, per-day ≥3/≥10/≥20 cm frequencies) is
in the report's details section.

## Usage

```bash
python3 snowcast.py update      # fetch ensembles, append a run, rebuild report.html + index.html
python3 snowcast.py history     # run-over-run good/powder/perfect table in the terminal
python3 snowcast.py report      # rebuild the report from the latest snapshot
python3 snowcast.py climatology # rebuild JMA baseline (cached in data/)
```

Open `report.html` (or `index.html`) in a browser.

## Coverage as Jan 19–20 gets closer

| model | horizon | first covers Jan 19–20 |
|---|---|---|
| GEM | 25 days | now (coarse, long-range — rough prior only) |
| ECMWF IFS / AIFS | ~15 days | ~Jan 7 |
| GFS | 10 days | ~Jan 11 |
| ICON | ~7.5 days | ~Jan 14 |

A model is counted only when a member has complete data for the whole ski-day
window (overnight + daytime). Day-specific forecast skill fades past ~10 days
(NOAA: ~90% at 5 days, ~80% at 7, ~50% at 10) — treat the needles as a trend
until ~Jan 13–16.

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
- `data/history.jsonl` — one v3 JSON snapshot per run
- `data/jma_climatology.json`, `data/jma_jan_daily.json` — JMA baseline + cache
- `report.html` / `index.html` — generated needle report

## Caveats

- Ensemble snowfall is model precipitation partitioned to snow on a coarse
  grid — it is not calibrated to resort snow-stake measurements, and Hokkaido
  orographic enhancement is often under-represented. Use probabilities for
  comparison and trends, not exact cm.
- The tier thresholds are deliberately simple constants (`TIERS` at the top of
  `snowcast.py`); edit them to taste.
- Resort-reported base depth and open lifts/terrain are not auto-fetched — check
  the resort dashboards for those (SnowJapan, Kiroro dashboard, Rusutsu snow
  report).
