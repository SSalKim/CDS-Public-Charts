"""Read-only Google Cloud Storage client for the WeatherNext 3 buckets (12-23).

Actions logs are public: error texts are scrubbed of the service account and the project, and a failed
connection is reported by its class only.
"""
import json
import re
from urllib.parse import quote

API = "https://storage.googleapis.com/storage/v1/b/"
SCOPE = "https://www.googleapis.com/auth/devstorage.read_only"
TIMEOUT = (15, 120)


def key_info(text):
    try:
        return json.loads(text)
    except ValueError:
        raise SystemExit("GCP_SA_KEY is not a JSON key") from None


def session(info, connections=8):
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2 import service_account
    from requests.adapters import HTTPAdapter
    opened = AuthorizedSession(service_account.Credentials.from_service_account_info(info, scopes=[SCOPE]))
    opened.mount("https://", HTTPAdapter(pool_connections=2, pool_maxsize=connections))
    return opened


class GcsError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def scrubber(info, project):
    secrets = sorted({value for value in (project, info.get("project_id"), info.get("client_email"),
                                          info.get("client_id"), info.get("private_key_id")) if value},
                     key=len, reverse=True)

    def scrub(text):
        for secret in secrets:
            text = text.replace(secret, "***")
        return re.sub(r"[\w.+-]+@[\w.-]+", "***", text)
    return scrub


class Bucket:
    def __init__(self, session, name, project, scrub):
        self.session, self.name, self.project, self.scrub = session, name, project, scrub

    def get(self, path, params=None, **options):
        params = {**(params or {}), **({"userProject": self.project} if self.project else {})}
        try:
            response = self.session.get(API + self.name + "/o" + path, params=params, timeout=TIMEOUT, **options)
        except Exception as error:
            raise GcsError(type(error).__name__) from None  # its text may hold the URL
        if response.status_code not in (200, 206):
            try:
                message = response.json()["error"]["message"]
            except Exception:
                message = response.text
            raise GcsError(f"HTTP {response.status_code}: {self.scrub(message)[:400]}", response.status_code)
        return response

    def list(self, prefix, delimiter="/", limit=20000):
        """(sub-prefixes, [(name, bytes, updated)]) under a prefix."""
        prefixes, items, token = [], [], None
        while True:
            params = {"prefix": prefix, "maxResults": 1000,
                      "fields": "nextPageToken,prefixes,items(name,size,updated)"}
            if delimiter:
                params["delimiter"] = delimiter
            if token:
                params["pageToken"] = token
            page = self.get("", params).json()
            prefixes += page.get("prefixes", [])
            items += [(item["name"], int(item["size"]), item["updated"]) for item in page.get("items", [])
                      if not item["name"].endswith("/")]  # folder markers
            token = page.get("nextPageToken")
            if not token or len(items) + len(prefixes) >= limit:
                return prefixes, items

    def read(self, name, cap):
        size = int(self.get("/" + quote(name, safe=""), {"fields": "size"}).json()["size"])
        if size > cap:
            raise GcsError(f"{size} bytes is over the {cap} byte cap")
        return self.get("/" + quote(name, safe=""), {"alt": "media"}).content

    def open(self, name):
        """The object as an unread response: read ``raw`` and close it."""
        return self.get("/" + quote(name, safe=""), {"alt": "media"}, stream=True)
