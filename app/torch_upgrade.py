# -*- coding: utf-8 -*-
"""
ComfyUI 环境里的 torch：CUDA 12 版换成 CUDA 13 版，换完不满意还能换回来。

为什么要换：ComfyUI 见到 CUDA 12 的 torch 就把量化模型自带的加速内核关掉（comfy/quant_ops.py）。
4090 D 上 MOSS int8 每张：cu128 29 秒、加 Triton 9.1 秒、cu130 6.1 秒。

怎么换才稳：
  - 能不变版本号就不变（2.11.0+cu128 → 2.11.0+cu130），插件基本感觉不到；
  - 新版先下好，再动环境；
  - 旧版整个挪到 <Python 目录>/.launcher_torch_old 里（同一块盘上改名，瞬间完成），不删；
  - 装着 xformers 的话一起换成配套的版本，换回时也一起搬回；
  - 装完真的用显卡算一次，原来能用的、跟着 torch 编译的包也再导入一遍，有一样不行就搬回旧版；
  - 换到一半断电 / 被关掉：info.json 里 done 还是 false，下次启动实例前自动搬回去。

这里不碰界面和配置；下载、安装由调用方（launcher_api/torchup.py）传进来。
"""
import glob
import json
import os
import shutil
import subprocess
import time

import cuda_compat as cc

TAG = "cu130"
OLDEST = (2, 9)            # cu130 从 torch 2.9 开始有
BACKUP_NAME = ".launcher_torch_old"
_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

# 包名 → 它在 site-packages 里的目录 / 文件
FAMILY = {
    "torch": ("torch", "torchgen", "functorch", "torch.libs", "torch-*.dist-info"),
    "torchvision": ("torchvision", "torchvision.libs", "torchvision-*.dist-info"),
    "torchaudio": ("torchaudio", "torio", "torchaudio.libs", "torchaudio-*.dist-info"),
}

# 跟着 torch 一起换、一起搬回的。xformers 按 CUDA 版本编译，cu128 版在 cu130 的 torch 下缺 DLL，
# 但同一个索引里有 cu130 版，换成它就行
PACKS = dict(FAMILY, xformers=("xformers", "xformers-*.dist-info"))

# 装的时候就跟某一版 torch 绑定的包：换之前能导入的，换之后也得能导入
BOUND = {
    "sageattention": "import sageattention",
    "flash_attn": "import flash_attn",
    "xformers": "import xformers._cpp_lib as c; assert getattr(c, '_cpp_library_load_exception', None) is None",
    "nunchaku": "import nunchaku",
    "torchao": "import torchao",
    "bitsandbytes": "import bitsandbytes",
    "pytorch3d": "import pytorch3d._C",
    "detectron2": "import detectron2._C",
    "mmcv": "import mmcv.ops",
    "nvdiffrast": "import nvdiffrast.torch",
}

_CHECK = """
import torch
assert torch.cuda.is_available(), 'torch.cuda.is_available() = False'
x = torch.ones(64, 64, device='cuda')
assert float((x @ x)[0, 0]) == 64.0
import importlib.util as u
if u.find_spec('torchvision'):
    import torchvision
    torchvision.ops.nms(torch.tensor([[0., 0., 9., 9.]], device='cuda'), torch.tensor([1.], device='cuda'), 0.5)
if u.find_spec('torchaudio'):
    import torchaudio
print('TORCH_OK', torch.__version__)
"""


class UpgradeError(Exception):
    """给用户看的失败原因"""


def site_dir(py):
    """py 的 site-packages 里装着 torch 的那一个；没有返回空串"""
    import comfy_nodes
    for sp in comfy_nodes.site_packages_dirs(py):
        if glob.glob(os.path.join(sp, "torch-*.dist-info")) or os.path.isdir(os.path.join(sp, "torch")):
            return sp
    return ""


def _backup_dir(sp):
    return os.path.join(os.path.dirname(os.path.dirname(sp)), BACKUP_NAME)


def _find_backup(py):
    """(site-packages, 备份目录, info)；没有备份返回 None。torch 挪走后 site_dir 认不出来，所以挨个看"""
    import comfy_nodes
    for sp in comfy_nodes.site_packages_dirs(py):
        bak = _backup_dir(sp)
        if not os.path.isdir(sp) or not os.path.isdir(bak):
            continue
        return sp, bak, _read_info(bak)
    return None


def _whole(bak):
    """留着的旧版还能不能用来换回：torch 本体和它的版本信息都在"""
    return os.path.isfile(os.path.join(bak, "torch", "__init__.py")) and bool(installed(bak).get("torch"))


def _read_info(bak):
    try:
        with open(os.path.join(bak, "info.json"), encoding="utf-8") as f:
            info = json.load(f)
    except (OSError, ValueError):
        return {}
    return info if isinstance(info, dict) else {}


def _write_info(bak, info):
    tmp = os.path.join(bak, "info.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(info, f, ensure_ascii=False)
    os.replace(tmp, os.path.join(bak, "info.json"))


def installed(sp):
    """{'torch': '2.11.0+cu128', …}：site-packages 里 torch 三件套的版本"""
    out = {}
    for name in FAMILY:
        for d in glob.glob(os.path.join(sp, f"{name}-*.dist-info")):
            out[name] = os.path.basename(d)[len(name) + 1:-len(".dist-info")]
    return out


def status(cfg, py):
    """
    这个 ComfyUI 环境的 torch 要不要换，返回 None（不用管）或 {state, version, …}：
      old       CUDA 12 版，这台电脑能换成 CUDA 13 版
      driver    CUDA 12 版，显卡驱动太旧，得先升驱动
      upgraded  已经换过，旧版还留着
    """
    if os.name != "nt" or not py or cfg.get("gpu_backend") == "rocm":
        return None
    found = _find_backup(py)
    if found and found[2].get("done") and _whole(found[1]) and installed(found[0]).get("torch") == found[2].get("to"):
        info = found[2]
        return {"state": "upgraded", "version": info.get("to", ""), "old": info.get("from", ""),
                "gb": round((info.get("size") or 0) / 1024 ** 3, 1)}
    sp = site_dir(py)
    ver, tag = cc.installed_torch_tag([sp]) if sp else (None, None)
    have = cc.tag_cuda(tag)
    if not have or have >= (13, 0):
        return None
    with cc.device_scope(cfg.get("gpu_device_id")):
        if not cc.gpu_names() or cc.is_legacy_gpu() or cc.is_unsupported_gpu():
            return None                       # 没有 N 卡；或者老架构卡，CUDA 13 不支持它
        driver = cc.driver_cuda_version()
    if not driver:
        return None
    if driver[0] < 13:
        return {"state": "driver", "version": f"{ver}+{tag}", "need": cc.driver_min_for(13)}
    return {"state": "old", "version": f"{ver}+{tag}"}


# ------------------------------------------------------------ 选版本 ----

def pick(have, avail):
    """
    have：installed() 的结果；avail：{包名: cu130 下有的版本号集合}。返回要装的 [(包名, '2.11.0+cu130')]。
    版本号能不变就不变；2.9 之前的没有 cu130，换成最早的 2.9。选不出来抛 UpgradeError。
    """
    base = {n: v.split("+", 1)[0] for n, v in have.items()}
    want, vers = base.get("torch", ""), avail.get("torch") or set()
    if want in vers:
        torch_v = want
    else:
        series = ".".join(want.split(".")[:2]) + "."
        if cc._vkey(want)[:2] < OLDEST:
            series = "%d.%d." % OLDEST
        torch_v = max((v for v in vers if v.startswith(series)), key=cc._vkey, default="")
    if not torch_v:
        raise UpgradeError(f"没有找到能替换 torch {want} 的 {TAG} 版本")
    out = [("torch", torch_v)]
    minor = torch_v.split(".")[1]
    for name, prefix in (("torchvision", f"0.{int(minor) + 15}."), ("torchaudio", f"2.{minor}.")):
        if name not in base:
            continue
        vers = avail.get(name) or set()
        v = base[name] if torch_v == want and base[name] in vers else \
            max((x for x in vers if x.startswith(prefix)), key=cc._vkey, default="")
        if v:
            out.append((name, v))
        elif name == "torchvision":
            raise UpgradeError(f"没有找到配 torch {torch_v} 的 torchvision")
        # torchaudio 从 2.12 起不再按 CUDA 分版本发布，没有对应的就不动它
    return [(n, f"{v}+{TAG}") for n, v in out]


def xformers_version(sp):
    """site-packages 里 xformers 的版本号；没装返回空串"""
    for d in glob.glob(os.path.join(glob.escape(sp), "xformers-*.dist-info")):
        return os.path.basename(d)[len("xformers-"):-len(".dist-info")]
    return ""


def pick_xformers(torch_v, have, avail):
    """
    配 torch_v（'2.11.0'）的 xformers 版本，没有返回空串。每版 xformers 写死了要哪版 torch：
    0.0.33 要 2.9.0，0.0.33.post2 要 2.9.1，0.0.34 要 2.10.0，0.0.35 起 2.10 以上都行。
    """
    exact = {"2.9.0": "0.0.33", "2.9.1": "0.0.33.post2"}.get(torch_v)
    if exact:
        return exact if exact in avail else ""
    if cc._vkey(torch_v)[:2] < (2, 10):
        return ""
    fit = [v for v in avail if cc._vkey(v) >= (0, 0, 35) or (v == "0.0.34" and torch_v == "2.10.0")]
    return have if have in fit else min(fit, key=cc._vkey, default="")


# ------------------------------------------------------------ 挪开 / 搬回 ----

def _entries(sp, names):
    out = []
    for name in names:
        for pat in PACKS[name]:
            out += glob.glob(os.path.join(glob.escape(sp), pat))
    return out


def _tree_size(paths):
    n = 0
    for p in paths:
        for d, _dirs, files in os.walk(p):
            for f in files:
                try:
                    n += os.path.getsize(os.path.join(d, f))
                except OSError:
                    pass
    return n


def _move(src, dst):
    """改名；刚退出的程序、杀毒软件会短暂占着文件，多试几次"""
    for i in range(6):
        try:
            os.rename(src, dst)
            return
        except OSError:
            if i == 5:
                raise
            time.sleep(0.5)


def move_out(sp, names, version, target):
    """把 names 这几个包挪进备份目录。挪不动（被占用）就搬回去并抛 UpgradeError"""
    bak = _backup_dir(sp)
    if os.path.isdir(bak):
        if not _read_info(bak).get("done"):
            raise UpgradeError("上次换到一半的旧版 torch 还在，先启动一次这个实例让它恢复")
        shutil.rmtree(bak)                    # 上次换成功后留着的旧版：torch 后来又被别的东西换掉了，用不上了
    items = _entries(sp, names)
    os.makedirs(bak)
    info = {"from": version, "to": target, "names": list(names), "done": False, "moved": False,
            "size": _tree_size(items)}
    _write_info(bak, info)
    try:
        for p in items:
            _move(p, os.path.join(bak, os.path.basename(p)))
    except OSError as e:
        restore_dir(sp, bak, info)
        raise UpgradeError(f"旧的 torch 正在被别的程序占用，挪不开（{e}）。关掉用这个环境的程序再试")
    _write_info(bak, dict(info, moved=True))


def restore_dir(sp, bak, info):
    """
    备份搬回 site-packages，新装的那份删掉。中途断掉再来一次也不会丢东西：
      moved=True   旧的全挪走了，site-packages 里的都是新装的：先清走，再改成 moved=False
      moved=False  备份里的是还没搬回去的旧文件，site-packages 里的都是旧的：只搬，不清
    """
    junk = bak + "_junk"
    if info.get("moved"):
        shutil.rmtree(junk, ignore_errors=True)
        os.makedirs(junk, exist_ok=True)
        # 先记成「没换完」再动：已经换成功的（done=True）换回途中断电，下次启动才知道要接着搬
        _write_info(bak, dict(info, done=False))
        try:
            for p in _entries(sp, [n for n in info.get("names") or [] if n in PACKS]):
                _move(p, os.path.join(junk, os.path.basename(p)))
        except OSError:
            # 有文件被占用：已经挪开的放回去，还是换之前的样子（放不回去就保持「没换完」，下次启动接着搬）
            for n in os.listdir(junk):
                _move(os.path.join(junk, n), os.path.join(sp, n))
            _write_info(bak, info)
            raise
        _write_info(bak, dict(info, moved=False, done=False))
    for n in os.listdir(bak):
        if n not in ("info.json", "info.json.tmp"):
            _move(os.path.join(bak, n), os.path.join(sp, n))
    shutil.rmtree(bak, ignore_errors=True)
    shutil.rmtree(junk, ignore_errors=True)


def finish(sp):
    bak = _backup_dir(sp)
    _write_info(bak, dict(_read_info(bak), done=True))


def revert(py):
    """换回旧版，返回旧版本号"""
    found = _find_backup(py)
    if not found:
        raise UpgradeError("没有找到留着的旧版 torch")
    sp, bak, info = found
    if info.get("done") and not _whole(bak):
        raise UpgradeError("留着的旧版 torch 不完整（可能删到一半），换不回去，现在的版本没有动")
    try:
        restore_dir(sp, bak, info)
    except OSError as e:
        raise UpgradeError(f"torch 正在被别的程序占用，换不回去（{e}）。关掉用这个环境的程序再试")
    return info.get("from", "")


def drop_backup(py):
    """删掉留着的旧版"""
    found = _find_backup(py)
    if not found or not found[2].get("done"):
        return False
    # 先改名再删：删到一半有文件被占用时，剩下的残缺目录不能再被当成「可以换回」的旧版
    gone = found[1] + "_del"
    shutil.rmtree(gone, ignore_errors=True)
    try:
        os.rename(found[1], gone)
    except OSError:
        return False
    shutil.rmtree(gone, ignore_errors=True)
    return not os.path.isdir(gone)


def recover(py, log):
    """启动实例前调：上次换到一半就断了的话，把旧版搬回去。搬不回去抛 UpgradeError：环境是半截的，不能启动"""
    found = _find_backup(py)
    if not found or found[2].get("done"):
        return False
    log("[启动器] 上次升级 torch 没做完，先换回原来的版本 ...\n")
    log(f"[启动器] 已换回 torch {revert(py)}\n")
    return True


# ------------------------------------------------------------ 检查 ----

def _run(py, code, env, timeout=240):
    try:
        r = subprocess.run([py, "-s", "-c", code], capture_output=True, timeout=timeout, env=env,
                           creationflags=_NO_WINDOW)
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)
    text = ((r.stdout or b"") + b"\n" + (r.stderr or b"")).decode("utf-8", "replace").strip()
    return r.returncode == 0, text


def check_torch(py, env):
    """真的用显卡算一次；返回 (能用, 输出的最后一行)"""
    ok, text = _run(py, _CHECK, env)
    return ok and "TORCH_OK" in text, (text.splitlines() or [""])[-1]


_DEPS = """
import json, importlib.metadata as m
from pip._vendor.packaging.requirements import Requirement
from pip._vendor.packaging.utils import canonicalize_name as norm
have, torch_family = {}, ("torch", "torchvision", "torchaudio")
for d in m.distributions():
    if d.metadata["Name"] and d.version:
        have.setdefault(norm(d.metadata["Name"]), d)
lack, old = [], []
for name in torch_family:
    for r in (have[name].requires or []) if name in have else []:
        r = Requirement(r)
        if norm(r.name) in torch_family or (r.marker and not r.marker.evaluate({"extra": ""})):
            continue
        d = have.get(norm(r.name))
        spec = r.name + str(r.specifier)
        if d is None:
            lack.append(spec)
        elif not r.specifier.contains(d.version, prereleases=True):
            old.append(f"{r.name} {d.version}（要 {r.specifier}）")
pins = []
for n, d in have.items():
    try:
        pins.append(str(Requirement(f"{n}=={d.version}")))
    except Exception:
        pass
print("DEPS " + json.dumps([sorted(set(lack)), sorted(set(old)), pins]))
"""


def dep_state(py, env):
    """新版 torch 三件套要的依赖 → (没装的 ['sympy>=1.13'], 版本不合的 [说明], 现有的全部包 ['a==1'])。查不出来都给空"""
    ok, text = _run(py, _DEPS, env)
    for line in text.splitlines() if ok else ():
        if line.startswith("DEPS "):
            try:
                return tuple(json.loads(line[5:]))
            except ValueError:
                break
    return [], [], []


def bound_ok(py, sp, env, names=None):
    """跟着 torch 编译的包里，现在能正常导入的那些"""
    todo = [n for n in (BOUND if names is None else names) if os.path.isdir(os.path.join(sp, n))]
    return [n for n in todo if _run(py, BOUND[n], env)[0]]
