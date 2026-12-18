"""Per-account, per-instance SSH and discovery lifetime. No cached state is serialized."""
from contextlib import suppress
from copy import deepcopy
import threading
import time

import cloud_download
import cloud_mirror
import cloud_transport as ct
from cloud_transport import CloudError


def connection_error(exc):
    return isinstance(exc, (ConnectionError, EOFError, TimeoutError)) or type(exc).__module__.startswith("paramiko")


class Connections:
    TTL = 60

    def __init__(self, session):
        self.s = session
        self.clients = {}
        self.running = {}
        self.workers = {}
        self.discovery = {}
        self.generations = {}
        self.epochs = {}
        self.gates = {}
        self.lost = {}
        self.downloads = {}

    def pool(self, iid, client):
        with self.s._lock:
            if iid not in self.downloads:
                dial = vars(client).get("_wwy_dial")
                if not dial:
                    raise CloudError("未找到独立 SSH 连接配置")
                self.downloads[iid] = cloud_download.Pool(dial)
            return self.downloads[iid]

    def _gate(self, iid):
        with self.s._lock:
            return self.gates.setdefault(iid, threading.RLock())

    def invalidate(self, iid):
        with self.s._lock:
            self.discovery.pop(iid, None)
            self.generations[iid] = self.generations.get(iid, 0)+1

    def inspect(self, iid, client, profile, force=False):
        with self.s._lock:
            generation = self.generations.get(iid, 0)
            cached = self.discovery.get(iid)
            if not force and cached and cached[0] == profile and time.monotonic()-cached[1] < self.TTL:
                return deepcopy(cached[2])
        result = self.s.inspect(client, profile, force)
        with self.s._lock:
            if result.get("root") and generation == self.generations.get(iid, 0):
                self.discovery[iid] = (deepcopy(profile), time.monotonic(), deepcopy(result))
        return result

    def attach(self, iid, client):
        with self.s._lock:
            client._wwy_worker = self.workers.setdefault(iid, ct.Worker())
        return client

    def client(self, iid):
        with self.s._lock:
            tunnel = self.s.tunnels.get(iid)
            if ct.connected(tunnel):
                return tunnel.client
            client = self.clients.get(iid)
            return client if ct.alive(client) else None

    def forget(self, iid, failed=None):
        """A late channel failure must not evict another thread's replacement."""
        with self.s._lock:
            tunnel = self.s.tunnels.get(iid)
            client = self.clients.get(iid)
            if failed is not None and failed is not client and (not tunnel or tunnel.client is not failed):
                return
            self.invalidate(iid)
            self.epochs[iid] = self.epochs.get(iid, 0)+1
            self.running.pop(iid, None)
            pool = self.downloads.pop(iid, None)
            self.s._monitors.pop(iid, None)
            if failed is None:
                self.workers.pop(iid, None)
            if failed is None or client is failed:
                self.clients.pop(iid, None)
            else:
                client = None
            if failed is None:
                self.lost.pop(iid, None)
            if failed is None or (tunnel and tunnel.client is failed):
                self.s.tunnels.pop(iid, None)
                if failed is not None and tunnel:
                    self.lost[iid] = tunnel
            else:
                tunnel = None
        if pool:
            pool.close()
        if tunnel:
            with suppress(Exception):
                tunnel.close()
        if client is not None and (not tunnel or client is not tunnel.client):
            with suppress(Exception):
                client.close()

    def reset(self):
        with self.s._lock:
            keys = set(self.clients) | set(self.s.tunnels) | set(self.running) | set(self.workers) | set(self.downloads)
        for iid in keys:
            self.forget(iid)

    def confirm(self, iid, info):
        if info["status"] != "running":
            self.forget(iid)
            return
        with self.s._lock:
            previous = self.running.get(iid)
            old = previous[1] if previous else {}
            changed = any(info.get(k) and old.get(k) and info[k] != old[k]
                          for k in ("image_id","ssh_domain","ssh_port"))
        if changed:
            self.forget(iid)
        with self.s._lock:
            # A list response may not include SSH details. Preserve a recent
            # detail response for the independent multi-socket data workers.
            self.running[iid] = time.monotonic(), dict({} if changed else old, **info)

    def info(self, iid, fresh=False):
        with self.s._lock:
            recent = self.running.get(iid)
            live = self.client(iid)
            stale = None
            if live is None:
                stale = self.clients.get(iid) or getattr(self.s.tunnels.get(iid), "client", None)
            if not fresh and recent and time.monotonic()-recent[0] < self.TTL and live is not None:
                return dict(recent[1])
            api = self.s.api
        if stale is not None:
            self.forget(iid, stale)
        info = api.instance(iid)
        self.s.check()
        with self.s._lock:
            if api is not self.s.api:
                raise CloudError("登录状态已改变")
        self.confirm(iid, info)
        if info["status"] != "running":
            with self.s._lock:
                if iid in self.s.known:
                    self.s.known[iid]["status"] = info["status"]
        return info

    def protect_startup(self, iid, task):
        if task.op not in ("perf", "log"):
            return False
        return getattr(self.s._find_task(iid), "op", "") in ("open", "restart_app", "deploy")

    def transfer(self, op, req):
        task = self.s._context.get()
        task.transfer_step = "检查实例与应用目录"
        for attempt in range(2):
            task.isolated = bool(attempt)
            try:
                result = self.s._execute(op, req, None)
                if op == "install_addon":
                    self.invalidate(task.iid)
                return result
            except Exception as exc:
                self.s.check()
                if not connection_error(exc) or not task.transfer_step:
                    raise
                if not attempt:
                    self.s.report(task.transfer_step+" · 正在换用独立 SSH 连接")
                    continue
                detail = ("未能确认上传结果，重试时会先检查云端文件" if task.upload_attempted else
                          "没有传输任何内容，可以直接重试")
                raise ct.TransferBusy(task.transfer_step+" · 线路忙，"+detail) from None

    def acquire(self, info):
        iid = info["id"]
        if getattr(self.s._context.get(), "isolated", False):
            if not info.get("password"):
                info = self.info(iid, fresh=True)
                if info["status"] != "running":
                    raise CloudError("实例未运行")
            self.s.check()
            self.s.active = self.s._connect(info)
            return self.attach(iid, self.s.active)
        with self._gate(iid):
            self.s.check()
            with self.s._lock:
                client = self.client(iid)
                epoch = self.epochs.get(iid, 0)
                task = self.s._context.get()
                if client is None and getattr(self.s._find_task(iid), "op", "") == "release":
                    raise CloudError("实例正在关机")
            if client is None:
                self.s.report("正在连接仙宫云")
                try:
                    client = self.s._connect(info)
                except Exception as exc:
                    if connection_error(exc):
                        raise ct.ChannelFailure("SSH 连接失败") from exc
                    raise
                client._wwy_dial = lambda: self.s._connect(info)
                with self.s._lock:
                    stale = task.cancel.is_set() or epoch != self.epochs.get(iid, 0)
                    if not stale:
                        old = self.clients.get(iid)
                        self.clients[iid] = client
                if stale:
                    client.close()
                    self.s.check()
                    raise CloudError("实例状态已改变，请重试")
                if old is not None and old is not client:
                    with suppress(Exception):
                        old.close()
                if task.op not in ("open", "restart_app"):  # Those build their own tunnel.
                    self.restore(iid, client)
            with self.s._lock:
                self.s.check()
                task.active = client
                task.shared = True
                return self.attach(iid, client)

    def forward(self, iid, client, port):
        """Reuse the local port of a tunnel that dropped, so its open page stays valid."""
        with self.s._lock:
            old = self.lost.pop(iid, None)
        return cloud_mirror.forward(self.s, iid, client, port, old.local if old else 0)

    def restore(self, iid, client):
        """Put a dropped tunnel back on its old local port, so an open page only needs a refresh."""
        with self.s._lock:
            old = self.lost.get(iid)
            if old is None or iid in self.s.tunnels or self.clients.get(iid) is not client:
                return
            try:
                tunnel = self.forward(iid, client, old.port)
            except OSError:
                return
            tunnel.kind = getattr(old, "kind", None)
            self.s.tunnels[iid] = tunnel
            del self.clients[iid]
            image = self.s.ai_instances.get(iid)
        if getattr(old, "ai", None) and image:
            with suppress(Exception):
                self.s.connect_ai(tunnel, iid, image)

    def promoted(self, iid, client):
        with self.s._lock:
            if self.clients.get(iid) is client:
                del self.clients[iid]

    def sample(self, iid):
        s = self.s
        with s._lock:
            if not s.api or not iid:
                return dict(ok=False)
            if iid in s._sampling:
                return dict(ok=False, busy=True)
            job = s._find_task(iid)
            if job and job.op == "release":
                return dict(ok=False, state=job.live_state or "stopping")
            token = s._sampling[iid] = object()
        try:
            result = s.execute("perf", dict(iid=iid))
            with s._lock:
                if s._sampling.get(iid) is token:
                    if result.get("ok"):
                        s._monitors[iid] = s.active
                    return result
            return dict(ok=False)
        except Exception:
            return dict(ok=False)
        finally:
            with s._lock:
                if s._sampling.get(iid) is token:
                    s._sampling.pop(iid, None)

