# -*- coding: utf-8 -*-
"""实验室里的「仙宫云」开关：关着时不建会话、不跑后台；开关切换时的收尾；组件按需补装。"""
import os
from pathlib import Path
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"app"))
import cloud_deps
import config_manager as cm
import lab_features as lf
from launcher_api import cloud, labs


class Api:
    def __init__(self, cfg=None):
        self.cfg = cfg if cfg is not None else {}
        self._cfg_lock = threading.RLock()
        self._activity = mock.Mock()
        self.events = []

    def _emit(self, scope, type_, **data):
        self.events.append((scope, type_, data))

    def _spawn(self, target, name=""):
        target()


def row(result):
    return next(x for x in result["features"] if x["key"] == "xgc_cloud")


class CloudLabTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        for p in (mock.patch.object(cm, "save_config"), mock.patch.object(cloud, "_home", lambda: self.home)):
            p.start()
            self.addCleanup(p.stop)

    def missing(self, *answers):
        p = mock.patch.object(cloud_deps, "missing", side_effect=list(answers) + [answers[-1]]*20)
        p.start()
        self.addCleanup(p.stop)

    def test_off_by_default_and_no_session(self):
        api = Api()
        self.assertFalse(lf.is_on(api.cfg, "xgc_cloud"))
        r = cloud._api_cloud_request(api, "login", {"restore": True})
        self.assertFalse(r["ok"])
        self.assertIn("实验室", r["error"])
        self.assertFalse(hasattr(api, "_xgc"))
        self.missing([])
        labs._cloud_autostart(api)
        self.assertNotIn("xgc_cloud", api.cfg.get("labs") or {})

    def test_existing_login_stays_on(self):
        self.missing([])
        (self.home/"session.dpapi").write_bytes(b"x")
        api = Api()
        labs._cloud_autostart(api)
        self.assertTrue(lf.is_on(api.cfg, "xgc_cloud"))
        api = Api({"labs": {"xgc_cloud": False}})          # 自己关过的不再打开
        labs._cloud_autostart(api)
        self.assertFalse(lf.is_on(api.cfg, "xgc_cloud"))

    def test_turn_on_installs_then_ready(self):
        self.missing(["paramiko"], [])
        api = Api()
        with mock.patch.object(cloud_deps, "install", return_value="") as install:
            r = labs._api_labs_set(api, "xgc_cloud", True)
        install.assert_called_once()
        self.assertTrue(row(r)["on"] and row(r)["ready"])
        self.assertEqual(row(r)["note"], "")
        self.assertIn("labs", [e[0] for e in api.events])

    def test_install_failure_is_shown(self):
        self.missing(["paramiko"])
        api = Api()
        with mock.patch.object(cloud_deps, "install", return_value="组件没装上"):
            r = labs._api_labs_set(api, "xgc_cloud", True)
        self.assertTrue(row(r)["on"])
        self.assertFalse(row(r)["ready"])
        self.assertEqual(row(r)["note"], "组件没装上")

    def test_turn_off_stops_local_side_only(self):
        self.missing([])
        api = Api({"labs": {"xgc_cloud": True}})
        s = api._xgc = cloud.Session(api, self.home)
        s.api = mock.Mock(token="dummy")
        (self.home/"session.dpapi").write_bytes(b"x")
        s.known = {"a": {"id": "a", "status": "running"}, "b": {"id": "b", "status": "shutdown"}}
        task = s.background_task("queue", "a")
        s.queue.rows = [{"iid": "a", "id": "1", "status": "running"}, {"iid": "a", "id": "2", "status": "queued"}]
        s.queue.active["a"] = (s.queue.rows[0], task)
        r = labs._api_labs_set(api, "xgc_cloud", False)
        self.assertTrue(r["ok"])
        self.assertIn("1 台", r["warning"])
        self.assertTrue(task.cancel.is_set())
        self.assertEqual(s.queue.paused, {"a"})
        self.assertEqual(s.queue.rows[1]["status"], "queued")   # 排着的留着，下次接着传
        self.assertIsNone(s.api)
        self.assertTrue((self.home/"session.dpapi").exists())   # 登录信息不删

    def test_pip_sources_and_pins(self):
        calls = []

        def run(cmd, **kw):
            pins = Path(cmd[cmd.index("-c")+1]).read_text(encoding="utf-8")
            calls.append((cmd, pins, kw["env"]))
            return types.SimpleNamespace(returncode=0 if len(calls) == 2 else 1, stdout=b"", stderr=b"ERROR: 403")

        with mock.patch.object(cloud_deps.subprocess, "run", run), \
                mock.patch.object(cloud_deps.mm, "resolve_mode", return_value=True), \
                mock.patch.object(cloud_deps.mm, "usable_pypi_mirrors", return_value=[("清华", "https://a/simple")]), \
                mock.patch.dict(os.environ, {"PYTHONPATH": "x"}):
            self.assertEqual(cloud_deps.install({}, python="py"), "")
        self.assertIn("https://a/simple", calls[0][0])
        self.assertNotIn("-i", calls[1][0])                     # 最后走官方源
        self.assertIn("requests==", calls[0][1])
        self.assertNotIn("PYTHONPATH", calls[0][2])


if __name__ == "__main__":
    unittest.main()
