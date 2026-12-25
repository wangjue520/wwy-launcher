# -*- coding: utf-8 -*-
"""
实例管理：登记、改名、删除、自动找安装。
"""
import os
import subprocess

import config_manager as cm
import launch_tuning
import lora_trainer as lt

from launcher_api import deploy_comfy as api_deploy_comfy
from launcher_api import perf as api_perf
from launcher_api import trainer as api_trainer


def _guess_forge_branch(root):
    """Forge 分支：git 远程地址优先，整合包（没有 .git）看源码特征，见 install_finder"""
    import install_finder
    return install_finder.guess_forge_branch(root)


# ---------------------------------------------------------- 自动找安装 ----

def _api_detect_installs(self, refresh=False):
    """这台电脑上找到的 WebUI / ComfyUI 安装（扫描一次后缓存，refresh=True 重扫）。
    每条带 current（是当前实例的目录）、added / instance（已经是哪个实例了，实例管理页只列还没添加的）"""
    import install_finder
    if refresh or self._installs_cache is None:
        try:
            self._installs_cache = install_finder.find_installs()
        except Exception:
            self._installs_cache = []
    cur = (self.cfg.get("webui_root") or "").strip()
    insts = [(i.get("webui_root") or "", i.get("name") or "") for i in self.cfg.get("instances") or []]
    insts = [(r, n) for r, n in insts if r.strip()]
    items = []
    for i in self._installs_cache:
        owner = next((n for r, n in insts if api_deploy_comfy._same_install(r, i["path"])), None)
        items.append(dict(i, current=bool(cur) and api_deploy_comfy._same_path(i["path"], cur),
                          added=owner is not None, instance=owner or ""))
    return {"ok": True, "installs": items, "new_machine": bool(self.cfg.get("_new_machine"))}


def _ensure_shortcuts(self):
    """首次在这台电脑（这个位置）运行时，桌面和启动器文件夹里各建一个带图标的快捷方式"""
    import shortcuts
    made = shortcuts.ensure_shortcuts()
    if made:
        self._emit("app", "shortcuts_created", paths=made)


def _auto_pick_install(self):
    """
    换了电脑 / 根目录为空或已失效时：自动扫描，找到就把当前实例指过去（选第一个），
    然后通知前端刷新。用户之后随时可以在启动页换成别的。
    """
    root = (self.cfg.get("webui_root") or "").strip()
    if root and cm.detect_kind(root):
        return
    if root and cm.multi_enabled(self.cfg):
        # 多实例时当前实例的目录没了：交给前端的「目录已被删除」提示让用户决定，
        # 别悄悄把这个实例改指到别的安装上
        return
    res = _api_detect_installs(self, refresh=True)
    found = res["installs"]
    if not found:
        return
    pick = found[0]
    iid = self.cfg.get("active_instance")
    inst = cm.find_instance(self.cfg, iid)
    if not inst or self._runner(iid).running():
        return
    with self._cfg_lock:
        cm.absorb_active(self.cfg)
        inst["webui_root"] = pick["path"]
        inst["webui_branch"] = pick["branch"]
        inst["webui_variant"] = pick.get("variant") or ""
        inst["name"] = pick["label"]
        cm.project_active(self.cfg)
        cm.save_config(self.cfg)
    self._emit("app", "installs_detected", picked=pick["path"], label=pick["label"],
               count=len(found), new_machine=bool(self.cfg.get("_new_machine")))


def _root_missing(self, root):
    """实例目录被删掉了：文件夹不存在，或者只剩一个空文件夹（也可能是移走了 / 所在的硬盘没接上）。
    正在往这个目录部署时不算（部署刚开始时目录是空的）"""
    if not root:
        return False
    target = (getattr(self, "_deploy_info", None) or {}).get("target")
    if getattr(self, "_deploy_running", False) and target and api_deploy_comfy._same_install(root, target):
        return False
    try:
        return not os.path.isdir(root) or not os.listdir(root)
    except OSError:   # 没权限之类：说不准，就当还在
        return False


def _instances_payload(self):
    cm.absorb_active(self.cfg)
    out = []
    for inst in self.cfg.get("instances") or []:
        iid = inst["id"]
        r = self._runners.get(iid)
        st = r.status() if r else {"iid": iid, "running": False, "state": "idle",
                                   "url": None, "text": "尚未启动", "port": None}
        label, name = cm.instance_display(inst)   # A1111 不再显示成「Forge Neo」
        out.append({
            "id": iid, "name": name,
            "branch": inst.get("webui_branch", ""),
            "kind": "comfyui" if inst.get("webui_branch") == "comfyui" else "forge",
            "kind_label": label,
            "root": inst.get("webui_root", ""),
            "port": inst.get("port", ""),
            "active": iid == self.cfg.get("active_instance"),
            "status": st,
            "missing": _root_missing(self, inst.get("webui_root", "")),
        })
    return {"instances": out, "active": self.cfg.get("active_instance"),
            "multi": cm.multi_enabled(self.cfg),
            "multi_manual": bool(self.cfg.get("multi_instance_ui"))}


def _api_instances_list(self):
    # 「刷新」实例列表时顺带按目录重新认一遍类型；前端看到 kind_fixed 里有当前实例就整页重载
    fixed = self._reconcile_kinds()
    return {"ok": True, "kind_fixed": fixed, **_instances_payload(self)}


def _api_instance_add(self, root, name=""):
    root = (root or "").strip().strip('"')
    if not root or not os.path.isdir(root):
        return {"ok": False, "error": "目录不存在"}
    kind = cm.detect_kind(root)
    if not kind and lt.is_trainer(root):
        # 训练器不是实例：记成启动器管理的训练器，卡片出现在「一键启动」页
        if api_trainer._trainer_runner(self).managed() and not api_deploy_comfy._same_path(api_trainer._trainer_root(self), root):
            return {"ok": False, "error": "启动器开的训练器正在运行，先在「一键启动」页停止它再换"}
        api_trainer._trainer_save(self, lora_trainer_root=root, lora_trainer_hidden=False)
        self._emit(lt.SCOPE, "changed")
        return {"ok": True, "trainer": True, "root": root}
    if not kind:
        return {"ok": False, "error": "这个目录看起来既不是 ComfyUI（没有 main.py）也不是 WebUI"
                                      "（没有 webui.bat）。还没安装的话，去「环境部署」页部署一个。"}
    for inst in self.cfg.get("instances") or []:
        if inst.get("webui_root") and api_deploy_comfy._same_install(inst["webui_root"], root):
            return {"ok": False, "error": f"这个目录已经是实例「{inst.get('name')}」了"}
    branch = "comfyui" if kind == "comfyui" else _guess_forge_branch(root)
    import install_finder
    variant = install_finder.forge_variant(root) if kind != "comfyui" else ""
    # 当前实例还是空的（新用户第一次添加）→ 直接填进当前实例
    if not (self.cfg.get("webui_root") or "").strip() and len(self.cfg.get("instances") or []) == 1:
        self.cfg["webui_root"] = root
        self.cfg["webui_branch"] = branch
        self.cfg["webui_variant"] = variant
        cm.active_instance(self.cfg)["name"] = (name or "").strip() or cm.kind_label(branch, variant)
        cm.save_config(self.cfg)
        self._emit("instances", "changed")
        return {"ok": True, "id": self.cfg["active_instance"], **_instances_payload(self)}
    inst = cm.make_instance(None, webui_root=root, webui_branch=branch,
                            name=(name or "").strip() or api_deploy_comfy._unique_instance_name(
                                self, cm.kind_label(branch, variant)))
    inst["webui_variant"] = variant
    self.cfg["instances"].append(inst)
    cm.save_config(self.cfg)
    self._emit("instances", "changed")
    return {"ok": True, "id": inst["id"], **_instances_payload(self)}


def _api_instance_remove(self, iid):
    insts = self.cfg.get("instances") or []
    if len(insts) <= 1:
        return {"ok": False, "error": "至少要保留一个实例"}
    r = self._runners.get(iid)
    if r and r.running():
        return {"ok": False, "error": "这个实例正在运行，请先停止"}
    inst = cm.find_instance(self.cfg, iid)
    if not inst:
        return {"ok": False, "error": "实例不存在"}
    cm.absorb_active(self.cfg)
    insts.remove(inst)
    self._runners.pop(iid, None)
    if self.cfg.get("active_instance") == iid:
        self.cfg["active_instance"] = insts[0]["id"]
        cm.project_active(self.cfg)
    cm.save_config(self.cfg)
    self._emit("instances", "changed")
    return {"ok": True, "switched": self.cfg["active_instance"] != iid, **_instances_payload(self)}


def _api_instance_update(self, iid, changes):
    """实例管理页可以直接改的几项：名字 / 端口 / 根目录"""
    with self._cfg_lock:
        inst = cm.find_instance(self.cfg, iid)
        if not inst or not isinstance(changes, dict):
            return {"ok": False, "error": "实例不存在"}
        cm.absorb_active(self.cfg)
        for k in ("name", "port", "webui_root"):
            if k in changes:
                v = str(changes[k] or "").strip()
                if k == "port" and v and not v.isdigit():
                    return {"ok": False, "error": "端口必须是数字"}
                if k == "name" and not v:
                    continue
                inst[k] = v
        # 换了目录：ComfyUI ↔ WebUI 跟着目录走（规则见 cm.reconcile_kind）
        fixed = bool("webui_root" in changes and cm.reconcile_kind(inst))
        if iid == self.cfg.get("active_instance"):
            cm.project_active(self.cfg)
        cm.save_config(self.cfg)
    self._emit("instances", "changed")
    return {"ok": True, "kind_fixed": [iid] if fixed else [], **_instances_payload(self)}


def _api_instance_switch(self, iid):
    if not cm.find_instance(self.cfg, iid):
        return {"ok": False, "error": "实例不存在"}
    cm.absorb_active(self.cfg)
    self.cfg["active_instance"] = iid
    cm.project_active(self.cfg)
    cm.save_config(self.cfg)
    return {"ok": True}


def _api_instance_config_get(self, iid):
    """高级选项页按实例读取：全局键 + 该实例的实例键的合并视图"""
    cfg = cm.instance_cfg(self.cfg, iid)
    if cfg is None:
        return {"ok": False, "error": "实例不存在"}
    return {"ok": True, "iid": iid, "config": cfg,
            "cmd_args": cm.shown_args(cfg)}


def _api_instance_config_update(self, iid, changes):
    """高级选项页按实例保存：只接受实例级键，写进指定实例（可以不是当前实例）"""
    with self._cfg_lock:
        inst = cm.find_instance(self.cfg, iid)
        if not inst or not isinstance(changes, dict):
            return {"ok": False, "error": "实例不存在"}
        # 先把当前实例的顶层投影收回去，避免 save_config 时把旧值盖回来
        cm.absorb_active(self.cfg)
        before = inst.get("webui_branch")
        for k, v in changes.items():
            if k in cm.INSTANCE_KEYS:
                inst[k] = v
        # 分支选成了和目录不同大类的（ComfyUI 目录选了 Forge，或反过来）→ 按目录改回来
        fixed = False
        if "webui_branch" in changes or "webui_root" in changes:
            fixed = bool(cm.reconcile_kind(inst))
        if iid == self.cfg.get("active_instance"):
            cm.project_active(self.cfg)
        cm.save_config(self.cfg)
        eff = cm.instance_cfg(self.cfg, iid)
    out = {"ok": True, "cmd_args": cm.shown_args(eff)}
    if fixed:
        # 只是把误选的分支改回原样时实例没变，不用广播（否则前端会白白整页重载）
        if inst.get("webui_branch") != before:
            self._emit("instances", "changed")
        out.update(kind_fixed=True, webui_branch=inst.get("webui_branch"),
                   kind_label=cm.kind_label(inst.get("webui_branch"), inst.get("webui_variant")))
    return out


def _api_set_multi_ui(self, on):
    self.cfg["multi_instance_ui"] = bool(on)
    cm.save_config(self.cfg)
    return {"ok": True, **_instances_payload(self)}


def _api_set_hidden_pages(self, pages):
    allowed = {"settings", "launcher", "deploy", "civitai", "models", "extensions", "wd14", "meta", "outputs"}
    self.cfg["hidden_pages"] = [p for p in (pages or []) if p in allowed]
    cm.save_config(self.cfg)
    return {"ok": True, "hidden_pages": self.cfg["hidden_pages"]}


_VRAM_MB = None


def _total_vram_mb():
    """第一块 N 卡的总显存（MiB），查一次缓存；没有 N 卡或查不到返回 0"""
    global _VRAM_MB
    if _VRAM_MB is None:
        _VRAM_MB = 0
        exe = api_perf._find_nvidia_smi()
        if exe:
            try:
                r = subprocess.run([exe, "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
                                   capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=4,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                _VRAM_MB = int(float((r.stdout or "").strip().splitlines()[0]))
            except (OSError, subprocess.SubprocessError, ValueError, IndexError):
                _VRAM_MB = 0
    return _VRAM_MB


def _api_launch_tuning(self, iid):
    """高级选项页：这个实例有哪些设置会拖慢出图（顶部提示条）、「自定义追加参数」能用哪些快捷预设"""
    cfg = cm.instance_cfg(self.cfg, iid)
    if cfg is None:
        return {"ok": False, "error": "实例不存在"}
    try:
        hints = launch_tuning.hints(cfg, _total_vram_mb())
        presets = launch_tuning.extra_presets(cfg)
        sets = launch_tuning.arg_sets(cfg, _total_vram_mb())
        unknown = launch_tuning.unknown_extra(cfg)
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, "iid": iid, "hints": hints, "presets": presets, "sets": sets, "unknown": unknown}


# 挂到 LauncherApi 上的方法：前端的 window.pywebview.api.<名字> → 这里的函数（launcher_api/__init__.py 统一挂）
API = {
    "detect_installs": _api_detect_installs,
    "instances_list": _api_instances_list,
    "instance_add": _api_instance_add,
    "instance_remove": _api_instance_remove,
    "instance_update": _api_instance_update,
    "instance_switch": _api_instance_switch,
    "instance_config_get": _api_instance_config_get,
    "instance_config_update": _api_instance_config_update,
    "launch_tuning": _api_launch_tuning,
    "set_multi_ui": _api_set_multi_ui,
    "set_hidden_pages": _api_set_hidden_pages,
}
