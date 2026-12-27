# -*- coding: utf-8 -*-
"""
共享模型库 / LoRA 自动整理。
"""
import json
import os
import re
import subprocess
import time
from datetime import datetime

import config_manager as cm
import liblib_client as lc
import safetensors_meta as sm
import model_library as ml
import comfy_desktop

from launcher_api import deploy_comfy as api_deploy_comfy
from launcher_api import models as api_models
from launcher_api.common import APP_DIR, _fmt_size


LIBRARY_YAML = os.path.join(APP_DIR, "launcher_data", "comfy_library_paths.yaml")


def _library_path(self):
    if not self.cfg.get("model_library_enabled"):
        return ""
    p = (self.cfg.get("model_library_path") or "").strip()
    return p if p and os.path.isdir(p) else ""


def _models_root(cfg):
    """
    实例里 models/ 等模型目录所在的那一层。WebUI 就是根目录；ComfyUI 的根目录可能选在
    官方便携包外层（ComfyUI_windows_portable/），真正读模型的是里面的 ComfyUI/models——
    直接拿根目录拼 models/loras，文件会下到外层一个 ComfyUI 根本不看的 models 文件夹里。
    """
    root = (cfg.get("webui_root") or "").strip()
    if root and cm.is_comfy(cfg):
        # ComfyUI 桌面版实例：模型放它的共享模型目录（默认 ComfyUI-Shared\models），
        # 放进实例自己的 models 的话，桌面版和它的其他实例都用不上
        desk = comfy_desktop.model_dirs(root)[0]
        if desk and os.path.basename(os.path.normpath(desk)).lower() == "models":
            return os.path.dirname(os.path.normpath(desk))
        return cm.comfy_layout(root)[0] or root
    return root


def _download_dest(self, folder):
    """
    模型下载的默认保存位置 → (绝对路径, 显示用的位置说明)。
    开了共享模型库：放进库里对应分类（所有实例都能用）；
    认不出的类型（Poses/Wildcards 等库里没有的分类）或没开库：照旧放当前实例目录。
    """
    lib = _library_path(self)
    if lib:
        key = ml.library_key_for_folder(folder)
        if key:
            d = ml.library_dir(lib, key)
            return d, f"共享模型库/{os.path.basename(d)}"
    if cm.is_comfy(self.cfg) and folder.lower().startswith("models/"):
        desk = comfy_desktop.model_dirs((self.cfg.get("webui_root") or "").strip())[0]
        if desk:
            return comfy_desktop.category_dir(desk, folder), "桌面版共享模型/" + folder[len("models/"):]
    root = _models_root(self.cfg)
    return (os.path.join(root, *folder.split("/")) if root else folder), folder


DESKTOP_YAML_DIR = os.path.join(APP_DIR, "launcher_data", "comfy_desktop_paths")


def _desktop_launch_extras(cfg, log):
    """
    ComfyUI 桌面版的实例用启动器启动时，照桌面版的设置把共享模型目录（ComfyUI-Shared\\models 等）
    挂上：桌面版自己启动时会传这份 extra_model_paths，启动器不传的话共享目录里的模型全都看不到。
    """
    root = (cfg.get("webui_root") or "").strip()
    primary, dirs = comfy_desktop.model_dirs(root)
    if not dirs:
        return
    import hashlib
    install, _rec = comfy_desktop.find_install(root)
    os.makedirs(DESKTOP_YAML_DIR, exist_ok=True)
    name = hashlib.md5(os.path.normcase(install or root).encode("utf-8")).hexdigest()[:12] + ".yaml"
    path = os.path.join(DESKTOP_YAML_DIR, name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(comfy_desktop.yaml_text(dirs, primary))
    cfg["_desktop_model_paths"] = path
    log(f"[启动器] ComfyUI 桌面版实例：已挂上桌面版的共享模型目录 {'、'.join(dirs)}\n")


def _library_launch_extras(self, iid, cfg, log):
    """启动某个实例前，把共享模型库挂上去：ComfyUI 用 extra_model_paths 配置，WebUI 用 --xxx-dir 参数"""
    lib = _library_path(self)
    if not lib:
        return
    if cm.is_comfy(cfg):
        os.makedirs(os.path.dirname(LIBRARY_YAML), exist_ok=True)
        with open(LIBRARY_YAML, "w", encoding="utf-8") as f:
            f.write(ml.comfy_yaml_text(lib))
        cfg["_extra_model_paths"] = LIBRARY_YAML
        log(f"[启动器] 已挂载共享模型库: {lib}\n")
    else:
        args, skipped = ml.forge_library_args(lib, cfg.get("webui_root") or "")
        if skipped:
            names = {k: label for k, label, *_ in ml.LIBRARY_CATEGORIES}
            log(f"[启动器] 目标 WebUI 不支持挂载 {'、'.join(names.get(k, k) for k in skipped)}"
                " 分类，已自动跳过（这些分类仍用实例自带目录）\n")
        cfg["extra_args"] = ((cfg.get("extra_args") or "") + " " + args).strip()
        log(f"[启动器] 已挂载共享模型库: {lib}\n")


def _any_instance_running(self):
    return any(r.running() for r in list(self._runners.values()))


def _all_instance_cfgs(self):
    cm.absorb_active(self.cfg)
    return [(i["id"], i.get("name", ""), cm.instance_cfg(self.cfg, i["id"]))
            for i in self.cfg.get("instances") or []]


def _api_library_status(self):
    lib = (self.cfg.get("model_library_path") or "").strip()
    jr = ml.list_journals()
    return {"ok": True, "enabled": bool(self.cfg.get("model_library_enabled")), "path": lib,
            "exists": bool(lib and os.path.isdir(lib)),
            "journals": [{"id": d["id"], "kind": d["kind"], "title": d["title"],
                          "time": d["time"], "undone": d.get("undone", False),
                          "count": len(d.get("moves") or []) + len(d.get("trashed") or [])}
                         for d in jr[:20]]}


def _api_library_set(self, path, enabled):
    path = (path or "").strip().strip('"')
    if enabled:
        if not path:
            return {"ok": False, "error": "请先选择模型库文件夹"}
        for _iid, name, c in _all_instance_cfgs(self):      # 先查再建：不能放的位置别留下一堆空文件夹
            root = (c.get("webui_root") or "").strip()
            if root and (api_deploy_comfy._same_path(path, root) or os.path.normcase(os.path.abspath(path)).startswith(
                    os.path.normcase(os.path.abspath(root)).rstrip("\\/") + os.sep)):
                return {"ok": False, "error": f"模型库不能放在实例「{name}」的目录里面，请选一个独立的文件夹"}
        try:
            os.makedirs(path, exist_ok=True)
            for c in ml.library_categories(path):
                os.makedirs(c["path"], exist_ok=True)
        except OSError as e:
            return {"ok": False, "error": f"无法创建模型库目录: {e}"}
    old_path = (self.cfg.get("model_library_path") or "").strip()
    was_enabled = bool(self.cfg.get("model_library_enabled"))
    self.cfg["model_library_path"] = path
    self.cfg["model_library_enabled"] = bool(enabled)
    cm.save_config(self.cfg)
    # 之前生成的合并预览是按旧位置算的，位置/开关一变就作废，免得按旧计划往新库里搬
    self._merge_plan = None
    notes = []
    changed = bool(enabled) != was_enabled or not api_deploy_comfy._same_path(path or ".", old_path or ".")
    # 换了位置：旧库里的模型不会跟过来，新库是空的 → 看起来像「改了不生效 / 模型全没了」
    if enabled and was_enabled and old_path and path and not api_deploy_comfy._same_path(path, old_path) \
            and os.path.isdir(old_path) and next(ml._walk_models(old_path), None):
        notes.append(f"旧模型库（{old_path}）里的模型不会自动搬过来，需要的话把里面的文件夹整体移到新位置")
    # WebUI / ComfyUI 只在启动时读取模型目录参数，正在运行的实例要重启才认新位置
    running = [n for iid, n, _c in _all_instance_cfgs(self)
               if (r := self._runners.get(iid)) is not None and r.running()]
    if changed and running:
        notes.append(f"正在运行的「{'、'.join(running)}」要重启后才会用上新设置")
    return {"ok": True, "note": "；".join(notes), "changed": changed,
            "running": running if changed else [], **_api_library_status(self)}


def _api_library_merge_plan(self):
    lib = _library_path(self)
    if not lib:
        return {"ok": False, "error": "请先开启共享模型库"}
    plan = ml.plan_merge(_all_instance_cfgs(self), lib, cm.comfy_layout)
    plan["lib"] = lib
    self._merge_plan = plan
    by_inst = {}
    names = {iid: n for iid, n, _c in _all_instance_cfgs(self)}
    names[""] = "共享模型库（分类放错的）"     # 库里 checkpoints → diffusion_models 归位
    for mv in plan["moves"]:
        d = by_inst.setdefault(mv["iid"], {"name": names.get(mv["iid"], ""), "move": 0, "dup": 0})
        d["dup" if mv["dup"] else "move"] += 1
    # 换了分类的排前面，预览里先看到
    sample = sorted(plan["moves"], key=lambda mv: not mv.get("recat"))[:40]
    return {"ok": True, "count": plan["count"], "total_text": _fmt_size(plan["total_bytes"]),
            "dup_text": _fmt_size(plan["dup_bytes"]), "cross_text": _fmt_size(plan["cross_bytes"]),
            "cross": plan["cross_bytes"] > 0, "by_instance": list(by_inst.values()),
            "recat": plan.get("recat", 0),
            "sample": [{"from": mv["src"], "to": mv["dst"], "dup": mv["dup"], "recat": bool(mv.get("recat"))}
                       for mv in sample]}


def _api_library_merge_start(self):
    plan = getattr(self, "_merge_plan", None)
    lib = _library_path(self)
    if not plan or not lib:
        return {"ok": False, "error": "请先生成合并预览"}
    if not api_deploy_comfy._same_path(plan.get("lib") or "", lib):
        self._merge_plan = None
        return {"ok": False, "error": "模型库位置在预览之后改过了，请重新点「合并各实例已有模型」生成预览"}
    if _any_instance_running(self):
        return {"ok": False, "error": "有实例正在运行，模型文件可能被占用。请先停止所有实例再合并。"}
    self._merge_plan = None

    def work():
        res = ml.run_merge(plan, lib, progress=lambda p: self._emit("library", "progress", **p))
        self._emit("library", "merge_done", moved=res["moved"], trashed=res["trashed"],
                   failed=[{"name": n, "error": e} for n, e in res["failed"]], journal=res["journal"])
    self._spawn(work, name="library-merge")
    return {"ok": True}


def _api_journal_undo(self, jid):
    if _any_instance_running(self):
        return {"ok": False, "error": "有实例正在运行，请先停止再撤销"}
    try:
        res = ml.undo_journal(jid)
    except (OSError, ValueError) as e:
        return {"ok": False, "error": f"读取移动记录失败: {e}"}
    return {"ok": True, **res, "failed": [{"name": n, "error": e} for n, e in res["failed"]]}


def _lookup_quiet(self, path, api_key, cancelled=lambda: False):
    """按哈希查 Civitai（查不到再查 liblib）并写 sidecar；返回 info 或 None。整理时用，不推界面事件。"""
    st = os.stat(path)
    entry = api_models._hash_cache_get(self, path)
    digest = None
    if entry and api_models.cache_entry_valid(entry, st):
        if entry.get("found") is False:
            return None
        digest = entry.get("sha256")
    if not digest:
        digest = api_models.compute_sha256(path, cancel_flag=cancelled)
    data, status_code = api_models.query_by_hash(digest, api_key)
    if status_code == 404:
        lb = None
        try:
            lb = lc.query_by_hash(digest)
        except Exception:
            lb = None
        api_models._hash_cache_set(self, path, {"size": st.st_size, "mtime": int(st.st_mtime),
                                     "sha256": digest, "found": bool(lb)})
        return api_models.merge_sidecar_from_liblib(path, lb, digest) if lb else None
    api_models._hash_cache_set(self, path, {"size": st.st_size, "mtime": int(st.st_mtime),
                                 "sha256": digest, "found": True})
    return api_models.write_sidecar_from_version(path, data, digest, api_key)


def _civitai_model_tags(model_id, api_key):
    """Civitai 模型页的标签（character / style / concept …），整理时用来分类"""
    import requests
    r = requests.get(f"https://civitai.com/api/v1/models/{int(model_id)}",
                     headers=api_models._api_headers(api_key), timeout=20)
    if r.status_code != 200:
        return None
    tags = r.json().get("tags") or []
    return [t if isinstance(t, str) else (t or {}).get("name", "") for t in tags]


def _lora_root(self):
    """当前要整理的 LoRA 根目录：开了模型库就是库里的 loras，否则是当前实例的 LoRA 目录"""
    lib = _library_path(self)
    if lib:
        return ml.library_dir(lib, "loras")
    dirs = ml.instance_model_dirs(self.cfg, cm.comfy_layout)
    return dirs.get("loras", "")


def _workflow_dirs_for(self, lora_root):
    """哪些 ComfyUI 实例引用这个 LoRA 目录 → 它们保存的工作流需要同步改路径"""
    out = []
    lib = _library_path(self)
    for _iid, _n, c in _all_instance_cfgs(self):
        if not cm.is_comfy(c):
            continue
        comfy_dir = cm.comfy_layout(c.get("webui_root") or "")[0]
        if not comfy_dir:
            continue
        uses = (lib and api_deploy_comfy._same_path(lora_root, ml.library_dir(lib, "loras"))) or \
            api_deploy_comfy._same_path(ml.instance_model_dirs(c, cm.comfy_layout).get("loras", ""), lora_root)
        if uses:
            out += ml.comfy_workflow_dirs(comfy_dir)
    return out


def _organize_prepare(self, lora_root, only, cancelled, progress):
    """整理前补信息：没查过的先按哈希查 Civitai，有 Civitai 编号但没有标签的补标签"""
    import requests
    api_key = (self.cfg.get("civitai_api_key") or "").strip() or None
    template = self.cfg.get("lora_organize_template") or "base/type"
    include_sub = bool(self.cfg.get("lora_organize_include_sub"))
    files = ml.organize_candidates(lora_root, include_sub, only)
    n = len(files)
    for i, path in enumerate(files, 1):
        if cancelled():
            break
        progress({"i": i, "n": n, "name": os.path.basename(path), "stage": "查询模型信息"})
        info = api_models.read_sidecar(path)
        try:
            if not info.get("baseModel") and path.lower().endswith(".safetensors"):
                info = _lookup_quiet(self, path, api_key, cancelled) or {}
                time.sleep(0.5)     # 别把 Civitai 打限流
            if info.get("modelId") and "tags" not in info:
                tags = _civitai_model_tags(info["modelId"], api_key)
                if tags is not None:
                    info["tags"] = tags
                    api_models.write_sidecar(path, info)
                time.sleep(0.3)
        except (requests.exceptions.RequestException, InterruptedError):
            continue
        except Exception:
            continue

    def arch_of(p):
        try:
            head = sm.read_safetensors_header(p)
            if head:
                return sm.guess_architecture(*head)[1]
        except Exception:
            pass
        return ""
    inst = cm.active_instance(self.cfg) or {}
    return ml.plan_organize(lora_root, template, include_sub, api_models.read_sidecar, arch_of,
                            instance_name=inst.get("name", ""), only=only)


def _organize_summary(plans):
    groups = {}
    for pl in plans:
        groups[pl["sub"]] = groups.get(pl["sub"], 0) + 1
    return {"count": len(plans),
            "groups": sorted([{"sub": k, "count": v} for k, v in groups.items()], key=lambda g: -g["count"]),
            "sample": [{"from": pl["rel_from"], "to": pl["rel_to"]} for pl in plans[:60]]}


def _api_lora_organize_scan(self):
    """手动整理第一步：后台补信息并算出计划，结果走 models/organize_plan 事件"""
    if getattr(self, "_organize_thread", None) and self._organize_thread.is_alive():
        return {"ok": False, "error": "整理正在进行中"}
    root = _lora_root(self)
    if not root or not os.path.isdir(root):
        return {"ok": False, "error": "没找到 LoRA 文件夹，请先设置根目录"}
    self._organize_cancel = False

    def work():
        plans = _organize_prepare(self, root, None, lambda: self._organize_cancel,
                                  lambda p: self._emit("models", "organize_progress", **p))
        self._organize_plan = (root, plans)
        self._emit("models", "organize_plan", root=root, cancelled=self._organize_cancel,
                   template=self.cfg.get("lora_organize_template") or "base/type",
                   running=_any_instance_running(self), **_organize_summary(plans))
    self._organize_thread = self._spawn(work, name="lora-organize-scan")
    return {"ok": True}


def _api_lora_organize_cancel(self):
    self._organize_cancel = True
    return {"ok": True}


def _api_lora_organize_apply(self):
    pending = getattr(self, "_organize_plan", None)
    if not pending or not pending[1]:
        return {"ok": False, "error": "没有需要整理的文件"}
    if _any_instance_running(self):
        return {"ok": False, "error": "有实例正在运行，LoRA 可能正被加载。请先停止所有实例再整理。"}
    root, plans = pending
    self._organize_plan = None

    def work():
        res = ml.run_organize(plans, root, _workflow_dirs_for(self, root),
                              progress=lambda p: self._emit("models", "organize_progress",
                                                            stage="移动文件", **p))
        self._emit("models", "organize_done", auto=False, moved=res["moved"], workflows=res["workflows"],
                   failed=[{"name": n, "error": e} for n, e in res["failed"]], journal=res["journal"])
    self._organize_thread = self._spawn(work, name="lora-organize-apply")
    return {"ok": True}


def _auto_organize_if_lora(self, paths):
    """新上传 / 新下载的 LoRA 自动归类（默认开）。只动这几个新文件，运行中的实例不受影响。"""
    if not self.cfg.get("lora_organize_enabled", True):
        return
    root = _lora_root(self)
    if not root:
        return
    root_n = os.path.normcase(os.path.abspath(root))
    mine = [p for p in paths if p and os.path.normcase(os.path.abspath(p)).startswith(root_n + os.sep)
            and ml._is_model(p)]
    if not mine:
        return

    def work():
        plans = _organize_prepare(self, root, mine, lambda: False, lambda p: None)
        if not plans:
            return
        res = ml.run_organize(plans, root, _workflow_dirs_for(self, root), title="新 LoRA 自动归类")
        self._emit("models", "organize_done", auto=True, moved=res["moved"], workflows=res["workflows"],
                   failed=[{"name": n, "error": e} for n, e in res["failed"]], journal=res["journal"],
                   dests=[pl["dst"] for pl in plans], subs=[pl["sub"] for pl in plans])
    self._spawn(work, name="lora-auto-organize")


def _api_models_set_trained_words(self, path, words):
    """手动设置触发词（多组，每组一个字符串）。手动输入的优先级最高，
    之后站点查询不会覆盖（见 _merge_trained_words）。"""
    if not path or not os.path.exists(path):
        return {"ok": False, "error": "模型文件不存在"}
    if not isinstance(words, (list, tuple)):
        return {"ok": False, "error": "触发词格式无效"}
    cleaned = []
    for w in words:
        s = str(w or "").strip()
        if s and s not in cleaned:
            cleaned.append(s)
    info = api_models.read_sidecar(path)
    info.setdefault("fileName", os.path.basename(path))
    info["trainedWords"] = cleaned
    info["trainedWordsSource"] = "manual"
    try:
        api_models.write_sidecar(path, info)
    except OSError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "count": len(cleaned)}


def _api_models_bind_liblib(self, path, url):
    """粘贴 liblib 模型链接 → 拉取模型信息合进 sidecar（触发词/底模/跳转链接）"""
    if not path or not os.path.exists(path):
        return {"ok": False, "error": "模型文件不存在"}
    try:
        import liblib_client as lc
        parsed = lc.parse_url(url)
        lb = lc.fetch_model(parsed["model_uuid"], parsed.get("version_uuid"))
    except lc.LiblibError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return {"ok": False, "error": f"访问 liblib 失败: {e}"}
    try:
        info = api_models.merge_sidecar_from_liblib(path, lb)
    except OSError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "modelName": info.get("modelName", ""),
            "words": len(info.get("trainedWords") or [])}


def _read_webui_config(root):
    """
    读 WebUI 自己的 config.json。出图目录是可以在设置里改的，
    写死路径必然有人对不上 —— 官方默认是 outputs（复数），但不少整合包
    和改过设置的用户那里是 output（单数）或者干脆指到别的盘。
    """
    for name in ("config.json", "ui-config.json"):
        p = os.path.join(root, name)
        if not os.path.isfile(p):
            continue
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                d = json.load(f)
            if isinstance(d, dict):
                return d
        except (OSError, ValueError):
            continue
    return {}


def _resolve_output_dirs(root, branch=""):
    """
    算出实际的出图目录。

    优先级：
      1. config.json 里的 outdir_samples（设了就是总开关，txt2img/img2img 不再分开）
      2. config.json 里的 outdir_txt2img_samples / outdir_img2img_samples
      3. 都没有就探测 outputs/ 和 output/，哪个真实存在用哪个
      4. 还是没有就退回官方默认 outputs

    返回 {"txt2img": 绝对路径, "img2img": ..., "root": ...,
          "date_subdir": 是否按日期分子目录}
    """
    cfg = _read_webui_config(root)

    def abspath(v):
        v = str(v or "").strip()
        if not v:
            return ""
        return v if os.path.isabs(v) else os.path.normpath(os.path.join(root, v))

    shared = abspath(cfg.get("outdir_samples"))
    t2i = shared or abspath(cfg.get("outdir_txt2img_samples"))
    i2i = shared or abspath(cfg.get("outdir_img2img_samples"))

    # config 里没写就自己找。两种拼写都试，真实存在的优先。
    # 顺序按分支排：Forge Neo 把出图目录从 outputs 改成了 output（单数），
    # A1111 / Forge Classic 仍然是复数。两个目录同时存在时（从 Classic 升到
    # Neo 的人常见），按分支挑对应的那个，不然会打开一个不再更新的旧目录。
    is_neo = str(branch or "").strip().lower() in ("neo", "neo2")
    order = ("output", "outputs") if is_neo else ("outputs", "output")
    base = ""
    for cand in order:
        d = os.path.join(root, cand)
        if os.path.isdir(d):
            base = d
            break
    if not base:
        base = os.path.join(root, order[0])   # 都不存在时按分支给默认值

    if not t2i:
        t2i = os.path.join(base, "txt2img-images")
    if not i2i:
        i2i = os.path.join(base, "img2img-images")

    # 日期子目录只有开了 save_to_dirs 才有。默认模式是 [date]，
    # 用户改成别的（比如 [prompt_words]）就没法预测了，这时不提供"当天"入口
    save_to_dirs = cfg.get("save_to_dirs", True)
    pattern = str(cfg.get("directories_filename_pattern", "[date]")).strip()
    date_subdir = bool(save_to_dirs) and pattern in ("[date]", "")

    # root 取两个出图目录的共同上级，取不到就用 base
    try:
        common = os.path.commonpath([t2i, i2i]) if t2i and i2i else base
    except ValueError:      # 不同盘符
        common = base
    if not os.path.isdir(common):
        common = base

    return {"root": common, "txt2img": t2i, "img2img": i2i, "date_subdir": date_subdir}


def _comfy_output_dir(cfg):
    """ComfyUI 的输出目录：--output-directory 参数优先，否则 <ComfyUI>/output"""
    root = (cfg.get("webui_root") or "").strip()
    comfy_dir, _ = cm.comfy_layout(root)
    extra = cfg.get("extra_args") or ""
    m = re.search(r'--output-directory\s+("([^"]+)"|(\S+))', extra)
    if m:
        d = m.group(2) or m.group(3)
        if not os.path.isabs(d) and comfy_dir:
            d = os.path.join(comfy_dir, d)
        return os.path.normpath(d)
    return os.path.join(comfy_dir or root, "output")


def instance_output_info(cfg):
    """
    一个实例的出图目录信息（启动页按钮、输出管理器扫描共用）：
    {"root","txt2img","img2img","date_subdir","scan":[要扫描的目录…]}
    """
    root = (cfg.get("webui_root") or "").strip()
    if not root or not os.path.isdir(root):
        return None
    if cm.is_comfy(cfg):
        od = _comfy_output_dir(cfg)
        return {"root": od, "txt2img": od, "img2img": od, "date_subdir": False, "scan": [od]}
    d = _resolve_output_dirs(root, cfg.get("webui_branch", ""))
    scan = [d["root"]]
    for k in ("txt2img", "img2img"):
        p = d[k]
        try:
            inside = os.path.commonpath([p, d["root"]]) == os.path.normpath(d["root"])
        except ValueError:
            inside = False
        if not inside:
            scan.append(p)
    wc = _read_webui_config(root)
    # outdir_grids（阵列图目录）有意不加：阵列图不收录进输出管理
    for key in ("outdir_extras_samples", "outdir_save"):
        v = str(wc.get(key) or "").strip()
        if v:
            v = v if os.path.isabs(v) else os.path.normpath(os.path.join(root, v))
            if not any(api_deploy_comfy._same_path(v, x) or v.startswith(x + os.sep) for x in scan):
                scan.append(v)
    d["scan"] = scan
    return d


def _api_output_dirs_info(self):
    """给前端用：告诉它实际路径是什么、要不要显示「当天」那两个按钮。"""
    d = instance_output_info(self.cfg)
    if not d:
        return {"ok": False, "error": "请先设置正确的根目录"}
    return {"ok": True, "root": d["root"], "txt2img": d["txt2img"],
            "img2img": d["img2img"], "date_subdir": d["date_subdir"],
            "exists": {k: os.path.isdir(d[k]) for k in ("root", "txt2img", "img2img")}}


def _api_open_output_folder(self, which):
    """打开出图目录：root / txt2img / txt2img_today / img2img / img2img_today"""
    dirs = instance_output_info(self.cfg)
    if not dirs:
        return {"ok": False, "error": "请先设置正确的根目录"}
    which = str(which)
    base_key = which.replace("_today", "")
    target = dirs.get(base_key if base_key in dirs else "root")
    if not target:
        return {"ok": False, "error": "未知的目录类型"}

    if which.endswith("_today"):
        if dirs["date_subdir"]:
            target = os.path.join(target, datetime.now().strftime("%Y-%m-%d"))
            if not os.path.isdir(target):
                # 今天还没跑过图：建出来再打开，省得用户自己翻
                try:
                    os.makedirs(target, exist_ok=True)
                except OSError as e:
                    return {"ok": False, "error": f"无法创建目录: {e}"}
        # 没开按日期分目录的话，"当天"就等于出图目录本身，直接打开父目录

    if not os.path.isdir(target):
        return {"ok": False,
                "error": f"目录不存在：{target}\n\n"
                         "这个路径是按 WebUI 的 config.json 算出来的。"
                         "如果你改过出图目录设置，或者还没跑出过图，就会是这样。"}
    try:
        if os.name == "nt":
            os.startfile(target)  # noqa: S606  # 用户本机目录，非外部输入
        else:
            subprocess.Popen(["xdg-open", target])
    except OSError as e:
        return {"ok": False, "error": f"无法打开目录: {e}"}
    return {"ok": True, "path": target}


# 挂到 LauncherApi 上的方法：前端的 window.pywebview.api.<名字> → 这里的函数（launcher_api/__init__.py 统一挂）
API = {
    "models_set_trained_words": _api_models_set_trained_words,
    "models_bind_liblib": _api_models_bind_liblib,
    "library_status": _api_library_status,
    "library_set": _api_library_set,
    "library_merge_plan": _api_library_merge_plan,
    "library_merge_start": _api_library_merge_start,
    "journal_undo": _api_journal_undo,
    "lora_organize_scan": _api_lora_organize_scan,
    "lora_organize_cancel": _api_lora_organize_cancel,
    "lora_organize_apply": _api_lora_organize_apply,
    "open_output_folder": _api_open_output_folder,
    "output_dirs_info": _api_output_dirs_info,
}
