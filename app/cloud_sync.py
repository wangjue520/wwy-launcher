"""Independent output watchers, sharing only the per-instance copy gate with manual sync."""
import re
import threading
import time
from contextlib import suppress

from cloud_transport import CloudError


class Watches:
    initial_delay = 1.5

    def __init__(self, session):
        self.s = session
        self.states = {}
        self.tasks = {}
        self.gates = {}

    def gate(self, iid):
        with self.s._lock:
            return self.gates.setdefault(iid, threading.Lock())

    def _state(self, iid, state, text, copied=0):
        self.states[iid] = dict(state=state, text=text, last=time.time())
        with suppress(Exception):
            self.s.owner._emit("cloud_sync", "update", iid=iid, state=state, text=text, copied=copied)

    def snapshot(self):
        with self.s._lock:
            return dict(ok=True, instances={k:dict(v) for k,v in self.states.items()})

    def _detach(self, iid):
        task = self.tasks.pop(iid, None)
        if task:
            task.cancel.set()
        self._state(iid, "off", "已停止同步")
        return task

    def stop(self, iid=None):
        with self.s._lock:
            keys = list(self.tasks) if iid is None else [iid]
            tasks = [self._detach(key) for key in keys]
        for task in tasks:
            if task:
                self.s.close_task(task)

    def _eligible(self, iid):
        s = self.s
        item = s.known.get(iid, {})
        profile = s.bindings.get(iid) or item.get("profile") or {}
        return (s.api and re.fullmatch("[a-zA-Z0-9_-]{1,100}", iid)
                and item.get("status") == "running" and item.get("hint") != "other_trainer"
                and profile.get("kind") in ("comfy", "webui", "trainer")
                and getattr(s._find_task(iid), "op", "") != "release"
                and not (s.home/"sync.disabled").exists())

    def reconcile(self):
        detached = []
        with self.s._lock:
            keys = set(self.tasks) | set(self.s.known)
            for iid in keys:
                if self._eligible(iid):
                    if iid not in self.tasks:
                        task = self.tasks[iid] = self.s.background_task("watch", iid)
                        self._state(iid, "idle", "等待同步")
                        threading.Thread(target=self._loop, args=(task,), daemon=True,
                                         name="cloud-sync-"+iid[-5:]).start()
                elif iid in self.tasks:
                    detached.append(self._detach(iid))
                elif iid not in self.states:
                    self._state(iid, "off", "未启用同步或实例未运行")
        for task in detached:
            self.s.close_task(task)

    def manual(self, req):
        iid = req["iid"]
        gate = self.gate(iid)
        while not gate.acquire(timeout=.5):      # 后台同步可能正占着：等的时候也要能取消
            self.s.check()
        try:
            self.s.check()
            result = self.s.execute("sync_outputs", req)
            copied = result.get("copied", 0)
            if copied:
                self.s.owner.outputs_scan()
                with self.s._lock:
                    self._state(iid, "idle", f"已同步 {copied} 个输出", copied)
            return result
        finally:
            gate.release()

    def _loop(self, task):
        iid = task.iid
        delay, offset, failures = self.initial_delay, 0, 0
        rescan = time.monotonic()+900
        try:
            while not task.cancel.wait(delay):
                with self.s._lock:
                    if task.cancel.is_set() or not self._eligible(iid):
                        break
                    self._state(iid, "syncing", "正在同步输出")
                try:
                    with self.gate(iid):
                        if task.cancel.is_set():
                            break
                        if offset < 0 and time.monotonic() >= rescan:
                            offset, rescan = 0, time.monotonic()+900
                        result = self.s.run_background(task, "sync_outputs", dict(iid=iid, offset=offset))
                    copied = result.get("copied", 0)
                    offset = result.get("offset", 0)
                    failures = 0
                    delay = 3 if copied or result.get("pending") or result.get("more") else 8
                    if copied:
                        self.s.owner.outputs_scan()
                    with self.s._lock:
                        if not task.cancel.is_set():
                            text = f"多路直传 · 已同步 {copied} 个输出" if copied else "输出已同步"
                            self._state(iid, "idle", text, copied)
                except Exception as exc:
                    failures += 1
                    delay = min(60, failures*30)
                    with self.s._lock:
                        if task.cancel.is_set() or task.live_state == "stopped":
                            break
                        text = str(exc) if isinstance(exc, CloudError) else "输出同步失败 · " + type(exc).__name__
                        self._state(iid, "error", f"{text}，{delay} 秒后重试")
        finally:
            with self.s._lock:
                if self.tasks.get(iid) is task:
                    self._detach(iid)
            self.s.close_task(task)
