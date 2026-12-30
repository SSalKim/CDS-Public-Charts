"""Meteogram data jobs: collect model leads, build the station list, build the DEM.

  python public_charts_meteogram.py collect  [--models ecmwf,aifs,gfs,cmc] [--dry-run --out DIR]
  python public_charts_meteogram.py stations [--dry-run --out DIR]    (needs KMA_APIHUB_AUTH_KEY)
  python public_charts_meteogram.py dem      [--dry-run --out DIR]
  python public_charts_meteogram.py ecmwf-ingest [--minutes 55]    (needs KMA_APIHUB_AUTH_KEY; stages APIHUB ECMWF files on R2)
  python public_charts_meteogram.py probe-kma-ecmwf                 (needs KMA_APIHUB_AUTH_KEY; prints only)
  python public_charts_meteogram.py probe-kma-keys                  (what each key may read: ECMWF files, KIM, observations; prints only)
  python public_charts_meteogram.py probe-kma-kim                   (needs KMA_APIHUB_AUTH_KEY; prints only)
  python public_charts_meteogram.py probe-weathernext               (needs GCP_SA_KEY, GCP_PROJECT_ID; prints only)
  python public_charts_meteogram.py weathernext [--minutes 50] [--dry-run]    (needs GCP_SA_KEY and both R2 buckets; private bucket only)
  python public_charts_meteogram.py weathernext-daily [--cycle YYYYMMDDHH]    (needs GCP_SA_KEY, GCP_PROJECT_ID, GITHUB_SHA and the private bucket; costs money)
  python public_charts_meteogram.py weathernext-past --cycle FIRST-LAST [--dry-run]    (the same; verification packs of past runs, costs money)
  python public_charts_meteogram.py watch-kma-ecmwf --minutes 200   (needs KMA_APIHUB_AUTH_KEY; times arrivals of today's 00/12Z run)
  python public_charts_meteogram.py isentropic-sample --cycle YYYYMMDDHH --leads 72,75 --thetas 285,280,275 --out DIR    (needs KMA_APIHUB_AUTH_KEY; PNG files only)

Without --dry-run objects go to the R2 bucket named by PUBLIC_CHARTS_R2_* (the chart bucket);
with it they are written under --out so the workflow can upload them as an artifact.
"""
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import sys
import time

import requests

from public_charts import apihub_aux, r2, r2_keys
from public_charts.meteogram import collector, dem, ecmwf_probe, grid, kim_api_probe, kma_probe, sondes, stations
from public_charts.meteogram.sources import CYCLE_HOURS, MODELS


def emit(event):
    print(json.dumps(event, ensure_ascii=False), flush=True)


def storage_for(args):
    if args.dry_run:
        return collector.LocalStorage(args.out)
    return collector.R2Storage(r2.client_from_env())


def float_env(name, default):
    value = (os.environ.get(name) or "").strip()
    return float(value) if value else default


def check_missed_cycle(cycle, models, keep_days, now):
    """Stops ``collect --cycle`` for a run no model has, one still to come, or one retention would drop at once."""
    try:
        start = collector.parse_cycle(cycle)
    except ValueError:
        start = None
    if (start is None or len(cycle) != 10 or not start < now < start + timedelta(days=keep_days)
            or any(start.hour not in CYCLE_HOURS[model] for model in models)):
        raise SystemExit(f"collect cannot take the cycle {cycle}")


def run_collect(args, storage):
    models = [model.strip() for model in args.models.split(",") if model.strip()]
    unknown = set(models) - set(MODELS)
    if unknown:
        raise SystemExit(f"Unsupported meteogram models: {sorted(unknown)}")
    keep_days = int(float_env("METEOGRAM_KEEP_DAYS", collector.KEEP_DAYS))
    if args.cycle:
        check_missed_cycle(args.cycle, models, keep_days, datetime.now(timezone.utc))
    from public_charts import grib_stage, sources as chart_sources
    if grib_stage.enabled():
        # Charts -> meteogram (12-21): take the GRIB messages the chart runner already decoded from R2
        # stage/grib/, and cut every decoded field to the staged box so both kinds share their axes.
        chart_sources.DECODE_BOX = grib_stage.BOX
        grib_stage.READER = grib_stage.Reader(storage.get)
    job = collector.Collector(storage, source_factory=collector.http_source_factory(args.work, storage),
                              deadline=time.monotonic() + args.minutes * 60, workers=args.workers,
                              keep_days=keep_days, only_cycle=args.cycle or None,
                              tie_m=float_env("METEOGRAM_TIE_M", grid.TIE_TOLERANCE_M), emit=emit,
                              poll_seconds=None if args.no_poll or args.cycle else args.poll_seconds)
    # The radiosondes come station by station, so they are looked for all along (12-31, user).
    with sondes.Watch(storage_for(args), apihub_aux.small_keys(), emit=emit):
        job.run(models)
    if grib_stage.READER is not None:
        emit({"event": "meteogram_grib_stage", "hits": grib_stage.READER.hits, "misses": grib_stage.READER.misses})
    return 1 if job.summary["errors"] and not job.summary["published"] else 0


def run_stations(args, storage):
    """Station list from APIHUB stn_total.php (inf=SFC); side-panel stations it does not list are left out."""
    key = (os.environ.get("KMA_APIHUB_AUTH_KEY") or "").strip()
    if not key:
        raise SystemExit("KMA_APIHUB_AUTH_KEY is not set")
    with requests.Session() as session:
        info = stations.fetch_stn_total(session, key, emit=lambda line: print(line, flush=True))
    built = stations.build_stations(info, datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                    source="KMA APIHUB stn_total SFC")
    emit({"event": "meteogram_stations", "stations": len(built["stations"]), "missing": built["missing"]})
    if not built["stations"]:
        return 1
    collector.put_json(storage, collector.STATIONS_KEY, built, collector.FRESH)
    return 0


def run_key_check():
    from public_charts.verify import probe
    keys = apihub_aux.pub_keys()
    small = apihub_aux.small_keys() + [key for key in keys if key not in apihub_aux.small_keys()]
    emit({"event": "apihub_keys", "ecmwf": [name for name in apihub_aux.PUB_KEYS if os.environ.get(name)],
          "different": len(keys), "small": (["KMA_APIHUB_AUTH_KEY_2"] if apihub_aux.aux_key() else [])
          + [apihub_aux.PUB_KEYS[0]]})
    with requests.Session() as session:
        good = [ecmwf_probe.check_keys(session, keys, lambda line: print(line, flush=True)),
                probe.check_small_keys(session, small, emit)]
    return 0 if keys and all(good) else 1


def run_probe(args, storage):
    key = (os.environ.get("KMA_APIHUB_AUTH_KEY") or "").strip()
    if not key:
        raise SystemExit("KMA_APIHUB_AUTH_KEY is not set")
    with requests.Session() as session:
        module = {"probe-kma-kim": kim_api_probe, "probe-kma-ecmwf": ecmwf_probe}[args.command]
        module.probe(session, key, emit=lambda line: print(line, flush=True))
    return 0


def run_weathernext_probe():
    from public_charts.meteogram import weathernext_probe
    key = (os.environ.get("GCP_SA_KEY") or "").strip()
    if not key:
        raise SystemExit("GCP_SA_KEY is not set")
    return 0 if weathernext_probe.probe(key, (os.environ.get("GCP_PROJECT_ID") or "").strip(), emit) else 1


def run_weathernext(args):
    """WeatherNext 3 cycles the private bucket does not hold yet (meteogram/weathernext.py)."""
    from public_charts import gcs, sources as chart_sources
    from public_charts.meteogram import weathernext
    from public_charts.meteogram.sources import MeteogramSource
    from public_charts_verify import private_storage
    key = (os.environ.get("GCP_SA_KEY") or "").strip()
    if not key:
        raise SystemExit("GCP_SA_KEY is not set")
    info = gcs.key_info(key)
    bucket = gcs.Bucket(gcs.session(info, weathernext.WORKERS), weathernext.BUCKET, None, gcs.scrubber(info, ""))
    static = MeteogramSource("ecmwf", chart_sources.HttpCache(os.path.join(args.work, "static")), "0p1").static
    private = private_storage()
    if private is None:
        raise SystemExit("The private bucket is not set up")
    stations = collector.load_json(collector.R2Storage(r2.client_from_env()), collector.STATIONS_KEY)["stations"]
    # A dry run times the two newest cycles that Open-Meteo may have given too, and compares them with its packs.
    cycles = [cycle for cycle in weathernext.candidate_cycles(datetime.now(timezone.utc)) if cycle[8:] in ("00", "12")][:2]
    failed = weathernext.run(bucket, private, stations, static, dry_run=args.dry_run, emit=emit,
                             cycles=cycles if args.dry_run else None,
                             deadline=time.monotonic() + args.minutes * 60)
    return 1 if failed else 0


def run_watch(args):
    key = (os.environ.get("KMA_APIHUB_AUTH_KEY") or "").strip()
    if not key:
        raise SystemExit("KMA_APIHUB_AUTH_KEY is not set")
    cycle = kma_probe.recent_cycles(datetime.now(timezone.utc), 1)[0]
    kma_probe.watch(requests.Session, key, cycle, until=time.time() + args.minutes * 60,
                    emit=lambda line: print(line, flush=True))
    return 0


def run_isentropic_sample(args):
    """Isentropic sample charts from the APIHUB 0.1 deg files, as PNG files under --out; writes nothing to R2."""
    from public_charts import isentropic, weathernext_charts
    from public_charts.meteogram import ecmwf_kma
    key = (os.environ.get("KMA_APIHUB_AUTH_KEY") or "").strip()
    leads, thetas = ([int(value) for value in text.split(",") if value] for text in (args.leads, args.thetas))
    if not key or not args.cycle or not leads or not thetas:
        raise SystemExit("isentropic-sample needs KMA_APIHUB_AUTH_KEY, --cycle, --leads and --thetas")
    os.makedirs(args.work, exist_ok=True)
    weathernext_charts.fetch_maps()
    with requests.Session() as session:
        failed = isentropic.samples(ecmwf_kma.KmaEcmwfFiles(session, key, args.work), args.cycle, leads, thetas,
                                    args.out, emit)
    return 1 if failed else 0


def run_ecmwf_ingest(args, storage):
    """Download each 00/12Z APIHUB ECMWF file once as it appears and stage it on R2 (ecmwf_ingest)."""
    from public_charts.meteogram import ecmwf_ingest, ecmwf_kma
    from public_charts.verify.upper import leads as upper_leads
    keys = apihub_aux.pub_keys()
    if not keys:
        raise SystemExit("KMA_APIHUB_AUTH_KEY is not set")
    os.makedirs(args.work, exist_ok=True)
    with requests.Session() as session:
        files = ecmwf_kma.KmaEcmwfFiles(session, keys, args.work)
        job = ecmwf_ingest.Ingest(storage, files, emit=emit, upper_leads=upper_leads("ecmwf"))
        summary = job.run(time.monotonic() + args.minutes * 60)
    return 1 if summary["failed"] and not summary["staged"] else 0


def run_dem(args, storage):
    with requests.Session() as session:
        blob, header = dem.build(dem.http_tile_reader(session))
    rev = hashlib.sha256(blob).hexdigest()[:12]
    key = r2_keys.METEOGRAM_DEM(rev)
    storage.put(key, blob, cache_control=collector.IMMUTABLE, content_type="application/octet-stream",
                max_bytes=dem.MAX_BYTES)
    index = collector.load_json(storage, collector.INDEX_KEY) or {"format": 1, "models": {}}
    old = (index.get("dem") or {}).get("key")
    index["dem"] = {"key": key, "bytes": len(blob), "nlat": header["nlat"], "nlon": header["nlon"],
                    "step_deg": header["step_deg"], "attribution": header["attribution"]}
    collector.put_json(storage, collector.INDEX_KEY, index, collector.FRESH)
    if old and old != key:
        storage.delete(old)
    emit({"event": "meteogram_dem", "key": key, "bytes": len(blob), "tiles": len(header["tiles"]),
          "nlat": header["nlat"], "nlon": header["nlon"]})
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("collect", "stations", "dem", "probe-kma-ecmwf", "probe-kma-keys", "probe-kma-kim", "watch-kma-ecmwf", "ecmwf-ingest", "probe-weathernext", "weathernext",
                                            "weathernext-cloud-check", "weathernext-upper", "weathernext-charts", "weathernext-daily",
                                            "weathernext-past", "isentropic-sample"))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--out", default="meteogram-out")
    parser.add_argument("--work", default=os.environ.get("RUNNER_TEMP", "/tmp") + "/meteogram-work")
    parser.add_argument("--models", default=",".join(MODELS))
    parser.add_argument("--minutes", type=float, default=20.0, help="collection time budget")
    parser.add_argument("--workers", type=int, default=collector.WORKERS)
    parser.add_argument("--poll-seconds", type=float, default=collector.POLL_SECONDS,
                        help="collect: wait this long and look again when a pass found no new lead")
    parser.add_argument("--no-poll", action="store_true", help="collect: one pass, then exit")
    parser.add_argument("--cycle", default="", help="weathernext-upper: the run to average, YYYYMMDDHH; collect: this missed run only")
    parser.add_argument("--leads", default="", help="weathernext-upper: only these leads, comma separated")
    parser.add_argument("--thetas", default="285,280,275", help="isentropic-sample: surfaces in K, comma separated")
    args = parser.parse_args(argv)
    if args.command == "isentropic-sample":
        return run_isentropic_sample(args)
    if args.command == "probe-kma-keys":
        return run_key_check()
    if args.command.startswith("probe-kma-"):
        return run_probe(args, None)
    if args.command == "probe-weathernext":
        return run_weathernext_probe()
    if args.command in ("weathernext-cloud-check", "weathernext-upper"):
        from public_charts import weathernext_cloud
        return weathernext_cloud.main(args.command, os.environ, emit, cycle=args.cycle,
                                      leads=[int(lead) for lead in args.leads.split(",") if lead])
    if args.command == "weathernext-charts":
        from public_charts import weathernext_charts
        return weathernext_charts.main(os.environ, emit, cycle=args.cycle, folder=args.out, work=args.work,
                                       leads=[int(lead) for lead in args.leads.split(",") if lead])
    if args.command == "weathernext-daily":
        if args.dry_run:
            raise SystemExit("weathernext-daily has no dry run: it pays Google and stores its charts")
        from public_charts import weathernext_daily
        return weathernext_daily.main(os.environ, emit, work=args.work, cycle=args.cycle)
    if args.command == "weathernext-past":
        from public_charts import weathernext_past
        return weathernext_past.main(os.environ, emit, cycles=args.cycle, dry_run=args.dry_run)
    if args.command == "weathernext":
        return run_weathernext(args)
    if args.command == "watch-kma-ecmwf":
        return run_watch(args)
    storage = storage_for(args)
    return {"collect": run_collect, "stations": run_stations, "dem": run_dem,
            "ecmwf-ingest": run_ecmwf_ingest}[args.command](args, storage)


if __name__ == "__main__":
    sys.exit(main())
