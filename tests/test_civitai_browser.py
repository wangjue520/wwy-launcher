"""
内置浏览器逛 C 站（launcher_api/browser.py + embedded_browser.py）里不需要真窗口的部分：
认下载链接、挑文件、任务从排队走到完成、重复 / 已存在 / 取消 / 非模型下载。
运行：python -m unittest discover -s tests -p test_civitai_browser.py
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "app"))
import os
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

import embedded_browser as eb
from launcher_api import browser as br

INFO = {
    "model_id": 1, "version_id": 9208, "model_name": "EasyNegative", "version_name": "v1",
    "model_type": "TextualInversion", "base_model": "SD 1.5",
    "files": [
        {"name": "easynegative.safetensors", "sizeKB": 24, "primary": True,
         "downloadUrl": "https://civitai.com/api/download/models/9208?type=Model&format=SafeTensor"},
        {"name": "easynegative.pt", "sizeKB": 24,
         "downloadUrl": "https://civitai.com/api/download/models/9208?type=Model&format=PickleTensor"},
    ],
}
SIGNED = "https://b2.civitai.com/file/x/easynegative.safetensors?Authorization=abc"


class LinkTest(unittest.TestCase):
    def test_download_link_pattern(self):
        ok = ["https://civitai.com/api/download/models/9208",
              "https://civitai.com/api/download/models/9208?fileId=8955",
              "https://www.civitai.com/api/download/models/1?type=Model",
              "https://civitai.red/api/download/models/77", "http://civitai.green/api/download/models/5"]
        bad = ["https://civitai.com.evil.com/api/download/models/1", "https://evilcivitai.com/api/download/models/1",
               "https://evil.com/?u=https://civitai.com/api/download/models/1",
               "https://civitai.com/models/7808", "https://b2.civitai.com/file/x.safetensors", ""]
        for u in ok:
            self.assertTrue(br._DL_RE.match(u), u)
        for u in bad:
            self.assertFalse(br._DL_RE.match(u), u)
        self.assertEqual(br._DL_RE.match(ok[1]).group(1), "9208")

    def test_pick_file(self):
        self.assertEqual(br.pick_file(INFO, "EasyNegative.PT", "")["name"], "easynegative.pt")          # 按文件名
        self.assertEqual(br.pick_file(INFO, "", "https://civitai.com/api/download/models/9208?format=PickleTensor")["name"],
                         "easynegative.pt")                                                             # 按链接参数
        self.assertEqual(br.pick_file(INFO, "别的名字.bin", "https://civitai.com/api/download/models/9208")["name"],
                         "easynegative.safetensors")                                                    # 退到主文件
        self.assertIsNone(br.pick_file({"files": []}, "x", ""))

    def test_browser_args(self):
        env = {"WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS": "--foo --proxy-server=http://old:1 --remote-debugging-port=9333"}
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("WWY_BROWSER_DEBUG_PORT", None)
            self.assertEqual(eb._browser_args("http://127.0.0.1:7890"), "--foo --proxy-server=http://127.0.0.1:7890")
            self.assertEqual(eb._browser_args(""), "--foo")


class TaskTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cbrowser_")
        self.events, self.toasts, self.calls = [], [], []
        api = types.SimpleNamespace(cfg={"webui_branch": "neo", "civitai_api_key": "KEY"})
        api._emit = lambda scope, type_, **d: self.events.append((scope, type_, d))

        def spawn(fn, name="w"):
            t = threading.Thread(target=fn, daemon=True)
            t.start()
            return t
        api._spawn = spawn
        self.api = api
        self.gate = threading.Event()       # 下载「进行中」卡在这里，测重复 / 取消
        self.gate.set()

        def download_file(file_info, dest, api_key, progress_cb=None, cancel_flag=None):
            self.calls.append((file_info["downloadUrl"], file_info["name"], dest, api_key))
            while not self.gate.wait(0.02):
                if cancel_flag and cancel_flag():
                    raise br.cd.CivitaiError("下载已取消")
            os.makedirs(dest, exist_ok=True)
            path = os.path.join(dest, file_info["name"])
            with open(path, "wb") as f:
                f.write(b"x" * 10)
            if progress_cb:
                progress_cb(10, 10)
            return path, True

        ps = [
            mock.patch.object(br.cd, "fetch_version_info", lambda parsed, key=None: dict(INFO, files=[dict(f) for f in INFO["files"]])),
            mock.patch.object(br.cd, "sniff_remote_role", lambda f, *a, **k: None),
            mock.patch.object(br.cd, "download_file", download_file),
            mock.patch.object(br.cd, "save_sidecar_metadata", lambda *a, **k: None),
            mock.patch.object(br.cd, "download_preview_image", lambda *a, **k: None),
            mock.patch.object(br.api_civitai, "_role_dest", lambda self_, role, fallback: (os.path.join(self.tmp, "emb"), "embeddings")),
            mock.patch.object(br.api_civitai, "_relocate_by_content", lambda self_, path, *a: path),
            mock.patch.object(br.api_library, "_auto_organize_if_lora", lambda *a, **k: None),
            mock.patch.object(br.eb, "toast", lambda window, text, kind="", ms=0: self.toasts.append((text, kind))),
        ]
        for p in ps:
            p.start()
            self.addCleanup(p.stop)

    def tasks(self):
        return br._api_civitai_browser_state(self.api)["tasks"]

    def wait(self, pred, sec=5):
        end = time.time() + sec
        while time.time() < end:
            if pred():
                return True
            time.sleep(0.02)
        return False

    def click(self, name="easynegative.safetensors", frm="https://civitai.com/api/download/models/9208?fileId=1", url=SIGNED):
        br._on_download(self.api, {"url": url, "filename": name, "size": 10, "from": frm, "page": "https://civitai.com/models/1"})

    def test_download_goes_to_folder_with_signed_url(self):
        self.click()
        self.assertTrue(self.wait(lambda: self.tasks() and self.tasks()[0]["state"] == "done"))
        t = self.tasks()[0]
        self.assertEqual(t["path"], os.path.join(self.tmp, "emb", "easynegative.safetensors"))
        self.assertEqual(t["folder"], "embeddings")
        # 用网页拿到的签名地址下，不带 Key（地址本身已经鉴权过了）
        self.assertEqual(self.calls, [(SIGNED, "easynegative.safetensors", os.path.join(self.tmp, "emb"), None)])
        self.assertTrue(any(k == "ok" and "下载完成" in s for s, k in self.toasts))
        self.assertTrue(any(e[:2] == ("cbrowser", "task") for e in self.events))

    def test_existing_file_is_not_downloaded_again(self):
        self.click()
        self.assertTrue(self.wait(lambda: self.tasks() and self.tasks()[0]["state"] == "done"))
        self.click()
        self.assertTrue(self.wait(lambda: len(self.tasks()) == 2 and self.tasks()[1]["state"] == "done"))
        self.assertIn("没有重复下载", self.tasks()[1]["note"])
        self.assertEqual(len(self.calls), 1)

    def test_same_file_twice_while_running_is_refused(self):
        self.gate.clear()
        self.click()
        self.assertTrue(self.wait(lambda: self.tasks() and self.tasks()[0]["state"] == "downloading"))
        self.click()
        self.assertEqual(len(self.tasks()), 1)
        self.assertTrue(any("已经在下了" in s for s, _ in self.toasts))
        self.gate.set()
        self.assertTrue(self.wait(lambda: self.tasks()[0]["state"] == "done"))

    def test_cancel_running_and_queued(self):
        self.gate.clear()
        self.click()
        self.click(name="easynegative.pt")
        self.assertTrue(self.wait(lambda: len(self.tasks()) == 2 and self.tasks()[0]["state"] == "downloading"))
        self.assertEqual(self.tasks()[1]["state"], "queued")
        self.assertTrue(br._api_civitai_browser_cancel(self.api, self.tasks()[1]["id"])["ok"])
        self.assertEqual(self.tasks()[1]["state"], "cancelled")
        self.assertTrue(br._api_civitai_browser_cancel(self.api, self.tasks()[0]["id"])["ok"])
        self.assertTrue(self.wait(lambda: self.tasks()[0]["state"] == "cancelled"))
        self.assertEqual(self.tasks()[0]["error"], "")
        self.assertFalse(br._api_civitai_browser_cancel(self.api, self.tasks()[0]["id"])["ok"])
        self.assertEqual(br._api_civitai_browser_clear_done(self.api)["tasks"], [])

    def test_locate_follows_file_moved_into_subfolder(self):
        # LoRA 下完被自动归类挪进子文件夹：「打开所在文件夹」要找得到
        self.click()
        self.assertTrue(self.wait(lambda: self.tasks() and self.tasks()[0]["state"] == "done"))
        task = br._st(self.api)["tasks"][0]
        self.assertEqual(br.locate(task), task["path"])
        sub = os.path.join(self.tmp, "emb", "SD1.5", "画风")
        os.makedirs(sub)
        moved = os.path.join(sub, os.path.basename(task["path"]))
        os.replace(task["path"], moved)
        self.assertEqual(br.locate(task), moved)
        os.remove(moved)
        self.assertEqual(br.locate(task), os.path.join(self.tmp, "emb"))     # 文件没了：退到保存目录

    def test_non_model_download_is_ignored(self):
        self.click(name="click.zip", frm="", url="https://codeload.github.com/pallets/click/zip/refs/tags/8.1.7")
        self.assertEqual(self.tasks(), [])
        self.assertTrue(any(k == "error" and "只接管模型文件" in s for s, k in self.toasts))

    def test_expired_signed_url_says_click_again(self):
        def refused(*a, **k):
            e = br.cd.CivitaiError("下载被 b2 拒绝（403）")
            e.status = 403
            raise e
        with mock.patch.object(br.cd, "download_file", refused):
            self.click()
            self.assertTrue(self.wait(lambda: self.tasks() and self.tasks()[0]["state"] == "error"))
        self.assertIn("再点一次下载", self.tasks()[0]["error"])


if __name__ == "__main__":
    unittest.main()
