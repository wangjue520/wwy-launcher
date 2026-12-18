"""给网页递参数：网页挂着取，启动器放进去，不绕云端。
断开的网页不会把参数吞掉；给了却没回执会再给一次（网页按编号去重）。"""
from collections import OrderedDict
import json
import threading
import time

PENDING = 600    # 秒：没人来取的参数留多久
RESEND = 20      # 秒：给了网页却没回执，再给一次


class Mailbox:
    def __init__(self):
        self.cv = threading.Condition()
        self.items, self.acks = OrderedDict(), OrderedDict()
        self.waiting = {}
        self.polled = self.loading = self.opening_until = -1e9

    def open(self):
        with self.cv:
            return bool(self.waiting) or time.monotonic()-self.polled < 2

    def busy_loading(self, within=90):
        with self.cv:
            now = time.monotonic()
            return now < self.opening_until or (self.loading > self.polled and now-self.loading < within)

    def page_requested(self):
        with self.cv:
            self.loading = time.monotonic()
            self.opening_until = -1e9

    def post_load(self, item):
        # Reserve one browser open atomically, before the first page request.
        with self.cv:
            opened, loading = self.open(), self.busy_loading()
            self.put("load", item)
            if not opened and not loading:
                self.opening_until = time.monotonic()+20
            return opened, loading

    def put(self, slot, item):
        with self.cv:
            if slot == "load":
                slot = "load:" + str(item["id"])
            self.items[slot] = dict(item=item, since=time.monotonic(), sent=-1e9)
            self.cv.notify_all()

    def _next(self):
        now = time.monotonic()
        for slot, row in list(self.items.items()):
            if now-row["since"] > PENDING:
                del self.items[slot]
            elif now-row["sent"] > RESEND:
                return slot, row
        return None, None

    def take(self, gone, focus=0, wait=25):
        me, until = object(), time.monotonic()+wait
        with self.cv:
            self.waiting[me] = focus
            self.cv.notify_all()
        connected = False
        try:
            while True:
                # A socket check must never run under the mailbox lock.
                try:
                    if gone():
                        return None
                except (OSError, ValueError):
                    return None
                with self.cv:
                    if max(self.waiting, key=self.waiting.get) is me:
                        slot, row = self._next()
                        if row:
                            connected = True
                            row["sent"] = time.monotonic()
                            if not slot.startswith("load:"):
                                del self.items[slot]
                            return row["item"]
                    left = until-time.monotonic()
                    if left <= 0:
                        connected = True
                        return None
                    self.cv.wait(min(.2, left))
        finally:
            with self.cv:
                self.waiting.pop(me, None)
                if connected:
                    self.polled = time.monotonic()
                    self.opening_until = -1e9
                self.cv.notify_all()

    def ack(self, data):
        key = str(data.get("id") or "")
        with self.cv:
            if not key or not (key in self.acks or any(r["item"].get("id") == key for r in self.items.values())):
                return False
            for slot, row in list(self.items.items()):
                if row["item"].get("id") == key:
                    del self.items[slot]
            self.acks[key] = {k: data[k] for k in ("ok", "text", "missing_nodes", "muted_missing") if k in data}
            while len(self.acks) > 50:
                self.acks.popitem(last=False)
            self.cv.notify_all()
            return True

    def wait_ack(self, key, seconds):
        with self.cv:
            self.cv.wait_for(lambda: key in self.acks, seconds)
            return self.acks.get(key)

    def wait_open(self, seconds):
        with self.cv:
            return bool(self.cv.wait_for(lambda: self.waiting, seconds))


def reply(status, ctype, body, extra=(), head=False):
    reason = {304: "Not Modified", 404: "Not Found", 307: "Temporary Redirect", 503: "Service Unavailable"}.get(status, "OK")
    rows = ["HTTP/1.1 %d %s" % (status, reason), "Content-Type: " + ctype, "Content-Length: %d" % len(body),
            "Connection: close", *extra]
    return "\r\n".join(rows).encode("latin1") + b"\r\n\r\n" + (b"" if head or status == 304 else body)


def reply_json(data):
    return reply(200, "application/json; charset=utf-8", json.dumps(data, ensure_ascii=False).encode(),
                 ["Cache-Control: no-store"])
