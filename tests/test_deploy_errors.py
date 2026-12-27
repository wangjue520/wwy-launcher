"""部署异常须保留阶段和原因，不能打断镜像回退、取消或进程清理。"""
import os
import sys
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app"))

import deploy_preflight
import mirror_manager
from launcher_api import deploy, deploy_comfy


class DeployOutputTest(unittest.TestCase):
    def setUp(self):
        self.api = SimpleNamespace(_deploy_cfg={}, _deploy_cancel=threading.Event())
        self.logs = []
        self.proc = mock.Mock(pid=12345)
        self.proc.poll.return_value = None
        self.proc.wait.return_value = 17
        self.enterContext(mock.patch.object(deploy.subprocess, "Popen", return_value=self.proc))
        self.enterContext(mock.patch.object(deploy, "_port_listening", return_value=False))
        self.enterContext(mock.patch.object(deploy.netspeed, "NetMeter"))
        self.kill = self.enterContext(mock.patch.object(deploy, "kill_process_tree"))

    def run_cmd(self, log=None):
        return deploy._deploy_run_cmd_raw(self.api, "git.exe", ["fetch"], ".", log or self.logs.append)

    def check_cleanup(self):
        self.kill.assert_called_once_with(self.proc.pid)
        self.proc.wait.assert_called_once()
        self.assertIsNone(self.api._deploy_proc)

    def test_normal_eof_keeps_exit_code(self):
        self.proc.stdout.read1.side_effect = [b"done", b""]
        self.proc.poll.return_value = self.proc.wait.return_value = 0
        self.assertEqual(self.run_cmd(), 0)
        self.assertEqual(self.logs[-1], "done")
        self.kill.assert_not_called()
        self.assertIsNone(self.api._deploy_proc)

    def test_callback_cancellation_still_cleans_up(self):
        self.proc.stdout.read1.side_effect = [b"x", b""]
        log = mock.Mock(side_effect=[None, deploy._DeployCancelled()])
        with self.assertRaises(deploy._DeployCancelled):
            self.run_cmd(log)
        self.kill.assert_called_once_with(self.proc.pid)
        self.assertIsNone(self.api._deploy_proc)

    def test_pipe_error_after_output(self):
        self.proc.stdout.read1.side_effect = [b"first\n", OSError("pipe failed")]
        self.assertEqual(self.run_cmd(), 17)
        self.assertEqual(self.logs[-2], "first\n")
        self.assertIn("读取 git.exe 输出失败", self.logs[-1])
        self.assertIn("OSError", self.logs[-1])
        self.assertIn("pipe failed", self.logs[-1])
        self.check_cleanup()

    def test_decode_error_is_reported_before_cleanup(self):
        self.proc.stdout.read1.side_effect = [b"x", b""]
        with mock.patch.object(deploy.cm, "decode_process_output", side_effect=ValueError("token=abcdefghi")):
            self.assertEqual(self.run_cmd(), 17)
        self.assertIn("处理 git.exe 输出失败", self.logs[-1])
        self.assertIn("ValueError", self.logs[-1])
        self.assertNotIn("abcdefghi", self.logs[-1])
        self.check_cleanup()

    def test_broken_log_callback_has_fallback(self):
        self.proc.stdout.read1.side_effect = [b"x", b""]
        log = mock.Mock(side_effect=[None, RuntimeError("log failed"), RuntimeError("still broken")])
        with mock.patch("builtins.print") as fallback:
            self.assertEqual(self.run_cmd(log), 17)
        self.assertIn("log failed", fallback.call_args.args[0])
        self.check_cleanup()

    def test_webui_pipe_error_preserves_tail(self):
        self.proc.stdout.read1.side_effect = [b"installing", BrokenPipeError("pipe failed")]
        result = deploy._deploy_run_webui_until_ready(self.api, ".", self.logs.append, {})
        self.assertEqual(result, (False, "installing"))
        self.assertIn("读取 WebUI 首次启动输出失败", self.logs[-1])
        self.assertIn("BrokenPipeError", self.logs[-1])
        self.check_cleanup()

    def test_port_probe_does_not_slow_down_the_log(self):
        # Windows 上连没人听的端口要等满超时；探测放在读输出的循环里时每段日志卡 5 秒
        self.proc.stdout.read1.side_effect = [b"start\n"] + [f"line {i}\n".encode() for i in range(300)] + [b""]
        real_wait = threading.Event.wait
        with mock.patch.object(deploy, "_port_is_web", side_effect=lambda p: deploy.time.sleep(0.5)), \
                mock.patch.object(threading.Event, "wait",
                                  lambda ev, t=None: real_wait(ev, 0 if t == 2 else t)):
            t0 = deploy.time.monotonic()
            ready, tail = deploy._deploy_run_webui_until_ready(self.api, ".", self.logs.append, {})
        self.assertLess(deploy.time.monotonic() - t0, 3)
        self.assertFalse(ready)
        self.assertIn("line 299", tail)

    def test_cancel_does_not_report_closed_pipe(self):
        self.api._deploy_cancel.set()
        self.proc.stdout.read1.side_effect = BrokenPipeError("closed")
        self.proc.poll.return_value = 1
        self.assertEqual(self.run_cmd(), -9)
        self.assertIn("用户取消", self.logs[-1])
        self.assertNotIn("BrokenPipeError", "".join(self.logs))
        self.assertIsNone(self.api._deploy_proc)


class DeployFallbackTest(unittest.TestCase):
    def test_precheck_failure_is_logged_without_blocking(self):
        api = mock.Mock(cfg={})
        with mock.patch.object(deploy_preflight, "precheck_issues", side_effect=OSError("disk probe")), \
                mock.patch.object(deploy_comfy, "_deploy_cfg_for", return_value={}), \
                mock.patch.object(deploy, "_nvidia_precheck_issues", side_effect=lambda b, issues, cfg: issues):
            result = deploy._api_deploy_precheck(api, "empty-install-target", "neo2", True)
        self.assertTrue(result["ok"])
        self.assertIn("环境预检", api._emit.call_args.kwargs["text"])
        self.assertIn("disk probe", api._emit.call_args.kwargs["text"])

    def test_comfy_mirror_failure_keeps_official_source(self):
        api = mock.Mock(_deploy_cancel=threading.Event())
        api._deploy_run_cmd.return_value = 0
        logs = []
        origin = SimpleNamespace(stdout=deploy_comfy.COMFY_REPO)
        with mock.patch.object(deploy_comfy, "_comfy_existing_version", return_value="1"), \
                mock.patch.object(deploy_comfy.os.path, "isdir", return_value=True), \
                mock.patch.object(deploy_comfy.subprocess, "run", return_value=origin), \
                mock.patch.object(mirror_manager, "github_candidates", side_effect=ValueError("bad mirror")):
            deploy_comfy._comfy_update_existing(api, ".", "git", {}, logs.append, {})
        self.assertIn("bad mirror", "".join(logs))
        self.assertIn(deploy_comfy.COMFY_REPO, api._deploy_run_cmd.call_args_list[0].args[1])
        self.assertIn("fetch", api._deploy_run_cmd.call_args_list[1].args[1])
