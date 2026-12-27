/* settings.js — 「高级选项」页（按实例分别设置）+「启动器设置」页（全局） */
(function () {
  "use strict";
  const App = window.App;
  const $ = (s) => document.querySelector(s);
  const $$ = (s) => Array.from(document.querySelectorAll(s));

  let schema = null;
  let building = false; // 重建下拉期间不触发 change 保存

  /* 高级选项页正在编辑哪个实例（可以不是「当前实例」） */
  let editIid = "";
  let editCfg = {};       // 正在编辑的实例的配置（全局键 + 该实例的实例键）

  // ComfyUI 的显存/精度参数跟新版 Neo 同名，共用一套下拉
  function isNeo2() { return editCfg.webui_branch === "neo2" || editCfg.webui_branch === "comfyui"; }
  function isNeo() { return editCfg.webui_branch === "neo" || editCfg.webui_branch === "neo2"; }

  function controlValue(el) {
    return el.type === "checkbox" ? el.checked : el.value;
  }

  function fillSelect(el, items, cfgKey) {
    el.innerHTML = "";
    (items || []).forEach((it) => {
      const o = document.createElement("option");
      o.value = it.key;
      o.textContent = it.label;
      el.appendChild(o);
    });
    const v = editCfg[cfgKey];
    el.value = v != null ? String(v) : (items[0] ? items[0].key : "");
    if (el.selectedIndex < 0 && items.length) el.selectedIndex = 0;
  }

  function rebuildBranchDependent() {
    building = true;
    try {
      const neo2 = isNeo2();
      const comfy = editCfg.webui_branch === "comfyui";
      fillSelect($("#s-vram"), comfy ? schema.vram_comfy : (neo2 ? schema.vram_neo2 : schema.vram_legacy), "vram_mode");
      fillSelect($("#s-precision"), neo2 ? schema.precision_neo2 : schema.precision_legacy, "precision_mode");
      if (neo2) {
        fillSelect($("#s-unet"), schema.unet_neo2, "unet_precision");
        fillSelect($("#s-vae"), schema.vae_neo2, "vae_precision");
        fillSelect($("#s-textenc"), schema.text_enc_neo2, "text_enc_precision");
        fillSelect($("#s-attention"), schema.attention_neo2, "attention_impl");
      }
      // 分支显隐
      $$("[data-branch-show]").forEach((el) => {
        el.style.display = el.dataset.branchShow.split(",").includes(editCfg.webui_branch) ? "" : "none";
      });
      $$("[data-branch-hide]").forEach((el) => {
        el.style.display = el.dataset.branchHide.split(",").includes(editCfg.webui_branch) ? "none" : "";
      });
      $$("[data-branch-neo]").forEach((el) => {
        el.style.display = isNeo() ? "" : "none";
      });
    } finally {
      building = false;
    }
  }

  /* ---------- 高级选项页：按实例加载 / 保存 ---------- */
  function fillControls() {
    $$("#page-settings [data-cfg]").forEach((el) => {
      const v = editCfg[el.dataset.cfg];
      if (el.type === "checkbox") el.checked = !!v;
      else el.value = v == null ? "" : String(v);
    });
  }

  /* 仙宫云模式：这一页改的是云端当前实例的启动配置，读写走 cloud_request；本地实例和侧栏的「当前实例」都不动 */
  function cloudTarget() {
    const t = App.cloud && App.cloud.configTarget && App.cloud.configTarget();
    return t && t.iid ? t : null;
  }
  function cfgGet(iid) {
    const c = cloudTarget();
    return c ? App.api.cloud_request("config_get", { iid: c.iid }) : App.api.instance_config_get(iid);
  }
  async function cfgUpdate(iid, values) {
    const c = cloudTarget();
    // 仙宫云模式下没有选中实例（刚被移除）：不能退回去改本机的实例
    if (!c && App.cloud?.enabled?.()) return { ok: false, error: "请先选择仙宫云实例" };
    if (!c) return App.api.instance_config_update(iid, values);
    const r = await App.api.cloud_request("config_update", { iid: c.iid, values });
    App.cloud.configSaved && App.cloud.configSaved(c.iid, r);
    return r;
  }
  function tuningGet(iid) {
    const c = cloudTarget();
    return c ? App.api.cloud_request("tuning", { iid: c.iid }) : App.api.launch_tuning(iid);
  }

  function editingIsActive() { return !cloudTarget() && editIid && editIid === App.instances.active; }

  function syncSelector() {
    const card = $("#s-instance-card");
    const sel = $("#s-instance");
    const ins = App.instances || {};
    const list = ins.instances || [];
    card.hidden = !ins.multi;
    sel.innerHTML = list.map((i) =>
      `<option value="${App.esc(i.id)}">${App.esc(i.name)} · ${App.esc(i.kind_label)}</option>`).join("");
    if (!list.find((i) => i.id === editIid)) editIid = ins.active || (list[0] && list[0].id) || "";
    sel.value = editIid;
    const cur = list.find((i) => i.id === editIid);
    $("#s-instance-hint").textContent = cur
      ? (editingIsActive()
        ? `正在设置「${cur.name}」——这就是当前实例，改动保存后立即生效`
        : `正在设置「${cur.name}」——不是当前实例，改动只存到它名下，下次启动它时生效`)
      : "";
  }

  let loadTurn = 0;       // 切得快时先发的请求可能后回来：只认最后一次

  async function loadInstance() {
    const turn = ++loadTurn;
    const cloud = cloudTarget();
    if (cloud) {
      // 后端还没有 config_get：云端模式退回旧的「目录、端口与启动参数」表单
      let r = null;
      try { r = await cfgGet(cloud.iid); } catch (e) { r = null; }
      if (turn !== loadTurn) return;
      const ok = !!(r && r.ok !== false && r.config);
      App.cloud.configSupported && App.cloud.configSupported(ok, cloud.iid, r);
      if (!ok) return;
      editCfg = r.config;
    } else if (!editIid) return;
    else try {
      const r = await cfgGet(editIid);
      if (turn !== loadTurn) return;
      if (!r || r.ok === false) return;
      editCfg = r.config || {};
    } catch (e) {
      if (turn !== loadTurn) return;
      // 后端太老没有这个接口时退化为当前实例配置（单实例场景无感知）
      editCfg = App.cfg || {};
    }
    building = true;
    try {
      fillControls();
      $("#s-branch").value = editCfg.webui_branch || "neo2";
      ["#s-c-triton", "#s-smart"].forEach((q) => { if (!$(q).value) $(q).value = "auto"; });   // 旧配置里没有这一项
    } finally {
      building = false;
    }
    rebuildBranchDependent();
    loadTorch();
    await loadTuning();
  }

  /* ---------- 降速提示条 +「自定义追加参数」快捷预设 ---------- */
  let extraPresets = [];

  function extraTokens() { return ($("#s-extra").value || "").trim().split(/\s+/).filter(Boolean); }

  // 预设可以带值（--preview-method auto）：参数名在就算开着
  function presetOn(arg) { return extraTokens().includes(arg.split(" ")[0]); }

  // 从参数列表里拿掉某个参数，连同它后面跟着的值
  function withoutArg(tokens, arg) {
    const i = tokens.indexOf(arg.split(" ")[0]);
    if (i < 0) return tokens;
    let n = 1;
    while (i + n < tokens.length && !tokens[i + n].startsWith("--")) n++;
    return tokens.slice(0, i).concat(tokens.slice(i + n));
  }

  function syncChips() {
    $$("#s-extra-chips .arg-chip").forEach((b) => b.classList.toggle("on", presetOn(b.dataset.arg)));
  }

  function renderChips() {
    const box = $("#s-extra-chips");
    box.innerHTML = extraPresets.map((p) =>
      `<button type="button" class="arg-chip" data-arg="${App.esc(p.arg)}" title="${App.esc(p.title)}">${App.esc(p.label)}<code>${App.esc(p.arg)}</code></button>`).join("");
    box.hidden = $("#s-extra-chips-hint").hidden = !extraPresets.length;
    syncChips();
  }

  async function toggleChip(arg) {
    const el = $("#s-extra");
    const tokens = extraTokens();
    el.value = (presetOn(arg) ? withoutArg(tokens, arg) : tokens.concat(arg.split(" "))).join(" ");
    syncChips();
    await saveKey(el);
    await loadTuning();
  }

  function renderTuning(hints) {
    $("#s-tune").hidden = !hints.length;
    $("#s-tune-list").innerHTML = hints.map((h, i) =>
      `<div class="tune-row"><span>${App.esc(h.text)}</span><button type="button" class="btn btn-xs" data-tune="${i}">${App.esc(h.fix_label)}</button></div>`).join("");
    $$("#s-tune-list [data-tune]").forEach((b) => b.addEventListener("click", async () => {
      const h = hints[+b.dataset.tune];
      const r = await cfgUpdate(editIid, h.fix);
      if (r && r.ok === false) { App.toast(r.error || "配置保存失败", "error"); return; }
      if (r && r.cmd_args != null && editingIsActive()) App.refreshCmdPreview(r.cmd_args);
      await loadInstance();
    }));
  }

  async function loadTuning() {
    const turn = loadTurn;
    let r = null;
    try { r = await tuningGet(editIid); } catch (e) { r = null; }   // 后端太老没有这个接口：两块都不显示
    if (turn !== loadTurn) return;
    const ok = r && r.ok !== false;
    extraPresets = ok ? (r.presets || []) : [];
    renderChips();
    renderTuning(ok ? (r.hints || []) : []);
    $("#s-sets").hidden = !(ok && r.sets);      // 仙宫云的实例不在本机，没法按本机显卡给推荐
    const unknown = ok ? (r.unknown || []) : [];
    $("#s-extra-unknown").hidden = !unknown.length;
    $("#s-extra-unknown").textContent = unknown.length
      ? `这个版本不认识这些参数，加上会启动失败：${unknown.join("  ")}` : "";
    $("#s-set-undo").hidden = !(undoSet && undoSet.iid === editIid && !cloudTarget());
  }

  /* ---------- torch 版本（ComfyUI）：CUDA 12 版换成 CUDA 13 版，换完留着旧版 ---------- */
  const TORCH_ASK = {
    upgrade: ["换成 CUDA 13 版", (t) => `把这个环境的 torch 从 ${t.version} 换成 CUDA 13 版，要下载约 2 GB。\n\n` +
      "旧版会先留着：装完会用显卡试算一次，不能用就自动换回来；能用但你觉得不好，也可以在这里换回去。\n\n模型、插件、图片都不受影响。", "开始更换"],
    revert: ["换回旧版", (t) => `换回 torch ${t.old}，新装的 ${t.version} 会删掉。`, "换回旧版"],
    clean: ["删掉旧版", (t) => `删掉留着的 torch ${t.old}，腾出约 ${t.gb} GB。删了就不能一键换回去了。`, "删掉"],
  };

  async function loadTorch() {
    const iid = editIid;
    let t = null;
    if (!cloudTarget() && App.api.torch_status) {
      try { const r = await App.api.torch_status(iid); t = r && r.ok !== false ? r.torch : null; } catch (e) { t = null; }
      if (iid !== editIid || cloudTarget()) return;
    }
    $("#s-torch").hidden = !t;
    if (!t) return;
    $("#s-torch-ver").textContent = t.version;
    $("#s-torch-text").textContent = t.state === "upgraded"
      ? `已换成 CUDA 13 版。旧版 ${t.old} 还留着，占约 ${t.gb} GB；用着没问题就可以删掉。`
      : t.state === "driver"
        ? `这是 CUDA 12 版，跑 int8 / ConvRot 等量化模型会慢一截。换成 CUDA 13 版之前，要先把显卡驱动升级到 ${t.need} 以上。`
        : "这是 CUDA 12 版，跑 int8 / ConvRot 等量化模型会慢一截（RTX 4090 D 实测：MOSS int8 每张 9.1 秒，换成 CUDA 13 版后 6.1 秒）。";
    const btns = t.state === "upgraded" ? [["revert", "换回旧版"], ["clean", "删掉旧版"]] : t.state === "old" ? [["upgrade", "一键换成 CUDA 13 版"]] : [];
    const box = $("#s-torch-btns");
    box.innerHTML = btns.map(([id, label]) => `<button type="button" class="btn btn-xs" data-torch="${id}">${label}</button>`).join("");
    box.querySelectorAll("[data-torch]").forEach((b) => b.addEventListener("click", () => torchAction(iid, b.dataset.torch, t)));
  }

  async function torchAction(iid, action, t) {
    const [title, text, okLabel] = TORCH_ASK[action];
    if (!(await App.confirm(title, text(t), okLabel, action === "clean")) || iid !== editIid) return;
    let r = null;
    try { r = await App.api.torch_action(iid, action); } catch (e) { r = { ok: false, error: e.message }; }
    if (!r || r.ok === false) { App.toast((r && r.error) || "没能开始", "error", 6000); return; }
    if (action === "upgrade") App.showPage("deploy");     // 下载进度和日志都在那一页
  }

  /* ---------- 应用推荐参数 / 恢复默认参数 ---------- */
  let undoSet = null;       // 上一次点按钮之前的值：{iid, values}

  const argLines = (list) => list.map((a) => `<code>${App.esc(a)}</code>`).join("<br>");

  async function applySet(kind) {
    const iid = editIid;
    let r = null;
    try { r = await tuningGet(iid); } catch (e) { r = null; }
    const set = r && r.ok !== false && r.sets && r.sets[kind];
    if (!set) { App.toast((r && r.error) || "读取启动参数失败", "error"); return; }
    if (!Object.keys(set.changes).length) {
      App.toast(kind === "recommended" ? "已经是推荐参数了" : "已经是默认参数了", "ok");
      return;
    }
    const parts = [`<p>${kind === "recommended"
      ? "改掉会拖慢出图的设置，加上适合你这台电脑的加速参数。你加的其他参数不动。"
      : "性能参数全部回到刚装好的样子，由启动器自动判断。端口、模型路径、登录这些不动。"}</p>`];
    if (set.added.length) parts.push(`<p>会加上：</p><p>${argLines(set.added)}</p>`);
    if (set.removed.length) parts.push(`<p>会去掉：</p><p>${argLines(set.removed)}</p>`);
    const v = await App.modal(kind === "recommended" ? "应用推荐参数" : "恢复默认参数", parts.join(""), [
      { id: "ok", label: "确定", kind: "primary" }, { id: "cancel", label: "取消" }]);
    if (v !== "ok" || iid !== editIid) return;
    const before = {};
    Object.keys(set.changes).forEach((k) => { before[k] = editCfg[k] == null ? null : editCfg[k]; });
    if (await writeSet(iid, set.changes)) {
      undoSet = { iid, values: before };
      await loadInstance();
      App.toast("已保存，下次启动生效", "ok");
    }
  }

  async function writeSet(iid, values) {
    const r = await cfgUpdate(iid, values);
    if (r && r.ok === false) { App.toast(r.error || "配置保存失败", "error"); return false; }
    if (editingIsActive()) {
      Object.assign(App.cfg, values);
      if (r && r.cmd_args != null) App.refreshCmdPreview(r.cmd_args);
    }
    return true;
  }

  async function undoLastSet() {
    const u = undoSet;
    if (!u || u.iid !== editIid) return;
    if (await writeSet(u.iid, u.values)) {
      undoSet = null;
      await loadInstance();
      App.toast("已撤销", "ok");
    }
  }

  async function saveKey(el) {
    const key = el.dataset.cfg;
    const val = controlValue(el);
    undoSet = null;               // 又手动改过了，撤销回去会盖掉这次的修改
    editCfg[key] = val;
    if (editingIsActive()) App.cfg[key] = val;
    try {
      const r = await cfgUpdate(editIid, { [key]: val });
      if (r && r.ok === false) { App.toast(r.error || "配置保存失败", "error"); return; }
      // 选的分支和目录不是一类（ComfyUI 目录选了 Forge，或反过来）：后端已按目录改回
      if (r && r.kind_fixed) {
        editCfg.webui_branch = r.webui_branch;
        if (editingIsActive()) App.cfg.webui_branch = r.webui_branch;
        building = true;
        try { $("#s-branch").value = r.webui_branch; } finally { building = false; }
        rebuildBranchDependent();
        App.toast(`这个实例的目录是 ${r.kind_label}，分支只能选同类的，已按目录改回`, "error", 5000);
      }
      // 改的是当前实例才刷新启动页的参数预览；改别的实例不动预览
      if (r && r.cmd_args != null && editingIsActive()) App.refreshCmdPreview(r.cmd_args);
    } catch (e) {
      console.error(e);
      App.toast("配置保存失败：" + e.message, "error");
    }
  }

  /* ---------- 启动器设置页：镜像检测 ---------- */
  async function redetectMirror() {
    const el = $("#s-mirror-status");
    el.dataset.status = "";
    el.textContent = "正在检测网络环境…";
    try { await App.api.redetect_network(); } // 结果走 settings/mirror_status 事件
    catch (e) { el.textContent = "检测失败：" + e.message; el.dataset.status = "bad"; }
  }

  /* ---------- 启动器设置页：打开网页用的浏览器（全局） ---------- */
  const Browser = {
    state: null,

    status(text, status) {
      const el = $("#s-browser-status");
      el.textContent = text || "";
      el.dataset.status = status || "";
    },

    // 下拉框的值：system / embedded / path:<exe> / pick（弹文件框自己选）
    render(r) {
      this.state = r;
      const sel = $("#s-browser");
      const list = (r.browsers || []).slice();
      const cur = r.path || "";
      if (cur && !list.some((b) => b.path.toLowerCase() === cur.toLowerCase())) {
        list.push({ name: cur.split(/[\\/]/).pop(), path: cur });
      }
      const opt = (value, text, disabled) =>
        `<option value="${App.esc(value)}"${disabled ? " disabled" : ""}>${App.esc(text)}</option>`;
      sel.innerHTML = opt("system", "系统默认浏览器")
        + opt("embedded", "启动器内置浏览器" + (r.embedded_ok ? "" : "（这台电脑不支持）"), !r.embedded_ok)
        + list.map((b) => opt("path:" + b.path, "指定浏览器：" + b.name)).join("")
        + opt("pick", "指定浏览器：自己选 exe 文件…");
      sel.value = r.mode === "custom" && cur ? "path:" + cur : (r.mode === "embedded" ? "embedded" : "system");
      if (!sel.value) sel.value = "system";
      this.status(r.status, r.mode !== r.effective ? "warn" : (r.mode === "system" ? "" : "ok"));
    },

    async load(refresh) {
      try {
        const r = await App.api.page_browser_get(!!refresh);
        if (r && r.ok) this.render(r);
      } catch (e) { this.status("读取浏览器设置失败：" + e.message, "bad"); }
    },

    async change() {
      let v = $("#s-browser").value;
      try {
        if (v === "pick") {
          const p = await App.api.page_browser_pick();
          if (!p || !p.path) { if (this.state) this.render(this.state); return; }   // 取消：下拉框回到原来的选项
          v = "path:" + p.path;
        }
        const r = v.startsWith("path:")
          ? await App.api.page_browser_set("custom", v.slice(5))
          : await App.api.page_browser_set(v, "");
        if (r && r.ok === false) {
          if (this.state) this.render(this.state);
          this.status(r.error, "bad");
          return;
        }
        this.render(r);
        App.toast("已保存。正在运行的 WebUI / ComfyUI 下次启动时按新设置打开", "ok");
      } catch (e) { this.status("保存失败：" + e.message, "bad"); }
    },
  };

  /* ---------- 启动器设置页：网络代理（全局，不分实例） ---------- */
  function proxyStatus(text, status) {
    const el = $("#s-proxy-status");
    el.textContent = text || "";
    el.dataset.status = status || "";
  }

  async function loadProxy() {
    try {
      const r = await App.api.proxy_get();
      $("#s-proxy-on").checked = !!r.enabled;
      $("#s-proxy-auto").checked = r.auto !== false;
      $("#s-proxy-url").value = r.url || "";
      proxyStatus(r.status, r.using ? "ok" : "");
    } catch (e) { proxyStatus("读取代理设置失败：" + e.message, "bad"); }
  }

  async function saveProxyAuto() {
    const on = $("#s-proxy-auto").checked;
    try {
      const r = await App.api.proxy_auto_set(on);
      if (r && r.ok === false) { proxyStatus(r.error, "bad"); return; }
      proxyStatus(r.status, "");       // 检测结果稍后走 settings/proxy_status 事件
    } catch (e) { proxyStatus("保存失败：" + e.message, "bad"); }
  }

  async function saveProxy() {
    const on = $("#s-proxy-on").checked;
    try {
      const r = await App.api.proxy_set(on, $("#s-proxy-url").value);
      if (r && r.ok === false) { proxyStatus(r.error, "bad"); return; }
      if (r.url) $("#s-proxy-url").value = r.url;
      proxyStatus(r.status, r.using ? "ok" : "");
      App.toast(on ? "代理已开启。已经在运行的 WebUI / ComfyUI 重启后生效" : "代理已关闭", "ok");
    } catch (e) { proxyStatus("保存失败：" + e.message, "bad"); }
  }

  async function testProxy() {
    const btn = $("#s-proxy-test");
    const out = $("#s-proxy-result");
    btn.disabled = true;
    out.hidden = false;
    out.dataset.status = "";
    out.textContent = "正在通过代理访问 HuggingFace / GitHub / PyPI…";
    try {
      const r = await App.api.proxy_test($("#s-proxy-url").value);
      if (r && r.ok === false) { out.textContent = r.error; out.dataset.status = "bad"; return; }
      const res = r.results || [];
      out.textContent = res.map((x) => `${x.name}：${x.ok ? "通 " + x.ms + " ms" : "不通（" + x.error + "）"}`).join("　");
      const all = res.every((x) => x.ok);
      out.dataset.status = all ? "ok" : (res.some((x) => x.ok) ? "warn" : "bad");
      if (all && !$("#s-proxy-on").checked) out.textContent += "　——可以勾上「使用代理」再保存";
    } catch (e) { out.textContent = "测试失败：" + e.message; out.dataset.status = "bad"; }
    finally { btn.disabled = false; }
  }

  /* ---------- 启动器设置页：启动器自更新 ---------- */
  const Updater = {
    lastInfo: null,   // 最近一次检查结果（update_info 事件）
    busy: false,

    setStatus(text, bad) {
      const el = $("#up-status");
      el.textContent = text || "";
      el.style.color = bad ? "var(--danger, #e26060)" : "";
    },

    fillCurrent(ver, commit) {
      $("#up-current").textContent = "V" + (ver || "未知") + (commit ? "（" + commit + "）" : "");
      const side = $("#app-version");
      if (side && ver) side.textContent = "V" + ver;
    },

    // 更新内容：有更新时是比当前新的那几版，已是最新时是当前版本这一版
    renderChanges(changes, isNew) {
      const box = $("#up-changes");
      if (!box) return;
      const list = Array.isArray(changes) ? changes : [];
      box.hidden = !list.length;
      if (!list.length) { box.innerHTML = ""; return; }
      box.innerHTML =
        `<div class="up-changes-head">${isNew ? "新版本更新内容" : "当前版本更新内容"}</div>` +
        list.map((c) =>
          `<div class="up-change"><div class="up-change-title">` +
          (c.version ? `<b>V${App.esc(c.version)}</b> ` : "") + App.esc(c.title || "") +
          (c.date ? `<span class="up-change-meta">${App.esc(c.date)}</span>` : "") + `</div>` +
          ((c.items || []).length ? `<ul>${c.items.map((it) => `<li>${App.esc(it)}</li>`).join("")}</ul>` : "") +
          `</div>`).join("");
    },

    renderInfo(e) {
      this.lastInfo = e;
      this._doneSeq = this._checkSeq;  // 喂狗：结果到了，超时看门狗不再触发
      if (!e.ok) {
        $("#up-remote").textContent = "检查失败";
        this.setStatus(e.error || "检查更新失败", true);
        $("#up-do").disabled = true;
        return;
      }
      this.fillCurrent(e.current.version, e.current.commit);
      const r = e.remote || {};
      $("#up-remote").textContent =
        "V" + (r.version || "?") + (r.date ? " · " + r.date : "") + (r.message ? " · " + r.message : "");
      $("#up-do").disabled = !e.has_update;
      if (e.changes) this.renderChanges(e.changes, e.has_update);
      this.setStatus(e.has_update ? "发现新版本，点「立即更新」一键升级（配置和已下载的环境都会保留）"
                                  : "已经是最新版本");
    },

    async check(silent) {
      if (!silent) { this.setStatus("正在检查更新…"); $("#up-remote").textContent = "检查中…"; }
      // 看门狗：后端任何异常路径（事件丢失/线程死掉）都会让"正在检查"挂到天荒地老，
      // 60 秒没收到 update_info 就按失败显示，让用户能重试而不是干等
      const mySeq = (this._checkSeq = (this._checkSeq || 0) + 1);
      setTimeout(() => {
        if (this._checkSeq === mySeq && this._doneSeq !== mySeq) {
          $("#up-remote").textContent = "检查超时";
          this.setStatus("检查超时：60 秒没有收到结果，请检查网络后重试", true);
        }
      }, 60000);
      try { await App.api.launcher_check_update(); } // 结果走 launcher/update_info 事件
      catch (e) { this.setStatus("检查失败：" + e.message, true); }
    },

    async run() {
      if (this.busy) return;
      this.busy = true;
      $("#up-do").disabled = true;
      $("#up-check").disabled = true;
      $("#up-restart").hidden = true;
      const prog = App.progress($("#up-progress"));
      prog.hide();
      this.setStatus("正在更新…");
      try { await App.api.launcher_update(); } // 进度/结果走 launcher/* 事件
      catch (e) {
        this.setStatus("更新失败：" + e.message, true);
        this.busy = false;
        $("#up-do").disabled = false;
        $("#up-check").disabled = false;
      }
    },

    async restart() {
      // 正在运行的实例不用停：启动器重启后会按进程号把它们接回来（接不回来的情况后端会拦下并说明）
      const anyRunning = ((App.instances && App.instances.instances) || [])
        .some((i) => i.status && i.status.running) ||
        !!(App.state && App.state.launch && App.state.launch.running);
      const yes = await App.confirm("重启启动器", "更新已下载完成，现在重启启动器让新版本生效？" +
        (anyRunning ? "正在运行的实例不会被关掉，重启后启动器会自动把它们接回来，日志接着显示。" : ""));
      if (!yes) return;
      try {
        const r = await App.api.launcher_restart();
        if (r && r.ok === false) App.toast(r.error || "重启失败", "error");
      } catch (e) { App.toast("重启失败：" + e.message, "error"); }
    },

    init(state) {
      const lv = state.launcher || {};
      this.fillCurrent(lv.version, lv.commit);
      this.renderChanges(lv.changes, false);

      $("#up-check").addEventListener("click", () => this.check(false));
      $("#up-do").addEventListener("click", () => this.run());
      $("#up-restart").addEventListener("click", () => this.restart());

      App.on("launcher", "update_info", (e) => {
        this.renderInfo(e);
        // 启动时的静默检查：有更新就提示一次，把用户引到这个卡片
        if (e.ok && e.has_update && !this.busy) {
          App.toast("发现启动器新版本 V" + e.remote.version + "，可在 启动器设置 → 启动器更新 一键升级", "ok", 6000);
        }
      });
      App.on("launcher", "log", (e) => this.setStatus(e.text || ""));
      App.on("launcher", "update_progress", (e) => {
        App.progress($("#up-progress")).set(e.pct, e.label || "");
      });
      App.on("launcher", "update_done", (e) => {
        this.busy = false;
        $("#up-check").disabled = false;
        App.progress($("#up-progress")).hide();
        if (!e.ok) {
          this.setStatus("更新失败：" + (e.error || "未知错误"), true);
          $("#up-do").disabled = false;
          return;
        }
        this.fillCurrent(e.version, e.commit);
        $("#up-remote").textContent = "V" + e.version + "（当前）";
        this.setStatus("更新完成！新版本 V" + e.version + " 已就绪，重启启动器后生效。");
        $("#up-restart").hidden = false;
        App.toast("更新完成，重启后生效", "ok");
      });

      // 启动后自动静默检查一次（结果只填卡片 + toast，不打扰）
      this.check(true);
    },
  };

  /* =============== 高级选项（按实例） =============== */
  App.pages.settings = {
    torchChanged: () => loadTorch(),
    async init(state) {
      schema = state.settings_schema || {};

      // 分支下拉
      const branchSel = $("#s-branch");
      (state.settings_branches || []).forEach((b) => {
        const o = document.createElement("option");
        o.value = b.key;
        o.textContent = b.label;
        branchSel.appendChild(o);
      });

      // 实例选择器：选谁就在改谁（不动侧栏的「当前实例」）
      $("#s-instance").addEventListener("change", async (e) => {
        editIid = e.target.value;
        syncSelector();
        await loadInstance();
      });

      // 每个控件单独保存到「正在编辑的实例」
      $$("#page-settings [data-cfg]").forEach((el) => {
        el.addEventListener("change", async () => {
          if (building) return;
          await saveKey(el);
          // 分支变化会影响参数生成和显隐，顺手重建（core 的全局绑定不覆盖本页）
          if (el.id === "s-branch") rebuildBranchDependent();
          await loadTuning();
        });
      });
      $("#s-extra").addEventListener("input", syncChips);
      $("#s-set-recommended").addEventListener("click", () => applySet("recommended"));
      $("#s-set-default").addEventListener("click", () => applySet("default"));
      $("#s-set-undo").addEventListener("click", undoLastSet);
      $("#s-extra-chips").addEventListener("click", (e) => {
        const b = e.target.closest(".arg-chip");
        if (b) toggleChip(b.dataset.arg);
      });

      editIid = (App.state.instances && App.state.instances.active) || "";
      syncSelector();
      await loadInstance();
    },

    async onShow() {
      // 实例可能被增删/改名过，选择器和编辑目标都重新对齐一次
      if (cloudTarget()) { await loadInstance(); return; }
      syncSelector();
      await loadInstance();
    },
  };

  /* =============== 启动器设置（全局） =============== */
  let activitySeq = 0;

  function activityText(e) {
    return `${e.time || ""} [${e.level || "INFO"}] [${e.source || "app"}] ${e.message || ""}`;
  }

  function appendActivity(e) {
    if (!e || !e.seq || e.seq <= activitySeq) return;
    activitySeq = e.seq;
    const box = $("#activity-log");
    if (!box) return;
    const line = document.createElement("div");
    line.className = "activity-line" + (e.level === "ERROR" ? " activity-error" : "");
    line.textContent = activityText(e);
    box.appendChild(line);
    while (box.childElementCount > 1500) box.firstElementChild.remove();
    if ($("#activity-follow").checked) box.scrollTop = box.scrollHeight;
  }

  async function loadActivity() {
    try {
      const r = await App.api.activity_entries(activitySeq, 1000);
      if (!r || !r.ok) return;
      $("#activity-path").textContent = `日志文件：${r.path}（超过 5 MB 自动轮替；不记录输入框内容或 API Key）`;
      (r.entries || []).forEach(appendActivity);
    } catch (e) { console.error("读取详细日志失败", e); }
  }

  // 实验室：功能清单从后端来（app/lab_features.py），加新的实验功能不用改这里
  async function initLabs() {
    const box = $("#s-labs");
    if (!box) return;
    const render = (features) => {
      if (!features || !features.length) {
        box.innerHTML = '<div class="hint">现在没有在试验的功能。</div>';
        return;
      }
      box.innerHTML = features.map((f) => `
        <div class="lab-item" data-lab="${App.esc(f.key)}">
          <label class="chk-row"><input type="checkbox" data-lab-toggle${f.on ? " checked" : ""}><i></i>
            <span><b>${App.esc(f.title)}</b>${App.esc(f.summary)}${f.since ? `<em class="lab-since">${App.esc(f.since)} 起</em>` : ""}</span></label>
          <div class="hint lab-note"${f.note ? "" : " hidden"}>${App.esc(f.note || "")}</div>
          ${(f.details || []).length ? `<ul class="lab-details">${f.details.map((d) => `<li>${App.esc(d)}</li>`).join("")}</ul>` : ""}
          ${(f.actions || []).length ? `<div class="lab-actions"${f.on ? "" : " hidden"}>${f.actions.map((a) =>
            `<button class="btn btn-xs" data-lab-action="${App.esc(a.id)}">${App.esc(a.label)}</button>`).join("")}<span class="hint" data-lab-result></span></div>` : ""}
        </div>`).join("");
      box.querySelectorAll(".lab-item").forEach((item) => {
        const key = item.dataset.lab;
        const cb = item.querySelector("[data-lab-toggle]");
        cb.addEventListener("change", async () => {
          cb.disabled = true;
          try {
            const r = await App.api.labs_set(key, cb.checked);
            if (!r || r.ok === false) throw new Error((r && r.error) || "没有保存成功");
            const title = item.querySelector("b").textContent;
            App.toast(cb.checked ? `已打开「${title}」` : `已关闭「${title}」`, "ok");
            const acts = item.querySelector(".lab-actions");
            if (acts) acts.hidden = !cb.checked;
            if (r.warning) App.toast(r.warning, "error", 12000);
          } catch (e) {
            cb.checked = !cb.checked;
            App.toast("设置失败：" + e.message, "error");
          }
          cb.disabled = false;
        });
        item.querySelectorAll("[data-lab-action]").forEach((btn) => btn.addEventListener("click", async () => {
          const out = item.querySelector("[data-lab-result]");
          btn.disabled = true;
          out.textContent = "正在处理…";
          try {
            const r = await App.api.labs_action(key, btn.dataset.labAction);
            out.textContent = (r && r.ok !== false) ? (r.lines || []).join("\n") || "好了" : "失败：" + ((r && r.error) || "未知原因");
          } catch (e) { out.textContent = "失败：" + e.message; }
          btn.disabled = false;
        }));
      });
    };
    // 开关切换后的后台进度（比如补装组件）：只改提示文字，不重画，免得正在点的开关被换掉
    App.on("labs", "update", (e) => {
      App.pages.cloud?.labState?.(e.features);
      (e.features || []).forEach((f) => {
        const item = box.querySelector(`[data-lab="${f.key}"]`);
        if (!item) return;
        const note = item.querySelector(".lab-note");
        note.textContent = f.note || "";
        note.hidden = !f.note;
        item.querySelector("[data-lab-toggle]").checked = !!f.on;
      });
    });
    try {
      const r = await App.api.labs_list();
      render((r && r.features) || []);
    } catch (e) {
      box.innerHTML = '<div class="hint">读取失败：' + App.esc(e.message) + "</div>";
    }
  }

  function initActivityLog() {
    App.on("activity", "entries", (e) =>
      (e.entries || []).forEach(appendActivity));
    App.on("activity", "cleared", () => {
      activitySeq = 0;
      const box = $("#activity-log"); if (box) box.innerHTML = "";
    });
    $("#activity-refresh").addEventListener("click", loadActivity);
    $("#activity-copy").addEventListener("click", () =>
      App.copy($("#activity-log").innerText, "已复制详细日志"));
    $("#activity-clear").addEventListener("click", async () => {
      try { await App.api.activity_clear(); }
      catch (e) { App.toast("清空日志失败：" + e.message, "error"); }
    });
    $("#activity-open").addEventListener("click", () => App.api.activity_open());
    loadActivity();
  }

  /* 关于 · 交流：GitHub 点星、QQ 群、教程 */
  function bindAbout() {
    document.querySelectorAll("#about-card [data-about-url]").forEach((b) =>
      b.addEventListener("click", () => App.api.open_url(b.dataset.aboutUrl)));
    document.querySelectorAll("#about-card [data-about-copy]").forEach((b) =>
      b.addEventListener("click", () => App.copy(b.dataset.aboutCopy, "已复制：" + b.dataset.aboutCopy)));
    const pdf = $("#about-pdf");
    if (pdf) pdf.addEventListener("click", async () => {
      let r;
      try { r = await App.api.open_tutorial(); } catch (e) { r = { ok: false, error: e.message }; }
      if (!r || !r.ok) App.toast((r && r.error) || "打开失败", "error", 6000);
    });
  }

  App.pages.launcher = {
    init(state) {
      bindAbout();
      const ms = state.mirror_status;
      if (ms) $("#s-mirror-status").textContent = (typeof ms === "string") ? ms : (ms.text || "");
      $("#s-mirror-redetect").addEventListener("click", redetectMirror);

      Browser.load();
      $("#s-browser").addEventListener("change", () => Browser.change());
      $("#s-browser-refresh").addEventListener("click", () => Browser.load(true));

      loadProxy();
      $("#s-proxy-save").addEventListener("click", saveProxy);
      $("#s-proxy-on").addEventListener("change", saveProxy);
      $("#s-proxy-auto").addEventListener("change", saveProxyAuto);
      App.on("settings", "proxy_status", (e) => {
        $("#s-proxy-auto").checked = e.auto !== false;
        proxyStatus(e.status, e.using ? "ok" : "");
      });
      $("#s-proxy-test").addEventListener("click", testProxy);

      App.on("settings", "mirror_status", (e) => {
        const el = $("#s-mirror-status");
        el.textContent = e.text || "";
        el.dataset.status = e.ok ? "ok" : "";
      });

      // 界面风格：选项来自 themes.js 注册表；切换立即生效（保存由 core 的
      // data-cfg 全局绑定负责，这里只负责即时预览 + 写 localStorage）
      const themeSel = $("#s-ui-theme");
      if (window.WWYThemes && themeSel) {
        themeSel.innerHTML = "";
        window.WWYThemes.list().forEach((t) => {
          const o = document.createElement("option");
          o.value = t.id;
          o.textContent = t.label;
          themeSel.appendChild(o);
        });
        // 配置里可能是已下线风格的旧 id（如 minimal-light），按别名换成实际条目再回填
        themeSel.value = window.WWYThemes.find(App.cfg.ui_theme || "auto").id;
        themeSel.addEventListener("change", () => {
          window.WWYThemes.apply(themeSel.value, true);
          // 新风格有开屏动画就播一遍（没有的风格开屏会直接移除自己）
          if (window.WWYSplashReplay) window.WWYSplashReplay();
        });
      }

      // 界面语言：选项是各语言自己的名字（不翻译）；切换立即生效，保存走 update_config
      // （后端记下「用户选的」，以后不再按系统语言自动改）
      const langSel = $("#s-ui-lang");
      if (window.WWYI18N && langSel) {
        langSel.innerHTML = "";
        window.WWYI18N.langs().forEach((l) => {
          const o = document.createElement("option");
          o.value = l.id;
          o.textContent = l.label;
          langSel.appendChild(o);
        });
        langSel.value = window.WWYI18N.lang();
        langSel.addEventListener("change", async () => {
          const lang = langSel.value;
          window.WWYI18N.set(lang);
          App.cfg.ui_language = lang;
          try { await App.api.update_config({ ui_language: lang }); } catch (e) { /* 存不上也先用着 */ }
        });
        window.WWYI18N.onChange((lang) => { langSel.value = lang; });
      }

      Updater.init(state);
      initActivityLog();

      // 多实例开关
      const multi = $("#s-multi");
      const syncMulti = () => {
        const ins = App.instances || {};
        multi.checked = !!ins.multi;
        multi.disabled = (ins.instances || []).length >= 2;
        $("#s-multi-hint").textContent = multi.disabled
          ? `已有 ${(ins.instances || []).length} 个实例，多实例功能自动开启。移除到只剩一个实例后才能关掉。`
          : (moreInstalls ? `这台电脑上还找到 ${moreInstalls} 个别的 ComfyUI / WebUI 安装：打开后到「实例管理」页，点一下就能添加为实例。` : "");
      };
      // 一键启动页不再列「这台电脑上还找到…」：只用一个实例的人在这里能知道还有别的安装可以加
      let moreInstalls = 0;
      syncMulti();
      if (App.api.detect_installs) {
        App.api.detect_installs(false).then((r) => {
          moreInstalls = ((r && r.installs) || []).filter((i) => !i.added).length;
          syncMulti();
        }).catch(() => {});
      }
      multi.addEventListener("change", async () => {
        try {
          const r = await App.api.set_multi_ui(multi.checked);
          if (r && r.ok !== false && App.applyChrome) {
            App.applyChrome({ instances: r, hidden_pages: App.hiddenPages });
            if (multi.checked) App.toast("已显示多实例功能：侧栏出现了「实例管理」", "ok");
          }
        } catch (e) { App.toast("设置失败：" + e.message, "error"); }
        syncMulti();
      });
      App.pages.launcher.syncMulti = syncMulti;

      // 功能开关：把用不上的页面从侧栏藏起来
      const PAGES = [["settings", "高级选项"], ["deploy", "环境部署"], ["civitai", "模型下载"],
        ["models", "模型管理"], ["outputs", "输出管理"], ["extensions", "插件管理"],
        ["wd14", "图片反推"], ["meta", "图片信息"]];
      const box = $("#s-pages");
      const hidden = new Set(state.hidden_pages || []);
      box.innerHTML = PAGES.map(([k, label]) =>
        `<label class="chk-row"><input type="checkbox" data-page-toggle="${k}"${hidden.has(k) ? "" : " checked"}><i></i><span>${label}</span></label>`).join("");
      box.querySelectorAll("[data-page-toggle]").forEach((cb) => cb.addEventListener("change", async () => {
        const pages = Array.from(box.querySelectorAll("[data-page-toggle]"))
          .filter((x) => !x.checked).map((x) => x.dataset.pageToggle);
        try {
          const r = await App.api.set_hidden_pages(pages);
          if (r && r.ok !== false && App.applyChrome) {
            App.applyChrome({ instances: App.instances, hidden_pages: r.hidden_pages });
          }
        } catch (e) { App.toast("设置失败：" + e.message, "error"); }
      }));

      initLabs();
    },

    onShow() {
      if (App.pages.launcher.syncMulti) App.pages.launcher.syncMulti();
      loadActivity();
    },
  };
})();
