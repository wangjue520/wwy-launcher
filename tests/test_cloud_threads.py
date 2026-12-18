"""Offline checks for the worker and the independent image boot scripts."""
import inspect
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

APP = Path(__file__).resolve().parents[1]/"app"
sys.path.insert(0, str(APP))
import cloud_worker as worker


def limits(count):
    return dict(OMP_NUM_THREADS=str(count), MKL_NUM_THREADS=str(count),
                OPENBLAS_NUM_THREADS=str(count), OMP_WAIT_POLICY="PASSIVE")


class ThreadLimits(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.cpu = self.base/"cpu.max"

    def test_v2(self):
        for raw, expected in (("1400000 100000", limits(8)), ("250000 100000", limits(2)),
                              ("50000 100000", limits(1)), ("max 100000", {}),
                              ("12800000 100000", {}), ("0 0", {}), ("bad", {})):
            with self.subTest(raw=raw):
                self.cpu.write_text(raw)
                self.assertEqual(worker.thread_limits(self.cpu, 128), expected)

    def test_v1(self):
        for layout in ("cpu", "cpu,cpuacct", "cpuacct,cpu", ""):
            with self.subTest(layout=layout):
                folder = self.base/layout
                folder.mkdir(exist_ok=True)
                quota, period = folder/"cpu.cfs_quota_us", folder/"cpu.cfs_period_us"
                quota.write_text("1400000")
                period.write_text("100000")
                self.assertEqual(worker.thread_limits(self.cpu, 128), limits(8))
                self.assertEqual(worker.thread_limits(quota, 128), limits(8))
                for value in ("-1", "bad", "0"):
                    quota.write_text(value)
                    self.assertEqual(worker.thread_limits(self.cpu, 128), {})
                quota.unlink()
                period.unlink()
        self.assertEqual(worker.thread_limits(self.cpu, 128), {})

    def test_affinity_fallback(self):
        self.cpu.write_text("1400000 100000")
        with mock.patch.object(os, "sched_getaffinity", create=True, side_effect=OSError), \
                mock.patch.object(os, "cpu_count", return_value=128):
            self.assertEqual(worker.thread_limits(self.cpu), limits(8))
        with mock.patch.object(os, "sched_getaffinity", create=True, return_value=set(range(8))):
            self.assertEqual(worker.thread_limits(self.cpu), {})

    def test_three_launchers_keep_user_values(self):
        previous = dict(MKL_NUM_THREADS="3", OPENBLAS_NUM_THREADS="6",
                        OMP_WAIT_POLICY="ACTIVE", COMMANDLINE_ARGS="--old-flag")
        with mock.patch.dict(os.environ, previous, clear=True), \
                mock.patch.object(worker, "LOG", self.base/"log"), \
                mock.patch.object(worker, "thread_limits", return_value=limits(8)), \
                mock.patch.object(worker, "app_python", return_value="fake-python"), \
                mock.patch.object(worker, "_launch_forge") as forge, \
                mock.patch.object(worker.subprocess, "Popen") as spawn:
            for kind in ("webui", "comfy", "trainer"):
                worker.launch(dict(kind=kind, root=str(self.base), port=0))
                if kind == "webui":
                    env = forge.call_args.args[3]
                else:
                    env = spawn.call_args.kwargs["env"]
                    self.assertEqual(spawn.call_args.args[0][1], worker.ENTRY[kind])
                self.assertEqual(env["OMP_NUM_THREADS"], "8")
                self.assertEqual(env["MKL_NUM_THREADS"], "3")
                self.assertEqual(env["OPENBLAS_NUM_THREADS"], "6")
                self.assertEqual(env["OMP_WAIT_POLICY"], "ACTIVE")
                self.assertNotIn("COMMANDLINE_ARGS", env)
                self.assertEqual(dict(os.environ), previous)

    def test_boot_scripts_match_worker(self):
        self.cpu.write_text("1400000 100000")
        for name in ("wwy-neo.sh", "wwy-comfy.sh"):
            script = (APP/"start.d"/name).read_text("utf8")
            code = script.split("<<'WWY_LIMITS'\n")[1].split("\nWWY_LIMITS\n")[0]
            self.assertIn(inspect.getsource(worker.thread_limits).strip(), code)
            self.assertLess(script.index("WWY_LIMITS"), script.rindex("exec /root/"))
            # Execute only the embedded limits code against a synthetic cgroup.
            code = code.replace("in thread_limits().items()", f"in thread_limits({str(self.cpu)!r}, 128).items()")
            env = {k:v for k,v in os.environ.items() if k in ("SystemRoot", "SYSTEMROOT", "PATH")}
            env.update(OMP_NUM_THREADS="2", OMP_WAIT_POLICY="ACTIVE")
            run = subprocess.run([sys.executable, "-I", "-S", "-"], input=code, text=True,
                                 env=env, capture_output=True, timeout=5, check=True)
            self.assertEqual(set(run.stdout.splitlines()), {"MKL_NUM_THREADS=8", "OPENBLAS_NUM_THREADS=8"})
