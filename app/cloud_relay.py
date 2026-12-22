"""上传方式。魔搭中转 2026-12 移除：魔搭不再给私有仓库临时下载地址，云端又不能拿账号令牌。"""
from cloud_transport import CloudError

METHODS = ("auto", "direct", "oss", "hf")
LABELS = {"direct": "多连接直传", "oss": "OSS 中转", "hf": "HF 中转"}


class CleanupError(CloudError):
    """Never mask cleanup failures by falling back to direct upload or by cancellation."""
