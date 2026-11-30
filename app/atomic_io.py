# -*- coding: utf-8 -*-
"""
原子写：同目录 .tmp + os.replace，一份实现。

直接 "w" 打开目标文件会先截断原文件，写入中断（断电 / 磁盘满 / 杀软拦截）就留下一份
空文件——launcher_config.json 被截断等于配置全丢。所以一律先写同目录临时文件（同目录
保证同一文件系统，os.replace 才是原子的），再原子替换。

此前 save_config / ai_api_sync / cuda_compat / lora_trainer 各自手写这个模式，
后续逐步改为调用本模块。写失败（任何异常）会清掉残留的 .tmp 再把异常抛回去。
"""
import json
import os


def _write_replace(path, write_fn, *, encoding="utf-8"):
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding=encoding) as f:
            write_fn(f)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def atomic_write_text(path, text, *, encoding="utf-8"):
    """原子写纯文本。注意：走平台默认换行翻译（和收敛前的各调用点一致）。"""
    _write_replace(path, lambda f: f.write(text), encoding=encoding)


def atomic_write_json(path, data, *, indent=2, ensure_ascii=False):
    """原子写 JSON（默认 UTF-8、ensure_ascii=False，中文原样落盘）。"""
    _write_replace(path, lambda f: json.dump(data, f, ensure_ascii=ensure_ascii, indent=indent))
