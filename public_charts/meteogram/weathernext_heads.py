"""Temporary (12-23): station-head (0.05) against gridded (0.1) temperature and dewpoint at ASOS stations.
Only values more than 1 h past their valid time; prints error statistics."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json, gzip, time
import numpy as np
import requests
from . import grid, weathernext as wn
from ..verify import obs

PUBLIC = "https://cds.uzo1o1.party/"

def public(key):
    r = requests.get(PUBLIC + key, params={"cb": str(time.time())}, headers={"User-Agent": "CDS-verify/1.0"}, timeout=60); r.raise_for_status()
    return json.loads(gzip.decompress(r.content)) if r.content[:2] == b"\x1f\x8b" else r.json()

def run(bucket, static, emit):
    now = datetime.now(timezone.utc)
    stations = [s for s in public("meteogram/stations.json")["stations"] if s.get("elevation_m") is not None]
    days = {(now - timedelta(days=n)).strftime("%Y%m%d") for n in range(0, 6)}
    files = []
    for day in sorted(days):
        try: files.append(public(f"verify/obs/asos/{day}.json.gz"))
        except Exception as e: emit({"event": "heads_obs_missing", "day": day, "error": type(e).__name__})
    asos = obs.asos_lookup(files)
    ground = None
    rows = []
    jobs = []
    for back in (1, 2, 3, 4):
        for hour in ("00", "12"):
            cycle = (now - timedelta(days=back)).strftime("%Y%m%d") + hour
            start = datetime.strptime(cycle, "%Y%m%d%H").replace(tzinfo=timezone.utc)
            store = wn.Store(bucket, cycle)
            if ground is None:
                box = store.boxes["0p1"]
                ground = wn.terrain_and_land(static, now, box.latitude, box.longitude)
            jobs += [(store, cycle, lead, start + timedelta(hours=lead)) for lead in range(6, 97, 6)
                     if start + timedelta(hours=lead) < now - timedelta(hours=2)]
    names = ("temperature_2m_mean", "station_head_temperature_2m_mean", "dewpoint_temperature_2m_mean", "station_head_dewpoint_temperature_2m_mean")
    def one(job):
        store, cycle, lead, valid = job
        f = {n: store.field(n, lead) - 273.15 for n in names}
        b1, b5 = store.boxes["0p1"], store.boxes["0p05"]
        out = []
        for s in stations:
            row = asos.get((valid, s["stn"]))
            if not row or row.get("ta") is None or row.get("td") is None: continue
            j, i, c = grid.select_point(b1.latitude, b1.longitude, *ground, s["lat"], s["lon"], s["elevation_m"])
            dz = ground[0][j, i] - s["elevation_m"]
            y, x = np.abs(b5.latitude - s["lat"]).argmin(), np.abs(b5.longitude - s["lon"]).argmin()
            def bil(v):
                return float(np.interp(s["lat"], b5.latitude, [np.interp(s["lon"], b5.longitude, r) for r in v]))
            T, H, D, G = (f[n] for n in names)
            out.append((s["elevation_m"], dz, lead, valid.hour, T[j, i] - row["ta"], T[j, i] + .0065 * dz - row["ta"], H[y, x] - row["ta"], bil(H) - row["ta"],
                        D[j, i] - row["td"], G[y, x] - row["td"], bil(G) - row["td"]))
        return out
    t = time.monotonic()
    with ThreadPoolExecutor(12) as pool:
        for out in pool.map(one, jobs): rows += out
    a = np.array(rows, float)
    emit({"event": "heads_done", "fields": len(jobs), "seconds": round(time.monotonic() - t), "gb": round(sum({id(j[0]): j[0].bytes for j in jobs}.values()) / 1e9, 1), "stations": len(stations), "cases": len(a)})
    cols = ("t_0p1", "t_0p1_corrected", "t_head_nearest", "t_head_bilinear", "td_0p1", "td_head_nearest", "td_head_bilinear")
    def show(tag, m):
        if m.sum(): emit({"event": "heads", "group": tag, "n": int(m.sum()), **{c: [round(float(a[m, 4 + k].mean()), 2), round(float(np.abs(a[m, 4 + k]).mean()), 2)] for k, c in enumerate(cols)}})
    show("all", a[:, 0] > -99)
    for lo, hi in ((0, 48), (48, 97)): show(f"lead {lo}-{hi}", (a[:, 2] > lo) & (a[:, 2] <= hi))
    for h in (0, 6, 12, 18): show(f"{h}Z", a[:, 3] == h)
    for lo, hi in ((-9, 100), (100, 300), (300, 2000)): show(f"elev {lo}-{hi}", (a[:, 0] >= lo) & (a[:, 0] < hi))
    for lo, hi in ((-999, -100), (-100, 100), (100, 999)): show(f"dz {lo}..{hi}", (a[:, 1] >= lo) & (a[:, 1] < hi))
