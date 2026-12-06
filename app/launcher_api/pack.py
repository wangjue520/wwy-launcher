# -*- coding: utf-8 -*-
"""
整合包（pack_manager.py / pack_recipe.py）：从实例导出配方，按配方部署。
"""
import os

import pack_manager as pm
import pack_recipe as pr

from launcher_api.common import APP_DIR


def _api_pack_sources(self):
    try:
        return {"ok": True, "items": pm.sources(self), "out_dir": os.path.join(APP_DIR, "整合包"),
                "busy": bool(getattr(self, "_pack_busy", False))}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _api_pack_models(self, sid):
    try:
        return {"ok": True, "items": pm.list_models(self, sid)}
    except pr.RecipeError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return {"ok": False, "error": f"读取模型列表失败：{e}"}


def _api_pack_export(self, sid, opts=None):
    return pm.export_start(self, sid, opts or {})


def _api_pack_cancel(self):
    self._pack_cancel = True
    return {"ok": True}


def _api_pack_choose_file(self):
    return self.choose_files(("整合包 (*.txt;*.zip)", "所有文件 (*.*)"), multiple=False)


def _api_pack_load(self, path):
    try:
        _rec, _z, s = pm.load((path or "").strip().strip('"'))
        return {"ok": True, "summary": s}
    except pr.RecipeError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return {"ok": False, "error": f"读不了这个文件：{e}"}


def _api_pack_deploy(self, path, target, models=None, use_portable=True, gpu_backend=None, amd_gfx=None):
    try:
        return pm.start(self, (path or "").strip().strip('"'), (target or "").strip(), models or {},
                        use_portable, gpu_backend, amd_gfx)
    except pr.RecipeError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return {"ok": False, "error": f"部署没能开始：{e}"}


def _api_pack_pending(self, target):
    """这个安装目录上有没有「按整合包部署到一半」的记录（部署页点「开始部署」前先问）"""
    try:
        return {"ok": True, "pending": pm.pending(target)}
    except Exception as e:
        return {"ok": False, "error": str(e), "pending": None}


def _api_pack_forget(self, target):
    """用户选了「改成普通部署」：划掉这个目录的整合包记录"""
    pm.forget_pending(target)
    return {"ok": True}


# 挂到 LauncherApi 上的方法：前端的 window.pywebview.api.<名字> → 这里的函数（launcher_api/__init__.py 统一挂）
API = {
    "pack_sources": _api_pack_sources,
    "pack_models": _api_pack_models,
    "pack_export": _api_pack_export,
    "pack_cancel": _api_pack_cancel,
    "pack_choose_file": _api_pack_choose_file,
    "pack_load": _api_pack_load,
    "pack_deploy": _api_pack_deploy,
    "pack_pending": _api_pack_pending,
    "pack_forget": _api_pack_forget,
}
