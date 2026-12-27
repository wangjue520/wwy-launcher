"""
WWY 启动器桥接扩展（WebUI / Forge 版，由启动器自动放进 extensions，启动器更新时一起更新）

启动器的图片信息页、输出管理器点「发送到 WebUI」时，把那张图的生成参数（infotext）交给这里；
网页那边（javascript/wwy_launcher_bridge.js）一直挂着一个长轮询，拿到后切到文生图、
把参数放进提示词框、按一下 WebUI 自己的 ↙ 粘贴按钮——跟「图片信息 → 发送到文生图」完全一样，
所以 ADetailer / ControlNet / 高清修复这些插件参数，只要插件支持粘贴就都会套上。

· 不加任何界面、不改任何设置；接口：
    POST /wwy_bridge/send     启动器交参数（网页没打开就先存着，网页一打开自动套用，2 分钟过期）
    GET  /wwy_bridge/poll     网页长轮询取参数
    POST /wwy_bridge/ack      网页回执；GET /wwy_bridge/ack/{id} 启动器查回执
    GET  /wwy_bridge/status   版本、有几个网页在等
    GET  /wwy_bridge/vram     启动器的「显存自动让路」（实验室功能，没开就什么都不做）：在不在出图、占了多少显存
    POST /wwy_bridge/vram/free  闲着时把模型从显卡挪回内存（下次出图自动搬回去）；POST /wwy_bridge/vram/go 放行
  同时开着几个占显存的程序时，开始出图前先停一下（最多几秒），等启动器让别的程序把显存让出来
· 不想要：把文件夹改名成 wwy_launcher_bridge.disabled（启动器不会再放回来），或在扩展页里停用
"""
import asyncio
import gc
import threading
import time

VERSION = 2
PENDING_TTL = 120          # 秒：存着没人取就作废，免得隔天打开网页突然被套上一份旧参数
POLL_WAIT = 25             # 秒：长轮询一次最多挂这么久

_state = {"item": None, "ts": 0.0, "waiting": 0, "last_poll": 0.0}
_acks = {}
_tabs = {}                 # 正在等的网页 → 它最后一次被用到的时间：只给最后用过的那个


def put(item, now=None):
    _state["item"], _state["ts"] = item, (now or time.time())


def take(now=None):
    item, ts = _state["item"], _state["ts"]
    if not item:
        return None
    _state["item"] = None
    if (now or time.time()) - ts > PENDING_TTL:
        return None
    return item


def clients(now=None):
    """现在有几个网页在等（长轮询挂着，或者 3 秒内刚来过）"""
    if _state["waiting"] > 0:
        return _state["waiting"]
    return 1 if (now or time.time()) - _state["last_poll"] < 3 else 0


def store_ack(data):
    cid = str((data or {}).get("id") or "")
    if not cid:
        return
    _acks[cid] = {"ok": bool(data.get("ok")), "text": str(data.get("text") or "")}
    while len(_acks) > 100:
        _acks.pop(next(iter(_acks)))


# ---------------- 显存自动让路（启动器的实验室功能）----------------
# 启动器每隔半秒来问一次状态（/wwy_bridge/vram）；它说「别的程序占着显存」（hold=1）的那几秒里，
# 开始出图前先停下，等它让别人把显存放完、发来放行（/wwy_bridge/vram/go）再继续。
# 不等的话，装模型那一刻显存还被占着，这一轮就只能一部分放内存来回搬。启动器不来问 = 没开这个功能 = 不等。
HOLD_TTL = 3.0             # 启动器说「要等」之后，这么多秒内开始的出图才等（它每半秒来说一次）
HOLD_MAX = 8.0             # 最多等这么久，等不到就照常出图
FREE_WAIT = 6.0            # 释放显存排在 WebUI 的主线程里做，最多等这么久
_vram = {"hold_until": 0.0, "waiting": False, "event": None}


def vram_set_hold(on, now=None):
    _vram["hold_until"] = ((now or time.time()) + HOLD_TTL) if on else 0.0


def vram_go():
    ev = _vram["event"]
    if ev is not None:
        ev.set()


def vram_hold_wait(now=None, max_wait=None):
    """出图的线程里调：需要的话停一下等启动器放行。返回等了多少秒（没等返回 0）"""
    if (now or time.time()) > _vram["hold_until"]:
        return 0.0
    ev = threading.Event()
    _vram["event"], _vram["waiting"] = ev, True
    t0 = time.time()
    try:
        ev.wait(HOLD_MAX if max_wait is None else max_wait)
    finally:
        _vram["waiting"], _vram["event"] = False, None
    return time.time() - t0


def _torch_vram_mb():
    """这个进程的 PyTorch 占了多少显存（MB）；查不到返回 None"""
    try:
        import torch
        if not torch.cuda.is_available():
            return None
        return round(sum(torch.cuda.memory_reserved(i) for i in range(torch.cuda.device_count())) / 1048576)
    except Exception:
        return None


def _busy():
    """在出图 / 放大等（WebUI 自己的任务状态）"""
    try:
        from modules import shared
        return bool(shared.state.job) or int(shared.state.job_count or 0) > 0
    except Exception:
        return False


def _unload_models():
    """把模型从显卡挪回内存。Forge / Forge Neo 有统一的显存管理；原版 A1111 只能把底模送回 CPU"""
    try:
        from backend import memory_management as mm
    except ImportError:
        mm = None
    if mm is not None:
        mm.unload_all_models()
        mm.soft_empty_cache()
    else:
        from modules import devices, sd_models
        model = getattr(sd_models.model_data, "sd_model", None)     # 直接取，别碰 shared.sd_model（会触发加载）
        if model is not None:
            sd_models.send_model_to_cpu(model)
        devices.torch_gc()
    gc.collect()


def vram_free(wait=None):
    """闲着时释放显存。返回 {"ok", "busy", "freed_mb"}。正在出图 / 马上要出图时不动"""
    if _busy() or _vram["waiting"]:
        return {"ok": False, "busy": True}
    before = _torch_vram_mb()
    state = {"cancel": False, "error": None}
    done = threading.Event()

    def work():
        try:
            if not state["cancel"] and not _busy():
                _unload_models()
        except Exception as e:
            state["error"] = f"{type(e).__name__}: {e}"
        finally:
            done.set()

    try:
        from modules_forge import main_thread        # Forge 系：模型的搬动都在这个线程里做，排进去才不会和出图撞上
    except ImportError:
        main_thread = None
    if main_thread is not None:
        tid = main_thread.async_run(work)
        if not done.wait(FREE_WAIT if wait is None else wait):
            state["cancel"] = True                   # 主线程正忙（刚好开始出图了）：轮到它时什么都不做
            return {"ok": False, "busy": True}
        try:
            with main_thread.condition:
                main_thread.finished_tasks.pop(tid, None)
        except Exception:
            pass
    else:
        work()
    if state["error"]:
        return {"ok": False, "error": state["error"]}
    after = _torch_vram_mb()
    freed = None if before is None or after is None else max(0, before - after)
    return {"ok": True, "freed_mb": freed, "vram_mb": after}


def _on_app_started(_demo, app):
    from fastapi import Request

    @app.post("/wwy_bridge/send")
    async def _send(request: Request):
        data = await request.json()
        if not isinstance(data, dict) or not data.get("id") or not str(data.get("infotext") or "").strip():
            return {"ok": False, "error": "格式不对"}
        n = clients()
        put({"id": str(data["id"]), "infotext": str(data["infotext"]),
             "tab": "img2img" if data.get("tab") == "img2img" else "txt2img",
             "title": str(data.get("title") or "")})
        return {"ok": True, "clients": n, "queued": n == 0, "version": VERSION}

    @app.get("/wwy_bridge/poll")
    async def _poll(request: Request):
        me = object()
        try:
            _tabs[me] = float(request.query_params.get("t") or 0)
        except ValueError:
            _tabs[me] = 0.0
        _state["waiting"] += 1
        try:
            t0 = time.time()
            while time.time() - t0 < POLL_WAIT:
                if await request.is_disconnected():
                    return {"ok": True, "item": None}      # 网页关了 / 换到别的标签页了：别把东西取走
                item = take() if max(_tabs, key=_tabs.get) is me else None
                if item:
                    return {"ok": True, "item": item}
                await asyncio.sleep(0.25)
            return {"ok": True, "item": None}
        finally:
            _tabs.pop(me, None)
            _state["waiting"] -= 1
            _state["last_poll"] = time.time()

    @app.post("/wwy_bridge/ack")
    async def _ack(request: Request):
        store_ack(await request.json())
        return {"ok": True}

    @app.get("/wwy_bridge/ack/{cid}")
    async def _get_ack(cid: str):
        return {"ok": True, "ack": _acks.get(cid)}

    @app.get("/wwy_bridge/status")
    async def _status():
        return {"ok": True, "version": VERSION, "clients": clients()}

    @app.get("/wwy_bridge/vram")
    async def _vram_state(hold: str = None):
        if hold is not None:
            vram_set_hold(hold == "1")
        return {"ok": True, "version": VERSION, "busy": _busy() or _vram["waiting"],
                "waiting": _vram["waiting"], "vram_mb": _torch_vram_mb()}

    @app.post("/wwy_bridge/vram/free")
    def _vram_free():          # 不是 async：要等主线程把模型挪完，放到线程池里等，不卡网页
        return vram_free()

    @app.post("/wwy_bridge/vram/go")
    async def _vram_go():
        vram_go()
        return {"ok": True}


try:
    from modules import script_callbacks, scripts
    script_callbacks.on_app_started(_on_app_started)

    class WwyVramHold(scripts.Script):
        """没有界面：只在每次出图最开头（装模型之前）看一眼要不要等启动器放行"""

        def title(self):
            return "WWY 启动器：显存让路"

        def show(self, is_img2img):
            return scripts.AlwaysVisible

        def ui(self, is_img2img):
            return []

        def before_process(self, p, *args):
            try:
                waited = vram_hold_wait()
                if waited >= 0.05:
                    print(f"[WWY启动器] 显存让路：等其它程序让出显存 {waited:.1f} 秒", flush=True)
            except Exception:
                pass
except ImportError:          # 不在 WebUI 里（单测）
    pass
except Exception as e:       # 接口变了：只是发不过来，不影响 WebUI
    print(f"[WWY启动器] 桥接扩展没能注册接口：{e}", flush=True)
