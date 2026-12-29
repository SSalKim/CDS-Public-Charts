"""Bounded public-model chart production with isolated Drive publication."""
from __future__ import annotations

import argparse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
import hashlib
import html
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from threading import local

from public_charts import policy
from public_charts.dates import parse_cycle
from public_charts.parallel import LeadQueue, child_path, cleanup_raw, cleanup_staging, execute_leads, model_workspace
from public_charts.r2 import ImageNotStored
from public_charts_drive import ChartDriveError
from public_charts_publish import publish_manifest
from public_charts.schedule_history import ScheduleHistory
from public_charts.uploads import (PACK_GRACE_SECONDS, PackedUploads, StreamingUploads, UploadBudgetExceeded,
                                   UploadPool)
from public_charts.resources import (LaptopLease, ResourceSampler, available_memory, windows_available_memory,
                                     cpu_capacity, cpu_identity, worker_count, WorkerMemoryBudget,
                                     BatchWindow, backlog_max_minutes, LATE_INTAKE_MAX_MINUTES)

ROOT = Path(__file__).resolve().parent
MANIFEST_PATH = ROOT / "data/public_charts_manifest.json"


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def write_bytes(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_bytes(payload)
    temporary.replace(path)


def manifest_bytes(payload):
    return (json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def write_json(path, value):
    write_bytes(path, manifest_bytes(value))

def current_render_keys(rows):
    return {key for key,row in rows.items() if policy.render_is_current(row)}


def resolve_plan(models, cycle=None, requested_hours=None, now=None, start_cycle=None, known_cycles=()):
    now = now or datetime.now(timezone.utc)
    if start_cycle:
        parsed = parse_cycle(start_cycle)
        if parsed.strftime("%Y%m%d%H") != start_cycle or parsed.hour % 6:
            raise ValueError("Start cycle must be a valid six-hour UTC cycle")
        if cycle and cycle < start_cycle:
            raise ValueError("Requested cycle precedes the configured production start")
    result = []
    for model in models:
        depth = policy.RETENTION[model] if start_cycle else 2
        cycles = [cycle] if cycle else policy.cycle_candidates(model, now - policy.source_check_delay(model), depth)
        floor = policy.start_cycle(model, start_cycle)
        if not cycle:
            cycles = sorted(set(cycles) | {previous for owner,previous in known_cycles if owner==model
                and policy.supports_cycle(model,previous) and policy.source_check_due(previous,now,model=model)},
                reverse=True)[:policy.RETENTION[model]]
        cycles = [selected for selected in cycles if selected >= floor and policy.retention_current(model,selected,now)]
        for selected in cycles:
            if not policy.supports_cycle(model, selected) and len(models)>1:
                continue
            for hour in requested_hours if requested_hours is not None else policy.hours(model, selected):
                policy.expected_keys(model, selected, hour)
                result.append({"model": model, "cycle": selected, "hour": hour})
    if not cycle:
        order = {model: index for index, model in enumerate(models)}
        result.sort(key=lambda target: (order[target["model"]], -int(target["cycle"]), target["hour"]))
    return result


def recover_rows(inventory):
    rows = {}
    for item in inventory:
        props = item.get("appProperties", {})
        if props.get("kind") != "image":
            continue
        match = policy.KEY_PATTERN.fullmatch(props.get("key", ""))
        if not match:
            raise ValueError("Unrecognized managed image; automatic cleanup refused")
        model, cycle, hour, product, domain = match.groups()
        entry_key = policy.key(model, cycle, int(hour), product, domain)
        if entry_key not in policy.expected_keys(model, cycle, int(hour)):
            raise ValueError("Unexpected managed product; automatic cleanup refused")
        file_id = item["id"]
        sha = props.get("sha256", "")
        if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
            raise ValueError("Managed image lacks a valid input-independent content hash")
        row = {"model": model, "cycle": cycle, "hour": int(hour), "product": product, "domain": domain,
               "file_id": file_id, "size": int(item["size"]), "sha256": sha,
               "url": f"https://drive.usercontent.google.com/download?id={file_id}&export=view&authuser=0"}
        rows.setdefault(entry_key, row)
    return rows


def prune_expired_r2_rows(rows, now=None):
    """Drop R2 rows whose cycle left retention.

    R2 objects expire through the bucket lifecycle rule, never through Drive cleanup,
    so without this their rows stayed in state forever and the R2 byte count kept
    growing until every upload hit the account budget.
    """
    from public_charts.r2 import is_r2_row
    r2_rows = [row for row in rows.values() if is_r2_row(row)]
    if not r2_rows:
        return rows
    kept, _ = policy.retain(r2_rows, float("inf"), now=now)
    kept_keys = {policy.row_key(row) for row in kept}
    pruned = {key: row for key, row in rows.items() if not is_r2_row(row) or key in kept_keys}
    if len(pruned) != len(rows):
        print(json.dumps({"event": "r2_rows_pruned", "removed": len(rows) - len(pruned),
                          "remaining_r2_bytes": policy.unique_bytes(kept)}), flush=True)
    return pruned


def plan_cleanup(rows, inventory, budget, reserve_bytes=0, *, account_budgets=None):
    from public_charts.r2 import R2_ID_PREFIX
    if reserve_bytes >= budget:
        raise ValueError("One incoming image exceeds the image budget")
    kept, _ = policy.retain(rows, budget - reserve_bytes, account_budgets=account_budgets)
    retained = {row["file_id"] for row in kept}
    candidates = {item["id"] for item in inventory if item.get("appProperties", {}).get("kind") == "image"}
    candidates.update(row["file_id"] for row in rows)
    # R2-only images are never Drive files; the bucket's lifecycle rule removes them.
    return kept, sorted(file_id for file_id in candidates - retained if not str(file_id).startswith(R2_ID_PREFIX))


def finalize_cleanup(store, manifest, plan, published_payload, *, grace_seconds=600, now=None,
                     max_files=900, workers=12, max_seconds=90, clock=time.monotonic):
    if not 1 <= workers <= 12 or max_files < 0 or max_seconds < 0:
        raise ValueError("Invalid bounded cleanup limits")
    started = clock()
    if plan.get("namespace") != "cds-public-charts-v1" or plan.get("folder_id") != store.folder_id:
        raise ValueError("Cleanup target does not match the isolated chart folder")
    if vars(store).get("storage_folders") != plan.get("storage_folders"):
        raise ValueError("Cleanup account targets differ from the published plan")
    digest = hashlib.sha256(manifest_bytes(manifest)).hexdigest()
    if digest != plan.get("manifest_sha256") or manifest != published_payload:
        raise ValueError("The exact retained manifest must be published before cleanup")
    if store.read_json("manifest.json", {}) != manifest:
        raise ValueError("Drive manifest changed; stale cleanup refused")
    retained = {row["file_id"] for row in manifest["charts"]}
    pending = list(plan.get("delete_ids", []))
    if len(pending) != len(set(pending)) or retained.intersection(pending):
        raise ValueError("Cleanup plan references retained or duplicate files")
    inventory = {item["id"]: item for item in store.inventory()}
    if any(file_id in inventory and inventory[file_id].get("appProperties", {}).get("kind") != "image" for file_id in pending):
        raise ValueError("Only generated image files can be removed")
    state = store.read_json("state.json", {})
    deadlines = state.get("pending_delete_after", {})
    timestamp = now if now is not None else datetime.now(timezone.utc).timestamp()
    remaining, eligible = {}, []
    for file_id in pending:
        if file_id not in inventory:
            continue
        deadline = deadlines.get(file_id, timestamp + grace_seconds)
        remaining[file_id] = deadline
        if timestamp >= deadline:
            eligible.append(file_id)
    # Recover storage headroom first without relaxing ownership or publication checks.
    eligible.sort(key=lambda file_id:(-int(inventory[file_id].get("size",0)),remaining[file_id],file_id))
    clients = local()

    def remove(file_id):
        if workers == 1:
            client = store
        else:
            if not hasattr(clients, "store"):
                clients.store = store.new_upload_worker()
            client = clients.store
        client.delete_managed(file_id)

    removed, submitted, failure = 0, 0, None
    candidates = iter(eligible)
    # The publication/ownership/ETag checks remain mandatory; only independent IO overlaps.
    try:
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="chart-cleanup") as executor:
            pending_deletes = {}
            while True:
                while (len(pending_deletes) < workers and submitted < max_files and failure is None
                       and clock()-started < max_seconds):
                    file_id = next(candidates, None)
                    if file_id is None:
                        break
                    pending_deletes[executor.submit(remove, file_id)] = file_id
                    submitted += 1
                if not pending_deletes:
                    break
                completed, _ = wait(pending_deletes, return_when=FIRST_COMPLETED)
                for future in completed:
                    file_id = pending_deletes.pop(future)
                    try:
                        future.result()
                        remaining.pop(file_id)
                        removed += 1
                    except Exception as error:
                        failure = failure or error
    finally:
        state["pending_delete_after"] = remaining
        state["pending_delete_ids"] = []
        store.write_json("state.json", state)
        print(json.dumps({"event":"cleanup_finished", "removed":removed, "remaining":len(remaining),
                          "eligible":len(eligible), "workers":workers,
                          "seconds":round(clock()-started,3), "failed":failure is not None}), flush=True)
    if failure:
        raise failure
    return removed


def verify_public_url(url, offset=0):
    """An anonymous reader gets a WebP image at ``url``, or ``offset`` bytes into it."""
    import requests
    # Do not reuse the authenticated Drive session for this check.
    for attempt in range(3):
        try:
            with requests.get(url, headers={"Range": f"bytes={offset}-{offset + 15}"}, stream=True,
                              timeout=(10, 20)) as response:
                response.raise_for_status()
                header = next(response.iter_content(chunk_size=16), b"")
                # Without the range (200) the first bytes would be another image's.
                if header[:4] != b"RIFF" or header[8:12] != b"WEBP" or offset and response.status_code != 206:
                    raise ValueError("Anonymous Drive URL did not return a WebP image")
                return
        except requests.HTTPError as error:
            if attempt == 2 or error.response is None or error.response.status_code not in (403,404,429,500,502,503,504):
                raise
        except (requests.ConnectionError, requests.Timeout, ValueError):
            if attempt == 2:
                raise
        time.sleep(2 ** attempt)


def run(args, store=None):
    plan = resolve_plan(args.models, args.cycle, args.hours, start_cycle=args.start_cycle)
    if args.dry_run:
        print(json.dumps({"dry_run": True, "retention": policy.RETENTION,
                          "products": "nine seasonal products; Asia surfce only; Korea rain/snow layouts",
                          "candidates": plan, "max_leads_per_model": args.max_leads,
                          "workers": args.workers, "time_budget_minutes": getattr(args, "time_budget_minutes", 0),
                          "laptop_guard_configured": bool(os.environ.get("CDS_VTG_RUNNER_ROOT")),
                          "incremental_publication": args.publish_incremental}, indent=2))
        return 0
    work = Path(args.workdir).resolve()
    work.mkdir(parents=True, exist_ok=True)
    if work == ROOT or work == work.parent:
        raise ValueError("A dedicated work directory is required")
    local = args.local
    if local:
        output = work / "preview"
        output.mkdir(parents=True, exist_ok=True)
        state = read_json(output / "manifest.json", {"charts": []})
        inventory = []
    else:
        from public_charts.storage import production_store
        store = store or production_store()
        store.verify_account_and_folder()
        state = store.read_json("state.json", {"schema_version": 1, "rows": []})
        if state.get("schema_version") != 1:
            raise ValueError("Unknown private production state version")
        detached = getattr(store, "detached", False)
        if detached:
            from public_charts.r2 import R2_ID_PREFIX
            print(json.dumps({"event": "drive_detached", "drive_rows_dropped":
                              sum(not str(row.get("file_id", "")).startswith(R2_ID_PREFIX)
                                  for row in state.get("rows", []))}), flush=True)
        elif state.get("storage_layout") == "balanced-v1" and not hasattr(store, "storage_folders"):
            raise ValueError("Balanced chart state requires the two-account coordinator")
        if (not detached and state.get("storage_layout") == "balanced-v1"
                and state.get("storage_folders") != store.storage_folders):
            raise ValueError("Stored account targets differ from the configured chart folders")
        inventory = store.inventory()
        if hasattr(store, "prime_inventory"):
            store.prime_inventory(inventory)
    from public_charts.r2 import R2_ACCOUNT, R2_MAX_BYTES, is_r2_row
    rows = {policy.row_key(row): row for row in state.get("rows", state.get("charts", []))}
    if not local:
        recover_rows(inventory)
        valid_ids = {item["id"] for item in inventory}
        # R2-only images are absent from the Drive inventory by design.
        rows = {key: row for key, row in rows.items() if is_r2_row(row) or row.get("file_id") in valid_ids}
        for row in rows.values():
            if is_r2_row(row):
                row["storage_account"] = R2_ACCOUNT
            elif hasattr(store, "storage_folders"):
                row["storage_account"] = store.account_for_file(row["file_id"])
        rows = prune_expired_r2_rows(rows)
        # Uncommitted uploads are not public state. A retry reuses and verifies
        # them through upload_image rather than trusting their metadata alone.
    fresh = current_render_keys(rows)
    previous_cycles = {(row["model"], row["cycle"]) for row in rows.values()}
    if not args.cycle:
        plan = resolve_plan(args.models, args.cycle, args.hours, start_cycle=args.start_cycle,
                            known_cycles=previous_cycles)
    image_bytes = policy.unique_bytes(rows.values())
    if not local:
        image_bytes = sum(int(item.get("size", 0)) for item in inventory
                          if item.get("appProperties", {}).get("kind") == "image")
    accounts = tuple(store.storage_folders) if not local and hasattr(store, "storage_folders") else ("primary",)
    account_bytes = {account: sum(int(item.get("size", 0)) for item in inventory
                                 if item.get("appProperties", {}).get("kind") == "image"
                                 and item.get("storage_account", "primary") == account) for account in accounts}
    pending_by_account, reserve_by_account = dict.fromkeys(accounts, 0), dict.fromkeys(accounts, 0)
    drive_accounts = accounts

    def use_r2_account():
        nonlocal accounts
        if R2_ACCOUNT not in accounts:
            accounts = accounts + (R2_ACCOUNT,)
            account_bytes[R2_ACCOUNT] = policy.unique_bytes(row for row in rows.values() if is_r2_row(row))
            pending_by_account[R2_ACCOUNT] = reserve_by_account[R2_ACCOUNT] = 0

    def account_limit(account):
        return R2_MAX_BYTES if account == R2_ACCOUNT else args.max_bytes

    if not local and any(is_r2_row(row) for row in rows.values()):
        use_r2_account()
    minutes = getattr(args, "time_budget_minutes", 0)
    cap = max(len(policy.hours(model))*policy.RETENTION[model] for model in args.models) if minutes else args.max_leads
    # What the page already shows: every stored row (state.json). An image a dead run had stored but still held
    # back is released by this run's first snapshot, so it counts too.
    published = set(rows) if not local else {policy.row_key(row) for row in state.get("charts", [])}
    queue = LeadQueue(plan, fresh, cap, args.force, published=published)
    counts = queue.counts
    for model in args.models:
        counts.setdefault(model, 0)
    errors = []
    from public_charts.storage_failures import StorageFailures
    storage_failures = StorageFailures(state.get("storage_failures"), code=os.environ.get("GITHUB_SHA", ""))
    if not local:
        storage_failures.remind()
        resting = storage_failures.waiting()
        for name, seconds in resting.items():
            queue.rest(name, seconds)
        if resting:
            print(json.dumps({"event": "storage_resting", "seconds": {name: round(left) for name, left in resting.items()}}),
                  flush=True)
    verified_cycles = set(state.get("verified_cycles", []))
    budget_blocked = False
    reserve_bytes = 0
    before_ids = {item["id"] for item in inventory} | {row["file_id"] for row in rows.values()}
    upload_workers = getattr(args, "upload_workers", 1)
    # Tests and older callers omit the option; production defaults to four.
    prepare_workers = getattr(args, "prepare_workers", 2)
    uploader = UploadPool(store, upload_workers) if not local else None
    pending_bytes = 0
    publication_dirty = order_recheck = False
    publication_metrics, pending_aliases, uploading_keys = {}, [], set()
    # gph500 charts hidden by the KMA gate at the last publication (the timetable history notes
    # when they leave it); from the stored state at the start, as an earlier run may have uploaded them.
    gate_waiting = ScheduleHistory.gate_waiting(rows.values()) if not local else set()
    last_publication = 0.
    publication_interval = getattr(args, "publish_interval_seconds", 20)
    # Private state is rewritten at most this often during a run. The final snapshot writes it and the private
    # manifest copy, which only the cleanup after it reads.
    state_interval = getattr(args, "state_interval_seconds", 180)
    last_drive_write, state_dirty, written_manifest = None, False, None
    remote = None
    source_monitor = None
    from public_charts.kma_gate import KmaReleaseGate
    kma_gate=KmaReleaseGate() if not local else None
    from public_charts.publish_order import PublishOrder
    publish_order = PublishOrder(report=lambda event: print(json.dumps(event), flush=True))
    r2 = r2_mode = None
    packs = "off"   # images of one publication interval stored as one R2 object
    if not local:
        from public_charts import r2 as r2_publication
        try:
            r2_mode, r2 = r2_publication.publisher_from_env()
        except ValueError as error:
            print(json.dumps({"event": "r2_disabled", "reason": str(error)}), flush=True)
        else:
            print(json.dumps({"event": "r2_publication", "mode": r2_mode}), flush=True)
            try:
                images = r2_publication.images_mode() if r2 else "off"
            except ValueError as error:
                images = "off"
                print(json.dumps({"event": "r2_images_disabled", "reason": str(error)}), flush=True)
            if images in ("dual", "only") and uploader is not None:
                uploader.mirror = r2_publication.ImageMirror(r2_publication.client_from_env)
                uploader.r2_only = images == "only"
                if images == "only":
                    use_r2_account()
                    try:
                        packs = r2_publication.packs_mode()
                    except ValueError as error:
                        print(json.dumps({"event": "r2_packs_disabled", "reason": str(error)}), flush=True)
            print(json.dumps({"event": "r2_images", "mode": images, "packs": packs}), flush=True)
    # KMA release times for the viewer's timetable, kept current in the background on R2.
    release_status = None
    schedule_history = None
    if r2:
        from public_charts.release_status import ReleaseStatus
        try:
            from public_charts import r2 as r2_client
            # Measured windows of the viewer's timetable (last 2 days), saved by the release thread.
            schedule_history = ScheduleHistory(r2_client.client_from_env())
            release_status = ReleaseStatus.from_env(history=schedule_history).start()
        except (KeyError, ValueError) as error:
            schedule_history = None
            print(json.dumps({"event": "kma_release_status_disabled", "reason": type(error).__name__}), flush=True)
    # Main-loop liveness for the scheduler, which cancels a run whose runner went silent.
    heartbeat = None
    if r2 and os.environ.get("GITHUB_RUN_ID"):
        from public_charts.heartbeat import CoordinatorHeartbeat
        try:
            heartbeat = CoordinatorHeartbeat.from_env(os.environ).start()
        except (KeyError, ValueError) as error:
            print(json.dumps({"event": "coordinator_heartbeat_disabled", "reason": type(error).__name__}), flush=True)

    def save_state():
        if local:
            write_json(output / "manifest.json", policy.public_manifest(list(rows.values())))
        else:
            store.write_json("state.json", {"schema_version": 1, "pipeline_version": policy.PIPELINE_VERSION,
                             "rows": list(rows.values()), "errors": errors[-40:],
                             "verified_cycles": sorted(verified_cycles),
                             **({"storage_failures": storage_failures.saved} if storage_failures.saved else {}),
                             **({"storage_layout": "balanced-v1", "storage_folders": store.storage_folders}
                                if len(drive_accounts) > 1 else {}),
                             "pending_delete_after": state.get("pending_delete_after", {})})

    def snapshot(final=False):
        nonlocal last_publication, publication_dirty, last_drive_write, state_dirty, order_recheck, written_manifest
        state_dirty = state_dirty or publication_dirty
        drive_due = final or last_drive_write is None or time.monotonic() - last_drive_write >= state_interval
        drive_failed = False
        if state_dirty and drive_due:
            try:
                save_state()
                state_dirty = False
            except ChartDriveError as error:
                # Mid-run state is a checkpoint; keep producing and retry at the next interval.
                # The final snapshot must succeed, because cleanup depends on it.
                if final or not error.transient:
                    raise
                drive_failed = True
                print(json.dumps({"event": "drive_state_deferred", "reason": error.reason,
                                  "http_status": error.http_status}), flush=True)
        account_budgets = {account: account_limit(account) - reserve_by_account[account] for account in accounts}
        kept, delete_ids = plan_cleanup(list(rows.values()), inventory, args.max_bytes, reserve_bytes,
                                       account_budgets=account_budgets if len(accounts) > 1 else None)
        # Images that would show a later lead before an earlier one still in progress wait,
        # briefly, outside the public manifest. The final snapshot releases everything.
        held = set() if final or local else publish_order.held(rows, publication_metrics.keys(), queue.unfinished_leads(),
                                                                uploading_keys)
        manifest = policy.public_manifest([row for row in kept if policy.row_key(row) not in held] if held else kept)
        # This process is the file's only writer, so the copy in memory saves parsing ~20 MB each time.
        previous = written_manifest if written_manifest is not None else read_json(args.manifest, {})
        if previous.get("charts") == manifest["charts"] and previous.get("models") == manifest["models"]:
            manifest = previous
        if final:
            store.write_json("manifest.json", manifest)
        if drive_due and not drive_failed:
            last_drive_write = time.monotonic()
        payload = manifest_bytes(manifest)
        write_bytes(args.manifest, payload)
        written_manifest = manifest
        write_json(work / "cleanup-plan.json", {"namespace": "cds-public-charts-v1", "folder_id": store.folder_id,
                   "manifest_sha256": hashlib.sha256(payload).hexdigest(), "delete_ids": delete_ids,
                   **({"storage_folders": store.storage_folders} if len(drive_accounts) > 1 else {})})
        if args.publish_incremental:
            publish_manifest(ROOT)
        status = None
        if r2:
            # Git stays authoritative during dual-write; R2 failures never stop production.
            status = r2_publication.safe_publish(r2, manifest, force=final)
        last_publication = time.monotonic()
        # The page reads the R2 index: images it does not list yet are not published (nor reported so),
        # and the next interval tries again.
        publication_dirty = not final and r2_mode == "required" and status in ("deferred", "failed")
        if publication_dirty:
            return kept, delete_ids
        now = datetime.now(timezone.utc)
        retained_keys = {policy.row_key(row) for row in manifest["charts"]}
        queue.mark_published(retained_keys)
        if schedule_history is not None:
            # Charts that waited for KMA become public now, whichever run uploaded them.
            schedule_history.note_released(rows, gate_waiting, retained_keys, now)
            gate_waiting.clear()
            gate_waiting.update(schedule_history.gate_waiting(kept))
        for entry_key, item in list(publication_metrics.items()):
            if entry_key not in retained_keys:
                continue
            event = {"event": "image_published", **item["target"], "product": item["product"],
                     "domain": item["domain"], "published_at": now.isoformat(),
                     "upload_seconds": item.get("upload_seconds", 0)}
            if schedule_history is not None:
                target = item["target"]
                schedule_history.note_published(target["model"], target["cycle"], target["hour"], item["product"],
                                                item["domain"], now)
            for source, label in (("observed_at", "ready_to_publish_seconds"),
                                  ("created_at", "encoded_to_publish_seconds"),
                                  ("source_last_modified_at", "source_last_modified_age_seconds")):
                if item.get(source):
                    event[label] = round(max(0, (now - datetime.fromisoformat(item[source])).total_seconds()), 3)
            event["observed_ready_over_15m"] = event.get("ready_to_publish_seconds", 0) > 900
            order_wait = publish_order.held_seconds(item["target"])
            if order_wait is not None:
                event["order_wait_seconds"] = order_wait
            print(json.dumps(event), flush=True)
        for entry_key in retained_keys:
            publication_metrics.pop(entry_key,None)
        # Check held images again at the next interval, even if nothing new arrives.
        order_recheck = bool(held)
        return kept, delete_ids

    class BudgetReached(Exception):
        pass

    def record(item, info):
        nonlocal image_bytes, publication_dirty
        model, cycle, hour = (item["target"][key] for key in ("model", "cycle", "hour"))
        if not local:
            verification_key = f"{model}/{cycle}"
            if len(accounts) > 1:
                verification_key += "/" + info.get("storage_account", "primary")
            if verification_key not in verified_cycles:
                try:
                    verify_public_url(*(r2_publication.pack_address(info["pack"]) if info.get("pack") else (info["url"],)))
                except (OSError, ValueError) as error:   # requests' errors are OSErrors
                    if not info.get("r2") and not info.get("pack"):
                        raise
                    raise ImageNotStored(item["key"], "transport") from error
                verified_cycles.add(verification_key)
            if info["file_id"] not in before_ids:
                image_bytes += int(info["size"])
                account_bytes[info.get("storage_account", "primary")] += int(info["size"])
                before_ids.add(info["file_id"])
        rows[item["key"]] = {"model": model, "cycle": cycle, "hour": hour,
                             "product": item["product"], "domain": item["domain"],
                             "render_version": policy.render_version(cycle,model,item["product"],item["domain"]),
                             **{key: info[key] for key in ("file_id", "url", "size", "sha256")},
                             **({"storage_account": info["storage_account"]} if "storage_account" in info else {}),
                             **{key: info[key] for key in ("r2", "pack") if info.get(key)}}
        fresh.add(item["key"])
        uploading_keys.discard(item["key"])
        storage_failures.stored(model, cycle, hour)
        publication_metrics[item["key"]] = item
        publication_dirty = True

    def upload_account(item):
        if uploader is not None and uploader.r2_only:
            return R2_ACCOUNT
        return store.account_for_key(item["key"]) if len(drive_accounts) > 1 else "primary"

    def reserve(item):
        nonlocal pending_bytes
        account = upload_account(item)
        if account_bytes[account] + pending_by_account[account] + item["size"] > account_limit(account):
            exception = UploadBudgetExceeded(item["size"])
            exception.storage_account = account
            raise exception
        pending_bytes += item["size"]
        pending_by_account[account] += item["size"]

    def release(item):
        nonlocal pending_bytes
        pending_bytes -= item["size"]
        pending_by_account[upload_account(item)] -= item["size"]

    def alias_source(item):
        return policy.key(item["target"]["model"], item["target"]["cycle"], item["target"]["hour"], *item["alias_of"])

    def skip_image(item, exception):
        """Go on without an image that R2 did not take, unless the storage itself fails."""
        if not isinstance(exception, ImageNotStored):
            return False
        target = item["target"]
        verdict = storage_failures.failed(target["model"], target["cycle"], target["hour"], exception.reason)
        if verdict == "storage":
            return False
        lost = {item["key"]}
        if verdict == "model":
            lost.update(waiting["key"] for waiting in stream.waiting if waiting["target"]["model"] == target["model"])
            stream.discard(lambda waiting: waiting["key"] in lost)
        uploading_keys.difference_update(lost)
        lost.update(alias["key"] for alias in pending_aliases if alias_source(alias) in lost)
        pending_aliases[:] = [alias for alias in pending_aliases if alias["key"] not in lost]
        queue.not_stored(target, lost)
        for name in storage_failures.resting:
            queue.rest(name, float("inf"))   # this run is done with it; a later run tries again
        errors.append({**target, "status": "error", "error": "ImageNotStored", "reason": exception.reason,
                       "chart_key": item["key"], "skipped": verdict})
        print(json.dumps(errors[-1]), flush=True)
        return True

    if packs != "off":
        stream = PackedUploads(uploader, reserve, release, record, skip_image, singles=packs == "dual",
                               interval=publication_interval, published_at=lambda: last_publication)
    else:
        stream = StreamingUploads(uploader, reserve, release, record, skip_image) if uploader else None

    def resolve_aliases():
        for item in list(pending_aliases):
            source = alias_source(item)
            if source in rows and source not in uploading_keys:
                record(item, rows[source])
                pending_aliases.remove(item)

    def tick(*, block=False):
        nonlocal reserve_bytes, budget_blocked, publication_dirty
        if heartbeat:
            heartbeat.beat()
        if stream:
            try:
                stream.poll(block=block)
            except UploadBudgetExceeded as exception:
                budget_blocked = True
                reserve_bytes = max(reserve_bytes, exception.size)
                account = getattr(exception, "storage_account", "primary")
                reserve_by_account[account] = max(reserve_by_account[account], exception.size)
                errors.append({"status": "budget", "error": str(exception), "storage_account": account})
                raise BudgetReached from None
        if remote:
            remote.tick()
        resolve_aliases()
        if kma_gate and kma_gate.poll(rows):
            publication_dirty=True
        # The images of a pack on its way belong to this publication.
        interval = publication_interval + (PACK_GRACE_SECONDS if stream and stream.sending else 0)
        if not local and (publication_dirty or order_recheck) and time.monotonic() - last_publication >= interval:
            snapshot()
        elif r2 and r2.due():
            r2_publication.safe_publish(r2, r2.latest)

    def consume(target, staged):
        model, cycle, hour = target["model"], target["cycle"], target["hour"]

        try:
            images, aliases, seen = [], [], set()
            for artifact in staged["artifacts"]:
                product, domain = artifact["product"], artifact["domain"]
                entry_key = policy.key(model, cycle, hour, product, domain)
                if entry_key not in policy.expected_keys(model, cycle, hour) or entry_key in seen:
                    raise ValueError("Unexpected renderer output")
                seen.add(entry_key)
                item = {**artifact, "key": entry_key, "target": target}
                if artifact["alias_of"]:
                    aliases.append(item)
                else:
                    path = Path(artifact["path"])
                    directory = child_path(model_workspace(work, model), "staged", cycle, f"{hour:03}")
                    if path.is_symlink() or not path.resolve().is_relative_to(directory.resolve()) or path.suffix != ".webp":
                        raise ValueError("Unsafe staged image")
                    images.append({**item, "path": path, "size": path.stat().st_size})
            if local:
                for item in images:
                    path = item["path"]
                    destination = output / "images" / model / path.name
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(path, destination)
                    record(item, {"file_id": item["key"], "url": destination.relative_to(output).as_posix(),
                                  "size": item["size"], "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
            elif model in storage_failures.resting:
                return   # drawn before its model came to rest
            else:
                uploading_keys.update(item["key"] for item in images)
                stream.enqueue(images)
            pending_aliases.extend(aliases)
            tick()
            while stream and stream.backlog > args.workers * 24:
                tick(block=True)
        except BaseException:
            save_state()
            raise
        if staged.get("partial"):
            return
        error = staged["error"]
        if error:
            errors.append({**target, "status": "pending" if error["pending"] else "error", "error": error["type"],
                           **{key: value for key, value in error.items() if key not in {"type", "pending"}}})
            print(json.dumps(errors[-1]), flush=True)
            if args.fail_fast and not error["pending"]:
                raise RuntimeError("Renderer failed: " + error["type"])
        else:
            print(json.dumps({**target, **staged["result"], "render_seconds": staged["render_seconds"],
                              "event": "render_finished", "prefetch_seconds": staged.get("prefetch_seconds", 0),
                              "publication_pending": bool(uploading_keys or publication_dirty),
                              "upload_workers": upload_workers,
                              "worker_peak_rss_mib":staged.get("worker_peak_rss_mib"),
                              "renderer_pid": staged["pid"]}), flush=True)

    def started(target, active):
        print(json.dumps({**target, "event": "render_started", "active_workers": active,
                          "work_class":"refresh" if queue.priority(target)[0] else "operational"}), flush=True)

    lease, sampler = LaptopLease(), ResourceSampler()
    memory_budget = WorkerMemoryBudget(args.workers)
    acquired = lease.acquire()
    batch_window=BatchWindow(minutes,adaptive=getattr(args,"adaptive_rollover",False) and not local
                            and not args.cycle and not args.hours and not args.force,
                            backlog_max_minutes=backlog_max_minutes(cpu_identity().get("cpu_model")))
    stop_reason = None
    if minutes and not local and getattr(args,"source_monitor",False):
        from public_charts.monitor import SourceMonitor
        source_monitor=SourceMonitor(queue,work)
        source_monitor.start()

    def can_schedule():
        nonlocal stop_reason
        if stop_reason is not None:
            return False
        if not acquired:
            stop_reason = "shared_laptop_lock"
            return False
        extra=batch_window.extend(queue.operational_waiting())
        if extra:
            if remote and not remote.disabled:
                remote.deadline+=extra
            print(json.dumps({"event":"batch_extended","reason":"ready_operational_backlog",
                              "extra_seconds":round(extra,1),"maximum_budget_minutes":batch_window.backlog_max_minutes}),flush=True)
        late=batch_window.admit(lambda:queue.fresh_cycle_waiting())
        if late:
            if remote and not remote.disabled:
                remote.deadline+=late
            print(json.dumps({"event":"batch_extended","reason":"fresh_cycle_at_rollover",
                              "extra_seconds":round(late,1),
                              "maximum_budget_minutes":LATE_INTAKE_MAX_MINUTES}),flush=True)
        if batch_window.deadline is not None and time.monotonic() >= batch_window.deadline+90:
            stop_reason = "time_budget"
            return False
        return True

    def refresh_plan():
        planned = resolve_plan(args.models, args.cycle, args.hours, start_cycle=args.start_cycle,
                               known_cycles=previous_cycles)
        print(json.dumps({"event": "plan_refreshed", "candidates": len(planned)}), flush=True)
        return planned

    if getattr(args,"remote_helper",False) and not local:
        from public_charts.artifacts import ArtifactError, GitHubArtifacts
        from public_charts.grib_stage import new_recorder
        from public_charts.remote import RemoteCoordinator, helper_model_config
        try:
            session = os.environ["GITHUB_RUN_ID"]+"-"+os.environ.get("GITHUB_RUN_ATTEMPT","1")
            code_sha = subprocess.check_output(["git","-c",f"safe.directory={ROOT.as_posix()}","rev-parse","HEAD"],
                                               cwd=ROOT,text=True).strip()
            runner = os.environ.get("HELPER_RUNNER") or "laptop"
            runner = runner if runner in {"laptop","github-hosted"} else "laptop"
            helper_models, trial_models = helper_model_config(runner,os.environ)
            if helper_models is not None:
                print(json.dumps({"event":"helper_models","models":sorted(helper_models),
                                  "trial_models":sorted(trial_models-helper_models)}),flush=True)
            remote = RemoteCoordinator(GitHubArtifacts(),session,code_sha,queue,work,consume,minutes=minutes,background=True,
                                       runner=runner,models=helper_models,trial_models=trial_models,relaunches=2,
                                       stage=new_recorder(),
                                       can_assign=lambda:not budget_blocked and acquired and
                                       (batch_window.deadline is None or time.monotonic()<batch_window.deadline))
            remote.start()
        except (ArtifactError,KeyError,ValueError,OSError,subprocess.SubprocessError) as error:
            print(json.dumps({"event":"helper_unavailable","error":type(error).__name__}),flush=True)
            remote = None

    print(json.dumps({"event": "runtime_profile", "workers": args.workers, "upload_workers": upload_workers,
                      "prepare_workers":0 if local else prepare_workers,"prepared_queue_limit":args.workers+(0 if local else prepare_workers),
                      "heavy_workers":memory_budget.snapshot()["heavy_workers"],
                      "resource_policy":"measured_worker_memory",
                      "cpu_capacity": cpu_capacity(), **cpu_identity(), "available_memory_mib": round(available_memory()/1024**2, 1) if available_memory() is not None else None,
                      "windows_available_memory_mib": round(windows_available_memory()/1024**2,1) if windows_available_memory() is not None else None,
                      "time_budget_minutes": minutes, "laptop_guard": lease.root is not None,
                      "same_model_parallelism": True, "source_refresh_seconds": getattr(args,"refresh_seconds",60),
                      "coordinator": "github", "helper_enabled": bool(remote and not remote.disabled),
                      "source_monitor_enabled":bool(source_monitor),"source_probe_interval_seconds":60,"source_probe_flowing_seconds":20,
                      "source_probe_workers":4,"source_probe_lookahead":4,
                      "automatic_cycle_check_delay_hours": policy.SOURCE_CHECK_DELAY.total_seconds()/3600,
                      "cycle_check_delay_hours_by_model": {model: policy.source_check_delay(model).total_seconds()/3600
                                                            for model in args.models},
                      "publication_interval_seconds": publication_interval, "streaming_images": not local,
                      "latency_policy":"20261118-rollover-v3","seasonal_upper_download":True,
                      "scheduling_policy":"operational-first-newest-ready-cycle",
                      "partial_field_cache":True,"unstarted_lease_rebalance":True,
                      "cleanup_workers":12,"cleanup_submission_budget_seconds":90,
                      "current_precipitation_first":True,"prepared_cache_max_mib":512,
                      "prepared_cache_ttl_hours":24,"batch_drain_seconds":90,
                      "adaptive_batch_max_minutes":30 if batch_window.adaptive else minutes,
                      "late_intake_max_minutes":LATE_INTAKE_MAX_MINUTES if batch_window.adaptive else minutes,
                      "backlog_max_minutes":batch_window.backlog_max_minutes if batch_window.adaptive else minutes}), flush=True)
    sampler.start()
    failure = None
    try:
        execute_leads(queue, work, args.workers, consume, force=args.force,
                      raw_override=args.cache_root, started=started, can_schedule=can_schedule,
                      refresh=refresh_plan if minutes else None,
                      refresh_seconds=getattr(args, "refresh_seconds", 60),
                      idle_seconds=max(120, minutes * 60), streaming=not local, prefetch=not local,
                      progress=lambda event: print(json.dumps(event), flush=True), on_idle=tick,
                      cleanup_staged=False,keep_alive=remote.keep_alive if remote else None,
                      can_prepare=lambda:batch_window.deadline is None or time.monotonic()<batch_window.deadline-90,
                      memory_budget=memory_budget,prepare_workers=prepare_workers)
    except BudgetReached:
        pass
    except BaseException as exception:
        failure = exception
    finally:
        if source_monitor:
            source_monitor.stop.set()
        if remote:
            remote.close()
        try:
            if uploader:
                stream.finish()
            while stream:
                tick(block=True)
        except BudgetReached:
            pass
        except BaseException as exception:
            failure = failure or exception
        if uploader:
            stream.close()
            uploader.close()
        if source_monitor:
            source_monitor.close()
        if kma_gate:
            kma_gate.close()
            kma_gate.poll(rows)
        if release_status:
            release_status.close()
        if heartbeat:
            heartbeat.close()
        cleanup_staging(work, args.models)
        resolve_aliases()
        lease.close()
        resource_usage = {**sampler.finish(),**memory_budget.summary()}
        save_state()
        # The state was just saved; the final snapshot need not write it again.
        state_dirty = False
        if not local:
            kept, delete_ids = snapshot(final=True)
        if schedule_history is not None:
            # The release thread, which saves the timetable history, stopped above: keep what the
            # final publication noted (12-23: runs ending this way left their last lead unrecorded).
            try:
                schedule_history.save()
            except Exception as error:
                print(json.dumps({"event": "schedule_history_failed", "error": type(error).__name__,
                                  "message": str(error)[:200]}), flush=True)
    if failure is not None:
        print(json.dumps({"event": "production_failed", "error": type(failure).__name__,
                          "chart_key": getattr(failure, "chart_key", None),
                          "http_status": getattr(failure, "http_status", None),
                          "reason": getattr(failure, "reason", None),
                          "transport_error_type": getattr(failure, "error_type", None),
                          "rendered_leads": counts, **resource_usage}), flush=True)
        raise failure
    if local:
        manifest = policy.public_manifest(list(rows.values()))
        write_json(output / "manifest.json", manifest)
        cards = "".join(f'<figure><figcaption>{html.escape(policy.row_key(row))}</figcaption>'
                        f'<img style="max-width:100%" src="{html.escape(row["url"])}"></figure>'
                        for row in rows.values())
        (output / "index.html").write_text('<!doctype html><meta charset="utf-8"><title>Public chart preview</title>' + cards, encoding="utf-8")
        print(f"Local preview: {output / 'index.html'}")
        return int(any(row["status"] == "error" for row in errors))
    print(json.dumps({"rendered_leads": counts, "retained_bytes": policy.unique_bytes(kept),
                      "retained_bytes_by_account": {account: policy.unique_bytes(row for row in kept
                          if row.get("storage_account", "primary") == account) for account in accounts},
                      "pending_delete_files": len(delete_ids), "budget_wait": budget_blocked,
                      "stop_reason": stop_reason,"batch_extra_seconds":batch_window.extra_seconds,"batch_late_seconds":round(batch_window.late_seconds,1),
                      **({"r2_image_writes": uploader.mirror.writes, "r2_image_failures": uploader.mirror.failures,
                          "r2_image_bytes": uploader.mirror.bytes, "r2_only": uploader.r2_only,
                          "r2_packs": uploader.mirror.packs, "r2_packed_images": uploader.mirror.packed,
                          "r2_pack_failures": uploader.mirror.pack_failures,
                          "drive_fallbacks": uploader.drive_fallbacks} if uploader and uploader.mirror else {}),
                      **resource_usage, "errors": errors[-40:]}))
    return int(any(row["status"] == "error" for row in errors))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    from public_charts.storage import balanced_enabled
    default_models = [model for model in policy.RETENTION if model != "icon" or balanced_enabled()]
    parser.add_argument("--models", nargs="+", choices=policy.RETENTION, default=default_models)
    parser.add_argument("--cycle")
    parser.add_argument("--start-cycle", help="Never produce initialization cycles before this UTC YYYYMMDDHH")
    parser.add_argument("--hours", nargs="+", type=int)
    parser.add_argument("--max-leads", type=int, default=2)
    parser.add_argument("--workers", choices=("auto", "1", "2", "3", "4", "5"), default="auto",
                        help="Separate renderers, capped by available CPU and memory")
    parser.add_argument("--upload-workers", type=int, choices=(1, 2, 3, 4), default=3)
    parser.add_argument("--prepare-workers", type=int, choices=(1, 2, 3, 4), default=4,
                        help="Concurrent source downloads/preparations; memory-gated like renders")
    parser.add_argument("--time-budget-minutes", type=float, default=0,
                        help="Continuously refresh ready work until the dispatch budget expires")
    parser.add_argument("--adaptive-rollover",action="store_true",
                        help="Extend one automatic batch for ready operational work, at most 30 minutes")
    parser.add_argument("--publish-incremental", action="store_true", help="Push each completed lead's verified manifest")
    parser.add_argument("--publish-interval-seconds", type=float, default=20,
                        help="Coalesce completed-image URL publication without waiting for an entire lead")
    parser.add_argument("--refresh-seconds", type=float, default=60)
    parser.add_argument("--state-interval-seconds", type=float, default=180,
                        help="Minimum spacing of private state writes (two R2 objects each); the final snapshot always "
                             "writes. A run lost without one redraws at most this much")
    parser.add_argument("--no-source-monitor",dest="source_monitor",action="store_false",default=True,
                        help="Use validated preparation directly without background discovery")
    parser.add_argument("--max-bytes", type=int, default=policy.MAX_IMAGE_BYTES)
    parser.add_argument("--manifest", type=Path, default=MANIFEST_PATH)
    parser.add_argument("--workdir", type=Path, default=ROOT / "outputs/public-charts-work")
    parser.add_argument("--cache-root", help="Only for explicit local preview; production scratch is isolated")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--local", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--remote-helper",action="store_true",help="GitHub-only coordinator with an optional compute helper")
    parser.add_argument("--fail-fast", action="store_true")
    parser.add_argument("--check-drive", action="store_true")
    parser.add_argument("--finalize-cleanup", action="store_true")
    args = parser.parse_args()
    args.workers = worker_count(args.workers, local=args.local,
                                extra_slot=os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted")
    if not 1 <= args.publish_interval_seconds <= 60 or not 5 <= args.refresh_seconds <= 120:
        parser.error("Publication must use 1-60 seconds and source-plan refresh 5-120 seconds")
    if not 0 <= args.state_interval_seconds <= 300:
        parser.error("Drive state writes must be spaced 0-300 seconds")
    if not 0 <= args.time_budget_minutes <= 30 or args.time_budget_minutes and (args.force or args.local):
        parser.error("Continuous production allows 0-30 minutes; force and local mode require a bounded batch")
    if args.cache_root and args.workers != 1 or args.local and args.publish_incremental:
        parser.error("A local cache override requires one worker; local mode cannot publish to Git")
    if args.remote_helper and (args.local or args.force or not args.time_budget_minutes):
        parser.error("A compute helper requires non-forced continuous production")
    if args.max_leads < 1 or args.max_bytes < 1 or args.cache_root and not args.local:
        parser.error("Invalid batch/budget; cache-root is local-only")
    if args.check_drive or args.finalize_cleanup:
        from public_charts.storage import production_store
        store = production_store()
        if args.check_drive:
            store.verify_account_and_folder()
            if getattr(store, "detached", False):
                print("Drive is detached: images and private state are R2-only; no Drive access.")
                return 0
            print("Dedicated Drive account and owned folder verified; no files changed.")
            if hasattr(store, "quota_summary"):
                print(json.dumps({"storage_quota": store.quota_summary()}))
            return 0
        from public_charts_publish import git_manifest_enabled
        if git_manifest_enabled():
            published = json.loads(subprocess.check_output(["git", "-c", f"safe.directory={ROOT.as_posix()}", "show",
                                                            "origin/main:data/public_charts_manifest.json"], cwd=ROOT))
        else:
            # The publish step ran with a required R2 publication of exactly this manifest.
            published = read_json(args.manifest, {})
        count = finalize_cleanup(store, read_json(args.manifest, {}),
                                 read_json(args.workdir / "cleanup-plan.json", {}), published)
        print(f"Permanently removed {count} superseded managed images after publication.")
        return 0
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
