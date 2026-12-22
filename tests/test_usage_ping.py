"""
匿名使用计数：每台电脑只算一次用户；升到新版本算一次更新；同版本不重复；失败下次再试；可关闭。
周活 / 月活：每周、每月第一次打开各计一次；那一期的文件还没传就不计、下次再试。
运行：python -m unittest tests.test_usage_ping
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "app"))
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

import usage_ping  # noqa: E402


class _Missing:
    status_code = 404
    content = b"Not Found"


def _is_active(url):
    name = url.rsplit("/", 1)[-1]
    return name.startswith(("week-", "month-"))


class _Resp:
    status_code = 200
    content = b"ok\n"


class UsagePingTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.marker = os.path.join(self.dir, "WWY", "launcher_usage.json")
        self.hits = []          # user.txt / update.txt 的下载
        self.active = []        # 周 / 月文件的下载
        self.missing = set()    # 还没传到 Release 的文件（返回 404）
        self.version = "3.1.030"
        self.online = True
        self.now = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)   # 周一，2026-W52

        def fake_get(url, **kw):
            if not self.online:
                raise usage_ping.requests.ConnectionError("down")
            if _is_active(url):
                self.active.append(url.rsplit("/", 1)[-1])
                return _Missing() if url.rsplit("/", 1)[-1] in self.missing else _Resp()
            self.hits.append(url)
            return _Resp()

        real_keys = usage_ping.period_keys
        p0 = mock.patch.object(usage_ping, "period_keys", side_effect=lambda now=None: real_keys(now or self.now))
        p0.start()
        self.addCleanup(p0.stop)

        p1 = mock.patch.object(usage_ping.requests, "get", side_effect=fake_get)
        p2 = mock.patch.object(usage_ping, "_current_version", side_effect=lambda cfg: self.version)
        p3 = mock.patch.object(usage_ping, "_candidates", side_effect=lambda url, cfg: [url])
        for p in (p1, p2, p3):
            p.start()
            self.addCleanup(p.stop)

    def run_ping(self, cfg=None):
        """只看用户 / 更新两项（原有的测试）；完整结果在 self.last"""
        self.last = usage_ping.ping(cfg or {}, marker=self.marker)
        return {k: self.last[k] for k in ("user", "update")}

    def active_done(self):
        return {k: self.last[k] for k in ("week", "month")}

    def test_first_run_counts_user_once(self):
        self.assertEqual(self.run_ping(), {"user": True, "update": False})
        self.assertEqual(self.run_ping(), {"user": False, "update": False})
        self.assertEqual(self.hits, [usage_ping.USER_URL])

    def test_new_version_counts_update_once(self):
        self.run_ping()
        self.version = "3.1.031"
        self.assertEqual(self.run_ping(), {"user": False, "update": True})
        self.assertEqual(self.run_ping(), {"user": False, "update": False})
        self.assertEqual(self.hits, [usage_ping.USER_URL, usage_ping.UPDATE_URL])
        with open(self.marker, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["version"], "3.1.031")

    def test_offline_retries_next_time(self):
        self.online = False
        self.assertEqual(self.run_ping(), {"user": False, "update": False})
        with open(self.marker, encoding="utf-8") as f:
            self.assertNotIn("user_counted", json.load(f))
        self.online = True
        self.assertEqual(self.run_ping(), {"user": True, "update": False})

    def test_unwritable_marker_never_counts(self):
        blocker = os.path.join(self.dir, "afile")
        open(blocker, "w").close()
        bad = os.path.join(blocker, "WWY", "launcher_usage.json")   # 父目录是个文件，写不进去
        for _ in range(3):
            usage_ping.ping({}, marker=bad)
        self.assertEqual(self.hits, [])

    def test_two_launchers_at_once_count_once(self):
        os.makedirs(os.path.dirname(self.marker), exist_ok=True)
        open(self.marker + ".lock", "w").close()      # 另一个启动器正在计
        self.assertEqual(self.run_ping(), {"user": False, "update": False})
        old = usage_ping.time.time() - usage_ping.LOCK_STALE - 10
        os.utime(self.marker + ".lock", (old, old))   # 锁过期了（那个进程中途没了）
        self.assertEqual(self.run_ping(), {"user": True, "update": False})
        self.assertFalse(os.path.exists(self.marker + ".lock"))

    def test_switching_git_and_zip_copies_counts_update_once(self):
        self.run_ping()
        for v in ["3.1.033", "3.1.032", "3.1.033", "3.1.032"]:
            self.version = v
            self.run_ping()
        self.assertEqual(self.hits.count(usage_ping.UPDATE_URL), 1)

    def test_read_timeout_does_not_try_next_mirror(self):
        calls = []

        def slow(url, **kw):
            calls.append(url)
            if url.startswith("https://a/"):
                raise usage_ping.requests.ReadTimeout("slow")
            return _Resp()

        cands = lambda url, cfg: ["https://a/" + url, "https://b/" + url]
        with mock.patch.object(usage_ping.requests, "get", side_effect=slow), \
                mock.patch.object(usage_ping, "_candidates", side_effect=cands):
            self.assertEqual(self.run_ping(), {"user": False, "update": False})
        self.assertEqual(len(calls), 1)

    def test_connect_error_tries_next_mirror(self):
        calls = []

        def down(url, **kw):
            calls.append(url)
            if url.startswith("https://a/"):
                raise usage_ping.requests.ConnectTimeout("no route")
            return _Resp()

        cands = lambda url, cfg: ["https://a/" + url, "https://b/" + url]
        with mock.patch.object(usage_ping.requests, "get", side_effect=down), \
                mock.patch.object(usage_ping, "_candidates", side_effect=cands):
            self.assertEqual(self.run_ping(), {"user": True, "update": False})
        self.assertEqual([u for u in calls if not _is_active(u)],
                         ["https://a/" + usage_ping.USER_URL, "https://b/" + usage_ping.USER_URL])

    def test_opt_out(self):
        self.assertEqual(self.run_ping({"usage_ping": False}), {"user": False, "update": False})
        self.assertEqual(self.hits, [])
        self.assertEqual(self.active, [])

    # ---- 周活 / 月活 ----

    def test_period_keys_use_utc_and_iso_week(self):
        keys = usage_ping.period_keys
        self.assertEqual(keys(datetime(2026, 12, 21, 0, 0, tzinfo=timezone.utc)), ("2026-W52", "2026-12"))
        self.assertEqual(keys(datetime(2026, 12, 27, 23, 59, tzinfo=timezone.utc)), ("2026-W52", "2026-12"))
        self.assertEqual(keys(datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc)), ("2026-W53", "2026-12"))
        # 跨年那一周：2027-01-01 是周五，还属于 2026 年第 53 周，但月份已经是 2027-01
        self.assertEqual(keys(datetime(2027, 1, 1, 0, 0, tzinfo=timezone.utc)), ("2026-W53", "2027-01"))
        self.assertEqual(keys(datetime(2027, 1, 4, 0, 0, tzinfo=timezone.utc)), ("2027-W01", "2027-01"))

    def test_first_run_counts_week_and_month_once(self):
        self.run_ping()
        self.assertEqual(self.active_done(), {"week": True, "month": True})
        self.run_ping()
        self.run_ping()
        self.assertEqual(self.active_done(), {"week": False, "month": False})
        self.assertEqual(self.active, ["week-2026-W52.txt", "month-2026-12.txt"])

    def test_new_week_counts_week_only(self):
        self.run_ping()
        self.now = datetime(2026, 12, 29, 3, 0, tzinfo=timezone.utc)    # 下一周，还是 12 月
        self.run_ping()
        self.assertEqual(self.active_done(), {"week": True, "month": False})
        self.run_ping()
        self.assertEqual(self.active, ["week-2026-W52.txt", "month-2026-12.txt", "week-2026-W53.txt"])

    def test_new_month_same_week_counts_month_only(self):
        self.now = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)   # 2026-W53
        self.run_ping()
        self.now = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)     # 还是 2026-W53，月份换了
        self.run_ping()
        self.assertEqual(self.active_done(), {"week": False, "month": True})
        self.assertEqual(self.active, ["week-2026-W53.txt", "month-2026-12.txt", "month-2027-01.txt"])

    def test_old_user_without_period_marks_gets_counted(self):
        """老版本留下的记号里没有周 / 月：升级后第一次打开各计一次，不重复算用户"""
        os.makedirs(os.path.dirname(self.marker))
        with open(self.marker, "w", encoding="utf-8") as f:
            json.dump({"user_counted": "2026-11-21", "version": "3.1.030"}, f)
        self.assertEqual(self.run_ping(), {"user": False, "update": False})
        self.assertEqual(self.active_done(), {"week": True, "month": True})
        self.assertEqual(self.hits, [])

    def test_missing_period_file_is_not_marked_and_retried(self):
        """那一期的文件还没传到 Release（404）：不记号，传好以后再打开就计上"""
        self.missing = {"week-2026-W52.txt"}
        self.run_ping()
        self.assertEqual(self.active_done(), {"week": False, "month": True})
        self.missing = set()
        self.run_ping()
        self.assertEqual(self.active_done(), {"week": True, "month": False})
        self.assertEqual(self.active.count("month-2026-12.txt"), 1)

    def test_offline_counts_nothing_then_everything(self):
        self.online = False
        self.run_ping()
        self.assertEqual(self.active_done(), {"week": False, "month": False})
        self.online = True
        self.run_ping()
        self.assertEqual(self.last, {"user": True, "update": False, "week": True, "month": True})

    def test_unwritable_marker_does_not_count_periods(self):
        """记号存不下的老用户：不计周 / 月，不然每次打开都会再计一遍"""
        os.makedirs(os.path.dirname(self.marker))
        with open(self.marker, "w", encoding="utf-8") as f:
            json.dump({"user_counted": "2026-11-21", "version": "3.1.030"}, f)
        with mock.patch.object(usage_ping, "_save", return_value=False):
            self.run_ping()
        self.assertEqual(self.active, [])

    def test_background_rechecks_while_left_open(self):
        """启动器一直开着：隔一阵再看一眼，跨周了就计上新的一周"""
        done = []

        def fake_ping(cfg):
            done.append(len(done))
            if len(done) >= 3:
                raise SystemExit     # 结束后台线程

        with mock.patch.object(usage_ping, "ping", side_effect=fake_ping), \
                mock.patch.object(usage_ping.threading, "excepthook", lambda a: None):
            t = usage_ping.start_background({}, delay=0, recheck=0.01)
            t.join(5)
        self.assertEqual(len(done), 3)


if __name__ == "__main__":
    unittest.main()
