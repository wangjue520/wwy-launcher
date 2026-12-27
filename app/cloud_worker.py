"""Runs via SSH on a Linux instance. Python standard library only, one JSON request per process."""
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.request

FORGE = Path("/root/wwy-forge")
COMFY_ENV = Path("/root/wwy-env")
SPEED_ROOT = Path("/tmp")
REV = "48805ea75a82b34955ea5f69748ed436a54febd4"
LOG = Path("/root/wwy-launch.log")
FORGE_LOCK = Path("/tmp/wwy-neo.lock")


def performance():
    # The host may report far more RAM than this container is allowed to use.
    values = {"gpu":False}
    try:
        args=["nvidia-smi","--query-gpu=temperature.gpu,utilization.gpu,memory.used,memory.total",
              "--format=csv,noheader,nounits"]
        row=subprocess.check_output(args,timeout=3,stderr=subprocess.DEVNULL,text=True).splitlines()[0]
        for key,raw in zip(("gpu_temp","gpu_util","vram_used","vram_total"),row.split(",")):
            if raw.strip().isdigit():
                values[key]=int(raw)
        values["gpu"]="gpu_util" in values or "vram_total" in values
    except Exception:
        pass
    try:
        data={l.split(":")[0]:int(l.split()[1]) for l in Path("/proc/meminfo").read_text().splitlines()}
        total=data["MemTotal"]*1024
        used=total-data["MemAvailable"]*1024
        for limit,current in (("memory.max","memory.current"),("memory/memory.limit_in_bytes","memory/memory.usage_in_bytes")):
            try:
                root=Path("/sys/fs/cgroup")
                cap=int((root/limit).read_text())
                if 0 < cap < total:
                    used=int((root/current).read_text())
                    total=cap
                    break
            except (OSError,ValueError):
                continue
        values.update(ram_used=used>>20,ram_total=total>>20)
    except (OSError,ValueError,KeyError):
        pass
    return values


def emit(**data):
    print(json.dumps(data), flush=True)


def probe(port, kind):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        c.request("GET", "/system_stats" if kind == "comfy" else "/")
        r = c.getresponse()
        if kind == "comfy":
            return r.status == 200 and "system" in json.loads(r.read(524288))
        body = r.read(65536).lower()
        tokens = (b"wwy", b"lora", "训练器".encode()) if kind == "trainer" else (b"gradio", b"stable diffusion")
        return r.status in (200, 302, 401) and any(x in body for x in tokens)
    except Exception:
        return False
    finally:
        c.close()


def forge_paths(root):
    """Neo uses output/, legacy Forge commonly uses outputs/. Prefer the actual checkout."""
    def source(path):
        try:
            return (root/path).read_text(encoding="utf-8",errors="replace")[:262144]
        except OSError:
            return ""
    args = source("backend/args.py") + source("modules/cmd_args.py")
    branch = ("neo2" if "--gpu-only" in args or "--reserve-vram" in args else
              "neo" if "--always-low-vram" in args else None)
    match = re.search(r"""default_output_dir\s*=.*?["'](outputs?)["']""",source("modules/paths_internal.py"))
    name = match[1] if match else ("output" if branch == "neo2" else "outputs")
    alternate = "outputs" if name == "output" else "output"
    if not match and (root/alternate).is_dir() and not (root/name).is_dir():
        name = alternate
    output = root/name
    try:
        override = json.loads(source("config.json")).get("outdir_samples")
        if isinstance(override, str) and override.strip():
            candidate = (root/override).resolve()
            if root.resolve() in candidate.parents:
                output = candidate
    except (ValueError, AttributeError, OSError):
        pass
    return branch, str(output)


def _dependency_phase(tail):
    lines = re.sub(r"\x1b\[[0-9;]*[mK]", "", tail).splitlines()
    for line in reversed(lines[-12:]):
        match = re.search(r"^\s*(?:Downloading|Collecting|Installing|Building|Downloaded)\s+([\w.-]+)", line, re.I)
        if not match:
            continue
        name = re.split(r"-\d", match[1])[0][:60]
        if name.lower() in ("https", "http", "collected", "packages"):
            return "正在安装依赖"
        size = re.search(r"(\d+(?:\.\d+)?)\s*([KMGT]i?B)\b", line, re.I)
        return "正在安装依赖 · "+name+(" "+size[1]+" "+size[2] if size else "")
    if re.search(r"(?:Installing collected packages|Prepared \d+ packages|(?:pip|uv) install)", "\n".join(lines[-6:])):
        return "正在安装依赖"
    return ""


def _forge_error(tail):
    """Extract diagnostics, never arbitrary log lines or argument values."""
    for line in reversed(tail.splitlines()):
        if "error: unrecognized arguments:" in line:
            args = line.split("error: unrecognized arguments:", 1)[1]
            flags = re.findall(r"(?<!\S)--[a-zA-Z][\w-]{0,63}(?=[=\s]|$)", args)
            return "unrecognized arguments" + (": " + " ".join(flags[:6]) if flags else "")
        missing = re.search(r"No module named '([\w.]+)'", line)
        if missing:
            return "缺少依赖 " + missing[1][:100]
        if re.search("HASHES|incomplete-download|ReadTimeout|ConnectionError", line):
            return "依赖下载中断或校验失败"
        for known in ("Address already in use", "CUDA out of memory", "No space left on device",
                      "CUDA driver version is insufficient", "ImportError: cannot import name"):
            if known.lower() in line.lower():
                return known
    return ""


PROC = Path("/proc")
ENTRY = {"comfy": "main.py", "webui": "launch.py", "trainer": "app/main.py"}


def _entry(args, cwd, kind):
    """Only accept the interpreter's script, never a script passed as data or to -c."""
    if not args or not re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", Path(args[0]).name.lower()):
        return None
    i = 1
    while i < len(args) and args[i].startswith("-"):
        flag = args[i]
        if flag == "--":
            i += 1
            break
        if flag in ("-W", "-X"):
            i += 2
        elif re.fullmatch(r"-[bBdEhiIOPqRsSuvVx]+|-[WX].+", flag):
            i += 1
        else:
            return None
    marker = Path(ENTRY[kind])
    if i >= len(args) or Path(args[i]).name != marker.name:
        return None
    script = (cwd/args[i]).resolve()
    if len(script.parents) < len(marker.parts):
        return None
    root = script.parents[len(marker.parts)-1]
    if script != root/marker or not script.is_file() or (kind == "comfy" and not (root/"comfy").is_dir()):
        return None
    return root, i


def _identity(proc):
    # A command name in stat can itself contain spaces and parentheses.
    fields = (proc/"stat").read_text(errors="replace").rsplit(")", 1)[1].split()
    return int(fields[1]), fields[19], fields[0]


def _processes():
    rows = {}
    for proc in PROC.glob("[0-9]*"):
        try:
            parent, birth, state = _identity(proc)
            if state in ("Z", "X"):
                continue
            args = (proc/"cmdline").read_bytes().decode(errors="replace").rstrip("\0").split("\0")
            cwd = (proc/"cwd").resolve(strict=True)
            if args[0]:
                rows[int(proc.name)] = (parent, birth, args, cwd)
        except (OSError, ValueError, IndexError, RuntimeError):
            continue
    return rows


BRIDGE_DIRS = (Path.home()/".wwy/comfy", Path("/root/.wwy/comfy"), Path("/tmp/.wwy-comfy"))
BRIDGE_ROLES = ("models", "plugins", "output", "input", "Checkpoint", "DiffusionModel", "TextEncoder",
                "LoRA", "ControlNet", "Embedding", "VAE", "Upscaler")


def bridges():
    """装了桥接插件的 ComfyUI 自己写下的目录 / 端口 / Python；进程已经不在的不算"""
    found = {}
    for folder in dict.fromkeys(BRIDGE_DIRS):
        for file in sorted(folder.glob("[0-9]*.json")):
            try:
                row = json.loads(file.read_text(encoding="utf-8"))
                pid, root = int(row["pid"]), Path(row["root"])
                paths = {k: v for k, v in row["paths"].items() if k in BRIDGE_ROLES and isinstance(v, str)
                         and v.startswith("/") and ".." not in v.split("/")}
                argv = [str(a) for a in row["argv"]]
                if row["format"] == 1 and root.is_absolute() and root.is_dir() and _alive(pid, row["birth"]):
                    found[pid] = dict(pid=pid, root=root, port=int(row["port"]), paths=paths,
                                      python=str(row["python"]), argv=argv, cwd=str(row["cwd"]))
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
    return list(found.values())


def _pick_bridge(req):
    rows = bridges() if req["kind"] == "comfy" else []
    if req.get("root"):
        want = Path(req["root"]).resolve()
        rows = [r for r in rows if r["root"].resolve() == want]
    if req.get("port"):
        rows = [r for r in rows if r["port"] == int(req["port"])] or rows
    # 开着好几个时，先要能访问的那个
    return next((r for r in rows if len(rows) > 1 and probe(r["port"], "comfy")), rows[0] if rows else None)


def find_comfy(top=Path("/"), depth=6, limit=8, seconds=6):
    """按文件特征找 ComfyUI（文件夹不一定叫 ComfyUI）；不进系统目录、模型和 Python 库"""
    skip = {"proc", "sys", "dev", "run", "boot", "lib", "lib64", "usr", "bin", "sbin", "etc", "var", "site-packages",
            "node_modules", "models", "custom_nodes", "__pycache__", "pkgs", ".git", ".cache", ".xgcos"}
    end, found, level = time.monotonic()+seconds, [], [Path(top)]
    for _ in range(depth+1):
        below = []
        for folder in level:
            if time.monotonic() > end or len(found) >= limit:
                return found
            try:
                with os.scandir(folder) as rows:
                    names = {r.name: r for r in rows}
                if {"main.py", "folder_paths.py", "comfy"} <= names.keys():
                    found.append(folder)
                    continue
                below += [folder/n for n, r in names.items() if n not in skip and r.is_dir(follow_symlinks=False)]
            except OSError:
                continue
        level = below
    return found


def _protected(args):
    names = [Path(arg).name.lower() for arg in args[:4]]
    return any(x.startswith(("sshd", "jupyter", "ipykernel", "cloud_worker.py")) for x in names)


def _wrapper(args, cwd, root):
    if Path(args[0]).name not in ("bash", "sh", "dash") or len(args) < 2:
        return False
    path = (cwd/args[1]).resolve()
    # 和 path 用同一个盘符解析（云端是 Linux，没区别；Windows 上跑测试时不会因盘符不同而判错）
    return (path == root/"webui.sh" or path.parent == (cwd/"/scripts/start.d").resolve()
            or (path.parent == root and path.name in ("start.sh", "launch.sh", "run.sh")))


def _targets(rows, kind, root):
    protected = {0, 1}
    pid = os.getpid()
    while pid not in protected:
        protected.add(pid)
        if pid not in rows:
            break
        pid = rows[pid][0]
    children = {}
    seeds, ports = set(), set()
    for pid, (parent, _, args, cwd) in rows.items():
        children.setdefault(parent, set()).add(pid)
        if _protected(args):
            protected.add(pid)
        if pid in protected:
            continue
        entry = _entry(args, cwd, kind)
        if entry and entry[0] == root:
            seeds.add(pid)
            match = re.search(r"(?:^| )--port[= ](\d+)(?: |$)", " ".join(args[entry[1]+1:]))
            if match:
                ports.add(int(match[1]))
    for row in bridges() if kind == "comfy" else ():      # 用包装脚本启动的，从命令行认不出来
        if row["root"].resolve() == root and row["pid"] in rows and row["pid"] not in protected:
            seeds.add(row["pid"])
            ports.add(row["port"])
    if len(ports) > 1:
        raise ValueError("同一目录有多个应用端口，已停止重启，请先核对进程")
    selected = set(seeds)
    for seed in seeds:
        child = seed
        parent = rows[child][0]
        while parent in rows and parent not in protected | selected:
            above, _, args, cwd = rows[parent]
            # Do not walk up to an interactive shell or a shared service supervisor.
            if children[parent] != {child} or not _wrapper(args, cwd, root):
                break
            selected.add(parent)
            child, parent = parent, above
    todo = list(seeds)
    while todo:
        for child in children.get(todo.pop(), ()):
            if child in selected or child in protected:
                continue
            _, _, args, cwd = rows[child]
            if root != cwd and root not in cwd.parents:
                continue
            if any(_entry(args, cwd, k) for k in ENTRY):
                continue  # another application, including nested installations
            selected.add(child)
            todo.append(child)
    return {pid: rows[pid][1] for pid in sorted(selected)}, ports


def _alive(pid, birth):
    try:
        _, current, state = _identity(PROC/str(pid))
        return current == birth and state not in ("Z", "X")
    except (FileNotFoundError, ProcessLookupError):
        return False


def _signal(pid, birth, sig):
    # Pin the identity before rechecking the start time. Never signal a process group.
    fd = None
    try:
        if hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"):
            fd = os.pidfd_open(pid)
        if not _alive(pid, birth):
            return False
        if fd is None:
            os.kill(pid, sig)
        else:
            signal.pidfd_send_signal(fd, sig)
        return True
    except ProcessLookupError:
        return False
    finally:
        if fd is not None:
            os.close(fd)


def _listening(ports):
    for table in (PROC/"net/tcp", PROC/"net/tcp6"):
        if table.exists():
            for row in table.read_text().splitlines()[1:]:
                fields = row.split()
                if fields[3] == "0A" and int(fields[1].split(":")[1], 16) in ports:
                    return True
    return False


def stop_app(req):
    kind = req["kind"]
    root = Path(req["root"])
    port = int(req["port"])
    if (kind not in ENTRY or not root.is_absolute() or not root.is_dir()
            or not 1 <= port <= 65535):
        raise ValueError("无法确认应用目录或端口")
    root = root.resolve()
    if (root == root.parent or not (root/ENTRY[kind]).is_file()
            or (kind == "comfy" and not (root/"comfy").is_dir())):
        raise ValueError("应用目录与类型不匹配")
    targets, ports = _targets(_processes(), kind, root)
    ports.add(port)
    start = time.monotonic()
    stopped = [p for p,b in targets.items() if _signal(p, b, signal.SIGTERM)]
    killed = []
    forced = False
    while True:
        remaining = {p:b for p,b in targets.items() if _alive(p,b)}
        elapsed = time.monotonic()-start
        if elapsed >= 15 and not forced:
            killed = [p for p,b in remaining.items() if _signal(p, b, signal.SIGKILL)]
            forced = True
        if not remaining and not _listening(ports):
            state = discover(dict(kind=kind, root=str(root), port=port))
            if not state["active"] and not state["port"]:
                return dict(stopped=stopped, killed=killed)
        if time.monotonic()-start >= 20:
            raise ValueError("应用进程或端口仍被占用，请检查镜像自启服务，未重复启动")
        time.sleep(.2)


def discover(req):
    kind = req["kind"]
    user_root = req.get("root")
    marker = ENTRY[kind]
    def valid(d):
        return (d / marker).is_file() and (kind != "comfy" or (d / "comfy").is_dir())
    roots = []
    ports = [req.get("port")] if req.get("port") else {
        "comfy": [8188, 8189, 7860], "webui": [7860], "trainer": [28100, 7860]}[kind]
    if user_root:
        roots.append(Path(user_root))
    active = False
    command = {}
    detected = {}
    args_match = False
    for proc in PROC.glob("[0-9]*"):
        try:
            args = (proc/"cmdline").read_bytes().decode(errors="replace").strip("\0").split("\0")
            cwd = (proc/"cwd").resolve()
            entry = _entry(args, cwd, kind)
            if not entry:
                continue
            d, script_index = entry
            if user_root and d != Path(user_root).resolve():
                continue
            if kind == "comfy" and not active:
                command = dict(command=args[script_index:], cwd=str(cwd))
                def arg_path(flag):
                    for i, a in enumerate(args):
                        if a == flag and i+1 < len(args):
                            return str((cwd/args[i+1]).resolve())
                        if a.startswith(flag+"="):
                            return str((cwd/a.split("=",1)[1]).resolve())
                    return ""
                base = arg_path("--base-directory")
                if base:
                    detected["models"] = base + "/models"
                    detected["plugins"] = base + "/custom_nodes"
                for group in ("output", "input"):
                    value = arg_path("--"+group+"-directory") or (base and base+"/"+group)
                    if value:
                        detected[group] = value
            roots.append(d)
            expected = req.get("expected")
            if expected:
                opts = args[script_index+1:]
                args_match = opts[:len(expected)] == expected
            active = True
            match = re.search(r"--port[= ](\d+)", " ".join(args))
            if match and not req.get("port"):
                ports.insert(0, int(match.group(1)))
            elif match and kind == "webui" and d == FORGE and match[1] == "7860":
                # A running start.d Forge can predate a custom port setting.
                ports.append(7860)
        except (OSError, ValueError):
            continue
    bridge = _pick_bridge(req)
    if bridge:
        # 插件是 ComfyUI 自己报的，比从命令行猜的准
        roots.insert(0, bridge["root"])
        detected = dict(bridge["paths"])
        if not req.get("port"):
            ports.insert(0, bridge["port"])
        expected = req.get("expected")
        args_match = bool(expected) and bridge["argv"][1:][:len(expected)] == expected
        active = True
    if not roots:
        if kind == "comfy":
            for parent in [Path("/root"), Path("/workspace"), Path("/opt"), Path("/home"), Path("/data"), Path("/mnt")]:
                for pattern in ("*", "*/*", "*/*/*"):
                    roots.extend(p for p in parent.glob(pattern) if "comfy" in p.name.lower() and valid(p))
                if roots:
                    break
            roots = roots or find_comfy()
        else:
            roots.append(FORGE if kind == "webui" else Path("/root/wwy-lora-trainer"))
    root = roots[0] if roots else None
    port = next((p for p in dict.fromkeys(ports) if probe(p, kind)), 0)
    if not port and not req.get("port") and kind != "webui":
        # Only inspect listening sockets belonging to this container, never network hosts.
        for table in ("/proc/net/tcp", "/proc/net/tcp6"):
            if not Path(table).exists():
                continue
            for row in Path(table).read_text().splitlines()[1:]:
                fields = row.split()
                p = int(fields[1].split(":")[1], 16)
                if fields[3] == "0A" and p in (6006, 8000, 8080, 8188, 8190, 7861, 8880, 28100, 7860) and p not in ports and probe(p, kind):
                    port = p
                    break
            if port:
                break
    result = dict(paths=detected, port=port, active=active, root=str(root) if root and valid(root) else "",
                  choices=list(dict.fromkeys(map(str, roots)))[:12])
    if root and valid(root):
        result["free"] = shutil.disk_usage(root).free
        result["args_match"] = args_match
        if kind == "comfy" and active:
            result["python"] = bridge["python"] if bridge else app_python(root, kind)
            result.update(dict(bridge=True, command=bridge["argv"], cwd=bridge["cwd"]) if bridge else command)
        if kind == "webui":
            result["webui_branch"], detected["output"] = forge_paths(root)
    if kind == "webui" and root == FORGE and not port:
        try:
            with LOG.open("rb") as f:
                f.seek(max(0, LOG.stat().st_size-5000))
                tail = f.read().decode(errors="replace")
            # Only return recognized phases, never raw logs with credentials.
            phase = "加载 Forge 和扩展" if active else "等待应用启动"
            error = "" if active else _forge_error(tail)
            if error:
                phase = error
            else:
                phase = _dependency_phase(tail) or phase
            result["phase"] = phase
        except OSError:
            pass
    if req.get("stats"):
        try:
            result["gpu"] = subprocess.check_output(["nvidia-smi", "--query-gpu=name,memory.used,memory.total,utilization.gpu,temperature.gpu",
                                                       "--format=csv,noheader"], timeout=4, text=True).strip()
        except Exception:
            result["gpu"] = ""
    return result


def setup_forge():
    if (FORGE/"launch.py").exists():
        return
    FORGE.mkdir(parents=True, exist_ok=True)
    if not (FORGE/".git").exists() and any(FORGE.iterdir()):
        raise ValueError("安装目录非空，请先检查 /root/wwy-forge")
    emit(progress="安装 Forge Neo · 获取固定版本源码")
    with LOG.open("ab") as log:
        for args in (["git", "init"], ["git", "fetch", "--depth", "1",
                    "https://github.com/Haoming02/sd-webui-forge-classic.git", REV],
                     ["git", "checkout", "--detach", REV]):
            subprocess.run(args, cwd=FORGE, stdout=log, stderr=log, check=True, timeout=360)


def _forge_command(root, argv, env):
    if (root/".wwy-ready").is_file():
        python = root/"venv-wwy/bin/python"
        if not python.is_file():
            raise ValueError("已安装的 WWY Forge 缺少 venv-wwy 解释器，请检查环境")
        cmd = [str(python), "launch.py", *argv]
        if "--skip-prepare-environment" not in cmd:
            cmd.append("--skip-prepare-environment")
        if (root/"extensions/ADetailer-Neo/preload.py").is_file() and "--ad-no-huggingface" not in cmd:
            cmd.append("--ad-no-huggingface")
        return cmd
    py = str(root/"venv/bin/python")
    if not Path(py).is_file():
        subprocess.run([sys.executable, "-m", "venv", str(root/"venv")], check=True, timeout=120,
                       stdout=subprocess.DEVNULL)
    env.update(PIP_INDEX_URL="https://pypi.tuna.tsinghua.edu.cn/simple", PIP_DEFAULT_TIMEOUT="120",
               PIP_RETRIES="5", PIP_RESUME_RETRIES="8")
    driver = subprocess.run(["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"],
                            capture_output=True, timeout=6, text=True).stdout.split(".")[0]
    env["TORCH_COMMAND"] = "pip install torch==2.11.0 torchvision==0.26.0"
    if not driver.isdigit() or int(driver) < 580:
        env["TORCH_COMMAND"] += " --index-url https://download.pytorch.org/whl/cu128"
    return [py, "launch.py", *argv]


def _try_forge_lock(lock):
    import fcntl  # Linux worker only
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def _launch_forge(root, port, argv, env):
    if root != FORGE:
        raise ValueError("只允许启动 WWY 管理的 Forge")
    with FORGE_LOCK.open("a") as lock:
        for attempt in range(11):
            acquired = _try_forge_lock(lock)
            # Also check after acquiring: the app may have started without flock.
            state = discover(dict(kind="webui", root=str(root), port=int(port)))
            if state["active"] or state["port"]:
                return dict(started=False)
            if acquired:
                break
            # start.d can be between flock and exec, or just exiting.
            if attempt < 10:
                time.sleep(0.2)
        else:
            raise ValueError("Forge 启动锁仍被占用，未检测到对应进程或服务，未重复启动")
        cmd = _forge_command(root, argv, env)
        # Inherit the same open file description. Closing our copy must NOT
        # unlock it while the child still owns the fd.
        with LOG.open("wb") as log:
            process = subprocess.Popen(cmd, cwd=root, env=env, pass_fds=(lock.fileno(),),
                                       start_new_session=True, stdin=subprocess.DEVNULL,
                                       stdout=log, stderr=log)
        return dict(started=True, pid=process.pid)


def thread_limits(quota=Path("/sys/fs/cgroup/cpu.max"), cores=None):
    """Cap native pools only when the container has less CPU time than visible cores."""
    if cores is None:
        try:
            cores = len(os.sched_getaffinity(0))
        except (AttributeError, OSError):
            cores = os.cpu_count() or 1
    quota = Path(quota)
    base = quota.parent
    try:
        used, period = quota.read_text().split()
    except (OSError, ValueError):
        # v1 can mount cpu alone or together with cpuacct.
        for folder in (base, base/"cpu", base/"cpu,cpuacct", base/"cpuacct,cpu"):
            try:
                used = (folder/"cpu.cfs_quota_us").read_text()
                period = (folder/"cpu.cfs_period_us").read_text()
                break
            except OSError:
                continue
        else:
            return {}
    try:
        used, period = int(used), int(period)
    except ValueError:  # includes v2 "max"
        return {}
    if used <= 0 or period <= 0 or used >= cores*period:
        return {}
    count = str(max(1, min(8, used//period)))
    return dict(OMP_NUM_THREADS=count, MKL_NUM_THREADS=count, OPENBLAS_NUM_THREADS=count, OMP_WAIT_POLICY="PASSIVE")


def launch(req):
    kind, root = req["kind"], Path(req["root"])
    port = str(req["port"] or {"comfy": 8188, "webui": 7860, "trainer": 28100}[kind])
    env = dict(os.environ, PYTHONUNBUFFERED="1", GRADIO_ANALYTICS_ENABLED="False")
    for key in ("COMMANDLINE_ARGS", "GRADIO_SERVER_NAME", "GRADIO_SERVER_PORT", "GRADIO_SHARE"):
        env.pop(key, None)
    for key, value in thread_limits().items():
        env.setdefault(key, value)
    argv = req.get("argv")
    if argv is None:  # Compatibility with older launcher requests.
        defaults = ["--listen", "127.0.0.1"] if kind == "comfy" else ["--api", "--skip-python-version-check"]
        argv = [*defaults, "--port", port, *req.get("flags", [])]
    if kind == "webui":
        return _launch_forge(root, port, argv, env)
    if kind == "comfy" and any(os.path.basename(a) == "wwy-comfy.sh" for _, _, args, _ in _processes().values()
                               for a in args[:3]):
        return dict(started=False)   # 镜像自带的启动脚本还在解压环境，它自己会启动，别再拉起一个
    py = req.get("python") if os.path.isfile(req.get("python") or "") else app_python(root, kind)
    cwd = root
    if kind == "comfy" and req.get("command"):            # 没改过启动参数：按镜像作者原来的命令重新启动
        args = list(req["command"])
        cwd = req.get("cwd") or root
    elif kind == "comfy":
        args = ["main.py", *argv]
    else:
        args = ["app/main.py", "--no-browser", "--port", port]
    with LOG.open("wb") as log:
        p = subprocess.Popen([py, *args], cwd=cwd, env=env,
                             start_new_session=True, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
    return dict(pid=p.pid)


RESTART = Path("/root/.wwy/restart.json")


def _serving(roots):
    """用包装脚本 / 改了名的 Python 启动的，_entry 认不出来：看哪个进程正在用这些目录 → {目录: 参数和工作目录}"""
    found = {}
    for pid, (_, _, args, cwd) in _processes().items():
        if pid == os.getpid() or _protected(args):
            continue
        for root in roots:
            if any(a.endswith("main.py") and (cwd/a).resolve() == root/"main.py" for a in args[1:]):
                found[root] = args, cwd
            elif cwd == root and Path(args[0]).name.startswith("python"):
                found.setdefault(root, (args, cwd))
    return found


def bridge_target(req):
    """这台机器上正在用的 ComfyUI 和它的 custom_nodes。分不清是哪一个时不猜，把几个目录交给用户选"""
    meta = discover(dict(req, kind="comfy"))
    marker = ENTRY["comfy"]
    roots = list(dict.fromkeys(Path(r).resolve() for r in meta["choices"]
                               if (Path(r)/marker).is_file() and (Path(r)/"comfy").is_dir()))
    if not roots:
        raise ValueError("没有找到 ComfyUI 文件夹")
    root, plugins = roots[0], meta["paths"].get("plugins") if meta["active"] else ""
    if not meta["active"] or (len(roots) > 1 and not meta.get("bridge")):
        serving = _serving(roots)
        if len(serving) == 1:
            root = next(iter(serving))
        elif len(roots) > 1:
            return meta, None, list(map(str, roots))
        if root in serving and not plugins:
            args, cwd = serving[root]
            for i, a in enumerate(args):
                if a.startswith("--base-directory"):
                    value = a.split("=", 1)[1] if "=" in a else "".join(args[i+1:i+2])
                    plugins = str((cwd/value).resolve()/"custom_nodes") if value else ""
    return meta, root, Path(plugins or root/"custom_nodes")


def bridge_install(req):
    """把桥接插件放进正在用的那个 custom_nodes。只写自己的文件夹，内容一样就不动"""
    import base64
    meta, root, folder = bridge_target(req)
    if root is None:
        return dict(choices=folder)
    dest = folder/"wwy_launcher_bridge"
    changed = False
    try:
        for name, data in req["files"].items():
            rel = Path(name)
            if rel.is_absolute() or ".." in rel.parts:
                raise ValueError("插件文件名无效")
            data, target = base64.b64decode(data), dest/rel
            if target.is_file() and target.read_bytes() == data:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(target.name + ".part")
            tmp.write_bytes(data)
            os.replace(tmp, target)
            changed = True
    except OSError as exc:
        raise ValueError("插件写不进 %s（%s）" % (folder, exc.strerror or type(exc).__name__))
    command = meta.get("command") or []
    result = dict(root=str(root), folder=str(folder), changed=changed, port=meta["port"], active=meta["active"],
                  loaded=bool(meta.get("bridge")), command=command, cwd=meta.get("cwd") or "",
                  python=meta.get("python") or "", blocked="--disable-all-custom-nodes" in command, busy=False)
    if meta["port"]:
        body, _ = _local_get(meta["port"], "/queue")
        try:
            queue = json.loads(body or b"")
            result["busy"] = bool(queue["queue_running"] or queue["queue_pending"])
        except (ValueError, KeyError, TypeError):
            result["busy"] = None    # 查不到队列：不知道有没有在跑图，不能当成空闲去重启
    return result


def _restart(req, wait=300):
    """停掉再启动，中间不需要任何人连着。新参数起不来，就按原来的命令恢复，免得把自己锁在外面"""
    port = int(req["port"])

    def note(state, **data):
        RESTART.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp = RESTART.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(id=req["id"], state=state, **data)))
        os.replace(tmp, RESTART)

    def up(pid, port):
        end = time.monotonic()+wait
        while time.monotonic() < end:
            if probe(port, req["kind"]):
                return True
            try:
                if os.waitpid(pid, os.WNOHANG)[0]:
                    return False
            except ChildProcessError:
                return False
            time.sleep(1)
        return False

    try:
        note("stopping")
        stop_app(dict(req, port=req.get("old_port") or port))
        note("launching")
        if up(launch(req)["pid"], port):
            return note("ready")
        old = req.get("original")
        if old and not req.get("command"):
            stop_app(req)
            again = dict(req, command=old, port=req.get("old_port") or port, cwd=req.get("original_cwd") or req.get("cwd") or "")
            if up(launch(again)["pid"], again["port"]):
                return note("ready", restored=True)
        note("failed", error="应用没有启动成功，请查看启动日志")
    except Exception as exc:
        note("failed", error=str(exc)[:200] if isinstance(exc, ValueError) else type(exc).__name__)


def relaunch(req):
    """经 ComfyUI 自己的网页通道连着时用：应用一停通道就断，所以交给一个独立进程做完"""
    if req.get("result"):
        try:
            row = json.loads(RESTART.read_text())
        except (OSError, ValueError):
            return {}
        return row if row.get("id") == req["id"] else {}
    sys.stdout.flush()
    pid = os.fork()
    if pid:
        os.waitpid(pid, 0)
        return dict(started=True)
    try:
        os.setsid()
        if os.fork():
            os._exit(0)
        null = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(null, fd)
        time.sleep(1.5)                       # 让这次应答先送回去
        _restart(req)
    finally:
        os._exit(0)



def verify(path, size, digest):
    if not path.stat().st_size or (size and path.stat().st_size != size):
        raise ValueError("文件大小不符")
    if digest:
        h = hashlib.sha256()
        with path.open("rb") as f:
            for block in iter(lambda: f.read(4 << 20), b""):
                h.update(block)
        if h.hexdigest() != digest.lower():
            raise ValueError("SHA-256 校验不通过")


def unpack_files(req):
    """多文件打包上传的云端一半：拆进目标目录，逐个核对 sha256；已有相同的跳过，同名不同的不覆盖"""
    import zipfile
    stage, target = Path(req["stage"]), Path(req["dir"])
    want = {}
    for name, size, sha in req["files"]:
        if (not isinstance(name, str) or not name or name in (".", "..") or "/" in name or "\\" in name
                or name.startswith(".wwy-") or not re.fullmatch("[0-9a-f]{64}", str(sha))):
            raise ValueError("打包清单无效")
        want[name] = (int(size), sha)
    saved, skipped, conflicts = [], [], []
    try:
        if stage.is_symlink() or not stage.is_file():
            raise ValueError("没有找到上传的包")
        target.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(stage) as archive:
            members = archive.infolist()
            if sorted(m.filename for m in members) != sorted(want):
                raise ValueError("包里的文件和清单对不上")
            for n, member in enumerate(members):
                size, sha = want[member.filename]
                dest = target/member.filename
                if dest.exists() or dest.is_symlink():
                    try:
                        verify(dest, size, sha)
                        skipped.append(member.filename)
                    except (ValueError, OSError):
                        conflicts.append(member.filename)
                    continue
                part = target/(".wwy-" + sha + ".unpack")
                part.unlink(missing_ok=True)
                try:
                    with archive.open(member) as src, part.open("xb") as dst:
                        shutil.copyfileobj(src, dst, 1 << 20)
                    verify(part, size, sha)
                    try:
                        os.link(part, dest)
                        saved.append(member.filename)
                    except FileExistsError:
                        conflicts.append(member.filename)
                finally:
                    part.unlink(missing_ok=True)
                if n % 10 == 0:
                    emit(progress="云端拆包 %d / %d" % (n + 1, len(members)))
    finally:
        stage.unlink(missing_ok=True)
    return dict(saved=saved, skipped=skipped, conflicts=conflicts)


def receive(req):
    dest, part = Path(req["dest"]), Path(req["part"])
    if dest.exists():
        if not req.get("sha"):
            raise ValueError("云端已有同名文件，未覆盖")
        verify(dest, req.get("size"), req["sha"])
        return dict(skipped=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        if req.get("url"):
            with urllib.request.urlopen(req["url"], timeout=50) as r, part.open("xb") as f:
                if r.status != 200 or r.headers.get_content_type() in ("text/html", "application/json"):
                    raise ValueError("来源未返回模型文件")
                total = int(r.headers.get("Content-Length") or 0)
                started = time.monotonic()
                last = 0
                while True:
                    block = r.read(1 << 20)
                    if not block:
                        break
                    f.write(block)
                    if time.monotonic()-last > 1:
                        speed = f.tell()/1048576/max(.001, time.monotonic()-started)
                        emit(progress="%s · 云端下载 %.1f / %.1f MB · %.2f MB/s" % (
                            req.get("route", "云端直下"), f.tell()/1048576, (total or req.get("size",0))/1048576, speed))
                        last = time.monotonic()
                if total and total != f.tell():
                    raise ValueError("下载中断")
        verify(part, req.get("size"), req.get("sha"))
        os.link(part, dest)
        return dict(saved=True)
    finally:
        if part.exists() and (dest.exists() or not req.get("resume")):
            part.unlink()



# WWY plugin adapters are opt-in. Only insert into recognized entry points.
_AI_CONNECT = """
    # WWY AI bridge v1
    import json as _j
    try:
        with open("/dev/shm/wwy-launcher-ai.json", encoding="utf8") as _f:
            _wwy = _j.load(_f)
        _base = "http://127.0.0.1:%d/v1" % int(_wwy["port"])
        _nonce = _wwy["nonce"]
    except (OSError, ValueError, KeyError, TypeError):
        _nonce = None
"""
_AI_RESOLVE = _AI_CONNECT + """
    if _nonce:
        return "openai", _base, "WWY-Local", _nonce
"""
_AI_TAG = _AI_CONNECT + """
    if _nonce:
        import urllib.request as _u
        try:
            _prompt = "Translate drawing prompts into " + ("Chinese" if to == "zh" else "English") + ". Only output the translation."
            _data = {"messages":[{"role":"system","content":_prompt},{"role":"user","content":text[:500]}],"max_tokens":600}
            _req = _u.Request(_base+"/chat/completions", data=_j.dumps(_data).encode(),
                              headers={"Content-Type":"application/json","Authorization":"Bearer "+_nonce})
            with _u.build_opener(_u.ProxyHandler({})).open(_req, timeout=25) as _r:
                return _j.load(_r)["choices"][0]["message"]["content"].strip()
        except Exception:
            return ""
"""


def adapt_ai(root, kind):
    base = Path(root).resolve()
    targets = {
        "webui": [("extensions/*/scripts/zh_tag_autocomplete.py", 'def translate(text, engine, to="en"):', _AI_TAG)],
        "comfy": [("custom_nodes/*/zh_tags.py", 'def translate(text, engine=None):',
                   _AI_TAG.replace('to == "zh"', 'False').replace('if _nonce:', 'if _nonce and (engine or cfg("engine")) != "关闭":')),
                  ("custom_nodes/*/wwy/api.py", 'def resolve(vision=False, model_override=""):', _AI_RESOLVE)],
        "trainer": [("app/aiconf.py", "def resolve(cfg=None):", _AI_RESOLVE)]
    }
    changed, found = [], []
    for pattern, signature, insert in targets[kind]:
        for path in base.glob(pattern):
            if path.is_symlink() or base not in path.resolve().parents or path.stat().st_size > 512000:
                continue
            text = path.read_text(encoding="utf-8")
            if text.count("\n"+signature+"\n") != 1:
                continue
            found.append(path.name)
            if "# WWY AI bridge v1" in text:
                continue
            updated = text.replace("\n"+signature+"\n", "\n"+signature+insert+"\n", 1)
            compile(updated, str(path), "exec")
            backup = path.with_suffix(".py.before-wwy-ai")
            backup.write_bytes(path.read_bytes())     # 插件更新过就换成新版的原件，旧备份留着也对不上了
            tmp = path.with_suffix(".wwy-ai-new")
            tmp.unlink(missing_ok=True)
            with tmp.open("x", encoding="utf8") as f:
                f.write(updated)
            tmp.chmod(path.stat().st_mode & 0o777)
            os.replace(tmp, path)
            changed.append(path.name)
    return dict(changed=changed, found=found)




def extract_plugin(source, target):
    import stat
    import zipfile
    total = 0
    with zipfile.ZipFile(source) as archive:
        for member in archive.infolist():
            parts = member.filename.removesuffix("/").split("/")
            mode = stat.S_IFMT(member.external_attr >> 16)
            if (any(x in ("", ".", "..") or "\\" in x or ":" in x for x in parts)
                    or mode not in (0, stat.S_IFDIR, stat.S_IFREG)):
                raise ValueError("插件包含不安全的路径或链接")
            dest = target.joinpath(*parts)
            if member.is_dir():
                dest.mkdir(parents=True, exist_ok=True)
                continue
            total += member.file_size
            if total > 2 << 30:
                raise ValueError("插件超过 2 GiB")
            dest.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(member) as src, dest.open("xb") as dst:
                shutil.copyfileobj(src, dst, 1 << 20)


def app_python(root, kind):
    root = Path(root).resolve()
    found = set()
    for pid, (_, birth, argv, cwd) in _processes().items():
        try:
            entry = _entry(argv, cwd, kind)
            if not entry or entry[0] != root:
                continue
            # A bare "python" was searched on PATH, not relative to the application's cwd.
            if os.path.basename(argv[0]) == argv[0]:
                env = dict(row.split("=", 1) for row in (PROC/str(pid)/"environ").read_bytes()
                           .decode(errors="replace").split("\0") if "=" in row)
                argv = [shutil.which(argv[0], path=env.get("PATH") or "") or ""]
                if not argv[0]:
                    continue
            # Keep the venv path: resolving bin/python follows the symlink to system Python.
            python = cwd/argv[0]
            proc = PROC/str(pid)
            if not python.is_file() or ((proc/"exe").exists() and not python.samefile(proc/"exe")):
                continue
            _, current, state = _identity(proc)
            if birth == current and state not in ("Z", "X"):
                found.add(str(python))
        except (OSError, ValueError, IndexError, RuntimeError):
            continue
    if len(found) == 1:
        return found.pop()
    if kind == "webui":
        return str(root/("venv-wwy" if (root/".wwy-ready").is_file() else "venv")/"bin/python")
    places = [root/"venv", root/".venv", root/"env"]
    if kind == "comfy":
        places.append(COMFY_ENV)
    return next((str(p/"bin/python") for p in places if (p/"bin/python").is_file()), sys.executable)


def install_requirements(root, dest, kind):
    import threading
    emit(progress="安装依赖 · requirements.txt")
    try:
        with subprocess.Popen([app_python(root, kind), "-m", "pip", "install", "-r", "requirements.txt"],
                              cwd=dest, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              env=dict(os.environ, PIP_NO_INPUT="1", PIP_DISABLE_PIP_VERSION_CHECK="1",
                                       PYTHONUNBUFFERED="1")) as proc:
            timer = threading.Timer(300, proc.kill)
            timer.start()
            try:
                for line in proc.stdout:
                    # Forward package names, never URLs, credentials or arbitrary build logs.
                    match = re.match(r"(Collecting|Downloading|Successfully installed|Installing collected packages:) ([\w. -]+)",
                                     line.decode(errors="replace"))
                    if match:
                        emit(progress="安装依赖 · " + match[0][:150])
                code = proc.wait()
            finally:
                timer.cancel()
                if proc.poll() is None:
                    proc.kill()
            if code:
                return "依赖安装失败（pip 退出码 %d），请检查 requirements.txt" % code
    except OSError:
        return "依赖安装失败，请检查应用的 Python 环境及网络"
    return ""


def install_addon(req):
    import tempfile
    root, stage = Path(req["root"]), Path(req["stage"])
    name, kind = req["name"], req["kind"]
    plugin = req["addon"] == "plugin"
    if (kind not in ("webui", "comfy") or req["addon"] not in ("plugin", "script")
            or not name or name in (".", "..") or "/" in name or "\\" in name
            or (plugin and name.startswith((".", "__"))) or (not plugin and not name.lower().endswith(".py"))
            or stage.parent != root or not re.fullmatch(r"\.wwy-upload-[0-9a-f]{32}", stage.name)
            or stage.is_symlink() or not stage.is_file()):
        raise ValueError("无效的插件或脚本上传")
    base = Path(req["dir"]).resolve()
    dest = base/name
    warning = ""
    try:
        base.mkdir(parents=True, exist_ok=True)
        if dest.is_symlink() or (dest.exists() and not (dest.is_dir() if plugin else dest.is_file())):
            raise ValueError("目标已存在且类型不符")
        with tempfile.TemporaryDirectory(dir=base, prefix=".wwy-install-") as tmp:
            new = Path(tmp)/"new"
            if plugin:
                emit(progress="解压中 · " + name)
                new.mkdir()
                extract_plugin(stage, new)
                trash = base.parent/".wwy-removed"
                if trash.is_symlink():
                    raise ValueError("插件备份目录无效")
                trash.mkdir(mode=0o700, exist_ok=True)
                backup = trash/name
            else:
                if stage.stat().st_size > 20 << 20:
                    raise ValueError("脚本超过 20 MiB")
                shutil.copyfile(stage, new)
                backup = dest.with_name(name + ".bak-" + str(time.time_ns()))
            existed = dest.exists()
            if existed:
                if backup.exists() or backup.is_symlink():
                    if not plugin or backup.is_symlink() or not backup.is_dir():
                        raise ValueError("备份位置已被占用")
                    backup.rename(trash/(name + ".bak-" + str(time.time_ns())))
                dest.rename(backup)
            try:
                new.rename(dest)
            except Exception:
                if existed:
                    backup.rename(dest)
                raise
        if plugin and (dest/"requirements.txt").is_file():
            warning = install_requirements(root, dest, kind)
        return dict(message="已上传%s %s，重启应用后生效" % ("插件" if plugin else "脚本", name), warning=warning)
    finally:
        stage.unlink(missing_ok=True)


PACKS = Path("/root/.wwy/packs")


def _pack_path(key):
    if not re.fullmatch("[0-9a-f]{32}", key):
        raise ValueError("无效打包编号")
    return PACKS / (key + ".zip")


def _hash(path):
    h, last, done, total = hashlib.sha256(), time.monotonic(), 0, max(1, path.stat().st_size)
    with path.open("rb") as f:
        for block in iter(lambda: f.read(4 << 20), b""):
            h.update(block)
            done += len(block)
            if time.monotonic()-last > 2:
                last = time.monotonic()
                emit(progress="云端校验 %d%%" % (done*100//total))
    return h.hexdigest()


def download_info(req):
    base = Path(req["dir"]).resolve()
    result = {}
    for rel, size, stamp in req["files"]:
        path = base/rel
        # 仙宫云的模型存储是符号链接：取回模型时按链接所在的位置判断，其他用途照旧不跟链接
        inside = path.parent.resolve() if req.get("links") else path.resolve().parent
        if (Path(rel).is_absolute() or ".." in Path(rel).parts or path.is_symlink() and not req.get("links")
                or base != inside and base not in inside.parents):
            raise ValueError("文件不在所选目录中")
        try:
            before = path.stat()
            if (not path.is_file() or not before.st_size or time.time()-before.st_mtime < 4
                    or (size is not None and size != before.st_size)
                    or (stamp is not None and stamp != before.st_mtime)):
                continue
            sha = _hash(path)
            after = path.stat()
            if (before.st_size, before.st_mtime_ns, before.st_ino) == (
                    after.st_size, after.st_mtime_ns, after.st_ino):
                result[rel] = dict(path=str(path.resolve()), size=before.st_size,
                                   sha=sha, stamp=int(before.st_mtime))
        except FileNotFoundError:
            continue
    return result


MIRROR = Path("/root/.wwy/mirror")
MIRROR_HOST = "wwy-mirror.invalid"


def ad_models(req):
    """ADetailer cannot reach Hugging Face from here, so its detector list would stay empty."""
    root = Path(req["root"])
    import uuid
    if not any(p.is_dir() and "adetailer" in p.name.lower() and not p.name.endswith(".disabled")
               for p in (root/"extensions").glob("*")):
        return dict(added=[])
    folder, added, failed = root/"models/adetailer", [], []
    folder.mkdir(parents=True, exist_ok=True)
    for name, size, sha, url in req["files"]:
        dest = folder/name
        if Path(name).name != name or dest.is_symlink():
            failed.append(name)
            continue
        if dest.exists() and dest.stat().st_size:
            continue                 # 已经有同名的：可能是用户自己训练或换过的，不碰
        emit(progress="补齐 ADetailer 模型 · " + name)
        part = folder/("." + name + uuid.uuid4().hex + ".wwy-part")
        try:
            with urllib.request.urlopen(url, timeout=20) as r, part.open("xb") as f:
                shutil.copyfileobj(r, f, 1 << 20)
            verify(part, size, sha)
            os.replace(part, dest)
            added.append(name)
        except Exception:
            failed.append(name)
        finally:
            if part.exists():
                part.unlink()
    return dict(added=added, failed=failed)


def mirror_id(kind, root=None):
    """Changes whenever the application was restarted by anyone."""
    try:
        boot = (PROC/"sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        boot = ""
    matches = []
    for pid, (_, birth, args, cwd) in sorted(_processes().items()):
        entry = _entry(args, cwd, kind)
        if entry and (not root or entry[0] == Path(root).resolve()):
            matches.append((pid, birth))
    if len(matches) != 1:
        return ""
    return hashlib.sha256(str((kind, matches, boot)).encode()).hexdigest()[:24]


def _pieces(data):
    """Cut large pages at content-defined points: one new model changes a few pieces, not megabytes."""
    import zlib
    start, at = 0, 0
    while len(data)-start > 4096:
        at = data.find(b"},", max(at, start+2048))
        if at < 0:
            break
        at += 2
        if zlib.crc32(data[at-40:at]) % 24 == 0 or at-start > 262144:
            yield start, at
            start = at
    yield start, len(data)


def _local_get(port, url, limit=64 << 20):
    c = http.client.HTTPConnection("127.0.0.1", int(port), timeout=5 if url == "/" else 30)
    try:
        from urllib.parse import quote
        c.request("GET", quote(url, safe="/%?=&:;,+@!$'()*~[]"),
                  headers={"Host": MIRROR_HOST, "Accept-Encoding": "identity"})
        r = c.getresponse()
        body = r.read(limit+1)
        if r.status == 200 and len(body) <= limit and r.getheader("Content-Encoding", "identity") == "identity":
            return body, r.headers.get("Content-Type") or ""
    except Exception:
        pass
    finally:
        c.close()
    return None, ""


class _Scan:
    def __init__(self, port):
        self.port, self.files, self.index = port, {}, {}
        self.serial = 0
        if MIRROR.exists():
            shutil.rmtree(MIRROR)
        MIRROR.mkdir(mode=0o700, parents=True)

    def add(self, url, body, ctype, path=None):
        if path is None:
            self.serial += 1
            path = MIRROR/str(self.serial)
            path.write_bytes(body)
        cut = _pieces(body) if len(body) > 65536 and ("html" in ctype or "json" in ctype) else [(0, len(body))]
        shas = []
        for a, b in cut:
            sha = hashlib.sha256(body[a:b]).hexdigest()[:32]
            self.index.setdefault(sha, [str(path), a, b-a])
            shas.append(sha)
        self.files[url] = [len(body), ctype, shas]

    def http(self, url):
        body, ctype = _local_get(self.port, url)
        if body is not None:
            if url != "/" and ("text/html" in ctype.lower()
                               or body[:256].lstrip().lower().startswith((b"<!doctype html", b"<html"))):
                return None
            self.add(url, body, ctype)
        return body

    def tree(self, base, prefix, limit=8 << 20):
        import mimetypes
        for path in sorted(Path(base).rglob("*")):
            if path.is_file() and Path(base).resolve() in path.resolve().parents and path.suffix != ".map" and path.stat().st_size <= limit:
                kind = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
                if path.suffix in (".js", ".mjs"):
                    kind = "text/javascript"
                if kind.startswith("text/") or kind == "application/json":
                    kind += "; charset=utf-8"
                self.add(prefix + path.relative_to(base).as_posix(), path.read_bytes(), kind, path)


def _webui_files(scan, root, home):
    # Gradio embeds HTML inside JSON strings, sometimes with another layer of escaping.
    text = home.decode("utf-8", errors="replace")
    text = re.sub(r"""\\+(["'/])""", r"\1", text).replace(r"\u0026", "&")
    for base in root.glob("venv*/lib/python*/site-packages/gradio/templates/frontend"):
        for name in ("assets", "static"):
            if (base/name).is_dir():
                scan.tree(base/name, "/" + name + "/")
    if (root/"modules/web").is_dir():
        scan.tree(root/"modules/web", "/webui-assets/")

    urls = {}
    for _, ref in re.findall(r"""(?i)\b(?:src|href)\s*=\s*(["'])([^"'<>]+)\1""", text):
        ref = ref.split("#", 1)[0].replace("&amp;", "&")
        if (ref.startswith("//") or "\\" in ref or re.match(r"^[\w+.-]+:", ref)
                or ".." in ref.split("/") or not re.search(r"\.(?:js|mjs|css|woff2?|svg|json)(?:\?|$)", ref, re.I)):
            continue
        if ref.startswith("./"):
            ref = ref[2:]
        urls["/" + ref.lstrip("/")] = None
    for url in ("/theme.css", "/info", "/favicon.ico"):
        urls[url] = None
    for name in sorted(set(re.findall(r'"component_class_id"\s*:\s*"([a-zA-Z0-9_-]+)"', text))):
        # Some components only provide CSS. Either endpoint can be absent.
        for asset in ("index.js", "style.css"):
            urls[f"/custom_component/{name}/component/{asset}"] = None
    for url in urls:
        if url not in scan.files:
            scan.http(url)


def mirror_scan(req):
    """List every file the page is made of. Only fingerprints go back, nothing is guessed from versions."""
    kind, root = req["kind"], Path(req["root"])
    emit(progress="核对界面文件")
    scan = _Scan(int(req["port"]))
    identity = mirror_id(kind, root)
    home = scan.http("/")
    if not home or not identity:
        raise ValueError("应用网页还没准备好")
    folders = {}
    if kind == "webui":
        _webui_files(scan, root, home)
    elif kind == "comfy":
        try:
            out = subprocess.run([app_python(root, kind), "-c",
                                  "import os,comfyui_frontend_package as p;print(os.path.dirname(p.__file__))"],
                                 cwd="/", capture_output=True, text=True, timeout=30).stdout.strip().splitlines()
            base = Path(out[-1])/"static"
            if (base/"index.html").read_bytes() == home:
                scan.tree(base, "/")
        except (OSError, IndexError, subprocess.SubprocessError):
            pass
        for url in ("/object_info", "/embeddings", "/i18n", "/workflow_templates", "/node_replacements",
                    "/global_subgraphs"):
            scan.http(url)
        listing = scan.http("/extensions")
        for url in json.loads(listing or b"[]"):
            if isinstance(url, str) and url.startswith("/"):
                scan.http(url)
        names = json.loads(_local_get(scan.port, "/models")[0] or b"[]")
        for name in names if isinstance(names, list) else []:
            if re.fullmatch(r"[\w.-]+", str(name)):
                rows = json.loads(_local_get(scan.port, "/models/" + name)[0] or b"[]")
                folders[name] = [x for x in rows if isinstance(x, str)]
    else:
        scan.tree(root/"web", "/")
    (MIRROR/"index.json").write_text(json.dumps(scan.index))
    if not identity or identity != mirror_id(kind, root):
        raise ValueError("应用刚刚重启，请稍后再试")
    data = dict(id=identity, files=scan.files, folders=folders, home=hashlib.sha256(home).hexdigest())
    digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    if digest == req.get("digest"):
        return dict(same=True, id=identity)
    import base64
    import zlib
    return dict(digest=digest, data=base64.b64encode(zlib.compress(json.dumps(data).encode(), 9)).decode())


def mirror_delta(req):
    """One listing, only its changed pieces, without going through a relay."""
    import base64
    import zlib
    body, ctype = _local_get(req["port"], req["url"])
    if not body or not isinstance(json.loads(body), dict):
        raise ValueError("应用没有回应")
    if not req.get("identity") or mirror_id(req["kind"], req["root"]) != req["identity"]:
        raise ValueError("应用刚刚重启")
    have, shas, pieces, total = set(req["have"]), [], {}, 0
    for a, b in _pieces(body):
        sha = hashlib.sha256(body[a:b]).hexdigest()[:32]
        shas.append(sha)
        if sha not in have and sha[:12] not in have:
            pieces[sha] = base64.b64encode(zlib.compress(body[a:b], 9)).decode()
            total += len(pieces[sha])
    if total > 1500000:
        raise ValueError("变化太多")
    return dict(row=[len(body), ctype, shas], pieces=pieces)


def mirror_pack(req):
    import zipfile
    index = json.loads((MIRROR/"index.json").read_text())
    PACKS.mkdir(mode=0o700, parents=True, exist_ok=True)
    dest = _pack_path(req["key"])
    opened = {}
    with zipfile.ZipFile(dest, "x", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for n, sha in enumerate(req["want"]):
            path, start, size = index[sha]
            if path not in opened:
                opened.clear()
                opened[path] = Path(path).read_bytes()
            piece = opened[path][start:start+size]
            if hashlib.sha256(piece).hexdigest()[:32] != sha:
                raise ValueError("界面文件已变化，请重新核对")
            z.writestr(sha, piece)
            if n % 200 == 0:
                emit(progress="打包界面 %d / %d" % (n+1, len(req["want"])))
    return dict(size=dest.stat().st_size, sha=_hash(dest))


_PREVIEW = """
import base64,io,json,sys
from PIL import Image
out,total={},0
for path in sys.argv[1:]:
    try:
        side=4096 if "grid" in path.lower() else 2048
        im=Image.open(path); im=im.convert("RGBA" if "A" in im.getbands() else "RGB")
        im.thumbnail((side,side)); b=io.BytesIO(); im.save(b,"WEBP",quality=82,method=2)
        data=base64.b64encode(b.getvalue()).decode()
    except Exception:
        continue
    if total+len(data)>1800000:
        continue
    total+=len(data); out[path]=data
print(json.dumps(out))
"""


def preview(req):
    """Small copies for <img>. The original is what gets downloaded and synchronized."""
    root = Path(req["root"]).resolve()
    if not Path(req["root"]).is_absolute() or root == root.parent:
        return dict(images={})
    bases = [root]
    for output in req.get("extra", [])[:1]:
        if Path(output).is_absolute():
            base = Path(output).resolve()
            if base != base.parent and base not in root.parents:
                bases.append(base)
    names = {}
    for name in req["paths"][:8]:
        path = Path(name)
        if ".." in path.parts:
            continue
        path = (path if path.is_absolute() else root/path).resolve()
        if (path.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp") and any(b in path.parents for b in bases)
                and path.is_file() and path.stat().st_size > 200 << 10):
            names[str(path)] = name
    if not names:
        return dict(images={})
    out = subprocess.run([app_python(root, req["kind"]), "-c", _PREVIEW, *names], capture_output=True,
                         text=True, timeout=60, cwd="/")
    return dict(images={names[k]: v for k, v in json.loads(out.stdout or "{}").items() if k in names})


def run(req):
    op = req["op"]
    if op == "download_info":
        return download_info(req)
    if op == "ad_models":
        return ad_models(req)
    if op == "mirror_id":
        identity = mirror_id(req["kind"], req.get("root"))
        if identity and req.get("home") and req["kind"] == "webui":
            # Gradio can rebuild its callback indices without replacing the process.
            home, _ = _local_get(req["port"], "/")
            if not home or hashlib.sha256(home).hexdigest() != req["home"]:
                identity = ""
        return dict(id=identity)
    if op == "mirror_scan":
        return mirror_scan(req)
    if op == "mirror_delta":
        return mirror_delta(req)
    if op == "mirror_pack":
        return mirror_pack(req)
    if op == "preview":
        return preview(req)
    if op == "unpack":
        path = _pack_path(req["key"])
        if path.exists():
            path.unlink()
        return {}
    if op == "perf":
        return performance()
    if op == "install_addon":
        return install_addon(req)
    if op == "bridge_install":
        return bridge_install(req)
    if op in ("speed_start", "speed_clean"):
        if not re.fullmatch("[0-9a-f]{32}", req["key"]):
            raise ValueError("无效测速目录")
        folder = SPEED_ROOT / ("wwy-speed-" + req["key"])
        if op == "speed_start":
            folder.mkdir(mode=0o700)
        elif folder.exists():
            if folder.is_symlink():
                raise ValueError("无效测速目录")
            for path in folder.iterdir():
                if not re.fullmatch(r"(?:direct|hf|oss)(?:\.[0-9a-f]{32}\.part)?|\.wwy-[0-9a-f]{64}\.part", path.name):
                    raise ValueError("测速目录存在未知文件")
                path.unlink()
            folder.rmdir()
        return {}
    if op == "exists":
        dest = Path(req["dest"])
        if dest.exists():
            verify(dest, req["size"], req["sha"])
            return {"skip": True}
        return {"skip": False}
    if op=="model":
        import base64
        import tempfile
        directory=Path(req["dir"]).resolve()
        rel=Path(req["rel"])
        # 仙宫云会把模型存成指向 /.xgcos/.links/ 的符号链接：按链接本身所在的位置判断，说明文件也放在链接旁边
        target=directory/rel
        if (rel.is_absolute() or ".." in rel.parts or (directory!=target.parent.resolve() and directory not in target.parent.resolve().parents)
                or not target.is_file()):
            raise ValueError("所选模型已移动或不在该目录")
        if req.get("digest"):
            h=hashlib.sha256()
            with target.open("rb") as f:
                for block in iter(lambda:f.read(4<<20),b""):
                    h.update(block)
            return dict(digest=h.hexdigest())
        sidecar=target.with_suffix(".civitai.info")
        if sidecar.is_symlink() or (sidecar.exists() and sidecar.stat().st_size>4<<20):
            raise ValueError("模型说明文件太大或是符号链接")
        info=json.loads(sidecar.read_text(encoding="utf-8-sig")) if sidecar.exists() else {}
        if not isinstance(info,dict):
            raise ValueError("无法读取模型信息")
        changes=req.get("changes")
        if changes:
            if info.get("trainedWordsSource")=="manual" and changes.get("trainedWordsSource")!="manual":
                changes.pop("trainedWords",None)
                changes.pop("trainedWordsSource",None)
            info.update(changes)
            with tempfile.NamedTemporaryFile(mode="w",encoding="utf8",dir=sidecar.parent,delete=False) as tmp:
                json.dump(info,tmp,ensure_ascii=False)
            os.replace(tmp.name,sidecar)
        result={k:info.get(k) for k in ("modelName","baseModel","versionName","trainedWords","modelType")}
        for ext in (".preview.png",".preview.jpg",".png",".jpg",".webp",".jpeg"):
            img=target.with_suffix(ext)
            if img.is_symlink() or not img.is_file() or img.stat().st_size>850000:
                continue
            result["preview"]=base64.b64encode(img.read_bytes()).decode("ascii")
            break
        return result
    if op == "identify":
        found = {kind: discover({"kind":kind}) for kind in ("comfy","webui","trainer")}
        # A running process is the surest sign; one page can answer another kind's port probe.
        for key in ("active","port","root"):
            kinds = [k for k, meta in found.items() if meta.get(key)]
            if kinds:
                return {"kind":kinds[0] if len(kinds)==1 else ""}
        return {"kind":""}
    if op == "adapt_ai":
        return adapt_ai(req["root"], req["kind"])
    if op == "ready":
        return {"ready": probe(int(req["port"]), req["kind"])}
    if op == "discover":
        return discover(req)
    if op == "forge":
        setup_forge()
        return {}
    if op == "stop_app":
        return stop_app(req)
    if op == "launch":
        return launch(req)
    if op == "relaunch":
        return relaunch(req)
    if op == "chunks":
        dest = Path(req["dest"])
        if dest.exists():
            verify(dest, req["size"], req["sha"])
            return {"skip": True}
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = Path(req["part"])
        if part.is_symlink():
            raise ValueError("无法写入临时文件")
        if not part.exists():
            part.touch(mode=0o600, exist_ok=False)
        if part.stat().st_size > req["size"]:
            with part.open("r+b") as f:
                f.truncate(req["size"])
        missing = []
        with part.open("rb") as f:
            for i, digest in enumerate(req["chunks"]):
                data = f.read(req["block"])
                if hashlib.sha256(data).hexdigest() != digest:
                    missing.append(i)
        return {"missing": missing}
    if op == "receive":
        return receive(req)
    if op == "unpack_files":
        return unpack_files(req)
    if op == "log":
        if not LOG.is_file():
            return {"log": "未找到 WWY 启动日志。自启镜像请查看作者提供的日志。"}
        with LOG.open("rb") as f:
            f.seek(max(0, LOG.stat().st_size-4000))
            return {"log": f.read().decode(errors="replace")}
    if op == "list":
        import heapq
        pending = False
        def files():
            nonlocal pending
            for parent, dirs, names in os.walk(req["dir"]):
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                for name in names:
                    p = Path(parent)/name
                    if p.suffix.lower() not in req["ext"]:
                        continue
                    # 模型目录里的符号链接（仙宫云的模型存储就是这样放的）要列出来；输出同步等其他用途照旧跳过
                    if p.is_symlink() and not (req.get("links") and p.is_file()):
                        continue
                    try:
                        s = p.stat()
                        if req.get("stable") and time.time()-s.st_mtime < 4:
                            pending = True
                            continue
                        yield s.st_mtime, p.relative_to(req["dir"]).as_posix(), s.st_size
                    except OSError:
                        pass
        skip=max(0,int(req.get("offset",0)))
        stop=skip+min(5000,req.get("limit",400))
        rows=heapq.nlargest(stop+1,files())
        return dict(files=rows[skip:stop],more=len(rows)>stop,pending=pending)
    if op == "plugins":
        base=Path(req["dir"])
        def names(parent):
            if not parent.is_dir() or parent.is_symlink():
                return []
            return sorted(p.name for p in parent.iterdir() if p.is_dir() and not p.is_symlink()
                          and not p.name.startswith((".","__")))[:500]
        return dict(plugins=names(base.resolve()),removed=names(base.resolve().parent/".wwy-removed"))
    if op=="plugin_move":
        base=Path(req["dir"]).resolve()
        trash=base.parent/".wwy-removed"
        name=req["name"]
        if name.startswith((".","__")) or "/" in name or "\\" in name or not name or trash.is_symlink():
            raise ValueError("无效插件目录")
        action=req["action"]
        src=base/name
        if action=="remove":
            trash.mkdir(mode=0o700,exist_ok=True)
            dest=trash/name
        elif action=="restore":
            src,dest=trash/name,src
        elif action=="toggle" and req["kind"]=="comfy":
            dest=base/(name[:-9] if name.endswith(".disabled") else name+".disabled")
        else:
            raise ValueError("不支持的插件操作")
        if src.is_symlink() or not src.is_dir() or dest.is_symlink():
            raise ValueError("插件路径已发生变化或存在同名项")
        if dest.exists():
            if action == "toggle" or not dest.is_dir():
                raise ValueError("插件路径已发生变化或存在同名项")
            # Replacing an uploaded plugin leaves a restorable folder of the
            # same name. Preserve both versions when rolling back or removing.
            saved = trash/(name + ".bak-" + str(time.time_ns()))
            dest.rename(saved)
            try:
                src.rename(dest)
            except Exception:
                saved.rename(dest)
                raise
            if action == "restore":
                saved.rename(src)
        else:
            src.rename(dest)
        return dict(message="插件目录已调整，重启应用后生效")
    if op == "plugin":
        subprocess.run(["git", "clone", "--depth", "1", "--", req["url"], req["dest"]], check=True,
                       timeout=240, stdout=subprocess.DEVNULL, env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
        return {}
    raise ValueError("未知任务")


if __name__ == "__main__":
    try:
        emit(result=run(json.load(sys.stdin)))
    except Exception as exc:
        emit(error=str(exc)[:200] if type(exc) is ValueError else type(exc).__name__)

