"""Temporary: where the memory of an AIFS preparation goes, on a hosted runner."""
import ctypes,sys,threading,time,tempfile,gc
from pathlib import Path
mode,hours=sys.argv[1],[int(x) for x in sys.argv[2].split(',')]
libc=ctypes.CDLL("libc.so.6")
if mode=='mmap': libc.mallopt(-3,1<<20); libc.mallopt(-1,1<<20)   # fixed M_MMAP_THRESHOLD and M_TRIM_THRESHOLD
def status():
    d={l.split(':')[0]:int(l.split()[1])//1024 for l in open('/proc/self/status') if l.startswith(('VmRSS','RssAnon','RssFile','VmHWM'))}
    return d
from public_charts import ai3h,producer,sources
import numpy as np
t0=time.time(); ev=[]; last={'v':0}; phase=['start']; peaks={}
real=ai3h.run
def run(v):
    b=status()['VmRSS']; old=phase[0]; phase[0]='network'; r=real(v); phase[0]=old; ev.append((round(time.time()-t0),b,status()['VmRSS'])); return r
ai3h.run=run
comp=ai3h.Interpolator._compute
def compute(self,*a):
    old=phase[0]; phase[0]='compute'
    try: return comp(self,*a)
    finally: phase[0]=old
ai3h.Interpolator._compute=compute
def watch():
    while True:
        r=status()['RssAnon']; peaks[phase[0]]=max(peaks.get(phase[0],0),r); time.sleep(.05)
threading.Thread(target=watch,daemon=True).start()
root=Path(tempfile.mkdtemp()); cycle='2026122906'
from public_charts import policy
def lead(h):
    arrays,_,_=sources.collect('aifs',cycle,h,root,upper_level=300,include_products=True)
    try: producer.prefetch_surface('aifs',cycle,h,root,arrays,root/'checkpoints')
    except Exception as e: print('ERR',h,type(e).__name__,str(e)[:150])
if mode=='pair':
    T=[threading.Thread(target=lead,args=(h,)) for h in hours]; [x.start() for x in T]; [x.join() for x in T]
else:
    for h in hours: lead(h)
gc.collect(); a=status(); libc.malloc_trim(0)
print(f"RESULT {sys.argv[1:]} t={time.time()-t0:.0f}s now={a} after_trim={status()['VmRSS']} peaks={peaks}",flush=True)
print('RESULT runs(before,after)',ev,flush=True)
