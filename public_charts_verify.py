"""Model verification jobs (plan 12-17): upper-air packs, KMA observations, score sums, summary.

  python public_charts_verify.py run [--steps upper,obs,score,summary] [--models ...] [--dry-run --out DIR]
  python public_charts_verify.py backfill-plan|backfill-obs|backfill-cut|backfill-score --group upper|surface
         --first DAY --last DAY --folder DIR          (past scores, public_charts/verify/backfill.py and backfill_surface.py)
  python public_charts_verify.py probe-kma-obs        (needs KMA_APIHUB_AUTH_KEY; prints only)
  python public_charts_verify.py probe-kma-kim-upper  (KIM box API pressure group names and levels; prints only)

Without --dry-run objects go to the chart R2 bucket (PUBLIC_CHARTS_R2_*). With it they are written under
--out, and objects not written yet are read from R2 when its credentials are set (read-only), so a dry
run scores the real meteogram packs without changing the bucket.
"""
import argparse
from datetime import datetime, timezone
import json
import os
import sys
import time

import requests

from public_charts import apihub_aux, r2
from public_charts.meteogram import collector
from public_charts.verify import backfill, backfill_surface, job, probe, scores, upper


def emit(event):
    print(json.dumps(event, ensure_ascii=False), flush=True)


def private_storage(env=None):
    """The bucket without a public address (r2.py keeps the charts' state there), or None when it is not set up."""
    env = os.environ if env is None else env
    names = [r2.ENV_PREFIX + "ACCOUNT_ID"] + [r2.STATE_PREFIX + name for name in ("ACCESS_KEY_ID", "SECRET_ACCESS_KEY", "BUCKET")]
    if not all((env.get(name) or "").strip() for name in names):
        return None
    if env[r2.STATE_PREFIX + "BUCKET"].strip() == (env.get(r2.ENV_PREFIX + "BUCKET") or "").strip():
        raise SystemExit("The private bucket is the public one")
    return collector.R2Storage(r2.state_client_from_env(env))


def cut_guest(cycles, args):
    """WeatherNext 3's packs of past runs, straight into the private bucket (nothing of them in an artifact)."""
    from public_charts import gcs, sources as chart_sources
    from public_charts.meteogram import weathernext
    from public_charts.meteogram.sources import MeteogramSource
    text, private = (os.environ.get("GCP_SA_KEY") or "").strip(), private_storage()
    if not text or private is None:
        raise SystemExit("GCP_SA_KEY and the private bucket are needed")
    info = gcs.key_info(text)
    bucket = gcs.Bucket(gcs.session(info, weathernext.WORKERS), weathernext.BUCKET, None, gcs.scrubber(info, ""))
    static = MeteogramSource("ecmwf", chart_sources.HttpCache(os.path.join(args.work, "static")), "0p1").static
    return backfill_surface.cut_guest(bucket, private, cycles, args.folder, static, dry_run=args.dry_run, emit=emit)


def run_backfill_step(args):
    surface = args.group == "surface"
    only = [model for model in (part.strip() for part in args.only.split(",")) if model]
    if args.command == "backfill-plan":
        print(json.dumps({"include": backfill.plan(args.group, only)}))
        return 0
    days = backfill.days_between(args.first, args.last)
    with requests.Session() as session:
        if args.command == "backfill-obs":
            if surface:
                stations = collector.R2Storage(r2.client_from_env()).get(collector.STATIONS_KEY)
                os.makedirs(args.folder, exist_ok=True)
                with open(os.path.join(args.folder, "stations.json"), "wb") as output:
                    output.write(stations)
            fetch = backfill.fetch_asos if surface else backfill.fetch_sondes
            if surface:   # the daily job has the observations of the others
                now = datetime.now(timezone.utc)
                days = [day for day in days if not backfill_surface.packs_held(day, now)]
            if days:
                fetch(session, apihub_aux.small_keys(), days, args.folder, emit=emit)
            return 0
        part, parts = (int(value) for value in args.part.split("/"))
        cycles = backfill.cycles_of(days, part, parts)
        cut, failed = (backfill_surface if surface else backfill).cut, 0
        for model in only:
            failed += cut_guest(cycles, args) if model == backfill_surface.weathernext.MODEL else len(cycles) - len(cut(
                model, cycles, args.folder, work=args.work, session=session, kim_calls=args.kim_calls, emit=emit))
    return 1 if failed else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("run", "probe-kma-obs", "probe-kma-obs-v2", "probe-kma-kim-upper",
                                            "backfill-plan", "backfill-obs", "backfill-cut", "backfill-score"))
    parser.add_argument("--steps", default="guests,upper,obs,score,summary")
    parser.add_argument("--models", default=",".join(upper.MODELS), help="upper-air models to cut")
    parser.add_argument("--minutes", type=float, default=25.0)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--out", default="verify-out")
    parser.add_argument("--work", default=os.environ.get("RUNNER_TEMP", "/tmp") + "/verify-work")
    parser.add_argument("--group", choices=("upper", "surface"), default="upper", help="backfill: which scores")
    parser.add_argument("--only", default="", help="backfill-plan and backfill-cut: these models, comma separated")
    parser.add_argument("--first", help="backfill: first init day, YYYYMMDD")
    parser.add_argument("--last", help="backfill: last init day, YYYYMMDD")
    parser.add_argument("--folder", default="verify-backfill", help="backfill: soundings and packs between its steps")
    parser.add_argument("--part", default="1/1", help="backfill-cut: n/m, every m-th day from the n-th")
    parser.add_argument("--kim-calls", type=int, default=0, help="backfill-cut: KMA calls KIM may use, answered or not")
    args = parser.parse_args(argv)
    if args.command in ("backfill-plan", "backfill-obs", "backfill-cut"):
        return run_backfill_step(args)
    key = apihub_aux.small_key()
    if args.command.startswith("probe-"):
        if not key:
            raise SystemExit("KMA_APIHUB_AUTH_KEY is not set")
        with requests.Session() as session:
            run = {"probe-kma-obs": probe.probe, "probe-kma-obs-v2": probe.probe_obs_v2}.get(args.command, probe.probe_kim_upper)
            run(session, key, emit=lambda line: print(line, flush=True))
        return 0
    models = [model.strip() for model in args.models.split(",") if model.strip()]
    unknown = set(models) - set(upper.MODELS)
    if unknown:
        raise SystemExit(f"No upper-air source for: {sorted(unknown)}")
    steps = tuple(step.strip() for step in args.steps.split(",") if step.strip())
    if args.dry_run:
        remote = None
        if os.environ.get("PUBLIC_CHARTS_R2_ACCESS_KEY_ID"):
            remote = collector.R2Storage(r2.client_from_env())
        storage = job.ReadThroughStorage(collector.LocalStorage(args.out), remote)
    else:
        storage = collector.R2Storage(r2.client_from_env())
    from public_charts import grib_stage, sources as chart_sources
    if grib_stage.enabled():
        # Charts -> meteogram -> verification (12-21): a cycle the meteogram did not cover still takes the
        # pressure levels the chart runner staged before downloading them.
        chart_sources.DECODE_BOX = grib_stage.BOX
        grib_stage.READER = grib_stage.Reader(storage.get)
    # A dry run keeps its output as a public artifact, so it only checks that a guest's run can be read.
    private = private_storage()
    if args.dry_run and private is not None:
        private = job.ReadOnlyStorage(private)
    max_dz = float((os.environ.get("VERIFY_MAX_DZ_M") or "").strip() or scores.MAX_DZ_M)
    with requests.Session() as session:
        verifier = job.Verifier(storage, session=session, auth_key=apihub_aux.small_keys(), work=args.work, emit=emit, max_dz=max_dz, private=private,
                                deadline=time.monotonic() + args.minutes * 60)
        if args.command == "backfill-score":
            (backfill_surface if args.group == "surface" else backfill).score(verifier, args.folder, backfill.days_between(args.first, args.last))
        else:
            verifier.run(steps, upper_models=models)
    if verifier.unreachable:
        print("::warning::No observations from KMA APIHUB; the stored ones are unchanged and a later run asks again")
    if verifier.no_answer and not args.dry_run and os.environ.get("GITHUB_OUTPUT"):
        # verify.yml then asks again from a new runner after a few minutes.
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write("no_answer=true\n")
    errors = verifier.summary["errors"]
    return 1 if errors and not (verifier.summary["upper_leads"] or verifier.summary["obs_days"] or verifier.summary["scored"]) else 0


if __name__ == "__main__":
    sys.exit(main())
