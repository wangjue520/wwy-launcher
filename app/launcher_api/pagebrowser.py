# -*- coding: utf-8 -*-
"""
设置页「打开网页用的浏览器」：列出本机的浏览器、保存选择。真正开网页的逻辑在 browser_open。
"""
import os

import browser_open as bo
import config_manager as cm


def _state(self):
    cfg = self.cfg
    return {
        "ok": True,
        "mode": cfg.get("page_browser") or "system",
        "path": bo.custom_path(cfg),
        "effective": bo.effective_mode(cfg),
        "browsers": bo.detect(),
        "embedded_ok": bo.embedded_available(),
        "status": bo.describe(cfg),
    }


def _api_page_browser_get(self, refresh=False):
    if refresh:
        bo.detect(refresh=True)
    return _state(self)


def _api_page_browser_set(self, mode, path=""):
    """保存。已经在运行的 WebUI / ComfyUI 不受影响（它们自己的自动打开是启动时定的），下次启动按新设置来。"""
    mode = str(mode or "system")
    if mode not in bo.MODES:
        return {"ok": False, "error": f"不认识的选项「{mode}」"}
    path = os.path.expandvars(str(path or "").strip().strip('"'))
    if mode == "custom":
        if not path:
            return {"ok": False, "error": "请先选一个浏览器"}
        if not os.path.isfile(path):
            return {"ok": False, "error": f"找不到这个文件：{path}"}
        if not path.lower().endswith(".exe") and os.name == "nt":
            return {"ok": False, "error": "要选浏览器的 exe 文件（比如 chrome.exe、msedge.exe）"}
    if mode == "embedded" and not bo.embedded_available():
        return {"ok": False, "error": "这台电脑开不了内置浏览器（界面组件不支持），请选别的"}
    with self._cfg_lock:
        before = {k: self.cfg.get(k) for k in ("page_browser", "page_browser_path")}
        self.cfg["page_browser"] = mode
        if path:        # 换回别的选项时路径留着，下次选「指定浏览器」不用重找
            self.cfg["page_browser_path"] = path
        try:
            cm.save_config(self.cfg)
        except OSError as e:
            # 没存上就退回去：否则这次按新的来、重启后又变回旧的，界面和实际对不上
            for k, v in before.items():
                if v is None:
                    self.cfg.pop(k, None)
                else:
                    self.cfg[k] = v
            return {"ok": False, "error": f"设置没保存上：{e}"}
    return _state(self)


def _api_page_browser_pick(self):
    """弹文件选择框选浏览器的 exe"""
    r = self.choose_files(["浏览器程序 (*.exe)", "所有文件 (*.*)"], False)
    paths = (r or {}).get("paths") or []
    if not paths:
        return {"ok": True, "path": ""}
    return {"ok": True, "path": paths[0]}


API = {
    "page_browser_get": _api_page_browser_get,
    "page_browser_set": _api_page_browser_set,
    "page_browser_pick": _api_page_browser_pick,
}
