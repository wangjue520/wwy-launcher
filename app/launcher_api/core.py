# -*- coding: utf-8 -*-
"""
LauncherApi 本体：事件推送、配置读写、系统对话框、拖放、一键启动。
"""
import collections
import json
import os
import queue
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import webbrowser
from datetime import datetime

import config_manager as cm
import updater
import comfy_nodes
import comfy_bridge
from activity_log import ActivityLog
from process_manager import InstanceRunner

from launcher_api import instances as api_instances
from launcher_api import library as api_library
from launcher_api import trainer as api_trainer
from launcher_api import perf as api_perf
from launcher_api import diag as api_diag
from launcher_api import link as api_link
from launcher_api import labs as api_labs
from launcher_api import torchup as api_torchup
from launcher_api.common import APP_DIR, DEPLOY_BRANCH_OPTIONS, _preview_reset_dir, SETTINGS_BRANCH_OPTIONS


class LauncherApi:
    def __init__(self):
        self._window = None
        self.cfg = cm.load_config()
        try:
            import proxy_manager as pm
            pm.apply(self.cfg)      # 越早越好：后面的联网和子进程都从 os.environ 派生
        except Exception:
            pass
        try:
            import net_guard
            net_guard.install()     # 代理（梯子）端口失效时自动换路，见 net_guard 开头的说明
        except Exception:
            pass
        self._installs_cache = None
        self._ask_seq = 0
        self._asks = {}            # ask_id -> {"event": Event, "value": ...}
        self._threads_lock = threading.Lock()

        # 事件推送队列：_emit 只入队，由专门的 sender 线程串行 evaluate_js。
        # 以前是每个 worker 线程 emit 时同步阻塞到渲染进程完成 JS——
        # 日志一多渲染侧积压，背压直接拖慢 pip/git 子进程，UI 还持续
        # 高负载假死。队列满时只允许丢最旧的日志事件，state/ask 等
        # 控制事件宁可阻塞也绝不丢。
        self._emit_q = queue.Queue(maxsize=5000)
        self._emit_sender = None
        self._emit_sender_lock = threading.Lock()
        self._prog_lock = threading.Lock()   # 下载进度限流，见 _progress_hold
        self._prog_last = {}
        self._prog_pending = {}
        self._activity = ActivityLog(
            os.path.join(APP_DIR, "launcher_data", "detailed.log"),
            listener=lambda entry: self._queue_event(
                {"scope": "activity", "type": "entry", "entry": entry}))
        self._activity.add("启动器", "详细日志已启动")

        # 一键启动：每个实例一个 InstanceRunner（process_manager.py）
        self._runners = {}
        self._runners_lock = threading.Lock()
        # 改实例配置（顶层投影 ⇄ 实例）的几处要串行：pywebview 每个 JS 调用各占一个
        # 线程，「一键启动」页换根目录时 update_config 和 instance_update 会同时到，
        # 两边的 absorb_active 交错就会把旧分支盖回去（ComfyUI 实例被记成 Forge Neo）
        self._cfg_lock = threading.RLock()
        self._open_lock = threading.Lock()
        self._last_open_url = None
        self._last_open_url_ts = 0.0

        # 部署
        self._deploy_thread = None
        self._deploy_cancel = threading.Event()
        self._deploy_proc = None
        self._deploy_running = False
        self._deploy_pack = None   # 按整合包部署时的配方（pack_manager.start 放进来，部署结束清掉）
        self._pack_busy = False    # 正在制作整合包
        self._pack_cancel = False
        # 正在部署什么（界面上显示「正在部署 Forge Neo H3」用）：action / label / target
        self._deploy_info = {}
        # 双击「开始部署」会在前端连发两次请求，检查和置位必须原子，
        # 否则两个部署线程并发跑，日志/配置互相踩
        self._deploy_lock = threading.Lock()
        self._deploy_cfg = dict(self.cfg)

        # 启动器自更新
        self._update_running = False
        self._detaching = False              # 正在「留着实例重启启动器」：关窗口时不拦、不杀实例
        self._frontend_seen = threading.Event()   # 界面第一次来取状态之后 set（接回的实例等它再回放日志）
        self._update_lock = threading.Lock()

        # 模型下载页（Civitai / liblib 共用一套界面）
        self._civitai_version_info = None
        self._civitai_download_cancel = False
        self._download_source = "civitai"   # 最近一次「获取信息」的来源：civitai / liblib
        self._liblib_download_info = None
        # H3 视频模型一键下载
        self._h3_thread = None
        self._h3_cancel = False
        # 常用模型一键下载（模型目录）
        self._mc_thread = None
        self._mc_cancel = False
        self._mc_active = None          # 正在下载的 {model, version}，界面切回来时接着显示进度

        # 模型管理
        self._models_categories = []
        self._hash_thread = None
        self._batch_thread = None
        self._batch_cancel = False
        self._import_thread = None      # 拖拽上传
        self._import_cancel = False
        self._dnd_state = None          # pywebview 的拖放路径池，由 webview_main 注入

        # 插件管理
        self._ext_thread = None
        self._ext_cancel = False
        self._ext_proc = None
        self._ext_updates = {}      # 插件目录 -> 最近一次检查更新的结果

        # WebUI / ComfyUI 本体版本管理
        self._ver_thread = None
        self._ver_job = False       # 有切换 / 接管 / 换仓库任务在跑
        self._ver_cancel = False
        self._ver_proc = None
        self._ver_checks = {}       # 源码目录 -> 最近一次检查更新的结果

        # WD14
        self._wd14_model_dir = None
        self._wd14_load_thread = None
        self._wd14_load_cancel = False
        self._wd14_tag_thread = None
        self._wd14_tag_cancel = False
        self._wd14_proc = None
        self._caption = None             # 自然语言反推（vlm_caption_service.CaptionService，用到时才建）
        self._vram_co = None             # 显存自动让路的协调器（vram_yield.Coordinator，用到时才建）

        # 图片信息
        self._meta_current = None        # 最近一次解析结果（展示层结构）
        self._meta_meta = None           # 最近一次解析结果（可编辑的 ImageMetadata）
        self._meta_path = ""             # 当前图片路径
        self._meta_batch = []            # 批量列表里的全部图片路径
        self._preview_seq = 0            # 预览文件名序号（换名才能绕开浏览器缓存）
        _preview_reset_dir()
        self._meta_refs = []
        self._meta_lookup_result = {}    # idx -> {"ok":...}
        self._meta_name_searches = {}    # idx -> [candidates]
        self._meta_local = {}            # idx -> 本地已有的文件路径
        self._meta_dl_thread = None
        self._meta_dl_cancel = False
        self._meta_dl_lock = threading.Lock()

        # 性能监控：前端就绪后调 perf_start() 才起采样线程（daemon，随进程退出）
        self._perf_thread = None
        self._perf_stop = threading.Event()
        self._perf_lock = threading.Lock()
        self._perf_hist = collections.deque(maxlen=api_perf.PERF_HISTORY)

        # 报错诊断（diagnose.py / diagnose_llm.py）
        self._diag_lock = threading.Lock()
        self._diag_timers = {}       # iid -> 待执行的日志扫描
        self._diag_seen = {}         # iid -> 本轮启动已经提示过的问题
        self._diag_applied = {}      # 自动执行过的修复（同一个只自动做一次）
        self._diag_by_key = {}       # 问题 key -> 自动执行过的修复动作
        self._diag_undo = {}         # 撤销记录
        self._diag_last_auto = {}    # 启动器自动诊断的去重
        self._diag_jobs = {}         # AI 诊断任务 -> 取消标记
        self._diag_seq = 0
        self._diag_dl = set()        # 诊断正在下载的模型（目标路径）
        self._diag_tk = {}           # AI 接管中的实例 -> 任务号

    # ---------------------------------------------------------- 基础设施 ----

    def _set_window(self, window):
        self._window = window

    def _emit(self, scope, type_, **data):
        """推送事件给前端：只放进发送队列，由 sender 线程统一 evaluate_js。
        worker 线程从此不会因渲染进程阻塞而产生背压。"""
        if "downloaded" in data and "total" in data:
            if self._progress_hold(scope, type_, data):
                return
        elif self._prog_pending:
            self._progress_flush(scope)      # 同一页面的「完成 / 出错」之前，先把压着的最后一条进度发掉
        self._emit_now(scope, type_, data)

    # 下载进度（带 downloaded / total 的事件）限流间隔。下载每 256KB 回调一次，网速快时一秒
    # 几百次，每次都要到界面线程上跑一段 JS，窗口会卡到点不动。同一路进度最多这么久发一条，
    # 中间被压下的只留最新一条，没有新进度时由 sender 线程补发（进度条不会停在旧数字上）
    PROGRESS_GAP = 0.2

    def _progress_hold(self, scope, type_, data):
        """返回 True = 这条先压着（只留最新）；False = 现在就发"""
        key = (scope, type_, data.get("idx"), data.get("id"), data.get("iid"))
        now = time.monotonic()
        try:
            finished = bool(data["total"]) and data["downloaded"] >= data["total"]
        except TypeError:
            finished = False
        with self._prog_lock:
            if finished or now - self._prog_last.get(key, 0.0) >= self.PROGRESS_GAP:
                self._prog_last[key] = now
                self._prog_pending.pop(key, None)
                return False
            self._prog_pending[key] = (scope, type_, data)
            return True

    def _progress_flush(self, scope=None, direct=False):
        """补发被压下的进度：给了 scope 就立刻发这个页面的；没给就只发已经到时间的"""
        now = time.monotonic()
        with self._prog_lock:
            if not self._prog_pending:
                return
            keys = [k for k in self._prog_pending
                    if (k[0] == scope if scope is not None
                        else now - self._prog_last.get(k, 0.0) >= self.PROGRESS_GAP)]
            todo = [self._prog_pending.pop(k) for k in keys]
            for k in keys:
                self._prog_last[k] = now
        for sc, tp, data in todo:
            self._emit_now(sc, tp, data, direct=direct)

    def _emit_now(self, scope, type_, data, direct=False):
        if scope != "diag":
            try:
                api_diag._diag_hook(self, scope, type_, data)   # 日志抄一份给报错诊断
            except Exception:
                pass
        evt = {"scope": scope, "type": type_, **data}
        host = getattr(self, "_link_host", None)
        if host is not None and scope != "link":   # 联动：远程启动器的界面也要收到主机的事件
            host.publish(dict(evt))
        try:
            self._record_activity_event(scope, type_, data)
        except Exception:
            pass
        if direct:
            self._send_event(evt)    # sender 线程自己补发：不能往自己消费的队列里阻塞着塞
        else:
            self._queue_event(evt)

    def _record_activity_event(self, scope, type_, data):
        """把关键后台事件抄进详细日志；高频进度只保留阶段，不刷爆日志窗口。"""
        quiet = {
            "progress", "sample", "dl_progress", "dl_overall", "update_progress",
            "lookup_progress", "import_progress", "organize_progress", "batch_progress",
            "scan_progress", "export_progress", "transfer", "ai_step", "takeover_step",
        }
        if scope == "activity" or type_ in quiet:
            return
        text = str(data.get("text") or data.get("error") or data.get("name")
                   or data.get("path") or "").strip()
        if type_ == "log" and scope == "launch":
            # WebUI / ComfyUI 自己的输出已经在「运行日志」里，装依赖时一秒几百行，全抄进来
            # 会把点击记录淹掉、还要多发一倍事件。只留启动器自己的话和报错
            text = "\n".join(ln for ln in text.splitlines() if api_diag._ACTIVITY_LAUNCH_KEEP.search(ln)).strip()
        if type_ == "log":
            message = text
        else:
            detail = f"：{text}" if text else ""
            message = f"事件 {type_}{detail}"
        if not message:
            return
        failed = data.get("ok") is False or bool(data.get("error")) or type_ == "error"
        self._activity.add(scope, message, "ERROR" if failed else "INFO")

    def activity_entries(self, after=0, limit=1000):
        return {"ok": True, "entries": self._activity.entries(after, limit),
                "path": self._activity.path}

    def activity_clear(self):
        self._activity.clear()
        self._queue_event({"scope": "activity", "type": "cleared"})
        return {"ok": True}

    def activity_open(self):
        return self.reveal_in_explorer(self._activity.path)

    def log_frontend(self, category, message):
        category = str(category or "界面")[:60]
        text = str(message or "")[:6000].strip()
        if text:
            level = "ERROR" if "错误" in category or "error" in category.lower() else "INFO"
            self._activity.add(category, text, level)
        return {"ok": True}

    @staticmethod
    def _droppable_event(evt):
        # 详细日志已完整写盘，实时窗口的事件可以丢；稍后打开设置页会按序号补齐。
        return (evt.get("type") == "log"
                or (evt.get("scope") == "activity" and evt.get("type") == "entry"))

    def _queue_event(self, evt):
        if not self._window:
            return
        self._ensure_emit_sender()
        if not self._droppable_event(evt):
            # state/ask/progress 等控制事件不允许丢，队列满了就阻塞等 sender 消化
            self._emit_q.put(evt)
            return
        # 日志事件量大、丢了也不影响流程：队列满时丢掉最旧的一条日志
        try:
            self._emit_q.put_nowait(evt)
        except queue.Full:
            self._drop_oldest_log()
            try:
                self._emit_q.put_nowait(evt)
            except queue.Full:
                pass  # 极端情况下连最旧日志都腾不出位置，只好丢这条新的

    def _drop_oldest_log(self):
        """队列已满时腾位置：移除最旧的可丢弃日志，不碰 state/ask 等控制事件。"""
        kept = []
        dropped = False
        try:
            while True:
                evt = self._emit_q.get_nowait()
                if not dropped and self._droppable_event(evt):
                    dropped = True
                    continue
                kept.append(evt)
        except queue.Empty:
            pass
        # 回填时非日志事件（ask/state/done 等）排前面：ask 事件丢了，
        # 等待回答的线程会永远卡住；日志丢几条只是显示缺几行
        kept.sort(key=lambda e: self._droppable_event(e))
        for evt in kept:
            try:
                self._emit_q.put_nowait(evt)
            except queue.Full:
                break  # sender 消费得慢，保住排前面的，剩下的丢弃

    def _ensure_emit_sender(self):
        if self._emit_sender is not None:
            return
        with self._emit_sender_lock:
            if self._emit_sender is not None:
                return
            t = threading.Thread(target=self._emit_sender_loop,
                                 daemon=True, name="emit-sender")
            t.start()
            self._emit_sender = t

    def _emit_sender_loop(self):
        """唯一给前端发事件的线程：相邻日志合并成一批再发，降低 evaluate_js
        频率（前端日志追加是 O(n²)，发送太密会把渲染进程拖垮）。"""
        pending = []  # 合并时取出但不属于本批的事件，按原顺序补发
        while True:
            if pending:
                evt = pending.pop(0)
            else:
                try:
                    evt = self._emit_q.get(timeout=0.25)
                except queue.Empty:
                    try:    # 一阵子没有新事件：把限流压下的最后一条进度补发出去
                        self._progress_flush(direct=True)
                    except Exception:
                        pass
                    continue
            if evt is None:
                break
            try:
                if evt.get("scope") == "activity" and evt.get("type") == "entry":
                    entries = [evt["entry"]]
                    while True:
                        try:
                            nxt = self._emit_q.get(timeout=0.05)
                        except queue.Empty:
                            break
                        if nxt is None:
                            pending.append(None)
                            break
                        if nxt.get("scope") == "activity" and nxt.get("type") == "entry":
                            entries.append(nxt["entry"])
                        else:
                            pending.append(nxt)
                            break
                    evt = {"scope": "activity", "type": "entries", "entries": entries}
                elif evt.get("type") == "log":
                    scope = evt.get("scope")
                    text = evt.get("text") or ""
                    while True:
                        try:
                            nxt = self._emit_q.get(timeout=0.05)
                        except queue.Empty:
                            break
                        if nxt is None:
                            pending.append(None)
                            break
                        if (nxt.get("type") == "log" and nxt.get("scope") == scope
                                and nxt.get("_remote") == evt.get("_remote")):
                            piece = nxt.get("text") or ""
                            # 前端对每条事件之间自行补换行；合并后缺换行要补上，
                            # 否则两条日志会粘成一行
                            if text and not text.endswith("\n") and not piece.startswith("\n"):
                                text += "\n"
                            text += piece
                        else:
                            pending.append(nxt)
                            break
                    evt = {**evt, "text": text}
                self._send_event(evt)
            except Exception:
                pass  # 单条发送失败（窗口在销毁等）不影响后续事件

    def _send_event(self, evt):
        window = self._window
        if not window:
            return
        if not api_link._link_should_show(self, evt):
            return
        evt.pop("_remote", None)
        t0 = time.monotonic()
        try:
            payload = json.dumps(evt, ensure_ascii=False)
            window.evaluate_js(f"window.App && window.App.onEvent({payload})")
        except Exception:
            pass
        cost = time.monotonic() - t0
        if cost >= 2.0 and evt.get("scope") != "activity":
            # 界面线程这么久才处理完一条事件 = 这段时间窗口是卡住的；记下来，事后能对上时间
            try:
                self._activity.add("界面卡顿", f"界面 {cost:.1f} 秒没有响应"
                                   f"（当时在处理 {evt.get('scope')}/{evt.get('type')}）", "WARN")
            except Exception:
                pass

    def _ask(self, scope, title, body, buttons, cancel_event=None):
        """给前端弹一个选择框，阻塞当前工作线程直到用户点了某个按钮。
        cancel_event 被 set（如用户点了取消部署）时返回 None，调用方按
        用户取消处理——否则弹窗期间取消会让工作线程永久挂死。"""
        self._ask_seq += 1
        ask_id = f"ask_{self._ask_seq}"
        ev = threading.Event()
        self._asks[ask_id] = {"event": ev, "value": None}
        self._emit(scope, "ask", ask_id=ask_id, title=title, body=body, buttons=buttons)
        while not ev.wait(0.5):
            if cancel_event is not None and cancel_event.is_set():
                self._asks.pop(ask_id, None)
                return None
        return self._asks.pop(ask_id, {}).get("value")

    def answer(self, ask_id, value):
        a = self._asks.get(ask_id)
        if a:
            a["value"] = value
            a["event"].set()
        return {"ok": True}

    def handle_dropped_paths(self, paths):
        """由入口处的 DOM drop 事件调用：把拖入文件的完整路径推给前端处理"""
        paths = [p for p in (paths or []) if isinstance(p, str) and p.strip()]
        self._drop_debug_write("PY", f"handle_dropped_paths(旧通道) paths={paths}")
        if paths:
            self._emit("app", "dropped", paths=paths)
        return {"ok": True}

    # ---- 临时诊断（定位拖放问题用，定位完删掉）----
    def _drop_debug_write(self, who, msg):
        try:
            os.makedirs(os.path.join(APP_DIR, "launcher_data"), exist_ok=True)
            with open(os.path.join(APP_DIR, "launcher_data", "drop_debug.log"),
                      "a", encoding="utf-8") as f:
                f.write(f"[{datetime.now().strftime('%H:%M:%S.%f')[:-3]}] {who}: {msg}\n")
        except OSError:
            pass

    def drop_debug(self, msg):
        self._drop_debug_write("JS", msg)
        return {"ok": True}

    def drop_files(self, names):
        """前端拖放拿完整路径（web/js/core.js bindFileDrop）。

        放下文件时前端先 postMessageWithAdditionalObjects("FilesDropped", files)，
        pywebview 原生侧把 (文件名, 完整路径) 存进 _dnd_state["paths"]；WebView2
        的消息是按发出顺序处理的，这个调用到达时路径一定已经存好。这里按文件名
        匹配取出（取过的从池里删掉，免得下次拖同名文件拿错）。
        _dnd_state 不可用（pywebview 内部结构变了）时返回 legacy=True，前端改等
        webview_main 里旧 DOM 事件通道推过来的 app/dropped。"""
        st = self._dnd_state
        pool = st.get("paths") if isinstance(st, dict) else None
        self._drop_debug_write("PY", f"drop_files({names}) pool={pool if pool else type(st).__name__}")
        if not isinstance(st, dict) or not isinstance(pool, list):
            return {"ok": False, "legacy": True}
        pool = st["paths"]
        paths = []
        for name in names or []:
            hit = None
            for i, item in enumerate(pool):
                if urllib.parse.unquote(str(item[0])) == name:
                    hit = i
                    break
            if hit is None:
                continue
            full = urllib.parse.unquote(str(pool.pop(hit)[1]))
            if full and full not in paths:
                paths.append(full)
        del pool[32:]   # 没匹配上的残留（拖了又取消等）别无限攒
        if paths:
            return {"ok": True, "paths": paths}
        return {"ok": False, "error": "原生侧没有记下这些文件的路径"}

    def _spawn(self, target, name="worker"):
        t = threading.Thread(target=self._guarded, args=(target,), daemon=True, name=name)
        t.start()
        return t

    def _guarded(self, fn):
        """工作线程的兜底：任何没接住的异常都推到日志里，不让线程静悄悄死掉"""
        try:
            fn()
        except Exception:
            self._emit("app", "error", text="内部错误:\n" + traceback.format_exc()[-1500:])

    # ---------------------------------------------------------- 配置 ----

    def get_state(self):
        self._frontend_seen.set()
        # 第一次拿状态 = 前端已就绪：根目录为空/失效（新用户、换了电脑）就在后台找一下本机的安装
        if not getattr(self, "_auto_pick_started", False):
            self._auto_pick_started = True
            api_link._link_init(self)      # 开着联动的话主机服务跟着启动
            api_labs._vram_autostart(self)  # 实验室的「显存自动让路」开着的话，后台协调线程跟着启动
            api_labs._cloud_autostart(self)  # 实验室的「仙宫云」开着但组件缺了（换了环境）就补装
            self._spawn(lambda: api_instances._auto_pick_install(self), name="auto-pick-install")
            self._spawn(lambda: api_instances._ensure_shortcuts(self), name="shortcuts")
        # 每次打开 / 刷新页面都按目录重新认一遍各实例的类型，记录错了就在这里纠正，
        # 后面返回给前端的 config / 实例列表就已经是对的
        self._reconcile_kinds()
        api_diag._ai_sync(self)   # LoRA 训练器里改过报错诊断的 AI 设置：刷新页面就能看到
        local_ver = updater.get_local_info(self.cfg)
        deploy_branches = [{"label": l, "key": k} for l, k in DEPLOY_BRANCH_OPTIONS]
        # 当前活动实例是 ComfyUI 时把 ComfyUI 排到第一位（Forge 用户顺序不变）：
        # 纯 ComfyUI 用户打开部署页，默认选中的就该是 ComfyUI 而不是 Forge Neo。
        # 常量本身不改——部署页初始化（web/js/deploy.js）按这份列表生成下拉框。
        if self.cfg.get("webui_branch") == "comfyui":
            deploy_branches.sort(key=lambda b: b["key"] != "comfyui")
        return {
            "ok": True,
            "config": self.cfg,
            "cmd_args": cm.shown_args(self.cfg),
            "is_windows": os.name == "nt",
            "launch": self.launch_status(),
            "instances": api_instances._instances_payload(self),
            "hidden_pages": self.cfg.get("hidden_pages") or [],
            # changes：本地 changelog.json 最新一条，检查更新还没回来（或没网）时卡片上先显示当前版本的更新内容
            "launcher": {"version": local_ver["version"], "commit": local_ver["commit"],
                         "changes": updater.local_changelog()[:1]},
            "mirror_status": self._mirror_status_text(),
            "settings_schema": self._settings_schema(),
            "deploy_branches": deploy_branches,
            "settings_branches": [{"label": l, "key": k} for l, k in SETTINGS_BRANCH_OPTIONS],
            "new_machine": bool(self.cfg.get("_new_machine")),
        }

    def update_config(self, changes):
        fixed = []
        if isinstance(changes, dict):
            with self._cfg_lock:
                if "ui_language" in changes:   # 用户在设置里选的语言：记下来源，以后不再按系统自动改
                    changes = dict(changes)
                    if not cm.set_ui_language(self.cfg, changes.pop("ui_language")):
                        pass                   # 不认识的语言值：忽略
                self.cfg.update(changes)
                # 换了根目录（一键启动页的输入框走的就是这里）→ 按新目录重新认定当前实例类型
                if "webui_root" in changes:
                    fixed = cm.reconcile_all_kinds(self.cfg, only={self.cfg.get("active_instance")})
                try:
                    cm.save_config(self.cfg)
                except OSError:
                    pass
            if fixed:
                self._emit("instances", "changed")
        return {"ok": True, "cmd_args": cm.shown_args(self.cfg),
                "kind_fixed": bool(fixed)}

    def _reconcile_kinds(self, only=None):
        """
        按目录重新检测实例类型（ComfyUI / Forge），纠正记录错的实例并保存。
        only = 只检查这些实例 id；None = 全部。返回被纠正的实例 id 列表。
        刷新页面（get_state）、实例列表刷新、扩展页、启动前、高级选项改分支时都会调。
        """
        with self._cfg_lock:
            fixed = cm.reconcile_all_kinds(self.cfg, only=only)
            if fixed:
                try:
                    cm.save_config(self.cfg)
                except OSError:
                    pass
        return fixed

    def get_cmd_args(self):
        return {"ok": True, "cmd_args": cm.shown_args(self.cfg)}

    def _settings_schema(self):
        def opts(table):
            return [{"label": l, "key": k} for l, k, _a in table]
        return {
            "vram_legacy": opts(cm.VRAM_MODE_OPTIONS_LEGACY),
            "vram_neo2": opts(cm.VRAM_MODE_OPTIONS_NEO2),
            "vram_comfy": opts(cm.VRAM_MODE_OPTIONS_COMFY),
            "precision_legacy": opts(cm.PRECISION_MODE_OPTIONS_LEGACY),
            "precision_neo2": opts(cm.PRECISION_MODE_OPTIONS_NEO2),
            "unet_neo2": opts(cm.UNET_PRECISION_OPTIONS_NEO2),
            "vae_neo2": opts(cm.VAE_PRECISION_OPTIONS_NEO2),
            "text_enc_neo2": opts(cm.TEXT_ENC_PRECISION_OPTIONS_NEO2),
            "attention_neo2": opts(cm.ATTENTION_OPTIONS_NEO2),
        }

    # ---------------------------------------------------------- 系统对话框 / 杂项 ----

    def choose_directory(self, title="选择文件夹", start=""):
        try:
            import webview
            # 新版 pywebview 用 FileDialog.FOLDER（FOLDER_DIALOG 已弃用，每次调用都打一行警告）
            folder = getattr(getattr(webview, "FileDialog", None), "FOLDER", None) or webview.FOLDER_DIALOG
            res = self._window.create_file_dialog(folder, directory=start or os.getcwd())
            return {"ok": True, "path": res[0] if res else ""}
        except Exception as e:
            return {"ok": False, "error": str(e), "path": ""}

    def _tr_types(self, types):
        """选文件对话框的文件类型说明按界面语言翻译（对话框是系统原生的，不经过网页翻译）"""
        try:
            import ui_i18n
            lang = ui_i18n.lang_of(self.cfg)
            return tuple(ui_i18n.tr(t, lang) for t in types)
        except Exception:
            return tuple(types)

    def choose_files(self, types=None, multiple=True):
        """通用选文件：types 形如 ["模型文件 (*.onnx;*.csv)", "所有文件 (*.*)"]"""
        try:
            import webview
            res = self._window.create_file_dialog(
                webview.OPEN_DIALOG, allow_multiple=multiple,
                file_types=self._tr_types(types or ("所有文件 (*.*)",)))
            return {"ok": True, "paths": list(res) if res else []}
        except Exception as e:
            return {"ok": False, "error": str(e), "paths": []}

    def choose_images(self, multiple=True, video=False):
        try:
            import webview
            types = ("图片文件 (*.png;*.jpg;*.jpeg;*.webp;*.bmp)", "所有文件 (*.*)")
            if video:   # 图片信息页：也能选 Forge Neo / H3 / ComfyUI 生成的视频、ComfyUI 工作流
                types = ("图片、视频和工作流 (*.png;*.jpg;*.jpeg;*.webp;*.bmp;*.mp4;*.mkv;*.webm;*.mov;*.json)",
                         "图片文件 (*.png;*.jpg;*.jpeg;*.webp;*.bmp)",
                         "视频文件 (*.mp4;*.mkv;*.webm;*.mov)", "ComfyUI 工作流 (*.json)", "所有文件 (*.*)")
            res = self._window.create_file_dialog(
                webview.OPEN_DIALOG, allow_multiple=multiple, file_types=self._tr_types(types))
            return {"ok": True, "paths": list(res) if res else []}
        except Exception as e:
            return {"ok": False, "error": str(e), "paths": []}

    def open_url(self, url):
        # 同一网址 1.5 秒内的重复请求直接忽略。前端按钮的点击事件在
        # WebView2 里偶尔会触发两次（也可能是用户手抖双击），结果就是
        # 一下开两个相同的网页，很莫名其妙。
        now = time.time()
        with self._open_lock:
            if url == self._last_open_url and now - self._last_open_url_ts < 1.5:
                return {"ok": True, "deduped": True}
            self._last_open_url = url
            self._last_open_url_ts = now
        # 用哪个浏览器由设置决定（系统默认 / 指定的浏览器 / 启动器内置浏览器），见 browser_open
        via, error = "", ""
        try:
            import browser_open
            via = browser_open.open_page(self, url)
        except Exception as e:
            print(f"[浏览器] 按设置打开 {url} 失败（{type(e).__name__}: {e}），改用系统默认浏览器", flush=True)
            try:
                via = "system" if webbrowser.open(url) else ""
            except Exception as e2:
                error = str(e2)
        if via:
            return {"ok": True, "via": via}
        with self._open_lock:       # 没打开成：别让「1.5 秒内同一网址不重复开」挡住用户马上再点一次
            self._last_open_url = None
        return {"ok": False, "error": "打不开浏览器" + (f"：{error}" if error else "（系统里没有可用的默认浏览器）")}

    def open_tutorial(self):
        """启动器设置 →「关于 · 交流」：用系统默认程序打开随启动器附带的图文教程 PDF"""
        # 目录里还可能留着旧版 Anima 教程；按文件名排序取第一份会误开旧文件。
        path = os.path.join(APP_DIR, "教程Tutorial", "WWY启动器图文教程.pdf")
        if not os.path.isfile(path):
            return {"ok": False, "error": "启动器文件夹里没有找到教程 PDF（教程Tutorial 文件夹），可以去 GitHub 仓库主页下载"}
        try:
            if os.name == "nt":
                os.startfile(path)  # noqa: S606 - 打开启动器自带的教程
            else:
                subprocess.Popen(["xdg-open", path])
        except OSError as e:
            return {"ok": False, "error": f"打开失败：{e}（可以在启动器文件夹的 教程Tutorial 里手动打开）"}
        return {"ok": True}

    def reveal_in_explorer(self, path):
        try:
            if sys.platform == "win32":
                subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
            elif sys.platform == "darwin":
                subprocess.Popen(["open", "-R", path])
            else:
                subprocess.Popen(["xdg-open", os.path.dirname(path)])
        except Exception as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True}

    def webui_running(self):
        """任一实例在运行（关窗确认、重启启动器都看这个）；启动器开的 LoRA 训练器也算"""
        return any(r.running() for r in list(self._runners.values())) or api_trainer._trainer_managed(self)

    def _kill_all_runners(self):
        killed = False
        for r in list(self._runners.values()):
            if r.running():
                r.stop()
                killed = True
        if api_trainer._trainer_managed(self):
            api_trainer._trainer_runner(self).stop()
            killed = True
        return killed

    def deploy_running(self):
        return bool(self._deploy_running)

    def request_exit_confirm(self):
        """窗口关闭事件里调用：还有实例在跑就让前端弹确认框（带上是哪些实例）"""
        names = []
        for iid, r in list(self._runners.items()):
            if r.running():
                inst = cm.find_instance(self.cfg, iid) or {}
                names.append(inst.get("name") or r.label())
        if api_trainer._trainer_managed(self):
            names.append("LoRA 训练器")
        self._emit("app", "confirm_exit", names=names)

    # 藏掉系统标题栏后，页面自己的窗口按钮和拖动（window_frame.py）。预览 / 测试环境没有窗口就都不可用
    _frame = None

    def win_state(self):
        return self._frame.state() if self._frame else {"ok": True, "available": False, "on": False}

    def win_ready(self):
        return self._frame.page_ready() if self._frame else self.win_state()

    def win_command(self, name):
        return self._frame.command(str(name)) if self._frame else {"ok": False, "error": "没有窗口"}

    def win_drag(self, where="caption"):
        return self._frame.drag(str(where)) if self._frame else {"ok": False}

    def win_titlebar(self, show):
        """启动器设置里的开关：show=True 用回系统标题栏"""
        self.cfg["hide_titlebar"] = not show
        cm.save_config(self.cfg)
        return self._frame.set_enabled(not show) if self._frame else self.win_state()

    def exit_app(self, kill_webui=True):
        if kill_webui:
            self._perf_stop.set()
            self._kill_all_runners()
            if self._window:
                self._window.destroy()
            return {"ok": True}
        # 不杀 WebUI 时 destroy() 会被 on_closing 否决（窗口关不掉、确认框
        # 已经关了，观感就是「退出卡死」），所以这里不再尝试关窗，改为
        # 明确提示用户本次退出已被取消
        self._emit("app", "error",
                   text="已取消退出：还有实例在运行，直接退出会留下占端口/显存的孤儿进程。"
                        "请先停止，或在关闭确认框里选「结束并退出」。")
        return {"ok": True}

    # ============================================================
    # 一键启动
    # ============================================================

    def _runner(self, iid=None):
        iid = iid or self.cfg.get("active_instance")
        with self._runners_lock:
            r = self._runners.get(iid)
            if r is None:
                r = InstanceRunner(self, iid)
                self._runners[iid] = r
            return r

    def instance_cfg(self, iid):
        return cm.instance_cfg(self.cfg, iid)

    def _instance_set_root(self, iid, root):
        """记下实例的根目录，并按新目录重新认定实例类型。返回类型是否被纠正。"""
        with self._cfg_lock:
            inst = cm.find_instance(self.cfg, iid)
            if inst is None:
                return False
            cm.absorb_active(self.cfg)
            inst["webui_root"] = root
            fixed = bool(cm.reconcile_kind(inst))
            if iid == self.cfg.get("active_instance"):
                cm.project_active(self.cfg)
            try:
                cm.save_config(self.cfg)
            except OSError:
                pass
        if fixed:
            self._emit("instances", "changed")
        return fixed

    def _runner_ports_in_use(self, except_iid):
        """其他正在运行的实例占用的端口（多开时分配端口要避开）"""
        ports = set()
        for iid, r in list(self._runners.items()):
            if iid == except_iid or not r.running():
                continue
            if r.port:
                ports.add(int(r.port))
            else:
                # 端口还没确定（启动中）：把它可能用到的端口都算上
                c = self.instance_cfg(iid) or {}
                p = str(c.get("port", "")).strip()
                ports.add(int(p) if p.isdigit() else r._base_port())
        return ports

    def _instance_launch_extras(self, iid, cfg, log):
        """启动前把共享模型库挂到实例上（见 _library_launch_extras），顺带修已知的节点兼容问题"""
        api_library._library_launch_extras(self, iid, cfg, log)
        if cm.is_comfy(cfg):
            api_library._desktop_launch_extras(cfg, log)
            comfy_dir = cm.comfy_layout((cfg.get("webui_root") or "").strip())[0]
            if comfy_dir:
                comfy_nodes.fix_rgthree_compat(comfy_dir, log)
                # 桥接插件管两件事：报错诊断看网页里的缺节点 / 缺模型，「发送到 ComfyUI」载入工作流；
                # 两个开关都关了才不放
                if self.cfg.get("diag_comfy_bridge", True) or self.cfg.get("send_bridge", True):
                    comfy_bridge.ensure(comfy_dir, log)
        elif self.cfg.get("send_bridge", True):
            # WebUI / Forge：「发送到 WebUI」用的桥接扩展
            root = (cfg.get("webui_root") or "").strip()
            if root:
                comfy_bridge.ensure_webui(root, log)

    # 以下几个是 V2 的接口，iid 省略 = 当前实例；前端启动页照旧调用
    def launch_status(self, iid=None):
        return self._runner(iid).status()

    def launch_env_detect(self, root, iid=None):
        return self._runner(iid).env_detect(root)

    def launch_precheck(self, root, iid=None):
        return self._runner(iid).precheck(root)

    def launch_start(self, root, fix_overrides=False, kill_pid=0, iid=None, rebuild_venv=False):
        why = api_torchup._launch_blocked(self, iid)
        if why:
            return {"ok": False, "error": why}
        r = self._runner(iid)
        r.remote_started = api_link._link_from_remote(self)
        return r.start(root, fix_overrides, kill_pid, rebuild_venv)

    def launch_stop(self, iid=None):
        return self._runner(iid).stop()

    def adopt_running(self):
        """启动器起来时把上次留着跑的实例接回来（更新 / 重启启动器不用先停实例，见 instance_detach）。
        返回接回来的实例 id。"""
        import instance_detach as idt
        adopted = []
        try:
            entries = idt.alive_entries()
        except Exception:
            return adopted
        for iid, entry in entries.items():
            if cm.find_instance(self.cfg, iid) is None:
                continue                    # 实例已经从启动器里移除了：不接，进程留给用户自己处理
            try:
                if self._runner(iid).adopt(entry, hold=self._frontend_seen):
                    adopted.append(iid)
            except Exception:
                pass
        return adopted
