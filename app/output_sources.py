# -*- coding: utf-8 -*-
"""
输出管理左侧「实例」列表的本机记录，以及训练器输出的分组。

  - 记住每台云端实例的名字和类型：实例销毁后接口里就没有它了，没有这份记录只能显示 ID 的后五位
  - 用户从列表里移除的来源：只是不显示，文件和索引都不动，随时可以恢复
  - 训练器的输出按「一次训练 → 每一轮：LoRA + 这一轮的测试图」分组
"""
import json
import os
import re
import threading

_LOCK = threading.RLock()

# 测试图：<名字>_e000003_00_时间_种子.png（按轮）/ <名字>_000500_00_时间_….png（按步）/ epoch-000003.png（MOSS）
# 从文件名尾巴往前认：训练名里自己带着 _e000001 这种字样时不会认错
_TAIL = r"_\d{2}_\d{14}(?:_\d+)?(?:_[0-9a-f]{10})?$"
_IMG_EPOCH = re.compile(r"^(.*)_e(\d{6})" + _TAIL)
_IMG_STEP = re.compile(r"^(.*)_(\d{6})" + _TAIL)
_IMG_EPOCH_LOOSE = re.compile(r"^(.*)_e(\d{6})(?=_|$)")
_IMG_MOSS = re.compile(r"^epoch-(\d{6})$")
# LoRA：<名字>-000003.safetensors（轮）/ <名字>-step00000500.safetensors（步）/ <名字>.safetensors（练完）
_LORA_STEP = re.compile(r"^(.*)-step(\d+)$")
_LORA_EPOCH = re.compile(r"^(.*)-(\d{6})$")
_COPY = re.compile(r"^(.+)_[0-9a-f]{10}$")       # 自动同步遇到同名文件时加的后缀（cloud_files.sync_outputs）
_COMFY = "_comfy"
_SAMPLE_DIRS = {"sample", "samples"}


class Sources:
    def __init__(self, path):
        self.path = path
        self.data = self._load()

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            d = {}
        d = d if isinstance(d, dict) else {}
        known = d.get("known") if isinstance(d.get("known"), dict) else {}
        hidden = d.get("hidden") if isinstance(d.get("hidden"), list) else []
        return {"known": {k: v for k, v in known.items() if isinstance(v, dict)},
                "hidden": [x for x in hidden if isinstance(x, str)]}

    def _save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    def remember(self, rows):
        """rows: {iid: {"name":…, "kind":…}}，只补有值的字段"""
        with _LOCK:
            changed = False
            for iid, row in rows.items():
                old = self.data["known"].get(iid, {})
                new = dict(old, **{k: v for k, v in row.items() if v})
                if new != old:
                    self.data["known"][iid] = new
                    changed = True
            if changed:
                try:
                    self._save()
                except OSError:
                    pass

    def known(self, iid):
        with _LOCK:
            return dict(self.data["known"].get(iid, {}))

    def hidden(self):
        with _LOCK:
            return set(self.data["hidden"])

    def hide(self, iid, on=True):
        with _LOCK:
            rows = [x for x in self.data["hidden"] if x != iid]
            self._set_hidden(rows + [iid] if on else rows)

    def restore_all(self):
        with _LOCK:
            self._set_hidden([])

    def _set_hidden(self, rows):
        """存盘成功才算数：没存上时内存里也保持原样"""
        old = self.data["hidden"]
        self.data["hidden"] = rows
        try:
            self._save()
        except OSError:
            self.data["hidden"] = old
            raise


def run_dir(path, kind):
    """这个文件属于哪次训练（训练的输出文件夹；测试图在它下面的 sample/ 里）"""
    d = os.path.dirname(path)
    if kind != "model" and os.path.basename(d).lower() in _SAMPLE_DIRS:
        return os.path.dirname(d)
    return d


def lora_key(name, siblings=()):
    """
    LoRA 文件名 → (训练名, 按什么存的, 数字, 是否 ComfyUI 版)；没有编号的是练完的成品。
    siblings：同一次训练里的其他文件名。只有原名的文件也在时才把「_十位校验」当成同步加的后缀，不误伤用户自己起的名字。
    """
    stem, ext = os.path.splitext(name)
    m = _COPY.match(stem)
    if m and m.group(1) + ext in siblings:
        stem = m.group(1)
    comfy = stem.endswith(_COMFY)
    if comfy:
        stem = stem[:-len(_COMFY)]
    for by, rx in (("step", _LORA_STEP), ("epoch", _LORA_EPOCH)):
        m = rx.match(stem)
        if m:
            return m.group(1), by, int(m.group(2)), comfy
    return stem, "final", 0, comfy


def image_key(name):
    """测试图文件名 → (训练名, 按什么出的, 数字)；认不出来是 (None, "", 0)，MOSS 的 epoch-000003.png 没有训练名"""
    stem = os.path.splitext(name)[0]
    m = _IMG_MOSS.match(stem)
    if m:
        return None, "epoch", int(m.group(1))
    for by, rx in (("epoch", _IMG_EPOCH), ("step", _IMG_STEP), ("epoch", _IMG_EPOCH_LOOSE)):
        m = rx.match(stem)
        if m:
            return m.group(1), by, int(m.group(2))
    return None, "", 0


def _too_early(final, image, numbered):
    """
    同步到一半时，成品已经到了、最后几轮的测试图还没到：别把前面某一轮的图当成成品的。
    文件时间就是云端的时间，用已有的两轮算出一轮多久，比成品早了一轮半以上的图不是它的。
    """
    lo, hi = numbered[0], numbered[-1]
    if hi["n"] == lo["n"] or hi["mtime"] <= lo["mtime"]:
        return False
    return final["mtime"] - (image["mtime"] or 0) > 1.5 * (hi["mtime"] - lo["mtime"]) / (hi["n"] - lo["n"])


def group_runs(rows):
    """
    rows: [{id, path, name, kind, size, mtime}]
    → [{dir, name, mtime, loras: [{id, name, size, mtime, by, n, comfy, images: [id…]}], others: [id…]}]
    最新的训练在前；每次训练里轮次从大到小，练完的成品排最前。
    同一个文件夹里练了几个名字的，图只配给同名训练的 LoRA。
    找不到对应 LoRA 的测试图（训练前的、那一轮没存 LoRA 的）放进 others。
    """
    runs = {}
    for r in rows:
        d = run_dir(r["path"], r["kind"])
        run = runs.setdefault(os.path.normcase(d), {"dir": d, "name": os.path.basename(d), "mtime": 0,
                                                   "loras": [], "images": []})
        run["mtime"] = max(run["mtime"], r["mtime"] or 0)
        if r["kind"] == "model":
            run["loras"].append(dict(id=r["id"], name=r["name"], size=r["size"] or 0, mtime=r["mtime"] or 0, images=[]))
        elif r["kind"] in ("image", "video"):
            run["images"].append(r)
    out = []
    for run in runs.values():
        images = sorted(run.pop("images"), key=lambda r: r["name"])
        names = {lo["name"] for lo in run["loras"]}
        slots = {}
        for lo in run["loras"]:
            lo["base"], lo["by"], lo["n"], lo["comfy"] = lora_key(lo["name"], names)
            slots.setdefault((lo["base"], lo["by"], lo["n"]), []).append(lo)
        bases = {lo["base"] for lo in run["loras"]}
        only = next(iter(bases)) if len(bases) == 1 else None
        keyed, newest = [], {}
        for r in images:
            base, by, n = image_key(r["name"])
            if base not in bases:
                base = only         # 只练了一个名字：图的名字对不上（MOSS 的 epoch-000003）也是它的
            keyed.append((r, base, by, n))
            if by:
                newest[base, by] = max(newest.get((base, by), 0), n)
        others = []
        for r, base, by, n in keyed:
            hit = slots.get((base, by, n)) if by and base is not None else None
            if not hit and by and n and base is not None and n == newest[base, by]:
                # 最后一轮存成没有编号的成品：比所有带编号的 LoRA 都新的那一轮测试图就是它的
                numbered = sorted((lo for lo in run["loras"] if lo["base"] == base and lo["by"] == by), key=lambda lo: lo["n"])
                finals = slots.get((base, "final", 0))
                if finals and (not numbered or (n > numbered[-1]["n"] and not _too_early(finals[0], r, numbered))):
                    hit = finals
            if hit:
                for lo in hit:
                    lo["images"].append(r["id"])
            else:
                others.append(r["id"])
        run["loras"].sort(key=lambda lo: (lo["by"] != "final", -lo["n"], lo["comfy"], lo["name"]))
        run["others"] = others
        out.append(run)
    out.sort(key=lambda run: -run["mtime"])
    return out


def only_shown(runs, ids):
    """按筛选条件留下要显示的。配图关系在完整的记录上算好再筛，不然缺了几轮会把图配错"""
    out = []
    for run in runs:
        loras = [dict(lo, images=[i for i in lo["images"] if i in ids]) for lo in run["loras"] if lo["id"] in ids]
        kept = {i for lo in loras for i in lo["images"]}
        others = [i for i in run["others"] + [i for lo in run["loras"] for i in lo["images"]] if i in ids and i not in kept]
        if loras or others:
            out.append(dict(run, loras=loras, others=list(dict.fromkeys(others))))
    return out
