"""Build a cloud instance's launch options without reading the Windows installation."""
from copy import deepcopy
import re
import shlex

import config_manager as cm
import launch_tuning
from cloud_transport import CloudError

PORTS = {"comfy": 8188, "webui": 7860, "trainer": 28100}
_MANAGED = {
    "enable_listen", "enable_share", "port", "autolaunch", "auto_open_browser_on_ready",
    "webui_root", "custom_python_path", "custom_git_path", "bat_file_name",
    "use_portable_env", "webui_variant", "gpu_backend", "amd_gfx", "launch_args_migrated",
    "smart_args", "safe_launch",
}
_NETWORK = {"--port", "--listen", "--server-name", "--server-port", "--share",
            "--autolaunch", "--auto-launch", "--disable-auto-launch", "--ngrok",
            "--gradio-auth", "--gradio-auth-path", "--api-auth", "--enable-cors-header",
            "--cors-allow-origins", "--cors-allow-origins-regex", "--tls-keyfile",
            "--tls-certfile", "--gradio-server-name", "--gradio-server-port"}
_CHOICES = {
    "unet_precision": cm.UNET_PRECISION_OPTIONS_NEO2,
    "vae_precision": cm.VAE_PRECISION_OPTIONS_NEO2,
    "text_enc_precision": cm.TEXT_ENC_PRECISION_OPTIONS_NEO2,
    "attention_impl": cm.ATTENTION_OPTIONS_NEO2,
}


def _extra(text):
    if not isinstance(text, str) or len(text) > 8192 or "\x00" in text:
        raise CloudError("追加参数格式无效")
    if re.search(r"(?i)(?<![a-z0-9])[a-z]:[\\/]|\\\\|\.bat\b|\.exe\b|%[\w]+%|(?:^|[\\/\s=])\.?venv(?:[\\/\s]|$)", text):
        raise CloudError("云端追加参数不能包含 Windows 路径、批处理或 venv 目录")
    try:
        tokens = shlex.split(text)
    except ValueError:
        raise CloudError("追加参数引号未闭合") from None
    groups = []
    for word in tokens:
        if word.startswith("--"):
            if not re.fullmatch(r"--[a-zA-Z0-9_-]+(?:=.*)?", word):
                raise CloudError("追加参数名称无效")
            groups.append([word])
        elif groups:
            groups[-1].append(word)
        else:
            raise CloudError("追加参数应以 -- 开头")
    seen, result = set(), []
    for group in groups:
        flag = group[0].split("=", 1)[0].lower().replace("_", "-")
        # argparse also accepts unique abbreviations, e.g. --lis and --por.
        if flag != "--api" and any(name.startswith(flag) for name in _NETWORK):
            continue
        if tuple(group) not in seen:
            result.extend(group)
            seen.add(tuple(group))
    return result


def migrate(profile):
    out = dict(profile)
    cfg = dict(out.get("config") or {})
    flags = out.pop("flags", None)
    if flags and out.get("kind") != "trainer":
        merged = " ".join([cfg.get("extra_args", ""), *flags])
        cfg["extra_args"] = shlex.join(_extra(merged))
    if cfg:
        out["config"] = cfg
    return out


def update(profile, values):
    if not isinstance(values, dict):
        raise CloudError("values 必须是对象")
    kind = profile["kind"]
    if kind == "trainer":
        raise CloudError("训练器不需要启动参数")
    saved = dict(profile.get("config") or {})
    for key, value in values.items():
        if key not in cm.INSTANCE_KEYS or key in _MANAGED:
            continue
        if key == "webui_branch":
            if kind == "comfy":
                continue
            if value not in ("neo", "neo2"):
                raise CloudError("请选择 Forge Neo 参数版本")
        default = cm.DEFAULT_CONFIG[key]
        if key in ("gpu_device_id", "reserve_vram_gb"):
            value = str(value).strip()
            pattern = r"[0-9]+" if key == "gpu_device_id" else r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)"
            if value and not re.fullmatch(pattern, value):
                raise CloudError("显卡编号或预留显存格式无效")
        elif isinstance(default, bool) and not isinstance(value, bool):
            raise CloudError(key + " 必须是布尔值")
        elif isinstance(default, str) and not isinstance(value, str):
            raise CloudError(key + " 必须是文本")
        if key == "extra_args":
            value = shlex.join(_extra(value))
        saved[key] = value
    result = dict(profile, config=saved)
    cfg = effective(result)
    for key, options in dict(_CHOICES, vram_mode=cm.vram_options_for(cfg),
                             precision_mode=cm.precision_options_for(cfg)).items():
        if key in values and cfg[key] not in {row[1] for row in options}:
            raise CloudError(key + " 选项无效")
    return result


def effective(profile, iid="", name=""):
    kind = profile["kind"]
    if kind == "trainer":
        return {"webui_branch": "trainer"}
    saved = profile.get("config", {})
    branch = profile.get("webui_branch") or saved.get("webui_branch")
    if kind == "comfy":
        branch = "comfyui"
    elif branch not in ("neo", "neo2"):
        branch = cm.DEFAULT_CONFIG["webui_branch"]
    # Match instance_config_get's merged view, never project the user's global
    # credentials, actual Windows installation or active local instance into it.
    changes = {k: v for k, v in saved.items() if k in cm.INSTANCE_KEYS and k not in _MANAGED}
    inst = cm.make_instance(id=iid or "cloud", name=name, **changes)
    inst["webui_branch"] = branch
    base = deepcopy(cm.DEFAULT_CONFIG)
    base.update(instances=[inst], active_instance="")
    return cm.instance_cfg(base, inst["id"])


def argv(profile):
    kind = profile["kind"]
    if kind == "trainer":
        return []
    cfg = effective(profile)
    port = int(profile.get("port") or PORTS[kind])
    if not 1 <= port <= 65535:
        raise CloudError("端口需为 1 到 65535")
    extra = _extra(cfg["extra_args"])
    cfg.update(extra_args="", port=str(port), enable_listen=False, enable_share=False,
               autolaunch=False, auto_open_browser_on_ready=False, comfy_enable_manager=False)
    if kind == "comfy":
        triton = launch_tuning.triton_mode(cfg)
        # Never infer Linux capabilities from the launcher's local Python.
        cfg["comfy_triton_backend"] = "off"
        args = ["--listen", "127.0.0.1", "--disable-auto-launch", *cm.build_comfy_args(cfg)]
        if triton == "on" and launch_tuning.TRITON_OFF_FLAG not in extra:
            args.append(launch_tuning.TRITON_FLAG)
    else:
        # Forge listens on loopback unless --listen is specified. Pass argv
        # directly to launch.py, never through webui.bat or a remote shell.
        args = shlex.split(cm.build_commandline_args(cfg))
    managed = {a.split("=", 1)[0] for a in args if a.startswith("--")}
    for choices in (cm.vram_options_for(cfg), cm.precision_options_for(cfg), *_CHOICES.values()):
        group = {v for _, _, v in choices if v}
        if group & managed:
            managed.update(group)
    skip = False
    for word in extra:
        if word.startswith("--"):
            skip = word.split("=", 1)[0] in managed
        if not skip:
            args.append(word)
    return args


def preview(profile):
    return shlex.join(argv(profile))
