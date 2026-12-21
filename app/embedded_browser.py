# -*- coding: utf-8 -*-
"""
内置浏览器窗口：在启动器里开一个能登录、能记住登录的网页窗口
（C 站用它下模型；设置里选了「启动器内置浏览器」时 WebUI / ComfyUI / 训练器页面也开在这里，见 browser_open）。

主窗口是「无痕」的（pywebview 默认，每次启动都是干净的），这里另开的窗口要三样不一样的东西：
  1. 自己的用户数据目录、不清 Cookie —— 登录一次，下次还在；
  2. 网页里点「新窗口打开」的链接留在这个窗口里（主窗口是交给系统浏览器）；
  3. 点下载时不弹「另存为」，而是把最终的下载地址交给启动器（见 launcher_api/browser.py），
     由启动器自己的下载器下到对应的模型文件夹里。登录、鉴权这一步是网页自己完成的，
     启动器拿到的是已经签好名的文件地址，不碰账号和 Cookie。

pywebview 这几样都是全局开关，没有按窗口区分的接口，所以这里给它的 WebView2 封装打了几个
按窗口分流的补丁（install）。补丁只对这里登记过的窗口生效，主窗口走原来的代码。
pywebview 内部结构变了导致补丁打不上时 available() 返回 False，调用方退回「用系统浏览器打开」。
"""
import os
import re
import threading

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_lock = threading.Lock()
_sessions = {}          # 窗口标题 → Session（窗口对象在界面线程里建好之前，只能靠标题认）
_installed = None       # None = 还没试过；True / False = 补丁打没打上
_install_error = ""
_ENV_ARGS = "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"


class Session:
    """一个内置浏览器窗口。on_download(info) 在后台线程里被调用，info 见 _on_download"""

    def __init__(self, title, profile_dir, on_download, track_re=None):
        self.title = title
        self.profile_dir = profile_dir
        self.on_download = on_download      # None = 下载交给浏览器内核自己处理（存到系统的「下载」文件夹）
        self.external_links = False         # True = 「在新窗口打开」的链接交给系统浏览器，不在本窗口里跳转
        self.track_re = re.compile(track_re) if track_re else None
        self.window = None
        self.last_tracked = ""      # 最近一次匹配 track_re 的跳转地址（下载是从哪个链接点出来的）
        self._handlers = []         # .NET 事件处理函数要留着引用，不然会被回收


def _session_of(window):
    return _sessions.get(getattr(window, "title", None))


def install():
    """给 pywebview 的 WebView2 封装打按窗口分流的补丁。只打一次；返回是否成功。"""
    global _installed, _install_error
    with _lock:
        if _installed is not None:
            return _installed
        try:
            from webview import _state
            from webview.platforms import edgechromium as ec
            cls = ec.EdgeChrome
            for name in ("__init__", "on_webview_ready", "on_new_window_request", "on_download_starting",
                         "clear_user_data"):
                if not callable(getattr(cls, name, None)):
                    raise RuntimeError(f"pywebview 的 EdgeChrome 没有 {name}")
            if "private_mode" not in _state:
                raise RuntimeError("pywebview 的 _state 里没有 private_mode")

            orig_init, orig_ready = cls.__init__, cls.on_webview_ready
            orig_new_window, orig_download = cls.on_new_window_request, cls.on_download_starting
            orig_clear = cls.clear_user_data

            def with_persistent(fn):
                """这个窗口不是无痕的：建控件、控件就绪这两步临时把全局的无痕开关关掉（都在界面线程，不会并发）"""
                prev = _state["private_mode"]
                _state["private_mode"] = False
                try:
                    return fn()
                finally:
                    _state["private_mode"] = prev

            def init(self, form, window, cache_dir):
                s = _session_of(window)
                if s is None:
                    return orig_init(self, form, window, cache_dir)
                os.makedirs(s.profile_dir, exist_ok=True)
                return with_persistent(lambda: orig_init(self, form, window, s.profile_dir))

            def on_webview_ready(self, sender, args):
                s = _session_of(self.pywebview_window)
                if s is None:
                    return orig_ready(self, sender, args)
                with_persistent(lambda: orig_ready(self, sender, args))
                if not args.IsSuccess or not s.track_re:
                    return

                def on_nav(_sender, a):
                    try:
                        uri = str(a.Uri)
                        if s.track_re.search(uri):
                            s.last_tracked = uri
                        elif getattr(a, "IsRedirected", None) is False:
                            # 用户去了别的页面（不是下载链接跳转出来的）：之前点的那次下载到此为止，
                            # 别让后面不相干的下载算到它头上
                            s.last_tracked = ""
                    except Exception:
                        pass
                s._handlers.append(on_nav)
                sender.CoreWebView2.NavigationStarting += on_nav

                def on_permission(_sender, a):
                    # 浏览器内核默认拦「同一个页面连着自动下载好几个文件」。这个窗口里的下载都交给启动器、
                    # 而且只认 C 站的模型链接，放行不会多出别的风险；不放行的话一页里点第二个文件可能没反应
                    try:
                        from Microsoft.Web.WebView2.Core import CoreWebView2PermissionKind, CoreWebView2PermissionState
                        if a.PermissionKind == CoreWebView2PermissionKind.MultipleAutomaticDownloads:
                            a.State = CoreWebView2PermissionState.Allow
                    except Exception:
                        pass
                s._handlers.append(on_permission)
                try:
                    sender.CoreWebView2.PermissionRequested += on_permission
                except Exception:
                    pass

            def on_new_window_request(self, sender, args):
                s = _session_of(self.pywebview_window)
                if s is None or s.external_links:
                    return orig_new_window(self, sender, args)
                args.set_Handled(True)
                self.load_url(str(args.get_Uri()))

            def on_download_starting(self, sender, args):
                s = _session_of(self.pywebview_window)
                if s is None:
                    return orig_download(self, sender, args)
                if s.on_download is None:
                    return          # 不取消也不接管：内核按普通浏览器的方式下载，带它自己的下载提示
                info = None
                try:
                    op = args.DownloadOperation
                    try:
                        size = int(op.TotalBytesToReceive or 0)
                    except Exception:           # 服务器没给大小
                        size = 0
                    info = {
                        "url": str(op.Uri),
                        "filename": os.path.basename(str(args.ResultFilePath or "")),
                        "size": size,
                        "from": s.last_tracked,
                        "page": str(self.url or ""),
                    }
                except Exception:
                    import traceback
                    traceback.print_exc()
                finally:
                    args.Cancel = True       # 浏览器自己不下，交给启动器
                s.last_tracked = ""
                if info is None:
                    return
                print(f"[内置浏览器] 网页发起下载: {info['filename']}（来自 {info['from'] or info['url'][:80]}）", flush=True)
                threading.Thread(target=_safe, args=(s.on_download, info), daemon=True,
                                 name="embedded-browser-download").start()

            def clear_user_data(self):
                # 关窗口时 pywebview 会把无痕窗口的用户数据目录整个删掉；这个窗口的登录就存在那里，不能删
                if _session_of(self.pywebview_window) is None:
                    return orig_clear(self)

            cls.__init__ = init
            cls.clear_user_data = clear_user_data
            cls.on_webview_ready = on_webview_ready
            cls.on_new_window_request = on_new_window_request
            cls.on_download_starting = on_download_starting
            _installed = True
        except Exception as e:      # 不是 Windows / pywebview 换了实现
            _installed = False
            _install_error = f"{type(e).__name__}: {e}"
        return _installed


def available():
    return bool(install())


def unavailable_reason():
    install()
    return _install_error


def _safe(fn, *args):
    try:
        fn(*args)
    except Exception:
        import traceback
        traceback.print_exc()


def _browser_args(proxy):
    """这个窗口的浏览器进程要带的参数：启动器里配了代理就让它走同一个代理"""
    keep = [a for a in (os.environ.get(_ENV_ARGS) or "").split()
            if not a.startswith(("--proxy-server", "--remote-debugging-port", "--remote-allow-origins"))]
    if proxy:
        keep.append(f"--proxy-server={proxy}")
    port = (os.environ.get("WWY_BROWSER_DEBUG_PORT") or "").strip()     # 开发 / 自测用：只给内置浏览器开调试口
    if port.isdigit():
        keep += [f"--remote-debugging-port={port}", "--remote-allow-origins=*"]
    return " ".join(keep)


def open_window(session, url, proxy="", width=1280, height=860, on_loaded=None, on_closed=None):
    """建窗口并返回它。要在 webview.start 之后调用（启动器运行期间随时可以）。"""
    import webview
    if not install():
        raise RuntimeError("内置浏览器不可用：" + (_install_error or "未知原因"))
    _sessions[session.title] = session
    prev = os.environ.get(_ENV_ARGS)
    os.environ[_ENV_ARGS] = _browser_args(proxy)

    def restore_env():
        # 参数只在建浏览器进程那一下读；读完放回去，免得之后启动的 WebUI / 训练器子进程继承到
        if prev is None:
            os.environ.pop(_ENV_ARGS, None)
        else:
            os.environ[_ENV_ARGS] = prev

    try:
        window = webview.create_window(session.title, url, width=width, height=height,
                                       min_size=(900, 600), background_color="#16171c")
    except Exception:
        restore_env()
        _sessions.pop(session.title, None)
        raise
    session.window = window
    restored = []

    def loaded():
        if not restored:
            restored.append(1)
            restore_env()
        if on_loaded:
            _safe(on_loaded)

    def closed():
        if not restored:
            restored.append(1)
            restore_env()
        # 登记不撤：这个窗口如果是最后一个关的，pywebview 在「已关闭」事件之后才去清用户数据目录，
        # 那时还得认得出它是内置浏览器（见 clear_user_data 的补丁），否则登录就被删了
        session.window = None
        if on_closed:
            _safe(on_closed)

    window.events.loaded += loaded
    window.events.closed += closed
    return window


# 注进网页的小工具条 + 提示条。网页自己的安全策略（CSP）不让加内联样式表，所以全用 style 属性对象来设。
# 地址栏是给「邮箱登录链接」用的：邮件里的链接点开是系统浏览器，复制过来粘在这里才是在这个窗口里登录。
TOOLBAR_JS = r"""
(function () {
  if (window.__wwyBar) return;
  var css = function (el, s) { el.style.cssText = s; return el; };
  var bar = css(document.createElement('div'),
    'position:fixed;left:12px;bottom:12px;z-index:2147483647;display:flex;gap:6px;align-items:center;' +
    'padding:6px 8px;background:rgba(22,23,28,.94);color:#f1f2ee;border:1px solid #ffd400;' +
    'font:13px/1.2 "Microsoft YaHei UI","Segoe UI",sans-serif;box-shadow:0 4px 18px rgba(0,0,0,.45)');
  var btn = function (text, title, fn) {
    var b = css(document.createElement('button'),
      'all:unset;cursor:pointer;padding:4px 9px;background:#2a2c33;color:#f1f2ee;font:inherit');
    b.textContent = text; b.title = title; b.addEventListener('click', fn); bar.appendChild(b); return b;
  };
  btn('←', '后退', function () { history.back(); });
  btn('→', '前进', function () { history.forward(); });
  btn('⟳', '刷新', function () { location.reload(); });
  var input = css(document.createElement('input'),
    'all:unset;width:260px;padding:4px 8px;background:#0f1013;color:#f1f2ee;font:inherit;border:1px solid #3a3d46');
  input.placeholder = '粘贴网址（邮箱登录链接粘这里）后回车';
  var go = function () {
    var v = input.value.trim(); if (!v) return;
    if (!/^https?:\/\//i.test(v)) v = 'https://' + v;
    location.href = v;
  };
  input.addEventListener('keydown', function (e) { e.stopPropagation(); if (e.key === 'Enter') go(); });
  input.addEventListener('keyup', function (e) { e.stopPropagation(); });
  input.addEventListener('keypress', function (e) { e.stopPropagation(); });
  bar.appendChild(input);
  btn('前往', '打开粘贴的网址', go);
  var fold = btn('–', '收起 / 展开工具条', function () {
    var hide = input.style.display !== 'none';
    Array.prototype.forEach.call(bar.children, function (c) { if (c !== fold) c.style.display = hide ? 'none' : ''; });
    fold.textContent = hide ? 'WWY' : '–';
  });
  var tip = css(document.createElement('div'),
    'position:fixed;left:12px;bottom:58px;z-index:2147483647;max-width:520px;display:none;white-space:pre-wrap;' +
    'padding:9px 12px;background:rgba(22,23,28,.96);color:#f1f2ee;border-left:4px solid #ffd400;' +
    'font:13px/1.5 "Microsoft YaHei UI","Segoe UI",sans-serif;box-shadow:0 4px 18px rgba(0,0,0,.45)');
  var timer = 0;
  window.__wwyToast = function (text, kind, ms) {
    tip.textContent = text;
    tip.style.borderLeftColor = kind === 'error' ? '#ff5a4f' : kind === 'ok' ? '#3ddc84' : '#ffd400';
    tip.style.display = 'block';
    clearTimeout(timer);
    timer = setTimeout(function () { tip.style.display = 'none'; }, ms || 6000);
  };
  var mount = function () {
    if (!document.body) return setTimeout(mount, 100);
    document.body.appendChild(bar); document.body.appendChild(tip);
  };
  mount();
  window.__wwyBar = bar;
})();
"""


def inject_toolbar(window):
    try:
        window.evaluate_js(TOOLBAR_JS)
    except Exception:
        pass


def toast(window, text, kind="", ms=6000):
    """在内置浏览器的页面上弹一条提示（窗口关了 / 页面正在跳转时静默失败）"""
    if window is None:
        return
    import json
    try:
        window.evaluate_js(
            f"window.__wwyToast && window.__wwyToast({json.dumps(text)}, {json.dumps(kind)}, {int(ms)})")
    except Exception:
        pass
