"""Temporary: memory of the interpolation network on a hosted runner."""
import gc,resource,sys,threading,time
import numpy as np
import onnxruntime as o
mode,par=sys.argv[1],int(sys.argv[2])
def rss():
    return int(next(l for l in open('/proc/self/status') if l.startswith('VmRSS')).split()[1])//1024
s=o.SessionOptions(); s.log_severity_level=3
if 'n' in mode: s.enable_cpu_mem_arena=False
if 'p' in mode: s.enable_mem_pattern=False
n=o.InferenceSession('public_charts/ai3h.onnx',s,providers=['CPUExecutionProvider'])
sh=[d if isinstance(d,int) else {0:1,2:304,3:672}[i] for i,d in enumerate(n.get_inputs()[0].shape)]
x=np.random.default_rng(1).standard_normal(sh,np.float32); base=rss(); after=[]; out={}
t=time.time()
for _ in range(4):
    T=[threading.Thread(target=lambda k=k: out.__setitem__(k,float(n.run(None,{'x':x})[0].astype(float).sum()))) for k in range(par)]
    [q.start() for q in T]; [q.join() for q in T]; gc.collect(); after.append(rss())
print(f"RESULT mode={mode} parallel={par} before={base} after={after} peak={resource.getrusage(resource.RUSAGE_SELF).ru_maxrss//1024} s/run={(time.time()-t)/4/par:.2f} sum={out[0]:.6f}",flush=True)
