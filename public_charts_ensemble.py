"""AIFS-ENS charts: python public_charts_ensemble.py --work FOLDER [--dry-run --out FOLDER] [--cycle ...] [--leads ...]"""
import argparse
import json
import sys


def main(arguments=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--work", required=True)
    parser.add_argument("--cycle", default="")
    parser.add_argument("--leads", default="", help="these leads only (maps, no station or rain charts)")
    parser.add_argument("--minutes", type=float, default=50)
    parser.add_argument("--mean", action="store_true", help="the members' mean for the guidance instead of the charts")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--out", default="")
    chosen = parser.parse_args(arguments)
    if chosen.dry_run != bool(chosen.out):
        parser.error("--dry-run and --out belong together")
    from public_charts import r2
    from public_charts.ensemble import daily
    storage = daily.Folder(chosen.out) if chosen.dry_run else r2.client_from_env()
    leads = [int(lead) for lead in chosen.leads.split(",")] if chosen.leads else None

    def emit(item):
        print(json.dumps(item), flush=True)
    if chosen.mean:
        from public_charts.ensemble import mean
        if leads and not chosen.dry_run:
            parser.error("the mean of some leads only is for dry runs")
        return mean.run(storage, emit, cycle=chosen.cycle or None, leads=leads)
    return daily.run(storage, chosen.work, emit, cycle=chosen.cycle or None, leads=leads, minutes=chosen.minutes)


if __name__ == "__main__":
    sys.exit(main())
