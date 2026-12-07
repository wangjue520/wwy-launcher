"""
「这台电脑上还找到的安装」：一键启动页不再列，改在实例管理页列出来、点一下添加为实例。
接口 detect_installs 给每条标上 current（当前实例的目录）和 added / instance（已经是哪个实例了）。
运行：python -m unittest tests.test_found_installs
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "app"))
import os
import shutil
import tempfile
import unittest
from unittest import mock

from launcher_api import instances as api_instances  # noqa: E402


class FoundInstallsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.dirs = {}
        for n in ("comfy", "neo", "other"):
            self.dirs[n] = os.path.join(self.tmp, n)
            os.makedirs(self.dirs[n])
        self.api = mock.Mock()
        self.api._installs_cache = [
            {"path": self.dirs["comfy"], "kind": "comfyui", "branch": "comfyui", "variant": "", "label": "ComfyUI"},
            {"path": self.dirs["neo"], "kind": "forge", "branch": "neo2", "variant": "", "label": "Forge Neo"},
            {"path": self.dirs["other"], "kind": "forge", "branch": "neo2", "variant": "", "label": "Forge Neo"}]
        self.api.cfg = {"webui_root": self.dirs["comfy"], "instances": [
            {"id": "a", "name": "我的 Comfy", "webui_root": self.dirs["comfy"]},
            # 配置里的写法和扫描到的不完全一样（大小写、末尾的斜杠）：还是同一个安装
            {"id": "b", "name": "Neo", "webui_root": self.dirs["neo"].upper() + os.sep},
            {"id": "c", "name": "还没填目录", "webui_root": ""}]}

    def test_marks_current_and_added(self):
        r = api_instances._api_detect_installs(self.api)
        got = {os.path.basename(i["path"]): (i["current"], i["added"], i["instance"]) for i in r["installs"]}
        self.assertEqual(got, {"comfy": (True, True, "我的 Comfy"), "neo": (False, True, "Neo"),
                               "other": (False, False, "")})
        self.assertEqual(self.api._installs_cache[0].get("added"), None)     # 缓存本身不带这些标记

    def test_rescan_only_on_refresh(self):
        import install_finder
        with mock.patch.object(install_finder, "find_installs", return_value=[]) as find:
            self.assertEqual(len(api_instances._api_detect_installs(self.api)["installs"]), 3)
            find.assert_not_called()
            self.assertEqual(api_instances._api_detect_installs(self.api, refresh=True)["installs"], [])
            find.assert_called_once()


if __name__ == "__main__":
    unittest.main()
