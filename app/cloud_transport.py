"""仙宫云 HTTPS、SSH 通道、私有 HF 临时仓库。访问令牌从不发送到镜像。"""
import base64
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from functools import lru_cache
import ctypes
from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import select
import shlex
import socketserver
import threading
import time
import uuid
from urllib.parse import unquote, urlencode, urlsplit, urlunsplit

import requests


class CloudError(Exception):
    pass


class TransferBusy(CloudError):
    """A retryable transfer that cannot repeat a deployment or addon installation."""


def protect(data, decrypt=False):
    """Windows DPAPI，限定当前 Windows 用户。"""
    from ctypes import wintypes as w

    class Blob(ctypes.Structure):
        _fields_ = [("size", w.DWORD), ("ptr", ctypes.POINTER(ctypes.c_char))]

    src = Blob(len(data), ctypes.create_string_buffer(data))
    dst = Blob()
    lib = ctypes.windll.crypt32
    fn = lib.CryptUnprotectData if decrypt else lib.CryptProtectData
    if not fn(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dst)):
        raise CloudError("无法使用当前 Windows 用户解密或保存凭据")
    try:
        return ctypes.string_at(dst.ptr, dst.size)
    finally:
        ctypes.windll.kernel32.LocalFree(dst.ptr)


def page_url(info, page):
    """The platform's own pages. The address carries a token, so it never reaches the UI or logs."""
    names = {"jupyter": "Jupyter", "xgcos": "仙宫云 OS"}
    if page not in names:
        raise CloudError("未知页面")
    if info["status"] != "running":
        raise CloudError("实例未运行，请先启动实例")
    url = str(info.get(page + "_url") or "").strip()
    if url and "://" not in url:
        url = "https://" + url
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise CloudError("这个镜像没有开放 " + names[page])
    token = str(info.get(page + "_token") or "")
    if token and "token=" not in parts.query:
        query = "&".join(filter(None, [parts.query, urlencode({"token": token})]))
        parts = parts._replace(path=parts.path or "/", query=query)
    return urlunsplit(parts)


class XGC:
    def __init__(self, token):
        self.token = token

    def call(self, path, body=None):
        try:
            with requests.Session() as s:
                # No automatic proxy retry on billable operations.
                s.trust_env = False
                r = s.request("GET" if body is None else "POST",
                              "https://api.xiangongyun.com/open/" + path,
                              headers={"Authorization": "Bearer " + self.token}, json=body,
                              allow_redirects=False, timeout=(8, 35))
                if not 200 <= r.status_code < 300:
                    raise CloudError(f"仙宫云 HTTP {r.status_code}，请先刷新核对实例状态")
                d = r.json()
        except (requests.RequestException, ValueError, UnicodeError):
            raise CloudError("仙宫云连接或响应异常，请先刷新核对实例，避免重复计费") from None
        if not isinstance(d, dict) or (d.get("code") not in (0, "0") and d.get("success") is not True) or d.get("success") is False:
            msg = str(d.get("msg", "")) if isinstance(d, dict) else ""
            raise CloudError("仙宫云拒绝请求：" + msg.replace(self.token, "***")[:180])
        return d["data"] if isinstance(d.get("data"), dict) else d

    def balance(self):
        """账户余额（元）。"""
        value = self.call("balance").get("balance")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or abs(value) == float("inf"):
            raise CloudError("仙宫云没有返回余额")
        return float(value)

    def instance(self, iid):
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", iid):
            raise CloudError("请先选择实例")
        info = self.call("instance/" + iid)
        info = info.get("instance", info)
        if info.get("id") != iid:
            raise CloudError("实例信息与选择不符，请刷新")
        return info


def connect(info, pins, save):
    """先走平台的 SSH 入口；不通而且云端装了桥接插件，就改走 ComfyUI 的网页地址。"""
    import cloud_ws
    direct = bool(info.get("ssh_domain") and int(info.get("ssh_port") or 0))
    if not info.get("password"):
        raise CloudError("实例尚未提供 SSH 密码。请确认实例已启动，且启用了密码登录。")
    first = None
    if direct and not cloud_ws.preferred(info["id"]):
        try:
            return _login(info, pins, save)
        except Exception as exc:
            if not _down(exc):
                raise
            first = exc
    sock = cloud_ws.dial(info)
    if sock is not None:
        try:
            client = _login(info, pins, save, sock)
            client._wwy_web = True             # 这条通道靠 ComfyUI 自己撑着，停它之前要另想办法
            return client
        except Exception as exc:
            if not _down(exc):
                raise
            cloud_ws.forget(info["id"])
            first = first or exc
    if first is None and direct:                # 记着走网页通道，可它没了：再试试平台的入口
        try:
            return _login(info, pins, save)
        except Exception as exc:
            if not _down(exc):
                raise
            first = exc
    raise Unreachable(("平台的 SSH 入口现在连不上" if direct else "这个镜像没有开放 SSH 入口")
                      + "。ComfyUI 镜像可以装桥接插件改走网页通道（实例管理 → 安装桥接插件）"
                      + ("，或者过几分钟再试" if direct else "")) from first


def _down(exc):
    """网络 / 入口的问题，值得换一条路；密码不对、指纹变了不算"""
    import paramiko
    return (not isinstance(exc, (CloudError, paramiko.AuthenticationException, paramiko.BadHostKeyException))
            and isinstance(exc, (OSError, EOFError, paramiko.SSHException)))


def _login(info, pins, save, sock=None):
    import paramiko
    host = str(info.get("ssh_domain") or info["id"])
    port = int(info.get("ssh_port") or 22)
    key_id = info["id"]

    class Pin(paramiko.MissingHostKeyPolicy):
        def missing_host_key(self, client, hostname, key):
            self.value = base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode()
            if pins.get(key_id, self.value) != self.value:
                raise CloudError("SSH 主机指纹改变，已停止连接。请通过仙宫云核实后重新绑定。")

    client = paramiko.SSHClient()
    policy = Pin()
    client.set_missing_host_key_policy(policy)
    try:
        client.connect(host, port=port, username=info.get("ssh_user") or "root",
                       password=info["password"], timeout=10, banner_timeout=14, auth_timeout=12,
                       allow_agent=False, look_for_keys=False, **({"sock": sock} if sock else {}))
        if key_id not in pins:
            pins[key_id] = policy.value
            save()
        client.get_transport().set_keepalive(25)
        with suppress(Exception):      # 网页的小请求别被攒包拖住
            import socket
            client.get_transport().sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        watch_traffic(client)
        return client
    except Exception:
        client.close()
        raise


tracker = ContextVar("cloud_channels", default=None)
_PYTHON = ('for p in /root/miniconda3/bin/python /opt/conda/bin/python /usr/bin/python3 python3; '
           'do if command -v "$p" >/dev/null; then exec "$p" -u ')


@contextmanager
def tracked(resource, *, cleanup=False):
    """Close only this task's channel on cancellation, never the whole transport."""
    track = None if cleanup else tracker.get()
    with resource as channel:
        if track:
            track(resource, True)
        try:
            yield channel
        finally:
            if track:
                track(resource, False)


@lru_cache(maxsize=1)
def _source(path, modified):
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    return data, digest, "/root/.wwy/worker-" + digest[:12] + ".py"


class Worker:
    def __init__(self):
        self.lock = threading.Lock()
        self.digest = ""
        self.inline = False
        self.revision = 0

    def install(self, client, data, digest, dest, failed_revision=None):
        with self.lock:
            # Multiple channels may simultaneously notice a missing file.
            # A repair by any one of them satisfies all older probes.
            if self.inline or (self.digest == digest and failed_revision != self.revision):
                return self.revision
            tmp = dest + "." + uuid.uuid4().hex
            try:
                with tracked(client.open_sftp()) as sftp:
                    sftp.get_channel().settimeout(15)
                    with suppress(OSError):
                        sftp.mkdir("/root/.wwy", mode=0o700)
                    try:
                        with sftp.open(tmp, "wx") as out:
                            out.write(data)
                        sftp.posix_rename(tmp, dest)
                    except Exception:
                        with suppress(Exception):
                            sftp.remove(tmp)
                        raise
                self.digest = digest
                self.revision += 1
            except OSError as exc:
                if isinstance(exc, (ConnectionError, TimeoutError)):
                    raise
                self.inline = True
            return self.revision


class ChannelFailure(ConnectionError):
    """No request bytes have reached the worker."""


class Unreachable(ChannelFailure):
    """连不上实例，文字可以直接给用户看。"""


_QUICK = "ready", "perf", "mirror_id"
_SLOW = "forge", "plugin", "install_addon", "ad_models", "mirror_scan", "mirror_pack"
_MISSING = object()  # A successful JSON null must never cause a replay.


def transfer_text(text, token=""):
    # Signed requests may be echoed in an HTTP error, including URL-encoded.
    for value in (text, unquote(text), unquote(unquote(text))):
        if (token and token in value) or re.search(r"(?i)https?://|[?&][^\s=]+=", value):
            return "中转请求失败（已隐藏敏感信息）"
    return text


def _invoke(client, command, report, op, kwargs):
    try:
        ch = client.get_transport().open_session(timeout=5 if op in _QUICK else 12)
    except Exception as exc:
        raise ChannelFailure("SSH 通道不可用") from exc
    with tracked(ch, cleanup=op=="speed_clean"):
        try:
            timeout = 7 if op in _QUICK else 390 if op in _SLOW else 130
            ch.settimeout({"preview": 25, "mirror_delta": 12}.get(op, timeout))
            ch.exec_command(command)
        except Exception as exc:
            # The worker reads its entire request from stdin. Until sendall
            # begins, the application operation cannot have run.
            raise ChannelFailure("SSH 无法启动工作进程") from exc
        ch.sendall(json.dumps(dict(op=op, **kwargs)).encode())
        ch.shutdown_write()
        stream = ch.makefile("rb")
        for _ in range(86400):
            line = stream.readline(2 << 20)
            if not line:
                raise EOFError("SSH 通道已断开")
            data = json.loads(line)
            if data.get("worker_missing"):
                return _MISSING
            if "error" in data:
                message = str(data["error"])
                if kwargs.get("url"):
                    message = transfer_text(message)
                raise CloudError(message + "（云端 " + op + "）")
            if "result" in data:
                return data["result"]
            message = str(data.get("progress", ""))
            report((transfer_text(message) if kwargs.get("url") else message)[:240])
    raise CloudError("镜像未能运行连接脚本，请检查 Linux Python 3 环境")


def remote(client, report, op, **kwargs):
    path = Path(__file__).with_name("cloud_worker.py")
    data, digest, dest = _source(path, path.stat().st_mtime_ns)
    worker = getattr(client, "_wwy_worker", None)
    if not isinstance(worker, Worker):
        worker = client._wwy_worker = Worker()
    revision = worker.install(client, data, digest, dest)
    # Check in the same SSH command. A missing/corrupt file never consumes a
    # request, so a repair is safe for mutations as well as reads.
    # Compare only the digest. sha256sum can mark the filename with " *" or "  ".
    command = (f'if sum=$(sha256sum {dest} 2>/dev/null) && [ "${{sum%% *}}" = "{digest}" ]; then '
               + _PYTHON + dest + """; fi; done; else cat >/dev/null; echo '{"worker_missing":true}'; fi""")
    for attempt in range(2):
        if worker.inline:
            break
        result = _invoke(client, command, report, op, kwargs)
        if result is not _MISSING:
            return result
        if attempt == 0:
            worker.install(client, data, digest, dest, failed_revision=revision)
    worker.inline = True
    return _invoke(client, _PYTHON + "-c " + shlex.quote(data.decode("utf8")) + "; fi; done", report, op, kwargs)


def watch_traffic(client):
    """Remember when the remote last sent anything, to tell busy from broken."""
    packets = client.get_transport().packetizer
    read = packets.read_message

    def seen():
        message = read()
        client._wwy_seen = time.monotonic()
        return message

    packets.read_message = seen


def busy(client, within=20):
    """A probe timed out, yet bytes keep arriving: the link is saturated, not dead."""
    if not alive(client):
        return False
    # Pages have a connection of their own. It fills the same line.
    rows = [getattr(c, "_wwy_seen", None) for c in [client, *vars(client).get("_wwy_pages", [])]]
    return any(isinstance(seen, float) and time.monotonic()-seen < within for seen in rows)


def alive(client):
    try:
        transport = client.get_transport() if client is not None else None
        return bool(transport and transport.is_active())
    except (OSError, EOFError, AttributeError):
        return False


def connected(tunnel):
    try:
        transport = tunnel.client.get_transport() if tunnel else None
        return bool(transport and transport.is_active())
    except (OSError, EOFError):
        return False


def _first_request(sock):
    """Keep the SSH transport, not an idle HTTP/1.x socket (WinError 10053).

    Each regular request gets a fresh channel. Leave upgrades, TLS and body bytes
    untouched. Never retry a partially transmitted POST.
    """
    data = bytearray()
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(65536)
        if not chunk:
            return bytes(data)
        data.extend(chunk)
        if not (65 <= data[0] <= 90) or len(data) > 131072:
            return bytes(data)
    head, body = bytes(data).split(b"\r\n\r\n", 1)
    lines = head.split(b"\r\n")
    if not lines[0].endswith((b" HTTP/1.1", b" HTTP/1.0")):
        return bytes(data)
    if any(line.lower().startswith(b"upgrade:") for line in lines):
        return bytes(data)
    headers = [line for line in lines if not line.lower().startswith(b"connection:")]
    return b"\r\n".join(headers) + b"\r\nConnection: close\r\n\r\n" + body


def _response_chunk(pending, data):
    """Some HTTP/1.1 servers close after the body without echoing Connection.
    Tell the browser before it returns the socket to its pool. Pass 1xx through.
    """
    if pending is None:
        return None, data
    pending.extend(data)
    send = bytearray()
    while b"\r\n\r\n" in pending:
        head, body = bytes(pending).split(b"\r\n\r\n", 1)
        lines = head.split(b"\r\n")
        fields = lines[0].split()
        if len(fields) < 2 or not fields[0].startswith(b"HTTP/1.") or fields[1] == b"101":
            return None, bytes(send + pending)
        if fields[1].startswith(b"1"):
            send.extend(head + b"\r\n\r\n")
            pending = bytearray(body)
            continue
        headers = [line for line in lines if not line.lower().startswith(b"connection:")]
        send.extend(b"\r\n".join(headers) + b"\r\nConnection: close\r\n\r\n" + body)
        return None, bytes(send)
    if len(pending) > 131072:
        return None, bytes(send + pending)
    return pending, bytes(send)


class Forward(socketserver.ThreadingTCPServer):
    daemon_threads = True
    request_queue_size = 64
    HOLD = 25          # 线路断了的时候，网页请求最多等这么多秒再回 503：短暂掉线网页上看不出来
    SPARE = 60         # 预先开好的通道最多留这么多秒（0 = 不预开）。开通道要等云端回一次话，
                       # 提前开好，网页请求来了直接发，少等一个来回（隔着海时一个来回就是一百多毫秒）

    def __init__(self, client, port, local=0, own_link=True):
        self.client = client
        self.port = port
        self._dial = vars(client).get("_wwy_dial") if own_link else None
        self._web = [None]*4
        self._web_lock = threading.Lock()
        self._locks = [threading.Lock() for _ in self._web]
        self._loads, self._next = [0]*4, 0
        self._spares, self._filling = [None]*4, [False]*4
        if self._dial:
            client._wwy_pages = self._web
        self._web_retry = 0
        self._lane = None
        self._lane_lock = threading.Lock()
        self._closed = False
        self.front = None      # Answers what this PC already has. See cloud_mirror.
        answered = self.answered

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                replied = False
                try:
                    self.request.settimeout(30)
                    first = _first_request(self.request)
                    if not first:
                        return
                    if answered(self.request, first):
                        return
                    self.request.settimeout(None)
                    # 预开的通道万一已经被云端关了：还没收到任何回应、也没转发过别的字节的读请求，
                    # 换一条新开的通道再发一次。POST 之类不重发（不能让云端把同一件事做两遍）。
                    again = first.startswith((b"GET ", b"HEAD ")) and first.endswith(b"\r\n\r\n")
                    for fresh in (False, True):
                        more, spare = False, []
                        try:
                            with self.server.channel(self.client_address, fresh, spare) as ch:
                                pending = bytearray() if b"\r\nConnection: close\r\n\r\n" in first else None
                                ch.sendall(first)
                                while True:
                                    ready, _, _ = select.select([self.request, ch], [], [], 60)
                                    if not ready and getattr(ch, "closed", False):
                                        raise EOFError
                                    for src in ready:
                                        data = src.recv(65536)
                                        if not data:
                                            if src is ch and not replied:
                                                raise EOFError
                                            return
                                        if src is self.request:
                                            more = True
                                            ch.sendall(data)
                                        else:
                                            pending, data = _response_chunk(pending, data)
                                            if data:
                                                replied = True
                                                self.request.sendall(data)
                        except Exception:
                            if fresh or replied or more or not (again and spare):
                                raise
                except Exception:
                    if not replied:
                        from cloud_mailbox import reply
                        with suppress(OSError):
                            self.request.sendall(reply(503, "text/plain; charset=utf-8",
                                "云端应用的连接断了，启动器正在自动重连。稍等一下再操作即可，不用刷新页面。".encode(), ["Cache-Control: no-store"]))

        try:
            super().__init__(("127.0.0.1", local), Handler)
        except OSError:
            if not local:
                raise
            super().__init__(("127.0.0.1", 0), Handler)
        self.local = self.server_address[1]
        self.url = "http://127.0.0.1:" + str(self.local)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def image_lane(self, owner):
        from cloud_mirror import ImageLane
        with self._lane_lock:
            if self._closed:
                raise CloudError("通道已关闭")
            if self._lane is None:
                self._lane = Forward(self.client, self.port, own_link=False)
                self._lane.front = ImageLane(owner)
                self._lane.channel = self.channel
            return self._lane

    @contextmanager
    def channel(self, address, fresh=False, spare=None):
        # Prefer idle lanes, including when other lanes hold long polls.
        with self._web_lock:
            # 一样闲的线路里先挑有备用通道的：一个接一个来的请求都能直接发
            i = min(range(4), key=lambda k: (self._loads[k], fresh or self._spares[k] is None, (k-self._next) % 4))
            self._next = (i+1) % 4
            self._loads[i] += 1
        try:
            channel = None if fresh else self._spare(i)
            if spare is not None and channel is not None:
                spare.append(True)       # 告诉调用方：这条是预开的，可能已经失效
            channel = channel or self._open(i, address)
            self._prepare(i)
            with channel:
                yield channel
        finally:
            with self._web_lock:
                self._loads[i] -= 1

    def _spare(self, i):
        """拿这条线路上预先开好的通道；太旧的、已经被关掉的、线路已经断了的不用。"""
        with self._web_lock:
            item, self._spares[i] = self._spares[i], None
        if item is None:
            return None
        channel, transport, born = item
        try:
            if (time.monotonic()-born < self.SPARE and transport.is_active()
                    and not getattr(channel, "closed", False) and not getattr(channel, "eof_received", False)):
                return channel
        except Exception:
            pass
        with suppress(Exception):
            channel.close()
        return None

    def _prepare(self, i):
        """后台给这条线路再开一条备用通道，下一个请求直接用。"""
        with self._web_lock:
            if self._closed or self.SPARE <= 0 or self._filling[i] or self._spares[i] is not None:
                return
            self._filling[i] = True

        def work():
            channel = None
            try:
                transport = self.link(i)
                channel = transport.open_channel("direct-tcpip", ("127.0.0.1", self.port), ("127.0.0.1", 0), timeout=15)
                with self._web_lock:
                    if not self._closed and self._spares[i] is None:
                        self._spares[i], channel = (channel, transport, time.monotonic()), None
            except Exception:
                pass          # 应用没起来、线路断了：不预开，请求来了照老办法现开
            finally:
                with self._web_lock:
                    self._filling[i] = False
                if channel is not None:
                    with suppress(Exception):
                        channel.close()
        threading.Thread(target=work, daemon=True, name="cloud-spare").start()

    def _drop_spares(self):
        with self._web_lock:
            items, self._spares[:] = [x for x in self._spares if x], [None]*4
        for channel, _, _ in items:
            with suppress(Exception):
                channel.close()

    def _open(self, i, address):
        """还没发出任何字节：线路断了就等它连回来（主连接由 Connections.tend 换新，网页线路自己重拨）"""
        deadline = time.monotonic() + self.HOLD
        while True:
            try:
                tr = self.link(i)
                try:
                    return tr.open_channel("direct-tcpip", ("127.0.0.1", self.port), address, timeout=15)
                except Exception:
                    # No bytes sent yet. Do not close other channels on an active lane.
                    if not self._dial or tr is self.client.get_transport():
                        raise
                    retry = self.link(i) if not tr.is_active() else self.client.get_transport()
                    return retry.open_channel("direct-tcpip", ("127.0.0.1", self.port), address, timeout=15)
            except CloudError:
                raise
            except Exception:
                if self._closed or time.monotonic() >= deadline:
                    raise
                time.sleep(1)

    def revive(self, client):
        """主连接断了以后换上新的：监听的本机端口不动，开着的网页不用刷新、地址也不变"""
        with self._lane_lock:
            if self._closed:
                raise CloudError("通道已关闭")
            relay, self.ai = getattr(self, "ai", None), None
            self.client = client
            if self._lane is not None:
                self._lane.client = client
        dial = vars(client).get("_wwy_dial")
        if dial:
            self._dial = dial
            client._wwy_pages = self._web
        self._web_retry = 0
        self._drop_spares()
        if relay:
            with suppress(Exception):
                relay.close()

    def answered(self, sock, first):
        if self.front is None:
            return False
        if getattr(self.front, "tunnel", self) is not self and self._dial:
            return False
        return self.front.answer(sock, first)

    def link(self, i=0):
        if not self._dial:
            return self.client.get_transport()
        with self._locks[i]:
            if self._closed:
                raise CloudError("通道已关闭")
            if alive(self._web[i]):
                return self._web[i].get_transport()
            if time.monotonic() < self._web_retry:
                return self.client.get_transport()
            try:
                client = self._dial()
            except Exception:
                self._web_retry = time.monotonic()+5
                return self.client.get_transport()
            with self._web_lock:
                if self._closed:
                    client.close()
                    raise CloudError("通道已关闭")
                old, self._web[i] = self._web[i], client
            if old is not None:
                with suppress(Exception):
                    old.close()
            return client.get_transport()

    def retire(self):
        if getattr(self, "ai", None):
            self.ai.close()
        with self._lane_lock:
            if self._closed:
                return
            self._closed = True
            lane, self._lane = self._lane, None
        if lane:
            lane.retire()
        self.shutdown()
        self.server_close()
        self._drop_spares()
        with self._web_lock:
            clients = self._web[:]
            self._web[:] = [None]*4
        for client in clients:
            if client is not None:
                with suppress(Exception):
                    client.close()

    def close(self):
        try:
            self.retire()
        finally:
            self.client.close()


def oss_relay(path, config, receive, report):
    import alibabacloud_oss_v2 as oss
    cfg = oss.config.load_default()
    cfg.region = config["region"]
    cfg.endpoint = "https://oss-" + cfg.region + ".aliyuncs.com"
    cfg.credentials_provider = oss.credentials.StaticCredentialsProvider(config["key"], config["secret"])
    api = oss.Client(cfg)
    obj = dict(bucket=config["bucket"], key="wwy-transfer/" + uuid.uuid4().hex)
    report("正在分片上传至 OSS · " + obj["key"])
    uploader = api.uploader(part_size=8 << 20, parallel_num=4, leave_parts_on_error=False)
    uploader.upload_file(oss.PutObjectRequest(**obj, acl="private", forbid_overwrite=True), str(path))
    try:
        signed = api.presign(oss.GetObjectRequest(**obj), expires=timedelta(minutes=30))
        receive(signed.url)
    finally:
        try:
            api.delete_object(oss.DeleteObjectRequest(**obj))
        except Exception:
            raise CloudError("OSS 临时对象清理失败，请核对 " + obj["key"]) from None


def relay(path, token, receive, report):
    """One private, random model repo per transfer. Give Linux only a time-limited download URL."""
    from huggingface_hub import HfApi, constants
    # 不走 Xet：它的上传服务器离国内 / 日本都远，同一个 46 MB 文件实测 0.4 MB/s，走普通上传 2.7～4.3 MB/s
    constants.HF_HUB_DISABLE_XET = True
    api = HfApi(endpoint="https://huggingface.co", token=token)
    repo = None
    try:
        report("正在创建 HF 私有临时仓库")
        repo = api.create_repo(repo_id="wwy-transfer-" + uuid.uuid4().hex, private=True, exist_ok=False).repo_id
        report("上传至私有仓库 · " + repo)
        api.upload_file(path_or_fileobj=str(path), path_in_repo="payload.safetensors", repo_id=repo)
        with requests.get("https://huggingface.co/" + repo + "/resolve/main/payload.safetensors",
                          headers={"Authorization": "Bearer " + token}, allow_redirects=False,
                          stream=True, timeout=30) as r:
            signed = r.headers.get("Location", "")
            host = urlsplit(signed).hostname or ""
            if not r.is_redirect or not signed.startswith("https://") or not host.endswith(
                    (".hf.co", ".huggingface.co", ".amazonaws.com")) or token in signed:
                raise CloudError("HF 没有返回临时下载地址")
        receive(signed)
    finally:
        if repo:
            try:
                api.delete_repo(repo_id=repo)
            except Exception:
                raise CloudError("HF 临时仓库清理失败，请手动核对并清理 " + repo) from None

