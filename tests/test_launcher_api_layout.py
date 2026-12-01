"""
launcher_api 包（原 webview_api.py 拆出来的）的结构守护：
  - 单个模块别再长成几千行；
  - 每个模块里用到的全局名字都得有着落（少写一个 import / 少写 api_xxx. 前缀，这里直接红，
    不用等用户点到那个按钮才 NameError）；
  - 接口表没丢没重；
  - 旧名字 webview_api 的兼容入口：读、打桩、还原都落在真正定义的模块上。
运行：python -m unittest tests.test_launcher_api_layout
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "app"))
import builtins
import os
import symtable
import unittest
from unittest import mock

import launcher_api
import webview_api as wa

PKG_DIR = os.path.dirname(os.path.abspath(launcher_api.__file__))
MAX_LINES = 1500

# 原来的大文件里就没定义的名字（_predownload_rocm 一进去就 NameError，被 except 接住后改走 pip 直装）。
# 修掉以后把这一条删了。
KNOWN_UNDEFINED = {("amd", "ROCM_WHEEL_CACHE")}


def module_files():
    return sorted(f for f in os.listdir(PKG_DIR) if f.endswith(".py"))


class LayoutTest(unittest.TestCase):
    def test_every_file_is_registered(self):
        registered = {m.__name__.split(".")[-1] + ".py" for m in launcher_api.MODULES} | {"__init__.py"}
        self.assertEqual(set(module_files()), registered, "包里的模块要登记进 launcher_api.MODULES")

    def test_no_module_grows_huge(self):
        for name in module_files():
            with open(os.path.join(PKG_DIR, name), encoding="utf-8") as f:
                n = sum(1 for _ in f)
            self.assertLessEqual(n, MAX_LINES, f"{name} 有 {n} 行，超过 {MAX_LINES} 行就该再拆一个模块了")

    def test_global_names_resolve(self):
        bad = []
        for name in module_files():
            path = os.path.join(PKG_DIR, name)
            with open(path, encoding="utf-8") as f:
                top = symtable.symtable(f.read(), path, "exec")
            defined = {s.get_name() for s in top.get_symbols()
                       if s.is_assigned() or s.is_imported() or s.is_namespace()}

            def walk(table):
                for s in table.get_symbols():
                    if (table is top or s.is_global()) and s.is_referenced():
                        nm = s.get_name()
                        if nm not in defined and not hasattr(builtins, nm) and nm not in ("__file__", "__name__"):
                            bad.append((name[:-3], nm))
                for child in table.get_children():
                    walk(child)
            walk(top)
        self.assertEqual(set(bad) - KNOWN_UNDEFINED, set(), "这些名字在所在模块里没有定义也没有导入")
        self.assertEqual(KNOWN_UNDEFINED - set(bad), set(), "已经修好的名字请从 KNOWN_UNDEFINED 里删掉")

    def test_api_tables_attached(self):
        names = []
        for mod in launcher_api.MODULES:
            for key, fn in getattr(mod, "API", {}).items():
                names.append(key)
                self.assertIs(launcher_api.LauncherApi.__dict__[key], fn, key)
                self.assertEqual(fn.__module__, mod.__name__, f"{key} 应该登记在定义它的模块里")
        self.assertEqual(len(names), len(set(names)))
        self.assertGreaterEqual(len(names), 186)

    def test_duplicate_api_name_is_refused(self):
        with mock.patch.dict(launcher_api.pack.API, {"deploy_start": lambda self: None}):
            with self.assertRaises(RuntimeError) as ctx:
                launcher_api._attach()
            self.assertIn("deploy_start", str(ctx.exception))
        launcher_api._attach()          # 没有重复时重跑一遍不报错


class CompatEntryTest(unittest.TestCase):
    def test_read_goes_to_defining_module(self):
        self.assertIs(wa.LauncherApi, launcher_api.LauncherApi)
        self.assertIs(wa._gh_sources, launcher_api.plugins._gh_sources)
        self.assertIs(wa.compute_sha256, launcher_api.models.compute_sha256)
        self.assertEqual(wa.APP_DIR, os.path.dirname(os.path.dirname(PKG_DIR)))
        self.assertIs(wa.cd, launcher_api.civitai.cd)      # 测试里常写 wa.cd.download_file
        with self.assertRaises(AttributeError):
            wa.no_such_name_xyz

    def test_patch_reaches_users_and_restores(self):
        orig = launcher_api.plugins._gh_sources
        with mock.patch.object(wa, "_gh_sources", lambda *a, **k: ["一"]):
            self.assertEqual(launcher_api.plugins._gh_sources(), ["一"])
            self.assertEqual(wa._gh_sources(), ["一"])
            with mock.patch.object(wa, "_gh_sources", lambda *a, **k: ["二"]):
                self.assertEqual(launcher_api.plugins._gh_sources(), ["二"])
            self.assertEqual(launcher_api.plugins._gh_sources(), ["一"])
        self.assertIs(launcher_api.plugins._gh_sources, orig)
        self.assertIs(wa._gh_sources, orig)

    def test_patch_common_name_reaches_from_importers(self):
        # common 里的名字是被别的模块 from-import 过去的，打桩要把每一份都换掉
        orig = launcher_api.common._fmt_size
        with mock.patch.object(wa, "_fmt_size", lambda n: "桩"):
            self.assertEqual(launcher_api.common._fmt_size(1), "桩")
            self.assertEqual(launcher_api.models._fmt_size(1), "桩")
        self.assertIs(launcher_api.common._fmt_size, orig)
        self.assertIs(launcher_api.models._fmt_size, orig)

    def test_plain_assignment_and_restore(self):
        orig = wa._TK_SETTLE
        wa._TK_SETTLE = -1
        try:
            self.assertEqual(launcher_api.diag._TK_SETTLE, -1)
        finally:
            wa._TK_SETTLE = orig
        self.assertEqual(launcher_api.diag._TK_SETTLE, orig)


if __name__ == "__main__":
    unittest.main()
