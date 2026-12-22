"""
分段下载：挑最快的线路、多连接、续传、低速换线、线路出错换线、校验。
用本机起的小 HTTP 服务模拟各条线路（支持 Range，可以限速 / 出错 / 给不一样的文件）。
运行：python -m unittest discover -s tests -p "test_fast_download.py"
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "app"))
import hashlib
import json
import os
import random
import re
import shutil
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import fast_download as fdl  # noqa: E402

DATA = random.Random(7).randbytes(3 * 1024 * 1024 + 12345)
SHA = hashlib.sha256(DATA).hexdigest()


class _Server:
    """每条线路一个路径：/<名字>。routes[名字] = {"bps": 限速, "data": 内容, "range": 支持分段, "fail": 出错次数, "slow_after": 下了多少字节后变慢}"""

    def __init__(self):
        self.routes = {}
        self.hits = {}
        srv = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                name = self.path.strip("/")
                r = srv.routes.get(name)
                srv.hits[name] = srv.hits.get(name, 0) + 1
                if r is None:
                    self.send_error(404)
                    return
                if r.get("fail", 0) > 0:
                    r["fail"] -= 1
                    self.send_error(503)
                    return
                data = r.get("data", DATA)
                m = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
                if m and r.get("range", True):
                    a = int(m.group(1))
                    b = min(int(m.group(2)) if m.group(2) else len(data) - 1, len(data) - 1)
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {a}-{b}/{len(data)}")
                else:
                    a, b = 0, len(data) - 1
                    self.send_response(200)
                self.send_header("Content-Length", str(b - a + 1))
                self.end_headers()
                pos = a
                try:
                    while pos <= b:
                        n = min(32 * 1024, b - pos + 1)
                        self.wfile.write(data[pos:pos + n])
                        pos += n
                        bps = r.get("bps")
                        total = srv.served(name, n)
                        if r.get("slow_after") is not None and total > r["slow_after"]:
                            bps = r.get("slow_bps", 64 * 1024)
                        if bps:
                            time.sleep(n / bps)
                except (ConnectionError, OSError):
                    pass

        self.counts = {}
        self.lock = threading.Lock()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def served(self, name, n):
        with self.lock:
            self.counts[name] = self.counts.get(name, 0) + n
            return self.counts[name]

    def src(self, name):
        return fdl.Source(name, f"http://127.0.0.1:{self.port}/{name}")

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class FastDownloadTest(unittest.TestCase):
    def setUp(self):
        self.srv = _Server()
        self.addCleanup(self.srv.close)
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.logs = []
        for k, v in {"PIECE": 256 * 1024, "STEAL_MIN": 128 * 1024, "PROBE_SECONDS": 0.4,
                     "PROBE_BYTES": 512 * 1024, "READ_TIMEOUT": 3, "SAVE_EVERY": 0.2,
                     "SLOW_WINDOW": 1.5, "RECHECK_COOLDOWN": 3.0, "SLOW_FLOOR": 0}.items():
            p = mock.patch.object(fdl, k, v)
            p.start()
            self.addCleanup(p.stop)

    def run_dl(self, names, **kw):
        kw.setdefault("size", len(DATA))
        kw.setdefault("sha256", SHA)
        return fdl.download([self.srv.src(n) for n in names], self.dir, "model.safetensors",
                            log_cb=self.logs.append, **kw)

    def read(self, path):
        with open(path, "rb") as f:
            return f.read()

    def test_picks_fastest_and_verifies(self):
        self.srv.routes = {"slow": {"bps": 300 * 1024}, "fast": {"bps": 8 * 1024 * 1024}}
        path, ok = self.run_dl(["slow", "fast"])
        self.assertTrue(ok)
        self.assertEqual(self.read(path), DATA)
        self.assertIn("用 fast", "\n".join(self.logs))
        self.assertFalse(os.path.exists(path + ".part"))
        self.assertFalse(os.path.exists(path + ".part.json"))

    def test_uses_several_connections(self):
        self.srv.routes = {"a": {"bps": 2 * 1024 * 1024}}
        self.run_dl(["a"], threads=6)
        # 1 次测速 + 13 块（3MB / 256KB），多连接并行
        self.assertGreaterEqual(self.srv.hits["a"], 13)
        self.assertIn("6 个连接", "\n".join(self.logs))

    def test_skips_sources_without_range_or_wrong_size(self):
        other = DATA[:-1] + b"x" + b"y"
        self.srv.routes = {"norange": {"range": False}, "wrong": {"data": other}, "good": {}}
        path, ok = self.run_dl(["norange", "wrong", "good"])
        self.assertTrue(ok)
        text = "\n".join(self.logs)
        self.assertIn("norange（不支持分段下载）", text)
        self.assertIn("wrong（文件大小不一致", text)

    def test_no_usable_source_raises(self):
        self.srv.routes = {"norange": {"range": False}}
        with self.assertRaises(fdl.DownloadError):
            self.run_dl(["norange", "missing"])

    def test_hash_mismatch_goes_broken(self):
        self.srv.routes = {"a": {}}
        path, ok = self.run_dl(["a"], sha256="0" * 64)
        self.assertFalse(ok)
        self.assertTrue(path.endswith(".broken"))
        self.assertFalse(os.path.exists(os.path.join(self.dir, "model.safetensors")))

    def test_no_sha_still_checks_size(self):
        self.srv.routes = {"a": {}}
        path, ok = self.run_dl(["a"], sha256=None)
        self.assertIsNone(ok)
        self.assertEqual(self.read(path), DATA)

    def test_resume_from_saved_state(self):
        """取消后 .part + 进度记录留着；再下只下没下完的部分"""
        self.srv.routes = {"a": {"bps": 256 * 1024}}
        stop = threading.Event()
        threading.Timer(1.5, stop.set).start()
        with self.assertRaises(fdl.DownloadError) as cm:
            self.run_dl(["a"], cancel_flag=stop.is_set, threads=4)
        self.assertIn("取消", str(cm.exception))
        part = os.path.join(self.dir, "model.safetensors.part")
        have = fdl.partial_bytes(part)
        self.assertGreater(have, 0)
        self.assertLess(have, len(DATA))
        self.srv.routes = {"a": {}}
        before = self.srv.counts.get("a", 0)
        path, ok = self.run_dl(["a"])
        self.assertTrue(ok)
        self.assertEqual(self.read(path), DATA)
        fetched = self.srv.counts["a"] - before - fdl.PROBE_BYTES
        self.assertLess(fetched, len(DATA) - have + 4 * fdl.PIECE)

    def test_resume_old_single_thread_part(self):
        """老版本单线程下了一半的 .part：前面的字节直接用"""
        part = os.path.join(self.dir, "model.safetensors.part")
        with open(part, "wb") as f:
            f.write(DATA[:2 * 1024 * 1024])
        self.assertEqual(fdl.partial_bytes(part), 2 * 1024 * 1024)
        self.srv.routes = {"a": {}}
        path, ok = self.run_dl(["a"])
        self.assertTrue(ok)
        self.assertLess(self.srv.counts["a"], len(DATA) - 2 * 1024 * 1024 + fdl.PROBE_BYTES + fdl.PIECE)

    def test_to_sequential_keeps_contiguous_prefix(self):
        part = os.path.join(self.dir, "x.part")
        with open(part, "wb") as f:
            f.write(b"a" * 1000)
        with open(part + ".json", "w", encoding="utf-8") as f:
            json.dump({"size": 1000, "todo": [[600, 700], [300, 400]]}, f)
        self.assertEqual(fdl.partial_bytes(part), 800)
        fdl.to_sequential(part)
        self.assertEqual(os.path.getsize(part), 300)
        self.assertFalse(os.path.exists(part + ".json"))

    def test_switches_when_source_keeps_failing(self):
        self.srv.routes = {"flaky": {"bps": 8 * 1024 * 1024}, "backup": {"bps": 1024 * 1024}}
        # 测速过了以后开始一直出错
        orig = fdl.probe

        def probe_then_break(*a, **kw):
            res = orig(*a, **kw)
            self.srv.routes["flaky"]["fail"] = 10 ** 6
            return res

        real_sleep = time.sleep
        with mock.patch.object(fdl, "probe", side_effect=probe_then_break), \
                mock.patch.object(fdl.time, "sleep", side_effect=lambda s: real_sleep(min(s, 0.25))):
            path, ok = self.run_dl(["flaky", "backup"])
        self.assertTrue(ok)
        text = "\n".join(self.logs)
        self.assertIn("flaky 连续出错", text)
        self.assertIn("改用 backup", text)

    def test_switches_on_sustained_slowness(self):
        """测速时快、下着下着变慢：测别的线路，明显更快就换"""
        self.srv.routes = {"fades": {"bps": 16 * 1024 * 1024, "slow_after": 768 * 1024, "slow_bps": 16 * 1024},
                           "steady": {"bps": 600 * 1024}}
        path, ok = self.run_dl(["fades", "steady"], threads=4)
        self.assertTrue(ok)
        self.assertEqual(self.read(path), DATA)
        self.assertIn("换过去接着下", "\n".join(self.logs))

    def test_tail_piece_is_shared(self):
        """只剩一块时空着的连接分走一半，不会一条连接慢慢拖到底"""
        with mock.patch.object(fdl, "PIECE", 4 * 1024 * 1024):
            self.srv.routes = {"a": {"bps": 2 * 1024 * 1024}}
            self.run_dl(["a"], threads=4)
        # 只有一整块，没有分走的话总共只有 1 次测速 + 1 次下载
        self.assertGreaterEqual(self.srv.hits["a"], 4)


class CatalogSourcesTest(unittest.TestCase):
    def test_modelscope_only_when_same_file(self):
        import model_catalog as mc
        tree = {"a/b.safetensors": (100, "ab" * 32)}
        self.assertTrue(mc.modelscope_ok(tree, "a/b.safetensors", 100, "AB" * 32))
        self.assertFalse(mc.modelscope_ok(tree, "a/b.safetensors", 100, "cd" * 32))
        self.assertTrue(mc.modelscope_ok({"x": (5, None)}, "x", 5, "ab" * 32))
        self.assertFalse(mc.modelscope_ok({"x": (5, None)}, "x", 6, None))
        self.assertFalse(mc.modelscope_ok(tree, "missing", 100, None))
        self.assertFalse(mc.modelscope_ok(None, "a/b.safetensors", 100, None))

    def test_fast_and_fallback_sources_include_modelscope(self):
        import model_catalog as mc
        opt = {"src": [{"hf": "Org/Repo", "path": "split files/m.safetensors"}]}
        bases = ["https://hf-mirror.com", "https://huggingface.co"]
        ms = {("Org/Repo", "split files/m.safetensors")}
        fast = mc.fast_sources(opt, bases, ms)
        self.assertEqual([l for l, _u in fast], ["HF 镜像", "HF 官方", "魔搭"])
        self.assertEqual(fast[2][1], "https://www.modelscope.cn/models/Org/Repo/resolve/master/split%20files/m.safetensors")
        self.assertEqual([l for l, _u in mc.fast_sources(opt, bases)], ["HF 镜像", "HF 官方"])
        self.assertEqual(mc.fast_sources({"src": [{"civitai": 1}]}, bases, ms), [])
        cn = [h for h, _u, _c in mc.source_urls(opt, bases, True, ms)]
        self.assertEqual(cn, ["hf-mirror.com", "modelscope.cn", "huggingface.co"])
        glob = [h for h, _u, _c in mc.source_urls(opt, bases[::-1], False, ms)]
        self.assertEqual(glob, ["huggingface.co", "hf-mirror.com", "modelscope.cn"])


if __name__ == "__main__":
    unittest.main()
