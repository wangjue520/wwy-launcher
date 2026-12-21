# -*- coding: utf-8 -*-
"""查看启动器使用计数（usage-ping Release 里那些小文件的下载次数）。

用法：
  python tools/usage_stats.py              看用户数、更新人次、最近几周的周活、最近几个月的月活
  python tools/usage_stats.py --prepare    把往后 3 年的周 / 月文件传到 Release（要装 gh 并登录过）
  python tools/usage_stats.py --prepare 5  往后 5 年

每次查看把结果追加到 tools/usage_stats.csv，隔几天跑一次就能看出走势。

周活 / 月活怎么来的：每台电脑在一周（一个月）里第一次打开启动器时，下载一次当期的文件
（week-2026-W52.txt、month-2026-12.txt），所以某一期文件的下载次数 ≈ 那一期打开过启动器的电脑数。
周、月都按 UTC 划分（北京时间周一 8:00、每月 1 号 8:00 换期）。正在进行的那一期数字还会涨。
没提前传文件的那一期下不到、就不计，所以 --prepare 要在文件用完之前跑（查看时快用完了会提醒）。
"""
import csv
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

import requests

REPO = "wangjue520/wwy-launcher"
TAG = "usage-ping"
API = f"https://api.github.com/repos/{REPO}/releases/tags/{TAG}"
CSV = os.path.join(os.path.dirname(os.path.abspath(__file__)), "usage_stats.csv")
WEEK = re.compile(r"^week-(\d{4}-W\d{2})\.txt$")
MONTH = re.compile(r"^month-(\d{4}-\d{2})\.txt$")
SHOW_WEEKS, SHOW_MONTHS = 8, 6
LOW_WEEKS = 8          # 传好的周文件只剩这么多期时提醒
HEADERS = {"Accept": "application/vnd.github+json"}


def week_key(d):
    year, week, _ = d.isocalendar()
    return f"{year}-W{week:02d}"


def month_key(d):
    return f"{d.year}-{d.month:02d}"


def week_keys(start, count):
    """从 start 所在那一周起，连续 count 周"""
    monday = start - timedelta(days=start.weekday())
    return [week_key(monday + timedelta(weeks=i)) for i in range(count)]


def month_keys(start, count):
    """从 start 所在那个月起，连续 count 个月"""
    out, year, month = [], start.year, start.month
    for _ in range(count):
        out.append(f"{year}-{month:02d}")
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return out


def previous_keys(now, weeks, months):
    """含当期在内、往前数的周和月，旧的在前"""
    ws = [week_key(now - timedelta(weeks=i)) for i in range(weeks - 1, -1, -1)]
    ms, year, month = [], now.year, now.month
    for _ in range(months):
        ms.append(f"{year}-{month:02d}")
        year, month = (year - 1, 12) if month == 1 else (year, month - 1)
    return ws, ms[::-1]


def fetch_counts():
    """{文件名: 下载次数}。文件多了要翻页，Release 详情里只带前面一部分"""
    resp = requests.get(API, headers=HEADERS, timeout=20)
    resp.raise_for_status()
    url = resp.json()["assets_url"]
    counts, page = {}, 1
    while True:
        r = requests.get(url, headers=HEADERS, params={"per_page": 100, "page": page}, timeout=20)
        r.raise_for_status()
        items = r.json()
        counts.update({a["name"]: a["download_count"] for a in items})
        if len(items) < 100:
            return counts
        page += 1


def split_counts(counts):
    weeks = {m.group(1): n for name, n in counts.items() if (m := WEEK.match(name))}
    months = {m.group(1): n for name, n in counts.items() if (m := MONTH.match(name))}
    return weeks, months


def report(counts, now):
    """返回要打印的各行和写进 CSV 的一行"""
    users, updates = counts.get("user.txt", 0), counts.get("update.txt", 0)
    weeks, months = split_counts(counts)
    ws, ms = previous_keys(now, SHOW_WEEKS, SHOW_MONTHS)
    stamp = now.astimezone().strftime("%Y-%m-%d %H:%M")
    lines = [f"{stamp}  用户 {users}  更新人次 {updates}"]

    def show(title, keys, table):
        if not table:
            lines.append(f"{title}：还没传文件，先跑一次 python tools/usage_stats.py --prepare")
            return
        lines.append(f"{title}：")
        for k in keys:
            if k in table:
                lines.append(f"  {k}  {table[k]}" + ("  （进行中）" if k == keys[-1] else ""))
            else:
                lines.append(f"  {k}  —（那一期没有文件，没计）")

    show("周活", ws, weeks)
    show("月活", ms, months)

    cur_w, cur_m = ws[-1], ms[-1]
    left = len([k for k in weeks if k > cur_w])
    if weeks and left < LOW_WEEKS:
        lines.append(f"提醒：传好的周文件只剩 {left} 期，跑一次 python tools/usage_stats.py --prepare 续上，"
                     "不然之后的周活 / 月活就不计了")
    if months and not [k for k in months if k > cur_m]:
        lines.append("提醒：下个月的月活文件还没传，跑一次 python tools/usage_stats.py --prepare")

    def val(table, key):
        return table.get(key, "")
    row = [stamp, users, updates, cur_w, val(weeks, cur_w), ws[-2], val(weeks, ws[-2]),
           cur_m, val(months, cur_m), ms[-2], val(months, ms[-2])]
    return lines, row


CSV_HEAD = ["time", "users", "updates", "week", "week_active", "last_week", "last_week_active",
            "month", "month_active", "last_month", "last_month_active"]


def append_csv(row, lines):
    rows = []
    if os.path.isfile(CSV):
        with open(CSV, encoding="utf-8") as f:
            rows = list(csv.reader(f))[1:]      # 旧表头只有三列，下面整份重写成新表头，旧行原样留着
    if rows:
        prev = rows[-1]
        lines.insert(1, f"比上次（{prev[0]}）：用户 +{row[1] - int(prev[1])}  更新 +{row[2] - int(prev[2])}")
    tmp = CSV + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(CSV_HEAD)
        w.writerows(rows)
        w.writerow(row)
    os.replace(tmp, CSV)


def missing_assets(counts, now, years):
    """往后 years 年里还没传的周 / 月文件名"""
    names = [f"week-{k}.txt" for k in week_keys(now, 53 * years)]
    names += [f"month-{k}.txt" for k in month_keys(now, 12 * years + 1)]   # 多一个月：从月中算起满 N 年会跨进下一个月
    return [n for n in names if n not in counts]


def prepare(years):
    now = datetime.now(timezone.utc)
    todo = missing_assets(fetch_counts(), now, years)
    if not todo:
        print(f"往后 {years} 年的周 / 月文件都已经在了")
        return 0
    print(f"要传 {len(todo)} 个文件：{todo[0]} … {todo[-1]}")
    with tempfile.TemporaryDirectory() as tmp:
        paths = []
        for name in todo:
            p = os.path.join(tmp, name)
            with open(p, "w", encoding="utf-8", newline="\n") as f:
                f.write("ok\n")
            paths.append(p)
        for i in range(0, len(paths), 20):       # 分批传，中途断了再跑一次会接着传没传上的
            batch = paths[i:i + 20]
            r = subprocess.run(["gh", "release", "upload", TAG, *batch, "--repo", REPO])
            if r.returncode != 0:
                print("上传失败：先确认装了 gh 并且 gh auth login 过，再跑一次（已经传上的不会重传）")
                return r.returncode
            print(f"  已传 {min(i + 20, len(paths))} / {len(paths)}")
    print("传好了。注意：别删、别重传这些文件，删了或重传那一期的计数就归零")
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if argv and argv[0] == "--prepare":
        return prepare(int(argv[1]) if len(argv) > 1 else 3)
    lines, row = report(fetch_counts(), datetime.now(timezone.utc))
    append_csv(row, lines)
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
