"""
查看使用计数的脚本：周 / 月怎么划分、报告怎么列、--prepare 要传哪些文件、旧的 CSV 怎么接着写。
运行：python -m unittest discover -s tests -p "test_usage_stats.py"
"""
import os as _os, sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
_sys.path.insert(0, _os.path.join(_ROOT, "app"))
_sys.path.insert(0, _os.path.join(_ROOT, "tools"))
import csv
import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

import usage_ping  # noqa: E402
import usage_stats  # noqa: E402

NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)    # 2026-W53，12 月


class KeysTest(unittest.TestCase):
    def test_same_names_as_the_launcher_downloads(self):
        """脚本传的文件名必须和启动器下载的一致，不然传了也没人下"""
        for day in (datetime(2026, 12, 21, tzinfo=timezone.utc), NOW, datetime(2027, 1, 1, tzinfo=timezone.utc),
                    datetime(2027, 1, 4, tzinfo=timezone.utc), datetime(2028, 2, 29, tzinfo=timezone.utc)):
            week, month = usage_ping.period_keys(day)
            self.assertEqual(usage_stats.week_key(day), week)
            self.assertEqual(usage_stats.month_key(day), month)
            self.assertTrue(usage_stats.WEEK.match(usage_ping.active_url("week", week).rsplit("/", 1)[-1]))
            self.assertTrue(usage_stats.MONTH.match(usage_ping.active_url("month", month).rsplit("/", 1)[-1]))

    def test_week_keys_cross_year_without_gaps(self):
        self.assertEqual(usage_stats.week_keys(NOW, 3), ["2026-W53", "2027-W01", "2027-W02"])

    def test_month_keys_cross_year(self):
        self.assertEqual(usage_stats.month_keys(NOW, 3), ["2026-12", "2027-01", "2027-02"])

    def test_previous_keys_oldest_first(self):
        ws, ms = usage_stats.previous_keys(NOW, 3, 3)
        self.assertEqual(ws, ["2026-W51", "2026-W52", "2026-W53"])
        self.assertEqual(ms, ["2026-10", "2026-11", "2026-12"])


class PrepareTest(unittest.TestCase):
    def test_missing_assets_skips_uploaded_ones(self):
        counts = {"user.txt": 5, "week-2026-W53.txt": 0, "month-2027-01.txt": 0}
        todo = usage_stats.missing_assets(counts, NOW, 1)
        self.assertNotIn("week-2026-W53.txt", todo)
        self.assertNotIn("month-2027-01.txt", todo)
        self.assertIn("week-2027-W01.txt", todo)
        self.assertIn("month-2026-12.txt", todo)
        self.assertEqual(len(todo), 53 + 13 - 2)
        self.assertEqual(len(set(todo)), len(todo))

    def test_every_week_of_the_coming_year_is_covered(self):
        todo = set(usage_stats.missing_assets({}, NOW, 1))
        day = NOW
        for _ in range(365):
            self.assertIn(f"week-{usage_stats.week_key(day)}.txt", todo)
            self.assertIn(f"month-{usage_stats.month_key(day)}.txt", todo)
            day += usage_stats.timedelta(days=1)


class ReportTest(unittest.TestCase):
    def counts(self, weeks_ahead=20):
        c = {"user.txt": 1200, "update.txt": 3400, "decoy.txt": 0,
             "week-2026-W52.txt": 610, "week-2026-W53.txt": 180,
             "month-2026-11.txt": 0, "month-2026-12.txt": 905, "month-2027-01.txt": 0}
        for k in usage_stats.week_keys(NOW, weeks_ahead + 1)[1:]:
            c[f"week-{k}.txt"] = 0
        return c

    def test_lists_recent_periods_and_marks_current(self):
        lines, row = usage_stats.report(self.counts(), NOW)
        text = "\n".join(lines)
        self.assertIn("用户 1200  更新人次 3400", lines[0])
        self.assertIn("2026-W52  610", text)
        self.assertIn("2026-W53  180  （进行中）", text)
        self.assertIn("2026-12  905  （进行中）", text)
        self.assertIn("2026-W51  —", text)          # 那一期没有文件
        self.assertNotIn("提醒", text)
        self.assertEqual(row[1:], [1200, 3400, "2026-W53", 180, "2026-W52", 610, "2026-12", 905, "2026-11", 0])

    def test_warns_when_files_run_low(self):
        text = "\n".join(usage_stats.report(self.counts(weeks_ahead=3), NOW)[0])
        self.assertIn("只剩 3 期", text)

    def test_before_first_prepare(self):
        text = "\n".join(usage_stats.report({"user.txt": 9, "update.txt": 2}, NOW)[0])
        self.assertIn("还没传文件", text)

    def test_old_three_column_csv_is_kept(self):
        d = tempfile.mkdtemp()
        path = os.path.join(d, "usage_stats.csv")
        with open(path, "w", encoding="utf-8", newline="") as f:
            csv.writer(f).writerows([["time", "users", "updates"], ["2026-12-01 10:00", "1000", "3000"]])
        lines, row = usage_stats.report(self.counts(), NOW)
        with mock.patch.object(usage_stats, "CSV", path):
            usage_stats.append_csv(row, lines)
        self.assertIn("用户 +200  更新 +400", lines[1])
        with open(path, encoding="utf-8") as f:
            rows = list(csv.reader(f))
        self.assertEqual(rows[0], usage_stats.CSV_HEAD)
        self.assertEqual(rows[1], ["2026-12-01 10:00", "1000", "3000"])
        self.assertEqual(rows[2][3:5], ["2026-W53", "180"])


if __name__ == "__main__":
    unittest.main()
