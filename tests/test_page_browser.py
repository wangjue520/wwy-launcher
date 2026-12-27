"""
打开 WebUI / ComfyUI / 训练器页面用哪个浏览器（系统默认 / 指定浏览器 / 启动器内置浏览器）。
运行：python -m unittest tests.test_page_browser
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "app"))
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import browser_open as bo  # noqa: E402
import config_manager as cm  # noqa: E402


class _Api:
    def __init__(self, cfg):
        self.cfg = cfg
        self._window = None


class ModeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.exe = os.path.join(self.tmp, "my browser", "chrome.exe")
        os.makedirs(os.path.dirname(self.exe))
        open(self.exe, "w").close()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_default_is_system(self):
        self.assertEqual(bo.effective_mode({}), "system")
        self.assertFalse(bo.takes_over({}))
        self.assertEqual(bo.child_env({}), {})
        # 关掉「启动成功后自动在浏览器打开」：WebUI 自己默认开着的那份也要压住
        self.assertEqual(bo.child_env({"auto_open_browser_on_ready": False}), {"SD_WEBUI_RESTARTING": "1"})
        self.assertEqual(bo.child_env({"auto_open_browser_on_ready": False, "autolaunch": True}), {})

    def test_custom_needs_an_existing_exe(self):
        cfg = {"page_browser": "custom", "page_browser_path": self.exe}
        self.assertEqual(bo.effective_mode(cfg), "custom")
        self.assertEqual(bo.child_env(cfg), {"SD_WEBUI_RESTARTING": "1", "BROWSER": f'"{self.exe}" %s &'})
        # 插件里 webbrowser.open 不能等浏览器关掉才返回
        out = subprocess.run([sys.executable, "-c", "import webbrowser as w; w.register_standard_browsers() if w._tryorder is None else 0; "
                              "b = w.get(w._tryorder[0]); print(type(b).__name__); print(b.name)"],
                             env=dict(os.environ, PYTHONIOENCODING="utf-8", **bo.child_env(cfg)), capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(out.stdout.splitlines(), ["BackgroundBrowser", self.exe], out.stderr)
        os.remove(self.exe)     # 浏览器被卸载了：退回系统默认，不能让页面打不开
        self.assertEqual(bo.effective_mode(cfg), "system")
        self.assertEqual(bo.child_env(cfg), {})
        self.assertIn("找不到", bo.describe(cfg))

    def test_embedded_falls_back_when_unavailable(self):
        cfg = {"page_browser": "embedded"}
        with mock.patch.object(bo, "embedded_available", return_value=False):
            self.assertEqual(bo.effective_mode(cfg), "system")
        with mock.patch.object(bo, "embedded_available", return_value=True):
            self.assertEqual(bo.effective_mode(cfg), "embedded")
            self.assertEqual(bo.child_env(cfg), {"SD_WEBUI_RESTARTING": "1"})

    def test_instance_page(self):
        for url in ("http://127.0.0.1:7860/", "http://localhost:8188", "http://192.168.1.20:7860/?__theme=dark",
                    "http://[::1]:8188/", "http://10.0.0.3:28000/"):
            self.assertTrue(bo.is_instance_page(url), url)
        for url in ("https://civitai.com/models/1", "https://github.com/", "notaurl", "", "http://8.8.8.8/"):
            self.assertFalse(bo.is_instance_page(url), url)

    def test_exe_from_registry_command(self):
        self.assertEqual(bo._exe_from_command('"C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe" --x'),
                         "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe")
        self.assertEqual(bo._exe_from_command("C:\\Program Files\\Mozilla Firefox\\firefox.exe -osint -url"),
                         "C:\\Program Files\\Mozilla Firefox\\firefox.exe")

    def test_detect_dedupes_and_skips_missing(self):
        other = os.path.join(self.tmp, "msedge.exe")
        open(other, "w").close()
        reg = [("Google Chrome", self.exe), ("Chrome 又一条", self.exe.upper() if os.name == "nt" else self.exe),
               ("不存在的", os.path.join(self.tmp, "gone.exe")), ("Internet Explorer", os.path.join(self.tmp, "iexplore.exe")),
               ("", other)]
        open(os.path.join(self.tmp, "iexplore.exe"), "w").close()
        with mock.patch.object(bo, "_registry_browsers", return_value=reg), mock.patch.object(bo, "_KNOWN_PATHS", []):
            found = bo.detect(refresh=True)
        self.assertEqual([b["name"] for b in found], ["Google Chrome", "Microsoft Edge"])
        self.addCleanup(lambda: setattr(bo, "_detected", None))


class OpenTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.exe = os.path.join(self.tmp, "chrome.exe")
        open(self.exe, "w").close()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _open(self, cfg, url, embedded_ok=True, custom_fails=False, embedded_fails=False):
        calls = []
        custom = mock.Mock(side_effect=OSError("拒绝访问") if custom_fails else lambda p, u: calls.append(("custom", p, u)))
        emb = mock.Mock(side_effect=RuntimeError("补丁打不上") if embedded_fails else lambda a, u: calls.append(("embedded", u)))
        with mock.patch.object(bo, "_open_custom", custom), mock.patch.object(bo, "_open_embedded", emb), \
                mock.patch.object(bo, "_open_system", lambda u: calls.append(("system", u)) or True), \
                mock.patch.object(bo, "embedded_available", return_value=embedded_ok):
            via = bo.open_page(_Api(cfg), url)
        return via, calls

    def test_system(self):
        self.assertEqual(self._open({}, "http://127.0.0.1:7860/"), ("system", [("system", "http://127.0.0.1:7860/")]))

    def test_custom_gets_every_url(self):
        cfg = {"page_browser": "custom", "page_browser_path": self.exe}
        for url in ("http://127.0.0.1:7860/", "https://civitai.com/"):
            self.assertEqual(self._open(cfg, url), ("custom", [("custom", self.exe, url)]))

    def test_custom_failure_falls_back(self):
        cfg = {"page_browser": "custom", "page_browser_path": self.exe}
        via, calls = self._open(cfg, "http://127.0.0.1:7860/", custom_fails=True)
        self.assertEqual((via, calls), ("system", [("system", "http://127.0.0.1:7860/")]))

    def test_embedded_only_for_instance_pages(self):
        cfg = {"page_browser": "embedded"}
        self.assertEqual(self._open(cfg, "http://127.0.0.1:8188/")[0], "embedded")
        self.assertEqual(self._open(cfg, "https://github.com/")[0], "system")
        self.assertEqual(self._open(cfg, "http://127.0.0.1:8188/", embedded_fails=True)[0], "system")


class SystemOpenResultTest(unittest.TestCase):
    """webbrowser.open 找不到浏览器时返回 False 而不是抛异常，不能当成打开了"""

    def test_false_and_exception_both_mean_not_opened(self):
        with mock.patch.object(bo.webbrowser, "open", return_value=False):
            self.assertFalse(bo._open_system("http://127.0.0.1:1/"))
            self.assertEqual(bo.open_page(_Api({}), "http://127.0.0.1:1/"), "")
        with mock.patch.object(bo.webbrowser, "open", side_effect=OSError("x")):
            self.assertFalse(bo._open_system("http://127.0.0.1:1/"))
        with mock.patch.object(bo.webbrowser, "open", return_value=True):
            self.assertEqual(bo.open_page(_Api({}), "http://127.0.0.1:1/"), "system")

    def test_non_http_is_never_an_instance_page(self):
        for url in ("file:///C:/x.html", "ftp://127.0.0.1/", "javascript:alert(1)"):
            self.assertFalse(bo.is_instance_page(url), url)


class LaunchArgsTest(unittest.TestCase):
    """指定了浏览器时由启动器开页面：WebUI / ComfyUI 自己的自动打开要关掉，否则还会用系统默认浏览器多开一个"""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.exe = os.path.join(self.root, "chrome.exe")
        open(self.exe, "w").close()

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _cfg(self, **kw):
        return dict(cm.DEFAULT_CONFIG, autolaunch=True, **kw)

    def test_webui_autolaunch_arg_dropped_but_still_reported(self):
        plain = self._cfg(webui_branch="neo2")
        self.assertIn("--autolaunch", cm.build_commandline_args(plain).split())
        cfg = self._cfg(webui_branch="neo2", page_browser="custom", page_browser_path=self.exe)
        self.assertNotIn("--autolaunch", cm.build_commandline_args(cfg).split())
        self.assertTrue(cm.webui_opens_browser(cfg, self.root))     # 「本来会自己开」→ 启动器替它开

    def test_comfy_auto_launch_is_overridden_even_from_extra_args(self):
        # 整合包的 --windows-standalone-build 会顺带打开自动打开；附加参数里也可能手写 --auto-launch
        base = dict(cm.DEFAULT_CONFIG, webui_branch="comfyui", webui_root=self.root, comfy_enable_manager=False,
                    extra_args="--windows-standalone-build --auto-launch")
        self.assertNotIn("--disable-auto-launch", cm.build_comfy_args(base))
        self.assertTrue(cm.webui_opens_browser(base, self.root))
        args = cm.build_comfy_args(dict(base, page_browser="custom", page_browser_path=self.exe))
        self.assertEqual(args[-1], "--disable-auto-launch")
        self.assertNotIn("--auto-launch", args)
        self.assertIn("--windows-standalone-build", args)

    def test_env_overrides(self):
        cfg = self._cfg(webui_branch="neo2", page_browser="custom", page_browser_path=self.exe)
        env = cm.build_launch_env_overrides(cfg, self.root)
        self.assertEqual((env.get("SD_WEBUI_RESTARTING"), env.get("BROWSER")), ("1", f'"{self.exe}" %s &'))
        env = cm.build_launch_env_overrides(self._cfg(webui_branch="neo2"), self.root)
        self.assertNotIn("SD_WEBUI_RESTARTING", env)
        self.assertNotIn("BROWSER", env)


class AutoOpenTest(unittest.TestCase):
    def setUp(self):
        import process_manager
        self.runner = process_manager.InstanceRunner.__new__(process_manager.InstanceRunner)
        self.root = tempfile.mkdtemp()
        self.exe = os.path.join(self.root, "chrome.exe")
        open(self.exe, "w").close()

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _auto(self, **kw):
        cfg = dict(cm.DEFAULT_CONFIG, webui_branch="neo2", enable_listen=True, **kw)   # --listen：WebUI 默认设置不自己开
        return self.runner._auto_open(cfg, self.root)

    def test_system_mode_unchanged(self):
        self.assertTrue(self._auto())
        self.assertFalse(self._auto(autolaunch=True))                       # WebUI 自己开，启动器不重复开
        self.assertFalse(self._auto(auto_open_browser_on_ready=False))

    def test_takeover(self):
        kw = dict(page_browser="custom", page_browser_path=self.exe)
        self.assertTrue(self._auto(**kw))
        self.assertTrue(self._auto(autolaunch=True, **kw))                  # 本来由 WebUI 开的，改由启动器开
        self.assertTrue(self._auto(autolaunch=True, auto_open_browser_on_ready=False, **kw))
        self.assertFalse(self._auto(auto_open_browser_on_ready=False, **kw))


class RemoteLinkTest(unittest.TestCase):
    """远端不能改主机用哪个浏览器：指定一个 exe 等于让主机执行任意程序"""

    def test_update_config_drops_local_only_keys(self):
        from launcher_api import link
        got = []

        class Host:
            def update_config(self, changes):
                got.append(changes)
                return {"ok": True}

        link._link_dispatch(Host(), "update_config", [{"page_browser": "custom", "page_browser_path": "C:\\evil.exe",
                                                       "port": "7861"}])
        self.assertEqual(got, [{"port": "7861"}])
        for name in ("page_browser_set", "page_browser_pick", "page_browser_get"):
            with self.assertRaises(PermissionError):
                link._link_dispatch(Host(), name, [])


class WorktreeTest(unittest.TestCase):
    def test_git_file_counts_as_a_checkout(self):
        import updater
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        with mock.patch.object(updater, "APP_DIR", tmp):
            self.assertFalse(updater._has_git_dir())
            with open(os.path.join(tmp, ".git"), "w") as f:       # git worktree：.git 是文件
                f.write("gitdir: D:/repo/.git/worktrees/x\n")
            self.assertTrue(updater._has_git_dir())

    def test_dev_branch_is_not_reset_to_main(self):
        import updater
        calls = []

        def fake_git(_exe, *args, **kw):
            calls.append(args)
            return "feat/something" if args[:2] == ("rev-parse", "--abbrev-ref") else ""

        with mock.patch.object(updater, "_git", fake_git):
            with self.assertRaises(updater.UpdateError) as cm_:
                updater._update_via_git("git", {}, None)
        self.assertIn("feat/something", str(cm_.exception))
        self.assertEqual(calls, [("rev-parse", "--abbrev-ref", "HEAD")])     # 没走到 fetch / reset


if __name__ == "__main__":
    unittest.main()
