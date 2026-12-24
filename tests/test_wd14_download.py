"""
WD14 / PixAI 反推模型的下载（app/wd14_tagger_core.py 的 download_model）。本机起 HTTP 服务，不联网，不需要 numpy。
运行：python -m unittest discover -s tests -p "test_wd14_download.py"
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "app"))
import os
import shutil
import tempfile
import unittest
from unittest import mock

import wd14_tagger_core as wt  # noqa: E402


class DownloadTest(unittest.TestCase):
    """WD14 模型走共用的下载引擎：接着下、核对 sha256、取消不弹失败"""

    def setUp(self):
        import hashlib
        import http.server
        import re
        import threading
        import fast_download as fdl
        self.fdl, self.sent = fdl, 0
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        onnx = bytes(range(256)) * 4096 * 12       # 12 MB
        self.files = files = {"model.onnx": onnx, "selected_tags.csv": b"tag_id,name,category,count\n"}
        test = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                data = files[self.path.strip("/")]
                m = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
                a, b = (int(m.group(1)), min(int(m.group(2) or len(data)), len(data) - 1)) if m else (0, len(data) - 1)
                self.send_response(206 if m else 200)
                if m:
                    self.send_header("Content-Range", f"bytes {a}-{b}/{len(data)}")
                self.send_header("Content-Length", str(b - a + 1))
                self.end_headers()
                test.sent += b - a + 1
                try:
                    self.wfile.write(data[a:b + 1])
                except OSError:
                    pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        official = {n: (len(d), hashlib.sha256(d).hexdigest()) for n, d in files.items()}
        for p in (mock.patch.object(wt, "_official_files", return_value=official),
                  mock.patch.object(fdl, "env_proxy", return_value=""),
                  mock.patch.object(fdl, "PROBE_BYTES", 1 << 20),
                  mock.patch.object(fdl, "model_sources", side_effect=lambda repo, name, *a, **k: [fdl.Source("本机", f"{base}/{name}", proxy="")])):
            p.start()
            self.addCleanup(p.stop)

    def test_download_resumes_old_single_connection_part(self):
        d = wt.model_cache_dir(self.tmp, "wd-vit-tagger-v3")
        os.makedirs(d)
        with open(os.path.join(d, "model.onnx.part"), "wb") as f:     # 旧版单连接下了一半的
            f.write(self.files["model.onnx"][:9 << 20])
        prog = []
        wt.download_model(self.tmp, "wd-vit-tagger-v3", progress_cb=lambda n, a, t: prog.append((n, a, t)))
        self.assertTrue(wt.is_model_cached(self.tmp, "wd-vit-tagger-v3"))
        with open(os.path.join(d, "model.onnx"), "rb") as f:
            self.assertEqual(f.read(), self.files["model.onnx"])
        self.assertLess(self.sent, 5 << 20)                          # 剩下的 3 MB + 测速 1 MB
        self.assertEqual(prog[-1][1], prog[-1][2])

    def test_cancel_message_is_the_one_ui_ignores(self):
        with self.assertRaises(wt.WD14TaggerError) as cm:
            wt.download_model(self.tmp, "wd-vit-tagger-v3", cancel_flag=lambda: True)
        self.assertEqual(str(cm.exception), "已取消")


if __name__ == "__main__":
    unittest.main()
