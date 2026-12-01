# -*- coding: utf-8 -*-
"""
启动器自更新（updater.py 干重活，这里只做线程调度和事件推送）。
"""
import os
import subprocess
import sys
import threading

import updater

from launcher_api.common import APP_DIR


def _api_launcher_check_update(self):
    """检查启动器有没有新版本（线程里跑，要访问 GitHub API）"""
    def work():
        try:
            result = updater.check_update(
                self.cfg, log_cb=lambda t: self._emit("launcher", "log", text=t))
            self._emit("launcher", "update_info", ok=True, **result)
        except Exception as e:
            self._emit("launcher", "update_info", ok=False, error=str(e))
    self._spawn(work, name="launcher-check-update")
    return {"ok": True}


def _api_launcher_update(self):
    """一键更新启动器本体。覆盖的是源码文件，当前进程不受影响，重启后生效。"""
    with self._update_lock:
        if self._update_running:
            return {"ok": False, "error": "更新正在进行中"}
        self._update_running = True

    def work():
        try:
            def progress(done, total):
                pct = int(done * 100 / total) if total else 0
                self._emit("launcher", "update_progress", pct=pct,
                           label=f"下载中 {done/1024/1024:.1f} / {total/1024/1024:.1f} MB"
                           if total else "下载中 ...")
            result = updater.perform_update(
                self.cfg,
                log_cb=lambda t: self._emit("launcher", "log", text=t),
                progress_cb=progress)
            self._emit("launcher", "update_done", ok=True,
                       version=result["version"], commit=result["commit"],
                       need_restart=True)
        except Exception as e:
            self._emit("launcher", "update_done", ok=False, error=str(e))
        finally:
            with self._update_lock:
                self._update_running = False
    self._spawn(work, name="launcher-update")
    return {"ok": True}


def _api_launcher_restart(self):
    """更新完成后重启启动器：拉起 启动WWY启动器.bat 再关掉当前窗口。"""
    # 提示里按实际在跑的实例类型说 ComfyUI / WebUI（label() 取自实例配置），
    # 纯 ComfyUI 用户不该看到一句 "WebUI 仍在运行"
    running_labels = sorted({r.label() for r in list(self._runners.values()) if r.running()})
    busy = running_labels + (["部署任务"] if self.deploy_running() else [])
    if busy:
        return {"ok": False, "error": "、".join(busy) + " 仍在运行，请先停止再重启启动器"}
    try:
        bat = os.path.join(APP_DIR, "启动WWY启动器.bat")
        if os.name == "nt" and os.path.exists(bat):
            os.startfile(bat)  # noqa: S606 - 拉起本启动器自己的 bat
        else:
            subprocess.Popen([sys.executable, os.path.join(APP_DIR, "app", "webview_main.py")],
                             cwd=APP_DIR)
    except Exception as e:
        return {"ok": False, "error": f"重启失败: {e}"}
    if self._window:
        # 延迟一点再销毁窗口，让本次 JS 调用的返回值先送回去
        threading.Timer(0.5, self._window.destroy).start()
    return {"ok": True}


# 挂到 LauncherApi 上的方法：前端的 window.pywebview.api.<名字> → 这里的函数（launcher_api/__init__.py 统一挂）
API = {
    "launcher_check_update": _api_launcher_check_update,
    "launcher_update": _api_launcher_update,
    "launcher_restart": _api_launcher_restart,
}
