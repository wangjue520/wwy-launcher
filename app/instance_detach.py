# -*- coding: utf-8 -*-
"""
让实例（WebUI / ComfyUI）在启动器重启后还能接回来：更新启动器不用先停实例。

以前实例的输出走管道，启动器一退，管道另一头没人读，实例一打印就报错，所以重启前必须先停。
现在分三件事：
  1. 输出写进日志文件（launcher_data/run_logs/），启动器像 tail 一样跟着读（TailReader）。
     启动器退了，实例照常往文件里写，不受影响；
  2. 正在跑的实例记在 launcher_data/running_instances.json 里（进程号、进程创建时间、日志文件、
     端口、地址）；
  3. 启动器起来时看这份记录：进程还在、创建时间对得上（防进程号被别的程序重用），就接管回来
     （AdoptedProc），继续读日志、能正常停止。

这里只放和进程 / 文件打交道的小工具，接管的流程在 process_manager.InstanceRunner 里。
"""
import json
import os
import threading
import time

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_DIR = os.path.join(APP_DIR, "launcher_data", "run_logs")
STATE_FILE = os.path.join(APP_DIR, "launcher_data", "running_instances.json")
_state_lock = threading.Lock()

_WIN = os.name == "nt"
if _WIN:
    import ctypes
    from ctypes import wintypes
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _k32.WaitForSingleObject.restype = wintypes.DWORD
    _k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    _SYNCHRONIZE = 0x00100000
    _QUERY_LIMITED = 0x1000
    _WAIT_TIMEOUT = 0x102
    _INFINITE = 0xFFFFFFFF


def _open(pid):
    return _k32.OpenProcess(_SYNCHRONIZE | _QUERY_LIMITED, False, int(pid)) if _WIN else None


def _ctime_of_handle(h):
    c, e, k, u = (wintypes.FILETIME() for _ in range(4))
    if not _k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)):
        return 0
    return (c.dwHighDateTime << 32) | c.dwLowDateTime


def process_ctime(pid):
    """进程的创建时间（一个整数，只用来比对是不是同一个进程）；进程不在返回 0"""
    if not pid:
        return 0
    if not _WIN:
        try:
            return int(os.stat(f"/proc/{int(pid)}").st_ctime * 1000)
        except OSError:
            return 0
    h = _open(pid)
    if not h:
        return 0
    try:
        if _k32.WaitForSingleObject(h, 0) != _WAIT_TIMEOUT:     # 已经退出了
            return 0
        return _ctime_of_handle(h)
    finally:
        _k32.CloseHandle(h)


class AdoptedProc:
    """接管回来的进程：不是我们这一次启动的，没有 Popen 对象，按进程号盯着它。
    只实现 InstanceRunner 用到的那几样：pid / poll / wait / kill / stdout。"""

    def __init__(self, pid):
        self.pid = int(pid)
        self.stdout = None
        self.returncode = None
        self._h = _open(self.pid)
        if _WIN and not self._h:
            self.returncode = -1

    def poll(self):
        if self.returncode is not None:
            return self.returncode
        if not _WIN:
            try:
                os.kill(self.pid, 0)
                return None
            except OSError:
                self.returncode = -1
                return self.returncode
        if _k32.WaitForSingleObject(self._h, 0) == _WAIT_TIMEOUT:
            return None
        code = wintypes.DWORD()
        ok = _k32.GetExitCodeProcess(self._h, ctypes.byref(code))
        self.returncode = int(code.value) if ok else -1
        if self.returncode > 0x7FFFFFFF:        # 和 Popen 一样按有符号数给
            self.returncode -= 0x100000000
        _k32.CloseHandle(self._h)
        self._h = None
        return self.returncode

    def wait(self, timeout=None):
        end = None if timeout is None else time.monotonic() + timeout
        while self.poll() is None:
            if end is not None and time.monotonic() >= end:
                raise TimeoutError(f"进程 {self.pid} 还没退出")
            if _WIN and self._h:
                _k32.WaitForSingleObject(self._h, 200)
            else:
                time.sleep(0.2)
        return self.returncode

    def kill(self):
        if self.poll() is None and not _WIN:
            try:
                os.kill(self.pid, 9)
            except OSError:
                pass
        # Windows 上进程树由 process_manager.kill_process_tree（taskkill /T）结束，这里不用再动


class TailReader:
    """像管道的 stdout 一样用：read1(n) 返回新写进日志文件的内容；进程退了、文件也读到头了返回 b""。"""

    def __init__(self, path, alive, start=0, poll=0.1, hold=None, skip_partial_line=False):
        self._f = open(path, "rb")
        if start:
            self._f.seek(start)
            if skip_partial_line:           # 从文件中间开始读：把切了一半的那一行跳过去
                head = self._f.read(4096)
                cut = head.find(b"\n")
                self._f.seek(start + (cut + 1 if cut >= 0 else 0))
        self._alive = alive
        self._poll = poll
        self._hold = hold           # threading.Event：没 set 之前先不读（等界面起来再回放日志）

    def read1(self, n=4096):
        if self._hold is not None:
            self._hold.wait(15)
            self._hold = None
        while True:
            data = self._f.read(n)
            if data:
                return data
            if not self._alive():
                data = self._f.read(n)      # 退出前最后写的那一点
                if not data:
                    self.close()
                return data
            time.sleep(self._poll)

    def close(self):
        try:
            self._f.close()
        except OSError:
            pass


def new_log_path(iid):
    """这一次启动用的日志文件。每次启动一个新文件：上一轮的进程万一还占着旧文件，也不会互相写花。"""
    os.makedirs(LOG_DIR, exist_ok=True)
    cleanup_logs()
    return os.path.join(LOG_DIR, f"{iid}-{time.strftime('%Y%m%d-%H%M%S')}.log")


def cleanup_logs(keep=()):
    """删掉不再用的旧日志（记录里登记着的、keep 里的留着；还被占着的删不掉就算了）"""
    try:
        names = os.listdir(LOG_DIR)
    except OSError:
        return
    used = {os.path.normcase(os.path.abspath(p)) for p in keep}
    used |= {os.path.normcase(os.path.abspath(e.get("log") or "")) for e in load().values()}
    for name in names:
        p = os.path.join(LOG_DIR, name)
        if name.endswith(".log") and os.path.normcase(os.path.abspath(p)) not in used:
            try:
                os.remove(p)
            except OSError:
                pass


def load():
    """{实例 id: 记录}。读不了就当没有。"""
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        items = data.get("instances") if isinstance(data, dict) else None
        return {k: v for k, v in (items or {}).items() if isinstance(v, dict)}
    except (OSError, ValueError):
        return {}


def _save(items):
    import atomic_io
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    atomic_io.atomic_write_json(STATE_FILE, {"version": 1, "instances": items})


def remember(iid, entry):
    with _state_lock:
        items = load()
        items[iid] = entry
        try:
            _save(items)
        except OSError:
            pass


def forget(iid, pid=None):
    """把这个实例的记录去掉。给了 pid 就只在记录里还是这个进程时才去掉（别把新一轮启动的记录删了）。"""
    with _state_lock:
        items = load()
        e = items.get(iid)
        if e is None or (pid is not None and int(e.get("pid") or 0) != int(pid)):
            return
        del items[iid]
        try:
            _save(items)
        except OSError:
            pass


def alive_entries():
    """记录里进程还在、而且确实是当初那个进程的；顺手把已经不在的从记录里清掉。"""
    with _state_lock:
        items = load()
        ok = {}
        for iid, e in items.items():
            pid, ctime = int(e.get("pid") or 0), int(e.get("ctime") or 0)
            if pid and ctime and process_ctime(pid) == ctime and os.path.isfile(e.get("log") or ""):
                ok[iid] = e
        if len(ok) != len(items):
            try:
                _save(ok)
            except OSError:
                pass
        return ok
