# -*- coding: utf-8 -*-
"""
输出管理器：扫输出目录、缩略图、详情、对比、收藏。
"""
import os
import re
import shutil
import subprocess
import threading
from datetime import datetime

import cloud_folders
import config_manager as cm
import meta_engine as me
import model_library as ml
import model_favorites
import output_index as oi
import diagnose as dg

from launcher_api import library as api_library
from launcher_api.common import APP_DIR, _fmt_size


_SCAN_LOCK = threading.RLock()


def _outidx(self):
    with _SCAN_LOCK:
        return _init_index(self)


def _init_index(self):
    """索引和文件服务都是用到时才建，不拖慢启动"""
    if getattr(self, "_out_index", None) is None:
        self._out_index = oi.OutputIndex(char_dirs=[os.path.join(APP_DIR, "wd_tagger_models")])
        self._out_server, self._out_base, self._out_token = oi.start_file_server(self._out_index)
        self._out_scan_thread = None
    return self._out_index


def _output_sources(self):
    out = []
    for iid, _name, c in api_library._all_instance_cfgs(self):
        info = api_library.instance_output_info(c)
        if info:
            out.append((iid, info["scan"]))
    # Local copies are kept when switching modes or logging out, like other local output files.
    cache = os.path.join(APP_DIR, "launcher_data", "cloud", "outputs")
    if os.path.isdir(cache):
        with os.scandir(cache) as entries:
            for e in entries:
                if re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", e.name) and e.is_dir(follow_symlinks=False):
                    out.append(("xgc:"+e.name, [e.path]))
    return out


def _cloud_instances(self):
    session = getattr(self, "_xgc", None)
    if not session:
        return {}
    with session._lock:
        return {"xgc:"+iid: ("仙宫云 · " + (session.labels.get(iid) or item.get("alias") or item.get("name") or iid[-5:]),
                             item.get("status") == "running") for iid,item in session.known.items()}


def _cloud_info(iid, known):
    return known.get(iid, ("仙宫云 · " + iid[4:][-5:], False))


def _api_outputs_info(self):
    idx = _outidx(self)
    counts = idx.instance_counts()
    insts = [{"id": iid, "name": n, "cloud": False, "count": counts.get(iid, 0),
              "running": bool(self._runners.get(iid) and self._runners[iid].running())}
             for iid, n, _c in api_library._all_instance_cfgs(self)]
    sources = _output_sources(self)
    known = _cloud_instances(self)
    clouds = []
    for iid in dict.fromkeys([i for i, _ in sources if str(i).startswith("xgc:")] + list(known)):
        name, running = _cloud_info(iid, known)
        clouds.append(dict(id=iid, name=name, running=running, cloud=True, count=counts.get(iid, 0)))
    return {"ok": True, "base": self._out_base, "token": self._out_token, "count": idx.count(),
            "scanning": idx.scanning, "instances": insts + clouds, "multi": bool(clouds) or cm.multi_enabled(self.cfg),
            "collections": idx.collections(), "fts": idx.fts,
            "char_dict": len(idx.chars.names),
            "running": api_library._any_instance_running(self),
            "dirs": [d for _iid, ds in sources for d in ds]}


def _api_outputs_scan(self):
    idx = _outidx(self)
    def work():
        try:
            while True:
                res = idx.scan(_output_sources(self),
                               progress=lambda p: self._emit("outputs", "scan_progress", **p),
                               owned=cloud_folders.owned(os.path.join(APP_DIR, "launcher_data", "cloud")))
                self._emit("outputs", "scan_done", count=idx.count(), **res)
                with _SCAN_LOCK:
                    if not self._out_scan_pending:
                        self._out_scan_thread = None
                        return
                    self._out_scan_pending = False
        finally:
            with _SCAN_LOCK:
                if self._out_scan_thread is threading.current_thread():
                    self._out_scan_thread = None

    with _SCAN_LOCK:
        if self._out_scan_thread and self._out_scan_thread.is_alive():
            self._out_scan_pending = True
            return {"ok": True, "busy": True}
        self._out_scan_pending = False
        self._out_scan_thread = self._spawn(work, name="outputs-scan")
    return {"ok": True}


def _api_outputs_query(self, filters):
    return {"ok": True, **_outidx(self).query(filters or {})}


def _api_outputs_facets(self, filters):
    return {"ok": True, **_outidx(self).facets(filters or {})}


def _api_outputs_detail(self, oid):
    d = _outidx(self).detail(int(oid))
    if not d:
        return {"ok": False, "error": "记录不存在"}
    names = {iid: n for iid, n, _c in api_library._all_instance_cfgs(self)}
    d["instance_name"] = names.get(d["iid"], "")
    if str(d["iid"]).startswith("xgc:"):
        d["instance_name"] = _cloud_info(d["iid"], _cloud_instances(self))[0]
    d["size_text"] = _fmt_size(d["size"] or 0)
    d["time_text"] = datetime.fromtimestamp(d["mtime"] or 0).strftime("%Y-%m-%d %H:%M:%S")
    d["exists"] = bool(d["path"] and os.path.isfile(d["path"]))
    return {"ok": True, **d}


def _api_outputs_copy(self, oids):
    """复制图片：放进系统剪贴板（文件列表 + 单张时再放一份位图），在资源管理器 / 聊天软件里直接粘贴"""
    import clipboard_win
    paths = _outidx(self).paths_of([int(o) for o in (oids or [])][:500])
    ok, text = clipboard_win.copy_files(paths)
    return {"ok": ok, "text": text, "error": "" if ok else text, "count": len(paths)}


def _api_outputs_drag(self, oids):
    """拖出去：原生拖动这些文件（见 native_drag.py；多选时拖的是选中的全部）"""
    import native_drag
    paths = _outidx(self).paths_of([int(o) for o in (oids or [])][:500])
    return native_drag.start(self._window, paths)


def _api_models_collections(self):
    """模型管理的收藏夹（只记录，不移动文件）"""
    return {"ok": True, **model_favorites.listing()}


def _api_models_collection_op(self, op, cid=None, name="", paths=None, on=True):
    try:
        if op == "create":
            cid = model_favorites.create(name)
        elif op == "rename":
            model_favorites.rename(cid, name)
        elif op == "delete":
            model_favorites.delete(cid)
        elif op == "set":
            model_favorites.set_items(cid, [str(p) for p in (paths or [])], bool(on))
        else:
            return {"ok": False, "error": "未知操作"}
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "id": cid, **model_favorites.listing()}


_COMPARE_MAX = 4


def _compare_extra(path):
    """索引里没存的采样参数（步数 / CFG / 调度器 / 重绘幅度），对比时现读文件"""
    out = {"steps": "", "cfg": "", "scheduler": "", "denoise": ""}
    try:
        m = me.read_metadata(path, os.path.getsize(path))
    except Exception:
        return out
    p = getattr(m, "params", None)
    if not p:
        return out
    fmt = lambda v: "" if v is None else (f"{v:g}" if isinstance(v, float) else str(v))
    out.update(steps=fmt(p.steps), cfg=fmt(p.cfg_scale), scheduler=fmt(p.scheduler),
               denoise=fmt(p.denoising_strength))
    return out


def _api_outputs_compare(self, ids):
    """输出对比：2~4 张图的详情 + 采样参数，前端并排 / 滑动对比、标出不同的参数"""
    ids = [int(i) for i in (ids or [])][:_COMPARE_MAX]
    if len(ids) < 2:
        return {"ok": False, "error": "至少选 2 张图才能对比"}
    items = []
    for oid in ids:
        d = _api_outputs_detail(self, oid)
        if not d.get("ok"):
            return {"ok": False, "error": f"第 {len(items) + 1} 张：{d.get('error')}"}
        d.update(_compare_extra(d["path"]) if d["exists"] and d["kind"] == "image" else {})
        items.append(d)
    return {"ok": True, "items": items}


def _api_outputs_reveal(self, oid):
    path, _m = _outidx(self).path_of(int(oid))
    if not path or not os.path.exists(path):
        return {"ok": False, "error": "文件已不存在"}
    return self.reveal_in_explorer(path)


def _api_outputs_open(self, oid):
    path, _m = _outidx(self).path_of(int(oid))
    if not path or not os.path.exists(path):
        return {"ok": False, "error": "文件已不存在"}
    try:
        if os.name == "nt":
            os.startfile(path)  # noqa: S606 - 用系统默认程序打开用户自己的出图
        else:
            subprocess.Popen(["xdg-open", path])
    except OSError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True}


def _api_outputs_delete(self, oids):
    idx = _outidx(self)
    done, failed = 0, []
    for oid in oids or []:
        path, _m = idx.path_of(int(oid))
        if path and os.path.exists(path):
            if not ml.send_to_trash(path):
                failed.append(os.path.basename(path))
                continue
        idx.remove(int(oid))
        done += 1
    return {"ok": True, "deleted": done, "failed": failed}


def _api_outputs_collections(self):
    return {"ok": True, "collections": _outidx(self).collections()}


def _check_copy_dir(self, d):
    """收藏夹的「复制到」文件夹：不能放在任何实例的输出目录里（不然复制过去的又被扫描成新图，越收越多）"""
    d = os.path.abspath(str(d or "").strip())
    for src in (s for _iid, ds in _output_sources(self) for s in ds):
        if dg._under(d, src):
            return f"「复制到」的文件夹不能放在实例的输出目录里（{src}），不然复制过去的图会被当成新出图再收录一遍"
    return ""


def _api_outputs_collection_op(self, op, cid=None, name="", oids=None, on=True, copy_dir=None, copy_existing=False):
    """收藏夹：create（copy_dir 为空 = 不转移）/ rename / delete / set（加入、移出）/
    config（改「收藏时复制到哪」，copy_existing 时把已经收藏的也复制过去）"""
    idx = _outidx(self)
    copied = 0
    try:
        if op in ("create", "config") and copy_dir:
            err = _check_copy_dir(self, copy_dir)
            if err:
                return {"ok": False, "error": err}
        if op == "create":
            cid = idx.collection_create(name, copy_dir or "")
        elif op == "rename":
            idx.collection_rename(cid, name)
        elif op == "delete":
            idx.collection_delete(cid)
        elif op == "set":
            added = idx.collection_set(cid, [int(o) for o in (oids or [])], bool(on))
            dest = idx.collection_copy_dir(cid) if on else ""
            if dest and added:
                copied = len(_copy_files_bg(self, idx.paths_of(added), dest, skip_same=True))
        elif op == "config":
            idx.collection_config(cid, copy_dir or "")
            if copy_dir and copy_existing:
                copied = len(_copy_files_bg(self, idx.collection_paths(cid), copy_dir, skip_same=True))
        else:
            return {"ok": False, "error": "未知操作"}
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "id": cid, "collections": idx.collections(), "copying": copied}


def _copy_target(dest, p, skip_same):
    """复制到 dest 的目标路径；同名同大小的已经复制过（skip_same 时）返回 None；同名不同内容的加 _1 _2"""
    target = os.path.join(dest, os.path.basename(p))
    if not os.path.exists(target):
        return target
    try:
        if skip_same and os.path.getsize(target) == os.path.getsize(p):
            return None
    except OSError:
        pass
    root, ext = os.path.splitext(target)
    k = 1
    while os.path.exists(f"{root}_{k}{ext}"):
        k += 1
    return f"{root}_{k}{ext}"


def _copy_files_bg(self, paths, dest, skip_same=False):
    """后台复制一批文件到 dest，进度和结果走 outputs/export_progress、export_done"""
    paths = list(paths or [])
    if not paths:
        return paths

    def work():
        n, failed, skipped = 0, 0, 0
        try:
            os.makedirs(dest, exist_ok=True)
        except OSError as e:
            self._emit("outputs", "export_done", copied=0, failed=len(paths), skipped=0, dest=dest, error=str(e))
            return
        for i, p in enumerate(paths, 1):
            target = _copy_target(dest, p, skip_same)
            if target is None:
                skipped += 1
            else:
                try:
                    shutil.copy2(p, target)
                    n += 1
                except OSError:
                    failed += 1
            self._emit("outputs", "export_progress", i=i, n=len(paths))
        self._emit("outputs", "export_done", copied=n, failed=failed, skipped=skipped, dest=dest)
    self._spawn(work, name="outputs-export")
    return paths


def _api_outputs_collection_export(self, cid, dest):
    dest = (dest or "").strip()
    if not dest:
        return {"ok": False, "error": "请选择导出位置"}
    paths = _outidx(self).collection_paths(cid)
    if not paths:
        return {"ok": False, "error": "收藏夹是空的"}
    _copy_files_bg(self, paths, dest)
    return {"ok": True, "count": len(paths)}


# 挂到 LauncherApi 上的方法：前端的 window.pywebview.api.<名字> → 这里的函数（launcher_api/__init__.py 统一挂）
API = {
    "outputs_info": _api_outputs_info,
    "outputs_scan": _api_outputs_scan,
    "outputs_query": _api_outputs_query,
    "outputs_facets": _api_outputs_facets,
    "outputs_detail": _api_outputs_detail,
    "outputs_compare": _api_outputs_compare,
    "outputs_copy": _api_outputs_copy,
    "outputs_drag": _api_outputs_drag,
    "models_collections": _api_models_collections,
    "models_collection_op": _api_models_collection_op,
    "outputs_reveal": _api_outputs_reveal,
    "outputs_open": _api_outputs_open,
    "outputs_delete": _api_outputs_delete,
    "outputs_collections": _api_outputs_collections,
    "outputs_collection_op": _api_outputs_collection_op,
    "outputs_collection_export": _api_outputs_collection_export,
}
