# -*- coding: utf-8 -*-
"""智能加速参数（用户改过就只用用户的）、应用推荐 / 恢复默认、启动失败换稳妥参数再试一次"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config_manager as cm  # noqa: E402
import cuda_compat as cc  # noqa: E402
import launch_tuning as lt  # noqa: E402

NEO_ARGS = "\n".join(f'parser.add_argument("{a}")' for a in (
    "--enable-triton-backend", "--cuda-malloc", "--cuda-stream", "--pin-shared-memory", "--lowvram", "--highvram",
    "--fast-fp16", "--force-fp32", "--fp32-vae", "--sage", "--flash", "--xformers", "--disable-sage",
    "--disable-flash", "--disable-xformers", "--expandable-segments", "--reserve-vram"))
CMD_ARGS = 'parser.add_argument("--port")\nparser.add_argument("--api")\nparser.add_argument("--ckpt-dir")\n'
GPU = [{"name": "NVIDIA GeForce RTX 4070", "sm": 8.9}]


def write(path, text=""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


class NeoBase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        write(os.path.join(self.root, "backend", "args.py"), NEO_ARGS)
        write(os.path.join(self.root, "modules", "cmd_args.py"), CMD_ARGS)
        self.sp = os.path.join(self.root, "venv", "Lib", "site-packages")
        write(os.path.join(self.root, "venv", "Scripts", "python.exe"))
        os.makedirs(self.sp)
        self.install("triton", "comfy_kitchen")
        self.cfg = dict(cm.DEFAULT_CONFIG, webui_branch="neo2", webui_root=self.root)
        p = mock.patch.object(cc, "gpu_info", lambda: list(GPU))
        p.start()
        self.addCleanup(p.stop)

    def install(self, *pkgs):
        for p in pkgs:
            os.makedirs(os.path.join(self.sp, p), exist_ok=True)

    def args(self, **over):
        return cm.build_commandline_args(dict(self.cfg, **over), self.root).split()


class SmartArgsTest(NeoBase):
    def test_untouched_config_gets_speed_args(self):
        self.assertIn("--enable-triton-backend", self.args())
        self.assertNotIn("--cuda-malloc", self.args(), "实测不提速，还可能不稳定")
        shutil.rmtree(os.path.join(self.sp, "triton"))
        self.assertNotIn("--enable-triton-backend", self.args(), "没装 triton 不加")

    def test_new_torch_does_not_need_triton(self):
        """CUDA 13 的 torch 用得上自带内核，实测开不开 Triton 一样快，就不加、也不提醒"""
        for tag, want in (("2.14.0+cu130", False), ("2.11.0+cu128", True), ("2.9.0+cu126", True), ("2.9.0", True)):
            d = os.path.join(self.sp, f"torch-{tag}.dist-info")
            os.makedirs(d)
            self.assertEqual("--enable-triton-backend" in self.args(), want, tag)
            ids = [h["id"] for h in lt.hints(dict(self.cfg, extra_args="--disable-sage"))]
            self.assertEqual("neo_triton" in ids, want, tag)
            os.rmdir(d)

    def test_user_changes_win_completely(self):
        for over in ({"extra_args": "--disable-sage"}, {"vram_mode": "low"}, {"vae_precision": "fp32"},
                     {"reserve_vram_gb": "2"}, {"install_sage": True}, {"extra_args": "--cuda-stream"}):
            args = self.args(**over)
            self.assertNotIn("--enable-triton-backend", args, over)

    def test_non_perf_settings_do_not_count(self):
        for over in ({"port": "7861"}, {"enable_api": True}, {"theme": "dark"}, {"extra_args": "--ckpt-dir D:/m"},
                     {"gpu_device_id": "0"}, {"comfy_sage": True}, {"always_offload_from_vram": True}):
            self.assertIn("--enable-triton-backend", self.args(**over), over)

    def test_off_amd_no_gpu_old_version(self):
        self.assertNotIn("--enable-triton-backend", self.args(smart_args="off"))
        self.assertNotIn("--enable-triton-backend", self.args(gpu_backend="rocm"))
        with mock.patch.object(cc, "gpu_info", lambda: []):
            self.assertNotIn("--enable-triton-backend", self.args())
        write(os.path.join(self.root, "backend", "args.py"), 'parser.add_argument("--lowvram")')
        self.assertNotIn("--enable-triton-backend", self.args())

    def test_preview_shows_what_will_really_run(self):
        self.assertEqual(cm.shown_args(self.cfg).split(), self.args())
        self.assertIn("--enable-triton-backend", cm.shown_args(self.cfg))
        self.assertNotIn("--enable-triton-backend", cm.shown_args(dict(self.cfg, webui_root="Z:/没有这个目录")))

    def test_without_root_nothing_is_guessed(self):
        self.assertNotIn("--enable-triton-backend", cm.build_commandline_args(self.cfg).split())

    def test_blocked_until_environment_changes(self):
        self.cfg["safe_launch"] = {"sig": lt.launch_sig(self.cfg, self.root), "block_auto": True, "dropped": ""}
        self.assertNotIn("--enable-triton-backend", self.args())
        os.makedirs(os.path.join(self.sp, "torch-2.12.0.dist-info"))
        self.assertIn("--enable-triton-backend", self.args(), "换了 torch 就再试")


class SafeCfgTest(NeoBase):
    def safe(self, **over):
        cfg, dropped = lt.safe_cfg(dict(self.cfg, **over), self.root)
        return (cm.build_commandline_args(cfg, self.root).split() if cfg else None), dropped

    def test_drops_speed_keeps_the_rest(self):
        args, dropped = self.safe(port="7861", enable_api=True, cuda_malloc=True, fast_fp16=True, vram_mode="high",
                                  extra_args='--cuda-stream --ckpt-dir "D:/my models" --disable-sage')
        self.assertEqual(args, ["--api", "--device-id", "0", "--port", "7861",
                                "--ckpt-dir", '"D:/my', 'models"', "--disable-sage"])
        for a in ("--cuda-stream", "--cuda-malloc", "--fast-fp16", "--highvram"):
            self.assertIn(a, dropped)

    def test_low_vram_is_kept(self):
        args, _ = self.safe(vram_mode="low", fast_fp16=True)
        self.assertIn("--lowvram", args)

    def test_installed_attention_libs_are_disabled(self):
        self.install("sageattention")
        args, _ = self.safe(cuda_malloc=True)
        self.assertIn("--disable-sage", args)
        self.assertNotIn("--disable-flash", args)

    def test_nothing_to_drop(self):
        self.assertEqual(lt.safe_cfg(dict(self.cfg, smart_args="off"), self.root), (None, []))

    def test_does_not_touch_the_original(self):
        cfg = dict(self.cfg, cuda_malloc=True, extra_args="--cuda-stream")
        before = dict(cfg)
        lt.safe_cfg(cfg, self.root)
        self.assertEqual(cfg, before)

    def test_flag_named_in_the_error_is_dropped(self):
        """真机测出来的：WebUI 报「不认识 --xxx」，稳妥参数里还留着它，重试照样失败"""
        cfg = dict(self.cfg, extra_args="--my-ext-flag 3 --ckpt-dir D:/m --port-x=1")
        err = "usage: launch.py\nlaunch.py: error: unrecognized arguments: --my-ext-flag 3 --port-x=1\n"
        safe, dropped = lt.safe_cfg(cfg, self.root, err)
        self.assertEqual(safe["extra_args"], "--ckpt-dir D:/m")
        self.assertIn("--my-ext-flag 3", dropped)
        self.assertIn("--my-ext-flag", lt.safe_cfg(cfg, self.root)[0]["extra_args"], "没点名就不动，可能是扩展加的参数")
        self.assertEqual(lt.blamed_flags("x: error: argument --ckpt-dir: expected one argument"), {"--ckpt-dir"})
        self.assertEqual(lt.blamed_flags("main.py: error: argument -a/--abc: invalid int value: 'z'"), {"-a", "--abc"})
        self.assertEqual(lt.blamed_flags("RuntimeError: boom"), set())

    def test_worth_retry(self):
        self.assertFalse(lt.worth_retry("RuntimeError: Couldn't install torch."))
        self.assertFalse(lt.worth_retry("The NVIDIA driver on your system is too old"))
        self.assertTrue(lt.worth_retry("RuntimeError: CUDA error: out of memory"))
        self.assertEqual(lt.args_error("usage: x\nlaunch.py: error: unrecognized arguments: --foo\n"),
                         "error: unrecognized arguments: --foo")


class ArgSetsTest(NeoBase):
    def test_recommended_fixes_slow_settings_and_keeps_user_args(self):
        cfg = dict(self.cfg, precision_mode="fp32", vae_precision="fp32", vram_mode="low",
                   extra_args="--disable-sage --ckpt-dir D:/m")
        ch = lt.recommended_changes(cfg, self.root, 24000)
        self.assertEqual(ch, {"precision_mode": "auto", "vram_mode": "auto",
                              "extra_args": "--disable-sage --ckpt-dir D:/m --enable-triton-backend"})
        self.assertEqual(lt.recommended_changes(dict(cfg, **ch), self.root, 24000), {}, "再点一次没有可改的")

    def test_recommended_keeps_lowvram_on_small_cards(self):
        self.assertNotIn("vram_mode", lt.recommended_changes(dict(self.cfg, vram_mode="low"), self.root, 6000))

    def test_default_clears_perf_only(self):
        cfg = dict(self.cfg, port="7861", enable_api=True, cuda_malloc=True, vae_precision="fp32", smart_args="off",
                   extra_args='--disable-sage --ckpt-dir "D:/my models"')
        ch = lt.default_changes(cfg)
        self.assertEqual(ch, {"cuda_malloc": False, "vae_precision": "auto", "smart_args": "auto",
                              "extra_args": '--ckpt-dir "D:/my models"'})
        after = dict(cfg, **ch)
        self.assertFalse(lt.user_tuned(after))
        self.assertEqual(lt.default_changes(after), {})

    def test_arg_sets_preview(self):
        s = lt.arg_sets(dict(self.cfg, precision_mode="fp32"), 24000)
        self.assertEqual(s["recommended"]["removed"], ["--force-fp32"])
        self.assertEqual(s["recommended"]["added"], ["--enable-triton-backend"])
        self.assertEqual(s["default"]["added"], ["--enable-triton-backend"], "回到默认 = 又由启动器自动加")

    def test_hint_after_failed_launch(self):
        cfg = dict(self.cfg, fast_fp16=True)
        cfg["safe_launch"] = {"sig": lt.launch_sig(cfg, self.root), "block_auto": False, "dropped": "--fast-fp16"}
        self.assertEqual([h["id"] for h in lt.hints(cfg)], ["safe_launch", "neo_triton"])
        self.assertEqual(lt.hints(dict(cfg, fast_fp16=False)), [], "用户改过就不再提")


class ComfyArgsTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        write(os.path.join(self.root, "main.py"))
        write(os.path.join(self.root, "nodes.py"))
        write(os.path.join(self.root, "comfy", "cli_args.py"),
              'parser.add_argument("--lowvram")\nparser.add_argument("--preview-method")\n')
        self.cfg = dict(cm.DEFAULT_CONFIG, webui_branch="comfyui", webui_root=self.root, comfy_enable_manager=False)

    def test_removed_flag_is_dropped_with_note(self):
        notes = []
        self.assertNotIn("--normalvram", cm.build_comfy_args(dict(self.cfg, vram_mode="normal"), notes))
        self.assertTrue(notes and "--normalvram" in notes[0])
        self.assertIn("--lowvram", cm.build_comfy_args(dict(self.cfg, vram_mode="low")))

    def test_unknown_extra(self):
        cfg = dict(self.cfg, extra_args="--preview-method auto --typo-flag 3")
        self.assertEqual(lt.unknown_extra(cfg), ["--typo-flag"])
        self.assertIn("--typo-flag", cm.build_comfy_args(cfg), "用户自己写的不擅自删，只提示")
        safe, dropped = lt.safe_cfg(cfg, self.root)
        self.assertEqual(safe["extra_args"], "--preview-method auto")
        self.assertEqual(dropped, ["--typo-flag 3"])


class RetryLaunchTest(unittest.TestCase):
    """真的 LauncherApi（临时配置）+ InstanceRunner + 真进程：带某个参数就崩，看会不会自动换稳妥参数起来"""

    MAIN = """import json, sys, time
print('ARGS=' + json.dumps(sys.argv[1:]), flush=True)
MODE = {mode!r}
if '--boom' in sys.argv or '--fast' in sys.argv or MODE == 'always':
    if MODE == 'argparse':
        print('main.py: error: unrecognized arguments: --boom', flush=True); sys.exit(2)
    if MODE == 'driver':
        print('RuntimeError: The NVIDIA driver on your system is too old', flush=True); sys.exit(1)
    if MODE == 'silent':
        sys.exit(3221225477)
    if MODE == 'slow':
        time.sleep(30)
    raise RuntimeError('boom')
print('To see the GUI go to: http://127.0.0.1:8199', flush=True)
time.sleep(3)
"""

    def setUp(self):
        import pip_history as ph
        import process_manager as pmgr
        import webview_api as wa
        from test_diagnose import fake_api, make_cfg
        self.pmgr = pmgr
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for target, name, value in ((cm, "CONFIG_PATH", os.path.join(self.tmp, "launcher_config.json")),
                                    (cm, "write_theme_file", lambda cfg: None),
                                    (ph, "HISTORY_DIR", os.path.join(self.tmp, "pip_history")),
                                    (wa, "_library_launch_extras", lambda *a: None),
                                    (pmgr, "find_listening_pid", lambda port: None),
                                    (pmgr.webbrowser, "open", lambda url: None)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.comfy = os.path.join(self.tmp, "ComfyUI")
        write(os.path.join(self.comfy, "nodes.py"))
        write(os.path.join(self.comfy, "comfy", "cli_args.py"),
              'parser.add_argument("--fast")\nparser.add_argument("--preview-method")\n')
        cfg = make_cfg([{"id": "cf", "name": "Comfy", "webui_root": self.comfy, "webui_branch": "comfyui",
                         "custom_python_path": sys.executable, "launch_args_migrated": True}], "cf")
        cfg["comfy_bridge"] = cfg["diag_comfy_bridge"] = cfg["send_bridge"] = False
        cfg["auto_open_browser_on_ready"] = False
        self.api = fake_api(cfg)
        self.api._emit = lambda scope, type_, **k: self.api.events.append((scope, type_, k))
        self.api._spawn = lambda fn, name=None: threading.Thread(target=fn, daemon=True).start()

    def launch(self, mode="crash", on_status=None, **changes):
        write(os.path.join(self.comfy, "main.py"), self.MAIN.format(mode=mode))
        if changes:
            self.api.instance_config_update("cf", changes)
        self.api.events.clear()
        r = self.pmgr.InstanceRunner(self.api, "cf")
        self.addCleanup(r.stop)
        self.assertTrue(r.start(self.comfy).get("ok"))
        t0 = time.time()
        while r.state not in ("ready", "stopped") and time.time() - t0 < 40:
            if on_status:
                on_status(r)
            time.sleep(0.02)
        time.sleep(0.6)
        self.text = "".join(k.get("text", "") for s, t, k in self.api.events if t == "log")
        self.runs = [json.loads(ln[5:]) for ln in self.text.splitlines() if ln.startswith("ARGS=")]
        return r

    def states(self):
        return [k["running"] for s, t, k in self.api.events if s == "launch" and t == "state"]

    def test_bad_user_arg_falls_back_and_settings_stay(self):
        r = self.launch(extra_args="--boom --preview-method auto")
        self.assertEqual(r.state, "ready", self.text)
        self.assertIn("稳妥参数", r.status_text)
        self.assertEqual(len(self.runs), 2)
        self.assertIn("--boom", self.runs[0])
        self.assertEqual(self.runs[1][-2:], ["--preview-method", "auto"])
        self.assertNotIn("--boom", self.runs[1])
        self.assertNotIn(False, self.states(), "重试期间界面不能闪成「没在运行」")
        self.assertNotIn("启动失败", self.text)
        self.assertEqual(cm.find_instance(self.api.cfg, "cf")["extra_args"], "--boom --preview-method auto")

    def test_wrong_user_arg_does_not_block_auto_speedup(self):
        with mock.patch.object(lt, "auto_args", lambda cfg, root: ["--enable-triton-backend"]):
            self.launch(extra_args="--boom")
        rec = cm.instance_cfg(self.api.cfg, "cf")["safe_launch"]
        self.assertEqual((rec["block_auto"], rec["dropped"]), (False, "--boom"))
        self.assertIn("填错的参数", self.text)

    def test_stop_while_retrying_leaves_nothing_behind(self):
        """正在准备重试时点停止 / 退出：不能再拉起一个没人管的进程"""
        real, entered, started = self.pmgr.InstanceRunner._spawn_comfy, threading.Event(), []

        def spawn(r, *a):
            if r.retrying:
                entered.set()
                time.sleep(.6)
            res = real(r, *a)
            started.append((r.retrying, res.get("ok")))
            return res
        self.patch_spawn = mock.patch.object(self.pmgr.InstanceRunner, "_spawn_comfy", spawn)
        self.patch_spawn.start()
        self.addCleanup(self.patch_spawn.stop)
        write(os.path.join(self.comfy, "main.py"), self.MAIN.format(mode="crash"))
        self.api.instance_config_update("cf", {"extra_args": "--boom"})
        r = self.pmgr.InstanceRunner(self.api, "cf")
        self.assertTrue(r.start(self.comfy).get("ok"))
        self.assertTrue(entered.wait(30))
        r.stop()
        self.assertFalse(r.running())
        self.assertEqual([ok for again, ok in started if again], [False])

    def test_perf_switch_records_hint_then_clears(self):
        self.launch(comfy_fast=True)
        cfg = cm.instance_cfg(self.api.cfg, "cf")
        self.assertEqual(cfg["safe_launch"]["dropped"], "--fast")
        self.assertIn("safe_launch", [h["id"] for h in lt.hints(cfg)])
        r = self.launch(comfy_fast=False)
        self.assertEqual((r.state, len(self.runs)), ("ready", 1))
        self.assertFalse((cm.find_instance(self.api.cfg, "cf")["safe_launch"] or {}).get("dropped"))

    def test_argparse_error_and_silent_crash(self):
        for mode in ("argparse", "silent"):
            r = self.launch(mode, extra_args="--boom")
            self.assertEqual((r.state, len(self.runs)), ("ready", 2), mode + self.text)

    def test_still_broken_reports_once(self):
        r = self.launch("always", extra_args="--boom")
        self.assertEqual((r.state, len(self.runs)), ("stopped", 2))
        self.assertIn("多半不是启动参数的问题", self.text)
        self.assertEqual(self.text.count("[启动器] 启动失败"), 1)
        self.assertEqual(self.states()[-1], False)

    def test_driver_problem_and_plain_args_do_not_retry(self):
        self.launch("driver", extra_args="--boom")
        self.assertEqual(len(self.runs), 1)
        self.launch("always", extra_args="")
        self.assertEqual(len(self.runs), 1, "本来就没带加速参数，没什么可换的")

    def test_user_stop_does_not_retry(self):
        def stop(r):
            if any("ARGS=" in k.get("text", "") for s, t, k in self.api.events if t == "log"):
                r.stop()
        r = self.launch("slow", on_status=stop, extra_args="--boom")
        time.sleep(1)
        self.assertEqual((r.state, len(self.runs), r.running()), ("stopped", 1, False))

    def test_stop_during_retry(self):
        real = self.pmgr.InstanceRunner._spawn_comfy

        def spawn(runner, *a):
            res = real(runner, *a)
            if runner.retrying:
                runner.stop()
            return res
        with mock.patch.object(self.pmgr.InstanceRunner, "_spawn_comfy", spawn):
            r = self.launch(extra_args="--boom")
        time.sleep(0.5)
        self.assertEqual((r.state, r.running(), r.proc), ("stopped", False, None))


@unittest.skipUnless(os.name == "nt", "webui.bat 只在 Windows 上有")
class ForgeRetryTest(RetryLaunchTest):
    """Forge Neo：走 webui.bat（结尾有 pause，崩了返回码也可能是 0），启动器自动加的参数引起的失败"""

    def setUp(self):
        super().setUp()
        self.forge = os.path.join(self.tmp, "forge")
        write(os.path.join(self.forge, "backend", "args.py"), NEO_ARGS)
        write(os.path.join(self.forge, "modules", "cmd_args.py"), CMD_ARGS)
        write(os.path.join(self.forge, "webui.py"))
        write(os.path.join(self.forge, "venv", "Scripts", "python.exe"))
        for pkg in ("triton", "comfy_kitchen"):
            os.makedirs(os.path.join(self.forge, "venv", "Lib", "site-packages", pkg))
        write(os.path.join(self.forge, "webui.bat"),
              '@echo off\n%PYTHON% launch.py %COMMANDLINE_ARGS%\npause\nexit /b 0\n')
        self.api.instance_config_update("cf", {"webui_branch": "neo2", "webui_root": self.forge})
        for target, name, value in ((cc, "gpu_info", lambda: list(GPU)),
                                    (cm, "venv_is_definitely_broken", lambda d: False)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def forge_launch(self, bad, **changes):
        write(os.path.join(self.forge, "launch.py"),
              "import json, sys, time\nprint('ARGS=' + json.dumps(sys.argv[1:]), flush=True)\n"
              f"if {bad!r} in sys.argv: raise RuntimeError('boom')\n"
              "print('Running on local URL:  http://127.0.0.1:7899', flush=True)\ntime.sleep(3)\n")
        self.api.instance_config_update("cf", changes)
        self.api.events.clear()
        r = self.pmgr.InstanceRunner(self.api, "cf")
        self.addCleanup(r.stop)
        res = r.start(self.forge)
        self.assertTrue(res.get("ok"), res)
        t0 = time.time()
        while r.state not in ("ready", "stopped") and time.time() - t0 < 40:
            time.sleep(0.02)
        time.sleep(0.6)
        self.text = "".join(k.get("text", "") for s, t, k in self.api.events if t == "log")
        self.runs = [json.loads(ln[5:]) for ln in self.text.splitlines() if ln.startswith("ARGS=")]
        return r

    def test_auto_arg_breaks_then_is_remembered(self):
        r = self.forge_launch("--enable-triton-backend", port="7899")
        self.assertEqual((r.state, len(self.runs)), ("ready", 2), self.text)
        self.assertIn("--enable-triton-backend", self.runs[0])
        self.assertNotIn("--enable-triton-backend", self.runs[1])
        self.assertIn("7899", self.runs[1])
        self.assertIn("以后不再自动加", self.text)
        r.stop()
        r = self.forge_launch("--enable-triton-backend", port="7899")
        self.assertEqual((r.state, len(self.runs)), ("ready", 1), "第二次直接就能起来，不再先失败一遍")

    def test_silent_exit_is_reported_as_failure(self):
        """两次都一声不吭地退出、返回码 0：不能说成「已正常退出」"""
        write(os.path.join(self.forge, "webui.bat"), "@echo off\npause\nexit /b 0\n")
        self.api.instance_config_update("cf", {"port": "7899"})
        r = self.pmgr.InstanceRunner(self.api, "cf")
        r.start(self.forge)
        t0 = time.time()
        while r.state != "stopped" and time.time() - t0 < 30:
            time.sleep(0.02)
        self.assertIn("启动失败", r.status_text)

    def test_user_args_only(self):
        r = self.forge_launch("--cuda-stream", port="7899", extra_args="--cuda-stream")
        self.assertEqual((r.state, len(self.runs)), ("ready", 2), self.text)
        self.assertNotIn("--enable-triton-backend", self.runs[0], "用户改过，就不再自动加")
        self.assertEqual(cm.find_instance(self.api.cfg, "cf")["extra_args"], "--cuda-stream")


# 上面继承只是为了共用 setUp，父类的用例不重复跑
for _n in [n for n in dir(RetryLaunchTest) if n.startswith("test_")]:
    setattr(ForgeRetryTest, _n, None)


if __name__ == "__main__":
    unittest.main()
