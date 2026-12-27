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


class Remembered:
    """启动器重启前连着的通道，只剩端口号：没有监听口，连回去时按这个本机端口重新开。"""

    def __init__(self, local, port, kind=None, ai=False):
        self.local, self.port, self.kind, self.ai = local, port, kind, ai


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
        self.lost = {}            # 断了线、等着连回去的通道：监听的本机端口还开着（重启后补上的只有端口号）
        self.retry = {}           # 实例 -> (下次什么时候再试, 已经试了几次)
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
            gone = suspended = None
            if failed is None:
                gone = self.lost.pop(iid, None)
                self.retry.pop(iid, None)
            if failed is None or (tunnel and tunnel.client is failed):
                self.s.tunnels.pop(iid, None)
                if failed is not None and tunnel:
                    # 只是线路断了：本机端口留着不关，网页的请求先等着，tend() 连回来以后接着走。
                    # 网页不用刷新，地址也不变。
                    self.lost[iid] = suspended = tunnel
            else:
                tunnel = None
        if pool:
            pool.close()
        if gone is not None and gone is not tunnel:
            with suppress(Exception):
                gone.retire()
        if tunnel:
            with suppress(Exception):
                if suspended is tunnel:
                    tunnel.client.close()
                else:
                    tunnel.close()
        if client is not None and (not tunnel or client is not tunnel.client):
            with suppress(Exception):
                client.close()

    def reset(self):
        with self.s._lock:
            keys = (set(self.clients) | set(self.s.tunnels) | set(self.running) | set(self.workers)
                    | set(self.downloads) | set(self.lost))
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
                    if connection_error(exc) and not isinstance(exc, ct.Unreachable):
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
        """本机端口不换。原来的通道还在（断了线的、或者连接换了的）就给它换上新连接，开着的网页不用刷新；
        云端应用换了端口才重建，重建前先让出旧的本机端口，新通道还开在同一个端口上。"""
        with self.s._lock:
            lost = self.lost.pop(iid, None)
            old = lost or self.s.tunnels.get(iid)
            self.retry.pop(iid, None)
        local = getattr(old, "local", 0) if old is not None else 0
        if old is not None and hasattr(old, "revive") and old.port == port and old._closed is False:
            stale = old.client
            old.revive(client)
            if stale is not client:
                with suppress(Exception):
                    stale.close()
            return old
        if lost is not None:              # 还开着的那条由调用方收（open_instance 先让出端口再来建）
            with suppress(Exception):
                lost.retire()
        return cloud_mirror.forward(self.s, iid, client, port, local)

    def restore(self, iid, client):
        """Put a dropped tunnel back on its old local port. The open page keeps working, no refresh needed."""
        with self.s._lock:
            old = self.lost.get(iid)
            if old is None or iid in self.s.tunnels or self.clients.get(iid) is not client:
                return
            relay = getattr(old, "ai", None)
            try:
                tunnel = self.forward(iid, client, old.port)
            except OSError:
                return
            if tunnel is not old:
                tunnel.kind = getattr(old, "kind", None)
            self.s.tunnels[iid] = tunnel
            del self.clients[iid]
            image = self.s.ai_instances.get(iid)
        if relay and image:
            with suppress(Exception):
                self.s.connect_ai(tunnel, iid, image)

    # ---------------- 断线自动连回 ----------------
    TEND = 3            # 每隔几秒看一遍通道
    RETRY = (3, 6, 12, 24, 45, 60)

    def seed(self, items):
        """启动器重启以后：上次连着、现在还在运行的实例，记成「等着连回去」，tend() 会把通道开回原来的本机端口。"""
        saved = cloud_mirror.remembered(self.s)
        with self.s._lock:
            for item in items or []:
                iid = item.get("id")
                if (item.get("status") != "running" or iid not in saved
                        or iid in self.s.tunnels or iid in self.lost):
                    continue
                local, port = saved[iid]
                # 是哪种应用、开没开本机 AI 也要带上，不然连回来以后「发送」、本机界面和 AI 转发都不认得它
                kind = (item.get("profile") or {}).get("kind") or item.get("hint") or None
                self.lost[iid] = Remembered(local, port, kind, iid in self.s.ai_instances)

    def tend(self):
        """看一遍：主连接断了的通道挂起（端口不关），再把挂起的连回去。连不上就隔一会儿再试；
        实例关机了（查到不在运行）才放弃、关掉本机端口。"""
        s = self.s
        with s._lock:
            if not s.api:
                return
            dead = [(iid, t.client) for iid, t in s.tunnels.items() if not ct.connected(t)]
        for iid, client in dead:
            self.forget(iid, client)
        now = time.monotonic()
        with s._lock:
            due = [iid for iid in self.lost
                   if now >= self.retry.get(iid, (0, 0))[0] and s._find_task(iid) is None]
        for iid in due:      # 正在开机 / 重启应用 / 关机的实例由那个操作自己连，这里不抢
            self.reconnect(iid)

    def reconnect(self, iid):
        s = self.s
        task = s.background_task("reconnect", iid)
        try:
            # 读一次性能数据：过程中会重新查实例状态、重建 SSH 连接，并由 restore() 把通道接回原端口
            s.run_background(task, "perf", dict(iid=iid))
        except Exception:
            pass
        with s._lock:
            if iid not in self.lost:
                self.retry.pop(iid, None)
                return iid in s.tunnels
            n = self.retry.get(iid, (0, 0))[1]
            self.retry[iid] = (time.monotonic()+self.RETRY[min(n, len(self.RETRY)-1)], n+1)
        return False

    def tend_forever(self):
        """启动器进程里只起一个。测试里不起（直接调 tend）。"""
        with self.s._lock:
            if getattr(self, "_tending", False):
                return
            self._tending = True
        def loop():
            while True:
                time.sleep(self.TEND)
                with suppress(Exception):
                    self.tend()
        threading.Thread(target=loop, daemon=True, name="cloud-tend").start()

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

