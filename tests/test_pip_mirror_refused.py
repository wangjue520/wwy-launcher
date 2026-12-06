"""
两类「装出来的环境不对 / 装依赖报找不到版本」的回归测试（2026-12 群友按整合包部署后报 ADetailer 版本错误）：

1. 镜像站按 pip 的请求头封特定的 pip / Python 组合（实测清华对 Python 3.13.18 + pip 26.3 返回 403）。
   被封时 pip 报 "Could not find a version that satisfies the requirement xxx (from versions: none)"。
   注入 PIP_INDEX_URL 前要用目标环境 pip 的请求头试一下，被拒绝的镜像跳过；
   torch 预下载的本地安装要换源重试，不能写死一个镜像。
2. 部署时「首次运行 webui.bat」的端口兜底：启动前就有程序在听的端口（开着的另一个 WebUI）不能算就绪，
   否则依赖一个没装就收尾。

用本机 HTTP 服务模拟镜像站，不访问外网。
运行：python -m unittest tests.test_pip_mirror_refused
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "app"))
import http.server
import os
import shutil
import socket
import tempfile
import threading
import unittest
from unittest import mock

import mirror_manager as mm  # noqa: E402
import torch_bootstrap as tb  # noqa: E402

BLOCKED_UA = 'pip/26.3 {"implementation":{"name":"CPython","version":"3.13.18"},"python":"3.13.18"}'
OK_UA = 'pip/26.2.1 {"implementation":{"name":"CPython","version":"3.13.15"},"python":"3.13.15"}'


class _Mirror(http.server.BaseHTTPRequestHandler):
    """block=True 的镜像：请求头里是「3.13.18 + pip 26.3」就 403（和清华的表现一样），其它正常"""
    block = False
    hits = None

    def do_GET(self):
        ua = self.headers.get("User-Agent", "")
        type(self).hits.append((self.path, ua))
        if type(self).block and ua.startswith("pip/26.3") and "3.13.18" in ua:
            self.send_response(403)
            self.end_headers()
            return
        body = b'{"files": [], "meta": {"api-version": "1.1"}, "name": "pip"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.pypi.simple.v1+json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def _serve(block):
    handler = type("H", (_Mirror,), {"block": block, "hits": []})
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, handler, f"http://127.0.0.1:{srv.server_address[1]}/simple"


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class MirrorRefusedTest(unittest.TestCase):
    def setUp(self):
        self.bad_srv, self.bad, self.bad_url = _serve(True)
        self.ok_srv, self.ok, self.ok_url = _serve(False)
        self.dead_url = f"http://127.0.0.1:{_free_port()}/simple"   # 没人在听 = 断网 / 超时
        mm._pip_refused_cache.clear()
        mm._pip_ua_cache.clear()
        self.patches = [
            mock.patch.object(mm, "PYPI_MIRRORS", [("清华大学", self.bad_url), ("腾讯云", self.ok_url)]),
            mock.patch.object(mm, "_PIP_CHECK_TIMEOUT", (1, 2)),
        ]
        for p in self.patches:
            p.start()
        self.cfg = {"mirror_mode": "always"}

    def tearDown(self):
        for p in self.patches:
            p.stop()
        for s in (self.bad_srv, self.ok_srv):
            s.shutdown()
            s.server_close()

    def test_refused_only_on_explicit_403(self):
        self.assertTrue(mm.pip_index_refused(self.bad_url, BLOCKED_UA))
        self.assertFalse(mm.pip_index_refused(self.bad_url, OK_UA))       # 同一个镜像，换个 pip 版本就不拦
        self.assertFalse(mm.pip_index_refused(self.ok_url, BLOCKED_UA))
        self.assertFalse(mm.pip_index_refused(self.dead_url, BLOCKED_UA))   # 连不上 ≠ 被拒绝：不能因此换掉最快的源
        self.assertEqual(self.bad.hits[0][0], "/simple/pip/")              # 试的是索引页，带的是 pip 自己的请求头
        self.assertEqual(self.bad.hits[0][1], BLOCKED_UA)

    def test_result_is_cached(self):
        mm.pip_index_refused(self.bad_url, BLOCKED_UA)
        mm.pip_index_refused(self.bad_url, BLOCKED_UA)
        self.assertEqual(len(self.bad.hits), 1)

    def test_env_skips_refused_mirror(self):
        notes = []
        with mock.patch.object(mm, "pip_user_agent", return_value=BLOCKED_UA):
            env = mm.pip_env_overrides(True, self.cfg, "X:/python.exe", notes.append)
        self.assertEqual(env["PIP_INDEX_URL"], self.ok_url)
        self.assertTrue(any("清华大学" in n and "403" in n for n in notes))
        with mock.patch.object(mm, "pip_user_agent", return_value=OK_UA):
            env = mm.pip_env_overrides(True, self.cfg, "X:/python.exe")
        self.assertEqual(env["PIP_INDEX_URL"], self.bad_url)                # 没被拦的环境照旧用排第一的

    def test_all_refused_falls_back_to_official(self):
        notes = []
        with mock.patch.object(mm, "PYPI_MIRRORS", [("清华大学", self.bad_url)]), \
                mock.patch.object(mm, "pip_user_agent", return_value=BLOCKED_UA):
            env = mm.pip_env_overrides(True, self.cfg, "X:/python.exe", notes.append)
        self.assertNotIn("PIP_INDEX_URL", env)                              # 不设 = pip 用官方源
        self.assertEqual(env["PIP_CONFIG_FILE"], os.devnull)
        self.assertTrue(any("官方源" in n for n in notes))

    def test_no_python_means_no_check(self):
        # 不知道是哪个解释器 / 拿不到 pip 的请求头：不联网检查，和以前一样按测速顺序
        self.assertEqual(mm.pip_env_overrides(True, self.cfg)["PIP_INDEX_URL"], self.bad_url)
        self.assertEqual(mm.pip_user_agent("X:/没有这个/python.exe"), "")
        self.assertEqual(mm.pip_env_overrides(True, self.cfg, "X:/没有这个/python.exe")["PIP_INDEX_URL"],
                         self.bad_url)
        self.assertEqual(self.bad.hits + self.ok.hits, [])
        self.assertEqual(mm.pip_env_overrides(False, self.cfg), {})

    def test_real_pip_user_agent(self):
        ua = mm.pip_user_agent(_sys.executable)
        if ua:   # 跑测试的 Python 里没有 pip 时拿不到，返回空串即可
            self.assertTrue(ua.startswith("pip/"))
            self.assertIn("python", ua)

    def test_torch_local_install_retries_next_source(self):
        """torch wheel 本地安装：依赖从被拒绝的镜像取不到时换下一个源，不是直接放弃（以前写死清华）"""
        used = []

        def fake_run(cmd, **kw):
            used.append(kw["env"].get("PIP_INDEX_URL", ""))
            return mock.Mock(returncode=0 if len(used) >= 2 else 1, stdout=b"",
                             stderr=b"ERROR: No matching distribution found for filelock (from torch)")

        logs = []
        with mock.patch.object(mm, "pip_user_agent", return_value=OK_UA), \
                mock.patch.object(tb.subprocess, "run", side_effect=fake_run):
            ok = tb._pip_install_local("X:/python.exe", ["torch.whl"], self.cfg, logs.append)
        self.assertTrue(ok)
        self.assertEqual(used, [self.bad_url, self.ok_url])
        used.clear()
        with mock.patch.object(mm, "pip_user_agent", return_value=BLOCKED_UA), \
                mock.patch.object(tb.subprocess, "run", side_effect=lambda cmd, **kw: (
                    used.append(kw["env"].get("PIP_INDEX_URL", "")),
                    mock.Mock(returncode=1, stdout=b"", stderr=b"boom"))[1]):
            ok = tb._pip_install_local("X:/python.exe", ["torch.whl"], self.cfg, logs.append)
        self.assertFalse(ok)
        self.assertEqual(used, [self.ok_url, ""])   # 被拒绝的镜像直接跳过；最后一个是官方源


@unittest.skipUnless(os.name == "nt", "webui.bat 只在 Windows 上跑")
class DeployPortProbeTest(unittest.TestCase):
    """首次运行验证：启动前就在听的端口是别的程序，不能当成新装的 WebUI 已经起来了"""

    def setUp(self):
        from launcher_api import deploy
        self.deploy = deploy
        self.tmp = tempfile.mkdtemp()
        self.srv, _h, url = _serve(False)          # 「用户开着的另一个 WebUI」
        self.port = self.srv.server_address[1]
        self.api = mock.Mock()
        self.api._deploy_cancel = threading.Event()
        self.api._deploy_cfg = {"port": self.port}
        self.logs = []

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _bat(self, body):
        with open(os.path.join(self.tmp, "webui.bat"), "w", encoding="ascii") as f:
            f.write("@echo off\r\n" + body + "\r\n")

    def _run(self):
        # 有的终端环境带 NoDefaultCurrentDirectoryInExePath（cmd 不在当前目录找 bat），测试里去掉
        env = {k: v for k, v in os.environ.items() if k.lower() != "nodefaultcurrentdirectoryinexepath"}
        return self.deploy._deploy_run_webui_until_ready(self.api, self.tmp, self.logs.append, env, timeout=60)

    def test_port_taken_before_start_is_not_ready(self):
        # 打印一行（装依赖开始了）→ 停几秒（正在装）→ 没起来就退出：必须判失败，不能因为端口能访问就算好了
        self._bat("echo Installing PyTorch\r\nping -n 6 127.0.0.1 >nul\r\nexit /b 1")
        ready, tail = self._run()
        self.assertFalse(ready)
        self.assertIn("Installing PyTorch", tail)
        self.assertTrue(any("已经有别的程序在用" in t and str(self.port) in t for t in self.logs))

    def test_url_in_output_still_counts(self):
        self._bat("echo Running on local URL:  http://127.0.0.1:7861\r\nping -n 30 127.0.0.1 >nul")
        ready, _tail = self._run()
        self.assertTrue(ready)

    def test_free_port_still_probed(self):
        # 端口启动前是空的、程序起来后才开始听（输出被重定向走的 webui.bat）：端口兜底照常生效
        self.srv.shutdown()
        self.srv.server_close()
        port = self.port
        late = {}

        def start_late():
            handler = type("H", (_Mirror,), {"block": False, "hits": []})
            late["srv"] = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
            late["srv"].serve_forever()

        timer = threading.Timer(3, lambda: threading.Thread(target=start_late, daemon=True).start())
        timer.start()
        try:
            self._bat("echo starting\r\nping -n 40 127.0.0.1 >nul")
            ready, _tail = self._run()
            self.assertTrue(ready)
            self.assertTrue(any("通过端口探测到" in t for t in self.logs))
        finally:
            timer.cancel()
            if late.get("srv"):
                late["srv"].shutdown()
                late["srv"].server_close()
            self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Mirror)   # 给 tearDown 关
            threading.Thread(target=self.srv.serve_forever, daemon=True).start()


if __name__ == "__main__":
    unittest.main()
