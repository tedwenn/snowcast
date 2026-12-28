#!/usr/bin/env python3
"""
snowcast — probability of a good ski day for Furano / Rusutsu / Kiroro.

Target: Tue Jan 19 and Wed Jan 20, 2027 (JST). For each ski day, an ensemble
member counts as a "good day" if:
  * >= 10 cm fresh snow in the 24 h ending 09:00 JST at mid-mountain
  * morning temperature at mid-mountain <= -4 C (dry snow, not wet/rain)
  * daytime max temperature at mid-mountain < +1 C (no rain)
  * daytime max 10 m wind at the summit <= 30 km/h (lifts running, snow not scoured)

Fresh snow comes from the ensemble `snowfall` field at mid-mountain, temperature
from `temperature_2m` at mid-mountain, and wind from `wind_speed_10m` at the
summit (gusts are not available for all models). Everything comes from the Open-Meteo ensemble API (ECMWF IFS/AIFS, GFS,
ICON, GEM). Each run appends a snapshot to data/history.jsonl and rebuilds
report.html / index.html in the style of a simple probability needle.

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

SKI_DAYS = ["2027-01-19", "2027-01-20"]
FRESH_THRESHOLD_CM = 10.0     # fresh snow in 24 h to 09:00 JST
COLD_TEMP_C = -4.0            # morning temp at mid-mountain
RAIN_TEMP_C = 1.0             # daytime max temp at mid-mountain
WIND_LIMIT_KMH = 30.0         # daytime max 10 m wind at summit (sustained, km/h)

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
]

for _r in RESORTS:
    _r["mid"] = int(round((_r["base"] + _r["top"]) / 2))

MODELS = [
    {"id": "ecmwf_ifs025", "label": "ECMWF IFS", "suffix": "ecmwf_ifs025_ensemble"},
    {"id": "ecmwf_aifs025", "label": "ECMWF AIFS", "suffix": "ecmwf_aifs025_ensemble"},
    {"id": "gfs025", "label": "GFS", "suffix": "ncep_gefs025"},
    {"id": "icon_global", "label": "ICON", "suffix": "icon_global_eps"},
    {"id": "gem_global", "label": "GEM", "suffix": "gem_global_ensemble"},
]

CLIMATO_YEARS = list(range(1991, 2026))

ACCENTS = {"furano": "#1d4ed8", "rusutsu": "#0f766e", "kiroro": "#6d28d9"}


# ---------------------------------------------------------------- helpers

def http_get_json(url, timeout=180, tries=5):
    last = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "snowcast/2.0"})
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
    n = len(s)
    return {
        "n": n,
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
        "forecast_days": 25,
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
    """Per-day metrics for one ensemble member. Returns {day: {...}} or None pieces."""
    out = {}
    for day, w in wins.items():
        if len(w["fresh"]) != 24 or w["morning"] is None or len(w["daytime"]) != 8:
            return None
        fvals = [snow_arr[i] for i in w["fresh"]]
        dvals = [temp_arr[i] for i in w["daytime"]]
        gvals = [wind_arr[i] for i in w["daytime"]]
        if any(v is None for v in fvals + dvals + gvals) or temp_arr[w["morning"]] is None:
            return None
        fresh = sum(float(v) for v in fvals)
        mtemp = float(temp_arr[w["morning"]])
        dmax = max(float(v) for v in dvals)
        wmax = max(float(v) for v in gvals)
        cold = mtemp <= COLD_TEMP_C
        no_rain = dmax < RAIN_TEMP_C
        calm = wmax <= WIND_LIMIT_KMH
        good = (fresh >= FRESH_THRESHOLD_CM) and cold and no_rain and calm
        out[day] = {
            "fresh": round(fresh, 1),
            "temp_morning": round(mtemp, 1),
            "temp_max": round(dmax, 1),
            "wind_max": round(wmax, 1),
            "cold": cold,
            "no_rain": no_rain,
            "calm": calm,
            "good": good,
        }
    return out


def aggregate_day(rows):
    n = len(rows)
    if n == 0:
        return None
    fresh = [r["fresh"] for r in rows]
    return {
        "n": n,
        "p_good": round(100.0 * sum(1 for r in rows if r["good"]) / n),
        "p_snow10": round(100.0 * sum(1 for r in rows if r["fresh"] >= FRESH_THRESHOLD_CM) / n),
        "p_snow5": round(100.0 * sum(1 for r in rows if r["fresh"] >= 5.0) / n),
        "p_snow20": round(100.0 * sum(1 for r in rows if r["fresh"] >= 20.0) / n),
        "p_cold": round(100.0 * sum(1 for r in rows if r["cold"]) / n),
        "p_no_rain": round(100.0 * sum(1 for r in rows if r["no_rain"]) / n),
        "p_calm": round(100.0 * sum(1 for r in rows if r["calm"]) / n),
        "median_fresh": round(pct(sorted(fresh), 50), 1),
        "p10_fresh": round(pct(sorted(fresh), 10), 1),
        "p90_fresh": round(pct(sorted(fresh), 90), 1),
        "mean_fresh": round(mean(fresh), 1),
        "median_temp": round(pct(sorted(r["temp_morning"] for r in rows), 50), 1),
        "median_temp_max": round(pct(sorted(r["temp_max"] for r in rows), 50), 1),
        "median_wind": round(pct(sorted(r["wind_max"] for r in rows), 50), 0),
    }


def summarise_resort(resort, mid_d, top_d):
    mid_h = mid_d["hourly"]
    top_h = top_d["hourly"]
    times = mid_h["time"]
    wins = day_windows(times)

    # each model -> member rows per day
    model_rows = {}   # model_id -> {day: [row, ...]}
    model_meta = {}
    for model in MODELS:
        suffix = model["suffix"]
        snow = var_members(mid_h, "snowfall", suffix)
        temp = var_members(mid_h, "temperature_2m", suffix)
        wind = var_members(top_h, "wind_speed_10m", suffix)
        if not snow:
            continue

        # horizon from the snowfall field
        last_valid = None
        for keys in [snow]:
            for i in range(len(times) - 1, -1, -1):
                if any(mid_h[k][i] is not None for k in keys.values()):
                    last_valid = times[i]
                    break
        start = dt.datetime.fromisoformat(times[0])
        h_hours = None
        if last_valid:
            h_hours = int((dt.datetime.fromisoformat(last_valid) - start).total_seconds() // 3600)

        ids = sorted(set(snow) & set(temp) & set(wind))
        rows_by_day = {day: [] for day in SKI_DAYS}
        for mid_ in ids:
            m = summarise_member(mid_h[snow[mid_]], mid_h[temp[mid_]], top_h[wind[mid_]], wins)
            if not m:
                continue
            for day in SKI_DAYS:
                rows_by_day[day].append(m[day])

        model_rows[model["id"]] = rows_by_day
        model_meta[model["id"]] = {
            "label": model["label"],
            "horizon": last_valid,
            "horizon_hours": h_hours,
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
                meta = model_meta.get(mid_, {})
                models_day[mid_] = {"label": model["label"], "n": 0, "in_range": False}
        days_out[day] = {"pooled": aggregate_day(rows_all), "models": models_day}

    # either-day probability (needs both days for a member)
    either_rows = []
    either_by_model = {}
    for model in MODELS:
        mid_ = model["id"]
        r1 = model_rows.get(mid_, {}).get(SKI_DAYS[0], [])
        r2 = model_rows.get(mid_, {}).get(SKI_DAYS[1], [])
        n = min(len(r1), len(r2))
        if n == 0:
            continue
        hits = sum(1 for i in range(n) if r1[i]["good"] or r2[i]["good"])
        either_by_model[mid_] = {"n": n, "p_either": round(100.0 * hits / n)}
        either_rows.extend(1 if (r1[i]["good"] or r2[i]["good"]) else 0 for i in range(n))
    either = (round(100.0 * sum(either_rows) / len(either_rows)), len(either_rows)) if either_rows else None

    return {
        "mid": resort["mid"],
        "top": resort["top"],
        "base": resort["base"],
        "days": days_out,
        "either_day": {"p": either[0] if either else None, "n": either[1] if either else 0,
                       "models": either_by_model},
        "models": model_meta,
    }


def cmd_update():
    print(f"snowcast: fetching ensembles for {', '.join(SKI_DAYS)} ...", file=sys.stderr)
    run = {
        "v": 2,
        "run_at_jst": now_jst(),
        "generated_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "ski_days": SKI_DAYS,
        "resorts": {},
    }
    for idx, r in enumerate(RESORTS):
        print(f"  {r['name']} ...", file=sys.stderr)
        if idx:
            time.sleep(2)  # be polite to the free API
        mid_d = fetch_vars(r, r["mid"], "snowfall,temperature_2m")
        top_d = fetch_vars(r, r["top"], "wind_speed_10m")
        run["resorts"][r["id"]] = summarise_resort(r, mid_d, top_d)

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
            if rec.get("v") == 2:
                out.append(rec)
        except json.JSONDecodeError:
            pass
    return out


def latest_run():
    hist = load_history()
    return hist[-1] if hist else None


def print_summary(run):
    print(f"\nRun {run['run_at_jst']}  |  ski days {', '.join(SKI_DAYS)} JST")
    for r in RESORTS:
        rr = run["resorts"][r["id"]]
        models = ", ".join(f"{m['label']}({m['n']})" for m in rr["models"].values() if m.get("in_range"))
        print(f"\n{r['name']} (mid {rr['mid']} m, summit {rr['top']} m) — {models or 'no models in range'}")
        for day in SKI_DAYS:
            p = rr["days"][day]["pooled"]
            if not p:
                print(f"  {day_label(day)}: out of range")
                continue
            print(f"  {day_label(day)}: GOOD DAY {p['p_good']}%  (n={p['n']}) | "
                  f"median {p['median_fresh']:.0f} cm fresh (P10–P90 {p['p10_fresh']:.0f}–{p['p90_fresh']:.0f}) | "
                  f"cold {p['p_cold']}% · calm {p['p_calm']}% · no-rain {p['p_no_rain']}% | "
                  f"med temp {p['median_temp']:.0f}°C, wind {p['median_wind']:.0f} km/h")
        e = rr.get("either_day", {}).get("p")
        print(f"  at least one good day: {e}%" if e is not None else "  at least one good day: –")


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
        print("No v2 runs yet.")
        return
    for r in RESORTS:
        print(f"\n{r['name']} — chance of a good ski day")
        print(f"  {'run (JST)':<22} {'lead':>5} {'members':>7} " +
              " ".join(f"{day_label(d):>14}" for d in SKI_DAYS) + "   either")
        for run in hist:
            rr = run["resorts"].get(r["id"], {})
            lead = (dt.date.fromisoformat(SKI_DAYS[0]) -
                    dt.datetime.strptime(run["run_at_jst"], "%Y-%m-%d %H:%M JST").date()).days
            cells = []
            n = 0
            for d in SKI_DAYS:
                p = rr.get("days", {}).get(d, {}).get("pooled")
                if p:
                    cells.append(f"{p['p_good']:>13}%")
                    n = p["n"]
                else:
                    cells.append(f"{'–':>14}")
            e = rr.get("either_day", {}).get("p")
            print(f"  {run['run_at_jst']:<22} {lead:>4}d {n:>7} " + " ".join(cells) +
                  f"   {e if e is not None else '–'}%")


# ---------------------------------------------------------------- JMA climatology

def parse_jma_jan(html):
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S)
    out = {}
    for row in rows:
        cells = [re.sub(r"<[^>]+>", "", c).replace("\xa0", " ").strip()
                 for c in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", row, re.S)]
        if not cells or not cells[0].isdigit():
            continue
        day = int(cells[0])
        if day < 1 or day > 31 or len(cells) < 18:
            continue
        def num(s):
            try:
                return float(s)
            except ValueError:
                return None
        out[day] = {"snowfall": num(cells[16]), "depth": num(cells[17]),
                    "precip": num(cells[1]), "tavg": num(cells[4])}
    return out


def jma_station_year(station, year):
    url = ("https://www.data.jma.go.jp/stats/etrn/view/daily_a1.php?"
           f"prec_no={station['prec_no']}&block_no={station['block_no']}"
           f"&year={year}&month=1&day=&view=p1")
    return parse_jma_jan(http_get_text(url))


def build_climatology(force=False):
    if CLIMATO.exists() and not force:
        return json.loads(CLIMATO.read_text())
    cache = json.loads(JMA_CACHE.read_text()) if JMA_CACHE.exists() else {}
    # JSON turns the integer day keys into strings; normalise back
    cache = {k: {int(day): v for day, v in days.items()} for k, days in cache.items()}
    jobs = []
    for r in RESORTS:
        st = r["jma"]
        for y in CLIMATO_YEARS:
            key = f"{st['prec_no']}_{st['block_no']}_{y}"
            if key not in cache:
                jobs.append((key, st, y))
    if jobs:
        print(f"fetching JMA daily data for {len(jobs)} station-years ...", file=sys.stderr)
        def work(job):
            key, st, y = job
            try:
                return key, jma_station_year(st, y)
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
            days = cache.get(f"{st['prec_no']}_{st['block_no']}_{y}", {})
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
        out[r["id"]] = {
            "station": st["name"],
            "elev": st["elev"],
            "years": n,
            "first_year": CLIMATO_YEARS[0],
            "last_year": CLIMATO_YEARS[-1],
            "stats": dist_stats(s),
            "p_ge_10": round(100.0 * sum(1 for v in s if v >= 10) / n),
            "p_ge_20": round(100.0 * sum(1 for v in s if v >= 20) / n),
            "daily19": dist_stats(d19s),
            "daily20": dist_stats(d20s),
            "depth_median": round(pct(sorted(deeps), 50), 1) if deeps else None,
        }
    CLIMATO.write_text(json.dumps(out, indent=1))
    return out


# ---------------------------------------------------------------- report

def needle_svg(p, accent, width=250, height=190):
    """Semicircular probability needle: 0% left, 50% top, 100% right."""
    cx, cy, r = width / 2, 122, 86

    def pt(prob, radius):
        theta = math.radians(180.0 - 1.8 * max(0.0, min(100.0, prob)))
        return cx + radius * math.cos(theta), cy - radius * math.sin(theta)

    left = pt(0, r)
    right = pt(100, r)
    val = pt(p, r)
    big_arc = 1 if p > 50 else 0

    def fmt(x, y):
        return f"{x:.1f} {y:.1f}"

    parts = [f'<svg viewBox="0 0 {width} {height}" width="100%" height="{height}" '
             f'xmlns="http://www.w3.org/2000/svg" role="img" aria-label="{p}% chance of a good ski day">']
    # base arc + ticks
    parts.append(f'<path d="M {fmt(*left)} A {r} {r} 0 0 1 {fmt(*right)}" fill="none" '
                 f'stroke="#e2e8f0" stroke-width="12" stroke-linecap="round"/>')
    for tp in (25, 50, 75):
        x1, y1 = pt(tp, r - 8)
        x2, y2 = pt(tp, r + 6)
        parts.append(f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
                     f'stroke="#cbd5e1" stroke-width="1.5"/>')
    for tp, anchor in ((0, "start"), (50, "middle"), (100, "end")):
        lx, ly = pt(tp, r + 16)
        parts.append(f'<text x="{lx:.1f}" y="{ly + 4:.1f}" font-size="10" fill="#94a3b8" '
                     f'text-anchor="{anchor}">{tp}</text>')
    # value arc
    if p >= 0.5:
        parts.append(f'<path d="M {fmt(*left)} A {r} {r} 0 {big_arc} 1 {fmt(*val)}" fill="none" '
                     f'stroke="{accent}" stroke-width="12" stroke-linecap="round"/>')
    # needle
    tip_x, tip_y = pt(p, r - 12)
    tail_x, tail_y = pt(p, -12)
    parts.append(f'<line x1="{tail_x:.1f}" y1="{tail_y:.1f}" x2="{tip_x:.1f}" y2="{tip_y:.1f}" '
                 f'stroke="#0f172a" stroke-width="2.6" stroke-linecap="round"/>')
    parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="5.5" fill="#0f172a"/>')
    parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="2" fill="#fff"/>')
    # value + verdict below the dial
    word = verdict_word(p)
    parts.append(f'<text x="{width / 2:.1f}" y="{cy + 44:.1f}" text-anchor="middle" '
                 f'font-size="34" font-weight="700" fill="#0f172a" '
                 f'style="font-variant-numeric: tabular-nums">{p}%</text>')
    parts.append(f'<text x="{width / 2:.1f}" y="{cy + 62:.1f}" text-anchor="middle" '
                 f'font-size="11.5" fill="#64748b">{word}</text>')
    parts.append("</svg>")
    return "".join(parts)


def verdict_word(p):
    if p >= 85:
        return "very likely"
    if p >= 65:
        return "likely"
    if p >= 40:
        return "coin flip"
    if p >= 20:
        return "possible"
    if p >= 8:
        return "outside chance"
    return "long shot"


def model_join_date(run, m):
    h = m.get("horizon_hours")
    if not h:
        return None
    target_end = dt.datetime.fromisoformat(SKI_DAYS[-1] + "T23:00:00")
    join_dt = target_end - dt.timedelta(hours=h)
    if join_dt.time() != dt.time(0, 0):
        join_dt = dt.datetime.combine(join_dt.date() + dt.timedelta(days=1), dt.time(0, 0))
    return join_dt.date()


def build_report():
    hist = load_history()
    clim = build_climatology()
    run = hist[-1] if hist else None

    css = """
    :root { color-scheme: light; }
    * { box-sizing: border-box; }
    body { margin: 0; font: 15px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
           color: #0f172a; background: #f8fafc; }
    .wrap { max-width: 1040px; margin: 0 auto; padding: 34px 20px 60px; }
    h1 { font-size: 30px; letter-spacing: -0.02em; margin: 0 0 4px; }
    h2 { font-size: 17px; margin: 34px 0 10px; }
    h3 { font-size: 14px; margin: 0 0 12px; font-weight: 600; }
    .muted { color: #64748b; font-size: 12px; }
    .topline { display: flex; justify-content: space-between; gap: 12px; flex-wrap: wrap; align-items: baseline; }
    .banner { margin: 18px 0 26px; padding: 10px 14px; border: 1px solid #e2e8f0; border-radius: 10px;
              background: #fff; font-size: 12.5px; color: #475569; }
    .grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 16px; }
    @media (max-width: 860px) { .grid { grid-template-columns: 1fr; } }
    .card { background: #fff; border: 1px solid #e2e8f0; border-radius: 16px; padding: 18px 18px 14px;
            box-shadow: 0 1px 2px rgba(15,23,42,.04); }
    .cardhead { display: flex; justify-content: space-between; align-items: baseline; margin-bottom: 6px; }
    .resort { font-size: 20px; font-weight: 650; letter-spacing: -0.01em; }
    .pill { display: inline-block; font-size: 11px; padding: 1px 8px; border-radius: 999px;
            background: #f1f5f9; color: #475569; }
    .needles { display: grid; grid-template-columns: 1fr 1fr; gap: 6px; }
    .day { text-align: center; }
    .daylabel { font-size: 11px; letter-spacing: .08em; text-transform: uppercase; color: #64748b;
                font-weight: 600; margin-bottom: -4px; }
    .daydetail { font-size: 11px; color: #64748b; margin-top: -4px; white-space: nowrap; }
    .either { margin-top: 10px; padding-top: 10px; border-top: 1px solid #eef2f7; font-size: 12.5px;
              display: flex; justify-content: space-between; align-items: center; }
    .either b { font-size: 15px; }
    .eitherbar { height: 6px; background: #e2e8f0; border-radius: 3px; overflow: hidden; margin-top: 6px; }
    .eitherbar > i { display: block; height: 100%; border-radius: 3px; }
    details { margin-top: 30px; background: #fff; border: 1px solid #e2e8f0; border-radius: 12px; padding: 14px 18px; }
    summary { cursor: pointer; font-weight: 600; font-size: 13.5px; color: #334155; }
    details table { margin-top: 10px; }
    table { border-collapse: collapse; width: 100%; font-size: 12px; }
    th, td { text-align: right; padding: 4px 6px; border-bottom: 1px solid #eef2f7; }
    th { color: #64748b; font-weight: 500; }
    th:first-child, td:first-child { text-align: left; white-space: nowrap; }
    .note { padding: 10px 14px; border: 1px solid #e2e8f0; border-radius: 10px; background: #fff;
            font-size: 12.5px; color: #475569; margin-top: 16px; }
    """

    parts = [f"<!doctype html><html><head><meta charset='utf-8'><title>Good ski day? — Jan 19–20, 2027</title>"
             f"<meta name='viewport' content='width=device-width, initial-scale=1'><style>{css}</style></head><body><div class='wrap'>"]

    parts.append("<h1>Will it be a good ski day?</h1>")
    if run:
        parts.append(f"<div class='topline'><div class='muted'>Tue Jan 19 &amp; Wed Jan 20, 2027 · "
                     f"Furano · Rusutsu · Kiroro · updated {run['run_at_jst']}</div></div>")
    else:
        parts.append("<div class='muted'>No runs yet.</div>")

    if not run:
        parts.append("<div class='note'>Run <code>python3 snowcast.py update</code> to fetch a forecast.</div></div></body></html>")
        html = "".join(parts)
        REPORT.write_text(html)
        INDEX.write_text(html)
        return

    # model coverage banner
    any_rr = next(iter(run["resorts"].values()))
    meta = any_rr.get("models", {})
    reach = []
    in_range = [m for m in meta.values() if m.get("in_range")]
    for m in meta.values():
        if m.get("in_range"):
            reach.append(f"{m['label']} ✓")
        else:
            jd = model_join_date(run, m)
            reach.append(f"{m['label']} from ~{jd.strftime('%b %-d')}" if jd else f"{m['label']} ?")
    if len(in_range) == 1 and in_range[0].get("label") == "GEM":
        cover_note = ("<b>Heads up:</b> right now only the long-range GEM ensemble (25-day) reaches these dates — "
                      "a rough prior, not a real forecast. ")
    else:
        cover_note = ""
    parts.append(f"<div class='banner'>{cover_note}Ensemble coverage: {' · '.join(reach)}. "
                 f"A <i>good ski day</i> = ≥{FRESH_THRESHOLD_CM:.0f} cm fresh in the 24 h to 9 a.m., "
                 f"mid-mountain morning temp ≤ {COLD_TEMP_C:.0f}°C, and summit wind ≤ {WIND_LIMIT_KMH:.0f} km/h.</div>")

    parts.append("<div class='grid'>")
    for r in RESORTS:
        rr = run["resorts"][r["id"]]
        ac = ACCENTS[r["id"]]
        parts.append("<div class='card'>")
        parts.append(f"<div class='cardhead'><div class='resort'>{r['name']}</div>"
                     f"<span class='pill'>mid {r['mid']} m</span></div>")
        parts.append("<div class='needles'>")
        for day in SKI_DAYS:
            p = rr["days"].get(day, {}).get("pooled")
            parts.append("<div class='day'>")
            parts.append(f"<div class='daylabel'>{day_label(day)}</div>")
            if p:
                parts.append(needle_svg(p["p_good"], ac))
                parts.append(f"<div class='daydetail'>{p['median_fresh']:.0f} cm · {p['median_temp']:.0f}°C · {p['median_wind']:.0f} km/h</div>")
            else:
                parts.append("<div class='daydetail' style='padding:60px 0'>out of range</div>")
            parts.append("</div>")
        parts.append("</div>")  # needles

        e = rr.get("either_day", {}).get("p")
        if e is not None:
            parts.append(f"<div class='either'><span>At least one good day</span><b>{e}%</b></div>"
                         f"<div class='eitherbar'><i style='width:{e}%;background:{ac}'></i></div>")
        n = next((d["pooled"]["n"] for d in rr["days"].values() if d.get("pooled")), 0)
        mods = ", ".join(m["label"] for m in rr["models"].values() if m.get("in_range"))
        parts.append(f"<div class='muted' style='margin-top:8px'>{n} ensemble members · {mods or '—'}</div>")
        parts.append("</div>")  # card
    parts.append("</div>")  # grid

    # details
    parts.append("<details><summary>What's behind the needle</summary>")
    parts.append(f"<div class='note' style='margin-top:10px'>For each ensemble member (a perturbed forecast run), a ski day is "
                 f"<b>good</b> when all of these hold:<br>"
                 f"• ≥{FRESH_THRESHOLD_CM:.0f} cm fresh snow in the 24 h ending 09:00 JST at mid-mountain<br>"
                 f"• morning temperature at mid-mountain ≤ {COLD_TEMP_C:.0f}&nbsp;°C (dry snow, no wet/rain)<br>"
                 f"• daytime (09–16) max temperature at mid-mountain &lt; +{RAIN_TEMP_C:.0f}&nbsp;°C<br>"
                 f"• daytime (09–16) max 10 m wind at the summit ≤ {WIND_LIMIT_KMH:.0f} km/h (lifts running, snow not scoured)<br>"
                 f"The needle is the fraction of members that meet all four. Median line under each needle is the "
                 f"middle member's fresh snow, 9 a.m. temperature, and summit wind. "
                 f"<b>Forecast skill caveat:</b> day-specific skill fades past ~10 days; treat anything more than a week out as a trend.</div>")

    # per-model table
    parts.append("<h2>By model</h2>")
    for r in RESORTS:
        rr = run["resorts"][r["id"]]
        parts.append(f"<h3>{r['name']}</h3>")
        parts.append("<table><tr><th>model</th><th>members</th>"
                     "<th>Jan 19 fresh (med)</th><th>Jan 19 good</th>"
                     "<th>Jan 20 fresh (med)</th><th>Jan 20 good</th></tr>")
        for mid_, meta_m in rr["models"].items():
            d1 = rr["days"][SKI_DAYS[0]]["models"].get(mid_, {})
            d2 = rr["days"][SKI_DAYS[1]]["models"].get(mid_, {})
            if not d1.get("n") and not d2.get("n"):
                jd = model_join_date(run, meta_m)
                jtxt = f"joins ~{jd.strftime('%b %-d')}" if jd else "out of range"
                parts.append(f"<tr><td>{meta_m['label']}</td><td colspan='5' class='muted'>{jtxt}</td></tr>")
            else:
                def cell(d):
                    if d.get("n"):
                        return f"{d['median_fresh']:.0f} cm", f"{d['p_good']}%"
                    return "–", "–"
                f1, g1 = cell(d1)
                f2, g2 = cell(d2)
                nm = d1.get("n") or d2.get("n")
                parts.append(f"<tr><td>{meta_m['label']}</td><td>{nm}</td><td>{f1}</td><td>{g1}</td>"
                             f"<td>{f2}</td><td>{g2}</td></tr>")
        parts.append("</table>")

    # breakdown table (pooled)
    parts.append("<h2>Condition breakdown (pooled)</h2>")
    parts.append("<table><tr><th>resort / day</th><th>good day</th><th>≥10 cm fresh</th>"
                 "<th>cold ≤-4°C</th><th>calm ≤50 km/h</th><th>no rain</th>"
                 "<th>median fresh</th><th>P10–P90 fresh</th></tr>")
    for r in RESORTS:
        rr = run["resorts"][r["id"]]
        for day in SKI_DAYS:
            p = rr["days"].get(day, {}).get("pooled")
            if not p:
                parts.append(f"<tr><td>{r['name']} · {day_label(day)}</td><td colspan='7' class='muted'>out of range</td></tr>")
                continue
            parts.append(f"<tr><td>{r['name']} · {day_label(day)}</td><td>{p['p_good']}%</td>"
                         f"<td>{p['p_snow10']}%</td><td>{p['p_cold']}%</td><td>{p['p_calm']}%</td>"
                         f"<td>{p['p_no_rain']}%</td><td>{p['median_fresh']:.0f} cm</td>"
                         f"<td>{p['p10_fresh']:.0f}–{p['p90_fresh']:.0f} cm</td></tr>")
    parts.append("</table>")

    # climatology line
    parts.append("<h2>Climatology context</h2><div class='muted'>JMA valley stations (well below the slopes), 1991–2025:</div>")
    parts.append("<table><tr><th>resort (station)</th><th>elev</th><th>Jan 19 avg</th><th>Jan 20 avg</th>"
                 "<th>2-day avg</th><th>years ≥10 cm (2-day)</th></tr>")
    for r in RESORTS:
        c = clim.get(r["id"])
        if not c or not c.get("stats"):
            continue
        s = c["stats"]
        parts.append(f"<tr><td>{r['name']} ({c['station']})</td><td>{c['elev']} m</td>"
                     f"<td>{c['daily19']['mean']:.0f} cm</td><td>{c['daily20']['mean']:.0f} cm</td>"
                     f"<td>{s['mean']:.0f} cm</td><td>{c['p_ge_10']}%</td></tr>")
    parts.append("</table>")

    # history
    parts.append("<h2>Run history</h2><div class='muted'>Good-day chance from each run — watch it settle as Jan 19–20 gets closer.</div>")
    parts.append("<table><tr><th>run (JST)</th><th>lead</th>" +
                 "".join(f"<th>{r['name']} · {day_label(d)}</th>" for r in RESORTS for d in SKI_DAYS) +
                 "<th>either day</th></tr>")
    for run_i in hist:
        lead = (dt.date.fromisoformat(SKI_DAYS[0]) -
                dt.datetime.strptime(run_i["run_at_jst"], "%Y-%m-%d %H:%M JST").date()).days
        parts.append(f"<tr><td>{run_i['run_at_jst']}</td><td>{lead}d</td>")
        for r in RESORTS:
            rr = run_i["resorts"].get(r["id"], {})
            for d in SKI_DAYS:
                p = rr.get("days", {}).get(d, {}).get("pooled")
                parts.append(f"<td>{p['p_good']}%</td>" if p else "<td>–</td>")
        vals = []
        for r in RESORTS:
            e = run_i["resorts"].get(r["id"], {}).get("either_day", {}).get("p")
            vals.append(f"{r['name'].lower()} {e}%" if e is not None else f"{r['name'].lower()} –")
        parts.append(f"<td class='muted'>{' · '.join(vals)}</td></tr>")
    parts.append("</table>")

    parts.append("<div class='muted' style='margin-top:24px'>Data: Open-Meteo ensemble API (ECMWF IFS/AIFS, NCEP GFS, DWD ICON, CMC GEM); "
                 "climatology: Japan Meteorological Agency AMeDAS daily records. Generated by snowcast.py.</div>")
    parts.append("</details></div></body></html>")

    html = "".join(parts)
    REPORT.write_text(html)
    INDEX.write_text(html)


# ---------------------------------------------------------------- cli

def main():
    ap = argparse.ArgumentParser(description="Good-ski-day probability for Furano / Rusutsu / Kiroro")
    ap.add_argument("cmd", choices=["update", "report", "climatology", "history"], nargs="?", default="update")
    ap.add_argument("--force-climatology", action="store_true")
    args = ap.parse_args()
    if args.cmd == "update":
        cmd_update()
    elif args.cmd == "report":
        cmd_report()
    elif args.cmd == "climatology":
        out = build_climatology(force=args.force_climatology)
        for rid, c in out.items():
            s = c["stats"]
            print(f"{rid}: {c['years']} yrs  mean {s['mean']}  median {s['median']}  P(≥10cm/2d) {c['p_ge_10']}%")
    elif args.cmd == "history":
        cmd_history()


if __name__ == "__main__":
    main()
