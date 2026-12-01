"""
留着实例重启启动器（instance_detach + InstanceRunner.adopt）：用一个真的子进程走一遍
「启动 → 启动器没了 → 新启动器接回 → 接着读输出 → 停止」。
运行：python -m unittest discover -s tests -p test_instance_detach.py
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "app"))
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import instance_detach as idt
import process_manager as pm

CHILD = "import time\nfor i in range(3000):\n    print('tick', i, flush=True)\n    time.sleep(0.05)\n"


class FakeApi:
    def __init__(self):
        self.events = []

    def _emit(self, scope, type_, **data):
        self.events.append((scope, type_, data))

    def _spawn(self, fn, name="w"):
        t = threading.Thread(target=fn, daemon=True)
        t.start()
        return t

    def instance_cfg(self, iid):
        return {"gpu_backend": ""}

    def _runner_ports_in_use(self, except_iid):
        return set()

    def logs(self):
        return "".join(d.get("text", "") for s, t, d in list(self.events) if (s, t) == ("launch", "log"))

    def statuses(self):
        return [d.get("state") for s, t, d in list(self.events) if (s, t) == ("launch", "status")]


def wait(pred, sec=10):
    end = time.time() + sec
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


class DetachTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="detach_")
        ps = [mock.patch.object(idt, "LOG_DIR", os.path.join(self.tmp, "run_logs")),
              mock.patch.object(idt, "STATE_FILE", os.path.join(self.tmp, "running_instances.json")),
              mock.patch.object(pm.pip_history, "record_instance_async", lambda *a, **k: None)]
        for p in ps:
            p.start()
            self.addCleanup(p.stop)
        self.pids = []
        self.addCleanup(self.cleanup)

    def cleanup(self):
        for pid in self.pids:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True) if os.name == "nt" \
                else subprocess.run(["kill", "-9", str(pid)], capture_output=True)
        time.sleep(0.2)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def start(self, api, code=CHILD):
        """照 InstanceRunner.start 的后半段起一个进程（不走预检 / 配置那一大段）"""
        r = pm.InstanceRunner(api, "inst1")
        r.proc = r._popen([sys.executable, "-u", "-c", code], self.tmp, dict(os.environ))
        self.pids.append(r.proc.pid)
        with r.lock:
            r.gen += 1
            gen = r.gen
        r.set_status("starting", "启动中")
        r._remember()
        api._spawn(lambda: r._reader(gen, False, True))
        return r, gen

    def test_output_goes_through_log_file(self):
        api = FakeApi()
        r, _ = self.start(api)
        self.assertTrue(r.log_path and os.path.isfile(r.log_path))
        self.assertTrue(r.detachable())
        self.assertTrue(wait(lambda: "tick 5" in api.logs()))
        e = idt.load()["inst1"]
        self.assertEqual((e["pid"], e["log"], e["state"]), (r.proc.pid, r.log_path, "starting"))
        self.assertEqual(e["ctime"], idt.process_ctime(r.proc.pid))

    def test_adopt_after_launcher_restart_then_stop(self):
        old_api = FakeApi()
        old, gen = self.start(old_api)
        self.assertTrue(old._mark_ready(gen, "http://127.0.0.1:8188", "已就绪", False))
        self.assertEqual(idt.load()["inst1"]["state"], "ready")
        self.assertTrue(wait(lambda: "tick 3" in old_api.logs()))
        pid = old.proc.pid
        # 「旧启动器没了」：它的读取线程不再理会；进程还在跑，往日志文件里接着写

        entries = idt.alive_entries()
        self.assertIn("inst1", entries)
        api = FakeApi()
        hold = threading.Event()
        new = pm.InstanceRunner(api, "inst1")
        self.assertTrue(new.adopt(entries["inst1"], hold=hold))
        self.assertTrue(new.running() and new.adopted and new.detachable())
        st = new.status()
        self.assertEqual((st["state"], st["url"], st["port"]), ("ready", "http://127.0.0.1:8188", 8188))
        time.sleep(0.3)
        self.assertEqual(api.logs(), "")                    # 界面还没起来：先不回放
        hold.set()
        with mock.patch.object(pm.time, "sleep", lambda s: None):
            pass
        self.assertTrue(wait(lambda: "已接回" in api.logs() and "tick" in api.logs(), 8))
        seen = api.logs().count("tick")
        self.assertTrue(wait(lambda: api.logs().count("tick") > seen + 3))      # 新输出接着来
        self.assertNotIn("启动失败", api.logs())

        self.assertTrue(new.stop()["killed"])
        self.assertTrue(wait(lambda: idt.process_ctime(pid) == 0))
        self.assertEqual(new.status()["state"], "stopped")
        self.assertNotIn("inst1", idt.load())
        self.assertTrue(wait(lambda: "进程已结束" in api.logs()))
        self.assertNotIn("启动失败", api.logs())

    def test_reused_pid_or_dead_process_is_not_adopted(self):
        api = FakeApi()
        r, _ = self.start(api)
        e = dict(idt.load()["inst1"])
        idt.remember("inst1", dict(e, ctime=e["ctime"] + 1))        # 进程号一样、但不是当初那个进程
        self.assertEqual(idt.alive_entries(), {})
        self.assertEqual(idt.load(), {})                             # 对不上的顺手清掉
        idt.remember("inst1", e)
        r.stop()
        self.assertTrue(wait(lambda: idt.process_ctime(e["pid"]) == 0))
        idt.remember("inst1", e)                                     # 进程已经没了
        self.assertEqual(idt.alive_entries(), {})
        self.assertFalse(pm.InstanceRunner(FakeApi(), "inst1").adopt(e))

    def test_process_exit_forgets_and_reports_code(self):
        api = FakeApi()
        r, _ = self.start(api, "print('bye', flush=True)\nraise SystemExit(3)\n")
        self.assertTrue(wait(lambda: "返回码: 3" in api.logs()))
        self.assertIn("bye", api.logs())
        self.assertTrue(wait(lambda: "inst1" not in idt.load()))
        self.assertIn("stopped", api.statuses())

    def test_adopted_proc_exit_code(self):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.5); raise SystemExit(7)"])
        a = idt.AdoptedProc(p.pid)
        self.assertIsNone(a.poll())
        self.assertEqual(a.wait(timeout=10), 7)
        self.assertEqual(a.poll(), 7)
        p.wait()

    def test_tail_reader_skips_partial_line(self):
        path = os.path.join(self.tmp, "x.log")
        with open(path, "wb") as f:
            f.write(b"first line\nsecond line\nthird\n")
        t = idt.TailReader(path, lambda: False, start=3, skip_partial_line=True)
        self.assertEqual(t.read1(4096), b"second line\nthird\n")
        self.assertEqual(t.read1(4096), b"")

    def test_old_logs_are_cleaned_but_running_one_kept(self):
        api = FakeApi()
        r, _ = self.start(api)
        stale = os.path.join(idt.LOG_DIR, "inst1-20200101-000000.log")
        open(stale, "wb").close()
        idt.cleanup_logs()
        self.assertFalse(os.path.exists(stale))
        self.assertTrue(os.path.exists(r.log_path))


if __name__ == "__main__":
    unittest.main()
