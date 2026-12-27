"""本机界面：云端应用的网页文件存在本机、由启动器提供，线路上只剩参数和结果。

文件来自那台实例本身（不是照着版本猜），按内容指纹比对，只补变化的部分。
插件、脚本、批量节点都还是云端真的在跑，这里不解释也不改写任何参数。
拿不准的一律退回云端原网页：没同步过、应用被别人重启过、清单里没有的地址。
「发送参数」也在这里收发：网页直接向启动器取，不绕云端，所以和开关无关。
"""
import base64
from collections import OrderedDict
from concurrent.futures import Future
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import re
import select
import socket
import tempfile
import threading
import time
from urllib.parse import parse_qs, unquote, urlsplit
import uuid
import zipfile
import zlib

from cloud_mailbox import Mailbox, reply, reply_json
import cloud_transport as ct
from cloud_transport import CloudError

HOST = b"wwy-mirror.invalid"
COMFY_SCAN = 2  # Older manifests could miss the entire frontend package.
WEBUI_SCAN = 2  # Older manifests omitted canvas and Gradio component assets.
KINDS = {"webui": True, "comfy": False, "trainer": True}   # 默认开哪些
BRIDGE = {"webui": ("webui/wwy_launcher_bridge/javascript/wwy_launcher_bridge.js",
                    "wwy_launcher_bridge/javascript/wwy_launcher_bridge.js"),
          "comfy": ("comfyui/wwy_launcher_bridge/web/wwy_bridge.js", "wwy_launcher_bridge/wwy_bridge.js")}
IMAGE = (".png", ".jpg", ".jpeg", ".webp")
MODEL = (".safetensors", ".ckpt", ".pt", ".pth", ".bin", ".onnx", ".gguf", ".sft")
ALIAS = {"unet": "diffusion_models", "clip": "text_encoders"}
EMPTY = {"ckpt_name": "checkpoints", "lora_name": "loras", "vae_name": "vae", "unet_name": "diffusion_models",
         "clip_name": "text_encoders", "clip_name1": "text_encoders", "clip_name2": "text_encoders",
         "control_net_name": "controlnet"}
_lock = threading.RLock()


def _quiet(_text):
    pass


def note(session, text):
    with suppress(Exception):
        session.owner._activity.add("仙宫云", text)


# ---------------- 开关和固定端口 ----------------
def _read(path):
    try:
        data = json.loads(Path(path).read_text("utf8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + "." + uuid.uuid4().hex[:8])
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False), "utf8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def switches(home):
    saved = _read(Path(home)/"mirror.json")
    return {k: bool(saved.get(k, v)) for k, v in KINDS.items()}


def switch(home, kind, enabled):
    if kind not in KINDS:
        raise CloudError("应用类型无效")
    with _lock:
        state = dict(switches(home), **{kind: bool(enabled)})
        _write(Path(home)/"mirror.json", state)
    return state


def forward(session, iid, client, port, local=0):
    """每台实例固定一个本机端口：重启启动器以后，开着的网页和浏览器缓存都还能用。"""
    saved = Path(session.home)/"ports.json"
    local = local or _read(saved).get(iid, 0)
    fixed = (local,) if isinstance(local, int) and 0 < local < 65536 else ()
    tunnel = ct.Forward(client, port, *fixed)
    with _lock:
        ports = _read(saved)
        if ports.get(iid) != tunnel.local:
            with suppress(OSError, TypeError):
                _write(saved, dict(ports, **{iid: tunnel.local}))
        # 云端端口也记下来：启动器重启后不用等人点「打开」，自己把通道连回原来的本机端口
        remote = _read(saved.with_name("tunnels.json"))
        if remote.get(iid) != port:
            with suppress(OSError, TypeError):
                _write(saved.with_name("tunnels.json"), dict(remote, **{iid: port}))
    tunnel.front = front(session, iid)
    tunnel.front.attach(tunnel)
    return tunnel


def remembered(session):
    """上次连过的实例：{实例: (本机端口, 云端端口)}"""
    home = Path(session.home)
    ports, remote = _read(home/"ports.json"), _read(home/"tunnels.json")
    return {iid: (ports.get(iid, 0), port) for iid, port in remote.items()
            if isinstance(port, int) and 0 < port < 65536}


def front(session, iid):
    with _lock:
        rows = session.__dict__.setdefault("fronts", {})
        if iid not in rows:
            rows[iid] = Front(session, iid)
        return rows[iid]


# ---------------- 一台实例的本机界面 ----------------
class Front:
    def __init__(self, session, iid):
        self.session, self.iid = session, iid
        self.folder = Path(session.home)/"mirror"
        self.file = self.folder/(re.sub(r"[^\w-]", "_", iid)+".json")
        self.blobs = self.folder/"blobs"
        self.mail = Mailbox()
        self.tunnel = None
        self.attached = -1e9
        self.listing = None
        self.gate = threading.RLock()      # 同一台实例同时只改一次清单
        self.checking = threading.Lock()
        self.previews = Previews(self)
        self.state = self.serving = self.navigation = None
        self.verified = {}
        self.refreshing = threading.Lock()

    def manifest(self):
        if self.state is None:
            # 并发的首次列表请求必须共用同一份清单，避免后读到的旧值冲掉增量。
            with self.gate:
                if self.state is None:
                    self.state = _read(self.file)
        return self.state

    def _save(self, state):
        _write(self.file, state)
        self.state = state

    def attach(self, tunnel):
        self.tunnel, self.attached = tunnel, time.monotonic()
        self.serving = None
        self.previews = Previews(self)
        self.listing = None

    @property
    def kind(self):
        return getattr(self.tunnel, "kind", None)

    def enabled(self):
        state = self.manifest()
        return (bool(state.get("files")) and self.kind == state.get("kind")
                and switches(self.session.home).get(self.kind, False))

    def _valid(self, sha):
        if not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{32}", sha):
            return False
        try:
            path = self.blobs/sha
            stat = path.stat()
            stamp = stat.st_mtime_ns, stat.st_size, stat.st_ino
            if self.verified.get(sha) != stamp:
                if hashlib.sha256(path.read_bytes()).hexdigest()[:32] != sha:
                    return False
                self.verified[sha] = stamp
            return True
        except OSError:
            return False

    def _complete(self, state):
        if state.get("kind") == "comfy" and state.get("comfy_scan") != COMFY_SCAN:
            return False
        if state.get("kind") == "webui" and state.get("webui_scan") != WEBUI_SCAN:
            return False
        files = state.get("files", {})
        return ("/" in files and all(row[2] and all(self._valid(k) for k in row[2])
                                     for row in files.values())
                and all(self._valid(k) for row in state.get("patched", {}).values() for k in row))

    def body(self, url, state=None):
        state = self.manifest() if state is None else state
        row = state.get("files", {}).get(url)
        if not row:
            return None
        try:
            keys = state.get("patched", {}).get(url) or row[2]
            if keys and all(self._valid(k) for k in keys):
                return b"".join((self.blobs/k).read_bytes() for k in keys)
        except OSError:
            pass
        return None

    # ---- 回答浏览器 ----
    def answer(self, sock, first):
        """处理了就返回 True；返回 False 的请求照旧走隧道。"""
        try:
            data = self._answer(sock, first)
        except BrokenPipeError:
            return True
        except Exception:
            return False
        if data is None:
            return False
        with suppress(OSError):
            sock.sendall(data)
        return True

    def _answer(self, sock, first):
        head, _, rest = first.partition(b"\r\n\r\n")
        lines = head.decode("latin1").split("\r\n")
        fields = lines[0].split(" ")
        if len(fields) != 3 or fields[0] not in ("GET", "HEAD", "POST"):
            return None
        method, parts = fields[0], urlsplit(fields[1])
        headers = {k.strip().lower(): v.strip() for k, _, v in (x.partition(":") for x in lines[1:])}
        if "upgrade" in headers:
            return None
        path = unquote(parts.path)
        if self.kind == "comfy" and path.startswith("/api/"):
            path = path[4:]
        if path.startswith("/wwy_bridge/"):
            try:
                return self._bridge(sock, method, path[12:], parse_qs(parts.query), headers, rest)
            except (OSError, ValueError, EOFError, AttributeError):
                return reply_json(dict(ok=False))
        if method == "POST":
            return None
        if path in ("/", "/index.html"):
            if method == "GET":
                self.mail.page_requested()
            return self._home(method == "HEAD")
        source, suffix = BRIDGE.get(self.kind, ("", None))
        if suffix and path.endswith(suffix) and not parts.query:
            from launcher_api.common import APP_DIR
            with suppress(OSError):
                return reply(200, "text/javascript; charset=utf-8", (Path(APP_DIR)/"assets"/source).read_bytes(),
                             ["Cache-Control: no-store"])
        state = self.manifest()
        if not self.enabled() or "range" in headers:
            return None
        if self.kind == "comfy" and (path == "/object_info" or path.startswith("/object_info/")):
            # Checked against the running application every time, so an open page keeps its quick
            # refresh even after the launcher restarted and has not served that page's home itself.
            return self._object_info(path) if method == "GET" and not parts.query else None
        if not self.serving or self.serving != state.get("id"):
            return None
        if path == "/embeddings":
            return None
        if method == "GET" and headers.get("sec-fetch-dest") == "image":
            query = parse_qs(parts.query)
            # 带 crossorigin 的图不换端口：没有压缩预览时要退回云端原图，那份回应没有跨源头，浏览器会拦下来
            if (headers.get("sec-fetch-mode") == "no-cors" and self.previews.where(path, query)
                    and fields[1].startswith("/") and not fields[1].startswith("//")):
                # Keep long-running image requests off the page's six HTTP/1 sockets.
                lane = self.tunnel.image_lane(self)
                return reply(307, "text/plain", b"", ["Location: " + lane.url + fields[1],
                                                      "Cache-Control: no-store"])
            data = self.previews.get(path, query)
            if data:
                return reply(200, "image/webp", data, ["Cache-Control: no-store"])
        files = state["files"]
        url = path + ("?" + unquote(parts.query) if parts.query else "")
        if url not in files:
            if path.startswith("/file=") or path not in files or not path.endswith((".js", ".mjs", ".css", ".woff2")):
                return None
            url = path
        body = self.body(url, state)
        if body is None:
            self.serving = None
            return None
        if self.kind == "comfy" and url == "/extensions":
            rows = json.loads(body)
            if not any("wwy_launcher_bridge" in str(x) for x in rows):
                body = json.dumps([*rows, "/extensions/wwy_launcher_bridge/wwy_bridge.js"]).encode()
        tag = '"%s"' % hashlib.sha256(body).hexdigest()[:24]
        same = headers.get("if-none-match") == tag
        return reply(304 if same else 200, files[url][1], b"" if same else body,
                     ["Cache-Control: no-cache", "ETag: " + tag], method == "HEAD")

    def _home(self, head):
        # A fallback navigation must also bypass cached scripts until the next
        # verified navigation, even if a background refresh finishes meanwhile.
        with self.gate:
            self.serving = None
            self.navigation = request = object()
            state, tunnel = self.manifest(), self.tunnel
        if not self.enabled() or not self.current():
            return None
        body = self.body("/", state)
        if not body:
            return None
        body = body.replace(HOST, b"127.0.0.1:%d" % self.tunnel.local)
        if self.kind == "webui" and b"wwy_launcher_bridge.js" not in body:
            body = body.replace(b"</head>", b'<script src="/file=extensions/wwy_launcher_bridge/javascript/'
                                b'wwy_launcher_bridge.js" defer></script></head>', 1)
        with self.gate:
            if request is not self.navigation or self.state is not state or self.tunnel is not tunnel:
                return None
            self.serving = state["id"]
        return reply(200, state["files"]["/"][1], body, ["Cache-Control: no-store"], head)

    def _object_info(self, path):
        state = self._lists()
        if not state or self.state is not state:
            return None
        body = self.body("/object_info", state)
        if body is None:
            return None
        if path != "/object_info":
            node = path[len("/object_info/"):]
            info = json.loads(body)
            return reply_json({node: info[node]}) if node in info else None
        return reply(200, "application/json; charset=utf-8", body, ["Cache-Control: no-store"])

    def _lists(self):
        # Only concurrent lookups share a check. A later lookup may see new
        # folder contents even if the model list has not changed.
        with self.gate:
            pending = self.listing
            if pending is None:
                self.listing = check = Future()
        if pending is not None:
            return pending.result(timeout=15)
        result = None
        try:
            result = self._delta()
            return result
        finally:
            with self.gate:
                if self.listing is check:
                    self.listing = None
            check.set_result(result)

    def _delta(self):
        state, url, tunnel = self.manifest(), "/object_info", self.tunnel
        old = state.get("files", {}).get(url)
        if not old or not state.get("id") or not self.enabled():
            return None
        try:
            got = ct.remote(tunnel.client, _quiet, "mirror_delta", port=tunnel.port, url=url,
                            kind=self.kind, root=state["root"], identity=state["id"],
                            have=[k for k in old[2] if self._valid(k)])
            for sha, data in got["pieces"].items():
                self._blob(sha, zlib.decompress(base64.b64decode(data)))
            updated = dict(state, files=dict(state["files"], **{url: got["row"]}), patched={}, digest="")
            if got["row"] != old or state.get("patched"):
                if not isinstance(json.loads(self.body(url, updated)), dict):
                    return False
                with self.gate:
                    if self.state is not state or self.tunnel is not tunnel:
                        return False
                    self._save(updated)
                    state = updated
            return state if self.tunnel is tunnel else None
        except Exception:
            return False

    def _bridge(self, sock, method, name, query, headers, rest):
        if method == "GET" and name == "poll":
            def gone():
                ready, _, _ = select.select([sock], [], [], 0)
                return bool(ready) and not sock.recv(1, socket.MSG_PEEK)
            try:
                focus = float(query.get("t", ["0"])[0])
            except ValueError:
                focus = 0
            return reply_json(dict(ok=True, item=self.mail.take(gone, focus), local=True))
        if method == "GET" and name == "pending":
            return reply_json(dict(ok=True, item=None, poll=True))      # 新版脚本改为挂着取
        if method == "POST" and name == "ack":
            size = int(headers.get("content-length") or 0)
            if not 0 < size <= 4 << 20:
                return reply_json(dict(ok=False))
            body = bytearray(rest)
            while len(body) < size:
                chunk = sock.recv(65536)
                if not chunk:
                    raise EOFError
                body.extend(chunk)
            return reply_json(dict(ok=True, known=self.mail.ack(json.loads(bytes(body[:size])))))
        return None

    # ---- 核对 ----
    def _identity(self, tunnel, state):
        return ct.remote(tunnel.client, _quiet, "mirror_id", kind=self.kind, root=state["root"],
                         port=tunnel.port, home=state.get("home"))["id"]

    def current(self):
        state, tunnel = self.manifest(), self.tunnel
        if not self.checking.acquire(False):
            return False
        try:
            if (state.get("home") and state.get("id") and self._complete(state)
                    and self._identity(tunnel, state) == state["id"]
                    and self.tunnel is tunnel and self.state is state and not getattr(tunnel, "_closed", False)):
                return True
        except Exception:
            return False
        finally:
            self.checking.release()
        if self.refreshing.acquire(False):
            try:
                background(self.session, self.iid)
            except Exception:
                self.refreshing.release()
        return False

    def update(self, client, port, kind, root, output, report, check, force=False):
        with self.checking:
            state, tunnel = self.manifest(), self.tunnel
            complete = (state.get("kind") == kind and state.get("root") == root
                        and state.get("output") == output and state.get("home") and self._complete(state))
            if complete and not force:
                live = ct.remote(client, report, "mirror_id", kind=kind, root=root, port=port,
                                 home=state["home"])["id"]
                if live and live == state.get("id"):
                    return None
            got = ct.remote(client, report, "mirror_scan", kind=kind, root=root, port=port,
                            digest=state.get("digest", "") if complete else "")
            if got.get("same"):
                return None
            self.serving = None
            data = json.loads(zlib.decompress(base64.b64decode(got["data"])))
            files = {unquote(url): row for url, row in data["files"].items()}
            if "/" not in files or not data.get("id"):
                raise CloudError("没有读到应用网页")
            self._collect(client, kind, root, files, report, check)
            old = state.get("files", {}) if complete else {}
            changed = sum(old.get(url) != files.get(url) for url in old.keys() | files.keys())
            new = dict(kind=kind, root=root, output=output, id=data["id"], home=data["home"],
                       digest=got["digest"], files=files, folders=data["folders"], patched={})
            if kind == "webui":
                new["webui_scan"] = WEBUI_SCAN
            elif kind == "comfy":
                new["comfy_scan"] = COMFY_SCAN
            if not self._complete(new) or ct.remote(client, report, "mirror_id", kind=kind, root=root,
                    port=port, home=data["home"])["id"] != data["id"]:
                raise CloudError("应用或界面文件已变化，请重新核对")
            check()
            with self.gate:
                if tunnel is not self.tunnel or self.state is not state:
                    raise CloudError("界面已变化，请重新核对")
                self.serving = None
                self._save(new)
                self.previews = Previews(self)
            self._prune()
            return changed

    def _blob(self, sha, data):
        if not re.fullmatch("[0-9a-f]{32}", sha) or hashlib.sha256(data).hexdigest()[:32] != sha:
            raise CloudError("界面文件校验不通过")
        self.blobs.mkdir(parents=True, exist_ok=True)
        dest = self.blobs/sha
        if not self._valid(sha):
            tmp = dest.with_name(sha + "." + uuid.uuid4().hex[:8])
            tmp.write_bytes(data)
            os.replace(tmp, dest)

    def _seed(self, kind, root, files, have):
        """本机装着同一版的界面文件就直接拿来用，不传。内容指纹一致才算。"""
        for base in _local_roots(self.session.owner, kind):
            packages = [p for p in (base/"venv/Lib/site-packages", base/".venv/Lib/site-packages",
                                    base/"python/Lib/site-packages", base/"python_embeded/Lib/site-packages",
                                    base.parent/"python_embeded/Lib/site-packages") if p.is_dir()]
            for url, (size, _, shas) in files.items():
                if len(shas) != 1 or shas[0] in have or size < 1024:
                    continue
                plain = url.split("?")[0]
                if ".." in plain or "\\" in plain or ":" in plain or plain.startswith("//"):
                    continue
                if plain.startswith("/file="):
                    rel = plain[6:].removeprefix(root + "/")
                    options = [] if rel.startswith("/") or ".." in rel else [base/rel]
                elif kind == "webui":
                    options = [p/"gradio/templates/frontend"/plain[1:] for p in packages]
                elif kind == "comfy":
                    options = [p/"comfyui_frontend_package/static"/plain[1:] for p in packages]
                else:
                    options = [base/"web"/plain[1:]]
                for path in options:
                    with suppress(OSError, CloudError, ValueError):
                        if path.stat().st_size == size:
                            self._blob(shas[0], path.read_bytes())
                            have.add(shas[0])
                            break

    def _collect(self, client, kind, root, files, report, check):
        have = {k for row in files.values() for k in row[2] if self._valid(k)}
        self._seed(kind, root, files, have)
        want = list(dict.fromkeys(s for row in files.values() for s in row[2] if s not in have))
        if not want:
            return
        key = uuid.uuid4().hex
        self.folder.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".wwy-", dir=self.folder) as temp:
            data = Path(temp)/"data"
            try:
                meta = ct.remote(client, report, "mirror_pack", key=key, want=want)
                self._bring(client, key, meta, data, report, check)
            finally:
                with suppress(Exception):
                    ct.remote(client, _quiet, "unpack", key=key)
            with zipfile.ZipFile(data) as archive:
                for sha in want:
                    self._blob(sha, archive.read(sha))

    def _bring(self, client, key, meta, data, report, check):
        def progress(done, size):
            report("多路直传 · 下载界面文件 · %d%% · 共 %.1f MB" % (done*100//max(1, size), size/1048576))

        meta = dict(meta, path="/root/.wwy/packs/" + key + ".zip")
        self.session.links.pool(self.iid, client).download(meta, data, progress, check)

    def _prune(self):
        with _lock, suppress(OSError):
            used = set()
            for path in self.folder.glob("*.json"):
                if path.stat().st_mtime < time.time()-60*86400:
                    path.unlink()        # 两个月没碰过的实例
                    continue
                state = _read(path)
                for row in [r[2] for r in state.get("files", {}).values()] + list(state.get("patched", {}).values()):
                    used.update(row)
            limit = time.time()-86400
            for path in self.blobs.iterdir():
                if path.name not in used and path.stat().st_mtime < limit:
                    path.unlink()

    # ---- 启动器自己放了模型 ----
    def placed(self, dest, models):
        """直接更新本机模型选项。网页刷新时仍须核对批量节点里的图片和文本列表。"""
        if not dest.lower().endswith(MODEL):
            return
        rel = dest.removeprefix(models.rstrip("/") + "/")
        with self.gate:
            state = self.manifest()
            if state.get("kind") == "comfy" and rel != dest and "/" in rel and "/object_info" in state.get("files", {}):
                folder, name = rel.split("/", 1)
                folder = ALIAS.get(folder, folder)
                rows = state["folders"].get(folder, [])
                info = json.loads(self.body("/object_info") or b"{}")
                if name not in rows and add_option(info, folder, rows, name):
                    data = json.dumps(info).encode()
                    sha = hashlib.sha256(data).hexdigest()[:32]
                    self._blob(sha, data)
                    patched = dict(state.get("patched", {}), **{"/object_info": [sha]})
                    self._save(dict(state, patched=patched, digest="",
                                    folders=dict(state["folders"], **{folder: sorted([*rows, name])})))
        self.tell("refresh")

    def tell(self, op):
        if self.mail.open():
            self.mail.put("refresh", dict(id=uuid.uuid4().hex[:12], op=op))


class ImageLane:
    """Only GET for image paths. A failed preview falls through to the original image."""
    def __init__(self, owner):
        self.owner = owner

    def answer(self, sock, first):
        data = reply(404, "text/plain", b"")
        try:
            method, url, _ = first.split(b"\r\n", 1)[0].decode("latin1").split(" ")
            parts = urlsplit(url)
            path, query = unquote(parts.path), parse_qs(parts.query)
            if self.owner.kind == "comfy" and path.startswith("/api/"):
                path = path[4:]
            previews = self.owner.previews
            if method == "GET" and url.startswith("/") and not url.startswith("//") and previews.where(path, query):
                image = previews.get(path, query) if self.owner.serving and self.owner.enabled() else None
                if not image:
                    return False
                data = reply(200, "image/webp", image, ["Cache-Control: no-store",
                             "Access-Control-Allow-Origin: " + self.owner.tunnel.url])
        except Exception:
            pass
        with suppress(OSError):
            sock.sendall(data)
        return True


class Previews:
    """出图先给压缩预览，批量出图时几张并一次取，不占满线路。
    只管网页里的 <img>：下载、拖出来的仍是原图，原图照常同步到输出管理。"""
    BATCH = 4

    def __init__(self, owner):
        self.owner = owner
        self.cv = threading.Lock()
        self.done = OrderedDict()
        self.todo = []
        self.pending = {}
        self.running = 0

    def where(self, path, query):
        o, state = self.owner, self.owner.manifest()
        if o.kind == "webui" and path.startswith("/file=") and path.lower().endswith(IMAGE):
            return None if "/extensions/" in path or "/html/" in path else path[6:]
        if o.kind == "comfy" and path == "/view":
            where = query.get("type", ["output"])[0]
            name, sub = query.get("filename", [""])[0], query.get("subfolder", [""])[0]
            if where in ("output", "temp") and name.lower().endswith(IMAGE) and "channel" not in query:
                base = (state.get("output") if where == "output" else "") or state["root"] + "/" + where
                return "/".join(x for x in (base.rstrip("/"), sub.strip("/"), name) if x)
        return None

    def get(self, path, query):
        target = self.where(path, query)
        if not target:
            return None
        key = target, json.dumps(query, sort_keys=True)
        with self.cv:
            cached = self.done.get(key)
            if cached and time.monotonic()-cached[0] < 3:
                return cached[1]
            pending = self.pending.get(key)
            if pending is None:
                pending = self.pending[key] = Future()
                self.todo.append(key)
                if self.running < 2:
                    self.running += 1
                    threading.Thread(target=self._drain, daemon=True).start()
        try:
            return pending.result(timeout=30)
        except TimeoutError:
            return None

    def _drain(self):
        while True:
            with self.cv:
                if not self.todo:
                    self.running -= 1
                    return
            time.sleep(.04)
            with self.cv:
                batch, self.todo = self.todo[:self.BATCH], self.todo[self.BATCH:]
            if not batch:
                continue
            try:
                got = self._fetch(batch)
            except Exception:
                got = {}
            with self.cv:
                for key in batch:
                    value = got.get(key[0])
                    if value:
                        self.done[key] = time.monotonic(), value
                    self.pending.pop(key).set_result(value)
                while len(self.done) > 60:
                    self.done.popitem(last=False)

    def _fetch(self, batch):
        o = self.owner
        state = o.manifest()
        if o.previews is not self or not o.tunnel or getattr(o.tunnel, "_closed", False):
            return {}
        try:
            got = ct.remote(o.tunnel.client, _quiet, "preview", kind=o.kind, root=state["root"],
                            paths=[k[0] for k in batch], extra=[state.get("output") or ""])
            return {k: base64.b64decode(v, validate=True) for k, v in got["images"].items() if v}
        except Exception:
            return {}


def add_option(info, folder, files, name):
    """把新模型加进每个列着这个目录的下拉框。"""
    known, count = set(files), 0
    for node in info.values():
        for group in ("required", "optional"):
            for key, spec in ((node.get("input") or {}).get(group) or {}).items():
                if not isinstance(spec, list) or not spec:
                    continue
                options = spec[0] if isinstance(spec[0], list) else (
                    spec[1].get("options") if spec[0] == "COMBO" and len(spec) > 1 and isinstance(spec[1], dict)
                    else None)
                if not isinstance(options, list) or name in options:
                    continue
                if known and known.issubset(x for x in options if isinstance(x, str)):
                    places = [i for i, x in enumerate(options) if isinstance(x, str) and x in known]
                    after = [i for i in places if options[i].lower() < name.lower()]
                    options.insert(after[-1]+1 if after else places[0], name)
                    count += 1
                elif not known and not options and EMPTY.get(key) == folder:
                    options.append(name)
                    count += 1
    return count


def _local_roots(owner, kind):
    from launcher_api import library
    import config_manager as cm
    out = []
    with suppress(Exception):
        if kind == "trainer":
            path = owner.cfg.get("lora_trainer_root")
            return [Path(path)] if path else []
        for _, _, cfg in library._all_instance_cfgs(owner):
            path = cfg.get("webui_path")
            if path and bool(cm.is_comfy(cfg)) == (kind == "comfy"):
                out.append(Path(path))
    return out


# ---------------- 会话这边用的入口 ----------------
def prepare(session, iid, client, kind, meta, force=False):
    """打开网页之前：开关开着就把本机界面核对好。失败只影响快慢，不影响能不能用。"""
    if not meta.get("root") or not meta.get("port") or not switches(session.home).get(kind):
        return None
    started = time.monotonic()
    try:
        changed = front(session, iid).update(client, meta["port"], kind, meta["root"],
                                             (meta.get("paths") or {}).get("output") or "",
                                             session.report, session.check, force)
    except Exception as exc:
        front(session, iid).serving = None
        session.check()
        text = type(exc).__name__
        note(session, "本机界面没准备好，先用云端原网页：" + text)
        if force:
            raise CloudError("界面没刷新成功 · " + text) from None
        return None
    if changed:
        note(session, "本机界面更新了 %d 个文件，用时 %.1f 秒" % (changed, time.monotonic()-started))
    return changed


def background(session, iid):
    """应用在别处重启过：后台重新核对，网页下次打开就是新的。"""
    def work():
        try:
            session.run_background(session.background_task("mirror", iid), "mirror_refresh",
                                   dict(iid=iid, quiet=True))
        except Exception:
            pass
        finally:
            item.refreshing.release()
    item = front(session, iid)
    threading.Thread(target=work, daemon=True, name="cloud-mirror-"+iid[-5:]).start()


def refresh(session, iid, client, kind, meta, quiet=False):
    """「刷新界面」按钮。"""
    if not switches(session.home).get(kind):
        raise CloudError("这类应用没开「本机界面」，可在中转与同步设置里打开")
    if not meta.get("port"):
        raise CloudError("应用还没启动好，请先点一键启动")
    changed = prepare(session, iid, client, kind, meta, force=not quiet)
    if not quiet:
        front(session, iid).tell("reload" if changed else "refresh")
    return dict(message="界面已更新 · %d 个文件有变化" % changed if changed else "界面已是最新")


def send(session, iid, tunnel, src):
    """把参数直接递给本机网页。网页开着就用开着的，正在加载就等它，都没有才打开一个。"""
    from launcher_api import send as api_send
    item = front(session, iid)
    box = item.mail
    if not box.open() and not box.busy_loading():
        # 刚重连时网页还在重试，等它一下，别急着再开一个
        box.wait_open(5 if time.monotonic()-item.attached < 12 else 1.5)

    def post(data):
        opened, loading = box.post_load(data)
        return dict(ok=True, clients=int(opened), queued=not opened, loading=loading)

    side = ct.Forward(tunnel.client, tunnel.port, own_link=False)   # 网页还在加载时不跟它抢
    side.front = item
    try:
        target = dict(id=iid, name="仙宫云", ready=True, running=True, url=side.url, page=tunnel.url,
                      post=post, wait=box.wait_ack)
        return api_send._send_impl(session.owner, tunnel.kind, src, iid, "txt2img", target)
    finally:
        side.retire()
