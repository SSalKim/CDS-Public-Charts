"""Cached additional fields and interval-by-interval experimental winter diagnostics."""
from contextlib import contextmanager
import copy
import errno
import hashlib
import json
import os
from pathlib import Path
import time
import uuid
import numpy as np
import metpy.calc as mpcalc
from metpy.units import units

from .sources import Decoded,HttpCache,Provider,NotReady,SnowfallUnavailable,MODELS,atomic_json,collect_rainfall,native_steps,rainfall_interval,snow_window_ends
from .diagnostics import PURE_SNOW_SHARE,interpolate,pure_snow_share,snow_ratio,surface_snow_possible,wet_bulb_psychrometric
from .chart_style import precipitation_threshold,SNOW_THRESHOLD
from . import ai3h,aigfs_snow,policy
from . import npz

ECMWF_OPEN=frozenset({"aifs","ecmwf",policy.ECMWF_FINE})   # sf and ptype, 2 m dewpoint


class DiagnosticDeferred(NotReady):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class ExtraFields:
    def __init__(self,root,model,cycle,*,deadline=None,progress=None):
        from .apihub_ecmwf import korea_tag
        self.client=HttpCache(Path(root)/"grib-cache",deadline=deadline)
        # ECMWF 00/12 UTC: these Korea-only diagnostics read 0.1 deg fields (APIHUB's asia files or the open
        # data), under their own cache and checkpoint names (self.tag) so they never mix with 0.25 deg ones.
        self.tag=korea_tag(model,cycle,self.client.root)
        self.root=Path(root)/"extended-fields"/cycle/self.tag
        self.model,self.cycle=model,cycle
        self.provider=Provider(model,self.client,apihub="asia",interpolate=True)
        # AIFS and AIGFS from policy.AI_3H_CUTOVER: amounts read here are 3 h halves of a published 6 h step.
        # Run totals of rain and snow water are built from the published steps only (published()), so a machine that
        # starts at a late lead interpolates one step, not every step before it. The depth is the exception (depth_total).
        self.halves=policy.ai_3h(model,cycle)
        self.notes=[]
        self.checkpoints=Path(root)/"checkpoints"/cycle/self.tag
        self.deadline=deadline
        self.progress=progress

    def published(self):
        """The same files without the interpolated hours; itself for every other model."""
        if not self.halves:
            return self
        other=copy.copy(self)
        other.halves=False
        other.provider=Provider(self.model,self.client,apihub="asia")
        return other

    def file_name(self,key,sflux=False):
        half=self.halves and key in ai3h.ACCUMULATED
        return ("sflux_" if sflux else "half_" if half else "")+key+".npz"

    def check_budget(self,reason="cumulative_work_budget"):
        from .sources import check_cancelled
        check_cancelled()
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise DiagnosticDeferred(reason)

    @contextmanager
    def checkpoint_lock(self, *, commit=False):
        """Only cumulative-prefix calculation is serialized, not map rendering."""
        self.checkpoints.mkdir(parents=True,exist_ok=True)
        with (self.checkpoints/".writer.lock").open("a+b") as handle:
            commit_deadline=time.monotonic()+5
            def check_wait():
                if commit:
                    if time.monotonic() >= commit_deadline:
                        raise DiagnosticDeferred("checkpoint_commit_budget")
                else:
                    self.check_budget("checkpoint_wait_budget")
            if os.name=="nt":
                import msvcrt
                while True:
                    check_wait()
                    try:
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(),msvcrt.LK_NBLCK,1)
                        break
                    except OSError as error:
                        if error.errno not in (errno.EACCES,errno.EAGAIN,errno.EDEADLK):
                            raise
                        time.sleep(.05)
                # Initialize only after locking; simultaneous first writers otherwise race.
                handle.seek(0,os.SEEK_END)
                if handle.tell()==0:
                    handle.write(b"0");handle.flush()
            else:
                import fcntl
                while True:
                    check_wait()
                    try:
                        fcntl.flock(handle,fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        time.sleep(.05)
            try:
                yield
            finally:
                if os.name=="nt":
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(),msvcrt.LK_UNLCK,1)
                else:
                    fcntl.flock(handle,fcntl.LOCK_UN)

    def checkpoint(self,name):
        path=self.checkpoints/name
        metadata=path.with_suffix(".json")
        if not path.exists() or not metadata.exists():
            return None
        try:
            info=json.loads(metadata.read_text(encoding="utf-8"))
            if (info.get("model"),info.get("cycle"),info.get("version"))!=(self.model,self.cycle,1):
                return None
            if hashlib.sha256(path.read_bytes()).hexdigest()!=info.get("sha256"):
                return None
            with np.load(path,allow_pickle=False) as data:
                return {key:data[key] for key in data.files}
        except (OSError,ValueError,KeyError):
            return None

    def save_checkpoint(self,name,arrays):
        path=self.checkpoints/name
        path.parent.mkdir(parents=True,exist_ok=True)
        temporary=path.with_name(path.name+f".{uuid.uuid4().hex}.tmp")
        with temporary.open("wb") as stream:
            npz.save(stream,**arrays)
        temporary.replace(path)
        atomic_json(path.with_suffix(".json"),{"model":self.model,"cycle":self.cycle,"version":1,
                    "sha256":hashlib.sha256(path.read_bytes()).hexdigest()})

    def get(self,hour,key,*,sflux=False):
        self.check_budget()
        directory=self.root/f"{hour:03}"
        directory.mkdir(parents=True,exist_ok=True)
        path=directory/self.file_name(key,sflux)
        meta_path=path.with_suffix(".json")
        if path.exists() and meta_path.exists():
            meta=json.loads(meta_path.read_text(encoding="utf-8"))
            if (meta.get("model"),meta.get("cycle"),meta.get("field",{}).get("endStep"))==(self.model,self.cycle,hour) and meta.get("sha256")==hashlib.sha256(path.read_bytes()).hexdigest():
                with np.load(path,allow_pickle=False) as data:
                    return Decoded(data["values"],data["latitude"],data["longitude"],meta["field"])
        field=(self.provider.sflux_surface(self.cycle,hour,{key}) if sflux else self.provider.fetch(self.cycle,hour,{key}))[key]
        self.save(path,field)
        return field

    def prefetch(self,hour,keys,*,sflux=False):
        """Share one source inventory lookup for a group of same-hour fields."""
        self.check_budget()
        missing=set()
        for key in keys:
            path=self.root/f"{hour:03}"/self.file_name(key,sflux)
            try:
                meta=json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
                valid=((meta.get("model"),meta.get("cycle"),meta.get("field",{}).get("endStep"))
                       ==(self.model,self.cycle,hour) and meta.get("sha256")==hashlib.sha256(path.read_bytes()).hexdigest())
            except (OSError,ValueError):
                valid=False
            if not valid:
                missing.add(key)
        if not missing:
            return
        fields=(self.provider.sflux_surface(self.cycle,hour,missing) if sflux
                else self.provider.fetch(self.cycle,hour,missing))
        for key in missing:
            self.save(self.root/f"{hour:03}"/self.file_name(key,sflux),fields[key])

    def save(self,path,field):
        path=Path(path)
        path.parent.mkdir(parents=True,exist_ok=True)
        # Its own name: the background surface fetch and the lead's next preparation may save one field at once.
        temporary=path.with_name(path.name+f".{uuid.uuid4().hex}.tmp")
        with temporary.open("wb") as stream:
            npz.save(stream,values=field.values,latitude=field.latitude,longitude=field.longitude)
        temporary.replace(path)
        atomic_json(path.with_suffix(".json"),{"model":self.model,"cycle":self.cycle,"field":field.metadata,
                                               "sha256":hashlib.sha256(path.read_bytes()).hexdigest()})

    def total_rain(self,hour):
        if hour<=0:
            raise ValueError("No total precipitation interval exists at +000h")
        if self.halves:
            end=ai3h.window(hour)[1] if ai3h.interpolated(hour) else hour
            total=self.published().total_rain(end)
            if hour==end:
                return total
            rain,reference,_=collect_rainfall(self.provider,self.cycle,end,end-hour)
            second=regional(Decoded(rain,reference.latitude,reference.longitude,{}))
            if not np.array_equal(total.latitude,second.latitude) or not np.array_equal(total.longitude,second.longitude):
                raise ValueError("Cumulative precipitation grids differ")
            return Decoded(np.maximum(total.values-second.values,0),total.latitude,total.longitude,{**total.metadata,"endStep":hour})
        legacy=self.root/f"{hour:03}"/"total_precipitation.npz"
        if self.checkpoint(f"rain/{hour:03}.npz") is None and legacy.exists() and legacy.with_suffix(".json").exists():
            info=json.loads(legacy.with_suffix(".json").read_text(encoding="utf-8"))
            if (info.get("model"),info.get("cycle"))==(self.model,self.cycle) and info.get("sha256")==hashlib.sha256(legacy.read_bytes()).hexdigest():
                with np.load(legacy,allow_pickle=False) as data:
                    field=regional(Decoded(data["values"],data["latitude"],data["longitude"],{}))
                self.save_checkpoint(f"rain/{hour:03}.npz",{"values":field.values,"latitude":field.latitude,"longitude":field.longitude})
        if self.tag!=self.model:
            # tp of APIHUB and of the open data is the run total itself: no chain of earlier files is needed.
            field=regional(self.provider.fetch(self.cycle,hour,{"precipitation"})["precipitation"])
            return Decoded(field.values.astype(np.float32),field.latitude,field.longitude,
                           {"startStep":0,"endStep":hour,"units":"mm","source":"ECMWF run total"})
        start=0
        total=None
        steps=native_steps(self.model,hour)
        if steps[-1]!=hour:
            raise ValueError("Total precipitation lead is not on the source's native cadence")
        for end in reversed(steps[1:]):
            self.check_budget()
            total=self.checkpoint(f"rain/{end:03}.npz")
            if total is not None:
                start=end
                break
        for previous_end,end in zip(steps,steps[1:]):
            if end<=start:
                continue
            self.check_budget()
            rain,reference,_=collect_rainfall(self.provider,self.cycle,end,end-previous_end)
            field=regional(Decoded(rain,reference.latitude,reference.longitude,{}))
            if total is not None:
                if not np.array_equal(total["latitude"],field.latitude) or not np.array_equal(total["longitude"],field.longitude):
                    raise ValueError("Cumulative precipitation grids differ")
                rain=total["values"]+field.values
            else:
                rain=field.values.astype(np.float64)
            total={"values":rain,"latitude":field.latitude,"longitude":field.longitude}
            with self.checkpoint_lock(commit=True):
                self.save_checkpoint(f"rain/{end:03}.npz",total)
            if self.progress:
                self.progress("diagnostic_step_ready",{"kind":"rain","step_hour":end})
        return Decoded(total["values"].astype(np.float32),total["latitude"],total["longitude"],
                       {"startStep":0,"endStep":hour,"units":"mm"})


def regional(field):
    rows=np.flatnonzero((field.latitude>=29)&(field.latitude<=45))
    cols=np.flatnonzero((field.longitude>=115)&(field.longitude<=138))
    return Decoded(field.values[np.ix_(rows,cols)],field.latitude[rows],field.longitude[cols],field.metadata)


GFS_PRODUCT_KEYS=("temperature_2m","specific_humidity_2m","surface_pressure","wind_u_10m","wind_v_10m","precipitable_water")


def gfs_product_fields(extra,base,hour):
    """Inputs of GFS's anltpw/anlsfc on the native sflux Gaussian grid (policy.gfs_own_grids).

    sflux has no 2 m dewpoint: it follows from its specific humidity and surface pressure. MSLP and the
    500 hPa wind exist only at 0.25 deg; they stay on that grid under "coarse", where the renderer draws
    them. Interpolated onto the Gaussian grid, MSLP centres moved and lost up to 1 hPa.
    """
    from .moisture import dewpoint_from_specific_humidity
    extra.prefetch(hour,GFS_PRODUCT_KEYS,sflux=True)
    fields={key:extra.get(hour,key,sflux=True) for key in GFS_PRODUCT_KEYS}
    lat,lon=fields["temperature_2m"].latitude,fields["temperature_2m"].longitude
    if any(not np.array_equal(field.latitude,lat) or not np.array_equal(field.longitude,lon) for field in fields.values()):
        raise ValueError("GFS sflux surface fields differ in grid")
    result={"latitude":lat,"longitude":lon,**{key:field.values for key,field in fields.items()}}
    result["dewpoint_2m"]=dewpoint_from_specific_humidity(result.pop("specific_humidity_2m"),result["surface_pressure"])
    result["coarse"]={key:base[key] for key in ("latitude","longitude","pressure_msl","terrain_height","wind_u_500","wind_v_500")}
    return result


WINTER_COARSE_KEYS=("latitude","longitude","pressure_msl","terrain_height","geopotential_925","geopotential_850",
                    "temperature_925","wind_u_925","wind_v_925")


def gfs_winter_coarse(extra,base,hour):
    """What the winter panels draw from 0.25 deg pgrb2 only: MSLP, the 925 hPa fields and the thickness.
    The snow diagnostics need every input on one grid and keep winter_fields's interpolated values."""
    field=extra.get(hour,"geopotential_1000")
    if not np.array_equal(field.latitude,base["latitude"]) or not np.array_equal(field.longitude,base["longitude"]):
        raise ValueError("GFS pressure levels differ in grid")
    return {**{key:base[key] for key in WINTER_COARSE_KEYS},"geopotential_1000":field.values}


def current_snowfall(extra,base,hour,interval):
    """Own-model snowfall only; GFS is an explicit endpoint-phase diagnostic."""
    if extra.model=="aigfs":
        raise NotReady("AIGFS publishes no native snowfall or categorical snow")
    if extra.model=="gfs":
        if policy.hourly_gfs_snow(extra.cycle):
            return gfs_sampled_snow(extra,hour,interval,base["latitude"],base["longitude"])
        flag=interpolate(extra.get(hour,"categorical_snow"),base["latitude"],base["longitude"],nearest=True)>=.5
        rain_lat=base.get("precipitation_latitude",base["latitude"])
        rain_lon=base.get("precipitation_longitude",base["longitude"])
        # Native Gaussian and regular grids differ at the unused outer source-buffer edges.
        rain=interpolate(Decoded(base["precipitation"],rain_lat,rain_lon,{}),
                         np.clip(base["latitude"],rain_lat.min(),rain_lat.max()),
                         np.clip(base["longitude"],rain_lon.min(),rain_lon.max()))
        return Decoded(rain*flag,base["latitude"],base["longitude"],{"source":"endpoint CSNOW diagnostic","units":"kg/m2"})
    current=extra.get(hour,"snowfall_water_equivalent")
    previous=None if int(current.metadata["startStep"])==hour-interval else extra.get(hour-interval,"snowfall_water_equivalent")
    values=rainfall_interval(current,previous,hour,interval)
    return Decoded(values,current.latitude,current.longitude,{"source":"native snowfall water equivalent","units":"kg/m2"})


GFS_PHASE_TYPES=("categorical_snow","categorical_rain","categorical_freezing_rain","categorical_ice_pellets")
GFS_SURFACE_KEYS=("temperature_2m","specific_humidity_2m","surface_pressure")


def gfs_snow_phase(csnow,crain,cfrzr,cicep,temperature_k,specific_humidity,pressure_pa):
    """CSNOW, or the KMA surface rule where GFS sets no precipitation type at the instant."""
    snow=np.asarray(csnow)>=.5
    dry=~snow&(np.asarray(crain)<.5)&(np.asarray(cfrzr)<.5)&(np.asarray(cicep)<.5)
    t=np.asarray(temperature_k,dtype=float)
    rh=np.clip(mpcalc.relative_humidity_from_specific_humidity(np.asarray(pressure_pa,dtype=float)*units.Pa,t*units.K,
               np.maximum(np.asarray(specific_humidity,dtype=float),1e-9)*units("kg/kg")).to("percent").m,0,100)
    return snow|(dry&surface_snow_possible(np.ones_like(t),t-273.15,rh))


def gfs_endpoint_phase(extra,end,latitude,longitude):
    if not policy.gfs_snow_gapfill(extra.cycle):
        return interpolate(extra.get(end,"categorical_snow"),latitude,longitude,nearest=True)>=.5
    extra.prefetch(end,GFS_PHASE_TYPES)
    extra.prefetch(end,GFS_SURFACE_KEYS,sflux=True)
    def at(key,*,sflux=False,nearest=False):
        field=extra.get(end,key,sflux=sflux)
        return interpolate(field,np.clip(latitude,field.latitude.min(),field.latitude.max()),
                           np.clip(longitude,field.longitude.min(),field.longitude.max()),nearest=nearest)
    return gfs_snow_phase(*(at(key,nearest=True) for key in GFS_PHASE_TYPES),
                          *(at(key,sflux=True) for key in GFS_SURFACE_KEYS))


def gfs_sampled_snow(extra,hour,interval,latitude,longitude):
    """Hourly endpoint phase through f120, native 3h endpoints thereafter."""
    start=hour-interval
    if start<0 or (hour>120 and hour%3) or (start>120 and start%3):
        raise ValueError("GFS snow interval is outside the native phase cadence")
    total=np.zeros((len(latitude),len(longitude)),dtype=np.float64)
    korea=(np.min(latitude)>=29 and np.max(latitude)<=45 and np.min(longitude)>=115 and np.max(longitude)<=138)
    region="hkor" if korea else "asia"
    steps=[]
    end=start
    while end<hour:
        extra.check_budget()
        duration=1 if end<120 else 3
        end+=duration
        if end>hour:
            raise ValueError("GFS phase interval cannot exactly cover the requested window")
        name=policy.gfs_snow_checkpoint_prefix(extra.cycle)+f"phase-{region}/{end:03}.npz"
        cached=extra.checkpoint(name)
        if cached is None:
            rain,reference,_=collect_rainfall(extra.provider,extra.cycle,end,duration)
            # A phase checkpoint has one deterministic regional Gaussian grid.
            native_rain=Decoded(rain,reference.latitude,reference.longitude,{})
            regional_rain=regional(native_rain) if korea else native_rain
            flag=gfs_endpoint_phase(extra,end,regional_rain.latitude,regional_rain.longitude)
            cached={"latitude":regional_rain.latitude,"longitude":regional_rain.longitude,
                    "swe":regional_rain.values.astype(np.float64)*flag,
                    "duration":np.array(duration)}
            with extra.checkpoint_lock(commit=True):
                extra.save_checkpoint(name,cached)
        if int(cached["duration"])!=duration:
            raise ValueError("Cached GFS phase cadence differs")
        field=Decoded(cached["swe"],cached["latitude"],cached["longitude"],{})
        total+=interpolate(field,np.clip(latitude,field.latitude.min(),field.latitude.max()),
                           np.clip(longitude,field.longitude.min(),field.longitude.max()))
        steps.append(duration)
    return Decoded(total.astype(np.float32),latitude,longitude,
                   {"source":("GFS interval rain x endpoint CSNOW, KMA surface rule where no type is set; "
                              if policy.gfs_snow_gapfill(extra.cycle) else "GFS interval rain x native endpoint CSNOW; ")
                             +"hourly through f120, 3h thereafter",
                    "startStep":start,"endStep":hour,"phase_intervals_hours":sorted(set(steps)),"units":"kg/m2"})


def snow_checkpoint_name(extra,name):
    if getattr(extra,"halves",False):
        name="halves-v1/"+name
    if policy.kma_snow_window(extra.cycle):
        name="kma-window-v1/"+name
    if policy.pure_snow(extra.cycle):
        name="pure-snow-v1/"+name
    if extra.model=="aigfs" and policy.aigfs_learned(extra.cycle):
        return "aigfs-learned-v1/"+name
    if extra.model=="aigfs" and policy.aigfs_sea_full(extra.cycle):
        return "aigfs-sea-v3/"+name
    if extra.model=="aigfs" and policy.aigfs_sea_ramp(extra.cycle):
        return "aigfs-sea-v2/"+name
    if extra.model=="aigfs" and policy.aigfs_sea_rh(extra.cycle):
        return "aigfs-sea-v1/"+name
    return policy.gfs_snow_checkpoint_prefix(extra.cycle)+name if extra.model=="gfs" and policy.hourly_gfs_snow(extra.cycle) else name


AIGFS_PROXY_LEVELS=(1000,925,850)
# Sea-only correction to the carried-down RH (percentage points), fitted on GFS sea cells of
# 2026111900/2026120400/2026012100/2026020700 (0-72 h): intercept, (T2m-T925), (T2m-T850), RH.
# Against each model's own 2 m RH it cut sea MAE: GFS 5.6->2.7, ECMWF 5.4->3.1, UKMO 5.4->2.4,
# CMC 2.7->2.5, ICON 2.2->2.0 %.
AIGFS_SEA_RH_COEFFICIENTS=(17.357,-0.920,0.633,-0.207)
AIGFS_SEA_RH_LIMITS=(-10.,25.)
# Air-sea contrast proxy T2m-T850 (K) over which the correction phases in (policy.aigfs_sea_ramp).
AIGFS_SEA_RAMP_K=(8.,12.)
# Extended sea/coast correction (policy.aigfs_sea_full): intercept, T2m-T925, T2m-T850, RH, T2m-T700,
# RH925, RH850, 925 hPa wind speed (m/s). Fitted on GFS sea and coastal cells with T2m-T850 >= 8 K in
# 2025120300, 2025122500, 2026010200, 2026011100, 2026012100, 2026012200, 2026020200, 2026020700,
# 2026111900/12, 2026112000 and 2026120400 (547,749 cells). Applied to the other models' own RH it
# raised the snow-rule CSI at >= 13 K: GFS 0.942 -> 0.966, ECMWF 0.887 -> 0.931, UKMO 0.787 -> 0.846.
AIGFS_SEA_RH_FULL_COEFFICIENTS=(0.6348, 0.7086, -0.0608, -0.042, 0.2403, -0.1049, 0.0029, 0.4882)


def aigfs_sea_rh_full_correction(rh,temperature_2m,temperature_925,temperature_850,temperature_700,rh_925,rh_850,wind_925):
    c=AIGFS_SEA_RH_FULL_COEFFICIENTS
    value=(c[0]+c[1]*(temperature_2m-temperature_925)+c[2]*(temperature_2m-temperature_850)+c[3]*rh
           +c[4]*(temperature_2m-temperature_700)+c[5]*rh_925+c[6]*rh_850+c[7]*wind_925)
    return np.clip(value,*AIGFS_SEA_RH_LIMITS)


def aigfs_sea_rh_correction(rh,temperature_2m,temperature_925,temperature_850):
    a,b,c,d=AIGFS_SEA_RH_COEFFICIENTS
    return np.clip(a+b*(temperature_2m-temperature_925)+c*(temperature_2m-temperature_850)+d*rh,*AIGFS_SEA_RH_LIMITS)


def aigfs_carried_rh(cycle,temperature_2m,pressure_msl,terrain,temperature,humidity,*,sea=None,wind_925=None):
    """2 m RH (%) and surface pressure (Pa) for AIGFS, which publishes no 2 m humidity.

    RH is carried down from 1000/925/850 hPa to a surface pressure estimated from MSLP and the GFS
    terrain (linear in ln p; at or above 1000 hPa use 1000 hPa). From policy.aigfs_sea_rh sea cells
    (``sea``: boolean, needed then) get the fitted sea correction; the full correction also needs
    ``temperature[700]`` and ``wind_925`` (m/s). ``temperature``/``humidity`` map a level to K and
    kg/kg on the same grid as temperature_2m.
    """
    t=np.asarray(temperature_2m,dtype=np.float64)
    pressure=pressure_msl*np.exp(-9.80665*terrain/(287.04*(t+0.0065*np.maximum(terrain,0)/2)))
    def level_rh(level):
        return np.clip(mpcalc.relative_humidity_from_specific_humidity(np.full_like(t,level*100.)*units.Pa,
                       temperature[level]*units.K,np.maximum(humidity[level],1e-9)*units("kg/kg")).to("percent").m,0,100)
    r1000,r925,r850=(level_rh(level) for level in AIGFS_PROXY_LEVELS)
    lp=np.log(pressure/100.);a,b,c=np.log(1000.),np.log(925.),np.log(850.)
    rh=np.where(lp>=a,r1000,np.where(lp>=b,r925+(r1000-r925)*(lp-b)/(a-b),
                np.where(lp>=c,r850+(r925-r850)*(lp-c)/(b-c),r850)))
    if policy.aigfs_sea_rh(cycle):
        t925,t850=temperature[925],temperature[850]
        if policy.aigfs_sea_full(cycle):
            correction=aigfs_sea_rh_full_correction(np.clip(rh,0,100),t,t925,t850,temperature[700],r925,r850,wind_925)
        else:
            correction=aigfs_sea_rh_correction(np.clip(rh,0,100),t,t925,t850)
        if policy.aigfs_sea_ramp(cycle):
            from scipy.ndimage import binary_dilation
            low,high=AIGFS_SEA_RAMP_K
            correction=correction*np.clip((t-t850-low)/(high-low),0,1)
            sea=binary_dilation(sea,iterations=1)   # plus land cells touching the sea
        rh=np.where(sea,np.clip(rh+correction,0,100),rh)
    return np.clip(rh,0,100),pressure


def aigfs_surface_fields(extra,end):
    """AIGFS has no 2 m humidity: see aigfs_humidity (from policy.AIGFS_LEARNED_CUTOVER) and aigfs_carried_rh."""
    learned=policy.aigfs_learned(extra.cycle)
    keys=("temperature_2m","pressure_msl")+tuple(f"{name}_{level}" for level in AIGFS_PROXY_LEVELS
                                                  for name in ("temperature","specific_humidity"))
    full=policy.aigfs_sea_full(extra.cycle)
    if full:
        keys+=("wind_u_925","wind_v_925")+(("wind_u_10m","wind_v_10m") if learned else ("temperature_700",))
    extra.prefetch(end,keys)
    surface=regional(extra.get(end,"temperature_2m"))
    lat,lon=surface.latitude,surface.longitude
    t=surface.values.astype(np.float64)
    def at(field):
        return interpolate(field,lat,lon)
    levels=AIGFS_PROXY_LEVELS+((700,) if full and not learned else ())
    temperature={level:at(extra.get(end,f"temperature_{level}")) for level in levels}
    humidity={level:at(extra.get(end,f"specific_humidity_{level}")) for level in AIGFS_PROXY_LEVELS}
    wind=np.hypot(at(extra.get(end,"wind_u_925")),at(extra.get(end,"wind_v_925"))) if full else None
    if learned:
        from .aigfs_humidity import surface_humidity
        rh,pressure=surface_humidity(extra.cycle,end,lat,lon,t,at(extra.get(end,"pressure_msl")),at(extra.reference_terrain),
                                     interpolate(extra.reference_land,lat,lon,nearest=True),temperature,humidity,
                                     np.hypot(at(extra.get(end,"wind_u_10m")),at(extra.get(end,"wind_v_10m"))),wind)
    else:
        sea=interpolate(extra.reference_land,lat,lon,nearest=True)<.5 if policy.aigfs_sea_rh(extra.cycle) else None
        rh,pressure=aigfs_carried_rh(extra.cycle,t,at(extra.get(end,"pressure_msl")),at(extra.reference_terrain),
                                     temperature,humidity,sea=sea,wind_925=wind)
    return {"latitude":lat,"longitude":lon,"temperature_2m":t,
            "relative_humidity_2m":rh,"surface_pressure":pressure}


def near_surface_fields(extra,end):
    if extra.model=="aigfs":
        return aigfs_surface_fields(extra,end)
    keys=("temperature_2m","specific_humidity_2m","surface_pressure") if extra.model=="gfs" else (
        "temperature_2m","dewpoint_2m" if extra.model in ECMWF_OPEN else "relative_humidity_2m","surface_pressure")
    extra.prefetch(end,keys,sflux=extra.model=="gfs")
    surface=regional(extra.get(end,"temperature_2m",sflux=extra.model=="gfs"))
    lat,lon=surface.latitude,surface.longitude
    t=surface.values
    if extra.model=="gfs":
        q=regional(extra.get(end,"specific_humidity_2m",sflux=True)).values
        pressure=regional(extra.get(end,"surface_pressure",sflux=True)).values
        rh=np.clip(mpcalc.relative_humidity_from_specific_humidity(pressure*units.Pa,t*units.K,q*units("kg/kg")).to("percent").m,0,100)
    elif extra.model in ECMWF_OPEN:
        dew=regional(extra.get(end,"dewpoint_2m")).values
        rh=np.clip(mpcalc.relative_humidity_from_dewpoint(t*units.K,dew*units.K).to("percent").m,0,100)
        pressure=regional(extra.get(end,"surface_pressure")).values
    else:
        rh=regional(extra.get(end,"relative_humidity_2m")).values
        pressure=regional(extra.get(end,"surface_pressure")).values
    return {"latitude":lat,"longitude":lon,"temperature_2m":t,
            "relative_humidity_2m":rh,"surface_pressure":pressure}


# ECMWF precipitation type (code table 4.201 as disseminated): 5 snow, 6 wet snow and
# 8 ice pellets are solid; 7 (rain/snow mixture) counts half. Rain and freezing types are 0.
PTYPE_SOLID_FRACTION={5:1.,6:1.,7:.5,8:1.}


def ptype_snow_fraction(codes):
    codes=np.rint(np.asarray(codes,dtype=float))
    fraction=np.zeros(codes.shape,dtype=np.float32)
    for code,value in PTYPE_SOLID_FRACTION.items():
        fraction[codes==code]=value
    return fraction


def ptype_snow(extra,end,rain,lat,lon):
    """Interval rain x endpoint ptype solid fraction; used only when sf is not disseminated.

    Against native sf on 2026113000/06 (East Asia, 0-144h) the total ratio was 0.97 with r=0.985.
    """
    phase=interpolate(extra.get(end,"precipitation_type"),lat,lon,nearest=True)
    return rain*ptype_snow_fraction(phase)


def gfs_frozen_rain(extra,hour,interval,latitude,longitude):
    """Rain x CPOFP (percent of frozen precipitation) over the native steps of ``interval``, mm.

    CPOFP is an instant value, -50 where nothing falls (read from sflux: the 0.25 deg file blends the -50
    into its neighbours, which left 6% of the cells below -4 C looking mixed). A step takes the mean of its two ends, or the
    KMA surface rule where neither end has precipitation. It only decides where the snow is nearly pure;
    the snow area itself stays with CSNOW, which matched the ASOS phase better (12-05: CSI 0.96 vs 0.93).
    """
    total=np.zeros((len(latitude),len(longitude)),dtype=np.float64)
    def at(field,*,nearest=False):
        return interpolate(field,np.clip(latitude,field.latitude.min(),field.latitude.max()),
                           np.clip(longitude,field.longitude.min(),field.longitude.max()),nearest=nearest)
    def percent(step):
        value=at(extra.get(step,"frozen_precipitation_percent",sflux=True),nearest=True)
        return np.where(value<0,np.nan,np.clip(value,0,100))
    end=hour-interval
    while end<hour:
        extra.check_budget()
        start,duration=end,1 if end<120 else 3
        end+=duration
        rain,reference,_=collect_rainfall(extra.provider,extra.cycle,end,duration)
        ends=[percent(end)]+([percent(start)] if start else [])
        counted=np.sum([np.isfinite(value) for value in ends],axis=0)
        share=np.nansum(ends,axis=0)/np.maximum(counted,1)/100
        dry=counted==0
        if dry.any():
            extra.prefetch(end,GFS_SURFACE_KEYS,sflux=True)
            t,q,pressure=(at(extra.get(end,key,sflux=True)) for key in GFS_SURFACE_KEYS)
            none=np.zeros_like(t)
            share=np.where(dry,gfs_snow_phase(none,none,none,none,t,q,pressure),share)
        total+=at(Decoded(rain,reference.latitude,reference.longitude,{}))*share
    return total


# AIGFS publishes no snowfall or precipitation type. From policy.PURE_SNOW_CUTOVER its snowfall is the rain times
# this chance of snow, fitted (logistic) to 345 ASOS reports near the rain-snow line in winter 2025-26 and December
# 2026 with GFS 3-8 h surface fields: CSI 0.85 against 0.69 for the KMA surface rule used before, which stays the
# precondition of the SR depth. Cold 925 hPa air lets snow reach a warmer surface, above all over the sea.
AIGFS_SNOW_CHANCE=(-.606,-.753,-.714)  # intercept, 2 m wet bulb (C), 925 hPa temperature (C)
# At or above this mean chance the green hatch counts the snow as nearly pure (best match with GFS CPOFP, 21 cases).
AIGFS_PURE_SNOW_CHANCE=.93


# The same for the learned share of snow (aigfs_snow.py, from policy.AIGFS_LEARNED_CUTOVER).
AIGFS_LEARNED_PURE_SNOW_SHARE=.92


def aigfs_wet_bulb(surface):
    dew=mpcalc.dewpoint_from_relative_humidity(surface["temperature_2m"]*units.K,
                                               np.clip(surface["relative_humidity_2m"],.01,100)/100).to("K").m
    return wet_bulb_psychrometric(surface["temperature_2m"],dew,surface["surface_pressure"])


def aigfs_level_wet_bulb(level,temperature,humidity):
    """Wet bulb (C) on a pressure level (hPa) from K and kg/kg."""
    pressure=np.full_like(temperature,level*100.,dtype=np.float64)
    rh=mpcalc.relative_humidity_from_specific_humidity(pressure*units.Pa,temperature*units.K,
                                                       np.maximum(humidity,1e-9)*units("kg/kg")).m
    dew=mpcalc.dewpoint_from_relative_humidity(temperature*units.K,np.clip(rh,.01,1)).to("K").m
    return wet_bulb_psychrometric(temperature,dew,pressure)


def aigfs_snow_chance(surface,temperature_925_c):
    a,b,c=AIGFS_SNOW_CHANCE
    return 1/(1+np.exp(-np.clip(a+b*aigfs_wet_bulb(surface)+c*temperature_925_c,-30,30)))


def aigfs_snow_profile(extra,step,surface):
    """What the learned share of snow reads at one end of a step (aigfs_snow.profile)."""
    temperature,wet_bulb={},{}
    for level in aigfs_snow.LEVELS:
        kelvin,humidity=(interpolate(extra.get(step,f"{name}_{level}"),surface["latitude"],surface["longitude"])
                         for name in ("temperature","specific_humidity"))
        temperature[level]=kelvin-273.15
        wet_bulb[level]=aigfs_level_wet_bulb(level,kelvin,humidity)
    return aigfs_snow.profile(surface["temperature_2m"]-273.15,aigfs_wet_bulb(surface),surface["surface_pressure"],
                              temperature,wet_bulb)


def packing_error(*fields):
    return sum(float(field.metadata.get("packing_error",0)) for field in fields if field is not None)


def snow_step(extra,end,cadence):
    diagnostic=False
    # From policy.PURE_SNOW_CUTOVER: the frozen part of the step's rain, and how far packing can blur it.
    pure=policy.pure_snow(extra.cycle)
    phase_error=0.
    if extra.model=="gfs":
        extra.prefetch(end,("temperature_850","categorical_snow"))
    elif extra.model=="aigfs":
        extra.prefetch(end,("temperature_850",))
        diagnostic=True
    else:
        try:
            extra.prefetch(end,("temperature_850","snowfall_water_equivalent"))
        except SnowfallUnavailable:
            if extra.model not in ECMWF_OPEN:
                raise
            extra.prefetch(end,("temperature_850","precipitation_type"))
            diagnostic=True
    surface=near_surface_fields(extra,end)
    lat,lon=surface["latitude"],surface["longitude"]
    t,rh,pressure=surface["temperature_2m"],surface["relative_humidity_2m"],surface["surface_pressure"]
    rain_values,rain_reference,rain_components=collect_rainfall(extra.provider,extra.cycle,end,cadence)
    rain=interpolate(Decoded(rain_values,rain_reference.latitude,rain_reference.longitude,{}),lat,lon)
    t850=interpolate(extra.get(end,"temperature_850"),lat,lon)-273.15
    cap=policy.winter_rh_cap(extra.cycle)
    ratio,depth,_=snow_ratio(rain,t-273.15,rh,t850,interval_hours=cadence,cap_humidity=cap)
    if extra.model=="gfs":
        if policy.hourly_gfs_snow(extra.cycle):
            snow=gfs_sampled_snow(extra,end,cadence,lat,lon).values
        else:
            snow_flag=interpolate(extra.get(end,"categorical_snow"),lat,lon,nearest=True)>=.5
            snow=rain*snow_flag
        if pure:
            frozen=gfs_frozen_rain(extra,end,cadence,lat,lon)
    elif extra.model=="aigfs":
        if pure:
            learned=policy.aigfs_learned(extra.cycle)
            def state(step,fields):   # a chance of snow; from AIGFS_LEARNED_CUTOVER the profile the network reads
                if learned:
                    return aigfs_snow_profile(extra,step,fields)
                return aigfs_snow_chance(fields,interpolate(extra.get(step,"temperature_925"),lat,lon)-273.15)
            start=end-cadence
            before=extra.checkpoint(snow_checkpoint_name(extra,f"steps/{start:03}.npz")) if start else None
            here=state(end,surface)
            there=before["snow_chance"] if before is not None else state(start,near_surface_fields(extra,start))
            # The network learned 6 h amounts: a shorter window is read as the same rate over 6 h.
            share=aigfs_snow.snow_share(rain*(6/cadence),there,here) if learned else (here+there)/2
            snow=rain*share
            frozen=rain*np.minimum(share*(PURE_SNOW_SHARE/(AIGFS_LEARNED_PURE_SNOW_SHARE if learned else AIGFS_PURE_SNOW_CHANCE)),1)
        else:
            # No native snowfall or precipitation type: interval rain where the KMA surface rule allows snow.
            snow=rain*surface_snow_possible(rain,t-273.15,rh,cap_humidity=cap)
    else:
        if not diagnostic:
            try:
                current=extra.get(end,"snowfall_water_equivalent")
                previous=(None if int(current.metadata["startStep"])==end-cadence else
                          extra.get(end-cadence,"snowfall_water_equivalent"))
            except SnowfallUnavailable:
                if extra.model not in ECMWF_OPEN:
                    raise
                diagnostic=True
        if diagnostic:
            snow=ptype_snow(extra,end,rain,lat,lon)
            if pure:
                # Wet snow (6) and mixtures (7) are not pure snow.
                code=interpolate(extra.get(end,"precipitation_type"),lat,lon,nearest=True)
                frozen=rain*(np.rint(code)==5)
        else:
            amount=rainfall_interval(current,previous,end,cadence)
            snow=frozen=interpolate(Decoded(amount,current.latitude,current.longitude,{}),lat,lon)
            phase_error=packing_error(current,previous)+sum(
                float((part[side] or {}).get("packing_error",0)) for part in rain_components for side in ("current","previous"))
    snow_flag=snow>SNOW_THRESHOLD
    result={"latitude":lat,"longitude":lon,"temperature_2m":t,"relative_humidity_2m":rh,
            "surface_pressure":pressure,"snow_ratio":ratio,"snow_expected":snow_flag.astype(float),
            "snowfall_water_equivalent":snow,"snowfall_depth_diagnostic":depth,
            "snowfall_diagnostic":np.array(float(diagnostic))}
    if pure:
        result.update(phase_rain=rain,phase_snow=frozen,phase_error=np.array(phase_error))
        if extra.model=="aigfs":
            # Cycles under way keep this name across a deployment; the learned share stores its profile here.
            result["snow_chance"]=np.asarray(here,dtype=np.float32) if policy.aigfs_learned(extra.cycle) else here
    if policy.kma_snow_window(extra.cycle):
        # The depth is settled where a display window ends (window_snow_depth), from these.
        result.update(interval_rain=rain,temperature_850_c=t850)
    return result


def window_snow_depth(cycle,step,carried,closes):
    """KMA's SR depth: a display window's whole rain, T/RH/T850 at its end, nothing before that.

    ``carried`` is the rain of the window's earlier native steps, kept in the checkpoint so that a
    chain resumed inside a window still has it.
    """
    rain=step["interval_rain"] if carried is None else carried+step["interval_rain"]
    zero=np.zeros_like(rain)
    if not closes:
        return {"snow_ratio":zero,"snowfall_depth_diagnostic":zero,"snow_window_rain":rain}
    ratio,depth,_=snow_ratio(rain,step["temperature_2m"]-273.15,step["relative_humidity_2m"],step["temperature_850_c"],
                             interval_hours=None,cap_humidity=policy.winter_rh_cap(cycle))
    return {"snow_ratio":ratio,"snowfall_depth_diagnostic":depth,"snow_window_rain":zero}


def cached_snow_step(extra,end,cadence):
    name=snow_checkpoint_name(extra,f"steps/{end:03}.npz")
    current=extra.checkpoint(name)
    if current is None:
        current=snow_step(extra,end,cadence)
        extra.save_checkpoint(name,current)
        if extra.progress:
            extra.progress("diagnostic_step_ready",{"kind":"snow","step_hour":end})
    current["snow_expected"]=(current["snowfall_water_equivalent"]>SNOW_THRESHOLD).astype(float)
    return current


def winter_fields(extra,base,hour,interval,*,cumulative=True):
    if extra.model=="aigfs":
        if not policy.winter("aigfs",extra.cycle):
            raise NotReady("AIGFS winter charts start at policy.AIGFS_WINTER_CUTOVER")
        extra.reference_terrain=Decoded(base["terrain_height"],base["latitude"],base["longitude"],{})
        if policy.aigfs_sea_rh(extra.cycle):
            extra.reference_land=Provider("gfs",extra.client).fetch(extra.cycle,0,{"land_mask"})["land_mask"]
    version=("v5-learned" if policy.aigfs_learned(extra.cycle) else "v4-rhproxy-sea-full" if policy.aigfs_sea_full(extra.cycle) else "v3-rhproxy-sea-ramp" if policy.aigfs_sea_ramp(extra.cycle) else "v2-rhproxy-sea" if policy.aigfs_sea_rh(extra.cycle)
             else "v1-rhproxy") if extra.model=="aigfs" else (("v4-gapfill" if policy.gfs_snow_gapfill(extra.cycle) else "v3-hourly")
             if extra.model=="gfs" and policy.hourly_gfs_snow(extra.cycle) else "v2")
    if extra.tag!=extra.model:
        # ECMWF 00/12 UTC: from 12-21 the base fields (MSLP, rain, 925/850 hPa) are the asia 0.1 deg file's own.
        version+="-asia0p1"
    if policy.kma_snow_window(extra.cycle):
        version+="-kma-window"
    if policy.pure_snow(extra.cycle):
        version+="-pure-snow"
    halves=getattr(extra,"halves",False)
    if halves:
        version+="-3h"
    target=extra.root/f"{hour:03}"/(f"winter-{version}.npz" if cumulative else f"winter-window-{version}.npz")
    metadata_path=target.with_suffix(".json")
    if target.exists() and metadata_path.exists():
        metadata=json.loads(metadata_path.read_text(encoding="utf-8"))
        if metadata.get("interval")==interval and hashlib.sha256(target.read_bytes()).hexdigest()==metadata.get("sha256"):
            with np.load(target,allow_pickle=False) as archive:
                cached={key:archive[key] for key in archive.files}
            cached["snow_expected"]=(cached["snowfall_water_equivalent"]>SNOW_THRESHOLD).astype(float)
            return cached,metadata
    steps=native_steps(extra.model,hour)
    if halves and 0<hour<=ai3h.LAST_HOUR:
        last,phase,diagnostic=half_step_snow(extra,hour,cumulative)
    else:
        last,phase,diagnostic=accumulated_snow(extra.published() if halves else extra,hour,interval,cumulative)
        if halves and cumulative and hour>ai3h.LAST_HOUR:   # the 3 h windows up to there, the published ones after
            key="total_snowfall_depth_diagnostic"
            until=accumulated_snow(extra.published(),ai3h.LAST_HOUR,ai3h.STEP,True)[0][key]
            last[key]=depth_total(extra,ai3h.LAST_HOUR)+(last[key]-until)
    last["snow_expected"]=(last["snowfall_water_equivalent"]>SNOW_THRESHOLD).astype(float)
    last["snowfall_diagnostic"]=np.array(float(diagnostic))
    if phase:
        # The accumulations are differences of run totals, so a window errs by its two ends only.
        for key in ("phase_snow","phase_rain","phase_error","snow_chance"):
            last.pop(key,None)
        last["pure_snow_share"]=pure_snow_share(sum(part[0] for part in phase),sum(part[1] for part in phase),
                                                max(float(part[2]) for part in phase))
    lat,lon=last["latitude"],last["longitude"]
    for key in ("pressure_msl","terrain_height","geopotential_925","geopotential_850","temperature_925",
                "temperature_850","wind_u_925","wind_v_925"):
        last[key]=interpolate(Decoded(base[key],base["latitude"],base["longitude"],{}),lat,lon)
    last["geopotential_1000"]=interpolate(extra.get(hour,"geopotential_1000"),lat,lon)
    rain=base["precipitation"]
    rain_lat=base.get("precipitation_latitude",base["latitude"])
    rain_lon=base.get("precipitation_longitude",base["longitude"])
    last["precipitation"]=interpolate(Decoded(rain,rain_lat,rain_lon,{}),lat,lon)
    dew=mpcalc.dewpoint_from_relative_humidity(last["temperature_2m"]*units.K,np.clip(last["relative_humidity_2m"],.01,100)/100).to("K").m
    last["wet_bulb_2m"]=wet_bulb_psychrometric(last["temperature_2m"],dew,last["surface_pressure"])
    metadata={"model":extra.model,"cycle":extra.cycle,"hour":hour,"interval":interval,"native_interval":steps[-1]-steps[-2] if len(steps)>1 else MODELS[extra.model]["rain"],
              "snowfall_source":("zero-length display window; no accumulation queried" if hour==0 else
                                 ("endpoint GFS CSNOW, KMA surface rule where GFS sets no type: hourly through f120, "
                                  "3h thereafter; not native snowfall mass" if policy.gfs_snow_gapfill(extra.cycle) else
                                  "native endpoint GFS CSNOW: hourly through f120, 3h thereafter; not native snowfall mass"
                                  if policy.hourly_gfs_snow(extra.cycle) else "endpoint GFS CSNOW categorical diagnostic, not native snowfall mass") if extra.model=="gfs" else
                                 "interval tp x share of snow from a network trained on AIFS and IFS snowfall; 2 m RH from a network trained on models with their own"
                                 if extra.model=="aigfs" and policy.aigfs_learned(extra.cycle) else
                                 (("interval tp x chance of snow from the 2 m wet bulb and 925 hPa temperature (fitted to ASOS)"
                                   if policy.pure_snow(extra.cycle) else "interval tp x KMA surface rule")+"; 2 m RH carried down from 1000/925/850 hPa"
                                  +(", GFS-fitted sea correction"+(" (700 hPa, level RH, 925 hPa wind)" if policy.aigfs_sea_full(extra.cycle) else "")
                                    +(" phased in over T2m-T850 8-12 K" if policy.aigfs_sea_ramp(extra.cycle) else "")
                                    if policy.aigfs_sea_rh(extra.cycle) else "")) if extra.model=="aigfs" else
                                 "interval tp x endpoint ptype solid fraction; native sf not disseminated" if diagnostic else
                                 "native accumulated snowfall water equivalent"),
              "ratio_convention":"KMA 2024 manual p88; natural logarithm; "
                                 +("each display window's rain as is (KMA charts)" if policy.kma_snow_window(extra.cycle) else "rain normalized to 3h-equivalent intensity")
                                 +"; cm=mm*ratio/10",
              "depth_caveat":"fresh-snow diagnostic; no melting, compaction, blowing snow or existing snowpack",
              "wet_bulb_method":"MetPy WMO psychrometric vapor pressure inversion",
              "cutoff_convention":"display only; light precipitation remains in interval/cumulative physical totals"}
    temporary=target.with_name(target.name+f".{uuid.uuid4().hex}.tmp")
    target.parent.mkdir(parents=True,exist_ok=True)
    with temporary.open("wb") as stream:
        npz.save(stream,**last)
    temporary.replace(target)
    metadata["sha256"]=hashlib.sha256(target.read_bytes()).hexdigest()
    atomic_json(metadata_path,metadata)
    return last,metadata


def accumulated_snow(extra,hour,interval,cumulative):
    """(fields of the display window with the totals to ``hour``, its frozen and whole rain, diagnosed?)."""
    windows=set(snow_window_ends(extra.model,hour)) if policy.kma_snow_window(extra.cycle) else None
    total_snow=total_depth=window_snow=window_depth=window_rain=None
    phase=[]
    diagnostic=False
    start=0 if cumulative else max(0,hour-interval)
    steps=native_steps(extra.model,hour)
    for previous_end in ([step for step in reversed(steps[1:]) if step<=hour-interval] if cumulative else ()):
        extra.check_budget()
        previous=extra.checkpoint(snow_checkpoint_name(extra,f"snow/{previous_end:03}.npz"))
        if previous is not None:
            total_snow=previous["total_snowfall_water_equivalent"].copy()
            total_depth=previous["total_snowfall_depth_diagnostic"].copy()
            window_rain=previous.get("snow_window_rain")
            diagnostic=bool(previous.get("snowfall_diagnostic",0))
            start=previous_end
            break
    last=None
    if hour==0:
        last=near_surface_fields(extra,0)
        empty=np.zeros_like(last["temperature_2m"],dtype=np.float64)
        last.update({key:empty.copy() for key in ("snow_ratio","snow_expected",
                    "snowfall_water_equivalent","snowfall_depth_diagnostic",
                    "total_snowfall_water_equivalent","total_snowfall_depth_diagnostic")})
        last["snowfall_diagnostic"]=np.array(0.)
    for step_start,end in zip(steps,steps[1:]):
        if end<=start:
            continue
        extra.check_budget()
        current=extra.checkpoint(snow_checkpoint_name(extra,f"snow/{end:03}.npz")) if cumulative else None
        if current is None:
            current=dict(cached_snow_step(extra,end,end-step_start))
            if windows is not None:
                current.update(window_snow_depth(extra.cycle,current,window_rain,end in windows))
            snow=current["snowfall_water_equivalent"]
            depth=current["snowfall_depth_diagnostic"]
            if total_snow is None:
                total_snow=np.zeros_like(snow,dtype=np.float64)
                total_depth=np.zeros_like(depth,dtype=np.float64)
            total_snow=total_snow+snow
            total_depth=total_depth+depth
            # Totals are marked diagnostic once any step in the prefix was diagnosed.
            step_diagnostic=bool(current.get("snowfall_diagnostic",0)) or (cumulative and diagnostic)
            current.update(total_snowfall_water_equivalent=total_snow,
                           total_snowfall_depth_diagnostic=total_depth,
                           snowfall_diagnostic=np.array(float(step_diagnostic)))
            if cumulative:
                with extra.checkpoint_lock(commit=True):
                    extra.save_checkpoint(snow_checkpoint_name(extra,f"snow/{end:03}.npz"),current)
        total_snow=current["total_snowfall_water_equivalent"]
        total_depth=current["total_snowfall_depth_diagnostic"]
        window_rain=current.get("snow_window_rain")
        snow=current["snowfall_water_equivalent"]
        depth=current["snowfall_depth_diagnostic"]
        if window_snow is None:
            window_snow=np.zeros_like(snow)
            window_depth=np.zeros_like(depth)
        if end>hour-interval or cumulative:
            diagnostic=diagnostic or bool(current.get("snowfall_diagnostic",0))
        if end>hour-interval:
            window_snow+=snow
            window_depth+=depth
            if "phase_rain" in current:
                phase.append([current[key] for key in ("phase_snow","phase_rain","phase_error")])
        last=dict(current)
        last.update(snowfall_water_equivalent=window_snow,snowfall_depth_diagnostic=window_depth)
    if last is None:
        raise ValueError("Winter diagnostic requires a positive lead on its native cadence")
    return last,phase,diagnostic


def half_window(extra,end):
    """The 3 h window of AIFS and AIGFS that ends at ``end``, with its own SR depth."""
    half=dict(cached_snow_step(extra,end,ai3h.STEP//2))
    if policy.kma_snow_window(extra.cycle):
        half.update(window_snow_depth(extra.cycle,half,None,True))
    return half


def share_half_steps(extra,ends):
    """Make the 3 h snow steps ``ends`` together with the machine's other leads: each takes a window (one
    interpolation, two steps) that nobody has in hand.

    All late leads of AIFS arrive at once and need the same 14 windows. In the same order they waited for each
    other at every one, for 3.5 minutes, while no other lead was prepared (12-29 12Z). Not for AIGFS: a step
    without the one before it reads more from NOMADS, and its leads arrive one by one.
    """
    if extra.model=="aigfs":
        return
    windows={}
    for end in ends:
        windows.setdefault(ai3h.window(end)[0],[]).append(end)
    while windows:
        busy={}
        for start,steps in windows.items():
            extra.check_budget()
            with ai3h.claim(extra.checkpoints/snow_checkpoint_name(extra,f"steps/{start:03}.claim")) as free:
                if free:
                    for end in steps:
                        cached_snow_step(extra,end,ai3h.STEP//2)    # read when another lead has made it
                else:
                    busy[start]=steps
        if len(busy)==len(windows):
            time.sleep(.1)
        windows=busy


def depth_total(extra,hour):
    """Sum of the 3 h windows' depths up to ``hour`` (at most ai3h.LAST_HOUR), resumed from the last one kept."""
    key="total_snowfall_depth_diagnostic"
    half=ai3h.STEP//2
    ends=list(range(half,hour+1,half))
    total=None
    for index in range(len(ends)-1,-1,-1):
        kept=extra.checkpoint(snow_checkpoint_name(extra,f"depth/{ends[index]:03}.npz"))
        if kept is not None:
            total,ends=kept[key],ends[index+1:]
            break
    share_half_steps(extra,ends)
    for end in ends:
        extra.check_budget()
        depth=half_window(extra,end)["snowfall_depth_diagnostic"].astype(np.float64)
        total=depth if total is None else total+depth
        with extra.checkpoint_lock(commit=True):
            extra.save_checkpoint(snow_checkpoint_name(extra,f"depth/{end:03}.npz"),{key:total})
    return total


def half_step_snow(extra,hour,cumulative):
    """accumulated_snow for a 3 h window of AIFS and AIGFS.

    Snow water: the totals are those of the published 6 h steps. Both halves of the step that holds ``hour`` are
    diagnosed from their own rain and the state at their end, then share the step's snow between them, so the two
    3 h maps always add up to the 6 h amount.
    Depth: each 3 h window by itself, as on the other 3-hourly models' charts and in the weekly guidance (user,
    12-29). KMA's ratio falls with the rain put in, so two halves usually make more than the 6 h window did.
    """
    start,end=ai3h.window(hour)
    whole,_,diagnostic=accumulated_snow(extra.published(),end,ai3h.STEP,cumulative)
    halves=[]
    for half_end in (start+ai3h.STEP//2,end):
        extra.check_budget()
        halves.append(half_window(extra,half_end))
    first=hour<end
    last=dict(halves[0 if first else 1])
    rain=[half["phase_rain"] for half in halves]
    fallen=rain[0]+rain[1]
    rain_share=np.divide(rain[0],fallen,out=np.full_like(fallen,.5),where=fallen>0)
    key="snowfall_water_equivalent"
    parts=[half[key] for half in halves]
    both=parts[0]+parts[1]
    part=whole[key]*np.divide(parts[0],both,out=rain_share.copy(),where=both>0)
    part=np.minimum(np.maximum(part,whole[key]-rain[1]),rain[0])   # no more snow than rain in either half
    part=np.clip(part,0,whole[key])
    last[key]=part if first else whole[key]-part
    last["total_"+key]=whole["total_"+key]-(whole[key]-part if first else 0)
    if cumulative:
        last["total_snowfall_depth_diagnostic"]=depth_total(extra,hour)
    phase=[[last[key] for key in ("phase_snow","phase_rain","phase_error")]]
    return last,phase,diagnostic or any(bool(half.get("snowfall_diagnostic",0)) for half in halves)
