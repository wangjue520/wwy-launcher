# -*- coding: utf-8 -*-
"""
图片信息：读元数据、提示词拆解、AI 分析。
"""
import collections
import os
import re
import subprocess
import time

import config_manager as cm
import civitai_downloader as cd
import image_meta_core as imc
import meta_engine as me
import model_library as ml
import diagnose_llm as dl

from launcher_api import civitai as api_civitai
from launcher_api import models as api_models
from launcher_api import library as api_library
from launcher_api import diag as api_diag
from launcher_api.common import (
    _fmt_size, _image_data_url, _preview_cleanup, _preview_last_mode, _preview_link, _safe_size,
)


def _api_meta_load(self, path):
    path = (path or "").strip()
    if not path or not os.path.isfile(path):
        return {"ok": False, "error": "文件不存在"}
    t_all = time.perf_counter()
    t0 = time.perf_counter()
    try:
        meta = imc.extract_image_metadata(path)
    except imc.ImageMetaError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    ms_parse = (time.perf_counter() - t0) * 1000

    # 目录没变就不写盘。原来每打开一张图都 save_config 一次，
    # 同一个文件夹里连着看几十张图 = 几十次无谓的磁盘写入
    t0 = time.perf_counter()
    new_dir = os.path.dirname(path)
    if self.cfg.get("meta_last_dir") != new_dir:
        try:
            self.cfg["meta_last_dir"] = new_dir
            cm.save_config(self.cfg)
        except OSError:
            pass
    ms_cfg = (time.perf_counter() - t0) * 1000

    self._meta_current = meta
    self._meta_meta = meta.pop("_meta")
    self._meta_path = path
    self._meta_refs = meta["refs"]
    self._meta_lookup_result = {}
    self._meta_name_searches = {}
    self._meta_local = {}

    f = meta["file"]
    file_bits = []
    if f["width"] and f["height"]:
        file_bits.append(f"{f['width']}×{f['height']}")
    if f["format"]:
        file_bits.append(f["format"])
    if f["size_kb"]:
        file_bits.append(f"{f['size_kb']:.0f} KB" if f["size_kb"] >= 1
                         else f"{f['size_kb']} KB")

    resp = {
        "ok": True,
        "path": path,
        # 预览只回一个相对路径（几十字节），图片数据由浏览器自己读盘。
        # 不再有"大图 = 大载荷"这回事，所以也不需要什么大小阈值了。
        "preview": None,   # 占位，下面测完耗时再填
        "preview_size": _safe_size(path),
        "source": meta["source"],
        "tone": meta["tone"],
        "file_info": "　·　".join(file_bits),
        "has_meta": meta["has_meta"],
        "prompt": meta["prompt"],
        "negative": meta["negative"],
        "text_boxes": meta.get("text_boxes") or [],
        "text_stages": meta.get("text_stages") or [],
        "can_ai": bool(meta.get("can_ai")),
        "has_workflow": bool(meta.get("can_ai")),      # 图里有 ComfyUI 节点图：可以预览
        "rows": meta["rows"],
        "loras": meta["loras"],
        "characters": meta["characters"],
        "civitai": meta["civitai"],
        "from_sidecar": meta["from_sidecar"],
        "raw_text": meta["raw_text"],
        "refs_count": len(self._meta_refs),
    }

    t0 = time.perf_counter()
    resp["preview"] = self._make_preview(path)
    ms_preview = (time.perf_counter() - t0) * 1000

    # 各阶段耗时一起回去。图片信息页会把它显示在来源徽章旁边——
    # 与其凭感觉争论"卡不卡"，不如让数字直接摆在界面上。
    resp["timing"] = {
        "parse": round(ms_parse, 1),
        "preview": round(ms_preview, 1),
        "config": round(ms_cfg, 1),
        "total": round((time.perf_counter() - t_all) * 1000, 1),
        "preview_mode": (_preview_last_mode[0] if (resp["preview"] or "").startswith("_preview/")
                         else ("data URL 兜底" if resp["preview"] else "无")),
    }
    if not meta["has_meta"]:
        resp["prompt"] = ("（这个文件里没有找到生成参数）\n\n"
                          "常见原因：截图、微信/QQ 传输、网站二次压缩都会把元数据整段抹掉。"
                          "顺带一提，这个解析器连隐写 PNG（参数藏在像素里的那种）也会尝试读取，"
                          "读不到基本就是真的没有了。")
    return resp


def _api_meta_scan_missing(self):
    if not self._meta_refs:
        return {"ok": False, "error": "当前图片没有可检测的模型引用"}
    root = (self.cfg.get("webui_root") or "").strip()
    lib = api_library._library_path(self)
    if not root and not lib:
        return {"ok": False, "error": "请先在「一键启动」页设置好 WebUI 根目录，才能判断本地是否已有这些模型"}

    self._meta_lookup_result = {}
    self._meta_local = {}      # idx → 本地已有的文件（按名字搜索时用它判断这张图的底模）
    rows = []
    lookups = []
    for idx, ref in enumerate(self._meta_refs):
        row = {"idx": idx, "role": ref["role"], "name": ref["name"]}
        local_path = _meta_find_local(self, ref)
        if local_path:
            row["state"] = "local"
            self._meta_local[idx] = local_path
        elif not ref.get("hash"):
            row["state"] = "no_hash"
        else:
            row["state"] = "querying"
            lookups.append((idx, ref))
        rows.append(row)

    if lookups:
        api_key = (self.cfg.get("civitai_api_key") or "").strip() or None

        def work():
            for idx, ref in lookups:
                try:
                    info = cd.fetch_version_info_by_hash(ref["hash"], api_key)
                    primary = next((f for f in info["files"] if f["primary"]),
                                   info["files"][0] if info["files"] else None)
                    if primary:
                        self._meta_lookup_result[idx] = {
                            "ok": True, "version_info": info, "file_info": primary}
                        self._emit("meta", "missing_row", idx=idx, state="found",
                                   file_name=primary["name"],
                                   size_mb=round((primary.get("sizeKB") or 0) / 1024, 1))
                    else:
                        self._emit("meta", "missing_row", idx=idx, state="not_found",
                                   error="该版本在 Civitai 上没有可下载的文件")
                except cd.CivitaiError as e:
                    self._emit("meta", "missing_row", idx=idx, state="not_found", error=str(e))
                except Exception as e:
                    self._emit("meta", "missing_row", idx=idx, state="not_found",
                               error=f"{type(e).__name__}: {e}")
            has_dl = any(r.get("ok") for r in self._meta_lookup_result.values())
            self._emit("meta", "scan_done", has_downloadable=has_dl)

        self._spawn(work, name="meta-lookup")
    return {"ok": True, "rows": rows, "querying": len(lookups)}


def _meta_find_local(self, ref):
    """图里引用的模型在本机（当前实例 + 共享模型库）哪里；没有返回 None"""
    lib = api_library._library_path(self)
    lib_key = ml.ROLE_TO_LIBRARY_KEY.get(ref["role"]) if lib else None
    extra = ml.library_dir_variants(lib, lib_key) if lib_key else []
    if lib and ref["role"] == "Checkpoint":
        extra = extra + ml.library_dir_variants(lib, "diffusion_models")   # 只有 DiT 的主模型
    return imc.find_local_model_file(
        api_library._models_root(self.cfg), ref["role"], ref["name"], self.cfg.get("webui_branch", ""),
        extra_dirs=extra)


def _meta_save_name(ref_name, file_name):
    """
    缺失模型存成什么文件名：图里写的名字（只取文件名部分）+ 下载文件的扩展名。
    图里的名字没法当文件名（空、含非法字符）时退回 Civitai 上的原名。
    """
    file_name = os.path.basename(str(file_name or "").replace("\\", "/")).strip()
    base = os.path.basename(str(ref_name or "").replace("\\", "/")).strip()
    ext = os.path.splitext(file_name)[1]
    stem, ref_ext = os.path.splitext(base)
    if ref_ext.lower() not in imc._MODEL_FILE_EXTS:
        stem = base          # 图里的名字不带扩展名，但本身可能带点（anime.v2）
    stem = stem.strip().rstrip(".")
    if not stem or not ext or stem in (".", "..") or re.search(r'[<>:"/\\|?*\x00-\x1f]', stem):
        return file_name
    return stem + ext


def _meta_image_base(self):
    """这张图的底模（按图里的大模型判断）→ (底模, 依据)；判断不了返回 ("", "")"""
    for idx, ref in enumerate(self._meta_refs):
        if ref["role"] != "Checkpoint":
            continue
        local = (getattr(self, "_meta_local", None) or {}).get(idx)
        if local:
            b = api_models.read_sidecar_base_model(local)
            if b:
                return b, "本地大模型的信息"
        found = (self._meta_lookup_result or {}).get(idx) or {}
        b = (found.get("version_info") or {}).get("base_model")
        if b:
            return b, "按哈希查到的大模型"
        b = cd.guess_base_from_name(local or ref["name"])
        if b:
            return b, "大模型的文件名"
    return "", ""


def _api_meta_name_search(self, idx, all_bases=False):
    idx = int(idx)
    if not (0 <= idx < len(self._meta_refs)):
        return {"ok": False, "error": "引用无效"}
    ref = self._meta_refs[idx]
    base, why = ("", "") if all_bases else _meta_image_base(self)
    api_key = (self.cfg.get("civitai_api_key") or "").strip() or None

    def work():
        try:
            results, filtered = cd.search_models_smart(ref["name"], ref["role"], base, api_key)
            self._meta_name_searches[idx] = results
            candidates = []
            for r in results:
                f = r["match_file"]
                candidates.append({
                    "model": r["model_name"], "version": r.get("version_name") or "",
                    "type": r.get("model_type") or "", "file": f["name"],
                    "size_mb": round((f.get("sizeKB") or 0) / 1024, 1),
                    "base": r.get("base_model") or "未知底模",
                    "exact": r["exact"], "base_match": r["base_match"],
                })
            self._emit("meta", "name_result", idx=idx, ok=True, candidates=candidates,
                       base=base, base_why=why, filtered=filtered, all_bases=bool(all_bases))
        except cd.CivitaiError as e:
            self._emit("meta", "name_result", idx=idx, ok=False, error=str(e))
        except Exception as e:
            self._emit("meta", "name_result", idx=idx, ok=False,
                       error=f"{type(e).__name__}: {e}")

    self._spawn(work, name="meta-name-search")
    return {"ok": True}


def _api_meta_choose_candidate(self, idx, cand_idx):
    idx, cand_idx = int(idx), int(cand_idx)
    results = self._meta_name_searches.get(idx) or []
    if not (0 <= cand_idx < len(results)):
        return {"ok": False, "error": "候选无效"}
    chosen = results[cand_idx]
    # 搜索时挑好的文件（文件名完全一致的那个）；旧格式的结果才退回主文件
    primary = chosen.get("match_file") or next((f for f in chosen["files"] if f["primary"]),
                                               chosen["files"][0] if chosen["files"] else None)
    if not primary:
        return {"ok": False, "error": "选中的候选没有可下载的文件"}
    self._meta_lookup_result[idx] = {"ok": True, "version_info": chosen, "file_info": primary}
    return {"ok": True, "file_name": primary["name"],
            "size_mb": round((primary.get("sizeKB") or 0) / 1024, 1)}


def _api_meta_download(self, indexes):
    root = (self.cfg.get("webui_root") or "").strip()
    if not root and not api_library._library_path(self):
        return {"ok": False, "error": "请先在「一键启动」页设置好 WebUI 根目录"}

    items = []
    for idx in (indexes or []):
        idx = int(idx)
        result = self._meta_lookup_result.get(idx)
        if not result or not result.get("ok"):
            continue
        if not (0 <= idx < len(self._meta_refs)):
            continue
        ref = self._meta_refs[idx]
        folder = imc.role_folder(ref["role"], self.cfg.get("webui_branch", "")) or "models/Other"
        vi, fi = result["version_info"], result["file_info"]
        role = ref["role"]
        if role == "Checkpoint":
            # 图里记的是「大模型」，但 Anima / Flux / H3 这类只有 DiT 本体，ComfyUI 和共享库要放 diffusion_models
            role = cd.file_role(fi, vi.get("model_type") or "Checkpoint", vi.get("base_model", "")) or role
        dest_dir, _where = (api_civitai._role_dest(self, role, folder) if role != ref["role"]
                            else api_library._download_dest(self, folder))
        if not dest_dir or not os.path.isabs(dest_dir):
            continue   # 没开库、也没设根目录的类型：无处可放
        # 按图片里写的名字存：Civitai 上的文件名常和图里不一样（作者改过名、按名字搜到的是
        # 别的写法），按原名存下来，WebUI 的 <lora:名字> 和 ComfyUI 工作流照样找不到，
        # 看起来就是「下载完成了但模型没出现」
        save_name = _meta_save_name(ref["name"], fi.get("name"))
        if save_name and save_name != fi.get("name"):
            fi = dict(fi, name=save_name, original_name=fi.get("name"))
        items.append((idx, vi, fi, dest_dir))
    if not items:
        return {"ok": False, "error": "请先在列表里勾选要下载的模型"}

    api_key = (self.cfg.get("civitai_api_key") or "").strip() or None
    total_count = len(items)
    item_totals = {idx: max(0, int((fi.get("sizeKB") or 0) * 1024))
                   for idx, _vi, fi, _dest in items}
    bytes_total = sum(item_totals.values())

    def work():
        done_count = success_count = failed_count = 0
        received = {idx: 0 for idx, _vi, _fi, _dest in items}
        success_paths = []
        last_progress = [0.0]

        def overall():
            self._emit("meta", "dl_overall", done=done_count, total=total_count,
                       downloaded=sum(received.values()), bytes_total=bytes_total)

        for idx, version_info, file_info, dest_dir in items:
            if self._meta_dl_cancel:
                break
            name = file_info.get("name") or "模型"

            def on_progress(downloaded, total, i=idx):
                received[i] = max(0, int(downloaded or 0))
                now = time.monotonic()
                # 每个 256KB 块都 evaluate_js 会让 WebView2 在大模型下载时假死。
                # 最多每 250ms 刷一次；最后一块始终发送，保证能到 100%。
                if (not total or downloaded < total) and now - last_progress[0] < 0.25:
                    return
                last_progress[0] = now
                self._emit("meta", "dl_progress", idx=i, downloaded=downloaded, total=total,
                           name=name)
                overall()

            try:
                self._emit("meta", "dl_stage", idx=idx, stage="download",
                           text=f"开始下载 {name} → {dest_dir}", path=dest_dir)
                final_path, hash_ok = cd.download_file(
                    file_info, dest_dir, api_key, progress_cb=on_progress,
                    cancel_flag=lambda: self._meta_dl_cancel,
                )
                received[idx] = item_totals[idx]
                if hash_ok is False:
                    raise cd.CivitaiError(
                        f"SHA-256 校验未通过，损坏文件已保留为 {final_path}；请删除 .broken 后重试")

                self._emit("meta", "dl_stage", idx=idx, stage="verify", text="正在核对模型类型")
                # 和模型下载页一样：按文件内容核对类型，放错了就挪到对的分类。
                final_path = api_civitai._relocate_by_content(
                    self, final_path, dest_dir, dest_dir,
                    lambda t: self._emit("meta", "dl_log", idx=idx, text=t))
                if (not final_path or final_path.endswith((".part", ".broken"))
                        or not os.path.isfile(final_path) or os.path.getsize(final_path) <= 0):
                    raise cd.CivitaiError(f"下载结束后没有找到有效的模型文件：{final_path or dest_dir}")

                self._emit("meta", "dl_stage", idx=idx, stage="save", text="正在写入模型信息")
                try:
                    cd.save_sidecar_metadata(final_path, version_info, file_info)
                    cd.download_preview_image(final_path, version_info, api_key)
                except Exception as e:
                    # 附属信息失败不影响模型本体，必须如实标警告而不是把模型说成没下好。
                    self._emit("meta", "dl_log", idx=idx,
                               text=f"模型已保存，但封面或 Civitai 信息写入失败：{e}")
                self._meta_local[idx] = final_path
                success_paths.append(final_path)
                success_count += 1
                # 再按「检测缺失模型」同样的规则找一遍：找不到说明放的位置这台实例不读
                warn = ""
                if not _meta_find_local(self, self._meta_refs[idx]):
                    warn = ("文件已保存，但按这张图里的名字在当前实例的模型目录里找不到它"
                            "（可能被挪到了别的分类）。请点「定位文件」确认位置")
                renamed = file_info.get("original_name") or ""
                self._emit("meta", "dl_item", idx=idx, ok=True,
                           name=os.path.basename(final_path), file_name=os.path.basename(final_path),
                           path=final_path, size=os.path.getsize(final_path),
                           renamed_from=renamed, warn=warn)
            except cd.CivitaiError as e:
                failed_count += 1
                status = getattr(e, "status", None)
                need_key = status in (401, 403)
                error = str(e)
                if need_key:
                    error = (f"Civitai 拒绝下载（{status}）：这个模型要登录后才能下载，"
                             "点「填写 Civitai Key」填上后重试" if getattr(e, "need_login", False) else
                             f"Civitai 拒绝下载（{status}）：已带上 API Key 仍被拒，可能 Key 已失效，"
                             "或这是抢先体验 / 付费才能下的版本")
                self._emit("meta", "dl_item", idx=idx, ok=False, error=error,
                           need_key=need_key, has_key=bool(api_key), status=status)
            except Exception as e:
                failed_count += 1
                self._emit("meta", "dl_item", idx=idx, ok=False,
                           error=f"{type(e).__name__}: {e}")
            finally:
                done_count += 1
                overall()

        cancelled = bool(self._meta_dl_cancel)
        if success_paths:
            self._emit("models", "changed", paths=success_paths)
        self._emit("meta", "dl_done", ok=not failed_count and not cancelled,
                   success=success_count, failed=failed_count, cancelled=cancelled,
                   paths=success_paths)

    # 检查与置位必须原子，连点按钮也不能启动两个写同一文件的线程。
    with self._meta_dl_lock:
        if self._meta_dl_thread and self._meta_dl_thread.is_alive():
            return {"ok": False, "error": "已有下载任务在进行中"}
        self._meta_dl_cancel = False
        self._meta_dl_thread = self._spawn(work, name="meta-download")
    return {"ok": True, "total": total_count, "bytes_total": bytes_total}


def _api_meta_download_cancel(self):
    if self._meta_dl_thread and self._meta_dl_thread.is_alive():
        self._meta_dl_cancel = True
        self._emit("meta", "dl_stage", idx=-1, stage="cancelling",
                   text="正在取消；网络读取最多等待 45 秒，已下载部分会保留供续传")
        return {"ok": True}
    return {"ok": False, "error": "当前没有下载任务"}


def _api_mirror_status_text(self):
    mode = self.cfg.get("mirror_mode", "auto")
    if mode == "always":
        return "当前：强制使用国内镜像"
    if mode == "never":
        return "当前：强制使用官方源"
    cached = self.cfg.get("mirror_detected", "")
    if cached == "cn":
        return "当前：已检测为国内网络，下载走镜像加速"
    if cached == "global":
        return "当前：可直连国外站点，使用官方源"
    return "当前：尚未检测，首次下载时会自动检测一次"


def _proxy_public(self):
    import proxy_manager as pm
    st = pm.auto_state()
    using = pm.effective(self.cfg)
    return {"enabled": bool(self.cfg.get("proxy_enabled")), "url": self.cfg.get("proxy_url", ""),
            "auto": bool(self.cfg.get("proxy_auto", True)), "auto_state": st["state"], "auto_url": st["url"],
            "auto_label": st["label"], "using": using, "status": pm.describe(self.cfg)}


def _proxy_autodetect_now(self):
    """在调用方的线程里检测一次本机的梯子并推给界面。用上 / 撤掉代理后，GitHub 能不能直连、
    该不该走镜像的结论都会变，清掉缓存下次联网重新探测。"""
    import proxy_manager as pm
    st = pm.refresh_auto(self.cfg, log=lambda t: print(t, flush=True))
    if st.get("changed"):
        with self._cfg_lock:
            self.cfg["mirror_detected"] = ""
            self.cfg["github_mirror_detected"] = ""
        self._emit("settings", "mirror_status", ok=True, text=self._mirror_status_text())
    self._emit("settings", "proxy_status", **_proxy_public(self))
    return st


def _api_proxy_autodetect(self):
    """后台检测本机的梯子（启动时调一次；设置页勾选「自动检测」时也调）"""
    import proxy_manager as pm
    if not pm.auto_enabled(self.cfg):
        return {"ok": True, "skipped": True}
    self._spawn(lambda: _proxy_autodetect_now(self), name="proxy-autodetect")
    return {"ok": True}


def _api_proxy_auto_set(self, on):
    """开 / 关「没填代理时自动检测本机的梯子」"""
    import proxy_manager as pm
    with self._cfg_lock:
        self.cfg["proxy_auto"] = bool(on)
        try:
            cm.save_config(self.cfg)
        except OSError as e:
            return {"ok": False, "error": f"设置没保存上：{e}"}
    self._spawn(lambda: _proxy_autodetect_now(self), name="proxy-autodetect")   # 关掉时这一步负责把自动用上的撤掉
    return dict(_proxy_public(self), ok=True, status="正在检测本机的梯子…" if pm.auto_enabled(self.cfg) else pm.describe(self.cfg))


def _api_redetect_network(self):
    """重新探测网络环境（线程里跑，探测要约 6 秒）"""
    def work():
        try:
            import mirror_manager as mm
            _proxy_autodetect_now(self)      # 先看梯子：用不用得上代理决定了后面「能不能直连」的结论
            self.cfg["mirror_detected"] = ""
            self.cfg["github_mirror_detected"] = ""
            result = mm.detect_network_environment()
            self.cfg["mirror_detected"] = result
            cm.save_config(self.cfg)
            self._emit("settings", "mirror_status", ok=True,
                       text=self._mirror_status_text())
        except Exception as e:
            self._emit("settings", "mirror_status", ok=False, text=f"检测失败: {e}")
    self._spawn(work, name="redetect-network")
    return {"ok": True}


def _api_proxy_get(self):
    return dict(_proxy_public(self), ok=True)


def _api_proxy_set(self, enabled, url):
    """保存并立即生效（启动器自身马上生效；已在运行的 WebUI/ComfyUI 要重启才会用上）"""
    import proxy_manager as pm
    url = (url or "").strip()
    if enabled:
        norm, err = pm.normalize(url)
        if err:
            return {"ok": False, "error": err}
        url = norm
    with self._cfg_lock:
        changed = bool(enabled) != bool(self.cfg.get("proxy_enabled")) or (
            enabled and url != self.cfg.get("proxy_url"))
        self.cfg["proxy_enabled"] = bool(enabled)
        if url:     # 关掉时地址留着，下次打开不用再填
            self.cfg["proxy_url"] = url
        if changed:
            # 走不走代理，GitHub 能不能直连、该不该用镜像的结论都会变，下次联网重新探测
            self.cfg["mirror_detected"] = ""
            self.cfg["github_mirror_detected"] = ""
            pm.clear_auto()
        pm.apply(self.cfg)
        try:
            cm.save_config(self.cfg)
        except OSError:
            pass
    if changed:
        self._emit("settings", "mirror_status", ok=True, text=self._mirror_status_text())
        if pm.auto_enabled(self.cfg):
            # 刚把手填的代理关了：轮到自动检测接手，结果走 settings/proxy_status 事件
            self._spawn(lambda: _proxy_autodetect_now(self), name="proxy-autodetect")
    return dict(_proxy_public(self), ok=True, url=url)


def _api_proxy_test(self, url):
    """用填的地址（不必先保存）访问 HuggingFace / GitHub / PyPI，几秒到二十几秒"""
    import proxy_manager as pm
    norm, err = pm.normalize(url)
    if err:
        return {"ok": False, "error": err}
    return {"ok": True, "url": norm, "results": pm.test(norm)}


def _meta_require_current(self):
    if not self._meta_current or not self._meta_meta:
        return None
    return self._meta_meta


def _api_meta_save(self, prompt, negative, rows, output_path=None, include_workflow=True):
    """
    把编辑后的提示词/参数写回图片。

    走的是容器块手术：像素字节一个都不动，所以 JPEG 反复保存不掉画质、
    动图的帧不会丢、第三方工具写的数据块原样留着。
    """
    m = self._meta_meta
    if m is None:
        return {"ok": False, "error": "请先打开一张图片"}
    path = self._meta_path
    if not path or not os.path.isfile(path):
        return {"ok": False, "error": "源文件已不存在"}

    m.positive_prompt = prompt if prompt is not None else m.positive_prompt
    m.negative_prompt = negative if negative is not None else m.negative_prompt
    _apply_edited_rows(m, rows or [])

    try:
        mode = me.save_metadata(path, m, output_path=(output_path or None),
                                include_comfy_workflow=bool(include_workflow))
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    saved_to = output_path or path
    label = {"comfy": "已按 ComfyUI 工作流写回（提示词落进了节点，拖回 ComfyUI 可直接重跑）",
             "nai": "已按 NovelAI 原生格式写回（专有参数和角色插槽都保留了）",
             "webui": "已按 A1111 标准参数文本写回",
             "json": "已保存为工作流 JSON"}.get(mode, "已保存")
    return {"ok": True, "path": saved_to, "mode": mode, "message": label}


def _api_meta_save_warnings(self, prompt, negative, rows, output_path=None):
    """保存前的损失预告。"""
    m = self._meta_meta
    if m is None:
        return {"ok": False, "error": "请先打开一张图片"}
    m.positive_prompt = prompt if prompt is not None else m.positive_prompt
    m.negative_prompt = negative if negative is not None else m.negative_prompt
    _apply_edited_rows(m, rows or [])
    try:
        fatal, warns = me.collect_save_warnings(
            self._meta_path, m, output_path=(output_path or None))
    except Exception as e:
        return {"ok": True, "fatal": None, "warnings": [f"检查时出错：{e}"]}
    return {"ok": True, "fatal": fatal, "warnings": warns}


def _api_meta_strip(self, paths=None, in_place=True):
    """清除元数据（分享前去掉提示词）。paths 为空时处理当前图片。"""
    targets = [p for p in (paths or ([self._meta_path] if self._meta_path else [])) if p]
    if not targets:
        return {"ok": False, "error": "没有要处理的图片"}
    done, failed = [], []
    for p in targets:
        try:
            out = p if in_place else _suffixed_path(p, "_clean")
            me.strip_metadata(p, output_path=None if in_place else out)
            done.append(out if not in_place else p)
        except Exception as e:
            failed.append({"path": p, "error": f"{type(e).__name__}: {e}"})
    return {"ok": True, "done": len(done), "failed": failed, "paths": done}


def _api_meta_batch_load(self, paths):
    """批量：展开路径（含文件夹）并逐张解析出摘要，给列表面板用。"""
    files = []
    for p in (paths or []):
        if os.path.isdir(p):
            for dirpath, _d, names in os.walk(p):
                for n in sorted(names):
                    if os.path.splitext(n)[1].lower() in imc.MEDIA_EXTS:
                        files.append(os.path.join(dirpath, n))
        elif os.path.isfile(p) and os.path.splitext(p)[1].lower() in (
                imc.MEDIA_EXTS + (".json",)):
            files.append(p)
    files = list(dict.fromkeys(files))
    if not files:
        return {"ok": False, "error": "没有找到图片文件"}

    self._meta_batch = files
    items = []
    for i, p in enumerate(files):
        try:
            r = imc.extract_image_metadata(p)
            items.append({"idx": i, "path": p, "name": os.path.basename(p),
                          "source": r["source"], "tone": r["tone"],
                          "has_meta": r["has_meta"],
                          "prompt": (r["prompt"] or "")[:120]})
        except Exception as e:
            items.append({"idx": i, "path": p, "name": os.path.basename(p),
                          "source": "读取失败", "tone": "plain",
                          "has_meta": False, "prompt": str(e)[:120]})
    return {"ok": True, "items": items, "total": len(files)}


def _api_meta_batch_export_txt(self, indexes=None, out_dir=None):
    """
    批量导出提示词为同名 .txt —— 拿现成的图直接凑 LoRA 训练集时很省事。
    out_dir 为空则写在图片旁边。
    """
    files = self._meta_batch or ([self._meta_path] if self._meta_path else [])
    if indexes:
        files = [files[i] for i in indexes if 0 <= i < len(files)]
    if not files:
        return {"ok": False, "error": "没有要导出的图片"}
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    done, skipped, failed = 0, 0, []
    for p in files:
        try:
            r = imc.extract_image_metadata(p)
            text = (r["prompt"] or "").strip()
            if not text:
                skipped += 1
                continue
            base = os.path.splitext(os.path.basename(p))[0] + ".txt"
            dst = os.path.join(out_dir, base) if out_dir else \
                os.path.splitext(p)[0] + ".txt"
            with open(dst, "w", encoding="utf-8") as f:
                f.write(text)
            done += 1
        except Exception as e:
            failed.append({"path": p, "error": str(e)})
    return {"ok": True, "done": done, "skipped": skipped, "failed": failed}


def _api_meta_diff(self, idx_a, idx_b):
    """两张图的参数对比：返回并排的 [[键, A值, B值, 是否不同], ...]。"""
    files = self._meta_batch or []
    try:
        pa, pb = files[idx_a], files[idx_b]
    except (IndexError, TypeError):
        return {"ok": False, "error": "请先在列表里选中两张图片"}
    try:
        ra, rb = imc.extract_image_metadata(pa), imc.extract_image_metadata(pb)
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    def as_map(r):
        d = {"正向提示词": r["prompt"], "负向提示词": r["negative"], "来源": r["source"]}
        d.update({k: v for k, v in r["rows"]})
        return d

    ma, mb = as_map(ra), as_map(rb)
    keys = list(ma) + [k for k in mb if k not in ma]
    rows = [[k, ma.get(k, ""), mb.get(k, ""), ma.get(k, "") != mb.get(k, "")]
            for k in keys]
    return {"ok": True, "a": {"path": pa, "name": os.path.basename(pa)},
            "b": {"path": pb, "name": os.path.basename(pb)},
            "rows": rows,
            "diff_count": sum(1 for r in rows if r[3])}


def _api_meta_lora_info(self, path):
    """
    读 LoRA / Checkpoint 的 safetensors 元数据：架构、训练超参、
    触发词词频、ModelSpec、AutoV2 哈希（可直接拿去 Civitai 查）。
    """
    path = (path or "").strip()
    if not path or not os.path.isfile(path):
        return {"ok": False, "error": "文件不存在"}
    try:
        lm = me.LoraParser.read_lora_metadata(path)
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    if getattr(lm, "error", ""):
        return {"ok": False, "error": lm.error}

    rows = []
    for label, attr in (("模型名", "model_name"), ("底模", "base_model"),
                        ("网络类型", "network_module"), ("Network Dim", "network_dim"),
                        ("Network Alpha", "network_alpha"), ("学习率", "learning_rate"),
                        ("UNet 学习率", "unet_lr"), ("文本编码器学习率", "text_encoder_lr"),
                        ("优化器", "optimizer"), ("学习率调度", "lr_scheduler"),
                        ("训练分辨率", "resolution"), ("训练图片数", "num_train_images"),
                        ("重复次数", "num_repeats"), ("Epoch 数", "num_epochs"),
                        ("批大小", "batch_size"), ("混合精度", "mixed_precision"),
                        ("Clip Skip", "clip_skip"), ("噪声偏移", "noise_offset"),
                        ("训练备注", "training_comment"), ("训练时间", "training_started_at")):
        v = getattr(lm, attr, None)
        if v not in (None, "", "None"):
            rows.append([label, str(v)])

    return {
        "ok": True,
        "file": {"name": os.path.basename(path),
                 "size_text": _fmt_size(os.path.getsize(path))},
        "kind": getattr(lm, "kind", "") or "LoRA",
        "arch": getattr(lm, "architecture", "") or getattr(lm, "base_model", "") or "未识别",
        "sha256": getattr(lm, "sha256", "") or "",
        "autov2": getattr(lm, "autov2", "") or "",
        "rows": rows,
        "tags": [{"tag": t.tag, "count": t.count}
                 for t in (getattr(lm, "tag_frequency", None) or [])[:40]],
        "editable": {k: v for k, v in (getattr(lm, "raw_metadata", None) or {}).items()
                     if k.startswith("modelspec.")},
    }


def _apply_edited_rows(m, rows):
    """把界面上改过的参数行写回 SamplerParameters。只认我们确实支持的字段。"""
    setters = {
        "步数": ("steps", _to_int), "CFG": ("cfg_scale", _to_float),
        "种子": ("seed", _to_int), "采样器": ("sampler_name", str),
        "调度器": ("scheduler", str), "尺寸": ("size", str),
        "模型": ("model_name", str), "模型哈希": ("model_hash", str),
        "重绘幅度": ("denoising_strength", _to_float),
        "Clip skip": ("clip_skip", _to_int),
    }
    for item in rows:
        try:
            key, val = item[0], item[1]
        except (IndexError, TypeError):
            continue
        hit = setters.get(key)
        if not hit:
            continue
        attr, conv = hit
        val = (val or "").strip() if isinstance(val, str) else val
        if val == "":
            continue
        try:
            setattr(m.params, attr, conv(val))
        except (TypeError, ValueError):
            continue


def _to_int(v):
    return int(float(str(v).strip()))


def _to_float(v):
    return float(str(v).strip())


def _suffixed_path(path, suffix):
    stem, ext = os.path.splitext(path)
    return stem + suffix + ext


def _make_preview(self, path):
    """给一张图准备可被网页直接引用的预览地址。"""
    self._preview_seq += 1
    url = _preview_link(path, self._preview_seq)
    if url:
        _preview_cleanup(self._preview_seq)
        return url
    # 兜底：web/_preview 建不出来（只读安装目录等），退回 data URL。
    # 这条路才受大小限制，因为它真的要过桥。
    return _image_data_url(path)


def _api_meta_preview(self, path, force=False):
    """保留给前端的显式重取入口（比如用户点了「重新加载预览」）。"""
    path = (path or "").strip()
    if not path or not os.path.isfile(path):
        return {"ok": False, "error": "文件不存在"}
    return {"ok": True, "preview": self._make_preview(path), "size": _safe_size(path)}


def _api_reveal_image(self, path):
    """用系统默认看图工具打开（预览太大时的退路）"""
    path = (path or "").strip()
    if not path or not os.path.isfile(path):
        return {"ok": False, "error": "文件不存在"}
    try:
        if os.name == "nt":
            os.startfile(path)  # noqa: S606
        else:
            subprocess.Popen(["xdg-open", path])
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    return {"ok": True}


def _meta_response(meta, path):
    """组装给前端的响应。按路径读和前端直读两条路共用，免得两边慢慢跑偏。"""
    f = meta["file"]
    bits = []
    if f["width"] and f["height"]:
        bits.append(f"{f['width']}×{f['height']}")
    if f["format"]:
        bits.append(f["format"])
    if f["size_kb"]:
        bits.append(f"{f['size_kb']:.0f} KB")

    resp = {
        "ok": True,
        "path": path,
        "source": meta["source"],
        "tone": meta["tone"],
        "file_info": "　·　".join(bits),
        "has_meta": meta["has_meta"],
        "prompt": meta["prompt"],
        "negative": meta["negative"],
        "text_boxes": meta.get("text_boxes") or [],
        "text_stages": meta.get("text_stages") or [],
        "can_ai": bool(meta.get("can_ai")),
        "has_workflow": bool(meta.get("can_ai")),      # 图里有 ComfyUI 节点图：可以预览
        "rows": meta["rows"],
        "loras": meta["loras"],
        "characters": meta["characters"],
        "civitai": meta["civitai"],
        "from_sidecar": meta["from_sidecar"],
        "raw_text": meta["raw_text"],
        "refs_count": len(meta["refs"]),
    }
    if not meta["has_meta"]:
        resp["prompt"] = ("（这个文件里没有找到生成参数）\n\n"
                          "常见原因：截图、微信/QQ 传输、网站二次压缩都会把元数据整段抹掉。")
    return resp


def _api_meta_parse(self, container, name="", size=0, path=""):
    """
    直接解析前端送来的容器数据（PNG 文本块 / EXIF），不读盘、不要路径。

    这是「拖一张图进来」的主通道。原来那条路是：drop 事件绕到 Python 侧
    去取 pywebviewFullPath，拿到路径再回前端，然后后端按路径重新读一遍文件。
    那条桥要序列化整个事件对象，实测是整个流程里最慢的一环 —— 界面上显示的
    「解析 1ms」是真的，但它只覆盖了后端读文件那一小段，前面等路径的时间
    根本没被算进去。

    现在浏览器手里有完整字节，就地把元数据抠出来（web/js/imgcontainer.js），
    只把这几 KB 文本送过来。图片本体一个字节都不过桥，路径也不需要。
    解析调度和各家格式的门禁跟按路径读完全共用，不存在两套解析器。
    """
    if not isinstance(container, dict):
        return {"ok": False, "error": "无效的图片数据"}
    t0 = time.perf_counter()
    try:
        m = me.reader.parse_container(container, path or "", int(size or 0))
        meta = imc.present(m)
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    ms_parse = (time.perf_counter() - t0) * 1000

    self._meta_meta = meta.pop("_meta")
    self._meta_current = meta
    self._meta_path = path or ""
    self._meta_refs = meta["refs"]
    self._meta_lookup_result = {}
    self._meta_name_searches = {}
    self._meta_local = {}

    resp = _meta_response(meta, path or name)
    resp["name"] = name or os.path.basename(path or "")
    resp["timing"] = {"parse": round(ms_parse, 1), "mode": "前端直读"}
    # 前端拿不到路径时，隐写 PNG 和同名 txt 这两条要读原文件的路径走不了。
    # 真遇到「什么都没读出来」，前端会再走一次按路径的完整解析补上。
    resp["needs_deep"] = (not meta["has_meta"]) and not path
    return resp


def _api_meta_deep(self, path):
    """
    按磁盘路径做完整解析（含隐写 PNG 像素扫描、同名 sidecar）。
    只在前端直读什么都没读出来时才调，属于兜底而不是主路径。
    """
    return _api_meta_load(self, path)


def _api_meta_workflow(self):
    """预览工作流：图片信息页当前这张（图片 / 视频 / 工作流 .json）"""
    m = getattr(self, "_meta_meta", None)
    if m is None:
        return {"ok": False, "error": "先在图片信息页打开一张图"}
    return workflow_response(m)


def workflow_response(m):
    """元数据 → 前端画图用的结构，图片信息页和输出管理共用"""
    import workflow_view
    try:
        view = workflow_view.build(m)
    except Exception as e:
        print(f"[工作流预览] 整理失败：{type(e).__name__}: {e}", flush=True)
        return {"ok": False, "error": f"这个工作流的格式认不出来：{type(e).__name__}: {e}"}
    if not view:
        return {"ok": False, "error": "这里面没有 ComfyUI 工作流"}
    return {"ok": True, "view": view}


def _api_meta_ai_analyze(self, force=False):
    """
    让 AI 分析当前这张图里的 ComfyUI 工作流（理出正向 / 负向 / LoRA / 关键参数）。

    用的是报错诊断那套 AI 设置（启动器设置 → 报错诊断里填的 Key），不另外配。
    请求要等十几秒到一分钟，放后台线程跑，结果用 meta / ai_result 事件推回去；
    job 是这次请求的编号——用户中途换了图，前端按编号把迟到的结果丢掉。
    同一张图同一个模型分析过就直接给上次的结果（force=True 重新分析），不重复花钱。
    """
    import meta_ai as mai
    m = getattr(self, "_meta_meta", None)
    shown = getattr(self, "_meta_current", None)
    if m is None or not shown:
        return {"ok": False, "error": "请先打开一张图片"}
    if not mai.has_workflow(m):
        return {"ok": False, "error": "这张图里没有 ComfyUI 工作流，AI 分析只支持 ComfyUI 出的图"}
    try:
        api_diag._ai_sync(self)      # Key 在 LoRA 训练器里改过的话先同步过来
    except Exception:
        pass
    conf = dl.resolve(self.cfg)
    if not conf:
        return {"ok": False, "need_key": True,
                "error": "还没有设置 AI：到「启动器设置 → 报错诊断」选一个服务商并填 API Key"}
    try:
        text = mai.digest(m, shown)
    except mai.TooLarge as e:
        return {"ok": False, "error": str(e)}
    model = conf[2]
    key = mai.cache_key(text, model)
    cache = getattr(self, "_meta_ai_cache", None)
    if cache is None:
        cache = self._meta_ai_cache = collections.OrderedDict()
    if not force and key in cache:
        return {"ok": True, "cached": True, "result": cache[key], "model": model}

    job = f"{time.time_ns():x}"

    def work():
        try:
            result = mai.analyze(self.cfg, text)
        except dl.LlmError as e:
            self._emit("meta", "ai_result", job=job, ok=False, error=str(e))
            return
        except Exception as e:
            self._emit("meta", "ai_result", job=job, ok=False, error=f"分析出错：{type(e).__name__}: {e}")
            return
        cache[key] = result
        while len(cache) > 30:      # 只留最近的几十条，够在几张图之间来回看
            cache.popitem(last=False)
        self._emit("meta", "ai_result", job=job, ok=True, result=result)

    self._spawn(work, name="meta-ai")
    return {"ok": True, "job": job, "model": model}


# 挂到 LauncherApi 上的方法：前端的 window.pywebview.api.<名字> → 这里的函数（launcher_api/__init__.py 统一挂）
API = {
    "_mirror_status_text": _api_mirror_status_text,
    "redetect_network": _api_redetect_network,
    "proxy_get": _api_proxy_get,
    "proxy_autodetect": _api_proxy_autodetect,
    "proxy_auto_set": _api_proxy_auto_set,
    "proxy_set": _api_proxy_set,
    "proxy_test": _api_proxy_test,
    "meta_load": _api_meta_load,
    "meta_parse": _api_meta_parse,
    "meta_deep": _api_meta_deep,
    "meta_ai_analyze": _api_meta_ai_analyze,
    "meta_workflow": _api_meta_workflow,
    "meta_preview": _api_meta_preview,
    "_make_preview": _make_preview,
    "reveal_image": _api_reveal_image,
    "meta_save": _api_meta_save,
    "meta_save_warnings": _api_meta_save_warnings,
    "meta_strip": _api_meta_strip,
    "meta_batch_load": _api_meta_batch_load,
    "meta_batch_export_txt": _api_meta_batch_export_txt,
    "meta_diff": _api_meta_diff,
    "meta_lora_info": _api_meta_lora_info,
    "meta_scan_missing": _api_meta_scan_missing,
    "meta_name_search": _api_meta_name_search,
    "meta_choose_candidate": _api_meta_choose_candidate,
    "meta_download": _api_meta_download,
    "meta_download_cancel": _api_meta_download_cancel,
}
