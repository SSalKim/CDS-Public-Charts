"""Model verification jobs (plan 12-17): upper-air packs, KMA observations, score sums, summary.

  python public_charts_verify.py run [--steps upper,obs,score,summary] [--models ...] [--dry-run --out DIR]
  python public_charts_verify.py probe-kma-obs        (needs KMA_APIHUB_AUTH_KEY; prints only)
  python public_charts_verify.py probe-kma-kim-upper  (KIM box API pressure group names and levels; prints only)

Without --dry-run objects go to the chart R2 bucket (PUBLIC_CHARTS_R2_*). With it they are written under
--out, and objects not written yet are read from R2 when its credentials are set (read-only), so a dry
run scores the real meteogram packs without changing the bucket.
"""
import argparse
import json
import os
import sys
import time

import requests

from public_charts import apihub_aux, r2
from public_charts.meteogram import collector
from public_charts.verify import job, probe, scores, upper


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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("run", "probe-kma-obs", "probe-kma-obs-v2", "probe-kma-kim-upper"))
    parser.add_argument("--steps", default="guests,upper,obs,score,summary")
    parser.add_argument("--models", default=",".join(upper.MODELS), help="upper-air models to cut")
    parser.add_argument("--minutes", type=float, default=25.0)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--out", default="verify-out")
    parser.add_argument("--work", default=os.environ.get("RUNNER_TEMP", "/tmp") + "/verify-work")
    args = parser.parse_args(argv)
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
        verifier = job.Verifier(storage, session=session, auth_key=key, work=args.work, emit=emit, max_dz=max_dz, private=private,
                                deadline=time.monotonic() + args.minutes * 60)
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
