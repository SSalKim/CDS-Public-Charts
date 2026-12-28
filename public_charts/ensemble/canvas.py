"""KMA EPSG 도판과 같은 캔버스·글자·지도 도구. 좌표는 모두 원본 PNG의 픽셀(왼쪽 위 0,0)."""
import json,os,functools,datetime as dt,numpy as np,matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.textpath import TextPath
from matplotlib.font_manager import FontProperties as FP
from matplotlib.patches import PathPatch,Rectangle
from matplotlib.collections import LineCollection
from matplotlib.transforms import Affine2D
from PIL import Image
import cartopy
from pathlib import Path

HERE = Path(__file__).resolve().parent
ASSETS = HERE.parent
cartopy.config["data_dir"] = Path(os.environ.get("PUBLIC_CHARTS_MAP_DIR", ASSETS/"maps"))
_STIX = matplotlib.get_data_path()+"/fonts/ttf/"
# The free fonts of the other charts; station names in NanumBarunGothic (user, 12-28).
FONT = {"tb": FP(fname=_STIX+"STIXGeneralBol.ttf"), "t": FP(fname=_STIX+"STIXGeneral.ttf"),
        "a": FP(fname=str(ASSETS/"fonts/texgyreheros-regular.otf")), "k": FP(fname=str(ASSETS/"fonts/NanumBarunGothic.ttf")),
        "d": FP(family="DejaVu Sans")}

# The other map lines the charts draw (``lines``): daily.fetch_maps loads them once.
MAP_KINDS = ('coast:10m:.06:0', 'coast:50m:.25:.05', 'coast:50m:.9:.12', 'cultural:admin_0_boundary_lines_land:10m', 'lakes:Lake Baikal|Lake Balkhash|Aral Sea', 'lakes:Lake Baikal|Lake Balkhash|Aral Sea|Lake Ladoga|Lake Onega|Lake Erie|Lake Ontario|Lake Michigan|Lake Superior|Lake Huron|Lake Winnipeg|Great Slave Lake|Great Bear Lake|Lake Athabasca', 'oldborder', 'physical:coastline:10m')


def work():
    """The folder of one cycle: raw/{lead}.npz (fetch.py) and mid/{lead}.npz (the interpolated 3-hourly leads)."""
    return Path(os.environ["PUBLIC_ENSEMBLE_WORK"])


RESERVED=[]; SS=3; KST=dt.timedelta(hours=9); BLUE='#0000ff'; RED='#ff0000'
MODEL='ECMWF AIFS-ENS (N320 M51)'; SOURCE='ECMWF Open Data (CC BY 4.0)'; DET='AIFS-Single'
@functools.lru_cache(4000)
def glyphs(s,f): return TextPath((0,0),s,size=100,prop=FONT[f])
@functools.lru_cache(4000)
def extents(s,f): return glyphs(s,f).get_extents()      # 곡선을 푸는 계산이라 느리다
# 격자 이름은 원본(GrADS)처럼 굵기가 일정한 선 글씨다. 칸 너비 .62, 높이 1, 간격 .82
_O=[(.31+.31*np.sin(t),.5-.5*np.cos(t)) for t in np.linspace(0,2*np.pi,17)]
STROKE={'0':[_O,[(.1,.12),(.52,.88)]],'1':[[(.12,.2),(.32,0),(.32,1)]],'2':[[(.02,.24),(.1,.06),(.31,0),(.52,.06),(.6,.24),(.52,.46),(0,1),(.62,1)]],
 '3':[[(.05,0),(.58,0),(.28,.4),(.48,.44),(.6,.6),(.6,.78),(.48,.95),(.28,1),(.1,.95),(0,.82)]],'4':[[(.45,1),(.45,0),(0,.68),(.62,.68)]],'5':[[(.55,0),(.08,0),(.04,.44),(.3,.36),(.52,.45),(.62,.66),(.52,.9),(.3,1),(.1,.95),(0,.82)]],
 '6':[[(.56,.12),(.36,0),(.14,.1),(.02,.4),(.02,.72),(.14,.94),(.32,1),(.52,.92),(.62,.7),(.52,.48),(.32,.4),(.12,.48),(.02,.7)]],'7':[[(0,0),(.62,0),(.2,1)]],
 '8':[[(.31,.45),(.08,.34),(.08,.1),(.31,0),(.54,.1),(.54,.34),(.31,.45),(.04,.6),(.04,.88),(.31,1),(.58,.88),(.58,.6),(.31,.45)]],'9':[[(.6,.3),(.5,.52),(.3,.6),(.1,.52),(0,.3),(.1,.08),(.3,0),(.48,.06),(.6,.28),(.6,.6),(.48,.9),(.26,1),(.06,.88)]],
 'E':[[(.6,0),(0,0),(0,1),(.6,1)],[(0,.47),(.42,.47)]],'W':[[(0,0),(.15,1),(.31,.25),(.47,1),(.62,0)]],'N':[[(0,1),(0,0),(.62,1),(.62,0)]],'S':[[(.6,.14),(.46,.02),(.2,0),(.04,.12),(.06,.34),(.54,.6),(.6,.82),(.46,.98),(.16,1),(0,.86)]],'Q':[_O,[(.36,.74),(.62,1.04)]]}
def width(s,size,hs=1,f='a'):
    if f=='m': return .68*size*(.82*(len(s)-1)+.62)
    return extents(s,f).x1*size/100*hs
class Canvas:
    def __init__(c,w,h):
        c.w,c.h=w,h; c.fig=plt.figure(figsize=(w/72,h/72),dpi=72*SS,facecolor='w'); c.ax=c.fig.add_axes([0,0,1,1]); c.ax.set_xlim(0,w); c.ax.set_ylim(h,0); c.ax.axis('off'); c.ax.set_autoscale_on(False)
    def text(c,x,y,s,size,f='a',color='k',hs=1.,anchor='l',z=20,clip=None,rot=0):
        if f=='tb': s=s.replace('\u00a0','\u00a0'*2)      # Times는 F A 사이가 붙어 보인다
        if f=='m':
            h=.68*size; x-={'l':0,'r':1,'c':.5}[anchor]*width(s,size,1,'m')
            for i,q in enumerate(s):
                for g in STROKE[q]: g=np.array(g); a=c.line(x+h*(.82*i+g[:,0]),y-h+h*g[:,1],color,min(.85,.1*h+.1),z); a.set_clip_on(clip is not None); clip is not None and a.set_clip_path(clip)
            return
        p=glyphs(s,f); b=extents(s,f); k=size/100; w=b.x1*k*hs; dx={'l':0,'r':-w,'c':-(b.x0*k*hs+w)/2}[anchor]
        a=PathPatch(p,fc=color,ec='none',lw=0,zorder=z,transform=Affine2D().scale(k*hs,-k).translate(dx,0).rotate_deg(rot).translate(x,y)+c.ax.transData); c.ax.add_artist(a)      # add_patch는 쓰지도 않는 자료 범위를 글자마다 계산한다
        if clip is not None: a.set_clip_path(clip)
        else: a.set_clip_on(False)
    def line(c,x,y,color='k',lw=1.,z=5,**k): return c.ax.plot(x,y,color=color,lw=lw,zorder=z,**k)[0]
    def rect(c,x0,y0,x1,y1,fc='none',ec='none',lw=0,z=5,**k): r=Rectangle((x0,y0),x1-x0,y1-y0,fc=fc,ec=ec,lw=lw,zorder=z,**k); c.ax.add_patch(r); return r
    def save(c,path):
        c.fig.canvas.draw(); a=np.asarray(c.fig.canvas.buffer_rgba())[:,:,:3]; plt.close(c.fig)
        i=Image.fromarray(a).resize((c.w,c.h),Image.BOX); os.makedirs(os.path.dirname(path),exist_ok=True)
        # 색상표·기본색은 그대로 두고 나머지 섞인 색만 줄인다
        keep=[q for q in dict.fromkeys(list(RESERVED)+['#ffffff','#000000','#0000ff','#ff0000','#666666'])]
        q=np.asarray(i).reshape(-1,3).astype('i4'); un,inv=np.unique((q[:,0]<<16)|(q[:,1]<<8)|q[:,2],return_inverse=True); p=np.c_[un>>16,(un>>8)&255,un&255]; used=set(map(tuple,p.tolist())); rgb=lambda q:tuple(int(q[k:k+2],16) for k in(1,3,5)); keep=[rgb(q) for q in keep if rgb(q) in used]
        # 글자 테두리가 지도 색으로 물들지 않게, 글자색마다 흰색까지의 중간색을 팔레트에 둔다
        for q,n in(('#000000',18),('#ff0000',7),('#0000ff',7),('#0000cd',5),('#ffa500',5),('#006400',5),('#00cd00',4),('#6a6a6a',4)):
            if rgb(q) in used or q[1:] in('000000','ff0000','0000ff'): keep+=[k for k in(tuple(int(round(v+(255-v)*t/n)) for v in rgb(q)) for t in range(n)) if k not in keep]
        rest=i.quantize(256-len(keep),method=Image.Quantize.MEDIANCUT,dither=Image.Dither.NONE).getpalette()[:3*(256-len(keep))]
        from scipy.spatial import cKDTree
        v=np.array([x for q in keep for x in q]+rest,'u1').reshape(-1,3)
        idx=cKDTree(v.astype('f8')).query(p)[1]
        g=np.where(np.ptp(v.astype(int),axis=1)<2)[0]; m=np.ptp(p,axis=1)<4; idx[m]=g[cKDTree(v[g].astype('f8')).query(p[m])[1]]; idx=idx.astype('u1')      # 회색은 회색끼리만 짝짓는다
        o=Image.fromarray(idx[inv].reshape(c.h,c.w),'P'); o.putpalette(v.tobytes()); o.convert('RGB').save(path,lossless=True,quality=60,method=4) if str(path).endswith('.webp') else o.save(path,optimize=True); return i
# ---- 지도 -------------------------------------------------------------------
def lcc(lon,lat):
    r=6371229.; a,b,p0=np.radians([30,60,38]); T=lambda p:np.tan(np.pi/4+p/2); n=np.log(np.cos(a)/np.cos(b))/np.log(T(b)/T(a)); F=np.cos(a)*T(a)**n/n
    q=np.radians(np.clip(lat,-60,89.99)); rho=r*F/T(q)**n; t=n*np.radians((np.asarray(lon)-126+180)%360-180); return rho*np.sin(t),r*F/T(p0)**n-rho*np.cos(t)
def lcc_inv(x,y):
    r=6371229.; a,b,p0=np.radians([30,60,38]); T=lambda p:np.tan(np.pi/4+p/2); n=np.log(np.cos(a)/np.cos(b))/np.log(T(b)/T(a)); F=np.cos(a)*T(a)**n/n
    d=r*F/T(p0)**n-y; rho=np.hypot(x,d); return 126+np.degrees(np.arctan2(x,d)/n),np.degrees(2*np.arctan((r*F/rho)**(1/n))-np.pi/2)
class LccMap:
    def __init__(m,frame,xl,yl): m.f,m.xl,m.yl=frame,xl,yl
    def px(m,lon,lat):
        x,y=lcc(lon,lat); f=m.f; return f[0]+(x-m.xl[0])/(m.xl[1]-m.xl[0])*(f[2]-f[0]),f[1]+(m.yl[1]-y)/(m.yl[1]-m.yl[0])*(f[3]-f[1])
    def inv(m,u,v): f=m.f; return lcc_inv(m.xl[0]+(u-f[0])/(f[2]-f[0])*(m.xl[1]-m.xl[0]),m.yl[1]-(v-f[1])/(f[3]-f[1])*(m.yl[1]-m.yl[0]))
class PolarMap:
    def __init__(m,frame,c=(340.463,358.525),lon0=100.,k=213.82): m.f,m.c,m.l,m.k=frame,c,lon0,k
    def px(m,lon,lat): r=2*m.k*np.tan(np.radians(90-np.asarray(lat))/2); t=np.radians(np.asarray(lon)-m.l); return m.c[0]+r*np.sin(t),m.c[1]+r*np.cos(t)
    def inv(m,u,v): x,y=u-m.c[0],v-m.c[1]; return m.l+np.degrees(np.arctan2(x,y)),90-2*np.degrees(np.arctan(np.hypot(x,y)/2/m.k))
ASIA=lambda:LccMap((1.5,24.5,892.,647.5),(-5637502,3965042),(-2919176,3803683))
KOREA=lambda f:LccMap(f,(-619431,583701),(-721281,601288))
NHEM=lambda:PolarMap((.5,19.,680.5,698.5))
def parts(geoms):
    for g in geoms:
        if g is None: continue
        for h in getattr(g,'geoms',[g]):
            if h.geom_type=='Polygon':
                for r in (h.exterior,*h.interiors): yield np.array(r.coords)[:,:2]
            elif h.geom_type.startswith('Multi') or h.geom_type=='GeometryCollection': yield from parts([h])
            else: yield np.array(h.coords)[:,:2]
@functools.lru_cache(None)
def lines(kind):
    import cartopy.io.shapereader as sr
    from shapely.geometry import shape
    # KMA 원본(GrADS 지도)에 맞춘 선: 작은 섬 생략, 큰 호수와 옛 아랄해, 옛 소련 내부 경계 없음
    if kind.startswith('coast'):
        _,res,small,tol=kind.split(':'); small,tol=float(small),float(tol); from shapely.geometry import LineString
        big=[p for p in lines(f'physical:coastline:{res}') if not np.allclose(p[0],p[-1]) or np.ptp(p,axis=0).max()>=small]
        return [np.array(LineString(p).simplify(tol).coords) for p in big] if tol else big
    if kind.startswith('lakes'):
        names=kind.split(':')[1].split('|'); L=[r.geometry for r in sr.Reader(sr.natural_earth('50m','physical','lakes')).records() if r.attributes['name'] in names]
        if 'Aral Sea' in names: L=[g for g in L if not(58<g.centroid.x<62 and 43<g.centroid.y<47)]+[r.geometry for r in sr.Reader(sr.natural_earth('10m','physical','lakes_historic')).records() if 57<r.geometry.centroid.x<63 and 42<r.geometry.centroid.y<48]
        return list(parts(L))
    if kind=='oldborder':
        from shapely import contains_xy; from shapely.ops import unary_union
        U='RUS KAZ UZB TKM KGZ TJK GEO ARM AZE UKR BLR MDA EST LVA LTU'.split(); A=unary_union([r.geometry for r in sr.Reader(sr.natural_earth('50m','cultural','admin_0_countries')).records() if r.attributes['ADM0_A3'] in U]).buffer(.03).buffer(-.12); out=[]
        for p in lines('cultural:admin_0_boundary_lines_land:50m'):
            ok=~contains_xy(A,p[:,0],p[:,1]); cut=np.flatnonzero(np.diff(ok.astype(int)))+1; out+=[q for q,k in zip(np.split(p,cut),np.split(ok,cut)) if k[0] and len(q)>1]
        return out
    if kind=='sido': return list(parts(shape(f['geometry']) for f in json.load(open(ASSETS/'maps/korea_ctp_law.geojson',encoding='utf-8'))['features']))
    cat,name,res=kind.split(':'); return list(parts(sr.Reader(sr.natural_earth(res,cat,name)).geometries()))
_OUT={}
def outline(c,m,kind,color,lw,z,clip):
    f=m.f; key=(kind,round(f[2]-f[0],2),round(f[3]-f[1],2),m.xl) if isinstance(m,LccMap) else None; out=_OUT.get(key) if key else None
    if out is None:
        out=project(m,kind)
        if key: _OUT[key]=[p-np.array([f[0],f[1]]) for p in out]
    else: out=[p+np.array([f[0],f[1]]) for p in out]
    a=LineCollection(out,colors=color,linewidths=lw,zorder=z,capstyle='round'); c.ax.add_collection(a,autolim=False); a.set_clip_path(clip)
def project(m,kind):
    f=m.f; out=[]
    for p in lines(kind):
        x,y=m.px(p[:,0],p[:,1]); ok=(x>f[0]-30)&(x<f[2]+30)&(y>f[1]-30)&(y<f[3]+30)
        if not ok.any(): continue
        if len(x)>1: jump=np.hypot(np.diff(x),np.diff(y))>250; cut=np.flatnonzero(jump)+1; out+=[np.c_[a,b] for a,b in zip(np.split(x,cut),np.split(y,cut)) if len(a)>1]
    return out
def graticule(c,m,lons,lats,lw,dash,color,z,clip,span=(-20,89)):
    for o in lons: x,y=m.px(np.full(300,float(o)),np.linspace(*span,300)); c.line(x,y,color,lw,z,ls=(0,dash)).set_clip_path(clip)
    for a in lats:
        t=np.linspace(-180,180,721) if isinstance(m,PolarMap) else np.linspace(20,220,500); x,y=m.px(t,np.full(len(t),float(a))); c.line(x,y,color,lw,z,ls=(0,dash)).set_clip_path(clip)
def edges(c,m,lons,lats,size,clip,z=30,color='#555555'):
    """격자선이 틀과 만나는 곳에 경도(위·아래)와 위도(좌·우) 이름. 북반구 도판은 네 변 모두 경도."""
    f=m.f; nm=lambda o:'0' if o%360==0 else '180E' if o%360==180 else f'{o%360}E' if o%360<180 else f'{360-o%360}W'; la=lambda a:f'{a}N' if a>0 else 'EQ' if a==0 else f'{-a}S'
    def cross(x,y,axis,val):
        d=(x if axis else y)-val; i=np.flatnonzero(d[1:]*d[:-1]<0); return [(x[j]+(x[j+1]-x[j])*d[j]/(d[j]-d[j+1]),y[j]+(y[j+1]-y[j])*d[j]/(d[j]-d[j+1])) for j in i]
    h=size*.68; polar=isinstance(m,PolarMap)
    for o in lons:
        x,y=m.px(np.full(600,float(o)),np.linspace(-20,84,600)); s=nm(o); w=width(s,size,1,'m')
        for v,yy in((f[1],f[1]+h+1.5),(f[3],f[3]-1.5)):
            for u,_ in cross(x,y,0,v):
                if f[0]+w/2<u<f[2]-w/2: c.text(u,yy,s,size,'m',color,1,'c',z)
        if polar:
            for v,an in((f[0],'l'),(f[2],'r')):
                for _,q in cross(x,y,1,v):
                    if f[1]+12<q<f[3]-12: c.text(v+(2 if an=='l' else -2),q+h/2,s,size,'m',color,1,an,z)
    if polar: return
    for a in lats:
        t=np.linspace(20,220,800); x,y=m.px(t,np.full(800,float(a)))
        for v,an in((f[0],'l'),(f[2],'r')):
            for _,q in cross(x,y,1,v):
                if f[1]+14<q<f[3]-14: c.text(v+(2 if an=='l' else -2),q+h/2,la(a),size,'m',color,1,an,z)
@functools.lru_cache(24)
def _pixels(kind,shape,pitch):
    m=object.__new__(kind); m.__dict__.update(shape); f=m.f
    u=np.linspace(f[0],f[2],int((f[2]-f[0])/pitch)+1); w=np.linspace(f[1],f[3],int((f[3]-f[1])/pitch)+1); lo,la=m.inv(*np.meshgrid(u,w))
    for a in(u,w,lo,la): a.flags.writeable=False
    return u,w,lo,la
def sample(m,value,lat0,lon0,step,pitch=2.,smooth=0.):
    """위경도 격자(북→남)를 틀 안의 픽셀 격자로 옮긴다. smooth는 격자 칸 단위 가우스 폭."""
    from scipy.ndimage import map_coordinates,gaussian_filter
    f=m.f; v=np.asarray(value,'f8'); full=v.shape[1]*step>=359.9
    if full: v=np.concatenate([v[:,-40:],v,v[:,:40]],1); lon0=lon0-40*step
    if smooth: v=gaussian_filter(v,smooth)
    u,w,lo,la=_pixels(type(m),tuple((k,tuple(q) if isinstance(q,(list,tuple)) else q) for k,q in vars(m).items()),pitch)
    if full: lo=lo%360
    return u,w,map_coordinates(v,[(lat0-la)/step,(lo-lon0)/step],order=1,mode='nearest')
def roomy(p):
    """현업과 같은 규칙: 1,200제곱픽셀보다 작은 구역과 그 둘레보다 짧은 열린 선에는 숫자를 붙이지 않는다."""
    x,y=(p-p[0]).T
    if np.hypot(x[-1],y[-1])>1: return np.hypot(np.diff(x),np.diff(y)).sum()>=2*np.sqrt(np.pi*1200)
    return abs(np.dot(x[:-1],y[1:])-np.dot(x[1:],y[:-1]))/2>=1200
def label_lines(c,cs,levels,size,clip,frame,gap=330,minlen=75,color='k',taken=None,fmt='{:g}',z=12):
    """등치선 이름: 선이 곧은 곳을 골라 일정 간격으로 놓고 그 자리의 선을 비운다."""
    taken=[] if taken is None else taken; keep=[]
    for lev,path in zip(cs.levels,cs.get_paths()):
        if not len(path.vertices): continue
        on=any(abs(lev-q)<1e-6 for q in levels); s=fmt.format(lev); half=width(s,size)/2+3
        for seg in path._iter_connected_components():
            p=seg.vertices
            if len(p)<2: continue
            d=np.r_[0,np.cumsum(np.hypot(*np.diff(p,axis=0).T))]; cuts=[]
            if on and d[-1]>minlen+2*half and roomy(p):
                n=max(1,int(d[-1]//gap)); 
                for i in range(n):
                    best=None
                    for t in np.arange(d[-1]*i/n+half+2,d[-1]*(i+1)/n-half-2,6):
                        a,b,q=[np.array([np.interp(t+o,d,p[:,0]),np.interp(t+o,d,p[:,1])]) for o in(-half,half,0)]
                        if not(frame[0]+half+3<q[0]<frame[2]-half-3 and frame[1]+half+3<q[1]<frame[3]-half-3): continue
                        if any(np.hypot(*(q-k[:2]))<k[2]+half for k in taken): continue
                        bend=2*half-np.hypot(*(b-a)); far=abs(t-d[-1]*(i+.5)/n)/gap
                        if best is None or bend*2+far<best[0]: best=(bend*2+far,t,q,b-a)
                    if best and best[0]<8:
                        _,t,q,v=best; ang=np.degrees(np.arctan2(v[1],v[0])); ang=(ang+90)%180-90; taken.append((q[0],q[1],half)); cuts.append((t-half,t+half)); r=np.radians(ang); off=size*.36
                        c.text(q[0]-np.sin(r)*off,q[1]+np.cos(r)*off,s,size,'a',color,1,'c',z+1,clip,ang)
            a=0.
            for l,h in cuts+[(d[-1],d[-1])]:
                if l>a: t=np.r_[a,d[(d>a)&(d<l)],l]; keep.append((lev,np.c_[np.interp(t,d,p[:,0]),np.interp(t,d,p[:,1])]))
                a=h
    return keep
def contour(c,x,y,v,levels,thick,labels,size,clip,frame,lw=(.75,1.35),color='k',taken=None,fmt='{:g}',z=12,gap=330,minlen=75):
    cs=c.ax.contour(x,y,v,levels=levels,colors='k',linewidths=0); k=label_lines(c,cs,labels,size,clip,frame,gap=gap,minlen=minlen,color=color,taken=taken,fmt=fmt,z=z); cs.remove()
    a=LineCollection([p for _,p in k],colors=color,linewidths=[lw[1] if thick(l) else lw[0] for l,_ in k],zorder=z); c.ax.add_collection(a,autolim=False); a.set_clip_path(clip)
def centers(x,y,v,radius,prom,frame,margin=6):
    """픽셀 격자에서 반경 안 최고·최저이고 둘레 평균과 prom 이상 차이 나는 중심."""
    from scipy.ndimage import maximum_filter,minimum_filter
    n=int(radius/(x[1]-x[0])); g=np.hypot(*np.mgrid[-n:n+1,-n:n+1])<=n; ring=np.hypot(*np.mgrid[-n:n+1,-n:n+1]); ring=(ring<=n)&(ring>n-1.5); out=[]; A,B=np.nonzero(ring); top,low=maximum_filter(v,footprint=g),minimum_filter(v,footprint=g)
    for hi,e in((True,top),(False,low)):
        for i,j in np.argwhere((v==e)&(top>low)):      # 사방이 같은 값(비 없는 곳)은 중심이 될 수 없다
            if not(margin<i<len(y)-margin and margin<j<len(x)-margin): continue
            a,b=A+i-n,B+j-n; ok=(a>=0)&(b>=0)&(a<len(y))&(b<len(x)); r=v[a[ok],b[ok]]
            if abs(v[i,j]-r.mean())>=prom and not any(np.hypot(x[j]-q[1],y[i]-q[2])<radius*1.05 and q[0]==hi for q in out): out.append((hi,x[j],y[i],v[i,j]))
    return out
def when(t): return t.strftime('%d ')+t.strftime('%b').upper()+t.strftime(' %Y')
