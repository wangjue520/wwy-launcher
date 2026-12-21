# -*- coding: utf-8 -*-
"""
内置浏览器逛 C 站：登录一次就记住，在网页里点「下载」，文件由启动器下到对应的模型文件夹。

分工（窗口那一层见 embedded_browser.py）：
  - 登录、鉴权是网页自己的事：点下载 → C 站校验登录 → 跳到带签名的文件地址；
  - 浏览器在「要开始下载了」这一步把地址交过来，自己不下；
  - 这里按下载链接里的版本号查模型信息，认出文件类型、挑好文件夹，用启动器自己的下载器下
    （断点续传、哈希校验、.civitai.info、预览图、LoRA 自动整理都和「模型下载」页一样）。
启动器不读也不存 C 站的账号、Cookie。
"""
import os
import queue
import re
import shutil
import threading
import time
from urllib.parse import parse_qs, urlparse

import civitai_downloader as cd
import embedded_browser as eb

from launcher_api import civitai as api_civitai
from launcher_api import library as api_library
from launcher_api.common import APP_DIR

TITLE = "C 站 · WWY 启动器内置浏览器"
HOME = "https://civitai.com/"
PROFILE_DIR = os.path.join(APP_DIR, "launcher_data", "browser_civitai")
# 下载是从哪个链接点出来的：/api/download/models/<版本号>
_DL_RE = re.compile(r"^https?://(?:[\w-]+\.)*civitai\.(?:com|red|green)/api/download/models/(\d+)", re.I)
_KEEP_DONE = 30         # 列表里最多留多少条已结束的任务


def _st(self):
    st = getattr(self, "_cbrowser", None)
    if st is None:
        st = self._cbrowser = {
            "lock": threading.RLock(), "session": None, "tasks": [], "queue": queue.Queue(),
            "worker": None, "seq": 0, "hooked_main": False,
        }
    return st


def _public(t):
    return {k: t.get(k) for k in ("id", "name", "model", "state", "downloaded", "total",
                                  "folder", "dest", "path", "error", "note")}


def _push(self, task):
    self._emit("cbrowser", "task", task=_public(task))


def _window(self):
    s = _st(self)["session"]
    return s.window if s else None


def _toast(self, text, kind="", ms=6000):
    eb.toast(_window(self), text, kind, ms)


def pick_file(info, filename, from_url):
    """点的是这个版本里的哪个文件：先按文件名，再按下载链接里的 type / format / size / fp，最后退到主文件"""
    files = info.get("files") or []
    if not files:
        return None
    name = (filename or "").strip().lower()
    for f in files:
        if name and str(f.get("name", "")).strip().lower() == name:
            return f
    want = {k: v[0].lower() for k, v in parse_qs(urlparse(from_url or "").query).items() if v}
    if want:
        def score(f):
            have = {k: v[0].lower() for k, v in parse_qs(urlparse(f.get("downloadUrl") or "").query).items() if v}
            return sum(1 for k in ("type", "format", "size", "fp") if k in want and have.get(k) == want[k])
        best = max(files, key=score)
        if score(best):
            return best
    return next((f for f in files if f.get("primary")), files[0])


def _on_download(self, d):
    """浏览器要开始下载了（后台线程）。d: url / filename / size / from / page"""
    m = _DL_RE.match(d.get("from") or "") or _DL_RE.match(d.get("url") or "")
    if not m:
        _toast(self, "这个文件不是 C 站的模型下载，内置浏览器只接管模型文件。\n"
                     "要下别的东西，请用系统浏览器打开这个页面。", "error", 8000)
        return
    version_id = m.group(1)
    name = os.path.basename(str(d.get("filename") or "").replace("\\", "/")).strip()
    st = _st(self)
    session = getattr(self,"_xgc",None)
    destination, identity = session.browser_destination() if session else (None, None)
    with st["lock"]:
        for t in st["tasks"]:
            if t.get("_target")==destination and t["version_id"] == version_id and t["name"] == name and t["state"] in ("queued", "preparing", "downloading"):
                _toast(self, f"已经在下了：{name}\n进度看启动器的「模型下载」页。")
                return
        st["seq"] += 1
        task = {
            "id": st["seq"], "version_id": version_id, "name": name or f"版本 {version_id}", "model": "",
            "state": "queued", "downloaded": 0, "total": int(d.get("size") or 0),
            "folder": "", "dest": "", "path": "", "error": "", "note": "",
            "_url": d.get("url") or "", "_from": d.get("from") or "", "_cancel": threading.Event(),
            "_target":destination, "_identity":identity if destination else None,
        }
        st["tasks"].append(task)
        done = [t for t in st["tasks"] if t["state"] in ("done", "error", "cancelled")]
        for t in done[:-_KEEP_DONE]:
            st["tasks"].remove(t)
        if st["worker"] is None or not st["worker"].is_alive():
            st["worker"] = self._spawn(lambda: _worker(self), name="cbrowser-download")
    _push(self, task)
    st["queue"].put(task)
    waiting = st["queue"].qsize()
    _toast(self, f"已交给启动器下载：{task['name']}" + (f"\n（前面还有 {waiting - 1} 个在排队）" if waiting > 1 else ""))


def _worker(self):
    st = _st(self)
    while True:
        try:
            task = st["queue"].get(timeout=2)
        except queue.Empty:
            with st["lock"]:
                if st["queue"].empty():
                    st["worker"] = None
                    return
            continue
        if task["_cancel"].is_set():
            task["state"] = "cancelled"
            _push(self, task)
            continue
        try:
            _run_task(self, task)
        except cd.CivitaiError as e:
            _fail(self, task, str(e), getattr(e, "status", None))
        except Exception as e:
            _fail(self, task, f"下载失败: {e}")


def _fail(self, task, text, status=None):
    if task["_cancel"].is_set():
        task["state"], task["error"] = "cancelled", ""
        _push(self, task)
        return
    if status in (401, 403):
        # 带签名的地址只在一段时间内有效：隔了很久才续传就会被拒
        text = "下载地址已过期或被拒绝：请回到内置浏览器里再点一次下载（会接着已下的部分继续）"
    task["state"], task["error"] = "error", text
    _push(self, task)
    _toast(self, f"下载失败：{task['name']}\n{text}", "error", 9000)


def _run_task(self, task):
    log = lambda t: self._emit("civitai", "log", text=t + "\n")
    task["state"] = "preparing"
    _push(self, task)
    api_key = (self.cfg.get("civitai_api_key") or "").strip() or None
    host = urlparse(task["_from"]).netloc or None
    info = cd.fetch_version_info({"model_id": None, "version_id": task["version_id"], "host": host}, api_key)
    f = pick_file(info, task["name"], task["_from"])
    if f is None:
        raise cd.CivitaiError("这个版本里没有可下载的文件")
    # 网页已经替我们拿到了签好名的文件地址：下载用它（不需要 Key / 登录），其余信息用接口查到的
    signed = dict(f, downloadUrl=task["_url"] or f["downloadUrl"])
    if task["name"] and not task["name"].startswith("版本 "):
        signed["name"] = task["name"]
    task["name"], task["model"] = signed["name"], f"{info.get('model_name', '')} · {info.get('version_name', '')}"
    if not task["total"]:
        task["total"] = int((f.get("sizeKB") or 0) * 1024)

    default_folder = cd.guess_folder(info["model_type"], self.cfg.get("webui_branch", ""))
    role = cd.file_role(f, info["model_type"], info.get("base_model", ""))
    try:
        real = cd.sniff_remote_role(signed)        # 读文件头认真实类型（网站标的经常不准）
    except Exception:
        real = None
    if real:
        role = real
    if task.get("_target"):
        import tempfile
        session = self._xgc
        req = task["_target"]
        if not session.api or session.api is not task["_identity"]:
            raise cd.CivitaiError("仙宫云登录状态已改变，未传输")
        if not role or not req.get("running"):
            raise cd.CivitaiError("请先启动目标实例，并确认下载的是可识别的模型")
        task["state"]="downloading"
        task["folder"]="仙宫云 · "+req["iid"][-5:]+" / "+role
        def progress(done,total):
            task["downloaded"],task["total"]=done,total or task["total"]
            _push(self,task)
        with tempfile.TemporaryDirectory(prefix="wwy-browser-") as tmp:
            path,ok=cd.download_file(signed,tmp,None,progress_cb=progress,cancel_flag=task["_cancel"].is_set)
            if ok is False or task["_cancel"].is_set() or session.api is not task["_identity"]:
                raise cd.CivitaiError("已取消或校验失败")
            def report(message):
                if task["_cancel"].is_set() or session.api is not task["_identity"]:
                    raise cd.CivitaiError("已取消")
                task["folder"]="仙宫云 · "+req["iid"][-5:]+" · "+message
                _push(self,task)
            result=session.request("upload",dict(req,paths=[path],role=role),
                                   observer=report, identity=task["_identity"])
            if not result.get("ok"):
                raise cd.CivitaiError(result.get("error") or "传输失败")
        task["state"],task["note"]="done","已下载至仙宫云 · "+req["iid"][-5:]+" / "+role
        _push(self,task)
        return
    dest, folder = api_civitai._role_dest(self, role, default_folder)
    if not dest:
        raise cd.CivitaiError("没能确定保存位置：请先在「一键启动」页设置好实例的根目录")
    task["dest"], task["folder"] = dest, folder
    final = os.path.join(dest, os.path.basename(signed["name"]))
    if os.path.isfile(final) and os.path.getsize(final) > 0:
        task["state"], task["path"], task["note"] = "done", final, "已经有这个文件，没有重复下载"
        task["downloaded"] = task["total"] = os.path.getsize(final)
        _push(self, task)
        _toast(self, f"已经有这个文件了：{signed['name']}\n位置：{folder}", "ok")
        return

    task["state"] = "downloading"
    _push(self, task)
    log(f"[内置浏览器] 开始下载: {signed['name']} -> {dest}")
    _toast(self, f"开始下载：{signed['name']}\n保存到：{folder}\n进度看启动器的「模型下载」页。")

    def progress(done, total):
        task["downloaded"], task["total"] = done, total or task["total"]
        _push(self, task)

    path, hash_ok = cd.download_file(signed, dest, None, progress_cb=progress, cancel_flag=task["_cancel"].is_set)
    if hash_ok is False:
        raise cd.CivitaiError(f"SHA-256 校验未通过，损坏文件已保留为 {path}；请删除 .broken 后重试")
    path = api_civitai._relocate_by_content(self, path, dest, dest, log)
    if not os.path.isfile(path) or os.path.getsize(path) <= 0:
        raise cd.CivitaiError(f"下载结束后没有找到有效的模型文件：{path}")
    cd.save_sidecar_metadata(path, info, f)
    cd.download_preview_image(path, info, api_key)
    task["state"], task["path"] = "done", path
    task["downloaded"] = task["total"] = os.path.getsize(path)
    task["_root"], task["dest"] = dest, os.path.dirname(path)
    _push(self, task)
    log(f"[内置浏览器] 下载完成: {path}")
    _toast(self, f"下载完成：{os.path.basename(path)}\n位置：{path}", "ok", 8000)
    api_library._auto_organize_if_lora(self, [path])


# ---------------------------------------------------------------- 接口 ----

def _api_civitai_browser_open(self, url=None):
    """打开（或把已经开着的调到前面）内置浏览器。pywebview 不支持时返回 fallback=True，前端改用系统浏览器。"""
    url = (url or "").strip() or HOME
    if not re.match(r"^https?://", url, re.I):
        url = HOME
    if not eb.available():
        return {"ok": False, "fallback": True, "url": url,
                "error": "这个环境开不了内置浏览器（" + (eb.unavailable_reason() or "未知原因") + "）"}
    st = _st(self)
    with st["lock"]:
        win = _window(self)
        if win is not None:
            try:
                win.restore()
                win.show()
                if url != HOME:
                    win.load_url(url)
                return {"ok": True, "reused": True}
            except Exception:
                pass
        session = eb.Session(TITLE, PROFILE_DIR, lambda d: _on_download(self, d),
                             track_re=_DL_RE.pattern)
        st["session"] = session
        try:
            import proxy_manager as pm
            proxy = pm.effective(self.cfg)      # 手填的，或自动检测到的梯子
        except Exception:
            proxy = ""
        try:
            window = eb.open_window(
                session, url, proxy=proxy,
                on_loaded=lambda: eb.inject_toolbar(session.window),
                on_closed=lambda: self._emit("cbrowser", "window", open=False))
        except Exception as e:
            st["session"] = None
            return {"ok": False, "fallback": True, "url": url, "error": f"内置浏览器打开失败: {e}"}
        if not st["hooked_main"] and getattr(self, "_window", None) is not None:
            # 主窗口关了内置浏览器也跟着关：否则启动器退出后还剩一个浏览器窗口，进程也结束不了
            st["hooked_main"] = True
            self._window.events.closed += lambda: _close_window(self)
    self._emit("cbrowser", "window", open=True)
    return {"ok": True, "reused": False, "proxy": bool(proxy), "window": bool(window)}


def _close_window(self):
    win = _window(self)
    if win is not None:
        try:
            win.destroy()
        except Exception:
            pass


def _api_civitai_browser_state(self):
    st = _st(self)
    with st["lock"]:
        return {"ok": True, "available": eb.available(), "open": _window(self) is not None,
                "remembered": os.path.isdir(os.path.join(PROFILE_DIR, "EBWebView")),
                "tasks": [_public(t) for t in st["tasks"]]}


def _api_civitai_browser_cancel(self, task_id):
    st = _st(self)
    with st["lock"]:
        for t in st["tasks"]:
            if t["id"] == int(task_id) and t["state"] in ("queued", "preparing", "downloading"):
                t["_cancel"].set()
                if t["state"] == "queued":
                    t["state"] = "cancelled"
                    _push(self, t)
                return {"ok": True}
    return {"ok": False, "error": "这个任务已经结束了"}


def locate(task):
    """下完的文件现在在哪：LoRA 下完会被自动归类挪进子文件夹，记下的路径就不对了，到保存位置下面按文件名找"""
    path = task.get("path") or ""
    if path and os.path.isfile(path):
        return path
    name, root = os.path.basename(path), task.get("_root") or task.get("dest") or ""
    if name and os.path.isdir(root):
        for dirpath, _dirs, files in os.walk(root):
            if name in files:
                return os.path.join(dirpath, name)
    return root if os.path.isdir(root) else ""


def _api_civitai_browser_reveal(self, task_id):
    """在资源管理器里显示这个任务下好的文件"""
    st = _st(self)
    with st["lock"]:
        task = next((t for t in st["tasks"] if t["id"] == int(task_id)), None)
    target = locate(task) if task else ""
    if not target:
        return {"ok": False, "error": "没找到这个文件，可能已经被移走或删除"}
    if os.path.isdir(target):
        os.startfile(target)  # noqa: S606 - 打开的是启动器自己下载的保存目录
        return {"ok": True}
    return self.reveal_in_explorer(target)


def _api_civitai_browser_clear_done(self):
    st = _st(self)
    with st["lock"]:
        st["tasks"] = [t for t in st["tasks"] if t["state"] in ("queued", "preparing", "downloading")]
        return {"ok": True, "tasks": [_public(t) for t in st["tasks"]]}


def _api_civitai_browser_forget(self):
    """退出登录：关掉内置浏览器，删掉它存的登录状态和浏览数据（下载过的模型不动）"""
    def work():
        _close_window(self)
        err = ""
        for _ in range(20):                # 浏览器进程退出要一小会儿，期间文件还被占着
            if _window(self) is None:
                try:
                    if os.path.isdir(PROFILE_DIR):
                        shutil.rmtree(PROFILE_DIR)
                    err = ""
                    break
                except OSError as e:
                    err = str(e)
            time.sleep(0.5)
        else:
            err = err or "内置浏览器还没关掉"
        self._emit("cbrowser", "forgot", ok=not err,
                   error=("没删干净，请关掉内置浏览器窗口后再点一次：" + err) if err else "")
    self._spawn(work, name="cbrowser-forget")
    return {"ok": True}


# 挂到 LauncherApi 上的方法：前端的 window.pywebview.api.<名字> → 这里的函数（launcher_api/__init__.py 统一挂）
API = {
    "civitai_browser_open": _api_civitai_browser_open,
    "civitai_browser_state": _api_civitai_browser_state,
    "civitai_browser_cancel": _api_civitai_browser_cancel,
    "civitai_browser_clear_done": _api_civitai_browser_clear_done,
    "civitai_browser_reveal": _api_civitai_browser_reveal,
    "civitai_browser_forget": _api_civitai_browser_forget,
}
