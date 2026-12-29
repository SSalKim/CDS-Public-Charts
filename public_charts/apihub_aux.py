"""The KMA APIHUB keys: which one a request uses (12-19 and 12-26, user).

The main key (``KMA_APIHUB_AUTH_KEY``, apihub-pub, 50 GB/day) is kept for the ECMWF gb1 files. A general
account (``KMA_APIHUB_AUTH_KEY_2``, host ``KMA_APIHUB_HOST_2`` = apihub.kma.go.kr, 5 GB/day) carries the
tiny APIs: the KIM box API (Meteogram and verification upper air) and the ASOS/radiosonde observations.
Without the second key everything uses the main key and host as before. Keys never reach a log.

A second apihub-pub key (``KMA_APIHUB_AUTH_KEY_BACKUP``) takes over the ECMWF files when the main one is
refused: on 12-26 the hub showed 39 of 50 GB used before 00Z, which needs 11.7 GB. It has no right to KIM and
``sts_ta`` and cannot apply for them, so when the general account's daily limit is spent the small APIs go to
the main key instead (12-26, user).

On 12-27 the hub did not reset its counters at midnight and both of those keys stayed refused. With
``KMA_APIHUB_SMALL_BACKUP=on`` (user, for the time being) the small APIs may use the backup key as the last one;
it reads ASOS and the soundings, not ``sts_ta``, and KIM only once its account has applied for the box API.
"""
import json
import os
import threading
import time
from urllib.parse import urlsplit

import requests

MAIN_HOST = "apihub-pub.kma.go.kr"
DEFAULT_AUX_HOST = "apihub.kma.go.kr"
PUB_KEYS = ("KMA_APIHUB_AUTH_KEY", "KMA_APIHUB_AUTH_KEY_BACKUP")
NOT_QUOTA = ("신청", "도메인")   # words of a 403 that is not about the daily limit
REFUSED = (401, 403)    # key unknown or expired; daily quota spent, or a product the key has not applied for
SPENT_SECONDS = 600     # a small-API key whose daily limit is spent is left alone this long
_spent = {}             # {key: time.monotonic() when it is asked again}


class Reach:
    """Whether APIHUB's hosts answer from this machine. Some hosted runners cannot connect at all: every request
    then ends in a ConnectTimeout, 10 s each and tried 3 or 4 times, and the guidance spent 9 minutes on KIM and
    ECMWF while AIFS waited its turn (12-29 12Z). After FAILURES of them in a row nobody asks that host for
    REST_SECONDS; the first request after that decides whether it rests again."""

    FAILURES, REST_SECONDS = 3, 180

    def __init__(self, *, clock=time.monotonic, emit=None):
        self.clock, self.lock = clock, threading.Lock()
        self.emit = emit or (lambda event: print(json.dumps(event), flush=True))
        self.failures, self.until = {}, {}

    def resting(self, host):
        with self.lock:
            return self.clock() < self.until.get(host, float("-inf"))

    def failed(self, host, error):
        """A request that got no answer; only a connection that was never made counts."""
        if not isinstance(error, requests.exceptions.ConnectTimeout):
            return
        with self.lock:
            self.failures[host] = self.failures.get(host, 0) + 1
            rest = self.failures[host] >= self.FAILURES and self.clock() >= self.until.get(host, float("-inf"))
            if rest:
                self.until[host] = self.clock() + self.REST_SECONDS
        if rest:
            self.emit({"event": "apihub_unreachable", "host": host, "rest_seconds": self.REST_SECONDS})

    def get(self, session, url, **request):
        """``session.get`` unless the host rests: then a SourceDeferred, so the caller goes on with other work."""
        from .sources import SourceDeferred
        host = urlsplit(url).hostname
        if self.resting(host):
            raise SourceDeferred("apihub_unreachable")
        try:
            response = session.get(url, **request)
        except requests.RequestException as error:
            self.failed(host, error)
            raise
        self.answered(host)
        return response

    def answered(self, host):
        with self.lock:
            self.failures.pop(host, None)
            self.until.pop(host, None)


def aux_key():
    return (os.environ.get("KMA_APIHUB_AUTH_KEY_2") or "").strip()


def small_key():
    """The key for the small APIs: the auxiliary one when set, else the main one."""
    return aux_key() or (os.environ.get("KMA_APIHUB_AUTH_KEY") or "").strip()


def _different(keys):
    return [key for index, key in enumerate(keys) if key and key not in keys[:index]]


def pub_keys():
    """The apihub-pub keys for the ECMWF files, in the order they are used."""
    return _different([(os.environ.get(name) or "").strip() for name in PUB_KEYS])


def small_keys():
    """The keys for the small APIs, in the order they are used: the general account, then the main key, then the
    backup key while ``KMA_APIHUB_SMALL_BACKUP`` is on."""
    names = PUB_KEYS if os.environ.get("KMA_APIHUB_SMALL_BACKUP") == "on" else PUB_KEYS[:1]
    return _different([aux_key(), *((os.environ.get(name) or "").strip() for name in names)])


def key_list(keys):
    """A list of one key or several."""
    return [key for key in ([keys] if isinstance(keys, str) else keys or []) if key]


def ask(get, keys, emit=None):
    """``get(key)`` with the first of ``keys`` that APIHUB does not refuse. A refused key leaves the list; the
    last one stays, and its answer is the caller's. The event holds what the hub said, as a 403 is a spent
    limit as well as a product without a right to it."""
    while True:
        response = get(keys[0])
        if response.status_code not in REFUSED:
            return response
        event = {"event": "apihub_key_refused", "status": response.status_code, "keys_left": len(keys) - 1,
                 "message": message(response, keys)}
        emit(event) if emit else print(json.dumps(event, ensure_ascii=False), flush=True)
        if len(keys) < 2:
            return response
        response.close()
        del keys[0]


def refusal(response, keys):
    """What an HTTP 403 says, e.g. ``일반사용자용 도메인입니다.``; "" for any other answer."""
    return message(response, keys) if response.status_code == 403 else ""


def message(response, keys):
    """The hub's words in an answer without data, with the keys hidden; "" when they do not arrive."""
    try:
        body = response.content
    except requests.RequestException:   # its text can hold the request URL
        return ""
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        text = body.decode("euc-kr", errors="replace")
    try:
        text = str(json.loads(text)["result"]["message"])
    except (ValueError, KeyError, TypeError):
        pass
    return hide(" ".join(text.split()), keys)[:160]


def ask_small(get, keys, emit=None):
    """``get(key)`` with the first key, and with the next one only when the daily limit is spent (user): not after
    a timeout, a server error or an unknown key, nor when a 403 is about the product or the host. A spent key is
    asked again after ``SPENT_SECONDS``, so a reset limit is noticed; the last key is always asked."""
    now = time.monotonic()
    for key in [key for key in keys[:-1] if _spent.get(key, now) <= now] + keys[-1:]:
        response = get(key)
        if key == keys[-1] or response.status_code != 403:
            return response
        text = refusal(response, keys)
        if any(word in text for word in NOT_QUOTA):
            return response
        response.close()
        _spent[key] = time.monotonic() + SPENT_SECONDS
        event = {"event": "apihub_quota_spent", "message": text}
        emit(event) if emit else print(json.dumps(event, ensure_ascii=False), flush=True)


def hide(text, keys):
    for key in filter(None, keys):
        text = text.replace(key, "***")
    return text


def rehost(url, key):
    """``url`` on the auxiliary host when ``key`` is the auxiliary key, else unchanged."""
    secondary = aux_key()
    if secondary and key == secondary and MAIN_HOST in url:
        return url.replace(MAIN_HOST, (os.environ.get("KMA_APIHUB_HOST_2") or "").strip() or DEFAULT_AUX_HOST, 1)
    return url
