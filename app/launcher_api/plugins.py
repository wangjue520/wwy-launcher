# -*- coding: utf-8 -*-
"""
插件管理：扩展 / 自定义节点的安装、更新、注册表、pip 镜像。
"""
import io
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import traceback
from datetime import datetime

import config_manager as cm
import model_library as ml
import comfy_nodes
import version_manager as vm
import plugin_registry as plreg
import pip_history
from process_manager import _NO_WINDOW, kill_process_tree

from launcher_api import diag as api_diag
from launcher_api.common import APP_DIR, EXTENSION_CATALOG, _NEO_KEYS, _resolve_by_branch


def _ext_target(self, iid=None):
    """「插件管理」页的安装目标实例：(实例配置, 实例信息 dict)。iid 为空 = 当前实例"""
    iid = iid or self.cfg.get("active_instance")
    # 先按目录重新认一遍这个实例的类型：记录错了的话，扩展会装进错的目录
    # （ComfyUI 实例被当成 WebUI → 往 ComfyUI 根目录建 extensions/）
    fixed = bool(iid and self._reconcile_kinds(only={iid}))
    cfg = cm.instance_cfg(self.cfg, iid) if iid else None
    if cfg is None:
        cfg, iid = self.cfg, self.cfg.get("active_instance")
    root = (cfg.get("webui_root") or "").strip()
    comfy = cm.is_comfy(cfg)
    if comfy:
        comfy_dir = cm.comfy_layout(root)[0]
        target_dir = os.path.join(comfy_dir, "custom_nodes") if comfy_dir else None
    else:
        comfy_dir = None
        target_dir = os.path.join(root, "extensions") if root else None
    r = self._runners.get(iid) if iid else None
    info = {
        "id": iid, "name": cfg.get("_name") or cm.kind_label(cfg.get("webui_branch"), cfg.get("webui_variant")),
        "kind": "comfyui" if comfy else "forge",
        "kind_label": cm.kind_label(cfg.get("webui_branch"), cfg.get("webui_variant")),
        "root": root, "target_dir": target_dir or "",
        "running": bool(r and r.running()),
        "active": iid == self.cfg.get("active_instance"),
        "kind_fixed": fixed,
    }
    if fixed:
        self._emit("instances", "changed")
    return cfg, info, comfy_dir


def _git_for(cfg, root):
    """git 选取顺序与部署/启动一致：自定义路径 > 便携版 > 系统 PATH"""
    custom_git = (cfg.get("custom_git_path") or "").strip().strip('"')
    cands = [custom_git] if custom_git else []
    cands += [os.path.join(root, "git", "cmd", "git.exe"),
              os.path.join(os.path.dirname(root.rstrip("\\/")), "git", "cmd", "git.exe")]
    for c in cands:
        if c and os.path.exists(c):
            return c
    return "git" if shutil.which("git") else None


def _gh_sources(cfg, log=None):
    """
    git 联网（插件 / 节点 / 版本管理）的候选地址，vm.net_sources 的格式。
    GitHub 走不通一律切国内加速：
      「总是使用官方源」           → 只直连
      GitHub 不能直连 / 总是用镜像 → 国内加速在前，直连兜底
      能直连（包括开了代理）       → 直连在前，国内加速兜底
    最后这条以前只试直连：「能直连」只是某一次探测的结论，还永久缓存，
    之后真去 clone 时被墙 / 限速很常见，直连一失败就装不上了。
    部署前测过速时按实测速度排（直连也参与排名），见 mirror_manager.github_route_order。
    """
    try:
        import mirror_manager as mm
        return [vm.net_sources([p])[0] if p else ""
                for p in mm.github_route_order(cfg, log, fallback=True)]
    except Exception:
        return [""]


def _pip_mirror_argsets(cfg, log=None):
    """要走镜像时返回全部 PyPI 镜像的参数组列表（按测速从快到慢轮换用），官方源最快 / 国外返回空"""
    try:
        import mirror_manager as mm
        return mm.pypi_argsets(cfg, log)
    except Exception:
        pass
    return []


VERSION_HISTORY_PATH = os.path.join(APP_DIR, "launcher_data", "version_history.json")
VERSION_BACKUP_DIR = os.path.join(APP_DIR, "launcher_data", "version_backup")


def _ext_busy(self):
    return bool((self._ext_thread and self._ext_thread.is_alive()) or getattr(self, "_ext_sync_busy", False))


def _ver_busy(self):
    return bool(getattr(self, "_ver_job", False) or getattr(self, "_ver_sync_busy", False))


def _ext_entries(branch):
    """EXTENSION_CATALOG 按分支展开成 dict（该分支不可用的跳过）。
    all_urls / all_folders 收齐了各分支的写法：用户自己装的可能是另一个分支的版本"""
    out = []
    for t in EXTENSION_CATALOG:
        name, desc, url_raw, folder_raw = t[:4]
        extra = t[4] if len(t) > 4 else {}
        url = _resolve_by_branch(url_raw, branch)
        folder = _resolve_by_branch(folder_raw, branch)
        if not url or not folder:
            continue  # 该分支不可用的扩展直接不显示
        all_urls = [u for u in (url_raw.values() if isinstance(url_raw, dict) else [url_raw]) if u]
        all_folders = [f for f in (folder_raw.values() if isinstance(folder_raw, dict) else [folder_raw]) if f]
        out.append({"name": name, "desc": desc, "url": url, "folder": folder,
                    "all_urls": all_urls, "all_folders": all_folders, "author": bool(extra.get("author"))})
    return out


def _ext_match(entry, scanned):
    """
    在 extensions/ 里找这个扩展。以前只认「推荐文件夹名」，用户先自己装了 WebUI、
    后来才用启动器的就会对不上——比如 Neo 上装的是原版 ADetailer（文件夹 adetailer，
    启动器找的是 ADetailer-Neo），或者用 zip 下载的（文件夹带 -main 后缀）。
    现在 git 远程地址是同一个仓库、或者文件夹名（忽略大小写 / -main / .disabled）
    跟任何一个分支的写法对得上，都算已安装。
    """
    slugs = {vm.repo_slug(u) for u in entry["all_urls"]}
    keys = {vm.folder_key(f) for f in entry["all_folders"]} | \
        {vm.folder_key(vm.repo_name(u)) for u in entry["all_urls"]}
    return [r for r in scanned if (r["slug"] and r["slug"] in slugs) or r["key"] in keys]


def _webui_disabled_exts(root):
    """WebUI 自己的「扩展」页里停用的扩展（config.json 的 disabled_extensions）"""
    try:
        with open(os.path.join(root, "config.json"), "r", encoding="utf-8") as f:
            data = json.load(f)
        names = {str(n).lower() for n in (data.get("disabled_extensions") or [])}
        return names, str(data.get("disable_all_extensions") or "none")
    except (OSError, ValueError, AttributeError):
        return set(), "none"


def _ext_repo_payload(self, r, disabled_names=()):
    """扫描到的一个插件目录 → 前端要的版本信息"""
    upd = self._ext_updates.get(os.path.normcase(r["path"])) or {}
    return {"folder": r["folder"], "rel": r["rel"], "is_git": r["is_git"],
            "branch": r.get("branch", ""), "short": (r.get("commit") or "")[:7],
            "pinned": bool(r["is_git"] and r.get("commit") and not r.get("branch")),
            "remote": r["remote"],
            "disabled": r["disabled"] or r["folder"].lower() in disabled_names,
            # ComfyUI-Manager 从注册表装的节点（zip，没有 .git）：{id, version}
            "cnr": None if r["is_git"] else plreg.read_cnr(r["path"]),
            "update": upd}


def _api_ext_list(self, iid=None):
    cfg, info, comfy_dir = _ext_target(self, iid)
    root = info["root"]
    has_root = bool(root and os.path.isdir(root))
    if info["kind"] == "comfyui":
        py = cm.comfy_python(cfg, root)
        items, scanned = comfy_nodes.list_status(comfy_dir, py) if comfy_dir else ([], [])
        by_path = {}
        for it in items:
            node = comfy_nodes.find(it["id"])
            hits = comfy_nodes.match_installed(node, scanned) if node and node["url"] else []
            it["repos"] = [_ext_repo_payload(self, h) for h in hits]
            for h in hits:
                by_path[h["path"]] = True
            if hits and node["url"] and not any(h["slug"] == vm.repo_slug(node["url"]) for h in hits) \
                    and any(h["slug"] for h in hits):
                it["variant_hint"] = "装的是别人分叉的版本（不是这里推荐的仓库）"
        others = [_ext_repo_payload(self, r) for r in scanned if r["path"] not in by_path]
        return {"ok": True, "items": items, "others": others, "has_root": has_root and bool(comfy_dir),
                "comfy": True, "target": info, "groups": comfy_nodes.GROUP_LABELS,
                "manager_builtin": comfy_nodes.manager_builtin_supported(comfy_dir)}
    branch = cfg.get("webui_branch", "neo2")
    ext_dir = info["target_dir"]
    scanned = vm.scan_repos(ext_dir) if ext_dir else []
    disabled_names, disable_all = _webui_disabled_exts(root) if has_root else (set(), "none")
    items, matched = [], set()
    for e in _ext_entries(branch):
        hits = _ext_match(e, scanned)
        matched.update(h["path"] for h in hits)
        it = {"id": e["name"], "name": e["name"], "desc": e["desc"], "installed": bool(hits),
              "author": e["author"], "url": e["url"], "folder": e["folder"],
              "repos": [_ext_repo_payload(self, h, disabled_names) for h in hits]}
        want = vm.repo_slug(e["url"])
        if hits and any(h["slug"] for h in hits) and not any(h["slug"] == want for h in hits):
            other = next(h for h in hits if h["slug"])
            known = {vm.repo_slug(u) for u in e["all_urls"]}
            if other["slug"] in known and len(e["all_urls"]) > 1:
                it["variant_hint"] = ("装的是 Classic 版本，Neo 下可能报错，建议换成 Neo 专用版"
                                      if branch in _NEO_KEYS else "装的是 Neo 专用版，Classic 下建议换回原版")
            else:
                it["variant_hint"] = "装的是别人分叉的版本（不是这里推荐的仓库）"
            it["can_replace"] = True
        items.append(it)
    others = [_ext_repo_payload(self, r, disabled_names) for r in scanned if r["path"] not in matched]
    return {"ok": True, "items": items, "others": others, "has_root": has_root, "comfy": False,
            "target": info, "disable_all": disable_all}


_PIP_SOURCE = {"ext": "插件管理", "ver": "版本管理", "deploy": "环境部署"}


def _stream_cmd(self, scope, program, args, cwd, env=None, timeout=None, cancelled=lambda: False,
                set_proc=lambda p: None):
    """跑命令：流式写日志到 scope、可取消、有超时（加速代理卡死时不至于永远等）。
    pip install / uninstall 前后各记一次包变化（pip_history，给报错诊断当线索）"""
    with pip_history.around_pip(program, args, cwd, _PIP_SOURCE.get(scope, scope), env):
        return _stream_cmd_raw(self, scope, program, args, cwd, env, timeout, cancelled, set_proc)


def _stream_cmd_raw(self, scope, program, args, cwd, env=None, timeout=None, cancelled=lambda: False,
                    set_proc=lambda p: None):
    log = lambda t: self._emit(scope, "log", text=t)
    try:
        proc = subprocess.Popen([program] + list(args), cwd=cwd, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    except OSError as e:
        log(f"无法启动 {program}: {e}\n")
        return 1
    set_proc(proc)
    q = queue.Queue()

    def reader():
        try:
            while True:
                data = proc.stdout.read1(4096)
                if not data:
                    break
                q.put(data)
        except Exception:
            pass
        finally:
            q.put(None)

    threading.Thread(target=reader, daemon=True, name=f"{scope}-cmd-reader").start()
    t0 = time.monotonic()
    while True:
        try:
            data = q.get(timeout=0.5)
        except queue.Empty:
            data = b""
        if data is None:
            break
        if data:
            log(cm.decode_process_output(data))
        if cancelled() or (timeout and time.monotonic() - t0 > timeout):
            if not cancelled():
                log(f"\n超过 {timeout} 秒没完成，已中止\n")
            kill_process_tree(proc.pid)
            break
    try:
        return proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        return -9


def _ext_run_cmd(self, program, args, cwd, env=None, timeout=None):
    """「插件管理」页跑命令"""
    def set_proc(p):
        self._ext_proc = p
    return _stream_cmd(self, "ext", program, args, cwd, env, timeout,
                       lambda: self._ext_cancel, set_proc)


def _quiet_run(program, args, cwd, env=None, timeout=None):
    """不要日志的短命令（批量检查更新时并发跑，日志会搅成一团）"""
    try:
        p = subprocess.run([program] + list(args), cwd=cwd, env=env, capture_output=True,
                           stdin=subprocess.DEVNULL, timeout=timeout or 300, creationflags=_NO_WINDOW)
        return p.returncode
    except (OSError, subprocess.SubprocessError):
        return -1


def _ext_env(cfg, info):
    if info["kind"] == "comfyui":
        return cm.build_comfy_env(cfg, info["root"])
    e = dict(os.environ)
    e["GIT_TERMINAL_PROMPT"] = "0"
    return e


def _ext_resolve_repo(info, rel):
    """前端传来的相对路径 → 插件目录（必须在插件目录里面，防止越界）"""
    base = info.get("target_dir") or ""
    if not base or not rel:
        return None
    p = os.path.normpath(os.path.join(base, rel))
    if os.path.normcase(os.path.dirname(p)) not in (os.path.normcase(os.path.normpath(base)),
                                                    os.path.normcase(os.path.join(base, ".disabled"))):
        return None
    return p if os.path.isdir(p) else None


def _api_ext_install(self, names, iid=None, nodes=None, extra=None):
    """nodes：ComfyUI 不在目录表里的节点（报错诊断查到的缺失节点 / 按地址装的），格式同 comfy_nodes.CATALOG 的条目；
    extra：WebUI 不在推荐清单里的扩展 [(名字, git 地址, 文件夹名)]（插件管理页按地址 / 搜索装的）"""
    if _ext_busy(self):
        return {"ok": False, "error": "已有插件任务在进行中"}
    cfg, info, comfy_dir = _ext_target(self, iid)
    root = info["root"]
    if not root or not info["target_dir"]:
        return {"ok": False, "error": f"实例「{info['name']}」还没有设置正确的根目录"}
    git_exe = _git_for(cfg, root)
    if not git_exe:
        return {"ok": False, "error": "未检测到 Git。可以先在「环境部署」页部署便携环境，"
                                      "或手动安装：https://git-scm.com/download/win"}
    names = list(names or [])

    if info["kind"] == "comfyui":
        # 节点要往该实例的 Python 里装依赖，运行中的 .pyd 被占用会装失败
        if info["running"]:
            return {"ok": False, "error": f"「{info['name']}」正在运行。安装节点要往它的 Python 环境里装依赖，"
                                          "运行中文件被占用会失败——请先停止这个实例再安装。"}
        py = cm.comfy_python(cfg, root)
        ids = [n for n in names if comfy_nodes.find(n)
               and not comfy_nodes.is_installed(comfy_nodes.find(n), comfy_dir, py)]
        ids += [n for n in (nodes or []) if not comfy_nodes.is_installed(n, comfy_dir, py)]
        if not ids:
            return {"ok": False, "error": "请先勾选要安装的节点（已安装的会自动跳过）"}
        self._ext_cancel = False

        def work_comfy():
            log = lambda t: self._emit("ext", "log", text=t)
            try:
                log(f"[插件] 安装到：{info['name']}（{info['target_dir']}）\n")
                env = cm.build_comfy_env(cfg, root)
                res = comfy_nodes.install(
                    ids, comfy_dir, py, git_exe,
                    run=lambda prog, args, cwd, e, t: _ext_run_cmd(self, prog, args, cwd, e, t),
                    log=log, env=env, cancelled=lambda: self._ext_cancel,
                    gh_sources=_gh_sources(cfg, lambda m: log(m + "\n")),
                    pip_mirror_argsets=_pip_mirror_argsets(cfg, lambda m: log(m + "\n")))
                if self._ext_cancel:
                    log("\n[插件] 已取消\n")
                else:
                    log("\n[插件] 完成：" + comfy_nodes.summary_text(res) + "\n"
                        "重启 ComfyUI 后新节点生效。\n")
                self._emit("ext", "done")
            except Exception as e:
                log(f"\n[插件] 安装中途出错：{e}\n{traceback.format_exc()[-1200:]}\n")
                self._emit("ext", "done", failed=list(ids), error=str(e))
            finally:
                self._ext_proc = None
                self._emit("ext", "state", running=False)

        self._emit("ext", "state", running=True)
        self._ext_thread = self._spawn(work_comfy, name="ext-install")
        return {"ok": True}

    ext_dir = info["target_dir"]
    branch = cfg.get("webui_branch", "neo2")
    scanned = vm.scan_repos(ext_dir)
    selected = []
    for e in _ext_entries(branch):
        if e["name"] not in names:
            continue
        if _ext_match(e, scanned):
            continue  # 已安装的（包括用户自己装的、文件夹名不一样的）自动跳过
        selected.append((e["name"], e["url"], e["folder"]))
    for name, url, folder in extra or []:
        slug = vm.repo_slug(url)
        if any((slug and r["slug"] == slug) or r["key"] == vm.folder_key(folder) for r in scanned):
            continue
        selected.append((name, url, folder))
    if not selected:
        return {"ok": False, "error": "请先勾选要安装的扩展（已安装的会自动跳过）"}

    self._ext_cancel = False

    def work():
        log = lambda t: self._emit("ext", "log", text=t)
        failed = []
        try:
            log(f"[插件] 安装到：{info['name']}（{ext_dir}）\n")
            os.makedirs(ext_dir, exist_ok=True)
            sources = _gh_sources(cfg, lambda m: log(m + "\n"))
            env = _ext_env(cfg, info)
            for name, url, folder in selected:
                if self._ext_cancel:
                    break
                log(f"\n[插件] 正在安装: {name}\n")
                dest = os.path.join(ext_dir, folder)
                rc = 1
                # 先同时测直连和各国内加速，从最快连通的那个下，其余按顺序当后备；
                # 远程地址始终记成 GitHub 原地址，以后更新不依赖某个加速地址
                ranked = vm.rank_sources(git_exe, ext_dir, url, sources, env, log)
                if not ranked:
                    log("[插件] GitHub 直连和国内加速地址都连不上。可以过一会儿再试，"
                        "或在「启动器设置 → 网络代理」填上代理软件的端口\n")
                for i, prefix in enumerate(ranked):
                    if self._ext_cancel:
                        break
                    if i:
                        log("[插件] 这个地址没连上，换下一个重试 ...\n")
                    log(f"[插件] 下载（{vm.source_label(prefix)}）...\n")
                    args = (["-c", f"url.{prefix}.insteadOf=https://github.com/"] if prefix else []) + \
                        ["-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=30", "clone", url, dest]
                    rc = _ext_run_cmd(self, git_exe, args, ext_dir, env, 900)
                    if rc == 0:
                        break
                    shutil.rmtree(dest, ignore_errors=True)
                if self._ext_cancel:
                    shutil.rmtree(dest, ignore_errors=True)
                    break
                if rc != 0:
                    shutil.rmtree(dest, ignore_errors=True)
                    failed.append(name)
                    log(f"[插件] 「{name}」安装失败（退出码 {rc}），跳过继续下一个\n")
            if self._ext_cancel:
                log("\n[插件] 已取消\n")
            elif failed:
                log(f"\n[插件] 装上 {len(selected) - len(failed)} 个，失败 {len(failed)} 个：{'、'.join(failed)}。"
                    "失败原因看上面几行；多半是连不上 GitHub，可以在「启动器设置 → 网络代理」填代理端口后再装\n")
            else:
                log("\n[插件] 全部安装完成！建议重启一下 WebUI 让新扩展生效。\n")
            self._emit("ext", "done", failed=failed)
        except Exception as e:
            # 以前异常只进全局错误，这页的日志停在「安装到…」不动，看起来像点了没反应
            log(f"\n[插件] 安装中途出错：{e}\n{traceback.format_exc()[-1200:]}\n")
            self._emit("ext", "done", failed=[n for n, _, _ in selected], error=str(e))
        finally:
            self._ext_proc = None
            self._emit("ext", "state", running=False)

    self._emit("ext", "state", running=True)
    self._ext_thread = self._spawn(work, name="ext-install")
    return {"ok": True}


def _ext_task_guard(self, iid):
    """插件版本操作的共同前置检查。返回 (cfg, info, comfy_dir, git_exe, error)"""
    if _ext_busy(self):
        return None, None, None, None, "已有插件任务在进行中，等它结束再操作"
    cfg, info, comfy_dir = _ext_target(self, iid)
    if not info["root"] or not info["target_dir"]:
        return None, None, None, None, f"实例「{info['name']}」还没有设置正确的根目录"
    git_exe = _git_for(cfg, info["root"])
    if not git_exe:
        return None, None, None, None, "未检测到 Git，没法管理插件版本"
    return cfg, info, comfy_dir, git_exe, None


def _api_ext_repo_versions(self, rel, iid=None):
    """「版本…」弹窗：某个插件的当前版本 + 远程可选版本（会联网，几秒到十几秒）"""
    cfg, info, comfy_dir, git_exe, err = _ext_task_guard(self, iid)
    if err:
        return {"ok": False, "error": err}
    repo = _ext_resolve_repo(info, rel)
    if not repo:
        return {"ok": False, "error": "找不到这个插件的目录（刷新一下列表再试）"}
    env = _ext_env(cfg, info)
    local = vm.local_info(git_exe, repo, env)
    if not local.get("is_git"):
        cnr = plreg.read_cnr(repo)
        if cnr:
            try:
                vs = plreg.registry_versions(lambda u: _pr_get_json(self, u), cnr["id"])
            except Exception as e:
                return {"ok": True, "local": local, "cnr": cnr, "versions": [],
                        "error": f"连不上 ComfyUI 注册表（api.comfy.org）：{e}"}
            return {"ok": True, "local": local, "cnr": cnr, "versions": vs}
        return {"ok": True, "local": local, "remote": None, "history": []}
    log = lambda t: self._emit("ext", "log", text=t)
    log(f"\n[插件] 获取「{os.path.basename(repo)}」的版本列表 ...\n")
    self._ext_cancel = False
    self._ext_sync_busy = True     # 这次调用跑完前别的插件任务进不来
    try:
        return _ext_repo_versions_body(self, cfg, info, git_exe, repo, env, local, log)
    finally:
        self._ext_sync_busy = False


def _ext_repo_versions_body(self, cfg, info, git_exe, repo, env, local, log):
    remote = vm.check(lambda p, a, c, e, t: _ext_run_cmd(self, p, a, c, e, t), git_exe, repo,
                      local.get("remote"), _gh_sources(cfg), log, env,
                      cancelled=lambda: self._ext_cancel)
    if remote.get("ok"):
        self._ext_updates[os.path.normcase(repo)] = _update_summary(remote)
        log("[插件] 版本列表已更新\n")
    else:
        log(f"[插件] {remote.get('error')}\n")
    return {"ok": True, "local": local, "remote": remote,
            "history": vm.load_history(VERSION_HISTORY_PATH, repo)}


def _update_summary(chk):
    latest = chk.get("latest") or {}
    return {"behind": chk.get("behind"), "pinned": chk.get("pinned"), "branch": chk.get("branch"),
            "latest_short": latest.get("short", ""), "latest_date": latest.get("date", ""),
            "checked": time.strftime("%H:%M")}


def _api_ext_check_updates(self, iid=None):
    """检查这个实例所有 git 插件有没有更新（并发 4 个，不改动任何文件）"""
    cfg, info, comfy_dir, git_exe, err = _ext_task_guard(self, iid)
    if err:
        return {"ok": False, "error": err}
    repos = []
    for r in vm.scan_repos(info["target_dir"]):
        if r["is_git"] and r["remote"]:
            repos.append(r)
        elif not r["is_git"]:
            c = plreg.read_cnr(r["path"])
            if c:
                repos.append(dict(r, cnr=c))
    if not repos:
        return {"ok": False, "error": "这个实例里没有可检查的插件（git 装的或 ComfyUI 注册表版）"}
    self._ext_cancel = False

    def work():
        from concurrent.futures import ThreadPoolExecutor
        log = lambda t: self._emit("ext", "log", text=t)
        env = _ext_env(cfg, info)
        sources = _gh_sources(cfg, lambda m: log(m + "\n"))
        log(f"\n[插件] 检查 {len(repos)} 个插件的更新 ...\n")
        quiet = lambda p, a, c, e, t: -1 if self._ext_cancel else _quiet_run(p, a, c, e, t)
        n_upd = [0]

        def one(r):
            if self._ext_cancel:
                return
            if r.get("cnr"):
                return one_cnr(r)
            chk = vm.check(quiet, git_exe, r["path"], r["remote"], sources, lambda t: None, env,
                           cancelled=lambda: self._ext_cancel)
            key = os.path.normcase(r["path"])
            if chk.get("ok"):
                s = _update_summary(chk)
                self._ext_updates[key] = s
                if s["behind"]:
                    n_upd[0] += 1
                    log(f"[插件] {r['folder']}：有更新（落后 {s['behind']} 个提交，最新 {s['latest_date']}）\n")
            else:
                self._ext_updates[key] = {"error": chk.get("error"), "checked": time.strftime("%H:%M")}
                log(f"[插件] {r['folder']}：检查失败（{chk.get('error')}）\n")
            self._emit("ext", "update_status", rel=r["rel"], update=self._ext_updates[key])

        def one_cnr(r):
            c = r["cnr"]
            key = os.path.normcase(r["path"])
            try:
                node = plreg.registry_node(lambda u: _pr_get_json(self, u), c["id"])
                lv = (node or {}).get("latest_version") or {}
                latest = str(lv.get("version") or "")
                newer = plreg.is_newer(latest, c["version"])
                s = {"behind": 1 if newer else 0, "cnr": True, "latest_short": latest,
                     "latest_date": str(lv.get("createdAt") or "")[:10], "checked": time.strftime("%H:%M")}
                if newer:
                    n_upd[0] += 1
                    log(f"[插件] {r['folder']}：有新版本 {c['version'] or '?'} → {latest}（注册表）\n")
            except Exception as e:
                s = {"error": f"注册表查询失败：{e}", "checked": time.strftime("%H:%M")}
                log(f"[插件] {r['folder']}：注册表查询失败（{e}）\n")
            self._ext_updates[key] = s
            self._emit("ext", "update_status", rel=r["rel"], update=s)

        try:
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(one, repos))
            log("\n[插件] 已取消\n" if self._ext_cancel else
                f"\n[插件] 检查完成：{n_upd[0]} 个插件有更新\n")
            self._emit("ext", "done")
        finally:
            self._emit("ext", "state", running=False)

    self._emit("ext", "state", running=True)
    self._ext_thread = self._spawn(work, name="ext-check")
    return {"ok": True}


def _api_ext_switch(self, rels, target=None, iid=None):
    """
    切换插件版本。rels: 一个或多个插件目录（相对插件目录）；target 见 vm.switch，
    缺省 = 更新到最新。批量「全部更新」时跳过固定了版本的插件。
    ComfyUI 节点换完版本会重装依赖（ComfyUI 不会自己装），Forge 扩展的依赖
    由 WebUI 下次启动时自己装。
    """
    cfg, info, comfy_dir, git_exe, err = _ext_task_guard(self, iid)
    if err:
        return {"ok": False, "error": err}
    if isinstance(rels, str):
        rels = [rels]
    target = target or {"kind": "latest"}
    batch = len(rels) > 1
    repos = [p for p in (_ext_resolve_repo(info, r) for r in rels or []) if p]
    if not repos:
        return {"ok": False, "error": "没有选中要更新的插件"}
    comfy = info["kind"] == "comfyui"
    if comfy and info["running"]:
        return {"ok": False, "error": f"「{info['name']}」正在运行。节点换版本后要重装依赖，"
                                      "运行中文件被占用会失败——请先停止这个实例。"}
    self._ext_cancel = False

    def work():
        log = lambda t: self._emit("ext", "log", text=t)
        run = lambda p, a, c, e, t: _ext_run_cmd(self, p, a, c, e, t)
        env = _ext_env(cfg, info)
        sources = _gh_sources(cfg, lambda m: log(m + "\n"))
        py = cm.comfy_python(cfg, info["root"]) if comfy else None
        ok = fail = 0
        try:
            for repo in repos:
                if self._ext_cancel:
                    break
                name = os.path.basename(repo)
                local = vm.local_info(git_exe, repo, env, with_dirty=False)
                if not local.get("is_git"):
                    cnr = plreg.read_cnr(repo) if comfy else None
                    if not cnr:
                        log(f"\n[插件] {name}：不是 git 安装的（zip 解压的），没法用这里更新\n")
                        continue
                    want = target.get("version") if target.get("kind") == "cnr" else None
                    log(f"\n[插件] ===== {name}（注册表版 {cnr['version'] or '?'}）=====\n")
                    res = _cnr_install(self, cfg, info, comfy_dir, cnr["id"], want, repo, log, run, env,
                                       sources, current=cnr["version"])
                    if res.get("ok"):
                        ok += 1
                        self._ext_updates.pop(os.path.normcase(repo), None)
                    else:
                        fail += 1
                        log(f"[插件] {name}：{res.get('error')}\n")
                    continue
                if batch and not local.get("branch"):
                    log(f"\n[插件] {name}：固定在 {local.get('short')}，批量更新跳过（要更新请单独点它的「版本」）\n")
                    continue
                log(f"\n[插件] ===== {name} =====\n")
                res = vm.switch(run, git_exe, repo, target, local.get("remote"), sources, log, env,
                                backup_root=os.path.join(VERSION_BACKUP_DIR, "plugins", name),
                                cancelled=lambda: self._ext_cancel)
                if not res.get("ok"):
                    fail += 1
                    log(f"[插件] {name}：{res.get('error')}\n")
                    continue
                ok += 1
                self._ext_updates.pop(os.path.normcase(repo), None)
                if res.get("unchanged"):
                    continue
                vm.record_history(VERSION_HISTORY_PATH, repo, res["from"], vm.version_label(local))
                log(f"[插件] {name}：{res['from'][:7]} → {res['to'][:7]}\n")
                if comfy and not self._ext_cancel:
                    bad = comfy_nodes.install_node_deps(
                        repo, comfy_dir, py, run, log, env, lambda: self._ext_cancel,
                        sources, _pip_mirror_argsets(cfg))
                    if bad:
                        log(f"[插件] {name}：有依赖没装上：{'、'.join(bad)}\n")
            if self._ext_cancel:
                log("\n[插件] 已取消\n")
            else:
                log(f"\n[插件] 完成：成功 {ok} 个" + (f"，失败 {fail} 个" if fail else "") +
                    f"。重启 {'ComfyUI' if comfy else 'WebUI'} 后生效。\n")
            self._emit("ext", "done")
        finally:
            self._ext_proc = None
            self._emit("ext", "state", running=False)

    self._emit("ext", "state", running=True)
    self._ext_thread = self._spawn(work, name="ext-switch")
    return {"ok": True}


# ---------------------------------------------------------- 注册表 / 搜索 / 按地址装 / 卸载 ----
def _pr_get_json(self, url, timeout=20):
    """插件管理联网查询：GitHub 上的文件走加速代理，注册表（api.comfy.org）直接请求"""
    if "githubusercontent.com" in url or "//github.com/" in url:
        data = api_diag._diag_fetch_json(self, url)
        if data is None:
            raise RuntimeError("GitHub 直连和加速地址都没连上")
        return data
    import requests
    r = requests.get(url, timeout=timeout, headers={"User-Agent": "WWY-Launcher"})
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}")
    return r.json()


def _pr_download(self, url, log, cancelled=lambda: False):
    """下载注册表的 zip（几百 KB 到几十 MB），每 20% 报一次进度"""
    import requests
    with requests.get(url, timeout=(15, 60), stream=True, headers={"User-Agent": "WWY-Launcher"}) as r:
        if r.status_code != 200:
            raise RuntimeError(f"下载失败：HTTP {r.status_code}")
        total = int(r.headers.get("content-length") or 0)
        buf, got, mark = io.BytesIO(), 0, 0.2
        for chunk in r.iter_content(256 * 1024):
            if cancelled():
                raise RuntimeError("已取消")
            buf.write(chunk)
            got += len(chunk)
            if total and got / total >= mark:
                log(f"  已下载 {got * 100 // total}%（{got / 1048576:.1f} / {total / 1048576:.1f} MB）\n")
                mark += 0.2
        return buf.getvalue()


def _cnr_install(self, cfg, info, comfy_dir, node_id, version, dest, log, run, env, sources, current=None):
    """装 / 换注册表版节点：下 zip → 整包替换（旧版挪到备份）→ 装依赖。version 为空 = 最新"""
    get = lambda u: _pr_get_json(self, u)
    try:
        url, ver = plreg.registry_download_url(get, node_id, version)
    except Exception as e:
        return {"ok": False, "error": f"查不到下载地址：{e}"}
    if current and ver == current:
        log(f"[插件] 已经是 {ver}，不用换\n")
        return {"ok": True, "unchanged": True}
    log(f"[插件] 下载 {node_id} {ver}：{url}\n")
    try:
        data = _pr_download(self, url, log, lambda: self._ext_cancel)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = os.path.join(VERSION_BACKUP_DIR, "plugins", os.path.basename(dest), f"{current or 'old'}-{stamp}")
        n = plreg.install_zip(data, dest, backup_dir=backup if os.path.isdir(dest) else None,
                           log=lambda m: log("[插件] " + m))
    except Exception as e:
        return {"ok": False, "error": str(e)}
    log(f"[插件] 已解压 {n} 个文件 → {dest}\n")
    if not self._ext_cancel:
        bad = comfy_nodes.install_node_deps(dest, comfy_dir, cm.comfy_python(cfg, info["root"]), run, log, env,
                                            lambda: self._ext_cancel, sources, _pip_mirror_argsets(cfg))
        if bad:
            log(f"[插件] 有依赖没装上：{'、'.join(bad)}\n")
    log(f"[插件] {node_id}：{(current + ' → ') if current else ''}{ver}\n")
    return {"ok": True, "version": ver}


def _ext_installed_keys(info):
    """已装插件的特征（判断搜索结果是不是已经装了）：仓库地址、文件夹名、注册表 id"""
    slugs, keys, ids = set(), set(), set()
    for r in vm.scan_repos(info.get("target_dir")):
        if r["slug"]:
            slugs.add(r["slug"])
        keys.add(r["key"])
        c = None if r["is_git"] else plreg.read_cnr(r["path"])
        if c:
            ids.add(c["id"])
    return slugs, keys, ids


def _search_index(self, query, comfy):
    q = (query or "").strip()
    if not q:
        return {"ok": False, "error": "输入插件名字、关键词，或者粘贴 GitHub 地址"}
    url = plreg.normalize_git_url(q)
    if url:
        return {"ok": True, "url": url, "folder": plreg.repo_folder(url), "items": []}
    try:
        if comfy:
            items = plreg.registry_search(lambda u: _pr_get_json(self, u), q)
        else:
            idx = plreg.load_forge_index(os.path.join(APP_DIR, "launcher_data", "ext_index_webui.json"),
                                      lambda u: _pr_get_json(self, u))
            items = plreg.search_items(idx, q)
    except Exception as e:
        src = "ComfyUI 注册表（api.comfy.org）" if comfy else "WebUI 扩展索引（GitHub）"
        return {"ok": False, "error": f"搜索失败：连不上{src}（{e}）。也可以直接粘贴插件的 GitHub 地址安装"}
    return {"ok": True, "items": items, "comfy": comfy,
            "source": "ComfyUI 注册表" if comfy else "WebUI 扩展索引"}


def _api_ext_search(self, query, iid=None):
    """
    插件管理页的「安装新插件」：粘贴的是 git 地址就直接返回地址；否则联网搜索——
    ComfyUI 搜 Comfy 注册表（和 Manager 同一个源），WebUI 搜 A1111 官方扩展索引
    """
    cfg, info, comfy_dir = _ext_target(self, iid)
    comfy = info["kind"] == "comfyui"
    response = _search_index(self, query, comfy)
    if not response.get("items"):
        return response
    items = response["items"]
    slugs, keys, ids = _ext_installed_keys(info)
    for it in items:
        u = it.get("url") or ""
        it["installed"] = bool((it.get("id") and it["id"].lower() in ids) or (u and vm.repo_slug(u) in slugs)
                               or (u and vm.folder_key(vm.repo_name(u)) in keys)
                               or (it.get("id") and vm.folder_key(it["id"]) in keys))
    return {"ok": True, "items": items, "comfy": comfy,
            "source": "ComfyUI 注册表" if comfy else "WebUI 扩展索引"}


def _api_ext_install_url(self, url, iid=None, name=None):
    """按 git 地址装任意插件（不在推荐清单里的）"""
    u = plreg.normalize_git_url(url)
    if not u:
        return {"ok": False, "error": "地址不对：要是 https://github.com/作者/仓库 这样的 git 地址"}
    cfg, info, _cd = _ext_target(self, iid)
    folder = plreg.repo_folder(u)
    if info.get("target_dir") and os.path.exists(os.path.join(info["target_dir"], folder)):
        return {"ok": False, "error": f"插件目录里已经有「{folder}」了"}
    label = (name or "").strip() or folder
    if info["kind"] == "comfyui":
        node = {"id": "url:" + (vm.repo_slug(u) or folder), "name": label,
                "url": u if u.endswith(".git") or not u.startswith("http") else u + ".git", "folder": folder}
        return _api_ext_install(self, [], iid, nodes=[node])
    return _api_ext_install(self, [], iid, extra=[(label, u, folder)])


def _api_ext_install_registry(self, node_id, iid=None, url=None, name=None):
    """从 Comfy 注册表装新节点（和 Manager 一样下 zip，不用连 GitHub）；注册表下不了时退回 git clone"""
    cfg, info, comfy_dir, git_exe, err = _ext_task_guard(self, iid)
    if err:
        return {"ok": False, "error": err}
    if info["kind"] != "comfyui":
        return {"ok": False, "error": "注册表只有 ComfyUI 节点"}
    if info["running"]:
        return {"ok": False, "error": f"「{info['name']}」正在运行。装节点要往它的 Python 环境里装依赖，"
                                      "运行中文件被占用会失败——请先停止这个实例。"}
    nid = re.sub(r"[^\w.\-]", "_", str(node_id or "")).strip("._")
    if not nid:
        return {"ok": False, "error": "节点 id 不对"}
    dest = os.path.join(info["target_dir"], nid)
    if os.path.exists(dest):
        return {"ok": False, "error": f"插件目录里已经有「{nid}」了"}
    self._ext_cancel = False

    def work():
        log = lambda t: self._emit("ext", "log", text=t)
        run = lambda p, a, c, e, t: _ext_run_cmd(self, p, a, c, e, t)
        env = _ext_env(cfg, info)
        failed = []
        try:
            log(f"\n[插件] 安装 {name or nid}（ComfyUI 注册表）到：{info['target_dir']}\n")
            os.makedirs(info["target_dir"], exist_ok=True)
            sources = _gh_sources(cfg, lambda m: log(m + "\n"))
            res = _cnr_install(self, cfg, info, comfy_dir, nid, None, dest, log, run, env, sources)
            if not res.get("ok") and not self._ext_cancel and url and plreg.normalize_git_url(url):
                log(f"[插件] 注册表没装上（{res.get('error')}），改用 git 从源码仓库装 ...\n")
                u = plreg.normalize_git_url(url)
                node = {"id": "url:" + nid, "name": name or nid, "folder": plreg.repo_folder(u),
                        "url": u if u.endswith(".git") else u + ".git"}
                r2 = comfy_nodes.install([node], comfy_dir, cm.comfy_python(cfg, info["root"]), git_exe,
                                         run=run, log=log, env=env, cancelled=lambda: self._ext_cancel,
                                         gh_sources=sources, pip_mirror_argsets=_pip_mirror_argsets(cfg))
                res = {"ok": bool(r2["ok"] or r2["skipped"]),
                       "error": "；".join(f"{a}：{b}" for a, b in r2["failed"])}
            if self._ext_cancel:
                log("\n[插件] 已取消\n")
            elif res.get("ok"):
                log("\n[插件] 安装完成，重启 ComfyUI 后新节点生效。\n")
            else:
                failed.append(name or nid)
                log(f"\n[插件] 安装失败：{res.get('error')}\n")
            self._emit("ext", "done", failed=failed)
        except Exception as e:
            log(f"\n[插件] 安装中途出错：{e}\n{traceback.format_exc()[-1200:]}\n")
            self._emit("ext", "done", failed=[name or nid], error=str(e))
        finally:
            self._ext_proc = None
            self._emit("ext", "state", running=False)

    self._emit("ext", "state", running=True)
    self._ext_thread = self._spawn(work, name="ext-registry")
    return {"ok": True}


def _api_ext_uninstall(self, rel, iid=None):
    """卸载：整个插件文件夹放进回收站（想要回来去回收站还原）。实例运行中不让删"""
    if _ext_busy(self):
        return {"ok": False, "error": "已有插件任务在进行中，等它结束再操作"}
    cfg, info, _cd = _ext_target(self, iid)
    p = _ext_resolve_repo(info, rel)
    if not p:
        return {"ok": False, "error": "插件目录不存在（可能刚被改过），请刷新"}
    if info["running"]:
        return {"ok": False, "error": f"「{info['name']}」正在运行，插件文件被占用，请先在「一键启动」页停止它再卸载"}
    if not ml.send_to_trash(p):
        return {"ok": False, "error": "没能放进回收站（文件被占用？）。可以点「目录」手动删除"}
    self._ext_updates.pop(os.path.normcase(p), None)
    if info["kind"] != "comfyui":
        try:
            _webui_set_ext_disabled(info["root"], os.path.basename(p), False)
        except (OSError, ValueError):
            pass
    self._emit("ext", "log", text=f"\n[插件] 已卸载 {os.path.basename(p)}（在回收站里可以还原）\n")
    return {"ok": True}


def _api_ext_replace(self, name, iid=None):
    """
    已装的是另一个分支 / 别人分叉的版本时换成推荐版本：旧文件夹整个挪到
    launcher_data/version_backup/replaced/ 下（想回去可以挪回来），再装推荐版。
    """
    cfg, info, comfy_dir, git_exe, err = _ext_task_guard(self, iid)
    if err:
        return {"ok": False, "error": err}
    if info["kind"] == "comfyui":
        return {"ok": False, "error": "ComfyUI 节点请在 ComfyUI-Manager 里换版本"}
    entry = next((e for e in _ext_entries(cfg.get("webui_branch", "neo2")) if e["name"] == name), None)
    if not entry:
        return {"ok": False, "error": "这个分支没有该扩展"}
    hits = _ext_match(entry, vm.scan_repos(info["target_dir"]))
    if not hits:
        return {"ok": False, "error": "没有找到已安装的旧版本"}
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest_root = os.path.join(VERSION_BACKUP_DIR, "replaced", stamp)
    moved = []
    for h in hits:
        try:
            os.makedirs(dest_root, exist_ok=True)
            shutil.move(h["path"], os.path.join(dest_root, h["folder"]))
            moved.append(h["folder"])
        except OSError as e:
            return {"ok": False, "error": f"移走旧版本「{h['folder']}」失败（{e}）。"
                                          "WebUI 正在运行的话请先停止。"}
    self._emit("ext", "log", text=f"\n[插件] 旧版本 {'、'.join(moved)} 已移到 {dest_root}\n")
    return _api_ext_install(self, [name], iid)


def _api_ext_toggle(self, rel, enable, iid=None):
    """
    启用 / 停用一个已装插件。
    WebUI：写 config.json 的 disabled_extensions（和 WebUI 自己「扩展」页的勾选是同一个东西）；
           以前用文件夹 .disabled 后缀 / .disabled/ 目录停用的，启用时挪回来。
    ComfyUI：文件夹改名 xxx.disabled（ComfyUI 跳过这类目录，ComfyUI-Manager 也认）；
           启用时去掉后缀，Manager 挪进 .disabled/ 的（可能带 @版本号）也挪回来。
    实例运行中不让改：WebUI 退出时会把内存里的设置写回 config.json，ComfyUI 的节点文件正被占用。
    """
    if _ext_busy(self):
        return {"ok": False, "error": "已有插件任务在进行中，等它结束再操作"}
    cfg, info, _comfy_dir = _ext_target(self, iid)
    p = _ext_resolve_repo(info, rel)
    if not p:
        return {"ok": False, "error": "插件目录不存在（可能刚被改过），请刷新"}
    if info["running"]:
        return {"ok": False, "error": f"「{info['name']}」正在运行，请先在「一键启动」页停止它再开关插件"}
    base = info["target_dir"]
    parent, folder = os.path.split(p)
    in_dd = os.path.normcase(parent) == os.path.normcase(os.path.join(base, ".disabled"))
    suffixed = folder.lower().endswith(".disabled")

    def move(dst):
        if os.path.exists(dst):
            raise OSError(f"「{os.path.basename(dst)}」已经存在，同一个插件装了两份，请先手动删掉一份")
        os.rename(p, dst)

    try:
        if enable:
            if in_dd or suffixed:
                name = folder[:-len(".disabled")] if suffixed else folder
                if in_dd:
                    name = name.split("@", 1)[0] or name
                move(os.path.join(base, name))
                folder = name
            if info["kind"] != "comfyui":
                _webui_set_ext_disabled(info["root"], folder, False)
        elif info["kind"] == "comfyui":
            if not (in_dd or suffixed):
                move(p + ".disabled")
        else:
            _webui_set_ext_disabled(info["root"], folder, True)
    except (OSError, ValueError) as e:
        return {"ok": False, "error": f"操作失败：{e}"}
    return {"ok": True, "restart": True}


def _webui_set_ext_disabled(root, folder, disabled):
    """改 WebUI config.json 里的 disabled_extensions（扩展名就是文件夹名）"""
    path = os.path.join(root, "config.json")
    data = {}
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)   # 读不了就报错，绝不能拿空配置覆盖用户的设置
        if not isinstance(data, dict):
            raise ValueError("WebUI 的 config.json 格式不对")
    names = [n for n in (data.get("disabled_extensions") or []) if str(n).lower() != folder.lower()]
    if disabled:
        names.append(folder)
    data["disabled_extensions"] = names
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4, ensure_ascii=False)
    os.replace(tmp, path)


def _api_ext_open_dir(self, rel=None, iid=None):
    cfg, info, _ = _ext_target(self, iid)
    p = _ext_resolve_repo(info, rel) if rel else info.get("target_dir")
    if not rel and p and not os.path.isdir(p) and info.get("root") and os.path.isdir(info["root"]):
        # 刚部署好的 WebUI 还没有 extensions 文件夹（第一次装插件才建），直接建出来再打开
        try:
            os.makedirs(p, exist_ok=True)
        except OSError as e:
            return {"ok": False, "error": f"插件目录建不出来：{e}"}
    if not p or not os.path.isdir(p):
        return {"ok": False, "error": f"插件目录不存在：{p or '（实例还没设置根目录）'}"}
    try:
        os.startfile(p)  # noqa: S606  # 本机插件目录
    except OSError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True}


# 挂到 LauncherApi 上的方法：前端的 window.pywebview.api.<名字> → 这里的函数（launcher_api/__init__.py 统一挂）
API = {
    "ext_list": _api_ext_list,
    "ext_install": _api_ext_install,
    "ext_repo_versions": _api_ext_repo_versions,
    "ext_check_updates": _api_ext_check_updates,
    "ext_switch": _api_ext_switch,
    "ext_replace": _api_ext_replace,
    "ext_open_dir": _api_ext_open_dir,
    "ext_toggle": _api_ext_toggle,
    "ext_search": _api_ext_search,
    "ext_install_url": _api_ext_install_url,
    "ext_install_registry": _api_ext_install_registry,
    "ext_uninstall": _api_ext_uninstall,
}
