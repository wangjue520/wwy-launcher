# -*- coding: utf-8 -*-
"""
H3 视频模型一键下载（只对 Forge Neo H3 实例显示）。
"""
import os
import shutil
import subprocess
import time

import civitai_downloader as cd
import fast_download as fdl
import model_library as ml
import h3_models as h3m
import model_catalog as mc

from launcher_api import civitai as api_civitai
from launcher_api import library as api_library
from launcher_api import perf as api_perf


def _is_h3_instance(cfg):
    return cfg.get("webui_branch") == "neo2" and cfg.get("webui_variant") == "h3"


def _h3_dirs(self, it):
    """
    H3 清单里的一项 → (下载目录, 显示用位置, 判断「已存在」时要找的目录)。
    有 role 的按角色走 _role_dest（开了共享库时主模型进 diffusion_models，ComfyUI 也能用）；
    找「已存在」时库里和实例里都找一遍，还要找旧版启动器放错的位置（库里的 checkpoints），
    免得已经下好的 20GB 被当成没下载。
    """
    folder, role = it["folder"], it.get("role")
    dest, disp = api_civitai._role_dest(self, role, folder) if role else api_library._download_dest(self, folder)
    if not dest:
        dest, disp = api_library._download_dest(self, folder)
    root = (self.cfg.get("webui_root") or "").strip()
    look = [dest]
    if root:
        look.append(os.path.join(root, *folder.split("/")))
    lib = api_library._library_path(self)
    if lib:
        keys = [ml.library_key_for_folder(folder)]
        if role == "DiffusionModel":
            keys += ["diffusion_models", "checkpoints"]
        for k in keys:
            if k:
                look += ml.library_dir_variants(lib, k)
    out, seen = [], set()
    for d in look:
        n = os.path.normcase(os.path.abspath(d))
        if n not in seen:
            seen.add(n)
            out.append(d)
    return dest, disp, out


def _relocate_in_library(self, found, dest, log, tag="[H3]"):
    """
    已下好的文件在共享库的另一个分类里（旧版把 DiT 放进了库的 checkpoints），挪到现在该在的
    diffusion_models。只挪库里的：实例自己目录里的 Neo 本来就读得到，不碰。
    挪不动（同名已存在 / 被占用）就原地用，返回实际路径。
    """
    lib = api_library._library_path(self)
    if not lib or not found:
        return found
    lib_n = os.path.normcase(os.path.abspath(lib))
    src_dir = os.path.normcase(os.path.abspath(os.path.dirname(found)))
    dest_n = os.path.normcase(os.path.abspath(dest))
    if src_dir == dest_n or not (src_dir + os.sep).startswith(lib_n + os.sep) \
            or not (dest_n + os.sep).startswith(lib_n + os.sep):
        return found
    try:
        new = cd.move_with_sidecars(found, dest)
    except OSError as e:
        log(f"{tag} {os.path.basename(found)} 想挪到模型库的「{os.path.basename(dest)}」但没挪成（{e}），"
            "先留在原处；停掉正在运行的实例后再点一次下载即可")
        return found
    if new:
        log(f"{tag} {os.path.basename(found)} 原来在模型库的「{os.path.basename(os.path.dirname(found))}」里，"
            f"ComfyUI 读不到，已挪到「{os.path.basename(dest)}」")
        return new
    log(f"{tag} {os.path.basename(found)} 应该放在模型库的「{os.path.basename(dest)}」，"
        "但那里已有同名文件，先留在原处")
    return found


def _h3_hw():
    """(内存 GB, 显存 GB)，查不到的项为 None"""
    _used, ram_total = api_perf._query_ram()
    ram_gb = round(ram_total / 1024, 1) if ram_total else None
    vram_gb = None
    exe = api_perf._find_nvidia_smi()
    if exe:
        try:
            g = api_perf._query_gpu(exe)
            if g and g.get("vram_total"):
                vram_gb = round(g["vram_total"] / 1024, 1)
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    return ram_gb, vram_gb


def _disk_free(path):
    """path 可能还没建：往上找到第一个存在的目录再查剩余空间"""
    p = os.path.abspath(path)
    while p and not os.path.isdir(p):
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    try:
        return shutil.disk_usage(p).free
    except OSError:
        return None


def _api_h3_models_info(self):
    cfg = self.cfg
    root = (cfg.get("webui_root") or "").strip()
    out = {"ok": True, "is_h3": _is_h3_instance(cfg), "root": root,
           "running": bool(self._h3_thread and self._h3_thread.is_alive())}
    if not out["is_h3"]:
        return out
    ram_gb, vram_gb = _h3_hw()
    out.update(ram_gb=ram_gb, vram_gb=vram_gb, min_vram_gb=h3m.MIN_VRAM_GB,
               ram_q4_gb=h3m.RAM_Q4_GB, quant_defaults=h3m.default_quants(ram_gb))
    items = []
    for it in h3m.CATALOG:
        dest, disp, look = _h3_dirs(self, it)
        files = []
        variants = h3m.quant_options(it) or [{"q": None, "size": it["size"], "note": ""}]
        for v in variants:
            _it, _path, name, size = h3m.resolve(it["id"], v["q"])
            p, size_ok = h3m.existing_file(look, name, size)
            state = "ok" if p and size_ok else ("diff" if p else "")
            if not state and h3m.partial_size(dest, name):
                state = "part"
            files.append({"q": v["q"], "note": v["note"], "name": name, "size": size,
                          "state": state, "part": h3m.partial_size(dest, name)})
        items.append({"id": it["id"], "label": it["label"], "desc": it["desc"],
                      "required": it["required"], "default": it["default"],
                      "where": disp, "quant_default": it.get("quant_default"),
                      "files": files})
    out["items"] = items
    ck_dest = _h3_dirs(self, h3m.CATALOG_BY_ID["fl2va"])[0]
    out["disk_free"] = _disk_free(ck_dest)
    return out


def _api_h3_models_download(self, selection):
    if self._h3_thread and self._h3_thread.is_alive():
        return {"ok": False, "error": "已经在下载了"}
    if not _is_h3_instance(self.cfg):
        return {"ok": False, "error": "当前实例不是 Forge Neo H3，请先在顶部切换到 H3 实例"}
    root = (self.cfg.get("webui_root") or "").strip()
    if not root or not os.path.isdir(root):
        return {"ok": False, "error": "当前实例目录不存在，请先到「环境部署」部署 H3 或添加实例"}
    plan = []
    for sel in selection or []:
        try:
            it, path, name, size = h3m.resolve(sel.get("id"), sel.get("q"))
        except h3m.H3ModelError as e:
            return {"ok": False, "error": str(e)}
        dest, disp, look = _h3_dirs(self, it)
        plan.append({"id": it["id"], "label": it["label"], "srcs": [{"hf": it["repo"], "path": path}],
                     "name": name, "size": size, "sha": None, "dest": dest, "where": disp,
                     "look": look, "tolerance": 0, "relocate": True})
    if not plan:
        return {"ok": False, "error": "没有勾选要下载的模型"}
    self._h3_cancel = False
    self._h3_thread = self._spawn(
        lambda: _batch_model_download(self, plan, "h3dl", "[H3]", lambda: self._h3_cancel), name="h3-models")
    return {"ok": True}


def _api_h3_models_cancel(self):
    self._h3_cancel = True
    return {"ok": True}


def _batch_model_download(self, plan, scope, tag, cancelled):
    """
    H3 卡片和常用模型目录共用的批量下载（在后台线程里跑）：
      先查一次 HF 文件列表拿最新大小和 sha256，再查魔搭上有没有同一个文件 → 已下好的跳过（库里放错分类的顺手挪对）→
      按磁盘核对剩余空间 → 逐个下载：各线路（HF 镜像 / 魔搭 / HF 官方）测速挑最快的，多连接分段下，
      持续低速自动换线，下完核对 sha256（见 fast_download）；分段下不了再单线程逐条线路试。
    plan 每项：id、label、name、size、sha（可为 None）、srcs（[{hf, path}] / [{civitai}]）、dest、where、look、
              tolerance（同名文件大小差多少以内算已下好）、relocate（是否把库里放错分类的挪过来）
    事件都发在 scope 下：log / item(id, state[, error]) / progress / done
    """
    import mirror_manager as mm
    log = lambda t: self._emit(scope, "log", text=t + "\n")
    item = lambda p, state, **kw: self._emit(scope, "item", id=p["id"], state=state, **kw)
    failed, done_n, skipped = [], 0, 0
    try:
        use_mirror = mm.resolve_mode(self.cfg, log)
        bases = h3m.base_order(use_mirror)
        api_key = (self.cfg.get("civitai_api_key") or "").strip() or None
        # 先查一次 HF 文件列表，拿最新大小和 sha256（目录里记的是生成目录那天的）
        for repo in dict.fromkeys(s["hf"] for p in plan for s in p["srcs"] if s.get("hf")):
            if cancelled():
                raise cd.CivitaiError("下载已取消")
            tree = h3m.fetch_tree(repo, bases)
            if tree is None:
                log(f"{tag} 查不到 {repo} 的文件列表（网络不通？），先按已知大小下载")
                continue
            for p in plan:
                s = next((s for s in p["srcs"] if s.get("hf") == repo), None)
                if s and s["path"] in tree:
                    size, sha = tree[s["path"]]
                    p["size"] = size or p["size"]
                    p["sha"] = sha or p["sha"]
        # 魔搭上的同名仓库：核对过是同一个文件（sha256 一致）才拿来当线路
        ms_files = set()
        for repo in dict.fromkeys(s["hf"] for p in plan for s in p["srcs"] if s.get("hf")):
            if cancelled():
                raise cd.CivitaiError("下载已取消")
            ms_tree = mc.fetch_modelscope_tree(repo)
            if not ms_tree:
                continue
            for p in plan:
                for s in p["srcs"]:
                    if s.get("hf") == repo and mc.modelscope_ok(ms_tree, s["path"], p["size"], p["sha"]):
                        ms_files.add((repo, s["path"]))
        if ms_files:
            log(f"{tag} 魔搭上也有其中 {len(ms_files)} 个文件，会和 HF 线路一起测速")

        todo = []
        for p in plan:
            found, size_ok = mc.existing_file(p["look"], p["name"], p["size"], p.get("tolerance", 0))
            if found and size_ok:
                skipped += 1
                if p.get("relocate"):
                    found = _relocate_in_library(self, found, p["dest"], log, tag)
                log(f"{tag} 已存在，跳过：{p['name']}（{found}）")
                item(p, "ok")
                continue
            if found:
                log(f"{tag} {p['name']} 已存在但大小不对（可能没下完或是旧版），重新下载覆盖")
            p["need"] = max(0, p["size"] - mc.partial_size(p["dest"], p["name"]))
            todo.append(p)

        # 磁盘空间：按所在磁盘汇总还要下载的量
        by_disk = {}
        for p in todo:
            key = os.path.splitdrive(os.path.abspath(p["dest"]))[0].upper() or "/"
            by_disk.setdefault(key, [p["dest"], 0])[1] += p["need"]
        for key, (d, need) in by_disk.items():
            free = _disk_free(d)
            if free is not None and free < need + 2 * 1024 ** 3:
                raise cd.CivitaiError(
                    f"{key or d} 剩余空间不够：还要下载 {need / 1024 ** 3:.1f} GB，"
                    f"只剩 {free / 1024 ** 3:.1f} GB（另需留 2GB 余量）")

        grand = sum(p["need"] for p in todo)
        finished = 0
        last_emit = [0.0]
        for idx, p in enumerate(todo):
            if cancelled():
                raise cd.CivitaiError("下载已取消")
            item(p, "downloading")
            log(f"{tag} ({idx + 1}/{len(todo)}) {p['name']} → {p['where']}"
                f"（{p['size'] / 1024 ** 3:.2f} GB）")
            part0 = mc.partial_size(p["dest"], p["name"])
            if part0:
                log(f"{tag} 接着上次的 {part0 / 1024 ** 3:.2f} GB 续传（先核对已下载部分，大文件要等一会）")

            def prog(d, t, p=p, idx=idx, part0=part0):
                now = time.monotonic()
                if now - last_emit[0] < 0.25 and d < t:
                    return
                last_emit[0] = now
                self._emit(scope, "progress", id=p["id"], name=p["name"],
                           index=idx + 1, count=len(todo),
                           downloaded=d, total=t or p["size"],
                           all_done=finished + max(0, d - part0), all_total=grand)

            info = {"name": p["name"], "sizeKB": p["size"] // 1024,
                    "hashes": {"SHA256": p["sha"]} if p["sha"] else {}}
            result, err = None, "没有可用的下载地址"
            fast = mc.fast_sources({"src": p["srcs"]}, bases, ms_files)
            if fast:
                try:
                    result = fdl.download(fdl.with_routes([fdl.Source(label, url) for label, url in fast]), p["dest"], p["name"],
                                          size=p["size"], sha256=p["sha"], progress_cb=prog,
                                          cancel_flag=cancelled, log_cb=lambda t: log(f"{tag} {t}"))
                except Exception as e:
                    err = e
                    if not cancelled():
                        log(f"{tag} 分段下载没成功：{e}；改成单线程逐条线路试（已下载的部分保留）")
            if result is None and not cancelled():
                fdl.to_sequential(os.path.join(p["dest"], p["name"]) + ".part")
            for host, url, is_civitai in ([] if result else
                                          mc.source_urls({"src": p["srcs"]}, bases, use_mirror, ms_files)):
                if cancelled():
                    break
                info["downloadUrl"] = url
                try:
                    result = cd.download_file(info, p["dest"], api_key if is_civitai else None,
                                              progress_cb=prog, cancel_flag=cancelled)
                    break
                except Exception as e:  # 网络错误 / 服务器报错：换下一条线路接着续传
                    err = e
                    if cancelled():
                        break
                    log(f"{tag} 从 {host} 下载出错：{e}；换另一个源继续（已下载部分会续传）")
            if cancelled():
                raise cd.CivitaiError("下载已取消（已下载的部分保留，下次会接着下）")
            finished += p["need"]
            if result is None:
                failed.append(p["name"])
                item(p, "error", error=str(err))
                log(f"{tag} 失败：{p['name']}：{err}")
                continue
            final, hash_ok = result
            if hash_ok is False:
                failed.append(p["name"])
                item(p, "error", error="哈希校验未通过")
                log(f"{tag} 哈希校验未通过，文件已另存为 {final}，请删掉后重下")
                continue
            done_n += 1
            item(p, "ok")
            log(f"{tag} 完成：{final}" + ("（sha256 校验通过）" if hash_ok else ""))

        if failed:
            self._emit(scope, "done", ok=False,
                       error=f"{len(failed)} 个文件没下好：{'、'.join(failed)}（可以再点一次下载，会续传）")
        else:
            self._emit(scope, "done", ok=True, downloaded=done_n, skipped=skipped)
    except cd.CivitaiError as e:
        log(f"{tag} {e}")
        self._emit(scope, "done", ok=False, cancelled=cancelled(), error=str(e))
    except Exception as e:
        log(f"{tag} 出错：{e}")
        self._emit(scope, "done", ok=False, error=f"下载失败：{e}")


# 挂到 LauncherApi 上的方法：前端的 window.pywebview.api.<名字> → 这里的函数（launcher_api/__init__.py 统一挂）
API = {
    "h3_models_info": _api_h3_models_info,
    "h3_models_download": _api_h3_models_download,
    "h3_models_cancel": _api_h3_models_cancel,
}
