# -*- coding: utf-8 -*-
"""
子进程流式执行原语（read1 读取、tail 收集、输出解码）。

目前只有 decode_output——从 config_manager.decode_process_output 迁来（字节级
行为不变），config_manager 里保留同名兼容别名（diagnose_llm / lora_trainer /
pack_manager 按旧名字引用）。子进程的流式执行工具（spawn_streamed /
stream_run / run_capture）后续在这里落地：read1(4096) 而非 read() 的读取诀窍
（read() 会攒满缓冲才返回，git/pip 长时间静默时日志卡住）此前散在
process_manager / webview_api / lora_trainer / 两个 venv 管理器里各写了一份，
收敛后这个知识点只在这里维护。
"""


def decode_output(data):
    """
    解码子进程（git / cmd.exe / webui.bat 等）输出的原始字节。

    这些输出的编码并不统一：Git for Windows 的信息通常是 UTF-8，但
    cmd.exe 自身、webui.bat 里 echo 出来的中文/日文提示、以及不少
    Windows 原生工具走的是系统 ANSI 代码页——简体中文 Windows 是
    GBK/CP936，日文 Windows 是 Shift-JIS/CP932。

    之前统一按 "utf-8" + errors="replace" 硬解码：一旦字节其实是本地
    代码页，非法序列会被替换成 U+FFFD 且不可逆——原始内容永久丢失，
    界面上看到的就是一片乱码问号。

    没有直接按 "utf-8 -> gbk -> cp932" 依次硬试：GBK 对双字节的校验很
    宽松，很容易把本来是 CP932（日文）的字节"成功"解码成完全不相干的
    错误文本而不报错，试的顺序反而会挑出错的那个——所以优先用运行本机
    当前实际的 ANSI 代码页（locale.getpreferredencoding()，在目标 Windows
    机器上会准确得到 cp936 或 cp932），只有连这个都失败时才依次尝试
    utf-8/gbk/cp932，最后再退到 utf-8+replace 兜底。
    """
    if not data.isascii():
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            pass
        try:
            import locale
            local_enc = locale.getpreferredencoding(False)
            if local_enc and local_enc.lower() not in ("utf-8", "utf8", "ascii"):
                return data.decode(local_enc)
        except (UnicodeDecodeError, LookupError, ImportError):
            pass
        for enc in ("gbk", "cp932"):
            try:
                return data.decode(enc)
            except UnicodeDecodeError:
                continue
        return data.decode("utf-8", errors="replace")
    return data.decode("ascii")
