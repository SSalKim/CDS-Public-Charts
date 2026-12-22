"""Runs the WeatherNext 3 member averages next to Google's bucket (us-east1), as a Cloud Run job (12-23, user).

The 64 members on pressure levels are read inside us-east1, where the transfer costs nothing, and only the Asian
averages leave Google. ``check`` tells what the service account may do there and changes nothing.
Actions logs are public: every answer is scrubbed of the project and the account.
"""
from . import gcs

SCOPE = "https://www.googleapis.com/auth/cloud-platform"
REGION = "us-east1"
NEEDED = ("run.jobs.create", "run.jobs.run", "run.jobs.get", "run.executions.get", "serviceusage.services.use")
TIMEOUT = (15, 60)


def session(info):
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2 import service_account
    return AuthorizedSession(service_account.Credentials.from_service_account_info(info, scopes=[SCOPE]))


def answer(http, scrub, method, url, **options):
    """(status, parsed body or {}, error text without the project or the account)."""
    try:
        response = http.request(method, url, timeout=TIMEOUT, **options)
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
    return response.status_code, {}, scrub(" ".join([*reasons, str(error.get("message", ""))]))[:300]


def check(http, project, account, scrub, emit):
    """Which services are on and which of the needed permissions the account holds. Reads only."""
    status, body, error = answer(http, scrub, "POST",
                                 f"https://cloudresourcemanager.googleapis.com/v1/projects/{project}:testIamPermissions",
                                 json={"permissions": list(NEEDED)})
    emit({"event": "cloud_check", "what": "project", "status": status, "error": error,
          "missing": sorted(set(NEEDED) - set(body.get("permissions", []))) if status == 200 else None})
    status, _, error = answer(http, scrub, "GET",
                              f"https://run.googleapis.com/v2/projects/{project}/locations/{REGION}/jobs")
    emit({"event": "cloud_check", "what": "cloud_run", "status": status, "error": error})
    status, body, error = answer(http, scrub, "POST",
                                 f"https://iam.googleapis.com/v1/projects/{project}/serviceAccounts/{account}:testIamPermissions",
                                 json={"permissions": ["iam.serviceAccounts.actAs"]})
    emit({"event": "cloud_check", "what": "act_as_itself", "status": status, "error": error,
          "allowed": bool(body.get("permissions")) if status == 200 else None})


def run_check(key, project, emit):
    info = gcs.key_info(key)
    project = info["project_id"] if not project else project
    check(session(info), project, info["client_email"], gcs.scrubber(info, project), emit)
    return 0
