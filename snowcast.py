#!/usr/bin/env python3
"""
snowcast — three probability needles (good day / powder day / perfect powder)
for Furano, Rusutsu and Kiroro on Tue Jan 19 and Wed Jan 20, 2027 (JST).

For each ski day, every ensemble member is scored against three nested tiers:

  Good day         >=  3 cm fresh in the 24 h to 09:00 JST at mid-mountain,
                    09:00 temp <= -4 C, daytime max < +1 C, summit wind <= 30 km/h
  Powder day       same, but >= 10 cm fresh
  Perfect powder   >= 20 cm fresh, 09:00 temp <= -8 C, daytime max < +1 C,
                    summit wind <= 25 km/h

The needle for a tier is the % of ensemble members that meet it. Fresh snow is
the ensemble `snowfall` field at mid-mountain, temperature is `temperature_2m`
at mid-mountain, and wind is `wind_speed_10m` at the summit (gusts are not
published for GEM/ICON). All from the Open-Meteo ensemble API (ECMWF IFS/AIFS,
GFS, ICON, GEM). Each run appends a snapshot to data/history.jsonl and rebuilds
report.html / index.html.

Usage:
    python3 snowcast.py update      # fetch ensembles, append history, rebuild report
    python3 snowcast.py report      # rebuild report from latest snapshot
    python3 snowcast.py history     # run-over-run table in the terminal
    python3 snowcast.py climatology # rebuild JMA baseline
"""

import argparse
import concurrent.futures
import datetime as dt
import json
import math
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
DATA.mkdir(exist_ok=True)
HISTORY = DATA / "history.jsonl"
CLIMATO = DATA / "jma_climatology.json"
JMA_CACHE = DATA / "jma_jan_daily.json"
REPORT = ROOT / "report.html"
INDEX = ROOT / "index.html"

# ---------------------------------------------------------------- config

SCHEMA = 3
TRIP_DAYS = ["2027-01-19", "2027-01-20"]
_today_jst = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).date()
_range_start = max(dt.date(2026, 12, 1), _today_jst + dt.timedelta(days=1))
_range_end = min(dt.date(2027, 1, 31), _today_jst + dt.timedelta(days=34))
if _range_end < _range_start:
    _range_start = _range_end = _today_jst
SKI_DAYS = [(_range_start + dt.timedelta(days=i)).isoformat()
            for i in range((_range_end - _range_start).days + 1)]
FOCUS_DAYS = [d for d in TRIP_DAYS if d in SKI_DAYS] or SKI_DAYS[:2]
WINDOW_START = (dt.date.fromisoformat(SKI_DAYS[0]) - dt.timedelta(days=1)).isoformat()
WINDOW_END = SKI_DAYS[-1]
RAIN_TEMP_C = 1.0  # daytime max temp at mid-mountain must stay below this
# approximate mid-mountain snowfall uplift over the JMA valley gauge (climatology prior)
ELEV_FACTOR = 1.5
# lead-time skill weight (days before ski day -> weight on the ensemble vs climatology)
SKILL_POINTS = [(3, 1.0), (5, 0.9), (7, 0.72), (10, 0.35), (14, 0.05), (16, 0.0)]
ENSEMBLE_PRIOR_MEMBERS = 4.0  # pseudo-members anchoring the ensemble probability to climatology

# fresh-snow dial bands (cm, 0-25 scale) and quality dial bands (score 0-100)
FRESH_BANDS = [("Bad", 0, 3), ("Good", 3, 10), ("Powder", 10, 20), ("Perfect", 20, 25)]
DIAL_MAX_FRESH_IN = 10.0  # 25.4 cm
DIAL_MAX_QUALITY = 100.0
QUALITY_BANDS = [("Bad", 0, 25), ("Poor", 25, 45), ("OK", 45, 70), ("Good", 70, 90), ("Perfect", 90, 100)]
# quality score curves: temp score (best ~ -13 C dendritic zone, 0 above +2.5 C) x wind factor
QUALITY_TEMP_POINTS = [(-30, 80), (-18, 92), (-13, 100), (-8, 94), (-4, 82), (-1, 62), (0.5, 40), (1.5, 12), (2.5, 0)]
QUALITY_WIND_POINTS = [(0, 1.0), (10, 1.0), (20, 0.9), (30, 0.7), (40, 0.42), (50, 0.22), (60, 0.1), (80, 0.05)]

TIERS = [
    {"id": "good", "label": "Good day", "fresh": 3.0, "temp": -4.0, "wind": 30.0},
    {"id": "powder", "label": "Powder day", "fresh": 10.0, "temp": -4.0, "wind": 30.0},
    {"id": "perfect", "label": "Perfect powder", "fresh": 20.0, "temp": -8.0, "wind": 25.0},
]

RESORTS = [
    {
        "id": "furano",
        "name": "Furano",
        "lat": 43.34,
        "lon": 142.36,
        "base": 245,
        "top": 1074,
        "jma": {"name": "Furano", "prec_no": "12", "block_no": "0021", "elev": 174},
    },
    {
        "id": "rusutsu",
        "name": "Rusutsu",
        "lat": 42.75,
        "lon": 140.90,
        "base": 400,
        "top": 994,
        "jma": {"name": "Kimobetsu", "prec_no": "16", "block_no": "0060", "elev": 264},
    },
    {
        "id": "kiroro",
        "name": "Kiroro",
        "lat": 43.07,
        "lon": 140.99,
        "base": 570,
        "top": 1180,
        "jma": {"name": "Akaigawa", "prec_no": "16", "block_no": "1091", "elev": 145},
    },
    {
        "id": "niseko",
        "name": "Niseko",
        "lat": 42.86,
        "lon": 140.70,
        "base": 260,
        "top": 1000,
        "jma": {"name": "Kutchan", "prec_no": "16", "block_no": "47433", "elev": 176},
    },
]

for _r in RESORTS:
    _r["mid"] = int(round((_r["base"] + _r["top"]) / 2))

MODELS = [
    {"id": "ecmwf_ifs025", "label": "ECMWF IFS", "suffix": "ecmwf_ifs025_ensemble", "horizon_hours": 357},
    {"id": "ecmwf_aifs025", "label": "ECMWF AIFS", "suffix": "ecmwf_aifs025_ensemble", "horizon_hours": 363},
    {"id": "gfs05", "label": "GFS 0.5°", "suffix": "ncep_gefs05", "horizon_hours": 826},
    {"id": "icon_global", "label": "ICON", "suffix": "icon_global_eps", "horizon_hours": 190},
    {"id": "gem_global", "label": "GEM", "suffix": "gem_global_ensemble", "horizon_hours": 850},
]

CLIMATO_YEARS = list(range(1991, 2026))

ACCENTS = {"furano": "#1d4ed8", "rusutsu": "#0f766e", "kiroro": "#6d28d9", "niseko": "#be123c"}


# ---------------------------------------------------------------- helpers

def http_get_json(url, timeout=180, tries=5):
    last = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "snowcast/3.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 429:
                wait = 30 * (attempt + 1)
                print(f"  rate limited by Open-Meteo, waiting {wait}s ...", file=sys.stderr)
                time.sleep(wait)
            else:
                time.sleep(2)
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2)
    raise RuntimeError(f"GET failed: {url}: {last}")


def http_get_text(url, timeout=60, tries=3):
    last = None
    for _ in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1)
    raise RuntimeError(f"GET failed: {url}: {last}")


def pct(sorted_vals, p):
    n = len(sorted_vals)
    if n == 0:
        return None
    if n == 1:
        return sorted_vals[0]
    k = (n - 1) * p / 100.0
    f = int(math.floor(k))
    c = min(f + 1, n - 1)
    return sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f)


def mean(vals):
    return sum(vals) / len(vals) if vals else None


def dist_stats(vals):
    vals = [float(v) for v in vals if v is not None]
    if not vals:
        return None
    s = sorted(vals)
    return {
        "n": len(s),
        "mean": round(mean(s), 1),
        "median": round(pct(s, 50), 1),
        "p10": round(pct(s, 10), 1),
        "p25": round(pct(s, 25), 1),
        "p75": round(pct(s, 75), 1),
        "p90": round(pct(s, 90), 1),
        "max": round(s[-1], 1),
    }


def now_jst():
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).strftime("%Y-%m-%d %H:%M JST")


def day_label(iso_day):
    d = dt.date.fromisoformat(iso_day)
    return d.strftime("%a · %b ") + str(d.day)


# ---------------------------------------------------------------- ensemble fetch

def fetch_vars(resort, elevation, hourly):
    params = {
        "latitude": resort["lat"],
        "longitude": resort["lon"],
        "elevation": elevation,
        "hourly": hourly,
        "models": ",".join(m["id"] for m in MODELS),
        "start_date": WINDOW_START,
        "end_date": WINDOW_END,
        "timezone": "Asia/Tokyo",
    }
    url = "https://ensemble-api.open-meteo.com/v1/ensemble?" + urllib.parse.urlencode(params)
    return http_get_json(url)


def var_members(hourly, var, suffix):
    """{member_id: key}; member_id -1 is the control run."""
    out = {}
    ctrl = f"{var}_{suffix}"
    if ctrl in hourly:
        out[-1] = ctrl
    pat = re.compile(rf"^{re.escape(var)}_member(\d+)_{re.escape(suffix)}$")
    for k in hourly:
        m = pat.match(k)
        if m:
            out[int(m.group(1))] = k
    return out


def c_to_f(c):
    return c * 9.0 / 5.0 + 32.0


def interp_points(points, x):
    pts = sorted(points)
    if x <= pts[0][0]:
        return pts[0][1]
    if x >= pts[-1][0]:
        return pts[-1][1]
    for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
        if x1 <= x <= x2:
            return y1 + (y2 - y1) * (x - x1) / (x2 - x1)
    return pts[-1][1]


def quality_score(morning_temp, day_max_temp, day_max_wind):
    """0-100 snow-quality score: cold/dry + calm is best; warm/wet or windy is bad."""
    t_eff = max(morning_temp, day_max_temp)
    return interp_points(QUALITY_TEMP_POINTS, t_eff) * interp_points(QUALITY_WIND_POINTS, day_max_wind)


def band_label(value, bands):
    for label, lo, hi in bands:
        if lo <= value < hi:
            return label
    return bands[-1][0] if value >= bands[-1][2] else bands[0][0]


def day_windows(times):
    """Index lists for each ski day: fresh (24h to 09:00), 09:00, daytime 09-16."""
    idx = {t: i for i, t in enumerate(times)}
    wins = {}
    for day in SKI_DAYS:
        d = dt.date.fromisoformat(day)
        prev = (d - dt.timedelta(days=1)).isoformat()
        fresh = [idx[f"{prev}T{h:02d}:00"] for h in range(10, 24) if f"{prev}T{h:02d}:00" in idx]
        fresh += [idx[f"{day}T{h:02d}:00"] for h in range(0, 10) if f"{day}T{h:02d}:00" in idx]
        morning = idx.get(f"{day}T09:00")
        daytime = [idx[f"{day}T{h:02d}:00"] for h in range(9, 17) if f"{day}T{h:02d}:00" in idx]
        wins[day] = {"fresh": fresh, "morning": morning, "daytime": daytime}
    return wins


def summarise_member(snow_arr, temp_arr, wind_arr, wins):
    """Per-day metrics for one ensemble member; days missing any needed hour are None."""
    out = {}
    for day, w in wins.items():
        if len(w["fresh"]) != 24 or w["morning"] is None or len(w["daytime"]) != 8:
            out[day] = None
            continue
        fvals = [snow_arr[i] for i in w["fresh"]]
        dvals = [temp_arr[i] for i in w["daytime"]]
        wvals = [wind_arr[i] for i in w["daytime"]]
        if any(v is None for v in fvals + dvals + wvals) or temp_arr[w["morning"]] is None:
            out[day] = None
            continue
        fresh = sum(float(v) for v in fvals)
        mtemp = float(temp_arr[w["morning"]])
        dmax = max(float(v) for v in dvals)
        wmax = max(float(v) for v in wvals)
        cold = mtemp <= -4.0
        no_rain = dmax < RAIN_TEMP_C
        calm = wmax <= 30.0
        row = {
            "fresh": round(fresh, 1),
            "temp_morning": round(mtemp, 1),
            "temp_max": round(dmax, 1),
            "wind_max": round(wmax, 1),
            "quality": round(quality_score(mtemp, dmax, wmax), 1),
            "cold": cold,
            "no_rain": no_rain,
            "calm": calm,
        }
        for tier in TIERS:
            row[tier["id"]] = (
                fresh >= tier["fresh"]
                and mtemp <= tier["temp"]
                and no_rain
                and wmax <= tier["wind"]
            )
        out[day] = row
    return out


def aggregate_day(rows):
    n = len(rows)
    if n == 0:
        return None
    fresh_sorted = sorted(r["fresh"] for r in rows)
    qual_sorted = sorted(r["quality"] for r in rows)
    mtemps = sorted(r["temp_morning"] for r in rows)
    winds = sorted(r["wind_max"] for r in rows)
    out = {
        "n": n,
        "p_snow3": round(100.0 * sum(1 for r in rows if r["fresh"] >= 3.0) / n),
        "p_snow5": round(100.0 * sum(1 for r in rows if r["fresh"] >= 5.0) / n),
        "p_snow10": round(100.0 * sum(1 for r in rows if r["fresh"] >= 10.0) / n),
        "p_snow20": round(100.0 * sum(1 for r in rows if r["fresh"] >= 20.0) / n),
        "p_cold": round(100.0 * sum(1 for r in rows if r["cold"]) / n),
        "p_no_rain": round(100.0 * sum(1 for r in rows if r["no_rain"]) / n),
        "p_calm": round(100.0 * sum(1 for r in rows if r["calm"]) / n),
        "median_fresh": round(pct(fresh_sorted, 50), 1),
        "p10_fresh": round(pct(fresh_sorted, 10), 1),
        "p25_fresh": round(pct(fresh_sorted, 25), 1),
        "p75_fresh": round(pct(fresh_sorted, 75), 1),
        "p90_fresh": round(pct(fresh_sorted, 90), 1),
        "mean_fresh": round(mean(fresh_sorted), 1),
        "median_temp": round(pct(mtemps, 50), 1),
        "temp_p10": round(pct(mtemps, 10), 1),
        "temp_p25": round(pct(mtemps, 25), 1),
        "temp_p75": round(pct(mtemps, 75), 1),
        "temp_p90": round(pct(mtemps, 90), 1),
        "median_temp_max": round(pct(sorted(r["temp_max"] for r in rows), 50), 1),
        "median_wind": round(pct(winds, 50), 0),
        "wind_p10": round(pct(winds, 10), 0),
        "wind_p25": round(pct(winds, 25), 0),
        "wind_p75": round(pct(winds, 75), 0),
        "wind_p90": round(pct(winds, 90), 0),
        "median_quality": round(pct(qual_sorted, 50), 1),
        "quality_p10": round(pct(qual_sorted, 10), 1),
        "quality_p25": round(pct(qual_sorted, 25), 1),
        "quality_p75": round(pct(qual_sorted, 75), 1),
        "quality_p90": round(pct(qual_sorted, 90), 1),
    }
    for tier in TIERS:
        tid = tier["id"]
        out[f"p_{tid}"] = round(100.0 * sum(1 for r in rows if r[tid]) / n)
    return out


def summarise_resort(resort, mid_d, top_d):
    mid_h = mid_d["hourly"]
    top_h = top_d["hourly"]
    times = mid_h["time"]
    wins = day_windows(times)

    model_rows = {}   # model_id -> {day: [row, ...]}
    model_meta = {}
    for model in MODELS:
        suffix = model["suffix"]
        snow = var_members(mid_h, "snowfall", suffix)
        temp = var_members(mid_h, "temperature_2m", suffix)
        wind = var_members(top_h, "wind_speed_10m", suffix)
        if not snow:
            continue

        ids = sorted(set(snow) & set(temp) & set(wind))
        rows_by_day = {day: [] for day in SKI_DAYS}
        for mid_ in ids:
            m = summarise_member(mid_h[snow[mid_]], mid_h[temp[mid_]], top_h[wind[mid_]], wins)
            for day in SKI_DAYS:
                if m.get(day):
                    rows_by_day[day].append(m[day])

        model_rows[model["id"]] = rows_by_day
        model_meta[model["id"]] = {
            "label": model["label"],
            "horizon_hours": model.get("horizon_hours"),
            "in_range": any(len(rows_by_day[d]) > 0 for d in SKI_DAYS),
            "n": max((len(rows_by_day[d]) for d in SKI_DAYS), default=0),
        }

    days_out = {}
    for day in SKI_DAYS:
        rows_all = []
        models_day = {}
        for model in MODELS:
            mid_ = model["id"]
            rows = model_rows.get(mid_, {}).get(day, [])
            if rows:
                rows_all.extend(rows)
                st = aggregate_day(rows)
                st["label"] = model["label"]
                models_day[mid_] = st
            else:
                models_day[mid_] = {"label": model["label"], "n": 0, "in_range": False}
        days_out[day] = {"pooled": aggregate_day(rows_all), "models": models_day}

    return {
        "mid": resort["mid"],
        "top": resort["top"],
        "base": resort["base"],
        "days": days_out,
        "models": model_meta,
    }


def fetch_run():
    print(f"snowcast: fetching ensembles for {', '.join(SKI_DAYS)} ...", file=sys.stderr)
    run = {
        "v": SCHEMA,
        "run_at_jst": now_jst(),
        "generated_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "ski_days": list(SKI_DAYS),
        "resorts": {},
    }
    for idx, r in enumerate(RESORTS):
        print(f"  {r['name']} ...", file=sys.stderr)
        if idx:
            time.sleep(2)
        mid_d = fetch_vars(r, r["mid"], "snowfall,temperature_2m")
        top_d = fetch_vars(r, r["top"], "wind_speed_10m")
        run["resorts"][r["id"]] = summarise_resort(r, mid_d, top_d)
    return run


def cmd_update():
    run = fetch_run()
    with HISTORY.open("a") as f:
        f.write(json.dumps(run) + "\n")
    build_climatology()
    build_report()
    print_summary(run)


def load_history():
    if not HISTORY.exists():
        return []
    out = []
    for line in HISTORY.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            if rec.get("v") == SCHEMA:
                out.append(rec)
        except json.JSONDecodeError:
            pass
    return out


def latest_run():
    hist = load_history()
    return hist[-1] if hist else None


def print_summary(run, clim=None):
    if clim is None:
        clim = build_climatology()
    print(f"\nRun {run['run_at_jst']}  |  ski days {', '.join(SKI_DAYS)} JST")
    for r in RESORTS:
        rr = run["resorts"][r["id"]]
        models = ", ".join(f"{m['label']}({m['n']})" for m in rr["models"].values() if m.get("in_range"))
        print(f"\n{r['name']} (mid {rr['mid']} m, summit {rr['top']} m) — {models or 'no models in range'}")
        for day in FOCUS_DAYS:
            v = day_view(run, r["id"], day, clim)
            q = v["q"]
            print(f"  {day_label(day)}: lead {v['lead']}d, model weight {v['weight']:.2f}, n={v['n']}  "
                  f"NEEDLE good {v['p']['good']}% · powder {v['p']['powder']}% · perfect {v['p']['perfect']}%  "
                  f"(raw {v['raw_p']['good']}/{v['raw_p']['powder']}/{v['raw_p']['perfect']}%, "
                  f"climo {v['climo_p']['good']}/{v['climo_p']['powder']}/{v['climo_p']['perfect']}%)")
            qw, qt = v.get("qw"), v.get("qt")
            extra = ""
            if qw and qt:
                extra = (f" · wind {qw['median']:.0f} km/h (P10–P90 {qw['p10']:.0f}–{qw['p90']:.0f})"
                         f" · temp {c_to_f(qt['median']):.0f}°F (P10–P90 {c_to_f(qt['p10']):.0f} to {c_to_f(qt['p90']):.0f})")
            print(f"      fresh median {q['median'] / 2.54:.1f} in (P10–P90 {q['p10'] / 2.54:.1f}–{q['p90'] / 2.54:.1f})" + extra
                  + ("" if v['median_temp'] is not None else " · climatology only"))



def cmd_report():
    run = latest_run()
    if not run:
        print("No runs yet. Run: python3 snowcast.py update")
        return
    build_climatology()
    build_report()
    print_summary(run)


def cmd_history():
    hist = load_history()
    if not hist:
        print("No runs yet.")
        return
    clim = build_climatology()
    for r in RESORTS:
        print(f"\n{r['name']} — good / powder / perfect chance (calibrated needles)")
        print(f"  {'run (JST)':<22} {'lead':>4} " +
              " ".join(f"{day_label(d):>18}" for d in FOCUS_DAYS))
        for run in hist:
            run_day = dt.datetime.strptime(run["run_at_jst"], "%Y-%m-%d %H:%M JST").date()
            lead = (dt.date.fromisoformat(FOCUS_DAYS[0]) - run_day).days
            cells = []
            for d in FOCUS_DAYS:
                v = day_view(run, r["id"], d, clim)
                cells.append(f"{v['p']['good']}/{v['p']['powder']}/{v['p']['perfect']}%")
            print(f"  {run['run_at_jst']:<22} {lead:>3}d " + " ".join(f"{c:>18}" for c in cells))


# ---------------------------------------------------------------- JMA climatology

def parse_jma_jan(html, synop=False):
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S)
    out = {}
    i_snow = 17 if synop else 16
    i_depth = 18 if synop else 17
    i_precip = 3 if synop else 1
    i_tavg = 6 if synop else 4
    for row in rows:
        cells = [re.sub(r"<[^>]+>", "", c).replace("\xa0", " ").strip()
                 for c in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", row, re.S)]
        if not cells or not cells[0].isdigit():
            continue
        day = int(cells[0])
        if day < 1 or day > 31 or len(cells) <= i_depth:
            continue
        def num(s):
            try:
                return float(s)
            except ValueError:
                return None
        out[day] = {"snowfall": num(cells[i_snow]), "depth": num(cells[i_depth]),
                    "precip": num(cells[i_precip]), "tavg": num(cells[i_tavg])}
    return out


def jma_station_year(station, year, month=1):
    synop = len(station["block_no"]) >= 5
    page = "daily_s1.php" if synop else "daily_a1.php"
    url = ("https://www.data.jma.go.jp/stats/etrn/view/" + page + "?"
           f"prec_no={station['prec_no']}&block_no={station['block_no']}"
           f"&year={year}&month={month}&day=&view=p1")
    return parse_jma_jan(http_get_text(url), synop=synop)


def build_climatology(force=False):
    if CLIMATO.exists() and not force:
        return json.loads(CLIMATO.read_text())
    cache = json.loads(JMA_CACHE.read_text()) if JMA_CACHE.exists() else {}
    # normalise keys: old entries lack month -> January; day keys -> int
    migrated = {}
    for k, days in cache.items():
        parts = k.split("_")
        if len(parts) == 3:
            k = k + "_01"
        migrated[k] = {int(day): v for day, v in days.items()}
    cache = migrated
    jobs = []
    for r in RESORTS:
        st = r["jma"]
        for y in CLIMATO_YEARS:
            for month in (12, 1):
                key = f"{st['prec_no']}_{st['block_no']}_{y}_{month:02d}"
                if key not in cache:
                    jobs.append((key, st, y, month))
    if jobs:
        print(f"fetching JMA daily data for {len(jobs)} station-months ...", file=sys.stderr)
        def work(job):
            key, st, y, month = job
            try:
                return key, jma_station_year(st, y, month)
            except Exception as e:  # noqa: BLE001
                print(f"  warn: {key}: {e}", file=sys.stderr)
                return key, None
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            for key, days in ex.map(work, jobs):
                if days:
                    cache[key] = days
        JMA_CACHE.write_text(json.dumps(cache))

    out = {}
    for r in RESORTS:
        st = r["jma"]
        sums, d19s, d20s, deeps = [], [], [], []
        for y in CLIMATO_YEARS:
            days = cache.get(f"{st['prec_no']}_{st['block_no']}_{y}_01", {})
            a, b = days.get(19, {}), days.get(20, {})
            if a.get("snowfall") is None or b.get("snowfall") is None:
                continue
            sums.append(a["snowfall"] + b["snowfall"])
            d19s.append(a["snowfall"])
            d20s.append(b["snowfall"])
            if b.get("depth") is not None:
                deeps.append(b["depth"])
        s = sorted(sums)
        n = len(s)
        daily = d19s + d20s or [0.0]
        daily_values = {}
        for month in (12, 1):
            for dom in range(1, 32):
                vals = []
                for y in CLIMATO_YEARS:
                    rec = cache.get(f"{st['prec_no']}_{st['block_no']}_{y}_{month:02d}", {}).get(dom, {})
                    if rec.get("snowfall") is not None:
                        vals.append(rec["snowfall"])
                if vals:
                    daily_values[f"{month:02d}-{dom:02d}"] = vals
        out[r["id"]] = {
            "station": st["name"],
            "elev": st["elev"],
            "years": n,
            "first_year": CLIMATO_YEARS[0],
            "last_year": CLIMATO_YEARS[-1],
            "stats": dist_stats(s),
            "daily_p_ge": {
                str(t): round(100.0 * sum(1 for v in daily if v >= t) / len(daily))
                for t in (3, 5, 10, 15, 20)
            },
            "daily19": dist_stats(d19s),
            "daily20": dist_stats(d20s),
            "daily_values": daily_values,
            "depth_median": round(pct(sorted(deeps), 50), 1) if deeps else None,
        }
    CLIMATO.write_text(json.dumps(out, indent=1))
    return out


def clim_from_cache_for_days(days):
    """Climatology dict for arbitrary target days, straight from the JMA cache (Dec/Jan)."""
    cache = json.loads(JMA_CACHE.read_text()) if JMA_CACHE.exists() else {}
    cache = {k: {int(day): v for day, v in d.items()} for k, d in cache.items()}
    out = {}
    for r in RESORTS:
        st = r["jma"]
        dv = {}
        for day in days:
            dd = dt.date.fromisoformat(day)
            vals = []
            for y in CLIMATO_YEARS:
                key = f"{st['prec_no']}_{st['block_no']}_{y}_{dd.month:02d}"
                rec = cache.get(key, {}).get(dd.day, {})
                if rec.get("snowfall") is not None:
                    vals.append(rec["snowfall"])
            dv[day[5:]] = vals
        out[r["id"]] = {"station": st["name"], "elev": st["elev"], "daily_values": dv}
    return out


# ---------------------------------------------------------------- calibration

def skill_weight(lead):
    """Weight on the ensemble vs climatology, by lead time in days."""
    pts = SKILL_POINTS
    if lead <= pts[0][0]:
        return pts[0][1]
    if lead >= pts[-1][0]:
        return pts[-1][1]
    for (l1, w1), (l2, w2) in zip(pts, pts[1:]):
        if l1 <= lead <= l2:
            return w1 + (w2 - w1) * (lead - l1) / (l2 - l1)
    return 0.0


def climo_day_values(clim_r, day):
    """JMA valley daily snowfall values for that calendar day, scaled to mid-mountain."""
    key = day[5:]  # MM-DD
    vals = clim_r.get("daily_values", {}).get(key, [])
    return sorted(v * ELEV_FACTOR for v in vals)


def climo_quantiles(vals):
    if not vals:
        return {k: 0.0 for k in ("p10", "p25", "median", "p75", "p90")}
    return {
        "p10": round(pct(vals, 10), 1),
        "p25": round(pct(vals, 25), 1),
        "median": round(pct(vals, 50), 1),
        "p75": round(pct(vals, 75), 1),
        "p90": round(pct(vals, 90), 1),
    }


def climo_prob(vals, threshold):
    """Jeffreys-smoothed frequency of days reaching a threshold (percent)."""
    n = len(vals)
    if not n:
        return 0.0
    k = sum(1 for v in vals if v >= threshold)
    return 100.0 * (k + 0.5) / (n + 1.0)


def calibrated_pct(raw_pct, n, p_climo, lead):
    """Shrink raw ensemble frequency toward climatology, then weight by lead skill."""
    w = skill_weight(lead)
    if raw_pct is None or not n:
        return round(p_climo), round(w, 2)
    p_ens = (raw_pct / 100.0 * n + ENSEMBLE_PRIOR_MEMBERS * p_climo / 100.0) / (n + ENSEMBLE_PRIOR_MEMBERS)
    p = w * p_ens + (1 - w) * p_climo / 100.0
    return round(100.0 * p), round(w, 2)


def day_view(run, resort_id, day, clim):
    """Raw ensemble + climatology prior + calibrated values for one resort-day."""
    rr = run["resorts"][resort_id]
    raw = rr["days"].get(day, {}).get("pooled")
    clim_r = clim.get(resort_id, {})
    vals = climo_day_values(clim_r, day)
    cq = climo_quantiles(vals)
    run_date = dt.date.fromisoformat(run["run_at_jst"][:10])
    lead = (dt.date.fromisoformat(day) - run_date).days
    w = skill_weight(lead)

    p_climo = {t["id"]: climo_prob(vals, t["fresh"]) for t in TIERS}
    p_raw = {}
    p_cal = {}
    n = 0
    if raw:
        n = raw["n"]
        for t in TIERS:
            tid = t["id"]
            p_raw[tid] = raw.get(f"p_{tid}")
            p_cal[tid], _ = calibrated_pct(p_raw[tid], n, p_climo[tid], lead)
    else:
        for t in TIERS:
            p_raw[t["id"]] = None
            p_cal[t["id"]] = round(p_climo[t["id"]])

    q_raw = None
    if raw:
        q_raw = {k: raw.get(f"{k}_fresh", 0.0) for k in ("p10", "p25", "median", "p75", "p90")}
    if q_raw:
        q = {k: round(w * q_raw[k] + (1 - w) * cq[k], 1) for k in cq}
    else:
        q = cq.copy()

    qq = None
    qw = None
    qt = None
    if raw:
        qq = {
            "p10": raw.get("quality_p10", 0.0),
            "p25": raw.get("quality_p25", 0.0),
            "median": raw.get("median_quality", 0.0),
            "p75": raw.get("quality_p75", 0.0),
            "p90": raw.get("quality_p90", 0.0),
        }
        qw = {
            "p10": raw.get("wind_p10", 0.0),
            "p25": raw.get("wind_p25", 0.0),
            "median": raw.get("median_wind", 0.0),
            "p75": raw.get("wind_p75", 0.0),
            "p90": raw.get("wind_p90", 0.0),
        }
        qt = {
            "p10": raw.get("temp_p10", 0.0),
            "p25": raw.get("temp_p25", 0.0),
            "median": raw.get("median_temp", 0.0),
            "p75": raw.get("temp_p75", 0.0),
            "p90": raw.get("temp_p90", 0.0),
        }

    return {
        "lead": lead, "weight": round(w, 2), "n": n,
        "raw": raw, "raw_p": p_raw,
        "climo_p": {k: round(v) for k, v in p_climo.items()},
        "p": p_cal, "q": q, "climo_q": cq, "qq": qq, "qw": qw, "qt": qt,
        "median_temp": raw["median_temp"] if raw else None,
        "median_wind": raw["median_wind"] if raw else None,
    }


def either_view(run, resort_id, clim):
    rr = run["resorts"][resort_id]
    e = rr.get("either_day", {})
    n = e.get("n", 0)
    raw_p = e.get("p", {})
    run_date = dt.date.fromisoformat(run["run_at_jst"][:10])
    lead = (dt.date.fromisoformat(SKI_DAYS[0]) - run_date).days
    views = {d: day_view(run, resort_id, d, clim) for d in SKI_DAYS}
    out = {"n": n, "p": {}, "climo_p": {}, "raw_p": {}}
    for t in TIERS:
        tid = t["id"]
        c1 = views[SKI_DAYS[0]]["climo_p"][tid] / 100.0
        c2 = views[SKI_DAYS[1]]["climo_p"][tid] / 100.0
        pc = 100.0 * (1 - (1 - c1) * (1 - c2))
        rp = raw_p.get(tid) if n else None
        cal, _ = calibrated_pct(rp, n, pc, lead)
        out["climo_p"][tid] = round(pc)
        out["raw_p"][tid] = rp
        out["p"][tid] = cal
    return out


# ---------------------------------------------------------------- report

def dial_svg(median, p10, p25, p75, p90, min_val, max_val, accent, big_text, tick_values, label_values,
             label_fmt="{:.0f}", width=300, height=206):
    """Semicircular numeric dial: needle = median, wedge = P10–P90 (inner P25–P75)."""
    cx, cy, r = width / 2, 132, 90
    span = max_val - min_val

    def pt_val(v, radius):
        frac = max(0.0, min(1.0, (v - min_val) / span))
        theta = math.radians(180.0 - 180.0 * frac)
        return cx + radius * math.cos(theta), cy - radius * math.sin(theta)

    def fmt(x, y):
        return f"{x:.1f} {y:.1f}"

    left, right = pt_val(min_val, r), pt_val(max_val, r)
    sw = 10.0
    parts = [f'<svg viewBox="0 0 {width} {height}" xmlns="http://www.w3.org/2000/svg" '
             f'style="width:100%;max-width:320px;height:auto;display:block;margin:0 auto" role="img" '
             f'aria-label="{big_text}">']
    parts.append(f'<path d="M {fmt(*left)} A {r} {r} 0 0 1 {fmt(*right)}" fill="none" '
                 f'stroke="#e2e8f0" stroke-width="{sw}" stroke-linecap="round"/>')

    for v in tick_values:
        x1, y1 = pt_val(v, r - 5)
        x2, y2 = pt_val(v, r + 4)
        parts.append(f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
                     f'stroke="#cbd5e1" stroke-width="1.2"/>')
    for v in label_values:
        lx, ly = pt_val(v, r + 16)
        parts.append(f'<text x="{lx:.1f}" y="{ly + 3:.1f}" text-anchor="middle" font-size="9.5" '
                     f'fill="#64748b">{label_fmt.format(v)}</text>')

    def sector(lo, hi):
        lo = max(min_val, min(max_val, lo))
        hi = max(min_val, min(max_val, hi))
        if hi <= lo:
            return None
        x1, y1 = pt_val(lo, r)
        x2, y2 = pt_val(hi, r)
        return f"M {cx:.1f} {cy:.1f} L {fmt(x1, y1)} A {r} {r} 0 0 1 {fmt(x2, y2)} Z"

    sec = sector(p10, p90)
    if sec:
        parts.append(f'<path d="{sec}" fill="{accent}" opacity="0.17"/>')
    sec = sector(p25, p75)
    if sec:
        parts.append(f'<path d="{sec}" fill="{accent}" opacity="0.30"/>')

    tx, ty = pt_val(median, r - 10)
    bx, by = pt_val(median, -9)
    parts.append(f'<line x1="{bx:.1f}" y1="{by:.1f}" x2="{tx:.1f}" y2="{ty:.1f}" '
                 f'stroke="#0f172a" stroke-width="2.4" stroke-linecap="round"/>')
    parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="4.8" fill="#0f172a"/>')
    parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="1.8" fill="#fff"/>')
    parts.append(f'<text x="{cx:.1f}" y="{cy + 46:.1f}" text-anchor="middle" font-size="25" '
                 f'font-weight="700" fill="#0f172a" style="font-variant-numeric: tabular-nums">{big_text}</text>')
    parts.append("</svg>")
    return "".join(parts)


def dial_svg_compact(median, p10, p25, p75, p90, min_val, max_val, accent, big_text,
                     tick_values, label_values, label_fmt="{:.0f}", width=150, height=118):
    """Compact numeric dial for the resort × date matrix."""
    cx, cy, r = width / 2, 66, 50
    span = max_val - min_val

    def pt_val(v, radius):
        frac = max(0.0, min(1.0, (v - min_val) / span))
        theta = math.radians(180.0 - 180.0 * frac)
        return cx + radius * math.cos(theta), cy - radius * math.sin(theta)

    def fmt(x, y):
        return f"{x:.1f} {y:.1f}"

    left, right = pt_val(min_val, r), pt_val(max_val, r)
    sw = 6.5
    parts = [f'<svg viewBox="0 0 {width} {height}" xmlns="http://www.w3.org/2000/svg" '
             f'style="width:100%;max-width:160px;height:auto;display:block;margin:0 auto" role="img" '
             f'aria-label="{big_text}">']
    parts.append(f'<path d="M {fmt(*left)} A {r} {r} 0 0 1 {fmt(*right)}" fill="none" '
                 f'stroke="#e2e8f0" stroke-width="{sw}" stroke-linecap="round"/>')
    for v in tick_values:
        x1, y1 = pt_val(v, r - 4)
        x2, y2 = pt_val(v, r + 3)
        parts.append(f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
                     f'stroke="#cbd5e1" stroke-width="1"/>')
    for v in label_values:
        lx, ly = pt_val(v, r + 11)
        parts.append(f'<text x="{lx:.1f}" y="{ly + 2.5:.1f}" text-anchor="middle" font-size="6.8" '
                     f'fill="#64748b">{label_fmt.format(v)}</text>')

    def sector(lo, hi):
        lo = max(min_val, min(max_val, lo))
        hi = max(min_val, min(max_val, hi))
        if hi <= lo:
            return None
        x1, y1 = pt_val(lo, r)
        x2, y2 = pt_val(hi, r)
        return f"M {cx:.1f} {cy:.1f} L {fmt(x1, y1)} A {r} {r} 0 0 1 {fmt(x2, y2)} Z"

    sec = sector(p10, p90)
    if sec:
        parts.append(f'<path d="{sec}" fill="{accent}" opacity="0.17"/>')
    sec = sector(p25, p75)
    if sec:
        parts.append(f'<path d="{sec}" fill="{accent}" opacity="0.30"/>')

    tx, ty = pt_val(median, r - 7)
    bx, by = pt_val(median, -7)
    parts.append(f'<line x1="{bx:.1f}" y1="{by:.1f}" x2="{tx:.1f}" y2="{ty:.1f}" '
                 f'stroke="#0f172a" stroke-width="1.9" stroke-linecap="round"/>')
    parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="3.4" fill="#0f172a"/>')
    parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="1.2" fill="#fff"/>')
    parts.append(f'<text x="{cx:.1f}" y="{cy + 31:.1f}" text-anchor="middle" font-size="13.5" '
                 f'font-weight="700" fill="#0f172a" style="font-variant-numeric: tabular-nums">{big_text}</text>')
    parts.append("</svg>")
    return "".join(parts)


def needle_svg(p, accent, width=180, height=126):
    """Small semicircular probability needle: 0% left, 50% top, 100% right."""
    cx, cy, r = width / 2, 74, 53

    def pt(prob, radius):
        theta = math.radians(180.0 - 1.8 * max(0.0, min(100.0, prob)))
        return cx + radius * math.cos(theta), cy - radius * math.sin(theta)

    def fmt(x, y):
        return f"{x:.1f} {y:.1f}"

    left, right, val = pt(0, r), pt(100, r), pt(p, r)
    # the dial is a semicircle (max sweep 180°), so the large-arc flag is always 0
    big_arc = 0
    sw = 8.5

    parts = [f'<svg viewBox="0 0 {width} {height}" xmlns="http://www.w3.org/2000/svg" '
             f'style="width:100%;max-width:190px;height:auto;display:block;margin:0 auto" '
             f'role="img" aria-label="{p}%">']
    parts.append(f'<path d="M {fmt(*left)} A {r} {r} 0 0 1 {fmt(*right)}" fill="none" '
                 f'stroke="#e2e8f0" stroke-width="{sw}" stroke-linecap="round"/>')
    for tp in (25, 50, 75):
        x1, y1 = pt(tp, r - 6)
        x2, y2 = pt(tp, r + 5)
        parts.append(f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
                     f'stroke="#cbd5e1" stroke-width="1.3"/>')
    if p >= 0.5:
        parts.append(f'<path d="M {fmt(*left)} A {r} {r} 0 {big_arc} 1 {fmt(*val)}" fill="none" '
                     f'stroke="{accent}" stroke-width="{sw}" stroke-linecap="round"/>')
    tx, ty = pt(p, r - 8)
    bx, by = pt(p, -7)
    parts.append(f'<line x1="{bx:.1f}" y1="{by:.1f}" x2="{tx:.1f}" y2="{ty:.1f}" '
                 f'stroke="#0f172a" stroke-width="2.2" stroke-linecap="round"/>')
    parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="4.2" fill="#0f172a"/>')
    parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="1.5" fill="#fff"/>')
    parts.append(f'<text x="{cx:.1f}" y="{cy + 34:.1f}" text-anchor="middle" font-size="25" '
                 f'font-weight="700" fill="#0f172a" style="font-variant-numeric: tabular-nums">{p}%</text>')
    parts.append("</svg>")
    return "".join(parts)


def range_needle_svg(median, p10, p25, p75, p90, accent, max_cm=25.0, width=180, height=126):
    """Fresh-snow dial: needle = median, shaded wedge = P10–P90 (inner P25–P75)."""
    cx, cy, r = width / 2, 74, 53

    def pt_val(v, radius):
        frac = max(0.0, min(1.0, v / max_cm))
        theta = math.radians(180.0 - 180.0 * frac)
        return cx + radius * math.cos(theta), cy - radius * math.sin(theta)

    def fmt(x, y):
        return f"{x:.1f} {y:.1f}"

    left, right = pt_val(0, r), pt_val(max_cm, r)
    sw = 8.5
    parts = [f'<svg viewBox="0 0 {width} {height}" xmlns="http://www.w3.org/2000/svg" '
             f'style="width:100%;max-width:190px;height:auto;display:block;margin:0 auto" '
             f'role="img" aria-label="fresh snow median {median:.0f} cm, P10–P90 {p10:.0f}–{p90:.0f} cm">']
    parts.append(f'<path d="M {fmt(*left)} A {r} {r} 0 0 1 {fmt(*right)}" fill="none" '
                 f'stroke="#e2e8f0" stroke-width="{sw}" stroke-linecap="round"/>')

    # P10–P90 outer wedge, P25–P75 inner wedge
    def sector(v1, v2):
        lo, hi = max(0.0, min(max_cm, v1)), max(0.0, min(max_cm, v2))
        x1, y1 = pt_val(lo, r)
        x2, y2 = pt_val(hi, r)
        return f"M {cx:.1f} {cy:.1f} L {fmt(x1, y1)} A {r} {r} 0 0 1 {fmt(x2, y2)} Z"

    if min(p90, max_cm) > max(p10, 0):
        parts.append(f'<path d="{sector(p10, p90)}" fill="{accent}" opacity="0.18"/>')
    if min(p75, max_cm) > max(p25, 0):
        parts.append(f'<path d="{sector(p25, p75)}" fill="{accent}" opacity="0.32"/>')

    # ticks every 5 cm, labels at 0 / 10 / 20
    v = 0.0
    while v <= max_cm + 0.01:
        if v not in (0, max_cm):
            x1, y1 = pt_val(v, r - 5)
            x2, y2 = pt_val(v, r + 4)
            parts.append(f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
                         f'stroke="#cbd5e1" stroke-width="1.2"/>')
        if v % 10 == 0 or abs(v - max_cm) < 0.01:
            lx, ly = pt_val(v, r + 14)
            anchor = "start" if v == 0 else ("end" if v >= max_cm else "middle")
            parts.append(f'<text x="{lx:.1f}" y="{ly + 3:.1f}" font-size="8.5" fill="#94a3b8" '
                         f'text-anchor="{anchor}">{v:.0f}</text>')
        v += 5

    # needle at median
    tx, ty = pt_val(median, r - 8)
    bx, by = pt_val(median, -7)
    parts.append(f'<line x1="{bx:.1f}" y1="{by:.1f}" x2="{tx:.1f}" y2="{ty:.1f}" '
                 f'stroke="#0f172a" stroke-width="2.2" stroke-linecap="round"/>')
    parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="4.2" fill="#0f172a"/>')
    parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="1.5" fill="#fff"/>')
    parts.append(f'<text x="{cx:.1f}" y="{cy + 34:.1f}" text-anchor="middle" font-size="23" '
                 f'font-weight="700" fill="#0f172a" style="font-variant-numeric: tabular-nums">{median:.0f} cm</text>')
    parts.append("</svg>")
    return "".join(parts)


def model_join_date(run, m):
    h = m.get("horizon_hours")
    if not h:
        return None
    target_end = dt.datetime.fromisoformat(SKI_DAYS[-1] + "T23:00:00")
    join_dt = target_end - dt.timedelta(hours=h)
    if join_dt.time() != dt.time(0, 0):
        join_dt = dt.datetime.combine(join_dt.date() + dt.timedelta(days=1), dt.time(0, 0))
    return join_dt.date()


def model_through_date(run, m):
    h = m.get("horizon_hours") or 0
    rd = dt.date.fromisoformat(run["run_at_jst"][:10])
    return (dt.datetime.combine(rd, dt.time()) + dt.timedelta(hours=h)).date()


def build_report(run=None, hist=None, clim=None, out_paths=None):
    if hist is None:
        hist = load_history()
    if clim is None:
        clim = build_climatology()
    if run is None and hist:
        run = hist[-1]
    if out_paths is None:
        out_paths = (REPORT, INDEX)

    dates = [dt.date.fromisoformat(d) for d in SKI_DAYS]
    if len(dates) == 1:
        date_title = f"{dates[0].strftime('%b')} {dates[0].day}, {dates[0].year}"
    elif dates[0].year == dates[-1].year:
        date_title = f"{dates[0].strftime('%b')} {dates[0].day}–{dates[-1].strftime('%b')} {dates[-1].day}, {dates[0].year}"
    else:
        date_title = (f"{dates[0].strftime('%b')} {dates[0].day}, {dates[0].year} – "
                      f"{dates[-1].strftime('%b')} {dates[-1].day}, {dates[-1].year}")
    default_start = FOCUS_DAYS[0]
    default_stop = FOCUS_DAYS[-1]
    min_date, max_date = SKI_DAYS[0], SKI_DAYS[-1]

    css = """
    :root { color-scheme: light; }
    * { box-sizing: border-box; }
    body { margin: 0; font: 15px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
           color: #0f172a; background: #f8fafc; }
    .wrap { max-width: 1240px; margin: 0 auto; padding: 34px 20px 60px; }
    h1 { font-size: 30px; letter-spacing: -0.02em; margin: 0 0 4px; }
    h2 { font-size: 17px; margin: 34px 0 10px; }
    h3 { font-size: 14px; margin: 18px 0 8px; font-weight: 600; }
    .muted { color: #64748b; font-size: 12px; }
    .rangebar { display: flex; gap: 14px; align-items: center; flex-wrap: wrap; margin: 14px 0 4px; }
    .rangebar label { font-size: 12px; color: #475569; display: flex; gap: 6px; align-items: center; }
    .rangebar input[type=date] { font: inherit; font-size: 13px; padding: 4px 8px; border: 1px solid #cbd5e1;
                                 border-radius: 8px; color: #0f172a; background: #fff; }
    .rangebar .showing { font-size: 12px; color: #64748b; }
    .banner { margin: 16px 0 24px; padding: 10px 14px; border: 1px solid #e2e8f0; border-radius: 10px;
              background: #fff; font-size: 12.5px; color: #475569; }
    .cards { display: grid; grid-template-columns: 1fr; gap: 16px; }
    .card { background: #fff; border: 1px solid #e2e8f0; border-radius: 16px; padding: 16px 18px 12px;
            box-shadow: 0 1px 2px rgba(15,23,42,.04); }
    .cardhead { display: flex; justify-content: space-between; align-items: baseline; margin-bottom: 4px; }
    .resort { font-size: 21px; font-weight: 650; letter-spacing: -0.01em; }
    .pill { display: inline-block; font-size: 11px; padding: 1px 8px; border-radius: 999px;
            background: #f1f5f9; color: #475569; }
    .dayrow { display: grid; grid-template-columns: 50px 1fr 1fr 1fr; align-items: start;
              gap: 12px; padding: 14px 0 6px; border-top: 1px solid #f1f5f9; }
    .dayrow:first-of-type { border-top: 0; }
    .dayname { font-size: 12px; font-weight: 650; color: #334155; letter-spacing: .04em; text-transform: uppercase; padding-top: 6px; }
    .dayname span { display: block; font-size: 11px; font-weight: 500; color: #94a3b8; letter-spacing: 0; text-transform: none; }
    .dialwrap { text-align: center; }
    .dialtitle { font-size: 10.5px; letter-spacing: .09em; text-transform: uppercase; color: #475569; font-weight: 650; margin-bottom: 2px; }
    .dialsub { font-size: 11px; color: #64748b; margin-top: -2px; line-height: 1.3; }
    .daycaption { grid-column: 1 / -1; font-size: 11.5px; color: #64748b; text-align: center; margin-top: -4px; }
    .matrix-wrap { overflow-x: auto; background: #fff; border: 1px solid #e2e8f0; border-radius: 16px;
                   box-shadow: 0 1px 2px rgba(15,23,42,.04); }
    table.matrix { width: 100%; border-collapse: separate; border-spacing: 0; margin: 0; font-size: 12px; }
    table.matrix th, table.matrix td { border-bottom: 1px solid #eef2f7; padding: 10px 8px; text-align: center;
                                       vertical-align: top; }
    table.matrix tbody tr:last-child th, table.matrix tbody tr:last-child td { border-bottom: 0; }
    table.matrix thead th { vertical-align: bottom; padding-bottom: 8px; border-bottom: 1px solid #e2e8f0; }
    table.matrix .corner { text-align: left; width: 108px; min-width: 108px; color: #94a3b8; font-size: 9.5px;
                           text-transform: uppercase; letter-spacing: .08em; font-weight: 600;
                           position: sticky; left: 0; background: #fff; z-index: 2; }
    table.matrix th.datecol { min-width: 330px; }
    .dh-dow { font-size: 10.5px; letter-spacing: .08em; text-transform: uppercase; color: #64748b; font-weight: 650; }
    .dh-date { font-size: 16px; font-weight: 650; color: #0f172a; margin: 1px 0; }
    .dh-lead { font-size: 10.5px; color: #94a3b8; }
    table.matrix th.resortcell { text-align: left; white-space: normal; width: 108px; min-width: 108px;
                                 position: sticky; left: 0; background: #fff; z-index: 1;
                                 border-right: 1px solid #f1f5f9; }
    .resortname { font-size: 15px; font-weight: 650; letter-spacing: -0.01em; }
    .resort-sub { font-size: 9.5px; color: #94a3b8; line-height: 1.35; margin-top: 2px; }
    table.matrix td.cell { min-width: 330px; border-left: 1px solid #f1f5f9; }
    .minirow { display: flex; gap: 2px; align-items: flex-start; justify-content: center; }
    .mini { flex: 1 1 0; min-width: 0; text-align: center; }
    .minilabel { font-size: 8px; letter-spacing: .09em; text-transform: uppercase; color: #64748b; font-weight: 650;
                 margin-bottom: 1px; }
    .minisub { font-size: 9px; color: #64748b; margin-top: -2px; line-height: 1.2; white-space: nowrap; }
    .tiersline { font-size: 10.5px; color: #475569; margin-top: 5px; padding-top: 5px; border-top: 1px dashed #eef2f7;
                 white-space: nowrap; }
    details { margin-top: 30px; background: #fff; border: 1px solid #e2e8f0; border-radius: 12px; padding: 14px 18px; }
    summary { cursor: pointer; font-weight: 600; font-size: 13.5px; color: #334155; }
    table { border-collapse: collapse; width: 100%; font-size: 11.5px; margin-top: 8px; }
    th, td { text-align: right; padding: 4px 6px; border-bottom: 1px solid #eef2f7; }
    th { color: #64748b; font-weight: 500; }
    th:first-child, td:first-child { text-align: left; white-space: nowrap; }
    .note { padding: 10px 14px; border: 1px solid #e2e8f0; border-radius: 10px; background: #fff;
            font-size: 12.5px; color: #475569; margin-top: 12px; }
    @media (max-width: 760px) {
      .dayrow { grid-template-columns: 1fr; row-gap: 8px; }
      .dayname { padding-top: 0; }
    }
    """

    parts = [f"<!doctype html><html><head><meta charset='utf-8'><title>Good ski day? — {date_title}</title>"
             f"<meta name='viewport' content='width=device-width, initial-scale=1'><style>{css}</style></head><body><div class='wrap'>"]

    parts.append("<h1>Will it be a good ski day?</h1>")
    if not run:
        parts.append("<div class='muted'>No runs yet.</div>"
                     "<div class='note'>Run <code>python3 snowcast.py update</code> to fetch a forecast.</div></div></body></html>")
        html = "".join(parts)
        for path in out_paths:
            path.write_text(html)
        return

    resort_names = " · ".join(r["name"] for r in RESORTS)
    parts.append(f"<div class='muted'>{resort_names} · updated {run['run_at_jst']}</div>")
    parts.append("<div class='rangebar'>"
                 f"<label>Start <input type='date' id='range-start' value='{default_start}' min='{min_date}' max='{max_date}'></label>"
                 f"<label>Stop <input type='date' id='range-stop' value='{default_stop}' min='{min_date}' max='{max_date}'></label>"
                 "<span class='showing' id='range-note'></span></div>")

    meta = next(iter(run["resorts"].values())).get("models", {})
    cover = " · ".join(
        f"{m['label']} ({m['n']}) through {model_through_date(run, m).strftime('%b %-d')}"
        for m in meta.values())
    tier_txt = " · ".join(
        f"<b>{t['label']}</b> ≥{t['fresh'] / 2.54:.1f} in, ≤{c_to_f(t['temp']):.0f}°F, wind ≤{t['wind']:.0f} km/h"
        for t in TIERS)
    parts.append(f"<div class='banner'>Model coverage from this run: {cover}.<br>"
                 f"Needles are <b>calibrated</b>: the raw ensemble frequency is shrunk toward a climatology prior "
                 f"(JMA valley snowfall 1991–2025 ×{ELEV_FACTOR:g} for mid-mountain) and blended by lead-time skill — "
                 f"pure climatology beyond ~16 days, model-dominated inside ~5–7 days. Wind and temperature dials show "
                 f"the raw ensemble spread.<br>"
                 f"Tiers add to “no rain” (daytime max &lt; {c_to_f(RAIN_TEMP_C):.0f}°F) and fresh snow in the 24 h to "
                 f"9 a.m. at mid-mountain: {tier_txt}.</div>")

    parts.append("<div class='matrix-wrap'><table class='matrix'><thead><tr>"
                 "<th class='corner'>Resort</th>")
    for day in SKI_DAYS:
        d = dt.date.fromisoformat(day)
        hide = "" if day in FOCUS_DAYS else " style='display:none'"
        v0 = day_view(run, RESORTS[0]["id"], day, clim)
        parts.append(f"<th class='datecol' data-date='{day}'{hide}>"
                     f"<div class='dh-dow'>{d.strftime('%a')}</div>"
                     f"<div class='dh-date'>{d.strftime('%b')} {d.day}</div>"
                     f"<div class='dh-lead'>lead {v0['lead']}d</div></th>")
    parts.append("</tr></thead><tbody>")
    for r in RESORTS:
        ac = ACCENTS[r["id"]]
        parts.append("<tr>")
        parts.append(f"<th class='resortcell'><div class='resortname'>{r['name']}</div>"
                     f"<div class='resort-sub'>mid {r['mid']} m<br>summit {r['top']} m</div></th>")
        for day in SKI_DAYS:
            v = day_view(run, r["id"], day, clim)
            q = v["q"]
            qin = {k: q[k] / 2.54 for k in q}
            hide = "" if day in FOCUS_DAYS else " style='display:none'"
            parts.append(f"<td class='cell' data-date='{day}'{hide}>")
            parts.append("<div class='minirow'>")
            parts.append("<div class='mini'><div class='minilabel'>Snow</div>"
                         + dial_svg_compact(qin["median"], qin["p10"], qin["p25"], qin["p75"], qin["p90"],
                                            0.0, DIAL_MAX_FRESH_IN, ac, f"{qin['median']:.1f} in",
                                            list(range(0, 11, 2)), [0, 2, 4, 6, 8, 10])
                         + f"<div class='minisub'>{qin['p10']:.1f}–{qin['p90']:.1f} in</div></div>")
            qw = v.get("qw")
            if qw:
                parts.append("<div class='mini'><div class='minilabel'>Wind</div>"
                             + dial_svg_compact(qw["median"], qw["p10"], qw["p25"], qw["p75"], qw["p90"],
                                                0.0, 60.0, ac, f"{qw['median']:.0f} km/h",
                                                list(range(0, 61, 10)), [0, 20, 40, 60])
                             + f"<div class='minisub'>{qw['p10']:.0f}–{qw['p90']:.0f} km/h</div></div>")
            else:
                parts.append("<div class='mini'><div class='minilabel'>Wind</div>"
                             "<div class='minisub' style='padding:30px 0'>–</div></div>")
            qt = v.get("qt")
            if qt:
                qtf = {k: c_to_f(qt[k]) for k in qt}
                parts.append("<div class='mini'><div class='minilabel'>Temp</div>"
                             + dial_svg_compact(qtf["median"], qtf["p10"], qtf["p25"], qtf["p75"], qtf["p90"],
                                                -20.0, 40.0, ac, f"{qtf['median']:.0f}°F",
                                                list(range(-20, 41, 10)), [-20, 0, 20, 40])
                             + f"<div class='minisub'>{qtf['p10']:.0f}–{qtf['p90']:.0f}°F</div></div>")
            else:
                parts.append("<div class='mini'><div class='minilabel'>Temp</div>"
                             "<div class='minisub' style='padding:30px 0'>–</div></div>")
            parts.append("</div>")
            parts.append(f"<div class='tiersline'>Good <b>{v['p']['good']}%</b> · "
                         f"Powder <b>{v['p']['powder']}%</b> · Perfect <b>{v['p']['perfect']}%</b></div>")
            parts.append("</td>")
        parts.append("</tr>")
    parts.append("</tbody></table></div>")

    # details
    parts.append("<details><summary>What's behind the needles</summary>")
    parts.append("<div class='note'>Each ensemble member (a perturbed forecast run) is scored against three nested tiers "
                 "for each ski day.<br>"
                 + "".join(
                     f"• <b>{t['label']}</b> — ≥{t['fresh'] / 2.54:.1f} in ({t['fresh']:.0f} cm) fresh (24 h to 09:00 JST, mid-mountain), "
                     f"09:00 temp ≤ {c_to_f(t['temp']):.0f}&nbsp;°F, daytime max &lt; {c_to_f(RAIN_TEMP_C):.0f}&nbsp;°F, "
                     f"daytime max summit wind ≤ {t['wind']:.0f} km/h<br>" for t in TIERS)
                 + "Each day row has three dials, each showing a median (needle) and spread "
                 "(shaded P10–P90 wedge, darker inner P25–P75):<br>"
                 "• <b>Fresh snow</b> (0–10 in) — calibrated modelled snowfall in the <b>24 h ending 09:00 JST</b> "
                 "at mid-mountain (previous 10 a.m. through 9 a.m., i.e. previous afternoon + overnight). “Fresh” "
                 "means newly fallen depth in that window — not whether it is untracked, wind-affected or wet.<br>"
                 "• <b>Wind</b> (0–60 km/h) — daytime (09–16) maximum 10 m wind at the summit; lower is better "
                 "(snow stays light, lifts run). Raw ensemble quantiles.<br>"
                 "• <b>Temp</b> (−20 to +40 °F, 9 a.m. at mid-mountain) — colder is drier powder down to about 0 °F, "
                 "near 32 °F is wet and above 34 °F risks rain. Raw ensemble quantiles.<br>"
                 "The caption under each row shows lead time and the calibrated chance of each tier "
                 "(good / powder / perfect).<br><br>"
                 "<b>Calibration.</b> Raw ensembles are biased and underdispersed, and at 3 weeks out a specific day has "
                 "almost no skill (NOAA: ~90% at 5 days, ~80% at 7, ~50% at 10; skill fades by ~2 weeks). So each tier's raw "
                 "ensemble frequency is shrunk toward a climatology prior (4 pseudo-members; prior from JMA station daily "
                 "snowfall 1991–2025, valley values ×1.5 as an approximate mid-mountain uplift, Jeffreys-smoothed; "
                 "snowfall only, as January is nearly always cold and calm) and "
                 "weighted by lead-time skill: weight 1.0 at ≤3 days, 0.9 at 5, 0.72 at 7, 0.35 at 10, 0.05 at 14, 0 "
                 "beyond 16 days. The fresh-snow dial blends the corresponding quantiles the same way. Raw ensemble "
                 "numbers are in the tables below.</div>")

    # model coverage
    parts.append("<h2>Model coverage</h2>")
    parts.append("<table><tr><th>model</th><th>members</th><th>forecast reaches</th></tr>")
    for mid_, mm in meta.items():
        parts.append(f"<tr><td>{mm['label']}</td><td>{mm.get('n', 0)}</td>"
                     f"<td>{model_through_date(run, mm).strftime('%b %-d')}</td></tr>")
    parts.append("</table>")

    # calibration table
    parts.append("<h2>Calibration (needle = calibrated)</h2>")
    parts.append("<table><tr><th>resort · day</th><th>lead</th><th>model weight</th><th>members</th>"
                 "<th>raw ensemble G/P/Pf</th><th>climatology prior G/P/Pf</th><th>needle G/P/Pf</th></tr>")
    fmt_gpp = lambda d: "/".join(str(d[k]) for k in ("good", "powder", "perfect"))
    for r in RESORTS:
        for day in SKI_DAYS:
            v = day_view(run, r["id"], day, clim)
            raw_txt = fmt_gpp(v["raw_p"]) + "%" if v["n"] else "–"
            parts.append(f"<tr><td>{r['name']} · {day_label(day)}</td><td>{v['lead']}d</td>"
                         f"<td>{v['weight']:.2f}</td><td>{v['n']}</td><td>{raw_txt}</td>"
                         f"<td>{fmt_gpp(v['climo_p'])}%</td><td>{fmt_gpp(v['p'])}%</td></tr>")
    parts.append("</table>")

    # condition breakdown
    parts.append("<h2>Condition breakdown (raw pooled ensemble)</h2>")
    parts.append("<table><tr><th>resort · day</th><th>Good</th><th>Powder</th><th>Perfect</th>"
                 "<th>≥3 cm</th><th>≥10 cm</th><th>≥20 cm</th>"
                 "<th>cold ≤25°F</th><th>wind ≤30</th><th>no rain</th>"
                 "<th>med fresh</th><th>P10–P90</th></tr>")
    for r in RESORTS:
        rr = run["resorts"][r["id"]]
        for day in SKI_DAYS:
            p = rr["days"].get(day, {}).get("pooled")
            if not p:
                parts.append(f"<tr><td>{r['name']} · {day_label(day)}</td><td colspan='11' class='muted'>no ensemble in range</td></tr>")
                continue
            parts.append(f"<tr><td>{r['name']} · {day_label(day)}</td>"
                         f"<td>{p['p_good']}%</td><td>{p['p_powder']}%</td><td>{p['p_perfect']}%</td>"
                         f"<td>{p['p_snow3']}%</td><td>{p['p_snow10']}%</td><td>{p['p_snow20']}%</td>"
                         f"<td>{p['p_cold']}%</td><td>{p['p_calm']}%</td><td>{p['p_no_rain']}%</td>"
                         f"<td>{p['median_fresh'] / 2.54:.1f} in</td>"
                         f"<td>{p['p10_fresh'] / 2.54:.1f}–{p['p90_fresh'] / 2.54:.1f} in</td></tr>")
    parts.append("</table>")

    # climatology info
    parts.append("<h2>Climatology prior</h2><div class='muted'>JMA valley stations (1991–2025): "
                 + " · ".join(f"{r['name']} → {clim.get(r['id'], {}).get('station', r['jma']['name'])} "
                              f"({clim.get(r['id'], {}).get('elev', r['jma']['elev'])} m)"
                              for r in RESORTS)
                 + f". Valley daily snowfall ×{ELEV_FACTOR:g} approximates mid-mountain; priors are Jeffreys-smoothed "
                   "daily frequencies for each calendar day, shown in the calibration table.</div>")

    # run history for trip days
    hist_days = [d for d in FOCUS_DAYS if any(d in run_i.get("resorts", {}).get(RESORTS[0]["id"], {}).get("days", {}) for run_i in hist)]
    if hist_days and len(hist) > 0:
        parts.append("<h2>Run history (trip days)</h2>")
        parts.append("<div class='muted'>Calibrated good / powder / perfect chance on the focus dates from each run.</div>")
        for r in RESORTS:
            parts.append(f"<h3>{r['name']}</h3>")
            parts.append("<table><tr><th>run (JST)</th><th>lead</th>" +
                         "".join(f"<th>{day_label(d)}</th>" for d in hist_days) + "</tr>")
            for run_i in hist:
                rrd = run_i.get("resorts", {}).get(r["id"], {}).get("days", {})
                if not any(d in rrd for d in hist_days):
                    continue
                lead = (dt.date.fromisoformat(hist_days[0]) -
                        dt.datetime.strptime(run_i["run_at_jst"], "%Y-%m-%d %H:%M JST").date()).days
                cells = []
                for d in hist_days:
                    if d in rrd:
                        v = day_view(run_i, r["id"], d, clim)
                        cells.append(f"<td>{v['p']['good']}/{v['p']['powder']}/{v['p']['perfect']}%</td>")
                    else:
                        cells.append("<td>–</td>")
                parts.append(f"<tr><td>{run_i['run_at_jst']}</td><td>{lead}d</td>{''.join(cells)}</tr>")
            parts.append("</table>")

    parts.append("<div class='muted' style='margin-top:24px'>Data: Open-Meteo ensemble API (ECMWF IFS/AIFS, NCEP GEFS "
                 "0.5°, DWD ICON, CMC GEM); climatology: Japan Meteorological Agency AMeDAS daily records. "
                 "Generated by snowcast.py.</div>")
    parts.append("</details></div>")

    js = """
    <script>
    (function () {
      var start = document.getElementById('range-start');
      var stop = document.getElementById('range-stop');
      var note = document.getElementById('range-note');
      var heads = Array.prototype.slice.call(document.querySelectorAll('.datecol[data-date]'));
      var cells = Array.prototype.slice.call(document.querySelectorAll('.cell[data-date]'));
      var resorts = __NRESORTS__;
      var minDate = start.min, maxDate = start.max;
      var dateRe = /^\\d{4}-\\d{2}-\\d{2}$/;

      function clampRange(a, b) {
        if (a < minDate) a = minDate;
        if (b < minDate) b = minDate;
        if (a > maxDate) a = maxDate;
        if (b > maxDate) b = maxDate;
        if (a > b) { var t = a; a = b; b = t; }
        return [a, b];
      }

      function readUrl() {
        var p = new URLSearchParams(window.location.search);
        var a = p.get('start'), b = p.get('stop');
        if (!a || !b || !dateRe.test(a) || !dateRe.test(b)) return false;
        var r = clampRange(a, b);
        start.value = r[0];
        stop.value = r[1];
        return true;
      }

      function writeUrl(a, b) {
        var url = new URL(window.location.href);
        url.searchParams.set('start', a);
        url.searchParams.set('stop', b);
        try { window.history.replaceState(null, '', url.toString()); } catch (e) {}
      }

      function apply(write) {
        if (!start.value || !stop.value) return;
        var r = clampRange(start.value, stop.value);
        start.value = r[0];
        stop.value = r[1];
        var visible = 0;
        heads.forEach(function (h) {
          var show = h.getAttribute('data-date') >= r[0] && h.getAttribute('data-date') <= r[1];
          h.style.display = show ? '' : 'none';
        });
        cells.forEach(function (c) {
          var show = c.getAttribute('data-date') >= r[0] && c.getAttribute('data-date') <= r[1];
          c.style.display = show ? '' : 'none';
          if (show) visible += 1;
        });
        var days = Math.round(visible / resorts);
        note.textContent = 'showing ' + days + ' day' + (days === 1 ? '' : 's');
        if (write) writeUrl(r[0], r[1]);
      }

      start.addEventListener('change', function () { apply(true); });
      stop.addEventListener('change', function () { apply(true); });
      window.addEventListener('popstate', function () { readUrl(); apply(false); });
      readUrl();
      apply(false);
    })();
    </script>
    """.replace("__NRESORTS__", str(len(RESORTS)))
    parts.append(js)
    parts.append("</div></body></html>")

    html = "".join(parts)
    for path in out_paths:
        path.write_text(html)


def cmd_preview(days, out_path):
    """One-off forecast for other target days; does not touch history or the live report."""
    global SKI_DAYS, WINDOW_START, WINDOW_END, FOCUS_DAYS
    if len(days) != 2:
        raise SystemExit("preview expects two days")
    SKI_DAYS = days
    FOCUS_DAYS = days
    WINDOW_START = (dt.date.fromisoformat(days[0]) - dt.timedelta(days=1)).isoformat()
    WINDOW_END = days[-1]
    run = fetch_run()
    clim = clim_from_cache_for_days(days)
    build_report(run=run, hist=[run], clim=clim, out_paths=(out_path,))
    print_summary(run, clim=clim)
    print(f"\npreview written to {out_path}")


# ---------------------------------------------------------------- cli

def main():
    ap = argparse.ArgumentParser(description="Good / powder / perfect powder chance for Furano, Rusutsu, Kiroro")
    ap.add_argument("cmd", choices=["update", "report", "climatology", "history", "preview"], nargs="?", default="update")
    ap.add_argument("--force-climatology", action="store_true")
    ap.add_argument("--days", help="preview: comma-separated ski days, e.g. 2027-01-04,2027-01-05")
    ap.add_argument("--out", default=str(ROOT / "preview.html"), help="preview: output html path")
    args = ap.parse_args()
    if args.cmd == "update":
        cmd_update()
    elif args.cmd == "report":
        cmd_report()
    elif args.cmd == "climatology":
        out = build_climatology(force=args.force_climatology)
        for rid, c in out.items():
            s = c["stats"]
            g = c["daily_p_ge"]
            print(f"{rid}: {c['years']} yrs  mean {s['mean']}  median {s['median']}  "
                  f"daily ≥3cm {g.get('3')}%  ≥10cm {g.get('10')}%  ≥20cm {g.get('20')}%")
    elif args.cmd == "history":
        cmd_history()
    elif args.cmd == "preview":
        if not args.days:
            ap.error("preview requires --days YYYY-MM-DD,YYYY-MM-DD")
        cmd_preview([d.strip() for d in args.days.split(",") if d.strip()], Path(args.out))


if __name__ == "__main__":
    main()
