"""
没手填代理时自动检测本机的梯子并使用；梯子关了要撤回，不能把死端口传给 pip / git / WebUI。
运行：python -m unittest tests.test_proxy_auto
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "app"))
import os
import time
import unittest
from unittest import mock

import net_guard as ng  # noqa: E402
import proxy_manager as pm  # noqa: E402

_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "NO_PROXY", "no_proxy")
P = "http://127.0.0.1:7897"


class ProxyAutoTest(unittest.TestCase):
    def setUp(self):
        self.saved = {k: os.environ.get(k) for k in _KEYS}
        for k in _KEYS:
            os.environ.pop(k, None)
        self.orig = pm._orig
        pm._orig = None
        pm._auto.update(url="", label="", state="", ts=0.0)
        pm._alive_checked = 0.0
        self.logs = []

    def tearDown(self):
        pm._orig = self.orig
        pm._auto.update(url="", label="", state="", ts=0.0)
        pm._active = ""
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _scan(self, ladders=(), listening=(), registry="", probe_ok=True, verify_ok=True):
        return (mock.patch.object(ng, "_scan", return_value=(list(ladders), set(listening) if listening is not None else None)),
                mock.patch.object(ng, "_registry_proxy", return_value=registry),
                mock.patch.object(ng, "probe", return_value=(probe_ok, "")),
                mock.patch.object(pm, "_verify", return_value=verify_ok))

    def _refresh(self, cfg, **kw):
        a, b, c, d = self._scan(**kw)
        with a, b, c, d:
            return pm.refresh_auto(cfg, log=self.logs.append)

    def test_found_ladder_is_applied_to_env(self):
        cfg = {}
        st = self._refresh(cfg, ladders=[(7897, "verge-mihomo.exe")], listening={7897})
        self.assertEqual((st["state"], st["url"], st["changed"]), ("found", P, True))
        self.assertEqual(os.environ.get("HTTPS_PROXY"), P)
        self.assertIn("127.0.0.1", os.environ.get("NO_PROXY", ""))      # 本机地址不能走代理，否则 gradio 自检 502
        self.assertEqual(pm.active_url(), P)
        self.assertIn("verge-mihomo.exe", pm.describe(cfg))
        self.assertTrue(any("检测到本机的梯子" in t for t in self.logs))

    def test_known_port_only_when_listening(self):
        a, b, c, d = self._scan(listening={10809})
        with a, b, c, d:
            self.assertEqual(pm._auto_candidates(), [("http://127.0.0.1:10809", "v2rayN")])
        a, b, c, d = self._scan(listening=None)      # netstat 用不了：不挨个试常见端口
        with a, b, c, d:
            self.assertEqual(pm._auto_candidates(), [])

    def test_system_proxy_comes_first(self):
        a, b, c, d = self._scan(ladders=[(7890, "clash.exe")], listening={7890}, registry="http://127.0.0.1:7777")
        with a, b, c, d:
            self.assertEqual(pm._auto_candidates()[0], ("http://127.0.0.1:7777", "Windows 系统代理"))

    def test_dead_node_is_not_used(self):
        # 端口在、CONNECT 也回 200，但真的打不开 GitHub（节点挂了）：不能用
        st = self._refresh({}, ladders=[(7897, "x.exe")], listening={7897}, verify_ok=False)
        self.assertEqual(st["state"], "none")
        self.assertIsNone(os.environ.get("HTTPS_PROXY"))

    def test_manual_proxy_wins_and_auto_is_not_probed(self):
        cfg = {"proxy_enabled": True, "proxy_url": "127.0.0.1:1111"}
        pm.apply(cfg)
        with mock.patch.object(pm, "detect_local", side_effect=AssertionError("不该检测")):
            st = pm.refresh_auto(cfg)
        self.assertEqual(st["state"], "")
        self.assertEqual(os.environ.get("HTTPS_PROXY"), "http://127.0.0.1:1111")

    def test_switch_off(self):
        cfg = {}
        self._refresh(cfg, ladders=[(7897, "x.exe")], listening={7897})
        cfg["proxy_auto"] = False
        st = pm.refresh_auto(cfg, log=self.logs.append)
        self.assertTrue(st["changed"])
        self.assertIsNone(os.environ.get("HTTPS_PROXY"))
        self.assertIn("未开启", pm.describe(cfg))

    def test_existing_env_proxy_is_left_alone(self):
        os.environ["HTTPS_PROXY"] = "http://10.0.0.1:3128"
        with mock.patch.object(pm, "detect_local", side_effect=AssertionError("不该检测")):
            st = pm.refresh_auto({})
        self.assertEqual(st["state"], "env")
        self.assertEqual(os.environ.get("HTTPS_PROXY"), "http://10.0.0.1:3128")

    def test_ladder_closed_later_is_dropped_before_spawning(self):
        cfg = {}
        self._refresh(cfg, ladders=[(7897, "x.exe")], listening={7897})
        pm._alive_checked = 0.0
        with mock.patch.object(ng, "_scan", return_value=([], {7897, 80})):
            self.assertEqual(pm.ensure_auto_alive(cfg), P)             # 还在
        pm._alive_checked = 0.0
        with mock.patch.object(ng, "_scan", return_value=([], {80})):
            self.assertEqual(pm.ensure_auto_alive(cfg, log=self.logs.append), "")
        self.assertIsNone(os.environ.get("HTTPS_PROXY"))
        self.assertEqual(pm.auto_state()["state"], "none")
        self.assertTrue(any("已经关了" in t for t in self.logs))

    def test_alive_check_is_throttled_and_tolerates_unknown(self):
        cfg = {}
        self._refresh(cfg, ladders=[(7897, "x.exe")], listening={7897})
        with mock.patch.object(ng, "_scan", side_effect=AssertionError("20 秒内不该再查")):
            self.assertEqual(pm.ensure_auto_alive(cfg), P)
        pm._alive_checked = 0.0
        with mock.patch.object(ng, "_scan", return_value=([], None)):   # 查不了监听端口：不能因此撤掉
            self.assertEqual(pm.ensure_auto_alive(cfg), P)

    def test_alive_check_does_not_trust_the_scan_cache(self):
        """端口扫描缓存 30 秒，这里 20 秒查一次：22 秒前的结果还说梯子开着，不能信"""
        cfg = {}
        self._refresh(cfg, ladders=[(7897, "x.exe")], listening={7897})
        pm._alive_checked = 0.0
        old = (time.monotonic() - 22, [(7897, "x.exe")], {7897})
        with mock.patch.object(ng, "_scan_cache", old), \
                mock.patch.object(ng.subprocess, "run", return_value=mock.Mock(stdout=b"  TCP    127.0.0.1:80    0.0.0.0:0    LISTENING    4\r\n")):
            self.assertEqual(pm.ensure_auto_alive(cfg), "")

    def test_result_that_comes_too_late_is_dropped(self):
        for change in ("off", "manual"):
            cfg = {}

            def detect():
                if change == "off":
                    cfg["proxy_auto"] = False
                else:
                    cfg.update(proxy_enabled=True, proxy_url="http://127.0.0.1:10809")
                    pm.clear_auto()
                return P, "x.exe"
            with mock.patch.object(pm, "detect_local", detect):
                pm.refresh_auto(cfg)
            self.assertEqual(pm.auto_state()["url"], "", change)

    def test_net_guard_names_the_auto_proxy(self):
        cfg = {}
        self._refresh(cfg, ladders=[(7897, "x.exe")], listening={7897})
        self.assertIn("自动检测", ng._source(P)[0])


if __name__ == "__main__":
    unittest.main()
