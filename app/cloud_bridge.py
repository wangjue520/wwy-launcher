"""别的作者的 ComfyUI 镜像：读桥接插件报的目录，按作者原来的命令重启，导出插件给用户自己装。"""
import base64
import os
import shlex
from pathlib import Path
import time
import uuid
import zipfile

from cloud_transport import CloudError
import cloud_config as cc
import cloud_transport as ct
import cloud_jupyter
import cloud_ws
from cloud_connections import connection_error


NAME = "wwy_launcher_bridge"
SOURCE = Path(__file__).resolve().parent.parent/"assets"/"comfyui"/NAME
FOLDER = "WWY桥接插件"
GUIDE = """WWY 桥接插件 · 使用方法（给仙宫云上别的作者的 ComfyUI 镜像用）

为什么要装：不同作者的镜像，模型、输出、端口放的位置都不一样。装上以后，ComfyUI 会把自己的
真实位置告诉启动器，传模型、同步出图、打开网页就都能对上。仙宫云的 SSH 入口断掉、启动器连不上的时候，
也能改从 ComfyUI 的网页地址连进来（照旧要实例的 SSH 密码）。不加节点，不改作者的任何文件。

一、一般不用手动装
  在启动器里开的 ComfyUI 实例会自动装好。已经开着的实例：「实例管理」→「安装桥接插件…」→「自动安装」，
  启动器自己找到 custom_nodes 装进去。提示装不进去时，再用下面的办法。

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
              old_port=meta.get("port") or 0, original=meta.get("command"), original_cwd=meta.get("cwd") or "", argv=cc.argv(profile),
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


def files():
    """插件的全部文件，跟着请求一起发过去：云端不用联网下载"""
    return {f.relative_to(SOURCE).as_posix(): base64.b64encode(f.read_bytes().replace(b"\r\n", b"\n")).decode()
            for f in sorted(SOURCE.rglob("*")) if f.suffix in (".py", ".js")}


def quiet(session, client, profile, restarting=False):
    """打开实例时顺手装上，不重启、不打扰：装不上也不影响打开。返回要加在提示后面的话"""
    if profile["kind"] != "comfy":
        return ""
    try:
        row = ct.remote(client, session.report, "bridge_install", root=profile["root"], port=profile["port"],
                        files=files())
    except Exception as exc:
        if connection_error(exc):
            raise
        return ""
    if restarting or not row.get("changed") or not row.get("active") and not row.get("port"):
        return ""                 # 还没启动的，这次启动就会加载
    return " · 桥接插件已自动装好"


def by_jupyter(session, info, profile):
    """SSH 进不去：经这台实例的 Jupyter 装好插件，再重启 ComfyUI，之后就能走它的网页通道"""
    iid = info["id"]
    with cloud_jupyter.Jupyter(info, session.check) as j:
        session.report("经 Jupyter 安装桥接插件…")
        row = j.run("bridge_install", report=session.report, root=profile["root"], port=profile["port"],
                    files=files())
        if row.get("choices") or not row.get("port"):
            return row            # 要用户选目录，或者 ComfyUI 还没起来
        cloud_ws.forget(iid)
        if row["loaded"] and not row["changed"] and cloud_ws.find(dict(info, app_port=row["port"])):
            return dict(row, ready=True)
        if row["busy"] is None:
            raise CloudError("桥接插件已装好。查不到这台 ComfyUI 有没有在跑图，没有重启它，确认没有任务后重启 ComfyUI，再点「打开」")
        if row["busy"]:
            raise CloudError("桥接插件已装好。这台 ComfyUI 正在跑图，没有重启它，跑完后再点「打开」")
        if not row["command"]:
            raise CloudError("桥接插件已装好，但认不出这台 ComfyUI 的启动命令。请把实例停止再启动，然后点「打开」")
        rid = uuid.uuid4().hex
        session.report("重启 ComfyUI…")
        j.run("relaunch", id=rid, kind="comfy", root=row["root"], port=row["port"], old_port=row["port"],
              original=row["command"], command=row["command"], cwd=row["cwd"], python=row["python"], argv=[])
        began = time.monotonic()
        while time.monotonic()-began < 420:
            session.report("等 ComfyUI 重新启动 · %d 秒" % (time.monotonic()-began))
            session.wait(4)
            state = j.run("relaunch", id=rid, result=True)
            if state.get("state") == "failed":
                raise CloudError(state.get("error") or "ComfyUI 没有启动成功")
            if state.get("state") == "ready":
                cloud_ws.forget(iid)
                if cloud_ws.find(dict(info, app_port=row["port"])):
                    return dict(row, ready=True)
                raise CloudError("桥接插件已装好，但网页通道没有应答，请在仙宫云控制台查看这台实例")
        raise CloudError("ComfyUI 重启后一直没有起来，请在仙宫云控制台查看这台实例")


class Early:
    """打开实例时 SSH 一直不通：每隔一会儿试着经 Jupyter 把插件装好。装不了的只试到说得清原因为止"""
    AFTER, EVERY, SHUT = 40, 20, 150

    def __init__(self):
        self.next, self.note, self.missed = self.AFTER, "", 0

    def attempt(self, session, info, profile, waited):
        """装好并且能连了返回 True"""
        if self.next is None or waited < self.next or profile["kind"] != "comfy":
            return False
        self.next = waited + self.EVERY
        try:
            row = by_jupyter(session, info, profile)
        except OSError:
            return False                      # Jupyter 也还没起来
        except CloudError as exc:
            session.check()
            self.next, self.note = None, str(exc)
            return False
        if row.get("choices"):
            self.next, self.note = None, "有几个 ComfyUI，请在「实例管理 → 安装桥接插件」里选一个"
        return bool(row.get("ready"))

    def shut(self, info, waited):
        """作者把 SSH 和 Jupyter 都关了：平台不给 SSH 端口，Jupyter 也不让进，再等也没用"""
        return bool(self.note and not info.get("ssh_port") and waited >= self.SHUT)

    def refresh(self, links, iid, info):
        """重新查实例。网络偶尔断一下就用上次的信息接着等，连着几次都查不到才报错"""
        try:
            info = links.info(iid, fresh=True)
            self.missed = 0
        except CloudError:
            self.missed += 1
            if self.missed > 4:
                raise
        if info["status"] != "running":
            raise CloudError("实例未运行") from None
        return info

    def gave_up(self, info, waited, opened="已打开镜像服务地址，"):
        if self.shut(info, waited):
            return opened + "这个镜像的作者关掉了 SSH 和 Jupyter，启动器连不进去，只能在网页里直接用"
        if not opened:
            return "SSH 等了 %d 分钟还没连上，请检查实例的密码登录与 SSH 地址" % (waited // 60)
        return ("SSH 等了 %d 分钟还没通，%s文件联动暂不可用；稍后选中这个实例点「连接」再试" % (waited // 60, opened)
                + ("。" + self.note if self.note else ""))


def button(session, info, req):
    """界面上的「自动安装」。认出是 ComfyUI 就记下来；用户选过目录的，以后也用它"""
    profile = session.profile(info, dict(req, kind="comfy"))
    result = install(session, info, profile)
    if not result.get("choices"):
        with session._lock:
            session.bindings[info["id"]] = dict(profile)
            session.save_config(info["id"], profile)
    return result


def install(session, info, profile):
    """按钮：自动找到 custom_nodes 装好。SSH 通就走 SSH，不通走 Jupyter"""
    if info["status"] != "running":
        raise CloudError("实例未运行，请先启动实例")
    try:
        client = session.links.acquire(info)
    except Exception as exc:
        if not connection_error(exc):
            raise
        try:
            row = by_jupyter(session, info, profile)
        except OSError as down:
            raise CloudError("SSH 和 Jupyter 都连不上，请稍后再试") from down
        except CloudError as shut:
            if "Jupyter" not in str(shut):
                raise
            raise CloudError("装不了：平台的 SSH 入口连不上，" + str(shut) + "。这台只能在网页里直接用") from shut
        if not row.get("choices") and not row.get("ready"):
            raise CloudError("桥接插件已装好，ComfyUI 还没有启动，稍后再点「打开」")
    else:
        row = ct.remote(client, session.report, "bridge_install", root=profile["root"], port=profile["port"],
                        files=files())
    if row.get("choices"):
        return dict(choices=row["choices"], message="这台实例里有几个 ComfyUI，请选择正在用的那个")
    fresh = row.get("ready") or row["loaded"] and not row["changed"]
    text = "桥接插件已在 " + row["folder"]
    if row["blocked"]:
        return dict(folder=row["folder"], warning=text + "，但镜像用 --disable-all-custom-nodes 关掉了所有插件，不会生效")
    return dict(folder=row["folder"], ready=bool(fresh), busy=row["busy"],
                can_restart=bool(not fresh and row["command"]),
                message=text + ("，已经生效" if fresh else "，重启 ComfyUI 后生效"))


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
