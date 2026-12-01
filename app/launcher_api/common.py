# -*- coding: utf-8 -*-
"""
公共常量和小工具：路径、分支 / 仓库常量、扩展目录、大小格式化、预览图文件。
"""
import base64
import os
import shutil


APP_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # 项目根目录（本文件在 app/launcher_api/ 里）


MODEL_EXTS = (".safetensors", ".ckpt", ".pt", ".pth", ".bin", ".onnx", ".gguf")
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp")

HASH_CACHE_PATH = os.path.join(APP_DIR, "model_hash_cache.json")

BASE_CATEGORIES = [
    ("Checkpoint 大模型", "models/Stable-diffusion", False),
    ("LoRA", "models/Lora", True),
    ("VAE", "models/VAE", False),
    ("Embedding 嵌入", "embeddings", False),
    ("ControlNet", "models/ControlNet", False),
    ("放大模型 (ESRGAN)", "models/ESRGAN", False),
    ("Hypernetwork", "models/hypernetwork", False),
]

_SKIP_AUTO_DIRS = {
    "stable-diffusion", "lora", "vae", "controlnet", "esrgan", "hypernetwork",
    "karlo", "deepbooru", "vae-approx", "configs",
}

# 部署流程自己会产生的内容——目录里只有这些说明是上次部署的残留，可以续跑
RESUMABLE_ENTRIES = {".git", "python", "git", "venv", "tmp"}

CLASSIC_REPO = "https://github.com/lllyasviel/stable-diffusion-webui-forge.git"
NEO_REPO = "https://github.com/Haoming02/sd-webui-forge-classic.git"
NEO_BRANCH = "neo"
_NEO_KEYS = ("neo", "neo2")
# Forge Neo · H3：Neo 加 MiniMax-H3 视频生成的分支。参数体系、目录结构和 Neo 完全一样，
# 所以实例里仍记 webui_branch = "neo2"（高级选项 / 参数生成 / 模型目录全部复用），
# 只额外记 webui_variant = "h3"，用来选仓库和显示名
H3_REPO = "https://github.com/wangjue520/sd-webui-forge-neo-h3.git"
H3_BRANCH = "minimax-h3"
H3_DEPLOY_KEY = "neo2h3"


def _split_deploy_key(key):
    """部署页下拉框的 key → (webui_branch, variant)"""
    if key == H3_DEPLOY_KEY:
        return "neo2", "h3"
    return key, None

# 自动部署反复失败时的最后退路：完整 Forge Neo 整合包（百度网盘）。
# 用户手动下载解压后，在「环境部署」页选择解压目录再点「开始部署」，
# 会检测到已有安装、跳过源码下载，只补齐环境。
PAN_FALLBACK_TEXT = (
    "备用方案：如果自动部署反复失败，可以手动下载完整的 Forge Neo 整合包——\n\n"
    "百度网盘: https://pan.baidu.com/s/1SV-YxTe-5DhA4PPjDk-neQ?pwd=26u8\n"
    "提取码: 26u8\n\n"
    "下载解压后，在「环境部署」页的「安装目录」里选择解压出来的文件夹，"
    "再点一次「开始部署」即可（检测到已有安装会自动跳过源码下载，只补齐环境）。"
)

DEPLOY_BRANCH_OPTIONS = [
    ("Neo 版（Haoming02 社区维护分支，推荐）", "neo2"),
    ("Neo · H3 视频版（Neo + MiniMax-H3 视频生成，新分支）", H3_DEPLOY_KEY),
    ("常规版 / Classic（lllyasviel 官方仓库）", "classic"),
    ("ComfyUI（官方仓库）", "comfyui"),
]

SETTINGS_BRANCH_OPTIONS = [
    ("Neo 版（新版参数：--normalvram / --force-fpXX，推荐）", "neo2"),
    ("Neo 版（旧版参数：--always-xxx-vram / --all-in-fpXX）", "neo"),
    ("常规版 / Classic", "classic"),
    ("ComfyUI", "comfyui"),
]

# 常用扩展目录：每一项 (显示名, 简介, url_by_branch, folder_by_branch[, 附加信息])
# url/folder 可以是字符串（两分支通用）或 {"classic":..,"neo":..} 字典；
# 某个分支给 None 表示该分支不可用（列表里会直接隐藏）。
# 附加信息：{"author": True} = 作者自制（列表里打标）
EXTENSION_CATALOG = [
    (
        "简体中文汉化 (zh_CN，补充翻译版)",
        "把网页界面翻译成中文。基于 dtlnor 汉化（Anne 分支）补充完善：新增 1080 条词条，"
        "补全主界面、设置页和 ADetailer 等扩展选项，共 6672 条。"
        "装好后还需要去 Settings → User interface → "
        "Localization 选择 zh_CN，点 Apply settings 再 Reload UI 才会生效"
        "（这一步是网页内设置，装完插件后系统不能替你点，需要手动选一次）；仍有少量英文时按 Ctrl+F5 强制刷新。"
        "以前装过原版的会显示「换成推荐版本」，点一下就能升级。",
        "https://github.com/wangjue520/stable-diffusion-webui-localization-zh_CN.git",
        "stable-diffusion-webui-localization-zh_CN",
    ),
    (
        "ADetailer",
        "自动检测并修复脸部/手部等细节，出图质量提升明显，是目前最常用的扩展之一。"
        "Neo 分支用的是社区专门维护的 ADetailer-Neo 分支（原版在 Neo 下会报 "
        "'Namespace' object has no attribute 'use_cpu' 报错，装这个版本能避开）。",
        {
            "classic": "https://github.com/Bing-su/adetailer.git",
            "neo": "https://github.com/Haoming02/ADetailer-Neo.git",
        },
        {"classic": "adetailer", "neo": "ADetailer-Neo"},
    ),
    (
        "WD14 Tagger（图片反推标签）",
        "上传图片自动反推出 Danbooru 风格的标签，训练 LoRA 打标签、以图找提示词很常用。"
        "模型不需要额外下载——装好扩展后首次使用时它会自己从 HuggingFace 自动下载。"
        "Neo 分支用的是修掉了 Deepbooru 依赖问题的分支（原版在 Neo 下会报 "
        "ModuleNotFoundError: No module named 'modules.deepbooru'）。",
        {
            "classic": "https://github.com/picobyte/stable-diffusion-webui-wd14-tagger.git",
            "neo": "https://github.com/hirorohi03/stable-diffusion-webui-wd14-tagger.git",
        },
        "stable-diffusion-webui-wd14-tagger",
    ),
    (
        "Tag Autocomplete",
        "输入提示词时自动补全 Danbooru/E621 标签、LoRA/嵌入名称和通配符，"
        "还能自动填入 LoRA 触发词，打标签效率提升很大。"
        "Neo 分支用的是 TagComplete Neo 分支（Neo 移除了 sd_hijack 导致原版完全失效，"
        "这个分支专为 Neo 维护，还针对 Gradio 4 做了优化）。",
        {
            "classic": "https://github.com/DominikDoom/a1111-sd-webui-tagcomplete.git",
            "neo": "https://github.com/eduardoabreu81/sd-webui-tagcomplete-neo.git",
        },
        {"classic": "a1111-sd-webui-tagcomplete", "neo": "sd-webui-tagcomplete-neo"},
    ),
    (
        "中文标签补全（zh Tag Autocomplete）",
        "在提示词框直接打中文，弹出对应的 Danbooru 英文标签（收录 12.5 万个常用标签，带中文名和同义词）；"
        "点「中→英」或按 Alt+T 把整段中文提示词一键转成标签，权重和 LoRA 写法保持不变；"
        "字典里没有的说法和整句描述用谷歌 / DeepSeek 翻译（可在扩展设置里选，适合 Anima 这类懂自然语言的模型）；"
        "提示词框下方实时显示每个标签的中文意思。拼音输入法也适配好了。"
        "可以和上面的 Tag Autocomplete 一起装：英文输入交给它，中文输入由本插件负责，两个弹窗不会抢按键。"
        "不需要额外的 Python 依赖，Classic / Neo 都能用。",
        "https://github.com/wangjue520/sd-webui-zh-tag-autocomplete.git",
        "sd-webui-zh-tag-autocomplete",
        {"author": True},
    ),
    (
        "Anima 相机控制（3D 可视化相机角度）",
        "在页面里直接拖拽 3D 场景控制相机：拖粉色点调方位（前/后/左/右）、青色点调高度（俯/平/仰视）、"
        "黄色点或滚轮调距离（特写~远景 6 档），自动生成带权重的结构化相机提示词附加到正面提示词，"
        "Anima / Illustrious 这类懂 Danbooru 相机标签的模型效果最佳。"
        "移植自 ComfyUI 插件 Comfyui-Anima_camera_angle，标签文案和各轴权重都可在面板里自定义。"
        "提示：默认权重较大，出图出现噪点/伪影时在「标签 → 参数控制」里把 XY 乘数降到 1~3。"
        "不需要额外的 Python 依赖，Classic / Neo 都能用（Classic 已实测）。",
        "https://github.com/wangjue520/sd-webui-anima-camera-angle.git",
        "sd-webui-anima-camera-angle",
        {"author": True},
    ),
    (
        "MOSS-Image（OpenMOSS 文生图模型）",
        "在 Forge Neo 里使用 OpenMOSS 的 MOSS-Image（Base / SFT，擅长中英文文字渲染、Layout 排版）。"
        "装好重启后顶部 UI Preset 选 moss、Checkpoint 选 MOSS 模型即可出图，和普通模型用法一样；"
        "支持 LoRA、Hires. fix、img2img / 局部重绘、Layout JSON、GGUF / INT8 压缩版。"
        "模型在 WebUI 里的「MOSS-Image → 模型下载」一键下载，会按显存推荐组合"
        "（24G 用官方完整版，12G 左右用压缩版，更小的显存用「逐层搬运」）。"
        "首次启动会自动给 Forge Neo 本体打一个小补丁（新增 moss 预设），不需要手动操作。仅支持 Neo。",
        {"classic": None, "neo": "https://github.com/wangjue520/sd-forge-moss-image.git"},
        "sd-forge-moss-image",
        {"author": True},
    ),
    (
        "Model Keyword（触发词库）",
        "自动补全模型/LoRA 触发词的关键词库，Tag Autocomplete 会读取它的 "
        "lora-keyword.txt 来补全 LoRA 触发词。装完后可以在扩展设置里禁用它本身，"
        "只留词库给 Tag Autocomplete 用。",
        "https://github.com/mix1009/model-keyword.git",
        "model-keyword",
    ),
    (
        "Prompt All-in-One",
        "提示词输入框全家桶：标签翻译、一键翻译中文提示词、权重快捷调整、"
        "收藏常用词、历史记录等，中文用户几乎必装。"
        "Neo 分支用的是 Prompt All-in-One NEO 分支（原版在 Neo 下界面不显示）。",
        {
            "classic": "https://github.com/Physton/sd-webui-prompt-all-in-one.git",
            "neo": "https://github.com/eduardoabreu81/sd-webui-prompt-all-in-one-neo.git",
        },
        {"classic": "sd-webui-prompt-all-in-one", "neo": "sd-webui-prompt-all-in-one-neo"},
    ),
    (
        "Dynamic Prompts",
        "支持通配符/随机组合/权重语法批量生成提示词，做批量出图很依赖它。"
        "Neo 分支用的是适配过 Neo 的分支版本。",
        {
            "classic": "https://github.com/adieyal/sd-dynamic-prompts.git",
            "neo": "https://github.com/abzaloff/sd-dynamic-prompts.git",
        },
        "sd-dynamic-prompts",
    ),
    (
        "Config-Presets（参数预设一键切换）",
        "在 txt2img / img2img 页面加一个「配置预设」下拉框，一键切换整套出图参数："
        "分辨率、步数、CFG、采样器、Hires. fix、批量数等，比如「快速草图 ↔ 高质量出图」「手机壁纸尺寸」。"
        "点 🖌️ 可以把当前页面上的参数存成自己的预设，其他插件的参数（XYZ 图表、ControlNet 等）也能加进去。"
        "预设保存在插件目录的 config-txt2img.json / config-img2img.json 里。"
        "不需要额外的 Python 依赖，Classic / Neo 都能用。",
        "https://github.com/Zyin055/Config-Presets.git",
        "Config-Presets",
    ),
    (
        "TIPO（提示词自动生成）",
        "输入少量标签或一句描述，自动生成完整的 Danbooru 风格提示词。"
        "模型专为图像生成训练，体积小、NSFW 也能用，抽卡式出图很合适。"
        "首次使用会自动下载模型。",
        "https://github.com/KohakuBlueleaf/z-tipo-extension.git",
        "z-tipo-extension",
    ),
    (
        "Civitai Helper",
        "扫描本地模型，从 Civitai 拉取预览图和触发词等元数据，"
        "让 LoRA 卡片显示缩略图、配合 Tag Autocomplete / Prompt All-in-One 自动填触发词。"
        "Neo 分支用的是跟进 Civitai API 变更的 RED UPDATE 分支。",
        {
            "classic": "https://github.com/zixaphir/Stable-Diffusion-Webui-Civitai-Helper.git",
            "neo": "https://github.com/Replactionap/Stable-Diffusion-Webui-Civitai-Helper-RED-UPDATE.git",
        },
        {"classic": "Stable-Diffusion-Webui-Civitai-Helper",
         "neo": "Stable-Diffusion-Webui-Civitai-Helper-RED-UPDATE"},
    ),
    (
        "Infinite Image Browsing（图片浏览）",
        "独立的图片浏览页，毫秒级按生成参数检索/筛选历史出图，"
        "比自带的 PNG Info 一张张翻快得多，图多了以后离不开。"
        "Neo 分支用的是适配 Neo 的分支版本。",
        {
            "classic": "https://github.com/zanllp/sd-webui-infinite-image-browsing.git",
            "neo": "https://github.com/Dusky-dev/sd-forge_neo-infinite-image-browsing-xl.git",
        },
        {"classic": "sd-webui-infinite-image-browsing",
         "neo": "sd-forge_neo-infinite-image-browsing-xl"},
    ),
    (
        "PNG Info 美化",
        "给图片信息/生成参数显示上色排版，一眼看清提示词、参数和 LoRA，"
        "还支持显示 Dynamic Prompts 的原始通配符模板。",
        "https://github.com/bluelovers/sd-webui-pnginfo-beautify.git",
        "sd-webui-pnginfo-beautify",
    ),
    (
        "宽高比/分辨率快捷按钮",
        "在尺寸设置旁加一排常用宽高比和分辨率按钮，点一下直接填好，"
        "不用每次手输数字。按钮值可以编辑扩展目录下的 txt 文件自定义。",
        "https://github.com/altoiddealer/--sd-webui-ar-plusplus.git",
        "--sd-webui-ar-plusplus",
    ),
    (
        "Ultimate SD Upscale",
        "分块超分放大，大图放大质量和速度比默认放大好不少。",
        "https://github.com/Coyote-A/ultimate-upscale-for-automatic1111.git",
        "ultimate-upscale-for-automatic1111",
    ),
    (
        "Attention Couple（区域提示词）",
        "把画面分成多个区域分别写提示词，适合多角色构图。"
        "由 Neo 作者本人维护，Classic 和 Neo 都能用，"
        "Neo 上用它代替已失效的 Regional Prompter。",
        "https://github.com/Haoming02/sd-forge-couple.git",
        "sd-forge-couple",
    ),
    (
        "Regional Prompter",
        "把画面分区域分别用不同提示词控制，适合多角色构图。"
        "注意：Neo 移除了 sd_hijack 导致它在 Neo 上无法加载，"
        "Neo 用户请改用上面的 Attention Couple。",
        {
            "classic": "https://github.com/hako-mikan/sd-webui-regional-prompter.git",
            "neo": None,
        },
        {"classic": "sd-webui-regional-prompter", "neo": None},
    ),
    (
        "NegPiP（正向框写负向词）",
        "在正向提示词框里直接写负向效果的词，比负向框的常规写法力度更强，"
        "而且 CFG=1（比如用 Turbo LoRA）时负向框会失效、它依然有效。",
        "https://github.com/Haoming02/sd-forge-negpip.git",
        "sd-forge-negpip",
    ),
    (
        "Openpose Editor",
        "网页内直接编辑人体骨架姿势，配合 ControlNet 的 openpose 模型用。",
        "https://github.com/huchenlei/sd-webui-openpose-editor.git",
        "sd-webui-openpose-editor",
    ),
]


# ============================================================
# 小工具
# ============================================================

def _fmt_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.2f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024
    return f"{n:.2f} GB"


def _resolve_by_branch(value, branch):
    """扩展目录用的分支解析：neo2 在插件兼容性上归一到 neo"""
    if isinstance(value, dict):
        if branch == "neo2":
            branch = "neo"
        return value.get(branch, value.get("classic"))
    return value


def _expand_to_image_files(paths):
    """把混合的文件/文件夹路径展开成只包含图片文件的列表（文件夹不递归）"""
    resolved = []
    for p in paths:
        if os.path.isdir(p):
            try:
                for name in sorted(os.listdir(p)):
                    if os.path.splitext(name)[1].lower() in IMAGE_EXTS:
                        resolved.append(os.path.join(p, name))
            except OSError:
                pass
        elif os.path.splitext(p)[1].lower() in IMAGE_EXTS:
            resolved.append(p)
    return resolved


# ============================================================
# 预览图
# ============================================================
#
# 这里不再用 data URL 内联预览，原因是踩实了一个机制问题：
#
# pywebview 的 js_api 返回值是靠 evaluate_js 回传的 —— 也就是把返回的 JSON
# **拼进一段 JS 源码**交给引擎执行。所以一张 3MB 的图 base64 成 4MB 字符串
# 之后，每次打开图片都等于让 JS 引擎去 parse 4MB 的源代码；这些巨型字符串
# 还会留在 JS 堆里给 GC 加压，表现就是滚动和输入一起变迟钝，而且第二张、
# 第三张越来越慢（前面的还没被回收）。把预览拆成单独一次调用并不能绕开
# 这条路，因为返回值走的是同一个 evaluate_js。
#
# 换成：把当前图片在 web/_preview/ 下做一个硬链接（同盘瞬间完成，不复制
# 数据；跨盘才退回复制），前端用相对路径 <img src="_preview/xxx.png"> 引用。
# index.html 本身就是从 web/ 目录以 file:// 加载的，同目录相对路径是浏览器
# 最基本的能力，图片数据由渲染进程直接读盘，一个字节都不经过 Python↔JS 桥。
#
# 这样做还顺带解决了大图问题：不管多大都能预览，因为根本不存在"过桥"的成本。

PREVIEW_DIR = os.path.join(APP_DIR, "web", "_preview")
_preview_last_mode = ["未知"]
_PREVIEW_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif",
                 ".mp4", ".m4v", ".mov", ".webm", ".mkv")   # 视频同样走硬链接，<video> 直接读盘


def _preview_reset_dir():
    """启动时清空预览目录（上次运行残留的临时文件没必要留着）"""
    try:
        if os.path.isdir(PREVIEW_DIR):
            for n in os.listdir(PREVIEW_DIR):
                try:
                    os.remove(os.path.join(PREVIEW_DIR, n))
                except OSError:
                    pass
        else:
            os.makedirs(PREVIEW_DIR, exist_ok=True)
    except OSError:
        pass


def _preview_link(path, seq):
    """
    在 web/_preview/ 下给 path 建一个可被网页直接引用的副本，返回相对 URL。

    文件名带序号是必须的：同名文件浏览器会吃缓存，换了图还显示上一张。
    优先用硬链接 —— 同一磁盘分区内是瞬间完成且不占额外空间的元数据操作，
    10MB 的图也一样快。跨盘或文件系统不支持时才退回复制。
    """
    ext = os.path.splitext(path)[1].lower()
    if ext not in _PREVIEW_EXTS:
        return None
    try:
        os.makedirs(PREVIEW_DIR, exist_ok=True)
    except OSError:
        return None

    name = f"p{seq}{ext}"
    dest = os.path.join(PREVIEW_DIR, name)
    try:
        if os.path.exists(dest):
            os.remove(dest)
    except OSError:
        pass

    try:
        os.link(path, dest)
        _preview_last_mode[0] = "硬链接"
    except (OSError, AttributeError, NotImplementedError):
        # 跨盘/文件系统不支持：只能整份复制。图片和启动器不在同一个盘时
        # 就是这条路，大图会明显比硬链接慢
        try:
            shutil.copyfile(path, dest)
            _preview_last_mode[0] = "跨盘复制"
        except OSError:
            return None
    return "_preview/" + name


def _preview_cleanup(keep_seq):
    """
    只留当前这一个。留多了没意义：浏览器已经加载完的图跟磁盘上的文件
    没关系了，而堆着一串临时文件只会白占空间。
    """
    try:
        for n in os.listdir(PREVIEW_DIR):
            if not n.startswith(f"p{keep_seq}."):
                try:
                    os.remove(os.path.join(PREVIEW_DIR, n))
                except OSError:
                    pass
    except OSError:
        pass


def _image_data_url(path, max_bytes=8 * 1024 * 1024):
    """
    data URL 版预览，现在只在硬链接那条路走不通时兜底
    （比如启动器装在只读目录里，web/_preview 建不出来）。
    """
    try:
        if os.path.getsize(path) > max_bytes:
            return None
        mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                ".webp": "image/webp", ".bmp": "image/bmp",
                ".gif": "image/gif"}.get(os.path.splitext(path)[1].lower())
        if not mime:
            return None
        with open(path, "rb") as f:
            b64 = base64.b64encode(f.read()).decode("ascii")
        return f"data:{mime};base64,{b64}"
    except OSError:
        return None


def _safe_size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0
