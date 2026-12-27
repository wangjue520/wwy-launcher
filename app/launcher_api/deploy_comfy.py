# -*- coding: utf-8 -*-
"""
部署：共享缓存 / 实例登记 / ComfyUI 部署 / torch 与 triton 选型。
"""
import os
import re
import shutil
import subprocess
import traceback

import config_manager as cm
import portable_env as pe
import comfy_nodes
import comfy_bridge
import amd_rocm
import pack_manager as pm
from process_manager import _NO_WINDOW

from launcher_api import deploy as api_deploy
from launcher_api import amd as api_amd
from launcher_api import plugins as api_plugins
from launcher_api.common import APP_DIR


SHARED_CACHE_DIR = os.path.join(APP_DIR, "launcher_data", "cache")
SHARED_CACHE_PIP = os.path.join(SHARED_CACHE_DIR, "pip")
SHARED_CACHE_PORTABLE = os.path.join(SHARED_CACHE_DIR, "portable")

COMFY_REPO = "https://github.com/comfyanonymous/ComfyUI.git"
COMFY_REF = "master"
# ComfyUI 官方 README 给 NVIDIA 用户的 torch 索引（cu130 是 20 系及以后的要求；
# Maxwell/Pascal/Volta 老卡（GTX 9xx/10xx、TITAN X/V 等）在 CUDA 13 里已被放弃，
# 只能用官方为老卡保留的 cu126 系列（官方 cu126 便携包同理）
COMFY_TORCH_TAG = "cu130"
COMFY_TORCH_TAG_LEGACY = "cu126"

# 哪些卡算老架构、哪些算 50 系，统一由 cuda_compat 按显卡的计算能力判断（is_legacy_gpu 等）


def _nvidia_gpu_names():
    """nvidia-smi 列出本机 N 卡型号；没有 N 卡或查询失败返回空列表"""
    exe = shutil.which("nvidia-smi")
    if not exe:
        # nvidia-smi 常常不在 PATH（驱动装了但没加），去默认安装位置找
        for c in (r"C:\Windows\System32\nvidia-smi.exe",
                  r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe"):
            if os.path.isfile(c):
                exe = c
                break
    if not exe:
        return []
    try:
        # 按字节读再解码：text=True 在系统编码对不上时 stdout 会变成 None（见 process_manager._run_output）
        r = subprocess.run([exe, "--query-gpu=name", "--format=csv,noheader"],
                           capture_output=True, timeout=15, creationflags=_NO_WINDOW)
    except Exception:
        return []
    if r.returncode != 0:
        return []
    return [x.strip() for x in cm.decode_process_output(r.stdout or b"").splitlines() if x.strip()]


def _pick_comfy_torch_tag(log, cfg=None):
    """按本机显卡和驱动选 torch 的 CUDA tag（见 COMFY_TORCH_TAG 注释）。
    cfg：实例 / 部署配置，多显卡时只按它指定的那张卡（gpu_device_id）选"""
    try:
        import cuda_compat as cc
        with cc.device_scope((cfg or {}).get("gpu_device_id")):
            return _pick_comfy_torch_tag_scoped(log, cc)
    except Exception:
        pass
    return COMFY_TORCH_TAG


def _pick_comfy_torch_tag_scoped(log, cc):
    gpu = "、".join(cc.gpu_names())
    if cc.is_unsupported_gpu():
        log("[部署] 注意：" + cc.UNSUPPORTED_GPU_TEXT.format(gpu=gpu).replace("\n\n", " ") + "\n")
    elif cc.is_legacy_gpu():
        log(f"[部署] 检测到老架构显卡（{gpu}），新版 CUDA 的 torch 已不支持这些卡，"
            f"torch 改用 {COMFY_TORCH_TAG_LEGACY} 系列\n")
        return COMFY_TORCH_TAG_LEGACY
    driver = cc.driver_cuda_version()
    tag = cc.supported_tag(COMFY_TORCH_TAG, driver)
    if tag != COMFY_TORCH_TAG and cc.gpu_tag_mismatch(tag) == "blackwell":
        # 50 系 + 只到 CUDA 11 的驱动：按驱动降下去的 cu118 这张卡必然跑不了，装能跑的最低版本，
        # 升级驱动之后就能用（这种驱动本来也带不动任何 50 系能用的 torch）
        log(f"[部署] 显卡（{gpu}）是 RTX 50 系，至少要 {cc.BLACKWELL_MIN_TAG} 的 torch；显卡驱动最高只支持 CUDA "
            f"{cc.fmt_cuda(driver)}，带不动——torch 按 {cc.BLACKWELL_MIN_TAG} 装，请先把显卡驱动升级到 580 以上再使用\n")
        return cc.BLACKWELL_MIN_TAG
    if tag != COMFY_TORCH_TAG:
        log(f"[部署] 显卡驱动最高支持 CUDA {cc.fmt_cuda(driver)}，带不动 {COMFY_TORCH_TAG}，"
            f"torch 改用 {tag} 系列（想用 {COMFY_TORCH_TAG} 需要把驱动升级到 580 以上）\n")
        return tag
    return COMFY_TORCH_TAG


def _env_torch_problem(py, cfg=None):
    import cuda_compat as cc
    with cc.device_scope((cfg or {}).get("gpu_device_id")):   # 多显卡：只看这个实例指定的那张
        return _env_torch_problem_scoped(py)


def _env_torch_problem_scoped(py):
    """
    py 所在环境里已装的 CUDA 版 torch 这台电脑带不动的原因（给日志用的一句话）；没问题 / 没装返回 ""。
    只看「能换一版 torch 解决」的情况：老架构卡配了新 torch、50 系配了老 torch、驱动带不动。
    以前部署和「切换显卡环境」只看 torch.cuda.is_available()，而架构对不上时它照样是 True
    （出图才报 no kernel image），于是「已安装，跳过」，启动前检查让用户重新部署也修不好。
    """
    try:
        import cuda_compat as cc
        base = os.path.dirname(os.path.abspath(py))
        cands = [os.path.join(base, "Lib", "site-packages"),                     # 便携 / 嵌入式 Python
                 os.path.join(os.path.dirname(base), "Lib", "site-packages")]    # venv\Scripts\python.exe
        ver, tag = cc.installed_torch_tag([c for c in cands if os.path.isdir(c)])
        if not ver or not tag:
            return ""
        gpu = "、".join(cc.gpu_names()) or "这张显卡"
        why = cc.gpu_tag_mismatch(tag)
        if why == "legacy":
            return f"已装的 torch {ver}+{tag} 不支持老架构显卡（{gpu}），要换成 {cc.LEGACY_TAG} 版"
        if why == "blackwell":
            return f"已装的 torch {ver}+{tag} 太旧，不支持 RTX 50 系显卡（{gpu}），要换成 {cc.BLACKWELL_MIN_TAG} 及以上的版本"
        need, driver = cc.tag_cuda(tag), cc.driver_cuda_version()
        if not why and need and driver and driver[0] < need[0]:
            return f"已装的 torch {ver}+{tag} 需要 CUDA {need[0]}，显卡驱动最高只支持 CUDA {cc.fmt_cuda(driver)}"
    except Exception:
        pass
    return ""


def _cached_archive_ok(path, expected_sha, log):
    """共享缓存里已有同名安装包且哈希对得上 → 直接复用，不用再下载"""
    if not os.path.isfile(path):
        return False
    try:
        if pe.sha256_file(path).lower() == (expected_sha or "").lower():
            log(f"[便携环境] 复用已缓存的安装包：{os.path.basename(path)}\n")
            return True
    except OSError:
        pass
    try:
        os.remove(path)     # 半截或损坏的旧文件，删掉重下
    except OSError:
        pass
    return False


def _same_path(a, b):
    try:
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))
    except Exception:
        return False


def _same_install(a, b):
    """两个根目录是不是同一个安装：ComfyUI 官方便携包的外层和里层 ComfyUI/ 是同一个，
    按路径比会被当成两个实例（同时启动两份、抢同一个 ComfyUI）"""
    if _same_path(a, b):
        return True
    da, db = cm.comfy_layout(a)[0], cm.comfy_layout(b)[0]
    return bool(da and db and _same_path(da, db))


def _deploy_cfg_for(self, target, branch):
    """部署用配置：目标就是当前实例的目录 → 沿用当前实例设置；否则用默认实例设置"""
    cfg = dict(self.cfg)
    active_root = (self.cfg.get("webui_root") or "").strip()
    if not (active_root and _same_path(active_root, target)):
        for k in cm.INSTANCE_KEYS:
            cfg[k] = cm.DEFAULT_CONFIG.get(k)
    cfg["webui_branch"] = branch
    cfg["webui_root"] = target
    cfg["smart_args"] = "off"      # 部署时的验证启动用最稳的参数，加速参数等正式启动再加
    # 网络检测缓存是上次运行写下的，机器可能换了网络环境（搬了地方、开关了
    # 代理）——部署前强制重新探测，否则可能一直用着过期的镜像判定
    cfg.pop("mirror_detected", None)
    cfg.pop("github_mirror_detected", None)
    return cfg


def _deploy_register_instance(self, target, branch, log, variant=None):
    """
    部署成功后登记实例：
      - 已有实例就是这个目录 → 更新它的分支
      - 当前实例还没设置目录（新用户）→ 直接用当前实例
      - 否则新建一个实例（实例数变成 2，多实例功能自动出现）
    """
    label = cm.kind_label(branch, variant)
    gpu = {"gpu_backend": self._deploy_cfg.get("gpu_backend") or "",
           "amd_gfx": self._deploy_cfg.get("amd_gfx") or ""}
    # 部署时自动改用了不在 PATH 里的系统 Python / Git：记到实例上，以后启动才找得到
    gpu.update(getattr(self, "_deploy_fallback_paths", None) or {})
    self._deploy_fallback_paths = {}
    for inst in self.cfg.get("instances") or []:
        if inst.get("webui_root") and _same_install(inst["webui_root"], target):
            inst["webui_branch"] = branch
            inst["webui_variant"] = variant or ""
            inst.update(gpu)
            if inst["id"] == self.cfg.get("active_instance"):
                self.cfg["webui_branch"] = branch
                self.cfg["webui_variant"] = variant or ""
                self.cfg.update(gpu)
            cm.save_config(self.cfg)
            self._emit("instances", "changed")
            return inst["id"]
    if not (self.cfg.get("webui_root") or "").strip():
        self.cfg["webui_root"] = target
        self.cfg["webui_branch"] = branch
        self.cfg["webui_variant"] = variant or ""
        self.cfg.update(gpu)
        inst = cm.active_instance(self.cfg)
        if inst is not None:
            inst["name"] = label or inst.get("name", "")
            inst["webui_variant"] = variant or ""
            inst.update(gpu)
        cm.save_config(self.cfg)
        self._emit("instances", "changed")
        return self.cfg.get("active_instance")
    inst = cm.make_instance(None, webui_root=target, webui_branch=branch,
                            name=_unique_instance_name(self, label))
    inst["webui_variant"] = variant or ""
    inst.update(gpu)
    self.cfg["instances"].append(inst)
    cm.save_config(self.cfg)
    log(f"[部署] 已添加为新实例「{inst['name']}」，可以在侧栏切换实例\n")
    self._emit("instances", "changed")
    return inst["id"]


def _unique_instance_name(self, base):
    names = {i.get("name") for i in self.cfg.get("instances") or []}
    if base not in names:
        return base
    n = 2
    while f"{base} {n}" in names:
        n += 1
    return f"{base} {n}"


def _comfy_existing_version(comfy_dir):
    """读现有 ComfyUI 的版本号（comfyui_version.py），读不到返回空串"""
    try:
        with open(os.path.join(comfy_dir, "comfyui_version.py"),
                  "r", encoding="utf-8", errors="replace") as f:
            m = re.search(r'__version__\s*=\s*"([^"]+)"', f.read())
            return m.group(1) if m else ""
    except OSError:
        return ""


def _comfy_update_existing(self, target, git_exe, env, log, dcfg):
    """
    目录里已有 ComfyUI 源码时把它更新到最新 master，而不是拿旧版继续部署——
    旧版（0.2.x 时代）没有内置 Manager 支持，节点生态也早已对不上，直接补齐
    依赖部署出来就是个残缺环境。

    只更新官方仓库的 git 检出（远程地址指向 ComfyUI 官方仓库）；没有 .git 的
    目录（整合包解压出来的）不碰源码，只提醒版本可能过旧。更新失败不算部署
    失败：继续用现有源码装依赖。
    """
    old_ver = _comfy_existing_version(target)
    if not os.path.isdir(os.path.join(target, ".git")):
        log(f"[部署] 检测到已有 ComfyUI 源码{f'（版本 {old_ver}）' if old_ver else ''}，"
            "但这个目录不是 git 检出（可能是整合包解压的），无法自动更新源码，"
            "将继续用现有版本补齐环境。如果版本太旧导致 Manager/节点不兼容，"
            "建议换一个空目录全新部署最新版\n")
        return
    try:
        r = subprocess.run([git_exe, "-C", target, "config", "--get", "remote.origin.url"],
                           capture_output=True, text=True, timeout=30, env=env,
                           creationflags=_NO_WINDOW)
        url = (r.stdout or "").strip().lower()
    except Exception:
        url = ""
    if "comfyui" not in url:
        log("[部署] 已有源码的 git 远程不是 ComfyUI 官方仓库，跳过自动更新，"
            "将继续用现有版本补齐环境\n")
        return
    log(f"[部署] 检测到已有 ComfyUI 源码{f'（当前版本 {old_ver}）' if old_ver else ''}，"
        "自动更新到最新版 ...\n")
    candidates = [COMFY_REPO]
    try:
        import mirror_manager as mm
        candidates = mm.github_candidates(COMFY_REPO, dcfg, log)   # 有测速结果按实测速度排
    except Exception as e:
        api_deploy._log_deploy_exception(log, "ComfyUI 更新镜像选择失败，继续使用官方地址", e)
    parent = os.path.dirname(os.path.abspath(target)) or "."
    fetched = False
    for u in candidates:
        if self._deploy_cancel.is_set():
            raise api_deploy._DeployCancelled()
        self._deploy_run_cmd(git_exe, ["-C", target, "config", "remote.origin.url", u],
                             parent, log, env=env)
        rc = self._deploy_run_cmd(
            git_exe, ["-C", target, "-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=120",
                      "fetch", "--depth", "1", "origin", COMFY_REF],
            parent, log, env=env, timeout=1800)
        if rc == 0:
            fetched = True
            break
        log(f"\n[部署] 从该地址拉取失败（退出码 {rc}），换下一个地址 ...\n")
    if not fetched:
        log("[部署] 更新源码失败（网络问题），将继续用现有版本补齐环境\n")
        return
    if self._deploy_run_cmd(git_exe, ["-C", target, "checkout", "-f", "-B", COMFY_REF,
                                      f"origin/{COMFY_REF}"], parent, log, env=env) != 0:
        log("[部署] 检出最新代码失败，将继续用现有版本补齐环境\n")
        return
    new_ver = _comfy_existing_version(target)
    log(f"[部署] 源码已更新：{old_ver or '未知'} → {new_ver or '最新 master'}\n")


def _deploy_flow_comfy(self, target, use_portable):
    """部署 ComfyUI：便携 Python/Git → 拉源码 → 装 torch → 装依赖 → 冒烟测试 → 登记实例"""
    log = lambda t: self._emit("deploy", "log", text=t)
    progress = lambda d, t: self._emit("deploy", "progress", downloaded=d, total=t)
    dcfg = self._deploy_cfg
    try:
        def make_env():
            e = cm.build_comfy_env(dcfg, target)
            try:
                tmp_dir = os.path.join(target, ".launcher_tmp")
                os.makedirs(tmp_dir, exist_ok=True)
                e["TEMP"] = tmp_dir
                e["TMP"] = tmp_dir
                e["PIP_CACHE_DIR"] = SHARED_CACHE_PIP
            except OSError:
                pass
            return e
        api_deploy._drop_broken_bundled_git(target, log)
        # 选的是已有安装：官方便携包外层（源码在里层 ComfyUI/，Python 是 python_embeded）、
        # 秋叶整合包里层（Python 在上一级 python/）——按 comfy_layout 认出真正的源码目录和
        # 自带 Python。以前直接把所选目录当源码目录：外层没有 main.py 就在外层重新克隆一份，
        # 也认不出 python_embeded，又去下便携 Python / 建 venv。登记实例仍用用户选的目录
        reg_target = target
        exist_dir, exist_py = cm.comfy_layout(target)
        if exist_dir and not _same_path(exist_dir, target):
            log(f"[部署] 检测到已有 ComfyUI，源码在：{exist_dir}\n")
            target = exist_dir
        env = make_env()

        bundled_python = os.path.join(target, "python", "python.exe")
        if exist_py and os.path.isfile(exist_py):
            bundled_python = exist_py       # 已有安装自带的 Python（python_embeded / 上一级 python / venv）
            log(f"[部署] 使用已有安装自带的 Python：{exist_py}\n")
        bundled_git = os.path.join(target, "git", "cmd", "git.exe")
        custom_git = (dcfg.get("custom_git_path") or "").strip().strip('"')
        has_sys_git = bool(shutil.which("git")) or bool(custom_git and os.path.exists(custom_git))
        has_sys_python = bool(shutil.which("python") or shutil.which("python3"))
        need_python = not os.path.exists(bundled_python) and (use_portable or not has_sys_python)
        need_git = not os.path.exists(bundled_git) and (use_portable or not has_sys_git)

        # ---- 0. 测速：后面每一步都按实测速度选最快的源 ----
        rocm = amd_rocm.is_rocm(dcfg)
        api_deploy._deploy_speedtest(self, "comfyui", log,
                          torch_tag=None if rocm else _pick_comfy_torch_tag(lambda m: None, dcfg),
                          groups=("github", "pypi") if rocm else ("github", "pypi", "torch"))

        # ---- 1. 便携 Python / Git ----
        if need_python or need_git:
            log(f"[部署] 准备便携环境 (Python: {'需要' if need_python else '跳过'}, "
                f"Git: {'需要' if need_git else '跳过'})\n")
            self._deploy_portable_env(target, "comfyui", need_python, need_git, log, progress)
            progress(0, 0)
            env = make_env()   # 便携 Git 刚装好：重建环境，让 GIT 路径进 PATH
        if self._deploy_cancel.is_set():
            raise api_deploy._DeployCancelled()

        custom_git = (dcfg.get("custom_git_path") or "").strip().strip('"')   # 上一步可能自动改用了系统 Git
        git_exe = custom_git if (custom_git and os.path.exists(custom_git)) else (
            bundled_git if os.path.exists(bundled_git) else "git")
        if os.path.exists(bundled_git):
            pe.tune_bundled_git(os.path.join(target, "git"), log_cb=log)

        # ---- 2. 拉源码（没有就克隆；已有 git 检出就更新到最新版）----
        if not os.path.isfile(os.path.join(target, "main.py")):
            candidates = [COMFY_REPO]
            try:
                import mirror_manager as mm
                candidates = mm.github_candidates(COMFY_REPO, dcfg, log)   # 有测速结果按实测速度排
            except Exception as e:
                api_deploy._log_deploy_exception(log, "ComfyUI 克隆镜像选择失败，继续使用官方地址", e)
            parent = os.path.dirname(os.path.abspath(target)) or "."
            for program, args in ((git_exe, ["init", target]),
                                  (git_exe, ["-C", target, "config", "remote.origin.fetch",
                                             "+refs/heads/*:refs/remotes/origin/*"])):
                if self._deploy_run_cmd(program, args, parent, log, env=env) != 0:
                    log("\n[部署] git 初始化失败，请检查日志\n")
                    self._emit("deploy", "error", title="部署失败", text="git 初始化失败，请查看部署日志。")
                    return
            fetched = False
            for u in candidates:
                if self._deploy_cancel.is_set():
                    raise api_deploy._DeployCancelled()
                self._deploy_run_cmd(git_exe, ["-C", target, "config", "remote.origin.url", u],
                                     parent, log, env=env)
                rc = self._deploy_run_cmd(
                    git_exe, ["-C", target, "-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=120",
                              "fetch", "--depth", "1", "origin", COMFY_REF],
                    parent, log, env=env, timeout=1800)
                if rc == 0:
                    fetched = True
                    break
                log(f"\n[部署] 从该地址拉取失败（退出码 {rc}），换下一个地址 ...\n")
            if not fetched:
                self._emit("deploy", "error", title="源码下载失败",
                           text="从 GitHub 及所有加速代理拉取 ComfyUI 源码都失败了，请检查网络后重试。")
                return
            if self._deploy_run_cmd(git_exe, ["-C", target, "checkout", "-f", "-B", COMFY_REF,
                                              f"origin/{COMFY_REF}"], parent, log, env=env) != 0:
                self._emit("deploy", "error", title="部署失败", text="检出 ComfyUI 代码失败，请查看部署日志。")
                return
        elif getattr(self, "_deploy_pack", None):
            # 按整合包部署：收尾时本体会切到整合包里的版本，这里先更新到最新版再装一遍最新版的依赖是白做
            log("[部署] 已有 ComfyUI 源码，按整合包部署：不先更新到最新版，收尾时直接切到整合包里的版本\n")
        else:
            _comfy_update_existing(self, target, git_exe, env, log, dcfg)
        if self._deploy_cancel.is_set():
            raise api_deploy._DeployCancelled()

        # ---- 3. 选 Python：便携版直接装进去；系统 Python 必须套 venv ----
        if os.path.exists(bundled_python):
            py = bundled_python
        else:
            venv_py = os.path.join(target, "venv", "Scripts" if os.name == "nt" else "bin",
                                   "python.exe" if os.name == "nt" else "python")
            if not os.path.exists(venv_py):
                sys_py = ((dcfg.get("custom_python_path") or "").strip()    # 自动选中的版本相同的系统 Python
                          or shutil.which("python") or shutil.which("python3") or "python")
                log("[部署] 使用系统 Python 创建独立 venv（不污染系统环境）\n")
                if self._deploy_run_cmd(sys_py, ["-m", "venv", os.path.join(target, "venv")],
                                        target, log, env=env) != 0:
                    self._emit("deploy", "error", title="部署失败", text="创建 venv 失败，请查看部署日志。")
                    return
            py = venv_py

        pip_mirror_argsets = []
        torch_tag = _pick_comfy_torch_tag(log, dcfg)
        torch_specs = ["torch", "torchvision", "torchaudio"]
        pack_torch = pm.deploy_torch(self, log)   # 按整合包部署：显卡带得动就直接装整合包里的版本，免得装完再换一遍
        if pack_torch:
            torch_tag, torch_specs = pack_torch
        torch_indexes = [f"{mm_official()}/{torch_tag}"]
        try:
            import mirror_manager as mm
            # 全部镜像都进候选（按测速从快到慢轮换，官方源兜底）：单个镜像缺包/
            # 同步延迟/限速是国内依赖装不上的最常见原因，只试一个太脆
            pip_mirror_argsets = mm.pypi_argsets(dcfg, log)
            torch_indexes = [f"{b}/{torch_tag}" for b in mm.torch_bases(dcfg, log)]
        except Exception as e:
            api_deploy._log_deploy_exception(log, "ComfyUI 依赖镜像选择失败，继续使用已有源", e)

        # ---- 4. torch（已装且 CUDA 可用就跳过；镜像失败自动换下一个源）----
        if amd_rocm.is_rocm(dcfg):
            log(f"[部署] 显卡：AMD {amd_rocm.gfx_label(dcfg.get('amd_gfx'))}，安装 ROCm 版 torch\n")
            if not api_amd._install_rocm_torch(self, py, dcfg.get("amd_gfx"), target, log, env):
                self._emit("deploy", "error", title="ROCm 版 torch 安装失败",
                           text="AMD 的 ROCm 版 torch 没装上，请查看部署日志（常见原因：网络中断、显卡型号选错、"
                                "这个型号暂时没有 Windows 版）。")
                return
        probe = subprocess.run(
            [py, "-c", "import torch; print(torch.cuda.is_available())"],
            capture_output=True, text=True, creationflags=_NO_WINDOW)
        has_torch = probe.returncode == 0 or amd_rocm.is_rocm(dcfg)
        if has_torch and not amd_rocm.is_rocm(dcfg) and _nvidia_gpu_names() and "True" not in (probe.stdout or ""):
            # 已装的 torch 是 CPU 版（国内镜像装歪的经典事故）：pip 见到同名包
            # 会认为"已满足"不肯换，必须先卸再装 CUDA 版
            log("[部署] 已安装的 torch 用不了 CUDA（是 CPU 版），卸载后重装 CUDA 版 ...\n")
            self._deploy_run_cmd(py, ["-m", "pip", "uninstall", "-y",
                                      "torch", "torchvision", "torchaudio"],
                                 target, log, env=env, timeout=600)
            has_torch = False
        elif has_torch and not amd_rocm.is_rocm(dcfg):
            # CUDA 认得到不等于能出图：显卡架构和 torch 对不上时也要换装
            why = _env_torch_problem(py, dcfg)
            if why:
                log(f"[部署] {why}，卸载后重装 ...\n")
                self._deploy_run_cmd(py, ["-m", "pip", "uninstall", "-y",
                                          "torch", "torchvision", "torchaudio"],
                                     target, log, env=env, timeout=600)
                has_torch = False
        if has_torch:
            log("[部署] torch 已安装，跳过\n")
        else:
            ok = False
            for idx in torch_indexes:
                if self._deploy_cancel.is_set():
                    raise api_deploy._DeployCancelled()
                log(f"[部署] 安装 torch（{idx}）...\n")
                rc = self._deploy_run_cmd(py, ["-m", "pip", "install"] + torch_specs +
                                          ["--index-url", idx], target, log, env=env, timeout=5400)
                if rc == 0:
                    ok = True
                    break
            if not ok:
                self._emit("deploy", "error", title="torch 安装失败",
                           text="所有源都没能装上 torch，请查看部署日志（常见原因：网络中断、磁盘空间不足）。")
                return
        if self._deploy_cancel.is_set():
            raise api_deploy._DeployCancelled()

        # ---- 5. ComfyUI 依赖（逐个源轮换，官方源兜底）----
        req = os.path.join(target, "requirements.txt")
        rc = 1
        for i, extra in enumerate(list(pip_mirror_argsets) + [[]]):
            if self._deploy_cancel.is_set():
                raise api_deploy._DeployCancelled()
            if i > 0:
                log("\n[部署] 上一个源安装失败，换下一个源重试 ...\n")
            rc = self._deploy_run_cmd(py, ["-m", "pip", "install", "-r", req] + extra,
                                      target, log, env=env, timeout=3600)
            if rc == 0:
                break
        if rc != 0:
            self._emit("deploy", "error", title="依赖安装失败",
                       text="ComfyUI 依赖安装失败，请查看部署日志。修复后重新点「开始部署」会跳过已完成的步骤。")
            return
        _ensure_triton(self, py, target, log, env, dcfg, pip_mirror_argsets)

        # ---- 6. 常用节点（失败只提醒，不算部署失败）----
        node_ids = dcfg.get("deploy_comfy_nodes")
        if getattr(self, "_deploy_pack", None):
            node_ids = []   # 按整合包部署：节点全按配方装（收尾时 pm.after_deploy），不装默认推荐的那一套
        if not isinstance(node_ids, list):
            node_ids = comfy_nodes.default_ids()
        if node_ids:
            log(f"\n[部署] 安装常用节点（{len(node_ids)} 个，单个失败不影响部署）...\n")
            res = comfy_nodes.install(
                node_ids, target, py, git_exe,
                run=lambda prog, args, cwd, e, t: self._deploy_run_cmd(prog, args, cwd, log, env=e, timeout=t),
                log=log, env=env, cancelled=self._deploy_cancel.is_set,
                gh_sources=api_plugins._gh_sources(dcfg, lambda m: log(m + "\n")),
                pip_mirror_argsets=pip_mirror_argsets)
            if self._deploy_cancel.is_set():
                raise api_deploy._DeployCancelled()
            log("[部署] 常用节点：" + comfy_nodes.summary_text(res) + "\n")
            comfy_nodes.fix_rgthree_compat(target, lambda m: log(m.replace("[启动器]", "[部署]")))
            if res["failed"]:
                log("[部署] 失败的节点可以之后在「插件管理」页重新安装\n")
            # Manager 是日常使用频率最高的节点，明确告知最终状态，免得用户
            # 打开 ComfyUI 才发现没有
            if comfy_nodes.MANAGER_ID in node_ids:
                mgr = comfy_nodes.find(comfy_nodes.MANAGER_ID)
                if comfy_nodes.is_installed(mgr, target, py):
                    log("[部署] ComfyUI-Manager 就绪：启动时会自动加 --enable-manager。"
                        "入口在网页顶栏的「管理扩展功能」按钮（新版界面不再叫 Manager）\n")
                else:
                    log("[部署] 注意：ComfyUI-Manager 没能装上（上面日志有原因），"
                        "网络好转后可到「插件管理」页勾选重装\n")
        if dcfg.get("diag_comfy_bridge", True):
            comfy_bridge.ensure(target, lambda m: log(m.replace("[启动器]", "[部署]")))

        # ---- 7. 冒烟测试（失败只提醒，不算部署失败）----
        log("\n[部署] 冒烟测试：以 CPU 模式初始化一次 ComfyUI ...\n")
        rc = self._deploy_run_cmd(py, ["-s", "main.py", "--quick-test-for-ci", "--cpu"],
                                  target, log, env=env, timeout=900)
        if rc == 0:
            log("[部署] ComfyUI 初始化正常\n")
        else:
            log("[部署] 冒烟测试没通过（上面有具体报错）。大多数情况下直接启动仍可使用，"
                "如果启动失败请把日志发给作者\n")

        pm.after_deploy(self, "comfyui", reg_target, log, env)   # 整合包：按配方还原（不是整合包部署时什么都不做）
        _deploy_register_instance(self, reg_target, "comfyui", log)
        log("\n[部署] 全部完成！\n")
        self._emit("deploy", "done", target=reg_target, branch="comfyui")
    except api_deploy._DeployCancelled:
        log("\n[部署] 已取消\n")
        self._emit("deploy", "cancelled")
    except pe.PortableEnvError as e:
        log(f"\n[部署] 便携环境下载失败: {e}\n")
        self._emit("deploy", "error", title="便携环境下载失败", text=str(e))
    except Exception:
        detail = traceback.format_exc()
        log(f"\n[部署] 发生未预期的错误:\n{detail}\n")
        self._emit("deploy", "error", title="部署失败", text=detail[-1500:])
    finally:
        pm.finish(self)
        self._deploy_running = False
        self._deploy_proc = None
        self._emit("deploy", "state", running=False)


# torch 小版本 → 官方 torch 在 Linux 上锁定的 triton 小版本（PyPI 上 torch 的 requires_dist）。
# 2.9 之前是 triton 3.(m-4)，之后不再一一对应（2.10 / 2.11 都是 3.6，2.12 / 2.13 都是 3.7），
# 以前按公式算，torch 2.13 会去装不存在的 triton-windows 3.9。新 torch 出来后照官方依赖补一行。
_TORCH_TRITON = {6: 2, 7: 3, 8: 4, 9: 5, 10: 6, 11: 6, 12: 7, 13: 7, 14: 8, 15: 9, 16: 9}


def _triton_spec_for_torch(torch_ver):
    """
    torch 版本 → 对应的 triton-windows 版本范围（pip 规格），不认识的版本返回 None。
    triton-windows 跟着官方 triton 的版本号走，版本对不上 import 时会直接崩，所以必须钉住小版本。
    """
    m = re.match(r"(\d+)\.(\d+)", torch_ver or "")
    if not m or int(m.group(1)) != 2:
        return None
    minor = _TORCH_TRITON.get(int(m.group(2)))
    if minor is None:
        return None
    return f"triton-windows>=3.{minor},<3.{minor + 1}"


def _ensure_triton(self, py, cwd, log, env, cfg, pip_mirror_argsets=None):
    """
    给 N 卡的 Windows 环境装 triton-windows（SageAttention、SAM3、一些注意力加速节点要用，
    没有就报 No module named 'triton'）。已装 / A 卡 / 没 N 卡 / torch 太老都跳过；
    装失败只提醒，不算部署失败。
    """
    if os.name != "nt" or amd_rocm.is_rocm(cfg) or not _nvidia_gpu_names():
        return
    try:
        r = subprocess.run([py, "-c", "import torch; print(torch.__version__)\n"
                            "try:\n import triton; print('triton', triton.__version__)\n"
                            "except Exception: pass"],
                           capture_output=True, text=True, timeout=180, env=env, creationflags=_NO_WINDOW)
    except (OSError, subprocess.SubprocessError) as e:
        log(f"[部署] 检测 triton 失败，跳过（{e}）\n")
        return
    lines = (r.stdout or "").split()
    if r.returncode != 0 or not lines:
        log("[部署] 读不到 torch 版本，跳过安装 triton\n")
        return
    torch_ver = lines[0]
    if "triton" in lines:
        log(f"[部署] triton 已安装（{lines[lines.index('triton') + 1]}），跳过\n")
        return
    spec = _triton_spec_for_torch(torch_ver)
    if not spec:
        old = re.match(r"2\.(\d+)", torch_ver) and int(re.match(r"2\.(\d+)", torch_ver).group(1)) < min(_TORCH_TRITON)
        log(f"[部署] torch {torch_ver} {'太旧，没有' if old else '较新，启动器还没收录'}对应的 triton-windows，跳过"
            f"{'' if old else '（不影响正常使用；需要的话可以手动 pip install triton-windows 对应版本）'}\n")
        return
    log(f"\n[部署] 安装 triton（{spec}，配 torch {torch_ver}；SageAttention 等加速要用）...\n")
    for i, extra in enumerate(list(pip_mirror_argsets or []) + [[]]):
        if self._deploy_cancel.is_set():
            raise api_deploy._DeployCancelled()
        if i > 0:
            log("[部署] 上一个源没装上，换下一个源重试 ...\n")
        if self._deploy_run_cmd(py, ["-m", "pip", "install", spec] + extra,
                                cwd, log, env=env, timeout=1200) == 0:
            log("[部署] triton 安装完成\n")
            return
    log("[部署] triton 没装上（不影响正常使用，只有 SageAttention 等需要它的节点会报 "
        "No module named 'triton'），网络好转后重新点「开始部署」会再试\n")


def mm_official():
    try:
        import mirror_manager as mm
        return mm.PYTORCH_OFFICIAL_WHL
    except Exception:
        return "https://download.pytorch.org/whl"


def _looks_like_network_failure(tail_text):
    return bool(tail_text) and bool(api_deploy._NETWORK_FAIL_RE.search(tail_text))
