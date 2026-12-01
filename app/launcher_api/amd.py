# -*- coding: utf-8 -*-
"""
AMD 显卡（ROCm）：检测、预检、安装 ROCm 版 torch、N 卡 ⇄ A 卡环境切换。
"""
import json
import os
import shutil
import subprocess
import traceback

import config_manager as cm
import portable_env as pe
import amd_rocm
from process_manager import _NO_WINDOW

from launcher_api import deploy as api_deploy
from launcher_api import deploy_comfy as api_deploy_comfy
from launcher_api.common import _split_deploy_key


def _api_deploy_gpu_detect(self):
    """本机显卡 + A 卡可选型号表（部署页「显卡」卡片用）"""
    nv = api_deploy_comfy._nvidia_gpu_names()
    amd = amd_rocm.detect_amd_gpus()
    gfx = next((g["gfx"] for g in amd if g["gfx"]), "")
    return {"ok": True, "nvidia": nv, "amd": amd,
            "targets": [{"gfx": g, "label": label, "experimental": exp}
                        for g, label, exp in amd_rocm.GFX_TARGETS],
            "suggest": {"backend": "rocm" if (amd and not nv) else "", "gfx": gfx}}


def _amd_precheck_issues(branch, gfx):
    issues = []
    if branch == "classic":
        issues.append({"level": "error", "id": "amd_classic",
                       "text": "Forge Classic（lllyasviel 官方仓库）用的是 Python 3.10 和老一套参数，"
                               "AMD 的 ROCm 版 torch 不支持它。A 卡请选 Neo 版或 ComfyUI。"})
    if gfx not in amd_rocm.GFX_IDS:
        issues.append({"level": "error", "id": "amd_gfx",
                       "text": "还没选 A 卡的型号（gfx 架构）。请在「显卡」里选择你的显卡型号。"})
    elif any(g == gfx and exp for g, _l, exp in amd_rocm.GFX_TARGETS):
        issues.append({"level": "warn", "id": "amd_experimental",
                       "text": f"{amd_rocm.gfx_label(gfx)} 属于实验性支持：AMD 的 Windows 版 ROCm 对它的"
                               "支持还不完整，torch 有可能装不上或跑不起来。"})
    if os.name == "nt" and not amd_rocm.detect_amd_gpus():
        issues.append({"level": "warn", "id": "amd_not_found",
                       "text": "没有检测到 AMD 显卡。如果确实是 A 卡，请先到 AMD 官网安装最新的 Adrenalin 驱动。"})
    issues.append({"level": "warn", "id": "amd_note",
                   "text": "A 卡走 AMD 的 ROCm 版 torch（约 3~4 GB）：\n"
                           "· 显卡驱动（Adrenalin）请先更新到最新版\n"
                           "· ROCm 的 Windows 版还在快速迭代，第一次出图要编译内核，会比较慢\n"
                           "· Forge Neo 作者不处理 A 卡相关的问题，遇到问题只能靠社区教程"})
    return issues


def _forge_env_python(cfg, target):
    """Forge 实际用的 Python：VENV_DIR=- 时是自带的便携 Python，否则是 venv 里的；还没建出来返回空串"""
    try:
        ov = cm.build_launch_env_overrides(cfg, target)
    except Exception:
        ov = {}
    if ov.get("VENV_DIR") == "-":
        py = (ov.get("PYTHON") or "").strip('"')
        return py if py and os.path.isfile(py) else ""
    venv_py = os.path.join(target, "venv", "Scripts" if os.name == "nt" else "bin",
                           "python.exe" if os.name == "nt" else "python")
    return venv_py if os.path.isfile(venv_py) else ""


def _work_env(base_env, target):
    """装 torch 用的环境：临时目录挪到目标盘、pip 缓存共用（同部署流程）"""
    env = dict(base_env)
    try:
        tmp_dir = os.path.join(target, ".launcher_tmp")
        os.makedirs(tmp_dir, exist_ok=True)
        env["TEMP"] = env["TMP"] = tmp_dir
        env["PIP_CACHE_DIR"] = api_deploy_comfy.SHARED_CACHE_PIP
    except OSError:
        pass
    return env


def _uninstall_torch(self, py, cwd, log, env, with_rocm=True):
    names = list(amd_rocm.UNINSTALL_BASE)
    if with_rocm:
        names += amd_rocm.installed_rocm_packages(py, env)
    log("[环境] 卸载旧的 torch：" + "、".join(names) + "\n")
    self._deploy_run_cmd(py, ["-m", "pip", "uninstall", "-y"] + names, cwd, log, env=env, timeout=1200)
    _purge_leftover_pkgs(py, amd_rocm.UNINSTALL_BASE, log, env)


def _purge_leftover_pkgs(py, names, log, env=None):
    """
    pip 卸完还留着的包目录直接删掉。整合包里的 Python 常常是整个拷过来的，dist-info 的
    RECORD 不全甚至没有，pip 认为「没装」就跳过，旧的 CUDA 版文件原封不动——之后装的
    ROCm 版要是没完全覆盖，就会出现 torchvision\\_C.pyd 找不到 c10_cuda 入口这种错。
    """
    try:
        r = subprocess.run(
            [py, "-c", "import json,sysconfig;p=sysconfig.get_paths();"
                       "print(json.dumps(sorted({p['purelib'],p['platlib']})))"],
            capture_output=True, text=True, env=env, timeout=60, creationflags=_NO_WINDOW)
        sites = json.loads((r.stdout or "[]").strip().splitlines()[-1])
    except Exception:
        return
    import glob as _glob
    for sp in sites:
        for name in names:
            targets = [os.path.join(sp, name)] + _glob.glob(os.path.join(sp, f"{name}-*.dist-info")) \
                + _glob.glob(os.path.join(sp, f"{name}-*.egg-info"))
            for t in targets:
                if not os.path.exists(t):
                    continue
                try:
                    shutil.rmtree(t) if os.path.isdir(t) else os.remove(t)
                    log(f"[环境] 清掉 pip 没卸干净的残留：{t}\n")
                except OSError as e:
                    log(f"[环境] 残留删不掉（{e}）：{t}——请关掉 WebUI 等占用这个环境的程序后手动删除再重试\n")


def _predownload_rocm(self, py, gfx, nightly, log):
    """
    读 AMD 源算出 torch / rocm 一族的 wheel，用断点续传下到共享缓存（sha256 校验）。
    返回 (plan, 本地路径列表)；失败时路径为 None，保留已解析的 plan 给 pip 直装约束版本。
    """
    import cuda_compat as cc
    index = amd_rocm.ROCM_NIGHTLY_INDEX if nightly else amd_rocm.ROCM_INDEX
    plan = None
    try:
        pytag = cc.python_tag(py)
        if not pytag:
            raise amd_rocm.PlanError("无法确定目标 Python 的版本")
        log(f"[环境] 读取 AMD 源索引，计算需要下载的安装包（{pytag}）...\n")
        plan = amd_rocm.Planner(index, pytag, prerelease=nightly).plan(amd_rocm.root_requirements(gfx))
        log("[环境] 需要：" + "、".join(f"{i['name']} {i['version']}" for i in plan) + "\n")
        os.makedirs(ROCM_WHEEL_CACHE, exist_ok=True)
        paths = []
        for n, it in enumerate(plan, 1):
            if self._deploy_cancel.is_set():
                raise api_deploy._DeployCancelled()
            dest = os.path.join(ROCM_WHEEL_CACHE, it["filename"])
            if os.path.isfile(dest) and (not it["sha256"] or
                                         pe.sha256_file(dest).lower() == it["sha256"].lower()):
                log(f"[环境] ({n}/{len(plan)}) {it['filename']} 已在缓存里，跳过下载\n")
            else:
                if os.path.isfile(dest):
                    os.remove(dest)
                log(f"[环境] ({n}/{len(plan)}) 下载 {it['filename']}（断点续传，断了会接着下）...\n")
                pe.download_file(it["url"], dest,
                                 progress_cb=lambda d, t: self._emit("deploy", "progress", downloaded=d, total=t),
                                 cancel_flag=self._deploy_cancel.is_set, cfg=None,
                                 log_cb=lambda m: log(m + "\n"))
                self._emit("deploy", "progress", downloaded=0, total=0)
                if it["sha256"]:
                    try:
                        pe.verify_downloaded_file(dest, it["sha256"], what=it["filename"])
                    except pe.PortableEnvError:
                        os.remove(dest)
                        raise
            paths.append(dest)
        return plan, paths
    except api_deploy._DeployCancelled:
        raise
    except pe.PortableEnvError as e:
        if "已取消" in str(e):
            raise api_deploy._DeployCancelled()
        log(f"[环境] 预下载没成功（{e}），改用 pip 直接安装\n")
    except Exception as e:
        log(f"[环境] 预下载没成功（{e}），改用 pip 直接安装\n")
    # 下载失败仍保留已经解析好的版本，pip 直装回退必须安装同一套配套包。
    return plan, None


def _make_forge_venv(self, target, log, env):
    """
    Forge 走 venv（系统 Python）时，venv 本来要等 webui.bat 首次运行才建。A 卡要在那之前
    先装 ROCm 版 torch，所以照 webui.bat 的做法（%PYTHON% -m venv venv）提前建好；
    失败返回空串，交给 Forge 自己来
    """
    ov = cm.build_launch_env_overrides(self._deploy_cfg, target)
    if ov.get("VENV_DIR") == "-":
        return ""
    base = (ov.get("PYTHON") or "").strip('"') or shutil.which("python") or ""
    if not base:
        return ""
    log("[部署] 先创建 venv，以便提前安装 ROCm 版 torch\n")
    if self._deploy_run_cmd(base, ["-m", "venv", os.path.join(target, "venv")], target, log, env=env) != 0:
        return ""
    return _forge_env_python(self._deploy_cfg, target)


def _rocm_tv_pin(py, torch_version, nightly, log):
    """查 AMD 源里和这个 torch 配套的 torchvision 约束（先精确版本、再同系列）；查不到返回 None"""
    try:
        import cuda_compat as cc
        pytag = cc.python_tag(py)
        if not pytag:
            return None
        index = amd_rocm.ROCM_NIGHTLY_INDEX if nightly else amd_rocm.ROCM_INDEX
        pins = amd_rocm.Planner(index, pytag, prerelease=nightly).pair_pins(torch_version, names=("torchvision",))
        return (pins or {}).get("torchvision")
    except Exception as e:
        log(f"[环境] 查询配套 torchvision 版本没成功（{e}），按版本规则直接安装\n")
        return None


def _repair_rocm_torchvision(self, py, gfx, cwd, log, env, info):
    """torch 已可用时只修 torchvision，避免重新下载数 GB 的 torch/ROCm。"""
    try:
        version = amd_rocm.paired_versions(info.get("version"))["torchvision"]
    except amd_rocm.PlanError as e:
        log(f"[环境] torchvision 修复失败：{e}\n")
        return False
    if self._deploy_cancel.is_set():
        raise api_deploy._DeployCancelled()
    log(f"[环境] ROCm torch {info.get('version')} 可用，但 torchvision "
        f"{info.get('tv_version') or '未知版本'} 检查失败：{info.get('tv_error') or 'NMS 算子不可用'}\n"
        f"[环境] 保留当前 torch，修复配套的 torchvision {version}...\n")
    for nightly in (False, True):
        if self._deploy_cancel.is_set():
            raise api_deploy._DeployCancelled()
        # 正式源能装上但核验失败时也要重装，否则 pip 会跳过同版本的 nightly wheel。
        rc = self._deploy_run_cmd(py, ["-m", "pip", "uninstall", "-y", "torchvision"],
                                  cwd, log, env=env, timeout=1200)
        if self._deploy_cancel.is_set():
            raise api_deploy._DeployCancelled()
        if rc != 0:
            log("[环境] torchvision 卸载失败，请停止正在使用该环境的程序，再点「把安装目录的环境切换成所选显卡」\n")
            return False
        # pip 卸不掉的残留（整合包常见：没有安装记录的旧 CUDA 版）直接删目录
        _purge_leftover_pkgs(py, ["torchvision"], log, env)
        src = "AMD nightly 源" if nightly else "AMD 正式源"
        pin = _rocm_tv_pin(py, info["version"], nightly, log) or f"=={version}"
        log(f"[环境] 从{src}安装配套的 torchvision（{pin[2:]}）...\n")
        # 同时钉住当前 torch（包括 +rocm 构建号），防止 pip 为满足依赖偷偷替换它。
        args = ["-m", "pip", "install"] + amd_rocm.pip_common_args(nightly, api_deploy_comfy.SHARED_CACHE_PIP)
        args += [f"torch[device-{gfx}]=={info['version']}", f"torchvision[device-{gfx}]{pin}"]
        rc = self._deploy_run_cmd(py, args, cwd, log, env=env, timeout=5400)
        if self._deploy_cancel.is_set():
            raise api_deploy._DeployCancelled()
        if rc == 0:
            self._deploy_run_cmd(amd_rocm.rocm_sdk_exe(py), ["init"], cwd, log, env=env, timeout=1800)
            if self._deploy_cancel.is_set():
                raise api_deploy._DeployCancelled()
            checked = amd_rocm.probe_torch(py, env=env, timeout=300)
            if self._deploy_cancel.is_set():
                raise api_deploy._DeployCancelled()
            if (checked.get("backend") == "rocm" and checked.get("ok") and checked.get("tv_ok")):
                log(f"[环境] torchvision 修复成功：torch {checked.get('version')} / "
                    f"torchvision {checked.get('tv_version')}，CPU NMS 算子核验通过\n")
                return True
            log(f"[环境] torchvision 修复后核验失败：{checked.get('tv_error') or checked.get('error') or 'torch 无法使用 AMD 显卡'}\n")
        if not nightly:
            log("[环境] 正式源未能修复，改用 AMD nightly 源重试同一配套版本\n")
    log("[环境] torchvision 修复失败。请保留以上日志，确认 AMD 显卡型号和网络后重试；"
        "若源里没有配套版本，请把 torch 版本和日志反馈给启动器维护者\n")
    return False


def _install_rocm_torch(self, py, gfx, cwd, log, env):
    """装 ROCm 版 torch（AMD 正式源 → 失败换 nightly 源）+ rocm-sdk init，装完核验。成功返回 True"""
    info = amd_rocm.probe_torch(py, env=env)
    if self._deploy_cancel.is_set():
        raise api_deploy._DeployCancelled()
    if info.get("backend") == "rocm" and info.get("ok"):
        if info.get("tv_ok"):
            log(f"[环境] 已是 ROCm 版 torch {info.get('version')}（{info.get('name')}），"
                f"torchvision {info.get('tv_version')} 的 NMS 核验通过，跳过安装\n")
            return True
        return _repair_rocm_torchvision(self, py, gfx, cwd, log, env, info)
    if info.get("installed"):
        _uninstall_torch(self, py, cwd, log, env)
    ok = False
    for nightly in (False, True):
        if self._deploy_cancel.is_set():
            raise api_deploy._DeployCancelled()
        src = "nightly 源" if nightly else "AMD 正式源"
        log(f"\n[环境] 安装 ROCm 版 torch（{amd_rocm.gfx_label(gfx)}，{src}）...\n")
        plan, paths = _predownload_rocm(self, py, gfx, nightly, log)
        rc = 1
        if paths:
            log("[环境] 大包已在本地，开始安装（其余小依赖由 pip 从 AMD 源补齐）...\n")
            rc = self._deploy_run_cmd(
                py, ["-m", "pip", "install"] + amd_rocm.pip_common_args(nightly, api_deploy_comfy.SHARED_CACHE_PIP)
                + amd_rocm.local_install_args(plan, paths), cwd, log, env=env, timeout=5400)
            if rc != 0 and not self._deploy_cancel.is_set():
                log("[环境] 从本地文件安装没成功，改用 pip 直接从 AMD 源安装 ...\n")
        if rc != 0:
            if self._deploy_cancel.is_set():
                raise api_deploy._DeployCancelled()
            try:
                torch_version = next((i["version"] for i in (plan or []) if i["name"] == "torch"), None)
                pins = None
                if torch_version:
                    # 预下载算出的配套组合：torchvision / torchaudio 也按它钉死
                    got = {i["name"]: i["version"] for i in plan}
                    if got.get("torchvision") and got.get("torchaudio"):
                        pins = {"torchvision": "==" + got["torchvision"], "torchaudio": "==" + got["torchaudio"]}
                if not torch_version:
                    # METADATA / Range 读取失败仍可只读索引决定 torch 版本；不能退回
                    # 不限版本的三件套，否则 pip 会绕过 Planner 的配套约束。
                    import cuda_compat as cc
                    pytag = cc.python_tag(py)
                    if not pytag:
                        raise amd_rocm.PlanError("无法确定目标 Python 版本")
                    index = amd_rocm.ROCM_NIGHTLY_INDEX if nightly else amd_rocm.ROCM_INDEX
                    planner = amd_rocm.Planner(index, pytag, prerelease=nightly)
                    torch_version, pins = planner.pick_torch_set()
                args = amd_rocm.pip_install_args(gfx, nightly, api_deploy_comfy.SHARED_CACHE_PIP, torch_version, pins)
            except Exception as e:
                log(f"[环境] 无法确定配套版本（{e}），请检查 AMD 源连接和 Python 版本；跳过这个源\n")
                continue
            if self._deploy_cancel.is_set():
                raise api_deploy._DeployCancelled()
            rc = self._deploy_run_cmd(py, ["-m", "pip"] + args, cwd, log, env=env, timeout=5400)
        if rc == 0:
            ok = True
            break
        if self._deploy_cancel.is_set():
            raise api_deploy._DeployCancelled()
        log("[环境] 这个源没装上，" + ("换 nightly 源再试\n" if not nightly else "放弃\n"))
    if not ok:
        return False
    exe = amd_rocm.rocm_sdk_exe(py)
    rc = self._deploy_run_cmd(exe, ["init"], cwd, log, env=env, timeout=1800)
    if rc != 0:
        log("[环境] rocm-sdk init 没成功（上面有原因），torch 可能仍能用，继续核验\n")
    info = amd_rocm.probe_torch(py, env=env, timeout=300)
    if self._deploy_cancel.is_set():
        raise api_deploy._DeployCancelled()
    if info.get("backend") != "rocm":
        log(f"[环境] 核验失败：装上的不是 ROCm 版 torch（{info.get('version') or info.get('error')}）。"
            "多半是这个显卡型号在 AMD 的源里没有对应的包\n")
        return False
    if not info.get("tv_ok"):
        log(f"[环境] torchvision 核验失败：{info.get('tv_error') or 'NMS 算子不可用'}。"
            "请在「环境部署」页确认 AMD 显卡和型号，再点「把安装目录的环境切换成所选显卡」修复\n")
        return False
    if info.get("ok"):
        log(f"[环境] ROCm 版 torch {info.get('version')} 就绪，识别到显卡：{info.get('name') or '未知'}\n")
    else:
        log(f"[环境] ROCm 版 torch {info.get('version')} 已装好，但暂时没认到显卡："
            "请确认 AMD 驱动是最新版、型号（gfx）没选错，装完驱动后重启电脑\n")
    return True


def _install_cuda_torch_comfy(self, py, cwd, log, env, cfg):
    """ComfyUI 换回 N 卡：按驱动选 CUDA tag 装 torch（镜像优先、官方兜底）"""
    tag = api_deploy_comfy._pick_comfy_torch_tag(log, cfg)
    indexes = [f"{api_deploy_comfy.mm_official()}/{tag}"]
    try:
        import mirror_manager as mm
        indexes = [f"{b}/{tag}" for b in mm.torch_bases(cfg, log)]   # 有测速结果按实测速度排
    except Exception:
        pass
    for idx in indexes:
        if self._deploy_cancel.is_set():
            raise api_deploy._DeployCancelled()
        log(f"[环境] 安装 CUDA 版 torch（{idx}）...\n")
        if self._deploy_run_cmd(py, ["-m", "pip", "install", "torch", "torchvision", "torchaudio",
                                     "--index-url", idx], cwd, log, env=env, timeout=5400) == 0:
            return True
    return False


def _api_torch_restore_dismiss(self, root):
    """启动前提示「驱动已升级，可以换回默认 torch」时用户选了「保持现状」：这个目录不再提示"""
    try:
        import cuda_compat as cc
        cc.dismiss_fallback((root or "").strip())
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True}


def _api_gpu_switch(self, target, backend, gfx=None):
    """把某个安装目录的环境切换成 N 卡（CUDA）或 A 卡（ROCm）版 torch，并更新对应实例的设置"""
    target = (target or "").strip()
    kind = cm.detect_kind(target)
    if not kind:
        return {"ok": False, "error": "这个目录不是 WebUI / ComfyUI 安装目录，请先在上面选好安装目录"}
    backend = "rocm" if backend == "rocm" else ""
    gfx = (gfx or "") if backend == "rocm" else ""
    if backend == "rocm" and gfx not in amd_rocm.GFX_IDS:
        return {"ok": False, "error": "请先选择 A 卡的型号（gfx 架构）"}
    iid = None
    for inst in self.cfg.get("instances") or []:
        if inst.get("webui_root") and api_deploy_comfy._same_install(inst["webui_root"], target):
            iid = inst["id"]
            r = self._runners.get(iid)
            if r is not None and r.running():
                return {"ok": False, "error": f"实例「{inst.get('name', '')}」正在运行，请先停止再切换"}
    if iid:
        cfg = dict(cm.instance_cfg(self.cfg, iid))
    else:
        import install_finder
        branch = "comfyui" if kind == "comfyui" else (install_finder.guess_forge_branch(target) or "neo2")
        cfg = api_deploy_comfy._deploy_cfg_for(self, target, branch)
    if backend == "rocm" and kind != "comfyui" and cfg.get("webui_branch") == "classic":
        return {"ok": False, "error": "Forge Classic 不支持 A 卡的 ROCm 版 torch，A 卡请用 Neo 版或 ComfyUI"}
    cfg["gpu_backend"], cfg["amd_gfx"] = backend, gfx
    with self._deploy_lock:
        if self._deploy_running:
            return {"ok": False, "error": "已有部署任务在进行中"}
        self._deploy_cancel.clear()
        self._deploy_running = True
        self._deploy_cfg = cfg
        self._deploy_info = {"action": "gpu", "label": "显卡环境", "target": target}
    self._emit("deploy", "state", running=True, **self._deploy_info)
    try:
        self._spawn(lambda: _gpu_switch_flow(self, target, kind, cfg, iid), name="gpu-switch")
    except Exception:
        self._deploy_running = False
        self._emit("deploy", "state", running=False)
        return {"ok": False, "error": "无法启动切换线程"}
    return {"ok": True}


def _gpu_switch_flow(self, target, kind, cfg, iid):
    log = lambda t: self._emit("deploy", "log", text=t)
    progress = lambda d, t: self._emit("deploy", "progress", downloaded=d, total=t)
    rocm = cfg.get("gpu_backend") == "rocm"
    what = f"AMD {amd_rocm.gfx_label(cfg.get('amd_gfx'))}" if rocm else "NVIDIA（CUDA）"
    ok = False
    try:
        log(f"\n[环境] 把 {target} 的环境切换为：{what}\n")
        comfy = kind == "comfyui"
        if comfy:
            env = _work_env(cm.build_comfy_env(cfg, target), target)
            py = cm.comfy_python(cfg, target).strip('"')
            py = py if py and os.path.isfile(py) else ""
        else:
            env = _work_env(cm.build_subprocess_env(cfg, target), target)
            py = _forge_env_python(cfg, target)
        if not py:
            if comfy:
                log("[环境] 没找到这个 ComfyUI 的 Python，无法切换。请先在本页重新部署一次\n")
                return
            log("[环境] 这个 WebUI 还没装过依赖（没有 venv / 自带 Python），只更新设置："
                "下次启动时 Forge 会自动安装 " + ("ROCm" if rocm else "CUDA") + " 版 torch\n")
            ok = True
        elif rocm:
            ok = _install_rocm_torch(self, py, cfg.get("amd_gfx"), target, log, env)
        else:
            info = amd_rocm.probe_torch(py, env=env)
            why = api_deploy_comfy._env_torch_problem(py, cfg) if info.get("backend") == "cuda" else ""
            if info.get("backend") == "cuda" and not why:
                log(f"[环境] 已经是 CUDA 版 torch {info.get('version')}，不用重装\n")
            else:
                if why:
                    log(f"[环境] {why}，重新安装 ...\n")
                if info.get("installed"):
                    _uninstall_torch(self, py, target, log, env)
                if comfy:
                    if not _install_cuda_torch_comfy(self, py, target, log, env, cfg):
                        log("[环境] CUDA 版 torch 没装上，请查看上面的日志\n")
                        return
                else:
                    import torch_bootstrap
                    if not torch_bootstrap.ensure_torch(target, cfg, log, progress, self._deploy_cancel):
                        log("[环境] 预装没成功也没关系：下次启动时 Forge 会自己安装 CUDA 版 torch\n")
            ok = True
        if ok:
            keys = {"gpu_backend": cfg["gpu_backend"], "amd_gfx": cfg["amd_gfx"]}
            if iid:
                inst = cm.find_instance(self.cfg, iid)
                if inst is not None:
                    inst.update(keys)
                if iid == self.cfg.get("active_instance"):
                    self.cfg.update(keys)
                cm.save_config(self.cfg)
                self._emit("instances", "changed")
                log(f"[环境] 已更新实例设置：启动时自动使用 {'A 卡（ROCm）' if rocm else 'N 卡'}的参数和环境变量\n")
            else:
                log("[环境] 这个目录还没添加为实例：之后部署或添加实例时记得选同样的显卡类型\n")
            log("\n[环境] 切换完成！\n")
    except api_deploy._DeployCancelled:
        log("\n[环境] 已取消\n")
    except Exception:
        log(f"\n[环境] 发生未预期的错误:\n{traceback.format_exc()}\n")
    finally:
        self._deploy_running = False
        self._deploy_proc = None
        progress(0, 0)
        self._emit("deploy", "state", running=False)
        self._emit("deploy", "switch_done", ok=ok, backend=cfg.get("gpu_backend") or "",
                   gfx=cfg.get("amd_gfx") or "", target=target)


def _api_deploy_venv_check(self, target, branch):
    branch, _variant = _split_deploy_key(branch)
    target = (target or "").strip()
    if not target or not os.path.isdir(target):
        return {"ok": False, "error": "请先在「安装目录」里填好要检测的 WebUI 根目录"}
    required = pe.PYTHON_VERSION_BY_BRANCH.get(branch, "3.10")
    venv_dir = os.path.join(target, "venv")
    mismatch, detail = pe.check_venv_version_mismatch(venv_dir, required)
    return {"ok": True, "mismatch": mismatch, "detail": detail}


def _api_deploy_venv_delete(self, target):
    target = (target or "").strip()
    if not target or not os.path.isdir(target):
        return {"ok": False, "error": "目录无效，已取消删除"}
    venv_dir = os.path.join(target, "venv")
    if not os.path.isdir(venv_dir):
        return {"ok": False, "error": "该目录下没有 venv 文件夹"}
    shutil.rmtree(venv_dir, ignore_errors=True)
    if os.path.isdir(venv_dir):
        return {"ok": False, "error": "删除失败（文件可能被占用），请手动删除"}
    return {"ok": True}


def _api_deploy_patch_hashlib(self, target):
    target = (target or "").strip()
    if not target or not os.path.isdir(target):
        return {"ok": False, "error": "请先在「安装目录」里填好要处理的 WebUI 根目录"}
    venv_dir = os.path.join(target, "venv")
    if not os.path.isdir(venv_dir):
        return {"ok": False, "error": f"该目录下没有找到 venv 文件夹：\n{venv_dir}"}
    msgs = []
    ok = pe.write_hashlib_patch(venv_dir, log_cb=msgs.append)
    if ok:
        return {"ok": True, "message": (msgs[-1] if msgs else "") + "\n已写入 hashlib 兼容性补丁，重新启动 WebUI 试试"}
    return {"ok": False, "error": "没能找到 venv 的 site-packages 目录，可能不是标准 venv 结构"}


# 挂到 LauncherApi 上的方法：前端的 window.pywebview.api.<名字> → 这里的函数（launcher_api/__init__.py 统一挂）
API = {
    "deploy_gpu_detect": _api_deploy_gpu_detect,
    "gpu_switch": _api_gpu_switch,
    "torch_restore_dismiss": _api_torch_restore_dismiss,
    "deploy_venv_check": _api_deploy_venv_check,
    "deploy_venv_delete": _api_deploy_venv_delete,
    "deploy_patch_hashlib": _api_deploy_patch_hashlib,
}
