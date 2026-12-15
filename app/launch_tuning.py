# -*- coding: utf-8 -*-
"""
启动参数自动档：换成启动器以后出图不该变慢。

  - ComfyUI 环境里装了 triton、本体又认 --enable-triton-backend 时自动加上
    （int8 / ConvRot 这类量化模型不加，出图时间是 2 倍多：3090 上 U1.6 int8 两百万像素 8 步，加了 11.6 秒、不加 29 秒；ComfyUI 自己默认不开）；
  - 第一次用启动器启动某个实例时，把原来启动脚本（ComfyUI 的 run_nvidia_gpu.bat、
    WebUI 的 webui-user.bat / webui.settings.bat）里的加速参数搬进实例配置；
  - 找出会拖慢出图的设置，给「高级选项」页顶部的提示条用。

这里只做判断：不碰界面；存配置走调用方给的 api.instance_config_update。
"""
import os
import re
import shlex

TRITON_FLAG = "--enable-triton-backend"
TRITON_OFF_FLAG = "--disable-triton-backend"
BIG_VRAM_MB = 11000          # 标称 12 GB 的显卡，nvidia-smi 报 12282 MiB 上下；留点余量


def split_args(text):
    """命令行字符串 → 参数列表（引号里的空格不拆）"""
    text = (text or "").strip()
    if not text:
        return []
    try:
        return shlex.split(text, posix=False)
    except ValueError:
        return text.split()


def group_flags(tokens):
    """['--fast', 'fp16', '--lowvram'] → [('--fast', ['fp16']), ('--lowvram', [])]；开头不是 -- 的零散值丢掉"""
    out = []
    for t in tokens:
        if t.startswith("--"):
            out.append((t, []))
        elif out:
            out[-1][1].append(t)
    return out


# ------------------------------------------------------------ ComfyUI：Triton ----

_DECLARES_CACHE = {}


def comfy_declares(comfy_dir, flag):
    """这份 ComfyUI 认不认这个启动参数（看 comfy/cli_args.py 里有没有声明）"""
    if not comfy_dir:
        return False
    path = os.path.join(comfy_dir, "comfy", "cli_args.py")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return False
    hit = _DECLARES_CACHE.get(path)
    if not hit or hit[0] != mtime:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                hit = (mtime, f.read())
        except OSError:
            return False
        _DECLARES_CACHE[path] = hit
    return ('"%s"' % flag) in hit[1] or ("'%s'" % flag) in hit[1]


def pkg_installed(py, name):
    """实例的 Python 环境里有没有装这个包（看 site-packages 里的目录，不启动 python）"""
    import comfy_nodes
    return any(os.path.isdir(os.path.join(sp, name)) for sp in comfy_nodes.site_packages_dirs(py))


def comfy_env(cfg):
    """(ComfyUI 本体目录, 它用的 python)；不是 ComfyUI 实例返回 (None, '')"""
    import config_manager as cm
    root = (cfg.get("webui_root") or "").strip()
    comfy_dir = cm.comfy_layout(root)[0]
    if not comfy_dir:
        return None, ""
    return comfy_dir, cm.comfy_python(cfg, root)


def triton_mode(cfg):
    v = str(cfg.get("comfy_triton_backend") or "auto").lower()
    return v if v in ("auto", "on", "off") else "auto"


def triton_available(cfg):
    """这个 ComfyUI 实例能不能开 Triton 内核：本体认这个参数、环境里装了 triton、不是 A 卡"""
    if cfg.get("gpu_backend") == "rocm":
        return False
    comfy_dir, py = comfy_env(cfg)
    return bool(comfy_dir) and comfy_declares(comfy_dir, TRITON_FLAG) and pkg_installed(py, "triton")


def comfy_triton_arg(cfg):
    """build_comfy_args 用：该不该加 --enable-triton-backend。用户自己在追加参数里写了开或关，就听用户的"""
    extra = split_args(cfg.get("extra_args"))
    if TRITON_FLAG in extra or TRITON_OFF_FLAG in extra:
        return None
    mode = triton_mode(cfg)
    if mode == "off" or cfg.get("gpu_backend") == "rocm":
        return None
    if mode == "on":
        # 老版本 ComfyUI 不认这个参数，硬加会直接启动失败
        return TRITON_FLAG if comfy_declares(comfy_env(cfg)[0], TRITON_FLAG) else None
    return TRITON_FLAG if triton_available(cfg) else None


# ------------------------------------------------------ 原启动脚本里的加速参数 ----

_COMMENT = ("rem ", "rem\t", "::", "@rem")
_SET_ARGS = re.compile(r"^\s*set\s+\"?COMMANDLINE_ARGS\s*=\s*(.*)$", re.IGNORECASE)


def _code_lines(text):
    for line in (text or "").splitlines():
        s = line.strip()
        if s and not s.lower().startswith(_COMMENT) and s.lower() != "rem":
            yield s


def comfy_bat_args(text):
    """run_nvidia_gpu.bat 里 main.py 后面的参数"""
    for s in _code_lines(text):
        m = re.search(r"main\.py\"?\s*(.*)$", s, re.IGNORECASE)
        if m:
            return [t for t in split_args(m.group(1)) if t != "%*"]
    return []


def webui_bat_args(text):
    """webui-user.bat / webui.settings.bat 里最后一条生效的 set COMMANDLINE_ARGS=..."""
    found = []
    for s in _code_lines(text):
        m = _SET_ARGS.match(s)
        if m:
            val = m.group(1).strip().rstrip('"').strip()
            found = [t for t in split_args(val) if "%COMMANDLINE_ARGS%" not in t.upper()]
    return found


# ComfyUI：原脚本里的参数 → 实例配置
_COMFY_KEYS = {
    "--use-sage-attention": ("comfy_sage", True),
    "--use-flash-attention": ("comfy_flash", True),
    "--cuda-malloc": ("cuda_malloc", True),
    TRITON_FLAG: ("comfy_triton_backend", "on"),
}
_COMFY_PASS = ("--force-channels-last",)   # 启动器没有对应开关，放进「自定义追加参数」

# WebUI（Forge 系）：按分支能用的才搬
_WEBUI_KEYS = {
    "--xformers": ("install_xformers", ("classic", "neo", "neo2")),
    "--cuda-malloc": ("cuda_malloc", ("classic", "neo", "neo2")),
    "--sage": ("install_sage", ("neo", "neo2")),
    "--flash": ("install_flash", ("neo", "neo2")),
    "--fast-fp16": ("fast_fp16", ("neo2",)),
    "--pin-shared-memory": ("pin_shared_memory", ("neo2",)),
    "--expandable-segments": ("expandable_segments", ("neo2",)),
}
_WEBUI_PASS = ("--cuda-stream", "--pin-shared-memory", "--opt-sdp-attention", "--opt-sdp-no-mem-attention",
               "--opt-channelslast")

_DEFAULTS = {"comfy_triton_backend": "auto"}


def _is_default(cfg, key):
    v = cfg.get(key)
    return v in (None, "", False) or v == _DEFAULTS.get(key)


def _merge(cfg, changes, passthrough):
    """只动还是默认值的配置；要透传的参数接到追加参数后面（已经有的不重复加）"""
    changes = {k: v for k, v in changes.items() if _is_default(cfg, k)}
    have = split_args(cfg.get("extra_args"))
    add = []
    for item in passthrough:
        if item.split()[0] not in have and item not in add:
            add.append(item)
    if add:
        changes["extra_args"] = " ".join([(cfg.get("extra_args") or "").strip()] + add).strip()
    return changes


def migrate_comfy(tokens, cfg):
    """原 ComfyUI 启动脚本的参数 → 要改的实例配置 {键: 值}"""
    changes, passthrough = {}, []
    for flag, vals in group_flags(tokens):
        if flag in _COMFY_KEYS:
            key, val = _COMFY_KEYS[flag]
            changes[key] = val
        elif flag == "--fast":
            if vals:
                passthrough.append(" ".join([flag] + vals))   # --fast fp16_accumulation 这种只开其中几项的，原样保留
            else:
                changes["comfy_fast"] = True
        elif flag in _COMFY_PASS:
            passthrough.append(flag)
    if cfg.get("comfy_fast"):
        passthrough = [p for p in passthrough if not p.startswith("--fast ")]
    return _merge(cfg, changes, passthrough)


def migrate_webui(tokens, cfg):
    """原 WebUI 启动脚本的参数 → 要改的实例配置 {键: 值}"""
    branch = cfg.get("webui_branch") or "neo2"
    changes, passthrough = {}, []
    for flag, _vals in group_flags(tokens):
        key, branches = _WEBUI_KEYS.get(flag, (None, ()))
        if key and branch in branches:
            changes[key] = True
        elif flag in _WEBUI_PASS:
            passthrough.append(flag)
    return _merge(cfg, changes, passthrough)


def _read(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def original_args(cfg, root, override_bats=()):
    """这个实例原来的启动脚本里写的参数。被启动器清空过的 bat 读它的 .bak（清空前的原样）"""
    import config_manager as cm
    if cm.is_comfy(cfg):
        comfy_dir = cm.comfy_layout(root)[0] or root
        for d in (os.path.dirname(comfy_dir), comfy_dir, root):
            text = _read(os.path.join(d, "run_nvidia_gpu.bat"))
            if text:
                return comfy_bat_args(text)
        return []
    tokens = []
    for name in ["webui-user.bat"] + [n for n in override_bats if n.lower() != "webui-user.bat"]:
        path = os.path.join(root, name)
        tokens += webui_bat_args(_read(path + ".bak") or _read(path))
    return tokens


def describe(changes):
    """搬了哪些，写进启动日志的那句话"""
    names = {
        "comfy_sage": "Sage-Attention", "comfy_flash": "Flash-Attention", "comfy_fast": "--fast",
        "cuda_malloc": "--cuda-malloc", "comfy_triton_backend": "Triton 内核",
        "install_xformers": "--xformers", "install_sage": "--sage", "install_flash": "--flash",
        "fast_fp16": "--fast-fp16", "pin_shared_memory": "--pin-shared-memory",
        "expandable_segments": "--expandable-segments",
    }
    parts = [names[k] for k in changes if k in names]
    if "extra_args" in changes:
        parts.append("自定义追加参数：" + changes["extra_args"])
    return "、".join(parts)


def on_launch(api, iid, cfg, root, log, override_bats=()):
    """
    每次启动前调一次：
      1. 这个实例头一回走到这里时，把原启动脚本里的加速参数搬进实例配置（之后不再搬，用户关掉的不会又被打开）；
      2. Triton 自动档生效时在日志里说一声。
    cfg 是这次启动用的那份配置，搬过来的改动同时写进它，这次启动就生效。
    """
    import config_manager as cm
    if not cfg.get("launch_args_migrated"):
        changes = {}
        try:
            tokens = original_args(cfg, root, override_bats)
            changes = migrate_comfy(tokens, cfg) if cm.is_comfy(cfg) else migrate_webui(tokens, cfg)
        except Exception as e:
            log(f"[启动器] 读取原启动脚本失败（不影响启动）: {e}\n")
        saved = dict(changes, launch_args_migrated=True)
        r = api.instance_config_update(iid, saved)
        if not r or r.get("ok") is False:
            changes = {}
        cfg.update(saved if changes else {"launch_args_migrated": True})
        if changes:
            log("[启动器] 原来的启动脚本里带着这些加速参数，已经搬进这个实例的「高级选项」（只搬这一次，"
                f"不想要可以在那里关掉）：{describe(changes)}\n")
    if cm.is_comfy(cfg) and triton_mode(cfg) == "auto" and comfy_triton_arg(cfg):
        log("[启动器] 环境里装了 triton，已自动加上 --enable-triton-backend（int8 / ConvRot 等量化模型不加的话出图时间是 2 倍多）。"
            "不想要：高级选项 → ComfyUI 加速 → Triton 内核 选「关」\n")


# ------------------------------------------------------------- 降速风险提示 ----

def hints(cfg, vram_mb=0):
    """
    会拖慢出图的设置，返回 [{id, text, fix, fix_label}]；fix 是点「改回去」时要写的实例配置。
    vram_mb：第一块 N 卡的总显存（MiB），查不到给 0，这时跟显存大小有关的几条不报。
    """
    import config_manager as cm
    out = []

    def add(id_, text, fix, label):
        out.append({"id": id_, "text": text, "fix": fix, "fix_label": label})

    comfy = cm.is_comfy(cfg)
    new_args = cm.uses_new_neo_args(cfg)
    extra = split_args(cfg.get("extra_args"))
    big = vram_mb >= BIG_VRAM_MB
    gb = int(round(vram_mb / 1024.0)) if vram_mb else 0
    name = "ComfyUI" if comfy else "WebUI"

    if comfy:
        if triton_mode(cfg) == "off" and TRITON_FLAG not in extra and triton_available(cfg):
            add("triton_off", "环境里装了 triton，但「Triton 内核」选了关：int8 / ConvRot 这类量化模型出图时间会是 2 倍多。",
                {"comfy_triton_backend": "auto"}, "改回自动")
        py = comfy_env(cfg)[1]
        if (not cfg.get("comfy_sage") and "--use-sage-attention" not in extra
                and cfg.get("gpu_backend") != "rocm" and pkg_installed(py, "sageattention")):
            add("sage_unused", "环境里装了 sageattention 但没启用（ComfyUI 不会自己用）。开了一般更快；"
                               "个别模型出黑图时再关掉。", {"comfy_sage": True}, "启用")

    mode = cfg.get("vram_mode", "auto")
    slow_modes = ("no_vram",) if comfy else ("low", "no_vram")   # ComfyUI 开着动态显存时 --lowvram 不起作用
    if mode == "cpu" and vram_mb:
        add("vram_cpu", f"显存模式选了「仅用 CPU」，显卡完全没用上，出图极慢。", {"vram_mode": "auto"}, "改回自动")
    elif mode in slow_modes and big:
        label = "极限低显存" if mode == "no_vram" else "低显存"
        add("vram_low", f"显卡有 {gb} GB 显存，显存模式却选了「{label}」：模型会被挪到内存里跑，慢很多。"
                        f"交给 {name} 自动管理就行。", {"vram_mode": "auto"}, "改回自动")

    if cfg.get("precision_mode") == "fp32":
        add("fp32", "精度选了「全部使用 FP32」：更慢、显存占用翻倍。只有出黑图时才需要它。",
            {"precision_mode": "auto"}, "改回自动")
    if new_args and cfg.get("vae_precision") == "cpu" and big:
        add("vae_cpu", f"显卡有 {gb} GB 显存，VAE 却放在 CPU 上：每张图解码都要多等很久。",
            {"vae_precision": "auto"}, "改回自动")
    if not new_args and cfg.get("always_offload_from_vram") and big:
        add("always_offload", f"显卡有 {gb} GB 显存，却开着「每次都把模型挪出显存」：每张图都要重新搬一遍模型。",
            {"always_offload_from_vram": False}, "关掉")
    return out


# ------------------------------------------------ 「自定义追加参数」的快捷预设 ----

# (参数, 按钮上的字, 鼠标停上去的说明)。已经有专门开关的（--fast、精度、显存模式等）不放这里
_COMFY_PRESETS = [
    (TRITON_FLAG, "量化模型 Triton 加速",
     "int8 / ConvRot 等量化模型走 Triton 内核，不加的话出图时间是 2 倍多。上面「Triton 内核」选自动时启动器会自己加，一般不用点"),
    ("--disable-dynamic-vram", "关掉动态显存",
     "新版 ComfyUI 的动态显存管理出问题（爆显存、莫名变慢）时试试，改回按估算装载模型"),
    ("--disable-smart-memory", "出图后腾出显存",
     "模型用完就挪回内存，不留在显存里。显存要让给别的程序时用；连续出图会变慢"),
    ("--preview-method auto", "采样时显示预览", "采样过程中在节点上显示预览图"),
    ("--cache-none", "不缓存节点结果", "省内存和显存，代价是每次都把所有节点重跑一遍"),
]
_WEBUI_PRESETS = [
    ("--cuda-stream", "CUDA 流加速", "用异步 CUDA 流搬模型，一般更快；出现花图或报错就去掉"),
    ("--pin-shared-memory", "锁页内存", "模型在内存和显存之间搬得更快，会多占一些内存"),
    ("--disable-smart-memory", "出图后腾出显存",
     "模型用完就挪回内存，不留在显存里。显存要让给别的程序时用；连续出图会变慢"),
]


def extra_presets(cfg):
    """这个实例能用的快捷预设 [{arg, label, title}]：本体不认的参数、已经有专门开关的不给"""
    import config_manager as cm
    root = (cfg.get("webui_root") or "").strip()
    if cm.is_comfy(cfg):
        comfy_dir = cm.comfy_layout(root)[0]
        items = [p for p in _COMFY_PRESETS
                 if not comfy_dir or comfy_declares(comfy_dir, p[0].split()[0])]
    else:
        declared = cm.declared_args(root)
        items = [p for p in _WEBUI_PRESETS
                 if (declared is None or p[0] in declared)
                 and not (p[0] == "--pin-shared-memory" and cfg.get("webui_branch") == "neo2")]   # 新版 Neo 有勾选框
    return [{"arg": a, "label": lb, "title": t} for a, lb, t in items]
