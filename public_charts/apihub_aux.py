"""The KMA APIHUB keys: which one a request uses (12-19 and 12-26, user).

The main key (``KMA_APIHUB_AUTH_KEY``, apihub-pub, 50 GB/day) is kept for the ECMWF gb1 files. A general
account (``KMA_APIHUB_AUTH_KEY_2``, host ``KMA_APIHUB_HOST_2`` = apihub.kma.go.kr, 5 GB/day) carries the
tiny APIs: the KIM box API (Meteogram and verification upper air) and the ASOS/radiosonde observations.
Without the second key everything uses the main key and host as before. Keys never reach a log.

A second apihub-pub key (``KMA_APIHUB_AUTH_KEY_BACKUP``) takes over the ECMWF files when the main one is
refused: on 12-26 the hub showed 39 of 50 GB used before 00Z, which needs 11.7 GB. It takes over the tiny
APIs too when the general account is refused (12-26, user); the main key stays with the ECMWF files.
"""
import json
import os
import threading

MAIN_HOST = "apihub-pub.kma.go.kr"
DEFAULT_AUX_HOST = "apihub.kma.go.kr"
BACKUP = "KMA_APIHUB_AUTH_KEY_BACKUP"
PUB_KEYS = ("KMA_APIHUB_AUTH_KEY", BACKUP)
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
    """The keys for the small APIs, in the order they are used."""
    return _different([small_key(), (os.environ.get(BACKUP) or "").strip()])


def key_list(keys):
    """The list ``ask`` works on: of one key, or ``keys`` itself, so that requests sharing it share what was
    refused."""
    return keys if isinstance(keys, list) else [keys] if keys else []


_refusing = threading.Lock()


def ask(get, keys, emit=None):
    """``get(key)`` with the first of ``keys`` that APIHUB does not refuse. A refused key leaves the list; the
    last one stays, and its answer is the caller's. Threads may share ``keys``."""
    while True:
        key = keys[0]
        response = get(key)
        if response.status_code not in REFUSED or key == keys[-1]:
            return response
        response.close()
        with _refusing:
            if keys[0] != key:
                continue            # another thread was refused at the same time
            del keys[0]
        event = {"event": "apihub_key_refused", "status": response.status_code, "keys_left": len(keys)}
        emit(event) if emit else print(json.dumps(event), flush=True)


def hide(text, keys):
    for key in keys:
        text = text.replace(key, "***")
    return text


def rehost(url, key):
    """``url`` on the auxiliary host when ``key`` is the auxiliary key, else unchanged."""
    secondary = aux_key()
    if secondary and key == secondary and MAIN_HOST in url:
        return url.replace(MAIN_HOST, (os.environ.get("KMA_APIHUB_HOST_2") or "").strip() or DEFAULT_AUX_HOST, 1)
    return url
