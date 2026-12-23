"""平台的 SSH 入口不通时的第二条路：经 ComfyUI 的网页地址（桥接插件 relay.py）连到实例自己的 SSH。

里面跑的还是原来那条 SSH（照旧验密码、对主机指纹），所以命令、传文件、开网页都不用改。
paramiko 要的是一个真的 socket：给它一对本机 socket 的一头，另一头由一个线程搬到 WebSocket。
"""
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import http.client
import json
import os
import re
import select
import socket
import ssl
import threading
import time

PORTS = (8188, 80, 8189, 7860, 8080, 6006, 8000)      # 作者们常用的 ComfyUI 端口
KEEP = 600                  # 走通过一次，这段时间直接走网页通道，不再每条都先去试坏掉的入口
MISS = 30                   # 没装插件的，这段时间里别反复找
LIMIT = 1 << 20             # 两边各最多攒这么多，再多就先不收
_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

_lock = threading.Lock()
_found = {}                 # 实例 ID → (端口或 0, 到什么时候)
_finding = {}               # 实例 ID → 锁：几十条连接同时拨号时只找一次，也不挡别的实例


def host_for(info, port):
    """https://<实例>-80.container.x-gpu.com → 换成指定端口；没给网页地址就按平台的规律拼"""
    match = re.match(r"https://([a-z0-9]+)-\d+\.([a-z0-9.-]+)", str(info.get("web_url") or ""))
    if match and match[1] == info["id"]:
        return "%s-%d.%s" % (match[1], port, match[2])
    if not re.fullmatch(r"[a-z0-9]{8,40}", str(info["id"])):
        return ""
    return "%s-%d.container.x-gpu.com" % (info["id"], port)


def preferred(iid):
    with _lock:
        port, until = _found.get(iid, (0, 0))
        return bool(port) and time.monotonic() < until


def forget(iid):
    with _lock:
        _found.pop(iid, None)


def _hello(info, port):
    host = host_for(info, port)
    if not host:
        return 0
    conn = http.client.HTTPSConnection(host, timeout=6)
    try:
        conn.request("GET", "/wwy_bridge/hello")
        r = conn.getresponse()
        return port if r.status == 200 and json.loads(r.read(4096)).get("relay") == 1 else 0
    except (OSError, ValueError, AttributeError, http.client.HTTPException):
        return 0
    finally:
        conn.close()


def find(info):
    """桥接插件在哪个端口；没装返回 0。并发拨号时只找一次"""
    iid = info["id"]
    with _lock:
        gate = _finding.setdefault(iid, threading.Lock())
    with gate:
        with _lock:
            port, until = _found.get(iid, (0, 0))
        if time.monotonic() < until:
            return port
        ports = list(dict.fromkeys(p for p in (info.get("app_port"), *PORTS) if p))
        with ThreadPoolExecutor(len(ports)) as pool:
            port = next((p for p in pool.map(lambda p: _hello(info, p), ports) if p), 0)
        with _lock:
            _found[iid] = (port, time.monotonic() + (KEEP if port else MISS))
        return port


def dial(info):
    port = find(info)
    if not port:
        return None
    try:
        return open_ws(host_for(info, port), "/wwy_bridge/ssh")
    except (OSError, ValueError):
        forget(info["id"])
        return None


def upgrade(host, path, port=443, tls=True, timeout=12, headers=None):
    """连上并完成 WebSocket 握手 → (socket, 已经多收到的字节)"""
    extra = "".join("%s: %s\r\n" % row for row in (headers or {}).items())
    sock = socket.create_connection((host, port), timeout=timeout)
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if tls:
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
        key = base64.b64encode(os.urandom(16))
        sock.sendall(("GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n%s\r\n"
                      % (path, host, key.decode(), extra)).encode())
        head = b""
        while b"\r\n\r\n" not in head:
            data = sock.recv(4096)
            if not data or len(head) > 65536:
                raise ConnectionError("网页通道没有应答")
            head += data
        head, rest = head.split(b"\r\n\r\n", 1)
        lines = head.decode("latin-1").split("\r\n")
        fields = {k.strip().lower(): v.strip() for k, _, v in (row.partition(":") for row in lines[1:])}
        want = base64.b64encode(hashlib.sha1(key + _GUID).digest()).decode()
        if lines[0].split(" ")[1:2] != ["101"] or fields.get("sec-websocket-accept") != want:
            raise ConnectionError("网页通道没有打开")
        return sock, rest
    except Exception:
        sock.close()
        raise


def open_ws(host, path, port=443, tls=True, timeout=12):
    sock, rest = upgrade(host, path, port, tls, timeout)
    try:
        near, far = socket.socketpair()
    except Exception:
        sock.close()
        raise
    threading.Thread(target=_Pump(sock, far, rest).run, name="cloud-ws", daemon=True).start()
    return near


def frame(op, data):
    """客户端发出的帧必须带掩码"""
    size = len(data)
    head = bytes([0x80 | op])
    if size < 126:
        head += bytes([0x80 | size])
    elif size < 65536:
        head += bytes([0x80 | 126]) + size.to_bytes(2, "big")
    else:
        head += bytes([0x80 | 127]) + size.to_bytes(8, "big")
    mask = os.urandom(4)
    pad = (mask * (size // 4 + 1))[:size]
    return head + mask + (int.from_bytes(data, "big") ^ int.from_bytes(pad, "big")).to_bytes(size, "big")


def parse(buf):
    """从 buf 里取一帧 → (类型, 内容)；不够一帧返回 None。用掉的字节直接从 buf 里去掉"""
    if len(buf) < 2:
        return None
    size, at = buf[1] & 0x7F, 2
    if buf[1] & 0x80:
        raise ConnectionError("网页通道的数据格式不对")
    if size > 125:
        wide = 2 if size == 126 else 8
        if len(buf) < 2 + wide:
            return None
        size, at = int.from_bytes(buf[2:2+wide], "big"), 2 + wide
    if size > 64 << 20:
        raise ConnectionError("网页通道的数据格式不对")
    if len(buf) < at + size:
        return None
    op, data = buf[0] & 0x0F, bytes(buf[at:at+size])
    del buf[:at+size]
    return op, data


class _Pump:
    """一个线程管两头。TLS 连接不能两个线程同时读写，所以全放在这里用非阻塞方式搬。"""

    def __init__(self, web, app, rest=b""):
        self.web, self.app = web, app
        self.raw = bytearray(rest)       # 网页那头收到、还没拆开的
        self.down = bytearray()          # 拆好、等着交给 paramiko 的
        self.up = bytearray()            # 包好、等着发出去的
        self.closing = False
        self.want_write = False          # TLS 有时读之前要先写
        self.more = False                # 上次没读完就停了：剩下的可能在 TLS 自己的缓冲里，select 看不见

    def run(self):
        try:
            self.web.setblocking(False)
            self.app.setblocking(False)
            self.unpack()
            while True:
                if self.closing and not self.down:
                    return
                reads = []
                if len(self.down) < LIMIT and not self.closing:
                    reads.append(self.web)
                if len(self.up) < LIMIT and not self.closing:
                    reads.append(self.app)
                writes = ([self.web] if self.up or self.want_write else []) + ([self.app] if self.down else [])
                again = self.more and self.web in reads
                ready, able, _ = select.select(reads, writes, [], 0 if again else 30)
                if again or self.web in ready or self.want_write and self.web in able:
                    self.receive()
                if self.app in ready:
                    data = self.app.recv(65536)
                    if not data:
                        return
                    self.up += frame(2, data)
                if self.up:
                    self.send()
                if self.down:
                    try:
                        del self.down[:self.app.send(self.down[:262144])]
                    except BlockingIOError:
                        pass
        except (OSError, ValueError):
            pass
        finally:
            for s in (self.web, self.app):
                try:
                    s.close()
                except OSError:
                    pass

    def receive(self):
        self.want_write, self.more = False, True
        while len(self.down) < LIMIT:
            try:
                data = self.web.recv(65536)
            except (ssl.SSLWantReadError, BlockingIOError):
                self.more = False
                break
            except ssl.SSLWantWriteError:
                self.want_write, self.more = True, False
                break
            if not data:
                self.closing = True
                break
            self.raw += data
            self.unpack()

    def unpack(self):
        while True:
            got = parse(self.raw)
            if got is None:
                return
            op, data = got
            if op in (0, 1, 2):
                self.down += data
            elif op == 8:
                self.closing = True
                return
            elif op == 9:
                self.up += frame(10, data)

    def send(self):
        try:
            # TLS 写到一半要用同一段数据重试，所以每次都从头上取固定的一段
            while self.up:
                del self.up[:self.web.send(bytes(self.up[:65536]))]
        except (ssl.SSLWantWriteError, ssl.SSLWantReadError, BlockingIOError):
            pass
