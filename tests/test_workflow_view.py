"""
工作流预览（app/workflow_view.py）和隐藏标题栏（app/window_frame.py）的回归测试。
运行：python -m unittest tests.test_workflow_view
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "app"))
import json
import os
import re
import struct
import tempfile
import types
import unittest
import zlib
from unittest import mock

import meta_engine as me  # noqa: E402
import window_frame  # noqa: E402
import workflow_view as wv  # noqa: E402
from launcher_api import imageinfo, outputs  # noqa: E402

ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))

WORKFLOW = {
    "nodes": [
        {"id": 1, "type": "CheckpointLoaderSimple", "pos": [0, 0], "size": [300, 100], "inputs": [],
         "outputs": [{"name": "MODEL", "type": "MODEL", "links": [1]}], "widgets_values": ["a.safetensors"]},
        {"id": 2, "type": "KSampler", "pos": {"0": 400, "1": 0}, "size": {"0": 300, "1": 260}, "mode": 4,
         "inputs": [{"name": "model", "type": "MODEL", "link": 1}], "outputs": [],
         "widgets_values": [123, "randomize", 20, 7, "euler", "normal", 1]},
    ],
    "links": [[1, 1, 0, 2, 0, "MODEL"]],
    "groups": [{"title": "组", "bounding": [-10, -10, 800, 400], "color": "#3f789e"}],
}
PROMPT = {
    "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": "a.safetensors"}},
    "2": {"class_type": "KSampler", "inputs": {"model": ["1", 0], "seed": 5, "steps": 20}},
    "3": {"class_type": "VAEDecode", "inputs": {"samples": ["2", 0], "vae": ["1", 2]}},
}


def png(path, texts):
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
    data = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
    for k, v in texts.items():
        data += chunk(b"tEXt", k.encode() + b"\0" + v.encode("latin-1"))
    data += chunk(b"IDAT", zlib.compress(b"\0\0\0\0")) + chunk(b"IEND", b"")
    with open(path, "wb") as f:
        f.write(data)


def count(v):
    return sum(len(s["nodes"]) for s in v["scopes"].values())


class ViewTest(unittest.TestCase):
    def test_workflow_keeps_layout_names_and_mode(self):
        v = wv.from_workflow(WORKFLOW)
        s = v["scopes"][""]
        n = {x["id"]: x for x in s["nodes"]}
        self.assertFalse(v["auto"])
        self.assertEqual((n["2"]["x"], n["2"]["w"], n["2"]["mode"]), (400, 300, 4))
        self.assertEqual(dict(n["2"]["widgets"])["steps"], "20")
        self.assertEqual(dict(n["2"]["widgets"])["sampler_name"], "euler")
        self.assertEqual(s["links"][0][:4], ["1", 0, "2", 0])
        self.assertEqual(s["groups"][0]["title"], "组")
        self.assertEqual(count(v), 2)

    def test_prompt_only_is_laid_out_left_to_right_without_overlap(self):
        v = wv.from_prompt(PROMPT)
        n = {x["id"]: x for x in v["scopes"][""]["nodes"]}
        self.assertTrue(v["auto"])
        self.assertLess(n["1"]["x"] + n["1"]["w"], n["2"]["x"])
        self.assertLess(n["2"]["x"] + n["2"]["w"], n["3"]["x"])
        self.assertEqual(len(v["scopes"][""]["links"]), 3)

    def test_prompt_cycle_does_not_hang(self):
        v = wv.from_prompt({"1": {"class_type": "A", "inputs": {"x": ["2", 0]}},
                            "2": {"class_type": "B", "inputs": {"x": ["1", 0]}}})
        self.assertEqual(count(v), 2)

    def test_dirty_values_survive(self):
        wf = json.loads(json.dumps(WORKFLOW))
        wf["nodes"][1]["widgets_values"] = [[1, 2], {"a": 1}, None, float("1e300"), True]
        wf["nodes"].append({"id": 9, "type": "Odd", "pos": None, "size": "x"})
        wf["links"].append([5, 77, 0, 88, 0, "X"])       # 指向不存在的节点
        v = wv.from_workflow(wf)
        self.assertEqual(count(v), 3)
        json.dumps(v, allow_nan=False)


class ApiTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = d.name

    def path(self, name, texts):
        p = os.path.join(self.dir, name)
        png(p, texts)
        return p

    def test_image_workflow_roundtrip(self):
        p = self.path("a.png", {"workflow": json.dumps(WORKFLOW), "prompt": json.dumps(PROMPT)})
        self.assertTrue(wv.has_workflow(p, "comfyui"))
        r = imageinfo.workflow_response(me.read_metadata(p, 100))
        self.assertTrue(r["ok"], r)
        self.assertFalse(r["view"]["auto"])
        self.assertEqual((r["view"]["stats"]["nodes"], r["view"]["stats"]["off"]), (2, 1))

    def test_plain_image_has_no_workflow(self):
        p = self.path("b.png", {"parameters": "1girl\nSteps: 20, Sampler: Euler, CFG scale: 7, Seed: 1, Size: 1x1"})
        self.assertFalse(wv.has_workflow(p, "webui"))
        self.assertFalse(imageinfo.workflow_response(me.read_metadata(p, 100))["ok"])

    def test_outputs_workflow(self):
        p = self.path("c.png", {"prompt": json.dumps(PROMPT)})
        api = types.SimpleNamespace()
        for got, ok in ((p, True), (os.path.join(self.dir, "没了.png"), False), (None, False)):
            idx = types.SimpleNamespace(path_of=lambda _i, g=got: (g, 0))
            with mock.patch.object(outputs, "_outidx", return_value=idx):
                self.assertEqual(outputs._api_outputs_workflow(api, 1)["ok"], ok)

    def test_meta_workflow_needs_image(self):
        self.assertFalse(imageinfo._api_meta_workflow(types.SimpleNamespace(_meta_meta=None))["ok"])


class PageTest(unittest.TestCase):
    def test_every_id_used_by_the_viewer_exists(self):
        html = open(os.path.join(ROOT, "web", "index.html"), encoding="utf-8").read()
        for name in ("workflow.js", "winframe.js"):
            js = open(os.path.join(ROOT, "web", "js", name), encoding="utf-8").read()
            made = set(re.findall(r'\.id\s*=\s*"([\w-]+)"', js)) | set(re.findall(r'id="([\w-]+)"', js))
            for i in set(re.findall(r'\$\("#([\w-]+)"\)', js)) - made:
                self.assertIn(f'id="{i}"', html, f"{name}: #{i}")


class FrameTest(unittest.TestCase):
    def test_top_inset(self):
        self.assertEqual(window_frame.top_inset(False, 8), 0)
        self.assertEqual(window_frame.top_inset(True, 8), 8)

    def test_no_window_is_harmless(self):
        f = window_frame.WindowFrame(True)
        self.assertFalse(f.state()["on"])
        self.assertFalse(f.command("close")["ok"])
        self.assertTrue(f.drag("top")["ok"])
        f._check_ready()
        self.assertFalse(f.enabled)       # 页面没报到：标题栏还回来

    def test_ready_page_keeps_hidden(self):
        f = window_frame.WindowFrame(True)
        f.page_ready()
        f._check_ready()
        self.assertTrue(f.enabled)

    def test_unknown_command(self):
        f = window_frame.WindowFrame(True)
        f.hwnd, f._user32 = 1, mock.Mock()
        self.assertFalse(f.command("format")["ok"])
        f._user32.PostMessageW.assert_not_called()


if __name__ == "__main__":
    unittest.main()
