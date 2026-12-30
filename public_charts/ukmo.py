"""Regional ASDI input and incremental, mass-bounded UKMO winter diagnostics."""
from datetime import datetime,timedelta,timezone
import hashlib
import io
import json
from pathlib import Path
import time
import uuid

import numpy as np
import requests

from . import policy
from .dates import parse_cycle
from .diagnostics import pure_snow_share,snow_ratio,wet_bulb_psychrometric
from .chart_style import SNOW_THRESHOLD
from .extended_sources import ExtraFields,DiagnosticDeferred
from .sources import NotReady,SourceDeferred,atomic_json
from . import npz

BASE="https://met-office-atmospheric-model-data.s3.eu-west-2.amazonaws.com"
BOUNDS=(29,45,115,138)
PROFILE_LEVELS=(1000,975,950,925,900,850,800,750,700)
DIAGNOSTIC_VERSION="ukmo-winter-v3-native-swe"
# From policy.UKMO_BELOW_GROUND_CUTOVER, sr_valid keeps cells where 850 hPa is below ground. The new
# name stops steps cached under the old rule (and restored from the Actions cache) from being reused.
BELOW_GROUND_DIAGNOSTIC_VERSION="ukmo-winter-v4-below-ground"
# From policy.UKMO_SNOW_RAIN_SPLIT_CUTOVER sub-freezing snowfall is precipitation minus rainfall.
RAIN_SPLIT_DIAGNOSTIC_VERSION="ukmo-winter-v5-rain-split"
# policy.kma_snow_window: SR depth settled at the ends of the display windows.
KMA_WINDOW_DIAGNOSTIC_VERSION="ukmo-winter-v6-kma-window"
# From policy.PURE_SNOW_CUTOVER the snowfall is split in every cell (split_snowfall).
PURE_SNOW_DIAGNOSTIC_VERSION="ukmo-winter-v7-split"
FREEZING_K=273.15
# One slow answer among the hundreds of range requests of a lead is asked again in place; until 12-28 it sent the
# whole lead back to the queue (4-8 min, five or so leads a cycle).
REQUEST_ATTEMPTS=3
TRANSIENT_STATUS=(429,500,502,503,504)


def snowfall_amount(rate_mm,precipitation,large_scale_rain,interval_max_temperature):
    """Snowfall (mm) for one native interval, never above total precipitation.

    rainfall_accumulation and snowfall_rate are large-scale only; convective rain has no
    accumulation field. Where the screen temperature never rises above 0 C during the interval
    convective rain is negligible, so precipitation minus large-scale rain is the snowfall.
    Elsewhere the rate-based amount is kept.
    """
    frozen=interval_max_temperature<=FREEZING_K
    split=np.clip(precipitation-large_scale_rain,0,None)
    return bounded_swe(np.where(frozen,split,rate_mm),precipitation)


def split_snowfall(precipitation,large_scale_rain,convective_snow,large_scale_snow,convective_rain,temperature_k):
    """Snowfall (mm) for one native interval at any temperature, never above total precipitation.

    Precipitation, large-scale rain and convective snow are accumulations or interval means. What is left
    is large-scale snow plus convective rain, published only as instant rates, so it is shared out in the
    proportion of those two rates (where both are zero, all snow up to 1 C). snowfall_amount used the
    large-scale snow rate alone in cells above freezing at any time of the interval: on 2026122800 +72..78 h
    it gave 0.65-0.77 of the model's own snowpack growth on land at 0-1 C; this split gives 1.06-1.27.
    """
    rest=np.clip(precipitation-large_scale_rain-convective_snow,0,None)
    large_scale_snow,convective_rain=np.clip(large_scale_snow,0,None),np.clip(convective_rain,0,None)
    rates=large_scale_snow+convective_rain
    share=np.where(rates>1e-3,large_scale_snow/np.maximum(rates,1e-3),temperature_k<=FREEZING_K+1)
    return bounded_swe(convective_snow+rest*share,precipitation)


def source_open_error(error):
    """Recover the retryable reason fsspec hides behind FileNotFoundError when opening a URL.

    fsspec's HTTP ``info()`` turns any failure of its size probe, including our own
    NotReady (404) and SourceDeferred (429/5xx, timeouts, input budget), into
    FileNotFoundError.  A URL that cannot be opened is a missing upload, not a corrupt
    forecast, so it must stay pending instead of failing the whole batch.
    """
    seen=set()
    cause=error.__cause__ or error.__context__
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause,NotReady) or not isinstance(cause,Exception):
            return cause
        cause=cause.__cause__ or cause.__context__
    return NotReady("UKMO field has not arrived")


def source_url(cycle,hour,token):
    run=parse_cycle(cycle)
    maximum=69 if run.hour in (6,18) else 168
    if hour<0 or hour>maximum or hour>54 and hour%native_interval(hour):
        raise ValueError("UKMO forecast hour is outside the supported native cadence")
    valid=run+timedelta(hours=hour)
    return f"{BASE}/global-deterministic-10km/{run:%Y%m%dT%H%MZ}/{valid:%Y%m%dT%H%MZ}-PT{hour:04}H00M-{token}.nc"


def native_interval(hour):
    return 1 if hour<=54 else 3 if hour<=144 else 6


def diagnostic_ends(start,end):
    return [hour for hour in (*range(3,145,3),*range(150,169,6)) if start<hour<=end]


class NativeReader:
    def __init__(self,root,cycle,*,deadline=None,fallback=None,bounds=BOUNDS,whole_file=False):
        self.root,self.cycle=Path(root),cycle
        # whole_file: one GET of the ~7-8 MB file instead of h5py's ~16-30 ranged reads, which are
        # round-trip bound and serialised by h5py's global lock (meteogram, 12-19: ~3 s vs ~1 s).
        self.whole_file=whole_file
        self.deadline=deadline
        self.fallback=Path(fallback) if fallback is not None else None
        self.bounds=tuple(bounds)
        self.wrap_longitude=policy.ukmo_dateline_enabled(cycle) and self.bounds[3]>180
        self.longitude_version=2 if self.wrap_longitude else 1
        self.records=[]
        self.requests=self.bytes=0
        self.grid=None

    def check(self):
        from .sources import check_cancelled
        check_cancelled()
        if self.deadline is not None and time.monotonic()>=self.deadline:
            raise DiagnosticDeferred("ukmo_input_budget")

    def path(self,hour,token,levels=()):
        suffix="_"+"-".join(map(str,levels)) if levels else ""
        directory=self.root if self.bounds==BOUNDS else self.root/("asia-east-v2" if self.wrap_longitude else "asia")
        return directory/f"{self.cycle}_{hour:03}_{token}{suffix}.npz"

    def cached(self,path,hour,token,levels):
        try:
            meta=json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
            if (meta.get("cycle"),meta.get("hour"),meta.get("token"),meta.get("levels"))!=(self.cycle,hour,token,list(levels)):
                return None
            if tuple(meta.get("bounds",BOUNDS))!=self.bounds:
                return None
            if meta.get("longitude_version",1)!=self.longitude_version:
                return None
            if meta.get("sha256")!=hashlib.sha256(path.read_bytes()).hexdigest():
                return None
            with np.load(path,allow_pickle=False) as data:
                arrays={key:data[key] for key in data.files}
            self.validate_grid(arrays)
            return arrays,meta
        except (OSError,ValueError,KeyError):
            return None

    def validate_grid(self,arrays):
        lat,lon=arrays["latitude"],arrays["longitude"]
        if len(lat)<2 or len(lon)<2 or not (np.diff(lat)>0).all() or not (np.diff(lon)>0).all():
            raise ValueError("Invalid UKMO native coordinates")
        if self.wrap_longitude:
            spacing=float(np.median(np.diff(lon)))
            if (lon[0]-self.bounds[2]>spacing*1.1 or self.bounds[3]-lon[-1]>spacing*1.1
                    or np.max(np.diff(lon))>spacing*1.1):
                raise ValueError("UKMO wrapped coordinates do not cover the requested longitude range")
        for key,values in arrays.items():
            if not np.isfinite(values).all() or key not in {"latitude","longitude"} and values.shape!=(len(lat),len(lon)):
                raise ValueError("Invalid UKMO regional field")

    def field(self,hour,token,levels=(),*,unit=None,duration=None):
        self.check()
        path=self.path(hour,token,levels)
        result=self.cached(path,hour,token,levels)
        if result is None and self.fallback is not None:
            result=self.cached(self.fallback/path.relative_to(self.root),hour,token,levels)
        if result is None:
            from . import grib_stage
            url=source_url(self.cycle,hour,token)
            result=None if self.wrap_longitude else grib_stage.ukmo_lookup(url,self.cycle,hour,token,levels,self.bounds)
            if result is None:
                result=self.download(hour,token,levels)
                if not self.wrap_longitude:
                    grib_stage.ukmo_record(url,self.cycle,hour,*result)
            arrays,meta=result
            path.parent.mkdir(parents=True,exist_ok=True)
            temporary=path.with_name(path.name+f".{uuid.uuid4().hex}.tmp")
            with temporary.open("wb") as stream:
                npz.save(stream,**arrays)
            temporary.replace(path)
            meta={**meta,"sha256":hashlib.sha256(path.read_bytes()).hexdigest()}
            atomic_json(path.with_suffix(".json"),meta)
        arrays,meta=result
        if self.grid is not None and (not np.array_equal(arrays["latitude"],self.grid[0]) or not np.array_equal(arrays["longitude"],self.grid[1])):
            raise ValueError("UKMO fields do not share the same native grid")
        self.grid=arrays["latitude"],arrays["longitude"]
        if unit is not None and meta["attrs"]["units"]!=unit:
            raise ValueError(f"Unexpected UKMO units for {token}")
        if duration is not None and meta.get("bounds_seconds")!=[(hour-duration)*3600,hour*3600]:
            raise ValueError("UKMO native amount/mean interval differs from requested interval")
        return arrays,meta

    def value(self,hour,token,unit,*,duration=None):
        return self.field(hour,token,unit=unit,duration=duration)[0]["value"]

    def download(self,hour,token,levels):
        import h5py
        from fsspec.implementations.http_sync import HTTPFileSystem
        reader=self
        before_bytes=self.bytes
        transport={}
        class Session(requests.Session):
            def request(self,*args,**kwargs):
                for attempt in range(1,REQUEST_ATTEMPTS+1):
                    reader.check()
                    remaining=max(.1,reader.deadline-time.monotonic()) if reader.deadline is not None else 15
                    kwargs["timeout"]=(min(3,remaining),min(15,remaining))
                    try:
                        response=super().request(*args,**kwargs)
                        if response.status_code not in TRANSIENT_STATUS:
                            break
                        reason=f"http_{response.status_code}"
                        response.close()
                    except (requests.ConnectionError,requests.Timeout,requests.exceptions.ChunkedEncodingError) as error:
                        # The last one, a transfer cut half-way, is not a ConnectionError in requests.
                        reason=type(error).__name__
                    print(json.dumps({"event":"ukmo_source_retry","model":"ukmo","cycle":reader.cycle,"hour":hour,
                                      "parameter":token,"error":reason,"attempt":attempt}),flush=True)
                    if attempt==REQUEST_ATTEMPTS:
                        raise SourceDeferred("ukmo_source_transient")
                    time.sleep(attempt)
                reader.requests+=1
                if response.status_code in (404,410):
                    response.close()
                    raise NotReady("UKMO field has not arrived")
                response.raise_for_status()
                reader.bytes+=len(response.content)
                if response.headers.get("Last-Modified"):
                    transport["last_modified"]=response.headers["Last-Modified"]
                return response
        url=source_url(self.cycle,hour,token)
        started=datetime.now(timezone.utc).isoformat()
        run=parse_cycle(self.cycle)
        with Session() as session:
            session.headers["User-Agent"]="CDS-UKMO-regional/1.0"
            block_size=262144 if self.bounds==BOUNDS else 1048576
            if self.whole_file:
                handle=io.BytesIO(session.get(url).content)
            else:
                fs=HTTPFileSystem(block_size=block_size)
                fs.session,fs.js=session,False
                try:
                    handle=fs.open(url,"rb",block_size=block_size)
                except FileNotFoundError as error:
                    raise source_open_error(error) from None
            with handle as stream,h5py.File(stream,"r") as data:
                if (int(data["forecast_period"][()])!=hour*3600 or int(data["forecast_reference_time"][()])!=int(run.timestamp())
                        or int(data["time"][()])!=int((run+timedelta(hours=hour)).timestamp())):
                    raise ValueError("UKMO initialization/valid-time mismatch")
                lat,lon=data["latitude"][()],data["longitude"][()]
                if self.wrap_longitude:
                    lon=lon%360
                yi=np.flatnonzero((lat>=self.bounds[0])&(lat<=self.bounds[1]))
                xi=np.flatnonzero((lon>=self.bounds[2])&(lon<=self.bounds[3]))
                if self.wrap_longitude:
                    xi=xi[np.argsort(lon[xi])]
                candidates=[(name,value) for name,value in data.items() if isinstance(value,h5py.Dataset)
                            and value.ndim in (2,3) and value.shape[-2:]==(len(lat),len(lon))
                            and name not in {"flag","status_flag"}]
                if len(candidates)!=1 or len(yi)<2 or len(xi)<2:
                    raise ValueError("Ambiguous or empty UKMO regional field")
                name,variable=candidates[0]
                if bool(levels)!=(variable.ndim==3):
                    raise ValueError("Unexpected UKMO pressure coordinate")
                arrays={"latitude":lat[yi],"longitude":lon[xi]}
                # Keep the two native slabs separate; wrapping must not fetch all longitudes.
                column_runs=np.split(xi,np.flatnonzero(np.diff(xi)!=1)+1)
                def read_region(dataset,level_index,dtype):
                    chunks=[]
                    for columns in column_runs:
                        select=(slice(yi[0],yi[-1]+1),slice(columns[0],columns[-1]+1))
                        if level_index is not None:
                            select=(level_index,*select)
                        chunks.append(np.asarray(dataset[select],dtype=dtype))
                    return np.concatenate(chunks,axis=-1) if len(chunks)>1 else chunks[0]
                for level in levels or (None,):
                    level_index=None
                    if level is not None:
                        indices=np.flatnonzero(np.isclose(data["pressure"][()],level*100))
                        if len(indices)!=1:
                            raise ValueError("Missing UKMO pressure level")
                        level_index=int(indices[0])
                    values=read_region(variable,level_index,np.float64)
                    if "_FillValue" in variable.attrs:
                        values[values==variable.attrs["_FillValue"]]=np.nan
                    suffix="" if level is None else f"_{level}"
                    arrays["value"+suffix]=values
                    flag="flag" if "flag" in data else "status_flag" if "status_flag" in data else None
                    if level is not None:
                        if flag is None:
                            raise ValueError("UKMO pressure field lacks its terrain status flag")
                        arrays["flag"+suffix]=read_region(data[flag],level_index,np.int8)
                if (np.diff(arrays["latitude"])<0).all():
                    arrays={key:value[::-1] if key=="latitude" else value if key=="longitude" else value[::-1,:]
                            for key,value in arrays.items()}
                self.validate_grid(arrays)
                def plain(value):
                    if isinstance(value,bytes): return value.decode()
                    if isinstance(value,np.ndarray): return value.tolist()
                    if isinstance(value,np.generic): return value.item()
                    return value
                meta={"url":url,"cycle":self.cycle,"hour":hour,"token":token,"levels":list(levels),"variable":name,
                      "bounds":list(self.bounds),"longitude_version":self.longitude_version,
                      "attrs":{key:plain(value) for key,value in variable.attrs.items() if key not in {"DIMENSION_LIST","REFERENCE_LIST"}},
                      "bounds_seconds":plain(data["forecast_period_bnds"][()]) if "forecast_period_bnds" in data else None}
        self.records.append({"source_host":"met-office-atmospheric-model-data.s3.eu-west-2.amazonaws.com",
                             "kind":"ukmo_netcdf","request_started_at":started,
                             "observed_at":datetime.now(timezone.utc).isoformat(),"bytes":self.bytes-before_bytes,**transport})
        return arrays,meta


def estimate_surface_pressure(heights,terrain,levels=PROFILE_LEVELS):
    z=np.stack([heights[f"value_{p}"] for p in levels])
    if not (np.diff(z,axis=0)>0).all():
        raise ValueError("Nonmonotonic UKMO geopotential profile")
    lower=np.clip((z<=terrain).sum(axis=0)-1,0,len(levels)-2)
    z0=np.take_along_axis(z,lower[None],axis=0)[0]
    z1=np.take_along_axis(z[1:],lower[None],axis=0)[0]
    logp=np.log(np.asarray(levels)*100.)
    pressure=np.exp(logp[lower]+(terrain-z0)/(z1-z0)*(logp[lower+1]-logp[lower]))
    if not np.isfinite(pressure).all() or ((pressure<(50000 if levels==PROFILE_LEVELS else 25000))|(pressure>110000)).any():
        raise ValueError("Unphysical estimated UKMO surface pressure")
    return pressure


def collect_ukmo(cycle,hour,root,*,deadline=None,upper_level=None,include_products=False):
    """``include_products`` adds what anltpw/anlsfc need (full catalog only): 10 m wind and specific
    humidity on sources.PW_LEVELS from the native RH and temperature; the 2 m dewpoint is later taken
    from the screen RH already read here."""
    from .sources import PW_LEVELS
    root=Path(root)
    full=policy.ukmo_full_catalog(cycle,hour)
    include_products=include_products and full
    product_keys={"wind_u_10m","wind_v_10m",*(f"specific_humidity_{level}" for level in PW_LEVELS)} if include_products else set()
    upper_level=upper_level or (300 if "gph300" in policy.products(cycle) else 200)
    version=(3 if policy.ukmo_dateline_enabled(cycle) else 2) if full else 1
    directory=root/"fields"/cycle/"ukmo"/f"{hour:03}"
    path=directory/"fields.npz"
    try:
        meta=json.loads((directory/"metadata.json").read_text(encoding="utf-8"))
        if ((meta.get("model"),meta.get("cycle"),meta.get("hour"),meta.get("collector_version"))==("ukmo",cycle,hour,version)
                and (not full or meta.get("upper_level")==upper_level)):
            if meta.get("sha256")==hashlib.sha256(path.read_bytes()).hexdigest():
                with np.load(path,allow_pickle=False) as data:
                    cached={key:data[key] for key in data.files}
                if product_keys<=cached.keys():
                    return cached,meta,{"requests":0,"bytes":0}
    except (OSError,ValueError,KeyError):
        pass
    from .sources import BOUNDS as ASIA_BOUNDS
    source=NativeReader(root/"ukmo-native",cycle,deadline=deadline,bounds=ASIA_BOUNDS if full else BOUNDS)
    height_levels=tuple(sorted({*PROFILE_LEVELS,500,upper_level},reverse=True)) if full else PROFILE_LEVELS
    temperature_levels=(925,850,700,500,upper_level) if full else (925,850)
    wind_levels=temperature_levels if full else (925,)
    heights,_=source.field(hour,"geopotential_height_on_pressure_levels",height_levels,unit="m")
    temperature,_=source.field(hour,"temperature_on_pressure_levels",temperature_levels,unit="K")
    speed,_=source.field(hour,"wind_speed_on_pressure_levels",wind_levels,unit="m s-1")
    direction,_=source.field(hour,"wind_direction_on_pressure_levels",wind_levels,unit="degrees")
    terrain=source.value(0,"height_of_orography","m")
    arrays={"latitude":heights["latitude"],"longitude":heights["longitude"],"terrain_height":terrain,
            "pressure_msl":source.value(hour,"pressure_at_mean_sea_level","Pa"),
            "temperature_2m":source.value(hour,"temperature_at_screen_level","K"),
            "relative_humidity_2m":source.value(hour,"relative_humidity_at_screen_level","1")*100,
            "surface_pressure":estimate_surface_pressure(heights,terrain,height_levels),
            **{f"temperature_{level}":temperature[f"value_{level}"] for level in temperature_levels},
            "valid_925":speed["flag_925"]==0,"valid_850":temperature["flag_850"]==0,
            **{f"wind_u_{level}":-speed[f"value_{level}"]*np.sin(np.deg2rad(direction[f"value_{level}"])) for level in wind_levels},
            **{f"wind_v_{level}":-speed[f"value_{level}"]*np.cos(np.deg2rad(direction[f"value_{level}"])) for level in wind_levels},
            **{f"geopotential_{level}":heights[f"value_{level}"]*9.80665 for level in height_levels}}
    if full:
        import metpy.calc as mpcalc
        from metpy.units import units
        humidity,_=source.field(hour,"relative_humidity_on_pressure_levels",(925,850,700),unit="1")
        for level in (925,850,700):
            dew=mpcalc.dewpoint_from_relative_humidity(arrays[f"temperature_{level}"]*units.K,
                    np.clip(humidity[f"value_{level}"],.0001,1)).to("K")
            arrays[f"specific_humidity_{level}"]=mpcalc.specific_humidity_from_dewpoint(level*units.hPa,dew).to("kg/kg").m
        for level in temperature_levels:
            arrays[f"valid_{level}"]=(heights[f"flag_{level}"]==0)&(temperature[f"flag_{level}"]==0)&(speed[f"flag_{level}"]==0)
    if include_products:
        import metpy.calc as mpcalc
        from metpy.units import units
        extra_levels=tuple(level for level in PW_LEVELS if level not in temperature_levels)
        column_temperature={level:arrays[f"temperature_{level}"] for level in PW_LEVELS if level in temperature_levels}
        if extra_levels:
            more,_=source.field(hour,"temperature_on_pressure_levels",extra_levels,unit="K")
            column_temperature.update({level:more[f"value_{level}"] for level in extra_levels})
        column,_=source.field(hour,"relative_humidity_on_pressure_levels",PW_LEVELS,unit="1")
        for level in PW_LEVELS:
            if f"specific_humidity_{level}" in arrays:
                continue
            dew=mpcalc.dewpoint_from_relative_humidity(column_temperature[level]*units.K,
                    np.clip(column[f"value_{level}"],.0001,1)).to("K")
            q=mpcalc.specific_humidity_from_dewpoint(level*units.hPa,dew).to("kg/kg").m
            # A level under the terrain may carry no value; the column integral never reads it there.
            arrays[f"specific_humidity_{level}"]=np.where(np.isfinite(q),q,0.)
        speed10=source.value(hour,"wind_speed_at_10m","m s-1")
        direction10=source.value(hour,"wind_direction_at_10m","degrees")
        arrays["wind_u_10m"]=-speed10*np.sin(np.deg2rad(direction10))
        arrays["wind_v_10m"]=-speed10*np.cos(np.deg2rad(direction10))
    if not all(np.isfinite(value).all() for value in arrays.values()):
        raise ValueError("Nonfinite UKMO base inputs")
    directory.mkdir(parents=True,exist_ok=True)
    temporary=path.with_suffix(".tmp")
    with temporary.open("wb") as stream: npz.save(stream,**arrays)
    temporary.replace(path)
    meta={"model":"ukmo","cycle":cycle,"hour":hour,"collector_version":version,"upper_level":upper_level if full else None,
          "sha256":hashlib.sha256(path.read_bytes()).hexdigest(),"sources":source.records}
    atomic_json(directory/"metadata.json",meta)
    return arrays,meta,{"requests":source.requests,"bytes":source.bytes}


# The Met Office packs accumulations with a small quantum, so a dry cell can come back as
# -2**-17 m (-0.0076 mm). One such cell in the 2026121712 h162 file failed the h168 lead in
# every run for a day. Amounts down to this tolerance count as 0; anything lower is still bad.
PACKING_NOISE_MM=.05


def nonnegative_amount(values,name):
    """Amount in mm with packing noise below 0 set to 0; NaN or a real negative raises."""
    if not np.isfinite(values).all() or (values<-PACKING_NOISE_MM).any():
        raise ValueError(f"Invalid UKMO {name}")
    return np.maximum(values,0)


def bounded_swe(snow,precipitation):
    snow=nonnegative_amount(snow,"snow/precipitation amount")
    precipitation=nonnegative_amount(precipitation,"snow/precipitation amount")
    return np.minimum(snow,precipitation)


class RainDiagnostics(ExtraFields):
    def __init__(self,root,cycle,base,*,checkpoint_root=None,deadline=None,asia=False):
        super().__init__(root,"ukmo",cycle,deadline=deadline)
        if checkpoint_root is not None: self.checkpoints=Path(checkpoint_root)/cycle/"ukmo"
        from .sources import BOUNDS as ASIA_BOUNDS
        self.native=NativeReader(self.checkpoints/"native",cycle,deadline=deadline,fallback=Path(root)/"ukmo-native",
                                 bounds=ASIA_BOUNDS if asia else BOUNDS)
        self.native.grid=base["latitude"],base["longitude"]
        self.shape=base["pressure_msl"].shape
        self.prefix_name=("rain-asia-east-v2" if policy.ukmo_dateline_enabled(cycle) else "rain-asia-v1") if asia else "rain-korea-v1"

    def step(self,end):
        name=f"{self.prefix_name}/steps/{end:03}.npz"
        cached=self.checkpoint(name)
        if cached is not None: return cached["rain"]
        rain=np.zeros(self.shape)
        for hour in (range(end-2,end+1) if end<=54 else (end,)):
            duration=native_interval(hour)
            rain+=nonnegative_amount(self.native.value(hour,f"precipitation_accumulation-PT{duration:02}H","m",
                                                       duration=duration)*1000,"precipitation")
        with self.checkpoint_lock(commit=True): self.save_checkpoint(name,{"rain":rain})
        return rain

    def window(self,start,end):
        total=np.zeros(self.shape)
        for hour in diagnostic_ends(start,end): total+=self.step(hour)
        return total

    def total(self,end):
        total=np.zeros(self.shape);start=0
        for previous in reversed(diagnostic_ends(0,end)):
            saved=self.checkpoint(f"{self.prefix_name}/totals/{previous:03}.npz")
            if saved is not None: total=saved["rain"];start=previous;break
        for hour in diagnostic_ends(start,end):
            self.check_budget()
            total=total+self.step(hour)
            with self.checkpoint_lock(commit=True): self.save_checkpoint(f"{self.prefix_name}/totals/{hour:03}.npz",{"rain":total})
        return total


class WinterDiagnostics(ExtraFields):
    def __init__(self,root,cycle,base,hour,*,checkpoint_root=None,deadline=None,progress=None):
        super().__init__(root,"ukmo",cycle,deadline=deadline,progress=progress)
        if checkpoint_root is not None: self.checkpoints=Path(checkpoint_root)/cycle/"ukmo"
        self.native=NativeReader(self.checkpoints/"native",cycle,deadline=deadline,fallback=Path(root)/"ukmo-native")
        self.native.grid=base["latitude"],base["longitude"]
        self.base,self.hour=base,hour
        self.below_ground=policy.ukmo_below_ground(cycle)
        # Above 100% is used as 100% (see policy.winter_rh_cap) instead of dropping the cell.
        self.rh_limit=np.inf if policy.winter_rh_cap(cycle) else 100.2
        self.rain_split=policy.ukmo_snow_rain_split(cycle)
        from .sources import snow_window_ends
        self.windows=set(snow_window_ends("ukmo",hour)) if policy.kma_snow_window(cycle) else None
        self.split=policy.pure_snow(cycle)
        self.version=(PURE_SNOW_DIAGNOSTIC_VERSION if self.split else
                      KMA_WINDOW_DIAGNOSTIC_VERSION if self.windows is not None else
                      RAIN_SPLIT_DIAGNOSTIC_VERSION if self.rain_split else
                      BELOW_GROUND_DIAGNOSTIC_VERSION if self.below_ground else DIAGNOSTIC_VERSION)

    def step(self,end):
        name=f"{self.version}/steps/{end:03}.npz"
        cached=self.checkpoint(name)
        if cached is not None: return cached
        source=self.native
        empty=np.zeros_like(self.base["pressure_msl"],dtype=np.float64)
        rain,snow,raw=empty.copy(),empty.copy(),empty.copy()
        for hour in (range(end-2,end+1) if end<=54 else (end,)):
            duration=native_interval(hour)
            now=source.value(hour,"snowfall_rate","m s-1")
            before=source.value(hour-duration,"snowfall_rate","m s-1")
            conv=source.value(hour,f"snowfall_rate_from_convection_mean-PT{duration:02}H","m s-1",duration=duration)
            q=nonnegative_amount(source.value(hour,f"precipitation_accumulation-PT{duration:02}H","m",
                                              duration=duration)*1000,"precipitation")
            s=((before+now)/2+conv)*duration*3600000
            rain+=q
            if self.split:
                large_scale=source.value(hour,f"rainfall_accumulation-PT{duration:02}H","m",duration=duration)*1000
                rates=[source.value(at,"rainfall_rate_from_convection","m s-1") for at in (hour-duration,hour)]
                scale=duration*3600000
                snow+=split_snowfall(q,large_scale,conv*scale,(before+now)/2*scale,(rates[0]+rates[1])/2*scale,
                                     source.value(hour,"temperature_at_screen_level","K"))
            elif self.rain_split:
                large_scale=source.value(hour,f"rainfall_accumulation-PT{duration:02}H","m",duration=duration)*1000
                tmax=source.value(hour,f"temperature_at_screen_level_max-PT{duration:02}H","K",duration=duration)
                snow+=snowfall_amount(s,q,large_scale,tmax)
            else:
                snow+=bounded_swe(s,q)
            raw+=s
        t=source.value(end,"temperature_at_screen_level","K")
        rh=source.value(end,"relative_humidity_at_screen_level","1")*100
        t850=source.field(end,"temperature_on_pressure_levels",(850,),unit="K")[0]
        if not np.isfinite(rh).all(): raise ValueError("Nonfinite UKMO screen RH")
        # Out-of-range cells are already excluded by sr_valid; do not discard the whole lead.
        humidity_valid=(rh>=-.2)&(rh<=self.rh_limit)
        # Below the terrain the UM's extrapolated 850 hPa temperature picks the SR coefficients, as
        # the other models' extrapolated values do; earlier cycles dropped those cells entirely.
        valid=humidity_valid if self.below_ground else humidity_valid&(t850["flag_850"]==0)
        surface={"temperature_c":t-273.15,"humidity":np.clip(rh,0,100),"temperature_850_c":t850["value_850"]-273.15}
        # Preserve model snowfall; surface occurrence conditions apply only to SR depth.
        result={"rain":rain,"swe":snow,"raw_swe":raw,"sr_valid":valid}
        if self.windows is None:
            result["depth"]=snow_ratio(rain,surface["temperature_c"],surface["humidity"],surface["temperature_850_c"],
                                       interval_hours=max(3,native_interval(end)))[1]
        else:
            result.update(surface)  # settle() gives the depth where a display window ends
        with self.checkpoint_lock(commit=True): self.save_checkpoint(name,result)
        if self.progress:
            self.progress("ukmo_snow_qc",{"hour":end,"limited_cells":int((raw>snow+1e-6).sum()),
                                         "limited_swe_sum":float((raw-snow).sum()),"sr_invalid_cells":int((~valid).sum())})
        return result

    def settle(self,step,hour,carried):
        """(depth, rain carried on) of one step: KMA's SR over the whole display window (extended_sources.window_snow_depth)."""
        if self.windows is None: return step["depth"],None
        rain=step["rain"] if carried is None else carried+step["rain"]
        if hour not in self.windows: return np.zeros_like(rain),rain
        return snow_ratio(rain,step["temperature_c"],step["humidity"],step["temperature_850_c"],interval_hours=None)[1],np.zeros_like(rain)

    def prefix(self,end):
        prefix=f"{self.version}/totals"
        total=None;start=0
        for previous in reversed(diagnostic_ends(0,end)):
            total=self.checkpoint(f"{prefix}/{previous:03}.npz")
            if total is not None: start=previous;break
        if total is None:
            zero=np.zeros_like(self.base["pressure_msl"],dtype=np.float64)
            total={key:zero.copy() for key in ("rain","swe","depth")}
            total["sr_valid"]=np.ones_like(zero,dtype=bool)
        for hour in diagnostic_ends(start,end):
            self.check_budget()
            step=self.step(hour)
            depth,carried=self.settle(step,hour,total.get("window_rain"))
            total={"rain":total["rain"]+step["rain"],"swe":total["swe"]+step["swe"],"depth":total["depth"]+depth,
                   "sr_valid":total["sr_valid"]&step["sr_valid"]}|({} if carried is None else {"window_rain":carried})
            with self.checkpoint_lock(commit=True): self.save_checkpoint(f"{prefix}/{hour:03}.npz",total)
        return total

    def fields(self,interval,*,cumulative):
        import metpy.calc as mpcalc
        from metpy.units import units
        zero=np.zeros_like(self.base["pressure_msl"],dtype=np.float64)
        window={key:zero.copy() for key in ("rain","swe","depth")}
        window["sr_valid"]=np.ones_like(zero,dtype=bool)
        carried=None
        for hour in diagnostic_ends(self.hour-interval,self.hour):
            step=self.step(hour)
            depth,carried=self.settle(step,hour,carried)
            window["depth"]+=depth
            for key in ("rain","swe"): window[key]+=step[key]
            window["sr_valid"]&=step["sr_valid"]
        total=self.prefix(self.hour) if cumulative else window
        rh=self.base["relative_humidity_2m"]
        dew=mpcalc.dewpoint_from_relative_humidity(self.base["temperature_2m"]*units.K,np.clip(rh,.01,100)/100).to("K").m
        wet=wet_bulb_psychrometric(self.base["temperature_2m"],dew,self.base["surface_pressure"])
        arrays={**self.base,"precipitation":window["rain"],"snow_expected":(window["swe"]>SNOW_THRESHOLD).astype(float),
                "snowfall_water_equivalent":window["swe"],"snowfall_depth_diagnostic":window["depth"],
                "total_snowfall_water_equivalent":total["swe"],"total_snowfall_depth_diagnostic":total["depth"],
                "wet_bulb_2m":wet}
        if self.split:
            arrays["pure_snow_share"]=pure_snow_share(window["swe"],window["rain"])
        # Steps and totals saved before the cap reached their cycle still carry the humidity mask.
        # Their depth was already computed at no more than 100%, so the mask is simply dropped.
        capped=np.isinf(self.rh_limit)
        masks={"snowfall_depth_diagnostic":window["sr_valid"]|capped,
               "total_snowfall_depth_diagnostic":total["sr_valid"]|capped,"wet_bulb_2m":(rh>=-.2)&(rh<=self.rh_limit)}
        if not self.below_ground: masks[925]=self.base["valid_925"]
        return arrays,total["rain"],masks


def produce_ukmo(cycle,hour,root,existing,publish,*,force=False,checkpoint_root=None,progress=None):
    from .producer import collect_garbage,compose,encode,crop
    from .plotter import render
    from .chart_style import PUBLIC_PROFILE
    from .sources import MODELS,accumulation_hours
    started=time.monotonic()
    base,meta,_=collect_ukmo(cycle,hour,root,deadline=started+180)
    if progress: progress("base",{"observed_at":datetime.now(timezone.utc).isoformat(),"sources":meta["sources"],"seconds":time.monotonic()-started})
    interval=accumulation_hours("ukmo",hour) or 0
    completed=set(existing);timings={"plot_seconds":0.,"encode_seconds":0.}
    full=policy.ukmo_full_catalog(cycle,hour)
    def emit(product,domain,frame=None,alias_of=None):
        identity=policy.key("ukmo",cycle,hour,product,domain)
        if not force and identity in completed: return
        path=Path(root)/"images"/"ukmo"/f"{cycle}_{hour:03}_{product}_{domain}.webp"
        if frame is not None:
            began=time.monotonic();encode(frame,path,palette=policy.palette_enabled(cycle),cycle=cycle)
            timings["encode_seconds"]+=time.monotonic()-began
        publish(product,domain,path if frame is not None else None,**({"alias_of":alias_of} if alias_of else {}))
        completed.add(identity)
        if path.exists(): path.unlink()
    def draw(arrays,product,domain,*,accumulation=None,masks=None,panel=False):
        from .quality import closed_contour_predicate,display_fields
        began=time.monotonic()
        arrays=display_fields(arrays,cycle,domain,model_id="ukmo")
        if progress: progress("product_started",{"product":product,"domain":domain})
        frame=render(arrays,cycle,hour,product,domain,None,accumulation=accumulation,
                     model_name=policy.TITLES["ukmo"],precipitation_hours=interval,precipitation_field="precipitation",
                     source_note=MODELS["ukmo"]["attribution"],profile=PUBLIC_PROFILE,physical_barb_spacing=True,
                     model_id="ukmo",field_masks=masks,contour_filter=closed_contour_predicate(arrays,cycle),
                     diagnostic_snowfall=True,diagnostic_label="Diagnostic",return_frame=True,panel=panel)
        # Figures hold reference cycles; without this the earlier Asia charts stay resident and
        # a full lead peaked near 1.6 GiB instead of 1.2 GiB. The other models already do this.
        collect_garbage()
        timings["plot_seconds"]+=time.monotonic()-began
        if progress: progress("product_finished",{"product":product,"domain":domain,"seconds":time.monotonic()-began})
        return frame
    def surface_products():
        # anltpw/anlsfc after every other chart of the lead (policy.surface_products).
        names=policy.surface_products(cycle) if full else ()
        missing=[(product,domain) for domain in ("asia","hkor") for product in names
                 if force or policy.key("ukmo",cycle,hour,product,domain) not in completed]
        if not missing: return
        from .moisture import product_arrays
        arrays,meta,_=collect_ukmo(cycle,hour,root,deadline=time.monotonic()+180,include_products=True)
        if progress: progress("surface",{"observed_at":datetime.now(timezone.utc).isoformat(),"sources":meta["sources"]})
        fields=product_arrays("ukmo",cycle,arrays)
        for product,domain in missing:
            emit(product,domain,draw(crop(fields,domain),product,domain))
    try:
        if full:
            for domain in ("asia","hkor"):
                selected=crop(base,domain)
                # From the below-ground cutover nothing is blanked: like every other model, levels
                # under the terrain show the UM's extrapolated values (smoothed on the Asia map).
                masks=({} if policy.ukmo_below_ground(cycle) else
                       {level:selected[f"valid_{level}"] for level in (200,300,500,700,850,925) if f"valid_{level}" in selected})
                for product in policy.products(cycle):
                    if force or policy.key("ukmo",cycle,hour,product,domain) not in completed:
                        emit(product,domain,draw(selected,product,domain,masks=masks))
            if force or policy.key("ukmo",cycle,hour,"surfce","asia") not in completed:
                rain=RainDiagnostics(root,cycle,base,checkpoint_root=checkpoint_root,deadline=time.monotonic()+180,asia=True)
                amount=rain.window(hour-interval,hour)
                if progress: progress("surface",{"observed_at":datetime.now(timezone.utc).isoformat(),"sources":rain.native.records})
                emit("surfce","asia",draw({**base,"precipitation":amount},"surfce","asia"))
            base=crop(base,"hkor")
        if not policy.winter("ukmo",cycle):
            rain=RainDiagnostics(root,cycle,base,checkpoint_root=checkpoint_root,deadline=time.monotonic()+300)
            arrays={**base,"precipitation":rain.window(hour-interval,hour)}
            emit("surfce","hkor",draw(arrays,"surfce","hkor"))
            for name in ("acptot","acptot1"): emit(name,"hkor",alias_of=("surfce","hkor"))
            if force or policy.key("ukmo",cycle,hour,"acrain","hkor") not in completed:
                total=rain.total(hour)
                emit("acrain","hkor",draw(arrays,"acrain","hkor",accumulation=total))
            emit("acrain1","hkor",alias_of=("acrain","hkor"))
            surface_products()
            return {"complete":policy.expected_keys("ukmo",cycle,hour)<=completed,**timings}
        diag=WinterDiagnostics(root,cycle,base,hour,checkpoint_root=checkpoint_root,deadline=time.monotonic()+300,progress=progress)
        for name in ("acptot","acrain"):
            if not force and all(policy.key("ukmo",cycle,hour,name+s,"hkor") in completed for s in policy.winter_suffixes(cycle)): continue
            arrays,total,masks=diag.fields(interval,cumulative=name=="acrain")
            if progress: progress("window" if name=="acptot" else "total",{"observed_at":datetime.now(timezone.utc).isoformat(),"sources":diag.native.records})
            frames=[]
            for product in (name,name+"_snow",name+"_snowdepth"):
                frames.append(draw(arrays,product,"hkor",accumulation=total,masks=masks,panel=True))
            for suffix in policy.winter_suffixes(cycle):
                product=name+suffix
                if not force and policy.key("ukmo",cycle,hour,product,"hkor") in completed: continue
                emit(product,"hkor",compose(frames,suffix=="1",cycle))
        if full: emit("surfce","hkor",alias_of=("acptot","hkor"))
        surface_products()
    except NotReady as error:
        return {"complete":False,"pending":str(error),"pending_reason":getattr(error,"reason",None),**timings}
    return {"complete":policy.expected_keys("ukmo",cycle,hour)<=completed,**timings}
