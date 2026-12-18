"""ADetailer 检测模型：云端直接从魔搭公开仓库下，不经过本机。保存私有镜像后就一直带着。"""
from contextlib import suppress
import threading

import cloud_transport as ct

_MS = "https://modelscope.cn/models/{}/resolve/master/{}"
_B = "Bingsu/adetailer"
# 内容以 SHA-256 为准（和 ADetailer 官方下载的文件逐个核对过），仓库换了内容就不会装上
FILES = [(name, size, sha, _MS.format(repo, path or name)) for name, size, sha, repo, path in (
    ("face_yolov8n.pt", 6230011, "70b640f8f60b1cf0dcc72f30caf3da9495eb2fb6509da48c53374ad6806e6a9c", _B, ""),
    ("face_yolov8s.pt", 22507707, "c7237eff25787377de196961140ceaed324d859ee8de5a775d93d33a0e3fab78", _B, ""),
    ("hand_yolov8n.pt", 6237883, "3991202eb69e9ddcb3b9ba80cdeb41e734ffaf844403d6c9f47d515cd88c6f29", _B, ""),
    ("hand_yolov8s.pt", 22507643, "70b540063fbc385736d8258970744a4afbc4cbf7932134bae3b24cdadeadec06", _B, ""),
    ("person_yolov8n-seg.pt", 6777003, "38fc8aaae97cb6e70be4ec44770005b26ed473471362afcda62a0037d7ccf432", _B, ""),
    ("person_yolov8s-seg.pt", 23850731, "53c54aec2239355faffc6c5b70d0f3d05042f386f956cbec39cec46ad456f050", _B, ""),
    ("mediapipe_face_short.tflite", 229746, "b4578f35940bf5a1a655214a1cce5cab13eba73c1297cd78e1a04c2380b0152f",
     "litert-community/MediaPipe-FaceDetector-BlazeFace-Short-Range", "blaze_face_short_range.tflite"),
    ("mediapipe_face_full.tflite", 1083786, "3698b18f063835bc609069ef052228fbe86d9c9a6dc8dcb7c7c2d69aed2b181b",
     "litert-community/MediaPipe-FaceDetector-BlazeFace-Full-Range", "blaze_face_full_range.tflite"),
    ("face_landmarker.task", 3758596, "64184e229b263107bc2b804c6625db1341ff2bb731874b0bcc2fe6544e0bc9ff",
     "litert-community/MediaPipe-FaceLandmarker", "face_landmarker.task"),
    ("yolov8x-worldv2.pt", 146355704, "41e771bfbbb8894dd857f3fef7cac3b3578dffd49fd3547101efa6a606a02a0e",
     "anyforge/ultralytics-allmodels", "v8.3.0/yolo-world/yolov8x-worldv2.pt"))]


def ensure(session, client, root, kind, running=False):
    """缺哪个补哪个，补不上不影响启动。应用已经在跑时放后台补，不耽误打开网页。"""
    if kind != "webui" or not root or not FILES:
        return ""
    if running:
        threading.Thread(target=_background, args=(session, client, root), daemon=True, name="cloud-adetailer").start()
        return ""
    return _fill(client, session.report, root)


def _fill(client, report, root, done="已补齐 ADetailer 模型"):
    try:
        got = ct.remote(client, report, "ad_models", root=root, files=FILES)
        if got["added"] or got.get("failed"):
            return " · " + (done if not got.get("failed") else
                            "ADetailer 还缺 %d 个模型，下次启动再试" % len(got["failed"]))
    except Exception:
        return " · ADetailer 模型没补齐，下次启动再试"
    return ""


def _background(session, client, root):
    text = _fill(client, lambda _: None, root, "已补齐 ADetailer 模型，重启应用后出现在列表里")
    if text:
        with suppress(Exception):
            session.owner._activity.add("仙宫云", text.removeprefix(" · "))
