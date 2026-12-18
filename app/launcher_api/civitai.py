# -*- coding: utf-8 -*-
"""
Civitai / LiblibAI 模型下载。
"""
import os

import civitai_downloader as cd
import liblib_client as lc
import model_library as ml

from launcher_api import models as api_models
from launcher_api import library as api_library


def _api_civitai_fetch(self, text):
    def work():
        log = lambda t: self._emit("civitai", "log", text=t + "\n")
        try:
            log(f"正在获取: {text}")
            # liblib 链接优先识别（ Civitai 的 parse_input 不认识它）
            if "liblib" in (text or "").lower():
                self._fetch_liblib(text, log)
                return
            parsed = cd.parse_input(text)
            api_key = (self.cfg.get("civitai_api_key") or "").strip() or None
            info = cd.fetch_version_info(parsed, api_key)
            self._civitai_version_info = info
            self._download_source = "civitai"
            default_folder = cd.guess_folder(info["model_type"], self.cfg.get("webui_branch", ""))
            # 一个版本里可能打包了主模型 + 文本编码器 + VAE：每个文件按 Civitai 给它标的
            # 类型各放各的文件夹，不再整版都塞进大模型目录
            # 网站标的类型经常不准（Qwen 文本编码器被标成 Checkpoint / Model）：
            # 并行只读每个文件开头的文件头，按真实内容判断，读不了再信网站标的
            from concurrent.futures import ThreadPoolExecutor
            log("正在读取文件头识别真实类型 ...")
            with ThreadPoolExecutor(max_workers=4) as pool:
                sniffed = list(pool.map(lambda f: cd.sniff_remote_role(f, api_key), info["files"]))
            files = []
            for f, real in zip(info["files"], sniffed):
                role = cd.file_role(f, info["model_type"], info.get("base_model", ""))
                by_content = bool(real) and real != role
                if real:
                    role = real
                fdest, ffolder = _role_dest(self, role, default_folder)
                f["_auto_dest"] = fdest
                f["_cloud_role"] = role
                label = cd.ROLE_LABELS.get(role, info["model_type"])
                files.append({"name": f["name"], "sizeKB": f.get("sizeKB") or 0,
                              "primary": bool(f.get("primary")), "role": role or "",
                              "role_label": label + ("（按文件内容识别）" if by_content else ""),
                              "by_content": by_content, "folder": ffolder, "dest": fdest})
            main = next((x for x in files if x["primary"]), files[0] if files else None)
            dest, folder = (main["dest"], main["folder"]) if main else api_library._download_dest(self, default_folder)
            # 主文件的真实类型和网站标的不一样（读文件头或按文件名认出来的）：显示真实类型
            model_type = info["model_type"]
            if main and main["role"] and main["role"] != cd._TYPE_TO_ROLE.get(info["model_type"]):
                how = "按文件内容识别；" if main["by_content"] else ""
                model_type = (f"{cd.ROLE_LABELS.get(main['role'], main['role'])}"
                              f"（{how}Civitai 上标的是 {info['model_type']}）")
            subset = {
                "source": "civitai",
                "model_name": info["model_name"],
                "model_type": model_type,
                "version_name": info["version_name"],
                "base_model": info.get("base_model", ""),
                "page_url": f"https://civitai.com/models/{info['model_id']}"
                            f"?modelVersionId={info['version_id']}",
                "files": files,
            }
            self._emit("civitai", "info", ok=True, info=subset, folder=folder, dest=dest)
        except (cd.CivitaiError, lc.LiblibError) as e:
            self._emit("civitai", "info", ok=False, error=str(e))
        except Exception as e:
            self._emit("civitai", "info", ok=False, error=f"发生未知错误: {e}")
    self._spawn(work, name="civitai-fetch")
    return {"ok": True}


def _fetch_liblib(self, text, log):
    """模型下载页的 liblib 分支：拿完整信息（含每个版本的附件）。"""
    parsed = lc.parse_url(text)
    info = lc.fetch_download_info(parsed["model_uuid"], parsed.get("version_uuid"))
    self._liblib_download_info = info
    self._download_source = "liblib"
    versions = info["versions"]
    chosen = versions[info["chosen"]]
    folder, type_label = lc.guess_folder_by_size(chosen["file_size"],
                                                 chosen["file_name"],
                                                 self.cfg.get("webui_branch", ""))
    if ml.library_key_for_folder(folder) == "checkpoints" and cd.is_dit_base(chosen.get("base_model")):
        # Anima / Flux / H3 这类底模的「大模型」只有 DiT 本体：ComfyUI 和共享库要放 diffusion_models
        dest, folder = _role_dest(self, "DiffusionModel", folder)
        type_label = cd.ROLE_LABELS["DiffusionModel"] + "（按底模判断）"
    else:
        dest, folder = api_library._download_dest(self, folder)
    self._liblib_auto_dest = dest
    subset = {
        "source": "liblib",
        "model_name": info["model_name"],
        "model_type": type_label,
        "version_name": chosen["version_name"],
        "base_model": chosen["base_model"],
        "page_url": info["page_url"],
        "trigger_words": chosen["trigger_words"],
        "vip_used": chosen["vip_used"],
        "exclusive": chosen["exclusive"],
        # liblib 一个版本一个文件，把「选文件」变成「选版本」
        "files": [{
            "name": v["file_name"] or "（该版本未提供下载地址）",
            "version_name": v["version_name"],
            "sizeKB": (v["file_size"] or 0) // 1024,
            "primary": i == info["chosen"],
            "unavailable": not v["download_url"],
        } for i, v in enumerate(versions)],
    }
    token_ok = bool((self.cfg.get("liblib_token") or "").strip())
    log(f"来源: liblib | 模型: {info['model_name']} | 版本数: {len(versions)}"
        + ("" if token_ok else " | 未填 usertoken，下载前请先配置"))
    self._emit("civitai", "info", ok=True, info=subset, folder=folder, dest=dest)


def _api_civitai_download(self, file_index, dest_dir):
    if self._download_source == "liblib" and self._liblib_download_info:
        return self._liblib_download_start(file_index, dest_dir)
    info = self._civitai_version_info
    if not info:
        return {"ok": False, "error": "请先获取模型信息"}
    if not (0 <= int(file_index) < len(info["files"])):
        return {"ok": False, "error": "文件选择无效"}
    dest_dir = (dest_dir or "").strip()
    if not dest_dir:
        return {"ok": False, "error": "请先设置保存文件夹"}
    file_info = info["files"][int(file_index)]
    api_key = (self.cfg.get("civitai_api_key") or "").strip() or None

    def work():
        log = lambda t: self._emit("civitai", "log", text=t + "\n")
        try:
            log(f"开始下载: {file_info['name']} -> {dest_dir}")
            final_path, hash_ok = cd.download_file(
                file_info, dest_dir, api_key,
                progress_cb=lambda d, t: self._emit("civitai", "progress", downloaded=d, total=t))
            if hash_ok is False:
                raise cd.CivitaiError(
                    f"SHA-256 校验未通过，损坏文件已保留为 {final_path}；请删除 .broken 后重试")
            final_path = _relocate_by_content(self, final_path, file_info.get("_auto_dest"), dest_dir, log)
            if not os.path.isfile(final_path) or os.path.getsize(final_path) <= 0:
                raise cd.CivitaiError(f"下载结束后没有找到有效的模型文件：{final_path}")
            cd.save_sidecar_metadata(final_path, info, file_info)
            cd.download_preview_image(final_path, info, api_key)
            log(f"下载完成: {final_path}")
            self._emit("civitai", "done", ok=True, path=final_path,
                       hash_ok=hash_ok if hash_ok is not None else None)
            api_library._auto_organize_if_lora(self, [final_path])
        except cd.CivitaiError as e:
            log(f"错误: {e}")
            self._emit("civitai", "done", ok=False, error=str(e))
        except Exception as e:
            log(f"错误: {e}")
            self._emit("civitai", "done", ok=False, error=f"下载失败: {e}")
    self._spawn(work, name="civitai-download")
    return {"ok": True}


def _role_dest(self, role, fallback_folder):
    """
    模型角色 → (绝对路径, 显示用的位置)。开了共享模型库放进库里对应分类。
    只有 UNet/DiT 的扩散模型（Anima / Flux / H3…）：
      - 开了共享库：放库里的 diffusion_models（ComfyUI 只认这里；WebUI 启动时用 --ckpt-dirs
        挂上它也能读）。旧版先按当前实例改成 Checkpoint 再查库，当前实例是 WebUI 时就落进
        库的 checkpoints，同一个库挂到 ComfyUI 上就看不到。
        只有当前 WebUI 实例挂不上库的 diffusion_models（Classic）才退回 checkpoints。
      - 没开库：ComfyUI 放 diffusion_models；WebUI 跟大模型放一起
        （Classic 不认 diffusion_models 目录，放过去反而加载不到）。
    """
    branch = self.cfg.get("webui_branch", "")
    lib = api_library._library_path(self)
    if lib and role:
        key = (ml.dit_library_key(lib, self.cfg) if role == "DiffusionModel"
               else ml.ROLE_TO_LIBRARY_KEY.get(role))
        if key:
            d = ml.library_dir(lib, key)
            return d, f"共享模型库/{os.path.basename(d)}"
    folder = (cd.folder_for_role(role, branch) if role else None) or fallback_folder
    if not folder:
        return "", ""
    return api_library._download_dest(self, folder)


def _relocate_by_content(self, path, auto_dest, used_dest, log):
    """
    下载完读文件头判断真实类型，网站标错了（比如文本编码器标成 Model）就挪进对的文件夹，
    .civitai.info / 预览图一起挪。只在用的是启动器自动填的保存位置时才动——
    用户自己选的位置一律不碰。
    """
    try:
        same = lambda a, b: os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))
        if not path or not auto_dest or not used_dest or not same(auto_dest, used_dest):
            return path
        real = cd.classify_file(path)
        if not real:
            return path
        want, label = _role_dest(self, real, None)
        if not want or same(want, os.path.dirname(path)):
            return path
        new = cd.move_with_sidecars(path, want)
        if new:
            log(f"按文件内容识别为「{cd.ROLE_LABELS.get(real, real)}」，已自动移到 {label}：{new}")
            return new
        log(f"按文件内容识别为「{cd.ROLE_LABELS.get(real, real)}」，应该放在 {label}，"
            "但那里已有同名文件，先留在原处")
    except Exception as e:
        log(f"（检查文件类型时出错，文件留在原处：{e}）")
    return path


def _api_civitai_download_all(self):
    """一个版本里的全部文件依次下载，每个文件放进它自己类型对应的文件夹"""
    info = self._civitai_version_info
    if self._download_source != "civitai" or not info:
        return {"ok": False, "error": "请先获取 Civitai 模型信息"}
    files = [f for f in info["files"] if f.get("_auto_dest")]
    if not files:
        return {"ok": False, "error": "没有可自动确定保存位置的文件，请手动选择保存位置后逐个下载"}
    api_key = (self.cfg.get("civitai_api_key") or "").strip() or None

    def work():
        log = lambda t: self._emit("civitai", "log", text=t + "\n")
        done, failed, last = [], [], ""
        for i, f in enumerate(files, 1):
            dest = f["_auto_dest"]
            try:
                log(f"（{i}/{len(files)}）开始下载: {f['name']} -> {dest}")
                path, hash_ok = cd.download_file(
                    f, dest, api_key,
                    progress_cb=lambda d, t: self._emit("civitai", "progress", downloaded=d, total=t))
                if hash_ok is False:
                    failed.append(f["name"] + "（哈希校验未通过，已另存为 .broken）")
                    continue
                path = _relocate_by_content(self, path, dest, dest, log)
                cd.save_sidecar_metadata(path, info, f)
                cd.download_preview_image(path, info, api_key)
                log(f"（{i}/{len(files)}）完成: {path}")
                done.append(path)
                last = path
                api_library._auto_organize_if_lora(self, [path])
            except Exception as e:
                log(f"（{i}/{len(files)}）失败: {f['name']}：{e}")
                failed.append(f"{f['name']}（{e}）")
        if failed:
            self._emit("civitai", "done", ok=False,
                       error=f"完成 {len(done)} 个，失败 {len(failed)} 个：" + "；".join(failed))
        else:
            self._emit("civitai", "done", ok=True, path=last, count=len(done), hash_ok=None)
    self._spawn(work, name="civitai-download-all")
    return {"ok": True, "count": len(files)}


def _liblib_download_start(self, file_index, dest_dir):
    """模型下载页的 liblib 下载分支（复用 civitai_downloader 的断点续传/校验）。"""
    info = self._liblib_download_info
    versions = info["versions"]
    if not (0 <= int(file_index) < len(versions)):
        return {"ok": False, "error": "版本选择无效"}
    dest_dir = (dest_dir or "").strip()
    if not dest_dir:
        return {"ok": False, "error": "请先设置保存文件夹"}
    ver = versions[int(file_index)]
    if not ver["download_url"]:
        return {"ok": False, "error":
                "该版本未提供直接下载地址（会员/独家模型常见），"
                "请点信息卡里的「打开模型页面」在浏览器里登录后下载"}
    token = (self.cfg.get("liblib_token") or "").strip()
    if not token:
        return {"ok": False, "error":
                "liblib 的下载接口强制登录（匿名一律被拒）。请先在下方"
                "「liblib usertoken」卡片里填入登录凭证，再重新点下载"}
    file_info = {
        "downloadUrl": ver["download_url"],
        "name": ver["file_name"] or f"{info['model_name']}.safetensors",
        "sizeKB": (ver["file_size"] or 0) // 1024,
        "hashes": {"SHA256": ver["sha256"]} if ver["sha256"] else {},
    }

    def work():
        log = lambda t: self._emit("civitai", "log", text=t + "\n")
        try:
            log(f"开始下载: {file_info['name']} -> {dest_dir}（来源: liblib）")
            final_path, hash_ok = cd.download_file(
                file_info, dest_dir,
                progress_cb=lambda d, t: self._emit("civitai", "progress",
                                                    downloaded=d, total=t),
                extra_headers=lc.download_headers(token))
            if hash_ok is not False:
                final_path = _relocate_by_content(self, final_path, getattr(self, "_liblib_auto_dest", ""), dest_dir, log)
                # 校验通过（或网站没给哈希）才写元数据；损坏的 .broken 不写，
                # 免得模型管理器把一个坏文件当成已登记模型
                lb = {
                    "model_uuid": info["model_uuid"],
                    "version_uuid": ver["version_uuid"],
                    "model_name": info["model_name"],
                    "version_name": ver["version_name"],
                    "base_model": ver["base_model"],
                    "trigger_words": ver["trigger_words"],
                    "page_url": lc.page_url(info["model_uuid"], ver["version_uuid"]),
                }
                api_models.merge_sidecar_from_liblib(final_path, lb, digest=ver["sha256"] or None)
                log(f"已写入模型信息（含触发词）: {os.path.basename(final_path)}.civitai.info")
            log(f"下载完成: {final_path}")
            self._emit("civitai", "done", ok=True, path=final_path,
                       hash_ok=hash_ok if hash_ok is not None else None)
            api_library._auto_organize_if_lora(self, [final_path])
        except cd.CivitaiError as e:
            msg = str(e)
            # liblib 端的典型报错翻译成可操作的指引
            if "未登录" in msg or "登录" in msg:
                msg = ("liblib 拒绝了下载（" + msg + "）。请检查「liblib usertoken」"
                       "是否填了、是否过期（浏览器里重新复制一次），然后重试")
            log(f"错误: {msg}")
            self._emit("civitai", "done", ok=False, error=msg)
        except Exception as e:
            log(f"错误: {e}")
            self._emit("civitai", "done", ok=False, error=f"下载失败: {e}")
    self._spawn(work, name="liblib-download")
    return {"ok": True}


# 挂到 LauncherApi 上的方法：前端的 window.pywebview.api.<名字> → 这里的函数（launcher_api/__init__.py 统一挂）
API = {
    "civitai_fetch": _api_civitai_fetch,
    "civitai_download": _api_civitai_download,
    "civitai_download_all": _api_civitai_download_all,
    "_fetch_liblib": _fetch_liblib,
    "_liblib_download_start": _liblib_download_start,
}
