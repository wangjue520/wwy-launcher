"""Where each cloud instance keeps its synced outputs on this computer.

The default is home/outputs/<iid>. A chosen folder only holds the pictures, in the
same sub-folders as on the instance. Records stay in the default place, so a folder
shared with a local WebUI is never mixed up: only recorded files belong to the cloud.
"""
import json
import os
from pathlib import Path
import re
import tempfile
import threading

from cloud_transport import CloudError

_LOCK = threading.Lock()
_IID = re.compile(r"[a-zA-Z0-9_-]{1,100}")


def _load(home):
    try:
        data = json.loads((Path(home)/"sync_folders.json").read_text(encoding="utf8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, str)} if isinstance(data, dict) else {}


def chosen(home, iid):
    return _load(home).get(iid, "")


def default(home, iid):
    return Path(home)/"outputs"/iid


TRAINER_DIR = "LoRA训练器输出"


def trainer_folder(launcher_dir, trainer_root=""):
    """
    训练器实例没选过文件夹时同步到哪：本机装了训练器就放进它的 output，和本机练的放在一起；
    没装就用启动器同级目录的「LoRA训练器输出」。这里只算位置，真正同步时才创建。
    """
    if trainer_root:
        return Path(trainer_root)/"output"
    return Path(launcher_dir).parent/TRAINER_DIR


def target(home, iid, kind, trainer):
    """同步到哪：用户选过的 > 训练器的默认文件夹（没有就建）> 启动器数据目录（返回空）"""
    folder = chosen(home, iid)
    if folder or kind != "trainer":
        return folder
    path = trainer()
    try:
        path.mkdir(exist_ok=True)
        return str(path)
    except OSError:
        return ""       # 启动器放在没有写入权限的地方：还是放进数据目录，别耽误同步


class Runs:
    """
    训练器的每次训练（output 下的一个文件夹）在本机放哪，记在 .synced/runs.json。
    目标里已经有同名文件夹（本机练过同名的、另一台实例同名的）时另起一个名字，不和别人的混在一起；
    以前已经同步了一部分的训练继续放在老地方，不拆成两半。
    """

    def __init__(self, records, old, base):
        self.file = Path(records)/"runs.json"
        self.old, self.base = Path(old), Path(base)
        try:
            data = json.loads(self.file.read_text(encoding="utf8"))
        except (OSError, ValueError):
            data = {}
        self.map = {k: v for k, v in data.items() if isinstance(v, str)} if isinstance(data, dict) else {}

    def _started(self, folder):
        """这个文件夹里已经有这台实例同步下来的文件（runs.json 之前的版本留下的）"""
        head = os.path.normcase(str(folder)) + os.sep
        try:
            lines = (self.file.parent/"paths.txt").read_text(encoding="utf8", errors="replace").splitlines()
        except OSError:
            return False
        return any(os.path.normcase(line).startswith(head) for line in lines)

    def place(self, run):
        moved = run in self.map and Path(self.map[run]).parent
        if moved and not moved.is_dir() and os.path.normcase(str(moved)) != os.path.normcase(str(self.base)):
            del self.map[run]       # 以前的文件夹没了，用户也已经另选了一个：剩下的放到新选的里面
        if run in self.map:
            folder = Path(self.map[run])
        elif (self.old/run).is_dir():
            return self.old/run
        else:
            folder, k = self.base/run, 0
            while folder.exists() and not (k == 0 and self._started(folder)):
                k += 1
                folder = self.base/f"{run}({k})"
            self.map[run] = str(folder)
            tmp = self.file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.map, ensure_ascii=False, indent=1), encoding="utf8")
            os.replace(tmp, self.file)
        if not folder.parent.is_dir():
            raise CloudError("同步文件夹不存在，请重新选择 · " + str(folder.parent))
        folder.mkdir(exist_ok=True)
        return folder


def choose(home, iid, folder):
    """Empty restores the default. Pictures already on disk are left alone."""
    home = Path(home)
    folder = str(folder or "").strip()
    if not _IID.fullmatch(iid or ""):
        raise CloudError("请先选择实例")
    if folder:
        path = Path(folder)
        if not path.is_absolute() or not path.is_dir():
            raise CloudError("文件夹不存在，请重新选择")
        path = Path(os.path.abspath(path))
        if path.parent == path:
            raise CloudError("请选择一个文件夹，不要直接选磁盘根目录")
        inside = path.resolve()
        if home.resolve() in (inside, *inside.parents):
            raise CloudError("请选择启动器数据目录以外的文件夹")
        try:
            with tempfile.TemporaryFile(dir=path):
                pass
        except OSError:
            raise CloudError("这个文件夹没有写入权限，请换一个") from None
        folder = str(path)
    with _LOCK:
        data = _load(home)
        if folder:
            data[iid] = folder
        else:
            data.pop(iid, None)
        home.mkdir(parents=True, exist_ok=True)
        tmp = home/"sync_folders.tmp"
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf8")
        os.replace(tmp, home/"sync_folders.json")
    return folder


def record(records, path):
    with open(Path(records)/"paths.txt", "a", encoding="utf8") as out:
        out.write(str(path) + "\n")


_MARKS = {}         # 记录目录 → {记录文件名: (路径, 大小, 时间) 或 None}。记录写好后不会变，只读新来的


def marks(folder):
    """一台实例同步到本机的记录：{规范化路径: [(大小, 时间), …]}。旧版本的记录里没写这些，不在里面"""
    seen = _MARKS.setdefault(str(folder), {})
    try:
        names = {n for n in os.listdir(Path(folder)/".synced") if n.endswith(".json")}
    except OSError:
        names = set()
    for gone in set(seen) - names:
        seen.pop(gone, None)
    for name in names - set(seen):
        try:
            d = json.loads((Path(folder)/".synced"/name).read_text(encoding="utf8"))
            seen[name] = os.path.normcase(d["path"]), int(d["size"]), float(d["mtime"])
        except OSError:
            continue
        except (ValueError, KeyError, TypeError):
            seen[name] = None
    result = {}
    for row in list(seen.values()):
        if row:
            result.setdefault(row[0], []).append(row[1:])
    return result


def same_file(rows, st):
    """磁盘上这个文件还是不是当初同步下来的那份"""
    return any(size == st.st_size and abs(mtime - st.st_mtime) <= 2 for size, mtime in rows or ())


def owned(home):
    """{path: "xgc:<iid>"} for every picture synced into a chosen folder."""
    result = {}
    root = Path(home)/"outputs"
    if not root.is_dir():
        return result
    for entry in root.iterdir():
        listing = entry/".synced"/"paths.txt"
        if _IID.fullmatch(entry.name) and listing.is_file():
            for line in listing.read_text(encoding="utf8", errors="replace").splitlines():
                if line:
                    result[line] = "xgc:" + entry.name
    return result
