"""Per-instance transfer workers. Only local descriptors, never credentials or URLs, go to disk."""
from contextlib import contextmanager, suppress
import json
import os
from pathlib import Path
import re
import shutil
import threading
import time
import uuid

import cloud_files as cf
import cloud_relay as cr
from cloud_transport import CloudError, TransferBusy

OPS = {"queue_add", "queue_list", "queue_cancel", "queue_retry", "queue_clear", "queue_move", "queue_resume"}
LEGACY = {"upload", "catalog", "website"}
ENDED = {"done", "failed", "canceled"}
INTERRUPTED = "启动器重启，传输中断，可重试"


def public(row):
    out = {k: v for k, v in row.items() if not k.startswith("_")}
    role = (row.get("_args") or {}).get("role")
    return dict(out, role=role) if role else out        # 界面上区分传的是模型还是图片 / 训练集


def progress(row, message):
    row["message"] = message
    rate = re.search(r"([\d.]+) (KiB|MiB|MB)/s", message)
    percent = re.search(r"上传 ([\d.]+)%", message)
    volume = re.search(r"(?:传输|云端下载) ([\d.]+) / ([\d.]+) M", message)
    row["speed"] = int(float(rate[1]) * (1024 if rate[2] == "KiB" else 1048576)) if rate else 0
    if percent:
        row["progress"] = min(1, float(percent[1])/100)
    elif volume:
        done, total = (int(float(x)*1048576) for x in volume.groups())
        if total and not row["size"]:
            row["size"] = total
        row["progress"] = min(1, done / (total or row["size"] or max(1, done)))
    row["done_bytes"] = int(row["progress"]*row["size"])
    row["eta"] = int((row["size"]-row["done_bytes"])/row["speed"]) if row["speed"] else 0


def describe(session, kind, req, app):
    import model_catalog as mc
    if kind not in LEGACY | {"plugin", "script", "pull"}:
        raise CloudError("不支持的传输类型")
    if kind == "pull":
        entries = req.get("items") or [req.get("rel")]
    elif kind in ("plugin", "script"):
        entries = [req.get("path")]
    else:
        entries = req.get("paths" if kind == "upload" else "items")
    if not isinstance(entries, (tuple, list)) or not entries:
        raise CloudError("请先选择要传输的文件或条目")
    files = cf.Files(session, None, "", app)
    if kind == "upload" and len(entries) > 1 and req.get("role") in cf.BUNDLE_ROLES:
        # 一次选了多个文件：小文件打成包一起传（一个包一行），大文件照旧一个一行
        sized = []
        for value in entries:
            if not isinstance(value, (str, Path)) or not value:
                raise CloudError("请选择本地文件或文件夹")
            path = Path(value).absolute()
            sized.append((str(path), cf.validate_upload(path, req.get("role"))[1]))
        sizes = dict(sized)
        for group in cf.bundles(sized):
            if len(group) == 1:
                continue
            args = {"iid": req["iid"], "connections": max(1, min(cf.LANES, int(req.get("connections", cf.LANES)))),
                    "paths": group, "role": req["role"], "bundle": True}
            name = f"{cf.name_of(Path(group[0]).name)} 等 {len(group)} 个文件（打包上传）"
            yield dict(id=uuid.uuid4().hex, iid=req["iid"], kind=kind, name=name,
                       size=sum(sizes[p] for p in group), added=time.time(), _args=args, _app=app)
        entries = [g[0] for g in cf.bundles(sized) if len(g) == 1]
    for value in entries:
        args = {"iid": req["iid"], "connections": max(1, min(cf.LANES, int(req.get("connections", cf.LANES))))}
        if kind == "pull":
            dest = files._pull_dest(req["group"], value, req["local"])
            name, size = dest.name, 0
            args.update(group=req["group"], rel=value, local=str(dest.parent.absolute()))
        elif kind == "catalog":
            item = {k: value[k] for k in ("model", "version", "comp", "option")}
            try:
                _, _, comp, opt = mc.resolve(*item.values())
            except mc.CatalogError as exc:
                raise CloudError(str(exc)) from None
            if not (app == "comfy" and not comp.get("role") and re.fullmatch("models/[a-z0-9_]+", comp.get("folder", ""))):
                files.directory(comp.get("role"))
            name, size = cf.name_of(opt["file"]), opt.get("size") or 0
            args.update(items=[item])
        elif kind == "website":
            index, name = value
            source = req.get("source")
            if (source not in ("civitai", "liblib") or type(index) != int or index < 0
                    or not cf.name_of(name).lower().endswith(cf.MODEL)):
                raise CloudError("网站模型条目无效，请重新获取信息")
            file, role, lib = files.website_file(index, source, name)
            if role not in cf.ROLES or not file.get("downloadUrl"):
                raise CloudError("模型类别或下载信息无效")
            size = file.get("size") or float(file.get("sizeKB") or 0)*1024
            args.update(items=[[index, name]], source=source, _website=(file, role, lib))
        else:
            if not isinstance(value, (str, Path)) or not value:
                raise CloudError("请选择本地文件或文件夹")
            path = Path(value).absolute()
            name = cf.name_of(path.name)
            if kind == "upload":
                name, size = cf.validate_upload(path, req.get("role"))
                args.update(paths=[str(path)], role=req["role"])
            else:
                size = cf.addon_size(path, kind, app)
                args.update(path=str(path))
        yield dict(id=uuid.uuid4().hex, iid=req["iid"], kind=kind, name=name, size=max(0, int(size)),
                   added=time.time(), _args=args, _app=app)


class Transfers:
    def __init__(self, session):
        self.s = session
        self.path = session.home/"queue.json"
        self.cv = threading.Condition()
        self.rows = []
        self.workers = set()
        self.active = {}
        self.paused = set()
        self.epochs = {}
        self.staging = set()
        self.warning = ""
        if self.path.exists():
            try:
                self.rows = json.loads(self.path.read_text(encoding="utf8"))["items"]
                if not isinstance(self.rows, list):
                    raise ValueError()
                for row in self.rows:
                    if (row["kind"] not in LEGACY | {"plugin", "script", "pull"} or row["iid"] != row["_args"]["iid"]
                            or not isinstance(row["_args"], dict) or row["_app"] not in ("comfy","webui","trainer")):
                        raise ValueError()
                    row["_args"].pop("connections", None)     # 旧版存的 12 条，按现在的条数来
                    if row["status"] in ("queued", "running"):
                        self.paused.add(row["iid"])
                    if row["status"] == "running":
                        self._finish(row, "failed", INTERRUPTED)
                self._save()
            except OSError:
                self.warning = "无法读写传输队列，请检查磁盘和目录权限"
            except (ValueError, KeyError, TypeError, AttributeError):
                self.rows = []
                self.warning = "队列文件损坏，已尝试保留原文件"
                with suppress(OSError):
                    self.path.rename(self.path.with_suffix(".invalid-" + uuid.uuid4().hex))
        if not self.warning:
            self.sweep()

    @contextmanager
    def stage(self):
        """内置浏览器下载后要传到云端的文件先放这里；队列里还有没传完的记录指着它就不删"""
        folder = self.path.parent/"browser"/uuid.uuid4().hex
        folder.mkdir(parents=True)
        with self.cv:
            self.staging.add(folder.name)
        try:
            yield str(folder)
        finally:
            with self.cv:
                self.staging.discard(folder.name)
            self.sweep()

    def sweep(self):
        root = self.path.parent/"browser"
        with self.cv:
            used = set(self.staging)
            for r in self.rows:
                if r["status"] != "done":
                    used.update(Path(p).parent.name for p in r["_args"].get("paths") or [])
            with suppress(OSError):
                for folder in list(root.iterdir()):
                    if folder.name not in used:
                        shutil.rmtree(folder, ignore_errors=True)

    def _save(self):
        keep = sorted((r for r in self.rows if r["status"] == "done"), key=lambda r:r["finished"])
        expired = {r["id"] for r in keep[:-100]}
        self.rows[:] = [r for r in self.rows if r["id"] not in expired]
        items = []
        for r in self.rows:
            args = {k:v for k,v in r["_args"].items() if not k.startswith("_")}
            items.append(dict(public(r), _args=args, _app=r["_app"]))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(items=items), ensure_ascii=False), encoding="utf8")
        os.replace(tmp, self.path)

    def _emit(self, rows):
        with suppress(Exception):
            self.s.owner._emit("cloud_queue", "update", items=[public(r) for r in rows],
                                paused=sorted(self.paused), warning=self.warning)

    def _changed(self, rows):
        self.cv.notify_all()
        try:
            self._save()
            self.warning = ""
        except OSError:
            # Cancellation/close must still run, even on a full disk. Do not
            # start more transfers if we cannot checkpoint the next item.
            self.warning = "无法保存传输队列，请检查磁盘空间或目录权限后继续"
            self.paused.update(r["iid"] for r in self.rows if r["status"] not in ENDED)
            for r in rows:
                r["warning"] = r["warning"] or self.warning
        self._emit(rows)

    def _flush(self, row):
        with self.cv:
            row.pop("_timer", None)
            if row["status"] == "running":
                self._emit([row])
                row["_sent"] = time.monotonic()

    def _progress(self, row, text):
        with self.cv:
            if row["status"] != "running":
                return
            progress(row, text.removeprefix("[" + row["iid"][-5:] + "] "))
            now = time.monotonic()
            if "_timer" not in row:
                delay = .5 - (now - row.get("_sent", -1))
                if delay <= 0:
                    self._flush(row)
                else:
                    timer = row["_timer"] = threading.Timer(delay, self._flush, args=(row,))
                    timer.daemon = True
                    timer.start()
            observer = row.get("_observer")
        if observer:
            observer(text)

    @staticmethod
    def _finish(row, status, error="", result=None):
        result = result or {}
        if status == "done":
            row.update(done_bytes=row["size"], progress=1)
        row.update(status=status, error=error, finished=time.time(), speed=0, eta=0,
                   warning=result.get("warning", ""), message=result.get("message") or error or "传输完成")
        timer = row.pop("_timer", None)
        if timer:
            timer.cancel()
        row.pop("_observer", None)
        row["_args"].pop("_website", None)

    def _find(self, key):
        for row in self.rows:
            if row["id"] == key:
                return row
        raise CloudError("未找到传输任务")

    def _check(self, iid):
        with self.s._lock:
            if not self.s.api:
                raise CloudError("请先登录仙宫云")
            if not (self.s.bindings.get(iid) or self.s.known.get(iid, {}).get("profile")):
                raise CloudError("请先绑定实例并保存高级选项")
            self.s.local_profile(iid)
        info = self.s.links.info(iid)
        if info["status"] != "running":
            raise CloudError("实例未运行，请先启动实例")
        return self.s.profile(info, {})["kind"]

    def _start(self, iid):
        if iid in self.workers or iid in self.paused:
            return
        self.workers.add(iid)
        with self.s._lock:
            self.s._readers += 1
        threading.Thread(target=self._run, args=(iid,), name="cloud-queue-"+iid[-5:], daemon=True).start()

    def _run(self, iid):
        try:
            while True:
                with self.cv:
                    row = next((r for r in self.rows if r["iid"] == iid and r["status"] == "queued"), None)
                    if not row or iid in self.paused:
                        return
                    task = self.s.background_task("queue", iid, lambda text: self._progress(row, text))
                    self.active[iid] = (row, task)
                    row.update(status="running", message="正在准备传输")
                    self._changed([row])
                    if self.warning:
                        self._finish(row, "failed", self.warning)
                        self._emit([row])
                        return
                result, error, lost = {}, "", False
                try:
                    op = row["kind"]
                    args = dict(row["_args"])
                    if op in ("plugin", "script"):
                        args["addon"] = op
                        op = "install_addon"
                    for delay in (5, 15, None):
                        try:
                            result = self.s.run_background(task, op, dict(args, kind=row["_app"]))
                            break
                        except TransferBusy:
                            if delay is None or task.cancel.is_set():
                                raise
                            self._progress(row, "线路忙，稍后自动重试")
                            if task.cancel.wait(delay):
                                raise
                except Exception as exc:
                    error = str(exc) if isinstance(exc, CloudError) else "传输失败 · " + type(exc).__name__
                    lost = (isinstance(exc, (ConnectionError, EOFError, TimeoutError))
                            or type(exc).__module__.startswith("paramiko")
                            or any(x in error for x in ("SSH", "请先启动实例", "仙宫云连接", "重试失败", "未能运行连接脚本", "实例未运行")))
                    if lost:
                        error = "连接中断，请确认实例已运行并继续队列 · " + error
                    if isinstance(exc, cr.CleanupError):
                        # 文件已经传到，只是中转/测速的临时文件没清掉：算完成，带提示
                        result, error, lost = dict(warning=error), "", False
                with self.cv:
                    self.active.pop(iid, None)
                    if task.cancel.is_set():
                        if row["status"] == "canceled" and (not result.get("warning") or row not in self.rows):
                            self.cv.notify_all()
                            continue
                        self._finish(row, "canceled", row["error"] or "已取消", result)
                    else:
                        if lost:
                            self.paused.add(iid)
                        self._finish(row, "failed" if error else "done", error, result)
                    self._changed([row])
        finally:
            with self.cv:
                self.workers.discard(iid)
                self.active.pop(iid, None)
                self.sweep()
                if any(r["iid"] == iid and r["status"] == "queued" for r in self.rows):
                    self._start(iid)
                with self.s._lock:
                    self.s._readers -= 1
                self.cv.notify_all()

    def suspend(self):
        """停掉正在传的，排着的留在队列里等用户继续。返回正在跑的任务，由调用方取消"""
        with self.cv:
            self.paused.update(r["iid"] for r in self.rows if r["status"] in ("queued", "running"))
            return [task for _row, task in self.active.values()]

    def cancel(self, iid, key=None):
        task = None
        with self.cv:
            if key is None:
                self.epochs[iid] = self.epochs.get(iid, 0)+1
                self.paused.discard(iid)
            rows = [r for r in self.rows if r["iid"] == iid and r["status"] not in ENDED
                    and (key is None or r["id"] == key)]
            for row in rows:
                if row["status"] == "running":
                    task = self.active[iid][1]
                    task.cancel.set()
                self._finish(row, "canceled", "实例已关机" if key is None else "已取消")
            if rows:
                self._changed(rows)
        if task:
            self.s.close_task(task)

    def _enqueue(self, op, req, observer):
        iid = req.get("iid")
        retry = None
        with self.cv:
            if op == "queue_retry":
                retry = self._find(req.get("id"))
                iid = retry["iid"]
                if retry["status"] not in ("failed", "canceled"):
                    raise CloudError("只能重试已失败或取消的任务")
                req = dict(retry["_args"], kind=retry["kind"])
            if not iid:
                raise CloudError("请先选择实例")
            epoch = self.epochs.get(iid, 0)
        app = self._check(iid)
        kind = op if op in LEGACY else req.get("kind")
        rows = [] if op == "queue_resume" else list(describe(self.s, kind, req, app))
        with self.cv:
            with self.s._lock:
                if epoch != self.epochs.get(iid, 0) or getattr(self.s._find_task(iid), "op", "") == "release":
                    raise CloudError("实例已关机")
            if op in LEGACY and iid in self.paused:
                raise CloudError("队列已暂停，请先继续队列")
            before = list(self.rows)
            if retry:
                if retry not in self.rows or retry["status"] not in ("failed", "canceled"):
                    raise CloudError("任务状态已改变，请稍后重试")
                rows[0]["id"] = retry["id"]
                self.rows.remove(retry)
            for row in rows:
                row.update(done_bytes=0, progress=0, speed=0, eta=0, message="等待传输", error="",
                           status="queued", finished=0, warning="", _observer=observer)
            self.rows.extend(rows)
            if op in ("queue_retry", "queue_resume"):
                self.paused.discard(iid)
            try:
                self._save()
            except OSError:
                self.rows = before
                if any(r["iid"] == iid and r["status"] == "queued" for r in self.rows):
                    self.paused.add(iid)
                raise CloudError("无法保存传输队列，请检查磁盘空间或目录权限") from None
            self.warning = ""
            self._emit(rows)
            self._start(iid)
            if op in LEGACY:
                while (any(r["status"] not in ENDED for r in rows) and iid not in self.paused
                       or self.active.get(iid, (None,))[0] in rows):
                    self.cv.wait()
                for r in rows:
                    if r["status"] != "done":
                        raise CloudError(r["warning"] or r["error"] or "队列已暂停，请先继续队列")
                return dict(ok=True, message=rows[-1]["message"])
            return dict(ok=True, ids=[r["id"] for r in rows])

    def request(self, op, req, observer=None):
        if op in LEGACY | {"queue_add", "queue_retry", "queue_resume"}:
            return self._enqueue(op, req, observer)
        iid = req.get("iid")
        with self.cv:
            if op == "queue_list":
                return dict(ok=True, items=[public(r) for r in self.rows], paused=sorted(self.paused), warning=self.warning)
            if op == "queue_clear":
                self.rows[:] = [r for r in self.rows if r["status"] not in ENDED or (iid and r["iid"] != iid)]
                self.paused.intersection_update(r["iid"] for r in self.rows if r["status"] == "queued")
                self._changed([])
                self.sweep()
                return dict(ok=True)
            row = self._find(req.get("id"))
            if op == "queue_move":
                to = req.get("to")
                if row["status"] != "queued" or to not in ("top", "up", "down"):
                    raise CloudError("只能调整排队中任务的位置")
                slots = [i for i,r in enumerate(self.rows) if r["iid"] == row["iid"] and r["status"] == "queued"]
                ordered = [self.rows[i] for i in slots]
                pos = ordered.index(row)
                target = {"top":0, "up":max(0, pos-1), "down":pos+1}[to]
                ordered.insert(target, ordered.pop(pos))
                for i, r in zip(slots, ordered):
                    self.rows[i] = r
                self._changed(ordered)
                return dict(ok=True)
        self.cancel(row["iid"], row["id"])
        return dict(ok=True)
