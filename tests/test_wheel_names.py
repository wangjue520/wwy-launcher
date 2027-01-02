"""
从 PyTorch 索引里认安装包（cuda_compat.wheel_py_re、torch_bootstrap._resolve_wheel、resolve_compat 往回退）。

2026-12-27 Forge Neo 换到 torch 2.15.0+cu134：
  · 配套的 torchvision 0.29.2+cu134 只发 py3-none 的通用包，以前只认 cp313 开头的，判成「索引里没有」，
    断点续传预下载作废，退回给 pip 从头下；
  · torch 2.15 不再发 CUDA 12 的包，GTX 10 系 / 旧驱动一个能装的都找不到。
索引页是照真实页面抄的几行，不联网。
运行：python -m unittest tests.test_wheel_names
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "app"))
import os
import re
import shutil
import tempfile
import unittest
from unittest.mock import patch

import config_manager as cm  # noqa: E402
import cuda_compat as cc  # noqa: E402
import torch_bootstrap as tb  # noqa: E402

SHA = "a" * 64
OFFICIAL = "https://download.pytorch.org/whl"
FILES = {
    "cu134/torch": ["torch-2.15.0%2Bcu134-cp312-cp312-win_amd64.whl", "torch-2.15.0%2Bcu134-cp313-cp313t-win_amd64.whl",
                    "torch-2.15.0%2Bcu134-cp313-cp313-manylinux_2_28_x86_64.whl",
                    "torch-2.15.0%2Bcu134-cp313-cp313-win_amd64.whl", "torch-2.16.0%2Bcu134-cp313-cp313-win_amd64.whl"],
    "cu134/torchvision": ["torchvision-0.29.2%2Bcu134-py3-none-manylinux_2_28_x86_64.whl",
                          "torchvision-0.29.2%2Bcu134-py3-none-win_amd64.whl"],
    "cu126/torch": ["torch-2.13.0%2Bcu126-cp313-cp313-win_amd64.whl", "torch-2.14.0%2Bcu126-cp313-cp313-win_amd64.whl",
                    "torch-2.14.1%2Bcu126-cp313-cp313-win_amd64.whl"],
    "cu126/torchvision": ["torchvision-0.28.0%2Bcu126-cp313-cp313-win_amd64.whl",
                          "torchvision-0.29.1%2Bcu126-cp313-cp313-win_amd64.whl"],
    "cu128/torch": ["torch-2.11.0%2Bcu128-cp313-cp313-win_amd64.whl"],
    "cu128/torchvision": ["torchvision-0.26.0%2Bcu128-cp313-cp313-win_amd64.whl"],
}
NEO = [("torch", "2.15.0+cu134"), ("torchvision", "0.29.2+cu134")]
LAUNCH_UTILS = '''
    torch_index_url = os.environ.get("TORCH_INDEX_URL", "https://download.pytorch.org/whl/cu134")
    torch_command = os.environ.get("TORCH_COMMAND", f"pip install torch==2.15.0+cu134 torchvision==0.29.2+cu134 --extra-index-url {torch_index_url}")
'''


class _Resp:
    def __init__(self, key):
        self.files = FILES.get(key)
        self.text = "\n".join(f'<a href="{OFFICIAL}/{key.split("/")[0]}/{n}#sha256={SHA}">{n.replace("%2B", "+")}</a><br/>'
                              for n in self.files or [])

    def raise_for_status(self):
        if self.files is None:
            raise OSError("404")


def _get(url, timeout=0):
    return _Resp("/".join(url.rstrip("/").split("/")[-2:]))


class WheelNamesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for p in (patch("requests.get", _get),
                  patch.object(cc, "_CACHE_PATH", os.path.join(self.tmp, "cache.json")),
                  patch.object(cc, "_FALLBACK_PATH", os.path.join(self.tmp, "fb.json"))):
            p.start()
            self.addCleanup(p.stop)

    def test_which_wheels_fit(self):
        pat = re.compile(cc.wheel_py_re("cp313") + "$")
        for tag in ("cp313-cp313", "py3-none", "py2.py3-none", "py39-none", "cp312-abi3", "cp313-abi3"):
            self.assertTrue(pat.match(tag), tag)
        for tag in ("cp313-cp313t", "cp312-cp312", "cp314-abi3", "cp314-cp314", "py2-none"):
            self.assertFalse(pat.match(tag), tag)

    def test_bootstrap_finds_universal_torchvision(self):
        for name, ver, fname in (("torch", "2.15.0+cu134", "torch-2.15.0%2Bcu134-cp313-cp313-win_amd64.whl"),
                                 ("torchvision", "0.29.2+cu134", "torchvision-0.29.2%2Bcu134-py3-none-win_amd64.whl")):
            url, sha = tb._resolve_wheel(OFFICIAL + "/cu134", name, ver, "cp313", print)
            self.assertEqual((url.rsplit("/", 1)[-1], sha), (fname, SHA))
        self.assertEqual(tb._resolve_wheel(OFFICIAL + "/cu134", "torch", "2.15.0+cu134", "cp311", print), (None, None))

    def test_index_versions(self):
        self.assertEqual(cc._index_versions(OFFICIAL + "/cu134", "torchvision", "cu134", "cp313"), {"0.29.2"})
        self.assertEqual(cc._index_versions(OFFICIAL + "/cu134", "torch", "cu134", "cp312"), {"2.15.0"})
        self.assertEqual(cc._index_versions(OFFICIAL + "/cu134", "torch", "cu134"), {"2.15.0", "2.16.0"})

    def resolve(self, driver, legacy=False, blackwell=False):
        with patch.object(cc, "is_legacy_gpu", return_value=legacy), \
                patch.object(cc, "is_blackwell_gpu", return_value=blackwell):
            return cc.resolve_compat([NEO], "cu134", lambda t: [f"{OFFICIAL}/{t}"], "cp313", driver)

    def test_steps_back_when_cuda12_is_gone(self):
        want = [("torch", "2.14.1+cu126"), ("torchvision", "0.29.1+cu126")]
        for kw in ({"driver": (13, 5), "legacy": True}, {"driver": (12, 6)}):
            got = self.resolve(**kw)
            self.assertEqual(got, (want, "cu126", OFFICIAL + "/cu126"), kw)
            self.assertEqual(self.resolve(**kw), got)      # 第二次走缓存，结果一样

    def test_blackwell_is_told_to_upgrade_driver(self):
        # 50 系只能用 cu128，那里最新是 2.11，差得太多：不硬退，提示升级驱动
        self.assertIsNone(self.resolve((12, 8), blackwell=True)[0])

    def overrides(self, installed):
        root = tempfile.mkdtemp(dir=self.tmp)
        os.makedirs(os.path.join(root, "modules"))
        with open(os.path.join(root, "modules", "launch_utils.py"), "w", encoding="utf-8") as f:
            f.write(LAUNCH_UTILS)
        sp = os.path.join(root, "python", "Lib", "site-packages")
        os.makedirs(sp)
        if installed:
            os.makedirs(os.path.join(sp, f"torch-{installed}.dist-info"))
        gpu = [{"name": "NVIDIA GeForce GTX 1080 Ti", "sm": 6.1}]
        with patch.object(cc, "is_legacy_gpu", return_value=True), patch.object(cc, "gpu_info", return_value=gpu), \
                patch.object(cc, "driver_cuda_version", return_value=(12, 9)), \
                patch.object(cc, "python_tag", return_value="cp313"), patch.dict(os.environ):
            os.environ.pop("TORCH_COMMAND", None)
            return cm.torch_compat_overrides({"mirror_mode": "never"}, root, [])

    def test_working_older_torch_is_not_downloaded_again(self):
        self.assertIn("torch==2.14.1+cu126", self.overrides("")[0]["TORCH_COMMAND"])
        self.assertFalse(self.overrides("2.13.0+cu126")[1])     # 老卡已经能用的 2.13：留着
        self.assertTrue(self.overrides("2.15.0+cu134")[1])      # 显卡用不了的：换
        self.assertTrue(self.overrides("2.9.1+cu126")[1])       # 旧得太多：换


if __name__ == "__main__":
    unittest.main()
