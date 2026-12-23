"""WWY 云模式。状态与令牌独立于本地实例、整合包和局域网 RPC。"""
from contextlib import suppress
from contextvars import ContextVar
from functools import wraps
import json
import os
from pathlib import Path
import re
import threading
import time
from urllib.parse import urlsplit

import cloud_ai
import cloud_bridge
from cloud_connections import Connections, connection_error
import cloud_gpu
from cloud_gpu import GPUS, NotStarted, pick_gpus, wait_minutes
import cloud_queue as cq
import cloud_sync
import cloud_config as cc
import cloud_detectors
import cloud_files as cf
import cloud_folders
from cloud_images import BASE, TRAINER, deploy_spec, image_id, image_kind, options
import cloud_mirror
import cloud_relay as cr
from cloud_tasks import SendQueue, Task as _Task
import cloud_transport as ct
from cloud_transport import CloudError, page_url
import lab_features
from launcher_api.common import APP_DIR
from launcher_api.trainer import cloud_output_folder

_LOCK = threading.Lock()
_OPS = frozenset("""
    login logout refresh portal alias favorite search_plugins oss hf deploy open restart_app release browser
    detect_kind ai_preference save_options snapshot send log inspect sync_outputs model_index
    model_detail model_words model_hash plugins plugin_move bridge plugin list pull upload catalog
    website sync_preference browser_target background_sync sync_stop perf perf_stop status cancel
    config_get config_update tuning relay_method relay_test images sync_state
    sync_folder instance_page select_instance mirror_refresh mirror_switch balance bridge_zip bridge_install
""".split()) | cq.OPS


_READS = {"log", "refresh", "images", "perf", "tuning", "config_get", "search_plugins", "instance_page",
          "model_index"}   # 只读：别因为输出同步等正在进行就被当成「实例正忙」拒绝
_ACCOUNT = {"login", "logout", "oss", "hf", "relay_method", "favorite", "portal"}


def _locked(fn):
    """Only for short local state transitions. Never hold across network I/O."""
    @wraps(fn)
    def wrapped(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    return wrapped


class Session:
    def __init__(self, owner, home):
        self.owner, self.home = owner, Path(home)
        self._lock = threading.RLock()
        self._tasks = {}
        self._sends = SendQueue(self._lock)
        self._logs = {}
        self._report_sequence = 0
        self._readers = 0
        self._idle = _Task("")
        self._context = ContextVar("cloud_task", default=self._idle)
        self._monitors = {}
        self._sampling = {}
        self.browser_target = None
        self.tunnels = {}
        self.ai_instances = {}
        self.api = None
        self.hf = ""
        self.oss = {}
        self.relay_method = "auto"
        self.images = []
        self.bindings = {}
        self.known = {}
        self.known_complete = False     # 读到过完整的实例列表（没登录、接口只给了一部分时是 False）
        self.labels, self.favorites = {}, {}
        self.image_kinds = {}   # 镜像 ID -> 应用类型：没起名的镜像靠名字认不出，部署 / 识别过一次就记下来
        self.pins = {}
        self.remember = False
        self.current = ""
        self.file = self.home/"session.dpapi"
        self.links = Connections(self)
        self.queue = cq.Transfers(self)
        self.sync = cloud_sync.Watches(self)

    @staticmethod
    def background_task(op, iid, observer=None):
        return _Task(op, iid, observer=observer)

    def close_task(self, task):
        with self._lock:
            clients = list(task.workers)
            active = task.active
            shared = task.shared
            task.active = None
            task.shared = False
            if active is not None and not shared:
                clients.append(active)
        if active is not None and shared and task.cancel.is_set() and not ct.alive(active):
            self.links.forget(task.iid, active)
        for client in clients:
            with suppress(Exception):
                client.close()

    def run_background(self, task, op, req):
        token = self._context.set(task)
        channels = ct.tracker.set(self.track_worker)
        try:
            self.check()
            result = self.execute(op, req)
            self.check()
            return result
        except Exception as exc:
            offline = False
            if task.op == "queue" and task.active is not None and not isinstance(exc, (cr.CleanupError, ct.TransferBusy)):
                with suppress(Exception):
                    transport = task.active.get_transport()
                    offline = not transport or not transport.is_active()
            self.close_task(task)
            if offline:
                raise CloudError("SSH 连接已断开") from None
            raise
        finally:
            if task.op != "watch":
                self.close_task(task)
            ct.tracker.reset(channels)
            self._context.reset(token)

    @property
    def cancel(self):
        return self._context.get().cancel

    @property
    def active(self):
        return self._context.get().active

    @active.setter
    def active(self, client):
        with self._lock:
            task = self._context.get()
            if client is None or not task.cancel.is_set():
                task.active = client
                task.shared = False
                return
        client.close()
        self.check()

    @property
    def live_state(self):
        return self._context.get().live_state

    @live_state.setter
    def live_state(self, value):
        with self._lock:
            self._context.get().live_state = value

    def report(self, message):
        task = self._context.get()
        self.check()
        with self._lock:
            tag = task.iid[-5:] or task.op
            task.status = f"[{tag}] {message}" if tag else message
            # Cached calls can complete in the same Windows clock tick.
            self._report_sequence += 1
            task.updated = self._report_sequence
        if task.observer:
            task.observer(task.status)

    def check(self):
        if self.cancel.is_set():
            raise CloudError("已停止等待。云端任务可能继续，实例不会自动关机。")

    @_locked
    def _find_task(self, iid):
        return self._tasks.get(iid) or next(
            (t for t in self._tasks.values() if iid and t.iid == iid), None)

    @_locked
    def task_status(self):
        latest = max(self._tasks.values(), key=lambda t: t.updated, default=self._idle)
        current = self._find_task(self.current)
        return dict(ok=True, busy=bool(self._tasks), status=latest.status, current=self.current,
                    live_state=current.live_state if current else self._idle.live_state,
                    tasks={key: t.snapshot() for key, t in self._tasks.items() if t.op not in _ACCOUNT})

    def _cancel(self, iid=None, sync_only=False, all_sync=False):
        with self._lock:
            tasks = list(self._tasks.values()) if all_sync else [self._find_task(iid or self.current)]
            if tasks == [None]:
                tasks = [t for t in self._logs.values() if t.iid == (iid or self.current)]
            pending = []
            for task in tasks:
                if not task or task.cancel.is_set() or (sync_only and task.op != "background_sync"):
                    continue
                task.cancel.set()
                pending.append(task)
        for task in pending:
            self.close_task(task)

    def _connect(self, info):
        # Concurrent first connects must agree on the host key.
        iid = info.get("id") or self._context.get().iid
        with self._lock:
            pins = dict(self.pins)
        try:
            client = ct.connect(dict(info, app_port=self.bindings.get(iid, {}).get("port")), pins, lambda: None)
        except (OSError, EOFError):
            if self._context.get().op in ("queue", "watch"):
                raise ct.ChannelFailure("SSH 连接失败，请检查网络及实例状态") from None
            raise
        try:
            with self._lock:
                if self._context.get().op in ("queue", "watch"):
                    self.check()
                if iid in pins:
                    if self.pins.get(iid, pins[iid]) != pins[iid]:
                        raise CloudError("SSH 主机指纹改变，已停止连接")
                    if iid not in self.pins:
                        self.pins[iid] = pins[iid]
                        self.save()
            return client
        except Exception:
            client.close()
            raise

    @_locked
    def track_worker(self, client, enabled):
        task = self._context.get()
        if enabled:
            self.check()
            task.workers.add(client)
        else:
            task.workers.discard(client)

    @_locked
    def save(self):
        if self.remember:
            self.home.mkdir(parents=True, exist_ok=True)
            data = json.dumps(dict(token=self.api.token, hf=self.hf, oss=self.oss, bindings=self.bindings,
                                   relay_method=self.relay_method,
                                   pins=self.pins, current=self.current, ai_instances=self.ai_instances, labels=self.labels, favorites=self.favorites,
                                   image_kinds=self.image_kinds)).encode()
            tmp = self.file.with_suffix(".tmp")
            tmp.write_bytes(ct.protect(data))
            os.replace(tmp, self.file)

    def suspend(self):
        """实验室里关掉仙宫云：停掉本机这边的传输、同步和通道，不碰云端实例，登录信息留着。
        返回还在运行（还在计费）的实例 ID"""
        with self._lock:
            running = [iid for iid, item in self.known.items() if item.get("status") == "running"]
            tasks = list(self._tasks.values())
        tasks += self.queue.suspend()
        for task in tasks:
            task.cancel.set()
        for task in tasks:
            self.close_task(task)
        self.reset()
        return running

    def reset(self):
        self.sync.stop()
        self.links.reset()
        with self._lock:
            self.sync.states.clear()
            self.browser_target = None
            self.ai_instances.clear()
            self.known.clear()
            self.known_complete = False
            self.api, self.hf, self.current, self.oss = None, "", "", {}
            self.relay_method = "auto"
            self.pins, self.bindings, self.images = {}, {}, []
            self.labels, self.favorites = {}, {}
            self.image_kinds = {}
            self.remember = False
        self.close_monitor()

    def close_monitor(self, iid=None):
        with self._lock:
            ids = [iid] if iid else set(self._monitors) | set(self._sampling)
            for key in ids:
                self._sampling.pop(key, None)
                self._monitors.pop(key, None)

    def sample(self, iid):
        return self.links.sample(iid)

    def login(self, req):
        saved = {}
        if req.get("restore"):
            if not self.file.exists():
                return {"login": False}
            saved = json.loads(ct.protect(self.file.read_bytes(), True))
        token = (saved.get("token") or req.get("token") or "").strip()
        if not token or any(c.isspace() for c in token):
            raise CloudError("请填写仙宫云访问令牌")
        api = ct.XGC(token)
        instances = api.call("instances")
        if not isinstance(instances.get("list"), (list, type(None))) or "list" not in instances:
            raise CloudError("仙宫云没有返回实例列表")
        self.reset()
        self.api = api
        self.remember = bool(saved or req.get("remember"))
        self.hf = saved.get("hf", "")
        self.oss = saved.get("oss", {})
        method = saved.get("relay_method", "auto")
        self.relay_method = method if method in cr.METHODS else "auto"     # 旧版选过已移除的魔搭中转
        self.bindings, self.pins = saved.get("bindings", {}), saved.get("pins", {})
        self.labels, self.favorites = saved.get("labels", {}), saved.get("favorites", {})
        self.image_kinds = {k: v for k, v in (saved.get("image_kinds") or {}).items() if v in ("webui", "comfy")}
        self.bindings = {iid: cc.migrate(p) for iid, p in self.bindings.items()}
        self.current = saved.get("current", "")
        self.ai_instances = saved.get("ai_instances", {})
        if not self.remember:
            self.file.unlink(missing_ok=True)
        self.save()
        result = self.inventory(instances)
        self.links.seed(result.get("items"))     # 上次连着的通道，后台自动连回原来的本机端口
        return result

    @staticmethod
    def read_images(api):
        try:
            result = api.call("images")
            if "list" not in result or not isinstance(result["list"], (list, type(None))):
                raise CloudError("接口未返回镜像列表")
            return result, ""
        except CloudError as e:
            return None, "私有镜像刷新失败：" + str(e)

    def inventory(self, data=None, image_result=None):
        data = self.api.call("instances") if data is None else data
        if "list" not in data or not isinstance(data["list"], (list, type(None))):
            raise CloudError("接口未返回实例列表，已保留上次结果")
        image_data, warning = image_result or self.read_images(self.api)
        with self._lock:
            previous = set(self.known)
            result = self._inventory(data, image_data, warning)
            missing = previous.difference(self.known)
            probes = [(item, self.tunnels[item["id"]]) for item in result["items"] if item["connected"]]
        if str(data.get("total", len(result["items"]))) == str(len(result["items"])):
            for iid in missing:
                self.links.forget(iid)
        for row in result["items"]:
            self.links.confirm(row["id"], {k:row[k] for k in ("id","name","status","image_id")})
        # A slow SSH health probe must never block another instance or status.
        for item, tunnel in probes:
            self.links.attach(item["id"], tunnel.client)
            ready = self.ready(tunnel, item)
            with self._lock:
                if self.tunnels.get(item["id"]) is tunnel:
                    item["app_ready"] = ready
                else:
                    item.update(connected=False, app_ready=None, ai_connected=False)
        with self._lock:
            result["current"] = self.current
        if self.home == Path(APP_DIR)/"launcher_data"/"cloud":
            with suppress(Exception):       # 趁实例还在，把名字和类型记到本机；销毁以后输出管理里还认得出来
                from launcher_api import outputs as api_outputs
                api_outputs._cloud_instances(self.owner)
        return result

    def _inventory(self, data, image_data, warning):
        if image_data is not None:
            self.images = image_data.get("list") or []
        elif self.images:
            warning += "（显示上次结果）"
        def fields(item, keys):
            return {k: item.get(k) for k in keys.split()}
        images = {im["id"]: im for im in self.images}
        items = []
        known = {}
        for i in data.get("list") or []:
            item = fields(i, "id name status gpu_model gpu_used price_per_hour image_id image_type progress retain retain_price "
                             "data_center_name cpu_core_count memory_size system_disk_size data_disk_size create_timestamp")
            item["alias"] = self.labels.get(i["id"], "")
            item["sync_folder"] = cloud_folders.chosen(self.home, i["id"])
            item["sync_default"] = str(cloud_folders.default(self.home, i["id"]))
            im = images.get(i.get("image_id"), {})
            item["image_name"] = im.get("name") or i.get("image_name") or i.get("public_image") or ""
            item["hint"] = (image_kind(im) or image_kind({"name":item["image_name"] or item.get("name")})
                            or self.image_kinds.get(i.get("image_id"), ""))
            iid = i["id"]
            item["profile"] = cc.migrate(self.bindings.get(iid, {}))
            if not item["profile"] and i.get("image_id") == TRAINER:
                item["profile"] = {"kind": "trainer"}
            if not item["profile"] and i.get("image_id") == BASE and i.get("name") == "WWY-webui":
                item["profile"] = {"kind": "webui", "bootstrap":True}
            if (item["profile"].get("kind") or item["hint"]) == "trainer":
                item["sync_default"] = str(cloud_output_folder(self.owner))
            known[iid] = item
            tunnel = self.tunnels.get(iid)
            item["connected"] = i["status"] == "running" and ct.connected(tunnel)
            item["app_ready"] = False if i["status"] != "running" else None
            try:
                binding = self.local_profile(iid, item)
                item["cmd_args"] = cc.preview(binding)
                item["profile"] = binding
            except CloudError:
                item["cmd_args"] = ""
            item["ai_enabled"] = i["id"] in self.ai_instances and self.ai_instances[i["id"]] == i.get("image_id")
            item["ai_connected"] = bool(item["connected"] and getattr(tunnel, "ai", None))
            items.append(item)
        self.known = {iid: dict(row) for iid, row in known.items()}
        self.known_complete = str(data.get("total", len(items))) == str(len(items))
        for result, rows, name in ((data, items, "实例"), (image_data or {}, self.images, "私有镜像")):
            total = result.get("total")
            if str(total).isdigit() and int(total) != len(rows):
                warning += f" {name}总数 {total}，接口本次返回 {len(rows)}，请刷新或到控制台核对。"
        return dict(login=True, items=items, current=self.current, hf=bool(self.hf), oss=bool(self.oss), warning=warning,
                    relay_method=self.relay_method,
                    favorites=dict(self.favorites), remembered=self.remember,
                    sync_enabled=not (self.home/"sync.disabled").exists(), mirror=cloud_mirror.switches(self.home),
                    images=self.public_images())

    def public_images(self):
        return [dict({k: i.get(k) for k in ("id", "name", "original_owner", "size", "status")},
                     hint=image_kind(i) or self.image_kinds.get(i.get("id"), ""),
                     unnamed=not str(i.get("name") or "").strip() or i.get("name") == i.get("id"))
                for i in self.images]

    def learn_image(self, image, kind):
        """记住这个镜像是什么应用（只记 WebUI / ComfyUI；训练器靠固定镜像 ID 认）"""
        if image and kind in ("webui", "comfy") and image not in (BASE, TRAINER) and self.image_kinds.get(image) != kind:
            self.image_kinds[image] = kind
            with suppress(OSError):
                self.save()

    def ready(self, tunnel, item, unknown=False):
        """unknown: what to answer when the check itself could not be completed."""
        try:
            kind = getattr(tunnel, "kind", None) or item["profile"].get("kind") or item["hint"]
            return bool(ct.remote(tunnel.client, self.report, "ready", kind=kind, port=tunnel.port)["ready"])
        except Exception:
            return unknown

    @_locked
    def local_profile(self, iid, item=None):
        if not isinstance(iid, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", iid):
            raise CloudError("请先选择实例")
        item = self.known.get(iid, {}) if item is None else item
        old = cc.migrate(self.bindings.get(iid) or item.get("profile") or {})
        if "flags" in self.bindings.get(iid, {}):
            self.bindings[iid] = old
            self.save()
        kind = old.get("kind") or item.get("hint")
        if kind not in cc.PORTS:
            raise CloudError("请先识别实例类型或保存高级选项")
        img = item.get("image_id")
        if img and old.get("image") and img != old["image"]:
            raise CloudError("实例已更换镜像，请先重新绑定")
        if not old and kind == "webui" and not any(
                i.get("id") == img and i.get("original_owner") for i in self.images):
            raise CloudError("仅允许为自己的 WebUI 镜像设置参数")
        profile = dict({"kind":kind, "root":"", "port":0, "paths":{}, "image":img}, **old)
        if "config" not in profile:
            path = self.home / "profiles" / (iid + ".dpapi")
            if path.is_file():
                saved = json.loads(ct.protect(path.read_bytes(), True))
                if saved["kind"] == kind and saved["image"] == profile.get("image"):
                    profile["config"] = saved["config"]
                    if not profile.get("webui_branch") and saved.get("webui_branch"):
                        profile["webui_branch"] = saved["webui_branch"]
        return profile

    def save_config(self, iid, profile):
        if self.remember:
            self.save()
            return
        # No token, SSH credentials or account metadata in standalone profiles.
        path = self.home / "profiles" / (iid + ".dpapi")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        data = {key: profile.get(key) for key in ("kind", "image", "webui_branch")}
        data["config"] = profile.get("config", {})
        try:
            tmp.write_bytes(ct.protect(json.dumps(data).encode()))
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)

    @_locked
    def config_request(self, op, req):
        iid = req.get("iid")
        profile = self.local_profile(iid)
        item = self.known.get(iid, {})
        cfg = cc.effective(profile, iid, item.get("name", ""))
        if op == "tuning":
            if profile["kind"] == "trainer":
                return dict(ok=False)
            return dict(iid=iid, presets=cc.launch_tuning.extra_presets(cfg),
                        hints=cc.launch_tuning.hints(cfg, 0))
        if op == "config_get":
            if profile["kind"] == "trainer":
                return dict(config=cfg, cmd_args="")
            return dict(iid=iid, config=cfg, cmd_args=cc.preview(profile))
        updated = cc.update(profile, req.get("values"))
        cmd = cc.preview(updated)
        changed = cc.effective(updated, iid, item.get("name", "")) != cfg
        previous = self.bindings.get(iid)
        self.bindings[iid] = updated
        try:
            self.save_config(iid, updated)
        except Exception:
            if previous is None:
                self.bindings.pop(iid, None)
            else:
                self.bindings[iid] = previous
            raise CloudError("无法保存实例配置，请检查本地目录和加密权限") from None
        running = item.get("status") == "running" or ct.connected(self.tunnels.get(iid))
        return dict(iid=iid, cmd_args=cmd, restart_needed=bool(changed and running))

    @_locked
    def profile(self, info, req):
        iid = info["id"]
        old = cc.migrate(self.bindings.get(iid) or self.known.get(iid, {}).get("profile") or {})
        if old.get("kind") in cc.PORTS and "config" not in old:
            old = self.local_profile(iid)
        kind = req.get("kind") or old.get("kind") or self.known.get(iid, {}).get("hint")
        img = info.get("image_id")
        hint = image_kind(next((im for im in self.images if im.get("id") == img), {})) or self.image_kinds.get(img, "")
        if hint == "other_trainer":
            raise CloudError("此实例是旧训练器，请使用指定的 WWY LoRA 训练器镜像")
        if (kind == "trainer") != (img == TRAINER or (not img and old.get("kind") == "trainer")):
            raise CloudError("训练器仅连接指定的 WWY 镜像，请检查所选实例")
        if not old and img == BASE and info.get("name") == "WWY-webui":
            old = {"kind": "webui", "bootstrap": True}
        if kind == "webui" and not (old.get("kind") == "webui" or
                 any(i.get("id") == img and i.get("original_owner") for i in self.images)):
            raise CloudError("请通过 WWY 全新部署 Forge，或选择自己保存的原创镜像")
        if old.get("image") and img and old["image"] != img:
            raise CloudError("该实例已经更换镜像，请核实后重新登录")
        if old.get("kind") and old["kind"] != kind:
            raise CloudError("选择的应用与绑定的实例不符")
        params = {**old.get("paths", {}), "root":old.get("root",""), "port":old.get("port",0), **req, "kind":kind}
        return dict(old, **options(params), image=img or old.get("image"), bootstrap=old.get("bootstrap", False))

    def inspect(self, client, profile, stats=False):
        meta = ct.remote(client, self.report, "discover", kind=profile["kind"], root=profile["root"],
                         port=profile["port"], stats=stats, expected=cc.argv(profile))
        return cloud_bridge.merge(meta, profile)

    def wait(self, seconds):
        self.cancel.wait(seconds)
        self.check()

    def boot_existing(self, info, wait_gpu, gpus=(), minutes=5):
        return cloud_gpu.boot_existing(self, info, wait_gpu, gpus, minutes)

    def submit_deploy(self, spec, wait_gpu, gpus=(), minutes=5):
        return cloud_gpu.submit_deploy(self, spec, wait_gpu, gpus, minutes)

    @_locked
    def browser_destination(self):
        return self.browser_target, self.api

    @_locked
    def transfer_settings(self):
        return dict(oss=dict(self.oss), hf=self.hf, relay_method=self.relay_method)

    def connect_ai(self, tunnel, iid, image):
        def active():
            with self._lock:
                ctx = self.browser_target or {}
                return (ctx.get("iid") == iid and ctx.get("running") and self.tunnels.get(iid) is tunnel
                        and self.ai_instances.get(iid) == image and iid in self.ai_instances)
        if not cloud_ai.configured(self.owner) and not cloud_ai.configured(self.owner, True):
            raise CloudError("请先在启动器设置中配置 AI 接口或图片反推 API")
        tunnel.ai = cloud_ai.Relay(tunnel.client, self.owner, active)

    def open_instance(self, iid, profile):
        self.links.invalidate(iid)
        kind = profile["kind"]
        with self._lock:
            task = self._context.get()
            self.check()
            if task.op == "deploy":
                if iid in self._tasks:
                    raise CloudError("新实例已有操作在进行，请刷新后连接")
                task.iid = iid
                self._tasks[iid] = self._tasks.pop("deploy")
                # 刚部署的实例就是用户接下来要用的：直接设为当前实例（SSH 晚通也一样）
                self.current = iid
            if not self.current:
                self.current = iid
            if not profile.get("auto_kind"):
                self.bindings[iid] = dict(profile)
            self.save()
        until = time.monotonic() + 1200
        failures = 0
        while time.monotonic() < until:
            if not self.live_state:
                self.report("等待仙宫云 · " + iid[-5:])
            try:
                info = self.api.instance(iid)
            except CloudError:
                failures += 1
                if failures > 4:
                    raise
                self.wait(5)
                continue
            state = info["status"]
            self.links.confirm(iid, dict(info, id=iid))
            self.live_state = state
            with self._lock:
                if iid in self.known:
                    self.known[iid]["status"] = state
            if state == "running":
                break
            if state not in ("shutdown", "stopped", "deploying", "booting", "starting", "creating", "replacing_image"):
                raise CloudError("无法启动，实例状态 " + str(state))
            caption = {"booting":"开机中", "starting":"启动中", "deploying":"部署中",
                       "creating":"创建中", "replacing_image":"更换镜像中"}.get(state,"等待开机")
            pct = info.get("progress")
            suffix = f" · {int(float(pct))}%" if re.fullmatch(r"\d+(\.\d+)?", str(pct)) and float(pct) >= 1 else ""
            self.report(f"实例 {iid[-5:]} · {caption}{suffix}")
            self.wait(6)
        else:
            raise CloudError("实例启动超时，请刷新核对，避免重复部署")
        if profile.get("image") and info.get("image_id") and info["image_id"] != profile["image"]:
            raise CloudError("镜像 ID 与部署请求不符，未执行远程操作")
        # 「运行中」以后 SSH 有时要 1～8 分钟才通。先打开网页给用户用，ComfyUI 同时试着经 Jupyter 装桥接插件接上
        started, opened, early = time.monotonic(), False, cloud_bridge.Early()
        url = info.get("web_url") or ""
        host = urlsplit(url).hostname or ""
        web_ok = kind != "webui" and url.startswith("https://") and host.endswith((".x-gpu.com", ".xiangongyun.com"))
        while True:
            try:
                self.links.acquire(dict(info,id=iid))
                break
            except Exception as e:
                self.check()
                if "指纹" in str(e):
                    raise
                waited = time.monotonic() - started
                with self._lock:
                    foreground = self.current == iid
                if web_ok and foreground and not opened and waited >= SSH_OPEN_WEB_AFTER:
                    opened = True
                    self.owner.open_url(url)
                if early.attempt(self, dict(info, id=iid), profile, waited):
                    continue
                if waited >= SSH_WAIT or early.shut(info, waited):
                    if web_ok:
                        if foreground and not opened:
                            self.owner.open_url(url)
                        return dict(connected=False, app_ready=None, launched=False,
                                    cmd_args=cc.preview(profile), restart_needed=bool(profile.get("config")),
                                    message=early.gave_up(info, waited))
                    raise CloudError(early.gave_up(info, waited, "")) from None
                self.report("实例 %s · 等 SSH 就绪（刚开机的实例有时要几分钟）· 已等 %d 秒%s" % (
                    iid[-5:], waited, "，已先打开网页" if opened else ""))
                self.wait(8)
                info = early.refresh(self.links, iid, info)
                if profile.get("image") and info.get("image_id") and info["image_id"] != profile["image"]:
                    raise CloudError("镜像 ID 与部署请求不符，未执行远程操作")
        c = self.active
        if profile.pop("auto_kind",False):
            detected = ct.remote(c,self.report,"identify").get("kind")
            if not detected:
                raise CloudError("无法唯一识别应用，请在高级选项选择应用和目录。实例仍在运行")
            if detected != kind:
                profile = self.profile(info,dict(kind=detected))
                kind=detected
            with self._lock:
                self.bindings[iid] = dict(profile)
                self.learn_image(info.get("image_id"), kind)
                self.save()
        if kind == "webui" and profile.get("bootstrap"):
            ct.remote(c, self.report, "forge")
        return self._start_application(iid, info, profile, c)

    def restart_app(self, iid, info):
        started = time.monotonic()
        if info["status"] != "running":
            raise CloudError("实例未运行，请先启动实例")
        with self._lock:
            item = self.known.get(iid, {})
            binding = self.bindings.get(iid) or item.get("profile") or {}
            if item.get("hint") == "other_trainer" or binding.get("kind") == "other_trainer":
                raise CloudError("旧训练器不支持重启应用")
            if binding.get("kind") not in cc.PORTS:
                raise CloudError("请先识别应用并保存实例档案")
            profile = self.profile(info, {})
        self.live_state = "running"
        self.links.invalidate(iid)
        self.links.acquire(info)
        return self._start_application(iid, info, profile, self.active, started)

    def _start_application(self, iid, info, profile, c, restart_at=None):
        kind = profile["kind"]
        name = {"webui":"Forge", "comfy":"ComfyUI", "trainer":"训练器"}[kind]
        restarting = restart_at is not None
        task = self._context.get()
        try:
            meta = self.inspect(c, profile)
        except Exception as exc:
            # An existing tunnel may have gone stale. Retry discovery, never
            # the enclosing deploy/boot or a launch that might have succeeded.
            if restarting or not connection_error(exc):
                raise
            self.check()
            self.links.forget(iid, c)
            info = self.links.info(iid, fresh=True)
            if info["status"] != "running":
                raise CloudError("实例未运行") from None
            if profile.get("image") and info.get("image_id") and info["image_id"] != profile["image"]:
                raise CloudError("实例已更换镜像，请先重新绑定") from None
            c = self.links.acquire(info)
            meta = self.inspect(c, profile)
        if (kind == "webui" and meta.get("webui_branch") in ("neo","neo2")
                and meta["webui_branch"] != profile.get("webui_branch")):
            profile["webui_branch"] = meta["webui_branch"]
            with self._lock:
                self.bindings[iid] = dict(profile)
                self.save_config(iid, profile)
        if restarting:
            root = meta.get("root")
            if not root or (not profile["root"] and len(meta.get("choices", [])) > 1):
                raise CloudError("无法唯一确认应用目录，请在高级选项中指定目录")
            if kind == "webui" and root != "/root/wwy-forge":
                raise CloudError("只允许重启 WWY 管理的 Forge，原应用未停止")
            # Freeze discovery to this checkout after its process disappears.
            again = cloud_bridge.relaunch(meta, profile)   # 停掉以后就看不到原来的命令了，先记下
            profile = dict(profile, root=root, port=profile["port"] or again.get("port") or cc.PORTS[kind])
            cc.argv(profile)  # Reject invalid options before stopping a working service.
        launched = False
        with self._lock:
            ai = iid in self.ai_instances and self.ai_instances[iid] == info.get("image_id")
        note = ""
        warning = ""
        if ai:
            try:
                adapted = ct.remote(c, self.report, "adapt_ai", root=meta["root"], kind=kind) if meta["root"] else {}
                if not adapted.get("found"):
                    ai, warning = False, "未发现支持的 WWY 插件"
                elif not restarting and adapted.get("changed") and (meta["active"] or meta["port"]):
                    note = " · 已适配插件，重启云端应用后生效"
            except Exception:
                ai, warning = False, "插件适配失败，请核对插件版本"
        note += cloud_bridge.quiet(self, c, profile, restarting)
        if restarting and kind == "comfy" and getattr(c, "_wwy_web", False) is True:
            task.restart_phase = "launching"
            c, meta, warning = cloud_bridge.restart(self, iid, info, c, profile, meta, again)
            launched = True
        elif restarting:
            self.report(f"停止 {name}…")
            self.check()
            task.restart_phase = "stopping"
            ct.remote(c, self.report, "stop_app", root=root, kind=kind, port=profile["port"])
            task.restart_phase = "stopped"
            self.check()
            meta = dict(meta, port=0, active=False)
        elif not meta["port"] and not meta["active"] and kind != "webui":
            self.report("等待镜像自启动")
            self.wait(18)
            meta = self.inspect(c, profile)
        limit = 1800 if kind == "webui" else 360
        started = time.monotonic()
        bridge_pending = profile.get("bootstrap")
        missing = 0
        for _ in range(0, limit, 5):
            if meta["port"]:
                break
            phase = meta.get("phase") or f"等待 {kind} 服务"
            if not meta["active"] and not launched:
                # A start.d process seen here or by the worker may die before
                # readiness. Only a child actually spawned by us uses our attempt.
                if not meta["root"]:
                    raise CloudError("未识别应用目录。别的作者的镜像请装桥接插件（实例管理 → 安装桥接插件），或在高级选项指定目录、端口")
                if bridge_pending:
                    cf.bridge(c, APP_DIR, meta["root"], kind)
                    bridge_pending = False
                note += cloud_detectors.ensure(self, c, meta["root"], kind)
                if restarting:
                    self.report(f"启动 {name}…")
                    self.check()
                    task.restart_phase = "launching"
                result = ct.remote(c, self.report, "launch", root=meta["root"], kind=kind,
                                   port=profile["port"] or cc.PORTS[kind], argv=cc.argv(profile),
                                   **({k: v for k, v in again.items() if k != "port"} if restarting else {}))
                launched = result.get("started") is not False
                phase = f"正在启动 {kind}" if launched else "等待镜像自启动"
            elif kind == "webui" and not meta["active"]:
                missing += 1
                if missing >= 2:
                    reason = meta.get("phase")
                    if reason == "等待应用启动" or not reason:
                        reason = "请查看启动日志"
                    raise CloudError(f"Forge 已退出 · {reason}。GPU 仍在计费，可点停止关机。")
            else:
                missing = 0
            prefix = "等待端口…" if restarting else "实例已开机"
            self.report(f"{prefix} · {phase} · {int(time.monotonic()-started)} 秒")
            self.wait(5)
            meta = self.inspect(c, profile)
        if not meta["port"]:
            raise CloudError("服务未就绪，请核对日志与端口。实例仍可能计费。")
        self.check()
        if restarting and not launched and kind != "trainer" and not again.get("command") and not meta.get("args_match"):
            raise CloudError("镜像自启服务抢先启动，未确认新参数生效，请检查启动日志")
        with self._lock:
            old = self.tunnels.get(iid)
        if ct.connected(old) and old.client is c and old.port == meta["port"]:
            tunnel = old
            tunnel.kind = kind
        else:
            released = False
            if old is not None and old.port != meta["port"]:
                # 云端应用换了端口：先把旧通道收掉、让出本机端口，新通道才能开在同一个端口上（网页地址不变）
                released = True
                if old.client is c:
                    old.retire()
                else:
                    old.close()
            tunnel = self.links.forward(iid, c, meta["port"])
            tunnel.kind = kind
            with self._lock:
                cancelled = self.cancel.is_set()
                if not cancelled:
                    self.tunnels[iid] = tunnel
                    self.links.promoted(iid, c)
                    self.active = None  # The established tunnel now owns the client.
            if cancelled:
                tunnel.retire()
                self.check()
            if old and old is not tunnel and not released:
                if old.client is c:
                    old.retire()
                else:
                    old.close()
        self.live_state = "running"
        cloud_mirror.prepare(self, iid, c, kind, meta)
        if not launched:
            cloud_detectors.ensure(self, c, meta["root"], kind, running=True)
        if ai:
            try:
                relay = getattr(tunnel, "ai", None)
                if not (tunnel is old and relay and not getattr(relay, "closed", False)):
                    self.connect_ai(tunnel, iid, info.get("image_id"))
                note += " · 已连接本机 AI"
            except Exception:
                warning = "AI 通道未建立，请检查本机 AI 设置或 SSH 转发"
        self.check()
        if restarting:
            elapsed = int(time.monotonic() - restart_at)
            return dict(connected=True, app_ready=True, cmd_args=cloud_bridge.shown(profile, again),
                        launched=launched, restart_needed=False, meta=meta,
                        message=f"已重启 {name} · 用时 {elapsed} 秒{note}",
                        warning=warning)
        if warning:
            note += " · " + warning
        with self._lock:
            foreground = self.current == iid
        if foreground:
            self.owner.open_url(tunnel.url)
        else:
            note += " · 后台实例已就绪，可从实例卡片打开"
        restart = bool(not launched and profile.get("config") and meta.get("args_match") is not True)
        if restart:
            note += " · 已连接现有应用，修改过的启动参数需重启云端应用后生效"
        return dict(connected=True, app_ready=True, cmd_args=cc.preview(profile),
                    launched=launched, restart_needed=restart, message=f"已连接 {kind} · 云端端口 {meta['port']} · {tunnel.url}{note}", meta=meta)

    def execute(self, op, req):
        if op in ("upload", "install_addon"):
            return self.links.transfer(op, req)
        iid = req.get("iid") or ""
        task = self._context.get()
        fresh = None
        for attempt in range(2):
            try:
                result = self._execute(op, req, fresh)
                if op in ("save_options","detect_kind","plugin","plugin_move","install_addon","bridge","bridge_install",
                          "open","restart_app","config_update"):
                    self.links.invalidate(iid)
                return result
            except NotStarted:
                raise
            except Exception as exc:
                self.check()
                if (not iid or not connection_error(exc)
                        or not (task.shared or isinstance(exc, ct.ChannelFailure))):
                    raise
                safe = op in ("plugins","model_index","model_detail","list","log","inspect","perf",
                              "sync_outputs","detect_kind","pull","mirror_refresh","bridge")
                if self.links.protect_startup(iid, task):
                    raise CloudError("启动中，读取超时，请稍后刷新") from None
                if ct.busy(task.active):
                    # Closing a saturated link would cut the page being loaded through it.
                    if op == "perf" or attempt or not (safe or isinstance(exc, ct.ChannelFailure)):
                        raise CloudError("云端响应超时，请稍后核对结果" if op != "perf" else "云端繁忙") from None
                    continue
                self.links.forget(iid, task.active)
                task.active, task.shared = None, False
                if attempt:
                    raise CloudError(str(exc) if isinstance(exc, ct.Unreachable) else "SSH 重连失败，请检查实例连接") from None
                fresh = self.links.info(iid, fresh=True)
                if fresh["status"] != "running":
                    if task.op == "watch":
                        task.live_state = "stopped"
                    raise CloudError("实例未运行") from None
                unsent = isinstance(exc, ct.ChannelFailure) and op in ("plugin","plugin_move","model_words")
                before_stop = op == "restart_app" and not task.restart_phase
                if not (safe or unsent or before_stop):
                    raise CloudError("SSH 连接中断，请核对操作结果，未重复提交") from None

    def _execute(self, op, req, fresh):
        if op == "portal":
            url = {"token": "https://www.xiangongyun.com/console/user/accesstoken",
                   "console": "https://www.xiangongyun.com/console",
                   "deploy": "https://www.xiangongyun.com/deploy"}.get(req.get("page"))
            if not url:
                url = "https://www.xiangongyun.com/image/detail/" + image_id(req.get("image"))
            if os.name == "nt":
                os.startfile("microsoft-edge:" + url)
            else:
                self.owner.open_url(url)
            return {}
        if op == "login":
            return self.login(req)
        if op == "logout":
            self.reset()
            self.file.unlink(missing_ok=True)
            return dict(login=False)
        if op in ("config_get", "config_update", "tuning"):
            return self.config_request(op, req)
        if not self.api:
            raise CloudError("请在一键启动页登录仙宫云")
        if op in ("alias", "favorite"):
            name = str(req.get("name") or "").strip()
            if len(name) > 90 or any(ord(c)<32 for c in name):
                raise CloudError("名称请使用 90 字以内的单行文本")
            if op == "alias":
                key = req.get("iid") or ""
                if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", key):
                    raise CloudError("请先选择实例")
                target = self.labels
            else:
                key = image_id(req.get("image"))
                if key in (TRAINER, BASE):
                    raise CloudError("指定训练器和基础镜像已有独立入口")
                target = self.favorites
            with self._lock:
                if op == "alias" and key in self.known:
                    self.known[key]["alias"] = name
                if name:
                    target[key] = name
                else:
                    target.pop(key, None)
                self.save()
                return dict(key=key, name=name, favorites=dict(self.favorites),
                            message="已保存" + ("" if self.remember else "（仅本次登录有效）"))
        if op == "search_plugins":
            from launcher_api import plugins
            if req.get("kind") not in ("webui","comfy"):
                raise CloudError("训练器不支持节点插件")
            return plugins._search_index(self.owner, req["q"], req["kind"]=="comfy")
        if op == "relay_method":
            if req.get("method") not in cr.METHODS:
                raise CloudError("不支持的中转方式")
            with self._lock:
                before, self.relay_method = self.relay_method, req["method"]
                try:
                    self.save()
                except Exception:
                    self.relay_method = before
                    raise CloudError("保存中转设置失败") from None
                return dict(relay_method=self.relay_method)
        if op in ("oss", "hf"):
            with self._lock:
                if op == "hf":
                    self.hf = req.get("token", "").strip()
                    if self.hf:
                        self.oss = {}
                elif req.get("bucket"):
                    if not (re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", req["bucket"])
                            and re.fullmatch(r"cn-[a-z0-9-]+", req["region"]) and req.get("key") and req.get("secret")):
                        raise CloudError("请填写完整 OSS 国内地域、存储桶及专用 RAM 凭据")
                    self.oss = {k: req[k] for k in ("bucket", "region", "key", "secret")}
                    self.hf = ""
                else:
                    self.oss = {}
                self.save()
                return dict(oss=bool(self.oss), hf=bool(self.hf))
        if op in ("deploy", "open"):
            try:
                import paramiko
            except ImportError:
                raise CloudError("缺少仙宫云组件，未创建或启动计费实例。请在「启动器设置 → 实验室」里把仙宫云关掉再打开，会自动补装")
        if op == "deploy":
            with self._lock:
                spec = deploy_spec(req, self.images)
                if not cloud_gpu.reserve(self, spec, req.get("request_id"), options(req)):
                    return dict(ok=False, error="相同部署正在进行，请勿重复提交", busy_iid="deploy")
            profile = dict(options(req), image=spec["image"], bootstrap=spec["image"] == BASE)
            with self._lock:
                self.learn_image(spec["image"], req.get("kind"))
            iid = self.submit_deploy(spec, bool(req.get("wait_gpu")), pick_gpus(req), wait_minutes(req))
            if not iid:
                raise CloudError("部署未返回实例 ID，请先刷新，避免重复扣费")
            return self.open_instance(iid, profile)
        iid = req.get("iid") or ""
        if op == "ai_preference" and not req.get("enabled"):
            with self._lock:
                self.ai_instances.pop(iid, None)
                tunnel = self.tunnels.get(iid)
            if tunnel and getattr(tunnel, "ai", None):
                tunnel.ai.close()
                tunnel.ai = None
            self.save()
            return dict(ai_enabled=False, ai_connected=False, message="已停止此实例调用本机 AI")
        task = self._context.get()
        if op == "release":
            self.queue.cancel(iid)
            self.sync.stop(iid)
        info = fresh or self.links.info(iid, fresh=op in ("open","release","snapshot","relay_test","instance_page"))
        self.check()
        if op == "instance_page":
            self.owner.open_url(page_url(info, req.get("page")))
            return {}
        if op == "perf":
            if info["status"] != "running":
                return dict(ok=False, state=info["status"])
            return dict(ok=True, sample=ct.remote(self.links.acquire(info), self.report, "perf"))
        if task.op == "watch" and info["status"] != "running":
            with self._lock:
                self.check()
                task.live_state = "stopped"
                if iid in self.known:
                    self.known[iid]["status"] = info["status"]
            raise CloudError("实例未运行")

        data_info = info
        data_lock = threading.Lock()

        def data_connection():
            # A refreshed tunnel can have a public list entry only. Obtain
            # credentials once, and only if independent TCP workers are needed.
            nonlocal data_info
            with data_lock:
                if not data_info.get("password"):
                    data_info = self.links.info(iid, fresh=True)
                    if data_info["status"] != "running":
                        raise CloudError("实例未运行")
            return self._connect(data_info)

        if op == "restart_app":
            return self.restart_app(iid, info)
        if op == "relay_test":
            if info["status"] != "running":
                raise CloudError("测速需要正在运行的实例")
            self.links.acquire(info)
            return cf.Files(self, self.active, "", "", connect=data_connection,
                            connections=req.get("connections", cf.LANES)).relay_test()
        if op == "release":
            self.close_monitor(iid)
            if info["status"] != "running":
                raise CloudError("实例不在运行中，请刷新后核对关机状态")
            self.api.call("instance/shutdown_release_gpu", {"id": iid})
            self.links.forget(iid)
            with self._lock:
                if iid in self.known:
                    self.known[iid]["status"] = "shutdown_backing_up"
            if req.get("wait_shutdown"):
                self.report("关机请求已提交，正在核对实例状态")
                for _ in range(40):
                    self.wait(6)
                    try:
                        state = self.api.instance(iid)["status"]
                    except CloudError:
                        continue
                    self.live_state = state
                    if state in ("shutdown", "stopped"):
                        with self._lock:
                            if iid in self.known:
                                self.known[iid]["status"] = state
                        return dict(message="平台已确认关机 · 保留磁盘仍可能收费")
                    phase = "正在备份数据" if state == "shutdown_backing_up" else "等待关机"
                    self.report(phase + " · 尚未确认关机，停止等待不会取消已提交的关机请求")
                return dict(warning="已提交关机，尚未确认结束，请到控制台核对实例与计费状态。")
            return dict(message="已提交关机释放 GPU，稍后刷新核对。保留磁盘可能收费。")
        if op == "browser":
            if info["status"] == "running" and not ct.connected(self.tunnels.get(iid)):
                self.links.acquire(info)  # Reconnecting also restores a dropped tunnel.
            with self._lock:
                tunnel = self.tunnels.get(iid)
                item = self.known.get(iid, {})
            if info["status"] == "running" and ct.connected(tunnel):
                if self.ready(tunnel, item, unknown=True) is False:
                    raise CloudError("实例已开机，应用尚未就绪，请点击一键启动重连")
                self.owner.open_url(tunnel.url)
                return {}
            raise CloudError("通道已断开，请点击一键启动重新连接")
        if op == "detect_kind":
            if info["status"] != "running":
                raise CloudError("实例关机时只能按镜像名称识别")
            self.links.acquire(info)
            found = ct.remote(self.active, self.report, "identify")
            if not found.get("kind"):
                raise CloudError("未检测到唯一应用，请在高级选项选择应用并核对路径")
            req = dict(req, kind=found["kind"])
            profile = self.profile(info, req)
            with self._lock:
                self.bindings[iid] = profile
                self.save()
            return dict(profile=profile)
        if op == "bridge_install":
            return cloud_bridge.button(self, dict(info, id=iid), req)
        profile = self.profile(info, req)
        kind = profile["kind"]
        if op == "ai_preference":
            if not info.get("image_id"):
                raise CloudError("镜像身份未知，无法绑定 AI 接口")
            if not cloud_ai.configured(self.owner) and not cloud_ai.configured(self.owner, True):
                raise CloudError("请先在启动器设置中配置 AI 接口或图片反推 API")
            with self._lock:
                tunnel = self.tunnels.get(iid)
            msg = "已允许当前实例使用本机 AI，下次一键启动时连接"
            connected = False
            if info["status"] == "running" and ct.connected(tunnel):
                meta = self.inspect(tunnel.client, profile)
                if not meta["root"]:
                    raise CloudError("无法识别插件目录")
                adapted = ct.remote(tunnel.client, self.report, "adapt_ai", root=meta["root"], kind=kind)
                if not adapted.get("found"):
                    raise CloudError("未检测到可适配的 WWY 插件，请确认安装目录与版本")
                if getattr(tunnel, "ai", None):
                    tunnel.ai.close()
                self.connect_ai(tunnel, iid, info["image_id"])
                connected = True
                msg = "已连接本机 AI" + ("，请重启云端应用加载适配" if adapted["changed"] else "")
            with self._lock:
                self.ai_instances[iid] = info["image_id"]
                self.save()
            return dict(ai_enabled=True, ai_connected=connected, message=msg)
        if op == "save_options":
            # Only consume flags from the legacy form before a new config exists.
            if req.get("flags") and "config" not in profile:
                profile = cc.migrate(dict(profile, flags=req["flags"]))
            with self._lock:
                self.bindings[iid] = profile
                if not req.get("keep_current"):
                    self.current = iid
                self.save()
            return dict(profile=profile, message="启动设置已保存" + ("" if self.remember else "（仅本次会话）"))
        if op == "open":
            with self._lock:
                if not self.current:
                    self.current = iid
                if req.get("auto_kind") and not self.bindings.get(iid):
                    profile["auto_kind"]=True
            if info["status"] in ("shutdown", "stopped"):
                if not req.get("boot"):
                    raise CloudError("实例已关闭，请刷新后确认开机计费")
                self.boot_existing(info, bool(req.get("wait_gpu") and info.get("retain")),
                                   pick_gpus(dict(gpus=req.get("gpus"))), wait_minutes(req))
            return self.open_instance(iid, profile)
        if op == "snapshot":
            if info["status"] not in ("shutdown", "stopped"):
                raise CloudError("仙宫云要求先关机。请确认输出已同步，点「停止」释放 GPU，待关机备份完成后再保存镜像。")
            if kind != "webui":
                raise CloudError("仅为自建 WebUI 保存私有镜像")
            with self._lock:
                tunnel = self.tunnels.get(iid)
            if getattr(tunnel, "ai", None):
                raise CloudError("请先在启动器设置关闭此实例的 AI 连接，再保存镜像")
            name = (req.get("image_name") or "WWY WebUI Forge Neo").strip()
            if not name or len(name)>60 or any(ord(c)<32 for c in name):
                raise CloudError("请填写 1 到 60 字的镜像名称")
            self.api.call("instance/saveimage", {"id": iid, "image_name": name})
            return dict(message="保存私有镜像请求已提交，等待平台完成后刷新。", image_name=name)
        if info["status"] != "running":
            raise CloudError("请先启动实例")
        if op == "send":
            with self._lock:
                tunnel = self.tunnels.get(iid)
            if req.get("target") != kind:
                raise CloudError("当前实例不是 " + {"comfy":"ComfyUI","webui":"WebUI"}.get(req.get("target"), "这类应用")
                                 + "，请先切换到对应的实例")
            c = self.links.acquire(info)
            if not ct.connected(tunnel):
                # The launcher was restarted while the application kept running.
                port = self.links.inspect(iid, c, profile, True)["port"]
                if not port:
                    raise CloudError("应用还没启动好，请先点一键启动")
                tunnel = self.links.forward(iid, c, port)
                tunnel.kind = kind
                with self._lock:
                    self.tunnels[iid] = tunnel
                    self.links.promoted(iid, c)
            return cloud_mirror.send(self, iid, tunnel, req["src"])
        c = self.links.acquire(info)
        if op == "log":
            return ct.remote(c, self.report, "log")
        meta = self.links.inspect(iid, c, profile, op in ("inspect", "mirror_refresh"))
        if op == "mirror_refresh":
            return cloud_mirror.refresh(self, iid, c, kind, meta, bool(req.get("quiet")))
        if op == "inspect":
            return dict(meta=meta)
        root = meta["root"]
        if not root or not root.startswith("/") or ".." in root.split("/"):
            raise CloudError("请先在云端高级选项指定应用目录")
        files = cf.Files(self, c, root, kind, meta["paths"], connect=data_connection,
                         connections=req.get("connections", cf.LANES))
        if op == "sync_outputs":
            dest = self.home / "outputs" / iid
            target = cloud_folders.target(self.home, iid, kind, lambda: cloud_output_folder(self.owner))
            if task.op == "watch":
                return files.watch_outputs(dest, req["offset"], target)
            return files.sync_outputs(dest, offset=max(0, int(req.get("offset", 0))), target=target)
        if op == "install_addon":
            return files.addon(req["path"], req["addon"])
        if op == "model_index":
            result = files.call("list", dir=files.directory("models"), ext=cf.MODEL, limit=5000, links=True)
            return {"entries": result["files"], "directory": files.directory("models"),
                    "key":str(self.home/"models"/iid)}
        if op in ("model_detail","model_words","model_hash"):
            rel="/".join(cf.name_of(p) for p in req["rel"].split("/"))
            if not rel.lower().endswith(cf.MODEL):
                raise CloudError("不是受支持的模型文件")
            args=dict(dir=files.directory("models"),rel=rel)
            if op=="model_words":
                words=[w.strip() for w in req.get("words","")[:12000].splitlines() if w.strip()]
                args["changes"]=dict(trainedWords=words,trainedWordsSource="manual")
            if op=="model_hash":
                from launcher_api import models
                self.report("正在云端计算模型哈希")
                digest=files.call("model",digest=True,**args)["digest"]
                if not re.fullmatch("[0-9a-f]{64}",digest):
                    raise CloudError("无效模型摘要")
                data,_=models.query_by_hash(digest,self.owner.cfg.get("civitai_api_key",""))
                if not data:
                    raise CloudError("Civitai 未收录此模型")
                model=data.get("model") or {}
                args["changes"]=dict(modelName=model.get("name"),modelType=model.get("type"),
                    versionName=data.get("name"),modelId=data.get("modelId"),versionId=data.get("id"),
                    trainedWords=data.get("trainedWords",[]),trainedWordsSource="civitai",
                    baseModel=data.get("baseModel"),hashes={"SHA256":digest})
            return {"detail":files.call("model",**args)}
        if op == "plugins":
            directory = files.directory("plugins")
            from launcher_api import plugins as ext
            installed = files.call("plugins", dir=directory)
            folders = {x.removesuffix(".disabled").lower() for x in installed["plugins"]}
            catalog = ext.comfy_nodes.CATALOG if kind=="comfy" else ext._ext_entries("neo2")
            items = []
            for item in catalog:
                url = item.get("url") or ""
                if not url.startswith("https://github.com/"):
                    continue
                entry = {k:item.get(k) for k in ("name","desc","folder","default","url","group")}
                entry.update(id=item.get("id") or item["name"],installed=(item.get("folder") or "").lower() in folders)
                items.append(entry)
            return dict(installed, directory=directory,items=items,groups=ext.comfy_nodes.GROUP_LABELS)
        if op=="plugin_move":
            return files.call("plugin_move",dir=files.directory("plugins"),name=cf.name_of(req["name"]),
                              action=req.get("action"),kind=kind)
        if op == "bridge":
            cf.bridge(c, APP_DIR, root, kind, files.directory("plugins"))
            return dict(message="桥接插件已同步，重启云端应用后生效")
        if op == "plugin":
            url = req["url"].strip().removesuffix(".git")
            if not re.fullmatch(r"https://github\.com/[\w-]+/[\w.-]+", url):
                raise CloudError("请选择 GitHub 仓库主页链接")
            name = cf.name_of(url.split("/")[-1])
            files.call("plugin", url=url, dest=files.directory("plugins") + "/" + name)
            return dict(message="已克隆插件，依赖请在镜像内核对，重启应用后生效")
        if op == "list":
            group = req["group"]
            if group not in ("input", "output", "models"):
                raise CloudError("请选择文件类型")
            return files.call("list", dir=files.directory(group), ext=cf.MEDIA + cf.MODEL + (".txt", ".zip"))
        if op == "pull":
            return files.fetch(req["group"], req["rel"], req["local"])
        if op == "upload":
            if req.get("bundle") and len(req["paths"]) > 1:
                result = files.upload_bundle(req["paths"], req["role"])
                skipped = len(result.get("skipped") or [])
                return dict(message=f"传输完成 · {len(result.get('saved') or [])} 个文件"
                            + (f"（{skipped} 个云端已有，跳过）" if skipped else "") + " · " + root)
            for path in req["paths"]:
                files.upload(path, req["role"])
        elif op == "catalog":
            files.catalog(req["items"])
        elif op == "website":
            if req.get("_website"):
                files.stage(*req["_website"])
            else:
                for i, name in req["items"]:
                    files.website(i, req["source"], name)
        else:
            raise CloudError("不支持的云端操作")
        return dict(message="传输完成 · " + root)

    def request(self, op, req, *, observer=None, identity=None):
        if not isinstance(op, str) or op not in _OPS:
            return dict(ok=False, error=f"未知操作: {op}")
        if not isinstance(req, dict):
            return dict(ok=False, error="请求参数必须是对象")
        if op == "status":
            return self.task_status()
        if op == "bridge_zip":     # 只写本机文件：不用登录，也不占任务
            return cloud_bridge.export(self.owner)
        iid = req.get("iid") or ""
        if not isinstance(iid, str):
            return dict(ok=False, error="实例 ID 无效")
        if op == "sync_state":
            return self.sync.snapshot()
        if op == "balance":        # 只读一个数，不占实例、不进任务列表
            api = self.api
            if not api:
                return dict(ok=False, error="请先登录仙宫云")
            try:
                return dict(ok=True, balance=api.balance())
            except CloudError as exc:
                return dict(ok=False, error=str(exc))
        if op == "queue_list":
            return self.queue.request(op, req)
        if op in ("cancel", "sync_stop"):
            if op == "sync_stop" and (iid or self.current):
                self.sync.stop(iid or self.current)
            self._cancel(iid, sync_only=op == "sync_stop")
            return dict(ok=True)
        if op == "perf_stop":
            with self._lock:
                target = iid or self.current
                if not target and len(self._monitors) == 1:
                    target = next(iter(self._monitors))
            if target:
                self.close_monitor(target)
            return dict(ok=True)
        if op == "sync_preference":
            try:
                marker = self.home/"sync.disabled"
                if req.get("enabled"):
                    marker.unlink(missing_ok=True)
                    self.sync.reconcile()
                else:
                    self.home.mkdir(parents=True, exist_ok=True)
                    marker.touch()
                    self.sync.stop()
                    self._cancel(sync_only=True, all_sync=True)
                return dict(ok=True)
            except OSError:
                return dict(ok=False, error="无法保存自动同步设置")
        if op == "select_instance":
            # What the UI shows is what opens by itself and what the next start restores.
            with self._lock:
                if not self.api or iid not in self.known:
                    return dict(ok=False, error="实例不在列表中，请刷新")
                if self.current != iid:
                    self.current = iid
                    try:
                        self.save()
                    except OSError:
                        return dict(ok=False, error="无法保存当前实例")
            return dict(ok=True, current=iid)
        if op == "mirror_switch":
            try:
                return dict(ok=True, mirror=cloud_mirror.switch(self.home, req.get("kind"), req.get("enabled")))
            except (CloudError, OSError):
                return dict(ok=False, error="无法保存本机界面设置")
        if op == "sync_folder":
            try:
                return dict(ok=True, sync_folder=cloud_folders.choose(self.home, iid, req.get("folder")))
            except CloudError as exc:
                return dict(ok=False, error=str(exc))
            except OSError:
                return dict(ok=False, error="无法保存同步文件夹设置")
        if op == "browser_target":
            with self._lock:
                self.browser_target = dict(req) if iid else None
            return dict(ok=True)

        read = op in _READS or op in cq.OPS or op in cq.LEGACY
        key = "deploy" if op == "deploy" else "account" if op in _ACCOUNT else iid
        if not read and not key:
            return dict(ok=False, error="请先选择实例")
        task = _Task(op, "" if op in _ACCOUNT or op == "deploy" else iid, observer=observer)
        with self._lock:
            if identity is not None and identity is not self.api:
                return dict(ok=False, error="登录状态已改变，未传输")
            if op in ("login", "logout") and (self._tasks or self._readers or self._sends.pending):
                return dict(ok=False, error="仍有云端任务或查询进行中，请结束后再登录或退出")
            if any(t.op in ("login", "logout") for t in self._tasks.values()):
                return dict(ok=False, error="正在切换仙宫云账号，请稍后重试")
            if read:
                if op == "log":
                    self._logs[id(task)] = task
                self._readers += 1
            else:
                active = self._find_task(key)
                if op == "send" and (not active or active.op == "send"):
                    if not self._sends.wait(key, self._find_task):
                        return dict(ok=False, error="等待上一次发送超时，本次未发送，请重试", busy_iid=key)
                elif active or key in self._sends.pending:
                    return dict(ok=False, error="这台实例正在处理上一个操作", busy_iid=key)
                self._tasks[key] = task
        token = self._context.set(task)
        channels = ct.tracker.set(self.track_worker)
        try:
            if op in cq.OPS or op in cq.LEGACY:
                try:
                    return self.queue.request(op, req, observer)
                except (KeyError, IndexError, ValueError, TypeError, AttributeError):
                    raise CloudError("传输参数无效，请重新选择文件或获取模型信息") from None
                except OSError:
                    raise CloudError("无法读取本地文件或保存传输队列") from None
            if op == "perf":
                return self.sample(iid)
            if op in ("refresh", "images"):
                api = self.api
                if not api:
                    return dict(ok=False, error="请先登录仙宫云")
                data = api.call("instances") if op == "refresh" else None
                images = self.read_images(api)
                with self._lock:
                    if self.api is not api:
                        return dict(ok=False, error="登录状态已改变，已忽略旧结果")
                    if op == "images":
                        raw, warning = images
                        if raw is not None:
                            self.images = raw.get("list") or []
                        return dict(ok=True, images=self.public_images(), warning=warning)
                result = self.inventory(data, images)
                self.sync.reconcile()
                return dict(ok=True, **result)
            if op in ("background_sync", "sync_outputs"):
                result = self.sync.manual(req)
            else:
                result = self.execute(op, req)
            if op in ("open", "deploy", "restart_app") and task.iid:
                with self._lock:
                    self.known.setdefault(task.iid, {"id":task.iid})["status"] = "running"
            if op in ("open", "deploy", "restart_app", "login", "save_options", "detect_kind"):
                self.sync.reconcile()
            return {"ok": True, **result}
        except Exception as exc:
            message = str(exc) if isinstance(exc, (CloudError, ct.Unreachable)) else "云端操作失败 · " + type(exc).__name__
            if isinstance(exc, NotStarted):
                return dict(ok=False, error=message, not_started=True)
            if task.cancel.is_set() and not isinstance(exc, cr.CleanupError):
                message = "已停止等待，实例和已提交的云任务可能继续运行"
                if op == "restart_app":
                    message = {
                        "stopping": "已取消，若应用已停止，点一键启动可重新启动",
                        "stopped": "应用已停止，点一键启动可重新启动",
                        "launching": "已取消等待，应用可能仍在启动。若应用已停止，点一键启动可重新启动",
                    }.get(task.restart_phase, "重启已取消，未停止应用")
            if op in ("open", "deploy"):
                message += "。请先刷新查看实例和计费状态，勿重复部署。"
            return dict(ok=False, error=message)
        finally:
            self.close_task(task)
            ct.tracker.reset(channels)
            self._context.reset(token)
            with self._lock:
                if read:
                    self._logs.pop(id(task), None)
                    self._readers -= 1
                else:
                    del self._tasks[task.iid if op == "deploy" and task.iid else key]
                    if op == "send":
                        self._sends.cv.notify_all()


SSH_WAIT = 12 * 60          # 实例运行后最多等 SSH 这么久
SSH_OPEN_WEB_AFTER = 90     # SSH 这么久还没通，先打开镜像服务网页


def _home():
    return Path(APP_DIR)/"launcher_data"/"cloud"


def session_file():
    return str(_home()/"session.dpapi")


def _api_cloud_request(self, op, req=None):
    if not lab_features.is_on(self.cfg, "xgc_cloud"):
        return dict(ok=False, error="仙宫云没有打开：启动器设置 → 实验室 → 仙宫云")
    with _LOCK:
        if getattr(self, "_xgc", None) is None:
            self._xgc = Session(self, _home())
            self._xgc.links.tend_forever()        # 通道断了自动连回，网页不用刷新
    return self._xgc.request(op, req or {})


API = {"cloud_request": _api_cloud_request}

