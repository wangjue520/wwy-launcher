"""
proc_stream.decode_output（子进程输出解码，自 config_manager 迁来）的回归测试。

解码顺序是字节级行为，动过实现必须先过这里：ASCII 快路 → UTF-8 →
本机 ANSI 代码页（locale.getpreferredencoding）→ GBK → CP932 → UTF-8+replace 兜底。
运行：python -m unittest tests.test_proc_stream
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "app"))
import unittest
from unittest import mock

import proc_stream
import config_manager


class DecodeOutputTest(unittest.TestCase):
    def test_ascii_fast_path(self):
        self.assertEqual(proc_stream.decode_output(b"hello launcher"), "hello launcher")

    def test_utf8(self):
        self.assertEqual(proc_stream.decode_output("你好，世界".encode("utf-8")), "你好，世界")

    def test_gbk_fallback(self):
        # 简体中文 Windows 的 cmd.exe 输出：GBK 字节、非法 UTF-8。中文 Windows 上
        # 走 locale(cp936) 分支，Linux 上跳过 locale 落到 GBK——结果一致，用例跨平台稳定
        self.assertEqual(proc_stream.decode_output("你好".encode("gbk")), "你好")

    def test_locale_preferred_branch(self):
        # 本机 ANSI 代码页优先于 GBK：cp1252 的 éè 字节串，GBK 也能“成功”解出
        # 完全不相干的汉字——必须证明走的是 locale 那条路
        with mock.patch("locale.getpreferredencoding", return_value="cp1252"):
            self.assertEqual(proc_stream.decode_output(b"\xe9\xe8"), "éè")

    def test_undecodable_falls_back_to_replace(self):
        # 0x81 是所有候选编码（utf-8/gbk/cp932）都拒绝的「残缺多字节序列」，
        # 只有这种才会落到 utf-8+replace 兜底。
        # 注意别用 0xff 当「不可解码」样本：GBK 把 0xff 单字节映射到私用区
        # U+F8F3，会「成功」解出乱码而不报错（GBK 校验宽松的已知取舍）
        out = proc_stream.decode_output(b"\x81")
        self.assertEqual(out, "\ufffd")

    def test_gbk_lenient_bytes_decode_without_raise(self):
        # 记录上述取舍：0xff 不会抛异常，产出私用区乱码——与迁移前行为一致
        out = proc_stream.decode_output(b"\xff\xff\xff")
        self.assertIsInstance(out, str)
        self.assertEqual(out, "\uf8f3" * 3)

    def test_cp932_bytes_never_raise(self):
        # 日文 Windows 场景：非日文 locale 的机器上 GBK 会把 CP932 字节“成功”解成
        # 错误文本（已知取舍，代码注释有记录）——这里只断言不抛异常、有产出
        out = proc_stream.decode_output("こんにちは".encode("cp932"))
        self.assertIsInstance(out, str)
        self.assertTrue(out)

    def test_config_manager_alias_delegates(self):
        # 兼容别名必须与实现完全一致（白名单里的 7 个调用方还在用旧名，
        # 见下方 CompatAliasGuardTest）
        for raw in (b"ascii only", "你好".encode("gbk"), "こんにちは".encode("cp932"), b"\x81"):
            self.assertEqual(config_manager.decode_process_output(raw),
                             proc_stream.decode_output(raw))


class CompatAliasGuardTest(unittest.TestCase):
    """守护：decode_process_output 只是兼容别名，白名单（既有调用方 + 别名本体）
    之外不允许出现新调用——新代码直接 import proc_stream。P2 把下面这些调用方的
    子进程读取收敛到 proc_stream 后，连别名一起删除，届时同步收紧白名单。"""

    ALLOWED = {
        "config_manager.py",       # 别名本体
        "diagnose_llm.py", "lora_trainer.py", "pack_manager.py",
        "process_manager.py", "vlm_caption_service.py",
        "vlm_venv_manager.py",
        # 原来都在 webview_api.py 里，拆成 launcher_api 包以后落在这三个模块（按相对路径放行，
        # 免得别处新建一个同名文件就混过去）
        "launcher_api/deploy.py", "launcher_api/deploy_comfy.py", "launcher_api/plugins.py",
    }

    def test_no_new_callers_of_compat_alias(self):
        app_dir = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "app")
        offenders = []
        for dirpath, _dirs, files in _os.walk(app_dir):
            for name in files:
                full = _os.path.join(dirpath, name)
                rel = _os.path.relpath(full, app_dir).replace(_os.sep, "/")
                if not name.endswith(".py") or rel in self.ALLOWED:
                    continue
                with open(full, encoding="utf-8") as f:
                    if "decode_process_output(" in f.read():
                        offenders.append(_os.path.relpath(full, app_dir))
        self.assertEqual(offenders, [],
                         "decode_process_output 出现白名单外新调用（新代码请直接用 proc_stream）：" + ", ".join(offenders))


if __name__ == "__main__":
    unittest.main()
