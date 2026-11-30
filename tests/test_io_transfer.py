"""
io_transfer（流式哈希原语）与 P0 哈希垫片的回归测试。

覆盖：摘要正确性（含分块/空文件/多算法）、进度回调、取消语义、verify_file，
以及四个垫片（portable_env / webview_api / vlm_caption_core / config_manager）
的「签名不变 + 行为等价」契约——谁顺手改了垫片签名，这里立刻红。
运行：python -m unittest tests.test_io_transfer
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "app"))
import hashlib
import inspect
import os
import tempfile
import unittest

import io_transfer
import portable_env
import webview_api
import vlm_caption_core
import config_manager


def write_tmp(data):
    fd, path = tempfile.mkstemp(prefix="iohash-")
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    return path


def pattern_data(size):
    # 3MB 级、可重复的测试数据（不是全零——全零对哈希碰撞不敏感）
    return (b"WWY-launcher-pattern-0123456789abcdef" * (size // 32 + 1))[:size]


class StreamHashTest(unittest.TestCase):
    def test_known_vector(self):
        p = write_tmp(b"hello world")
        self.addCleanup(os.remove, p)
        self.assertEqual(io_transfer.stream_hash(p),
                         hashlib.sha256(b"hello world").hexdigest())

    def test_empty_file(self):
        p = write_tmp(b"")
        self.addCleanup(os.remove, p)
        self.assertEqual(io_transfer.stream_hash(p),
                         hashlib.sha256(b"").hexdigest())

    def test_chunked_matches_whole(self):
        data = pattern_data(3 * 1024 * 1024 + 17)
        p = write_tmp(data)
        self.addCleanup(os.remove, p)
        self.assertEqual(io_transfer.stream_hash(p, chunk=64 * 1024),
                         hashlib.sha256(data).hexdigest())

    def test_other_algo(self):
        p = write_tmp(b"some data for sha1")
        self.addCleanup(os.remove, p)
        self.assertEqual(io_transfer.stream_hash(p, algo="sha1"),
                         hashlib.sha1(b"some data for sha1").hexdigest())

    def test_progress_reports_bytes(self):
        data = pattern_data(256 * 1024)
        p = write_tmp(data)
        self.addCleanup(os.remove, p)
        seen = []
        io_transfer.stream_hash(p, chunk=32 * 1024, progress=lambda d, t: seen.append((d, t)))
        self.assertEqual(seen[-1], (len(data), len(data)))
        self.assertTrue(all(t == len(data) for _, t in seen))
        self.assertEqual([d for d, _ in seen], sorted(d for d, _ in seen), "进度必须单调递增")

    def test_cancel_immediately(self):
        p = write_tmp(pattern_data(64 * 1024))
        self.addCleanup(os.remove, p)
        self.assertIsNone(io_transfer.stream_hash(p, chunk=16 * 1024, cancelled=lambda: True))

    def test_cancel_midway(self):
        p = write_tmp(pattern_data(64 * 1024))
        self.addCleanup(os.remove, p)
        calls = []
        def cancelled():
            calls.append(1)
            return len(calls) > 1     # 第二次检查（读第二个块之前）才取消
        self.assertIsNone(io_transfer.stream_hash(p, chunk=16 * 1024, cancelled=cancelled))

    def test_missing_file_raises(self):
        with self.assertRaises(OSError):
            io_transfer.stream_hash(os.path.join(tempfile.gettempdir(), "no-such-file-xyz"))


class VerifyFileTest(unittest.TestCase):
    def test_match_and_case(self):
        p = write_tmp(b"payload")
        self.addCleanup(os.remove, p)
        digest = hashlib.sha256(b"payload").hexdigest()
        self.assertTrue(io_transfer.verify_file(p, digest))
        self.assertTrue(io_transfer.verify_file(p, digest.upper()))
        self.assertTrue(io_transfer.verify_file(p, "  " + digest + "\n"))

    def test_mismatch(self):
        p = write_tmp(b"payload")
        self.addCleanup(os.remove, p)
        self.assertFalse(io_transfer.verify_file(p, "0" * 64))

    def test_cancel_returns_none(self):
        p = write_tmp(b"payload")
        self.addCleanup(os.remove, p)
        self.assertIsNone(io_transfer.verify_file(p, "0" * 64, cancelled=lambda: True))


class ShimContractTest(unittest.TestCase):
    """P0 垫片：签名逐参数比对 + 行为等价。改垫片必须先来这里改预期。"""

    def test_signatures_unchanged(self):
        expected = {
            (portable_env, "sha256_file"): ["path", "chunk_size"],
            (webview_api, "compute_sha256"): ["path", "progress_cb", "cancel_flag"],
            (vlm_caption_core, "sha256_file"): ["path", "cancel_flag"],
            (config_manager, "decode_process_output"): ["data"],
        }
        for (mod, name), params in expected.items():
            with self.subTest(module=mod.__name__, func=name):
                got = list(inspect.signature(getattr(mod, name)).parameters)
                self.assertEqual(got, params)

    def test_portable_env_sha256_file(self):
        data = pattern_data(128 * 1024)
        p = write_tmp(data)
        self.addCleanup(os.remove, p)
        self.assertEqual(portable_env.sha256_file(p), hashlib.sha256(data).hexdigest())
        self.assertEqual(portable_env.sha256_file(p, chunk_size=8 * 1024),
                         hashlib.sha256(data).hexdigest())
        with self.assertRaises(OSError):
            portable_env.sha256_file(p + ".missing")

    def test_webview_api_compute_sha256(self):
        # 垫片写死 4MB 块：8MB 文件 → 进度恰好 [50, 100]，取消抛 InterruptedError("已取消")
        data = pattern_data(8 * 1024 * 1024)
        p = write_tmp(data)
        self.addCleanup(os.remove, p)
        pcts = []
        digest = webview_api.compute_sha256(p, progress_cb=pcts.append)
        self.assertEqual(digest, hashlib.sha256(data).hexdigest())
        self.assertEqual(pcts, [50, 100])
        with self.assertRaises(InterruptedError) as ctx:
            webview_api.compute_sha256(p, cancel_flag=lambda: True)
        self.assertEqual(str(ctx.exception), "已取消")

    def test_vlm_sha256_file(self):
        data = pattern_data(200 * 1024)
        p = write_tmp(data)
        self.addCleanup(os.remove, p)
        self.assertEqual(vlm_caption_core.sha256_file(p), hashlib.sha256(data).hexdigest())
        with self.assertRaises(vlm_caption_core.CaptionError) as ctx:
            vlm_caption_core.sha256_file(p, cancel_flag=lambda: True)
        self.assertEqual(str(ctx.exception), "下载已取消")


if __name__ == "__main__":
    unittest.main()
