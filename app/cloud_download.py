"""Instance-scoped SSH download lanes. No credentials or URLs in checkpoints."""
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import suppress
from contextvars import copy_context
import hashlib
import json
import os
from pathlib import Path
import threading
import time
import uuid

import cloud_transport as ct
from cloud_transport import CloudError


def _publish(part, dest):
    """下好的文件换成正式名字，已经有同名的就抛 FileExistsError，绝不覆盖"""
    try:
        os.link(part, dest)
    except FileExistsError:
        raise
    except OSError:           # exFAT 移动硬盘、U 盘不支持硬链接；Windows 的 rename 也不会覆盖已有文件
        if os.name != "nt":
            raise
        os.rename(part, dest)


class Pool:
    def __init__(self, dial, width=8, idle=90):
        self.dial, self.width, self.idle = dial, width, idle
        self.executor = ThreadPoolExecutor(width, thread_name_prefix="cloud-download")
        self.lock = threading.Lock()
        self.free, self.live = deque(), set()
        self.timer = None
        self.closed = False

    def _take(self):
        with self.lock:
            if self.closed:
                raise CloudError("下载连接已关闭")
            while self.free:
                client, _ = self.free.pop()
                if ct.alive(client):
                    return client
                self.live.discard(client)
                client.close()
        client = self.dial()
        with self.lock:
            if self.closed:
                client.close()
                raise CloudError("下载连接已关闭")
            self.live.add(client)
        return client

    def _return(self, client, reusable):
        with self.lock:
            if reusable and not self.closed:
                self.free.append((client, time.monotonic()))
                if not self.timer:
                    self._schedule(self.idle)
                return
            self.live.discard(client)
        with suppress(Exception):
            client.close()

    def _schedule(self, delay):
        self.timer = threading.Timer(delay, self._expire)
        self.timer.daemon = True
        self.timer.start()

    def _expire(self):
        expired = []
        with self.lock:
            self.timer = None
            while self.free:
                remaining = self.free[0][1]+self.idle-time.monotonic()
                if remaining > 0:
                    self._schedule(remaining)
                    break
                client, _ = self.free.popleft()
                self.live.discard(client)
                expired.append(client)
        for client in expired:
            with suppress(Exception):
                client.close()

    def close(self):
        with self.lock:
            self.closed = True
            if self.timer:
                self.timer.cancel()
            clients = list(self.live)
            self.free.clear()
            self.live.clear()
        self.executor.shutdown(wait=False)
        for client in clients:
            with suppress(Exception):
                client.close()

    def _read(self, meta, part, start, length, check):
        for attempt in range(3):
            check()
            client, reusable = None, False
            try:
                client = self._take()
                check()
                with ct.tracked(client.open_sftp()) as sftp:
                    sftp.get_channel().settimeout(30)
                    with sftp.open(meta["path"], "rb") as src, part.open("r+b") as out:
                        out.seek(start)
                        chunks = [(i, min(32768, start+length-i)) for i in range(start, start+length, 32768)]
                        for data in src.readv(chunks, max_concurrent_prefetch_requests=32):
                            check()
                            out.write(data)
                        if out.tell() != start+length:
                            raise EOFError()
                    st = sftp.stat(meta["path"])
                    if st.st_size != meta["size"] or ("stamp" in meta and st.st_mtime != meta["stamp"]):
                        raise CloudError("云端文件正在更新，稍后自动重试")
                reusable = True
                return
            except CloudError:
                raise
            except Exception as exc:
                check()
                if attempt == 2:
                    raise ct.TransferBusy("多路直传 · 分段重试失败 · "+type(exc).__name__) from None
            finally:
                if client is not None:
                    self._return(client, reusable)

    def download(self, meta, dest, progress, check, lanes=None):
        size, sha = meta["size"], meta["sha"]
        lanes = lanes or self.width
        block = min(4 << 20, max(128 << 10, (size+self.width-1)//self.width))
        dest = Path(dest)
        key = hashlib.sha256((dest.name+sha+str(block)).encode()).hexdigest()[:32]
        resume = dest.with_name(".wwy-"+key+".resume")
        index = resume.with_suffix(".ranges")
        part = dest.with_name(".wwy-"+uuid.uuid4().hex+".part")
        completed = set()
        lock = threading.Lock()
        stop = threading.Event()

        def segment(start):
            nonlocal done
            if stop.is_set():
                return
            length = min(block, size-start)
            try:
                self._read(meta, part, start, length, check)
                with lock:
                    completed.add(start)
                    done += length
                    progress(done, size)
            except Exception:
                stop.set()
                raise

        jobs = set()
        try:
            if (resume.is_file() and not resume.is_symlink() and resume.stat().st_nlink == 1
                    and index.is_file() and not index.is_symlink() and resume.stat().st_size == size):
                with suppress(ValueError, OSError, TypeError):
                    saved = json.loads(index.read_text("ascii"))
                    completed = set(range(0, size, block)).intersection(saved)
                    os.replace(resume, part)
            if not part.exists():
                completed.clear()
                with part.open("xb") as f:
                    f.truncate(size)
            done = sum(min(block, size-start) for start in completed)
            progress(done, size)
            # Keep the shared pool fair: do not enqueue an entire multi-GB file.
            try:
                for start in range(0, size, block):
                    if start in completed:
                        continue
                    check()
                    if len(jobs) >= lanes:
                        finished, jobs = wait(jobs, return_when=FIRST_COMPLETED)
                        for job in finished:
                            job.result()
                    if stop.is_set():
                        break
                    jobs.add(self.executor.submit(copy_context().run, segment, start))
            finally:
                wait(jobs)
            for job in jobs:
                job.result()
            check()
            h = hashlib.sha256()
            with part.open("rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    check()
                    h.update(chunk)
            if part.stat().st_size != size or h.hexdigest() != sha:
                raise CloudError("多路直传 · 下载大小或 SHA-256 校验失败")
            check()
            _publish(part, dest)
        except ct.TransferBusy:
            check()
            if completed:
                os.replace(part, resume)
                index.unlink(missing_ok=True)
                with index.open("x", encoding="ascii") as f:
                    json.dump(sorted(completed), f)
            raise
        finally:
            part.unlink(missing_ok=True)
            if not resume.exists():
                index.unlink(missing_ok=True)
