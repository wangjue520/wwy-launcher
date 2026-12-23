"""把这台 ComfyUI 的真实位置写成一个小文件，给 WWY 启动器连云端实例时读。

不同作者的镜像，目录、端口、Python 环境、模型放哪都不一样（extra_model_paths.yaml、--base-directory、
包装脚本……），从外面猜总有猜错的；ComfyUI 自己最清楚。只在 Linux 上写，不联网、不改任何设置。
"""
import json
import os
import sys
import threading

FORMAT = 1
# 启动器的模型分类 → ComfyUI 的分类名（新名字在前，老版本只有后面那个）
ROLES = {
    "Checkpoint": ("checkpoints",), "DiffusionModel": ("diffusion_models", "unet"),
    "TextEncoder": ("text_encoders", "clip"), "LoRA": ("loras",), "ControlNet": ("controlnet",),
    "Embedding": ("embeddings",), "VAE": ("vae",), "Upscaler": ("upscale_models",),
}


def writable(path):
    """能往里写（还没建的文件夹看上一级）"""
    path = os.path.abspath(path)
    while not os.path.isdir(path):
        if os.path.lexists(path):
            return False                # 断掉的链接 / 是个文件
        up = os.path.dirname(path)
        if up == path:
            return False
        path = up
    return os.access(path, os.W_OK | os.X_OK)


def pick(dirs, prefer=()):
    """一类模型可能登记了好几个目录：先要默认的，再要第一个写得进去的"""
    dirs = list(dict.fromkeys(os.path.abspath(d) for d in dirs if d))
    order = [d for d in map(os.path.abspath, prefer) if d in dirs] + dirs
    return next((d for d in order if writable(d)), "")


def collect():
    import folder_paths as fp
    from comfy.cli_args import args
    known = fp.folder_names_and_paths
    models = os.path.abspath(fp.models_dir)
    paths = {"models": models, "output": fp.get_output_directory(), "input": fp.get_input_directory()}
    for role, names in ROLES.items():
        name = next((n for n in names if n in known), None)
        if name:
            found = pick(fp.get_folder_paths(name), [os.path.join(models, n) for n in names])
            if found:
                paths[role] = found
    plugins = pick(fp.get_folder_paths("custom_nodes") if "custom_nodes" in known else [])
    if plugins:
        paths["plugins"] = plugins
    with open("/proc/self/stat", encoding="utf-8", errors="replace") as f:
        birth = f.read().rsplit(")", 1)[1].split()[19]
    return {"format": FORMAT, "pid": os.getpid(), "birth": birth, "port": int(args.port),
            "root": os.path.dirname(os.path.realpath(fp.__file__)), "cwd": os.getcwd(),
            "python": sys.executable, "argv": list(sys.argv),
            "paths": {k: os.path.abspath(v) for k, v in paths.items()}}


def places():
    return [os.path.join(os.path.expanduser("~"), ".wwy", "comfy"), "/tmp/.wwy-comfy"]


def write(data, folders=None):
    for folder in folders or places():
        try:
            os.makedirs(folder, mode=0o700, exist_ok=True)
            for name in os.listdir(folder):       # 以前开过、已经退出的，顺手清掉
                stem = name.split(".")[0]
                if stem.isdigit() and int(stem) != data["pid"] and not os.path.exists("/proc/" + stem):
                    os.remove(os.path.join(folder, name))
            path = os.path.join(folder, "%d.json" % data["pid"])
            tmp = path + ".tmp"
            with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, path)
            return path
        except OSError:
            continue
    return ""


def start():
    if not sys.platform.startswith("linux"):
        return
    last = {}

    def update():
        try:
            data = collect()
            if data != last.get("data") and write(data):
                last["data"] = data
        except Exception as e:                    # 绝不影响 ComfyUI 启动
            print("[WWY桥接] 没能写下目录信息：%s" % e)

    def later():                                  # 后加载的插件还会登记模型目录，过一会儿再看几次
        for seconds in (15, 45, 120):
            stop.wait(seconds)
            update()

    stop = threading.Event()
    update()
    threading.Thread(target=later, name="wwy-where", daemon=True).start()
