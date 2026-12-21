"""
「当前版本」显示错误：从旧的大版本（如 3.1 时代）直接更新到 4.0 后，界面显示 V3.1.065。

原因：更新是旧进程做的，它内存里的大版本表只有 3.1 一档，把 version_of(243) = "3.1.065"
写进了 version.json；重启后新代码原样读这个字符串。
运行：python -m unittest tests.test_version_display
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "app"))
import json
import os
import tempfile
import unittest
from unittest import mock

import updater  # noqa: E402

SHA = "78f6b40" + "0" * 33


class VersionDisplayTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.vfile = os.path.join(self.tmp.name, "version.json")
        p = mock.patch.object(updater, "VERSION_FILE", self.vfile)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(updater, "APP_DIR", self.tmp.name)   # 没有 .git，走 version.json
        p.start()
        self.addCleanup(p.stop)

    def _write(self, **data):
        with open(self.vfile, "w", encoding="utf-8") as f:
            json.dump(data, f)

    def test_stale_version_string_is_recomputed_from_count(self):
        self._write(version="3.1.065", commit=SHA, count=243, updated_at="2026-12-20 19:00:00")
        info = updater.get_local_info({})
        self.assertEqual(info["version"], "4.0.002")
        self.assertEqual(info["commit"], "78f6b40")
        self.assertEqual(info["count"], 243)

    def test_no_count_keeps_the_written_string(self):
        self._write(version="3.0.050", commit=SHA)
        self.assertEqual(updater.get_local_info({})["version"], "3.0.050")

    def test_repair_rewrites_the_file_and_keeps_other_fields(self):
        self._write(version="3.1.065", commit=SHA, count=243, updated_at="2026-12-20 19:00:00")
        logs = []
        self.assertEqual(updater.repair_version_file(logs.append), "4.0.002")
        with open(self.vfile, encoding="utf-8") as f:
            data = json.load(f)
        self.assertEqual(data, {"version": "4.0.002", "commit": SHA, "count": 243,
                                "updated_at": "2026-12-20 19:00:00"})
        self.assertEqual(len(logs), 1)
        self.assertIn("3.1.065", logs[0])

    def test_repair_leaves_a_correct_file_alone(self):
        self._write(version="4.0.002", commit=SHA, count=243)
        before = os.path.getmtime(self.vfile)
        self.assertIsNone(updater.repair_version_file())
        self.assertEqual(os.path.getmtime(self.vfile), before)

    def test_repair_survives_missing_or_broken_file(self):
        self.assertIsNone(updater.repair_version_file())
        with open(self.vfile, "w", encoding="utf-8") as f:
            f.write("{ 不是 json")
        self.assertIsNone(updater.repair_version_file())

    def test_update_writes_version_with_the_new_code_eras(self):
        # 旧进程：内存里只有 3.1 一档；磁盘上的 updater.py 已被覆盖成带 4.0 的新文件
        os.makedirs(os.path.join(self.tmp.name, "app"))
        with open(os.path.join(self.tmp.name, "app", "updater.py"), "w", encoding="utf-8") as f:
            f.write('VERSION_ERAS = [\n    (241, "4.0"),   # 注释\n    (221, "3.2"),\n    (178, "3.1"),\n]\n')
        self._write(version="3.1.040", commit="a" * 40, count=218)
        remote = {"sha": SHA, "short": SHA[:7], "count": 243, "message": "", "date": ""}
        with mock.patch.object(updater, "VERSION_ERAS", [(178, "3.1")]), \
                mock.patch.object(updater, "_update_via_zip", return_value=remote):
            out = updater.perform_update({})
        self.assertEqual(out["version"], "4.0.002")
        with open(self.vfile, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["version"], "4.0.002")

    def test_eras_on_disk_unreadable_falls_back_to_memory(self):
        self.assertIsNone(updater._eras_on_disk())
        self.assertEqual(updater.version_of(243, None), "4.0.002")


class CompareByCountTest(unittest.TestCase):
    """两边都有提交数时按提交数比，不看 sha。"""

    def _check(self, local, remote):
        with mock.patch.object(updater, "get_local_info", return_value=local), \
                mock.patch.object(updater, "get_remote_info", return_value=remote), \
                mock.patch.object(updater, "_remote_changelog", return_value=[]):
            return updater.check_update({})

    def test_fresh_zip_user_is_not_told_to_update(self):
        # 仓库里的 version.json 记的是发版提交的上一个提交：sha 对不上，提交数相同
        local = {"version": "4.0.002", "commit": "6a47ae2", "sha": "6a47ae2" + "0" * 33,
                 "count": 243, "source": "version.json"}
        remote = {"sha": SHA, "short": SHA[:7], "message": "chore: bump", "date": "2026-12-20", "count": 243}
        self.assertFalse(self._check(local, remote)["has_update"])

    def test_newer_count_is_an_update(self):
        local = {"version": "4.0.001", "commit": "1111111", "sha": "1" * 40, "count": 242, "source": "git"}
        remote = {"sha": SHA, "short": SHA[:7], "message": "", "date": "", "count": 243}
        self.assertTrue(self._check(local, remote)["has_update"])

    def test_without_remote_count_falls_back_to_sha(self):
        local = {"version": "4.0.002", "commit": SHA[:7], "sha": SHA, "count": 243, "source": "git"}
        remote = {"sha": SHA, "short": SHA[:7], "message": "", "date": "", "count": None}
        self.assertFalse(self._check(local, remote)["has_update"])
        remote = dict(remote, sha="9" * 40, short="9999999")
        self.assertTrue(self._check(local, remote)["has_update"])


if __name__ == "__main__":
    unittest.main()
