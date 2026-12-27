# -*- coding: utf-8 -*-
"""
打开 WebUI / ComfyUI / LoRA 训练器页面用哪个浏览器。

以前一律 webbrowser.open = 系统默认浏览器。默认浏览器是老旧浏览器、或者想让出图页面
单独待在一个窗口里的人没得选。现在设置里有三种（配置键 page_browser）：
  system    系统默认浏览器（原来的行为）
  custom    指定的浏览器（page_browser_path = 它的 exe）。启动器打开的所有网页都用它
  embedded  启动器内置浏览器：WebUI / ComfyUI / 训练器这类本机页面开在启动器自己的窗口里，
            别的网页（教程、模型主页……）还是系统默认浏览器

选了 custom / embedded 时由启动器统一负责打开页面（takes_over）：WebUI / ComfyUI 自己
的「启动后打开浏览器」会被关掉（见 child_env 和 config_manager 里的启动参数），否则它们
还是会用系统默认浏览器开一个。指定的浏览器不见了、内置浏览器用不了时退回 system。
"""
import ipaddress
import os
import subprocess
import threading
import webbrowser
from urllib.parse import urlparse

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROFILE_DIR = os.path.join(APP_DIR, "launcher_data", "browser_pages")
TITLE_PREFIX = "WWY 内置浏览器 · "
MODES = ("system", "custom", "embedded")

# 注册表里的名字 → 显示名。没列出的浏览器照样会被找到，名字用注册表里写的
_NICE = {
    "msedge": "Microsoft Edge", "chrome": "Google Chrome", "firefox": "Firefox", "brave": "Brave",
    "vivaldi": "Vivaldi", "opera": "Opera", "360se": "360 安全浏览器", "360chrome": "360 极速浏览器",
    "qqbrowser": "QQ 浏览器", "sogouexplorer": "搜狗浏览器", "zen": "Zen", "thorium": "Thorium",
    "chromium": "Chromium", "librewolf": "LibreWolf", "arc": "Arc",
}
# 没写进注册表的便携 / 用户级安装，按常见位置再找一遍：(显示名, 环境变量, 相对路径)
_KNOWN_PATHS = [
    ("Microsoft Edge", "ProgramFiles(x86)", r"Microsoft\Edge\Application\msedge.exe"),
    ("Microsoft Edge", "ProgramFiles", r"Microsoft\Edge\Application\msedge.exe"),
    ("Google Chrome", "ProgramFiles", r"Google\Chrome\Application\chrome.exe"),
    ("Google Chrome", "ProgramFiles(x86)", r"Google\Chrome\Application\chrome.exe"),
    ("Google Chrome", "LOCALAPPDATA", r"Google\Chrome\Application\chrome.exe"),
    ("Firefox", "ProgramFiles", r"Mozilla Firefox\firefox.exe"),
    ("Firefox", "ProgramFiles(x86)", r"Mozilla Firefox\firefox.exe"),
    ("Brave", "ProgramFiles", r"BraveSoftware\Brave-Browser\Application\brave.exe"),
    ("Brave", "LOCALAPPDATA", r"BraveSoftware\Brave-Browser\Application\brave.exe"),
    ("Vivaldi", "LOCALAPPDATA", r"Vivaldi\Application\vivaldi.exe"),
]

_lock = threading.Lock()
_open_lock = threading.Lock()     # 内置窗口一个一个建：建窗口那一下要临时改全局的 WebView2 环境变量，两个实例同时就绪会互相踩
_detected = None
_pages = {}             # "主机:端口" → embedded_browser.Session
_hooked_main = False


# ------------------------------------------------------------
# 本机装了哪些浏览器
# ------------------------------------------------------------

def _exe_from_command(cmd):
    """注册表 shell\\open\\command 的值 → exe 路径：'"C:\\x\\chrome.exe" --flag' / 'C:\\x\\firefox.exe -osint'"""
    cmd = os.path.expandvars((cmd or "").strip())
    if cmd.startswith('"'):
        return cmd[1:].split('"', 1)[0]
    low = cmd.lower()
    i = low.find(".exe")
    return cmd[:i + 4] if i >= 0 else cmd


def _registry_browsers():
    """「默认应用」里能选的浏览器都登记在 Clients\\StartMenuInternet 下（每个用户 / 全机各一份）"""
    if os.name != "nt":
        return []
    import winreg
    out = []
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                root = winreg.OpenKey(hive, r"SOFTWARE\Clients\StartMenuInternet", 0, winreg.KEY_READ | view)
            except OSError:
                continue
            with root:
                i = 0
                while True:
                    try:
                        sub = winreg.EnumKey(root, i)
                    except OSError:
                        break
                    i += 1
                    try:
                        with winreg.OpenKey(root, sub + r"\shell\open\command") as k:
                            exe = _exe_from_command(winreg.QueryValue(k, None))
                        try:
                            with winreg.OpenKey(root, sub) as k:
                                name = (winreg.QueryValue(k, None) or "").strip()
                        except OSError:
                            name = ""
                        out.append((name or sub, exe))
                    except OSError:
                        continue
    return out


def _nice_name(name, exe):
    stem = os.path.splitext(os.path.basename(exe))[0].lower()
    return _NICE.get(stem) or name or stem


def detect(refresh=False):
    """[{"name","path"}]，按名字排好、同一个 exe 只出现一次。结果缓存（装浏览器是很少见的事）。"""
    global _detected
    with _lock:
        if _detected is not None and not refresh:
            return list(_detected)
    found, seen = [], set()

    def add(name, exe):
        exe = os.path.normpath(exe or "")
        key = os.path.normcase(exe)
        # iexplore 已经被系统换成 Edge 的壳，打开只会弹「改用 Edge」；不列出来
        if not exe or key in seen or not os.path.isfile(exe) or os.path.basename(key) == "iexplore.exe":
            return
        seen.add(key)
        found.append({"name": _nice_name(name, exe), "path": exe})

    try:
        for name, exe in _registry_browsers():
            add(name, exe)
    except Exception:       # 注册表读不了不该让设置页打不开，后面还有常见位置兜底
        pass
    for name, env, rel in _KNOWN_PATHS:
        base = os.environ.get(env)
        if base:
            add(name, os.path.join(base, rel))
    found.sort(key=lambda b: b["name"].lower())
    with _lock:
        _detected = found
    return list(found)


# ------------------------------------------------------------
# 现在该用哪种
# ------------------------------------------------------------

def custom_path(cfg):
    return os.path.expandvars((cfg.get("page_browser_path") or "").strip().strip('"'))


def embedded_available():
    if os.name != "nt":
        return False
    try:
        import embedded_browser as eb
        return eb.available()
    except Exception:
        return False


def effective_mode(cfg):
    """配置里选的那种现在用不了（浏览器被卸了 / 内置浏览器打不上补丁）就退回 system。"""
    mode = cfg.get("page_browser") or "system"
    if mode == "custom" and os.path.isfile(custom_path(cfg)):
        return "custom"
    if mode == "embedded" and embedded_available():
        return "embedded"
    return "system"


def takes_over(cfg):
    """启动器是否统一负责打开实例页面（是的话 WebUI / ComfyUI 自己的自动打开要关掉）"""
    return effective_mode(cfg) != "system"


def child_env(cfg):
    """起 WebUI / ComfyUI 时要多带的环境变量。

    SD_WEBUI_RESTARTING=1：Forge / A1111 的 webui.py 看到它就不执行「启动时打开浏览器」
    （WebUI 设置里那一项默认是开的，不带参数也会开），别的地方不读这个变量。
    BROWSER：Python 的 webbrowser 模块优先用它，插件里自己开网页的也会跟着用指定的浏览器。
    写成 "路径" %s & 这种带 & 的命令行：只写路径的话 webbrowser 会一直等到浏览器关掉才返回，插件就卡死了。"""
    mode = effective_mode(cfg)
    if mode == "system":
        # 用户关掉了「启动成功后自动在浏览器打开」：WebUI 自己那份默认开着，不压住的话照样弹
        quiet = not cfg.get("auto_open_browser_on_ready", True) and not cfg.get("autolaunch")
        return {"SD_WEBUI_RESTARTING": "1"} if quiet else {}
    env = {"SD_WEBUI_RESTARTING": "1"}
    if mode == "custom":
        env["BROWSER"] = f'"{custom_path(cfg)}" %s &'
    return env


def is_instance_page(url):
    """是不是本机 / 局域网里的页面（WebUI、ComfyUI、训练器、云端实例转发到本机的端口）"""
    try:
        u = urlparse(url)
        host = (u.hostname or "").lower()
    except ValueError:
        return False
    if u.scheme not in ("http", "https") or not host:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local


def describe(cfg):
    want, mode = cfg.get("page_browser") or "system", effective_mode(cfg)
    if mode == "custom":
        return "启动器打开的网页都用：" + custom_path(cfg)
    if mode == "embedded":
        return "WebUI / ComfyUI / 训练器页面开在启动器自己的窗口里，其它网页用系统默认浏览器"
    if want == "custom":
        return ("还没选浏览器，现在用的是系统默认浏览器" if not custom_path(cfg)
                else "找不到指定的浏览器（可能被卸载或挪了位置），现在用的是系统默认浏览器")
    if want == "embedded":
        return "这台电脑开不了内置浏览器，现在用的是系统默认浏览器"
    return "用系统默认浏览器"


# ------------------------------------------------------------
# 打开
# ------------------------------------------------------------

def hide(text, url):
    """写日志用：网址的参数里可能带着访问令牌（云端的 Jupyter 等），只留到路径"""
    from urllib.parse import urlsplit
    try:
        p = urlsplit(url)
        short = f"{p.scheme}://{p.hostname or ''}{f':{p.port}' if p.port else ''}{p.path}"
    except ValueError:
        short = "（网址）"
    return str(text).replace(url, short)


def _open_system(url):
    """webbrowser.open 找不到能用的浏览器时是返回 False，不抛异常——两种都算没打开"""
    try:
        ok = bool(webbrowser.open(url))
    except Exception as e:
        print(hide(f"[浏览器] 用系统默认浏览器打开 {url} 失败: {type(e).__name__}: {e}", url), flush=True)
        return False
    if not ok:
        print(hide(f"[浏览器] 系统里没有能打开 {url} 的默认浏览器", url), flush=True)
    return ok


def _open_custom(path, url):
    flags = 0x00000008 if os.name == "nt" else 0     # DETACHED_PROCESS：浏览器不跟着启动器的作业对象一起被结束
    subprocess.Popen([path, url], close_fds=True, creationflags=flags,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _page_key(url):
    u = urlparse(url)
    return f"{u.hostname}:{u.port or (443 if u.scheme == 'https' else 80)}"


def _close_pages():
    with _lock:
        sessions = list(_pages.values())
        _pages.clear()
    for s in sessions:
        win = s.window
        if win is not None:
            try:
                win.destroy()
            except Exception as e:
                print(f"[浏览器] 关闭内置浏览器窗口失败: {type(e).__name__}: {e}", flush=True)


def _open_embedded(api, url):
    """同一个地址（主机:端口）只开一个窗口：已经开着就调到前面，不重新加载——
    ComfyUI 画布上没保存的改动、WebUI 填了一半的参数都还在。"""
    with _open_lock:
        _open_embedded_locked(api, url)


def _open_embedded_locked(api, url):
    global _hooked_main
    import embedded_browser as eb
    key = _page_key(url)
    with _lock:
        session = _pages.get(key)
        win = session.window if session else None
    if win is not None:
        try:
            win.restore()
            win.show()
            return
        except Exception:
            # 窗口对象还在但已经用不了（正在关），当成没开，下面重开一个
            with _lock:
                _pages.pop(key, None)
    # on_download=None：下载（保存图片、导出工作流）交给浏览器内核自己处理，存到系统的「下载」文件夹
    session = eb.Session(TITLE_PREFIX + key, PROFILE_DIR, None)
    session.external_links = True     # 页面里「在新标签页打开」的链接交给系统浏览器，不顶掉当前页面

    def closed():
        with _lock:
            if _pages.get(key) is session:
                _pages.pop(key, None)

    eb.open_window(session, url, proxy="", width=1440, height=900, on_closed=closed)
    with _lock:
        _pages[key] = session
        hook = not _hooked_main and getattr(api, "_window", None) is not None
        if hook:
            _hooked_main = True
    if hook:
        # 主窗口关了这些窗口也跟着关：否则启动器退出后还剩浏览器窗口，进程结束不了
        api._window.events.closed += _close_pages


def open_page(api, url):
    """按设置打开一个网址。返回实际用的方式（"system" / "custom" / "embedded"），哪种都没打开返回 ""。"""
    cfg = api.cfg
    mode = effective_mode(cfg)
    if mode == "custom":
        try:
            _open_custom(custom_path(cfg), url)
            return "custom"
        except OSError as e:
            print(hide(f"[浏览器] 用指定的浏览器打开失败（{e}），改用系统默认浏览器", url), flush=True)
    elif mode == "embedded" and is_instance_page(url):
        try:
            _open_embedded(api, url)
            return "embedded"
        except Exception as e:
            print(hide(f"[浏览器] 内置浏览器打开失败（{type(e).__name__}: {e}），改用系统默认浏览器", url), flush=True)
    return "system" if _open_system(url) else ""
