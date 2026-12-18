# -*- coding: utf-8 -*-
"""
实验室（启动器设置 → 实验室）：实验功能的开关，功能清单在 lab_features.py。
目前有：显存自动让路（vram_yield.py）、仙宫云（launcher_api/cloud.py + cloud_*.py）。
"""
import os

import cloud_deps
import config_manager as cm
import lab_features as lf
import vram_yield as vy

from launcher_api import cloud as api_cloud
from launcher_api import send as api_send


# ---------------- 显存自动让路 ----------------

def _vram_instances(self):
    """本机正在运行、网页已经能打开的 WebUI / ComfyUI 实例（联动的远程实例不在 _runners 里，管不到）"""
    names = {i.get("id"): i.get("name") or "" for i in self.cfg.get("instances") or []}
    out = []
    for iid, r in list(self._runners.items()):
        st = r.status()
        if not st.get("running") or st.get("state") != "ready":
            continue
        comfy = bool(cm.is_comfy(self.instance_cfg(iid) or {}))
        out.append({"id": iid, "name": names.get(iid) or ("ComfyUI" if comfy else "WebUI"),
                    "kind": "comfy" if comfy else "webui",
                    "bases": api_send._send_bases(self, iid, 8188 if comfy else 7860)})
    return out


def _vram_log(self, text, iid=None):
    try:
        self._activity.add("显存让路", text.replace("[显存让路] ", ""))
    except Exception:
        pass
    r = self._runners.get(iid) if iid else None
    if r is not None:
        r.log(text)


def _vram(self):
    """显存让路的协调器（用到时才建）"""
    co = getattr(self, "_vram_co", None)
    if co is None:
        co = vy.Coordinator(
            instances=lambda: _vram_instances(self),
            caption=lambda: getattr(self, "_caption", None),
            enabled=lambda: lf.is_on(self.cfg, "vram_yield"),
            log=lambda text, iid=None: _vram_log(self, text, iid))
        self._vram_co = co
    return co


def _vram_autostart(self):
    """功能开着就把后台线程跑起来（没开不起线程）。界面第一次来取状态、建反推服务、切开关时都会调"""
    if lf.is_on(self.cfg, "vram_yield"):
        _vram(self).start()


def _vram_changed(self, on):
    co = _vram(self)
    if on:
        co.start()
    else:
        co.stop()


def _vram_free_all(self):
    return {"ok": True, "lines": _vram(self).free_all()}


# ---------------- 仙宫云 ----------------

def _cloud_install(self):
    """组件不全就在后台装；装完 / 失败都推 labs.update，界面自己刷新"""
    with self._cfg_lock:
        if getattr(self, "_xgc_installing", False):
            return
        if not cloud_deps.missing():
            self._xgc_note = ""
            return
        self._xgc_installing = True
        self._xgc_note = "正在安装需要的组件…"

    def log(text):
        self._xgc_note = text
        self._emit("labs", "update", features=_features(self))

    def work():
        error = ""
        try:
            error = cloud_deps.install(self.cfg, log)
            if not error and cloud_deps.missing():
                error = "组件已经装好，重启启动器后生效"
        except Exception as e:
            error = f"组件没装上：{type(e).__name__}: {e}"
        finally:
            self._xgc_installing = False
            self._xgc_note = error
            self._emit("labs", "update", features=_features(self))

    self._spawn(work, name="cloud-deps")


def _cloud_autostart(self):
    # 这个开关出现之前就登录过仙宫云的：保持能用，不让入口突然消失
    if "xgc_cloud" not in (self.cfg.get("labs") or {}) and os.path.isfile(api_cloud.session_file()):
        with self._cfg_lock:
            lf.set_on(self.cfg, "xgc_cloud", True)
            cm.save_config(self.cfg)
    if lf.is_on(self.cfg, "xgc_cloud"):
        _cloud_install(self)


def _cloud_changed(self, on):
    if on:
        _cloud_install(self)
        return None
    session = getattr(self, "_xgc", None)
    running = session.suspend() if session else []
    if running:
        return {"warning": f"还有 {len(running)} 台云端实例在运行，仍在按时间收费。不用的话请到仙宫云控制台关机"}
    return None


# 开关切换后马上要做的事 {功能名: fn(self, on)}，返回的 dict 并进接口结果；附带按钮 {功能名: {按钮 id: fn(self)}}
ON_CHANGE = {"vram_yield": _vram_changed, "xgc_cloud": _cloud_changed}
ACTIONS = {"vram_yield": {"free_all": _vram_free_all}}


def _features(self):
    """清单 + 每项现在能不能用（ready）、要告诉用户的话（note）"""
    rows = lf.listing(self.cfg)
    for row in rows:
        row["ready"], row["note"] = row["on"], ""
        if row["key"] == "xgc_cloud" and row["on"]:
            row["note"] = getattr(self, "_xgc_note", "") or ""
            row["ready"] = not getattr(self, "_xgc_installing", False) and not cloud_deps.missing()
    return rows


# ---------------- 接口 ----------------

def _api_labs_list(self):
    return {"ok": True, "features": _features(self)}


def _api_labs_set(self, key, on):
    with self._cfg_lock:
        if not lf.set_on(self.cfg, key, bool(on)):
            return {"ok": False, "error": "没有这个实验功能（启动器版本太旧？）"}
        cm.save_config(self.cfg)
    try:
        self._activity.add("实验室", f"{'打开' if on else '关闭'}「{key}」")
    except Exception:
        pass
    extra = None
    fn = ON_CHANGE.get(key)
    if fn:
        try:
            extra = fn(self, bool(on))
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}", "features": _features(self)}
    features = _features(self)
    self._emit("labs", "update", features=features)
    return {"ok": True, "features": features, **(extra or {})}


def _api_labs_action(self, key, action):
    fn = (ACTIONS.get(key) or {}).get(action)
    if fn is None:
        return {"ok": False, "error": "没有这个操作"}
    try:
        return fn(self)
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


# 挂到 LauncherApi 上的方法：前端的 window.pywebview.api.<名字> → 这里的函数（launcher_api/__init__.py 统一挂）
API = {
    "labs_list": _api_labs_list,
    "labs_set": _api_labs_set,
    "labs_action": _api_labs_action,
}
