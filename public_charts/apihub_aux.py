"""Auxiliary KMA APIHUB account for the small calls (12-19, user).

The main key (``KMA_APIHUB_AUTH_KEY``, apihub-pub, 50 GB/day) is kept for the ECMWF gb1 files. A general
account (``KMA_APIHUB_AUTH_KEY_2``, host ``KMA_APIHUB_HOST_2`` = apihub.kma.go.kr, 5 GB/day) carries the
tiny APIs: the KIM box API (Meteogram and verification upper air) and the ASOS/radiosonde observations.
Without the second key everything uses the main key and host as before. Keys never reach a log.
"""
import os

MAIN_HOST = "apihub-pub.kma.go.kr"
DEFAULT_AUX_HOST = "apihub.kma.go.kr"


def aux_key():
    return (os.environ.get("KMA_APIHUB_AUTH_KEY_2") or "").strip()


def small_key():
    """The key for the small APIs: the auxiliary one when set, else the main one."""
    return aux_key() or (os.environ.get("KMA_APIHUB_AUTH_KEY") or "").strip()


def rehost(url, key):
    """``url`` on the auxiliary host when ``key`` is the auxiliary key, else unchanged."""
    secondary = aux_key()
    if secondary and key == secondary and MAIN_HOST in url:
        return url.replace(MAIN_HOST, (os.environ.get("KMA_APIHUB_HOST_2") or "").strip() or DEFAULT_AUX_HOST, 1)
    return url
