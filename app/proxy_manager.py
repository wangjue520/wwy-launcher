# -*- coding: utf-8 -*-
"""
手动网络代理（给 Clash / v2rayN 这类本机代理软件用）。

背景：不少人开着代理软件但没开 TUN/增强模式，浏览器能上 HuggingFace，
启动器、pip、git、WebUI/ComfyUI 这些命令行程序却不走代理——WD14 下模型
一直报连不上就是这个原因。以前只能自己在 run_nvidia_gpu.bat 里写
set HTTPS_PROXY=http://127.0.0.1:7890。

做法：在设置里填代理地址后，写进启动器自己进程的环境变量
（HTTP_PROXY / HTTPS_PROXY / NO_PROXY）。启动器自己的联网（requests）、
git / pip 子进程、启动的 WebUI / ComfyUI 都是从这份环境派生的，一处设置全部生效。

自动检测（proxy_auto，默认开）：没手填代理时，启动器自己找本机正在运行的梯子
（Windows 系统代理、按进程名认出的梯子监听的端口、常见梯子的默认端口），实测能通过它
打开 GitHub 才用，效果和手填一样——用户不用知道自己的梯子是哪个端口。手填的优先；
系统环境变量里本来就设了 HTTPS_PROXY 的不动它。梯子后来关了：起子进程前会复查端口
（ensure_auto_alive），不在了就撤掉，不会把一个死端口传给 pip / git。

NO_PROXY 一定要带上本机地址：WebUI 的 gradio 启动时会请求
http://127.0.0.1:7860/ 自检，走了代理会报 502 起不来；启动器探测端口同理。
这里没开代理也一样要带：httpx 在环境变量里找不到代理时会读 Windows 注册表的
「系统代理」（Clash / v2rayN 开系统代理、或代理软件退出了注册表还开着），
却不认注册表里的「本地地址不走代理」，只认 NO_PROXY，gradio 就报
"When localhost is not accessible, a shareable link must be created"。
所以起 WebUI / ComfyUI 的环境一律经过 with_local_bypass()。
"""
import os
import re
import threading
import time

import requests

_PROXY_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
_NO_PROXY_KEYS = ("NO_PROXY", "no_proxy")
LOCAL_BYPASS = ["localhost", "127.0.0.1", "::1", "0.0.0.0"]

# 测试代理时访问的地址：正是平时连不上的那几个
TEST_TARGETS = [
    ("HuggingFace", "https://huggingface.co/api/models/SmilingWolf/wd-swinv2-tagger-v3"),
    ("GitHub", "https://github.com/"),
    ("PyPI", "https://pypi.org/simple/pip/"),
]

# 启动器启动时系统里原有的代理变量。关掉代理时恢复成这样，不能直接删——
# 用户可能本来就在系统里设了 HTTP_PROXY
_orig = None
_active = ""    # 当前生效的启动器代理地址，net_guard 拿来判断坏代理是从哪来的

# 自动检测到的梯子。state：""（还没检测）/ found / none / env（系统环境变量里已有代理，不动）
_auto = {"url": "", "label": "", "state": "", "ts": 0.0}
_auto_lock = threading.Lock()
_auto_turn = 0          # 第几次检测：旧的检测测完得晚，不能盖掉新的结果
_alive_checked = 0.0
AUTO_VERIFY_URL = "https://github.com/"


def normalize(text):
    """
    用户输入 → (代理地址, 错误)。
    支持只填端口「7890」、「127.0.0.1:7890」、完整的「http://127.0.0.1:7890」。
    """
    s = (text or "").strip()
    if not s:
        return "", "请填写代理地址或端口"
    if s.isdigit():
        s = "127.0.0.1:" + s
    m = re.match(r"^([a-zA-Z0-9]+)://", s)
    if m:
        scheme = m.group(1).lower()
        if scheme.startswith("socks"):
            return "", ("暂不支持 SOCKS 代理（pip / 部分 Python 库不认）。"
                        "请填代理软件的 HTTP 端口或混合端口，Clash 默认是 7890，v2rayN 默认是 10809")
        if scheme not in ("http", "https"):
            return "", f"不认识的代理类型「{scheme}」，请填 http://地址:端口"
    else:
        s = "http://" + s
    m = re.match(r"^(https?)://([^/:\s]+|\[[0-9a-fA-F:]+\]):(\d{1,5})/?$", s)
    if not m:
        return "", "格式不对，应该像 127.0.0.1:7890 或 http://127.0.0.1:7890"
    port = int(m.group(3))
    if not 0 < port < 65536:
        return "", "端口号要在 1 到 65535 之间"
    return f"{m.group(1)}://{m.group(2)}:{port}", ""


def current(cfg):
    """配置里生效的代理地址；没开返回空串"""
    if not cfg.get("proxy_enabled"):
        return ""
    url, err = normalize(cfg.get("proxy_url", ""))
    return "" if err else url


def _snapshot():
    global _orig
    if _orig is None:
        _orig = {k: os.environ.get(k) for k in _PROXY_KEYS + _NO_PROXY_KEYS}


def _merge_local(base):
    """已有的 NO_PROXY 原样保留，缺的本机地址补在后面"""
    items = []
    for h in [x.strip() for x in (base or "").split(",")] + LOCAL_BYPASS:
        if h and h not in items:
            items.append(h)
    return ",".join(items)


def _no_proxy_value():
    return _merge_local((_orig or {}).get("NO_PROXY") or (_orig or {}).get("no_proxy") or "")


def with_local_bypass(env):
    """给子进程环境（dict）的 NO_PROXY 补上本机地址，不管代理开没开。原地修改并返回 env"""
    keys = [k for k in env if k.upper() == "NO_PROXY"]
    base = ",".join(env[k] for k in keys if env[k])
    for k in keys:
        del env[k]
    value = _merge_local(base)
    env["NO_PROXY"] = value
    if os.name != "nt":
        # Windows 的环境变量名不区分大小写，两套写进去会变成重复的同名变量；其他系统两套都有程序在读
        env["no_proxy"] = value
    return env


def active_url():
    return _active


def auto_enabled(cfg):
    """手填的代理没开、且没关自动检测"""
    return not cfg.get("proxy_enabled") and bool(cfg.get("proxy_auto", True))


def auto_state():
    with _auto_lock:
        return dict(_auto)


def effective(cfg):
    """现在该用的代理地址：手填的优先，其次自动检测到的梯子；都没有为空串"""
    url = current(cfg)
    if url:
        return url
    if auto_enabled(cfg):
        with _auto_lock:
            return _auto["url"]
    return ""


def _orig_env_proxy():
    _snapshot()
    for k in _PROXY_KEYS:
        if (_orig.get(k) or "").strip():
            return _orig[k].strip()
    return ""


def _verify(url, timeout=6):
    """真的通过这个代理打开一次 GitHub。只发 CONNECT 不够：Clash 这类会先回 200 再去连上游，
    节点不通也会「探测成功」。"""
    try:
        r = requests.get(AUTO_VERIFY_URL, proxies={"http": url, "https": url}, timeout=timeout, stream=True,
                         headers={"User-Agent": "forge-launcher-proxy-test/1.0"})
        r.close()
        return r.status_code < 500
    except requests.RequestException:
        return False


def _auto_candidates():
    """[(代理地址, 说明)]：系统代理 → 正在运行的梯子进程的端口 → 正在监听的常见梯子端口"""
    import net_guard as ng
    out, seen = [], set()

    def add(p, label):
        p = ng._norm_proxy(p)
        if p and p not in seen and p.startswith("http://"):
            seen.add(p)
            out.append((p, label))

    add(ng._registry_proxy(), "Windows 系统代理")
    ladders, listening = ng._scan()
    for port, name in ladders:
        add(f"http://127.0.0.1:{port}", name)
    for port, label in ng.KNOWN_PORTS:
        # 查不到监听端口（netstat 用不了）时不挨个试常见端口：连一个没开的本机端口要两秒
        if listening is not None and port in listening:
            add(f"http://127.0.0.1:{port}", label)
    return out


def detect_local():
    """找一个本机能用的梯子。返回 (代理地址, 说明)，没有返回 ("", "")。几百毫秒到十几秒。"""
    import net_guard as ng
    for p, label in _auto_candidates():
        host, _port = ng._host_port(p)
        local = host in ("localhost", "127.0.0.1", "::1") or host.startswith("127.")
        ok, _why = ng.probe(p, "github.com", 443, timeout=2.0, connect_timeout=0.5 if local else None)
        if ok and _verify(p):
            return p, label
    return "", ""


def refresh_auto(cfg, log=None):
    """重新检测本机的梯子并让它生效（或撤掉）。返回 auto_state()，多一项 changed。
    在后台线程里调（要联网实测）；手填代理开着、或关了自动检测时什么都不测。"""
    global _alive_checked, _auto_turn
    with _auto_lock:
        _auto_turn += 1
        turn = _auto_turn
    before = _active            # 现在实际生效的（不能现算：刚把开关关掉时现算出来已经是空的了）
    if not auto_enabled(cfg):
        new = {"url": "", "label": "", "state": ""}
    elif _orig_env_proxy():
        new = {"url": "", "label": "", "state": "env"}
    else:
        try:
            import net_guard as ng
            ng.reset()                  # 端口扫描有 30 秒缓存，用户刚开 / 刚关梯子时要看最新的
            url, label = detect_local()
        except Exception as e:
            if log:
                log(f"[网络] 自动检测梯子出错: {type(e).__name__}: {e}")
            url, label = "", ""
        new = {"url": url, "label": label, "state": "found" if url else "none"}
    if new["url"] and not auto_enabled(cfg):       # 测的这几秒里用户关掉了自动检测 / 改成了手填
        new = {"url": "", "label": "", "state": ""}
    with _auto_lock:
        late = turn != _auto_turn                  # 又开始了一次新的检测：以新的为准
        if not late:
            _auto.update(new, ts=time.time())
    if late:
        return dict(auto_state(), changed=False)
    _alive_checked = time.monotonic()
    after = effective(cfg)
    changed = after != before
    if after != _active:
        apply(cfg)
    if log and changed:
        if after and new["state"] == "found":
            log(f"[网络] 检测到本机的梯子：{new['label']}（{after}），pip / git / 下载 / 之后启动的 WebUI、ComfyUI 都走它")
        elif not after:
            log("[网络] 之前自动用上的梯子已经不在了，改回直连（国内镜像照常生效）")
    st = auto_state()
    st["changed"] = changed
    return st


def clear_auto():
    """忘掉自动检测到的梯子。换成手填代理时调：不然关掉手填的那一刻，会先用上早就关了的旧梯子"""
    global _auto_turn
    with _auto_lock:
        _auto_turn += 1
        _auto.update(url="", label="", state="", ts=0.0)


def ensure_auto_alive(cfg, log=None):
    """起子进程（pip / git / WebUI / ComfyUI）之前调：自动用上的梯子端口还在不在。
    不在了就撤掉，否则子进程拿到一个死端口，所有联网都报 ProxyError。每 20 秒最多查一次，
    查的是本机监听端口（一次 netstat），不联网。返回现在生效的代理地址。"""
    global _alive_checked
    with _auto_lock:
        url = _auto["url"]
    if not url or not auto_enabled(cfg) or time.monotonic() - _alive_checked < 20:
        return effective(cfg)
    _alive_checked = time.monotonic()
    try:
        import net_guard as ng
        host, port = ng._host_port(url)
        if not (host in ("localhost", "127.0.0.1", "::1") or host.startswith("127.")):
            return effective(cfg)       # 不是本机的代理（局域网里的旁路由等），查不了监听端口
        listening = ng._scan(fresh=True)[1]      # 缓存 30 秒，比这里 20 秒查一次还长：用缓存会把刚关的梯子当成还开着
    except Exception:
        return effective(cfg)
    if listening is None or port in listening:
        return effective(cfg)
    with _auto_lock:
        _auto.update(url="", label="", state="none", ts=time.time())
    apply(cfg)
    if log:
        log(f"[网络] 之前自动用上的梯子（{url}）已经关了，改回直连")
    return ""


def apply(cfg):
    """按配置设置/恢复本进程的代理环境变量。返回生效的代理地址（没开为空串）"""
    global _active
    _snapshot()
    url = effective(cfg)
    _active = url
    # 先恢复原样（Windows 环境变量名不区分大小写，大小写两套其实是同一个变量）
    for k, v in _orig.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    if url:
        for k in _PROXY_KEYS:
            os.environ[k] = url
        no_proxy = _no_proxy_value()
        for k in _NO_PROXY_KEYS:
            os.environ[k] = no_proxy
    try:
        import net_guard
        net_guard.reset()     # 代理改了，之前自动换路的结论作废
    except Exception:
        pass
    return url


def describe(cfg):
    url = current(cfg)
    if url:
        return f"已开启：所有联网走 {url}（本机地址不走代理）"
    if not auto_enabled(cfg):
        return "未开启：按系统网络直连（加速镜像照常生效）"
    st = auto_state()
    if st["state"] == "found":
        return f"自动：检测到 {st['label']}，所有联网走 {st['url']}（本机地址不走代理）"
    if st["state"] == "env":
        return f"自动：系统环境变量里已经设了代理（{_orig_env_proxy().rsplit('@', 1)[-1]}），沿用它"
    if st["state"] == "none":
        return "自动：没检测到本机在运行的梯子，按系统网络直连（加速镜像照常生效）"
    return "自动：正在检测本机的梯子…"


def test(url, timeout=8):
    """通过指定代理访问几个常用站点。返回 [{name, ok, ms, error}]"""
    proxies = {"http": url, "https": url}
    out = []
    for name, target in TEST_TARGETS:
        t0 = time.monotonic()
        try:
            r = requests.get(target, proxies=proxies, timeout=timeout, stream=True,
                             headers={"User-Agent": "forge-launcher-proxy-test/1.0"})
            r.close()
            ok = r.status_code < 500
            out.append({"name": name, "ok": ok, "ms": int((time.monotonic() - t0) * 1000),
                        "error": "" if ok else f"HTTP {r.status_code}"})
        except requests.exceptions.ProxyError:
            out.append({"name": name, "ok": False, "ms": 0,
                        "error": "连不上代理（代理软件没开，或端口填错了）"})
        except requests.exceptions.ConnectTimeout:
            out.append({"name": name, "ok": False, "ms": 0, "error": "连接超时"})
        except requests.RequestException as e:
            out.append({"name": name, "ok": False, "ms": 0, "error": type(e).__name__})
    return out
