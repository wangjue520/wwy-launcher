# -*- coding: utf-8 -*-
"""ComfyUI 的 torch 换成 CUDA 13 版：选版本、挪开 / 搬回、任何一步断掉都不丢旧版"""
import os
import shutil
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config_manager as cm  # noqa: E402
import cuda_compat as cc  # noqa: E402
import launch_tuning as lt  # noqa: E402
import portable_env as pe  # noqa: E402
import process_manager as pm  # noqa: E402
import torch_bootstrap as tb  # noqa: E402
import torch_upgrade as tu  # noqa: E402
from launcher_api import torchup  # noqa: E402
from test_diagnose import fake_api, make_cfg  # noqa: E402

GPU = [{"name": "NVIDIA GeForce RTX 4070", "sm": 8.9}]
AVAIL = {"torch": {"2.9.0", "2.9.1", "2.11.0", "2.12.0"}, "torchvision": {"0.24.0", "0.24.1", "0.26.0", "0.27.0"},
         "torchaudio": {"2.9.0", "2.9.1", "2.11.0"}, "xformers": {"0.0.33", "0.0.33.post2", "0.0.34", "0.0.35"}}


def write(path, text=""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


class Base(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.sp = os.path.join(self.root, "python_embeded", "Lib", "site-packages")
        self.py = os.path.join(self.root, "python_embeded", "python.exe")
        self.bak = os.path.join(self.root, "python_embeded", tu.BACKUP_NAME)
        write(self.py)
        write(os.path.join(self.root, "ComfyUI", "main.py"))
        write(os.path.join(self.root, "ComfyUI", "comfy", "cli_args.py"))
        write(os.path.join(self.sp, "torchsde", "x.py"), "别动我")
        self.put("cu128")
        self.cfg = dict(cm.DEFAULT_CONFIG, webui_branch="comfyui", webui_root=self.root)
        self.patch(cc, "gpu_info", lambda: list(GPU))
        self.patch(cc, "driver_cuda_version", lambda: (13, 0))
        self.patch(os, "name", "nt")

    def patch(self, target, name, value):
        p = mock.patch.object(target, name, value)
        p.start()
        self.addCleanup(p.stop)

    def put(self, tag):
        for name, ver, extra in (("torch", "2.11.0", "torchgen"), ("torchvision", "0.26.0", ""), ("torchaudio", "2.11.0", "")):
            for d in filter(None, (name, extra, f"{name}-{ver}+{tag}.dist-info")):
                write(os.path.join(self.sp, d, "tag.txt"), tag)
        write(os.path.join(self.sp, "torch", "__init__.py"))

    def tags(self):
        """site-packages 里 torch 一家现在是谁：{目录名: cu128 / cu130}"""
        out = {}
        for d in sorted(os.listdir(self.sp)):
            if d != "torchsde":
                with open(os.path.join(self.sp, d, "tag.txt"), encoding="utf-8") as f:
                    out[d] = f.read()
        return out

    def assert_old(self):
        t = self.tags()
        self.assertEqual((set(t.values()), len(t)), ({"cu128"}, 7), t)
        self.assertFalse(os.path.isdir(self.bak))
        self.assertTrue(os.path.isfile(os.path.join(self.sp, "torchsde", "x.py")))


class StatusTest(Base):
    def state(self, **over):
        return (tu.status(dict(self.cfg, **over), self.py) or {}).get("state")

    def test_states(self):
        self.assertEqual(tu.status(self.cfg, self.py), {"state": "old", "version": "2.11.0+cu128"})
        self.assertIsNone(self.state(gpu_backend="rocm"))
        with mock.patch.object(cc, "driver_cuda_version", lambda: (12, 8)):
            self.assertEqual(tu.status(self.cfg, self.py), {"state": "driver", "version": "2.11.0+cu128", "need": 580})
        with mock.patch.object(cc, "driver_cuda_version", lambda: None):
            self.assertIsNone(self.state(), "查不到驱动就不猜")
        with mock.patch.object(cc, "gpu_info", lambda: []):
            self.assertIsNone(self.state())
        with mock.patch.object(cc, "gpu_info", lambda: [{"name": "NVIDIA GeForce GTX 1080 Ti", "sm": 6.1}]):
            self.assertIsNone(self.state(), "老架构卡用不了 CUDA 13")

    def test_new_or_unknown_torch(self):
        for tag in ("cu130", "cpu"):
            for d in os.listdir(self.sp):
                if d != "torchsde":
                    shutil.rmtree(os.path.join(self.sp, d))
            self.put(tag)
            self.assertIsNone(self.state(), tag)


class DriverHeaderTest(unittest.TestCase):
    def test_old_and_new_nvidia_smi_header(self):
        """驱动 621 把 "CUDA Version" 改成了 "CUDA UMD Version"，认不出来的话驱动相关的判断全部失效"""
        for text, want in (("| NVIDIA-SMI 566.36    Driver Version: 566.36    CUDA Version: 12.7     |", (12, 7)),
                           ("| NVIDIA-SMI 621.01    KMD Version: 621.01    CUDA UMD Version: 13.5     |", (13, 5))):
            with mock.patch.dict(cc._driver_cache, {"t": 0.0, "v": None}), \
                    mock.patch.object(cc, "find_nvidia_smi", lambda: "nvidia-smi"), \
                    mock.patch.object(cc.subprocess, "run", lambda *a, **k: mock.Mock(stdout=text.encode())):
                self.assertEqual(cc.driver_cuda_version(), want)


class PickTest(unittest.TestCase):
    def test_same_version_first(self):
        have = {"torch": "2.11.0+cu128", "torchvision": "0.26.0+cu128", "torchaudio": "2.11.0+cu128"}
        self.assertEqual(tu.pick(have, AVAIL), [("torch", "2.11.0+cu130"), ("torchvision", "0.26.0+cu130"),
                                                ("torchaudio", "2.11.0+cu130")])

    def test_older_than_cu130_goes_to_the_first_one(self):
        have = {"torch": "2.7.1+cu126", "torchvision": "0.22.1+cu126", "torchaudio": "2.7.1+cu126"}
        self.assertEqual(tu.pick(have, AVAIL), [("torch", "2.9.1+cu130"), ("torchvision", "0.24.1+cu130"),
                                                ("torchaudio", "2.9.1+cu130")])

    def test_no_torchaudio_build_is_left_alone(self):
        have = {"torch": "2.12.0+cu126", "torchvision": "0.27.0+cu126", "torchaudio": "2.12.0"}
        self.assertEqual([n for n, _ in tu.pick(have, AVAIL)], ["torch", "torchvision"])

    def test_nothing_fits(self):
        with self.assertRaises(tu.UpgradeError):
            tu.pick({"torch": "2.20.0+cu126"}, AVAIL)
        with self.assertRaises(tu.UpgradeError):
            tu.pick({"torch": "2.11.0+cu128", "torchvision": "0.26.0+cu128"}, {"torch": {"2.11.0"}})


NAMES = ["torch", "torchvision", "torchaudio"]


class MoveTest(Base):
    def out(self):
        tu.move_out(self.sp, NAMES, "2.11.0+cu128", "2.11.0+cu130")

    def test_out_and_back(self):
        self.out()
        self.assertEqual(self.tags(), {})
        self.put("cu130")
        self.assertEqual(tu.revert(self.py), "2.11.0+cu128")
        self.assert_old()

    def test_broken_backup_is_never_swapped_in(self):
        """旧版删到一半（有文件被占用）留下的残缺目录：不能再给「换回旧版」，点了也不能动现在能用的新版"""
        self.out()
        self.put("cu130")
        tu.finish(self.sp)
        os.remove(os.path.join(self.bak, "torch", "__init__.py"))
        self.assertNotEqual((tu.status(self.cfg, self.py) or {}).get("state"), "upgraded")
        with self.assertRaisesRegex(tu.UpgradeError, "不完整"):
            tu.revert(self.py)
        self.assertEqual(set(self.tags().values()), {"cu130"})

    def test_backup_in_use_stays_whole(self):
        self.out()
        self.put("cu130")
        tu.finish(self.sp)
        with mock.patch.object(tu.os, "rename", side_effect=PermissionError("被占用")):
            self.assertFalse(tu.drop_backup(self.py))
        self.assertEqual(tu.status(self.cfg, self.py)["state"], "upgraded")
        self.assertTrue(tu.drop_backup(self.py))
        self.assertFalse([n for n in os.listdir(os.path.dirname(self.bak)) if n.startswith(tu.BACKUP_NAME)])

    def test_upgraded_then_clean(self):
        self.out()
        self.put("cu130")
        tu.finish(self.sp)
        st = tu.status(self.cfg, self.py)
        self.assertEqual((st["state"], st["old"], st["version"]), ("upgraded", "2.11.0+cu128", "2.11.0+cu130"))
        self.assertFalse(tu.recover(self.py, lambda t: None), "换成功的不能自动搬回去")
        self.assertTrue(tu.drop_backup(self.py))
        self.assertIsNone(tu.status(self.cfg, self.py))
        self.assertEqual(set(self.tags().values()), {"cu130"})

    def crash_at(self, fn, n):
        """第 n 次改名时「断电」"""
        real, count = os.rename, [0]

        def rename(a, b):
            count[0] += 1
            if count[0] == n:
                raise KeyboardInterrupt
            real(a, b)
        with mock.patch.object(os, "rename", rename):
            try:
                fn()
            except KeyboardInterrupt:
                return True
        return False

    def test_power_loss_at_every_step_never_loses_the_old_one(self):
        """挪开途中、装到一半、搬回途中，每一步断掉再恢复都得是完整的旧版"""
        n = 1
        while self.crash_at(self.out, n):
            tu.recover(self.py, lambda t: None)
            self.assert_old()
            n += 1
        self.assertGreater(n, 7)
        self.put("cu130")
        shutil.rmtree(os.path.join(self.sp, "torchaudio"))      # 新版只装了一半
        n = 1
        while self.crash_at(lambda: tu.revert(self.py), n):     # 每次都在更靠后的地方断
            n += 1
        self.assertGreater(n, 3)
        self.assert_old()

    def test_repeated_crash_at_the_same_step(self):
        for n in range(1, 16):
            self.out()
            self.put("cu130")
            self.crash_at(lambda: tu.revert(self.py), n)
            tu.recover(self.py, lambda t: None)
            self.assert_old()

    def upgraded(self):
        self.out()
        self.put("cu130")
        tu.finish(self.sp)

    def test_power_loss_while_reverting_a_finished_upgrade(self):
        """换成功以后用户点「换回旧版」，途中断电：下次启动要接着搬完，不能当成已经换好了"""
        n = 1
        while True:
            self.upgraded()
            if not self.crash_at(lambda: tu.revert(self.py), n):
                break
            tu.recover(self.py, lambda t: None)
            t = self.tags()
            self.assertEqual((len(set(t.values())), len(t)), (1, 7), (n, t))      # 不会新旧混着、缺东西
            if n > 1:           # 第 1 次改名是写记录，还没开始搬
                self.assert_old()
            else:
                shutil.rmtree(self.bak, True)
                for d in t:
                    shutil.rmtree(os.path.join(self.sp, d))
                self.put("cu128")
            n += 1
        self.assertGreater(n, 14)
        self.assert_old()

    def locked(self, name):
        real = os.rename

        def rename(a, b):
            if os.path.basename(a) == name and "_junk" in b:
                raise PermissionError("被占用")
            real(a, b)
        return mock.patch.object(os, "rename", rename)

    def test_locked_while_reverting_keeps_the_new_one_usable(self):
        """换回旧版时有文件被占用：新版原样留着，还能再点一次"""
        self.upgraded()
        with self.locked("torchvision"), mock.patch.object(tu.time, "sleep"):
            self.assertRaises(tu.UpgradeError, tu.revert, self.py)
        t = self.tags()
        self.assertEqual((set(t.values()), len(t)), ({"cu130"}, 7))
        self.assertEqual(tu.status(self.cfg, self.py)["state"], "upgraded")
        tu.revert(self.py)
        self.assert_old()

    def test_failed_recovery_is_reported(self):
        self.out()
        self.put("cu130")
        with self.locked("torch"), mock.patch.object(tu.time, "sleep"):
            self.assertRaises(tu.UpgradeError, tu.recover, self.py, lambda t: None)
        self.assertTrue(tu.recover(self.py, lambda t: None))
        self.assert_old()

    def test_locked_files_put_everything_back(self):
        real = os.rename

        def rename(a, b):
            if os.path.basename(a) == "torchvision" and tu.BACKUP_NAME in b:
                raise PermissionError("被占用")
            real(a, b)
        with mock.patch.object(os, "rename", rename), mock.patch.object(tu.time, "sleep"):
            with self.assertRaises(tu.UpgradeError) as e:
                self.out()
        self.assertIn("占用", str(e.exception))
        self.assert_old()

    def test_unfinished_backup_is_never_overwritten(self):
        self.out()
        with self.assertRaises(tu.UpgradeError):
            self.out()
        tu.revert(self.py)
        self.assert_old()


class FlowTest(Base):
    def setUp(self):
        super().setUp()
        self.api = fake_api(make_cfg([dict(cm.DEFAULT_INSTANCE_SETTINGS, id="cf", name="Comfy", webui_branch="comfyui",
                                           webui_root=self.root)]
                                     if hasattr(cm, "DEFAULT_INSTANCE_SETTINGS") else
                                     [{"id": "cf", "name": "Comfy", "webui_branch": "comfyui", "webui_root": self.root}], "cf"))
        a = self.api
        a._deploy_lock, a._deploy_cancel, a._deploy_running = threading.Lock(), threading.Event(), False
        a._spawn = lambda fn, name="": fn()
        self.bound = [["xformers"], ["xformers"]]
        self.patch(cc, "python_tag", lambda py: "cp312")
        self.patch(cc, "_index_versions", lambda base, name, tag, pytag=None: AVAIL[name])
        self.patch(tb, "index_bases", lambda cfg, tag: ["https://a/cu130", "https://b/cu130"])
        self.patch(tb, "fetch_wheels", lambda base, specs, *a, **k: [n for n, _ in specs])
        self.patch(tb, "_pip_install_local", lambda *a: self.put("cu130") or True)
        self.patch(tu, "check_torch", lambda py, env: (True, "TORCH_OK"))
        self.patch(tu, "bound_ok", lambda py, sp, env, names=None: self.bound[0 if names is None else 1])
        self.patch(torchup, "_need_space", lambda *a: None)

    def go(self, action="upgrade"):
        self.api.events.clear()
        r = torchup._api_torch_action(self.api, "cf", action)
        self.assertTrue(r["ok"], r)
        self.assertFalse(self.api._deploy_running)
        return [k for s, t, k in self.api.events if t == "torch_done"][0]

    def test_upgrade_revert_clean(self):
        self.assertEqual(self.go()["ok"], True)
        self.assertEqual(set(self.tags().values()), {"cu130"})
        self.assertTrue(self.go("revert")["ok"])
        self.assert_old()
        self.go()
        self.assertTrue(self.go("clean")["ok"])
        self.assertFalse(os.path.isdir(self.bak))
        self.assertFalse(torchup._api_torch_action(self.api, "cf", "revert")["ok"])

    def test_failures_leave_the_old_torch(self):
        def boom(*a, **k):
            raise RuntimeError("炸了")

        def half(*a):
            write(os.path.join(self.sp, "torch", "tag.txt"), "cu130")
            return False
        for target, name, value, word in (
                (tb, "_pip_install_local", half, "没装上"), (tb, "_pip_install_local", boom, "炸了"),
                (tu, "check_torch", lambda py, env: (False, "no kernel image"), "no kernel image"),
                (tb, "fetch_wheels", mock.Mock(side_effect=pe.PortableEnvError("断网")), "断网"),
                (cc, "_index_versions", lambda *a: None, "连不上")):
            with mock.patch.object(target, name, value):
                e = self.go()
            self.assertFalse(e["ok"])
            self.assertIn(word, e["text"])
            self.assert_old()

    def test_package_built_for_old_torch(self):
        self.bound = [["xformers", "sageattention"], ["xformers"]]
        e = self.go()
        self.assertFalse(e["ok"])
        self.assertIn("sageattention", e["text"])
        self.assertNotIn("xformers", e["text"])
        self.assert_old()

    def with_xformers(self, ver="0.0.34"):
        for d in ("xformers", f"xformers-{ver}.dist-info"):
            write(os.path.join(self.sp, d, "tag.txt"), "cu128")

    def put_all(self, py, paths, *a):
        self.put("cu130")
        if "xformers" in paths:
            for d in ("xformers", "xformers-0.0.35.dist-info"):
                write(os.path.join(self.sp, d, "tag.txt"), "cu130")
        return True

    def test_xformers_goes_along_and_comes_back(self):
        self.with_xformers()
        with mock.patch.object(tb, "_pip_install_local", self.put_all):
            e = self.go()
        self.assertTrue(e["ok"], e)
        self.assertEqual(set(self.tags().values()), {"cu130"})
        self.assertNotIn("xformers-0.0.34.dist-info", self.tags())
        self.assertTrue(self.go("revert")["ok"])
        t = self.tags()
        self.assertEqual((set(t.values()), len(t)), ({"cu128"}, 9), t)
        self.assertIn("xformers-0.0.34.dist-info", t)

    def test_xformers_still_broken_puts_both_back(self):
        self.with_xformers()
        self.bound = [["xformers"], []]
        with mock.patch.object(tb, "_pip_install_local", self.put_all):
            e = self.go()
        self.assertFalse(e["ok"])
        t = self.tags()
        self.assertEqual((set(t.values()), len(t)), ({"cu128"}, 9), t)

    def test_no_matching_xformers_stops_before_touching_anything(self):
        self.with_xformers()
        with mock.patch.dict(AVAIL, xformers=set()), mock.patch.object(tu, "move_out") as out:
            e = self.go()
        self.assertFalse(e["ok"])
        self.assertIn("xformers", e["text"])
        out.assert_not_called()

    def test_xformers_already_broken_is_left_alone(self):
        self.with_xformers()
        self.bound = [[], []]
        with mock.patch.object(tb, "_pip_install_local", self.put_all):
            self.assertTrue(self.go()["ok"])
        self.assertEqual(self.tags()["xformers"], "cu128")

    def test_pick_xformers(self):
        a = AVAIL["xformers"]
        for torch_v, have, want in (("2.9.0", "0.0.32", "0.0.33"), ("2.9.1", "0.0.33.post2", "0.0.33.post2"),
                                    ("2.10.0", "0.0.34", "0.0.34"), ("2.11.0", "0.0.34", "0.0.35"),
                                    ("2.11.0", "0.0.35", "0.0.35"), ("2.8.0", "0.0.32", "")):
            self.assertEqual(tu.pick_xformers(torch_v, have, a), want, torch_v)

    def test_cancel_before_touching_anything(self):
        def fetch(*a, **k):
            self.api._deploy_cancel.set()
            raise pe.PortableEnvError("已取消")
        with mock.patch.object(tb, "fetch_wheels", fetch):
            e = self.go()
        self.assertEqual((e["ok"], e["text"]), (False, "已取消，torch 没有变"))
        self.assert_old()

    def test_second_source_is_tried(self):
        def fetch(base, specs, *a, **k):
            if base.startswith("https://a"):
                raise pe.PortableEnvError("断了")
            return ["w"]
        with mock.patch.object(tb, "fetch_wheels", fetch):
            self.assertTrue(self.go()["ok"])

    def test_only_missing_packages_are_installed(self):
        """新版 torch 缺的包才补，而且把现有的包都钉住；已经装着的一个都不动"""
        calls = []

        def pip(py, items, cfg, log, extra=()):
            pins = ""
            if "-c" in extra:
                with open(extra[1], encoding="utf-8") as f:
                    pins = f.read()
            calls.append((list(items), extra[0], pins))
            if extra[0] == "--no-deps":
                self.put("cu130")
            return True
        with mock.patch.object(tb, "_pip_install_local", pip), \
                mock.patch.object(tu, "dep_state", lambda py, env: (["sympy>=1.13"], ["setuptools 90（要 <82）"], ["numpy==1.26"])):
            self.assertTrue(self.go()["ok"])
        self.assertEqual(calls, [(["torch", "torchvision", "torchaudio"], "--no-deps", ""),
                                 (["sympy>=1.13"], "-c", "numpy==1.26")])

    def test_missing_package_not_installed_goes_back(self):
        def pip(py, items, cfg, log, extra=()):
            if extra[0] != "--no-deps":
                return False
            self.put("cu130")
            return True
        with mock.patch.object(tb, "_pip_install_local", pip), \
                mock.patch.object(tu, "dep_state", lambda py, env: (["sympy>=1.13"], [], [])):
            e = self.go()
        self.assertFalse(e["ok"])
        self.assertIn("sympy", e["text"])
        self.assert_old()

    def test_running_instance_and_launch_lock(self):
        self.api._runners["cf"] = mock.Mock(occupied=lambda: True)
        self.assertIn("正在运行", torchup._api_torch_action(self.api, "cf", "upgrade")["error"])
        self.assertFalse(self.api._deploy_running)
        self.api._runners.clear()
        self.assertEqual(torchup._launch_blocked(self.api, "cf"), "")
        self.api._deploy_running, self.api._torchup_py = True, self.py
        # 界面启动、报错诊断和 AI 接管的重启都走 InstanceRunner.start
        with mock.patch.object(pm.InstanceRunner, "_spawn_comfy", side_effect=AssertionError("不该启动")):
            self.assertIn("更换 torch", pm.InstanceRunner(self.api, "cf").start(self.root)["error"])

    def test_starting_instance_counts_as_occupied(self):
        r = pm.InstanceRunner(self.api, "cf")
        self.assertFalse(r.occupied())
        got = []
        with r.start_lock:
            t = threading.Thread(target=lambda: got.append(r.occupied()))
            t.start()
            t.join()
        self.assertEqual(got, [True])

    def test_does_not_start_when_recovery_fails(self):
        r = pm.InstanceRunner(self.api, "cf")
        self.api._instance_set_root = lambda *a: None
        self.api._instance_launch_extras = lambda *a: None
        with mock.patch.object(tu, "recover", side_effect=tu.UpgradeError("torch 正在被别的程序占用")), \
                mock.patch.object(r, "_pick_port", lambda cfg: (8188, False)), \
                mock.patch.object(r, "_spawn_comfy", side_effect=AssertionError("不该启动")):
            res = r.start(self.root)
        self.assertFalse(res["ok"])
        self.assertIn("先不启动", res["error"])

    def test_launch_recovers_and_mentions_it(self):
        tu.move_out(self.sp, NAMES, "2.11.0+cu128", "2.11.0+cu130")
        logs = []
        cfg = dict(cm.instance_cfg(self.api.cfg, "cf"), launch_args_migrated=True)
        lt.on_launch(self.api, "cf", cfg, self.root, logs.append)
        self.assert_old()
        self.assertIn("已换回 torch 2.11.0+cu128", "".join(logs))
        self.assertIn("torch 版本", "".join(logs))


if __name__ == "__main__":
    unittest.main()
