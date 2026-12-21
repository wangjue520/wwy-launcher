"""
后端用的界面翻译：和前端共用 web/i18n/<语言>.js 词典（键是简体原文）。

界面上的文字（包括后端发过去的提示、报错、日志）由前端 js/i18n.js 统一翻译，
后端只在「文字不经过网页」的地方用这里：窗口标题、系统选文件对话框的文件类型等。

词典文件格式：WWYI18N.add("<语言>", { ...JSON... });——取第一个 { 到最后一个 } 当 JSON 解析。
"""
import json
import os
import re

_WEB = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web")
SOURCE = "zh-CN"
_cache = {}


def dict_path(lang):
    return os.path.join(_WEB, "i18n", f"{lang}.js")


def parse_dict_js(text):
    """词典 .js 文件的内容 → dict。格式不对抛 ValueError。"""
    a, b = text.find("{"), text.rfind("}")
    if a < 0 or b < a:
        raise ValueError("词典文件里没有 JSON 对象")
    return json.loads(text[a:b + 1])


def load(lang):
    """读某个语言的词典（带缓存）；简体或读不到返回空 dict。"""
    if not lang or lang == SOURCE:
        return {}
    if lang not in _cache:
        try:
            with open(dict_path(lang), "r", encoding="utf-8") as f:
                _cache[lang] = parse_dict_js(f.read())
        except (OSError, ValueError):
            _cache[lang] = {}
    return _cache[lang]


def _norm(s):
    return re.sub(r"\s+", " ", str(s)).strip()


def tr(text, lang):
    """简体原文 → 指定语言；查不到原样返回。
    额外认「说明 (*.png;*.jpg)」这种文件类型写法：只翻前面的说明。"""
    if not text or not lang or lang == SOURCE:
        return text
    d = load(lang)
    if not d:
        return text
    key = _norm(text)
    if key in d:
        return d[key]
    m = re.match(r"^(.*?)\s*(\([^()]*\*[^()]*\))$", key)
    if m and m.group(1) in d:
        return f"{d[m.group(1)]} {m.group(2)}"
    return text


def lang_of(cfg):
    """配置里的界面语言（"auto" / 空当简体）。"""
    lang = str((cfg or {}).get("ui_language") or "")
    return lang if lang and lang != "auto" else SOURCE
