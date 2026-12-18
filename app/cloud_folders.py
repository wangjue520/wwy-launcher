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
