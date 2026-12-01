# -*- coding: utf-8 -*-
"""
性能监控（侧栏 sparkline：GPU 温度 / 占用、显存、系统内存）。
"""
import os
import shutil
import subprocess
import threading
import time

from process_manager import _NO_WINDOW


PERF_INTERVAL = 1.0      # 采样间隔（秒）
PERF_HISTORY = 60        # 后端保留的历史条数：页面刷新/切主题后前端能一次补齐曲线
_NVSMI_FIELDS = "temperature.gpu,temperature.memory,utilization.gpu,memory.used,memory.total"
_MEMSTAT_CLS = None


def _find_nvidia_smi():
    """定位 nvidia-smi：找法同 deploy_preflight.detect_nvidia()"""
    p = shutil.which("nvidia-smi")
    if p:
        return p
    cands = [r"C:\Windows\System32\nvidia-smi.exe"]
    sysroot = os.environ.get("SystemRoot")
    if sysroot:
        cands.insert(0, os.path.join(sysroot, "System32", "nvidia-smi.exe"))
    for c in cands:
        if os.path.isfile(c):
            return c
    return None


def _nvsmi_num(s):
    """nvidia-smi 的数值字段；[N/A]、[Not Supported] 这类一律返回 None"""
    s = (s or "").strip().strip("[]").strip()
    try:
        return round(float(s), 1)
    except ValueError:
        return None


def _query_gpu(exe):
    """查一次第一块 NVIDIA 显卡；失败返回 None"""
    r = subprocess.run(
        [exe, "--query-gpu=" + _NVSMI_FIELDS, "--format=csv,noheader,nounits"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=4, creationflags=_NO_WINDOW)
    if r.returncode != 0:
        return None
    for line in (r.stdout or "").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 5:
            continue
        v = [_nvsmi_num(p) for p in parts[:5]]
        return {"gpu_temp": v[0], "mem_temp": v[1], "gpu_util": v[2],
                "vram_used": v[3], "vram_total": v[4]}
    return None


def _query_ram():
    """系统内存 (已用 MiB, 总量 MiB)；拿不到返回 (None, None)"""
    global _MEMSTAT_CLS
    if os.name == "nt":
        import ctypes
        if _MEMSTAT_CLS is None:
            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]
            _MEMSTAT_CLS = _MEMORYSTATUSEX
        st = _MEMSTAT_CLS()
        st.dwLength = ctypes.sizeof(st)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
            return None, None
        total = st.ullTotalPhys / 1048576.0
        return round(total - st.ullAvailPhys / 1048576.0, 1), round(total, 1)
    # 非 Windows（开发调试用）：读 /proc/meminfo
    try:
        info = {}
        with open("/proc/meminfo", "r") as f:
            for line in f:
                k, _, rest = line.partition(":")
                info[k] = float(rest.split()[0]) / 1024.0
        total = info["MemTotal"]
        return round(total - info.get("MemAvailable", info.get("MemFree", 0)), 1), round(total, 1)
    except (OSError, KeyError, ValueError, IndexError):
        return None, None


def _perf_loop(self):
    """采样线程：约 1 秒一次，存历史并推给前端。任何异常都只跳过本轮，线程不会死"""
    exe = _find_nvidia_smi()
    next_find = time.monotonic() + 60
    gpu_fails = 0
    gpu_retry_at = 0.0
    while not self._perf_stop.is_set():
        t0 = time.monotonic()
        try:
            # 没找到 nvidia-smi 时每分钟再找一次（装完驱动不用重启启动器）
            if exe is None and t0 >= next_find:
                exe = _find_nvidia_smi()
                next_find = t0 + 60
            gpu = None
            if exe and t0 >= gpu_retry_at:
                try:
                    gpu = _query_gpu(exe)
                except (OSError, subprocess.SubprocessError, ValueError):
                    gpu = None
                if gpu is None:
                    # 连续失败就退避，别每秒都去拉一个必然失败的进程
                    gpu_fails += 1
                    if gpu_fails >= 3:
                        gpu_retry_at = t0 + 15
                else:
                    gpu_fails = 0
            try:
                ram_used, ram_total = _query_ram()
            except Exception:
                ram_used = ram_total = None
            g = gpu or {}
            sample = {
                "ts": time.time(), "gpu": bool(gpu),
                "gpu_temp": g.get("gpu_temp"), "mem_temp": g.get("mem_temp"),
                "gpu_util": g.get("gpu_util"),
                "vram_used": g.get("vram_used"), "vram_total": g.get("vram_total"),
                "ram_used": ram_used, "ram_total": ram_total,
            }
            with self._perf_lock:
                self._perf_hist.append(sample)
            # 发送队列积压时（渲染侧忙）直接丢掉这一帧，不和部署日志抢道，
            # 也绝不因 put 阻塞采样线程；窗口未注入时 _emit 自己会直接返回
            if self._emit_q.qsize() < 50:
                self._emit("perf", "sample", sample=sample)
        except Exception:
            pass
        self._perf_stop.wait(max(0.2, PERF_INTERVAL - (time.monotonic() - t0)))


def _api_perf_start(self):
    """前端就绪后调用：启动采样线程（幂等），并返回已有的历史采样"""
    with self._perf_lock:
        if self._perf_thread is None or not self._perf_thread.is_alive():
            self._perf_stop.clear()
            self._perf_thread = threading.Thread(target=self._perf_loop, daemon=True,
                                                 name="perf-sampler")
            self._perf_thread.start()
        hist = list(self._perf_hist)
    return {"ok": True, "interval": PERF_INTERVAL, "history": hist}


# 挂到 LauncherApi 上的方法：前端的 window.pywebview.api.<名字> → 这里的函数（launcher_api/__init__.py 统一挂）
API = {
    "perf_start": _api_perf_start,
    "_perf_loop": _perf_loop,
}
