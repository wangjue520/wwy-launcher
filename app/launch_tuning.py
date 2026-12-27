# -*- coding: utf-8 -*-
"""
启动参数自动档：换成启动器以后出图不该变慢。

  - ComfyUI 环境里装了 triton、torch 是 CUDA 12 版、本体又认 --enable-triton-backend 时自动加上
    （int8 / ConvRot 这类量化模型不加，出图时间是 2 倍多：3090 上 U1.6 int8 两百万像素 8 步，加了 11.6 秒、不加 29 秒；ComfyUI 自己默认不开）；
  - 第一次用启动器启动某个实例时，把原来启动脚本（ComfyUI 的 run_nvidia_gpu.bat、
    WebUI 的 webui-user.bat / webui.settings.bat）里的加速参数搬进实例配置；
  - 找出会拖慢出图的设置，给「高级选项」页顶部的提示条用；
  - Forge Neo 的智能加速参数：ComfyUI 默认就开、Neo 默认全关的那几项，按环境自动加上。
    用户改过性能相关的参数就只用用户的，一个都不自动加；
  - 启动失败时用的稳妥参数（safe_cfg）：去掉所有加速 / 实验性参数，端口、路径、登录密码这些照旧。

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


def has_native_kernels(py):
    """
    这个环境的 torch 是不是 CUDA 13 及以上的：量化模型自带的加速内核只在这时能用
    （comfy/quant_ops.py、Neo 的 backend/quant_ops.py 见到 CUDA 12 就把它关掉）。
    4090 D 实测 MOSS int8（1024、每张秒数）：cu128 不开 Triton 29.0、开 9.1；cu130 开不开都是 6.1，带 LoRA 也一样。
    看不出是哪个 CUDA 版的按「不能用」算，照旧加 Triton。
    """
    import comfy_nodes
    import cuda_compat as cc
    v = cc.tag_cuda(cc.installed_torch_tag(comfy_nodes.site_packages_dirs(py))[1])
    return bool(v) and v >= (13, 0)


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
    if not triton_available(cfg) or has_native_kernels(comfy_env(cfg)[1]) or auto_blocked(cfg, (cfg.get("webui_root") or "").strip()):
        return None
    return TRITON_FLAG


# ------------------------------------------------- Forge Neo：智能加速参数 ----

# 性能相关的实例设置和它们的默认值。有一项不是默认值，就算「用户改过」
PERF_DEFAULTS = {
    "vram_mode": "auto", "precision_mode": "auto", "always_offload_from_vram": False, "reserve_vram_gb": "",
    "cuda_malloc": False, "install_xformers": False, "install_flash": False, "install_sage": False,
    "unet_precision": "auto", "vae_precision": "auto", "text_enc_precision": "auto", "attention_impl": "auto",
    "fast_fp16": False, "pin_shared_memory": False, "expandable_segments": False,
    "comfy_sage": False, "comfy_flash": False, "comfy_fast": False,
}

# 追加参数里算「性能相关」的（写了就算用户改过；稳妥参数里也会去掉）
_PERF_FLAG_RE = re.compile(
    r"^--(?:"
    r"enable-triton-backend|disable-triton-backend|fast(?:-.*)?|autotune|deterministic|force-w4a8|directml"
    r"|(?:cuda|disable-cuda)-malloc|cuda-stream|expandable-segments|pin-shared-memory|disable-pinned-memory"
    r"|(?:disable-)?async-offload|(?:enable|disable)-dynamic-vram|disable-smart-memory|(?:disable-)?fast-disk"
    r"|force-non-blocking|force-channels-last|opt-.*|(?:disable-)?mmap(?:-.*)?|disable-nvml-pressure|pynvml"
    r"|gpu-only|highvram|normalvram|lowvram|novram|cpu|medvram.*|lowram|always-.*|(?:all|unet|vae|clip)-in-.*"
    r"|reserve-vram|vram-headroom|cache-.*|high-ram|precision|no-half.*|upcast-sampling|tiled-conv2d"
    r"|force-(?:fp|upcast).*|dont-upcast-attention|(?:cpu|fp\d+|bf16)[_-].*|supports-fp8-compute"
    r"|(?:disable-)?(?:sage|flash|xformers)|sage-function|force-xformers-.*|reinstall-xformers|nunchaku"
    r"|use-.*attention|attention-.*|disable-attention-upcast"
    r")$")


def is_perf_flag(flag):
    return bool(_PERF_FLAG_RE.match((flag or "").split("=", 1)[0]))


def _perf_items(cfg):
    """这个实例上真的起作用的性能设置项（别的分支留下的旧值界面上看不见，不能算用户改过）"""
    import config_manager as cm
    comfy = cm.is_comfy(cfg)
    for key, default in PERF_DEFAULTS.items():
        if key.startswith("comfy_") != comfy and (key.startswith("comfy_") or key.startswith("install_")):
            continue
        if key == "always_offload_from_vram" and cm.uses_new_neo_args(cfg):
            continue
        yield key, default


def user_tuned(cfg):
    """用户有没有自己调过性能相关的参数（设置项或者「自定义追加参数」）。端口、监听、主题这些不算"""
    for key, default in _perf_items(cfg):
        v = cfg.get(key)
        if v in (None, "", False) or v == default or (key == "reserve_vram_gb" and str(v) in ("0", "0.0")):
            continue
        return True
    return any(is_perf_flag(flag) for flag, _ in group_flags(split_args(cfg.get("extra_args"))))


def smart_mode(cfg):
    return "off" if str(cfg.get("smart_args") or "auto").lower() == "off" else "auto"


def forge_python(cfg, root):
    """Forge 实际用的 python.exe（跟 build_launch_env_overrides 的取法一致）；还没建出来返回空串"""
    import config_manager as cm
    venv = os.path.join(root, "venv")
    custom = (cfg.get("custom_python_path") or "").strip().strip('"')
    bundled = "" if custom else (cm.detect_bundled_python(root) or "")
    if bundled and not cm.venv_is_usable(venv):
        return bundled if os.path.isfile(bundled) else ""
    for rel in (("Scripts", "python.exe"), ("bin", "python")):
        py = os.path.join(venv, *rel)
        if os.path.isfile(py):
            return py
    return ""


def smart_args(cfg, root):
    """
    Forge Neo 这次启动该自动加的加速参数 [(参数, 为什么)]。
    用户改过性能相关的参数时一个都不加：只用用户自己的。上次因为它们没启动起来的也不加。
    """
    if not root or smart_mode(cfg) == "off" or user_tuned(cfg) or auto_blocked(cfg, root):
        return []
    return neo_speed_args(cfg, root)


def neo_speed_args(cfg, root):
    """
    Forge Neo 在这台电脑上推荐开的加速参数 [(参数, 为什么)]。

    这几项 ComfyUI 默认就开（或启动器已经自动开），Neo 默认关着。只给本体声明过、环境里也具备条件的；
    会改画面或偶尔出黑图的（Sage、fp16 累加等）不在里面，留给用户自己开。
    --cuda-malloc 也不加：4090 D 上 Anima / MOSS 各跑两轮，和不加相差不到 1%，官方还提示可能不稳定。
    """
    import config_manager as cm
    if not root or cm.is_comfy(cfg) or not cm.uses_new_neo_args(cfg) or cfg.get("gpu_backend") == "rocm":
        return []
    declared = cm.declared_args(root)
    if not declared:
        return []
    import cuda_compat as cc
    with cc.device_scope(cfg.get("gpu_device_id")):
        if not cc.gpu_names():
            return []              # 没有 N 卡（或查不到）：这几项都只对 N 卡有用
    out = []
    if TRITON_FLAG in declared and neo_triton_ready(cfg, root):
        out.append((TRITON_FLAG, "量化模型走 Triton 内核"))
    return out


def launch_sig(cfg, root):
    """「环境 + 用户自己的性能参数」的指纹：本体更新、换了 torch / triton、用户改了参数，都会变"""
    import comfy_nodes
    import config_manager as cm
    if cm.is_comfy(cfg):
        comfy_dir, py = cm.comfy_layout(root)[0], comfy_env(dict(cfg, webui_root=root))[1]
        files = [os.path.join(comfy_dir or root, "comfy", "cli_args.py")]
    else:
        py = forge_python(cfg, root)
        files = [os.path.join(root, "backend", "args.py"), os.path.join(root, "modules", "cmd_args.py")]
    parts = []
    for path in files:
        try:
            parts.append(str(int(os.path.getmtime(path))))
        except OSError:
            parts.append("-")
    for d in comfy_nodes.site_packages_dirs(py):
        try:
            parts += sorted(n for n in os.listdir(d) if re.match(r"(?:torch|triton[_a-z]*)-[^\\/]*\.dist-info$", n))
        except OSError:
            pass
    parts += [f"{k}={cfg.get(k)}" for k, d in _perf_items(cfg) if cfg.get(k) not in (None, "", d)]
    parts += [" ".join([f] + v) for f, v in group_flags(split_args(cfg.get("extra_args"))) if is_perf_flag(f)]
    return "|".join(parts)


def _failed_record(cfg, root):
    """上次「自己的参数没启动起来、换稳妥参数才起来」的记录；环境或参数变过就不算数了，返回 {}"""
    rec = cfg.get("safe_launch")
    if not isinstance(rec, dict) or not rec.get("sig") or not root:
        return {}
    return rec if rec["sig"] == launch_sig(cfg, root) else {}


def auto_blocked(cfg, root):
    """带着启动器自动加的参数启动失败过：环境没变之前不再自动加，免得每次都先失败一遍"""
    return bool(_failed_record(cfg, root).get("block_auto"))


def auto_args(cfg, root):
    """这次启动里由启动器自动加的加速参数（不含用户自己写的）"""
    import config_manager as cm
    if cm.is_comfy(cfg):
        a = comfy_triton_arg(cfg) if triton_mode(cfg) == "auto" else None
        return [a] if a else []
    return [a for a, _ in smart_args(cfg, root)]


def neo_triton_ready(cfg, root):
    """该不该给 Neo 开 Triton：包都装了，而且 torch 太旧、自带的内核用不了"""
    py = forge_python(cfg, root)
    return (bool(py) and pkg_installed(py, "triton") and pkg_installed(py, "comfy_kitchen")
            and not has_native_kernels(py))


# ------------------------------------------------------ 启动失败后的稳妥参数 ----

# 往省显存方向调的，去掉反而可能起不来 / 爆显存，稳妥参数里保留
_SAFE_KEEP = {"vram_mode": ("low", "no_vram", "cpu"), "precision_mode": ("fp32",),
              "attention_impl": ("pytorch",), "always_offload_from_vram": (True,)}
_SAFE_KEEP_FLAGS = ("--lowvram", "--novram", "--cpu", "--always-low-vram", "--always-no-vram", "--always-cpu",
                    "--always-offload-from-vram", "--medvram", "--medvram-sdxl", "--disable-sage", "--disable-flash",
                    "--disable-xformers", "--directml", "--precision", "--no-half", "--no-half-vae", "--force-fp32",
                    TRITON_OFF_FLAG, "--disable-cuda-malloc", "--disable-dynamic-vram", "--disable-async-offload",
                    "--disable-pinned-memory", "--use-pytorch-cross-attention", "--attention-pytorch")
_LOGIN_FLAGS = {"--gradio-auth", "--gradio-auth-path", "--api-auth"}
# Neo 只要环境里装了这些库就会自己用上，光是不加参数关不掉
_NEO_DISABLE = ("--disable-sage", "--disable-flash", "--disable-xformers")


def program_flags(cfg, root):
    """这个程序声明过的全部启动参数；读不到参数定义时返回 None"""
    import config_manager as cm
    if not cm.is_comfy(cfg):
        return cm.declared_args(root)
    comfy_dir = cm.comfy_layout(root)[0]
    if not comfy_dir:
        return None
    text = _read(os.path.join(comfy_dir, "comfy", "cli_args.py"))
    return set(re.findall(r"""["'](--[A-Za-z0-9][\w-]*)["']""", text)) or None


def safe_cfg(cfg, root, error=""):
    """
    启动失败后重试用的配置，返回 (配置, 去掉了哪些参数)；没有可去掉的返回 (None, [])。

    去掉：启动器自动加的、所有加速 / 实验性开关、程序不认识的追加参数。
    保留：端口、监听、登录密码、模型路径这些和性能无关的，还有往省显存方向调的。
    error 是这次启动的输出：里面点名说不认识 / 填错的追加参数，不管是哪一类都去掉。
    只是这一次启动用，用户存的设置一个字都不改。
    """
    import config_manager as cm
    before = _tokens(cfg, root)
    safe = dict(cfg, smart_args="off", comfy_triton_backend="off")
    for key, default in PERF_DEFAULTS.items():
        if cfg.get(key) not in _SAFE_KEEP.get(key, ()):
            safe[key] = default
    flags = program_flags(cfg, root)
    blamed = blamed_flags(error)
    if blamed & _LOGIN_FLAGS:
        return None, []            # 去掉登录密码再启动，开着局域网访问的话谁都能进来：让用户自己改对
    kept = []
    for flag, vals in group_flags(split_args(cfg.get("extra_args"))):
        name = flag.split("=", 1)[0]
        if name in blamed or (is_perf_flag(name) and name not in _SAFE_KEEP_FLAGS):
            continue
        if cm.is_comfy(cfg) and flags is not None and name not in flags:
            continue               # Forge 的扩展能自己加参数（preload.py），认不全，不在这里判
        kept += [flag] + vals
    before_flags = {f for f, _ in group_flags(before)}
    if not cm.is_comfy(cfg) and cm.uses_new_neo_args(cfg) and flags:
        py = forge_python(cfg, root)
        for flag, pkg in zip(_NEO_DISABLE, ("sageattention", "flash_attn", "xformers")):
            if flag in flags and flag not in kept and py and pkg_installed(py, pkg):
                kept.append(flag)
    safe["extra_args"] = join_args(kept)
    after = _tokens(safe, root)
    if after == before:
        return None, []
    after_flags = {f for f, _ in group_flags(after)}
    return safe, [" ".join([f] + v) for f, v in group_flags(before) if f not in after_flags and f in before_flags]


def _tokens(cfg, root):
    import config_manager as cm
    return split_args(cm.build_commandline_args(cfg, root))


# 这些失败换参数救不了：显卡驱动、torch 本身、网络、端口
_NOT_ARGS_RE = re.compile(
    r"please update your gpu driver|driver on your system is too old|cuda driver version is insufficient"
    r"|couldn't install |no kernel image is available|operator torchvision::nms does not exist"
    r"|torch is not able to (?:use gpu|access any compute device)", re.IGNORECASE)
_ARG_ERROR_RE = re.compile(r"error: (?:unrecognized arguments|argument |ambiguous option|expected )[^\r\n]*", re.IGNORECASE)


def args_error(text):
    """argparse 报的参数错误那一行；没有返回空串"""
    m = _ARG_ERROR_RE.search(text or "")
    return m.group(0).strip() if m else ""


def blamed_flags(text):
    """argparse 的报错里点了名的参数：unrecognized arguments: --a 1 --b / argument --c: invalid int value ..."""
    line = args_error(text)
    if "unrecognized arguments:" in line.lower():
        return {f.split("=", 1)[0] for f, _ in group_flags(split_args(line.split(":", 2)[-1]))}
    m = re.search(r"error: (?:argument|ambiguous option:) ([^\s:]+)", line, re.IGNORECASE)
    return {n.split("=", 1)[0] for n in m.group(1).split("/")} if m else set()


# ------------------------------------------------------ 应用推荐 / 恢复默认 ----

def recommended_changes(cfg, root, vram_mb=0):
    """
    「应用推荐参数」要写的实例配置：改掉已知会拖慢出图的设置，加上这台电脑推荐开的加速参数。
    其他的一律不动——用户为了不出黑图加的 --disable-sage、VAE FP32 这些照旧。
    """
    out = {}
    now = dict(cfg)
    for h in hints(now, vram_mb):
        if h["id"] in _NOT_RECOMMENDED:
            continue
        out.update(h["fix"])
        now.update(h["fix"])
    extra = split_args(now.get("extra_args"))
    if TRITON_OFF_FLAG in extra:
        extra = [a for a in extra if a != TRITON_OFF_FLAG]
    for flag, _ in neo_speed_args(now, root):
        if flag in extra:
            continue
        if flag == "--cuda-malloc":
            out["cuda_malloc"] = True
        else:
            extra.append(flag)
    text = join_args(extra)
    if text != join_args(split_args(cfg.get("extra_args"))):
        out["extra_args"] = text
    else:
        out.pop("extra_args", None)
    return {k: v for k, v in out.items() if cfg.get(k) != v}


# 这几条提示不算「推荐」：Sage 在个别模型上会出黑图；上次没启动起来的那条不是拖慢
_NOT_RECOMMENDED = ("sage_unused", "safe_launch")


def default_changes(cfg):
    """「恢复默认参数」要写的实例配置：性能参数全部回到刚装好的样子；端口、路径、登录这些不动"""
    out = {k: d for k, d in PERF_DEFAULTS.items() if cfg.get(k) not in (d, None)}
    if triton_mode(cfg) != "auto":
        out["comfy_triton_backend"] = "auto"
    if smart_mode(cfg) != "auto":
        out["smart_args"] = "auto"
    kept, dropped = [], False
    for flag, vals in group_flags(split_args(cfg.get("extra_args"))):
        if is_perf_flag(flag):
            dropped = True
        else:
            kept += [flag] + vals
    if dropped:
        out["extra_args"] = join_args(kept)
    return out


def join_args(tokens):
    """split_args 的反操作：带空格的值重新加上引号"""
    return " ".join(f'"{t}"' if re.search(r"\s", t) and '"' not in t else t for t in tokens)


def arg_sets(cfg, vram_mb=0):
    """高级选项页两个按钮用：{recommended / default: {changes, before, after}}，before / after 是启动参数的文字"""
    root = (cfg.get("webui_root") or "").strip()
    before = _tokens(cfg, root or None)
    out = {}
    for name, changes in (("recommended", recommended_changes(cfg, root, vram_mb)), ("default", default_changes(cfg))):
        after = _tokens(dict(cfg, **changes), root or None)
        b, a = ([" ".join([f] + v) for f, v in group_flags(t)] for t in (before, after))
        out[name] = {"changes": changes, "removed": [x for x in b if x not in a], "added": [x for x in a if x not in b]}
    return out


def worth_retry(text):
    """这次启动失败值不值得换稳妥参数再试一次"""
    return not _NOT_ARGS_RE.search(text or "")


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
            # 只要到「> 日志.txt」「|| pause」这类命令行符号为止（引号里的不算）
            rest = re.match(r'(?:"[^"]*"|[^"<>|&])*', m.group(1)).group(0)
            if m.group(1)[len(rest):len(rest) + 1] in ("<", ">"):
                rest = re.sub(r"(^|\s)\d$", "", rest)          # 2> 前面的那个 2
            return [t for t in split_args(rest) if t != "%*"]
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
    if cm.is_comfy(cfg):
        import torch_upgrade
        py = comfy_env(dict(cfg, webui_root=root))[1]
        torch_upgrade.recover(py, log)
        if (torch_upgrade.status(cfg, py) or {}).get("state") == "old":
            log("[启动器] 这个环境的 torch 是 CUDA 12 版，跑 int8 / ConvRot 等量化模型会慢一截。"
                "可以在 高级选项 → torch 版本 里一键换成 CUDA 13 版\n")
    if cm.is_comfy(cfg) and triton_mode(cfg) == "auto" and comfy_triton_arg(cfg):
        log("[启动器] 这个环境的 torch 不是 CUDA 13 版，已自动加上 --enable-triton-backend（int8 / ConvRot 等量化模型不加会慢很多）。"
            "不想要：高级选项 → ComfyUI 加速 → Triton 内核 选「关」\n")
    auto = smart_args(cfg, root)
    if auto:
        log("[启动器] 智能加速参数（按你的显卡和环境自动加的）：" + "、".join(f"{a}（{why}）" for a, why in auto) +
            "。自己改过性能参数就只用你改的；不想要：高级选项 → 智能加速参数 选「关」\n")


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
        if triton_mode(cfg) == "off" and TRITON_FLAG not in extra and triton_available(cfg) \
                and not has_native_kernels(comfy_env(cfg)[1]):
            add("triton_off", "环境里装了 triton，但「Triton 内核」选了关：int8 / ConvRot 这类量化模型出图时间会是 2 倍多。",
                {"comfy_triton_backend": "auto"}, "改回自动")
        py = comfy_env(cfg)[1]
        if (not cfg.get("comfy_sage") and "--use-sage-attention" not in extra
                and cfg.get("gpu_backend") != "rocm" and pkg_installed(py, "sageattention")):
            add("sage_unused", "环境里装了 sageattention 但没启用（ComfyUI 不会自己用）。开了一般更快；"
                               "个别模型出黑图时再关掉。", {"comfy_sage": True}, "启用")

    root = (cfg.get("webui_root") or "").strip()
    rec = _failed_record(cfg, root)
    if rec.get("dropped"):
        add("safe_launch", "上次用你设的参数没启动起来，启动器换成稳妥参数才启动成功。没用上的参数："
                           + str(rec["dropped"]), default_changes(cfg), "恢复默认参数")
    if (not comfy and new_args and cfg.get("gpu_backend") != "rocm" and TRITON_FLAG not in extra
            and (user_tuned(cfg) or smart_mode(cfg) == "off")
            and TRITON_FLAG in (cm.declared_args(root) or ()) and neo_triton_ready(cfg, root)):
        # 用户改过参数，启动器就不自动加了；只提醒，加不加由用户定
        add("neo_triton", "环境里装了 triton 但没启用：int8 / ConvRot 这类量化模型出图会慢很多。"
                          "你自己设过启动参数，所以启动器没有自动加。",
            {"extra_args": ((cfg.get("extra_args") or "") + " " + TRITON_FLAG).strip()}, "加上")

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
     "torch 是 CUDA 12 版时，int8 / ConvRot 等量化模型不加会慢很多；CUDA 13 版加不加一样快。上面「Triton 内核」选自动时启动器会自己加，一般不用点"),
    ("--disable-dynamic-vram", "关掉动态显存",
     "新版 ComfyUI 的动态显存管理出问题（爆显存、莫名变慢）时试试，改回按估算装载模型"),
    ("--disable-smart-memory", "出图后腾出显存",
     "模型用完就挪回内存，不留在显存里。显存要让给别的程序时用；连续出图会变慢"),
    ("--preview-method auto", "采样时显示预览", "采样过程中在节点上显示预览图"),
    ("--cache-none", "不缓存节点结果", "省内存和显存，代价是每次都把所有节点重跑一遍"),
]
_WEBUI_PRESETS = [
    (TRITON_FLAG, "量化模型 Triton 加速",
     "torch 是 CUDA 12 版时，int8 / ConvRot 等量化模型不加会慢很多；CUDA 13 版加不加一样快。没改过性能参数时启动器会自己加，一般不用点"),
    ("--cuda-stream", "CUDA 流加速", "用异步 CUDA 流搬模型，一般更快；出现花图或报错就去掉"),
    ("--pin-shared-memory", "锁页内存", "模型在内存和显存之间搬得更快，会多占一些内存"),
    ("--disable-smart-memory", "出图后腾出显存",
     "模型用完就挪回内存，不留在显存里。显存要让给别的程序时用；连续出图会变慢"),
]


def unknown_extra(cfg):
    """「自定义追加参数」里 ComfyUI 不认识的（写错了 / 新版删掉了），加上会启动失败。Forge 的扩展能自己加参数，不判"""
    import config_manager as cm
    if not cm.is_comfy(cfg):
        return []
    flags = program_flags(cfg, (cfg.get("webui_root") or "").strip())
    if flags is None:
        return []
    return [f for f, _ in group_flags(split_args(cfg.get("extra_args"))) if f.split("=", 1)[0] not in flags]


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
