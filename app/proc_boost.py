"""让实例进程按「前台程序」的待遇跑。

启动器起的 ComfyUI / WebUI 没有自己的窗口。Windows 11 会把没有窗口的进程当成后台程序：
大小核 CPU（Intel 12 代以后）上优先排到小核，省电策略下还会降频（EcoQoS）。
同一套环境，双击 bat（有黑窗口、在前台）出图就比从启动器启动快。

这里做两件事，都只影响实例进程自己：
  · 明确告诉系统「这个进程不要省电降速」（关掉 EXECUTION_SPEED 节流，也就是固定按高性能调度）
  · 进程优先级如果被继承成了「低 / 低于正常」，调回「正常」（不会往上调，免得出图时电脑卡）
只在 Windows 上有效；系统不支持（Win10 1709 以前）或者没权限时什么都不做。
"""
import ctypes
import os
from ctypes import wintypes

_PROCESS_SET_INFORMATION = 0x0200
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_POWER_THROTTLING = 4            # PROCESS_INFORMATION_CLASS.ProcessPowerThrottling
_EXECUTION_SPEED = 0x1
_IDLE, _BELOW_NORMAL, _NORMAL = 0x40, 0x4000, 0x20


class _Throttle(ctypes.Structure):
    _fields_ = [("Version", wintypes.ULONG), ("ControlMask", wintypes.ULONG), ("StateMask", wintypes.ULONG)]


def _k32():
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = wintypes.HANDLE
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.SetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k.GetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k.GetPriorityClass.argtypes = [wintypes.HANDLE]
    k.GetPriorityClass.restype = wintypes.DWORD
    k.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    return k


def boost_handle(handle):
    """handle 要有 PROCESS_SET_INFORMATION 权限（subprocess.Popen 的 _handle 就有）。成功返回 True"""
    if os.name != "nt" or not handle:
        return False
    try:
        k = _k32()
        st = _Throttle(1, _EXECUTION_SPEED, 0)     # 管 EXECUTION_SPEED 这一项，状态 = 不节流
        ok = bool(k.SetProcessInformation(wintypes.HANDLE(int(handle)), _PROCESS_POWER_THROTTLING,
                                          ctypes.byref(st), ctypes.sizeof(st)))
        if k.GetPriorityClass(wintypes.HANDLE(int(handle))) in (_IDLE, _BELOW_NORMAL):
            k.SetPriorityClass(wintypes.HANDLE(int(handle)), _NORMAL)
        return ok
    except Exception:
        return False


def boost_pid(pid):
    """按进程号处理（WebUI 是 webui.bat → python，真正出图的 python 要等端口起来才知道是谁）"""
    if os.name != "nt" or not pid:
        return False
    try:
        k = _k32()
        h = k.OpenProcess(_PROCESS_SET_INFORMATION | _PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return False
        try:
            return boost_handle(h)
        finally:
            k.CloseHandle(h)
    except Exception:
        return False


def state(pid):
    """读回来：(系统有没有被告知要管这一项, 是不是在节流)。读不到返回 None（测试和诊断用）"""
    if os.name != "nt" or not pid:
        return None
    try:
        k = _k32()
        h = k.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h:
            return None
        try:
            st = _Throttle(1, 0, 0)
            if not k.GetProcessInformation(h, _PROCESS_POWER_THROTTLING, ctypes.byref(st), ctypes.sizeof(st)):
                return None
            return bool(st.ControlMask & _EXECUTION_SPEED), bool(st.StateMask & _EXECUTION_SPEED)
        finally:
            k.CloseHandle(h)
    except Exception:
        return None
