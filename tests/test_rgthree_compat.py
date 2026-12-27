# -*- coding: utf-8 -*-
"""rgthree 的「递归执行优化」：只有旧版 rgthree 碰上新版 ComfyUI 才关，新版 rgthree 不碰、不提示"""
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app"))

import comfy_nodes  # noqa: E402

OLD = "execution.recursive_output_delete_if_changed = patched\n"


class RgthreeTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.rg = os.path.join(self.dir, "custom_nodes", "rgthree-comfy")
        os.makedirs(self.rg)
        self.cfg = os.path.join(self.rg, "rgthree_config.json")
        self.logs = []

    def run_fix(self, rgthree, execution="class PromptExecutor: pass\n"):
        for p, t in ((os.path.join(self.rg, "__init__.py"), rgthree), (os.path.join(self.dir, "execution.py"), execution)):
            with open(p, "w", encoding="utf-8") as f:
                f.write(t)
        return comfy_nodes.fix_rgthree_compat(self.dir, self.logs.append)

    def test_old_rgthree_is_turned_off_once(self):
        self.assertTrue(self.run_fix(OLD))
        with open(self.cfg, encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"patch_recursive_execution": False})
        self.assertFalse(self.run_fix(OLD))
        self.assertEqual(len(self.logs), 1)

    def test_new_rgthree_is_left_alone(self):
        self.assertFalse(self.run_fix("NODE_CLASS_MAPPINGS = {}\n"))
        self.assertFalse(os.path.exists(self.cfg))
        self.assertEqual(self.logs, [])

    def test_old_comfy_is_left_alone(self):
        self.assertFalse(self.run_fix(OLD, "def recursive_output_delete_if_changed(): pass\n"))


if __name__ == "__main__":
    unittest.main()
