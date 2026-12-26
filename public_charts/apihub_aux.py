"""The KMA APIHUB keys: which one a request uses (12-19 and 12-26, user).

The main key (``KMA_APIHUB_AUTH_KEY``, apihub-pub, 50 GB/day) is kept for the ECMWF gb1 files. A general
account (``KMA_APIHUB_AUTH_KEY_2``, host ``KMA_APIHUB_HOST_2`` = apihub.kma.go.kr, 5 GB/day) carries the
tiny APIs: the KIM box API (Meteogram and verification upper air) and the ASOS/radiosonde observations.
Without the second key everything uses the main key and host as before. Keys never reach a log.

A second apihub-pub key (``KMA_APIHUB_AUTH_KEY_BACKUP``) takes over the ECMWF files when the main one is
refused: on 12-26 the hub showed 39 of 50 GB used before 00Z, which needs 11.7 GB. It has no right to KIM and
``sts_ta`` and cannot apply for them, so when the general account's daily limit is spent the small APIs go to
the main key instead (12-26, user).
"""
import json
import os

import requests

MAIN_HOST = "apihub-pub.kma.go.kr"
DEFAULT_AUX_HOST = "apihub.kma.go.kr"
PUB_KEYS = ("KMA_APIHUB_AUTH_KEY", "KMA_APIHUB_AUTH_KEY_BACKUP")
NOT_QUOTA = ("신청", "도메인")   # words of a 403 that is not about the daily limit
REFUSED = (401, 403)    # key unknown or expired; daily quota spent, or a product the key has not applied for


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
    """The keys for the small APIs, in the order they are used: the general account, then the main key."""
    return _different([aux_key(), (os.environ.get(PUB_KEYS[0]) or "").strip()])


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
    a timeout, a server error or an unknown key, nor when a 403 is about the product or the host. Every request
    starts with the first key again."""
    for number, key in enumerate(keys, 1):
        response = get(key)
        if number == len(keys) or response.status_code != 403:
            return response
        text = refusal(response, keys)
        if any(word in text for word in NOT_QUOTA):
            return response
        response.close()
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
