# -*- coding: utf-8 -*-
"""
高级选项页的「torch 版本」：CUDA 12 版一键换成 CUDA 13 版、换回旧版、删掉旧版。
怎么换、怎么保证能换回来见 app/torch_upgrade.py。
"""
import os
import shutil
import tempfile
import traceback

import config_manager as cm
import torch_upgrade as tu

from launcher_api import amd as api_amd
from launcher_api import deploy as api_deploy


def _env_of(self, iid):
    """(实例配置, 它的 python)；不是本机的 ComfyUI 实例返回 (None, '')"""
    cfg = cm.instance_cfg(self.cfg, iid)
    if cfg is None or not cm.is_comfy(cfg):
        return None, ""
    py = (cm.comfy_python(cfg, (cfg.get("webui_root") or "").strip()) or "").strip('"')
    return (dict(cfg), py) if py and os.path.isfile(py) else (None, "")


def _same_file(a, b):
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def _api_torch_status(self, iid):
    cfg, py = _env_of(self, iid)
    if cfg is None:
        return {"ok": True, "torch": None}
    try:
        return {"ok": True, "torch": tu.status(cfg, py)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _launch_blocked(self, iid):
    """正在换 torch 的环境不能启动：返回给用户看的原因，不用拦就是空串"""
    busy = getattr(self, "_torchup_py", "")
    if not busy or not getattr(self, "_deploy_running", False):
        return ""
    py = _env_of(self, iid or self.cfg.get("active_instance"))[1]
    return "正在给这个环境更换 torch，换完再启动" if py and _same_file(py, busy) else ""


def _api_torch_action(self, iid, action):
    """action：upgrade 换成 CUDA 13 版 / revert 换回旧版 / clean 删掉旧版"""
    if action not in ("upgrade", "revert", "clean"):
        return {"ok": False, "error": "不认识的操作"}
    cfg, py = _env_of(self, iid)
    if cfg is None:
        return {"ok": False, "error": "没找到这个 ComfyUI 的 Python"}
    st = tu.status(cfg, py) or {}
    if st.get("state") != ("old" if action == "upgrade" else "upgraded"):
        return {"ok": False, "error": "torch 的状态已经变了，请重新打开这一页"}
    root = cfg["webui_root"].strip()
    with self._deploy_lock:
        if self._deploy_running:
            return {"ok": False, "error": "已有部署任务在进行中"}
        self._deploy_cancel.clear()
        self._deploy_running = True
        self._deploy_cfg = cfg
        self._torchup_py = py
        self._deploy_info = {"action": "torch", "label": "torch", "target": root}
    # 先占住再看有没有在跑的：这之后点启动会被 _launch_blocked 拦下，这之前已经在启动的下面看得到
    for other, r in list(self._runners.items()):       # 几个实例可能共用一份 Python
        if r.occupied() and _same_file(_env_of(self, other)[1] or ".", py):
            self._deploy_running, self._torchup_py = False, ""
            name = (cm.find_instance(self.cfg, other) or {}).get("name", "")
            return {"ok": False, "error": f"实例「{name}」正在运行，请先停止"}
    self._emit("deploy", "state", running=True, **self._deploy_info)
    try:
        self._spawn(lambda: _torch_flow(self, iid, action, cfg, py, root), name="torch-upgrade")
    except Exception:
        self._deploy_running, self._torchup_py = False, ""
        self._emit("deploy", "state", running=False)
        return {"ok": False, "error": "无法启动更换线程"}
    return {"ok": True}


def _torch_flow(self, iid, action, cfg, py, root):
    log = lambda t: self._emit("deploy", "log", text=t)
    ok, text = False, ""
    try:
        if action == "upgrade":
            text = _upgrade(self, cfg, py, root, log)
        elif action == "revert":
            log("\n[torch] 换回旧版 ...\n")
            text = f"已换回 torch {tu.revert(py)}"
        else:
            log("\n[torch] 删除留着的旧版 ...\n")
            if not tu.drop_backup(py):
                raise tu.UpgradeError("旧版 torch 没删干净，可能有文件被占用，稍后再试")
            text = "旧版 torch 已删除"
        ok = True
    except api_deploy._DeployCancelled:
        text = "已取消，torch 没有变"
    except tu.UpgradeError as e:
        text = str(e)
    except Exception as e:
        log(traceback.format_exc() + "\n")
        text = f"更换 torch 时出错：{e}"
    finally:
        log(f"[torch] {text}\n")
        self._deploy_running, self._torchup_py = False, ""
        self._emit("deploy", "progress", downloaded=0, total=0)
        self._emit("deploy", "state", running=False)
        self._emit("deploy", "torch_done", ok=ok, action=action, text=text, iid=iid)


def _need_space(path, gb, what):
    free = shutil.disk_usage(path).free / 1024 ** 3
    if free < gb:
        raise tu.UpgradeError(f"{what}所在的硬盘只剩 {free:.1f} GB，至少要留 {gb} GB")


def _fill_deps(py, env, cfg, log):
    """
    新版 torch 缺的依赖只补没装过的，已经装着的一个都不动：
    换回旧版时只搬得回 torch 三件套，动了别的包就回不到原来的样子了。
    """
    import torch_bootstrap as tb
    lack, old, pins = tu.dep_state(py, env)
    if old:
        log(f"[torch] 这些包的版本和新版 torch 要求的不一样，先不动它们：{'、'.join(old)}\n")
    if not lack:
        return
    log(f"[torch] 补装新版 torch 要的包：{'、'.join(lack)}\n")
    fd, pin = tempfile.mkstemp(".txt", "wwy_torch_pins_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(pins))
        if not tb._pip_install_local(py, lack, cfg, log, ("-c", pin)):
            raise tu.UpgradeError(f"新版 torch 要的包没装上：{'、'.join(lack)}")
    finally:
        os.remove(pin)


def _fetch_xformers(bases, torch_v, have, pytag, log, cancelled, stop):
    """下载配新版 torch 的 xformers，返回 wheel 路径；挨个源试，都没有就抛 UpgradeError（这时环境还没动）"""
    import cuda_compat as cc
    import portable_env as pe
    import torch_bootstrap as tb
    for base in bases:
        cancelled()
        ver = tu.pick_xformers(torch_v, have, cc._index_versions(base, "xformers", "", pytag) or set())
        if not ver:
            continue
        try:
            log(f"[torch] xformers 跟着换成配套的版本：{have} → {ver}\n")
            return tb.fetch_wheels(base, [("xformers", ver)], pytag, log, None, stop)[0]
        except (pe.PortableEnvError, OSError) as e:
            cancelled()
            log(f"[torch] 这个源没下成（{e}），换下一个\n")
    raise tu.UpgradeError(f"没下载到配 torch {torch_v} 的 xformers，只换 torch 的话它就不能用了。原来的 torch 没有动")


def _upgrade(self, cfg, py, root, log):
    import cuda_compat as cc
    import portable_env as pe
    import torch_bootstrap as tb

    def cancelled():
        if self._deploy_cancel.is_set():
            raise api_deploy._DeployCancelled()

    tu.recover(py, log)
    sp = tu.site_dir(py)
    have = tu.installed(sp)
    log(f"\n[torch] 当前版本：{'、'.join(f'{n} {v}' for n, v in have.items())}\n")
    _need_space(sp, 8, "这个环境")
    _need_space(os.path.dirname(os.path.abspath(tb.__file__)), 4, "启动器")
    pytag = cc.python_tag(py)
    if not pytag:
        raise tu.UpgradeError("这个环境的 Python 运行不了，没法换 torch")

    # 1. 选版本、下载（这一步随便断，环境还没动）
    specs, paths, why = None, None, "所有下载源都连不上"
    for base in tb.index_bases(cfg, tu.TAG):
        cancelled()
        avail = {n: cc._index_versions(base, n, tu.TAG, pytag) for n in have}
        if not avail["torch"]:
            continue
        try:
            specs = tu.pick(have, avail)
            log(f"[torch] 要装：{'、'.join(f'{n} {v}' for n, v in specs)}（从 {base} 下载）\n")
            paths = tb.fetch_wheels(base, specs, pytag, log,
                                    lambda d, t: self._emit("deploy", "progress", downloaded=d, total=t),
                                    self._deploy_cancel.is_set)
            break
        except pe.PortableEnvError as e:
            cancelled()
            why = str(e)
            log(f"[torch] 这个源没下成（{e}），换下一个\n")
        except (tu.UpgradeError, OSError) as e:
            why = str(e)
            log(f"[torch] {e}，换下一个源\n")
    self._emit("deploy", "progress", downloaded=0, total=0)
    if not paths:
        raise tu.UpgradeError(f"新版 torch 没下载成功：{why}。原来的 torch 没有动")
    cancelled()

    # 2. 记下现在能用的，装完对照
    env = api_amd._work_env(cm.build_comfy_env(cfg, root), root)
    log("[torch] 检查和 torch 绑定的包 ...\n")
    bound = tu.bound_ok(py, sp, env)
    cancelled()
    names, xf = [n for n, _ in specs], tu.xformers_version(sp)
    if xf and "xformers" in bound:            # 本来就坏着的不管它
        paths = paths + [_fetch_xformers(tb.index_bases(cfg, tu.TAG), dict(specs)["torch"].split("+")[0], xf, pytag,
                                         log, cancelled, self._deploy_cancel.is_set)]
        names.append("xformers")
        cancelled()

    # 3. 旧的挪开、装新的、检查；从这里起不接受取消，出了任何问题都搬回去
    tu.move_out(sp, names, have["torch"], dict(specs)["torch"])
    try:
        log("[torch] 安装新版（要解压几个 GB，几分钟没有新日志是正常的）...\n")
        if not tb._pip_install_local(py, paths, cfg, log, ("--no-deps",)):
            raise tu.UpgradeError("新版 torch 没装上")
        _fill_deps(py, env, cfg, log)
        log("[torch] 用显卡试算一次 ...\n")
        good, tail = tu.check_torch(py, env)
        if not good:
            raise tu.UpgradeError(f"新版 torch 装上了但不能用（{tail[:200]}）")
        lost = [n for n in bound if n not in tu.bound_ok(py, sp, env, bound)]
        if lost:
            raise tu.UpgradeError(f"这些包是按旧版 torch 编译的，换了就不能用：{'、'.join(lost)}")
        tu.finish(sp)
    except BaseException as e:
        log("[torch] 没换成，正在搬回原来的版本 ...\n")
        try:
            old = tu.revert(py)
        except tu.UpgradeError as e2:
            raise tu.UpgradeError(f"{e}；{e2}")
        if isinstance(e, tu.UpgradeError):
            raise tu.UpgradeError(f"{e}。已换回 torch {old}")
        raise
    return f"torch 已换成 {dict(specs)['torch']}"


API = {
    "torch_status": _api_torch_status,
    "torch_action": _api_torch_action,
}
