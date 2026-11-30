# -*- coding: utf-8 -*-
"""
模型管理：扫描、哈希、查 Civitai、预览图、批量查询。
"""
import base64
import json
import os
import threading
import time
from datetime import datetime

import config_manager as cm
import io_transfer as iot
import civitai_downloader as cd
import safetensors_meta as sm
import model_library as ml
import output_index as oi
import comfy_desktop

from launcher_api import deploy_comfy as api_deploy_comfy
from launcher_api import library as api_library
from launcher_api.common import (
    BASE_CATEGORIES, _fmt_size, HASH_CACHE_PATH, _image_data_url, MODEL_EXTS, _SKIP_AUTO_DIRS,
)


def load_hash_cache():
    if os.path.exists(HASH_CACHE_PATH):
        try:
            with open(HASH_CACHE_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def save_hash_cache(cache):
    try:
        with open(HASH_CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
    except OSError:
        pass


def _hash_cache_get(self, path):
    """
    读取单个缓存条目。必须在锁内整个「读 json」——单个查询和批量查询可能
    同时跑，两者都是“读整个 json → 改 → 写整个 json”，不加锁的话后写的
    会把前者的结果整个抹掉。
    """
    with self._threads_lock:
        return load_hash_cache().get(path)


def _hash_cache_set(self, path, entry):
    """同上：锁内完成「读 → 改 → 写」整个读改写周期"""
    with self._threads_lock:
        cache = load_hash_cache()
        cache[path] = entry
        save_hash_cache(cache)


def cache_entry_valid(entry, stat):
    return (isinstance(entry, dict)
            and entry.get("size") == stat.st_size
            and int(entry.get("mtime", -1)) == int(stat.st_mtime))


def read_sidecar_base_model(model_path):
    info_path = os.path.splitext(model_path)[0] + ".civitai.info"
    if not os.path.exists(info_path):
        return ""
    try:
        with open(info_path, "r", encoding="utf-8") as f:
            return str(json.load(f).get("baseModel") or "")
    except Exception:
        return ""


def _api_headers(api_key):
    headers = {"User-Agent": "ForgeLauncher/1.0"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def compute_sha256(path, progress_cb=None, cancel_flag=None):
    # 垫片：实现收敛至 io_transfer.stream_hash。
    # 契约保持：progress_cb 收 0~100 的整数百分比（total 为 0 不回调），
    # cancel_flag() 为真抛 InterruptedError("已取消")——pack_manager 等
    # 调用方依赖这两点。
    def _pct(done, total):
        if total:
            progress_cb(int(done / total * 100))
    digest = iot.stream_hash(path, chunk=1024 * 1024 * 4,
                             progress=_pct if progress_cb else None,
                             cancelled=cancel_flag)
    if digest is None:
        raise InterruptedError("已取消")
    return digest


def query_by_hash(digest, api_key, retry_on_429=True):
    """返回 (json_data or None, status_code)。404 表示 Civitai 无记录。"""
    import requests
    resp = requests.get(
        f"https://civitai.com/api/v1/model-versions/by-hash/{digest}",
        headers=_api_headers(api_key), timeout=30)
    if resp.status_code == 429 and retry_on_429:
        time.sleep(30)
        return query_by_hash(digest, api_key, retry_on_429=False)
    if resp.status_code == 404:
        return None, 404
    resp.raise_for_status()
    return resp.json(), resp.status_code


def read_sidecar(model_path):
    """读取 .civitai.info（没有或损坏都返回空 dict）"""
    info_path = os.path.splitext(model_path)[0] + ".civitai.info"
    if not os.path.exists(info_path):
        return {}
    try:
        with open(info_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_sidecar(model_path, info):
    info_path = os.path.splitext(model_path)[0] + ".civitai.info"
    with open(info_path, "w", encoding="utf-8") as f:
        json.dump(info, f, ensure_ascii=False, indent=2)


def _merge_trained_words(existing_info, new_words, source):
    """
    触发词合并策略：手动输入的永远不被站点数据覆盖；
    站点抓的可以被另一个站点更新（内容同源，新的更全）。
    """
    if not new_words:
        return
    if existing_info.get("trainedWordsSource") == "manual":
        return
    old = existing_info.get("trainedWords") or []
    if set(map(str, old)) != set(map(str, new_words)):
        existing_info["trainedWords"] = list(new_words)
        existing_info["trainedWordsSource"] = source


_PREVIEW_VIDEO_EXTS = (".mp4", ".webm", ".mov", ".gif")


def _pick_preview_url(images):
    """从 Civitai images 里挑第一张真正的图片：跳过视频（预览图列表里经常混着
    mp4，直接当 png 存下来浏览器显示不出来），并把 original=true 换成 width=450
    小图——原图动辄几十 MB，预览用不着。"""
    for img in images or []:
        url = img.get("url") if isinstance(img, dict) else (img if isinstance(img, str) else None)
        if not url:
            continue
        if url.split("?", 1)[0].lower().endswith(_PREVIEW_VIDEO_EXTS):
            continue
        return url.replace("/original=true/", "/width=450/")
    return None


def _preview_is_video(path):
    """已存在的预览文件其实是视频（旧版本会把 mp4 存成 .preview.png）——要重下"""
    try:
        with open(path, "rb") as f:
            return f.read(12)[4:8] == b"ftyp"   # ISO-BMFF 视频容器（mp4/mov）
    except OSError:
        return False


def write_sidecar_from_version(model_path, data, digest, api_key=None, fetch_preview=True):
    """按查询结果写 .civitai.info（格式与 civitai_downloader 一致），顺带补预览图。
    已有触发词是手动输入的则保留（站点数据不覆盖手动）。"""
    import requests
    model = data.get("model", {}) or {}
    info = {
        "modelId": data.get("modelId"),
        "modelName": model.get("name", ""),
        "modelType": model.get("type", ""),
        "versionId": data.get("id"),
        "versionName": data.get("name", ""),
        "baseModel": data.get("baseModel", ""),
        "fileName": os.path.basename(model_path),
        "hashes": {"SHA256": digest},
    }
    old = read_sidecar(model_path)
    _merge_trained_words(info, old.get("trainedWords") if old.get("trainedWordsSource") == "manual" else None, "manual")
    _merge_trained_words(info, data.get("trainedWords") or [], "civitai")
    # 保留已有的 liblib 绑定（同一个模型两边站都可能有页面）
    for k in ("liblibUuid", "liblibVersionUuid", "liblibPage"):
        if old.get(k):
            info[k] = old[k]
    base, _ext = os.path.splitext(model_path)
    write_sidecar(model_path, info)

    if fetch_preview:
        existing = [base + s for s in (".preview.png", ".png", ".jpg", ".jpeg", ".webp")
                    if os.path.exists(base + s)]
        # 有预览但其实是旧版本误存的视频 → 当没有处理，重新下载
        if existing and not (len(existing) == 1 and _preview_is_video(existing[0])):
            return info
        url = _pick_preview_url(data.get("images"))
        if url:
            try:
                # 图片 URL 来自 API 数据，可能指向站外主机——Authorization
                # 只发给 civitai 自己的域名，避免 API Key 泄露给第三方
                headers = _api_headers(api_key if cd._is_civitai_host(url) else None)
                resp = requests.get(url, headers=headers, timeout=30)
                resp.raise_for_status()
                with open(base + ".preview.png", "wb") as f:
                    f.write(resp.content)
            except Exception:
                pass
    return info


def merge_sidecar_from_liblib(model_path, lb, digest=None):
    """把 liblib 查询结果合进 .civitai.info（不存在则新建）。返回合并后的 info。"""
    info = read_sidecar(model_path)
    info.setdefault("fileName", os.path.basename(model_path))
    if digest and not (info.get("hashes") or {}).get("SHA256"):
        info.setdefault("hashes", {})["SHA256"] = digest
    if lb.get("model_name") and not info.get("modelName"):
        info["modelName"] = lb["model_name"]
    if lb.get("version_name") and not info.get("versionName"):
        info["versionName"] = lb["version_name"]
    if lb.get("base_model") and not info.get("baseModel"):
        info["baseModel"] = lb["base_model"]
    if lb.get("model_uuid"):
        info["liblibUuid"] = lb["model_uuid"]
    if lb.get("version_uuid"):
        info["liblibVersionUuid"] = lb["version_uuid"]
    if lb.get("page_url"):
        info["liblibPage"] = lb["page_url"]
    _merge_trained_words(info, lb.get("trigger_words") or [], "liblib")
    write_sidecar(model_path, info)
    return info


# MOSS-Image（sd-forge-moss-image 插件）：官方 Base / SFT 是 diffusers 目录（权重分片），
# 压缩版是单文件，都放在 模型库/MOSS-Image 或 WebUI 的 models/MOSS-Image。
# 不进 LIBRARY_CATEGORIES（那张表还管启动参数和库内归位），只在模型管理页单独显示一个分类。
MOSS_LABEL = "MOSS-Image（官方目录 / 压缩版）"


def _moss_dir(base):
    """base 下名为 MOSS-Image 的目录（不区分大小写），没有返回 None"""
    found = ml.library_dir_variants(base, "MOSS-Image") if base and os.path.isdir(base) else []
    return found[0] if found else None


def _is_moss_bundle(path):
    return os.path.isdir(path) and os.path.isfile(os.path.join(path, "model_index.json"))


def _moss_bundle_info(path):
    """官方目录：(总字节数, 是否带权重, [(组件, 字节数)])"""
    total, parts, weights = 0, [], False
    for comp in ("transformer", "text_encoder", "vae", "tokenizer", "scheduler"):
        size = 0
        for dirpath, _d, files in os.walk(os.path.join(path, comp)):
            for fn in files:
                try:
                    size += os.path.getsize(os.path.join(dirpath, fn))
                except OSError:
                    pass
                if fn.endswith(".safetensors"):
                    weights = True
        total += size
        parts.append((comp, size))
    return total, weights, parts


def _moss_list(path):
    """MOSS-Image 分类的列表：官方目录每个算一条，压缩版单文件各一条（不展开分片）"""
    files = []
    for name in sorted(os.listdir(path)):
        full = os.path.join(path, name)
        try:
            st = os.stat(full)
        except OSError:
            continue
        mtime_text = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
        if _is_moss_bundle(full):
            size, weights, _parts = _moss_bundle_info(full)
            label = "官方完整版" if weights else "配置包（配合压缩版使用）"
            files.append({"path": full, "rel": f"{name}（{label}）", "base": "MOSS-Image",
                          "size": size, "size_text": _fmt_size(size), "mtime_text": mtime_text})
        elif os.path.isfile(full) and name.lower().endswith(MODEL_EXTS):
            files.append({"path": full, "rel": f"{name}（压缩版主模型）", "base": "MOSS-Image",
                          "size": st.st_size, "size_text": _fmt_size(st.st_size), "mtime_text": mtime_text})
    return files


def _api_models_categories(self):
    root = (self.cfg.get("webui_root") or "").strip()
    cats = []
    lib = api_library._library_path(self)
    if lib:
        # 开启共享模型库后，模型管理页管的是模型库（所有实例共用）
        cats = [{"label": c["label"], "path": c["path"], "is_lora": c["is_lora"], "key": c["key"]}
                for c in ml.library_categories(lib)]
        if (moss := _moss_dir(lib)):
            cats.append({"label": MOSS_LABEL, "path": moss, "is_lora": False, "key": "moss", "moss": True})
        self._models_categories = cats
        return {"ok": True, "root": lib, "library": True, "categories":
                [{"label": c["label"], "is_lora": c["is_lora"], "path": c["path"]} for c in cats]}
    if cm.is_comfy(self.cfg):
        dirs = ml.instance_model_dirs(self.cfg, cm.comfy_layout)
        for k, label, is_lora, *_ in ml.LIBRARY_CATEGORIES:
            if k in dirs:
                cats.append({"label": label, "path": dirs[k], "is_lora": is_lora, "key": k})
        base = cm.comfy_layout(root)[0]
        # ComfyUI 桌面版实例：实例自带的 models 和共享目录 ComfyUI 两边都读，两边都列出来
        # （以前每个分类只列一边，塞在另一边的模型在这里看不到）
        desk_roots = comfy_desktop.search_roots(root)
        src_label = {"own": "实例自带", "shared": "共享目录"}
        if len(desk_roots) > 1:
            own_norm = os.path.normcase(os.path.abspath(comfy_desktop.own_models_dir(root)))
            labels = {k: (label, is_lora) for k, label, is_lora, *_ in ml.LIBRARY_CATEGORIES}
            extras = ml.instance_extra_model_dirs(self.cfg, cm.comfy_layout)
            both = {k for k, _d, _s in extras}
            for c in cats:   # 两边都有的分类：原来那一条也标上是哪一边，免得列表里出现两个一样的名字
                if c["key"] in both:
                    c["label"] += f"（{src_label['own' if ml._under(c['path'], own_norm) else 'shared']}）"
            for k, d, src in extras:
                label, is_lora = labels[k]
                name = os.path.basename(d)
                tail = src_label[src] + (f" / {name}" if name in ("unet", "clip", "t2i_adapter") else "")
                cats.append({"label": f"{label}（{tail}）", "path": d, "is_lora": is_lora, "key": k})
            other_roots = [(d, f"（{src_label[s]}）") for d, s in desk_roots]
        else:
            other_roots = [(os.path.join(base, "models") if base else "", "")]
        for models_dir, suffix in other_roots:
            if not models_dir or not os.path.isdir(models_dir):
                continue
            for name in sorted(os.listdir(models_dir)):
                sub = os.path.join(models_dir, name)
                if not os.path.isdir(sub) or any(api_deploy_comfy._same_path(sub, c["path"]) for c in cats):
                    continue
                try:
                    has_model = any(f.lower().endswith(MODEL_EXTS) for f in os.listdir(sub))
                except OSError:
                    has_model = False
                if has_model:
                    cats.append({"label": f"其他: {name}{suffix}", "path": sub, "is_lora": "lora" in name.lower(),
                                 "key": ml.library_key_for_folder("models/" + name)})
        self._models_categories = cats
        return {"ok": True, "root": root, "categories":
                [{"label": c["label"], "is_lora": c["is_lora"], "path": c["path"]} for c in cats]}
    if root and os.path.isdir(root):
        for label, rel, is_lora in BASE_CATEGORIES:
            path = os.path.join(root, rel.replace("/", os.sep))
            if os.path.isdir(path):
                cats.append({"label": label, "path": path, "is_lora": is_lora,
                             "key": ml.library_key_for_folder(rel)})
        models_dir = os.path.join(root, "models")
        if (moss := _moss_dir(models_dir)):
            cats.append({"label": MOSS_LABEL, "path": moss, "is_lora": False, "key": "moss", "moss": True})
        if os.path.isdir(models_dir):
            for name in sorted(os.listdir(models_dir)):
                sub = os.path.join(models_dir, name)
                if not os.path.isdir(sub) or name.lower() in _SKIP_AUTO_DIRS:
                    continue
                if any(os.path.normpath(sub) == os.path.normpath(c["path"]) for c in cats):
                    continue
                try:
                    has_model = any(f.lower().endswith(MODEL_EXTS) for f in os.listdir(sub)
                                    if os.path.isfile(os.path.join(sub, f)))
                except OSError:
                    has_model = False
                if has_model:
                    cats.append({"label": f"其他: {name}", "path": sub,
                                 "is_lora": "lora" in name.lower(),
                                 "key": ml.library_key_for_folder("models/" + name)})
    self._models_categories = cats
    return {"ok": True, "root": root, "categories":
            [{"label": c["label"], "is_lora": c["is_lora"], "path": c["path"]} for c in cats]}


def _api_models_list(self, cat_index):
    try:
        cat = self._models_categories[int(cat_index)]
    except (IndexError, ValueError):
        return {"ok": False, "error": "类别无效", "files": []}
    if cat.get("moss"):
        try:
            files = _moss_list(cat["path"])
        except OSError as e:
            return {"ok": False, "error": str(e), "files": []}
        return {"ok": True, "is_lora": False, "files": files, "total": len(files), "no_info": 0,
                "orphans": 0, "library": bool(api_library._library_path(self))}
    files = []
    infos = set()    # .civitai.info 的主名：用来发现「只剩信息/预览、模型本体不在这」的情况
    try:
        for dirpath, dirnames, filenames in os.walk(cat["path"]):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for fn in filenames:
                if fn.lower().endswith(".civitai.info"):
                    infos.add(os.path.normcase(os.path.join(dirpath, fn[:-len(".civitai.info")])))
                if not fn.lower().endswith(MODEL_EXTS):
                    continue
                full = os.path.join(dirpath, fn)
                try:
                    st = os.stat(full)
                    size, size_text = st.st_size, _fmt_size(st.st_size)
                    mtime_text = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
                except OSError:
                    size, size_text, mtime_text = 0, "?", "?"
                files.append({
                    "path": full,
                    "rel": os.path.relpath(full, cat["path"]),
                    "base": read_sidecar_base_model(full),
                    "size": size, "size_text": size_text, "mtime_text": mtime_text,
                })
    except OSError as e:
        return {"ok": False, "error": str(e), "files": []}
    files.sort(key=lambda x: x["rel"].lower())
    no_info = sum(1 for f in files if not f["base"])
    # 模型被合并进共享模型库（或被别的启动器副本搬走）后，实例目录里常常只剩
    # .civitai.info 和预览图——列表是空的，得告诉用户模型去哪了
    stems = {os.path.normcase(os.path.splitext(f["path"])[0]) for f in files}
    orphans = len(infos - stems)
    return {"ok": True, "is_lora": cat["is_lora"], "files": files,
            "total": len(files), "no_info": no_info, "orphans": orphans,
            "library": bool(api_library._library_path(self))}


def _api_models_detail(self, path):
    out = {"ok": True, "path": path, "preview": None, "file": None,
           "civitai": None, "safetensors": None}
    if _is_moss_bundle(path):
        # MOSS-Image 官方目录：按组件汇总大小，复用 safetensors 信息块的展示
        size, weights, parts = _moss_bundle_info(path)
        names = {"transformer": "主模型 DiT", "text_encoder": "文本编码器 Qwen3.5", "vae": "VAE（FLUX.2）",
                 "tokenizer": "分词器", "scheduler": "采样器配置"}
        out["file"] = {"name": os.path.basename(path), "size_text": _fmt_size(size),
                       "mtime_text": datetime.fromtimestamp(os.stat(path).st_mtime).strftime("%Y-%m-%d %H:%M")}
        out["safetensors"] = {
            "kind": "官方完整版目录" if weights else "官方配置包（不含权重）",
            "arch": f"MOSS-Image {os.path.basename(path)}（diffusers 格式）",
            "note": ("Forge Neo 装 sd-forge-moss-image 插件后，UI Preset 选 moss、Checkpoint 选 "
                     f"MOSS-Image-{os.path.basename(path)}" if weights else
                     "只有配置和分词器，配合压缩版主模型 / 文本编码器使用"),
            "train_rows": [[names[c], _fmt_size(s)] for c, s in parts], "tags": [],
        }
        return out
    try:
        st = os.stat(path)
        out["file"] = {
            "name": os.path.basename(path),
            "size_text": _fmt_size(st.st_size),
            "mtime_text": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
        }
    except OSError:
        pass

    base, _ext = os.path.splitext(path)
    for cand in _preview_candidates(path):
        if os.path.exists(cand):
            url = _image_data_url(cand, max_bytes=32 * 1024 * 1024)
            if url:
                out["preview"] = url
                out["preview_path"] = cand
                break

    info_path = base + ".civitai.info"
    if os.path.exists(info_path):
        try:
            with open(info_path, "r", encoding="utf-8") as f:
                info = json.load(f)
            sha = (info.get("hashes") or {}).get("SHA256") or ""
            words = info.get("trainedWords") or []
            if isinstance(words, str):
                words = [words]
            out["civitai"] = {
                "modelName": info.get("modelName", ""),
                "modelType": info.get("modelType", ""),
                "versionName": info.get("versionName", ""),
                "baseModel": info.get("baseModel", ""),
                "modelId": info.get("modelId"),
                "versionId": info.get("versionId"),
                "sha256_short": (sha[:16] + "...") if sha else "",
                "trainedWords": [str(w) for w in words if str(w).strip()],
                "trainedWordsSource": info.get("trainedWordsSource") or "",
                "liblibUuid": info.get("liblibUuid") or "",
                "liblibVersionUuid": info.get("liblibVersionUuid") or "",
            }
        except Exception:
            out["civitai"] = {"parse_error": True}

    if path.lower().endswith(".safetensors"):
        header = sm.read_safetensors_header(path)
        if header:
            meta, keys = header
            kind, arch, note = sm.guess_architecture(meta, keys)
            tags = sm.top_trained_tags(meta)
            out["safetensors"] = {
                "kind": kind, "arch": arch, "note": note,
                "train_rows": [[l, v] for l, v in sm.summarize_training_meta(meta)],
                "tags": [t for t, _c in tags],
            }
        else:
            out["safetensors"] = {"unreadable": True}
    return out


def _api_models_hash_lookup(self, path):
    if os.path.isdir(path):
        return {"ok": False, "error": "MOSS-Image 官方目录不在 Civitai 上，不需要按哈希查询"}
    if self._hash_thread and self._hash_thread.is_alive():
        return {"ok": False, "error": "已有查询在进行中"}
    api_key = (self.cfg.get("civitai_api_key") or "").strip() or None

    def work():
        status = lambda t: self._emit("models", "lookup_status", text=t)
        try:
            st = os.stat(path)
            entry = _hash_cache_get(self, path)
            digest = entry.get("sha256") if (entry and cache_entry_valid(entry, st)) else None
            if digest:
                status(f"使用缓存的哈希: {digest[:12]}...")
            else:
                status("正在计算 SHA256（大模型文件会需要一会儿）...")
                digest = compute_sha256(
                    path, progress_cb=lambda p: self._emit("models", "lookup_progress", pct=p))
            status(f"哈希: {digest[:12]}... 正在查询 Civitai ...")
            data, status_code = query_by_hash(digest, api_key)
            if status_code == 404:
                # Civitai 查不到，再试试 liblib（国内模型很多只发在 liblib）
                status("Civitai 无记录，正在查询 liblib ...")
                lb = None
                try:
                    import liblib_client as lc
                    lb = lc.query_by_hash(digest)
                except Exception:
                    lb = None
                _hash_cache_set(self, path, {"size": st.st_size, "mtime": int(st.st_mtime),
                                             "sha256": digest, "found": bool(lb)})
                if not lb:
                    self._emit("models", "lookup_done", ok=False, not_found=True, digest=digest)
                    return
                info = merge_sidecar_from_liblib(path, lb, digest)
                self._emit("models", "lookup_done", ok=True, digest=digest, source="liblib", info={
                    "modelName": info.get("modelName", ""),
                    "baseModel": info.get("baseModel", ""),
                })
                return
            _hash_cache_set(self, path, {"size": st.st_size, "mtime": int(st.st_mtime),
                                         "sha256": digest, "found": True})
            info = write_sidecar_from_version(path, data, digest, api_key)
            self._emit("models", "lookup_done", ok=True, digest=digest, source="civitai", info={
                "modelName": info.get("modelName", ""),
                "baseModel": info.get("baseModel", ""),
            })
        except InterruptedError:
            self._emit("models", "lookup_done", ok=False, error="已取消")
        except Exception as e:
            import requests  # noqa: F401  (仅用于异常类型判断的可读性)
            self._emit("models", "lookup_done", ok=False, error=f"{type(e).__name__}: {e}")

    self._hash_thread = self._spawn(work, name="hash-lookup")
    return {"ok": True}


def _api_models_batch(self, cat_index):
    if self._batch_thread and self._batch_thread.is_alive():
        return {"ok": False, "error": "已有批量查询在进行中"}
    try:
        cat = self._models_categories[int(cat_index)]
    except (IndexError, ValueError):
        return {"ok": False, "error": "类别无效"}
    files = _api_models_list(self, cat_index).get("files", [])
    targets = [f["path"] for f in files
               if not f["base"] and f["path"].lower().endswith(".safetensors")
               and not os.path.exists(os.path.splitext(f["path"])[0] + ".civitai.info")]
    if not targets:
        return {"ok": False, "error": "当前类别所有模型都已有 Civitai 信息", "no_targets": True}
    api_key = (self.cfg.get("civitai_api_key") or "").strip() or None
    self._batch_cancel = False

    def work():
        import requests
        found = notfound = failed = 0
        total = len(targets)
        for i, path in enumerate(targets):
            if self._batch_cancel:
                break
            name = os.path.basename(path)
            self._emit("models", "batch_progress", i=i, total=total, name=name)
            try:
                st = os.stat(path)
                entry = _hash_cache_get(self, path)  # 锁内读，和单个查询互不覆盖
                digest = None
                if entry and cache_entry_valid(entry, st):
                    if entry.get("found") is False:
                        notfound += 1
                        self._emit("models", "batch_item", name=name, msg="跳过（之前已确认无记录）")
                        continue
                    digest = entry.get("sha256")
                if not digest:
                    digest = compute_sha256(path, cancel_flag=lambda: self._batch_cancel)
                data, status_code = query_by_hash(digest, api_key)
                if status_code == 404:
                    # Civitai 查不到，再试 liblib
                    lb = None
                    try:
                        import liblib_client as lc
                        lb = lc.query_by_hash(digest)
                    except Exception:
                        lb = None
                    _hash_cache_set(self, path, {"size": st.st_size, "mtime": int(st.st_mtime),
                                                 "sha256": digest, "found": bool(lb)})
                    if lb:
                        info = merge_sidecar_from_liblib(path, lb, digest)
                        found += 1
                        self._emit("models", "batch_item", name=name,
                                   msg=f"✓ [liblib] {info['modelName']}  [{info['baseModel'] or '未标注底模'}]")
                    else:
                        notfound += 1
                        self._emit("models", "batch_item", name=name, msg="Civitai / liblib 均无记录")
                else:
                    _hash_cache_set(self, path, {"size": st.st_size, "mtime": int(st.st_mtime),
                                                 "sha256": digest, "found": True})
                    info = write_sidecar_from_version(path, data, digest, api_key)
                    found += 1
                    self._emit("models", "batch_item", name=name,
                               msg=f"✓ {info['modelName']}  [{info['baseModel'] or '未标注底模'}]")
                time.sleep(0.6)  # 别把 Civitai API 打限流
            except InterruptedError:
                break
            except requests.exceptions.RequestException as e:
                failed += 1
                self._emit("models", "batch_item", name=name, msg=f"网络失败: {e}")
                time.sleep(2)
            except Exception as e:
                failed += 1
                self._emit("models", "batch_item", name=name, msg=f"失败: {type(e).__name__}: {e}")
        self._emit("models", "batch_done", found=found, notfound=notfound,
                   failed=failed, cancelled=self._batch_cancel)

    self._batch_thread = self._spawn(work, name="batch-lookup")
    return {"ok": True, "total": len(targets)}


def _api_models_batch_cancel(self):
    self._batch_cancel = True
    return {"ok": True}


def _api_models_delete(self, path):
    if os.path.isdir(path):
        # 官方目录有 26G，误删代价太大：只给出位置，让用户自己在资源管理器里删
        return {"ok": False, "error": f"MOSS-Image 官方目录请在资源管理器里删除：{path}"}
    base, _ext = os.path.splitext(path)
    sidecars = [p for p in [base + ".civitai.info", base + ".json"] + _preview_candidates(path)
                if os.path.exists(p) and p != path]
    deleted = []
    try:
        os.remove(path)
        deleted.append(path)
        for p in sidecars:
            try:
                os.remove(p)
                deleted.append(p)
            except OSError:
                pass
    except OSError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "deleted": deleted}


# 模型的预览图：WebUI 认 名字.png / 名字.preview.png（以及 jpg/jpeg/webp/gif），
# 前者优先；ComfyUI 的 LoRA 预览插件也认这两种。查找按这个顺序
_PREVIEW_IMG_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif")


def _preview_candidates(model_path):
    base = os.path.splitext(model_path)[0]
    out = [base + ".preview.png"]
    for mid in ("", ".preview"):
        out += [base + mid + e for e in _PREVIEW_IMG_EXTS if base + mid + e not in out]
    return [p for p in out if os.path.normcase(p) != os.path.normcase(model_path)]


def _sniff_image_ext(raw):
    """按文件头认图片格式（剪贴板 / 改过后缀的文件都靠这个）；认不出返回 None"""
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if raw[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return ".webp"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    return None


def _clear_previews(model_path):
    """旧预览图全部进回收站（WebUI 里 名字.png 比 名字.preview.png 优先，留着会盖住新图）"""
    removed = []
    for p in _preview_candidates(model_path):
        if os.path.isfile(p):
            if ml.send_to_trash(p) or not os.path.exists(p):
                removed.append(p)
            else:
                raise OSError(f"旧预览图被占用，删不掉：{os.path.basename(p)}")
    return removed


class _ModelPreviewFiles:
    """
    模型管理「图标视图」的预览图：交给 output_index 的本地文件服务（/f 原图、/t 缩略图缓存）。
    id 按路径算、跨次启动不变，网页生成的缩略图存盘后下次直接用；文件名里带预览图的修改时间，换了图自动失效。
    id 加一个很大的偏移，和输出管理的 id（数据库自增）不会撞到同一个缩略图文件。
    """
    BASE = 3_000_000_000

    def __init__(self):
        self.lock = threading.Lock()
        self.paths = {}

    def add(self, path):
        import zlib
        oid = self.BASE + zlib.crc32(os.path.normcase(os.path.abspath(path)).encode("utf-8", "replace"))
        with self.lock:
            self.paths[oid] = path
        return oid

    def path_of(self, oid):
        with self.lock:
            p = self.paths.get(oid)
        if not p:
            return None, None
        try:
            return p, int(os.path.getmtime(p))
        except OSError:
            return None, None


def _api_models_previews(self, paths):
    """
    图标视图：一批模型的预览图地址 {模型路径: {f: 原图, t: 缩略图} 或 None}。
    缩略图第一次由网页把原图缩小后传回来存着（启动器环境里没有图片库），之后直接读缓存。
    """
    if getattr(self, "_mprev", None) is None:
        self._mprev = _ModelPreviewFiles()
        _srv, self._mprev_base, self._mprev_token = oi.start_file_server(self._mprev)
    out = {}
    for mp in (paths or [])[:5000]:
        hit = None
        for cand in _preview_candidates(mp):
            if os.path.isfile(cand):
                hit = cand
                break
        if not hit:
            out[mp] = None
            continue
        oid = self._mprev.add(hit)
        try:
            v = int(os.path.getmtime(hit))
        except OSError:
            v = 0
        q = f"?t={self._mprev_token}&v={v}"
        out[mp] = {"f": f"{self._mprev_base}/f/{oid}{q}", "t": f"{self._mprev_base}/t/{oid}{q}",
                   "video": _preview_is_video(hit)}
    return {"ok": True, "items": out}


def _api_models_set_preview(self, path, src="", b64_data=""):
    """
    把一张图设成模型的预览图。图片来源二选一：src（本机图片路径，选文件 / 拖进来的），
    b64_data（剪贴板粘贴的）。统一存成 名字.preview.<原格式>，旧预览进回收站。
    """
    if not path or not os.path.isfile(path) or not path.lower().endswith(MODEL_EXTS):
        return {"ok": False, "error": "模型文件不存在"}
    try:
        if src:
            if os.path.getsize(src) > 50 * 1024 * 1024:
                return {"ok": False, "error": "图片太大（超过 50MB）"}
            with open(src, "rb") as f:
                raw = f.read()
        elif b64_data:
            raw = base64.b64decode(b64_data)
        else:
            return {"ok": False, "error": "没有图片"}
    except (OSError, ValueError) as e:
        return {"ok": False, "error": f"读取图片失败：{e}"}
    ext = _sniff_image_ext(raw)
    if not ext:
        return {"ok": False, "error": "只支持 PNG / JPG / WEBP / GIF 图片（WebUI 也只认这几种）"}
    dest = os.path.splitext(path)[0] + ".preview" + ext
    tmp = dest + ".tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(raw)
        _clear_previews(path)
        os.replace(tmp, dest)
    except OSError as e:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return {"ok": False, "error": f"保存预览图失败：{e}"}
    return {"ok": True, "path": dest}


def _api_models_remove_preview(self, path):
    try:
        removed = _clear_previews(path)
    except OSError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "removed": len(removed)}


# 拖拽上传识别出的类型 → 显示名
_KIND_LABELS = {
    "lora": "LoRA",
    "full": "大模型（Checkpoint）",
    "dit": "只有 DiT 本体的扩散模型（Anima / Flux / Wan / H3 这类）",
    "te": "文本编码器",
}
# 会主动给建议的目标分类：这几类放错了一定用不了。VAE / 嵌入 / ControlNet 这些
# 键名跟别的类型有重叠，宁可不提醒也不误报（只有 LoRA 放进去时照旧提醒）
_SUGGEST_CATS = {"loras", "checkpoints", "diffusion_models", "text_encoders"}


def _dit_key_here(self):
    """当前模型管理页下，只有 DiT 的扩散模型该进哪个分类"""
    lib = api_library._library_path(self)
    if lib:
        return ml.dit_library_key(lib, self.cfg)
    return "diffusion_models" if cm.is_comfy(self.cfg) else "checkpoints"


def _import_suggest(self, cat, counts):
    """
    拖进来的文件和当前分类明显不符时 → (应该去的分类下标, 识别出的类型)，没有则 (None, "")。
    只在拖进来的文件都是同一类、且对应分类存在时才建议。
    以前只分 LoRA / 大模型两种：Anima、H3 GGUF 这类只有 DiT 的扩散模型被当成大模型，
    在 ComfyUI / 共享模型库里拖进「扩散模型」分类反而提示「放到 Checkpoint」，
    拖进 Checkpoint 却不提醒——放进去 ComfyUI 的 UNet 加载器根本看不到。
    """
    want_by_kind = {"lora": "loras", "full": "checkpoints", "dit": _dit_key_here(self),
                    "te": "text_encoders"}
    kinds = [k for k in want_by_kind if counts.get(k)]
    if len(kinds) != 1:
        return None, ""
    kind = kinds[0]
    want = want_by_kind[kind]
    here = cat.get("key")
    if here == want:
        return None, ""
    if here not in _SUGGEST_CATS and kind != "lora":
        return None, ""
    if here is None and kind == "lora" and cat.get("is_lora"):
        return None, ""        # 「其他: xxx_lora」这类自定义 LoRA 目录
    for i, c in enumerate(self._models_categories):
        if c.get("key") == want:
            return i, kind
    return None, ""


def _api_models_import_plan(self, cat_index, paths):
    """拖拽上传第一步：只读，算出会复制什么、有没有放错分类、空间够不够"""
    try:
        cat = self._models_categories[int(cat_index)]
    except (IndexError, ValueError, TypeError):
        return {"ok": False, "error": "请先在左侧选一个模型分类"}
    if not isinstance(paths, list) or not paths:
        return {"ok": False, "error": "没有收到文件"}
    last = [0.0]

    def scan_progress(i, n, name):   # 文件多的时候让界面看到「分析文件 i/n」而不是卡住
        now = time.monotonic()
        if i == n or now - last[0] >= 0.1:
            last[0] = now
            self._emit("models", "import_scan", i=i, n=n, name=name)
    plan = ml.plan_import(cat["path"], paths, progress=scan_progress)
    items = plan["items"]
    sug, sug_kind = _import_suggest(self, cat, plan["counts"])
    free = plan["free_bytes"]
    return {
        "ok": True,
        "target_label": cat["label"], "target_dir": cat["path"],
        "count": len(items),
        "to_copy": sum(1 for it in items if it["action"] != "skip"),
        "skip": sum(1 for it in items if it["action"] == "skip"),
        "rename": [{"from": os.path.basename(it["src"]), "to": os.path.basename(it["dest"])}
                   for it in items if it["action"] == "rename"],
        "ignored": plan["ignored"][:50], "ignored_count": len(plan["ignored"]),
        "counts": plan["counts"],
        "total_text": _fmt_size(plan["total_bytes"]),
        "no_space": free is not None and plan["total_bytes"] > free,
        "free_text": _fmt_size(free) if free is not None else "",
        "suggest_index": sug,
        "suggest_label": self._models_categories[sug]["label"] if sug is not None else "",
        "suggest_kind": _KIND_LABELS.get(sug_kind, ""),
    }


def _api_models_import_start(self, cat_index, paths):
    """拖拽上传第二步：后台复制。进度走 models/import_progress，结束走 models/import_done"""
    if self._import_thread and self._import_thread.is_alive():
        return {"ok": False, "error": "上一批还在复制，请等它完成或先取消"}
    try:
        cat = self._models_categories[int(cat_index)]
    except (IndexError, ValueError, TypeError):
        return {"ok": False, "error": "分类无效"}
    plan = ml.plan_import(cat["path"], paths or [])
    if not plan["items"]:
        return {"ok": False, "error": "没有可上传的模型文件"}
    if plan["free_bytes"] is not None and plan["total_bytes"] > plan["free_bytes"]:
        return {"ok": False, "error": f"目标磁盘空间不足：需要 {_fmt_size(plan['total_bytes'])}，"
                                      f"剩余 {_fmt_size(plan['free_bytes'])}"}
    self._import_cancel = False

    def work():
        res = ml.run_import(
            plan,
            progress=lambda p: self._emit("models", "import_progress", **p),
            cancelled=lambda: self._import_cancel)
        self._emit("models", "import_done", cat_index=int(cat_index),
                   copied=res["copied"], renamed=res["renamed"], skipped=res["skipped"],
                   failed=[{"name": n, "error": e} for n, e in res["failed"]],
                   cancelled=res["cancelled"], last_dest=res["last_dest"])
        if cat["is_lora"] and res.get("dests"):
            api_library._auto_organize_if_lora(self, res["dests"])

    self._import_thread = self._spawn(work, "model-import")
    return {"ok": True, "total_text": _fmt_size(plan["total_bytes"])}


def _api_models_import_cancel(self):
    self._import_cancel = True
    return {"ok": True}


# 挂到 LauncherApi 上的方法：前端的 window.pywebview.api.<名字> → 这里的函数（launcher_api/__init__.py 统一挂）
API = {
    "models_categories": _api_models_categories,
    "models_list": _api_models_list,
    "models_detail": _api_models_detail,
    "models_hash_lookup": _api_models_hash_lookup,
    "models_batch": _api_models_batch,
    "models_batch_cancel": _api_models_batch_cancel,
    "models_delete": _api_models_delete,
    "models_set_preview": _api_models_set_preview,
    "models_remove_preview": _api_models_remove_preview,
    "models_import_plan": _api_models_import_plan,
    "models_import_start": _api_models_import_start,
    "models_import_cancel": _api_models_import_cancel,
    "models_previews": _api_models_previews,
}
