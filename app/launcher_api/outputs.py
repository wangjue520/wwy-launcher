# -*- coding: utf-8 -*-
"""
输出管理器：扫输出目录、缩略图、详情、对比、收藏。
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
from datetime import datetime

import cloud_folders
import config_manager as cm
import meta_engine as me
import model_library as ml
import model_favorites
import output_index as oi
import output_sources as osrc
import diagnose as dg
import workflow_view

from launcher_api import library as api_library
from launcher_api.common import APP_DIR, _fmt_size, _safe_size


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


def _sources(self):
    """左侧列表的本机记录：云端实例的名字 / 类型、从列表里移除的来源"""
    with _SCAN_LOCK:
        if getattr(self, "_out_sources", None) is None:
            self._out_sources = osrc.Sources(os.path.join(APP_DIR, "launcher_data", "output_sources.json"))
        return self._out_sources


def _cloud_instances(self):
    """{来源 id: (显示名, 是否运行中)}，顺手把名字和类型记到本机，实例销毁后还认得出来"""
    session = getattr(self, "_xgc", None)
    if not session:
        return {}
    out, seen = {}, {}
    with session._lock:
        for iid, item in session.known.items():
            name = session.labels.get(iid) or item.get("alias") or item.get("name") or ""
            kind = (item.get("profile") or {}).get("kind") or item.get("hint") or ""
            out["xgc:"+iid] = ("仙宫云 · " + (name or iid[-5:]), item.get("status") == "running")
            seen["xgc:"+iid] = {"name": name, "kind": kind}
    _sources(self).remember(seen)
    return out


def _cloud_complete(self):
    """登录着，并且读到了完整的实例列表：只有这时才能说「这台不在了」"""
    session = getattr(self, "_xgc", None)
    return bool(session and getattr(session, "known_complete", False))


def _cloud_info(self, iid, known):
    return known.get(iid) or ("仙宫云 · " + (_sources(self).known(iid).get("name") or iid[4:][-5:]), False)


def _api_outputs_info(self):
    idx = _outidx(self)
    counts = idx.instance_counts()
    insts = [{"id": iid, "name": n, "cloud": False, "count": counts.get(iid, 0),
              "running": bool(self._runners.get(iid) and self._runners[iid].running())}
             for iid, n, _c in api_library._all_instance_cfgs(self)]
    sources = _output_sources(self)
    known = _cloud_instances(self)
    src, models = _sources(self), idx.model_sources()
    hidden = src.hidden()
    clouds, complete = [], _cloud_complete(self)
    for iid in dict.fromkeys([i for i, _ in sources if str(i).startswith("xgc:")] + list(known)):
        if iid not in known and not counts.get(iid):
            continue        # 实例已经不在了，也没有同步下来的文件：没什么可看的
        name, running = _cloud_info(self, iid, known)
        kind = src.known(iid).get("kind") or ("trainer" if iid in models else "")
        clouds.append(dict(id=iid, name=name, running=running, cloud=True, count=counts.get(iid, 0),
                           trainer=kind == "trainer", gone=complete and iid not in known))
    for row in insts + clouds:
        # 云端实例又开机了就让它回到列表里，不然新出的图找不到来源
        row["hidden"] = str(row["id"]) in hidden and not (row["cloud"] and row["running"])
    return {"ok": True, "base": self._out_base, "token": self._out_token, "count": idx.count(),
            "scanning": idx.scanning, "instances": insts + clouds, "multi": bool(clouds) or cm.multi_enabled(self.cfg),
            "collections": idx.collections(), "fts": idx.fts,
            "char_dict": len(idx.chars.names),
            "running": api_library._any_instance_running(self),
            "dirs": [d for _iid, ds in sources for d in ds]}


def _api_outputs_source_remove(self, iid, trash=False):
    """
    把一个来源从左侧列表里移除，不影响实例本身。
    trash（只对仙宫云来源）：同时把它同步到本机的文件放进回收站，云端原件不动。
    """
    iid = str(iid or "")
    cloud = iid.startswith("xgc:")
    if not iid:
        return {"ok": False, "error": "没有选择来源"}
    if cloud and _cloud_instances(self).get(iid, ("", False))[1]:
        return {"ok": False, "error": "这台实例正在运行，关机后再移除"}
    try:
        _sources(self).hide(iid)        # 先存好再删文件：存不上就什么都不动
    except OSError as e:
        return {"ok": False, "error": f"没能保存：{e}"}
    return {"ok": True, **(_trash_synced(self, iid) if trash and cloud else {"deleted": 0, "failed": [], "kept": 0})}


def _synced_marks(folder):
    """自动同步留下的记录：{规范化路径: (大小, 时间)}"""
    out = {}
    try:
        with os.scandir(os.path.join(folder, ".synced")) as it:
            for e in it:
                if e.name.endswith(".json"):
                    try:
                        with open(e.path, encoding="utf-8") as f:
                            d = json.load(f)
                        out[os.path.normcase(d["path"])] = (int(d["size"]), float(d["mtime"]))
                    except (OSError, ValueError, KeyError, TypeError):
                        pass        # 旧版本的记录里没写这些
    except OSError:
        pass
    return out


def _trash_synced(self, iid):
    """
    把一台云端实例同步到本机的文件放进回收站。
    同步文件夹可以选成本机 WebUI 的输出目录：那里的文件要和同步记录对得上（大小、时间都没变）才动，
    同名但后来换成了本机自己出的图就留着。
    """
    idx = _outidx(self)
    home = os.path.join(APP_DIR, "launcher_data", "cloud", "outputs", iid[4:])
    marks, res = None, {"deleted": 0, "failed": [], "kept": 0}
    for r in idx.rows({"iid": iid}):
        path = r["path"]
        now = idx.detail(r["id"])
        if not now or now["path"] != path or now["iid"] != iid:
            continue            # 这期间被重新认领到别处了
        if not dg._under(path, home):
            marks = _synced_marks(home) if marks is None else marks
            try:
                st = os.stat(path)
            except OSError:
                idx.remove(r["id"])
                continue
            size, mtime = marks.get(os.path.normcase(path), (None, 0))
            if size != st.st_size or abs(mtime - st.st_mtime) > 2:
                res["kept"] += 1
                continue
        if os.path.exists(path) and not ml.send_to_trash(path):
            res["failed"].append(r["name"])
            continue
        idx.remove(r["id"])
        res["deleted"] += 1
    return res


def _api_outputs_source_remove_gone(self):
    """一次移除所有已经不在账号里的云端实例（只从列表里去掉，文件留着）"""
    known = _cloud_instances(self)
    if not _cloud_complete(self):
        return {"ok": False, "error": "还没有读到仙宫云的实例列表，登录后再试"}
    gone = [i for i in _outidx(self).instance_counts() if str(i).startswith("xgc:") and i not in known]
    try:
        for iid in gone:
            _sources(self).hide(iid)
    except OSError as e:
        return {"ok": False, "error": f"没能保存：{e}"}
    return {"ok": True, "count": len(gone)}


def _api_outputs_source_restore(self):
    try:
        _sources(self).restore_all()
    except OSError as e:
        return {"ok": False, "error": f"没能保存：{e}"}
    return {"ok": True}


# ---------------------------------------------------------- 训练器的输出 ----
_LIB_LOCK = threading.Lock()        # 一次只放一个进模型库，连点两张卡不会抢同一个文件名
_PRINTS = {}                        # {(路径, 大小, 时间): 指纹}


def _fingerprint(path, size, mtime):
    """取文件中间和末尾两小段算指纹：同名同大小、但是重新练过的 LoRA 权重不一样，这里能分出来"""
    key = (path, size, mtime)
    if key not in _PRINTS:
        h = hashlib.sha1(str(size).encode())
        try:
            with open(path, "rb") as f:
                for off in (size // 3, size // 2, max(0, size - 65536)):
                    f.seek(off)
                    h.update(f.read(65536))
        except OSError:
            return ""
        if len(_PRINTS) > 20000:
            _PRINTS.clear()
        _PRINTS[key] = h.hexdigest()
    return _PRINTS[key]


def _library_files(root):
    """LoRA 目录（含子文件夹）里有哪些模型：{大小: [(路径, 时间)]}"""
    out = {}
    for dirpath, dirs, files in os.walk(root or ""):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for fn in files:
            if fn.lower().endswith(".safetensors"):
                p = os.path.join(dirpath, fn)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                out.setdefault(st.st_size, []).append((p, st.st_mtime))
    return out


def _in_library(path, size, mtime, have):
    """模型库里有没有内容一样的：只看名字开头相同的（撞名时会存成 名字_1），返回它的路径"""
    stem = os.path.splitext(os.path.basename(path))[0].lower()
    for p, mt in have.get(size, ()):
        if os.path.basename(p).lower().startswith(stem) and _fingerprint(p, size, mt) == _fingerprint(path, size, mtime) != "":
            return p
    return ""


def _lora_target(self):
    """LoRA 放到哪 → (文件夹, 显示用的名字)：有共享模型库放库里；没有（或者库文件夹不在了）就放当前
    WebUI / ComfyUI 的 LoRA 文件夹"""
    root = api_library._lora_root(self)
    label = "共享模型库" if api_library._library_path(self) else ((cm.active_instance(self.cfg) or {}).get("name") or "当前实例")
    return root, label


def _api_outputs_runs(self, filters):
    """训练器来源的视图：一次训练一组，每一轮的 LoRA 配上这一轮的测试图"""
    idx, f = _outidx(self), filters or {}
    rows = idx.rows(f)
    whole = idx.rows({"iid": f["iid"]}) if f.get("iid") else rows
    path = {r["id"]: r["path"] for r in whole}
    runs = osrc.only_shown(osrc.group_runs(whole), {r["id"] for r in rows})
    root, label = _lora_target(self)
    have = _library_files(root) if any(r["loras"] for r in runs) else {}
    for run in runs:
        run["time_text"] = datetime.fromtimestamp(run["mtime"]).strftime("%Y-%m-%d %H:%M")
        for lo in run["loras"]:
            lo["size_text"] = _fmt_size(lo["size"])
            lo["in_library"] = bool(_in_library(path[lo["id"]], lo["size"], lo["mtime"], have))
    return {"ok": True, "runs": runs, "target": label, "target_path": root}


_KIND_NAMES = {"full": "大模型", "dit": "扩散模型", "te": "文本编码器", "vae": "VAE"}


def _api_outputs_to_library(self, oid):
    """把一个练好的 LoRA 复制到模型库；有这一轮的测试图就一起放一张当预览图"""
    idx = _outidx(self)
    d = idx.detail(int(oid))
    if not d or d["kind"] != "model" or not os.path.isfile(d["path"]):
        return {"ok": False, "error": "LoRA 文件已不存在"}
    src = d["path"]
    kind = ml.detect_kind(src)
    if kind is None:
        return {"ok": False, "error": "这个文件读不出来，可能没下载完整"}
    if kind in _KIND_NAMES:
        return {"ok": False, "error": f"这个文件是{_KIND_NAMES[kind]}，不是 LoRA"}
    root, label = _lora_target(self)
    if not root:                # 本机一个 WebUI / ComfyUI 都没有：不替用户乱建文件夹，LoRA 还好好地在训练器文件夹里
        return {"ok": False, "error": "本机还没有 WebUI / ComfyUI，也没有开模型库，不知道该放到哪。先到「环境部署」装一个，"
                                      "或者在「模型管理」开模型库；LoRA 现在就在 " + os.path.dirname(src)}
    with _LIB_LOCK:
        st = os.stat(src)
        if _in_library(src, st.st_size, st.st_mtime, _library_files(root)):
            return {"ok": True, "existed": True, "text": f"{label}里已经有这个 LoRA 了"}
        tmp = ""
        try:
            os.makedirs(root, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".wwy-", suffix=".tmp", dir=root)
            os.close(fd)
            shutil.copy2(src, tmp)
            target = _copy_target(root, src, False)
            os.rename(tmp, target)
        except OSError as e:
            if tmp and os.path.exists(tmp):
                os.remove(tmp)
            return {"ok": False, "error": f"复制失败：{e}"}
    lora = next((lo for run in osrc.group_runs(idx.rows({"iid": d["iid"]})) for lo in run["loras"]
                 if lo["id"] == d["id"]), None)
    pics = [p for p in idx.paths_of(lora["images"]) if p.lower().endswith(".png")] if lora else []
    if pics:
        preview = os.path.splitext(target)[0] + ".preview.png"
        if not os.path.exists(preview):
            try:
                shutil.copy2(pics[0], preview)
            except OSError:
                pass        # 预览图没放上不影响 LoRA 使用
    return {"ok": True, "path": target, "text": f"已放进{label}：{os.path.basename(target)}"}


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
        d["instance_name"] = _cloud_info(self, d["iid"], _cloud_instances(self))[0]
    d["size_text"] = _fmt_size(d["size"] or 0)
    d["time_text"] = datetime.fromtimestamp(d["mtime"] or 0).strftime("%Y-%m-%d %H:%M:%S")
    d["exists"] = bool(d["path"] and os.path.isfile(d["path"]))
    d["has_workflow"] = bool(d["exists"] and d.get("kind") in ("image", "video")
                             and workflow_view.has_workflow(d["path"], d.get("source") or ""))
    return {"ok": True, **d}


def _api_outputs_workflow(self, oid):
    """预览工作流：输出管理里的一张图 / 一段视频"""
    from launcher_api import imageinfo
    path, _mt = _outidx(self).path_of(int(oid))
    if not path or not os.path.isfile(path):
        return {"ok": False, "error": "文件已不存在（被移动或删除了）"}
    try:
        m = me.read_metadata(path, _safe_size(path))
    except Exception as e:
        return {"ok": False, "error": f"读取失败：{type(e).__name__}: {e}"}
    return imageinfo.workflow_response(m)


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
    "outputs_source_remove": _api_outputs_source_remove,
    "outputs_source_remove_gone": _api_outputs_source_remove_gone,
    "outputs_source_restore": _api_outputs_source_restore,
    "outputs_runs": _api_outputs_runs,
    "outputs_to_library": _api_outputs_to_library,
    "outputs_scan": _api_outputs_scan,
    "outputs_query": _api_outputs_query,
    "outputs_facets": _api_outputs_facets,
    "outputs_detail": _api_outputs_detail,
    "outputs_workflow": _api_outputs_workflow,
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
