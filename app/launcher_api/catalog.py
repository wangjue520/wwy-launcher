# -*- coding: utf-8 -*-
"""
常用模型一键下载（模型目录：app/model_catalog.json）。
"""
import os
import subprocess

import config_manager as cm
import liblib_client as lc
import model_library as ml
import model_catalog as mc
from process_manager import _NO_WINDOW

from launcher_api import civitai as api_civitai
from launcher_api import h3 as api_h3
from launcher_api import library as api_library
from launcher_api import perf as api_perf


# 模型角色 → 模型库 / 实例里可能放着它的分类（找「已经下过」用；DiT 旧版启动器放进过 checkpoints）
_CATALOG_ROLE_KEYS = {
    "DiffusionModel": ("diffusion_models", "checkpoints"), "Checkpoint": ("checkpoints",),
    "TextEncoder": ("text_encoders",), "VAE": ("vae",), "LoRA": ("loras",),
    "ControlNet": ("controlnet",), "Upscaler": ("upscale_models",), "Embedding": ("embeddings",),
}

_GPU_IDENTITY = None


def _gpu_identity():
    """第一块 NVIDIA 显卡的 {name, sm}（sm = 计算能力，如 8.6），查一次缓存；没有 N 卡返回 {}"""
    global _GPU_IDENTITY
    if _GPU_IDENTITY is not None:
        return _GPU_IDENTITY
    out = {}
    exe = api_perf._find_nvidia_smi()
    if exe:
        # 老驱动的 nvidia-smi 不认 compute_cap，整条查询会失败：退回只查名字，按型号估架构
        for fields in ("name,compute_cap", "name"):
            try:
                r = subprocess.run([exe, "--query-gpu=" + fields, "--format=csv,noheader"],
                                   capture_output=True, text=True, encoding="utf-8", errors="replace",
                                   timeout=4, creationflags=_NO_WINDOW)
            except (OSError, subprocess.SubprocessError):
                break
            lines = (r.stdout or "").strip().splitlines() if r.returncode == 0 else []
            if not lines:
                continue
            parts = [x.strip() for x in lines[0].split(",")]
            out["name"] = parts[0]
            if len(parts) > 1:
                try:
                    out["sm"] = float(parts[1])
                except ValueError:
                    pass
            break
    if out.get("name") and not out.get("sm"):
        out["sm"] = mc.sm_from_name(out["name"])
    _GPU_IDENTITY = out
    return out


def _comfy_has_gguf(cfg):
    """ComfyUI 实例装了 ComfyUI-GGUF 没有（文件夹名带 gguf 的都算，停用的 .disabled 不算）"""
    comfy_dir = cm.comfy_layout((cfg.get("webui_root") or "").strip())[0]
    if not comfy_dir:
        return False
    nodes = os.path.join(comfy_dir, "custom_nodes")
    try:
        return any("gguf" in n.lower() and not n.lower().endswith(".disabled")
                   and os.path.isdir(os.path.join(nodes, n)) for n in os.listdir(nodes))
    except OSError:
        return False


def _catalog_ctx(self):
    """(挑默认精度用的上下文, 显卡信息)"""
    kind = mc.instance_kind(self.cfg, cm.is_a1111)
    ram_gb, vram_gb = api_h3._h3_hw()
    gpu = _gpu_identity()
    gguf_node = _comfy_has_gguf(self.cfg) if kind == "comfyui" else True
    return mc.make_ctx(kind, vram_gb, ram_gb, gpu.get("sm"), gguf_node), gpu


def _catalog_dirs(self, role, folder=None):
    """
    目录里的一个组件 → (下载目录, 显示用位置, 找「已存在」时要看的目录)。
    有角色的按 _role_dest 走（开了共享库放库里，ComfyUI / WebUI 各按自己的目录名）；
    找「已存在」时当前实例、模型库、旧版放错的位置（库里的 checkpoints）都看一遍。
    没有角色的（model_patches 这类库里没有的分类）放当前实例自己的目录。
    """
    if role:
        dest, disp = api_civitai._role_dest(self, role, folder)
        keys = _CATALOG_ROLE_KEYS.get(role, ())
    else:
        dest, disp = api_library._download_dest(self, folder) if folder else ("", "")
        k = ml.library_key_for_folder(folder) if folder else None
        keys = (k,) if k else ()
    look = [dest] if dest else []
    inst = ml.instance_model_dirs(self.cfg, cm.comfy_layout)
    look += [inst[k] for k in keys if k in inst]
    # ComfyUI 桌面版：实例自带的 models 和共享目录都算「已经下过」，免得另一边有了还重下一遍
    look += [d for k, d, _src in ml.instance_extra_model_dirs(self.cfg, cm.comfy_layout) if k in keys]
    root = api_library._models_root(self.cfg)
    if root and folder and not role:
        look.append(os.path.join(root, *folder.split("/")))
    lib = api_library._library_path(self)
    if lib:
        for k in keys:
            look += ml.library_dir_variants(lib, k)
    out, seen = [], set()
    for d in look:
        n = os.path.normcase(os.path.abspath(d))
        if n not in seen:
            seen.add(n)
            out.append(d)
    return dest, disp, out


def _api_model_catalog_info(self):
    try:
        ctx, gpu = _catalog_ctx(self)
        out = mc.public_view(ctx)
    except (OSError, ValueError, KeyError) as e:
        return {"ok": False, "error": f"读不了模型目录（app/model_catalog.json）：{e}"}
    root = (self.cfg.get("webui_root") or "").strip()
    out.update(ok=True, kind=ctx["kind"], kind_label=mc.KIND_LABELS.get(ctx["kind"], ""),
               gpu=gpu.get("name") or "", vram_gb=ctx["vram_gb"], ram_gb=ctx["ram_gb"],
               blackwell=ctx["blackwell"], gguf_node=ctx["gguf_node"],
               library=bool(api_library._library_path(self)), has_root=bool(root and os.path.isdir(root)),
               running=bool(self._mc_thread and self._mc_thread.is_alive()), active=self._mc_active)
    return out


def _api_model_catalog_state(self, model_id):
    """某个模型所有版本 / 组件 / 精度的下载状态（已下载 / 下了一半 / 同名但大小不对）和保存位置"""
    model = mc.find_model(model_id)
    if not model:
        return {"ok": False, "error": f"目录里没有这个模型：{model_id}"}
    where, files, dirs = {}, {}, {}
    main_dest = None
    for v in model["versions"]:
        for c in v["components"]:
            key = (c.get("role"), c.get("folder"))
            if key not in dirs:
                dirs[key] = _catalog_dirs(self, c.get("role"), c.get("folder"))
            dest, disp, look = dirs[key]
            where[f"{v['id']}/{c['id']}"] = disp
            if main_dest is None and c.get("role") in mc.MAIN_ROLES and dest and os.path.isabs(dest):
                main_dest = dest
            for o in c["options"]:
                p, ok = mc.existing_file(look, o["file"], o["size"])
                part = mc.partial_size(dest, o["file"]) if dest else 0
                state = "ok" if p and ok else ("diff" if p else ("part" if part else ""))
                files[f"{v['id']}/{c['id']}/{o['id']}"] = {"state": state, "part": part}
    return {"ok": True, "where": where, "files": files,
            "disk_free": api_h3._disk_free(main_dest) if main_dest else None}


def _api_model_catalog_download(self, selection):
    """selection：[{model, version, comp, option}]，每个组件选好的精度各一个"""
    if self._mc_thread and self._mc_thread.is_alive():
        return {"ok": False, "error": "已经在下载了：等这一批下完，或者先点「取消」"}
    root = (self.cfg.get("webui_root") or "").strip()
    if not api_library._library_path(self) and not (root and os.path.isdir(root)):
        return {"ok": False, "error": "还没有可用的实例目录：先在「一键启动」选好 WebUI / ComfyUI 的目录，"
                                      "或者在「模型管理」开启共享模型库"}
    plan, seen, active = [], set(), None
    for sel in selection or []:
        try:
            model, ver, comp, opt = mc.resolve(sel.get("model"), sel.get("version"),
                                               sel.get("comp"), sel.get("option"))
        except mc.CatalogError as e:
            return {"ok": False, "error": str(e)}
        dest, disp, look = _catalog_dirs(self, comp.get("role"), comp.get("folder"))
        if not dest or not os.path.isabs(dest):
            return {"ok": False, "error": f"「{comp['label']}」不知道该放进哪个文件夹（当前实例目录不存在？）"}
        key = (os.path.normcase(os.path.abspath(dest)), opt["file"].lower())
        if key in seen:
            continue
        seen.add(key)
        active = active or {"model": model["id"], "version": ver["id"]}
        plan.append({"id": comp["id"], "label": comp["label"], "name": opt["file"], "size": opt["size"],
                     "sha": opt.get("sha256"), "srcs": opt["src"], "dest": dest, "where": disp, "look": look,
                     "tolerance": mc.SIZE_TOLERANCE, "relocate": comp.get("role") == "DiffusionModel"})
    if not plan:
        return {"ok": False, "error": "没有勾选要下载的文件"}
    self._mc_cancel = False
    self._mc_active = active

    def work():
        try:
            api_h3._batch_model_download(self, plan, "mcdl", "[模型下载]", lambda: self._mc_cancel)
        finally:
            self._mc_active = None
    self._mc_thread = self._spawn(work, name="model-catalog")
    return {"ok": True, "count": len(plan)}


def _api_model_catalog_cancel(self):
    self._mc_cancel = True
    return {"ok": True}


def _api_settings_verify_liblib_token(self, token):
    """验证并保存 liblib usertoken（token 为空 = 清除）。"""
    token = (token or "").strip()
    if not token:
        self.cfg["liblib_token"] = ""
        cm.save_config(self.cfg)
        return {"ok": True, "nickname": ""}
    try:
        nickname = lc.fetch_user_info(token)
    except lc.LiblibError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return {"ok": False, "error": f"验证请求失败: {e}"}
    self.cfg["liblib_token"] = token
    cm.save_config(self.cfg)
    return {"ok": True, "nickname": nickname}


# 挂到 LauncherApi 上的方法：前端的 window.pywebview.api.<名字> → 这里的函数（launcher_api/__init__.py 统一挂）
API = {
    "model_catalog_info": _api_model_catalog_info,
    "model_catalog_state": _api_model_catalog_state,
    "model_catalog_download": _api_model_catalog_download,
    "model_catalog_cancel": _api_model_catalog_cancel,
    "settings_verify_liblib_token": _api_settings_verify_liblib_token,
}
