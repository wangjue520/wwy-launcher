# -*- coding: utf-8 -*-
"""
WD14 反推。
"""
import json
import os
import subprocess
import threading
import traceback
from datetime import datetime

import wd14_tagger_core as wt
import wd14_venv_manager as venv
import vlm_caption_core as vc
import output_index as oi
from process_manager import _NO_WINDOW, kill_process_tree

from launcher_api import trainer as api_trainer
from launcher_api.common import APP_DIR, _expand_to_image_files


def _wd14_trainer_model(self, model_key):
    """LoRA 训练器里已经下好的同一个 WD 模型（<训练器>/models/taggers/SmilingWolf__<名字>），没有返回 ""。
    训练器知道启动器在哪时会直接下到启动器的 wd_tagger_models；这里补另一个方向：训练器先下了，启动器也不重复下。"""
    repo = wt.MODEL_CATALOG.get(model_key, {}).get("repo")
    t = vc.trainer_models_dir(api_trainer._trainer_root(self)) if repo else ""
    d = os.path.join(t, vc.model_dirname(repo)) if t else ""
    onnx = os.path.join(d, "model.onnx") if d else ""
    if (onnx and os.path.isfile(onnx) and os.path.isfile(os.path.join(d, "selected_tags.csv"))
            and os.path.getsize(onnx) > 10 * 1024 * 1024):
        return d
    return ""


def _api_wd14_models(self):
    models = []
    for key, info in wt.MODEL_CATALOG.items():
        own = wt.is_model_cached(APP_DIR, key)
        tr = "" if own else _wd14_trainer_model(self, key)
        models.append({"key": key, "label": info["label"], "cached": own or bool(tr), "where": "trainer" if tr else "",
                       "urls": wt.model_repo_urls(key)})
    return {"ok": True, "models": models, "model_ready": bool(self._wd14_model_dir)}


def _api_wd14_import_model(self, model_key, src_dir):
    """
    手动导入模型：用户自己把 model.onnx + selected_tags.csv 下好之后，
    选中那个文件夹导进缓存目录。这是自动下载走不通时的兜底 ——
    国内网络下 HuggingFace 有时无论换哪个镜像都连不上，但用浏览器
    或者迅雷去拖同一个链接反而能下动，与其让用户卡死，不如给条退路。
    """
    if self._wd14_load_thread and self._wd14_load_thread.is_alive():
        return {"ok": False, "error": "模型正在加载中，请等它结束"}
    try:
        # src_dir：文件夹路径，或直接选中的文件列表（model.onnx + selected_tags.csv）
        src = list(src_dir) if isinstance(src_dir, (list, tuple)) else (src_dir or "").strip()
        model_dir = wt.import_model_files(APP_DIR, model_key, src)
    except wt.WD14TaggerError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return {"ok": False, "error": f"导入失败：{type(e).__name__}: {e}"}

    # 导进来之后还得把隔离 venv 准备好，否则点「开始反推」才发现环境没装
    self._wd14_load_cancel = False

    def work():
        log = lambda t: self._emit("wd14", "model_log", text=t)
        try:
            log("模型文件已导入，正在准备独立运行环境 ...")
            venv.ensure_ready(log_cb=log, cfg=self.cfg)
            self._wd14_model_dir = model_dir
            self._emit("wd14", "model_ready")
        except venv.VenvError as e:
            self._emit("wd14", "model_failed", msg=str(e) or type(e).__name__)
        except Exception as e:
            self._emit("wd14", "model_failed",
                       msg=f"{type(e).__name__}: {e}\n\n{traceback.format_exc()}")

    self._wd14_load_thread = self._spawn(work, name="wd14-import")
    return {"ok": True}


def _api_wd14_load_model(self, model_key):
    if self._wd14_load_thread and self._wd14_load_thread.is_alive():
        return {"ok": False, "error": "模型正在加载中"}
    if model_key not in wt.MODEL_CATALOG:
        return {"ok": False, "error": "未知的模型"}
    self._wd14_load_cancel = False

    def work():
        log = lambda t: self._emit("wd14", "model_log", text=t)
        try:
            tr = "" if wt.is_model_cached(APP_DIR, model_key) else _wd14_trainer_model(self, model_key)
            if tr:
                log(f"使用 LoRA 训练器里已下载的模型：{tr}")
            elif not wt.is_model_cached(APP_DIR, model_key):
                log(f"模型未缓存，开始下载 {model_key} ...")
                wt.download_model(
                    APP_DIR, model_key,
                    progress_cb=lambda name, d, t: self._emit(
                        "wd14", "model_progress", name=name, downloaded=d, total=t),
                    log_cb=log,
                    cancel_flag=lambda: self._wd14_load_cancel,
                    cfg=self.cfg,
                )
            else:
                log("模型已缓存")
            model_dir = tr or wt.model_cache_dir(APP_DIR, model_key)

            if self._wd14_load_cancel:
                raise wt.WD14TaggerError("已取消")

            log("正在准备独立运行环境（首次使用需要下载安装依赖，之后会跳过）...")
            venv.ensure_ready(log_cb=log, cfg=self.cfg)

            self._wd14_model_dir = model_dir
            self._emit("wd14", "model_ready")
        except (wt.WD14TaggerError, venv.VenvError) as e:
            self._emit("wd14", "model_failed", msg=str(e) or type(e).__name__)
        except Exception as e:
            detail = str(e).strip()
            msg = f"{type(e).__name__}: {detail}" if detail else type(e).__name__
            self._emit("wd14", "model_failed",
                       msg=f"发生未知错误\n{msg}\n\n完整堆栈:\n{traceback.format_exc()}")

    self._wd14_load_thread = self._spawn(work, name="wd14-load")
    return {"ok": True}


def _api_wd14_add_clipboard_image(self, b64_data, name=""):
    """保存从剪贴板粘贴的图片（前端把 File 读成 base64 传过来），
    落到启动器目录下的 clipboard_inbox，返回完整路径供 wd14_expand 使用"""
    import base64
    if not b64_data:
        return {"ok": False, "error": "没有图片数据"}
    try:
        raw = base64.b64decode(b64_data)
    except Exception:
        return {"ok": False, "error": "图片数据解码失败"}
    if len(raw) > 100 * 1024 * 1024:
        return {"ok": False, "error": "图片太大（超过 100MB）"}
    ext = os.path.splitext(name or "")[1].lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"):
        ext = ".png"
    inbox = os.path.join(APP_DIR, "clipboard_inbox")
    os.makedirs(inbox, exist_ok=True)
    fname = f"paste_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}{ext}"
    path = os.path.join(inbox, fname)
    try:
        with open(path, "wb") as f:
            f.write(raw)
    except OSError as e:
        return {"ok": False, "error": f"保存失败: {e}"}
    return {"ok": True, "path": path}


class _Wd14Files:
    """反推列表的缩略图：给加进列表的图片编个号，由 output_index 那套本机文件服务按号取图
    （只认登记过的路径，URL 带 token）"""

    def __init__(self):
        self.lock = threading.Lock()
        self.paths = []
        self.ids = {}

    def add(self, path):
        with self.lock:
            oid = self.ids.get(path)
            if oid is None:
                oid = self.ids[path] = len(self.paths)
                self.paths.append(path)
            return oid

    def path_of(self, oid):
        with self.lock:
            return (self.paths[oid], 0) if 0 <= oid < len(self.paths) else (None, None)


def _wd14_thumb_url(self, path):
    try:
        if getattr(self, "_wd14_files", None) is None:
            self._wd14_files = _Wd14Files()
            _srv, self._wd14_files_base, self._wd14_files_token = oi.start_file_server(self._wd14_files)
        oid = self._wd14_files.add(path)
        return f"{self._wd14_files_base}/f/{oid}?t={self._wd14_files_token}"
    except Exception:
        return ""   # 缩略图出不来不影响反推


def _api_wd14_expand(self, paths):
    files = _expand_to_image_files(paths or [])
    return {"ok": True, "paths": files,
            "items": [{"path": p, "url": _wd14_thumb_url(self, p)} for p in files]}


def _api_wd14_tag(self, images, general_thresh, character_thresh, include_rating, save_txt):
    if not self._wd14_model_dir:
        return {"ok": False, "error": "请先加载模型"}
    images = [p for p in (images or []) if isinstance(p, str)]
    if not images:
        return {"ok": False, "error": "请先添加图片"}
    if self._wd14_tag_thread and self._wd14_tag_thread.is_alive():
        return {"ok": False, "error": "反推正在进行中"}
    self._wd14_tag_cancel = False

    def work():
        emit_log = lambda t: self._emit("wd14", "tag_log", text=t)
        try:
            if self._wd14_tag_cancel:
                emit_log("已取消")
                self._emit("wd14", "tag_done")
                return
            import tempfile
            with tempfile.TemporaryDirectory() as tmp_dir:
                input_json = os.path.join(tmp_dir, "input.json")
                output_json = os.path.join(tmp_dir, "output.json")
                with open(input_json, "w", encoding="utf-8") as f:
                    json.dump({
                        "images": images,
                        "general_thresh": float(general_thresh),
                        "character_thresh": float(character_thresh),
                        "include_rating": bool(include_rating),
                    }, f)

                py = venv.venv_python_path()
                script = os.path.join(APP_DIR, "app", "wd14_infer_cli.py")
                emit_log(f"正在隔离环境中反推 {len(images)} 张图片 ...")

                self._wd14_proc = subprocess.Popen(
                    [py, script, "--model_dir", self._wd14_model_dir,
                     "--input_json", input_json, "--output_json", output_json],
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding="utf-8", errors="replace",
                    bufsize=1, creationflags=_NO_WINDOW,
                )
                proc = self._wd14_proc

                # 按行实时读取：每张图处理完子进程会打印一行 ##ITEM##{...}
                other_lines = []
                total = len(images)
                done = 0
                for line in proc.stdout:
                    if self._wd14_tag_cancel:
                        break
                    line = line.rstrip("\n")
                    if line.startswith("##ITEM##"):
                        try:
                            item = json.loads(line[len("##ITEM##"):])
                        except ValueError:
                            other_lines.append(line)
                            continue
                        done += 1
                        self._emit("wd14", "tag_progress",
                                   done=done, total=item.get("total", total))
                        if item.get("ok"):
                            tag_string = item["tag_string"]
                            txt_saved = False
                            if save_txt:
                                try:
                                    txt_path = os.path.splitext(item["path"])[0] + ".txt"
                                    with open(txt_path, "w", encoding="utf-8") as f:
                                        f.write(tag_string)
                                    txt_saved = True
                                except OSError as e:
                                    emit_log(f"保存 .txt 失败 {os.path.basename(item['path'])}: {e}")
                            self._emit("wd14", "tag_item",
                                       path=item["path"], tags=tag_string, txt=txt_saved)
                        else:
                            emit_log(f"处理失败 {os.path.basename(item['path'])}: "
                                     f"{item.get('error')}")
                            self._emit("wd14", "tag_item_failed",
                                       path=item["path"], error=str(item.get("error") or "处理失败"))
                    elif line:
                        other_lines.append(line)

                try:
                    proc.stdout.close()
                except Exception:
                    pass
                returncode = proc.wait()

                if self._wd14_tag_cancel:
                    emit_log("已取消")
                    self._emit("wd14", "tag_done")
                    return

                if not os.path.exists(output_json):
                    detail = "\n".join(other_lines).strip() or "（子进程没有任何输出）"
                    self._emit("wd14", "tag_failed",
                               msg=f"反推子进程异常退出 (返回码 {returncode})\n\n完整输出:\n{detail}")
                    return

            self._emit("wd14", "tag_done")
        except Exception as e:
            detail = str(e).strip()
            msg = f"{type(e).__name__}: {detail}" if detail else type(e).__name__
            self._emit("wd14", "tag_failed",
                       msg=f"发生未知错误\n{msg}\n\n完整堆栈:\n{traceback.format_exc()}")
        finally:
            self._wd14_proc = None

    self._wd14_tag_thread = self._spawn(work, name="wd14-tag")
    return {"ok": True}


def _api_wd14_cancel(self):
    self._wd14_tag_cancel = True
    self._wd14_load_cancel = True
    if self._wd14_proc and self._wd14_proc.poll() is None:
        kill_process_tree(self._wd14_proc.pid)
    if self._caption:
        self._caption.cancel_all()
    return {"ok": True}


# 挂到 LauncherApi 上的方法：前端的 window.pywebview.api.<名字> → 这里的函数（launcher_api/__init__.py 统一挂）
API = {
    "wd14_add_clipboard_image": _api_wd14_add_clipboard_image,
    "wd14_models": _api_wd14_models,
    "wd14_load_model": _api_wd14_load_model,
    "wd14_import_model": _api_wd14_import_model,
    "wd14_expand": _api_wd14_expand,
    "wd14_tag": _api_wd14_tag,
    "wd14_cancel": _api_wd14_cancel,
}
