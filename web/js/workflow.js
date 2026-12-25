/* workflow.js —— 工作流预览：把 ComfyUI 工作流画出来看，不用开 ComfyUI（只看，不改）
 *
 *   App.workflow.open({ title, load: () => 后端返回的 {ok, view, error}, send: 发送到 ComfyUI 用的 src })
 *   App.workflow.thumb(canvas, view)      把整张图缩着画进一个小画布（图片信息页放 .json 时用）
 *
 * 数据由后端整理好（app/workflow_view.py）：位置、大小、颜色、分组、连线、每个参数的名字和值。
 * 节点上千个时 DOM 会卡，所以整张图画在一个 canvas 上，只画看得见的；点节点在右侧看完整参数，能复制。
 * 滚轮缩放、按住拖动、双击子图进去看、Esc 退回。 */
(function () {
  "use strict";
  const App = window.App;
  const $ = (s) => document.querySelector(s);

  const TITLE = 30, SLOT = 20, ROW = 24, PAD = 12;
  const FONT = '"Microsoft YaHei UI", "Segoe UI", sans-serif';
  const TYPE_COLOR = {
    MODEL: "#b39ddb", CLIP: "#ffd500", VAE: "#ff6e6e", CONDITIONING: "#ffa931", LATENT: "#ff9cf9", IMAGE: "#64b5f6",
    MASK: "#81c784", CONTROL_NET: "#00d78d", CLIP_VISION: "#a8dadc", STYLE_MODEL: "#c2ffae", UPSCALE_MODEL: "#9fd8c0",
    INT: "#8fb8a8", FLOAT: "#a8c69f", STRING: "#8fc1a9", SIGMAS: "#cdffcd", GUIDER: "#66ffff", NOISE: "#b0b0b0", SAMPLER: "#ecb4b4",
  };
  const colorOf = (t) => TYPE_COLOR[t] || "#9aa0a6";

  let view = null, path = [], cur = null, opts = {}, sel = null, hits = [], hitAt = -1;
  let cv = null, g = null, W = 0, H = 0, dpr = 1, dirty = false, token = 0;
  const cam = { x: 0, y: 0, s: 1 };       // 屏幕 = (图上坐标 - cam) * s

  /* ================= 准备一层画布 ================= */

  function prepare(scope) {
    if (scope.byId) return scope;
    scope.byId = new Map(scope.nodes.map((n) => [n.id, n]));
    const used = new Set(), out = new Map();
    scope.links.forEach((l) => { used.add(l[2] + "/" + l[3]); const k = l[0] + "/" + l[1]; out.set(k, (out.get(k) || 0) + 1); });
    scope.nodes.forEach((n) => {
      n.dot = n.type === "Reroute";
      const plain = n.inputs.filter((s) => !s.widget).length;
      n.rows = n.widgets.map(([name, value]) => ({ name, value, long: value.includes("\n") || value.length > 48 }));
      // 接了线的参数以上游传进来的为准，节点上存的是接线之前的旧值，不能照着显示
      n.inputs.forEach((s, i) => {
        if (!s.widget || !used.has(n.id + "/" + i)) return;
        const row = n.rows.find((r) => r.name === s.widget);
        if (row) Object.assign(row, { value: "← 上游", long: false, linked: true });
        else n.rows.push({ name: s.widget, value: "← 上游", linked: true });
      });
      const top = SLOT * Math.max(plain, n.outputs.length) + 8;
      const longs = n.rows.filter((r) => r.long).length, short = (n.rows.length - longs) * ROW;
      const need = top + short + longs * 44 + (n.rows.length ? 6 : 0);
      if (!n.w) n.w = 220;
      if (!n.h || (!n.dot && !n.io && n.h < need)) n.h = need;      // 存的高度不够放（老工作流、没存大小）就撑开
      const each = longs ? Math.max(44, (n.h - top - short - 6) / longs) : 0;
      let y = n.note ? 4 : top;
      n.rows.forEach((r) => { r.y = y; r.h = r.long || n.note ? (n.note ? n.h - 8 : each) : ROW; y += r.h; });
      let k = 0;
      n.inAt = n.inputs.map((s) => {
        if (s.widget) { const r = n.rows.find((x) => x.name === s.widget); return r ? r.y + Math.min(r.h, ROW) / 2 : 10; }
        return SLOT * (k++ + 0.7);
      });
      n.top = n.dot || n.bare || n.io ? 0 : TITLE;
      n.label = n.title || n.type;
      n.cw = Math.min(260, Math.max(90, n.label.length * 9 + 40));   // 折叠后的宽度
    });
    return scope;
  }

  const boxOf = (n) => (n.collapsed ? [n.x, n.y - TITLE, n.cw, TITLE] : [n.x, n.y - n.top, n.w, n.h + n.top]);
  function anchor(n, slot, isOut) {
    if (n.collapsed) return [n.x + (isOut ? n.cw : 0), n.y - TITLE / 2];
    if (n.dot) return [n.x + (isOut ? n.w : 0), n.y + n.h / 2];
    return [n.x + (isOut ? n.w : 0), n.y + (isOut ? SLOT * (slot + 0.7) : (n.inAt[slot] == null ? 10 : n.inAt[slot]))];
  }

  function bounds(scope) {
    let a = Infinity, b = Infinity, c = -Infinity, d = -Infinity;
    const add = (x, y, w, h) => { a = Math.min(a, x); b = Math.min(b, y); c = Math.max(c, x + w); d = Math.max(d, y + h); };
    scope.nodes.forEach((n) => add(...boxOf(n)));
    scope.groups.forEach((r) => add(r.x, r.y, r.w, r.h));
    return a === Infinity ? [0, 0, 1, 1] : [a, b, c - a, d - b];
  }

  /* ================= 画 ================= */

  function rgba(hex, a) {
    let h = String(hex || "").replace("#", "");
    if (h.length === 3) h = h.replace(/./g, "$&$&");
    if (!/^[0-9a-f]{6}/i.test(h)) h = "3f789e";
    return `rgba(${parseInt(h.slice(0, 2), 16)},${parseInt(h.slice(2, 4), 16)},${parseInt(h.slice(4, 6), 16)},${a})`;
  }

  function light(hex) {      // 分组名：原色往白里提，深灰、深蓝的分组在深色底上也认得出
    return rgba(hex, 1).replace(/\d+(?=,)/g, (v) => Math.round(+v + (255 - v) * 0.45));
  }

  function clip(c, text, width) {
    if (width <= 6) return "";
    if (c.measureText(text).width <= width) return text;
    let lo = 0, hi = text.length;
    while (lo < hi) { const m = (lo + hi + 1) >> 1; if (c.measureText(text.slice(0, m) + "…").width <= width) lo = m; else hi = m - 1; }
    return lo ? text.slice(0, lo) + "…" : "";
  }

  function wrap(c, text, width, maxLines) {
    const out = [];
    for (const para of text.split("\n")) {
      let line = "";
      for (const word of para.match(/[\u2e80-\uffef]|[^\s\u2e80-\uffef]+\s*|\s+/g) || [""]) {
        if (line && c.measureText(line + word).width > width) { out.push(line); line = word; if (out.length >= maxLines) return out; }
        else line += word;
        while (c.measureText(line).width > width && line.length > 1) {      // 一个词就比框宽（网址、长文件名）
          let k = line.length - 1;
          while (k > 1 && c.measureText(line.slice(0, k)).width > width) k--;
          out.push(line.slice(0, k)); line = line.slice(k);
          if (out.length >= maxLines) return out;
        }
      }
      out.push(line);
      if (out.length >= maxLines) return out;
    }
    return out;
  }

  function round(c, x, y, w, h, r) { c.beginPath(); c.roundRect(x, y, w, h, r); }

  function drawNode(c, n, s, on) {
    const [x, y, w, h] = boxOf(n), text = s > 0.32;
    c.save();
    if (n.mode) c.globalAlpha = 0.42;
    const head = n.mode === 4 ? "#5d3a78" : n.color || "#33363b", body = n.mode === 4 ? "#4a3260" : n.bg || "#2b2d31";
    if (n.dot) { round(c, x, y, w, h, 6); c.fillStyle = "#3a3d42"; c.fill(); }
    else if (n.bare) {
      c.fillStyle = "#eceee8"; c.textBaseline = "top"; c.font = `16px ${FONT}`;
      if (text) wrap(c, bareText(n), Math.max(60, w), 12).forEach((t, i) => c.fillText(t, x, y + 4 + i * 22));
    } else {
      round(c, x, y, w, h, 8); c.fillStyle = body; c.fill();
      if (n.top || n.collapsed) { round(c, x, y, w, TITLE, n.collapsed ? 8 : [8, 8, 0, 0]); c.fillStyle = head; c.fill(); }
      if (s > 0.22) {
        c.font = `600 13px ${FONT}`; c.textBaseline = "middle"; c.fillStyle = "#e6e8e2";
        if (n.top || n.collapsed) c.fillText(clip(c, (n.sub ? "▣ " : "") + n.label, w - 20), x + 10, y + TITLE / 2);
      }
    }
    if (!n.collapsed && !n.dot && !n.bare && text) drawBody(c, n, s);
    c.restore();
    if (on || n.hit) { round(c, x - 3, y - 3, w + 6, h + 6, 10); c.lineWidth = Math.max(2, 2 / s); c.strokeStyle = on ? "#ffc400" : "#5ec8ff"; c.stroke(); }
  }

  function bareText(n) {      // 纯文字标签：有的把内容写在标题里，有的存成一段 JSON
    const raw = (n.widgets[0] || [])[1] || "";
    try { const o = JSON.parse(raw); if (o && typeof o.text === "string") return o.text; } catch (e) { /* 不是 JSON */ }
    return n.title || raw || n.type;
  }

  function drawBody(c, n, s) {
    c.textBaseline = "middle"; c.font = `12px ${FONT}`;
    const half = n.outputs.length ? n.w / 2 - 18 : n.w - 26;
    n.inputs.forEach((p, i) => {
      const y = n.y + n.inAt[i];
      if (p.widget && !n.linked.has(i)) return;
      c.beginPath(); c.arc(n.x, y, 4.5, 0, 7); c.fillStyle = colorOf(p.type); c.fill();
      if (!p.widget) { c.fillStyle = "#b9bcb6"; c.fillText(clip(c, p.name, half), n.x + 12, y); }
    });
    c.textAlign = "right";
    n.outputs.forEach((p, i) => {
      const y = n.y + SLOT * (i + 0.7);
      c.beginPath(); c.arc(n.x + n.w, y, 4.5, 0, 7); c.fillStyle = colorOf(p.type); c.fill();
      c.fillStyle = "#b9bcb6"; c.fillText(clip(c, p.name, n.inputs.length ? n.w / 2 - 18 : n.w - 26), n.x + n.w - 12, y);
    });
    c.textAlign = "left";
    n.rows.forEach((r) => {
      const x = n.x + PAD, y = n.y + r.y, w = n.w - PAD * 2;
      if (r.long || n.note) {
        const h = r.h - 4;
        if (!n.note) { round(c, x, y, w, h, 4); c.fillStyle = "rgba(0,0,0,.28)"; c.fill(); }
        c.fillStyle = "#d9dbd5"; c.textBaseline = "top"; c.font = `12px ${FONT}`;
        const lines = Math.max(1, Math.floor((h - 8) / 16));
        if (!r.wrapped) r.wrapped = wrap(c, r.value, w - 14, lines);
        r.wrapped.forEach((t, i) => c.fillText(t, x + 7, y + 6 + i * 16));
        c.textBaseline = "middle";
        return;
      }
      round(c, x, y + 2, w, ROW - 4, 9); c.fillStyle = "rgba(0,0,0,.28)"; c.fill();
      c.fillStyle = "#8f938c"; const name = clip(c, r.name, r.value ? w * 0.52 : w - 16); c.fillText(name, x + 8, y + ROW / 2);
      c.fillStyle = r.linked ? "#8f938c" : "#e2e4de"; c.textAlign = "right";
      c.fillText(clip(c, r.value, w - 26 - c.measureText(name).width), x + w - 8, y + ROW / 2);
      c.textAlign = "left";
    });
  }

  function drawLink(c, scope, l, s, strong) {
    const a = scope.byId.get(l[0]), b = scope.byId.get(l[2]);
    if (!a || !b) return;
    const pts = [anchor(a, l[1], true), ...(l[5] || []), anchor(b, l[3], false)];
    c.beginPath(); c.moveTo(...pts[0]);
    for (let i = 1; i < pts.length; i++) {
      const [x0, y0] = pts[i - 1], [x1, y1] = pts[i], k = Math.min(160, Math.max(24, Math.hypot(x1 - x0, y1 - y0) * 0.25));
      c.bezierCurveTo(x0 + k, y0, x1 - k, y1, x1, y1);
    }
    c.strokeStyle = colorOf(l[4] === "*" ? (a.outputs[l[1]] || {}).type : l[4]);
    c.globalAlpha = strong ? 1 : (a.mode || b.mode ? 0.22 : (sel ? 0.35 : 0.72));
    c.lineWidth = Math.max(strong ? 3.5 : 2, (strong ? 1.8 : 0.7) / s);
    c.stroke();
    c.globalAlpha = 1;
  }

  /* 把 scope 画到画布上；view0 = 可见范围（图上坐标），看不见的跳过 */
  function paint(c, scope, s, view0) {
    const see = (x, y, w, h) => x < view0[2] && y < view0[3] && x + w > view0[0] && y + h > view0[1];
    if (!scope.nodes.length || !scope.nodes[0].linked) {
      scope.nodes.forEach((n) => { n.linked = new Set(); });
      scope.links.forEach((l) => scope.byId.get(l[2]).linked.add(l[3]));
    }
    scope.groups.forEach((r) => {
      if (!see(r.x, r.y, r.w, r.h)) return;
      c.fillStyle = rgba(r.color, 0.16); c.strokeStyle = rgba(r.color, 0.55); c.lineWidth = Math.max(1, 1 / s);
      round(c, r.x, r.y, r.w, r.h, 6); c.fill(); c.stroke();
    });
    scope.links.forEach((l) => {
      const a = scope.byId.get(l[0]), b = scope.byId.get(l[2]);
      const x0 = Math.min(a.x, b.x) - 200, y0 = Math.min(a.y, b.y) - 200;
      if (l[5] || see(x0, y0, Math.max(a.x + a.w, b.x + b.w) + 200 - x0, Math.max(a.y + a.h, b.y + b.h) + 200 - y0)) {
        if (!sel || (l[0] !== sel.id && l[2] !== sel.id)) drawLink(c, scope, l, s, false);
      }
    });
    scope.nodes.forEach((n) => { if (see(...boxOf(n))) drawNode(c, n, s, n === sel); });
    if (sel) {      // 选中的节点连着谁：线画在别的节点上面，自己再盖回最上面，参数不被线挡住
      scope.links.forEach((l) => { if (l[0] === sel.id || l[2] === sel.id) drawLink(c, scope, l, s, true); });
      drawNode(c, sel, s, true);
    }
    c.textBaseline = "top";
    scope.groups.forEach((r) => {
      if (!see(r.x, r.y, r.w, r.h)) return;
      const size = Math.min(Math.max(r.font, 13 / s), 90, Math.max(r.font, r.h * 0.3));   // 缩小看全图时分组名还能认
      c.font = `700 ${size}px ${FONT}`; c.fillStyle = light(r.color);
      c.save(); c.shadowColor = "rgba(0,0,0,.8)"; c.shadowBlur = 6; c.fillText(clip(c, r.title, r.w - 12), r.x + 8, r.y + 6); c.restore();
    });
  }

  function redraw() {
    if (dirty) return;
    dirty = true;
    requestAnimationFrame(() => {
      dirty = false;
      if (!cur || $("#wf-view").hidden) return;
      g.setTransform(dpr, 0, 0, dpr, 0, 0);
      g.fillStyle = "#17181b"; g.fillRect(0, 0, W, H);
      const step = 40 * cam.s * (cam.s < 0.35 ? 5 : 1);
      g.fillStyle = "rgba(255,255,255,.07)";
      for (let x = ((-cam.x * cam.s) % step + step) % step; x < W; x += step)
        for (let y = ((-cam.y * cam.s) % step + step) % step; y < H; y += step) g.fillRect(x, y, 1.4, 1.4);
      g.setTransform(dpr * cam.s, 0, 0, dpr * cam.s, -cam.x * cam.s * dpr, -cam.y * cam.s * dpr);
      paint(g, cur, cam.s, [cam.x, cam.y, cam.x + W / cam.s, cam.y + H / cam.s]);
      $("#wf-pct").textContent = Math.round(cam.s * 100) + "%";
    });
  }

  /* ================= 镜头 ================= */

  function resize() {
    const r = $("#wf-stage").getBoundingClientRect();
    dpr = Math.min(3, window.devicePixelRatio || 1);
    W = r.width; H = r.height;
    cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr);
    redraw();
  }

  function fit() {
    const [x, y, w, h] = bounds(cur);
    cam.s = Math.min(1.2, Math.max(0.02, Math.min(W / (w + 80), H / (h + 80))));
    cam.x = x + w / 2 - W / 2 / cam.s; cam.y = y + h / 2 - H / 2 / cam.s;
    redraw();
  }

  function zoom(k, px, py) {
    if (px == null) { px = W / 2; py = H / 2; }
    const s = Math.min(4, Math.max(0.02, cam.s * k));
    cam.x += px / cam.s - px / s; cam.y += py / cam.s - py / s; cam.s = s;
    redraw();
  }

  function focusNode(n) {
    const [x, y, w, h] = boxOf(n);
    cam.s = Math.min(1.2, Math.max(cam.s, 0.7, Math.min(1, H / (h + 120))));
    cam.x = x + w / 2 - W / 2 / cam.s; cam.y = y + h / 2 - H / 2 / cam.s;
    select(n);
  }

  function nodeAt(px, py) {
    const x = cam.x + px / cam.s, y = cam.y + py / cam.s;
    for (let i = cur.nodes.length - 1; i >= 0; i--) {
      const [a, b, w, h] = boxOf(cur.nodes[i]);
      if (x >= a && y >= b && x <= a + w && y <= b + h) return cur.nodes[i];
    }
    return null;
  }

  /* ================= 子图 / 选中 / 查找 ================= */

  function enter(uid) {
    const scope = view.scopes[uid];
    if (!scope) return;
    if (uid) path.push(uid); else path = [];
    show();
  }

  function show() {
    cur = prepare(view.scopes[path.length ? path[path.length - 1] : ""]);
    $("#wf-find").value = "";
    select(null); renderPath(); find(false); fit();
  }

  function renderPath() {
    const box = $("#wf-path");
    box.hidden = !path.length;
    box.innerHTML = ["", ...path].map((u, i) => {
      const name = u ? view.scopes[u].title || "子图" : "最外层";
      return i === path.length ? `<b>${App.esc(name)}</b>` : `<button class="btn btn-xs" data-up="${i}">${App.esc(name)}</button><span>›</span>`;
    }).join("");
  }

  function select(n) {
    sel = n && !n.io ? n : null;
    const box = $("#wf-side"), was = box.hidden;
    box.hidden = !sel;
    if (sel) renderSide(sel);
    if (was !== box.hidden) resize();
    if (sel) {       // 侧栏弹出来别把刚点的节点盖住：往左让一点
      const [x, , w] = boxOf(sel), over = (x + w - cam.x) * cam.s + 24 - W;
      if (over > 0) cam.x += Math.min(over, Math.max(0, (x - cam.x) * cam.s - 24)) / cam.s;
    }
    redraw();
  }

  function renderSide(n) {
    const link = (id) => { const x = cur.byId.get(id); return x ? `<button class="wf-jump" data-go="${App.esc(id)}">${App.esc(x.label)}</button>` : ""; };
    const ins = cur.links.filter((l) => l[2] === n.id), outs = cur.links.filter((l) => l[0] === n.id);
    const fed = new Set(n.rows.filter((r) => r.linked).map((r) => r.name));
    const off = n.mode === 4 ? "已绕过，这个节点不起作用" : n.mode === 2 ? "已静音，这个节点不运行" : "";
    $("#wf-side").innerHTML =
      `<div class="wf-side-head"><b>${App.esc(n.label)}</b><button class="btn btn-xs" data-side-close>关闭</button></div>` +
      `<div class="wf-side-type">${App.esc(n.type)} · #${App.esc(n.id)}</div>` +
      (off ? `<div class="wf-off">${off}</div>` : "") +
      (n.sub ? `<button class="btn btn-sm btn-accent" data-enter>进入子图</button>` : "") +
      (n.widgets.length ? `<div class="wf-sect">${n.note ? "内容" : "参数"}</div>` + n.widgets.map(([k, v], i) =>
        fed.has(k) ? `<div class="wf-kv fed"><span>${App.esc(k)}</span><em>由上游节点传入</em></div>`
          : `<div class="wf-kv${v.length > 48 || v.includes("\n") ? " long" : ""}"><span>${App.esc(k)}</span><button class="btn btn-xs" data-copy="${i}">复制</button><em>${App.esc(v)}</em></div>`).join("") : "") +
      (ins.length ? `<div class="wf-sect">输入来自</div>` + ins.map((l) =>
        `<div class="wf-io"><i style="background:${colorOf(l[4])}"></i><span>${App.esc((n.inputs[l[3]] || {}).name)}</span>${link(l[0])}</div>`).join("") : "") +
      (outs.length ? `<div class="wf-sect">输出接到</div>` + outs.map((l) =>
        `<div class="wf-io"><i style="background:${colorOf(l[4])}"></i><span>${App.esc((n.outputs[l[1]] || {}).name)}</span>${link(l[2])}</div>`).join("") : "");
    $("#wf-side").scrollTop = 0;
  }

  function find(jump) {
    const q = $("#wf-find").value.trim().toLowerCase();
    cur.nodes.forEach((n) => { n.hit = false; });
    const next = !q ? [] : cur.nodes.filter((n) => !n.io &&
      (n.label + "\n" + n.type + "\n#" + n.id + "\n" + n.widgets.map((w) => w[0] + " " + w[1]).join("\n")).toLowerCase().includes(q));
    next.forEach((n) => { n.hit = true; });
    if (jump && next.length) {
      hitAt = next.length === hits.length && next[0] === hits[0] ? (hitAt + 1) % next.length : 0;
      focusNode(next[hitAt]);
    }
    hits = next;
    if (!jump) hitAt = -1;
    $("#wf-found").textContent = !q ? "" : next.length ? (hitAt >= 0 ? `${hitAt + 1} / ${next.length}` : `${next.length} 个`) : "没找到";
    redraw();
  }

  /* ================= 打开 / 关闭 ================= */

  async function open(o) {
    const my = ++token;
    opts = o;
    view = cur = null; path = []; sel = null; hits = []; hitAt = -1;
    $("#wf-title").textContent = o.title || "工作流";
    $("#wf-stat").textContent = "正在读取…";
    $("#wf-find").value = ""; $("#wf-found").textContent = "";
    $("#wf-path").hidden = true; $("#wf-side").hidden = true;
    $("#wf-send").hidden = !o.send || !!App.remote;
    $("#wf-view").hidden = false;
    resize();
    g.setTransform(1, 0, 0, 1, 0, 0); g.fillStyle = "#17181b"; g.fillRect(0, 0, cv.width, cv.height);
    let r;
    try { r = await o.load(); } catch (e) { r = { ok: false, error: e.message }; }
    if (my !== token || $("#wf-view").hidden) return;
    if (!r || !r.ok) { close(); App.toast((r && r.error) || "读取工作流失败", "error", 6000); return; }
    view = r.view;
    const st = view.stats;
    $("#wf-stat").textContent = [`${st.nodes} 个节点`, st.off ? `${st.off} 个没启用` : "", st.subgraphs ? `${st.subgraphs} 个子图` : ""].filter(Boolean).join(" · ");
    $("#wf-auto").hidden = !view.auto;
    show();
  }

  function close() {
    token++;
    $("#wf-view").hidden = true;
    view = cur = sel = null;
  }

  function back() {      // Esc：查找框 → 选中 → 上一层 → 关掉
    if (sel) select(null);
    else if (path.length) { path.pop(); show(); }
    else close();
  }

  function thumb(canvas, v) {
    const scope = prepare(v.scopes[""]), c = canvas.getContext("2d");
    const [x, y, w, h] = bounds(scope), s = Math.min(canvas.width / (w + 80), canvas.height / (h + 80));
    const keep = sel; sel = null;
    c.fillStyle = "#17181b"; c.fillRect(0, 0, canvas.width, canvas.height);
    const ox = x + w / 2 - canvas.width / 2 / s, oy = y + h / 2 - canvas.height / 2 / s;
    c.setTransform(s, 0, 0, s, -ox * s, -oy * s);
    paint(c, scope, s, [ox, oy, ox + canvas.width / s, oy + canvas.height / s]);
    sel = keep;
  }

  function bind() {
    cv = $("#wf-canvas"); g = cv.getContext("2d");
    const stage = $("#wf-stage"), at = (e) => { const r = cv.getBoundingClientRect(); return [e.clientX - r.left, e.clientY - r.top]; };
    stage.addEventListener("wheel", (e) => { e.preventDefault(); if (cur) zoom(Math.exp(-Math.sign(e.deltaY) * 0.18), ...at(e)); }, { passive: false });
    let pan = null;
    cv.addEventListener("pointerdown", (e) => {
      if (!cur || e.button > 1) return;
      pan = { x: e.clientX, y: e.clientY, cx: cam.x, cy: cam.y, moved: false };
      cv.setPointerCapture(e.pointerId); stage.classList.add("panning");
    });
    cv.addEventListener("pointermove", (e) => {
      if (!pan || !cur) return;
      const dx = e.clientX - pan.x, dy = e.clientY - pan.y;
      if (Math.abs(dx) + Math.abs(dy) > 4) pan.moved = true;
      cam.x = pan.cx - dx / cam.s; cam.y = pan.cy - dy / cam.s;
      redraw();
    });
    const up = (e) => {
      const p = pan; pan = null; stage.classList.remove("panning");
      if (p && !p.moved && cur && e.type === "pointerup") select(nodeAt(...at(e)));
    };
    cv.addEventListener("pointerup", up);
    cv.addEventListener("pointercancel", up);
    cv.addEventListener("dblclick", (e) => { const n = cur && nodeAt(...at(e)); if (n && n.sub) enter(n.sub); else if (n) focusNode(n); });
    $("#wf-side").addEventListener("click", (e) => {
      const b = e.target.closest("button");
      if (!b || !sel) return;
      if (b.dataset.copy != null) App.copy(sel.widgets[+b.dataset.copy][1], "已复制");
      else if (b.dataset.go != null) { const n = cur.byId.get(b.dataset.go); if (n) focusNode(n); }
      else if ("enter" in b.dataset) enter(sel.sub);
      else if ("sideClose" in b.dataset) select(null);
    });
    $("#wf-path").addEventListener("click", (e) => {
      const b = e.target.closest("[data-up]");
      if (b) { path = path.slice(0, +b.dataset.up); show(); }
    });
    $("#wf-find").addEventListener("input", () => cur && find(false));
    $("#wf-find").addEventListener("keydown", (e) => { if (e.key === "Enter" && cur) find(true); });
    $("#wf-fit").addEventListener("click", () => cur && fit());
    $("#wf-in").addEventListener("click", () => cur && zoom(1.25));
    $("#wf-out").addEventListener("click", () => cur && zoom(1 / 1.25));
    $("#wf-send").addEventListener("click", (e) => opts.send && App.sendTo("comfy", opts.send, e.currentTarget));
    $("#wf-close").addEventListener("click", close);
    window.addEventListener("resize", () => { if (cur) resize(); });
    // 捕获阶段拦下来：底下输出管理 / 图片信息页的快捷键不跟着动
    document.addEventListener("keydown", (e) => {
      if ($("#wf-view").hidden || !$("#modal-mask").hidden) return;
      const input = $("#wf-find"), typing = document.activeElement === input;
      if (e.key === "Escape") {
        e.preventDefault();
        if (typing && input.value) { input.value = ""; if (cur) find(false); } else back();
      } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "f") { e.preventDefault(); input.focus(); }
      else if (e.target.closest && e.target.closest("#wf-view")) return;      // 打字、按钮上的回车照常
      e.stopPropagation();
    }, true);
  }

  bind();
  App.workflow = { open, thumb };
})();
