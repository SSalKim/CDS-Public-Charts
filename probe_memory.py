"""Temporary: two late AIFS leads at once from nothing, as on the compute helper."""
import multiprocessing as mp,os,sys,tempfile,time
from pathlib import Path
CYCLE='2026122906'
def lead(h,work,t0):
    os.environ["PUBLIC_CHARTS_AI3H_DIR"]=str(work/"raw-cache"/"ai3h")
    os.environ["PUBLIC_CHARTS_FIELD_CACHE_DIR"]=str(work/"raw-cache"/"partial-fields")
    from public_charts import ai3h,producer,sources
    n=[0]; real=ai3h.run
    def run(v): n[0]+=1; return real(v)
    ai3h.run=run
    got=[0,0]; g=sources.HttpCache._bounded_body
    def body(*a,**k):
        v=g(*a,**k); got[0]+=1; got[1]+=len(v); return v
    sources.HttpCache._bounded_body=staticmethod(body)
    root=work/f"lead{h}"; tries=0
    while True:
        tries+=1
        try:
            arrays,_,_=sources.collect('aifs',CYCLE,h,root,upper_level=300,include_products=True)
            producer.prefetch_surface('aifs',CYCLE,h,root,arrays,work/'raw-cache'/'checkpoints'); break
        except sources.NotReady as e: print(f"RESULT +{h} deferred {getattr(e,'reason','')} at {time.time()-t0:.0f}s",flush=True)
    hwm=[int(l.split()[1])//1024 for l in open('/proc/self/status') if l.startswith('VmHWM')][0]
    print(f"RESULT +{h} done {time.time()-t0:.0f}s tries={tries} network_runs={n[0]} downloads={got[0]} MB={got[1]>>20} peak={hwm}",flush=True)
if __name__=='__main__':
    work=Path(tempfile.mkdtemp()); (work/'raw-cache'/'ai3h').mkdir(parents=True); (work/'raw-cache'/'partial-fields').mkdir()
    c=mp.get_context('spawn'); t0=time.time(); P=[c.Process(target=lead,args=(int(h),work,t0)) for h in sys.argv[1].split(',')]
    [p.start() for p in P]; [p.join() for p in P]
    import numpy as np
    for f in sorted((work/'raw-cache'/'checkpoints').rglob('*.npz')):
        if f.parent.name.startswith('depth') and '081' in f.name or f.name.startswith('300') and 'snow' in str(f):
            with np.load(f) as z: print('RESULT sum',f.relative_to(work/'raw-cache'/'checkpoints'),{k:round(float(z[k].sum()),6) for k in z.files if 'total' in k})
