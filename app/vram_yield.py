# -*- coding: utf-8 -*-
"""
显存自动让路（实验室功能）：谁要干活，闲着的就先把显存让出来。

一张显卡上同时开着几个会占显存的程序——启动器自己的自然语言反推模型、一个或几个 WebUI / ComfyUI 实例——
各自出完图 / 反推完都不放显存，下一个干活的就只能挤着用：ComfyUI / Forge 装模型时发现显存不够会改成
低显存模式（一部分留在内存里来回搬），速度掉一大截；再挤就走共享显存或者直接爆显存。

规则只有一条：有谁正在干活（出图 / 反推），其它闲着的就把显存还回去。
  · 实例开始出图   → 启动器的反推模型（没在反推时）释放；其它闲着的实例把模型挪回内存
  · 启动器要反推   → 闲着的实例把模型挪回内存（正在出图的不动，只提示）
  · 两边都在干活   → 谁也不动
「挪回内存」不是关掉：模型还在内存里，那个实例下次出图直接搬回显卡，比从硬盘重新读快得多。

怎么知道实例在不在干活、怎么让它放：
  ComfyUI  自带接口 /queue（队列）、/system_stats（占了多少）、/free（放）；桥接插件新版另有 /wwy_bridge/vram
  WebUI    只能靠桥接扩展（/wwy_bridge/vram、/wwy_bridge/vram/free）；没有桥接扩展 / 还是旧版的管不了
出图前等一下：桥接插件在「真正开始装模型」之前会停一下（最多几秒），等启动器让别人把显存放完再继续——
  不等的话，装模型那一刻显存还被占着，这一轮就只能用低显存模式。启动器不在 / 没开这个功能时不会等。

这个模块不认识 LauncherApi：实例清单、反推服务、日志都由调用方传进来（launcher_api/labs.py），方便单测。
"""
import os
import subprocess
import threading
import time

HOLD_MB = 300            # 占用低于这个数就当它没占显存（torch 自己留的一点缓存）
FREE_WAIT = 4.0          # 让实例释放后最多等这么久确认真的放了
FREE_SETTLE_MB = 64      # 显卡占用两次读数差不到这么多 = 放完了
NO_BRIDGE_GRACE = 30.0   # WebUI 网页能打开之后还要几秒才注册扩展的接口：连着这么久都没有，才说「没有桥接扩展」
TICK_ACTIVE = 0.5        # 有两个以上会占显存的程序时，多久看一次
TICK_IDLE = 2.0          # 没开 / 没什么可协调的时候
HTTP_TIMEOUT = (1.5, 4)
FREE_TIMEOUT = (1.5, 7)  # WebUI 的扩展自己最多等 6 秒才回话：等得比它短，大模型还没挪完就放行了
_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def gpu_used_mb():
    """所有 N 卡加起来已经用掉多少显存（MB，nvidia-smi 的数，所有程序都算）；没有 nvidia-smi 返回 None。
    不问实例自己：新版 ComfyUI 的动态显存（comfy-aimdo）接管了显存查询，它报的「整张卡还空着多少」不算别的程序占的"""
    try:
        import cuda_compat as cc
        import proc_stream
        exe = cc.find_nvidia_smi()
        if not exe:
            return None
        r = subprocess.run([exe, "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                           capture_output=True, timeout=10, creationflags=_NO_WINDOW)
        vals = [int(x.strip()) for x in proc_stream.decode_output(r.stdout).splitlines() if x.strip().isdigit()]
        return sum(vals) if vals else None
    except Exception:
        return None


def _session():
    import requests
    s = requests.Session()
    s.trust_env = False          # 都是本机地址，别走系统代理
    return s


class Coordinator:
    def __init__(self, instances, caption=None, enabled=lambda: True, log=None, session=None,
                 clock=time.time, sleep=time.sleep, gpu_used=gpu_used_mb):
        """
        instances() -> [{"id", "name", "kind": "comfy" / "webui", "bases": [网址候选]}]：本机正在运行、网页已经能打开的实例
        caption()   -> 反推服务（vlm_caption_service.CaptionService）或 None
        enabled()   -> 这个功能现在开没开
        log(text, iid=None)  iid 给了就同时写进那个实例的日志
        """
        self.instances = instances
        self.caption = caption or (lambda: None)
        self.enabled = enabled
        self._log = log or (lambda text, iid=None: None)
        self._s = session
        self.clock = clock
        self.sleep = sleep
        self.gpu_used = gpu_used
        self.lock = threading.RLock()
        self._mem = {}           # iid -> {"base", "dirty", "vram", "exact", "warned", "no_bridge_since"}
        self._thread = None
        self._stop = False
        self.last_states = {}    # 最近一轮各实例的状态（界面 / 测试看）

    # ---------------- HTTP ----------------
    @property
    def s(self):
        if self._s is None:
            self._s = _session()
        return self._s

    def _get(self, url):
        try:
            r = self.s.get(url, timeout=HTTP_TIMEOUT)
        except Exception:
            return None, None
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, None

    def _post(self, url, body=None, timeout=HTTP_TIMEOUT):
        try:
            r = self.s.post(url, json=body or {}, timeout=timeout)
        except Exception:
            return None, None
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, None

    def log(self, text, iid=None):
        try:
            self._log(text, iid)
        except Exception:
            pass

    # ---------------- 单个实例 ----------------
    def _m(self, inst):
        return self._mem.setdefault(inst["id"], {"base": None, "dirty": True, "vram": None, "exact": False,
                                                 "warned": False, "no_bridge_since": None, "held": False})

    def _bases(self, inst):
        m = self._m(inst)
        bases = list(inst.get("bases") or [])
        if m["base"] in bases:
            bases.remove(m["base"])
            bases.insert(0, m["base"])
        return bases

    def probe(self, inst, hold=None):
        """
        这个实例现在的状态：{"ok", "busy" 在出图 / 排着队, "waiting" 停在出图前等启动器放行,
        "vram_mb" 它占的显存（不知道是 None）, "exact" vram_mb 靠不靠得住,
        "bridge" 桥接插件支不支持, "base"}。连不上 ok=False
        hold: True / False = 告诉桥接插件接下来出图前要不要等启动器放行；None = 只看状态，不改这个
        """
        m = self._m(inst)
        q = "" if hold is None else f"?hold={1 if hold else 0}"
        for base in self._bases(inst):
            code, data = self._get(f"{base}/wwy_bridge/vram{q}")
            if code == 200 and isinstance(data, dict) and data.get("ok"):
                m["base"] = base
                st = {"ok": True, "busy": bool(data.get("busy")), "waiting": bool(data.get("waiting")),
                      "vram_mb": _num(data.get("vram_mb")),
                      "exact": _num(data.get("vram_mb")) is not None, "bridge": True, "base": base}
                return self._seen(inst, st)
            if code is None:
                continue                      # 这个地址连不上，试下一个
            if inst.get("kind") != "comfy":
                # WebUI 没有桥接扩展（停用了 / 旧版，重启实例后才会换上新版）：管不了
                m["base"] = base
                return self._seen(inst, {"ok": False, "busy": False, "waiting": False, "vram_mb": None,
                                         "exact": False, "bridge": False, "base": base, "no_bridge": True})
            # ComfyUI 没有新版桥接插件：用它自带的接口（少了「出图前等一下」）
            code, q = self._get(f"{base}/queue")
            if code != 200 or not isinstance(q, dict):
                continue
            busy = bool(q.get("queue_running") or q.get("queue_pending"))
            m["base"] = base
            # 自带的 /system_stats 只报 PyTorch 分配的那部分：新版 ComfyUI 的动态显存（comfy-aimdo）不在里面，
            # 出着图也只显示几百 MB。所以没有新版桥接插件时不看占用量，按「干过活就要放一次」算（见 holds）
            return self._seen(inst, {"ok": True, "busy": busy, "waiting": False, "vram_mb": None,
                                     "exact": False, "bridge": False, "base": base})
        return {"ok": False, "busy": False, "waiting": False, "vram_mb": None, "exact": False,
                "bridge": False, "base": None}

    def _seen(self, inst, st):
        m = self._m(inst)
        m["vram"], m["exact"] = st.get("vram_mb"), bool(st.get("exact"))
        if st.get("busy") or st.get("waiting"):
            m["dirty"] = True         # 干过活 = 装过模型，下次要让它放
        return st

    def holds(self, inst):
        """这个实例现在（可能）占着显存。占用量靠得住就看占用量；靠不住 / 查不到时：
        启动后 / 出过图后还没让它放过，就当占着（多放一次没有坏处，漏放才是问题）"""
        m = self._m(inst)
        if m["exact"]:
            return m["vram"] is not None and m["vram"] > HOLD_MB
        return bool(m["dirty"])

    def free(self, inst, st=None):
        """让一个闲着的实例把模型挪回内存。返回 {"ok", "freed_mb"（不知道是 None）, "busy"}"""
        st = st or self.probe(inst)
        if not st.get("ok"):
            return {"ok": False, "error": "连不上" if not st.get("no_bridge") else "没有桥接扩展"}
        if st.get("busy") or st.get("waiting"):
            return {"ok": False, "busy": True}
        base, before = st["base"], self.gpu_used()
        m = self._m(inst)
        if inst.get("kind") == "comfy":
            # 只 unload_models（挪回内存），不带 free_memory：那个会把节点的执行缓存也清掉，下次整条工作流重跑
            code, _ = self._post(f"{base}/free", {"unload_models": True})
            if code != 200:
                return {"ok": False, "error": f"HTTP {code}"}
        else:
            code, data = self._post(f"{base}/wwy_bridge/vram/free", timeout=FREE_TIMEOUT)
            if code != 200 or not isinstance(data, dict):
                return {"ok": False, "error": f"HTTP {code}"}
            if not data.get("ok"):
                return {"ok": False, "busy": bool(data.get("busy")), "error": str(data.get("error") or "")}
        m["dirty"] = False
        # ComfyUI 的 /free 只是打个标记，由它的工作线程去放：等显卡的占用不再往下掉了再往下走
        # （下一个要用显存的得看到空位才行）。放了多少按整张卡少用了多少算
        after, t0 = before, self.clock()
        while before is not None and self.clock() - t0 < FREE_WAIT:
            self.sleep(0.15)
            cur = self.gpu_used()
            if cur is None:
                after = None
                break
            settled = abs(cur - after) < FREE_SETTLE_MB and self.clock() - t0 >= 0.3
            after = cur
            if settled:
                break
        if before is None:
            self.sleep(0.4)          # 没有 nvidia-smi（A 卡等）量不了：给它一点时间放
        freed = None if before is None or after is None else max(0, before - after)
        return {"ok": True, "freed_mb": freed}

    def go(self, inst, st):
        """放行停在出图前的实例"""
        if st.get("base"):
            self._post(f"{st['base']}/wwy_bridge/vram/go")

    # ---------------- 一轮协调 ----------------
    def _caption_state(self):
        cap = None
        try:
            cap = self.caption()
        except Exception:
            pass
        if cap is None:
            return None, False, False
        return cap, bool(getattr(cap, "loaded", None)), bool(cap.busy())

    def tick(self):
        """看一遍所有实例，该让的让。返回这一轮做了什么（测试用）：[("free", iid, freed_mb) / ("caption",) / ("go", iid)]"""
        if not self.enabled():
            return []
        with self.lock:
            insts = list(self.instances() or [])
            alive = {i["id"] for i in insts}
            for k in [k for k in self._mem if k not in alive]:
                self._mem.pop(k, None)
            cap, cap_loaded, cap_busy = self._caption_state()
            if len(insts) + (1 if (cap_loaded or cap_busy) else 0) < 2:
                self.last_states = {}
                return self._unhold(insts)          # 只有一个会占显存的，没什么可让的
            states = {}
            for i in insts:
                # 别的程序占着显存时，才让它在出图前等启动器放行（没人占就不用等，白白慢半拍）
                hold = cap_loaded or any(self.holds(o) for o in insts if o["id"] != i["id"])
                states[i["id"]] = self.probe(i, hold=hold)
                self._m(i)["held"] = bool(hold) and bool(states[i["id"]].get("ok"))
                self._warn_no_bridge(i, states[i["id"]])
            self.last_states = states
            working = [i for i in insts if states[i["id"]].get("busy") or states[i["id"]].get("waiting")]
            done = []
            if working or cap_busy:
                who = "、".join(f"「{i['name']}」" for i in working) or "启动器的反推"
                what = "开始出图" if working else "在反推"
                for i in insts:
                    st = states[i["id"]]
                    if i in working or not st.get("ok") or not self.holds(i):
                        continue
                    r = self.free(i, st)
                    if r.get("ok"):
                        done.append(("free", i["id"], r.get("freed_mb")))
                        if r.get("freed_mb") is None or r["freed_mb"] >= 100:
                            self.log(f"[显存让路] {who}{what}，已让「{i['name']}」把显存让出来{_mb(r.get('freed_mb'))}"
                                     "（模型挪回内存，它下次出图会自动搬回显卡）", i["id"])
                if working and cap_loaded and not cap_busy:
                    try:
                        r = cap.release(f"{who}开始出图，已释放反推模型占的显存")
                        if r.get("ok"):
                            done.append(("caption",))
                    except Exception:
                        pass
            for i in working:
                if states[i["id"]].get("waiting"):
                    self.go(i, states[i["id"]])
                    done.append(("go", i["id"]))
            return done

    def _unhold(self, insts):
        """
        刚才还叫它「出图前等一下」、现在没有别人占显存了（另一个实例停了 / 反推模型自己释放了）：
        告诉它不用等；已经停在那儿等的马上放行。不然它要白等到超时
        """
        done = []
        for i in insts:
            m = self._m(i)
            if not m["held"]:
                continue
            st = self.probe(i, hold=False)
            if st.get("ok"):
                m["held"] = False
                if st.get("waiting"):
                    self.go(i, st)
                    done.append(("go", i["id"]))
        return done

    def _warn_no_bridge(self, inst, st):
        m = self._m(inst)
        if not st.get("no_bridge"):
            m["no_bridge_since"] = None
            return
        if m["no_bridge_since"] is None:
            m["no_bridge_since"] = self.clock()
        if not m["warned"] and self.clock() - m["no_bridge_since"] >= NO_BRIDGE_GRACE:
            m["warned"] = True
            self.log(f"[显存让路] 「{inst['name']}」里没有新版的 WWY 桥接扩展，管不了它的显存："
                     "重启这个实例就会自动换上（扩展被停用了的话要先启用）", inst["id"])

    def claim_for_caption(self, log=None):
        """启动器要反推（加载模型 / 开始反推）之前调：让闲着的实例把显存让出来。返回 {"freed": [...], "busy": [...]}"""
        out = {"freed": [], "busy": []}
        if not self.enabled():
            return out
        say = log or (lambda t: None)
        with self.lock:
            for i in list(self.instances() or []):
                st = self.probe(i)
                self._warn_no_bridge(i, st)
                if not st.get("ok"):
                    continue
                if st.get("busy") or st.get("waiting"):
                    out["busy"].append(i["name"])
                    say(f"「{i['name']}」正在出图，没有动它的显存（两边会挤着用，等它出完再反推会快些）")
                    continue
                if not self.holds(i):
                    continue
                r = self.free(i, st)
                if r.get("ok"):
                    out["freed"].append(i["name"])
                    if r.get("freed_mb") is None or r["freed_mb"] >= 100:
                        say(f"已让「{i['name']}」把显存让出来{_mb(r.get('freed_mb'))}（模型挪回内存，它下次出图会自动搬回显卡）")
                        self.log(f"[显存让路] 启动器要反推，已让「{i['name']}」把显存让出来{_mb(r.get('freed_mb'))}", i["id"])
        return out

    def free_all(self):
        """手动：闲着的全部放掉（实例 + 启动器的反推模型）。返回给界面看的几行字"""
        lines = []
        with self.lock:
            for i in list(self.instances() or []):
                st = self.probe(i)
                if not st.get("ok"):
                    lines.append(f"「{i['name']}」：" + ("没有新版桥接扩展，重启这个实例后才管得了" if st.get("no_bridge")
                                                       else "连不上"))
                    continue
                if st.get("busy") or st.get("waiting"):
                    lines.append(f"「{i['name']}」：正在出图，没动")
                    continue
                r = self.free(i, st)
                if r.get("ok"):
                    lines.append(f"「{i['name']}」：已释放{_mb(r.get('freed_mb')) or '（原本就没占多少）'}")
                else:
                    lines.append(f"「{i['name']}」：没放成（{r.get('error') or '正在出图'}）")
            cap, cap_loaded, cap_busy = self._caption_state()
            if cap_loaded and not cap_busy:
                try:
                    if cap.release("已释放显存").get("ok"):
                        lines.append("启动器的反推模型：已释放")
                except Exception:
                    pass
            elif cap_busy:
                lines.append("启动器的反推模型：正在反推，没动")
        return lines or ["现在没有正在运行的实例，启动器也没有占显存"]

    # ---------------- 后台线程 ----------------
    def start(self):
        self._stop = False       # 先清掉：刚 stop() 过、旧线程还没退出时，让它接着跑就行
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(target=self._loop, name="vram-yield", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop = True

    def _loop(self):
        while not self._stop:
            active = False
            try:
                if self.enabled():
                    self.tick()
                    active = bool(self.last_states)
            except Exception:
                pass
            time.sleep(TICK_ACTIVE if active else TICK_IDLE)


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _mb(mb):
    """（约 5.2 GB）；不知道放了多少、或者几乎没放出什么（量出来的波动）返回空串"""
    if mb is None or mb < FREE_SETTLE_MB:
        return ""
    return f"（约 {mb / 1024:.1f} GB）" if mb >= 1024 else f"（约 {int(mb)} MB）"
