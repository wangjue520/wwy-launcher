"""
atomic_io（原子写）的单元测试：往返正确性、中文原样落盘、替换语义、
写失败时原文件完好且 .tmp 被清理。
运行：python -m unittest tests.test_atomic_io
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "app"))
import json
import os
import tempfile
import unittest
from unittest import mock

import atomic_io


class AtomicIOTest(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(prefix="atomic-")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("初始内容")
        self.addCleanup(os.remove, self.path)

    def assert_no_tmp(self):
        self.assertFalse(os.path.exists(self.path + ".tmp"), "成功后不应残留 .tmp")

    def test_text_roundtrip(self):
        atomic_io.atomic_write_text(self.path, "第一行\n第二行")
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "第一行\n第二行")
        self.assert_no_tmp()

    def test_json_roundtrip_chinese_literal(self):
        atomic_io.atomic_write_json(self.path, {"名字": "启动器", "n": 3})
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"名字": "启动器", "n": 3})
        # ensure_ascii=False：中文必须原样落盘而不是 \uXXXX
        with open(self.path, "rb") as f:
            self.assertIn("启动器".encode("utf-8"), f.read())
        self.assert_no_tmp()

    def test_json_format_matches_legacy_call_sites(self):
        # save_config / lora_trainer 等历史调用点的格式：indent=2、ensure_ascii=False
        data = {"a": 1, "b": ["x", "y"]}
        atomic_io.atomic_write_json(self.path, data)
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(f.read(), json.dumps(data, ensure_ascii=False, indent=2))
        atomic_io.atomic_write_json(self.path, data, indent=1)
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(f.read(), json.dumps(data, ensure_ascii=False, indent=1))

    def test_replaces_existing(self):
        atomic_io.atomic_write_text(self.path, "新内容")
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "新内容")
        self.assert_no_tmp()

    def test_write_failure_preserves_original_and_cleans_tmp(self):
        with mock.patch("json.dump", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                atomic_io.atomic_write_json(self.path, {"k": 1})
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "初始内容", "写失败时原文件必须完好")
        self.assertFalse(os.path.exists(self.path + ".tmp"), "失败后 .tmp 必须被清理")

    def test_unwritable_dir_raises(self):
        bad = os.path.join(tempfile.gettempdir(), "no-such-dir-xyz", "f.json")
        with self.assertRaises(OSError):
            atomic_io.atomic_write_json(bad, {})


if __name__ == "__main__":
    unittest.main()
