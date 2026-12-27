# -*- coding: utf-8 -*-
"""
环境部署：测速选源、便携环境、克隆仓库、装依赖、首次启动（Forge 系）。
"""
import os
import queue
import re
import shutil
import socket
import subprocess
import threading
import time
import traceback

import config_manager as cm
import portable_env as pe
import comfy_nodes
import version_manager as vm
import amd_rocm
import netspeed
import pack_manager as pm
import pip_history
from process_manager import _NO_WINDOW, _URL_RE, kill_process_tree

from launcher_api import deploy_comfy as api_deploy_comfy
from launcher_api import amd as api_amd
from launcher_api import plugins as api_plugins
from launcher_api.common import (
    APP_DIR, CLASSIC_REPO, H3_BRANCH, H3_REPO, NEO_BRANCH, _NEO_KEYS, NEO_REPO, PAN_FALLBACK_TEXT,
    RESUMABLE_ENTRIES, _split_deploy_key,
)


class _DeployCancelled(Exception):
    pass


def _log_deploy_exception(log, stage, exc):
    """日志回调本身出错时，原始错误仍要能在启动器日志里查到。"""
    from diagnose import redact
    detail = redact(str(exc)).replace("\n", " ")[:400]
    message = f"[部署] {stage}（{type(exc).__name__}）：{detail}\n"
    try:
        log(message)
    except Exception:
        print(message, end="", flush=True)


def _deploy_speedtest(self, plan, log, torch_tag=None, groups=("github", "pypi", "torch")):
    """
    部署开始前测一遍各下载源的速度，后面每一步都按实测速度选最快的源。
    所有源都很慢（按最快的源估算，光下载就要超过 1 小时）：
      1. 先提示开 / 关梯子（代理）后重新测速——开着梯子的国内镜像常常更慢，没开的 GitHub 直连常常不通；
      2. 重测还慢（或用户不想动梯子）：「预计部署时间过长，是否继续部署？（Y/N）」，
         选 Y 就照常慢慢部署，选 N 取消。不会直接报错拒绝。
    测速本身出错不影响部署（退回原来按地区选源）。
    """
    import source_speed as ss
    cancelled = self._deploy_cancel.is_set
    lg = lambda m: log(m + "\n")

    def measure():
        lg("[测速] 正在测各下载源的速度（十几秒），之后自动选最快的 ...")
        rank = ss.run(self._deploy_cfg, groups=groups, torch_tag=torch_tag, log=lg, cancelled=cancelled)
        if cancelled():
            raise _DeployCancelled()
        ss.store(self._deploy_cfg, rank)
        with self._cfg_lock:      # 部署完装插件等也按这次测速选源
            ss.store(self.cfg, rank)
            try:
                cm.save_config(self.cfg)
            except Exception:
                pass
        est = ss.estimate_seconds(rank, plan)
        lg(f"[测速] 按最快的源估算，下载约需 {ss.fmt_duration(est)}")
        return rank

    try:
        rank = measure()
    except _DeployCancelled:
        raise
    except Exception as e:
        lg(f"[测速] 测速出错，按原来的规则选源：{e}")
        return
    if not ss.is_slow(rank, plan):
        return

    def body(rank, tail):
        return "\n".join(ss.summary_lines(rank)) + \
            f"\n\n按现在的速度，光下载就要约 {ss.fmt_duration(ss.estimate_seconds(rank, plan))}。\n\n" + tail

    try:
        import urllib.request
        px = urllib.request.getproxies()      # 环境变量 + Windows 系统代理（启动器设置里的代理也写进了环境变量）
        proxy_on = bool(px.get("https") or px.get("http"))
    except Exception:
        proxy_on = False
    tip = ("检测到开着代理（梯子）：可以试试先关掉梯子（国内镜像走梯子常常更慢）"
           if proxy_on else "可以试试开启梯子（代理）；如果梯子开的是 TUN / 虚拟网卡模式，也可以关掉试试")
    lg("[测速] 所有下载源都很慢")
    choice = self._ask(
        "deploy", "所有下载源都很慢",
        body(rank, tip + "，切换好后点「重新测速」。\n"
                         "梯子开着或关着都试过了，就点「跳过」。"),
        [{"id": "retest", "label": "重新测速", "kind": "primary"},
         {"id": "skip", "label": "跳过", "kind": "normal"},
         {"id": "cancel", "label": "取消部署", "kind": "danger"}],
        cancel_event=self._deploy_cancel)
    if choice in (None, "cancel"):
        raise _DeployCancelled()
    if choice == "retest":
        try:
            rank = measure()
        except _DeployCancelled:
            raise
        except Exception as e:
            lg(f"[测速] 重新测速出错：{e}")
        if not ss.is_slow(rank, plan):
            lg("[测速] 重新测速后速度正常，继续部署")
            return
    choice = self._ask(
        "deploy", "预计部署时间过长",
        body(rank, "预计部署时间过长，是否继续部署？（Y/N）\n"
                   "选「是」会照常部署，只是要多等一会儿，中途断了会自动换源重试。"),
        [{"id": "yes", "label": "是（Y），继续部署", "kind": "primary"},
         {"id": "no", "label": "否（N），取消", "kind": "danger"}],
        cancel_event=self._deploy_cancel)
    if choice != "yes":
        raise _DeployCancelled()
    lg("[测速] 网速较慢，按用户选择继续部署（会慢一些，请耐心等待）")


def _api_deploy_env_detect(self):
    def _ver(cmd):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=10,
                               creationflags=_NO_WINDOW)
            return (r.stdout or r.stderr or "").strip()
        except Exception:
            return None

    git_path = shutil.which("git")
    py_path = shutil.which("python") or shutil.which("python3")
    # 系统里没装 Python/Git 不再是部署的门槛：检测不到就在部署时自动下载
    # 便携版补上（见 _deploy_flow 的 need_python/need_git 兜底），所以这里
    # 直接如实告知"将自动下载"，而不是叫用户自己去装
    git_text = (f"已检测到 ({_ver([git_path, '--version']) or git_path})" if git_path
                else "未检测到系统 Git——不影响，部署时会自动下载便携版 Git")
    py_text = (f"已检测到 ({_ver([py_path, '--version']) or py_path})" if py_path
               else "未检测到系统 Python——不影响，部署时会自动下载便携版 Python")
    return {
        "ok": True,
        "git": {"found": True, "text": git_text},
        "python": {"found": True, "text": py_text},
    }


def _api_deploy_check_dir(self, target):
    target = (target or "").strip()
    if not target:
        return {"ok": True, "status": "warn", "message": "请先选择目录"}
    webui_bat = os.path.join(target, "webui.bat")
    if cm.comfy_layout(target)[0]:
        return {"ok": True, "status": "ok",
                "message": "检测到该目录已经是一个 ComfyUI 安装，无需重新克隆，"
                           "可直接点击部署来补齐依赖（请把上面的分支选成 ComfyUI）"}
    if os.path.isdir(target) and os.path.exists(webui_bat):
        return {"ok": True, "status": "ok",
                "message": "检测到该目录已经是一个 WebUI 安装（存在 webui.bat），无需重新克隆，"
                           "可直接点击部署来补齐/更新虚拟环境依赖"}
    if os.path.isdir(target) and os.listdir(target):
        entries = set(os.listdir(target))
        if entries <= RESUMABLE_ENTRIES:
            return {"ok": True, "status": "warn",
                    "message": "检测到上一次部署的残留（" + "、".join(sorted(entries))
                               + "），可以直接点击部署继续，已完成的部分会被跳过"}
        return {"ok": True, "status": "bad",
                "message": "该目录已存在且不为空，但未检测到 webui.bat——请换一个空目录"}
    return {"ok": True, "status": "ok", "message": "目录为空或不存在，可以直接克隆到这里"}


def _nvidia_precheck_issues(branch, issues, cfg=None):
    """
    部署预检里和 N 卡型号有关的提醒（下载几个 GB 之前说清楚）：
      · 显卡太老，现在的 torch 都不支持 → 提醒；「驱动太旧」那条去掉（这类卡没有新驱动可升）
      · RTX 50 系选了 Forge Classic → Classic 写死的 torch 2.3.1+cu121 没有 50 系的内核
      · 老架构卡 → 说明会自动装 cu126 版；驱动已经带得动 CUDA 12 的话去掉「驱动太旧」那条（那是 cu130 的要求）
    cfg：部署配置，多显卡时只按它指定的那张卡（gpu_device_id）判断。
    """
    try:
        import cuda_compat as cc
        with cc.device_scope((cfg or {}).get("gpu_device_id")):
            return _nvidia_precheck_issues_scoped(branch, issues, cc)
    except Exception:
        return issues


def _nvidia_precheck_issues_scoped(branch, issues, cc):
    gpu = "、".join(cc.gpu_names()) or "NVIDIA 显卡"
    if cc.is_unsupported_gpu():
        issues = [i for i in issues if i.get("id") != "old_driver"]
        issues.append({"level": "warn", "id": "gpu_unsupported",
                       "text": cc.UNSUPPORTED_GPU_TEXT.format(gpu=gpu)})
    elif cc.is_blackwell_gpu():
        if branch == "classic":
            issues.append({
                "level": "warn", "id": "classic_rtx50",
                "text": f"这张显卡（{gpu}）是 RTX 50 系，而 Forge Classic 固定用 torch 2.3.1（CUDA 12.1），"
                        "里面没有 50 系能用的内核：能装上、能打开界面，但一出图就报 no kernel image。\n\n"
                        "50 系请在上面的程序里选 Forge Neo 或 ComfyUI。"})
    elif cc.is_legacy_gpu():
        driver = cc.driver_cuda_version()
        if driver and driver[0] >= 12:
            issues = [i for i in issues if i.get("id") != "old_driver"]
        if branch != "classic":
            issues.append({
                "level": "warn", "id": "gpu_legacy",
                "text": f"这张显卡（{gpu}）架构比较老，新版 CUDA 的 torch 已经不支持它。不用担心——"
                        f"部署时会自动改装老卡专用的 {cc.LEGACY_TAG} 版 torch，不需要自己处理。"})
    return issues


def _api_deploy_precheck(self, target, branch, use_portable, gpu_backend=None, amd_gfx=None):
    branch, _variant = _split_deploy_key(branch)
    target = (target or "").strip()
    issues = []
    if not target:
        return {"ok": False, "issues": [{"level": "error", "text": "请先选择安装目录"}]}

    webui_bat = os.path.join(target, "webui.bat")
    if branch == "comfyui":
        already_installed = bool(cm.comfy_layout(target)[0])
    else:
        already_installed = os.path.isdir(target) and os.path.exists(webui_bat)

    if not already_installed and os.path.isdir(target):
        entries = set(os.listdir(target))
        if entries and not entries <= RESUMABLE_ENTRIES:
            # 按所选分支说 ComfyUI / WebUI，免得选 ComfyUI 的用户被 "WebUI" 绕晕
            kind_name = "ComfyUI" if branch == "comfyui" else "WebUI"
            issues.append({
                "level": "error",
                "text": f"该目录已存在内容但不是有效的 {kind_name} 安装，请换一个空目录。\n\n目录里有："
                        + "、".join(sorted(entries)[:8]) + ("……" if len(entries) > 8 else ""),
            })

    comfy = branch == "comfyui"
    try:
        target.encode("ascii")
    except UnicodeEncodeError:
        issues.append({
            "level": "warn", "id": "non_ascii",
            "text": f"安装目录：\n{target}\n\n包含中文（或其他非英文字符）。启动器本身没问题，"
                    f"但 {'ComfyUI 依赖的 torch / 部分插件' if comfy else 'Forge 依赖的 torch / gradio / 部分扩展'}在中文路径下有各自的历史 bug，"
                    "出问题时很难排查——这也是秋叶整合包一直要求纯英文路径的原因。\n\n"
                    f"强烈建议换成纯英文路径（例如 {'C:' + chr(92) + ('ComfyUI' if comfy else 'forge')}）。",
        })

    bad_chars = set("()&^%!") & set(target)
    if bad_chars and not comfy:        # ComfyUI 直接用 python 启动，不经过这类批处理
        issues.append({
            "level": "warn", "id": "bad_chars",
            "text": f"安装目录：\n{target}\n\n包含字符 {' '.join(sorted(bad_chars))}——"
                    "Windows 批处理脚本（cmd.exe 的 if/for 代码块）对这几个字符很敏感，"
                    "Forge 自带的 webui.bat 内部用到这类结构时可能报「此时不应有 X。」这种"
                    "看似莫名其妙的错误（常见诱因：文件夹名带 \"(1)\"，往往是浏览器重复下载"
                    "同名文件自动生成的）。\n\n这不是启动器的 bug，是 cmd.exe 本身的限制，"
                    "无法从这里修复。建议换成不含这些字符的路径。",
        })

    # 系统没装 Python/Git 不再拦截部署：部署流程会自动下载便携版补上
    # （_deploy_flow 里的 need_python/need_git 兜底），这里只作提醒
    missing = []
    if not ((self.cfg.get("custom_git_path") or "").strip() or shutil.which("git")):
        missing.append("Git")
    if not (shutil.which("python") or shutil.which("python3")):
        missing.append("Python")
    if missing:
        issues.append({
            "level": "warn", "id": "auto_portable_env",
            "text": f"没有检测到系统 {' 和 '.join(missing)}。不用担心——部署时会自动"
                    "下载便携版补上（约 100~150MB，只装进安装目录，不影响系统）。",
        })

    # 硬件/磁盘/杀软等环境预检（几秒就能查完，放到下载几个 GB 之前）
    try:
        import deploy_preflight as pf
        issues.extend(pf.precheck_issues(target, "ComfyUI" if comfy else "Forge"))
    except Exception as e:
        _log_deploy_exception(lambda t: self._emit("deploy", "log", text=t), "环境预检未完成", e)
    if gpu_backend == "rocm":
        # A 卡：N 卡驱动相关的提醒不适用，换成 A 卡自己的检查
        issues = [i for i in issues if i.get("id") not in ("no_nvidia", "old_driver")]
        issues.extend(api_amd._amd_precheck_issues(branch, amd_gfx))
    elif any(i.get("id") == "no_nvidia" for i in issues):
        amd = amd_rocm.detect_amd_gpus()
        if amd:
            for i in issues:
                if i.get("id") == "no_nvidia":
                    i["text"] = (f"检测到的是 AMD 显卡（{amd[0]['name']}），但上面「显卡」选的是 NVIDIA。"
                                 "按 N 卡部署只能用 CPU 出图，非常慢——建议把「显卡」改成 AMD 再部署。")
    if gpu_backend != "rocm":
        issues = _nvidia_precheck_issues(branch, issues, api_deploy_comfy._deploy_cfg_for(self, target, branch))

    has_error = any(i["level"] == "error" for i in issues)
    return {"ok": not has_error, "issues": issues, "already_installed": already_installed}


def _api_deploy_start(self, target, branch, use_portable, comfy_nodes_sel=None,
                      gpu_backend=None, amd_gfx=None):
    branch, variant = _split_deploy_key(branch)
    # 检查和置位必须原子，否则双击会并发跑两个部署线程
    with self._deploy_lock:
        if self._deploy_running:
            return {"ok": False, "error": "已有部署任务在进行中"}
        target = (target or "").strip()
        if not target:
            return {"ok": False, "error": "请先选择安装目录"}
        try:
            os.makedirs(target, exist_ok=True)
        except OSError as e:
            return {"ok": False, "error": f"无法创建目录：\n{target}\n\n{e}\n\n"
                                          "常见原因：盘符不存在、路径不合法、或没有写入权限。"}

        # 部署用一份独立配置：装到别的目录（= 新实例）时不能沿用当前实例的
        # Python/Git 路径和启动参数，也不能提前改掉当前实例的分支
        self._deploy_cfg = api_deploy_comfy._deploy_cfg_for(self, target, branch)
        if gpu_backend is not None:
            # 部署页选的显卡类型优先（为空 = N 卡）
            self._deploy_cfg["gpu_backend"] = "rocm" if gpu_backend == "rocm" else ""
            self._deploy_cfg["amd_gfx"] = (amd_gfx or "") if gpu_backend == "rocm" else ""
        if self._deploy_cfg.get("gpu_backend") == "rocm" and \
                self._deploy_cfg.get("amd_gfx") not in amd_rocm.GFX_IDS:
            return {"ok": False, "error": "请先在「显卡」里选择 A 卡的型号（gfx 架构）"}
        if branch == "comfyui" and isinstance(comfy_nodes_sel, list):
            # 记住这次的勾选，下次部署默认还是它
            self.cfg["deploy_comfy_nodes"] = [i for i in comfy_nodes_sel if comfy_nodes.find(i)]
            self._deploy_cfg["deploy_comfy_nodes"] = self.cfg["deploy_comfy_nodes"]
            try:
                cm.save_config(self.cfg)
            except Exception:
                pass

        self._deploy_cancel.clear()
        self._deploy_running = True
        self._deploy_info = {"action": "deploy", "label": cm.kind_label(branch, variant), "target": target}
    self._emit("deploy", "state", running=True, **self._deploy_info)
    try:
        self._spawn(lambda: self._deploy_flow(target, branch, use_portable, variant), name="deploy")
    except Exception:
        # 线程没能起来就回滚状态，否则 _deploy_running 永远卡在 True，
        # 之后每次都只提示"已有部署任务在进行中"
        self._deploy_running = False
        self._emit("deploy", "state", running=False)
        return {"ok": False, "error": "无法启动部署线程：\n" + traceback.format_exc()[-500:]}
    return {"ok": True}


def _api_deploy_status(self):
    """界面刷新 / 重开后恢复「正在部署」的显示"""
    return dict(self._deploy_info, running=True) if self._deploy_running else {"running": False}


def _api_deploy_cancel(self):
    self._deploy_cancel.set()
    if self._deploy_proc and self._deploy_proc.poll() is None:
        kill_process_tree(self._deploy_proc.pid)
    # 部署线程可能正阻塞在 _ask() 里等用户点弹窗，这里把它唤醒，
    # 否则取消后部署线程永久挂死、_deploy_running 永远 True
    for a in list(self._asks.values()):
        a["event"].set()
    return {"ok": True}


def _deploy_flow(self, target, branch, use_portable, variant=None):
    if branch == "comfyui":
        return api_deploy_comfy._deploy_flow_comfy(self, target, use_portable)
    log = lambda t: self._emit("deploy", "log", text=t)
    progress = lambda d, t: self._emit("deploy", "progress", downloaded=d, total=t)
    try:
        # 环境预警：杀软拦截和时钟错乱是部署失败的两大隐形杀手，先告诉用户
        try:
            import deploy_preflight as pf
            avs = pf.detect_antivirus()
            if avs:
                log(f"[环境] 检测到安全软件运行中（{'、'.join(avs)}），"
                    "如遇拦截/查杀弹窗请选择「允许」或「信任」\n")
            skew = pf.clock_skew_seconds()
            if skew and skew > 300:
                log(f"[环境] 警告：系统时钟偏差约 {int(skew / 60)} 分钟，"
                    "所有 HTTPS 证书校验都会失败——请先到系统设置里校准时间\n")
        except Exception as e:
            _log_deploy_exception(log, "安全软件和时钟检查未完成", e)

        # 子进程环境：消毒（剥掉 PYTHON*/PIP_*/GIT_* 等污染变量）+ 启动器
        # 覆盖变量 + git 交互隔离。部署专用：TEMP/缓存重定向到目标盘，
        # 防 C 盘 TEMP 爆满（pip 装 torch 的临时文件好几个 GB）
        def make_env():
            e = cm.build_subprocess_env(self._deploy_cfg, target)
            try:
                tmp_dir = os.path.join(target, ".launcher_tmp")
                os.makedirs(tmp_dir, exist_ok=True)
                e["TEMP"] = tmp_dir
                e["TMP"] = tmp_dir
                # pip 缓存放在启动器自己的目录里，所有实例共用：部署第二个实例几乎不用重新下载
                e["PIP_CACHE_DIR"] = api_deploy_comfy.SHARED_CACHE_PIP
            except OSError:
                pass
            return e
        _drop_broken_bundled_git(target, log)
        # 先测速，后面每一步都按实测速度选源（A 卡的 torch 不走这几个源，不测 torch）
        _deploy_speedtest(self, "forge", log,
                          groups=("github", "pypi") if self._deploy_cfg.get("gpu_backend") == "rocm"
                          else ("github", "pypi", "torch"))
        deploy_env = make_env()

        bundled_python = os.path.join(target, "python", "python.exe")
        bundled_git = os.path.join(target, "git", "cmd", "git.exe")
        # 便携版下载的触发条件：用户勾选了便携环境，或者系统里根本检测不到。
        # 后者是自动兜底——没装 Python/Git 的电脑不该被一句"请先安装"拦在门外
        custom_git = (self._deploy_cfg.get("custom_git_path") or "").strip().strip('"')
        has_sys_git = bool(shutil.which("git")) or bool(custom_git and os.path.exists(custom_git))
        has_sys_python = bool(shutil.which("python") or shutil.which("python3"))
        need_python = not os.path.exists(bundled_python) and (use_portable or not has_sys_python)
        need_git = not os.path.exists(bundled_git) and (use_portable or not has_sys_git)

        # ---- 1. 便携版 Python / Git ----
        if need_python or need_git:
            if not use_portable:
                log("[部署] 系统未检测到 Python/Git，自动改为下载便携版补齐\n")
            log(f"[部署] 准备下载便携环境 (Python: {'需要' if need_python else '已存在，跳过'}, "
                f"Git: {'需要' if need_git else '已存在，跳过'})\n")
            self._deploy_portable_env(target, branch, need_python, need_git, log, progress)
            log("[部署] 便携环境准备完成\n\n")
            progress(0, 0)
            deploy_env = make_env()   # 环境变了（新装的便携版，或自动改用的系统 Python / Git）：重建

        if self._deploy_cancel.is_set():
            raise _DeployCancelled()

        # ---- 2. git 拉源码（init -> config -> fetch -> checkout，幂等可续跑）----
        webui_bat = os.path.join(target, "webui.bat")
        already_installed = os.path.isdir(target) and os.path.exists(webui_bat)
        # git 选取顺序与启动/预检/插件安装保持一致：自定义路径 > 便携版 > 系统 PATH。
        # 整合包自带的便携 git 可能是坏的（杀软误删等），用户在设置里手动指了
        # git 的话必须处处优先，否则部署这步又会去用坏的那个。
        custom_git = (self._deploy_cfg.get("custom_git_path") or "").strip().strip('"')
        if custom_git and os.path.exists(custom_git):
            git_exe = custom_git
        else:
            git_exe = bundled_git if os.path.exists(bundled_git) else "git"
        if os.path.exists(bundled_git):
            # 便携 Git 必做：关掉 Schannel 吊销检查，否则 CRL 查询不可达的
            # 网络里 fetch 必然 128（CRYPT_E_NO_REVOCATION_CHECK）。幂等。
            pe.tune_bundled_git(os.path.join(target, "git"), log_cb=log)

        if not already_installed:
            if variant == "h3":
                repo, ref = H3_REPO, H3_BRANCH
            else:
                repo, ref = (NEO_REPO, NEO_BRANCH) if branch in _NEO_KEYS else (CLASSIC_REPO, "main")
            # 候选地址：判定需要加速时把所有代理都排进来（逐个重试），
            # 原站永远兜底。踩过的坑：以前只用 proxy[0]，那个代理一挂
            # 部署就直接失败，用户只能干等或手动换。
            repo_candidates = [repo]
            try:
                import mirror_manager as mm
                repo_candidates = mm.github_candidates(repo, self._deploy_cfg, log)   # 有测速结果按实测速度排
                if repo_candidates[0] != repo:
                    log(f"[网络] 使用 GitHub 加速（{len(repo_candidates)} 个候选地址，失败自动切换）\n")
            except Exception as e:
                _log_deploy_exception(log, "WebUI 源码镜像选择失败，继续使用已有地址", e)
            parent = os.path.dirname(os.path.abspath(target)) or "."
            base_steps = [
                (git_exe, ["init", target], parent),
                (git_exe, ["-C", target, "config", "remote.origin.fetch",
                           "+refs/heads/*:refs/remotes/origin/*"], parent),
            ]
            for program, args, cwd in base_steps:
                if self._deploy_cancel.is_set():
                    raise _DeployCancelled()
                rc = self._deploy_run_cmd(program, args, cwd, log, env=deploy_env)
                if rc != 0:
                    log(f"\n[部署] 上一步骤返回非零退出码 ({rc})，请检查日志确认是否有报错，"
                        "确认无误后可以重新点击「开始部署」继续（已完成的步骤会被跳过）\n")
                    return

            # fetch 是唯一的网络步骤：每个候选地址各试一次
            fetched = False
            for u in repo_candidates:
                if self._deploy_cancel.is_set():
                    raise _DeployCancelled()
                rc = self._deploy_run_cmd(
                    git_exe, ["-C", target, "config", "remote.origin.url", u],
                    parent, log, env=deploy_env)
                if rc != 0:
                    log(f"\n[部署] 设置远程地址失败（退出码 {rc}），请检查日志\n")
                    return
                rc = self._deploy_run_cmd(
                    git_exe, ["-C", target, "-c", "http.lowSpeedLimit=1000",
                              "-c", "http.lowSpeedTime=120", "fetch", "origin", ref],
                    parent, log, env=deploy_env, timeout=1800)
                if rc == 0:
                    fetched = True
                    break
                log(f"\n[部署] 从该地址拉取失败（退出码 {rc}），换下一个地址重试 ...\n")
            if not fetched:
                log("\n[部署] 所有候选地址都拉取失败，请检查网络/代理设置后重新点击「开始部署」\n")
                self._emit("deploy", "error", title="源码下载失败",
                           text="从 GitHub 及所有加速代理拉取 Forge 源码都失败了。"
                                "请检查网络/代理后重新点击「开始部署」。\n\n" + PAN_FALLBACK_TEXT)
                return

            if self._deploy_cancel.is_set():
                raise _DeployCancelled()
            rc = self._deploy_run_cmd(
                git_exe, ["-C", target, "checkout", "-f", "-B", ref, f"origin/{ref}"],
                parent, log, env=deploy_env)
            if rc != 0:
                log(f"\n[部署] 检出代码失败（退出码 {rc}），请检查日志\n")
                return
        else:
            log("[部署] 检测到已有安装，跳过 git clone 步骤\n")
            if branch in _NEO_KEYS:
                variant = _deploy_reconcile_variant(self, target, variant, git_exe, deploy_env, log)

        if self._deploy_cancel.is_set():
            raise _DeployCancelled()

        # ---- 3. venv 版本检测（不一致时问用户）----
        required = pe.PYTHON_VERSION_BY_BRANCH.get(branch, "3.10")
        venv_dir = os.path.join(target, "venv")
        # 先修 pyvenv.cfg 的过期 home 路径（目录被移动/改名后 venv 启动桩会
        # 失效），再判断 venv 是否残缺——顺序反了会把完好的 venv 误删
        resolved_python = (self._deploy_cfg.get("custom_python_path") or "").strip()
        if not resolved_python:
            resolved_python = cm.detect_bundled_python(target) or ""
        if resolved_python:
            try:
                cm.sync_venv_pyvenv_cfg(target, resolved_python, lambda m: log(m + "\n"))
            except OSError as e:
                log(f"[部署] 检查 venv pyvenv.cfg 时出错（不影响继续部署）: {e}\n")
        # 确认损坏的 venv（缺 python.exe/pip）没有保留价值，先清掉再做版本判断；
        # 检测超时/失败的不算确认损坏，不删
        if cm.venv_is_definitely_broken(venv_dir):
            log(f"[部署] 检测到残缺的 venv（缺 python.exe 或 pip），删除后按需重建: {venv_dir}\n")
            shutil.rmtree(venv_dir, ignore_errors=True)
        mismatch, detail = pe.check_venv_version_mismatch(venv_dir, required)
        if mismatch:
            log(f"[部署] {detail}\n")
            choice = self._ask(
                "deploy", "检测到 venv 版本不一致",
                detail + "\n\n要现在删除这个 venv 让它用正确的 Python 重建吗？"
                         "（会重新下载安装依赖，比较花时间；选「继续使用」大概率还会遇到版本相关的报错）",
                [
                    {"id": "delete", "label": "删除并重建（推荐）", "kind": "primary"},
                    {"id": "keep", "label": "继续使用现有 venv", "kind": "normal"},
                    {"id": "cancel", "label": "取消部署", "kind": "danger"},
                ],
                cancel_event=self._deploy_cancel)
            if choice == "delete":
                log(f"[部署] 正在删除 {venv_dir} ...\n")
                shutil.rmtree(venv_dir, ignore_errors=True)
                log("[部署] 已删除，稍后会用正确的 Python 重新创建\n")
            elif choice == "keep":
                log("[部署] 用户选择继续使用现有 venv（可能仍会遇到版本相关问题）\n")
            else:
                raise _DeployCancelled()
        else:
            log(f"[部署] venv 检测: {detail}\n")

        if self._deploy_cancel.is_set():
            raise _DeployCancelled()

        # ---- 3.5 torch 预下载（断点续传 + 多源轮换，绕开 pip 下载器）----
        # pip 下 2GB+ 的 wheel 没有断点续传，下到 90% 断线就整个重来；
        # 启动器先自己把 wheel 拉下来（Range 续传 + sha256 校验 + 多个镜像
        # 按顺序试），本地装好后 Forge 检测到 torch 已存在就会跳过自己安装。
        # 任何失败都不阻断——Forge 的自装路径（已注入 TORCH_INDEX_URL）兜底。
        rocm = amd_rocm.is_rocm(self._deploy_cfg)
        if rocm:
            # A 卡不预下载 CUDA 版 torch：由 Forge 首次运行时按 TORCH_COMMAND 装 ROCm 版
            # （见 config_manager.build_launch_env_overrides）。已有环境里装的是 N 卡
            # torch 的话 Forge 不会自己换，先卸掉
            log(f"[部署] 显卡：AMD {amd_rocm.gfx_label(self._deploy_cfg.get('amd_gfx'))}，"
                "使用 ROCm 版 torch\n")
            # 启动器先自己装好（大包断点续传），装好后 Forge 见到 torch 已在就跳过；
            # 没装成也不要紧，Forge 首次运行会按 TORCH_COMMAND 再装一次
            py = api_amd._forge_env_python(self._deploy_cfg, target) or api_amd._make_forge_venv(self, target, log, make_env())
            if py:
                if not api_amd._install_rocm_torch(self, py, self._deploy_cfg.get("amd_gfx"), target, log, make_env()):
                    log("[部署] 启动器预装 ROCm 版 torch 没成功，交给 Forge 首次运行时再装一次\n")
            else:
                log("[部署] 将由 Forge 首次运行时安装 ROCm 版 torch\n")
        else:
            try:
                import torch_bootstrap
                torch_bootstrap.ensure_torch(target, self._deploy_cfg, log, progress,
                                             self._deploy_cancel)
            except _DeployCancelled:
                raise
            except Exception as e:
                log(f"[部署] torch 预下载异常（不影响继续，Forge 会自行安装）: {e}\n")

        if self._deploy_cancel.is_set():
            raise _DeployCancelled()

        # ---- 4. 运行一次 webui.bat，让 Forge 自己建 venv 装依赖 ----
        notes = []
        env_overrides = cm.build_launch_env_overrides(self._deploy_cfg, target, notes)
        log("\n[部署] 首次运行 webui.bat（自动安装依赖，可能需要较长时间）\n")
        for n in notes:
            log(n.replace("[启动器]", "[部署]") + "\n")
        log(f"[部署] COMMANDLINE_ARGS = {env_overrides.get('COMMANDLINE_ARGS', '')}\n")
        for k, v in env_overrides.items():
            if k != "COMMANDLINE_ARGS":
                log(f"[部署] {k} = {v}\n")
        log("\n")

        # 注意：环境在 clone 完之后重新构造——torch 索引镜像要从克隆下来的
        # launch_utils.py 里提取 cuda tag，流程开头构造时源码还不存在
        env = make_env()
        # 注意：webui.bat 装完依赖会真的把 WebUI 服务起起来，然后一直占着
        # 进程不退出。部署的目标是把环境装到「能启动」，所以流式读输出、
        # 出现监听地址就判定成功并停掉这个临时进程继续收尾——否则部署会
        # 永远卡在这里（之前唯一的出路是点「取消」，而取消又被当成失败
        # 处理，配置写回/hashlib 补丁全部跳过）。
        ready, tail = self._deploy_run_webui_until_ready(target, log, env)
        if not ready and not self._deploy_cancel.is_set():
            # 失败分类：只有特征符合网络问题才换源重试（镜像→官方），
            # 其他错误（版本冲突/磁盘满/权限）换源纯属浪费时间
            if api_deploy_comfy._looks_like_network_failure(tail) and env.get("TORCH_INDEX_URL"):
                log("\n[部署] 失败特征疑似网络问题，自动改用官方源重试一次 ...\n")
                env2 = dict(env)
                env2.pop("TORCH_INDEX_URL", None)  # 回到 Forge 默认官方源
                ready, tail = self._deploy_run_webui_until_ready(target, log, env2)
        if not ready:
            if self._deploy_cancel.is_set():
                raise _DeployCancelled()
            log("\n[部署] 依赖安装或启动失败（上面的日志应有具体报错），"
                "排查修复后可以重新点击「开始部署」继续（已完成的步骤会被跳过）\n")
            if rocm:
                log("[部署] A 卡提示：如果是 ROCm 版 torch 没装上或认不到显卡，可以点「显卡」里的"
                    "「把安装目录的环境切换成所选显卡」重装（正式源失败会自动换 nightly 源），装好后再点「开始部署」\n")
            self._emit("deploy", "error", title="部署失败",
                       text="依赖安装或启动失败（部署日志里应有具体报错）。"
                            "排查修复后重新点击「开始部署」即可继续，已完成的步骤会自动跳过。\n\n"
                            + PAN_FALLBACK_TEXT)
            return
        log("\n[部署] WebUI 已能正常启动（验证用临时进程已停止），继续收尾 ...\n")
        if rocm:
            py = api_amd._forge_env_python(self._deploy_cfg, target)
            if py:
                info = amd_rocm.probe_torch(py, env=make_env())
                if info.get("backend") == "rocm":
                    log(f"[部署] torch {info.get('version')}（ROCm）识别到显卡：{info.get('name') or '未知'}\n")
                else:
                    log(f"[部署] 注意：环境里的 torch 不是 ROCm 版（{info.get('version') or info.get('error')}），"
                        "可以在本页点「切换显卡环境」重装\n")
        else:
            py = api_amd._forge_env_python(self._deploy_cfg, target)
            if py:
                api_deploy_comfy._ensure_triton(self, py, target, log, make_env(), self._deploy_cfg,
                               api_plugins._pip_mirror_argsets(self._deploy_cfg, lambda m: log(m + "\n")))

        # ---- 5. hashlib 兼容补丁（保险步骤，新版 Python 下补丁自动不生效）----
        # 有 venv 写 venv 里；走 VENV_DIR=-（没用 venv）时写进便携 Python 本体
        patch_target = venv_dir if os.path.isdir(venv_dir) else os.path.join(target, "python")
        pe.write_hashlib_patch(patch_target, log_cb=lambda m: log(m + "\n"))
        # 补丁属于"收尾改动"，写完后必须复测——上面验证通过的是打补丁前的状态
        try:
            smoke_py = (os.path.join(venv_dir, "Scripts", "python.exe")
                        if os.path.isdir(venv_dir)
                        else os.path.join(target, "python", "python.exe"))
            if os.path.exists(smoke_py):
                r = subprocess.run(
                    [smoke_py, "-c",
                     "import hashlib; assert hasattr(hashlib, 'file_digest')"],
                    capture_output=True, timeout=60, creationflags=_NO_WINDOW)
                if r.returncode == 0:
                    log("[部署] hashlib 补丁验证通过\n")
                else:
                    log("[部署] 警告：hashlib 补丁未生效，如果启动报 "
                        "hashlib has no attribute file_digest，"
                        "请点本页的「写入 hashlib 兼容补丁」重试\n")
        except Exception as e:
            log(f"[部署] hashlib 补丁验证异常（不影响结果）: {e}\n")

        # ---- 6. 整合包：按配方还原版本 / 插件 / pip 包 / 底模（不是按整合包部署时什么都不做）----
        pm.after_deploy(self, "neo2h3" if variant == "h3" else branch, target, log, make_env())

        # ---- 7. 收尾：路径/分支写回配置，通知前端刷新 ----
        api_deploy_comfy._deploy_register_instance(self, target, branch, log, variant)
        log("\n[部署] 全部完成！\n")
        self._emit("deploy", "done", target=target, branch=branch)
    except _DeployCancelled:
        log("\n[部署] 已取消\n")
        self._emit("deploy", "cancelled")
    except pe.PortableEnvError as e:
        log(f"\n[部署] 便携环境下载失败: {e}\n")
        self._emit("deploy", "error", title="便携环境下载失败",
                   text=str(e) + "\n\n" + PAN_FALLBACK_TEXT)
    except Exception:
        detail = traceback.format_exc()
        log(f"\n[部署] 发生未预期的错误:\n{detail}\n")
        self._emit("deploy", "error", title="部署失败",
                   text=detail[-1500:] + "\n\n" + PAN_FALLBACK_TEXT)
    finally:
        pm.finish(self)
        self._deploy_running = False
        self._deploy_proc = None
        self._emit("deploy", "state", running=False)


def _deploy_portable_env(self, target, branch, need_python, need_git, log, progress):
    # 下载的便携 Python / Git 安装包缓存在启动器目录，所有实例共用；
    # 已有且校验通过就直接用，部署第二个实例不用再下载一遍
    tmp = api_deploy_comfy.SHARED_CACHE_PORTABLE
    os.makedirs(tmp, exist_ok=True)
    self._deploy_fallback_paths = {}
    if need_python:
        _deploy_portable_python(self, target, branch, tmp, log, progress)
    if self._deploy_cancel.is_set():
        raise _DeployCancelled()
    if need_git:
        _deploy_portable_git(self, target, tmp, log, progress)


def _portable_fetch(self, item, tmp, log, progress):
    """取一个安装包（item：name / url / sha256）：缓存里有就复用，下载完校验 sha256。返回本地路径。"""
    log(f"[便携环境] 下载 {item['name']} ...\n")
    archive_path = os.path.join(tmp, item["name"])
    if not api_deploy_comfy._cached_archive_ok(archive_path, item["sha256"], log):
        try:
            pe.download_file(item["url"], archive_path,
                             progress_cb=progress,
                             cancel_flag=self._deploy_cancel.is_set,
                             cfg=self._deploy_cfg, log_cb=lambda m: log(m + "\n"))
        except pe.PortableEnvError:
            if self._deploy_cancel.is_set():
                raise _DeployCancelled()
            raise
    pe.verify_downloaded_file(archive_path, item["sha256"], what=item["name"])
    return archive_path


def _deploy_portable_python(self, target, branch, tmp, log, progress):
    """
    准备部署用的 Python，一条路走不通就自动换下一条，全部走不通才报错：
    最新版 → 内置的固定版本 → 复制启动器自己的 Python → 电脑上版本相同的 Python。
    """
    prefix = pe.PYTHON_VERSION_BY_BRANCH.get(branch, "3.10")
    net_log = lambda m: log(m + "\n")
    candidates = []
    log(f"[便携环境] 查询 python-build-standalone 最新版本 (目标 Python {prefix}.x) ...\n")
    try:
        tag = pe.get_latest_pbs_tag(cfg=self._deploy_cfg, log_cb=net_log)
        # 防篡改：先取 release 官方清单 SHA256SUMS 作为哈希基准，
        # 下载完必须校验通过才会解压/执行（加速代理是第三方中间人）。
        log("[便携环境] 获取官方校验清单 SHA256SUMS ...\n")
        sha_map = pe.fetch_pbs_sha256sums(tag, cfg=self._deploy_cfg, log_cb=net_log)
        # 文件名清单就在 SHA256SUMS 里，直接挑资产并拼下载直链，不调
        # api.github.com 列资产（未认证限额 60 次/小时/IP，共享出口 IP
        # 极易超限；releases/download 直链不吃这个限额）
        asset = pe.pick_python_asset_from_sums(sha_map, prefix, tag)
        if asset and sha_map.get(asset["name"]):
            candidates.append({"name": asset["name"], "url": asset["url"], "sha256": sha_map[asset["name"]]})
        else:
            log(f"[便携环境] 最新版里已经没有 Python {prefix}（官方不再更新这个版本），改用固定版本\n")
    except pe.PortableEnvError as e:
        log(f"[便携环境] 查不到最新版本（{e}），改用固定版本\n")
    pinned = pe.pinned_python_asset(prefix)
    if pinned and not any(c["name"] == pinned["name"] for c in candidates):
        candidates.append(pinned)

    can_copy = pe.launcher_python_matches(APP_DIR, prefix)
    failures = []
    for item in candidates:
        if failures and can_copy:
            break      # 启动器自己就有版本对得上的 Python，不用在下载上继续耗时间
        if self._deploy_cancel.is_set():
            raise _DeployCancelled()
        try:
            archive_path = _portable_fetch(self, item, tmp, log, progress)
            log("[便携环境] 校验通过，开始解压\n")
            shutil.rmtree(os.path.join(target, "python"), ignore_errors=True)
            python_exe = pe.extract_python_tar(archive_path, target, log_cb=net_log)
            log(f"[便携环境] Python 部署完成: {python_exe}\n")
            return
        except _DeployCancelled:
            raise
        except Exception as e:
            failures.append(f"{item['name']}：{e}")
            log(f"[便携环境] {item['name']} 没有成功：{e}\n")
    if self._deploy_cancel.is_set():
        raise _DeployCancelled()

    if can_copy:
        try:
            python_exe = pe.copy_launcher_python(APP_DIR, target, log_cb=net_log)
            log(f"[便携环境] 下载没有成功，已改用启动器自带的 Python：{python_exe}\n")
            return
        except Exception as e:
            failures.append(f"复制启动器自带的 Python：{e}")
    sys_py = pe.find_system_python(prefix)
    if sys_py:
        log(f"[便携环境] 下载没有成功，改用电脑上已安装的 Python {prefix}：{sys_py}\n")
        self._deploy_cfg["custom_python_path"] = sys_py
        self._deploy_fallback_paths["custom_python_path"] = sys_py
        return
    raise pe.PortableEnvError(
        f"Python {prefix} 没有准备好，能自动尝试的办法都试过了：\n  " +
        "\n  ".join(failures or ["没有可用的下载地址"]) +
        "\n\n多半是网络不通。开着代理 / 加速器重新点「开始部署」即可，已下载的部分会接着用。")


def _deploy_portable_git(self, target, tmp, log, progress):
    """
    准备部署用的 Git，一条路走不通就自动换下一条，全部走不通才报错：
    最近 3 个版本的 PortableGit → MinGit（查不到版本信息时用内置的固定版本）→ 电脑上已装的 Git。

    解压后必须真的能跑（git --version）才算成功。Git for Windows 新版偶尔在部分
    电脑上跑不起来（2.56 刚把主程序从 mingw64 挪到 ucrt64；新发布的程序装机量低，
    也更容易被杀软按"信誉"拦截），表现为 cmd\\git.exe 报 "error launching git: ????"。
    电脑上已经有能用的 Git 时，便携版失败一次就直接用它，不在下载上继续耗时间。
    """
    net_log = lambda m: log(m + "\n")
    git_root = os.path.join(target, "git")
    log("[便携环境] 查询 git-for-windows 最近的版本 ...\n")
    try:
        releases = pe.list_recent_releases(pe.GIT_REPO, 4, cfg=self._deploy_cfg, log_cb=net_log)
    except pe.PortableEnvError:
        releases = []
    if not releases:   # 列表接口不通时退回只查最新版（老逻辑）
        try:
            assets, body = pe.list_release_assets_with_meta(pe.GIT_REPO, tag=None, cfg=self._deploy_cfg, log_cb=net_log)
            releases = [("latest", assets, body)]
        except pe.PortableEnvError:
            releases = []
    candidates = pe.git_candidates(releases)
    if not candidates:
        log("[便携环境] 查不到版本信息（GitHub API 在国内常被墙或限流），改用固定版本\n")
        candidates = pe.pinned_git_assets()

    sys_ok, sys_git = pe.system_git_ok()
    failures = []
    download_failures = 0
    for item in candidates:
        if failures and sys_ok:
            break
        if download_failures >= 2:
            log("[便携环境] 连续两个安装包都下载失败，多半是网络不通，不再试其它版本\n")
            break
        if self._deploy_cancel.is_set():
            raise _DeployCancelled()
        try:
            archive_path = _portable_fetch(self, item, tmp, log, progress)
        except _DeployCancelled:
            raise
        except Exception as e:
            download_failures += 1
            failures.append(f"{item['name']}：{e}")
            log(f"[便携环境] {item['name']} 下载没有成功，换下一个：{e}\n")
            continue
        try:
            shutil.rmtree(git_root, ignore_errors=True)   # 上一个版本没跑起来的残留先清掉
            if item["name"].lower().endswith(".zip"):
                git_exe = pe.extract_min_git(archive_path, target, log_cb=net_log)
            else:
                # 自解压包执行前再验 Authenticode 签名（双保险）
                pe.verify_pe_signature(archive_path, log_cb=net_log)
                git_exe = pe.extract_portable_git(archive_path, target, log_cb=net_log)
            ok, detail = pe.check_portable_git(git_root)
        except Exception as e:   # 校验没过、解压被杀软拦、解压超时：都不该让整个部署停下来
            ok, detail = False, str(e) or type(e).__name__
        if ok:
            log(f"[便携环境] Git 部署完成: {git_exe}（{detail}）\n")
            return
        failures.append(f"{item['name']}：{detail}")
        log(f"[便携环境] {item['name']} 在这台电脑上用不了，换下一个：\n    {detail}\n")
    if self._deploy_cancel.is_set():
        raise _DeployCancelled()
    shutil.rmtree(git_root, ignore_errors=True)
    if sys_ok:
        log(f"[便携环境] 便携 Git 没有成功，改用电脑上已安装的 Git：{sys_git}\n")
        if not shutil.which("git"):   # 装了但不在 PATH 里：记下完整路径，后面的步骤才找得到
            self._deploy_cfg["custom_git_path"] = sys_git
            self._deploy_fallback_paths["custom_git_path"] = sys_git
        return
    raise pe.PortableEnvError(
        "Git 没有准备好，能自动尝试的办法都试过了：\n  " +
        "\n  ".join(failures or ["没有可用的下载地址"]) +
        "\n\n如果是下载失败，开着代理 / 加速器重新点「开始部署」即可，已下载的部分会接着用。"
        "如果是下载好了却用不了，多半是杀毒软件（360、火绒、Windows 安全中心等）拦截了 Git 的程序文件，"
        "把安装目录加入白名单后重新部署。")


def _drop_broken_bundled_git(target, log):
    """目标目录里已有的便携 Git 跑不起来就删掉，让部署重新准备（否则会一直用坏的那份）"""
    git_root = os.path.join(target, "git")
    if not os.path.exists(os.path.join(git_root, "cmd", "git.exe")):
        return
    ok, detail = pe.check_portable_git(git_root)
    if ok:
        return
    log(f"[部署] 目录里已有的便携 Git 运行不了（{detail}），删除后重新准备\n")
    shutil.rmtree(git_root, ignore_errors=True)


def _deploy_reconcile_variant(self, target, variant, git_exe, env, log):
    """
    部署到已有安装时，源码不会重新拉取，所以要看目录里实际是哪个仓库，再决定登记成什么：
      - 选了 H3、目录里是官方 Neo → 问用户：切到 H3 仓库 / 按普通 Neo 登记 / 取消
        （以前直接登记成 H3，实例名写着 H3，UI Preset 里却没有 h3）
      - 选了普通 Neo、目录里其实是 H3 → 按 H3 登记（H3 = Neo + MiniMax-H3，不切源码）
    返回最终登记用的 variant。
    """
    import install_finder
    actual = install_finder.forge_variant(target)
    if variant != "h3":
        if actual == "h3":
            log("[部署] 这个目录里装的是 Forge Neo · H3 分支，按 H3 实例登记（源码不动）\n")
        return actual
    if actual == "h3":
        return "h3"
    is_git = bool(vm.git_dir_of(target))
    remote = vm.read_remote_url(target).strip() if is_git else ""
    detail = (f"这个目录里已经装好了 Forge，但源码是「{remote or '官方 Forge Neo'}」，不是 H3 分支，"
              "所以 UI Preset 里不会有 h3，也用不了 MiniMax-H3 视频生成。\n\n"
              "要把源码切换到 H3 仓库（wangjue520/sd-webui-forge-neo-h3）吗？\n"
              "· 只换源码：venv / 模型 / 插件 / 出图都不动\n"
              "· 你改过的源码文件会先备份到启动器目录 launcher_data\\version_backup\n"
              "· 下次启动时 WebUI 会自己补装 H3 需要的依赖")
    log(f"[部署] 选的是 H3，但目录里的源码不是 H3 分支（{remote or '整合包，没有 .git'}）\n")
    choice = self._ask(
        "deploy", "目录里不是 H3 分支", detail,
        [
            {"id": "switch", "label": "切换到 H3 仓库（推荐）", "kind": "primary"},
            {"id": "keep", "label": "不切换，按普通 Neo 登记", "kind": "normal"},
            {"id": "cancel", "label": "取消部署", "kind": "danger"},
        ],
        cancel_event=self._deploy_cancel)
    if choice == "cancel" or choice is None:
        raise _DeployCancelled()
    if choice == "keep":
        log("[部署] 保持原来的源码，按普通 Forge Neo 登记\n")
        return ""
    run = lambda p, a, c, e, t: self._deploy_run_cmd(p, a, c, log, env=e, timeout=t)
    sources = api_plugins._gh_sources(self._deploy_cfg, lambda m: log(m + "\n"))
    cancelled = self._deploy_cancel.is_set
    if is_git:
        res = vm.switch_repo(run, git_exe, target, H3_REPO, H3_BRANCH, sources, log, env,
                             keep_files=vm.WEBUI_KEEP_FILES,
                             backup_root=os.path.join(api_plugins.VERSION_BACKUP_DIR, "app", "deploy-h3"), cancelled=cancelled)
    else:
        res = vm.adopt(run, git_exe, target, H3_REPO, H3_BRANCH, sources, log, env,
                       keep_files=vm.WEBUI_KEEP_FILES, cancelled=cancelled)
    if cancelled():
        raise _DeployCancelled()
    if res.get("ok"):
        log("[部署] 源码已切换到 H3 分支\n")
        if res.get("conflicts"):
            log(f"[部署] 有 {len(res['conflicts'])} 个改过的文件换成了 H3 的版本，原来的在：{res.get('backup')}\n")
        return "h3"
    log(f"[部署] 切换到 H3 仓库失败：{res.get('error')}。先按普通 Neo 登记，"
        "网络好了再选「Neo · H3」对这个目录点一次「开始部署」就会重试\n")
    return ""


def _deploy_run_cmd(self, program, args, cwd, log, env=None, timeout=None):
    """跑一条部署命令（部署、整合包都走这里）。pip install / uninstall 前后各记一次包变化"""
    src = "整合包部署" if getattr(self, "_deploy_pack", None) else "环境部署"
    with pip_history.around_pip(program, args, cwd, src, env):
        return _deploy_run_cmd_raw(self, program, args, cwd, log, env, timeout)


def _deploy_run_cmd_raw(self, program, args, cwd, log, env=None, timeout=None):
    """跑一条部署命令，流式回显输出。

    timeout 以秒计；网络型命令（git fetch 这类）必须传超时——加速代理
    常见的死法是「接受 TCP 连接后永久不返回数据」，不设超时就会永远
    静默卡死，轮不到下一个候选地址。超时返回 -9，让调用方的候选轮换
    逻辑生效。返回进程退出码。
    """
    log(f"\n[部署] 执行: {program} {' '.join(args)}  (工作目录: {cwd})\n\n")
    try:
        self._deploy_proc = subprocess.Popen(
            [program] + list(args), cwd=cwd, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW,
        )
    except OSError as e:
        log(f"[部署] 无法启动进程: {e}\n")
        return 1
    proc = self._deploy_proc
    # 读线程 + 队列 + 主循环轮询，模式同 _deploy_run_webui_until_ready：
    # 主循环才能响应取消和超时，阻塞在 read1 里什么都轮不到
    out_q = queue.Queue()

    def _reader():
        try:
            while True:
                # read1()：见 _launch_reader 的注释，read() 会攒满 4096 字节
                # 才返回，git 长时间静默时日志卡住
                data = proc.stdout.read1(4096)
                if not data:
                    break
                out_q.put(data)
        except Exception as e:
            out_q.put(e)  # 由主循环按输出顺序记录，避免取消或超时关管道时误报
        finally:
            out_q.put(None)  # EOF 哨兵

    threading.Thread(target=_reader, daemon=True, name="deploy-cmd-reader").start()
    start_ts = time.monotonic()
    last_out_ts = start_ts
    last_beat_ts = start_ts
    meter = netspeed.NetMeter()
    try:
        while True:
            if self._deploy_cancel.is_set():
                log("\n[部署] 用户取消，终止当前命令\n")
                kill_process_tree(proc.pid)
                return -9
            now = time.monotonic()
            if timeout and now - start_ts > timeout:
                el = int(now - start_ts)
                log(f"\n[部署] 该步骤超时（已运行 {el} 秒），终止进程并视作失败，"
                    "以便切换到下一个候选地址或提示用户\n")
                kill_process_tree(proc.pid)
                return -9
            if now - last_out_ts > 30 and now - last_beat_ts > 30:
                # 长时间没输出不一定是死了（大文件下载中），但不能让用户
                # 对着一动不动界面干等——发心跳说明还在跑
                last_beat_ts = now
                el = int(now - start_ts)
                log(f"[部署] 仍在执行 {os.path.basename(program)}，"
                    f"已运行 {el // 60} 分 {el % 60} 秒{meter.text()}...\n")
            try:
                chunk = out_q.get(timeout=0.5)
            except queue.Empty:
                continue
            if chunk is None:
                break  # 进程输出结束（进程已退出）
            if isinstance(chunk, Exception):
                if self._deploy_cancel.is_set():
                    return -9
                _log_deploy_exception(log, f"读取 {os.path.basename(program)} 输出失败", chunk)
                break
            last_out_ts = time.monotonic()
            log(cm.decode_process_output(chunk))
    except _DeployCancelled:
        raise
    except Exception as e:
        _log_deploy_exception(log, f"处理 {os.path.basename(program)} 输出失败", e)
    finally:
        if proc.poll() is None:
            kill_process_tree(proc.pid)
        self._deploy_proc = None
    return proc.wait()


def _port_listening(port, timeout=0.3):
    """本机这个端口现在有没有程序在听"""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def _port_is_web(port):
    """这个端口上是不是网页服务。光 TCP 连通不够——可能是误占端口的其他服务，发个 HTTP 请求确认"""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5) as s:
            s.sendall(b"GET / HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n")
            return s.recv(64).startswith(b"HTTP/")
    except OSError:
        return False


def _deploy_run_webui_until_ready(self, target, log, env, timeout=5400):
    """
    首次运行 webui.bat：装依赖（建 venv 或直接装进便携 Python，取决于
    build_launch_env_overrides 给出的 VENV_DIR）、把 WebUI 起起来验证能跑通。

    返回 (ready, tail)：ready 表示成功（输出里出现了 "Running on local URL"，
    或端口探测发现 WebUI 已在监听——有些 webui.bat 会把输出重定向走，管道里
    一个字节都没有，靠解析输出判断就绪会永远卡住；此时停掉这个临时进程，
    部署继续收尾）；tail 是进程输出的最后 8KB，供调用方做失败原因分类
    （网络问题换源重试，其他问题直接报错）。
    失败：进程在就绪之前就退出了，或超过 timeout 秒的总时限——webui.bat
    失败路径的 exit code 并不可靠，不能拿返回码当判断依据；总时限默认
    5400 秒 = 90 分钟，torch 几个 GB 的慢网也要装得下）。

    部署期间需要用户做的决策（venv 版本不一致）已经在此之前处理完，
    这个方法只管跑和看。
    """
    program = "cmd.exe" if os.name == "nt" else "sh"
    args = ["/c", "webui.bat"] if os.name == "nt" else ["webui.sh"]
    # 端口兜底要探的端口：配置里指定的那个，没配就是 7860-7869。
    # 启动之前就已经有程序在听的端口不能算——那是用户开着的另一个 WebUI / 别的网页程序
    # （新 WebUI 会自动顺延到下一个空闲端口）。以前不排除：这边刚打印出第一行、依赖一个都
    # 没装，就探到「7860 能访问」判成验证通过，把正在装依赖的进程停掉收尾，
    # 装出来的环境是空的（表现为第一次启动又从头装一遍，或者按整合包部署后缺包）。
    cfg_port = str(self._deploy_cfg.get("port", "")).strip()
    probe_ports = [int(cfg_port)] if cfg_port.isdigit() else list(range(7860, 7870))
    taken = [p for p in probe_ports if _port_listening(p)]
    if taken:
        probe_ports = [p for p in probe_ports if p not in taken]
        log(f"[部署] 端口 {'、'.join(str(p) for p in taken)} 已经有别的程序在用"
            "（比如正开着的另一个 WebUI），验证时不看这些端口\n")
    log(f"\n[部署] 执行: {program} {' '.join(args)}  (工作目录: {target})\n\n")
    try:
        self._deploy_proc = subprocess.Popen(
            [program] + args, cwd=target, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW,
        )
    except OSError as e:
        log(f"[部署] 无法启动进程: {e}\n")
        return False, ""
    proc = self._deploy_proc
    # 单独起一个读线程：主循环用队列拿输出并轮询取消标记。
    # 不能直接在主循环里 read()——管道没输出时 read 会一直阻塞，
    # 「取消部署」按钮点了也没反应（要等下一次输出或进程退出）。
    out_q = queue.Queue()

    def _reader():
        try:
            while True:
                # 必须用 read1() 而不是 read()：BufferedReader.read(4096)
                # 会循环底层读取、攒满 4096 字节才返回，子进程输出停顿
                # 时（pip 静默下载阶段）会把整条管道卡死；read1() 单次
                # 底层读取，有字节就返回。
                data = proc.stdout.read1(4096)
                if not data:
                    break
                out_q.put(data)
        except Exception as e:
            out_q.put(e)  # 由主循环按输出顺序记录，避免取消或超时关管道时误报
        finally:
            out_q.put(None)  # EOF 哨兵

    threading.Thread(target=_reader, daemon=True, name="deploy-webui-reader").start()
    # 端口兜底（跟 _launch_port_watcher 同一思路）：输出被重定向时靠
    # TCP 探测判定就绪。必须至少先见过一行输出再探，否则可能连上的
    # 是上一次没退干净的残留服务。探的端口见上面的 probe_ports。
    # 单独一个线程探：Windows 上连没人听的本机端口不会立刻被拒绝，每个都要等满超时（0.5 秒），
    # 探一轮 10 个端口就是 5 秒。以前放在下面读输出的循环里，每显示一段日志就卡 5 秒：pip 几千行
    # 日志要好几个小时才显示得完，真报错退出了也一直看不到，像是部署卡死。
    tail = ""
    ready = False
    saw_output, stop_probe, listening = threading.Event(), threading.Event(), []

    def _prober():
        while not stop_probe.wait(2):
            if not saw_output.is_set():
                continue
            for p in probe_ports:
                if stop_probe.is_set():
                    return
                if _port_is_web(p):
                    listening.append(p)
                    return

    threading.Thread(target=_prober, daemon=True, name="deploy-webui-prober").start()
    start_ts = time.monotonic()
    last_out_ts = start_ts
    last_beat_ts = start_ts
    meter = netspeed.NetMeter()
    try:
        while True:
            if self._deploy_cancel.is_set():
                raise _DeployCancelled()
            now = time.monotonic()
            if timeout and now - start_ts > timeout:
                log(f"\n[部署] 装依赖步骤超时（已运行 {int(now - start_ts)} 秒），"
                    "终止进程并按失败收尾；网络好转后可重新点击「开始部署」继续\n")
                break
            if now - last_out_ts > 30 and now - last_beat_ts > 30:
                # pip 静默下载阶段一个字都不吐，发心跳让用户知道没死
                last_beat_ts = now
                el = int(now - start_ts)
                log(f"[部署] 仍在执行（装依赖/启动 WebUI），"
                    f"已运行 {el // 60} 分 {el % 60} 秒{meter.text()}...\n")
            if listening and out_q.empty():      # 已经读到的输出先显示完
                ready = True
                log(f"\n[部署] 通过端口探测到 WebUI 已在监听 "
                    f"http://127.0.0.1:{listening[0]}，首次运行验证通过\n")
                break
            try:
                chunk = out_q.get(timeout=0.5)
            except queue.Empty:
                continue
            if chunk is None:
                break  # 进程输出结束（进程已退出）
            if isinstance(chunk, Exception):
                if self._deploy_cancel.is_set():
                    raise _DeployCancelled()
                _log_deploy_exception(log, "读取 WebUI 首次启动输出失败", chunk)
                break
            saw_output.set()
            last_out_ts = time.monotonic()
            text = cm.decode_process_output(chunk)
            log(text)
            combined = tail + text
            tail = combined[-8000:]
            if _URL_RE.search(combined):
                ready = True
                log("\n[部署] 检测到 WebUI 监听地址，首次运行验证通过\n")
                break
    finally:
        stop_probe.set()
        # 不管是就绪、失败还是取消，这里都确保进程树被收干净：
        # 就绪时它是我们拉起来的临时进程；取消/失败时直接杀树取消
        if proc.poll() is None:
            kill_process_tree(proc.pid)
            try:
                proc.wait(timeout=15)
            except Exception:
                log("[部署] 等待临时进程退出超时（15 秒），进程可能仍有残留，"
                    "如后续端口被占用请手动结束 python.exe\n")
        self._deploy_proc = None
    return ready, tail


# webui.bat 失败输出里的网络类特征。只有这些才值得换源重试；
# 版本冲突/磁盘满/权限错误换源纯属浪费时间。
_NETWORK_FAIL_RE = re.compile(
    r"ReadTimeout|ConnectTimeout|ConnectionError|SSLError|"
    r"Failed to establish|Connection reset|timed out|"
    r"Couldn't install PyTorch|No matching distribution|"
    r"Temporary failure|10054|10060|10061", re.IGNORECASE)


# 挂到 LauncherApi 上的方法：前端的 window.pywebview.api.<名字> → 这里的函数（launcher_api/__init__.py 统一挂）
API = {
    "deploy_env_detect": _api_deploy_env_detect,
    "deploy_check_dir": _api_deploy_check_dir,
    "deploy_precheck": _api_deploy_precheck,
    "deploy_start": _api_deploy_start,
    "deploy_cancel": _api_deploy_cancel,
    "deploy_status": _api_deploy_status,
    "_deploy_flow": _deploy_flow,
    "_deploy_portable_env": _deploy_portable_env,
    "_deploy_run_cmd": _deploy_run_cmd,
    "_deploy_run_webui_until_ready": _deploy_run_webui_until_ready,
}
