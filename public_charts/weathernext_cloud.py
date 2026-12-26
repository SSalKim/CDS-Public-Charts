"""Runs the WeatherNext 3 member averages next to Google's bucket (us-east1), as a Cloud Run job (12-23, user).

The 64 members on pressure levels are read inside us-east1, where the transfer costs nothing, and only the Asian
averages leave Google (weathernext_upper.py). ``check`` tells what the service account may do there and changes
nothing; ``run`` creates the job once, starts one execution and waits for it. An idle job costs nothing.

The job runs a public Python image and fetches this public repository at the starting commit, so no image has to be
built or stored. Each task gets addresses signed for its own output objects: no R2 key goes to Google.
Actions logs are public: every answer is scrubbed of the project (its name and number) and the account.
"""
import json
import re
import time

from . import gcs, r2_keys

SCOPE = "https://www.googleapis.com/auth/cloud-platform"
REGION = "us-east1"
JOB = "weathernext-upper"
MODEL = "weathernext"
IMAGE = "docker.io/library/python:3.12-slim"
REPOSITORY = "SSalKim/CDS-Public-Charts"
CPUS, MEMORY_GIB = 1, 2
# One CPU: with four a lead took as long (113 s, 6.6 GB), so the transfer sets the pace, not the arithmetic.
TASKS = 38                      # one lead each, all at once; the 15 s start-up costs less than waiting
TASK_SECONDS = 600              # with one retry this bounds a runaway run to about 1 USD
# us-east1 Cloud Run jobs, 12-23: per vCPU second, per GiB second. Free: 240,000 vCPU s and 450,000 GiB s a month.
CPU_PRICE, MEMORY_PRICE = 0.000018, 0.000002
READ_PRICE = 0.0004 / 1000      # per object read of the requester-pays bucket
EGRESS_PRICE = 0.12             # per GiB leaving Google
FREE_CPU_SECONDS, FREE_GIB_SECONDS = 240_000, 450_000
TIMEOUT = (15, 60)
DONE = ("SUCCEEDED", "FAILED", "CANCELLED")
SETUP = ("pip install -q --root-user-action=ignore numpy==2.3.1 requests==2.32.4 zstandard==0.26.0 && "
         "python -c \"import io,os,tarfile,urllib.request as u;"
         "tarfile.open(fileobj=io.BytesIO(u.urlopen('https://codeload.github.com/" + REPOSITORY + "/tar.gz/'+os.environ['COMMIT']).read()))"
         ".extractall('/tmp/code',filter='data')\" && cd /tmp/code/* && exec python -m public_charts.weathernext_upper")


def chart_leads():
    """The leads with charts (sources.forecast_hours of the 6-hourly models) that the model has: from +6 h."""
    return [*range(6, 85, 6), 90, 96, *range(108, 361, 12)]


def session(info):
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2 import service_account
    return AuthorizedSession(service_account.Credentials.from_service_account_info(info, scopes=[SCOPE]))


class CloudRun:
    def __init__(self, http, project, account, scrub, *, sleep=time.sleep):
        self.http, self.project, self.account, self.known, self.sleep = http, project, account, scrub, sleep
        self.root = "https://run.googleapis.com/v2/"
        self.parent = f"projects/{project}/locations/{REGION}"

    def scrub(self, text):
        return re.sub(r"\d{9,}", "***", self.known(text))   # Google names the project by its number too

    def ask(self, method, path, **options):
        """(status, parsed body or {}, error text that may be printed)."""
        try:
            response = self.http.request(method, self.root + path, timeout=TIMEOUT, **options)
        except Exception as error:
            return None, {}, type(error).__name__   # its text may hold the URL
        try:
            body = response.json()
        except ValueError:
            body = {}
        if response.status_code == 200:
            return 200, body, None
        error = body.get("error", {}) if isinstance(body, dict) else {}
        reasons = [detail["reason"] for detail in error.get("details", []) if isinstance(detail, dict) and detail.get("reason")]
        return response.status_code, {}, self.scrub(" ".join([*reasons, str(error.get("message", ""))]))[:300]

    def need(self, method, path, **options):
        status, body, error = self.ask(method, path, **options)
        if status != 200:
            raise SystemExit(f"Cloud Run {method} failed: {status} {error}")
        return body

    def wait(self, operation, seconds=120):
        until = time.monotonic() + seconds
        while not operation.get("done"):
            if time.monotonic() > until:
                raise SystemExit("Cloud Run did not finish an operation in time")
            self.sleep(3)
            operation = self.need("GET", operation["name"])
        if operation.get("error"):
            raise SystemExit("Cloud Run: " + self.scrub(str(operation["error"].get("message", "")))[:300])

    def template(self, tasks=TASKS):
        return {"template": {"taskCount": tasks, "parallelism": 0, "template": {
            "serviceAccount": self.account, "maxRetries": 1, "timeout": f"{TASK_SECONDS}s",
            "containers": [{"image": IMAGE, "command": ["bash", "-c", SETUP],
                            "resources": {"limits": {"cpu": str(CPUS), "memory": f"{MEMORY_GIB}Gi"}}}]}}}

    def prepare(self):
        """Creates the job, or brings an existing one to this module's settings."""
        name = f"{self.parent}/jobs/{JOB}"
        status, _, error = self.ask("GET", name)
        if status == 200:
            self.wait(self.need("PATCH", name, json=self.template()))
        elif status == 404:
            self.wait(self.need("POST", f"{self.parent}/jobs", params={"jobId": JOB}, json=self.template()))
        else:
            raise SystemExit(f"Cloud Run is not ready: {status} {error}")
        return name

    def start(self, name, cycle, commit, targets, reports, tasks, verify=False):
        variables = {"BILLING_PROJECT": self.project, "CYCLE": cycle, "COMMIT": commit,
                     "TARGETS": json.dumps(targets), "REPORTS": json.dumps(reports), **({"FIELDS_OF": "verify"} if verify else {})}
        body = {"overrides": {"taskCount": tasks, "containerOverrides": [
            {"env": [{"name": key, "value": value} for key, value in variables.items()]}]}}
        return self.need("POST", f"{name}:run", json=body)["metadata"]["name"]

    def finish(self, execution, emit, seconds):
        until, last = time.monotonic() + seconds, None
        while True:
            state = self.need("GET", execution)
            seen = tuple(state.get(key, 0) for key in ("runningCount", "succeededCount", "failedCount"))
            if seen != last:
                emit({"event": "upper_run", "running": seen[0], "succeeded": seen[1], "failed": seen[2]})
                last = seen
            if state.get("completionTime"):
                return state
            if time.monotonic() > until:
                self.ask("POST", f"{execution}:cancel", json={})
                raise SystemExit("The run took too long and was cancelled")
            self.sleep(10)

    def tasks(self, execution):
        return self.need("GET", f"{execution}/tasks", params={"pageSize": 100}).get("tasks", [])


def moment(text):
    from datetime import datetime
    return datetime.fromisoformat(re.sub(r"\.\d+", "", text).replace("Z", "+00:00"))


def cost(tasks, infos, stored_bytes):
    """What the run cost at list price, in USD, with the seconds it is computed from."""
    busy = sum((moment(task["completionTime"]) - moment(task["startTime"])).total_seconds()
               for task in tasks if task.get("startTime") and task.get("completionTime"))
    parts = {"cpu": busy * CPUS * CPU_PRICE, "memory": busy * MEMORY_GIB * MEMORY_PRICE,
             "reads": sum(info["objects"] for info in infos) * READ_PRICE, "egress": stored_bytes / 2 ** 30 * EGRESS_PRICE}
    return {"task_seconds": round(busy), **{name: round(value, 4) for name, value in parts.items()},
            "usd": round(sum(parts.values()), 3)}


def month_cost(runs):
    """USD of a month's runs (each with task_seconds, objects and bytes) after the free compute time."""
    seconds, objects, size = (sum(run[name] for run in runs) for name in ("task_seconds", "objects", "bytes"))
    return (max(0, seconds * CPUS - FREE_CPU_SECONDS) * CPU_PRICE + max(0, seconds * MEMORY_GIB - FREE_GIB_SECONDS) * MEMORY_PRICE
            + objects * READ_PRICE + size / 2 ** 30 * EGRESS_PRICE)


def check(cloud, emit):
    status, body, error = cloud.ask("GET", f"{cloud.parent}/jobs")
    emit({"event": "cloud_check", "status": status, "error": error, "jobs": len(body.get("jobs", [])) if status == 200 else None})
    return status == 200


def run(cloud, storage, cycle, commit, leads, emit, *, minutes=30, tasks=TASKS, name=None, key=r2_keys.STATE_CHART_FIELDS, verify=False):
    """One cycle's averages, stored privately under ``key``. Returns the cost record. No value is printed. ``name``: the job
    when it is prepared already; ``verify``: the verification's fields only (weathernext_past.py)."""
    from . import weathernext_upper
    started = time.monotonic()
    keys = {lead: key(MODEL, cycle, lead) for lead in leads}
    targets = [[lead, storage.signed_put(address, minutes * 60 + 600)] for lead, address in keys.items()]
    name = name or cloud.prepare()
    count = min(tasks, len(leads))
    errors = [r2_keys.STATE_CHART_ERROR(MODEL, cycle, f"{task:02}") for task in range(count)]
    for key in errors:
        storage.delete(key)
    execution = cloud.start(name, cycle, commit, targets, [storage.signed_put(key, minutes * 60 + 600) for key in errors], count, verify)
    state = cloud.finish(execution, emit, minutes * 60)
    ran = cloud.tasks(execution)
    for task in ran:
        result = task.get("lastAttemptResult", {})
        if result.get("exitCode") or result.get("status", {}).get("message"):
            emit({"event": "upper_task_failed", "exit": result.get("exitCode"),
                  "error": cloud.scrub(str(result.get("status", {}).get("message", "")))[:300]})
    if state.get("failedCount") or state.get("succeededCount", 0) != count:
        for condition in state.get("conditions", []):
            if condition.get("message"):
                emit({"event": "upper_condition", "type": condition.get("type"), "error": cloud.scrub(condition["message"])[:300]})
        for task, key in enumerate(errors):
            reason = storage.get(key)
            if reason:
                emit({"event": "upper_task_reason", "task": task, "error": cloud.scrub(reason.decode(errors="replace"))[:300]})
                storage.delete(key)
        raise SystemExit("The averages are incomplete")
    infos, stored = [], 0
    for lead, key in keys.items():
        body = storage.get(key, max_bytes=100_000_000)
        infos.append(weathernext_upper.unpack(body)[1])
        stored += len(body)
        emit({"event": "upper_lead", **infos[-1], "megabytes": round(len(body) / 1e6, 1)})
    total = {"event": "upper_cost", "cycle": cycle, "leads": len(leads), "minutes": round((time.monotonic() - started) / 60, 1),
             "gigabytes": round(sum(info["gigabytes"] for info in infos), 1), **cost(ran, infos, stored),
             "objects": sum(info["objects"] for info in infos), "bytes": stored}
    seconds = sum(info["seconds"] for info in infos)
    total["share_to_240h"] = round(sum(info["seconds"] for info in infos if info["lead"] <= 240) / seconds, 3)
    emit(total)
    return total


def cloud_from_env(env):
    info = gcs.key_info((env.get("GCP_SA_KEY") or "").strip())
    project = (env.get("GCP_PROJECT_ID") or "").strip() or info["project_id"]
    return CloudRun(session(info), project, info["client_email"], gcs.scrubber(info, project))


def main(command, env, emit, *, cycle=None, leads=None):
    from . import r2
    cloud = cloud_from_env(env)
    if command == "weathernext-cloud-check":
        return 0 if check(cloud, emit) else 1
    if not re.fullmatch(r"\d{8}(00|06|12|18)", cycle or ""):
        raise SystemExit("weathernext-upper needs --cycle YYYYMMDDHH")
    run(cloud, r2.state_client_from_env(env), cycle, env["GITHUB_SHA"], leads or chart_leads(), emit)
    return 0
