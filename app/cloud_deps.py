# -*- coding: utf-8 -*-
"""
仙宫云（实验功能）要用的 Python 库。

不放进 requirements.txt：绝大多数人用不到，首次部署没必要多下几十 MB，
其中一个装不上也不该影响启动器本身。在实验室打开「仙宫云」时才补装。
"""
import importlib
import importlib.metadata
import importlib.util
import os
import subprocess
import sys
import tempfile

import mirror_manager as mm

# 导入名 → 要装的包
PACKAGES = {
    "paramiko": "paramiko>=3.5,<5",                         # SSH 通道
    "huggingface_hub": "huggingface_hub>=0.34,<2",          # 可选的 HF 中转
    "alibabacloud_oss_v2": "alibabacloud-oss-v2>=1.4,<2",   # 可选的 OSS 中转
    "modelscope_hub": "modelscope-hub==0.7.3",              # 魔搭中转，接口按这个版本写的
}

# 启动器运行时已经加载、不能在进程里换版本的库：cffi 的 .pyd 换了版本，
# 这次运行里再 import paramiko 就会报 Version mismatch
_PINNED = ("cffi", "requests")

_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def missing():
    importlib.invalidate_caches()
    out = []
    for name in PACKAGES:
        try:
            found = importlib.util.find_spec(name)
        except (ImportError, ValueError):
            found = None
        if not found:
            out.append(name)
    return out


def _python():
    """启动器自己的 Python；界面用 pythonw 跑，装库换成同目录的 python.exe"""
    exe = sys.executable
    if os.path.basename(exe).lower() == "pythonw.exe":
        console = os.path.join(os.path.dirname(exe), "python.exe")
        if os.path.isfile(console):
            return console
    return exe


def _versions(names):
    out = []
    for name in names:
        try:
            out.append(f"{name}=={importlib.metadata.version(name)}")
        except importlib.metadata.PackageNotFoundError:
            pass
    return out


def install(cfg, log=lambda text: None, python=None, specs=None):
    """装齐缺的库，按测速顺序换源。成功返回 ""，失败返回给人看的原因"""
    python = python or _python()
    specs = list(specs or PACKAGES.values())
    env = {k: v for k, v in os.environ.items()
           if k.upper() not in ("PYTHONHOME", "PYTHONPATH", "PIP_TARGET", "PIP_USER", "PIP_NO_INDEX")}
    sources = []
    if mm.resolve_mode(cfg, None):
        sources = [(name, ["-i", url]) for name, url in mm.usable_pypi_mirrors(cfg, python)]
    sources.append(("官方源", []))
    last = ""
    with tempfile.TemporaryDirectory(prefix="wwy-cloud-deps-") as tmp:
        pins = os.path.join(tmp, "pins.txt")
        with open(pins, "w", encoding="utf-8") as f:
            f.write("\n".join(_versions(_PINNED)) + "\n")
        for name, args in sources:
            log(f"正在安装仙宫云需要的组件（{name}）…")
            try:
                r = subprocess.run(
                    [python, "-m", "pip", "install", *specs, "-c", pins, *args,
                     "--disable-pip-version-check", "--no-input", "--retries", "1", "--timeout", "20"],
                    capture_output=True, stdin=subprocess.DEVNULL, timeout=900, env=env, creationflags=_NO_WINDOW)
            except subprocess.TimeoutExpired:
                last = "下载超时"
                continue
            except OSError as e:
                return f"没法运行 pip：{e}"
            if r.returncode == 0:
                importlib.invalidate_caches()
                return ""
            lines = [x.strip() for x in ((r.stderr or b"") + b"\n" + (r.stdout or b"")).decode("utf-8", "replace").splitlines()]
            last = next((x for x in reversed(lines) if x.upper().startswith("ERROR")), "") or f"pip 退出码 {r.returncode}"
    return "组件没装上，请检查网络后关掉再打开这个开关重试。" + last[:200]
