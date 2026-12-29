"""강수량(mp03·mp06·days·mpda), 강수확률, 평균/편차, 스파게티, 북반구 도판."""
from .canvas import *
RC='#b3b4de #ffea6e #ffdc1f #e0b900 #ccaa00 #cdffb4 #68f24e #35cc1b #87d9ff #07abff #008dde #0077b3 #da87ff #c23eff #ad07ff #7f00bf #fa8585 #f63e3e #d50000 #bf0000 #008000'.split()
RL=[0,1,2,3,4,5,6,8,10,12,15,18,20,25,30,40,50,60,70,80,100]
SP={'mslp':('#ffffff #e3d5e5 #c9bbd7 #b5a9c9 #9f91b7 #8e7faf #7872a5 #6e689f #646097 #87bfb7 #72b3a1 #64a595 #589987 #4e8b7a #448170 #3c7064 #356357 #34534d #26453c #1a2f28'.split(),[0,.5,1,1.5,2,2.5,3,3.5,4,5,6,7,8,9,10,12,14,16,18,20],'{:.1f}'),
 'h500':('#ffffff #c3ebff #a7ddff #85cbf7 #74c3ef #5ab5e7 #4aa5e1 #3695d3 #228bc3 #2c7ab9 #246aad #bfa1e7 #ad8bdf #9b72d5 #895ad3 #7246bd #60349f #522887 #3b1472 #24004a'.split(),[0,5,10,15,20,25,30,35,40,45,50,60,70,80,90,100,120,140,170,200],'{:g}'),
 't850':('#ffffff #e7f5f1 #bbe1d3 #85c9a7 #c7e96c #e9eb9d #ffef89 #ffdd62 #ffc950 #ef9d4e #c76444 #b75b47 #a35243 #924342 #803a40 #703446 #9d5a72 #78405e #5a284a #391033'.split(),[i/2 for i in range(20)],'{:.1f}')}
NC='#ffffff #c1ebff #abe1ff #8fdbf7 #68c9f5 #46c9ff #0ebcf7 #18b9f3 #22b1f1 #12a3df #0c97d7 #167cad #226299 #224c89 #1e488f #1e4883 #1e3c85 #1e3a78 #282c85 #2e3083 #424489 #5c447a #5c3c72 #5d2f67 #561d5a #561d5a #561d5a #431e53 #2d1f57 #2d1f57'.split()
RESERVED.extend(sorted(set(RC+NC+sum((q[0] for q in SP.values()),[])+['#ebebff','#c7c7ff','#ffff99','#fda758','#fa7232','#008b00','#ff7f24','#cd853f','#ffa500','#006400','#0000cd','#1414e6','#4a4a4a','#404040'])))
# 여름(발표시각 5~10월) 강수량 단계. 원본 4/30·5/1·10/31·11/1 00UTC로 전환일을 확인했다
SC='#b8b8ff #7e99e4 #7eb4d2 #7ed2b4 #c7ff95 #95ff78 #63f963 #31ef31 #ffffb4 #ffff82 #fff950 #ffef31 #ffd295 #ffb478 #ff955a #ff6331 #ff4a28 #ff311e #ff1813 #f90000'.split()
SD='#b8b8ff #7f99e5 #7fb4d2 #7fd2b4 #c8ff96 #96ff78 #64fa64 #32f032 #ffffb4 #ffff82 #fffa50 #fff032 #ffd296 #ffb478 #ff965a #ff6432 #ff4b28 #ff321e #ff1914 #fa0000 #a000f7 #c23eff #cd61ff #da87ff #e5acff'.split()
SL=[5*i for i in range(20)]; SEASON={'winter':(RC,RL,None,1),'summer':(SC,SL,100,2),'summer_days':(SD,SL+[100,125,150,200,250],300,2)}
SCALE=['winter']; RESERVED.extend(q for q in dict.fromkeys(SC+SD))
CRIT={'no5':('CTL',None),'no1':('MED',50),'no2':('75%',75),'no3':('90%',90),'no4':('MAX',100)}
ens=functools.lru_cache(8)(lambda h:{k:v for k,v in np.load(work()/f'raw/{h:03}.npz').items()})
KI=(slice(68,232),slice(290,470))          # tp(75..-5N,30..210E)에서 58..17.25N, 102.5..147.25E
def three_hourly(last=135):
    """3시간 보간값(mid/)이 last까지 다 있는가. 없으면 6시간 원자료로만 그린다. 원자료 폴더와 섞지 않는다."""
    return all((work()/f'mid/{h:03}.npz').exists() for h in range(3,last+1,6))
NOTE3='ML-based 6- to 3-hourly interpolation'
@functools.lru_cache(64)
def tpk(h):
    if not h: return np.zeros((51,164,180),'f4')
    if h%6: return np.load(work()/f'mid/{h:03}.npz')['tp'][:51].astype('f4')/20
    return np.load(work()/f'raw/{h:03}.npz')['tp'][:51][(slice(None),)+KI].astype('f4')/20
@functools.lru_cache(200)
def pmsl(h): return np.load(work()/('mid' if h%6 else 'raw')/f'{h:03}.npz')['msl'][0]/100
def fill(c,x,y,v,levels,colors,clip,z=2):
    q=c.ax.contourf(x,y,v,levels=list(levels)+[1e9],colors=colors,zorder=z,antialiased=False); q.set_clip_path(clip)
def panel(c,f,h0,h1,cut,crit,title):
    m=KOREA(f); clip=c.rect(*f,'w',z=1); a=tpk(h1)-tpk(h0); a=np.maximum(a,0); p=CRIT[crit][1]; r=a[0] if p is None else np.percentile(a,p,axis=0)
    r=np.where(r<cut,0,r); lo,la=np.meshgrid(102.5+np.arange(180)/4,58-np.arange(164)/4); x,y=m.px(lo,la)
    RCx,RLx=SEASON[SCALE[0]][:2]
    if (r>0).any(): fill(c,x,y,r,[cut*.7]+RLx[1:],RCx,clip)
    # KMA: 회색 해안선·시도, 5도 격자
    graticule(c,m,range(100,151,5),range(20,61,5),.6,(5,5),'#4a4a4a',3,clip,(15,60))
    outline(c,m,'physical:coastline:10m','#666666',.62,4,clip); outline(c,m,'border','#666666',.62,4,clip); outline(c,m,'sido','#666666',.6,4,clip); outline(c,m,'nk','#666666',.6,4,clip)
    P=pmsl(h1); u,w,v=sample(m,P,55,105,.25,1.5,.6); taken=[]
    cen=centers(u,w,v,42*(f[2]-f[0])/201,1.6,f,5)
    for hi,a1,b1,val in cen: taken.append((a1,b1+6,14))
    big=(f[2]-f[0])/201; contour(c,u,w,v,np.arange(900,1080,2.),lambda l:True,np.arange(900,1080,2.),11.6*(1 if big<1.1 else 1.22),clip,f,(1.25,1.25),taken=taken,gap=260,minlen=62)
    for hi,a1,b1,val in cen:
        co=BLUE if hi else RED; co=BLUE if hi else RED; s=1 if big<1.1 else 1.15
        c.ax.plot(a1,b1,'o',ms=2.2,mfc='none',mec=co,mew=.5,zorder=22); c.text(a1,b1-3,'H' if hi else 'L',18*s,'t',co,1,'c',22,clip); c.text(a1,b1+16*s,f'{val:.0f}',14.5*s,'a',co,1,'c',22,clip)
    # 강수 극값
    ux,wy,rv=sample(m,r,58,102.5,.25,2)
    for hi,a1,b1,val in centers(ux,wy,rv,34*big,max(1,cut),f,3):
        if hi and val>=1: c.ax.plot(a1,b1,'o',ms=2.,mfc='#333333',mec='k',mew=.3,zorder=21); c.text(a1,b1+15*big,f'{val:.0f}',14*(1 if big<1.1 else 1.1),'a','k',1,'c',21,clip)
    edges(c,m,(120,125,130),(35,40),4.8,clip,30,'#000000'); c.rect(*f,'none','#808080',1.05,40)
    if title: c.text((f[0]+f[2])/2,f[1]-5.2,title,12.4,'a',anchor='c')
def rainbar(c,x0,x1,y0,y1,size,base):
    co,l,end,_=SEASON[SCALE[0]]; w=(x1-x0)/len(co)
    for i,q in enumerate(co): c.rect(x0+i*w,y0,x0+(i+1)*w,y1,q,'k',.5,6); c.text(x0+i*w,base,str(l[i]),size,'tb',anchor='c')
    if end: c.text(x1,base,str(end),size,'tb',anchor='c')
def rain(kind,crit,cyc,out):
    init=dt.datetime.strptime(cyc,'%Y%m%d%H'); K=lambda h:init+KST+dt.timedelta(hours=h); s=lambda h:K(h).strftime('%d%H'); lab='EPS_RAIN_'+CRIT[crit][0]; f=lambda t:t.strftime('%HKST ')+when(t); utc=init.strftime('%HUTC ')+when(init)
    summer=5<=init.month<=10; SCALE[0]=('summer_days' if kind=='days' else 'summer') if summer else 'winter'; k2=SEASON[SCALE[0]][3]
    if kind=='days':
        # 기상청처럼 +9시간부터 00KST마다 끊는다. 보간값이 없으면 원자료 시각인 03KST에서 끊는다
        c=Canvas(1259,695); d0=15 if init.hour==0 else 27; a0=9; day=three_hourly(d0+96)
        if not day: d0=(27-(init.hour+9)%24)%24 or 24; a0=0 if d0<=12 else d0-12
        top=[(a0,d0)]+[(d0+24*i,d0+24*(i+1)) for i in range(4)]
        rows=[top,[(a0,d0+24)]+[(d0+24*i,d0+24*(i+2)) for i in range(3)]+[(a0,d0+96)]]; names=[['+0 day','+1 day','+2 day','+3 day','+4 day'],['0~1 day','1~2 day','2~3 day','3~4 day','0~4 day']]
        c.rect(6.5,.5,416.5,34.5,'w','k',.8); c.text(16.2,26.9,lab,28,'tb','#006400',164.5/width(lab,28,1,'tb')*(width(lab,28,1,'tb')/width('EPS_RAIN_CTL',28,1,'tb'))); c.text(203.5,27.5,utc,29,'tb','#0000cd',.76); c.text(46.5,56.7,f'VALID : {f(K(a0))} - {f(K(d0+96))}',20,'a',RED,.66)
        day and c.text(46.5,74.5,NOTE3,13.6,'t',RED,.95); c.text(1254,15.2,'Daily Accumulated Rainfall Forecast Chart',22.3,'tb','k',.83,'r'); c.text(1254,36.5,MODEL,19.7,'a',BLUE,.92,'r'); c.text(1254,55.3,CREDIT,17.6,'a',BLUE,.82,'r'); rainbar(c,*((279.1,978.1) if summer else (282.5,976)),80.5,92.5,12.7 if summer else 13.6,105)
        for i,row in enumerate(rows):
            for j,(a,b) in enumerate(row):
                x=1.5+254.25*j; F=(x,130.+300*i,x+240,393.+300*i); cut=(.5 if b-a<=12 else 1.)*k2; panel(c,F,a,b,cut,crit,None); y=F[1]-4.6
                t=f'({names[i][j]})'; c.text(x,y,t if i==0 else t[:2],14.6,'tb','#0000cd',.93); i and c.text(x+width(t[:2],14.6,.93,'tb')+.4,y,t[2:],14.6,'a','#0000cd',.9); c.text(x+110,y,f'(< {cut:.1f} mm/{b-a}hr)',11.4,'a',RED,.92,'c'); c.text(x+239.5,y,f'{s(a)} - {s(b)}',13,'a','k',.98,'r')
        return c.save(out)
    step,W0,cut={'mp03':(3,[3+3*i for i in range(28)],.25) if three_hourly() else (6,[6*i for i in range(14)],.5),'mp06':(6,[(3 if three_hourly(147) else 0)+6*i for i in range(24)],.5),'mpda':(12,[(60 if init.hour==0 else 72)+12*i for i in range(18)],1)}[kind]
    cut*=k2; n=-(-len(W0)//4); c=Canvas(843,134+240*(n-1)+222); L=(1.5,214.5,428.,641.5)
    c.rect(7.5,.5,395.5,45.5,'w','k',.9); c.text(19,32,lab,29.7,'a','#ffa500',.73); c.text(187.5,32,utc,29.7,'a',BLUE,.73); c.text(19.4,66.1,f'VALID : {f(K(W0[0]))} - {f(K(W0[-1]+step))}',24.6,'a',RED,.655)
    c.text(836.8,21.6,f'{step}hr Accumulated Rainfall Forecast Chart',27.4,'tb','k',.8,'r'); c.text(836.8,44.2,MODEL,24.7,'a',BLUE,1,'r'); c.text(836.8,63.9,CREDIT,19.4,'a',BLUE,min(.79,428/width(CREDIT,19.4,1)),'r')
    rainbar(c,*((94.6,763) if summer else (94,765.2)),75,86.5,17.5,102.5); c.text(453.5,114.5,f'Rain Cutoff ( < {cut:g} mm/{step}hr)'+(f', {NOTE3}' if W0[0]%6 else ''),13.6,'t',RED,.95,'c')
    for k,h in enumerate(W0): x=L[k%4]; y=134.+240*(k//4); panel(c,(x,y,x+201,y+221.5),h,h+step,cut,crit,f'{s(h)} - {s(h+step)} (KST)')
    return c.save(out)
PLATEAU_KM=100.
_terr=functools.lru_cache(1)(lambda:np.load(HERE/'terrain.npz')['height'].astype('f4'))      # 90~-5N, 0~359.75E (m)
def plateau(key,h,v):
    """운영 AIFS(quality.py)와 같은 아시아 지도 평활: 해면기압은 해발 700~2000 m에서 가중을 올리고,
    850hPa는 지면 아래로 들어가는 곳에만 100 km 가우스를 섞는다. 평균장 표시에만 쓰고 편차·확률은 그대로 둔다."""
    from scipy.ndimage import gaussian_filter
    if not PLATEAU_KM: return v
    z=_terr(); w=np.clip((z-700)/1300,0,1) if key=='msl' else np.clip((z-ens(h)['z850']+300)/1000,0,1)
    p=40; q=np.concatenate([v[:,-p:],v,v[:,:p]],1).astype('f4'); b=gaussian_filter(q,(PLATEAU_KM/27.75,PLATEAU_KM/27.75/np.cos(np.radians(35))),mode='nearest')[:,p:-p]
    return v+w*(b-v)
def foot(c,cyc,h,r,b1,b2,k):
    i=dt.datetime.strptime(cyc,'%Y%m%d%H'); v=i+dt.timedelta(hours=h); g=lambda t,z:t.strftime('%H')+z+' '+when(t); s=f'(+ {h:03}h)'
    c.text(1.4,b1,'VALID:',20*k,'a',RED,.835); e=275.3 if k==1 else 236.3; c.text(e,b1,g(v,'UTC')+s,20*k,'a',RED,.83,'r'); c.text(e,b2,g(v+KST,'KST')+s,20*k,'a','k',.83,'r'); c.text(r,b1,'TIME: '+g(i,'UTC'),20*k,'a',RED,.835,'r'); c.text(r,b2,g(i+KST,'KST'),20*k,'a','k',.835,'r')
CREDIT='Chart Display System 3'
def note(c,f,up):
    """운영 일기도와 같은 왼쪽 아래 두 줄. 아래 경도 이름과 겹치지 않게 up만큼 올린다."""
    L=('Plotted by WooJin Kim','Data sourced from ECMWF (CC BY 4.0)'); y=f[3]-up; w=max(width(t,9.55,1,'d') for t in L)
    c.rect(f[0]+7,y-21,f[0]+11+w,y+3,'w',z=31,alpha=.7)
    for t,b in zip(L,(y-11.4,y)): c.text(f[0]+9,b,t,9.55,'d','#333333',z=32)
    t='Chart style inspired by KMA'; w=width(t,9.55,1,'d'); c.rect(f[2]-11-w,y-9.6,f[2]-7,y+3,'w',z=31,alpha=.7); c.text(f[2]-9,y,t,9.55,'d','#333333',z=32,anchor='r')
def asia(title,cyc,h,height=714):       # 크기는 원본과 같아야 비교 화면에서 줄지 않고 선명하다
    c=Canvas(893,height); m=ASIA(); clip=c.rect(*m.f,'w',z=1)
    c.text(2,16.9,title,23.3,'tb','k',.88); c.text(892.7,17.2,MODEL,22.4,'tb',BLUE,.81,'r'); foot(c,cyc,h,892.6,667.3,687.2,1)
    graticule(c,m,range(20,221,10),range(-20,81,10),.75,(4,5),'#404040',4,clip); outline(c,m,'coast:50m:.25:.05','#666666',1.75,5,clip); outline(c,m,'lakes:Lake Baikal|Lake Balkhash|Aral Sea','#666666',1.75,5,clip); outline(c,m,'oldborder','#666666',.85,5,clip)
    edges(c,m,range(20,221,10),range(-10,71,10),9.5,clip); note(c,m.f,11.5); c.rect(*m.f,'none','#5a5a5a',1.1,40); return c,m,clip
def spreadbar(c,k):
    co,l,f=SP[k]; w=38.1
    for i,q in enumerate(co): c.rect(66.5+i*w,691.3,66.5+(i+1)*w,700.8,q,'k',.6,6); c.text(66.5+i*w,713.4,f.format(l[i]),13.4,'tb',anchor='c')
    if k=='t850': c.text(66.5+20*w,713.4,'10.0',13.4,'tb',anchor='c')
def marks(c,m,u,w,v,radius,prom,pair,clip,col,taken):
    cen=centers(u,w,v,radius,prom,m.f,2)
    for hi,a,b,val in cen: taken.append((a,b+8,24))
    def draw():
        for hi,a,b,val in cen:
            co=col[0 if hi else 1]; c.ax.plot(a,b,'o',ms=4,mfc='none',mec=co,mew=.5,zorder=22); c.ax.plot(a,b,'o',ms=1.2,mfc=co,mec='none',zorder=22); c.text(a,b-4.3,pair[0 if hi else 1],27.5,'t',co,1,'c',22,clip); c.text(a,b+23.5,f'{val:.0f}',20.3,'a',co,1,'c',22,clip)
    return draw
def stdv(k,h,cyc,out):
    T={'mslp':'MSLP Mean(contour, 2hPa) and Spread(shading, hPa)','h500':'500hPa GPH Mean(contour, 60m) and Spread(shading, m)','t850':'850hPa Temp Mean(contour, 3C) and Spread(shading, C)'}[k]; key={'mslp':'msl','h500':'z500','t850':'t850'}[k]
    c,m,clip=asia(T,cyc,h); z=ens(h); mean=z[key+'_mean']/(100 if k=='mslp' else 1)-(273.15 if k=='t850' else 0); sd=z[key+'_sd']/(100 if k=='mslp' else 1)
    if key!='z500': mean=plateau(key,h,mean)
    u,w,s=sample(m,sd,90,0,.25,2,1); fill(c,u,w,s,SP[k][1],SP[k][0],clip); u,w,v=sample(m,mean,90,0,.25,2,1.5 if k!='h500' else 1); taken=[]
    if k=='mslp': d=marks(c,m,u,w,v,42,1.5,'HL',clip,(BLUE,RED),taken); contour(c,u,w,v,np.arange(880,1100,2.),lambda l:l%8==0,np.arange(880,1100,4.),15.5,clip,m.f,taken=taken)
    elif k=='h500': d=marks(c,m,u,w,v,45,4,'HL',clip,(BLUE,RED),taken); contour(c,u,w,v,np.arange(4500,6100,60.),lambda l:(l-4500)%120==0,np.arange(4500,6100,120.),15.5,clip,m.f,taken=taken)
    else: d=marks(c,m,u,w,v,40,1.8,'WC',clip,('#cd0000',BLUE),taken); contour(c,u,w,v,np.arange(-60,60,3.),lambda l:l%12==0,np.arange(-60,60,6.),15.5,clip,m.f,taken=taken)
    d(); spreadbar(c,k); return c.save(out)
def prob(no,h,cyc,out):
    t={'no1':1,'no2':5,'no3':10,'no4':25}[no]; c,m,clip=asia(f'MSLP Mean(2hPa) and Prob. of Precip.(>={t:02}mm/6hr, %)',cyc,h,715); z=ens(h)
    if h: a=np.maximum(z['tp'][:51].astype('i4')-ens(h-6)['tp'][:51].astype('i4') if h>6 else z['tp'][:51].astype('i4'),0)/20; p=(a>=t).mean(0)*100
    else: p=np.zeros((321,721))
    u,w,s=sample(m,p,75,30,.25,2,.8); C=['#ebebff','#c7c7ff','#ffff99','#fda758','#fa7232']; fill(c,u,w,s,[10,30,50,70,90],C,clip)
    u,w,v=sample(m,plateau('msl',h,z['msl_mean']/100),90,0,.25,2,1.5); taken=[]; d=marks(c,m,u,w,v,42,1.5,'HL',clip,(BLUE,RED),taken); contour(c,u,w,v,np.arange(880,1100,2.),lambda l:l%8==0,np.arange(880,1100,4.),15.5,clip,m.f,taken=taken,lw=(.75,1.0)); d()
    y0,y1=691.5,700.5; c.ax.fill([2,47.5,47.5],[(y0+y1)/2,y0,y1],fc='w',ec='k',lw=.7,zorder=6); c.ax.fill([892,847.5,847.5],[(y0+y1)/2,y0,y1],fc=C[4],ec='k',lw=.7,zorder=6)
    for i in range(4): c.rect(47.5+200*i,y0,247.5+200*i,y1,C[i],'k',.7,6)
    for i,q in enumerate((10,30,50,70,90)): c.text(47.5+200*i,713.6,str(q),14.5,'tb',anchor='c')
    return c.save(out)
def legend(c,x0,x1,tx,y,dy,size,lv):
    for i,(s,co) in enumerate(((DET,BLUE),('EPS mean',RED),(f'{lv[0]} m','#008b00'),(f'{lv[1]} m','#ff7f24'))): c.line([x0,x1],[y+i*dy]*2,co,2.2,24); c.text(tx,y+i*dy+size*.32,s,size,'tb',co,1,z=24)
def spaghetti(c,m,h,lv,clip,pitch,lw):
    z=ens(h)['z500']/4.
    for l,co in zip(lv,('#008b00','#ff7f24')):
        for k in range(51):
            u,w,v=sample(m,z[k],90,0,.5,pitch,.6); q=c.ax.contour(u,w,v,levels=[l],colors=[co],linewidths=lw,zorder=12); q.set_clip_path(clip)
    for f,co,o in((z[:51].mean(0),RED,13),(z[51] if len(z)>51 else None,BLUE,14)):
        if f is None: continue
        u,w,v=sample(m,f,90,0,.5,pitch,.6); q=c.ax.contour(u,w,v,levels=lv,colors=[co],linewidths=1.7,zorder=o); q.set_clip_path(clip)
HG={f'hg{i+1:02}':(5340+60*i,5460+60*i) for i in range(8)}; HN={'hg01':(5340,5580),'hg02':(5460,5700),'hg03':(5640,5880)}
def spgt(no,h,cyc,out):
    c,m,clip=asia('500hPa GPH Spaghetti(contour) and Spread(shading, m)',cyc,h); u,w,s=sample(m,ens(h)['z500_sd'],90,0,.25,2,1); fill(c,u,w,s,SP['h500'][1],SP['h500'][0],clip)
    spaghetti(c,m,h,HG[no],clip,3,.75); legend(c,702.5,724.5,734.5,538.5,18,16.6,HG[no]); spreadbar(c,'h500'); return c.save(out)
def nhem(no,h,cyc,out):
    c=Canvas(720,737 if no=='mean' else 736); m=NHEM(); clip=c.rect(*m.f,'w',z=1); z=ens(h)
    c.text(1,13.5,'500hPa GPH '+('Mean(contour, 60m)' if no=='mean' else 'Spaghetti(contour)')+' and Spread(shading, m)',18,'tb','k',.88); c.text(681,13.2,MODEL,17,'tb',BLUE,.82,'r'); foot(c,cyc,h,681,715.6,732.6,.86)
    u,w,s=sample(m,z['z500_sd'],90,0,.25,2,1); fill(c,u,w,s,[5*i for i in range(30)],NC,clip)
    graticule(c,m,range(0,360,10),range(-10,81,10),.7,(3.5,5),'#404040',4,clip,(-20,80)); outline(c,m,'coast:50m:.9:.12','#cd853f',1.05,5,clip); outline(c,m,'lakes:Lake Baikal|Lake Balkhash|Aral Sea|Lake Ladoga|Lake Onega|Lake Erie|Lake Ontario|Lake Michigan|Lake Superior|Lake Huron|Lake Winnipeg|Great Slave Lake|Great Bear Lake|Lake Athabasca','#cd853f',1.05,5,clip)
    if no=='mean': u,w,v=sample(m,z['z500_mean'],90,0,.25,2,1.5); contour(c,u,w,v,np.arange(4500,6100,60.),lambda l:(l-4500)%120==0,np.arange(4500,6100,120.),12.8,clip,m.f)
    else: spaghetti(c,m,h,HN[no],clip,3,.7); legend(c,478.5,497.5,505.3,585.7,20.3,17.5,HN[no])
    edges(c,m,range(0,360,30),[],14.3,clip,color='#6a6a6a'); note(c,m.f,15); c.rect(*m.f,'none','#808080',1.2,40)
    for i,q in enumerate(NC): y=697.8-22.57*i; c.rect(689.7,y-22.57,700.3,y,q,'k',.6,6); c.text(719.6,y+3.7,str(5*i),11.7,'tb',anchor='r')
    c.text(719.6,24.6,'150',11.7,'tb',anchor='r'); return c.save(out)
_l=lines
def lines(kind):
    return _l(kind) if kind not in('nk','border') else _nk(kind)
@functools.lru_cache(None)
def _nk(kind):
    """북한 도 경계와 국경. 남한 시도 경계와 겹치는 휴전선 구간은 뺀다(원본은 한 줄)."""
    import cartopy.io.shapereader as sr
    from scipy.spatial import cKDTree
    t=cKDTree(np.concatenate(_l('sido'))); out=[]
    src=_l('cultural:admin_0_boundary_lines_land:10m') if kind=='border' else [p for r in sr.Reader(sr.natural_earth('10m','cultural','admin_1_states_provinces_lakes')).records() if r.attributes.get('adm0_a3')=='PRK' for p in parts([r.geometry])]
    for p in src:
        if not((p[:,0]>105)&(p[:,0]<145)&(p[:,1]>25)&(p[:,1]<55)).any(): continue
        ok=~((t.query(p)[0]<.06)&(p[:,1]>37.6)&(p[:,1]<38.75)); cut=np.flatnonzero(np.diff(ok.astype(int)))+1; out+=[q for q,k in zip(np.split(p,cut),np.split(ok,cut)) if k[0] and len(q)>1]
    return out
from . import canvas; canvas.lines=lines
