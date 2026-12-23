"""镜像识别和部署 / 实例参数的校验，都是纯函数，不联网。"""
import re
from urllib.parse import urlsplit

import cloud_config as cc
from cloud_gpu import GPUS, pick_gpus
from cloud_transport import CloudError

TRAINER = "388441ef-ed9a-44ce-9b08-6109e1b79885"
BASE = "02b564d3-9510-4f80-b56d-409900dab8da"


def image_id(raw):
    raw = str(raw or "").strip()
    if raw.startswith("https://"):
        u = urlsplit(raw)
        if u.hostname not in ("www.xiangongyun.com", "xiangongyun.com") or not u.path.startswith("/image/detail/"):
            raise CloudError("请粘贴仙宫云镜像详情链接或 ID")
        raw = u.path.rstrip("/").split("/")[-1]
    if not re.fullmatch(r"[a-zA-Z0-9_-]{5,100}", raw):
        raise CloudError("镜像 ID 无效")
    return raw


def image_kind(image):
    if image.get("id") == TRAINER:
        return "trainer"
    name = str(image.get("name") or "").lower()
    if "comfy" in name:
        return "comfy"
    if "训练器" in name or "trainer" in name:
        return "other_trainer"
    if "webui" in name or "forge" in name:
        return "webui"
    return ""


def deploy_spec(req, images):
    kind = req["kind"]
    if kind not in ("webui", "comfy", "trainer"):
        raise CloudError("应用类型无效")
    source = req.get("source", "community")
    if kind == "trainer":
        image, source = TRAINER, "community"
    elif kind == "webui" and source != "private":
        image, source = BASE, "public"
    else:
        image = image_id(req.get("image"))
        if source not in ("private", "community") or image in (TRAINER, BASE):
            raise CloudError("请选择对应的镜像类型")
        if source == "private":
            own = next((i for i in images if i["id"] == image), None)
            if own and image_kind(own) not in ("", kind):
                raise CloudError("镜像与所选应用不一致，请确认镜像类型")
            if not own or (kind == "webui" and not own.get("original_owner")):
                raise CloudError("WebUI 仅支持本人原创的私有镜像或全新部署")
    gpus = pick_gpus(req)
    if not gpus or any(g not in GPUS for g in gpus):
        raise CloudError("请选择显卡")
    return dict(gpu_model=gpus[0], gpu_count=1, data_center_id=1, image=image, image_type=source,
                name="WWY-" + kind, storage=False, system_disk_expand=False)


def options(req):
    root = (req.get("root") or "").strip().rstrip("/")
    if root and (not root.startswith("/") or ".." in root.split("/") or any(ord(c)<32 for c in root)):
        raise CloudError("请使用云端 Linux 绝对路径")
    port = int(req.get("port") or 0)
    if port and not 1 <= port <= 65535:        # 不少作者的镜像直接用 80
        raise CloudError("端口需为 1 到 65535")
    if req["kind"] not in cc.PORTS:
        raise CloudError("应用类型无效")
    paths = {}
    for group in ("models", "output"):
        value = (req.get(group) or "").strip().rstrip("/")
        if value:
            if not value.startswith("/") or ".." in value.split("/") or any(ord(c)<32 for c in value):
                raise CloudError("自定义目录必须为云端 Linux 绝对路径")
            paths[group] = value
    return dict(root=root, port=port, kind=req["kind"], paths=paths)
