"""Loopback-only Paramiko, with a separate bandwidth limit per transport."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
import hashlib
from http.client import HTTPConnection
import logging
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import paramiko

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"app"))
import cloud_download as cd
import cloud_files as cf
import cloud_transport as ct
import cloud_worker as worker
import send_bridge as sb


class Modules(unittest.TestCase):
    def test_names_follow_the_cloud(self):
        cloud = ["qwen_3_06b_base.safetensors", "qwen_image_vae.safetensors"]
        text = ("cat\nSteps: 20, Module 1: qwen306BBaseAnima_1, "
                "Module 2: qwenImageVAE_qwenImageVAE, Hires Module 1: Use same choices, Version: neo")
        out = sb.remap_modules(text, cloud)
        self.assertIn("Module 2: qwen_image_vae,", out)
        self.assertIn("Hires Module 1: Use same choices,", out)
        self.assertEqual(sb.remap_modules(text, []), text)
        self.assertIn("Module 1: ae,", sb.remap_modules("Module 1: ae, x", cloud))
        print(out) if os.environ.get("SHOW") else None


RATE = 384 << 10


class Handle(paramiko.SFTPHandle):
    def read(self, offset, length):
        data = super().read(offset, length)
        if isinstance(data, bytes):
            self.lane.throttle(len(data))
            self.lane.server.reading.set()
        return data


class SFTP(paramiko.SFTPServerInterface):
    def __init__(self, lane):
        super().__init__(lane)
        self.lane = lane

    def stat(self, path):
        return paramiko.SFTPAttributes.from_stat((self.lane.server.root/Path(path).name).stat())

    def open(self, path, flags, attr):
        handle = Handle()
        handle.lane = self.lane
        handle.readfile = (self.lane.server.root/Path(path).name).open("rb")
        return handle


class Lane(paramiko.ServerInterface):
    def __init__(self, server):
        self.server = server
        self.lock = threading.Lock()
        self.http = set()

    def throttle(self, n):
        with self.lock:
            time.sleep(n/RATE)

    def check_auth_password(self, user, password):
        return paramiko.AUTH_SUCCESSFUL

    def check_channel_request(self, kind, channel):
        return paramiko.OPEN_SUCCEEDED

    def check_channel_direct_tcpip_request(self, i, origin, dest):
        self.http.add(i)
        return paramiko.OPEN_SUCCEEDED

    def check_channel_exec_request(self, ch, command):
        def perf():
            with suppress(Exception):
                while ch.recv(65536):
                    pass
                self.throttle(64)
                ch.sendall(b'{"result":{"gpu":1}}\n')
                ch.send_exit_status(0)
                ch.close()
        threading.Thread(target=perf, daemon=True).start()
        return True

    def page(self, ch):
        with suppress(Exception), ch:
            data = ch.recv(65536)
            if b"/poll" in data:
                self.server.polling.set()
                self.server.release.wait(5)
            n = 131072 if b"/asset" in data else 2
            self.throttle(n)
            ch.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % n + b"x"*n)


class Network(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = paramiko.RSAKey.generate(2048)

    def setUp(self):
        logger = logging.getLogger("paramiko")
        self.addCleanup(logger.setLevel, logger.level)
        logger.setLevel(logging.CRITICAL)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.sock.settimeout(.1)
        self.clients, self.servers = [], []
        self.stop = threading.Event()
        self.reading, self.polling, self.release = threading.Event(), threading.Event(), threading.Event()
        threading.Thread(target=self.accept, daemon=True).start()
        self.addCleanup(self.shutdown)

    def shutdown(self):
        self.stop.set()
        self.release.set()
        self.sock.close()
        for obj in self.clients+self.servers:
            obj.close()

    def accept(self):
        while not self.stop.is_set():
            try:
                c, _ = self.sock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            threading.Thread(target=self.serve, args=(c,), daemon=True).start()

    def serve(self, sock):
        t = paramiko.Transport(sock)
        self.servers.append(t)
        t.add_server_key(self.key)
        t.set_subsystem_handler("sftp", paramiko.SFTPServer, SFTP)
        lane = Lane(self)
        with suppress(EOFError, OSError, paramiko.SSHException):
            t.start_server(server=lane)
            while t.is_active():
                ch = t.accept(.2)
                if ch is not None and ch.get_id() in lane.http:
                    threading.Thread(target=lane.page, args=(ch,), daemon=True).start()

    def dial(self):
        client = paramiko.SSHClient()
        client.get_host_keys().add("[%s]:%s" % self.sock.getsockname(), self.key.get_name(), self.key)
        client.connect(*self.sock.getsockname(), username="local", password="local",
                       look_for_keys=False, allow_agent=False, timeout=5)
        self.clients.append(client)
        return client

    def pool(self, width, idle=90):
        pool = cd.Pool(self.dial, width, idle)
        self.addCleanup(pool.close)
        return pool

    def prepare(self, name, size):
        path = self.root/name
        path.write_bytes(os.urandom(size))
        os.utime(path, (1700000000,)*2)
        return worker.download_info(dict(dir=str(self.root), files=[(name, size, None)]))[name]

    def page(self, route="/"):
        client = HTTPConnection("127.0.0.1", self.forward.local, timeout=6)
        try:
            client.request("GET", route)
            r = client.getresponse()
            self.assertEqual(r.status, 200)
            return r.read()
        finally:
            client.close()

    def test_limited_ssh(self):
        meta = self.prepare("model.pt", 2 << 20)
        one, eight = self.pool(1), self.pool(8)
        control = self.dial()
        control._wwy_dial = self.dial
        self.forward = ct.Forward(control, 8188)
        self.addCleanup(self.forward.retire)
        def run(pool, name):
            start = time.monotonic()
            pool.download(meta, self.root/name, lambda *_: None, lambda: None)
            return time.monotonic()-start
        # Warm handshakes separately. All timed transfers include opening SFTP,
        # reading the ranges, rechecking the remote file and local SHA-256.
        warm = self.prepare("warm.pt", 1 << 20)
        for pool in (one, eight):
            pool.download(warm, self.root/str(pool.width), lambda *_: None, lambda: None)
        slow = run(one, "single")
        self.reading.clear()
        with ThreadPoolExecutor(6) as ex:
            pages = [ex.submit(self.page, "/asset") for _ in range(4)]
            self.assertTrue(all(len(p.result()) == 131072 for p in pages))
            self.assertEqual(len(self.clients), 14)
            busy = ex.submit(self.page, "/poll")
            self.assertTrue(self.polling.wait(2))
            result = ex.submit(run, eight, "multi")
            self.assertTrue(self.reading.wait(2))
            start = time.monotonic()
            self.assertEqual(ct._invoke(control, "perf", lambda _: None, "perf", {}), {"gpu": 1})
            self.assertEqual(self.page(), b"xx")
            elapsed = time.monotonic()-start
            self.assertFalse(result.done())
            self.assertFalse(busy.done())
            self.release.set()
            busy.result()
            fast = result.result()
        print(f"SSH 2 MiB: 1={slow:.3f}s 8={fast:.3f}s speedup={slow/fast:.2f}x perf+HTTP={elapsed:.3f}s", flush=True)
        self.assertGreaterEqual(slow/fast, 4)
        self.assertEqual((self.root/"single").read_bytes(), (self.root/"multi").read_bytes())
        self.assertEqual(len(self.clients), 14)
        self.forward._web[self.forward._next].close()
        self.assertEqual(self.page(), b"xx")
        self.assertEqual(len(self.clients), 15)

    def test_sync_now_and_idle_recycle(self):
        pool = self.pool(8, idle=.4)
        session = mock.Mock()
        session.links.pool.return_value = pool
        files = cf.Files(session, None, "/app", "comfy", {"output": str(self.root)}, connect=self.dial)
        files.call = lambda op, **kw: worker.run(dict(kw, op=op))
        for n in range(4):
            self.prepare(str(n)+".png", 65536)
        cache = self.root/"cache"
        self.assertEqual(files.watch_outputs(cache, 0)["copied"], 4)
        self.assertEqual(len(self.clients), 4)
        self.assertEqual(len(list(cache.glob("*.png"))), 4)
        self.prepare("fifth.png", 65536)
        # Keep the destination outside the simulated remote list.
        files.call = lambda op, **kw: ({"files": [(1700000000, "fifth.png", 65536)]}
                                       if op == "list" else worker.run(dict(kw, op=op)))
        self.assertEqual(files.watch_outputs(cache, -1)["copied"], 1)
        self.assertEqual(len(self.clients), 4)
        until = time.monotonic()+3
        while pool.live and time.monotonic() < until:
            time.sleep(.05)
        self.assertFalse(pool.live)

    def test_only_failed_segment_retried_and_resumed(self):
        pool = self.pool(2)
        meta = self.prepare("retry.pt", 300000)
        dest = self.root/"saved.pt"
        calls = []
        readv = paramiko.SFTPFile.readv
        def interrupted(handle, chunks, **kwargs):
            start = chunks[0][0]
            calls.append(start)
            if start and len(calls) < 5:
                raise EOFError()
            return readv(handle, chunks, **kwargs)
        with mock.patch.object(paramiko.SFTPFile, "readv", interrupted):
            with self.assertRaises(ct.TransferBusy):
                pool.download(meta, dest, lambda *_: None, lambda: None, lanes=1)
            self.assertFalse(dest.exists())
            self.assertFalse(list(self.root.glob("*.part")))
            pool.download(meta, dest, lambda *_: None, lambda: None)
        self.assertEqual(calls, [0, 150000, 150000, 150000, 150000])
        self.assertEqual(dest.read_bytes(), (self.root/"retry.pt").read_bytes())
        self.assertFalse(list(self.root.glob(".wwy-*")))

    def test_integrity_cancel_and_stability(self):
        pool = self.pool(1)
        meta = self.prepare("source.png", 100000)
        dest = self.root/"saved.png"
        with self.assertRaisesRegex(ct.CloudError, "SHA-256"):
            pool.download(dict(meta, sha="0"*64), dest, lambda *_: None, lambda: None)
        with self.assertRaisesRegex(ct.CloudError, "更新"):
            pool.download(dict(meta, stamp=123), dest, lambda *_: None, lambda: None)
        with self.assertRaisesRegex(ct.CloudError, "cancel"):
            pool.download(meta, dest, lambda *_: None, mock.Mock(side_effect=ct.CloudError("cancel")))
        self.assertFalse(dest.exists())
        self.assertFalse(list(self.root.glob("*.part")))
        with self.assertRaises(ValueError):
            worker.download_info(dict(dir=str(self.root), files=[("../other.png", None, None)]))
        (self.root/"source.png").touch()
        self.assertFalse(worker.download_info(dict(dir=str(self.root), files=[("source.png", None, None)])))
