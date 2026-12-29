"""The interpolation network gives its memory back: a chart worker that keeps it stops every other lead."""
import importlib.util
from pathlib import Path
import subprocess
import sys
import unittest

PROBE = """
import resource, threading
import numpy as np
from public_charts import ai3h
def kept():
    return int(next(line for line in open("/proc/self/status") if line.startswith("VmRSS")).split()[1])//1024
shape = ai3h.network().get_inputs()[0].shape
values = np.zeros((1, shape[1], ai3h.ROWS, ai3h.COLUMNS), np.float32)
before = kept()
runs = [threading.Thread(target=ai3h.run, args=(values,)) for _ in range(3)]
[run.start() for run in runs]
[run.join() for run in runs]
print(kept()-before, resource.getrusage(resource.RUSAGE_SELF).ru_maxrss//1024-before)
"""


@unittest.skipUnless(sys.platform == "linux" and importlib.util.find_spec("onnxruntime"), "needs Linux and onnxruntime")
class Memory(unittest.TestCase):
    def test_three_runs_at_once_need_the_memory_of_one_and_keep_little(self):
        done = subprocess.run([sys.executable, "-c", PROBE], cwd=Path(__file__).parents[1], capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        kept, peak = map(int, done.stdout.split()[-2:])
        self.assertLess(kept, 400)
        self.assertLess(peak, 2200)


if __name__ == "__main__":
    unittest.main()
