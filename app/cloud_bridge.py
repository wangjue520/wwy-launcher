"""别的作者的 ComfyUI 镜像：读桥接插件报的目录，按作者原来的命令重启，导出插件给用户自己装。"""
import os
import shlex
from pathlib import Path
import time
import uuid
import zipfile

from cloud_transport import CloudError
import cloud_config as cc
import cloud_transport as ct
import cloud_ws
from cloud_connections import connection_error


NAME = "wwy_launcher_bridge"
SOURCE = Path(__file__).resolve().parent.parent/"assets"/"comfyui"/NAME
FOLDER = "WWY桥接插件"
GUIDE = """WWY 桥接插件 · 使用方法（给仙宫云上别的作者的 ComfyUI 镜像用）

为什么要装：不同作者的镜像，模型、输出、端口放的位置都不一样。装上以后，ComfyUI 会把自己的
真实位置告诉启动器，传模型、同步出图、打开网页就都能对上。仙宫云的 SSH 入口断掉、启动器连不上的时候，
也能改从 ComfyUI 的网页地址连进来（照旧要实例的 SSH 密码）。不加节点，不改作者的任何文件。

一、先试试不用手动装的办法
  启动器切到「仙宫云」→ 选中这台实例 →「插件管理」→「同步 WWY 桥接插件」→ 重启云端 ComfyUI。
  提示「未识别应用目录」或「SSH 入口连不上」，再用下面的办法。

二、手动装
  1. 启动器「实例管理」里，点这台实例的「Jupyter」。没有的话，到仙宫云控制台打开这台实例的 JupyterLab。
  2. 左边找到这台 ComfyUI 的 custom_nodes 文件夹，把 wwy_launcher_bridge.zip 拖进去。
     多数镜像在 /root/ComfyUI/custom_nodes。找不到的话，新建一个终端，运行：
       find / -maxdepth 7 -type d -name custom_nodes 2>/dev/null
  3. 在 JupyterLab 里新建终端，进到刚才的文件夹，解压（路径换成你查到的）：
       cd /root/ComfyUI/custom_nodes && python3 -m zipfile -e wwy_launcher_bridge.zip .
     解压后应该有 custom_nodes/wwy_launcher_bridge/__init__.py，别多套一层文件夹。
  4. 重启 ComfyUI。不会重启的话，在仙宫云把实例关机（保留磁盘）再开机。
  5. 回到启动器，在「实例管理」里点这台实例的「打开」。

装好以后点「检测环境」，能看到这台 ComfyUI 的目录、端口、模型和输出位置。

装不上的情况：有的作者把 JupyterLab 和 SSH 都关了，外面进不去，启动器也就连不了，只能用网页直接跑图。

不想要了：删掉 custom_nodes/wwy_launcher_bridge 这个文件夹，重启 ComfyUI。
"""


def merge(meta, profile):
    """用户手填的目录最优先。只填了模型根目录时，插件报的各类模型目录就不能再用"""
    own = profile.get("paths") or {}
    paths = dict(meta.get("paths") or {})
    if own.get("models"):
        paths = {k: v for k, v in paths.items() if k in ("models", "plugins", "output", "input")}
    meta["paths"] = dict(paths, **own)
    return meta


def relaunch(meta, profile):
    """重启时沿用镜像原来的端口和 Python；用户没改过启动参数，就连命令一起沿用"""
    if profile["kind"] != "comfy":
        return {}
    out = {k: meta[k] for k in ("port", "python") if meta.get(k)}
    if meta.get("command") and not profile.get("config") and profile.get("port") in (0, None, meta.get("port")):
        out.update(command=meta["command"], cwd=meta.get("cwd") or "")
    return out


def shown(profile, again):
    """重启后界面上显示的启动参数：沿用原命令时就显示原命令"""
    return shlex.join(again["command"][1:]) if again.get("command") else cc.preview(profile)


def restart(session, iid, info, client, profile, meta, again, limit=420):
    """经网页通道连着时重启：云端独立进程停 → 启动，这边等通道回来。返回新的连接、检测结果和提示"""
    rid = uuid.uuid4().hex
    session.report("重启 ComfyUI…")
    ct.remote(client, session.report, "relaunch", id=rid, kind="comfy", root=profile["root"], port=profile["port"],
              old_port=meta.get("port") or 0, original=meta.get("command"), argv=cc.argv(profile),
              **{k: v for k, v in again.items() if k != "port"})
    began = time.monotonic()
    while True:
        waited = int(time.monotonic()-began)
        if waited > limit:
            raise CloudError("重启后一直连不上，请在仙宫云控制台查看这台实例")
        session.report("等 ComfyUI 重新启动 · %d 秒" % waited)
        session.wait(3)
        try:
            client = session.links.acquire(info)
            row = ct.remote(client, session.report, "relaunch", id=rid, result=True)
        except Exception as exc:
            if not connection_error(exc):
                raise
            session.links.forget(iid, client)
            cloud_ws.forget(iid)
            continue
        if row.get("state") == "failed":
            raise CloudError(row.get("error") or "应用没有启动成功")
        if row.get("state") == "ready":
            note = "新的启动参数没能启动，已按镜像原来的参数恢复" if row.get("restored") else ""
            return client, session.inspect(client, profile), note


def downloads():
    """用户的「下载」文件夹（可能搬到别的盘）；找不到就用主目录下的 Downloads"""
    if os.name == "nt":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as key:
                value = winreg.QueryValueEx(key, "{374DE290-123F-4565-9164-39C4925E467B}")[0]
            folder = Path(os.path.expandvars(value))
            if folder.is_dir():
                return folder
        except OSError:
            pass
    return Path.home()/"Downloads"


def build(folder):
    """插件压缩包 + 使用方法.txt。只覆盖自己以前导出的同名文件"""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder/(NAME + ".zip")
    tmp = target.with_suffix(".tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for file in sorted(SOURCE.rglob("*")):
            if file.suffix in (".py", ".js"):
                z.write(file, NAME + "/" + file.relative_to(SOURCE).as_posix())
    os.replace(tmp, target)
    (folder/"使用方法.txt").write_text(GUIDE, encoding="utf-8-sig")
    return target


def export(owner):
    try:
        target = build(downloads()/FOLDER)
    except OSError as exc:
        return dict(ok=False, error="桥接插件没有存下来：" + str(exc)[:150])
    owner.reveal_in_explorer(str(target))
    return dict(ok=True, path=str(target), message="已存到 " + str(target.parent) + "，按里面的「使用方法」装到云端")
