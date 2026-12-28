# snowcast

**Will it be a good ski day?** — a simple probability needle for Furano,
Rusutsu and Kiroro on **Tue Jan 19 and Wed Jan 20, 2027**.

For each ski day, every ensemble member counts as a **good ski day** when all of
these hold:

- **≥ 10 cm fresh snow** in the 24 h ending 09:00 JST at mid-mountain
- **morning temp ≤ -4 °C** at mid-mountain (dry snow, not wet/rain)
- **daytime max temp < +1 °C** at mid-mountain (09–16 JST; no rain)
- **daytime max 10 m wind ≤ 30 km/h** at the summit (09–16 JST; lifts running,
  snow not scoured)

The needle is the % of ensemble members that meet all four. Under each needle
are the middle member's fresh snow, 9 a.m. temperature and summit wind. Each
resort card also shows the chance of at least one good day across the two days.

Data: Open-Meteo ensemble API — ECMWF IFS (51), ECMWF AIFS (51), GFS (31),
ICON (40), GEM (21). Fields: `snowfall` + `temperature_2m` at mid-mountain,
`wind_speed_10m` at the summit. (Gusts are not published for GEM/ICON, so wind
uses sustained 10 m wind for consistency across models.) A JMA AMeDAS
climatology (1991–2025, valley stations) is included in the report's details
section for context.

## Usage

```bash
python3 snowcast.py update      # fetch ensembles, append a run, rebuild report.html + index.html
python3 snowcast.py history     # run-over-run good-day % table in the terminal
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
(NOAA: ~90% at 5 days, ~80% at 7, ~50% at 10) — treat the needle as a trend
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
- `data/history.jsonl` — one v2 JSON snapshot per run
- `data/jma_climatology.json`, `data/jma_jan_daily.json` — JMA baseline + cache
- `report.html` / `index.html` — generated needle report

## Caveats

- Ensemble snowfall is model precipitation partitioned to snow, on a coarse
  grid — it is not calibrated to resort snow-stake measurements, and Hokkaido
  orographic enhancement is often under-represented. Use probabilities for
  comparison and trends, not exact cm.
- The "good day" thresholds are deliberately simple and opinionated; edit the
  constants at the top of `snowcast.py` to taste.
- Resort-reported base depth and open lifts/terrain are not auto-fetched — check
  the resort dashboards for those (SnowJapan, Kiroro dashboard, Rusutsu snow
  report).
