# -*- coding: utf-8 -*-
"""
IO 传输原语的唯一实现。收敛前同一个「读块 → 更新哈希」循环在
portable_env.sha256_file / webview_api.compute_sha256 / vlm_caption_core.sha256_file
各有一份，civitai_downloader 的下载循环里还内联了一份，进度、取消的支持参差不齐
（带进度/取消的修复只落在其中一份，其余几份大文件仍会卡界面）。现在统一到这里，
原函数保留为薄垫片（签名、返回值、异常类型逐字节不变），本模块是它们共同的底层。

语义约定：

  - cancelled() 为真则立即返回 None。抛什么异常（InterruptedError /
    CaptionError / …）是调用方的业务契约，核心不超越自己的职责范围；
  - progress(done_bytes, total_bytes) 每处理完一块回调一次；total 可能为 0
    （空文件），换算百分比之类的展示逻辑由调用方自己做；
  - 文件打不开等 OSError 原样抛出，要不要吞掉由垫片决定（meta_engine 的
    「异常安全返回空串」类契约就是垫片自己 catch 的）。

断点续传下载（fetch_once / fetch，吸收 portable_env / civitai_downloader /
wd14_tagger_core / remote_link 各自的 Range/.part 骨架）后续也落在这里。
新代码请勿再手写哈希循环 / Range 续传 / read1 读取。
"""
import hashlib
import os

_CHUNK = 4 * 1024 * 1024


def stream_hash(path, *, algo="sha256", chunk=_CHUNK, progress=None, cancelled=None):
    """流式计算文件哈希，返回小写 hex 摘要；cancelled() 为真时返回 None。

    algo 是 hashlib.new 认识的任意算法名。chunk 越大越快、越小进度回调越密。
    """
    h = hashlib.new(algo)
    total = os.path.getsize(path)
    done = 0
    with open(path, "rb") as f:
        while True:
            if cancelled and cancelled():
                return None
            block = f.read(chunk)
            if not block:
                break
            h.update(block)
            done += len(block)
            if progress:
                progress(done, total)
    return h.hexdigest()


def verify_file(path, expected_sha256, *, chunk=_CHUNK, progress=None, cancelled=None):
    """校验文件 sha256（大小写不敏感、忽略首尾空白）。一致返回 True / False；
    cancelled 触发时返回 None（结果未定，调用方别当 False 处理）。"""
    digest = stream_hash(path, chunk=chunk, progress=progress, cancelled=cancelled)
    if digest is None:
        return None
    return digest.lower() == str(expected_sha256).strip().lower()
