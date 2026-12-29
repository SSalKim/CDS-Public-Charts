"""지점 EPSgram: srf3(5.5일)·mrf6(12일)·lrf6(15일). 중기·장기는 6시간 원자료, srf3은 mid/(3시간 보간값)가 있으면 기상청처럼 3시간 상자다."""
from .canvas import *
from .maps import three_hourly
STATIONS=json.loads((HERE/'stations.json').read_text(encoding='utf-8'))
@functools.lru_cache(1)
def series(cyc):
    fn=work()/'series.npz'       # 한반도 상자(39~33N, 124~131.25E)만 한 번 뽑아 둔다
    if os.path.exists(fn): return dict(np.load(fn))
    D={}
    for h in range(0,361,6):
        z=np.load(work()/f'raw/{h:03}.npz')
        for k in('2t','10u','10v','tcc'): D.setdefault(k,[]).append(z[k][:,64:89,76:106])
        D.setdefault('tp',[]).append(z['tp'][:,144:169,376:406]/20. if 'tp' in z else np.zeros((52,25,30)))
    D={k:np.array(v,'f4') for k,v in D.items()}; t=D['tp']; r=np.zeros_like(t); r[1:]=np.maximum(np.diff(t,axis=0),0); D['rain']=r; np.savez(fn,**D); return D
NOTE3='ML-based 6- to 3-hourly interpolation'
@functools.lru_cache(1)
def series3(cyc):
    """+0~+138시간의 3시간 간격 시계열. 6시간 배수는 원자료 그대로, 그 사이만 보간값을 넣는다."""
    D=series(cyc); R={}
    for k in('2t','10u','10v','tcc','tp'):
        v=np.empty((47,)+D[k].shape[1:],'f4'); v[::2]=D[k][:24]
        for i in range(1,46,2):
            z=np.load(work()/f'mid/{3*i:03}.npz')[k]; v[i]=z[:,76:101,86:116]/20. if k=='tp' else z[:,64:89,76:106]
        R[k]=v
    r=np.zeros_like(R['tp']); r[1:]=np.maximum(np.diff(R['tp'],axis=0),0); R['rain']=r; return R
def epsgram(st,kind,cyc,out):
    end={'srf3':132,'mrf6':288,'lrf6':360}[kind]; w,x0,x1=(952,29.5,918.5) if kind=='lrf6' else (715,34.5,681.5); three=kind=='srf3' and three_hourly(); D3=3 if three else 6; H0=3 if three else 0; end=135 if three else end; n=(end-H0)//D3; init=dt.datetime.strptime(cyc,'%Y%m%d%H'); T0=init+KST
    D=series3(cyc) if three else series(cyc); i=round((55-st['lat'])*4); j=round((st['lon']-105)*4); la,lo=55-i/4,105+j/4; z=np.load(HERE/'terrain.npz')['height'][140+i,420+j]
    g=lambda k:D[k][H0//D3+1:H0//D3+n+1,:,i-64,j-76]; V=[np.clip(g('tcc')/10,0,10),g('rain'),np.hypot(g('10u'),g('10v')),g('2t')-273.15]
    c=Canvas(w,982); X=lambda h:x0+(h-H0)/D3*(x1-x0)/(n+1)
    # 머리글
    c.text(x0+.5,12.7,MODEL+' Meteogram',18,'tb',BLUE,.78); c.text(x0-.5,30.5,st['name'],14,'k',BLUE,1); c.text(x0+2+max(44,14*len(st['name'])+8),29.2,st['english'],16.1,'t',BLUE,.81)
    c.text(x0+.5,46.7,f"Site({st['lat']:.2f}N, {st['lon']:.2f}E, {st['elevation_m']:5.1f}m), Model({la:.2f}N, {lo:.2f}E, {z:5.1f}m)",13.6,'tb','k',.83)
    e,q=(lo-st['lon'])*np.cos(np.radians(la))*111.19,(la-st['lat'])*111.19; d=['N','NNE','NE','ENE','E','ESE','SE','SSE','S','SSW','SW','WSW','W','WNW','NW','NNW'][int((np.degrees(np.arctan2(e,q))%360+11.25)//22.5)%16]
    c.text(x0+.5,61.9,f'EPS point is [ {d} {np.hypot(e,q):.1f} km] far from Station',13.9,'tb','#00cd00',.81)
    r=w-13.; f=lambda t:t.strftime('%HKST %d %b %Y'); c.text(r,12.7,f'Valid : {f(T0+dt.timedelta(hours=H0 or 6))} - {f(T0+dt.timedelta(hours=end))}',18,'tb','k',.79,'r'); c.text(r,27.7,'Issued at '+f(T0),18,'tb',RED,.79,'r')
    o=w-715
    c.text(o+467.3,86.4,'EPS Control',14.6,'tb',RED,1); c.text(o+467.3,101.4,'Deterministic',14.6,'tb',BLUE,.98); c.line([o+565,o+605],[79.5]*2,RED,.8); c.line([o+565,o+605],[93.5]*2,BLUE,.6)
    # 상자 범례
    k=o+640.8; c.line([k,k],[33,102.5],BLUE,.55); c.rect(k-3.7,44.5,k+3.7,91,'#87ceeb',BLUE,.5); c.rect(k-11.7,56.5,k+11.7,79.5,'#87ceeb',BLUE,.5,6); c.line([k-11.7,k+11.7],[67.8]*2,BLUE,.5,7)
    for s,a,b in(('max',655,37),('90%',662,48),('75%',669,59.6),('median',669,71),('25%',669,82.7),('10%',662,94.4),('min',655,105)): c.text(o+a,b,s,10.3,'a',BLUE,1)
    # 격자점 위치도
    B=(o+390.5,32.5,o+460.5,102.5); clip=c.rect(*B,'w','k',.8,8); clip.set_fill(True)
    class M:
        f=B
        def px(m,a,b): return (B[0]+B[2])/2+(np.asarray(a)-lo)/.25*15.5,(B[1]+B[3])/2-(np.asarray(b)-la)/.25*15.5
    outline(c,M(),'sido','k',.55,9,clip); outline(c,M(),'coast:10m:.06:0','k',.45,9,clip); outline(c,M(),'cultural:admin_0_boundary_lines_land:10m','k',.45,9,clip)
    for a in(-1,0,1):
        for b in(-1,0,1): c.ax.plot((B[0]+B[2])/2+a*15.5,(B[1]+B[3])/2+b*15.5,'o',ms=4,mfc='#00cd00' if a or b else RED,mec='none',zorder=11)
    c.ax.plot(*M().px(st['lon'],st['lat']),'o',ms=5,mfc='none',mec=BLUE,mew=.7,zorder=12)
    # 네 그래프
    days=[(h,T0+dt.timedelta(hours=h)) for h in range(H0,end+7,3)]
    for p,(v,top,name) in enumerate(zip(V,(107.5,333.5,559.5,786.5),('Total Cloud Cover(1/10)',f'Precipitation(mm/{D3}hr)','10m Wind Speed(m/s)','2m Temperature(C)'))):
        bot=top+170; m=v[:,:51]; Q=np.percentile(m,[0,10,25,50,75,90,100],axis=1); ctl,det=v[:,0],v[:,51]
        if p==0: y0,y1,s=0,10,2
        elif p==1: y0,y1=0,max(1 if three else 2,int(np.ceil(1.12*max(Q[4].max(),ctl.max())))); s={1:.3,2:.4,3:.5}.get(y1) or (1 if y1<6 else 2 if y1<10 else int(np.ceil(y1/4.5)))     # 원본 12장에서 읽은 규칙. 결정론과 멤버 최대는 넣지 않으며, 넘친 최대는 위에 빨간 값으로 적는다
        elif p==2: y0,y1=0,int(np.ceil(max(m.max(),det.max()))); s=int(np.ceil(y1/7))
        else: y0,y1=int(np.floor(min(m.min(),det.min()))),int(np.ceil(max(m.max(),det.max()))); s=int(np.ceil((y1-y0)/8)); y1=y1 if y1-y0>=6 else y0+6
        Y=lambda a:bot-(np.asarray(a,float)-y0)/(y1-y0)*170
        c.text(x0+.5,top-14.9+(.7 if p else 0),name,15.2,'tb','k',.87); three and p==1 and c.text(x1,top-14.2,NOTE3,11.4,'a','#666666',.95,'r'); box=c.rect(x0,top,x1,bot,z=1)
        for a in np.arange(y0,y1+1e-6,s):
            yy=Y(a); u=f'{a:.1f}' if s<1 else f'{a:.0f}'; c.line([x0-6,x0],[yy]*2,'#27408b',1.1,9); c.line([x1,x1+6],[yy]*2,'#27408b',1.1,9)
            if y0<a<y1: c.line([x0,x1],[yy]*2,'#bebebe',.9,2,ls=(0,(5,10)))
            c.text(x0-15.,yy+4.4,u,13.1,'a','k',min(1,(x0-15.8)/width(u,13.1,1,'a')),'r'); c.text(x1+13.,yy+4.4,u,13.1,'a')
        for h,t in days:
            if h>end+(0 if three else 3): continue
            if t.hour==0:
                wk=t.weekday() in(5,6,0); c.line([X(h)]*2,[top,bot],'#ffa500' if wk else ('#ffb6b6' if kind=='srf3' else '#7fc57f'),1.6 if wk else (1.3 if kind=='srf3' else .9),3,alpha=.95)
            if t.hour==12 and kind=='srf3' and h>H0: c.line([X(h)]*2,[top,bot],'#7fc57f',.9,3)
        for h in range(H0,end+D3+1,D3):
            t=T0+dt.timedelta(hours=h); c.line([X(h)]*2,[bot,bot+7],'#27408b',1.1,9)
            if h>end: continue
            if three:
                if t.hour%6==0 and t.hour: c.text(X(h),bot+14.,f'{t.hour:02}',11.2,'tb','#00cd00',.9,'c')
                if t.hour==(T0.hour+3)%24: c.text(X(h),bot+24.6,t.strftime('%a %d'),14.6,'tb',{5:BLUE,6:RED}.get(t.weekday(),'k'),.787,'c')
            elif t.hour in(9,21) and t.hour==T0.hour: c.text(X(h),bot+24.6,t.strftime('%a %d'),14.6,'tb',{5:BLUE,6:RED}.get(t.weekday(),'k'),.787,'c')
            elif t.hour!=T0.hour and (kind=='srf3' or t.hour in((21,3) if T0.hour==9 else (9,15))): c.text(X(h),bot+14.,f'{t.hour:02}',11.2 if kind=='srf3' else 10.5,'tb','#00cd00',.9,'c')
        c.rect(x0,top,x1,bot,'none','#27408b',1.3,14)
        bw=8 if kind!='lrf6' else 7.6; sh=-D3/2 if p==1 else 0
        for k in range(n):
            x=X(H0+(k+1)*D3+sh); q=np.clip(Y(Q[:,k]),top,bot)
            for a in(c.line([x,x],[q[0],q[6]],BLUE,.6,5),c.rect(x-1.6,q[5],x+1.6,q[1],'#87ceeb',BLUE,.55,6),c.rect(x-bw/2,q[4],x+bw/2,q[2],'#87ceeb',BLUE,.55,7),c.line([x-bw/2,x+bw/2],[q[3]]*2,BLUE,.6,8)): a.set_clip_path(box)
            if p==1 and Q[6,k]>y1: c.text(x,top-1.4,f'{Q[6,k]:.0f}',10.4,'tb',RED,.95,'c')
        for v1,co in((det,BLUE),(ctl,RED)):
            x=[X(H0+(k+1)*D3+sh) for k in range(n)]; a=c.line(x,Y(v1),co,.7,11); a.set_clip_path(box); b=c.ax.plot(x,np.where(Y(v1)>bot-.6,np.nan,Y(v1)),'o',ms=2.6,mfc=co,mec='none',zorder=12)[0]; b.set_clip_path(box)
        if p==3:   # 낮 최고(09~21시)·밤 최저(21~09시): 그 12시간의 값(양 끝 포함)에서 멤버별로 뽑아 중앙값. 학습한 보간값도 쓴다(12-29 사용자)
            T=D['2t'][:,:51,i-64,j-76]-273.15
            for h in range(H0,end+1,3):
                t=T0+dt.timedelta(hours=h)
                if t.hour not in(6,18): continue
                m=T[max(0,h-9+D3-1)//D3:(h+3)//D3+1]
                if len(m)*D3<12: continue
                hi=t.hour==18; val=float(np.median(m.max(0) if hi else m.min(0))); co=RED if hi else BLUE
                xx=X(h-1.5) if three else X(h); c.ax.plot(xx,Y(val),'o',ms=4.4,mfc=co,mec='none',zorder=13); c.text(xx+(0 if three else 2),top-2.8 if hi else top+10.4,f'{val:.1f}',11.4,'tb',co,.95,'c')
    return c.save(out)
