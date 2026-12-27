"""云端前台任务及同一实例的发送排队。"""
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
import threading
import time

import cloud_relay as cr
import cloud_transport as ct
from cloud_transport import CloudError


@dataclass
class Task:
    op: str
    iid: str = ""
    started: int = field(default_factory=lambda: int(time.time()))
    updated: int = 0
    status: str = ""
    live_state: str = ""
    cancel: threading.Event = field(default_factory=threading.Event)
    active: object = None
    shared: bool = False
    workers: set = field(default_factory=set)
    observer: object = None
    restart_phase: str = ""
    deployment: object = None
    isolated: bool = False
    transfer_step: str = ""
    upload_attempted: bool = False

    def snapshot(self):
        return dict(op=self.op, status=self.status, live_state=self.live_state, started=self.started)


class SendQueue:
    TIMEOUT = 20

    def __init__(self, lock):
        self.cv = threading.Condition(lock)
        self.pending = {}

    def wait(self, iid, active):
        # 调用方持有会话锁，直到把任务登记为止。等待时放开锁，让其他实例和查询照常运行。
        if iid not in self.pending and not active(iid):
            return True
        line = self.pending.setdefault(iid, deque())
        ticket = object()
        line.append(ticket)
        try:
            return self.cv.wait_for(lambda: line[0] is ticket and not active(iid), self.TIMEOUT)
        finally:
            line.remove(ticket)
            if not line:
                del self.pending[iid]
            self.cv.notify_all()


class TaskContext:
    """会话里「当前这个线程在替哪个任务干活」的那部分：取消、进度、用完关连接。Session 继承它"""

    @staticmethod
    def background_task(op, iid, observer=None):
        return Task(op, iid, observer=observer)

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
