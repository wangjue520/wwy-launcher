# -*- coding: utf-8 -*-
"""
LoRA 训练器：一键部署 / 一键启动（实现在 lora_trainer.py）。
"""
import os
import re
import traceback

import cloud_folders
import config_manager as cm
import lora_trainer as lt
from process_manager import _non_ascii_or_space_issues

from launcher_api import deploy_comfy as api_deploy_comfy
from launcher_api.common import APP_DIR


def _trainer_runner(self):
    r = getattr(self, "_trainer", None)
    if r is None:
        r = self._trainer = lt.TrainerRunner(self)
    return r


def _trainer_managed(self):
    """启动器开的训练器进程还在（关窗确认 / 结束并退出用；训练器自己另开的不算）"""
    r = getattr(self, "_trainer", None)
    return bool(r and r.managed())


def _trainer_root(self):
    root = (self.cfg.get("lora_trainer_root") or "").strip()
    if root:
        return root
    if self.cfg.get("lora_trainer_hidden"):   # 用户在实例管理页移除过：不再自动找回来
        return ""
    root = lt.found_root(APP_DIR, self.cfg)
    if root:
        return root
    _trainer_scan(self)
    return lt.default_root(APP_DIR, self.cfg)


def cloud_output_folder(self):
    """云端训练器的 LoRA 和测试图默认同步到哪：本机装了训练器就是它的 output，没装是启动器同级目录"""
    try:
        root = _trainer_root(self)
        root = root if lt.is_trainer(root) else ""
    except (AttributeError, OSError, TypeError):
        root = ""
    return cloud_folders.trainer_folder(APP_DIR, root)


def _trainer_scan(self):
    """常用位置没找到训练器：后台在各个盘里找一次（每次打开启动器最多一次），找到就记下来、卡片跟着出现"""
    if getattr(self, "_trainer_scanned", False):
        return
    self._trainer_scanned = True

    def run():
        root = lt.scan_root()
        if root and not (self.cfg.get("lora_trainer_root") or "").strip():
            _trainer_save(self, lora_trainer_root=root)
            self._emit(lt.SCOPE, "changed")
    self._spawn(run, name="trainer-scan")


def _trainer_gpu_torch(self):
    """按显卡推荐 PyTorch 的 CUDA 版本（nvidia-smi 只查一次）"""
    if getattr(self, "_trainer_torch_rec", None) is None:
        try:
            import cuda_compat as cc
            self._trainer_torch_rec = lt.recommend_torch(cc.gpu_info())
        except Exception:
            self._trainer_torch_rec = "cu128"
    return self._trainer_torch_rec


def _trainer_save(self, **kv):
    with self._cfg_lock:
        self.cfg.update(kv)
        try:
            cm.save_config(self.cfg)
        except OSError:
            pass


def _api_trainer_status(self):
    """一键启动页的训练器卡片：装在哪、装好没有、运行状态"""
    root = _trainer_root(self)
    return {"ok": True, "root": root, "info": lt.detect(root), "run": _trainer_runner(self).status(),
            "deploying": bool(self._deploy_running and getattr(self, "_trainer_deploying", False))}


def _api_trainer_check_dir(self, root):
    return {"ok": True, "info": lt.detect(root)}


def _api_trainer_deploy(self, root=None, torch="auto"):
    """「环境部署」页选了 LoRA 训练器时的「开始部署」；进度和日志走部署页（deploy 事件）"""
    root = (root or _trainer_root(self)).strip().strip('"')
    with self._deploy_lock:
        if self._deploy_running:
            return {"ok": False, "error": "已经有部署任务在进行（WebUI / ComfyUI 或训练器），等它结束再来"}
        if not root:
            return {"ok": False, "error": "请先选择训练器的安装目录"}
        info = lt.detect(root)
        if not info["installed"] and not info["deployable"]:
            return {"ok": False, "error": info["reason"]}
        # 只拦部署到正在运行的那个文件夹（装环境会替换它正在用的文件）；别的文件夹里的训练器在跑不影响
        run = _trainer_runner(self).status()
        busy = run["root"] or _trainer_root(self)   # 认不出端口上那个进程的文件夹时，按当前选的算
        if run["state"] != "stopped" and api_deploy_comfy._same_path(busy, root):
            return {"ok": False, "error": "这个文件夹里的训练器正在运行，先在「一键启动」页停止它再部署（装环境时会替换正在用的文件）"}
        issues = _non_ascii_or_space_issues(root, "训练器目录")
        try:
            os.makedirs(root, exist_ok=True)
        except OSError as e:
            return {"ok": False, "error": f"无法创建目录：\n{root}\n\n{e}"}
        # 只要启动器的网络 / 代理设置；当前实例自己指定的 Python / Git / 显卡类型和训练器无关，别带进去
        self._deploy_cfg = dict(self.cfg, custom_python_path="", custom_git_path="", gpu_backend="", amd_gfx="")
        self._deploy_cancel.clear()
        self._deploy_running = True
        self._trainer_deploying = True
        self._deploy_info = {"action": "trainer", "label": "WWY LoRA 训练器", "target": root}
    _trainer_save(self, lora_trainer_root=root, lora_trainer_hidden=False)
    # 「自动」：新装按显卡推荐；已经装好的训练环境沿用它原来的版本，不重装 PyTorch
    variant = torch if torch in lt.TORCH_VARIANTS else ("" if info["env"] else _trainer_gpu_torch(self))
    self._emit("deploy", "state", running=True, **self._deploy_info)
    for it in issues:   # 中文 / 空格路径：sd-scripts 等训练引擎在这种路径下容易出怪问题
        self._emit("deploy", "log", text="[提示] " + re.sub(r"\s*\n+\s*", " ", it["text"]) + "\n")
    warn = lt.torch_warning()   # 显卡太老 / 驱动太旧：训练器的 torch 装上也用不了显卡，先说清楚
    if warn:
        self._emit("deploy", "log", text="[提示] " + warn + "\n")
    try:
        self._spawn(lambda: lt.deploy_flow(self, root, variant), name="trainer-deploy")
    except Exception:
        self._deploy_running = False
        self._trainer_deploying = False
        self._emit("deploy", "state", running=False)
        return {"ok": False, "error": "无法启动部署线程：\n" + traceback.format_exc()[-500:]}
    return {"ok": True}


def _api_trainer_start(self):
    if getattr(self, "_trainer_deploying", False) and self._deploy_running:
        return {"ok": False, "error": "训练器还在部署，装完再启动"}
    root = _trainer_root(self)
    r = _trainer_runner(self).start(root, self.cfg.get("lora_trainer_open_browser", True))
    if r.get("ok") and not self.cfg.get("lora_trainer_root"):
        _trainer_save(self, lora_trainer_root=root)
    return r


def _api_trainer_stop(self):
    return _trainer_runner(self).stop()


def _api_trainer_open(self):
    st = _trainer_runner(self).status()
    if not st["url"]:
        return {"ok": False, "error": "训练器还没有运行"}
    return self.open_url(st["url"])


def _api_trainer_set_root(self, root):
    """实例管理页训练器卡片的「更换…」：换成另一个已经装好的训练器文件夹"""
    root = (root or "").strip().strip('"')
    if not lt.is_trainer(root):
        return {"ok": False, "error": "这个文件夹里没有 WWY LoRA 训练器。还没装的话，在「部署新的实例…」里选训练器部署一个"}
    if _trainer_runner(self).managed() and not api_deploy_comfy._same_path(_trainer_root(self), root):
        return {"ok": False, "error": "启动器开的训练器正在运行，先停止它再换"}
    _trainer_save(self, lora_trainer_root=root, lora_trainer_hidden=False)
    self._emit(lt.SCOPE, "changed")
    return {"ok": True, "root": root}


def _api_trainer_remove(self):
    """从启动器里去掉训练器（不删文件）；之后不再自动找回来，要用再「添加已有安装」"""
    if _trainer_runner(self).managed():
        return {"ok": False, "error": "训练器正在运行，先停止它再移除"}
    _trainer_save(self, lora_trainer_root="", lora_trainer_hidden=True)
    self._emit(lt.SCOPE, "changed")
    return {"ok": True}


# 挂到 LauncherApi 上的方法：前端的 window.pywebview.api.<名字> → 这里的函数（launcher_api/__init__.py 统一挂）
API = {
    "trainer_status": _api_trainer_status,
    "trainer_check_dir": _api_trainer_check_dir,
    "trainer_deploy": _api_trainer_deploy,
    "trainer_start": _api_trainer_start,
    "trainer_stop": _api_trainer_stop,
    "trainer_open": _api_trainer_open,
    "trainer_set_root": _api_trainer_set_root,
    "trainer_remove": _api_trainer_remove,
}
