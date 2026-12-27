# -*- coding: utf-8 -*-
"""
WebUI / ComfyUI 本体版本管理。
"""
import os
import time

import config_manager as cm
import comfy_nodes
import version_manager as vm
from process_manager import kill_process_tree

from launcher_api import deploy_comfy as api_deploy_comfy
from launcher_api import plugins as api_plugins
from launcher_api.common import CLASSIC_REPO, H3_BRANCH, H3_REPO, NEO_BRANCH, _NEO_KEYS, NEO_REPO


def _ver_target(self, iid=None):
    """返回 (cfg, info)。info 带 repo（要管理的源码目录）、官方仓库地址和分支"""
    cfg, info, comfy_dir = api_plugins._ext_target(self, iid)
    if info["kind"] == "comfyui":
        repo = comfy_dir or ""
        url, branch, keep = api_deploy_comfy.COMFY_REPO, api_deploy_comfy.COMFY_REF, ()
    else:
        repo = info["root"]
        if cfg.get("webui_variant") == "h3":
            url, branch = H3_REPO, H3_BRANCH
        elif cfg.get("webui_branch", "neo2") in _NEO_KEYS:
            url, branch = NEO_REPO, NEO_BRANCH
        else:
            url, branch = CLASSIC_REPO, "main"
        keep = vm.WEBUI_KEEP_FILES
    info = dict(info, repo=repo, official_url=url, official_branch=branch, keep=keep, comfy_dir=comfy_dir)
    return cfg, info


def _ver_env(cfg, info):
    return api_plugins._ext_env(cfg, info)


def _api_ver_info(self, iid=None):
    cfg, info = _ver_target(self, iid)
    repo = info["repo"]
    if not repo or not os.path.isdir(repo):
        return {"ok": True, "target": info, "has_root": False}
    git_exe = api_plugins._git_for(cfg, info["root"])
    local = vm.local_info(git_exe, repo, _ver_env(cfg, info),
                          known_tags=self._ver_tags.get(os.path.normcase(repo), ())) if git_exe else \
        {"is_git": bool(vm.git_dir_of(repo)), "error": "没有可用的 git"}
    local["label"] = vm.version_label(local)
    if info["kind"] == "comfyui":
        local["app_version"] = api_deploy_comfy._comfy_existing_version(repo)
    remote_slug = vm.repo_slug(local.get("remote", ""))
    official = remote_slug == vm.repo_slug(info["official_url"]) if remote_slug else None
    # 实例记成 H3、源码却不是 H3 分支（或反过来）：前端提示切仓库 / 改实例类型
    mismatch = False
    if info["kind"] != "comfyui" and official is False:
        import install_finder
        mismatch = (cfg.get("webui_variant") == "h3") != (install_finder.forge_variant(info["root"]) == "h3")
    return {"ok": True, "target": info, "has_root": True, "has_git": bool(git_exe), "local": local,
            "official": official, "official_name": vm.repo_slug(info["official_url"]),
            "variant": cfg.get("webui_variant") or "", "variant_mismatch": mismatch,
            "history": vm.load_history(api_plugins.VERSION_HISTORY_PATH, repo),
            "check": self._ver_checks.get(os.path.normcase(repo)),
            "running": info["running"], "busy": api_plugins._ver_busy(self)}


def _ver_start(self, work, name):
    """起一个版本任务线程；不管 work 在哪一步出异常，结束时都把忙碌状态清掉"""
    def run():
        try:
            work()
        finally:
            self._ver_job = False
    self._ver_job = True
    self._emit("ver", "state", running=True)
    self._ver_thread = self._spawn(run, name=name)


def _ver_run(self, program, args, cwd, env=None, timeout=None):
    def set_proc(p):
        self._ver_proc = p
    return api_plugins._stream_cmd(self, "ver", program, args, cwd, env, timeout, lambda: self._ver_cancel, set_proc)


def _api_ver_check(self, iid=None):
    """检查更新 + 列出可选版本（联网；只拉版本信息，不改动任何文件）"""
    if api_plugins._ver_busy(self):
        return {"ok": False, "error": "已有版本任务在进行中"}
    cfg, info = _ver_target(self, iid)
    git_exe = api_plugins._git_for(cfg, info["root"])
    if not git_exe or not info["repo"]:
        return {"ok": False, "error": "没有可用的 git 或实例目录不对"}
    log = lambda t: self._emit("ver", "log", text=t)
    self._ver_cancel = False
    self._ver_sync_busy = True     # 这次调用跑完前别的版本任务进不来
    try:
        return _ver_check_body(self, cfg, info, git_exe, log)
    finally:
        self._ver_sync_busy = False


def _ver_check_body(self, cfg, info, git_exe, log):
    log(f"\n[版本] 检查「{info['name']}」的更新 ...\n")
    env = _ver_env(cfg, info)
    remote = vm.local_info(git_exe, info["repo"], env, with_dirty=False).get("remote") or info["official_url"]
    chk = vm.check(lambda p, a, c, e, t: _ver_run(self, p, a, c, e, t), git_exe, info["repo"], remote,
                   api_plugins._gh_sources(cfg, lambda m: log(m + "\n")), log, env,
                   cancelled=lambda: self._ver_cancel)
    self._ver_proc = None
    if chk.get("ok"):
        chk["checked"] = time.strftime("%Y-%m-%d %H:%M")
        self._ver_checks[os.path.normcase(info["repo"])] = chk
        self._ver_tags[os.path.normcase(info["repo"])] = chk.get("tags") or []
        b = chk.get("behind")
        log("[版本] 已经是最新版\n" if b == 0 else
            "[版本] 有新版本（最近提交没拉下来，落后多少暂时算不出）\n" if chk.get("partial") else
            f"[版本] 有新版本：落后 {b if b is not None else '40+'} 个提交\n")
    else:
        log(f"[版本] {chk.get('error')}\n")
    return chk


def _api_ver_switch(self, target=None, iid=None):
    """更新 / 切换 / 回滚 WebUI 或 ComfyUI 本体（原地换源码，不重装环境）"""
    if api_plugins._ver_busy(self):
        return {"ok": False, "error": "已有版本任务在进行中"}
    cfg, info = _ver_target(self, iid)
    if info["running"]:
        return {"ok": False, "error": f"「{info['name']}」正在运行，请先在「一键启动」页停止它再切换版本"}
    git_exe = api_plugins._git_for(cfg, info["root"])
    repo = info["repo"]
    if not git_exe or not repo or not vm.git_dir_of(repo):
        return {"ok": False, "error": "这个实例不是 git 安装的，请先「接管为 Git 管理」"}
    target = target or {"kind": "latest"}
    self._ver_cancel = False

    def work():
        log = lambda t: self._emit("ver", "log", text=t)
        run = lambda p, a, c, e, t: _ver_run(self, p, a, c, e, t)
        env = _ver_env(cfg, info)
        sources = api_plugins._gh_sources(cfg, lambda m: log(m + "\n"))
        res = {}
        try:
            local = vm.local_info(git_exe, repo, env, with_dirty=False)
            log(f"\n[版本] 「{info['name']}」当前版本：{vm.version_label(local)}\n")
            res = vm.switch(run, git_exe, repo, target, local.get("remote") or info["official_url"],
                            sources, log, env, keep_files=info["keep"],
                            backup_root=os.path.join(api_plugins.VERSION_BACKUP_DIR, "app", info["id"] or "default"),
                            cancelled=lambda: self._ver_cancel)
            if res.get("ok") and not res.get("unchanged"):
                vm.record_history(api_plugins.VERSION_HISTORY_PATH, repo, res["from"], vm.version_label(local))
                self._ver_checks.pop(os.path.normcase(repo), None)
                new = vm.local_info(git_exe, repo, env, with_dirty=False)
                log(f"[版本] 已切换到：{vm.version_label(new)}（{new.get('date', '')}）\n")
                if info["kind"] == "comfyui" and not self._ver_cancel:
                    log("[版本] 补装新版本需要的依赖（ComfyUI 不会自己装）...\n")
                    bad = comfy_nodes.sync_comfy_requirements(
                        repo, cm.comfy_python(cfg, info["root"]), run, log, env,
                        lambda: self._ver_cancel, sources, api_plugins._pip_mirror_argsets(cfg))
                    res["deps_failed"] = bad
                    log("[版本] 依赖已更新\n" if not bad else
                        f"[版本] 这些依赖没装上：{'、'.join(bad)}（可以稍后再点一次更新重试）\n")
                elif info["kind"] != "comfyui":
                    log("[版本] 下次启动时 WebUI 会自动补装新版本需要的依赖，第一次启动会慢一点\n")
            elif not res.get("ok"):
                log(f"[版本] 切换失败：{res.get('error')}\n")
        finally:
            self._ver_proc = None
            self._ver_job = False          # 先清忙碌再发 done，前端刷新时才读得到空闲
            self._emit("ver", "done", ok=bool(res.get("ok")), error=res.get("error", ""),
                       backup=res.get("backup", ""), conflicts=res.get("conflicts", []))

    _ver_start(self, work, "ver-switch")
    return {"ok": True}


def _api_ver_adopt(self, iid=None):
    """整合包（没有 .git）接管为 git 管理：检出官方最新版，被覆盖的源码文件先备份"""
    if api_plugins._ver_busy(self):
        return {"ok": False, "error": "已有版本任务在进行中"}
    cfg, info = _ver_target(self, iid)
    if info["running"]:
        return {"ok": False, "error": f"「{info['name']}」正在运行，请先停止它"}
    git_exe = api_plugins._git_for(cfg, info["root"])
    repo = info["repo"]
    if not git_exe:
        return {"ok": False, "error": "未检测到 Git。可以先在「环境部署」页部署便携环境"}
    if not repo or not os.path.isdir(repo) or vm.git_dir_of(repo):
        return {"ok": False, "error": "目录不对，或者已经是 git 仓库了"}
    self._ver_cancel = False

    def work():
        log = lambda t: self._emit("ver", "log", text=t)
        run = lambda p, a, c, e, t: _ver_run(self, p, a, c, e, t)
        env = _ver_env(cfg, info)
        res = {}
        try:
            log(f"\n[版本] 接管「{info['name']}」：{repo}\n")
            res = vm.adopt(run, git_exe, repo, info["official_url"], info["official_branch"],
                           api_plugins._gh_sources(cfg, lambda m: log(m + "\n")), log, env,
                           keep_files=info["keep"], cancelled=lambda: self._ver_cancel)
            if res.get("ok"):
                log("[版本] 接管完成，以后可以直接在这里更新 / 切换版本\n")
                if info["kind"] == "comfyui" and not self._ver_cancel:
                    comfy_nodes.sync_comfy_requirements(
                        repo, cm.comfy_python(cfg, info["root"]), run, log, env,
                        lambda: self._ver_cancel, api_plugins._gh_sources(cfg), api_plugins._pip_mirror_argsets(cfg))
            else:
                log(f"[版本] 接管失败：{res.get('error')}\n")
        finally:
            self._ver_proc = None
            self._ver_job = False          # 先清忙碌再发 done，前端刷新时才读得到空闲
            self._emit("ver", "done", ok=bool(res.get("ok")), error=res.get("error", ""),
                       backup=res.get("backup", ""), conflicts=res.get("conflicts", []))

    _ver_start(self, work, "ver-adopt")
    return {"ok": True}


def _api_ver_switch_repo(self, iid=None):
    """远程地址不是启动器的仓库时（比如实例记成 H3、源码却是官方 Neo）：换成启动器的仓库和分支"""
    if api_plugins._ver_busy(self):
        return {"ok": False, "error": "已有版本任务在进行中"}
    cfg, info = _ver_target(self, iid)
    if info["running"]:
        return {"ok": False, "error": f"「{info['name']}」正在运行，请先在「一键启动」页停止它再切换"}
    git_exe = api_plugins._git_for(cfg, info["root"])
    repo = info["repo"]
    if not git_exe or not repo or not vm.git_dir_of(repo):
        return {"ok": False, "error": "这个实例不是 git 安装的，请先「接管为 Git 管理」"}
    self._ver_cancel = False

    def work():
        log = lambda t: self._emit("ver", "log", text=t)
        run = lambda p, a, c, e, t: _ver_run(self, p, a, c, e, t)
        env = _ver_env(cfg, info)
        res = {}
        try:
            local = vm.local_info(git_exe, repo, env, with_dirty=False)
            log(f"\n[版本] 「{info['name']}」切换到启动器的仓库 {info['official_url']}（{info['official_branch']} 分支）\n")
            res = vm.switch_repo(run, git_exe, repo, info["official_url"], info["official_branch"],
                                 api_plugins._gh_sources(cfg, lambda m: log(m + "\n")), log, env, keep_files=info["keep"],
                                 backup_root=os.path.join(api_plugins.VERSION_BACKUP_DIR, "app", info["id"] or "default"),
                                 cancelled=lambda: self._ver_cancel)
            if res.get("ok"):
                if local.get("commit"):
                    vm.record_history(api_plugins.VERSION_HISTORY_PATH, repo, local["commit"], vm.version_label(local))
                self._ver_checks.pop(os.path.normcase(repo), None)
                new = vm.local_info(git_exe, repo, env, with_dirty=False)
                log(f"[版本] 已切换到：{new.get('remote')} · {vm.version_label(new)}（{new.get('date', '')}）\n")
                if info["kind"] == "comfyui" and not self._ver_cancel:
                    bad = comfy_nodes.sync_comfy_requirements(
                        repo, cm.comfy_python(cfg, info["root"]), run, log, env,
                        lambda: self._ver_cancel, api_plugins._gh_sources(cfg), api_plugins._pip_mirror_argsets(cfg))
                    res["deps_failed"] = bad
                elif info["kind"] != "comfyui":
                    log("[版本] 下次启动时 WebUI 会自动补装新版本需要的依赖，第一次启动会慢一点\n")
            else:
                log(f"[版本] 切换失败：{res.get('error')}\n")
        finally:
            self._ver_proc = None
            self._ver_job = False          # 先清忙碌再发 done，前端刷新时才读得到空闲
            self._emit("ver", "done", ok=bool(res.get("ok")), error=res.get("error", ""),
                       backup=res.get("backup", ""), conflicts=res.get("conflicts", []))

    _ver_start(self, work, "ver-switch-repo")
    return {"ok": True}


def _api_ver_fix_variant(self, iid=None):
    """实例类型（普通 Neo / H3）按目录里实际的源码改过来，不动任何文件"""
    import install_finder
    cfg, info = _ver_target(self, iid)
    if info["kind"] == "comfyui" or not info["root"]:
        return {"ok": False, "error": "只有 Forge 实例需要这个"}
    actual = install_finder.forge_variant(info["root"])
    with self._cfg_lock:
        target_id = info.get("id") or self.cfg.get("active_instance")
        inst = cm.find_instance(self.cfg, target_id)
        if inst is None:
            return {"ok": False, "error": "找不到这个实例"}
        inst["webui_variant"] = actual
        if target_id == self.cfg.get("active_instance"):
            self.cfg["webui_variant"] = actual
        cm.save_config(self.cfg)
    self._emit("instances", "changed")
    return {"ok": True, "variant": actual, "kind_label": cm.kind_label(inst.get("webui_branch"), actual)}


def _api_ver_cancel(self):
    self._ver_cancel = True
    if self._ver_proc and self._ver_proc.poll() is None:
        kill_process_tree(self._ver_proc.pid)
    return {"ok": True}


def _api_ver_open_backup(self, path):
    root = os.path.normcase(os.path.abspath(api_plugins.VERSION_BACKUP_DIR))
    p = os.path.abspath(path or api_plugins.VERSION_BACKUP_DIR)
    if not os.path.normcase(p).startswith(root) or not os.path.isdir(p):
        return {"ok": False, "error": "备份目录不存在"}
    try:
        os.startfile(p)  # noqa: S606
    except OSError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True}


def _api_comfy_node_catalog(self):
    """部署页：随 ComfyUI 一起装的节点清单 + 上次的勾选"""
    sel = self.cfg.get("deploy_comfy_nodes")
    if not isinstance(sel, list):
        sel = comfy_nodes.default_ids()
    items = [{"id": n["id"], "name": n["name"], "desc": n["desc"], "group": n["group"],
              "default": bool(n.get("default"))} for n in comfy_nodes.CATALOG]
    return {"ok": True, "items": items, "selected": sel, "groups": comfy_nodes.GROUP_LABELS}


def _api_ext_cancel(self):
    self._ext_cancel = True
    if self._ext_proc and self._ext_proc.poll() is None:
        kill_process_tree(self._ext_proc.pid)
    return {"ok": True}


# 挂到 LauncherApi 上的方法：前端的 window.pywebview.api.<名字> → 这里的函数（launcher_api/__init__.py 统一挂）
API = {
    "ext_cancel": _api_ext_cancel,
    "ver_info": _api_ver_info,
    "ver_check": _api_ver_check,
    "ver_switch": _api_ver_switch,
    "ver_adopt": _api_ver_adopt,
    "ver_switch_repo": _api_ver_switch_repo,
    "ver_fix_variant": _api_ver_fix_variant,
    "ver_cancel": _api_ver_cancel,
    "ver_open_backup": _api_ver_open_backup,
    "comfy_node_catalog": _api_comfy_node_catalog,
}
