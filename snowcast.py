#!/usr/bin/env python3
"""
snowcast — probabilistic snowfall forecast for a target window, updated daily.

Pulls multi-model ensemble forecasts from Open-Meteo (ECMWF IFS / AIFS, GFS,
ICON, GEM) for Furano, Rusutsu and Kiroro, and computes the distribution of
total fresh snow over the target days (Jan 19-20, 2027, JST). Each run appends a
snapshot to data/history.jsonl, builds a JMA station climatology baseline, and
regenerates report.html.

Usage:
    python3 snowcast.py update       # fetch ensembles, append history, rebuild report
    python3 snowcast.py report       # reprint latest summary + rebuild report from history
    python3 snowcast.py climatology  # (re)build the JMA baseline only
    python3 snowcast.py history      # print run-over-run convergence table
"""

import argparse
import concurrent.futures
import datetime as dt
import json
import math
import re
import statistics
import sys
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
INDEX = ROOT / "index.html"  # copy of report for GitHub Pages / static hosts

# ---------------------------------------------------------------- config

TARGET_START = "2027-01-19"
TARGET_END = "2027-01-20"
TARGET_DAYS = [TARGET_START, TARGET_END]
THRESHOLDS = [1, 5, 10, 15, 20, 30]  # cm over the two-day window
POWDER_DAY_CM = 15

RESORTS = [
    {
        "id": "furano",
        "name": "Furano",
        "lat": 43.34,
        "lon": 142.36,
        "base": 245,
        "top": 1074,
        # nearest JMA AMeDAS with a long snowfall record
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
    _r["elevations"] = {"mid": _r["mid"], "top": _r["top"]}

MODELS = [
    {"id": "ecmwf_ifs025", "label": "ECMWF IFS", "suffix": "ecmwf_ifs025_ensemble"},
    {"id": "ecmwf_aifs025", "label": "ECMWF AIFS", "suffix": "ecmwf_aifs025_ensemble"},
    {"id": "gfs025", "label": "GFS", "suffix": "ncep_gefs025"},
    {"id": "icon_global", "label": "ICON", "suffix": "icon_global_eps"},
    {"id": "gem_global", "label": "GEM", "suffix": "gem_global_ensemble"},
]

CLIMATO_YEARS = list(range(1991, 2026))


# ---------------------------------------------------------------- helpers

def http_get_json(url, timeout=120, tries=3):
    last = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "snowcast/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            last = e
    raise RuntimeError(f"GET failed: {url}: {last}")


def http_get_text(url, timeout=60, tries=3):
    last = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            last = e
    raise RuntimeError(f"GET failed: {url}: {last}")


def pct(sorted_vals, p):
    """Linear-interpolation percentile on an already-sorted list."""
    n = len(sorted_vals)
    if n == 0:
        return None
    if n == 1:
        return sorted_vals[0]
    k = (n - 1) * p / 100.0
    f = int(math.floor(k))
    c = min(f + 1, n - 1)
    return sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f)


def dist_stats(vals):
    vals = [float(v) for v in vals if v is not None]
    if not vals:
        return None
    s = sorted(vals)
    n = len(s)
    out = {
        "n": n,
        "mean": round(sum(s) / n, 1),
        "median": round(pct(s, 50), 1),
        "p10": round(pct(s, 10), 1),
        "p25": round(pct(s, 25), 1),
        "p75": round(pct(s, 75), 1),
        "p90": round(pct(s, 90), 1),
        "max": round(s[-1], 1),
        "p_ge": {str(t): round(100.0 * sum(1 for v in s if v >= t) / n) for t in THRESHOLDS},
    }
    return out


def model_keys(hourly, model):
    suffix = model["suffix"]
    ctrl = f"snowfall_{suffix}"
    if ctrl not in hourly:
        return None, []
    members = sorted(
        k for k in hourly
        if k.startswith("snowfall_member") and k.endswith("_" + suffix)
    )
    return ctrl, members


def fetch_ensemble(resort, elevation):
    params = {
        "latitude": resort["lat"],
        "longitude": resort["lon"],
        "elevation": elevation,
        "hourly": "snowfall",
        "models": ",".join(m["id"] for m in MODELS),
        "forecast_days": 25,
        "timezone": "Asia/Tokyo",
    }
    url = "https://ensemble-api.open-meteo.com/v1/ensemble?" + urllib.parse.urlencode(params)
    return http_get_json(url)


def summarise_ensemble(d):
    """Turn one Open-Meteo ensemble response into per-model / pooled stats."""
    hourly = d["hourly"]
    times = hourly["time"]
    day_idx = {day: [i for i, t in enumerate(times) if t[:10] == day] for day in TARGET_DAYS}

    models_out = {}
    pooled_48h = []
    pooled_daily = []
    horizons = {}

    for model in MODELS:
        ctrl, members = model_keys(hourly, model)
        if ctrl is None:
            continue
        keys = [ctrl] + members
        # horizon: last timestamp with any valid value among this model's members
        last_valid = None
        for i in range(len(times) - 1, -1, -1):
            if any(hourly[k][i] is not None for k in keys):
                last_valid = times[i]
                break
        horizons[model["id"]] = last_valid
        horizon_hours = None
        if last_valid:
            start = dt.datetime.fromisoformat(times[0])
            end = dt.datetime.fromisoformat(last_valid)
            horizon_hours = int((end - start).total_seconds() // 3600)

        totals_48h, daily_max, valid_days = [], [], []
        for k in keys:
            arr = hourly[k]
            vals = []
            for day in TARGET_DAYS:
                idxs = day_idx[day]
                if len(idxs) != 24 or any(arr[i] is None for i in idxs):
                    vals = None
                    break
                vals.append(sum(float(arr[i]) for i in idxs))
            if vals is None:
                continue
            totals_48h.append(sum(vals))
            daily_max.append(max(vals))
            valid_days.append(vals)

        if not totals_48h:
            models_out[model["id"]] = {"label": model["label"], "in_range": False,
                                        "horizon": last_valid, "horizon_hours": horizon_hours, "n": 0}
            continue

        st = dist_stats(totals_48h)
        st.update({
            "label": model["label"],
            "in_range": True,
            "horizon": last_valid,
            "horizon_hours": horizon_hours,
            "p_powder_day": round(100.0 * sum(1 for v in daily_max if v >= POWDER_DAY_CM) / len(daily_max)),
        })
        models_out[model["id"]] = st
        pooled_48h.extend(totals_48h)
        pooled_daily.extend(daily_max)

    pooled = dist_stats(pooled_48h)
    if pooled is not None:
        pooled["p_powder_day"] = round(
            100.0 * sum(1 for v in pooled_daily if v >= POWDER_DAY_CM) / len(pooled_daily)
        )
        pooled["models_in_range"] = [k for k, v in models_out.items() if v.get("in_range")]
    return {"pooled": pooled, "models": models_out, "horizons": horizons}


def fetch_resort(resort):
    out = {"levels": {}}
    for level, elev in resort["elevations"].items():
        d = fetch_ensemble(resort, elev)
        out["levels"][level] = summarise_ensemble(d)
        out["levels"][level]["elevation"] = elev
    return out


def now_jst():
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).strftime("%Y-%m-%d %H:%M JST")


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
    html = http_get_text(url)
    return parse_jma_jan(html)


def build_climatology(force=False):
    if CLIMATO.exists() and not force:
        return json.loads(CLIMATO.read_text())

    cache = json.loads(JMA_CACHE.read_text()) if JMA_CACHE.exists() else {}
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
            "stats": dist_stats(sums),
            "p_ge": {str(t): round(100.0 * sum(1 for v in s if v >= t) / n) for t in THRESHOLDS},
            "p_powder_day": round(100.0 * sum(1 for a, b in zip(d19s, d20s) if max(a, b) >= POWDER_DAY_CM) / n),
            "daily19": dist_stats(d19s),
            "daily20": dist_stats(d20s),
            "depth_median": round(pct(sorted(deeps), 50), 1) if deeps else None,
            "values": [round(v, 1) for v in sums],
        }
    CLIMATO.write_text(json.dumps(out, indent=1))
    return out


# ---------------------------------------------------------------- run / history

def load_history():
    if not HISTORY.exists():
        return []
    out = []
    for line in HISTORY.read_text().splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return out


def cmd_update():
    print(f"snowcast: fetching ensembles for {TARGET_START}..{TARGET_END} ...", file=sys.stderr)
    run = {
        "run_at_jst": now_jst(),
        "generated_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "target_days": TARGET_DAYS,
        "resorts": {},
    }
    for r in RESORTS:
        print(f"  {r['name']} ...", file=sys.stderr)
        run["resorts"][r["id"]] = fetch_resort(r)

    with HISTORY.open("a") as f:
        f.write(json.dumps(run) + "\n")
    build_climatology()
    build_report()
    print_summary(run)


def latest_run():
    hist = load_history()
    return hist[-1] if hist else None


def print_summary(run):
    print(f"\nRun {run['run_at_jst']}  |  target {run['target_days'][0]} – {run['target_days'][-1]} JST")
    for r in RESORTS:
        rr = run["resorts"][r["id"]]
        mid = rr["levels"]["mid"]
        p = mid["pooled"]
        if not p:
            print(f"\n{r['name']}: no ensemble members reach the target window yet")
            continue
        models = ", ".join(f"{m['label']}({m['n']})" for m in mid["models"].values() if m.get("in_range"))
        print(f"\n{r['name']} (mid {r['mid']} m)  n={p['n']} members: {models}")
        print(f"  48h snowfall: median {p['median']:.0f} cm (P10–P90 {p['p10']:.0f}–{p['p90']:.0f}), max {p['max']:.0f}")
        print("  " + "  ".join(f"P(≥{t})={p['p_ge'][str(t)]}%" for t in [5, 10, 20, 30]))
        print(f"  powder-day chance (≥15 cm in a day): {p['p_powder_day']}%")
        for mid_ in mid["models"].values():
            if mid_.get("in_range"):
                print(f"    {mid_['label']:<12} n={mid_['n']:<3} med {mid_['median']:<5} "
                      f"P10–P90 {mid_['p10']:.0f}–{mid_['p90']:.0f}  P≥10 {mid_['p_ge']['10']}%")
            else:
                print(f"    {mid_['label']:<12} out of range (last {mid_['horizon']})")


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
    for r in RESORTS:
        print(f"\n{r['name']} — mid-mountain, 48h total")
        print(f"  {'run (JST)':<22} {'lead':>5} {'n':>4} {'median':>7} {'p10':>5} {'p90':>5} {'P≥10':>5}")
        for run in hist:
            rr = run["resorts"].get(r["id"], {}).get("levels", {}).get("mid", {})
            p = rr.get("pooled")
            if not p:
                continue
            run_day = dt.datetime.strptime(run["run_at_jst"], "%Y-%m-%d %H:%M JST").date()
            lead = (dt.date.fromisoformat(TARGET_START) - run_day).days
            print(f"  {run['run_at_jst']:<22} {lead:>4}d {p['n']:>4} {p['median']:>7.0f} "
                  f"{p['p10']:>5.0f} {p['p90']:>5.0f} {p['p_ge']['10']:>4}%")


# ---------------------------------------------------------------- html report

def svg_histogram(values, title, accent="#2563eb", width=560, height=150):
    """Simple SVG histogram of member 48h totals (bins of 5 cm)."""
    if not values:
        return ""
    vmax = max(values)
    bin_w = 5
    nbins = max(6, int(math.ceil(max(vmax, 30) / bin_w)))
    bins = [0] * nbins
    for v in values:
        i = min(nbins - 1, int(v // bin_w))
        bins[i] += 1
    top = max(bins) or 1
    pad_l, pad_b, pad_t = 26, 22, 8
    plot_w = width - pad_l - 8
    plot_h = height - pad_b - pad_t
    bw = plot_w / nbins
    parts = [f'<svg viewBox="0 0 {width} {height}" width="100%" height="{height}" '
             f'xmlns="http://www.w3.org/2000/svg" role="img" aria-label="{title}">']
    parts.append(f'<text x="0" y="12" font-size="11" fill="#64748b">{title}</text>')
    for i, c in enumerate(bins):
        h = plot_h * c / top
        x = pad_l + i * bw
        y = pad_t + plot_h - h
        parts.append(f'<rect x="{x + 1:.1f}" y="{y:.1f}" width="{bw - 2:.1f}" height="{h:.1f}" '
                     f'fill="{accent}" opacity="0.85"/>')
    # x ticks every 10 cm
    for v in range(0, nbins * bin_w + 1, 10):
        i = v / bin_w
        x = pad_l + i * bw
        parts.append(f'<line x1="{x:.1f}" y1="{pad_t + plot_h}" x2="{x:.1f}" y2="{pad_t + plot_h + 4}" '
                     f'stroke="#94a3b8" stroke-width="1"/>')
        parts.append(f'<text x="{x:.1f}" y="{height - 6}" font-size="10" fill="#64748b" '
                     f'text-anchor="middle">{v}</text>')
    parts.append(f'<text x="{width - 4}" y="{height - 6}" font-size="10" fill="#64748b" '
                 f'text-anchor="end">cm fresh snow (48h)</text>')
    parts.append(f'<text x="{pad_l - 4}" y="{pad_t + 8}" font-size="10" fill="#64748b" '
                 f'text-anchor="end">{top}</text>')
    parts.append('</svg>')
    return "".join(parts)


def svg_convergence(hist, resort_id, accent="#2563eb", width=560, height=170):
    """Median line with P10–P90 band per run date, one panel per resort."""
    rows = []
    seen = {}
    for run in hist:
        rr = run["resorts"].get(resort_id, {}).get("levels", {}).get("mid", {})
        p = rr.get("pooled")
        if not p:
            continue
        day = run["run_at_jst"][:10]
        seen[day] = (day, p)  # last run of the day wins
    rows = [seen[k] for k in sorted(seen)]
    if not rows:
        return f'<div class="muted">No ensemble runs in range yet for {resort_id}.</div>'

    pad_l, pad_r, pad_t, pad_b = 34, 12, 12, 24
    plot_w, plot_h = width - pad_l - pad_r, height - pad_t - pad_b
    ymax = max(max(p["p90"], p["median"]) for _, p in rows)
    ymax = max(10, math.ceil(ymax / 10) * 10)
    n = len(rows)

    def x_of(i):
        if n == 1:
            return pad_l + plot_w / 2
        return pad_l + plot_w * i / (n - 1)

    def y_of(v):
        return pad_t + plot_h * (1 - v / ymax)

    parts = [f'<svg viewBox="0 0 {width} {height}" width="100%" height="{height}" '
             f'xmlns="http://www.w3.org/2000/svg">']
    # gridlines
    step = 10 if ymax <= 60 else 20
    for v in range(0, ymax + 1, step):
        y = y_of(v)
        parts.append(f'<line x1="{pad_l}" y1="{y:.1f}" x2="{width - pad_r}" y2="{y:.1f}" '
                     f'stroke="#e2e8f0" stroke-width="1"/>')
        parts.append(f'<text x="{pad_l - 4}" y="{y + 3:.1f}" font-size="10" fill="#64748b" '
                     f'text-anchor="end">{v}</text>')
    # band
    pts_top = " ".join(f"{x_of(i):.1f},{y_of(p['p90']):.1f}" for i, (_, p) in enumerate(rows))
    pts_bot = " ".join(f"{x_of(i):.1f},{y_of(p['p10']):.1f}" for i, (_, p) in enumerate(rows[::-1]))
    if n >= 2:
        parts.append(f'<polygon points="{pts_top} {pts_bot}" fill="{accent}" opacity="0.16"/>')
    # median line
    if n >= 2:
        pts = " ".join(f"{x_of(i):.1f},{y_of(p['median']):.1f}" for i, (_, p) in enumerate(rows))
        parts.append(f'<polyline points="{pts}" fill="none" stroke="{accent}" stroke-width="2"/>')
    # points
    for i, (day, p) in enumerate(rows):
        x = x_of(i)
        parts.append(f'<circle cx="{x:.1f}" cy="{y_of(p["median"]):.1f}" r="3" fill="{accent}"/>')
        parts.append(f'<line x1="{x:.1f}" y1="{y_of(p["p10"]):.1f}" x2="{x:.1f}" y2="{y_of(p["p90"]):.1f}" '
                     f'stroke="{accent}" stroke-width="1" opacity="0.7"/>')
    # x labels (first, middle, last)
    idxs = sorted(set([0, n - 1] + ([n // 2] if n > 2 else [])))
    for i in idxs:
        label = rows[i][0][5:]
        parts.append(f'<text x="{x_of(i):.1f}" y="{height - 6}" font-size="10" fill="#64748b" '
                     f'text-anchor="middle">{label}</text>')
    parts.append('</svg>')
    return "".join(parts)


def model_join_date(run, m):
    """Approximate date this model's ensemble first covers the full target window."""
    h = m.get("horizon_hours")
    if h is None and m.get("horizon"):
        start = dt.datetime.strptime(run["run_at_jst"][:10] + " 00:00", "%Y-%m-%d %H:%M")
        end = dt.datetime.fromisoformat(m["horizon"])
        h = int((end - start).total_seconds() // 3600)
    if not h:
        return None
    target_end = dt.datetime.fromisoformat(TARGET_END + "T23:00:00")
    join_dt = target_end - dt.timedelta(hours=h)
    # a run at 09:00 JST starts its forecast at 00:00 that day, so round up
    if join_dt.time() != dt.time(0, 0):
        join_dt = dt.datetime.combine(join_dt.date() + dt.timedelta(days=1), dt.time(0, 0))
    return join_dt.date()


def build_report():
    hist = load_history()
    clim = build_climatology() if (CLIMATO.exists() or True) else {}
    run = hist[-1] if hist else None

    accents = {"furano": "#2563eb", "rusutsu": "#0d9488", "kiroro": "#7c3aed"}

    css = """
    :root { color-scheme: light; }
    * { box-sizing: border-box; }
    body { margin: 0; font: 14px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
           color: #0f172a; background: #f8fafc; }
    .wrap { max-width: 1080px; margin: 0 auto; padding: 28px 20px 60px; }
    h1 { font-size: 24px; margin: 0 0 4px; }
    h2 { font-size: 18px; margin: 36px 0 8px; }
    h3 { font-size: 15px; margin: 0 0 10px; }
    .muted { color: #64748b; font-size: 12px; }
    .topline { display: flex; gap: 12px; flex-wrap: wrap; justify-content: space-between; align-items: baseline; }
    .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 16px; }
    .card { background: #fff; border: 1px solid #e2e8f0; border-radius: 12px; padding: 16px 18px;
            box-shadow: 0 1px 2px rgba(15,23,42,.04); }
    .big { font-size: 30px; font-weight: 650; letter-spacing: -0.02em; }
    .big small { font-size: 13px; font-weight: 500; color: #64748b; }
    .sub { color: #475569; font-size: 12px; margin-top: 2px; }
    .probs { display: flex; gap: 8px; margin: 12px 0 4px; }
    .prob { flex: 1; background: #f1f5f9; border-radius: 8px; padding: 8px 6px; text-align: center; }
    .prob .v { font-size: 18px; font-weight: 650; }
    .prob .k { font-size: 10px; color: #64748b; text-transform: uppercase; letter-spacing: .04em; }
    .bar { height: 8px; background: #e2e8f0; border-radius: 4px; overflow: hidden; margin-top: 4px; }
    .bar > i { display: block; height: 100%; border-radius: 4px; }
    table { border-collapse: collapse; width: 100%; font-size: 12px; }
    th, td { text-align: right; padding: 4px 6px; border-bottom: 1px solid #eef2f7; }
    th { color: #64748b; font-weight: 500; }
    th:first-child, td:first-child { text-align: left; white-space: nowrap; }
    td[colspan] { white-space: normal !important; }
    .pill { display: inline-block; font-size: 11px; padding: 1px 7px; border-radius: 999px; background: #e2e8f0; color: #334155; }
    .clim { margin-top: 12px; padding-top: 10px; border-top: 1px dashed #e2e8f0; font-size: 12px; color: #475569; }
    .note { background: #fffbeb; border: 1px solid #fde68a; border-radius: 10px; padding: 12px 14px; font-size: 12.5px; color: #78350f; margin-top: 16px; }
    svg { display: block; margin-top: 8px; }
    """

    parts = [f"<!doctype html><html><head><meta charset='utf-8'><title>Snowcast — Jan 19–20, 2027</title>"
             f"<meta name='viewport' content='width=device-width, initial-scale=1'><style>{css}</style></head><body><div class='wrap'>"]
    parts.append("<h1>Snowcast — Furano · Rusutsu · Kiroro</h1>")
    parts.append(f"<div class='muted'>Target window: <b>{TARGET_START} 00:00 – {TARGET_END} 23:59 JST</b> (48 h fresh snow) · "
                 f"last run: {run['run_at_jst'] if run else '—'}</div>")

    if not run:
        parts.append("<p class='note'>No runs recorded yet. Run <code>python3 snowcast.py update</code>.</p></div></body></html>")
        html = "".join(parts)
        REPORT.write_text(html)
        INDEX.write_text(html)
        return

    # horizon banner
    any_models = run["resorts"][RESORTS[0]["id"]]["levels"]["mid"]["models"]
    reaches = []
    for mid_, m in any_models.items():
        if m.get("in_range"):
            reaches.append(f"{m['label']} ✓")
        else:
            jd = model_join_date(run, m)
            reaches.append(f"{m['label']} from ~{jd.strftime('%b %-d')}" if jd else f"{m['label']} ?")
    first_model = next((v for v in any_models.values() if v.get("in_range")), None)
    parts.append(f"<div class='note'><b>How to read this:</b> every model contributes an ensemble of members "
                 f"(perturbed forecast runs). The spread of member totals is the uncertainty; as the target gets closer, "
                 f"more members and finer models join and the distribution narrows. "
                 f"Ensemble coverage of Jan 19–20: {' · '.join(reaches)}. "
                 f"Only members that cover the full 48 h window are counted."
                 + (f" <b>Right now this is a single long-range (25-day) ensemble, so treat it as a rough prior, not a forecast.</b>"
                    if first_model and first_model['label'] == 'GEM' and len(any_models) and
                    sum(1 for v in any_models.values() if v.get('in_range')) == 1 else "")
                 + "</div>")

    parts.append("<h2>Probabilistic forecast</h2><div class='grid'>")
    for r in RESORTS:
        rr = run["resorts"][r["id"]]
        mid = rr["levels"].get("mid", {})
        p = mid.get("pooled")
        ac = accents[r["id"]]
        parts.append("<div class='card'>")
        parts.append(f"<h3>{r['name']} <span class='pill'>mid-mountain {r['mid']} m</span></h3>")
        if not p:
            parts.append("<div class='muted'>No ensemble members reach this window yet.</div>")
        else:
            parts.append(f"<div class='big'>{p['median']:.0f} cm <small>median · P10–P90 {p['p10']:.0f}–{p['p90']:.0f} cm · max {p['max']:.0f}</small></div>")
            nm = len(p['models_in_range'])
            parts.append(f"<div class='sub'>{p['n']} ensemble members · {nm} model{'s' if nm != 1 else ''} in range · "
                         f"P(≥1 cm) {p['p_ge']['1']}%</div>")
            parts.append("<div class='probs'>")
            for t in [5, 10, 20, 30]:
                pr = p["p_ge"][str(t)]
                parts.append(f"<div class='prob'><div class='v'>{pr}%</div><div class='k'>≥{t} cm</div>"
                             f"<div class='bar'><i style='width:{pr}%;background:{ac}'></i></div></div>")
            parts.append("</div>")
            parts.append(f"<div class='sub'>Powder-day chance (≥{POWDER_DAY_CM} cm in a single day): <b>{p['p_powder_day']}%</b> · "
                         f"mean {p['mean']:.0f} cm</div>")

            # per-model table
            parts.append("<table style='margin-top:10px'><tr><th>model</th><th>members</th><th>median</th>"
                         "<th>P10–P90</th><th>P≥10cm</th></tr>")
            for m in mid["models"].values():
                if m.get("in_range"):
                    parts.append(f"<tr><td>{m['label']}</td><td>{m['n']}</td><td>{m['median']:.0f}</td>"
                                 f"<td>{m['p10']:.0f}–{m['p90']:.0f}</td><td>{m['p_ge']['10']}%</td></tr>")
                else:
                    jd = model_join_date(run, m)
                    jtxt = f"joins ~{jd.strftime('%b %-d')}" if jd else "out of range"
                    parts.append(f"<tr><td>{m['label']}</td><td colspan='4' class='muted'>{jtxt} (ends {str(m['horizon'])[:10]})</td></tr>")
            parts.append("</table>")

        c = clim.get(r["id"])
        if c and c.get("stats"):
            s = c["stats"]
            parts.append(f"<div class='clim'><b>Climatology baseline</b> — JMA {c['station']} ({c['elev']} m valley), "
                         f"{c['years']} Januaries ({c['first_year']}–{c['last_year']}): "
                         f"mean {s['mean']:.0f} cm, median {s['median']:.0f} cm over these two days; "
                         f"P(≥10 cm) {c['p_ge']['10']}%, P(≥20 cm) {c['p_ge']['20']}%; "
                         f"powder-day {c['p_powder_day']}%. "
                         f"<span class='muted'>Valley gauge, so slopes typically get more.</span></div>")

        # histogram from current run isn't stored; placeholder for convergence chart
        parts.append("</div>")
    parts.append("</div>")

    # convergence section
    parts.append("<h2>Convergence over runs</h2>")
    parts.append("<div class='muted'>Each run is one daily snapshot. The line is the median; the shaded band is P10–P90. "
                 "A narrowing band = the forecast is settling.</div>")
    if len(hist) < 2:
        parts.append("<p class='note'>Only 1 run recorded so far — the convergence chart fills in as daily runs accumulate.</p>")
    parts.append("<div class='grid'>")
    for r in RESORTS:
        parts.append(f"<div class='card'><h3>{r['name']} <span class='pill'>mid-mountain</span></h3>")
        parts.append(svg_convergence(hist, r["id"], accent=accents[r["id"]]))
        parts.append("</div>")
    parts.append("</div>")

    # history table
    parts.append("<h2>Run history</h2><div class='card'>")
    for r in RESORTS:
        parts.append(f"<h3>{r['name']} <span class='pill'>mid-mountain 48h</span></h3>")
        parts.append("<table><tr><th>run (JST)</th><th>lead</th><th>members</th><th>median</th>"
                     "<th>P10–P90</th><th>P≥10cm</th><th>powder-day</th></tr>")
        for run_i in hist:
            mid = run_i["resorts"].get(r["id"], {}).get("levels", {}).get("mid", {})
            p = mid.get("pooled")
            if not p:
                continue
            run_day = dt.datetime.strptime(run_i["run_at_jst"], "%Y-%m-%d %H:%M JST").date()
            lead = (dt.date.fromisoformat(TARGET_START) - run_day).days
            parts.append(f"<tr><td>{run_i['run_at_jst']}</td><td>{lead}d</td><td>{p['n']}</td>"
                         f"<td>{p['median']:.0f}</td><td>{p['p10']:.0f}–{p['p90']:.0f}</td>"
                         f"<td>{p['p_ge']['10']}%</td><td>{p.get('p_powder_day', '–')}%</td></tr>")
        parts.append("</table>")
    parts.append("</div>")

    parts.append("<div class='muted' style='margin-top:24px'>Data: Open-Meteo ensemble API (ECMWF IFS/AIFS, NCEP GFS, DWD ICON, CMC GEM); "
                 "climatology: Japan Meteorological Agency AMeDAS daily records. Generated by snowcast.py.</div>")
    parts.append("</div></body></html>")
    html = "".join(parts)
    REPORT.write_text(html)
    INDEX.write_text(html)


# ---------------------------------------------------------------- cli

def main():
    ap = argparse.ArgumentParser(description="Probabilistic snow forecast for Furano / Rusutsu / Kiroro")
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
            print(f"{rid}: {c['years']} yrs  mean {c['stats']['mean']}  median {c['stats']['median']}  "
                  f"P(≥10) {c['p_ge']['10']}%  P(≥20) {c['p_ge']['20']}%")
    elif args.cmd == "history":
        cmd_history()


if __name__ == "__main__":
    main()
