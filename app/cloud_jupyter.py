"""SSH 进不去时，用这台实例自己的 JupyterLab（仙宫云给的地址和令牌）跑一次云端脚本。

只用来装桥接插件和重启 ComfyUI：装好以后启动器就能走 ComfyUI 的网页通道，不再需要它。
地址带令牌，不写进日志，也不放进网址参数。作者没开 Jupyter 的镜像进不去，直接告诉用户。
"""
import base64
import http.client
import json
import socket
from pathlib import Path
import time
from urllib.parse import parse_qs, urlsplit
import uuid

from cloud_transport import CloudError, page_url
import cloud_ws

# 内核里再开一个干净的 Python：不带 Jupyter 自己的环境变量，免得重启出来的 ComfyUI 画图库报错
RUNNER = '''
import base64, os, subprocess, sys
_env = {k: v for k, v in os.environ.items() if k != "MPLBACKEND" and not k.startswith(("JPY_", "JUPYTER", "PYDEVD_", "IPY"))}
_boot = "import base64,sys; exec(base64.b64decode(sys.stdin.buffer.readline()), {'__name__': '__main__'})"
_p = subprocess.Popen([sys.executable, "-u", "-c", _boot], stdin=subprocess.PIPE,
                      stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd="/", env=_env)
_p.stdin.write(b"%s\\n" + base64.b64decode("%s")); _p.stdin.close()
for _line in _p.stdout:
    print(_line.decode("utf-8", "replace"), end="", flush=True)
_p.wait()
'''


class Jupyter:
    tls = True

    def __init__(self, info, check=lambda: None):
        parts = urlsplit(page_url(info, "jupyter"))       # 没开 Jupyter 在这里就会报「没有开放」
        self.host, self.port = parts.hostname, parts.port or 443
        base = parts.path.rstrip("/")
        for tail in ("/lab", "/tree"):
            base = base.split(tail)[0] if base.endswith(tail) or tail + "/" in base else base
        self.base = base
        token = (parse_qs(parts.query).get("token") or [""])[0]
        self.headers = {"Authorization": "token " + token} if token else {}
        self.check, self.kernel = check, ""

    def __enter__(self):
        row = self._api("POST", "/api/kernels", {})
        self.kernel = str(row.get("id") or "") if isinstance(row, dict) else ""
        if not self.kernel:
            raise CloudError("这台实例的 Jupyter 没有应答")
        return self

    def __exit__(self, *exc):
        try:
            self._api("DELETE", "/api/kernels/" + self.kernel)
        except (CloudError, OSError):
            pass

    def _api(self, method, path, body=None):
        cls = http.client.HTTPSConnection if self.tls else http.client.HTTPConnection
        conn = cls(self.host, self.port, timeout=25)
        try:
            conn.request(method, self.base + path, None if body is None else json.dumps(body),
                         dict(self.headers, **{"Content-Type": "application/json"}))
            r = conn.getresponse()
            data = r.read(1 << 20)
            if r.status in (301, 302, 401, 403):
                raise CloudError("这台实例的 Jupyter 不让进（要密码，或者作者关掉了）")
            if not 200 <= r.status < 300:
                raise CloudError("这台实例的 Jupyter 打不开（HTTP %d）" % r.status)
            return json.loads(data) if data else {}
        except (ValueError, http.client.HTTPException) as exc:
            raise CloudError("这台实例的 Jupyter 没有正常应答") from exc
        finally:
            conn.close()

    def run(self, op, timeout=130, report=lambda text: None, **kwargs):
        """跑一次 cloud_worker.py，跟走 SSH 时的参数、返回值、报错都一样"""
        source = Path(__file__).with_name("cloud_worker.py").read_bytes().replace(b"\r\n", b"\n")
        code = RUNNER % tuple(base64.b64encode(x).decode() for x in (source, json.dumps(dict(op=op, **kwargs)).encode()))
        sock, rest = cloud_ws.upgrade(self.host, self.base + "/api/kernels/%s/channels" % self.kernel, self.port,
                                      self.tls, headers=self.headers)
        mid = uuid.uuid4().hex
        try:
            sock.sendall(cloud_ws.frame(1, json.dumps(dict(
                channel="shell", metadata={}, parent_header={}, buffers=[],
                header=dict(msg_id=mid, username="wwy", session=mid, msg_type="execute_request", version="5.3", date=""),
                content=dict(code=code, silent=False, store_history=False, user_expressions={},
                             allow_stdin=False, stop_on_error=True))).encode()))
            return self._read(sock, bytearray(rest), mid, time.monotonic()+timeout, report)
        finally:
            sock.close()

    def _read(self, sock, buf, mid, until, report):
        text = ""
        parts = bytearray()
        sock.settimeout(2)
        while time.monotonic() < until:
            self.check()
            got = cloud_ws.parse(buf)
            if got is None:
                try:
                    data = sock.recv(65536)
                except socket.timeout:
                    continue
                if not data:
                    raise ConnectionError("Jupyter 断开了")
                buf += data
                continue
            op, data = got
            if op == 9:
                sock.sendall(cloud_ws.frame(10, data))
            if op == 8:
                raise ConnectionError("Jupyter 断开了")
            if op not in (0, 1, 2):
                continue
            parts += data
            try:
                msg = json.loads(parts)
            except ValueError:               # 一条消息可能分好几帧
                continue
            parts.clear()
            if (msg.get("parent_header") or {}).get("msg_id") != mid:
                continue
            content = msg.get("content") or {}
            kind = msg.get("msg_type") or (msg.get("header") or {}).get("msg_type")
            if kind == "error":
                raise CloudError("云端脚本没有跑起来（%s）" % str(content.get("ename"))[:60])
            if kind == "stream" and content.get("name") == "stdout":
                text += content.get("text") or ""
                *lines, text = text.split("\n")
                for line in lines:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if "error" in row:
                        raise CloudError(str(row["error"])[:240])
                    if "result" in row:
                        return row["result"]
                    report(str(row.get("progress", ""))[:240])
            if kind == "status" and content.get("execution_state") == "idle":
                raise CloudError("云端脚本没有返回结果")
        raise CloudError("云端没有在时间内应答")
