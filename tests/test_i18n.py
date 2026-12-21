"""
界面多语言的回归测试：

1. 词典（web/i18n/en.js / ja.js / zh-TW.js）：能解析、三种语言的键完全一致（没有漏翻 / 多余的键）、
   译文非空、{n} 占位符和原文一致；繁体里不能混进简体字和大陆用语。
2. 首次启动跟随系统语言（cm.lang_from_locale / resolve_ui_language）：zh-CN / zh-SG → 简体，
   zh-TW / zh-HK / zh-MO → 繁體，ja → 日本語，其他 → English；只判断一次，之后以用户选择为准；
   换电脑 / 整合包分发到别的电脑时，没被用户选过的语言按新电脑重新判断。
3. 配置读写：ui_language 存盘、写进 current_theme.js（开屏前就要知道语言）、设置里切换记为用户选择。
4. 后端翻译（ui_i18n）：窗口标题、选文件对话框的文件类型。
用临时目录当配置目录，不碰真实的 launcher_config.json。运行：python -m unittest tests.test_i18n
"""
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "app"))
import json
import os
import re
import shutil
import tempfile
import threading
import unittest
from unittest import mock

import config_manager as cm  # noqa: E402
import ui_i18n  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LANGS = ("en", "ja", "zh-TW")


def _read_dict(lang):
    with open(os.path.join(ROOT, "web", "i18n", f"{lang}.js"), "r", encoding="utf-8") as f:
        return ui_i18n.parse_dict_js(f.read())


def _placeholders(s):
    return sorted(set(re.findall(r"\{\d+\}", s)))


class DictTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = {lang: _read_dict(lang) for lang in LANGS}

    def test_files_wrap_add_call(self):
        for lang in LANGS:
            with open(os.path.join(ROOT, "web", "i18n", f"{lang}.js"), encoding="utf-8") as f:
                text = f.read()
            self.assertIn(f'WWYI18N.add("{lang}", {{', text, lang)

    def test_not_empty(self):
        for lang in LANGS:
            self.assertGreater(len(self.d[lang]), 2000, lang)

    def test_same_keys(self):
        """三种语言的键必须完全一致：没有哪种语言漏翻或多出键"""
        base = set(self.d["en"])
        for lang in LANGS[1:]:
            keys = set(self.d[lang])
            self.assertEqual(sorted(base - keys), [], f"{lang} 缺这些键")
            self.assertEqual(sorted(keys - base), [], f"{lang} 多出这些键")

    def test_values_non_empty(self):
        for lang in LANGS:
            bad = [k for k, v in self.d[lang].items() if not isinstance(v, str) or not v.strip()]
            self.assertEqual(bad, [], lang)

    def test_keys_normalized(self):
        """键要和运行时一样规范化（压空白、去首尾），否则永远匹配不上"""
        bad = [k for k in self.d["en"] if k != re.sub(r"\s+", " ", k).strip()]
        self.assertEqual(bad, [])

    def test_keys_have_chinese(self):
        bad = [k for k in self.d["en"] if not re.search(r"[\u3400-\u9fff]", re.sub(r"\{\d+\}", "", k))]
        self.assertEqual(bad, [])

    def test_placeholders_match(self):
        """{0} {1}… 一个都不能少、不能多（可以调换位置）"""
        for lang in LANGS:
            bad = [(k, v) for k, v in self.d[lang].items() if _placeholders(k) != _placeholders(v)]
            self.assertEqual(bad, [], lang)

    # 英文里允许出现的中文：磁盘上的文件 / 文件夹名、别的插件按钮上的字
    # 允许出现的中文：文件名、按钮上的字面文字，以及 ComfyUI 里要搜的节点中文名「反推」
    EN_ALLOWED = ("教程Tutorial", "整合包.txt", "中→英", 'search "反推"')

    def test_english_has_no_chinese(self):
        """英文译文里不能留中文（专有名词「仙宫云」等也要给英文名）"""
        def strip(v):
            for a in self.EN_ALLOWED:
                v = v.replace(a, "")
            return v
        bad = [(k, v) for k, v in self.d["en"].items() if re.search(r"[\u3400-\u9fff]", strip(v))]
        self.assertEqual(bad, [])

    def test_japanese_has_kana_or_is_short(self):
        """日文译文不应该是原样照抄的中文：长句里必须有假名"""
        bad = [(k, v) for k, v in self.d["ja"].items()
               if v == k and re.search(r"[\u3400-\u9fff]{6}", v)
               or len(re.findall(r"[\u3400-\u9fff]", v)) >= 16 and not re.search(r"[\u3040-\u30ff]", v)]
        self.assertEqual(bad, [])

    # 只有简体才有的字（繁体里写成别的字）：出现就说明是没转换的简体
    SIMPLIFIED_ONLY = set("这们说设认软视频载选择项页显网络开关启动实种时间为点击单发现级务从将当应该与进运过还输"
                          "图数据库储读写删复错误态帮账户码证无连线云块编辑档区围变统检测试验压缩扩维护装齐专业"
                          "术权创个盖览较缓备断条传队详细节标签")

    def test_traditional_has_no_simplified_chars(self):
        bad = []
        for k, v in self.d["zh-TW"].items():
            hit = sorted(set(v) & self.SIMPLIFIED_ONLY)
            if hit:
                bad.append((k, v, "".join(hit)))
        self.assertEqual(bad, [])

    # 台湾不这么说的大陆用语（繁体字形也不行）
    MAINLAND_TERMS = ("文件夾", "默認", "信息", "加載", "視頻", "軟件", "硬盤", "內存", "屏幕", "鼠標", "菜單",
                      "鏈接", "緩存", "質量", "數據", "用戶", "服務器", "端口", "激活", "優化", "搜索",
                      "設置", "支持", "粘貼", "文件")

    def test_traditional_uses_taiwan_terms(self):
        bad = []
        for k, v in self.d["zh-TW"].items():
            for term in self.MAINLAND_TERMS:
                if term in v and term not in k.replace("文件", "\0"):
                    bad.append((k, v, term))
        self.assertEqual(bad, [])

    def test_glossary(self):
        """几个最显眼的词（侧栏导航）三种语言统一"""
        expect = {
            "一键启动": ("Launch", "起動", "一鍵啟動"),
            "模型管理": ("Models", "モデル管理", "模型管理"),
            "插件管理": ("Extensions", "拡張機能", "外掛管理"),
        }
        for zh, vals in expect.items():
            for lang, v in zip(LANGS, vals):
                self.assertEqual(self.d[lang].get(zh), v, f"{lang}: {zh}")


class LangFromLocaleTest(unittest.TestCase):
    def test_rules(self):
        cases = {
            "zh-CN": "zh-CN", "zh_CN": "zh-CN", "zh-SG": "zh-CN", "zh-Hans": "zh-CN", "zh-Hans-CN": "zh-CN", "zh": "zh-CN",
            "zh-TW": "zh-TW", "zh-HK": "zh-TW", "zh-MO": "zh-TW", "zh-Hant": "zh-TW", "zh-Hant-HK": "zh-TW",
            "ja": "ja", "ja-JP": "ja", "JA_jp": "ja",
            "en-US": "en", "en-GB": "en", "ko-KR": "en", "fr-FR": "en", "de": "en",
            "": "", None: "",
        }
        for code, want in cases.items():
            self.assertEqual(cm.lang_from_locale(code), want, code)

    def test_frontend_rules_same(self):
        """前端 js/i18n.js 的 pick() 规则和后端一致（看源码里列的语言代码）"""
        with open(os.path.join(ROOT, "web", "js", "i18n.js"), encoding="utf-8") as f:
            js = f.read()
        for frag in ('"zh-cn"', '"zh-sg"', '"zh-hans"', 'indexOf("zh-") === 0) return "zh-TW"', 'c === "ja"', 'return "en"'):
            self.assertIn(frag, js)

    def test_system_locale_never_raises(self):
        self.assertIsInstance(cm.system_ui_locale(), str)


class ResolveLanguageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wwy-lang-")
        self.cfg_path = os.path.join(self.tmp, "launcher_config.json")
        for p in (mock.patch.object(cm, "CONFIG_PATH", self.cfg_path),
                  mock.patch.object(cm, "system_prefers_dark", return_value=False)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _system(self, code):
        p = mock.patch.object(cm, "system_ui_locale", return_value=code)
        p.start()
        self.addCleanup(p.stop)

    def _saved(self):
        with open(self.cfg_path, "r", encoding="utf-8") as f:
            return json.load(f)

    def test_default_is_auto(self):
        self.assertEqual(cm.DEFAULT_CONFIG["ui_language"], "auto")

    def test_first_launch_follows_system(self):
        for code, want in (("zh-CN", "zh-CN"), ("zh-HK", "zh-TW"), ("zh-TW", "zh-TW"), ("ja-JP", "ja"), ("en-US", "en"),
                           ("ko-KR", "en")):
            with self.subTest(code=code):
                if os.path.exists(self.cfg_path):
                    os.remove(self.cfg_path)
                with mock.patch.object(cm, "system_ui_locale", return_value=code):
                    cfg = cm.load_config()
                self.assertEqual(cfg["ui_language"], want)
                self.assertEqual(self._saved()["ui_language"], want)          # 已存盘
                self.assertEqual(self._saved()["ui_language_source"], "system")

    def test_unknown_system_language_falls_back(self):
        self._system("")
        self.assertEqual(cm.load_config()["ui_language"], "zh-CN")

    def test_only_once(self):
        """首次判成日文后系统换成英文：不再跟着变"""
        self._system("ja-JP")
        cm.load_config()
        with mock.patch.object(cm, "system_ui_locale", return_value="en-US"):
            self.assertEqual(cm.load_config()["ui_language"], "ja")

    def test_user_choice_kept(self):
        self._system("ja-JP")
        cfg = cm.load_config()
        self.assertTrue(cm.set_ui_language(cfg, "zh-TW"))
        cm.save_config(cfg)
        self.assertEqual(self._saved()["ui_language_source"], "user")
        with mock.patch.object(cm, "system_ui_locale", return_value="en-US"):
            self.assertEqual(cm.load_config()["ui_language"], "zh-TW")

    def test_set_rejects_unknown(self):
        cfg = {"ui_language": "en", "ui_language_source": "system"}
        self.assertFalse(cm.set_ui_language(cfg, "fr"))
        self.assertEqual(cfg, {"ui_language": "en", "ui_language_source": "system"})

    def test_old_config_without_key(self):
        """升级上来的老配置（没有 ui_language）：按首次启动处理，中文系统照旧是简体"""
        self._system("zh-CN")
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            json.dump({"webui_branch": "neo2", "ui_theme": "rhine"}, f)
        cfg = cm.load_config()
        self.assertEqual(cfg["ui_language"], "zh-CN")
        self.assertEqual(cfg["ui_theme"], "rhine")

    def test_invalid_value_redetected(self):
        self._system("en-GB")
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            json.dump({"ui_language": "klingon", "ui_language_source": "user"}, f)
        self.assertEqual(cm.load_config()["ui_language"], "en")

    def _write_foreign(self, **extra):
        data = {"machine_id": "someone-else", "ui_language": "zh-CN", "ui_language_source": "system"}
        data.update(extra)
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            json.dump(data, f)

    def test_new_machine_redetects(self):
        """作者（简体系统）打包发给日本用户：到对方电脑上按对方系统重新判断"""
        self._system("ja-JP")
        self._write_foreign()
        self.assertEqual(cm.load_config()["ui_language"], "ja")

    def test_dist_pack_redetects(self):
        self._system("zh-TW")
        self._write_foreign(dist_mode=True)
        self.assertEqual(cm.load_config()["ui_language"], "zh-TW")

    def test_new_machine_keeps_user_choice(self):
        self._system("ja-JP")
        self._write_foreign(ui_language="en", ui_language_source="user")
        self.assertEqual(cm.load_config()["ui_language"], "en")

    def test_theme_file_has_language(self):
        """开屏前读的 current_theme.js 里写着语言"""
        os.makedirs(os.path.join(self.tmp, "web", "js"))
        self._system("ja-JP")
        cm.load_config()
        with open(os.path.join(self.tmp, "web", "js", "current_theme.js"), encoding="utf-8") as f:
            text = f.read()
        self.assertIn('window.WWY_LANG = "ja";', text)
        self.assertIn("window.WWY_THEME_ID", text)


class UpdateConfigTest(unittest.TestCase):
    """设置页切换语言走 update_config：记成用户选择并存盘"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wwy-lang-api-")
        self.cfg_path = os.path.join(self.tmp, "launcher_config.json")
        for p in (mock.patch.object(cm, "CONFIG_PATH", self.cfg_path),
                  mock.patch.object(cm, "system_prefers_dark", return_value=False),
                  mock.patch.object(cm, "system_ui_locale", return_value="zh-CN")):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _api(self):
        from launcher_api.core import LauncherApi
        api = LauncherApi.__new__(LauncherApi)   # 不跑 __init__（会起线程、连网络）
        api.cfg = cm.load_config()
        api._cfg_lock = threading.RLock()
        api._emit = lambda *a, **k: None
        return api

    def test_switch_language(self):
        api = self._api()
        r = api.update_config({"ui_language": "en"})
        self.assertTrue(r["ok"])
        with open(self.cfg_path, encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual((saved["ui_language"], saved["ui_language_source"]), ("en", "user"))

    def test_unknown_language_ignored(self):
        api = self._api()
        api.update_config({"ui_language": "xx"})
        self.assertEqual(api.cfg["ui_language"], "zh-CN")


class BackendTrTest(unittest.TestCase):
    def test_source_and_unknown_unchanged(self):
        self.assertEqual(ui_i18n.tr("WWY 启动器", "zh-CN"), "WWY 启动器")
        self.assertEqual(ui_i18n.tr("一段词典里没有的话", "en"), "一段词典里没有的话")
        self.assertEqual(ui_i18n.tr("WWY 启动器", "xx"), "WWY 启动器")

    def test_window_title(self):
        self.assertEqual(ui_i18n.tr("WWY 启动器", "en"), "WWY Launcher")
        self.assertEqual(ui_i18n.tr("WWY 启动器", "ja"), "WWY ランチャー")
        self.assertEqual(ui_i18n.tr("WWY 启动器", "zh-TW"), "WWY 啟動器")

    def test_file_types(self):
        t = ui_i18n.tr("所有文件 (*.*)", "en")
        self.assertTrue(t.endswith("(*.*)"))
        self.assertNotIn("所有", t)

    def test_lang_of(self):
        self.assertEqual(ui_i18n.lang_of({}), "zh-CN")
        self.assertEqual(ui_i18n.lang_of({"ui_language": "auto"}), "zh-CN")
        self.assertEqual(ui_i18n.lang_of({"ui_language": "ja"}), "ja")


if __name__ == "__main__":
    unittest.main()
