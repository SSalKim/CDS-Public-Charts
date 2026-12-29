"""Cheap, bounded source discovery independent of the two calculation pools."""
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
import os
from pathlib import Path
from threading import Event, Lock, Thread
import time
from urllib.parse import urlsplit

import requests
from urllib3.util.retry import Retry

from . import policy
from .sources import (AIGFS_BASES, CANADA_BASES, ECMWF_BASES, GFS_BASES, NotReady,
                      atomic_json, choose_ncep, ncep_index)

INTERVAL_SECONDS = 60
# A cycle already flowing in this run (one of its leads seen) re-probes a missing lead this often.
# 12-15..21 logs: detection took a median 34-67 s from the source's own timestamp with 60 s probes
# (GFS, AIGFS, ICON, CMC), the largest wait before a chart starts for those models.
FLOWING_INTERVAL_SECONDS = 20
MAX_CHECKS_PER_MINUTE = 150
# Hosts that keep one-minute probes: DWD stopped accepting the chart runner's connections during
# the first 20 s cycle (12-21 12Z ICON, every field ConnectTimeout while other runners got through).
SLOW_PROBE_MODELS = frozenset({"icon"})
PROBE_WORKERS = 4
LOOKAHEAD = 4
APIHUB_CONNECT_SECONDS = 10
# The ECMWF ingest lists every lead it has collected in one small R2 object. Reading that list is how a
# collected lead reaches the charts: on 12-22 00Z the ingest had +252 h at 07:00 UTC, but 92 of 96 direct
# APIHUB probes of the chart runner timed out and no chart had started 20 minutes later.
STAGE_INTERVAL_SECONDS = 10
_stage_reader = None
_stage_lock = Lock()


def identity(target):
    return target["model"],target["cycle"],target["hour"]


def _apihub(target):
    """APIHUB (ECMWF 00/12Z) keeps its own one-minute probes (12-21, #129) when the ingest is silent."""
    if target["model"] != "ecmwf":
        return False
    from . import apihub_ecmwf
    return apihub_ecmwf.use(target["model"],target["cycle"])


def _announced(target):
    """What the ECMWF ingest says about this lead (ecmwf_stage.StageReader.announced)."""
    global _stage_reader
    if not _apihub(target) or os.environ.get("ECMWF_STAGE") == "off":
        return None
    from . import ecmwf_stage,r2
    if not ecmwf_stage.chart_lead(target["hour"]):
        return None
    with _stage_lock:   # the leads of one cycle share one read of the list
        if _stage_reader is None:
            _stage_reader=ecmwf_stage.StageReader(ecmwf_stage.public_get(r2.PUBLIC_BASE,timeout=(3,5)),
                                                  state_ttl=STAGE_INTERVAL_SECONDS/2,
                                                  stall_seconds=ecmwf_stage.STALL_SECONDS)
        return _stage_reader.announced(target["cycle"],target["hour"])


def probe_sources(target):
    model,cycle,hour = identity(target)
    policy.expected_keys(model,cycle,hour)
    if policy.ai_3h(model,cycle):
        from . import ai3h
        hour=ai3h.needs(hour)   # the interpolation also reads the published hour after the lead's 6 h step
    if model == policy.ECMWF_FINE:
        path=f"{cycle[:8]}/{cycle[8:]}z/ifs/0p1/oper/{cycle}0000-{hour}h-oper-fc-pl.index"
        return [(f"{base}/{path}","ecmwf") for base in ECMWF_BASES]
    if policy.korea_staged(model,cycle,hour):
        # Only read once the open data's 0.1 deg file takes over from the ingest (probe_source).
        path=f"{cycle[:8]}/{cycle[8:]}z/ifs/0p1/oper/{cycle}0000-{hour}h-oper-fc-pl.index"
        return [(f"{base}/{path}","ecmwf") for base in ECMWF_BASES]
    if model in {"aifs","ecmwf"}:
        family="ifs" if model == "ecmwf" else "aifs-single"
        path=f"{cycle[:8]}/{cycle[8:]}z/{family}/0p25/oper/{cycle}0000-{hour}h-oper-fc.index"
        urls=[(f"{base}/{path}","ecmwf") for base in ECMWF_BASES]
        from . import apihub_ecmwf
        if apihub_ecmwf.use(model,cycle):
            # The APIHUB file comes first; the open data still marks the lead ready if APIHUB lags.
            urls.insert(0,("apihub:"+apihub_ecmwf.file_path("nhem",cycle,hour),"apihub"))
        return urls
    if model == "gfs":
        path=f"gfs.{cycle[:8]}/{cycle[8:]}/atmos/gfs.t{cycle[8:]}z.pgrb2.0p25.f{hour:03}.idx"
        return [(f"{base}/{path}","ncep") for base in GFS_BASES]
    if model == "aigfs":
        path=f"aigfs.{cycle[:8]}/{cycle[8:]}/model/atmos/grib2/aigfs.t{cycle[8:]}z.pres.f{hour:03}.grib2.idx"
        return [(f"{base}/{path}","ncep") for base in AIGFS_BASES]
    if model == "cmc":
        path=(f"{cycle[:8]}/WXO-DD/model_gdps/15km/{cycle[8:]}/{hour:03}/"
              f"{cycle[:8]}T{cycle[8:]}Z_MSC_GDPS_Pressure_MSL_LatLon0.15_PT{hour:03}H.grib2")
        return [(f"{base}/{path}","metadata") for base in CANADA_BASES]
    if model=="ukmo":
        from .ukmo import source_url
        return [(source_url(cycle,hour,"pressure_at_mean_sea_level"),"metadata")]
    from .icon import source_url
    return [(source_url(cycle,hour,"FI",500),"metadata")]


def _check_index(payload, kind):
    text=payload.decode("utf-8")
    if kind == "ncep":
        choose_ncep(ncep_index(text),{"geopotential_500"})
    else:
        entries=[json.loads(line) for line in text.splitlines() if line.strip()]
        if not any(item.get("param") in {"z","gh"} and item.get("levtype") == "pl"
                   and str(item.get("levelist")) == "500" and int(item.get("_offset",-1)) >= 0
                   and int(item.get("_length",0)) > 0 for item in entries):
            raise NotReady("Representative upper field is not indexed yet")


def probe_source(target):
    """Observe representative inputs only; full GRIB validation remains in collect."""
    requested=datetime.now(timezone.utc).isoformat()
    announced=_announced(target)
    if announced:
        from . import ecmwf_stage,r2
        source=ecmwf_stage.lead_key("asia",target["cycle"],target["hour"])
        return {"available":True,"source_id":hashlib.sha256(source.encode()).hexdigest(),
                "source_host":urlsplit(r2.PUBLIC_BASE).hostname,"probe_kind":"stage",
                "request_started_at":requested,"detected_at":datetime.now(timezone.utc).isoformat(),
                "last_modified":None,"retry_after":60}
    from .apihub_ecmwf import FINE_AFTER,age
    korea_staged=policy.korea_staged(*identity(target))
    if (announced is False and not korea_staged) or (korea_staged and age(target["cycle"]) < FINE_AFTER):
        # Korea-only leads are drawn from staged files, or from the open data's 0.1 deg files once those are out.
        # The ingest asks APIHUB for this lead every few seconds; asking again from here only adds load.
        return {"available":False,"retry_after":STAGE_INTERVAL_SECONDS,"error":None}
    urls=probe_sources(target)
    # The APIHUB probe may use its whole connect timeout; the open data keeps its own 20 s after it.
    deadline=time.monotonic()+20+(APIHUB_CONNECT_SECONDS if any(kind == "apihub" for _,kind in urls) else 0)
    failures, retry_after, missing, rate_limited = [], 60, False, False
    with requests.Session() as session:
        session.headers["User-Agent"]="CDS-public-source-monitor/1.0"
        for url,kind in urls:
            remaining=deadline-time.monotonic()
            if remaining <= 0:
                break
            started=datetime.now(timezone.utc).isoformat()
            if kind == "apihub":
                from . import apihub_ecmwf
                # APIHUB often takes several seconds to accept a connection; 3 s gave only
                # ApihubProbeError on 12-21 00Z, so the APIHUB lead was never seen.
                found=apihub_ecmwf.probe(session,target["cycle"],target["hour"],
                                         timeout=(min(APIHUB_CONNECT_SECONDS,remaining),min(8,remaining)))
                detected=datetime.now(timezone.utc).isoformat()
                if found:
                    return {"available":True,"source_id":hashlib.sha256(url.encode()).hexdigest(),
                            "source_host":"apihub-pub.kma.go.kr","probe_kind":kind,
                            "request_started_at":started,"detected_at":detected,
                            "last_modified":None,"retry_after":60}
                if found is None:
                    failures.append("ApihubProbeError")
                else:
                    missing=True
                continue
            try:
                with session.request("HEAD" if kind == "metadata" else "GET",url,stream=True,
                                     allow_redirects=False,timeout=(min(3,remaining),min(3,remaining))) as response:
                    detected=datetime.now(timezone.utc).isoformat()
                    if response.status_code in {404,410}:
                        print(json.dumps({"event":"source_not_ready",**target,
                                          "source_id":hashlib.sha256(url.encode()).hexdigest(),
                                          "source_host":urlsplit(url).hostname,"checked_at":detected,
                                          "http_status":response.status_code}),flush=True)
                        missing=True
                        continue
                    if response.status_code == 429:
                        rate_limited=True
                        try:
                            retry_after=max(60,Retry().get_retry_after(response) or 60)
                        except (ValueError,TypeError):
                            retry_after=60
                    response.raise_for_status()
                    if response.status_code != 200:
                        raise ValueError("Unexpected source probe response")
                    if kind != "metadata":
                        chunks,size=[],0
                        while True:
                            if time.monotonic() >= deadline:
                                raise ValueError("Source inventory probe exceeds its budget")
                            chunk=response.raw.read1(65536,decode_content=True) if response.raw is not None else response.content
                            if not chunk:
                                break
                            size+=len(chunk)
                            if size > 4*1024**2 or time.monotonic() >= deadline:
                                raise ValueError("Source inventory probe exceeds its budget")
                            chunks.append(chunk)
                            if response.raw is None:
                                break
                        _check_index(b"".join(chunks),kind)
                    elif response.headers.get("Content-Length") == "0":
                        raise NotReady("Empty representative source")
                    return {"available":True,"source_id":hashlib.sha256(url.encode()).hexdigest(),
                            "source_host":urlsplit(url).hostname,"probe_kind":kind,
                            "request_started_at":started,"detected_at":detected,
                            "last_modified":response.headers.get("Last-Modified"),"retry_after":60}
            except NotReady:
                missing=True
            except (requests.RequestException,ValueError,UnicodeError,TypeError) as error:
                failures.append(type(error).__name__)
    # Monitor faults must never permanently stop the validated production path.
    return {"available":False if missing or rate_limited else None,"retry_after":retry_after,
            "error":failures[-1] if failures else None,**({"rate_limited":True} if rate_limited else {})}


class SourceMonitor:
    def __init__(self, queue, work, *, probe=probe_source, emit=None, clock=time.monotonic,
                 wall=lambda: datetime.now(timezone.utc)):
        self.queue,self.probe,self.clock,self.wall=queue,probe,clock,wall
        # (model, cycle) pairs with a representative input seen in this run: always probed every minute.
        self.flowing=set()
        self.emit=emit or (lambda item: print(json.dumps(item),flush=True))
        self.path=Path(work)/"raw-cache/prepared/source-monitor.json"
        self.stop=Event()
        self.thread=None
        self.due={}
        self.check_started={}
        self.observations={}
        try:
            cached=json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(cached,dict):
                raise ValueError("Invalid source observation cache")
            for key,value in cached.items():
                stamp=datetime.fromisoformat(value["detected_at"])
                age=(datetime.now(timezone.utc)-stamp).total_seconds()
                if 0 <= age <= 48*3600 and len(key) == 64:
                    self.observations[key]=value
        except (OSError,ValueError,TypeError,KeyError):
            self.observations={}

    def accept(self,target,result):
        key=identity(target)
        now=self.clock()
        status=result.get("available")
        retry=result.get("retry_after",60)
        if status is True:
            self.flowing.add(key[:2])
        elif key[:2] not in self.flowing:
            retry=max(retry,policy.source_probe_wait(target["model"],target["cycle"],self.wall(),target["hour"]))
        elif (status is False and not result.get("rate_limited") and not _apihub(target)
              and target["model"] not in SLOW_PROBE_MODELS):
            retry=min(retry,FLOWING_INTERVAL_SECONDS)
        self.due[key]=max(now,self.check_started.get(key,now)+retry)
        if status is not False:
            self.queue.source_observed(target)
        event={"event":"source_probe","scope":"representative_input",**target,
               "available":status,**{k:v for k,v in result.items() if k not in {"available"}},"retry_after":retry}
        if status is True:
            source_id=result["source_id"]
            prior=self.observations.get(source_id)
            if prior is None:
                self.observations[source_id]={k:result.get(k) for k in ("detected_at","last_modified")}
                event["event"]="source_detected"
            else:
                event["first_detected_at"]=prior["detected_at"]
            try:
                age=(datetime.fromisoformat(result["detected_at"])-parsedate_to_datetime(result["last_modified"])).total_seconds()
                event["modified_to_detected_seconds"]=round(age,3)
            except (ValueError,TypeError,KeyError,OverflowError):
                pass
        self.emit(event)

    def _run(self):
        recent,pending=deque(),{}
        with ThreadPoolExecutor(max_workers=PROBE_WORKERS,thread_name_prefix="chart-source-probe") as executor:
            while not self.stop.is_set():
                for future,target in list(pending.items()):
                    if not future.done():
                        continue
                    pending.pop(future)
                    try:
                        result=future.result()
                    except Exception as error:
                        result={"available":None,"retry_after":60,"error":type(error).__name__}
                    self.accept(target,result)
                now=self.clock()
                while recent and now-recent[0] >= 60:
                    recent.popleft()
                active={identity(target) for target in pending.values()}
                for target in self.queue.monitor_targets(LOOKAHEAD):
                    if len(pending) >= PROBE_WORKERS or len(recent) >= MAX_CHECKS_PER_MINUTE:
                        break
                    key=identity(target)
                    if key in active or now < self.due.get(key,0):
                        continue
                    pending[executor.submit(self.probe,dict(target))]=target
                    self.check_started[key]=now
                    active.add(key)
                    recent.append(now)
                    self.emit({"event":"source_probe_started",**target})
                self.stop.wait(.2)
            for future,target in pending.items():
                try:
                    self.accept(target,future.result())
                except Exception as error:
                    self.emit({"event":"source_probe_shutdown_error","error":type(error).__name__})

    def start(self):
        self.queue.source_monitor=True
        def guarded():
            try:
                self._run()
            except Exception as error:
                self.queue.source_monitor=False
                self.emit({"event":"source_monitor_failed","error":type(error).__name__,
                           "fallback":"validated_prepare"})
        self.thread=Thread(target=guarded,name="chart-source-monitor")
        self.thread.start()

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join()
        # Bound persistence independently of the regional-array cache budget.
        kept=dict(sorted(self.observations.items(),key=lambda item:item[1]["detected_at"])[-4096:])
        try:
            atomic_json(self.path,kept)
        except OSError as error:
            self.emit({"event":"source_monitor_cache_failed","error":type(error).__name__})
