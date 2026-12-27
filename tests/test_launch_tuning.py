# -*- coding: utf-8 -*-
"""launch_tuning：Triton 自动档、原启动脚本加速参数搬运、降速提示、追加参数快捷预设"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app"))

import config_manager as cm  # noqa: E402
import launch_tuning as lt  # noqa: E402

CLI_NEW = 'parser.add_argument("--enable-triton-backend", action="store_true")\n' \
          'parser.add_argument("--disable-triton-backend", action="store_true")\n' \
          'parser.add_argument("--disable-dynamic-vram", action="store_true")\n' \
          'parser.add_argument("--use-sage-attention", action="store_true")\n' \
          'parser.add_argument("--fast", nargs="*")\n' \
          'parser.add_argument("--preview-method", type=str)\n'
CLI_OLD = 'parser.add_argument("--preview-method", type=str)\n'


def write(path, text=""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


class _Comfy(unittest.TestCase):
    """官方便携包的样子：root/{python_embeded, ComfyUI/main.py, run_nvidia_gpu.bat}"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = self.tmp.name
        self.comfy = os.path.join(self.root, "ComfyUI")
        write(os.path.join(self.comfy, "main.py"))
        write(os.path.join(self.comfy, "nodes.py"))
        self.cli(CLI_NEW)
        self.py = os.path.join(self.root, "python_embeded", "python.exe")
        write(self.py)
        self.cfg = dict(cm.DEFAULT_CONFIG, webui_branch="comfyui", webui_root=self.root, comfy_enable_manager=False)

    def cli(self, text):
        write(os.path.join(self.comfy, "comfy", "cli_args.py"), text)
        lt._DECLARES_CACHE.clear()

    def install(self, pkg):
        os.makedirs(os.path.join(self.root, "python_embeded", "Lib", "site-packages", pkg), exist_ok=True)


class TritonAutoTest(_Comfy):
    def test_layout_is_recognised(self):
        self.assertEqual(lt.comfy_env(self.cfg), (self.comfy, self.py))

    def test_auto_needs_package_and_flag(self):
        self.assertIsNone(lt.comfy_triton_arg(self.cfg), "没装 triton 不加")
        self.install("triton")
        self.assertEqual(lt.comfy_triton_arg(self.cfg), lt.TRITON_FLAG)
        self.assertIn(lt.TRITON_FLAG, cm.build_comfy_args(self.cfg))
        self.cli(CLI_OLD)
        self.assertIsNone(lt.comfy_triton_arg(self.cfg), "老版本 ComfyUI 不认这个参数，加了会启动失败")
        self.assertNotIn(lt.TRITON_FLAG, cm.build_comfy_args(self.cfg))

    def test_new_torch_does_not_need_it(self):
        """CUDA 13 的 torch 自带内核能用，Triton 开不开一样快：自动档不加、不提醒，手动选「开」照加"""
        self.install("triton")
        self.install("torch-2.11.0+cu130.dist-info")
        self.assertIsNone(lt.comfy_triton_arg(self.cfg))
        self.assertNotIn("triton_off", [h["id"] for h in lt.hints(dict(self.cfg, comfy_triton_backend="off"))])
        self.assertEqual(lt.comfy_triton_arg(dict(self.cfg, comfy_triton_backend="on")), lt.TRITON_FLAG)

    def test_off_and_on(self):
        self.install("triton")
        self.cfg["comfy_triton_backend"] = "off"
        self.assertNotIn(lt.TRITON_FLAG, cm.build_comfy_args(self.cfg))
        self.cfg["comfy_triton_backend"] = "on"
        self.assertIn(lt.TRITON_FLAG, cm.build_comfy_args(self.cfg))
        self.cli(CLI_OLD)
        self.assertNotIn(lt.TRITON_FLAG, cm.build_comfy_args(self.cfg), "选了开，本体不认也不能硬加")

    def test_user_extra_args_win(self):
        self.install("triton")
        self.cfg["extra_args"] = "--enable-triton-backend"
        self.assertEqual(cm.build_comfy_args(self.cfg).count(lt.TRITON_FLAG), 1, "用户自己写了就不重复加")
        self.cfg["extra_args"] = "--disable-triton-backend"
        self.assertNotIn(lt.TRITON_FLAG, cm.build_comfy_args(self.cfg))

    def test_amd_never(self):
        self.install("triton")
        self.cfg["gpu_backend"] = "rocm"
        self.assertIsNone(lt.comfy_triton_arg(self.cfg))

    def test_old_config_without_key_means_auto(self):
        self.install("triton")
        del self.cfg["comfy_triton_backend"]
        self.assertEqual(lt.comfy_triton_arg(self.cfg), lt.TRITON_FLAG)

    def test_key_is_per_instance(self):
        self.assertIn("comfy_triton_backend", cm.INSTANCE_KEYS)
        self.assertIn("launch_args_migrated", cm.INSTANCE_KEYS)


class ParseTest(unittest.TestCase):
    def test_comfy_bat(self):
        bat = "@echo off\r\nrem .\\python_embeded\\python.exe -s ComfyUI\\main.py --cpu\r\n" \
              ".\\python_embeded\\python.exe -s ComfyUI\\main.py --windows-standalone-build --fast fp16_accumulation " \
              "--use-sage-attention %*\r\npause\r\n"
        self.assertEqual(lt.comfy_bat_args(bat),
                         ["--windows-standalone-build", "--fast", "fp16_accumulation", "--use-sage-attention"])
        self.assertEqual(lt.comfy_bat_args("echo hi\npause\n"), [])
        for tail in ("> run.log 2>&1", "2>err.txt", "|| pause", "& pause", ">>a.log"):
            self.assertEqual(lt.comfy_bat_args("python -s main.py --port 81 --fast " + tail), ["--port", "81", "--fast"], tail)
        self.assertEqual(lt.comfy_bat_args('python main.py --output-directory "D:\\a & b" --fast'),
                         ["--output-directory", '"D:\\a & b"', "--fast"])

    def test_webui_bat_last_assignment_wins(self):
        bat = "@echo off\nset PYTHON=\nREM set COMMANDLINE_ARGS=--lowvram\n" \
              "set COMMANDLINE_ARGS=--xformers\nset COMMANDLINE_ARGS=%COMMANDLINE_ARGS% --sage --cuda-stream\n" \
              "call webui.bat\n"
        self.assertEqual(lt.webui_bat_args(bat), ["--sage", "--cuda-stream"])
        self.assertEqual(lt.webui_bat_args('set "COMMANDLINE_ARGS=--cuda-malloc --port 7861"\n'),
                         ["--cuda-malloc", "--port", "7861"])
        self.assertEqual(lt.webui_bat_args("set COMMANDLINE_ARGS=\n"), [])

    def test_group_flags(self):
        self.assertEqual(lt.group_flags(["x", "--fast", "a", "b", "--lowvram"]),
                         [("--fast", ["a", "b"]), ("--lowvram", [])])


class MigrateTest(unittest.TestCase):
    def test_comfy_speed_flags_only(self):
        cfg = dict(cm.DEFAULT_CONFIG, webui_branch="comfyui")
        got = lt.migrate_comfy(["--windows-standalone-build", "--use-sage-attention", "--fast", "--lowvram",
                                "--enable-triton-backend", "--listen", "0.0.0.0", "--port", "8190"], cfg)
        self.assertEqual(got, {"comfy_sage": True, "comfy_fast": True, "comfy_triton_backend": "on"},
                         "只搬加速参数：显存模式、监听、端口这些不碰")

    def test_comfy_partial_fast_goes_to_extra(self):
        cfg = dict(cm.DEFAULT_CONFIG, webui_branch="comfyui", extra_args="--preview-method auto")
        got = lt.migrate_comfy(["--fast", "fp16_accumulation", "--force-channels-last"], cfg)
        self.assertEqual(got, {"extra_args": "--preview-method auto --fast fp16_accumulation --force-channels-last"})

    def test_does_not_override_user_choices(self):
        cfg = dict(cm.DEFAULT_CONFIG, webui_branch="comfyui", comfy_triton_backend="off", comfy_sage=True,
                   extra_args="--force-channels-last")
        self.assertEqual(lt.migrate_comfy(["--enable-triton-backend", "--use-sage-attention",
                                           "--force-channels-last"], cfg), {})

    def test_webui_by_branch(self):
        tokens = ["--xformers", "--sage", "--pin-shared-memory", "--cuda-stream", "--fast-fp16", "--api",
                  "--ckpt-dir", "D:\\models", "--medvram"]
        neo2 = lt.migrate_webui(tokens, dict(cm.DEFAULT_CONFIG, webui_branch="neo2"))
        self.assertEqual(neo2, {"install_xformers": True, "install_sage": True, "pin_shared_memory": True,
                                "fast_fp16": True, "extra_args": "--cuda-stream"})
        classic = lt.migrate_webui(tokens, dict(cm.DEFAULT_CONFIG, webui_branch="classic"))
        self.assertEqual(classic, {"install_xformers": True, "extra_args": "--pin-shared-memory --cuda-stream"},
                         "Classic 没有 --sage / --fast-fp16 的开关，不能搬；--pin-shared-memory 没有勾选框，放追加参数")

    def test_describe(self):
        text = lt.describe({"comfy_sage": True, "extra_args": "--cuda-stream"})
        self.assertIn("Sage-Attention", text)
        self.assertIn("--cuda-stream", text)


class _FakeApi:
    def __init__(self, ok=True):
        self.calls, self.ok = [], ok

    def instance_config_update(self, iid, changes):
        self.calls.append((iid, dict(changes)))
        return {"ok": self.ok}


class OnLaunchTest(_Comfy):
    def bat(self, text):
        write(os.path.join(self.root, "run_nvidia_gpu.bat"), text)

    def test_migrates_once(self):
        self.bat(".\\python_embeded\\python.exe -s ComfyUI\\main.py --windows-standalone-build --use-sage-attention\n")
        api, logs = _FakeApi(), []
        lt.on_launch(api, "i1", self.cfg, self.root, logs.append)
        self.assertEqual(api.calls, [("i1", {"comfy_sage": True, "launch_args_migrated": True})])
        self.assertTrue(self.cfg["comfy_sage"], "这次启动就要生效")
        self.assertIn("--use-sage-attention", cm.build_comfy_args(self.cfg))
        self.assertIn("Sage-Attention", "".join(logs))
        # 用户之后关掉了：再启动不能又被打开
        self.cfg["comfy_sage"] = False
        lt.on_launch(api, "i1", self.cfg, self.root, logs.append)
        self.assertEqual(len(api.calls), 1)
        self.assertFalse(self.cfg["comfy_sage"])

    def test_nothing_to_migrate_still_marks_done(self):
        api, logs = _FakeApi(), []
        lt.on_launch(api, "i1", self.cfg, self.root, logs.append)
        self.assertEqual(api.calls, [("i1", {"launch_args_migrated": True})])
        self.assertEqual(logs, [])

    def test_save_failure_changes_nothing_this_launch(self):
        self.bat("python main.py --use-sage-attention\n")
        logs = []
        lt.on_launch(_FakeApi(ok=False), "i1", self.cfg, self.root, logs.append)
        self.assertFalse(self.cfg["comfy_sage"])
        self.assertEqual(logs, [])

    def test_triton_auto_is_announced(self):
        self.install("triton")
        logs = []
        lt.on_launch(_FakeApi(), "i1", self.cfg, self.root, logs.append)
        self.assertIn("--enable-triton-backend", "".join(logs))

    def test_webui_reads_bak_of_cleared_bat(self):
        with tempfile.TemporaryDirectory() as root:
            write(os.path.join(root, "webui-user.bat"), "set COMMANDLINE_ARGS=--xformers\ncall webui.bat\n")
            write(os.path.join(root, "webui.settings.bat"), "set COMMANDLINE_ARGS=\n")
            write(os.path.join(root, "webui.settings.bat.bak"), "set COMMANDLINE_ARGS=--cuda-stream --sage\n")
            cfg = dict(cm.DEFAULT_CONFIG, webui_branch="neo2", webui_root=root)
            api = _FakeApi()
            lt.on_launch(api, "w1", cfg, root, lambda s: None, ["webui.settings.bat"])
            self.assertEqual(api.calls[0][1], {"install_xformers": True, "install_sage": True,
                                               "extra_args": "--cuda-stream", "launch_args_migrated": True})


class HintsTest(_Comfy):
    def ids(self, cfg, vram=24576):
        return [h["id"] for h in lt.hints(cfg, vram)]

    def test_clean_config_has_no_hints(self):
        self.assertEqual(self.ids(self.cfg), [])

    def test_comfy(self):
        self.install("triton")
        self.install("sageattention")
        cfg = dict(self.cfg, comfy_triton_backend="off", vram_mode="no_vram", precision_mode="fp32",
                   vae_precision="cpu")
        self.assertEqual(self.ids(cfg), ["triton_off", "sage_unused", "vram_low", "fp32", "vae_cpu"])
        self.assertEqual(self.ids(dict(cfg, vram_mode="low")), ["triton_off", "sage_unused", "fp32", "vae_cpu"],
                         "ComfyUI 开着动态显存时 --lowvram 不起作用，不报")
        self.assertEqual(self.ids(cfg, vram=8192), ["triton_off", "sage_unused", "fp32"], "8G 显卡开低显存是对的")
        self.assertEqual(self.ids(cfg, vram=0), ["triton_off", "sage_unused", "fp32"], "查不到显存就不猜")

    def test_fix_is_applicable(self):
        self.install("triton")
        cfg = dict(self.cfg, comfy_triton_backend="off", vram_mode="cpu")
        for h in lt.hints(cfg, 12282):
            self.assertTrue(set(h["fix"]) <= set(cm.INSTANCE_KEYS), h)
            cfg.update(h["fix"])
        self.assertEqual(self.ids(cfg, 12282), [])

    def test_forge(self):
        neo2 = dict(cm.DEFAULT_CONFIG, webui_branch="neo2", vram_mode="low")
        self.assertEqual(self.ids(neo2, 16376), ["vram_low"])
        classic = dict(cm.DEFAULT_CONFIG, webui_branch="classic", always_offload_from_vram=True)
        self.assertEqual(self.ids(classic, 12282), ["always_offload"])
        self.assertEqual(self.ids(classic, 6144), [])


class PresetsTest(_Comfy):
    def test_comfy_filtered_by_cli_args(self):
        args = [p["arg"] for p in lt.extra_presets(self.cfg)]
        self.assertEqual(args, ["--enable-triton-backend", "--disable-dynamic-vram", "--preview-method auto"],
                         "这份 cli_args 里没声明的（--disable-smart-memory、--cache-none）不给")
        self.cli(CLI_OLD)
        self.assertEqual([p["arg"] for p in lt.extra_presets(self.cfg)], ["--preview-method auto"])

    def test_webui(self):
        with tempfile.TemporaryDirectory() as root:
            cfg = dict(cm.DEFAULT_CONFIG, webui_branch="neo2", webui_root=root)
            self.assertEqual([p["arg"] for p in lt.extra_presets(cfg)], [lt.TRITON_FLAG, "--cuda-stream", "--disable-smart-memory"],
                             "新版 Neo 的锁页内存有勾选框，不重复给")
            cfg["webui_branch"] = "classic"
            self.assertIn("--pin-shared-memory", [p["arg"] for p in lt.extra_presets(cfg)])

    def test_every_preset_has_text(self):
        for p in lt._COMFY_PRESETS + lt._WEBUI_PRESETS:
            self.assertTrue(p[0].startswith("--") and p[1] and p[2])


class RealLaunchTest(unittest.TestCase):
    """走一遍真的启动流程：真的 LauncherApi（临时配置）+ InstanceRunner.start，真起一个「ComfyUI」进程，
    看它实际收到的命令行，以及搬过来的参数有没有存进实例配置。"""

    def setUp(self):
        import json
        import shutil
        import subprocess
        import threading
        from unittest import mock
        import pip_history as ph
        import process_manager as pmgr
        import webview_api as wa
        from test_diagnose import fake_api, make_cfg
        self.json, self.pmgr, self.wa, self.mock, self.threading = json, pmgr, wa, mock, threading
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for target, name, value in ((cm, "CONFIG_PATH", os.path.join(self.tmp, "launcher_config.json")),
                                    (cm, "write_theme_file", lambda cfg: None),
                                    (ph, "HISTORY_DIR", os.path.join(self.tmp, "pip_history"))):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        # 官方便携包的样子：<tmp>/{run_nvidia_gpu.bat, ComfyUI/main.py}；python 用一个真的虚拟环境
        self.comfy = os.path.join(self.tmp, "ComfyUI")
        write(os.path.join(self.comfy, "main.py"),
              "import json, sys, time\n"
              "print('ARGS=' + json.dumps(sys.argv[1:]), flush=True)\n"
              "print('To see the GUI go to: http://127.0.0.1:8199', flush=True)\n"
              "time.sleep(1)\n")
        write(os.path.join(self.comfy, "nodes.py"))
        write(os.path.join(self.comfy, "comfy", "cli_args.py"), CLI_NEW)
        lt._DECLARES_CACHE.clear()
        write(os.path.join(self.tmp, "run_nvidia_gpu.bat"),
              ".\\python_embeded\\python.exe -s ComfyUI\\main.py --windows-standalone-build "
              "--use-sage-attention --fast fp16_accumulation\n")
        venv = os.path.join(self.tmp, "venv")
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", venv], check=True, capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.py = os.path.join(venv, "Scripts", "python.exe") if os.name == "nt" else os.path.join(venv, "bin", "python")
        sp = [d for d in __import__("comfy_nodes").site_packages_dirs(self.py) if os.path.isdir(d)][0]
        os.makedirs(os.path.join(sp, "triton"))
        cfg = make_cfg([{"id": "cf", "name": "Comfy", "webui_root": self.comfy, "webui_branch": "comfyui",
                         "custom_python_path": self.py}], "cf")
        cfg["comfy_bridge"] = False
        cfg["diag_comfy_bridge"] = cfg["send_bridge"] = False
        self.api = fake_api(cfg)
        self.api._emit = lambda scope, type_, **k: self.api.events.append((scope, type_, k))
        self.api._spawn = lambda fn, name=None: threading.Thread(target=fn, daemon=True).start()

    def launch(self):
        import time
        self.api.events.clear()
        r = self.pmgr.InstanceRunner(self.api, "cf")
        with self.mock.patch.object(self.wa, "_library_launch_extras", lambda *a: None), \
                self.mock.patch.object(self.pmgr, "find_listening_pid", lambda port: None), \
                self.mock.patch.object(self.pmgr.webbrowser, "open", lambda url: None):
            res = r.start(self.comfy)
            self.assertTrue(res.get("ok"), res)
            if os.name == "nt":   # 起来的进程已经向系统说明「不要当后台程序降速」
                import proc_boost
                self.assertEqual(proc_boost.state(r.proc.pid), (True, False))
            t0 = time.time()
            while r.running() and time.time() - t0 < 60:
                time.sleep(0.2)
            time.sleep(0.5)
        text = "".join(k.get("text", "") for scope, type_, k in self.api.events if type_ == "log")
        line = [ln for ln in text.splitlines() if ln.startswith("ARGS=")]
        self.assertEqual(len(line), 1, text)
        return self.json.loads(line[0][5:]), text

    def test_first_launch_migrates_and_adds_triton(self):
        args, text = self.launch()
        self.assertIn("--use-sage-attention", args)
        self.assertIn("--enable-triton-backend", args)
        self.assertEqual(args[args.index("--fast"):args.index("--fast") + 2], ["--fast", "fp16_accumulation"])
        self.assertNotIn("--windows-standalone-build", args)
        self.assertIn("已经搬进这个实例的「高级选项」", text)
        self.assertIn("已自动加上 --enable-triton-backend", text)
        inst = cm.find_instance(self.api.cfg, "cf")
        self.assertTrue(inst["comfy_sage"])
        self.assertTrue(inst["launch_args_migrated"])
        self.assertEqual(inst["extra_args"], "--fast fp16_accumulation")
        with open(cm.CONFIG_PATH, encoding="utf-8") as f:
            saved = self.json.load(f)
        self.assertTrue([i for i in saved["instances"] if i["id"] == "cf"][0]["comfy_sage"], "要真的存进配置文件")

        # 用户之后在高级选项里关掉 Sage、把 Triton 选成关：再启动不能又被打开
        self.api.instance_config_update("cf", {"comfy_sage": False, "comfy_triton_backend": "off"})
        args, text = self.launch()
        self.assertNotIn("--use-sage-attention", args)
        self.assertNotIn("--enable-triton-backend", args)
        self.assertNotIn("已经搬进", text)


if __name__ == "__main__":
    unittest.main()
