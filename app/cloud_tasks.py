"""云端前台任务及同一实例的发送排队。"""
from collections import deque
from dataclasses import dataclass, field
import threading
import time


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
