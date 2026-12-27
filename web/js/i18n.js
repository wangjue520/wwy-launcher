/* i18n.js — 界面多语言（简体中文是原文，另有 English / 日本語 / 繁體中文 三份词典）
 *
 * 做法：代码和 index.html 里照旧写简体中文，不用改成 t("key")。非简体时，
 * 这里把页面上的文字（文本节点 + title / placeholder / aria-label / alt）按词典换掉，
 * 再用 MutationObserver 盯着之后新出现的文字（各页面 innerHTML / textContent / 提示 / 弹窗），
 * 出现一处换一处。简体中文时什么都不做（不装 observer，零开销）。
 *
 * 词典：web/i18n/<语言>.js，内容是 WWYI18N.add("<语言>", { "简体原文": "译文", ... })。
 *   - 键是规范化后的原文：连续空白压成一个空格、去掉首尾空白。
 *   - 占位符 {0} {1}…：代码里 `已下载 ${n} 个` 这类拼出来的句子，键写成 "已下载 {0} 个"，
 *     运行时按正则匹配，捕获到的内容原样（或再查一次词典）填进译文的同号占位符。
 *   - 行内元素：<div>把 <code>a</code> 放进 <b>b</b></div> 这种一句话被标签切开的，
 *     整句当一个键（"把 {0} 放进 {1}"，{n} 按顺序代表行内子元素），译文里可以调换顺序；
 *     子元素自己的文字另外再翻。行内元素指 INLINE 里那些标签（不含 span）。
 *   - 查不到整句时：「前半句：后半句」按全角冒号拆开分别查；结尾的「（…）」拆开分别查。
 * 一词多义：元素上写 data-i18n="应用（按钮：让设置生效）" 这种带上下文的键，查词典时用它代替原文。
 * 不翻译的区域：加 data-i18n-skip（日志框、用户内容、提示词等）；input / textarea 的值不碰。
 *
 * 语言来源（先到先用）：地址里的 ?lang=xx（预览用）→ 启动器生成的 js/current_theme.js 里的
 * WWY_LANG（后端配置 ui_language，首次启动按 Windows 界面语言定好）→ localStorage → 浏览器语言。
 * 设置里切换语言立即生效（切回简体时把记下的原文还原回去）。
 * 调试：地址带 ?i18ndebug=1 时记下没翻到的中文，控制台 WWYI18N.misses() 查看。
 */
(function () {
  "use strict";
  var LANGS = [
    { id: "zh-CN", label: "简体中文" },
    { id: "zh-TW", label: "繁體中文" },
    { id: "en", label: "English" },
    { id: "ja", label: "日本語" },
  ];
  var SRC = "zh-CN";
  var HAN = /[\u3400-\u9fff]/;
  var PUA0 = 0xE000;                      // 行内子元素在整句里的占位字符（私用区）
  var INLINE = { B: 1, STRONG: 1, I: 1, EM: 1, CODE: 1, KBD: 1, A: 1, U: 1, SMALL: 1, MARK: 1,
                 SUB: 1, SUP: 1, BR: 1, Q: 1, ABBR: 1, S: 1, TIME: 1, VAR: 1, SAMP: 1 };
  var SKIP_TAG = { SCRIPT: 1, STYLE: 1, TEXTAREA: 1, INPUT: 1, NOSCRIPT: 1, CANVAS: 1, svg: 1, SVG: 1, TEMPLATE: 1 };
  var FIELD = { INPUT: 1, TEXTAREA: 1 };
  var ATTRS = ["title", "placeholder", "aria-label", "alt", "data-tip"];
  var DICTS = {};
  var cur = SRC;
  var dict = null, patterns = [], outs = null, cache = new Map();
  var observer = null, busy = false;
  var debug = /[?&]i18ndebug=1\b/.test(location.search);
  var missed = new Map();
  var listeners = [];

  function norm(s) { return String(s).replace(/\s+/g, " ").trim(); }

  /* ---------- 语言判定 ---------- */
  function pick(code) {
    // 系统 / 浏览器语言代码 → 支持的四种之一（和后端 config_manager.lang_from_locale 规则一致）
    var c = String(code || "").replace(/_/g, "-").toLowerCase();
    if (!c) return "";
    if (c === "zh-cn" || c === "zh-sg" || c === "zh-hans" || c.indexOf("zh-hans-") === 0 || c === "zh") return "zh-CN";
    if (c.indexOf("zh-") === 0) return "zh-TW";          // zh-TW / zh-HK / zh-MO / zh-Hant
    if (c === "ja" || c.indexOf("ja-") === 0) return "ja";
    return "en";
  }
  function valid(id) {
    for (var i = 0; i < LANGS.length; i++) if (LANGS[i].id === id) return id;
    return "";
  }
  function initialLang() {
    var q = /[?&]lang=([\w-]+)/.exec(location.search);
    if (q && valid(q[1])) return q[1];
    if (window.WWY_LANG && window.WWY_LANG !== "auto" && valid(window.WWY_LANG)) return window.WWY_LANG;
    try { var s = localStorage.getItem("ui-lang"); if (valid(s)) return s; } catch (e) {}
    return pick((navigator.languages && navigator.languages[0]) || navigator.language) || SRC;
  }

  /* ---------- 词典 ---------- */
  function escRe(s) { return s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"); }
  function compile(d) {
    var list = [];
    var o = new Set();
    Object.keys(d).forEach(function (k) {
      o.add(norm(d[k]));
      if (k.indexOf("{") < 0 || !/\{\d+\}/.test(k)) return;
      var parts = k.split(/\{(\d+)\}/);   // 文字, 号, 文字, 号, …
      var re = "^", order = [], lit = "", litLen = 0;
      for (var i = 0; i < parts.length; i++) {
        if (i % 2 === 0) {
          re += escRe(parts[i]);
          litLen += parts[i].length;
          if (parts[i].length > lit.length) lit = parts[i];
        } else {
          re += "([\\s\\S]*?)";
          order.push(+parts[i]);
        }
      }
      if (!HAN.test(k.replace(/\{\d+\}/g, ""))) return;
      list.push({ re: new RegExp(re + "$"), order: order, lit: lit, len: litLen, out: d[k] });
    });
    list.sort(function (a, b) { return b.len - a.len; });
    return { patterns: list, outs: o };
  }

  function fill(tpl, vals) {
    return String(tpl).replace(/\{(\d+)\}/g, function (m, n) { return vals[+n] != null ? vals[+n] : m; });
  }

  // 只换「一整段都是全角标点 / 数字」的碎片（模板拼接剩下的「（」「）：」之类），英文界面里换成半角
  var PUNCT_EN = { "（": " (", "）": ")", "：": ": ", "，": ", ", "、": ", ", "。": ". ", "；": "; ",
                   "！": "! ", "？": "? ", "「": "\u201c", "」": "\u201d", "『": "\u201c", "』": "\u201d", "【": "[", "】": "]", "　": " " };
  function punctEn(s) {
    if (cur !== "en" || !/[（）：，、。；！？「」『』【】]/.test(s)) return null;
    if (/[A-Za-z\u3040-\u30ff\u3400-\u9fff]/.test(s.replace(/[\uE000-\uE0FF]/g, ""))) return null;
    return s.replace(/[（）：，、。；！？「」『』【】　]/g, function (c) { return PUNCT_EN[c]; }).replace(/\s+/g, " ");
  }

  function lookup(key) {
    // key 已规范化；返回译文或 null
    if (!dict) return null;
    if (Object.prototype.hasOwnProperty.call(dict, key)) return dict[key];
    if (cache.has(key)) return cache.get(key);
    var r = lookupSlow(key);
    if (cache.size > 5000) cache.clear();
    cache.set(key, r);
    return r;
  }

  function sub(v) {
    // 占位符捕获到的内容：本身是一句能翻的中文就再翻一次
    if (!v || !HAN.test(v)) return v;
    var t = lookup(norm(v));
    return t == null ? v : t;
  }

  function lookupSlow(key) {
    // 1) 带占位符的模板
    for (var i = 0; i < patterns.length; i++) {
      var p = patterns[i];
      if (p.lit && key.indexOf(p.lit) < 0) continue;
      var m = p.re.exec(key);
      if (!m) continue;
      var vals = [];
      for (var j = 0; j < p.order.length; j++) vals[p.order[j]] = sub(m[j + 1]);
      return fill(p.out, vals);
    }
    // 2) 「前半句：后半句」——常见的「操作失败：<后端原因>」
    var ci = key.indexOf("：");
    if (ci > 0 && ci < key.length - 1) {
      var head = key.slice(0, ci + 1), rest = key.slice(ci + 1).trim();
      var th = Object.prototype.hasOwnProperty.call(dict, head) ? dict[head] : null;
      if (th == null) {
        var hb = lookup(key.slice(0, ci));
        if (hb != null) th = hb + (cur === "en" ? ": " : "：");
      }
      if (th != null) {
        var tr = HAN.test(rest) ? lookup(rest) : null;
        return th + (tr == null ? rest : tr);
      }
    }
    // 3) 「中文 + 空格 + 不含中文的尾巴」（"检查于 " + 时间）/「不含中文的头 + 中文」
    var tm = /^([\s\S]*[\u3400-\u9fff）」：])\s+([^\u3400-\u9fff]+)$/.exec(key);
    if (tm && Object.prototype.hasOwnProperty.call(dict, tm[1])) return dict[tm[1]] + " " + tm[2];
    var hm = /^([^\u3400-\u9fff]+?)\s+([\u3400-\u9fff「（][\s\S]*)$/.exec(key);
    if (hm && Object.prototype.hasOwnProperty.call(dict, hm[2])) return hm[1] + " " + dict[hm[2]];
    // 4) 「A · B」拼起来的标题：每段都能翻（或本身不含中文）才算
    if (key.indexOf(" · ") > 0) {
      var segs = key.split(" · "), ok = true;
      for (var si = 0; si < segs.length && ok; si++) {
        if (!HAN.test(segs[si])) continue;
        var st = lookup(segs[si]);
        if (st == null) ok = false; else segs[si] = st;
      }
      if (ok) return segs.join(" · ");
    }
    // 5) 结尾的「（…）」
    var pm = /^([\s\S]+?)\s*（([^（）]+)）$/.exec(key);
    if (pm) {
      var a = lookup(norm(pm[1]));
      if (a != null) {
        var b = HAN.test(pm[2]) ? lookup(norm(pm[2])) : pm[2];
        if (b == null) b = pm[2];
        return cur === "en" ? a + " (" + b + ")" : a + "（" + b + "）";
      }
    }
    return null;
  }

  function translate(s) {
    // 公开的 t()：查不到返回原文
    if (cur === SRC || !dict || s == null) return s;
    s = String(s);
    if (!HAN.test(s)) return s;
    var k = norm(s), r = null;
    if (s.indexOf("\n") >= 0 && !Object.prototype.hasOwnProperty.call(dict, k)) r = byLine(s);
    if (r == null) r = lookup(k);
    return r == null ? s : r;
  }

  function miss(key, node) {
    if (!debug) return;
    if (outs && outs.has(key)) return;
    var rec = missed.get(key);
    if (rec) { rec.n++; return; }
    var el = node && (node.nodeType === 1 ? node : node.parentNode), path = [];
    for (var k = 0; el && el.nodeType === 1 && k < 4; k++, el = el.parentNode) {
      path.unshift(el.tagName.toLowerCase() + (el.id ? "#" + el.id : "") + (el.className && typeof el.className === "string" ? "." + el.className.trim().split(/\s+/).join(".") : ""));
    }
    missed.set(key, { n: 1, where: path.join(" > ") });
  }

  /* ---------- DOM ---------- */
  // attr = true：只看属性（输入框的 placeholder / title 照样翻，里面的值不碰）
  function skipped(el, attr) {
    for (var e = el; e && e.nodeType === 1; e = e.parentNode) {
      if (e.hasAttribute("data-i18n-skip") || e.isContentEditable) return true;
      if (SKIP_TAG[e.tagName] && !(attr && e === el && FIELD[e.tagName])) return true;
    }
    return false;
  }

  function translateAttrs(el) {
    for (var i = 0; i < ATTRS.length; i++) {
      var a = ATTRS[i], v = el.getAttribute(a);
      if (!v) continue;
      var rec = el.__i18nA && el.__i18nA[a];
      if (rec && rec.t === v) continue;                 // 已经是译文
      if (!HAN.test(v)) { if (rec) delete el.__i18nA[a]; continue; }
      var key = norm(v);
      if (outs.has(key)) continue;
      var t = lookup(key);
      if (t == null) { miss(key, el); continue; }
      (el.__i18nA = el.__i18nA || {})[a] = { o: v, t: t };
      el.setAttribute(a, t);
    }
  }

  // 按行翻：每行单独查（提取工具也是按行出键的），查不到的行原样留着；一行都没翻成返回 null
  function byLine(d) {
    var hit = false;
    var out = d.split("\n").map(function (line) {
      var k = norm(line);
      if (!k || !HAN.test(k)) return line;
      var t = lookup(k);
      if (t == null) { miss(k, null); return line; }
      hit = true;
      return (line.match(/^\s*/)[0]) + t + (/\S\s+$/.test(line) ? " " : "");
    }).join("\n");
    return hit ? out : null;
  }

  function translateText(node) {
    var d = node.data;
    if (node.__i18nT != null && node.__i18nT === d) return;   // 已翻过（或是整句翻译生成的）
    if (node.__i18nT != null) { node.__i18nT = null; node.__i18nO = null; }
    var key = norm(d);
    if (!key) return;
    // 同一个词在不同地方意思不同（「应用」= Apply / App）：元素上写 data-i18n="带上下文的键" 区分
    var pe = node.parentNode;
    if (pe && pe.nodeType === 1 && pe.hasAttribute("data-i18n") && pe.childNodes.length === 1) {
      var ck = pe.getAttribute("data-i18n");
      if (Object.prototype.hasOwnProperty.call(dict, ck)) key = ck;
    }
    var t = null;
    if (HAN.test(key)) {
      if (outs.has(key)) return;
      if (d.indexOf("\n") >= 0 && !Object.prototype.hasOwnProperty.call(dict, key)) {
        // 多段文字（弹窗正文等 pre-wrap 显示的）：词典里没有整段就逐行翻，换行原样保留。
        // 放在模板 / 兜底规则前面，免得兜底规则把整段拆成半翻半不翻
        var ml = byLine(d);
        if (ml != null) { node.__i18nO = d; node.__i18nT = ml; node.data = ml; return; }
      }
      t = lookup(key);
      if (t == null) { miss(key, node); return; }
    } else {
      t = punctEn(key);
      if (t == null) return;
    }
    var out = (/^\s/.test(d) ? " " : "") + t + (/\s$/.test(d) ? " " : "");
    // 没写 value 的 <option>，值就是显示的文字：翻译前把原文固定成 value，不然程序按中文名找不到选中的那一项
    if (pe && pe.tagName === "OPTION" && !pe.hasAttribute("value")) pe.setAttribute("value", pe.value);
    node.__i18nO = d;
    node.__i18nT = out;
    node.data = out;
  }

  // 一个元素的直接子节点是不是「文字 + 行内元素」的一句话
  function compositeOf(el) {
    var kids = el.childNodes, n = kids.length;
    if (n < 2 || n > 40) return null;
    var hasEl = false, hasHan = false;
    for (var i = 0; i < n; i++) {
      var c = kids[i];
      if (c.nodeType === 3) {
        if (c.__i18nT != null) return null;            // 里面已有翻好的碎片：不再整句处理
        if (HAN.test(c.data)) hasHan = true;
      } else if (c.nodeType === 1) {
        if (!INLINE[c.tagName]) return null;
        hasEl = true;
      } else if (c.nodeType !== 8) return null;
    }
    return hasEl && hasHan ? kids : null;
  }

  function translateComposite(el) {
    var kids = Array.prototype.slice.call(el.childNodes);
    var els = [], s = "";
    kids.forEach(function (c) {
      if (c.nodeType === 3) s += c.data;
      else if (c.nodeType === 1) { s += String.fromCharCode(PUA0 + els.length); els.push(c); }
    });
    var key = norm(s);
    var tpl = key.replace(/[\uE000-\uE0FF]/g, function (ch) { return "{" + (ch.charCodeAt(0) - PUA0) + "}"; });
    var t = null;
    if (Object.prototype.hasOwnProperty.call(dict, tpl)) {
      t = String(dict[tpl]).replace(/\{(\d+)\}/g, function (m, k) {
        return +k < els.length ? String.fromCharCode(PUA0 + +k) : m;
      });
    } else if (els.every(function (e) { return e.tagName === "BR"; })) {
      // 只用 <br> 隔开的几句话（代码里分句拼起来的说明）：词典里没有整段，就逐句翻，
      // 别让兜底规则把整段拆成半翻半不翻
      return false;
    } else {
      t = lookup(key);
    }
    if (t == null) { miss(tpl, el); return false; }
    // 按译文重排：文字建新文本节点，占位字符放回原来的子元素
    var frag = document.createDocumentFragment(), used = {};
    var lead = /^\s/.test(s) ? " " : "", trail = /\s$/.test(s) ? " " : "";
    var pieces = (lead + t + trail).split(/([\uE000-\uE0FF])/);
    pieces.forEach(function (p) {
      if (!p) return;
      var code = p.charCodeAt(0);
      if (p.length === 1 && code >= PUA0 && code < PUA0 + els.length) {
        if (used[code]) return;
        used[code] = 1;
        frag.appendChild(els[code - PUA0]);
      } else {
        var tn = document.createTextNode(p);
        tn.__i18nT = p;
        frag.appendChild(tn);
      }
    });
    els.forEach(function (e, i) { if (!used[PUA0 + i]) frag.appendChild(e); });   // 译文漏了占位：放到最后，别丢元素
    el.__i18nC = { orig: kids, made: Array.prototype.slice.call(frag.childNodes) };
    el.textContent = "";
    el.appendChild(frag);
    return true;
  }

  function walk(el) {
    if (el.nodeType !== 1 || el.hasAttribute("data-i18n-skip") || el.isContentEditable) return;
    if (FIELD[el.tagName]) { translateAttrs(el); return; }
    if (SKIP_TAG[el.tagName]) return;
    translateAttrs(el);
    if (!el.__i18nC && compositeOf(el)) translateComposite(el);
    var kids = el.childNodes;
    for (var i = 0; i < kids.length; i++) {
      var c = kids[i];
      if (c.nodeType === 3) translateText(c);
      else if (c.nodeType === 1) walk(c);
    }
  }

  function onMutations(records) {
    if (busy) return;
    busy = true;
    try {
      for (var i = 0; i < records.length; i++) {
        var r = records[i], tgt = r.target;
        if (r.type === "characterData") {
          var pe = tgt.parentNode;
          if (pe && !skipped(pe) && tgt.data !== tgt.__i18nT) {
            if (pe.__i18nC) pe.__i18nC = null;
            translateText(tgt);
          }
        } else if (r.type === "attributes") {
          if (tgt.nodeType === 1 && !skipped(tgt, true)) translateAttrs(tgt);
        } else if (r.type === "childList") {
          if (tgt.nodeType !== 1 || skipped(tgt)) continue;
          // 整句翻译生成的节点被页面代码拿掉了：原文记录作废。只是往里插了元素（构型风格往页头
          // 时钟里插翻牌）不算，记录留着，切换语言时照样能还原
          if (tgt.__i18nC) {
            for (var k = 0; k < r.removedNodes.length; k++) {
              if (tgt.__i18nC.made.indexOf(r.removedNodes[k]) >= 0) { tgt.__i18nC = null; break; }
            }
          }
          if (compositeOf(tgt)) { walk(tgt); continue; }
          for (var j = 0; j < r.addedNodes.length; j++) {
            var a = r.addedNodes[j];
            if (!a.parentNode) continue;
            if (a.nodeType === 3) translateText(a);
            else if (a.nodeType === 1) walk(a);
          }
        }
      }
    } catch (e) {
      if (window.console) console.error("i18n", e);
    } finally {
      if (observer) observer.takeRecords();              // 丢掉自己改 DOM 产生的记录
      busy = false;
    }
  }

  function startObserver() {
    if (observer || !window.MutationObserver) return;
    observer = new MutationObserver(onMutations);
    observer.observe(document.documentElement, {
      subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ATTRS,
    });
  }
  function stopObserver() { if (observer) { observer.disconnect(); observer = null; } }

  // 把翻过的地方还原成简体原文（切换语言前先还原，再按新语言翻）
  function restore(root) {
    var stack = [root];
    while (stack.length) {
      var el = stack.pop();
      if (el.__i18nC) {
        var rec = el.__i18nC;
        el.__i18nC = null;
        // 译文还在（至少一段译文文字还挂着、都没被页面代码改过）才还原。别的脚本可能往里插了
        // 元素（构型风格往页头时钟里插翻牌），所以不要求结构一模一样：拿掉译文文字，
        // 把原来的文字节点按原顺序插回原来那些子元素之间，插进来的元素留在原处
        var mine = rec.made.filter(function (n) { return n.nodeType === 3 && n.parentNode === el; });
        if (mine.length && mine.every(function (n) { return n.data === n.__i18nT; })) {
          mine.forEach(function (n) { el.removeChild(n); });
          var ref = null;
          for (var k = rec.orig.length - 1; k >= 0; k--) {
            var o = rec.orig[k];
            if (o.nodeType !== 1) { el.insertBefore(o, ref); ref = o; }   // 文字（和注释）
            else if (o.parentNode === el) ref = o;
          }
        }
      }
      if (el.__i18nA) {
        Object.keys(el.__i18nA).forEach(function (a) {
          var r = el.__i18nA[a];
          if (el.getAttribute(a) === r.t) el.setAttribute(a, r.o);
        });
        el.__i18nA = null;
      }
      var kids = el.childNodes;
      for (var i = 0; i < kids.length; i++) {
        var c = kids[i];
        if (c.nodeType === 3) {
          if (c.__i18nO != null && c.data === c.__i18nT) c.data = c.__i18nO;
          c.__i18nO = null; c.__i18nT = null;
        } else if (c.nodeType === 1) stack.push(c);
      }
    }
  }

  function applyDocument() {
    document.documentElement.lang = cur === "zh-CN" ? "zh-CN" : cur;
    document.documentElement.setAttribute("data-lang", cur);
    if (cur === SRC || !dict) return;
    busy = true;
    try { walk(document.documentElement); } finally { busy = false; }
    if (observer) observer.takeRecords();
  }

  /* ---------- 加载词典 ---------- */
  function dictUrl(lang) { return "i18n/" + lang + ".js"; }
  function loadDict(lang, cb) {
    if (DICTS[lang] || lang === SRC) { cb(); return; }
    var s = document.createElement("script");
    s.src = dictUrl(lang);
    s.onload = function () { cb(); };
    s.onerror = function () { cb(new Error("词典加载失败：" + lang)); };
    document.head.appendChild(s);
  }

  function use(lang) {
    cur = lang;
    cache = new Map();
    if (lang === SRC) { dict = null; patterns = []; outs = null; return; }
    dict = DICTS[lang] || {};
    var c = compile(dict);
    patterns = c.patterns;
    outs = c.outs;
  }

  function setLang(lang, cb) {
    lang = valid(lang) || SRC;
    if (lang === cur && (lang === SRC || dict)) { if (cb) cb(); return; }
    loadDict(lang, function (err) {
      if (err) lang = SRC;
      stopObserver();
      if (cur !== SRC) restore(document.documentElement);
      use(lang);
      try { localStorage.setItem("ui-lang", lang); } catch (e) {}
      applyDocument();
      if (lang !== SRC) startObserver();
      listeners.forEach(function (f) { try { f(lang); } catch (e) {} });
      try { window.dispatchEvent(new CustomEvent("wwy-lang", { detail: lang })); } catch (e) {}
      if (cb) cb(err);
    });
  }

  window.WWYI18N = {
    langs: function () { return LANGS.slice(); },
    pick: pick,
    lang: function () { return cur; },
    t: translate,
    // 页面代码里拿原文做比较用：文字节点 / 元素的简体原文
    source: function (node) {
      if (!node) return "";
      if (node.nodeType === 3) return node.__i18nO != null && node.data === node.__i18nT ? node.__i18nO : node.data;
      if (node.__i18nC) return node.__i18nC.orig.map(function (c) { return c.textContent; }).join("");
      var s = "";
      node.childNodes.forEach(function (c) { s += window.WWYI18N.source(c); });
      return s;
    },
    add: function (lang, d) {
      DICTS[lang] = d;
      // 启动时同步加载的那一份：词典一到就翻整页
      if (lang === boot && cur === SRC) {
        use(lang);
        applyDocument();
        startObserver();
      }
    },
    set: setLang,
    onChange: function (f) { listeners.push(f); },
    misses: function () {
      var a = [];
      missed.forEach(function (v, k) { a.push({ text: k, n: v.n, where: v.where }); });
      return a;
    },
    _dicts: DICTS,
  };

  var boot = initialLang();
  document.documentElement.setAttribute("data-lang", boot === SRC ? SRC : boot);
  if (boot !== SRC) {
    // 同步加载：本脚本放在 body 末尾、其它界面脚本之前，词典脚本紧接着执行，开屏和界面一出来就是译文
    document.write('<script src="' + dictUrl(boot) + '"><\/script>');
  }
})();
