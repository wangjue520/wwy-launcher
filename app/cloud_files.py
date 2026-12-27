"""Model routing and bidirectional transfers. No shell interpolation or credential forwarding."""
import json
import hashlib
import os
from pathlib import Path
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import threading
import time
import re
import tempfile
import shutil
import uuid
import zipfile
from contextlib import ExitStack, suppress
from urllib.parse import quote
import cloud_folders
import cloud_mirror
import cloud_relay as cr

from cloud_transport import ChannelFailure, CloudError, TransferBusy, relay, oss_relay, remote, tracked

LANES = 48                   # 直传开多少条连接。每条被限在 64 KB/s 左右（日本 → 仙宫云实测），总速度跟着条数涨：12 条 0.7、48 条 3 MB/s
DIALS = 8                    # 同时最多几条在握手：SSH 服务默认同时超过 10 条没登录完就开始拒绝
BLOCK = 1 << 20              # 直传分块最大 1 MiB：谁先传完谁领下一块，收尾不用干等最慢的那条
MIN_BLOCK = 256 << 10        # 小文件切小块，最小 256 KiB（太碎了来回请求反而慢）
MAX_BLOCKS = 8192            # 几十 GB 的文件别切出太长的清单
BUNDLE_FILE_MAX = 32 << 20   # 一次选了多个文件时，这么大以下的打成一个包传（不压缩），云端再拆开
BUNDLE_MAX = 1 << 30         # 一个包最多这么大，超过就分成几个包
BUNDLE_ROLES = ("input",)    # 只打包输入图 / 训练集（图片 + 标注 txt）；模型照旧一个一行，方便单独重试


def block_for(size, connections):
    """直传的块大小：每条连接大约分到 4 块，在 256 KiB～1 MiB 之间；特别大的文件再放大"""
    per = max(-(-size // (max(1, connections) * 4)), MIN_BLOCK)
    per = max(min(per, BLOCK), -(-size // MAX_BLOCKS))
    return -(-per // (64 << 10)) * (64 << 10)


def sync_lanes(size, sizes, width):
    """一批同步里按大小分连接：以前平均分，LoRA 和 7 张样图一起同步时 46 MB 的 LoRA 只有 1 路"""
    total = sum(sizes) or 1
    return max(1, min(width, round(width * size / total)))


def bundles(entries):
    """[(路径, 大小)] → [[路径…]…]：小文件按顺序每满 BUNDLE_MAX 分一个包；单独一个的、大文件不打包"""
    groups, cur, total = [], [], 0
    for path, size in entries:
        if size > BUNDLE_FILE_MAX:
            groups.append([path])
            continue
        if cur and total + size > BUNDLE_MAX:
            groups.append(cur)
            cur, total = [], 0
        cur.append(path)
        total += size
    if cur:
        groups.append(cur)
    return groups
MODEL = (".safetensors", ".ckpt", ".pt", ".pth", ".bin", ".onnx", ".gguf", ".sft")
IMG = (".jpg", ".jpeg", ".png", ".webp", ".bmp")
MEDIA = IMG + (".webm", ".mp4", ".mov", ".mkv", ".avi", ".m4v", ".avif", ".gif", ".wav", ".flac", ".mp3", ".json")
ROLES = {
    "Checkpoint": ("checkpoints", "Stable-diffusion"),
    "DiffusionModel": ("diffusion_models", "Stable-diffusion"),
    "TextEncoder": ("text_encoders", "text_encoder"),
    "LoRA": ("loras", "Lora"), "ControlNet": ("controlnet", "ControlNet"),
    "Embedding": ("embeddings", "../embeddings"), "VAE": ("vae", "VAE"),
    "Upscaler": ("upscale_models", "ESRGAN"),
}


def name_of(name):
    name = str(name)
    if (not name or len(name) > 245 or name.rstrip(". ") != name or
            re.search(r'[\\/:*?"<>|\x00-\x1f]', name) or
            re.match(r"(?i)^(con|prn|aux|nul|com\d|lpt\d)(\.|$)", name)):
        raise CloudError("文件名不安全或无法在本地使用")
    return name


def validate_upload(path, role, name=None):
    path = Path(path)
    name = name_of(name or path.name)
    if role != "input" and role not in ROLES:
        raise CloudError("无法识别模型类型，请手动选择类别")
    allowed = IMG + (".txt", ".json", ".zip") if role == "input" else MODEL
    if not path.is_file() or path.suffix.lower() not in allowed or not name.lower().endswith(allowed):
        raise CloudError("请选择有效的模型、图片或训练集文件")
    size = path.stat().st_size
    if not size:
        raise CloudError("不支持空文件")
    return name, size


def _link(path):
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def plugin_files(path, archive=None, check=lambda: None):
    """Measure and pack with identical exclusions. Never follow directory junctions."""
    if not path.is_dir() or _link(path) or name_of(path.name).startswith((".", "__")):
        raise CloudError("请选择有效的插件文件夹")
    excluded = {".git", "__pycache__", ".venv", "venv", "node_modules"}
    total = 0

    def visit(directory):
        nonlocal total
        for child in directory.iterdir():
            check()
            key = child.name.lower()
            if key in excluded or key.endswith(".pyc") or _link(child):
                continue
            name_of(child.name)
            rel = child.relative_to(path).as_posix()
            if child.is_dir():
                if archive:
                    archive.writestr(rel + "/", b"")
                visit(child)
            elif child.is_file():
                total += child.stat().st_size
                if total > 2 << 30:
                    raise CloudError("插件文件夹不能超过 2 GiB")
                if archive:
                    with child.open("rb") as src, archive.open(rel, "w", force_zip64=True) as dst:
                        while block := src.read(1 << 20):
                            check()
                            dst.write(block)
    visit(path)
    return total


def addon_size(path, addon, kind):
    name_of(path.name)
    if kind not in ("webui", "comfy"):
        raise CloudError("训练器不支持插件或脚本")
    if addon == "plugin":
        return plugin_files(path)
    if path.suffix.lower() != ".py" or not path.is_file() or _link(path):
        raise CloudError("请选择单个 .py 脚本文件")
    size = path.stat().st_size
    if not 0 < size <= 20 << 20:
        raise CloudError("脚本不能为空且不能超过 20 MiB")
    return size


def folder(root, kind, role):
    if role == "output":
        return root + ("/outputs" if kind == "webui" else "/output")
    if role == "plugins":
        if kind == "trainer":
            raise CloudError("训练器不支持节点插件")
        return root + ("/extensions" if kind == "webui" else "/custom_nodes")
    if role == "input":
        return root + {"comfy": "/input", "trainer": "/datasets/WWY", "webui": "/inputs"}[kind]
    if role == "models":
        return root + "/models"
    if role == "Embedding" and kind == "webui":
        return root + "/embeddings"
    if role not in ROLES:
        raise CloudError("无法识别模型类型，请手动选择类别")
    return root + "/models/" + ROLES[role][int(kind == "webui")]


def mkdirs(sftp, path):
    p = ""
    for piece in path.strip("/").split("/"):
        p += "/" + piece
        try:
            sftp.stat(p)
        except FileNotFoundError:
            sftp.mkdir(p)


def bridge(client, app_dir, root, kind, plugins=None):
    dest = (plugins or folder(root, kind, "plugins")) + "/wwy_launcher_bridge"
    source = Path(app_dir)/"assets"/("comfyui" if kind == "comfy" else "webui")/"wwy_launcher_bridge"
    with tracked(client.open_sftp()) as s:
        s.get_channel().settimeout(60)
        for f in source.rglob("*"):
            if f.suffix in (".js", ".py"):
                target = dest + "/" + f.relative_to(source).as_posix()
                mkdirs(s, target.rsplit("/", 1)[0])
                tmp = target + "." + uuid.uuid4().hex
                s.put(str(f), tmp)
                s.posix_rename(tmp, target)


class Files:
    def __init__(self, session, client, root, kind, paths=None, *, connect=None, connections=LANES):
        self.connect = connect
        self.connections = max(1, min(LANES, int(connections)))
        self.paths = paths or {}
        self.session, self.client, self.root, self.kind = session, client, root, kind
        self.report = session.report

    def call(self, op, **kwargs):
        task = self.session._context.get() if hasattr(self.session, "_context") else None
        if getattr(task, "transfer_step", ""):
            task.transfer_step = {"exists": "检查同名文件", "chunks": "检查目录和磁盘空间",
                                  "receive": "云端接收与校验"}.get(op, "")
        try:
            result = remote(self.client, self.report, op, **kwargs)
        except ChannelFailure:
            # The worker did not receive the request.
            raise
        except Exception:
            if task is not None and op == "receive":
                task.upload_attempted = True
            raise
        if op == "receive":
            # 每种传法最后都走到这里：模型放好了，本机界面的列表跟着加上
            with suppress(Exception):
                iid = self.session._context.get().iid
                if iid and (kwargs["dest"].startswith(self.root + "/") or "models" in self.paths):
                    cloud_mirror.front(self.session, iid).placed(kwargs["dest"], self.directory("models"))
        return result

    def directory(self, role):
        if role in self.paths:
            return self.paths[role]
        default = folder(self.root, self.kind, role)
        if "models" in self.paths and default.startswith(self.root+"/models/"):
            return self.paths["models"] + default[len(self.root+"/models"):]
        return default

    def progress(self, done, total):
        now = time.monotonic()
        if not done or not hasattr(self, "_start"):
            self._start, self._initial = now, done
        speed = (done-self._initial)/max(now-self._start, .001)
        rate = ""
        if speed > 0 and now-self._start >= 1:
            rate = " · %.0f KiB/s" % (speed/1024) if speed < 1048576 else " · %.1f MiB/s" % (speed/1048576)
        self.report("多路直传 · 传输 %.1f / %.1f MiB%s" % (done/1048576, total/1048576, rate))

    @staticmethod
    def sources(opt):
        import model_catalog as mc
        # Some older catalog entries only contain HF identifiers. Try the same
        # public repo on ModelScope first. The final SHA, never the name, decides.
        seen = set()
        for key in ("modelscope", "ms", "hf"):
            if key == "hf" and not opt.get("sha256"):
                continue
            for src in opt.get("src", []):
                repo = src.get(key)
                path = src.get("path")
                if not repo or not path:
                    continue
                url = ("https://modelscope.cn/models/" + quote(repo, safe="/")
                       + "/resolve/master/" + quote(path, safe="/"))
                if url not in seen:
                    seen.add(url)
                    yield "魔搭", url, False
        yield from mc.source_urls(opt, ["https://hf-mirror.com", "https://huggingface.co"], True)

    @staticmethod
    def matched(digest):
        import model_catalog as mc
        for m in mc.load()["models"]:
            for v in m["versions"]:
                for comp in v["components"]:
                    for opt in comp["options"]:
                        if str(opt.get("sha256")).lower() == digest:
                            yield from Files.sources(opt)

    def upload(self, path, role, name=None):
        path = Path(path)
        name, size = validate_upload(path, role, name)
        self._transfer(path, role, self.directory(role) + "/" + name, size)

    def upload_bundle(self, paths, role):
        """
        几个小文件打成一个 zip（不压缩）一次多路直传，云端拆开放进目标目录：
        比一个一个传快得多（每个文件都要单独建连接、单独校验，小文件又只能开 1 路）。
        云端已有相同内容的文件跳过；同名但内容不同的不覆盖，列出来。
        """
        paths = [Path(p) for p in paths]
        if len(paths) == 1:
            return self.upload(paths[0], role)
        files, names = [], set()
        for path in paths:
            name, size = validate_upload(path, role)
            if name in names:
                raise CloudError("选的文件里有重名的：" + name)
            names.add(name)
            files.append((path, name, size))
        directory = self.directory(role)
        with tempfile.TemporaryDirectory(prefix="wwy-bundle-") as temp:
            source = Path(temp)/"bundle.zip"
            listing = []
            self.report(f"打包 {len(files)} 个文件")
            with zipfile.ZipFile(source, "w", zipfile.ZIP_STORED) as archive:
                for path, name, size in files:
                    self.session.check()
                    h = hashlib.sha256()
                    with path.open("rb") as f:
                        for chunk in iter(lambda: f.read(4 << 20), b""):
                            h.update(chunk)
                    archive.write(path, name)
                    listing.append([name, size, h.hexdigest()])
            stage = self.root + "/.wwy-upload-" + uuid.uuid4().hex + ".zip"
            self._transfer(source, "input", stage, source.stat().st_size)
        self.session.check()
        self.report("云端拆包")
        result = self.call("unpack_files", stage=stage, dir=directory, files=listing)
        if "models" in self.paths or directory.startswith(self.root + "/models"):
            with suppress(Exception):
                iid = self.session._context.get().iid
                for name in result.get("saved", []):
                    cloud_mirror.front(self.session, iid).placed(directory + "/" + name, self.directory("models"))
        conflicts = result.get("conflicts") or []
        if conflicts:
            raise CloudError(f"已传 {len(result.get('saved', []))} 个；云端已有同名但内容不同的文件，没覆盖："
                             + "、".join(conflicts[:10]) + ("…" if len(conflicts) > 10 else ""))
        return result

    def addon(self, path, addon):
        path = Path(path)
        name = name_of(path.name)
        directory = self.root + "/scripts" if addon == "script" and self.kind == "webui" else self.directory("plugins")
        with tempfile.TemporaryDirectory(prefix="wwy-addon-") as temp:
            if addon == "plugin":
                self.report("打包插件 · " + name)
                source = Path(temp)/"plugin.zip"
                with zipfile.ZipFile(source, "w") as archive:
                    plugin_files(path, archive, self.session.check)
            else:
                addon_size(path, addon, self.kind)
                source = path
            stage = self.root + "/.wwy-upload-" + uuid.uuid4().hex
            self._transfer(source, "input", stage, source.stat().st_size)
            self.session.check()
            return self.call("install_addon", root=self.root, dir=directory, kind=self.kind,
                             name=name, stage=stage, addon=addon)

    def _transfer(self, path, role, dest, size):
        self.settings = self.session.transfer_settings()
        name = path.name
        self.report("计算 SHA-256 · " + name)
        h = hashlib.sha256()
        chunks, block = [], block_for(size, self.connections)
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(block), b""):
                self.session.check()
                h.update(chunk)
                chunks.append(hashlib.sha256(chunk).hexdigest())
        target = dict(dest=dest, size=size, sha=h.hexdigest())
        if self.call("exists", **target)["skip"]:
            self.report("云端已有相同文件 · 跳过 " + name)
            return
        method = self.settings["relay_method"]
        if method == "auto" and role != "input":
            try:
                for label, url, _ in self.matched(target["sha"]):
                    try:
                        self._download(target, url, "目录直下 · " + label)
                        return
                    except CloudError:
                        self.session.check()
            except (KeyError, OSError, ValueError):
                self.report("读取模型目录失败，继续传输")
        if method == "auto" and role == "LoRA" and size >= 10 << 20:
            if self.settings["oss"]:
                method = "oss"
            elif self.settings["hf"] and path.suffix.lower() == ".safetensors":
                method = "hf"
        # 设置页和说明都写着中转只用于 10 MB 以上的 LoRA：图片、训练集、插件不能送去第三方存储
        if (role != "LoRA" or size < 10 << 20
                or method == "hf" and path.suffix.lower() != ".safetensors"):
            method = "direct"
        if method in ("oss", "hf"):
            try:
                self._relay(path, target, method)
                return
            except cr.CleanupError:
                raise
            except Exception:
                self.session.check()
                self.report(cr.LABELS[method] + "不可用，改用多连接直传")
        self.session.check()
        self._direct(path, target, chunks, block)

    def _download(self, target, url, label):
        self.session.check()
        self.report(label + " · 云端下载中")
        part = target["dest"] + "." + uuid.uuid4().hex + ".part"
        self.call("receive", **target, part=part, url=url, route=label)

    def _relay(self, path, target, method):
        self.session.check()
        label = cr.LABELS[method]
        start = time.monotonic()
        result = dict(method=method, label=label)
        size = target["size"] / (1 << 20)

        def finish(url):
            if hasattr(self.session, "_context"):
                self.session._context.get().upload_attempted = True
            sent = time.monotonic()
            result["up_mbps"] = round(size / max(.001, sent-start), 4)
            self.report(f"{label} · 已送至中转站 · {result['up_mbps']:.2f} MB/s")
            self._download(target, url, label)
            result["down_mbps"] = round(size / max(.001, time.monotonic()-sent), 4)

        if not self.settings[method]:
            raise CloudError("请先连接" + label)
        try:
            if method == "oss":
                oss_relay(path, self.settings["oss"], finish, self.report)
            elif method == "hf":
                relay(path, self.settings["hf"], finish, self.report)
        except CloudError as exc:
            if "清理失败" in str(exc):
                raise cr.CleanupError(str(exc)) from None
            raise
        result["total_mbps"] = round(size / max(.001, time.monotonic()-start), 4)
        self.report(f"{label} · 完成 · {result['total_mbps']:.2f} MB/s")
        return result

    def _direct(self, path, target, chunks, block):
        start = time.monotonic()
        size = target["size"]
        part = target["dest"].rsplit("/", 1)[0] + "/.wwy-" + target["sha"] + ".part"
        self.report("多连接直传 · 检查云端断点")
        check = self.call("chunks", **target, part=part, block=block, chunks=chunks)
        if check.get("skip"):
            return
        missing = check["missing"]
        count = min(self.connections, len(missing))
        initial = size - sum(min(block, size - idx*block) for idx in missing)
        todo, busy, sent, alive, broken = deque(missing), 0, 0, count, False
        turn = threading.Condition()
        dialing = threading.BoundedSemaphore(DIALS)
        task = self.session._context.get() if hasattr(self.session, "_context") else None
        attempted = threading.Event()
        label = f"多连接直传（{count} 路）"

        def take():
            """领一块；都领完了但还有别的连接在传就等着，它断了好接手。全部传完返回 None。"""
            nonlocal busy
            with turn:
                while not todo and busy and not broken:
                    turn.wait(.5)
                    self.session.check()
                if broken or not todo:
                    return None
                busy += 1
                return todo.popleft()

        def finished(n):
            # 一块确认写完才算进度：刚交给系统缓冲区的不算，不然一开始就跳到一半
            nonlocal busy, sent
            with turn:
                busy -= 1
                sent += n
                rate = sent / max(.001, time.monotonic()-start) / (1 << 20)
                self.report(f"{label} · 上传 {(initial+sent)/size:.1%} · {rate:.2f} MB/s")
                turn.notify_all()

        def give_back(i):
            nonlocal busy
            with turn:
                busy -= 1
                todo.appendleft(i)
                turn.notify_all()

        def left():
            with turn:
                return not broken and bool(todo or busy)

        def write_parts():
            # One independent TCP transport per worker, recycled across its
            # blocks. Closing each file drains outstanding pipelined writes.
            nonlocal alive, broken
            client = sftp = None
            opened = ExitStack()

            def hang_up():
                nonlocal client, sftp
                if client is not None:
                    self.session.track_worker(client, False)
                    with suppress(Exception):
                        opened.close()
                    with suppress(Exception):
                        client.close()
                client = sftp = None

            def send(i, data):
                with sftp.open(part, "r+b") as out:
                    out.set_pipelined(True)
                    out.seek(i*block)
                    for offset in range(0, len(data), 256 << 10):
                        self.session.check()
                        if not attempted.is_set():
                            attempted.set()
                            if task is not None:
                                task.upload_attempted = True
                        out.write(data[offset:offset+(256 << 10)])

            try:
                with path.open("rb") as f:
                    failures = 0
                    while left():
                        i = None
                        try:
                            # 先连上再领块：连不上的线手里不会攥着一块
                            if client is None:
                                with dialing:
                                    self.session.check()
                                    if not left():
                                        break
                                    client = self.connect()
                                self.session.track_worker(client, True)
                                sftp = opened.enter_context(client.open_sftp())
                                sftp.get_channel().settimeout(90)
                            i = take()
                            if i is None:
                                break
                            f.seek(i*block)
                            data = f.read(block)
                            if hashlib.sha256(data).hexdigest() != chunks[i]:
                                raise CloudError("本机文件在上传过程中发生变化")
                            send(i, data)
                            finished(len(data))
                            failures = 0
                        except CloudError:
                            raise
                        except Exception:
                            hang_up()
                            if i is not None:
                                give_back(i)
                            self.session.check()
                            failures += 1
                            if failures == 3:
                                with turn:
                                    if alive > 1:       # 还有别的连接，让它们传
                                        alive -= 1
                                        return
                                raise TransferBusy("多连接直传 · 线路忙") from None
                            time.sleep(.3 * failures)
            except BaseException:
                with turn:
                    broken = True       # 已经确定失败了，别的连接不用再往下传
                    turn.notify_all()
                raise
            finally:
                hang_up()

        if count:
            self.report(label + " · 正在建立独立 SSH 连接")
            try:
                with ThreadPoolExecutor(max_workers=count) as pool:
                    jobs = [pool.submit(copy_context().run, write_parts) for _ in range(count)]
                    for job in jobs:
                        job.result()
            except TransferBusy:
                self.session.check()
                if not attempted.is_set() and not getattr(task, "upload_attempted", False):
                    raise TransferBusy("建立上传连接失败，没有传输任何内容，可以直接重试") from None
                raise TransferBusy("未能确认上传结果，重试时会先检查云端文件") from None
        self.session.check()
        self.report("多连接直传 · 云端校验 SHA-256")
        self.call("receive", **target, part=part, resume=True)
        speed = round((size-initial) / (1 << 20) / max(.001, time.monotonic()-start), 4)
        self.report(f"{label} · 完成 · {speed:.2f} MB/s")
        return dict(method="direct", label=cr.LABELS["direct"], up_mbps=speed)

    def relay_test(self):
        self.settings = self.session.transfer_settings()
        results, failed = [], []
        # Smaller blocks let a 16 MiB sample exercise every TCP connection.
        block = MIN_BLOCK
        with tempfile.TemporaryDirectory(prefix="wwy-speed-") as tmp:
            path = Path(tmp) / "sample.safetensors"
            h = hashlib.sha256()
            chunks = []
            with path.open("wb") as out:
                for _ in range((16 << 20) // block):
                    data = os.urandom(block)
                    out.write(data)
                    h.update(data)
                    chunks.append(hashlib.sha256(data).hexdigest())
            key = uuid.uuid4().hex
            folder = "/tmp/wwy-speed-" + key
            try:
                self.call("speed_start", key=key)
                for method in ("direct", "oss", "hf"):
                    if method != "direct" and not self.settings[method]:
                        continue
                    self.session.check()
                    target = dict(dest=folder + "/" + method, size=path.stat().st_size, sha=h.hexdigest())
                    try:
                        if method == "direct":
                            row = self._direct(path, target, chunks, block)
                        else:
                            row = self._relay(path, target, method)
                        results.append(row)
                    except cr.CleanupError:
                        raise
                    except Exception:
                        self.session.check()
                        failed.append(method)
            finally:
                try:
                    self.call("speed_clean", key=key)
                except Exception:
                    # Cancellation may have closed the control channel.
                    try:
                        cleanup = self.connect()
                        try:
                            remote(cleanup, lambda _: None, "speed_clean", key=key)
                        finally:
                            cleanup.close()
                    except Exception:
                        raise cr.CleanupError("云端测速目录清理失败，请核对 " + folder) from None
        if not results:
            raise CloudError("测速失败，请检查 SSH 连接与中转权限")
        best = max(results, key=lambda r: r.get("total_mbps", r["up_mbps"]))
        return dict(results=results, best=best["method"], failed=failed)


    def fetch(self, group, rel, local):
        return self.pull(group, rel, local)

    @staticmethod
    def _pull_dest(group, rel, local, filename=None):
        if group not in ("output", "models", "input") or not rel.lower().endswith(MEDIA + MODEL + (".txt", ".zip")):
            raise CloudError("文件类型不支持")
        parts = [name_of(p) for p in rel.split("/")]
        dest = Path(local)/name_of(filename or parts[-1])
        if not dest.parent.is_dir() or dest.exists():
            raise CloudError("请选择有效目录，已有同名文件时不会覆盖")
        return dest

    def pull(self, group, rel, local, max_size=None, expected_stamp=None, filename=None):
        dest = self._pull_dest(group, rel, local, filename)
        rows = self.call("download_info", dir=self.directory(group), files=[(rel, max_size, expected_stamp)],
                         links=group == "models")
        if rel not in rows:
            raise CloudError("文件不存在或仍在写入，请稍后重试")
        self._download_pool().download(rows[rel], dest, self.progress, self.session.check)
        return {"path": str(dest), "message": "取回完成 · " + dest.name}

    def _download_pool(self):
        return self.session.links.pool(self.session._context.get().iid, self.client)

    def sync_outputs(self, directory, limit=8, offset=0, page_size=400, target=None):
        """Copy immutable versions; a local deletion does not delete or reimport the remote original."""
        media = tuple(x for x in MEDIA if x != ".json")
        if self.kind == "trainer":
            media += (".safetensors",)
        page = self.call("list", dir=self.directory("output"), ext=media, limit=page_size, offset=offset, stable=True)
        rows = page["files"]
        directory = Path(directory)
        directory.mkdir(parents=True,exist_ok=True)
        if directory.resolve().parent != directory.parent.resolve():
            raise CloudError("输出目录无效")
        records=directory/".synced"
        records.mkdir(exist_ok=True)
        if records.resolve().parent!=directory.resolve():
            raise CloudError("同步索引路径无效")
        save = Path(target) if target else directory
        if not save.is_dir():
            # An unplugged drive or a deleted folder must not be silently recreated.
            raise CloudError("同步文件夹不存在，请重新选择 · " + str(save))
        # 训练器：一次训练一个文件夹，和本机已有的同名训练分开放
        runs = cloud_folders.Runs(records, directory, save) if target and self.kind == "trainer" else None
        batch, total, more = [], 0, False
        for stamp, rel, size in rows:
            self.session.check()
            if size <= 0 or not rel.lower().endswith(media):
                continue
            try:
                name = name_of(rel.split("/")[-1])
                for part in rel.split("/"):
                    name_of(part)
            except CloudError:
                continue
            key = self._sync_key(rel, stamp, size)
            marker=records/(key+".json")
            if marker.exists():
                continue
            if len(batch) >= limit or (batch and total+size > 256 << 20):
                more = True
                break
            total += size
            if shutil.disk_usage(save).free < total + (2 << 30):
                raise CloudError("本机剩余空间不足，已暂停同步，至少需预留 2 GiB")
            folder, subs = save, rel.split("/")[:-1]
            if runs and subs:
                folder = runs.place(subs.pop(0))
                if not {save.resolve(), directory.resolve(), folder.parent.resolve()}.intersection(folder.resolve().parents):
                    raise CloudError("缓存目录无效")
            top = folder
            for sub in subs:
                folder=folder/sub
                folder.mkdir(exist_ok=True)
                if top.resolve() not in folder.resolve().parents:
                    raise CloudError("缓存目录无效")
            dest=folder/name
            if dest.exists():
                dest=folder/(dest.stem+"_"+key[:10]+dest.suffix)
            if dest.exists():
                continue
            batch.append((rel, size, stamp, dest, marker))

        pending = bool(page.get("pending"))
        metadata = None
        if batch and self.connect:
            metadata = self.call("download_info", dir=self.directory("output"), files=[r[:3] for r in batch])
            pending |= any(row[0] not in metadata for row in batch)
            batch = [row for row in batch if row[0] in metadata]

        record_lock = threading.Lock()

        def copy(row):
            rel, size, stamp, dest, marker = row
            self.session.check()
            if metadata is None:
                self.pull("output", rel, dest.parent, max_size=size, expected_stamp=stamp, filename=dest.name)
            else:
                pool = self._download_pool()
                pool.download(metadata[rel], dest, lambda *_: None, self.session.check,
                              lanes=sync_lanes(size, [r[1] for r in batch], pool.width))
            os.utime(dest, (time.time(), min(time.time(), max(0, float(stamp)))))
            if target and directory not in dest.parents:
                with record_lock:
                    cloud_folders.record(records, dest)
            marker.write_text(json.dumps(dict(path=str(dest), size=size, mtime=dest.stat().st_mtime), ensure_ascii=False),
                              encoding="utf8")

        if batch:
            self.report(f"多路直传 · 同步 {len(batch)} 个输出")
            with ThreadPoolExecutor(min(8, len(batch))) as executor:
                jobs = [executor.submit(copy_context().run, copy, row) for row in batch]
                for job in jobs:
                    job.result()
        return dict(copied=len(batch), more=more or bool(page.get("more")), pending=pending,
                    offset=offset if more else offset+len(rows) if page.get("more") else 0)

    @staticmethod
    def _sync_key(rel, stamp, size):
        return hashlib.sha256(f"{rel}\0{stamp}\0{size}".encode()).hexdigest()[:24]

    def watch_outputs(self, directory, offset, target=None):
        # Always check the newest page first, even when several thousand older
        # files are still being backfilled. A negative cursor means caught up.
        head = self.sync_outputs(directory, page_size=64, target=target)
        # New arrivals shift older rows beyond the first 64. Give backfill
        # a turn even if every poll includes new images.
        turns = self.session.__dict__.setdefault("history_turns", {})
        key = str(directory)
        busy = bool(head.get("copied"))
        if busy:
            turns[key] = turns.get(key, 0) + 1
            if turns[key] < 3 or not head.get("more"):
                # Once caught up, a burst can push unsynced files past row 64.
                return dict(head, offset=max(0, offset) if head.get("more") else offset)
        turns[key] = 0
        if (offset < 0 and not busy) or not head.get("more"):
            return dict(head, more=False, offset=-1)
        history = self.sync_outputs(directory, offset=max(64, offset), target=target)
        return dict(history, copied=head.get("copied", 0)+history.get("copied", 0),
                    offset=history["offset"] if history.get("more") else -1,
                    pending=head.get("pending") or history.get("pending"))

    def catalog(self, items):
        import model_catalog as mc
        seen = set()
        for item in items:
            _, _, comp, opt = mc.resolve(*(item[k] for k in ("model", "version", "comp", "option")))
            name = name_of(opt["file"])
            if name in seen:
                continue
            seen.add(name)
            role = comp.get("role")
            if not role and self.kind == "comfy" and re.fullmatch("models/[a-z0-9_]+", comp.get("folder", "")):
                directory = self.directory("models") + "/" + comp["folder"].split("/",1)[1]
            else:
                directory = self.directory(role)
            dest = directory + "/" + name
            urls = self.sources(opt)
            for label, url, civ in urls:
                self.report("下载 " + name + " · " + label)
                try:
                    self.call("receive", dest=dest, part=dest + "." + uuid.uuid4().hex + ".part",
                              size=opt["size"], sha=opt.get("sha256"), url=url, route="目录直下 · " + label)
                    break
                except CloudError:
                    self.session.check()
                    if civ and role and self.session.owner.cfg.get("civitai_api_key"):
                        self.stage({"name": name, "downloadUrl": url, "hashes": {"SHA256": opt.get("sha256")}}, role)
                        break
            else:
                raise CloudError(name + " 所有来源均失败，请检查云端网络、磁盘和同名文件")

    def stage(self, file, role, lib=False):
        import civitai_downloader as cd
        import liblib_client as lc
        cfg = self.session.owner.cfg
        name = name_of(file["name"])
        if not name.lower().endswith(MODEL):
            raise CloudError("该附件不是支持的模型")
        self.report("本机验证下载权限 · " + name)
        digest = (file.get("hashes") or {}).get("SHA256")
        if digest and not lib and cd._is_civitai_host(file["downloadUrl"]):
            # Never pass account headers or a URL with the original API key to a community image.
            key = cfg.get("civitai_api_key") or ""
            try:
                from urllib.parse import urlsplit
                with cd._get_civitai_stream(file["downloadUrl"], cd._headers(key, file["downloadUrl"]), key) as resp:
                    link = resp.url
                    parsed = urlsplit(link)
                    direct = (resp.status_code == 200 and parsed.scheme == "https" and
                              not cd._is_civitai_host(link) and not parsed.username and
                              (not key or key not in link) and "token=" not in link.lower())
                if direct:
                    dest = self.directory(role) + "/" + name
                    self.report("云端直接下载 · "+name)
                    self.call("receive", dest=dest, part=dest+"."+uuid.uuid4().hex+".part", sha=digest, url=link)
                    return
            except Exception:
                self.session.check()
                self.report("直链不可用，改为本机中转")
        
        with tempfile.TemporaryDirectory(prefix="wwy-stage-") as temp:
            path, ok = cd.download_file(file, temp, None if lib else cfg.get("civitai_api_key"),
                    progress_cb=self.progress, cancel_flag=self.session.cancel.is_set,
                    extra_headers=lc.download_headers(cfg.get("liblib_token", "")) if lib else None)
            if ok is False:
                raise CloudError("本机校验失败，未发送")
            self.upload(path, role, name)

    def website_file(self, index, source, expected):
        import civitai_downloader as cd
        import liblib_client as lc
        api = self.session.owner
        if source != api._download_source:
            raise CloudError("下载来源已改变，请重新获取信息")
        if source == "liblib":
            v = api._liblib_download_info["versions"][index]
            if not api.cfg.get("liblib_token") or not v.get("download_url") or expected != v["file_name"]:
                raise CloudError("请确认 liblib 登录和下载权限并重新获取信息")
            _, label = lc.guess_folder_by_size(v["file_size"], v["file_name"])
            role = next((k for n, k in [("LoRA", "LoRA"), ("编码", "TextEncoder"), ("VAE", "VAE")]
                        if n.lower() in label.lower()), "Checkpoint")
            return ({"name": v["file_name"], "downloadUrl": v["download_url"],
                     "hashes": {"SHA256": v.get("sha256")}, "size": v.get("file_size")}, role, True)
        else:
            info = api._civitai_version_info
            f = info["files"][index]
            if f["name"] != expected:
                raise CloudError("模型信息已改变，请重新获取信息")
            role = f.get("_cloud_role") or cd.file_role(f, info["model_type"], info.get("base_model", ""))
            return (dict(f), role, False)

    def website(self, index, source, expected):
        self.stage(*self.website_file(index, source, expected))

