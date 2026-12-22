# -*- coding: utf-8 -*-
"""
大文件分段下载（常用模型 / H3 模型用）。

以前一个文件一条连接从头下到尾，线路只在「出错」时才换：线路没断但只有几十 KB/s 时会一直慢下去。
现在：
  1. 测速：每条线路（HF 镜像、魔搭、HF 官方…）同时各下几秒。连不上、不支持分段、文件大小对不上的剔掉，
     其余按实测速度排序，用最快的那条。
  2. 分段：文件切成小块，4～8 个连接同时下进同一个 .part；进度（还没下的区间）记在 .part.json，
     断了 / 取消了下次接着下。最后几块谁慢，空着的连接就分走它一半，不会剩一条连接拖尾。
  3. 换线：总速度连续一段时间明显低于测速结果（或低于 1 MB/s），重新测其他线路，明显更快就切过去；
     某条线路连着出错也换下一条。各线路上是同一个文件（大小一致，sha256 在目录里核对过）。
  4. 校验：下完把整个文件算一遍 sha256 和目录里的对比；对不上改名 .broken，不冒充好文件。

老版本单线程下了一半的 .part（没有 .part.json）会被当成「前面这么多字节已下好」接着下；
反过来要退回单线程下载（比如只剩 Civitai 能用）时，先 to_sequential() 把 .part 截到连续下好的部分。
"""
import hashlib
import json
import os
import re
import threading
import time

import requests

UA = "WWY-Launcher/1.0"
PIECE = 16 * 1024 * 1024          # 一块多大
STEAL_MIN = 4 * 1024 * 1024       # 剩这么多以上才分一半给空着的连接
PROBE_SECONDS = 3.0               # 测速每条线路下几秒
PROBE_BYTES = 8 * 1024 * 1024
CONNECT_TIMEOUT = 10
READ_TIMEOUT = 30                 # 一条连接 30 秒收不到数据算卡死，这块退回去重下
SLOW_WINDOW = 20.0                # 看最近这么多秒的平均速度
SLOW_FLOOR = 1024 * 1024          # 低于这个算慢（不管测速多少）
SLOW_RATIO = 1 / 3                # 低于当前线路测速结果的三分之一也算慢
RECHECK_COOLDOWN = 60.0           # 测过一次没找到更快的，隔这么久再测
SWITCH_GAIN = 1.5                 # 别的线路要快这么多倍才换
MAX_ERRORS = 5                    # 一条线路连续出错这么多次就不用了
SAVE_EVERY = 3.0
_READ = 64 * 1024                 # 读一次多少：太大的话慢线路上要等很久才轮到检查取消 / 换线
_RANGE_RE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)")


class DownloadError(Exception):
    pass


class Source:
    def __init__(self, label, url, headers=None):
        self.label, self.url, self.headers = label, url, dict(headers or {})
        self.bps = 0.0
        self.errors = 0
        self.dead = False

    def __repr__(self):
        return f"Source({self.label!r})"


def fmt_speed(bps):
    if bps >= 1024 * 1024:
        return f"{bps / 1048576:.1f} MB/s"
    return f"{bps / 1024:.0f} KB/s"


def default_threads(size):
    if size >= 1024 ** 3:
        return 8
    if size >= 256 * 1024 ** 2:
        return 6
    return 4


# ---------------- 续传记录 ----------------

def _state_path(part):
    return part + ".json"


def _load_state(part, size):
    """→ 还没下的区间 [[起, 止)…]；没有记录 / 对不上就当从头下"""
    try:
        with open(_state_path(part), encoding="utf-8") as f:
            st = json.load(f)
        if st.get("size") == size and os.path.isfile(part):
            todo = [[int(a), int(b)] for a, b in st.get("todo") or [] if 0 <= int(a) < int(b) <= size]
            return todo
    except (OSError, ValueError, TypeError):
        pass
    if os.path.isfile(_state_path(part)):
        _remove(_state_path(part))
        _remove(part)
        return [[0, size]]
    # 老版本单线程留下的 .part：前面这些字节是连续下好的
    try:
        have = os.path.getsize(part)
    except OSError:
        return [[0, size]]
    if 0 < have <= size:
        return [[have, size]] if have < size else []
    _remove(part)
    return [[0, size]]


def _save_state(part, size, todo):
    tmp = _state_path(part) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"size": size, "todo": todo}, f)
    os.replace(tmp, _state_path(part))


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def partial_bytes(part):
    """.part 里实际下好了多少字节（分段下载时文件大小不等于下好的量）"""
    try:
        with open(_state_path(part), encoding="utf-8") as f:
            st = json.load(f)
        return max(0, int(st["size"]) - sum(int(b) - int(a) for a, b in st.get("todo") or []))
    except (OSError, ValueError, TypeError, KeyError):
        pass
    try:
        return os.path.getsize(part)
    except OSError:
        return 0


def to_sequential(part):
    """要改用单线程续传前调用：把分段的 .part 截到从头连续下好的那部分，删掉记录"""
    sp = _state_path(part)
    if not os.path.isfile(sp):
        return
    keep = 0
    try:
        with open(sp, encoding="utf-8") as f:
            st = json.load(f)
        todo = sorted([int(a), int(b)] for a, b in st.get("todo") or [])
        keep = todo[0][0] if todo else int(st["size"])
    except (OSError, ValueError, TypeError, KeyError):
        keep = 0
    try:
        if keep > 0 and os.path.isfile(part):
            with open(part, "r+b") as f:
                f.truncate(keep)
        else:
            _remove(part)
    except OSError:
        _remove(part)
    _remove(sp)


# ---------------- 测速 ----------------

def _probe_one(src, seconds, out, stop):
    t0 = time.monotonic()
    got, first, total, err = 0, None, None, ""
    try:
        h = {"User-Agent": UA, **src.headers, "Range": f"bytes=0-{PROBE_BYTES - 1}"}
        with requests.get(src.url, headers=h, stream=True, timeout=(CONNECT_TIMEOUT, 8),
                          allow_redirects=True) as r:
            if r.status_code != 206:
                err = "不支持分段下载" if r.status_code == 200 else f"HTTP {r.status_code}"
            else:
                m = _RANGE_RE.match(r.headers.get("Content-Range", ""))
                if not m or m.group(3) == "*":
                    err = "没给出文件大小"
                else:
                    total = int(m.group(3))
                    for chunk in r.iter_content(64 * 1024):
                        if first is None:
                            first = time.monotonic()
                        got += len(chunk)
                        if stop() or time.monotonic() - t0 > seconds or got >= PROBE_BYTES:
                            break
    except requests.RequestException as e:
        err = type(e).__name__
    end = time.monotonic()
    t_from = first if (first and got >= 512 * 1024) else t0
    out[src] = (got / max(end - t_from, 0.05) if not err else 0.0, total, err)


def probe(sources, size=None, seconds=None, cancelled=None):
    """
    同时测每条线路 → (能用的线路按速度从快到慢, 实际文件大小, [(线路, 原因)…] 不能用的)。
    size 已知时只认大小一致的线路；不知道（或没有一条一致）时认多数线路报的大小。
    """
    seconds = PROBE_SECONDS if seconds is None else seconds
    out = {}
    stop = cancelled or (lambda: False)
    ts = [threading.Thread(target=_probe_one, args=(s, seconds, out, stop), daemon=True) for s in sources]
    for t in ts:
        t.start()
    for t in ts:
        t.join(seconds + CONNECT_TIMEOUT + 10)
    bad, ok = [], []
    for s in sources:
        bps, total, err = out.get(s, (0.0, None, "超时"))
        if err or not total:
            bad.append((s, err or "连不上"))
        else:
            ok.append((s, bps, total))
    sizes = [t for _s, _b, t in ok]
    if size and size in sizes:
        real = size
    elif sizes:
        real = max(set(sizes), key=lambda x: (sizes.count(x), x))
    else:
        real = size
    usable = []
    for s, bps, total in ok:
        if total != real:
            bad.append((s, f"文件大小不一致（{total} 字节）"))
            continue
        s.bps = bps
        usable.append(s)
    usable.sort(key=lambda s: -s.bps)
    return usable, real, bad


# ---------------- 下载 ----------------

class _Piece:
    __slots__ = ("cur", "end")

    def __init__(self, cur, end):
        self.cur, self.end = cur, end


class _Job:
    def __init__(self, part, size, todo, sources, threads, cancel, log):
        self.part, self.size = part, size
        self.queue = []
        for a, b in todo:
            while a < b:
                self.queue.append(_Piece(a, min(b, a + PIECE)))
                a += PIECE
        self.flying = set()
        self.done = size - sum(b - a for a, b in todo)
        self.sources = sources
        self.src = sources[0]
        self.gen = 0
        self.lock = threading.Lock()
        self.stop = False
        self.fatal = None
        self.cancel = cancel
        self.log = log
        # 小文件不开满：每个连接至少分到 STEAL_MIN（最后一块会被空着的连接分走一半，块数少也用得上多连接）
        self.threads = max(1, min(threads, sum(b - a for a, b in todo) // STEAL_MIN))

    def todo(self):
        with self.lock:
            return sorted([p.cur, p.end] for p in list(self.queue) + list(self.flying) if p.cur < p.end)

    def _take(self):
        with self.lock:
            if self.queue:
                p = self.queue.pop(0)
                self.flying.add(p)
                return p
            # 没有整块了：把还在下的里面剩得最多的那块分一半过来
            big = max(self.flying, key=lambda p: p.end - p.cur, default=None)
            if big is None or big.end - big.cur < STEAL_MIN:
                return None
            mid = big.cur + (big.end - big.cur) // 2
            p = _Piece(mid, big.end)
            big.end = mid
            self.flying.add(p)
            return p

    def _give_back(self, p):
        with self.lock:
            self.flying.discard(p)
            if p.cur < p.end:
                self.queue.insert(0, p)

    def _finish(self, p):
        with self.lock:
            self.flying.discard(p)

    def worker(self):
        sess = requests.Session()
        try:
            while not self.stop:
                p = self._take()
                if p is None:
                    with self.lock:
                        if not self.flying and not self.queue:
                            return
                    time.sleep(0.2)     # 别的连接还在下最后几块，等它们（出错退回来的块还要接着下）
                    continue
                src, gen = self.src, self.gen
                try:
                    ok = self._fetch(sess, p, src, gen)
                except (requests.RequestException, OSError, DownloadError) as e:
                    ok = False
                    if gen == self.gen and not self.stop:
                        src.errors += 1
                        if src.errors >= MAX_ERRORS and not src.dead:
                            src.dead = True
                            self.log(f"{src.label} 连续出错（{e}），不再用这条线路")
                        time.sleep(min(5, src.errors))
                if ok:
                    src.errors = 0
                    self._finish(p)
                else:
                    self._give_back(p)
        finally:
            sess.close()

    def _fetch(self, sess, p, src, gen):
        h = {"User-Agent": UA, **src.headers, "Range": f"bytes={p.cur}-{p.end - 1}"}
        with sess.get(src.url, headers=h, stream=True, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
                      allow_redirects=True) as r:
            if r.status_code != 206:
                raise DownloadError(f"{src.label} 返回 HTTP {r.status_code}")
            m = _RANGE_RE.match(r.headers.get("Content-Range", ""))
            if not m or int(m.group(1)) != p.cur or (m.group(3) != "*" and int(m.group(3)) != self.size):
                raise DownloadError(f"{src.label} 返回的分段对不上")
            with open(self.part, "r+b", buffering=0) as f:
                f.seek(p.cur)
                for chunk in r.iter_content(_READ):
                    if self.stop or gen != self.gen:
                        return False
                    with self.lock:
                        room = p.end - p.cur
                    if room <= 0:
                        break
                    chunk = chunk[:room]
                    f.write(chunk)
                    with self.lock:
                        p.cur += len(chunk)
                        self.done += len(chunk)
                    if p.cur >= p.end:
                        break
        return p.cur >= p.end

    def alive(self):
        return [s for s in self.sources if not s.dead]


def download(sources, dest_dir, name, size=None, sha256=None, progress_cb=None, cancel_flag=None,
             log_cb=None, threads=None):
    """
    分段下载一个文件 → (最终路径, hash_ok)；hash_ok 为 None 表示没有 sha256 可对。
    校验不过时返回 (.broken 路径, False)。下不完抛 DownloadError（.part 和进度保留，下次接着下）。
    sources：[Source]，同一个文件的不同线路。
    """
    log = log_cb or (lambda t: None)
    cancelled = cancel_flag or (lambda: False)
    os.makedirs(dest_dir, exist_ok=True)
    final = os.path.join(dest_dir, name)
    part = final + ".part"

    usable, real, bad = probe(sources, size, cancelled=cancelled)
    if cancelled():
        raise DownloadError("下载已取消（已下载的部分保留，下次会接着下）")
    speeds = "、".join([f"{s.label} {fmt_speed(s.bps)}" for s in usable]
                      + [f"{s.label}（{why}）" for s, why in bad])
    if not usable:
        raise DownloadError(f"没有能分段下载的线路：{speeds}")
    if size and real != size:
        log(f"线路报的文件大小（{real}）和目录里记的（{size}）不一样，按线路的下（下完照样校验）")
    size = real

    todo = _load_state(part, size)
    if not os.path.isfile(part):
        open(part, "wb").close()
        todo = [[0, size]]
    n = threads or default_threads(size)
    job = _Job(part, size, todo, usable, n, cancelled, log)
    log(f"测速：{speeds} → 用 {job.src.label}，{job.threads} 个连接分段下载")

    ts = [threading.Thread(target=job.worker, daemon=True, name=f"dl-{i}") for i in range(job.threads)]
    for t in ts:
        t.start()
    samples = [(time.monotonic(), job.done)]
    last_save = last_check = time.monotonic()
    cancelled_now = False
    try:
        while any(t.is_alive() for t in ts):
            time.sleep(0.25)
            now = time.monotonic()
            if progress_cb:
                progress_cb(job.done, size)
            if cancelled():
                cancelled_now = True
                job.stop = True
                break
            if now - last_save >= SAVE_EVERY:
                _save_state(part, size, job.todo())
                last_save = now
            samples.append((now, job.done))
            while len(samples) > 2 and samples[1][0] <= now - SLOW_WINDOW:
                samples.pop(0)
            # 当前线路出错太多：换下一条
            if job.src.dead:
                rest = job.alive()
                if not rest:
                    job.stop = True
                    job.fatal = "所有线路都连续出错"
                    break
                with job.lock:
                    job.src = rest[0]
                    job.gen += 1
                log(f"改用 {job.src.label} 接着下")
                samples, last_check = [(now, job.done)], now
                continue
            # 持续低速：测一下别的线路，明显更快就换
            span = now - samples[0][0]
            if span >= SLOW_WINDOW * 0.9 and now - last_check >= SLOW_WINDOW:
                bps = (job.done - samples[0][1]) / span
                if bps < SLOW_FLOOR or bps < job.src.bps * SLOW_RATIO:
                    last_check = now + RECHECK_COOLDOWN - SLOW_WINDOW
                    others = [s for s in job.alive() if s is not job.src]
                    if others:
                        better, _real, _bad = probe(others, size, cancelled=cancelled)
                        if better and better[0].bps > bps * SWITCH_GAIN:
                            with job.lock:
                                job.src = better[0]
                                job.gen += 1
                            log(f"最近 {SLOW_WINDOW:.0f} 秒只有 {fmt_speed(bps)}，"
                                f"{job.src.label} 测出来 {fmt_speed(job.src.bps)}，换过去接着下")
                            samples, last_check = [(time.monotonic(), job.done)], time.monotonic()
                        else:
                            log(f"最近 {SLOW_WINDOW:.0f} 秒只有 {fmt_speed(bps)}，别的线路也没更快，继续用 {job.src.label}")
    finally:
        job.stop = job.stop or cancelled_now
        for t in ts:
            t.join(READ_TIMEOUT + 5)
        todo = job.todo()
        _save_state(part, size, todo)

    if cancelled_now or cancelled():
        raise DownloadError(f"下载已取消（已下载 {job.done / 1048576:.0f} MB，下次会接着下）")
    if todo:
        raise DownloadError(f"{job.fatal or '没下完'}：已下载 {job.done / 1048576:.0f} / "
                            f"{size / 1048576:.0f} MB，进度已保留，下次接着下")
    if progress_cb:
        progress_cb(size, size)

    hash_ok = None
    if sha256:
        log("下载完了，核对 sha256（大文件要等一会）")
        h = hashlib.sha256()
        with open(part, "rb") as f:
            while True:
                b = f.read(8 * 1024 * 1024)
                if not b:
                    break
                h.update(b)
        hash_ok = h.hexdigest().lower() == sha256.lower()
    elif os.path.getsize(part) != size:
        raise DownloadError("下载完的文件大小不对，已保留，请重新下载")
    _remove(_state_path(part))
    if hash_ok is False:
        broken = final + ".broken"
        _remove(broken)
        os.replace(part, broken)
        return broken, False
    os.replace(part, final)
    return final, hash_ok
