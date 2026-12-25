"""
i18n_sync.py — 界面翻译词典（web/i18n/en.js / ja.js / zh-TW.js）的维护工具

界面文字照旧直接写简体中文，运行时由 web/js/i18n.js 按词典替换（规则见那个文件开头的注释）。
加了新的中文文字后，用这个工具找出还没翻译的：

    python tools/i18n_sync.py                     # 列出缺翻译的原文条数和前 50 条
    python tools/i18n_sync.py --missing out.json  # 缺翻译的原文写成 {原文: {"en": "", "ja": "", "zh-TW": ""}} 模板
    python tools/i18n_sync.py --merge out.json    # 把填好的模板并进三份词典（空串的跳过）
    python tools/i18n_sync.py --stale             # 列出词典里有、代码里已经找不到的原文（不自动删）

提取范围：web/index.html、web/js/*.js（mock.js 除外），和 BACKEND_FILES 里的后端模块
（发给界面的提示 / 报错 / 日志）。提取规则和运行时一致：
  - 文本节点按「压空白、去首尾」规范化后整段一个键
  - 元素的子节点只有「文字 + 行内元素（b / code / a / br …，不含 span）」时整句一个键，行内元素按顺序写成 {n}
  - JS 模板字符串里的 ${...}、Python f-string 的插值写成 {n}
"""
import argparse
import ast
import glob
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
I18N_DIR = os.path.join(ROOT, "web", "i18n")
LANGS = ("en", "ja", "zh-TW")
# 发给界面的文字比较集中的后端模块（部署 / 诊断 / 仙宫云的大量日志暂未纳入，见 README 的说明）
BACKEND_FILES = [
    "app/config_manager.py", "app/lab_features.py", "app/updater.py", "app/process_manager.py",
    # 界面上的选项 / 列表文字（参数建议、反推模型和提示词模板、部署页的节点清单、模型目录…）
    "app/launch_tuning.py", "app/vlm_caption_core.py", "app/wd14_tagger_core.py", "app/comfy_nodes.py",
    "app/adetailer_models.py", "app/h3_models.py", "app/plugin_registry.py",
    # 打开网页用的浏览器、自动代理的状态文字、模型分段下载的日志
    "app/browser_open.py", "app/proxy_manager.py", "app/fast_download.py",
    "app/torch_upgrade.py",
] + [f"app/launcher_api/{m}.py" for m in (
    "core", "common", "instances", "outputs", "models", "library", "civitai", "wd14", "trainer", "labs",
    "link", "versions", "browser", "h3", "send", "imageinfo", "catalog", "selfupdate", "perf", "plugins",
    "pack", "vlm", "pagebrowser", "torchup")]
JSON_FILES = ["app/model_catalog.json"]   # 「常用模型一键下载」目录里的说明文字

HAN = re.compile(r"[\u3400-\u9fff]")
# 不翻译的原文：文件名、命令（翻了会对不上磁盘上的文件 / 防火墙规则名）
NO_TRANSLATE = (
    re.compile(r"^netsh "),
    re.compile(r"^\S{1,60}\.(bat|pdf|txt|zip|json|py)$", re.I),
    re.compile(r"^教程Tutorial$"),
    re.compile(r"\(\?[:=!<]|\\[sdwbS]|\[\^"),   # 正则表达式（匹配模型 / 程序输出用的）
    re.compile(r"^(?!.* \| )(?:[^|]*\|){4}"),   # a|b|c|d|e 这样的匹配用候选列表（界面上的「 | 」分隔带空格）
)
INLINE = {"b", "strong", "i", "em", "code", "kbd", "a", "u", "small", "mark", "sub", "sup", "br", "q",
          "abbr", "s", "time", "var", "samp"}
VOID = {"br", "img", "input", "hr", "meta", "link", "wbr", "source", "col", "area", "use", "path", "circle", "rect"}
SKIPT = {"script", "style", "textarea", "svg", "canvas", "template"}
ATTRS = ("title", "placeholder", "aria-label", "alt", "data-tip")


def norm(s):
    return re.sub(r"\s+", " ", s).strip()


def renumber(s):
    n = [0]

    def r(_m):
        v = "{%d}" % n[0]
        n[0] += 1
        return v
    return re.sub(r"\{\d+\}", r, s)


class Collector:
    def __init__(self):
        self.keys = {}

    def add(self, k, src):
        k = norm(k)
        if len(k) > 600 or not HAN.search(re.sub(r"\{\d+\}", "", k)):
            return
        if any(p.search(k) for p in NO_TRANSLATE):
            return
        self.keys.setdefault(renumber(k), set()).add(src)


# ---------------------------------------------------------------- HTML ----
def _unent(s):
    return (s.replace("&nbsp;", " ").replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"')
            .replace("&#39;", "'").replace("&amp;", "&").replace("&times;", "×").replace("&middot;", "·"))


class _Node:
    def __init__(self, tag, attrs=None):
        self.tag, self.attrs, self.kids = tag, attrs or {}, []


_TAG_RE = re.compile(r"<(/?)([a-zA-Z][\w:-]*)((?:[^>\"']|\"[^\"]*\"|'[^']*')*)>|<!--.*?-->", re.S)
_ATTR_RE = re.compile(r"([\w:-]+)\s*=\s*(\"([^\"]*)\"|'([^']*)')")


def parse_html(html):
    root = _Node("#root")
    stack, pos = [root], 0
    for m in _TAG_RE.finditer(html):
        if m.start() > pos:
            stack[-1].kids.append(_unent(html[pos:m.start()]))
        pos = m.end()
        if m.group(0).startswith("<!--"):
            continue
        close, tag, rest = m.group(1), m.group(2).lower(), m.group(3) or ""
        if close:
            for i in range(len(stack) - 1, 0, -1):
                if stack[i].tag == tag:
                    del stack[i:]
                    break
            continue
        attrs = {a.group(1).lower(): _unent(a.group(3) if a.group(3) is not None else a.group(4))
                 for a in _ATTR_RE.finditer(rest)}
        nd = _Node(tag, attrs)
        stack[-1].kids.append(nd)
        if tag not in VOID and not rest.rstrip().endswith("/"):
            stack.append(nd)
    if pos < len(html):
        stack[-1].kids.append(_unent(html[pos:]))
    return root


def emit_html(col, nd, src):
    if isinstance(nd, str):
        col.add(nd, src)
        return
    if "data-i18n-skip" in nd.attrs or nd.tag in ("script", "style"):
        return
    for a in ATTRS:
        v = nd.attrs.get(a)
        if v and HAN.search(v):
            col.add(v, src + "@" + a)
    if nd.tag in SKIPT:          # textarea 等：只翻属性（placeholder），不碰内容
        return
    if nd.attrs.get("data-i18n"):   # 一词多义：用带上下文的键
        col.add(nd.attrs["data-i18n"], src + "@data-i18n")
        return
    kids = nd.kids
    texts = [k for k in kids if isinstance(k, str)]
    els = [k for k in kids if not isinstance(k, str)]
    if (els and any(HAN.search(t) for t in texts) and all(e.tag in INLINE for e in els)
            and 2 <= len(kids) <= 40):
        col.add("".join(k if isinstance(k, str) else "{99}" for k in kids), src)
        for e in els:
            emit_html(col, e, src)
        return
    for k in kids:
        emit_html(col, k, src)


# ---------------------------------------------------------------- JS ----
def js_strings(col, code, src):
    i, n, prev, out = 0, len(code), "", []

    def read_template(i):
        buf = []
        while i < n:
            c = code[i]
            if c == "\\":
                buf.append(code[i:i + 2])
                i += 2
                continue
            if c == "`":
                return "".join(buf), i + 1
            if c == "$" and i + 1 < n and code[i + 1] == "{":
                j, depth, start = i + 2, 1, i + 2
                while j < n and depth:
                    ch = code[j]
                    if ch in "'\"":
                        q = ch
                        j += 1
                        while j < n and code[j] != q:
                            if code[j] == "\\":
                                j += 1
                            j += 1
                    elif ch == "`":
                        _t, j2 = read_template(j + 1)
                        j = j2 - 1
                    elif ch == "{":
                        depth += 1
                    elif ch == "}":
                        depth -= 1
                    j += 1
                js_strings(col, code[start:j - 1], src)
                buf.append("{99}")
                i = j
                continue
            buf.append(c)
            i += 1
        return "".join(buf), i

    while i < n:
        c = code[i]
        if c == "/" and i + 1 < n and code[i + 1] == "/":
            j = code.find("\n", i)
            i = n if j < 0 else j
            continue
        if c == "/" and i + 1 < n and code[i + 1] == "*":
            j = code.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        if c in "'\"":
            q, j, buf = c, i + 1, []
            while j < n and code[j] != q and code[j] != "\n":
                if code[j] == "\\":
                    buf.append(code[j:j + 2])
                    j += 2
                    continue
                buf.append(code[j])
                j += 1
            out.append("".join(buf))
            i, prev = j + 1, "a"
            continue
        if c == "`":
            t, j = read_template(i + 1)
            out.append(t)
            i, prev = j, "a"
            continue
        if c == "/" and (prev == "" or prev in "(,=:[!&|?{};+-*%<>~^"):
            j, incls = i + 1, False
            while j < n:
                ch = code[j]
                if ch == "\\":
                    j += 2
                    continue
                if ch == "[":
                    incls = True
                elif ch == "]":
                    incls = False
                elif ch in "/\n" and not incls:
                    break
                j += 1
            i, prev = j + 1, "a"
            continue
        if not c.isspace():
            if c.isalpha() or c in "_$":
                w = re.match(r"[A-Za-z_$][\w$]*", code[i:]).group(0)
                prev = "(" if w in ("return", "typeof", "case", "in", "of") else "a"
                i += len(w)
                continue
            prev = c
        i += 1
    for s in out:
        if not HAN.search(s):
            continue
        s = s.replace("\\n", "\n").replace("\\'", "'").replace('\\"', '"').replace("\\\\", "\\")
        s = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), s)
        if re.search(r"<[a-zA-Z/!]", s):
            emit_html(col, parse_html(s), src)
        else:
            for line in s.split("\n"):
                col.add(line, src)


# ---------------------------------------------------------------- Python ----
def py_strings(col, path, src):
    tree = ast.parse(open(path, encoding="utf-8").read())
    skip = set()
    for nd in ast.walk(tree):
        if isinstance(nd, (ast.Module, ast.FunctionDef, ast.ClassDef, ast.AsyncFunctionDef)) and nd.body \
                and isinstance(nd.body[0], ast.Expr) and isinstance(nd.body[0].value, ast.Constant):
            skip.add(id(nd.body[0].value))          # 文档字符串
        if isinstance(nd, ast.JoinedStr):
            for v in nd.values:
                skip.add(id(v))
                if isinstance(v, ast.FormattedValue) and v.format_spec is not None:
                    for w in ast.walk(v.format_spec):
                        skip.add(id(w))
    for nd in ast.walk(tree):
        if isinstance(nd, ast.JoinedStr):
            s = "".join(v.value.replace("{", "{{").replace("}", "}}") if isinstance(v, ast.Constant) else "\x00"
                        for v in nd.values)
            s = s.replace("{{", "{").replace("}}", "}").replace("\x00", "{0}")
        elif isinstance(nd, ast.Constant) and isinstance(nd.value, str) and id(nd) not in skip:
            s = re.sub(r"\{[A-Za-z_]?\w*(?:![rsa])?(?::[^{}]*)?\}", "{0}", nd.value)   # .format 占位
            s = re.sub(r"%(?:\.\d+)?[sdfr]", "{0}", s)                                  # % 占位
        else:
            continue
        if HAN.search(s):
            for line in s.split("\n"):
                col.add(line, src)


def extract(root=ROOT):
    """返回 {原文键: {出处...}}"""
    col = Collector()
    html = open(os.path.join(root, "web", "index.html"), encoding="utf-8").read()
    emit_html(col, parse_html(html[html.find("<body"):]), "index.html")
    t = re.search(r"<title>(.*?)</title>", html)
    if t:
        col.add(t.group(1), "index.html")
    for f in sorted(glob.glob(os.path.join(root, "web", "js", "*.js"))):
        name = os.path.basename(f)
        if name in ("mock.js", "current_theme.js", "i18n.js"):
            continue
        js_strings(col, open(f, encoding="utf-8").read(), name)
    for rel in BACKEND_FILES:
        p = os.path.join(root, rel)
        if os.path.isfile(p):
            py_strings(col, p, os.path.basename(rel))
    for rel in JSON_FILES:
        p = os.path.join(root, rel)
        if os.path.isfile(p):
            json_strings(col, json.load(open(p, encoding="utf-8")), os.path.basename(rel))
    return col.keys


def json_strings(col, data, src):
    if isinstance(data, str):
        if HAN.search(data):
            for line in data.split("\n"):
                col.add(line, src)
    elif isinstance(data, dict):
        for v in data.values():
            json_strings(col, v, src)
    elif isinstance(data, list):
        for v in data:
            json_strings(col, v, src)


# ---------------------------------------------------------------- 词典读写 ----
HEADER = ("/* 界面翻译词典（{lang}）：键是简体中文原文，值是译文。规则见 js/i18n.js 开头；\n"
          " * 维护用 tools/i18n_sync.py（找缺的、合并新译文）。整个对象必须是合法 JSON。 */\n")


def dict_path(lang):
    return os.path.join(I18N_DIR, f"{lang}.js")


def read_dict(lang):
    p = dict_path(lang)
    if not os.path.isfile(p):
        return {}
    text = open(p, encoding="utf-8").read()
    return json.loads(text[text.find("{"):text.rfind("}") + 1])


def write_dict(lang, d):
    body = json.dumps(dict(sorted(d.items())), ensure_ascii=False, indent=0)
    with open(dict_path(lang), "w", encoding="utf-8", newline="\n") as f:
        f.write(HEADER.format(lang=lang) + f"WWYI18N.add({json.dumps(lang)}, " + body + ");\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--missing", metavar="OUT.json", help="把缺翻译的原文写成待填模板")
    ap.add_argument("--merge", metavar="IN.json", help="把填好的模板并进词典")
    ap.add_argument("--stale", action="store_true", help="列出代码里已经找不到的词典键")
    a = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    dicts = {lang: read_dict(lang) for lang in LANGS}
    if a.merge:
        data = json.load(open(a.merge, encoding="utf-8"))
        n = 0
        for k, tr in data.items():
            k = renumber(norm(k))
            if any(p.search(k) for p in NO_TRANSLATE):
                for lang in LANGS:
                    dicts[lang].pop(k, None)
                continue
            for lang in LANGS:
                v = (tr or {}).get(lang)
                if v:
                    dicts[lang][k] = v
                    n += 1
        for lang in LANGS:
            write_dict(lang, dicts[lang])
        print(f"并入 {n} 条译文")
        return
    keys = extract()
    if a.stale:
        stale = sorted(k for k in dicts["en"] if k not in keys)
        print(f"代码里已经找不到的词典键：{len(stale)} 条（可能是手工补的运行时文字，删之前先确认）")
        for k in stale[:200]:
            print("  ", k)
        return
    missing = sorted(k for k in keys if any(k not in dicts[lang] for lang in LANGS))
    print(f"提取到 {len(keys)} 条原文，缺翻译 {len(missing)} 条")
    if a.missing:
        out = {k: {lang: dicts[lang].get(k, "") for lang in LANGS} for k in missing}
        json.dump(out, open(a.missing, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print("模板已写到", a.missing)
    else:
        for k in missing[:50]:
            print("  ", k, sorted(keys[k])[:3])


if __name__ == "__main__":
    main()
