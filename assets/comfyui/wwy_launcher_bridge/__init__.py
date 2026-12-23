"""
WWY 启动器桥接插件（由启动器自动放进 custom_nodes，启动器更新时一起更新）

新版 ComfyUI 网页发现工作流缺节点 / 缺模型时直接拦下、不让运行，后端日志里什么都没有，
启动器的报错诊断就看不到。这个插件的网页部分（web/wwy_bridge.js）在每次加载工作流时
自己检查一遍，结果发到这里，打成一行 [WWY诊断] 日志，启动器读日志接住。

· 不加任何节点；接口：/wwy_bridge/report（网页报检查结果）、/wwy_bridge/command + ack（启动器的诊断
  让网页改当前工作流：绕过 / 静音 / 恢复节点、改节点参数，用户点了「执行修复」才会发）
· 当前工作流另存一份到 user/wwy_bridge/current_workflow.json，给启动器的 AI 诊断读
· /wwy_bridge/load：启动器「发送到 ComfyUI」—— 在网页里新开一个标签页载入工作流；
  网页没打开就先存着，网页一打开（/wwy_bridge/pending）自动载入
· /wwy_bridge/vram（+ /go）：启动器的「显存自动让路」（实验室功能，没开就什么都不做）——
  同时开着几个占显存的程序时，开始运行工作流前先停一下（最多几秒），等启动器让别的程序把显存让出来
· where.py：云端（Linux）启动时把真实的目录 / 端口 / Python 写到 ~/.wwy/comfy，启动器连别的作者的镜像时读它
· relay.py：仙宫云的 SSH 入口不通时，启动器改从 ComfyUI 的网页地址连进来（只在仙宫云容器里启用，照旧要 SSH 密码）
· 不想要：在 ComfyUI-Manager 里停用，或把文件夹改名成 wwy_launcher_bridge.disabled（启动器不会再放回来）
"""
import json
import os

NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}
WEB_DIRECTORY = "./web"
__all__ = ["NODE_CLASS_MAPPINGS", "NODE_DISPLAY_NAME_MAPPINGS", "WEB_DIRECTORY"]

VERSION = 5

# 下拉框里的模型找不到对应目录时，按输入名猜
_INPUT_FOLDERS = {
    "ckpt_name": "checkpoints", "lora_name": "loras", "vae_name": "vae", "unet_name": "diffusion_models",
    "clip_name": "text_encoders", "clip_name1": "text_encoders", "clip_name2": "text_encoders",
    "clip_name3": "text_encoders", "clip_name4": "text_encoders", "control_net_name": "controlnet",
    "style_model_name": "style_models", "clip_vision_name": "clip_vision", "gligen_name": "gligen",
    "hypernetwork_name": "hypernetworks", "model_name": "upscale_models", "photomaker_model_name": "photomaker",
}

_last = {"sig": None}


def _combo_values(node_type, input_name):
    import nodes
    cls = nodes.NODE_CLASS_MAPPINGS.get(node_type)
    if cls is None:
        return None
    spec = cls.INPUT_TYPES()
    for sect in ("required", "optional"):
        item = (spec.get(sect) or {}).get(input_name)
        if not item:
            continue
        if isinstance(item[0], (list, tuple)):
            return list(item[0])
        if item[0] == "COMBO" and len(item) > 1 and isinstance(item[1], dict):
            return list(item[1].get("options") or [])
    return None


def _folder_for(node_type, input_name):
    """这个下拉框列的是哪个模型目录：拿节点的选项列表跟 folder_paths 各目录的文件列表比"""
    import folder_paths
    try:
        values = _combo_values(node_type, input_name)
    except Exception:
        values = None
    guess = _INPUT_FOLDERS.get(input_name)
    if values:
        want = set(values)
        best, best_score = None, 0.0
        for name in list(folder_paths.folder_names_and_paths):
            try:
                have = set(folder_paths.get_filename_list(name))
            except Exception:
                continue
            if not have:
                continue
            score = len(want & have) / len(want | have)
            if score > best_score or (score == best_score and name == guess):
                best, best_score = name, score
        if best and best_score >= 0.6:
            return best
    return guess


def _folder_dirs(folder):
    import folder_paths
    try:
        return [p for p in folder_paths.get_folder_paths(folder) if p]
    except Exception:
        return []


def _save_workflow(data):
    try:
        import folder_paths
        d = os.path.join(folder_paths.get_user_directory(), "wwy_bridge")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "current_workflow.json"), "w", encoding="utf-8") as f:
            json.dump({"name": data.get("workflow_name") or "", "workflow": data.get("workflow")}, f,
                      ensure_ascii=False, indent=1)
    except Exception:
        pass


def handle_report(data):
    """网页发来的检查结果 → 需要时打一行日志。返回打出来的那行（没打返回 None）"""
    nodes_missing = sorted({str(n.get("type") if isinstance(n, dict) else n) for n in data.get("missing_nodes") or []})
    nodes_info = {}
    for n in data.get("missing_nodes") or []:
        if isinstance(n, dict) and n.get("cnr_id"):
            nodes_info[str(n.get("type"))] = str(n["cnr_id"])
    models = []
    for m in data.get("missing_models") or []:
        name = str(m.get("name") or "")
        if not name:
            continue
        folder = m.get("directory") or _folder_for(str(m.get("node_type") or ""), str(m.get("input") or ""))
        models.append({"name": name, "node_type": m.get("node_type"), "node_title": m.get("node_title"),
                       "input": m.get("input"), "folder": folder, "dirs": _folder_dirs(folder) if folder else [],
                       "url": m.get("url") or ""})
    _save_workflow(data)
    report = {"wf": str(data.get("workflow_name") or ""), "nodes": nodes_missing, "cnr": nodes_info,
              "models": models}
    sig = json.dumps([nodes_missing, sorted(m["name"] for m in models)], ensure_ascii=False)
    first = _last["sig"] is None
    if sig == _last["sig"] or (first and not nodes_missing and not models):
        _last["sig"] = sig
        return None
    _last["sig"] = sig
    if nodes_missing or models:
        parts = ([f"{len(nodes_missing)} 个节点"] if nodes_missing else []) + \
                ([f"{len(models)} 个模型"] if models else [])
        head = f"工作流「{report['wf']}」缺 {'、'.join(parts)}，运行会被网页拦下或在那个节点报错（启动器的「诊断」里能一键处理）"
    else:
        head = f"工作流「{report['wf']}」检查通过"
    line = f"[WWY诊断] {head} {json.dumps(report, ensure_ascii=False)}"
    print(line, flush=True)
    return line


# 启动器下给网页的修改指令（绕过 / 静音 / 恢复节点、改节点参数）的回执：指令号 -> 网页回的结果
_acks = {}


def store_ack(data):
    """多个网页标签页都会回执：先到的成功结果为准"""
    cid = str(data.get("id") or "")
    if not cid:
        return
    old = _acks.get(cid)
    if old and old.get("ok"):
        return
    _acks[cid] = {k: data.get(k) for k in ("ok", "text", "prev")}
    # 「发送到 ComfyUI」载入后网页查出的缺失节点（旧版网页脚本没有这两项）
    _acks[cid].update({k: data[k] for k in ("missing_nodes", "muted_missing") if k in data})
    while len(_acks) > 200:
        _acks.pop(next(iter(_acks)))


# 「发送到 ComfyUI」：网页没打开时先存在这里，网页打开后来取（只存最新的一个，2 分钟过期）
_pending = {"item": None, "ts": 0.0}
PENDING_TTL = 120


def put_pending(item, now=None):
    import time
    _pending["item"], _pending["ts"] = item, (now or time.time())


def take_pending(now=None):
    import time
    item, ts = _pending["item"], _pending["ts"]
    _pending["item"] = None
    if item and (now or time.time()) - ts <= PENDING_TTL:
        return item
    return None


# ---------------- 显存自动让路（启动器的实验室功能）----------------
# 启动器每隔半秒来问一次状态（/wwy_bridge/vram）；它说「别的程序占着显存」（hold=1）的那几秒里，
# 开始运行工作流前先停下，等它让别人把显存放完、发来放行（/wwy_bridge/vram/go）再继续。
# 不等的话，装模型那一刻显存还被占着，这一轮就只能用低显存模式跑。启动器不来问 = 没开这个功能 = 不等。
HOLD_TTL = 3.0             # 启动器说「要等」之后，这么多秒内开始的运行才等（它每半秒来说一次）
HOLD_MAX = 8.0             # 最多等这么久，等不到就照常运行
_vram = {"hold_until": 0.0, "waiting": False, "event": None}


def vram_set_hold(on, now=None):
    import time
    _vram["hold_until"] = ((now or time.time()) + HOLD_TTL) if on else 0.0


def vram_go():
    ev = _vram["event"]
    if ev is not None:
        ev.set()


def vram_hold_wait(now=None, max_wait=None):
    """运行工作流的线程里调：需要的话停一下等启动器放行。返回等了多少秒（没等返回 0）"""
    import threading
    import time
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


def _vram_mb():
    """这个进程占了多少显存（MB）；查不到返回 None。
    新版 ComfyUI 的动态显存（comfy-aimdo）不走 PyTorch 的分配器，只看 torch 的数字会是几百 MB，要把两边加起来"""
    try:
        import torch
        if not torch.cuda.is_available():
            return None
        used = sum(torch.cuda.memory_reserved(i) for i in range(torch.cuda.device_count()))
    except Exception:
        return None
    try:
        import comfy_aimdo.control
        used += int(comfy_aimdo.control.get_total_vram_usage() or 0)
    except Exception:
        pass
    return round(used / 1048576)


def _patch_executor():
    """在「开始执行一个工作流」的入口前面加一步等待。那是 ComfyUI 的工作线程，停在这里不影响网页"""
    import execution
    cls = execution.PromptExecutor
    orig = cls.execute
    if getattr(orig, "_wwy_vram", False):
        return

    def execute(self, *args, **kwargs):
        try:
            waited = vram_hold_wait()
            if waited >= 0.05:
                print(f"[WWY启动器] 显存让路：等其它程序让出显存 {waited:.1f} 秒", flush=True)
        except Exception:
            pass
        return orig(self, *args, **kwargs)

    execute._wwy_vram = True
    cls.execute = execute


try:
    from aiohttp import web
    from server import PromptServer

    @PromptServer.instance.routes.post("/wwy_bridge/report")
    async def _report(request):
        try:
            data = await request.json()
            handle_report(data if isinstance(data, dict) else {})
        except Exception as e:
            print(f"[WWY诊断] 桥接插件处理检查结果出错：{e}", flush=True)
        return web.json_response({"ok": True, "version": VERSION})

    @PromptServer.instance.routes.post("/wwy_bridge/command")
    async def _command(request):
        """启动器 → 网页：改当前工作流。网页改完从 /wwy_bridge/ack 回执"""
        data = await request.json()
        if not isinstance(data, dict) or not data.get("id"):
            return web.json_response({"ok": False, "error": "指令格式不对"}, status=400)
        clients = len(getattr(PromptServer.instance, "sockets", {}) or {})
        if clients:
            await PromptServer.instance.send("wwy_bridge_command", data)
        return web.json_response({"ok": True, "clients": clients, "version": VERSION})

    @PromptServer.instance.routes.post("/wwy_bridge/load")
    async def _load(request):
        """启动器 → 网页：载入一个工作流（UI 格式 workflow 或 API 格式 api）。
        只发给最近连上的那个标签页（开了好几个标签页时不会每个都弹一份）；一个都没有就先存着"""
        data = await request.json()
        if not isinstance(data, dict) or not data.get("id") or not (data.get("workflow") or data.get("api")):
            return web.json_response({"ok": False, "error": "格式不对"}, status=400)
        sockets = getattr(PromptServer.instance, "sockets", {}) or {}
        sids = list(sockets.keys())
        if sids:
            await PromptServer.instance.send("wwy_bridge_load", data, sids[-1])
            return web.json_response({"ok": True, "clients": len(sids), "queued": False, "version": VERSION})
        put_pending(data)
        return web.json_response({"ok": True, "clients": 0, "queued": True, "version": VERSION})

    @PromptServer.instance.routes.get("/wwy_bridge/pending")
    async def _get_pending(request):
        return web.json_response({"ok": True, "item": take_pending()})

    @PromptServer.instance.routes.post("/wwy_bridge/ack")
    async def _ack(request):
        data = await request.json()
        if isinstance(data, dict):
            store_ack(data)
        return web.json_response({"ok": True})

    @PromptServer.instance.routes.get("/wwy_bridge/ack/{cid}")
    async def _get_ack(request):
        return web.json_response({"ok": True, "ack": _acks.get(request.match_info["cid"])})

    @PromptServer.instance.routes.get("/wwy_bridge/vram")
    async def _vram_state(request):
        hold = request.query.get("hold")
        if hold is not None:
            vram_set_hold(hold == "1")
        try:
            busy = PromptServer.instance.prompt_queue.get_tasks_remaining() > 0
        except Exception:
            busy = False
        return web.json_response({"ok": True, "version": VERSION, "busy": busy or _vram["waiting"],
                                  "waiting": _vram["waiting"], "vram_mb": _vram_mb()})

    @PromptServer.instance.routes.post("/wwy_bridge/vram/go")
    async def _vram_go(request):
        vram_go()
        return web.json_response({"ok": True})

    try:
        _patch_executor()
    except Exception as e:   # ComfyUI 改了内部结构：只是少了「出图前等一下」，别的不受影响
        print(f"[WWY启动器] 显存让路：没能挂上出图前的等待（{e}），其余功能照常", flush=True)
except ImportError:         # 不在 ComfyUI 里（单测）
    pass
except Exception as e:      # 接口变了：网页那边发不出来而已，不影响 ComfyUI
    print(f"[WWY诊断] 桥接插件没能注册接口：{e}", flush=True)


try:
    from . import where as _where
    _where.start()
except Exception as _e:
    print("[WWY桥接] 目录信息没有启用：%s" % _e)
try:
    from . import relay as _relay
    _relay.start(VERSION)
except Exception as _e:
    print("[WWY桥接] 网页通道没有启用：%s" % _e)
