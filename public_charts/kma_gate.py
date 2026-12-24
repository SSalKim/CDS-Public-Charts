"""Nonblocking, product-specific KMA release gate for computed UKMO and ECMWF extensions."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timezone
import json
import struct
import threading
import time

import requests

from . import policy


def gate_key(row):
    """(model, cycle, KMA lead, KMA product, domain) of the KMA image a computed chart waits for."""
    model=row.get("model")
    if model not in policy.KMA_GATED_MODELS: return None
    reference=policy.kma_gate_hour(model,row["cycle"],row["hour"])
    if reference is None: return None
    product=row.get("product","").removesuffix("1")
    domain=row["domain"]
    policy.key(model,row["cycle"],row["hour"],row["product"],domain)
    # KMA draws 200 hPa where the winter set uses 300 hPa, and has no Korea surface chart.
    if product=="gph300": product="gph200"
    if product=="surfce" and domain=="hkor": product="acptot"
    # The surface moisture charts wait for the lead itself, read from KMA's 500 hPa chart of that
    # lead, so they never need KMA file names that were not checked against KMA's server.
    # The isentropic charts likewise: KMA draws none for ECMWF.
    if product in policy.SURFACE_PRODUCTS or policy.isentropic(product): product="gph500"
    return (model,row["cycle"],reference,product,domain)


def kma_image(key):
    model,cycle,hour,product,domain=key
    if model=="ecmwf":
        projection="lc20" if domain=="hkor" else "lc40"
        return "ECMW",f"ecmw_{projection}_{domain}_{product}_s{hour:03}_{cycle}.gif"
    return "GDPS",f"ukum_erly_{domain}_{product}_s{hour:03}_{cycle}.png"


def image_header_valid(header):
    if header[:8]==b"\x89PNG\r\n\x1a\n" and len(header)>=24 and header[12:16]==b"IHDR":
        width,height=struct.unpack(">II",header[16:24])
    elif header[:6] in {b"GIF87a",b"GIF89a"} and len(header)>=10:
        width,height=struct.unpack("<HH",header[6:10])
    else: return False
    return 400<=width<=10000 and 400<=height<=10000


# dmdw first (12-23): it answers in about 0.15 s and says 404 at once for a missing chart, while
# data.kma.go.kr is slow on charts nobody has fetched and blocks clients that ask too much. The gate
# asked data.kma.go.kr first for every waiting chart once a minute; now data.kma.go.kr is asked only
# when dmdw gives no answer either way (a 404 from dmdw means "not out yet"). On 12-23 00Z every dmdw
# question of one run timed out for 28 minutes, and data.kma.go.kr had only 3 s to answer: UKMO charts
# KMA had out at 06:02 UTC were shown at 06:26. data.kma.go.kr now gets 10 s, one request at a time.
GATE_BASES=("https://dmdw.kma.go.kr/map/data/CHT","https://data.kma.go.kr/CHT")
MIRROR_TIMEOUT=(2,3)
DATA_TIMEOUT=(3,10)


class DataGate:
    """data.kma.go.kr: one request at a time, and after N failures in a row none for 2**N minutes
    (at most 30), so a slow or blocking server is not asked harder."""

    def __init__(self, *, clock=time.monotonic):
        self.lock = threading.Lock()
        self.clock, self.failures, self.until = clock, 0, 0.

    def __call__(self, request):
        with self.lock:
            if self.clock() < self.until:
                return "failed", "backoff"
            outcome, value = request()
            if outcome == "failed":
                self.failures += 1
                self.until = self.clock() + min(30, 2 ** self.failures) * 60
            else:
                self.failures, self.until = 0, 0.
            return outcome, value


# Shared by the chart gate and the timetable (release_status), so data.kma.go.kr sees one request at a time.
DATA_GATE=DataGate()


def _ask(url,session,timeout):
    """("ok", time seen) | ("missing", None) | ("failed", reason)."""
    try:
        with session.get(url,headers={"Range":"bytes=0-63","User-Agent":"CDS-KMA-release-gate/1.0"},
                         stream=True,timeout=timeout,allow_redirects=False) as response:
            if response.status_code in (200,206):
                if image_header_valid(response.raw.read(64)):
                    return "ok",datetime.now(timezone.utc).isoformat()
                return "missing",None
            if response.status_code in (404,410):
                return "missing",None
            return "failed",f"http{response.status_code}"
    except Exception as error:   # a read timeout inside raw.read is a urllib3 error, not a requests one
        return "failed",type(error).__name__


def probe_kma(key,*,session=requests,data_gate=None,cancelled=lambda:False):
    cycle=key[1]
    folder,filename=kma_image(key)
    mirror,data=(f"{base}/{folder}/{cycle[:6]}/{cycle[6:8]}/{filename}" for base in GATE_BASES)
    outcome,value=_ask(mirror,session,MIRROR_TIMEOUT)
    if outcome=="failed":
        failure=value
        # A closing run skips the question ("missing": no answer is recorded against the server).
        outcome,value=(data_gate or DATA_GATE)(
            lambda:("missing",None) if cancelled() else _ask(data,session,DATA_TIMEOUT))
        if outcome!="missing" and value!="backoff":
            print(json.dumps({"event":"kma_gate_fallback","model":key[0],"cycle":cycle,"hour":key[2],
                              "dmdw":failure,"data":"ok" if outcome=="ok" else value}),flush=True)
    return value if outcome=="ok" else None


class KmaReleaseGate:
    def __init__(self,*,probe=None,clock=time.monotonic):
        self.probe=probe or (lambda key:probe_kma(key,cancelled=lambda:self.closed))
        self.clock=clock
        self.pool=ThreadPoolExecutor(max_workers=2,thread_name_prefix="kma-release-gate")
        self.pending={};self.due={};self.confirmed={}
        self.closed=False

    def poll(self,rows):
        changed=False
        for future,key in list(self.pending.items()):
            if not future.done(): continue
            self.pending.pop(future)
            try: confirmed=future.result()
            except Exception: confirmed=None
            self.due[key]=self.clock()+60
            if confirmed: self.confirmed[key]=confirmed
        waiting={}
        for row in rows.values():
            key=gate_key(row)
            if key is None: continue
            if row.get("kma_confirmed_at") and policy.kma_public(row):
                self.confirmed[key]=row["kma_confirmed_at"]
            elif key in self.confirmed:
                row["kma_confirmed_at"]=self.confirmed[key]
                row["kma_reference_hour"]=key[2]
                changed=True
                print(json.dumps({"event":f"{key[0]}_kma_release_confirmed","cycle":key[1],"hour":key[2],
                                  "product":key[3],"domain":key[4]}),flush=True)
            else: waiting[key]=True
        active=set(self.pending.values())
        for key in sorted(waiting,key=lambda key:(-int(key[1]),key[2],key[0],key[3],key[4])):
            if len(self.pending)>=2 or self.closed: break
            if key in active or self.clock()<self.due.get(key,0): continue
            self.pending[self.pool.submit(self.probe,key)]=key
        return changed

    def close(self):
        self.closed=True
        for future in self.pending: future.cancel()
        self.pool.shutdown(wait=True,cancel_futures=True)
