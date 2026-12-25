# -*- coding: utf-8 -*-
"""
藏掉窗口顶上那条系统标题栏，最小化 / 最大化 / 关闭放进页面右上角（web/js/winframe.js）。

做法和 Chrome、VS Code 一样：窗口样式不动（还是普通窗口），只在 WM_NCCALCSIZE 里把标题栏那一条
还给客户区。阴影、圆角、贴边分屏、Win + 方向键、任务栏预览、最大化不压任务栏都还是系统自己的，
不用 pywebview 的 frameless（那个会把这些全丢掉，拖动也要靠 JS 一帧一帧挪）。

  拖动 / 双击最大化 / 右键系统菜单：页面里 app-region: drag 的区域，WebView2 当成标题栏处理
  （要 IsNonClientRegionSupportEnabled）。没生效的电脑上按下事件会落到页面里，页面再调 win_drag 交给系统拖
  左、右、下三条边的缩放：系统自己的边框还在；上边被网页盖住了，由网页转交（win_drag("top")）

页面迟迟没说「按钮画好了」（白屏、脚本出错）时把标题栏还回来，不会出现关不掉的窗口。
配置项 hide_titlebar，启动器设置里能关；切换立即生效。
"""
import ctypes
import os
import threading

WM_NCCALCSIZE = 0x0083
WM_WINDOWPOSCHANGING = 0x0046
WM_WINDOWPOSCHANGED = 0x0047
WM_NCDESTROY = 0x0082
WM_NCLBUTTONDOWN = 0x00A1
WM_SYSCOMMAND = 0x0112
WM_DRAG = 0x8000 + 0x57          # 自定义：在窗口自己的线程里开始拖动 / 缩放
SC = {"minimize": 0xF020, "maximize": 0xF030, "restore": 0xF120, "close": 0xF060}
HT = {"caption": 2, "top": 12, "topleft": 13, "topright": 14}
READY_TIMEOUT = 25               # 秒：页面多久没报到就把标题栏还回来

_ID = 0x5757


class WINDOWPOS(ctypes.Structure):
    _fields_ = [("hwnd", ctypes.c_void_p), ("after", ctypes.c_void_p), ("x", ctypes.c_int), ("y", ctypes.c_int),
                ("cx", ctypes.c_int), ("cy", ctypes.c_int), ("flags", ctypes.c_uint)]


def top_inset(zoomed, border):
    """客户区顶边离窗口顶边多远：平时贴着；最大化时窗口四边会伸出屏幕一个边框的宽度，要让开"""
    return border if zoomed else 0


class WindowFrame:
    def __init__(self, enabled=True):
        self.enabled = bool(enabled)
        self.hwnd = 0
        self.ready = False
        self.native_drag = False      # 网页的 app-region: drag 能不能用
        self._proc = None             # ctypes 回调要留住引用，被回收掉窗口会崩
        self._timer = None
        self._shape = 0               # 上次看到的窗口状态：0 普通 / 1 最大化 / 2 最小化
        self._restoring = False

    # ---------------------------------------------------------------- 接到窗口上

    def bind(self, window):
        """create_window 之后、webview.start 之前调。任何一步不行都只是保留原来的标题栏。"""
        if os.name != "nt":
            return

        def on_initialized(renderer):
            if renderer == "edgechromium":
                self._patch_webview()

        def on_before_show():
            try:
                if self.native_drag or self._chromium(window):
                    self._attach(int(window.native.Handle.ToInt64()))
            except Exception as e:
                print(f"[窗口] 标题栏保持系统样式：{type(e).__name__}: {e}", flush=True)

        window.events.initialized += on_initialized
        window.events.before_show += on_before_show

    @staticmethod
    def _chromium(window):
        return "EdgeChrome" in type(getattr(window.native, "browser", None)).__name__

    def _patch_webview(self):
        """让 WebView2 认 app-region: drag。要在页面开始加载之前打开，pywebview 没留口子，包一层它的就绪回调。"""
        from webview.platforms import edgechromium as ec
        orig = ec.EdgeChrome.on_webview_ready
        if getattr(orig, "_wwy", False):
            return
        frame = self

        def on_webview_ready(chrome, sender, args):
            try:
                if args.IsSuccess:
                    sender.CoreWebView2.Settings.IsNonClientRegionSupportEnabled = True
                    frame.native_drag = True
            except Exception as e:      # 旧版 WebView2 运行时没有这个开关
                print(f"[窗口] WebView2 不支持网页拖动区，改用鼠标消息拖动：{type(e).__name__}", flush=True)
            return orig(chrome, sender, args)

        on_webview_ready._wwy = True
        ec.EdgeChrome.on_webview_ready = on_webview_ready

    def _attach(self, hwnd):
        from ctypes import wintypes
        user32, comctl = ctypes.WinDLL("user32"), ctypes.WinDLL("comctl32")
        LRESULT = ctypes.c_ssize_t
        PROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
                                  ctypes.c_size_t, ctypes.c_size_t)
        comctl.SetWindowSubclass.argtypes = [wintypes.HWND, PROC, ctypes.c_size_t, ctypes.c_size_t]
        comctl.RemoveWindowSubclass.argtypes = [wintypes.HWND, PROC, ctypes.c_size_t]
        comctl.DefSubclassProc.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        comctl.DefSubclassProc.restype = LRESULT
        user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.IsZoomed.argtypes = user32.IsIconic.argtypes = [wintypes.HWND]
        user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND] + [ctypes.c_int] * 4 + [wintypes.UINT]
        user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
        self._user32, self._defproc = user32, comctl.DefSubclassProc

        def border():
            """缩放边框的厚度（物理像素，跟着窗口所在屏幕的缩放走）"""
            try:
                dpi = user32.GetDpiForWindow(hwnd)
                return user32.GetSystemMetricsForDpi(33, dpi) + user32.GetSystemMetricsForDpi(92, dpi)
            except Exception:
                return user32.GetSystemMetrics(33) + user32.GetSystemMetrics(92)

        def proc(h, msg, wp, lp, _uid, _ref):
            try:
                if msg == WM_NCCALCSIZE and wp and self.enabled:
                    rect = ctypes.cast(lp, ctypes.POINTER(wintypes.RECT))
                    top = rect[0].top
                    res = comctl.DefSubclassProc(h, msg, wp, lp)      # 左右下三边照系统的算
                    if not user32.IsIconic(h):
                        rect[0].top = top + top_inset(user32.IsZoomed(h), border())
                    return res
                # 从最大化 / 最小化还原时，WinForms 会按「客户区 + 标题栏」重设一次窗口大小，
                # 标题栏已经算进客户区了，每还原一次就高出一条：还原过程里的这次改大小不让它生效
                if msg == WM_WINDOWPOSCHANGING and self._restoring:
                    ctypes.cast(lp, ctypes.POINTER(WINDOWPOS))[0].flags |= 0x0001 | 0x0002
                if msg == WM_WINDOWPOSCHANGED and not self._restoring:
                    was, self._shape = self._shape, 2 if user32.IsIconic(h) else 1 if user32.IsZoomed(h) else 0
                    if was and not self._shape and self.enabled:
                        self._restoring = True
                        try:
                            return comctl.DefSubclassProc(h, msg, wp, lp)
                        finally:
                            self._restoring = False
                if msg == WM_DRAG:
                    if not self._pressed():      # 消息到的时候手已经松开了：不进拖动，免得窗口粘在鼠标上
                        return 0
                    pt = wintypes.POINT()
                    user32.GetCursorPos(ctypes.byref(pt))
                    user32.ReleaseCapture()
                    user32.SendMessageW(h, WM_NCLBUTTONDOWN, wp, ((pt.y & 0xFFFF) << 16) | (pt.x & 0xFFFF))
                    return 0
                if msg == WM_NCDESTROY:
                    self.hwnd = 0
                    comctl.RemoveWindowSubclass(h, self._proc, _ID)
            except Exception:
                pass
            return comctl.DefSubclassProc(h, msg, wp, lp)

        self._proc = PROC(proc)
        if not comctl.SetWindowSubclass(hwnd, self._proc, _ID, 0):
            raise OSError("SetWindowSubclass 失败")
        self.hwnd = hwnd
        self._refresh()
        if self.enabled:
            self._timer = threading.Timer(READY_TIMEOUT, self._check_ready)
            self._timer.daemon = True
            self._timer.start()

    def _pressed(self):
        """鼠标主键是不是还按着（左右键对调过的看右键）"""
        return bool(self._user32.GetAsyncKeyState(2 if self._user32.GetSystemMetrics(23) else 1) & 0x8000)

    def _refresh(self):
        """样式没变也让系统重算一遍边框"""
        if self.hwnd:
            self._user32.SetWindowPos(self.hwnd, None, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0004 | 0x0010 | 0x0020)

    def _check_ready(self):
        if not self.ready and self.enabled:
            print("[窗口] 页面一直没加载好，标题栏还回来", flush=True)
            self.enabled = False
            self._refresh()

    # ---------------------------------------------------------------- 给页面用的

    def state(self):
        on = bool(self.hwnd and self.enabled)
        return {"ok": True, "available": bool(self.hwnd), "on": on, "native_drag": self.native_drag,
                "zoomed": bool(self.hwnd and self._user32.IsZoomed(self.hwnd))}

    def page_ready(self):
        self.ready = True
        return self.state()

    def set_enabled(self, on):
        self.enabled, self.ready = bool(on), True
        self._refresh()
        return self.state()

    def command(self, name):
        """最小化 / 最大化切换 / 关闭：走系统命令，关闭时的「实例正在运行」确认照常弹"""
        if not self.hwnd:
            return {"ok": False, "error": "没有窗口"}
        if name == "toggle":
            name = "restore" if self._user32.IsZoomed(self.hwnd) else "maximize"
        if name not in SC:
            return {"ok": False, "error": "未知操作"}
        self._user32.PostMessageW(self.hwnd, WM_SYSCOMMAND, SC[name], 0)
        return {"ok": True}

    def drag(self, where="caption"):
        if self.hwnd and where in HT and not (where != "caption" and self._user32.IsZoomed(self.hwnd)):
            self._user32.PostMessageW(self.hwnd, WM_DRAG, HT[where], 0)
        return {"ok": True}
