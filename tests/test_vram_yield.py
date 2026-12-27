"""
实验室 + 显存自动让路：
  - lab_features：清单、开关的读写；launcher_api/labs：存盘、切换后启动 / 停掉协调线程
  - vram_yield.Coordinator：谁干活、谁让路（实例之间、实例和启动器的反推之间），出图前的放行顺序
  - 两个桥接插件里的「出图前等一下」：启动器没说要等就不等，等不到放行会超时照常跑
  - 反推服务：加载模型 / 开始反推前先让闲着的实例让出显存
用本机 HTTP 服务假扮 ComfyUI / WebUI，不碰显卡。
运行：python -m unittest tests.test_vram_yield
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "app"))
import http.server
import importlib.util
import json
import os
import re
import threading
import time
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlparse

import comfy_bridge  # noqa: E402
import lab_features as lf  # noqa: E402
import vram_yield as vy  # noqa: E402

COMFY_PLUGIN = os.path.join(comfy_bridge.SRC, "__init__.py")
WEBUI_PLUGIN = os.path.join(comfy_bridge.WEBUI_SRC, "scripts", "wwy_launcher_bridge.py")
ORDER = []          # 各个假实例收到的「放显存 / 放行」按先后记在这里（看顺序用）


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Fake(http.server.BaseHTTPRequestHandler):
    """假实例。bridge=True 有新版桥接插件；False 时 ComfyUI 只有自带接口，WebUI 什么都没有（404）"""
    kind = "comfy"
    bridge = True
    name = ""
    st = None           # {"busy", "waiting", "vram", "holds": [...], "hits": [...]}

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        st = type(self).st
        st["hits"].append(u.path)
        if u.path == "/wwy_bridge/vram" and type(self).bridge:
            hold = parse_qs(u.query).get("hold")
            if hold:
                st["holds"].append(hold[0])
            return self._json({"ok": True, "version": 9, "busy": st["busy"] or st["waiting"],
                               "waiting": st["waiting"], "vram_mb": st["vram"]})
        if type(self).kind == "comfy" and u.path == "/queue":
            return self._json({"queue_running": [[1]] if st["busy"] else [], "queue_pending": []})
        if type(self).kind == "comfy" and u.path == "/system_stats":
            # 自带接口的数字靠不住（动态显存不计在内：出着图也只有几百 MB，整张卡的空闲量也不算别的程序）
            return self._json({"devices": [{"torch_vram_total": 350 * 1048576, "vram_free": 23000 * 1048576}]})
        self._json({"detail": "Not Found"}, 404)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}") if n else {}
        st = type(self).st
        st["hits"].append(self.path)
        if self.path == "/free" and type(self).kind == "comfy":
            st["free_body"] = body
            ORDER.append(("free", type(self).name))
            st["vram"] = 0
            return self._json({})
        if self.path == "/wwy_bridge/vram/free" and type(self).bridge and type(self).kind == "webui":
            if st["busy"] or st["waiting"]:
                return self._json({"ok": False, "busy": True})
            ORDER.append(("free", type(self).name))
            freed, st["vram"] = st["vram"], 0
            return self._json({"ok": True, "freed_mb": freed, "vram_mb": 0})
        if self.path == "/wwy_bridge/vram/go" and type(self).bridge:
            ORDER.append(("go", type(self).name))
            st["waiting"] = False
            return self._json({"ok": True})
        self._json({"detail": "Not Found"}, 404)

    def log_message(self, *a):
        pass


class _Caption:
    def __init__(self, loaded=True, busy=False):
        self.loaded = {"key": "toriigate"} if loaded else None
        self._busy = busy
        self.released = []

    def busy(self):
        return self._busy

    def release(self, reason=""):
        if self._busy:
            return {"ok": False}
        ORDER.append(("caption", reason))
        self.released.append(reason)
        self.loaded = None
        return {"ok": True}


class CoordinatorTest(unittest.TestCase):
    def setUp(self):
        del ORDER[:]
        self.servers = []
        self.insts = []
        self.logs = []
        self.cap = None
        self.on = True
        self.states = []
        self.co = vy.Coordinator(lambda: list(self.insts), caption=lambda: self.cap, enabled=lambda: self.on,
                                 log=lambda text, iid=None: self.logs.append((iid, text)),
                                 gpu_used=lambda: sum(st["vram"] for st in self.states))   # 假的 nvidia-smi
        p = mock.patch.object(vy, "HTTP_TIMEOUT", (0.3, 2))
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        for s in self.servers:
            s.shutdown()
            s.server_close()

    def add(self, name, kind="comfy", bridge=True, busy=False, waiting=False, vram=8000):
        st = {"busy": busy, "waiting": waiting, "vram": vram, "holds": [], "hits": []}
        self.states.append(st)
        handler = type("H", (_Fake,), {"kind": kind, "bridge": bridge, "name": name, "st": st})
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.servers.append(srv)
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        # 第一个候选地址连不上（配置里的旧端口），要能换到下一个
        self.insts.append({"id": name, "name": name, "kind": kind, "bases": ["http://127.0.0.1:9", base]})
        return st

    def frees(self):
        return [n for what, n in ORDER if what == "free"]

    # ---- 实例之间 ----
    def test_single_instance_is_left_alone(self):
        a = self.add("A", busy=True)
        self.assertEqual(self.co.tick(), [])
        self.assertEqual(a["hits"], [])            # 只有一个会占显存的：连问都不问

    def test_waiting_instance_is_let_go_when_the_other_holder_disappears(self):
        # 实测遇到的：刚叫 WebUI「出图前等一下」，反推模型自己释放了 → 只剩它一个，原来直接不管，它白等满 8 秒
        a = self.add("A", kind="webui", vram=0)
        self.cap = _Caption(loaded=True)
        self.co.tick()
        self.assertEqual(a["holds"], ["1"])
        self.cap.loaded = None                     # 反推模型没了（闲置超时自己释放）
        a["waiting"] = True                        # 这时它刚好开始出图，停在那儿等
        self.assertEqual(self.co.tick(), [("go", "A")])
        self.assertEqual((a["holds"], a["waiting"]), (["1", "0"], False))
        hits = len(a["hits"])
        self.assertEqual(self.co.tick(), [])
        self.assertEqual(len(a["hits"]), hits)     # 说过一次「不用等」就不再问了

    def test_hold_is_cancelled_when_the_other_instance_stops(self):
        a = self.add("A", kind="webui", vram=0)
        self.add("B")
        self.co.tick()
        self.assertEqual(a["holds"], ["1"])
        del self.insts[1]                          # B 停了
        self.assertEqual(self.co.tick(), [])
        self.assertEqual(a["holds"], ["1", "0"])   # 没在等：只取消，不用放行

    def test_idle_instance_yields_to_working_one(self):
        a = self.add("A", busy=True)
        b = self.add("B", kind="webui")
        done = self.co.tick()
        self.assertEqual(self.frees(), ["B"])
        self.assertEqual((a["vram"], b["vram"]), (8000, 0))
        self.assertIn(("free", "B", 8000), done)
        iid, text = self.logs[-1]
        self.assertEqual(iid, "B")
        self.assertIn("「A」开始出图", text)
        self.assertIn("7.8 GB", text)
        # 已经让过了：A 接着出图，不会每半秒再让 B 放一次
        del ORDER[:]
        self.co.tick()
        self.assertEqual(self.frees(), [])

    def test_comfy_without_bridge_uses_builtin_api(self):
        self.add("A", kind="webui", busy=True)
        b = self.add("B", bridge=False)
        self.co.tick()
        self.assertEqual(self.frees(), ["B"])
        # 只让它把模型挪回内存；带 free_memory 会连执行缓存一起清掉，下次整条工作流重跑
        self.assertEqual(b["free_body"], {"unload_models": True})
        self.assertIn("/queue", b["hits"])
        self.assertNotIn("/system_stats", b["hits"])     # 它自己报的占用靠不住，不问

    def test_freed_amount_unknown_without_nvidia_smi(self):
        self.add("A", busy=True)
        b = self.add("B")
        self.co.gpu_used = lambda: None                  # A 卡等：量不了
        with mock.patch.object(self.co, "sleep") as sleep:
            done = self.co.tick()
        self.assertIn(("free", "B", None), done)
        self.assertEqual(b["vram"], 0)
        sleep.assert_called()                            # 量不了也给它一点时间放
        self.assertIn("让出来（模型挪回内存", self.logs[-1][1])   # 不知道放了多少：照样说一声，不带数字

    def test_both_working_nobody_yields(self):
        self.add("A", busy=True)
        self.add("B", busy=True)
        self.assertEqual(self.co.tick(), [])
        self.assertEqual(ORDER, [])

    def test_nobody_working_nobody_yields(self):
        self.add("A")
        self.add("B")
        self.co.tick()
        self.assertEqual(ORDER, [])

    def test_waiting_instance_released_after_others_freed(self):
        a = self.add("A", kind="webui", waiting=True, vram=0)
        self.add("B")
        self.cap = _Caption()
        self.co.tick()
        # 先让别人放完，最后才放行
        self.assertEqual([x[0] for x in ORDER], ["free", "caption", "go"])
        self.assertEqual(ORDER[-1], ("go", "A"))
        self.assertFalse(a["waiting"])

    def test_two_waiting_both_released(self):
        self.add("A", waiting=True)
        self.add("B", kind="webui", waiting=True)
        self.co.tick()
        self.assertEqual(sorted(ORDER), [("go", "A"), ("go", "B")])

    def test_hold_only_when_someone_else_holds_vram(self):
        a = self.add("A", vram=0)
        b = self.add("B", vram=6000)
        self.co.tick()            # 第一轮还不知道谁占着：都按「可能占着」算
        a["holds"].clear()
        b["holds"].clear()
        self.co.tick()
        self.assertEqual(a["holds"], ["1"])       # B 占着 6 GB：A 出图前要等启动器让 B 放
        self.assertEqual(b["holds"], ["0"])       # A 没占：B 出图不用等
        self.cap = _Caption()                     # 反推模型在显存里：两边都要等
        b["holds"].clear()
        self.co.tick()
        self.assertEqual(b["holds"], ["1"])

    def test_webui_without_bridge_is_reported_once(self):
        self.add("A", busy=True)
        b = self.add("B", kind="webui", bridge=False)
        now = [1000.0]
        self.co.clock = lambda: now[0]
        self.co.sleep = lambda sec: now.__setitem__(0, now[0] + sec)   # 假时钟：等待 = 时间往前走
        warns = lambda: [t for iid, t in self.logs if iid == "B" and "桥接扩展" in t]
        self.co.tick()
        self.assertEqual(warns(), [])              # 刚启动：WebUI 的网页能开了，扩展的接口还要几秒才注册，先不说
        now[0] += vy.NO_BRIDGE_GRACE + 1
        self.co.tick()
        self.co.tick()
        self.assertEqual(self.frees(), [])
        self.assertEqual(b["vram"], 8000)
        self.assertEqual(len(warns()), 1)          # 一直没有：说一次

    def test_webui_bridge_coming_up_late_is_not_reported(self):
        self.add("A", busy=True)
        b = self.add("B", kind="webui", bridge=False)
        now = [1000.0]
        self.co.clock = lambda: now[0]
        self.co.sleep = lambda sec: now.__setitem__(0, now[0] + sec)   # 假时钟：等待 = 时间往前走
        self.co.tick()
        self.servers[1].RequestHandlerClass.bridge = True      # 几秒后扩展的接口注册好了
        now[0] += vy.NO_BRIDGE_GRACE + 1
        self.co.tick()
        self.assertEqual([t for iid, t in self.logs if "桥接扩展" in t], [])
        self.assertEqual(b["vram"], 0)             # 之后正常让路

    def test_unreliable_vram_frees_once_then_only_after_work(self):
        """没有新版桥接插件的 ComfyUI：它占了多少说不准（动态显存不计在内），按「干过活就要放一次」算"""
        self.add("A", busy=True)
        b = self.add("B", bridge=False, vram=14000)
        self.co.tick()
        self.assertEqual(self.frees(), ["B"])       # 没让它放过：先放一次
        self.assertIn("13.7 GB", self.logs[-1][1])  # 放了多少按整张卡空出来多少算
        self.co.tick()
        self.assertEqual(self.frees(), ["B"])       # 放过了、之后没干过活：不重复
        b["busy"], b["vram"] = True, 14000
        self.co.tick()                              # B 又出图了（两边都在干活，谁也不动）
        b["busy"] = False
        self.co.tick()
        self.assertEqual(self.frees(), ["B", "B"])

    def test_exact_vram_skips_instance_that_holds_nothing(self):
        self.add("A", busy=True)
        b = self.add("B", vram=120)                 # 新版桥接插件报的占用靠得住：没占就不用让它放
        self.co.tick()
        self.assertEqual(self.frees(), [])
        self.assertNotIn("/free", b["hits"])

    def test_disabled_does_nothing(self):
        self.on = False
        a = self.add("A", busy=True)
        b = self.add("B")
        self.assertEqual(self.co.tick(), [])
        self.assertEqual(self.co.claim_for_caption(), {"freed": [], "busy": []})
        self.assertEqual(a["hits"] + b["hits"], [])

    def test_stopped_instance_is_forgotten(self):
        self.add("A", busy=True)
        self.add("B")
        self.co.tick()
        self.assertEqual(set(self.co._mem), {"A", "B"})
        self.insts.pop()
        self.cap = _Caption()
        self.co.tick()
        self.assertEqual(set(self.co._mem), {"A"})

    # ---- 实例和启动器的反推 ----
    def test_caption_released_when_instance_starts(self):
        self.add("A", busy=True)
        self.cap = _Caption()
        self.co.tick()
        self.assertEqual(len(self.cap.released), 1)
        self.assertIn("「A」开始出图", self.cap.released[0])

    def test_caption_kept_while_captioning(self):
        self.add("A", busy=True)
        b = self.add("B")
        self.cap = _Caption(busy=True)
        self.co.tick()
        self.assertEqual(self.cap.released, [])      # 两边都在干活：反推不动
        self.assertEqual(b["vram"], 0)               # 闲着的照样让

    def test_captioning_alone_frees_idle_instance(self):
        a = self.add("A")
        self.cap = _Caption(busy=True)
        self.co.tick()
        self.assertEqual(a["vram"], 0)
        self.assertIn("启动器的反推", self.logs[-1][1])

    def test_claim_for_caption(self):
        self.add("A", busy=True)
        b = self.add("B", kind="webui")
        said = []
        r = self.co.claim_for_caption(said.append)
        self.assertEqual(r, {"freed": ["B"], "busy": ["A"]})
        self.assertEqual(b["vram"], 0)
        self.assertTrue(any("「A」正在出图" in t for t in said))
        self.assertTrue(any("已让「B」" in t and "7.8 GB" in t for t in said))

    def test_free_all(self):
        self.add("A", busy=True)
        self.add("B")
        self.add("C", kind="webui", bridge=False)
        self.cap = _Caption()
        lines = self.co.free_all()
        self.assertIn("「A」：正在出图，没动", lines)
        self.assertTrue(any(t.startswith("「B」：已释放（约 7.8 GB）") for t in lines))
        self.assertTrue(any(t.startswith("「C」：没有新版桥接扩展") for t in lines))
        self.assertIn("启动器的反推模型：已释放", lines)
        self.insts[:] = []
        self.cap = None
        self.assertEqual(len(self.co.free_all()), 1)

    def test_background_thread_start_stop(self):
        a = self.add("A", busy=True)
        b = self.add("B")
        with mock.patch.object(vy, "TICK_ACTIVE", 0.05), mock.patch.object(vy, "TICK_IDLE", 0.05):
            self.co.start()
            self.co.start()                        # 重复 start 不会起两个线程
            end = time.time() + 5
            while b["vram"] and time.time() < end:
                time.sleep(0.02)
            self.co.stop()
            self.co._thread.join(3)
        self.assertEqual(b["vram"], 0)
        self.assertFalse(self.co._thread.is_alive())
        self.assertEqual(a["vram"], 8000)


class BridgeHoldTest(unittest.TestCase):
    """两个桥接插件里「出图前等一下」的那几个函数（接口注册部分要在 ComfyUI / WebUI 里才跑得起来）"""

    def setUp(self):
        self.mods = [_load(COMFY_PLUGIN, "wwy_bridge_comfy_vram"), _load(WEBUI_PLUGIN, "wwy_bridge_webui_vram")]

    def test_no_wait_unless_launcher_asked(self):
        for m in self.mods:
            self.assertEqual(m.vram_hold_wait(), 0.0)          # 启动器没来说过：不等
            m.vram_set_hold(True, now=time.time() - m.HOLD_TTL - 1)
            self.assertEqual(m.vram_hold_wait(), 0.0)          # 说过但早就过期了（启动器关了）：不等
            m.vram_set_hold(True)
            m.vram_set_hold(False)
            self.assertEqual(m.vram_hold_wait(), 0.0)          # 又说不用等了

    def test_waits_until_go(self):
        for m in self.mods:
            m.vram_set_hold(True)
            seen = []

            def go(m=m, seen=seen):
                end = time.time() + 3
                while not m._vram["waiting"] and time.time() < end:
                    time.sleep(0.01)
                seen.append(m._vram["waiting"])
                time.sleep(0.15)
                m.vram_go()

            t = threading.Thread(target=go)
            t.start()
            waited = m.vram_hold_wait()
            t.join()
            self.assertEqual(seen, [True])
            self.assertTrue(0.1 < waited < 3, waited)
            self.assertFalse(m._vram["waiting"])

    def test_timeout_then_run_anyway(self):
        for m in self.mods:
            m.vram_set_hold(True)
            waited = m.vram_hold_wait(max_wait=0.2)
            self.assertTrue(0.15 < waited < 2, waited)
            m.vram_go()                                        # 没人在等时放行：什么都不发生

    def test_webui_free_refused_while_about_to_generate(self):
        m = self.mods[1]
        with mock.patch.object(m, "_unload_models") as unload:
            m._vram["waiting"] = True
            try:
                self.assertEqual(m.vram_free(), {"ok": False, "busy": True})
            finally:
                m._vram["waiting"] = False
            with mock.patch.object(m, "_busy", return_value=True):
                self.assertEqual(m.vram_free(), {"ok": False, "busy": True})
            unload.assert_not_called()
            with mock.patch.object(m, "_busy", return_value=False), \
                    mock.patch.object(m, "_torch_vram_mb", side_effect=[9000, 200]):
                self.assertEqual(m.vram_free(), {"ok": True, "freed_mb": 8800, "vram_mb": 200})
            unload.assert_called_once()

    def test_webui_free_goes_through_forge_main_thread(self):
        """Forge 系：挪模型排进它的主线程；主线程正忙（刚开始出图）等不到就算了，轮到时也不能再动"""
        import sys
        import types
        m = self.mods[1]
        queued = []
        mt = types.SimpleNamespace(condition=threading.Condition(), finished_tasks={},
                                   async_run=lambda fn: (queued.append(fn), 7)[1])
        pkg = types.ModuleType("modules_forge")
        pkg.main_thread = mt
        with mock.patch.dict(sys.modules, {"modules_forge": pkg, "modules_forge.main_thread": mt}), \
                mock.patch.object(m, "_busy", return_value=False), mock.patch.object(m, "_unload_models") as unload:
            self.assertEqual(m.vram_free(wait=0.1), {"ok": False, "busy": True})
            queued[0]()                                        # 出图结束后主线程才轮到它
            unload.assert_not_called()
            mt.async_run = lambda fn: (fn(), 8)[1]             # 主线程闲着：马上做完
            self.assertTrue(m.vram_free(wait=1)["ok"])
            unload.assert_called_once()


class LabsTest(unittest.TestCase):
    def test_free_waits_longer_than_the_extension(self):
        spec = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets", "webui", "wwy_launcher_bridge", "scripts", "wwy_launcher_bridge.py"), encoding="utf-8").read()
        self.assertGreater(vy.FREE_TIMEOUT[1], float(re.search(r"^FREE_WAIT = ([\d.]+)", spec, re.M).group(1)))

    def test_registry(self):
        keys = [f["key"] for f in lf.FEATURES]
        self.assertEqual(len(keys), len(set(keys)))
        for f in lf.FEATURES:
            self.assertTrue(f["title"] and f["summary"] and f["since"], f["key"])
        self.assertIn("vram_yield", keys)

    def test_on_off(self):
        cfg = {}
        self.assertFalse(lf.is_on(cfg, "vram_yield"))          # 实验功能默认关
        self.assertTrue(lf.set_on(cfg, "vram_yield", True))
        self.assertTrue(lf.is_on(cfg, "vram_yield"))
        self.assertEqual(cfg["labs"], {"vram_yield": True})
        self.assertFalse(lf.set_on(cfg, "没有这个", True))
        self.assertFalse(lf.is_on(cfg, "没有这个"))
        self.assertFalse(lf.is_on({"labs": None}, "vram_yield"))
        item = next(x for x in lf.listing(cfg) if x["key"] == "vram_yield")
        self.assertTrue(item["on"])
        self.assertEqual(item["actions"][0]["id"], "free_all")
        with mock.patch.dict(lf._BY_KEY["vram_yield"], {"default": True}):   # 以后转正：默认开，关过的仍然关
            self.assertTrue(lf.is_on({}, "vram_yield"))
            self.assertFalse(lf.is_on({"labs": {"vram_yield": False}}, "vram_yield"))

    def test_config_default_and_roundtrip(self):
        import config_manager as cm
        self.assertEqual(cm.DEFAULT_CONFIG["labs"], {})
        self.assertNotIn("labs", cm.INSTANCE_KEYS)             # 全局设置，不跟实例走

    def test_api_set_saves_and_toggles_coordinator(self):
        import config_manager as cm
        from launcher_api import labs as api_labs

        class Api:
            cfg = {"instances": []}
            _cfg_lock = threading.RLock()
            _activity = mock.Mock()
            _runners = {}
            _caption = None
            _vram_co = None
            _emit = mock.Mock()

        api = Api()
        with mock.patch.object(cm, "save_config") as save, \
                mock.patch.object(vy, "TICK_IDLE", 0.05), mock.patch.object(vy, "TICK_ACTIVE", 0.05):
            api_labs._vram_autostart(api)
            self.assertIsNone(api._vram_co)                    # 没开：连协调器都不建
            r = api_labs._api_labs_set(api, "vram_yield", True)
            self.assertTrue(r["ok"])
            self.assertTrue(next(x for x in r["features"] if x["key"] == "vram_yield")["on"])
            save.assert_called_once_with(api.cfg)
            co = api._vram_co
            self.assertTrue(co._thread.is_alive())
            self.assertTrue(co.enabled())
            self.assertEqual(api_labs._api_labs_action(api, "vram_yield", "free_all")["lines"],
                             ["现在没有正在运行的实例，启动器也没有占显存"])
            self.assertFalse(api_labs._api_labs_action(api, "vram_yield", "没有")["ok"])
            self.assertFalse(api_labs._api_labs_set(api, "没有这个", True)["ok"])
            api_labs._api_labs_set(api, "vram_yield", False)
            co._thread.join(3)
            self.assertFalse(co._thread.is_alive())
            self.assertFalse(api_labs._api_labs_list(api)["features"][0]["on"])

    def test_instances_only_running_ready_local(self):
        from launcher_api import labs as api_labs

        def runner(running, state):
            return mock.Mock(status=lambda: {"running": running, "state": state})

        api = mock.Mock()
        api.cfg = {"instances": [{"id": "a", "name": "我的 Comfy"}, {"id": "b", "name": ""}, {"id": "c", "name": "启动中"},
                                 {"id": "d", "name": "没开"}]}
        api._runners = {"a": runner(True, "ready"), "b": runner(True, "ready"), "c": runner(True, "starting"),
                        "d": runner(False, "stopped")}
        api.instance_cfg = lambda iid: {"webui_branch": "comfyui" if iid == "a" else "neo2"}
        with mock.patch.object(api_labs.api_send, "_send_bases", side_effect=lambda s, iid, port: [f"http://127.0.0.1:{port}"]):
            got = api_labs._vram_instances(api)
        self.assertEqual(got, [
            {"id": "a", "name": "我的 Comfy", "kind": "comfy", "bases": ["http://127.0.0.1:8188"]},
            {"id": "b", "name": "WebUI", "kind": "webui", "bases": ["http://127.0.0.1:7860"]}])


class CaptionClaimTest(unittest.TestCase):
    """反推服务：要用显存之前先叫别人让路；让路出错不耽误反推"""

    def test_claim_called_and_errors_swallowed(self):
        import vlm_caption_service as vcs
        calls = []
        svc = vcs.CaptionService(lambda *a, **k: None, lambda: {}, lambda: "", claim_vram=lambda log: calls.append(log))
        said = []
        svc._claim(said.append)
        self.assertEqual(len(calls), 1)
        svc.claim_vram = lambda log: 1 / 0
        svc._claim(said.append)
        self.assertTrue(any("ZeroDivisionError" in t for t in said))
        svc.claim_vram = None
        svc._claim(said.append)                    # 没接让路（单测、功能没建）：什么都不做


if __name__ == "__main__":
    unittest.main()
