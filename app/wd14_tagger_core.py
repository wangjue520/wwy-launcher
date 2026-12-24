# -*- coding: utf-8 -*-
"""
WD14 反推标签核心逻辑，直接用 onnxruntime 跑 SmilingWolf 系列模型，
不依赖任何 webui 扩展，跟 Forge 是 Classic 还是 Neo 完全无关——
这就是它能绕开"Neo 装不了 WD14 插件"这个问题的原因。

模型来源：SmilingWolf 在 HuggingFace 上发布的 wd-*-tagger-v3 系列，
每个仓库都包含 model.onnx + selected_tags.csv 两个文件，直接匿名
HTTP 下载即可，不需要装 huggingface_hub 这个额外的库。

selected_tags.csv 的列结构（这是这一系列模型通用、社区广泛验证过的格式）：
    tag_id, name, category, count
category 含义：9 = 评分(rating), 0 = 常规标签(general), 4 = 角色(character)
"""
import csv
import io
import os

# numpy / PIL 故意不放在顶层 import——这个模块的 is_model_cached /
# download_model / model_cache_dir 这几个函数在启动器主进程里也会被调用，
# 只需要 requests 就够了。numpy/PIL/onnxruntime 只有真正做图像预处理和推理
# 时才需要，全部挪到用到的地方再 import，这样主进程 import 这个模块本身
# 不会连带装/加载 numpy 等依赖，跟隔离 venv 的边界更干净。

HF_BASE = "https://huggingface.co"

# 提供两个规格不同的模型可选：一个偏快偏小，一个偏准偏大
MODEL_CATALOG = {
    "wd-vit-tagger-v3": {
        "label": "wd-vit-tagger-v3（默认，速度快，~380MB）",
        "repo": "SmilingWolf/wd-vit-tagger-v3",
    },
    "wd-eva02-large-tagger-v3": {
        "label": "wd-eva02-large-tagger-v3（精度更高，体积更大，速度更慢）",
        "repo": "SmilingWolf/wd-eva02-large-tagger-v3",
    },
    # PixAI 官方仓库要登录同意协议才能下，这里用 deepghs 转好的 ONNX 版（Apache-2.0，匿名可下），
    # 文件名同样是 model.onnx + selected_tags.csv，下载/导入流程完全复用。
    # 跟 WD 系列的区别（预处理、输出、没有评分类、多一列 ips 作品名）在 WD14Tagger 里按模型自动识别。
    "pixai-tagger-v0.9": {
        "label": "pixai-tagger-v0.9（PixAI，角色更全更新、附带作品名，~1.3GB，速度较慢）",
        "repo": "deepghs/pixai-tagger-v0.9-onnx",
    },
}

# 这几个标签本身就带下划线含义（颜文字等），替换下划线为空格时要跳过，
# 是社区里 WD14 类工具通用的一份小豁免表
_KAOMOJI_TAGS = {
    "0_0", "(o)_(o)", "+_+", "+_-", "._.", "<o>_<o>", "<|>_<|>",
    "=_=", ">_<", "3_3", "6_9", ">_o", "@_@", "^_^", "o_o", "u_u",
    "x_x", "|_|", "||_||",
}


class WD14TaggerError(Exception):
    pass


def model_cache_dir(base_dir, model_key):
    return os.path.join(base_dir, "wd_tagger_models", model_key)


def is_model_cached(base_dir, model_key):
    d = model_cache_dir(base_dir, model_key)
    return os.path.exists(os.path.join(d, "model.onnx")) and os.path.exists(os.path.join(d, "selected_tags.csv"))


# ============================================================
# 模型下载
# ============================================================

def _hf_first(cfg, log_cb=None):
    """国外网络官方源排前面；探测不出来时按国内算（国内用户占绝大多数）。只影响顺序，所有线路都会试。"""
    if cfg is not None:
        try:
            import mirror_manager as mm
            return not mm.resolve_mode(cfg, log_cb)
        except Exception:
            pass
    return False


def _official_files(repo, cfg, log_cb=None):
    """这个仓库里文件的官方大小和 sha256：{路径: (大小, sha256)}。查不到就用记下来的（MS_SAME_FILES），再没有就空着。"""
    import fast_download as fdl
    import vlm_caption_core as vc
    try:
        return {p: (s, h) for p, s, h in vc.list_repo_files(repo, vc.source_order(cfg), log_cb)}
    except vc.CaptionError:
        return dict(fdl.MS_SAME_FILES.get(repo, ("", {}))[1])


def download_model(base_dir, model_key, progress_cb=None, log_cb=None, cancel_flag=None, cfg=None):
    """
    下载引擎和训练器、常用模型共用（fast_download）：HF 镜像 / 魔搭 / HF 官方 × 直连 / 梯子一起测速用最快的，
    多连接分段，断了 / 取消了接着下，下完核对 sha256。
    """
    import fast_download as fdl
    if model_key not in MODEL_CATALOG:
        raise WD14TaggerError(f"未知的模型: {model_key}")
    repo = MODEL_CATALOG[model_key]["repo"]
    target_dir = model_cache_dir(base_dir, model_key)
    os.makedirs(target_dir, exist_ok=True)
    need = [n for n in ("selected_tags.csv", "model.onnx") if not os.path.exists(os.path.join(target_dir, n))]
    if not need:
        return target_dir
    official = _official_files(repo, cfg, log_cb)
    hf_first = _hf_first(cfg, log_cb)
    items = []
    for name in need:
        size, sha = official.get(name) or (0, "")
        items.append((fdl.with_routes(fdl.model_sources(repo, name, sha, size, hf_first)),
                      os.path.join(target_dir, name), size, sha))
    try:
        fdl.download_many(items, progress_cb=(lambda d, t, n: progress_cb(n, d, t)) if progress_cb else None,
                          cancel_flag=cancel_flag, log_cb=log_cb)
    except fdl.Cancelled as e:
        if log_cb:
            log_cb(str(e))
        raise WD14TaggerError("已取消")        # 界面认这几个字：是自己取消的，不弹失败窗口
    except (fdl.DownloadError, OSError) as e:
        left = next((n for n in need if not os.path.exists(os.path.join(target_dir, n))), "model.onnx")
        raise WD14TaggerError(_download_help_text(model_key, repo, left, [str(e)]))
    return target_dir


def _download_help_text(model_key, repo, filename, failures):
    """下载彻底失败时给一段能照着做的中文说明，而不是甩个英文异常。"""
    tail = "\n".join("  · " + f for f in failures[-6:])
    return (
        f"模型文件 {filename} 下载失败，所有下载源都试过了。\n\n"
        f"失败记录：\n{tail}\n\n"
        "可以这样解决：\n"
        "1) 如果你在用代理/加速器，先确认它对 huggingface.co 生效，然后重试；\n"
        "2) 到「高级选项」页把网络模式改成「总是使用国内镜像」再重试；\n"
        "3) 实在下不动就手动下载 —— 用浏览器打开下面任一地址，\n"
        f"   把 model.onnx 和 selected_tags.csv 两个文件下到同一个文件夹里，\n"
        f"   再回到本页点「手动导入模型」选中那个文件夹即可：\n"
        f"   https://hf-mirror.com/{repo}/tree/main\n"
        f"   https://huggingface.co/{repo}/tree/main\n"
        f"   （国内一般第一个能开，用迅雷之类的下载工具拖 model.onnx 会快很多）"
    )


def model_repo_urls(model_key):
    """给界面上「手动下载」按钮用的仓库页面地址。"""
    repo = MODEL_CATALOG.get(model_key, {}).get("repo", "")
    if not repo:
        return []
    return [f"https://hf-mirror.com/{repo}/tree/main",
            f"https://huggingface.co/{repo}/tree/main"]


def import_model_files(base_dir, model_key, src_dir):
    """
    把用户自己下好的模型文件导入缓存目录。

    只认 model.onnx + selected_tags.csv 这两个名字，但允许它们躺在
    src_dir 的任意一层子目录里 —— 浏览器下载下来经常带一层同名文件夹，
    让用户自己去翻是没必要的麻烦。
    """
    import shutil

    if model_key not in MODEL_CATALOG:
        raise WD14TaggerError(f"未知的模型: {model_key}")

    wanted = {"model.onnx": None, "selected_tags.csv": None}
    if isinstance(src_dir, (list, tuple)):
        # 直接选的两个文件：按扩展名认（下载工具 / 浏览器可能给文件改了名，比如 model (1).onnx）
        files = [p for p in src_dir if p and os.path.isfile(p)]
        for want, ext in (("model.onnx", ".onnx"), ("selected_tags.csv", ".csv")):
            cands = [p for p in files if p.lower().endswith(ext)]
            exact = [p for p in cands if os.path.basename(p).lower() == want]
            if exact or len(cands) == 1:
                wanted[want] = (exact or cands)[0]
            elif len(cands) > 1:
                raise WD14TaggerError(f"选了多个 {ext} 文件，不知道用哪个，请只选一个 {want}。")
    else:
        if not src_dir or not os.path.isdir(src_dir):
            raise WD14TaggerError("选择的文件夹不存在")
        for dirpath, _dirs, files in os.walk(src_dir):
            for fn in files:
                low = fn.lower()
                if low in wanted and wanted[low] is None:
                    wanted[low] = os.path.join(dirpath, fn)
            if all(wanted.values()):
                break

    missing = [k for k, v in wanted.items() if v is None]
    if missing:
        raise WD14TaggerError(
            "缺少：" + "、".join(missing) +
            "\n\n需要同时选中 model.onnx 和 selected_tags.csv 两个文件（在文件选择窗口里按住 Ctrl 多选），"
            "并确认它们都已经下载完成。")

    # 体积明显不对的话多半是下了个 HTML 错误页或者没下完
    if os.path.getsize(wanted["model.onnx"]) < 1024 * 1024:
        raise WD14TaggerError("model.onnx 体积异常偏小，多半没下完或下到了错误页面，请重新下载。")

    target_dir = model_cache_dir(base_dir, model_key)
    os.makedirs(target_dir, exist_ok=True)
    for name, src in wanted.items():
        dst = os.path.join(target_dir, name)
        if os.path.abspath(src) != os.path.abspath(dst):
            shutil.copy2(src, dst)
    return target_dir


def load_labels(model_dir):
    csv_path = os.path.join(model_dir, "selected_tags.csv")
    tag_names = []
    rating_indexes, general_indexes, character_indexes = [], [], []
    with open(csv_path, "r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        for i, row in enumerate(reader):
            tag_names.append(row["name"])
            category = int(row["category"])
            if category == 9:
                rating_indexes.append(i)
            elif category == 4:
                character_indexes.append(i)
            else:
                general_indexes.append(i)
    return tag_names, rating_indexes, general_indexes, character_indexes


def load_ips(model_dir):
    """
    PixAI 的 selected_tags.csv 多一列 ips：角色所属作品，JSON 数组，比如
    hu_tao_(genshin_impact) -> ["genshin_impact"]。返回 {行号: [作品,...]}，
    WD 系列没有这一列，返回空字典。
    """
    import json
    csv_path = os.path.join(model_dir, "selected_tags.csv")
    ips = {}
    with open(csv_path, "r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        if "ips" not in (reader.fieldnames or []):
            return ips
        for i, row in enumerate(reader):
            raw = (row.get("ips") or "").strip()
            if raw and raw != "[]":
                try:
                    ips[i] = [x for x in json.loads(raw) if x]
                except ValueError:
                    pass
    return ips


def prepare_image_pixai(pil_image, target_size):
    """
    PixAI 的预处理（照 deepghs 那份 ONNX 附带的 preprocess.json）：
    贴白底转 RGB -> 直接拉伸到正方形（双线性，不补边）-> 0~1 -> (x-0.5)/0.5 -> NCHW。
    跟 WD 系列的 BGR / 0~255 / 补白边 / NHWC 正好全反，混用会全是乱标签。
    """
    import numpy as np
    from PIL import Image

    image = pil_image.convert("RGBA")
    canvas = Image.new("RGBA", image.size, (255, 255, 255))
    canvas.paste(image, mask=image)
    image = canvas.convert("RGB").resize((target_size, target_size), Image.BILINEAR)

    arr = np.asarray(image).astype(np.float32) / 255.0
    arr = (arr - 0.5) / 0.5
    arr = arr.transpose(2, 0, 1)  # HWC -> CHW
    return np.expand_dims(arr, 0)


def prepare_image(pil_image, target_size):
    """
    标准 WD14 系列预处理：转 RGB 贴白底 -> BGR -> 填充成正方形(白边) -> 缩放 -> float32
    """
    import numpy as np
    from PIL import Image

    image = pil_image.convert("RGBA")
    canvas = Image.new("RGBA", image.size, (255, 255, 255))
    canvas.paste(image, mask=image)
    image = canvas.convert("RGB")

    arr = np.asarray(image)
    arr = arr[:, :, ::-1]  # RGB -> BGR

    h, w = arr.shape[:2]
    size = max(h, w)
    pad_y, pad_x = size - h, size - w
    top, left = pad_y // 2, pad_x // 2
    arr = np.pad(
        arr,
        ((top, pad_y - top), (left, pad_x - left), (0, 0)),
        mode="constant",
        constant_values=255,
    )

    resized = Image.fromarray(arr).resize((target_size, target_size), Image.BICUBIC)
    arr = np.asarray(resized).astype(np.float32)
    return np.expand_dims(arr, 0)


class WD14Tagger:
    """加载一次模型后可反复调用 tag_image()，避免每张图都重新加载 onnx 模型"""

    def __init__(self, model_dir):
        import onnxruntime as ort
        self.session = ort.InferenceSession(model_dir_onnx_path(model_dir), providers=["CPUExecutionProvider"])
        self.input_name = self.session.get_inputs()[0].name
        outputs = [o.name for o in self.session.get_outputs()]
        # PixAI 的 ONNX 有 embedding / logits / prediction 三个输出，要的是 sigmoid 过的 prediction；
        # WD 系列只有一个输出
        self.output_name = "prediction" if "prediction" in outputs else outputs[0]
        shape = self.session.get_inputs()[0].shape
        self.tag_names, self.rating_idx, self.general_idx, self.character_idx = load_labels(model_dir)
        self.ips = load_ips(model_dir)
        # 输入布局：WD 系列是 [N, H, W, 3]，PixAI 是 [N, 3, H, W]；形状全是动态的认不出来时，
        # 带 ips 列的就是 PixAI
        if len(shape) == 4 and shape[1] == 3:
            self.nchw = True
        elif len(shape) == 4 and shape[3] == 3:
            self.nchw = False
        else:
            self.nchw = bool(self.ips)
        # 取空间维度；找不到就退回常见默认值 448
        spatial = shape[2] if self.nchw else (shape[1] if len(shape) == 4 else None)
        self.target_size = spatial if isinstance(spatial, int) and spatial > 1 else 448

    def tag_image(self, pil_image, general_thresh=0.35, character_thresh=0.85, include_rating=False):
        if self.nchw:
            batch = prepare_image_pixai(pil_image, self.target_size)
        else:
            batch = prepare_image(pil_image, self.target_size)
        probs = self.session.run([self.output_name], {self.input_name: batch})[0][0]

        result = {}
        if include_rating and self.rating_idx:
            best_i = max(self.rating_idx, key=lambda i: probs[i])
            result["rating"] = (self.tag_names[best_i], float(probs[best_i]))

        general = [(self.tag_names[i], float(probs[i])) for i in self.general_idx if probs[i] > general_thresh]
        general.sort(key=lambda x: x[1], reverse=True)

        character = [(self.tag_names[i], float(probs[i])) for i in self.character_idx if probs[i] > character_thresh]
        character.sort(key=lambda x: x[1], reverse=True)

        def _clean(name):
            return name if name in _KAOMOJI_TAGS else name.replace("_", " ")

        # PixAI 会给出角色所属作品，按 danbooru 习惯「角色, 作品, 常规」排；同一作品只出一次
        name_to_idx = {self.tag_names[i]: i for i in self.character_idx} if self.ips else {}
        copyright_tags = []
        for n, _ in character:
            for ip in self.ips.get(name_to_idx.get(n), []):
                if ip not in copyright_tags:
                    copyright_tags.append(ip)

        ordered_tags = ([_clean(n) for n, _ in character] + [_clean(n) for n in copyright_tags]
                        + [_clean(n) for n, _ in general])
        result["tags"] = ordered_tags
        result["copyright"] = copyright_tags
        result["tag_string"] = ", ".join(ordered_tags)
        result["general"] = general
        result["character"] = character
        return result


def model_dir_onnx_path(model_dir):
    return os.path.join(model_dir, "model.onnx")
