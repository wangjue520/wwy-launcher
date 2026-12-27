// WWY 启动器桥接插件：每次加载 / 切换工作流时检查缺节点、缺模型，结果发给后端打日志，启动器的报错诊断接住
import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";

const MODEL_EXT = /\.(safetensors|ckpt|pt|pth|bin|gguf|sft|onnx)$/i;
const SKIP_MODES = new Set([2, 4]);     // 2 = 静音，4 = 绕过：不参与运行，缺了也不碍事

const norm = (s) => String(s).replace(/\\/g, "/").toLowerCase();
// 网页加载缺失节点时会把类型名里的 & < > 引号等去掉（sanitizeNodeName），扫画布时拿到的是去掉后的名字
const sanitized = (s) => String(s).replace(/[&<>"'`=]/g, "");

function graphNodes(graph) {
    const out = [...(graph?._nodes || graph?.nodes || [])];
    const subs = graph?.subgraphs || graph?._subgraphs;
    if (subs && typeof subs.values === "function") {
        for (const sg of subs.values()) out.push(...(sg?._nodes || sg?.nodes || []));
    }
    return out;
}

function embeddedModels(node, wf) {
    // 官方模板等会在节点 properties.models 里写好下载地址：[{name, url, directory}]
    const list = [...(node?.properties?.models || []), ...(wf?.extra?.models || []), ...(wf?.models || [])];
    const map = {};
    for (const m of list) if (m?.name && m?.url) map[norm(m.name)] = m;
    return map;
}

function check(missingTypes) {
    const graph = app.rootGraph || app.graph;
    let wf = null;
    try { wf = graph?.serialize?.(); } catch (e) { /* 序列化失败也照样检查 */ }
    const registered = globalThis.LiteGraph?.registered_node_types || {};
    const nodes = new Map();
    for (const t of missingTypes || []) {
        const type = typeof t === "string" ? t : t?.type;
        if (type) nodes.set(type, { type, cnr_id: (typeof t === "object" && t?.cnrId) || "" });
    }
    const known = new Set([...nodes.keys()].map(sanitized));
    const models = [];
    const seen = new Set();
    for (const node of graphNodes(graph)) {
        if (!node || SKIP_MODES.has(node.mode)) continue;
        if (node.type && !(node.type in registered) && !nodes.has(node.type) && !known.has(sanitized(node.type))) {
            nodes.set(node.type, { type: node.type, cnr_id: node.properties?.cnr_id || "" });
        }
        const emb = embeddedModels(node, wf);
        for (const w of node.widgets || []) {
            const v = w?.value;
            if (w?.type !== "combo" || typeof v !== "string" || !MODEL_EXT.test(v)) continue;
            let values = w.options?.values;
            if (typeof values === "function") {
                try { values = values(w, node); } catch (e) { values = null; }
            }
            if (!Array.isArray(values) || values.some((x) => norm(x) === norm(v))) continue;
            const key = norm(v) + "|" + w.name;
            if (seen.has(key)) continue;
            seen.add(key);
            const base = norm(v).split("/").pop();
            const e = emb[norm(v)] || emb[base];
            models.push({ name: v, node_type: node.type, node_title: node.title || "", input: w.name,
                          url: e?.url || "", directory: e?.directory || "" });
        }
    }
    let name = "";
    try { name = app.extensionManager?.workflow?.activeWorkflow?.filename || ""; } catch (e) { /* 老版本没有 */ }
    return { workflow_name: name, missing_nodes: [...nodes.values()], missing_models: models, workflow: wf };
}

let timer = null;
function report(missingTypes) {
    clearTimeout(timer);
    // 等网页把下拉框的选项、子图都装好再查
    timer = setTimeout(() => {
        try {
            const body = check(missingTypes);
            api.fetchApi("/wwy_bridge/report", { method: "POST", body: JSON.stringify(body) }).catch(() => {});
        } catch (e) {
            console.warn("[WWY诊断] 检查工作流出错", e);
        }
    }, 800);
}

// ---- 启动器诊断「执行修复」发来的指令：改当前工作流（改完标成未保存，用户自己 Ctrl+S）----
const MODES = { enable: 0, mute: 2, bypass: 4 };
const MODE_TEXT = { enable: "恢复", mute: "静音", bypass: "绕过" };
const modeName = (m) => (m === 4 ? "bypass" : m === 2 ? "mute" : "enable");

function findNode(graph, id) {
    const n = graph?.getNodeById?.(Number(id)) ?? graph?.getNodeById?.(id);
    return n || graphNodes(graph).find((x) => String(x?.id) === String(id)) || null;
}

function markChanged(graph) {
    try { graph?.setDirtyCanvas?.(true, true); } catch (e) { /* 只是重画 */ }
    try { app.canvas?.setDirty?.(true, true); } catch (e) { /* 同上 */ }
    try { app.extensionManager?.workflow?.activeWorkflow?.changeTracker?.checkState?.(); } catch (e) { /* 老版本没有 */ }
}

function applyCommand(cmd) {
    const graph = app.rootGraph || app.graph;
    const label = (n) => `#${n.id}「${n.title || n.type}」`;
    if (cmd.op === "set_mode") {
        if (!(cmd.mode in MODES)) throw new Error(`不认识的模式 ${cmd.mode}`);
        const nodes = (cmd.node_ids || []).map((id) => {
            const n = findNode(graph, id);
            if (!n) throw new Error(`当前工作流里没有节点 #${id}（网页里打开的可能不是同一个工作流）`);
            return n;
        });
        const prev = {};
        for (const n of nodes) { prev[n.id] = modeName(n.mode); n.mode = MODES[cmd.mode]; }
        markChanged(graph);
        return { ok: true, prev, text: `已${MODE_TEXT[cmd.mode]}节点 ${nodes.map(label).join("、")}（网页里还没保存，确认没问题按 Ctrl+S）` };
    }
    if (cmd.op === "set_widget") {
        const n = findNode(graph, cmd.node_id);
        if (!n) throw new Error(`当前工作流里没有节点 #${cmd.node_id}（网页里打开的可能不是同一个工作流）`);
        const w = (n.widgets || []).find((x) => x?.name === cmd.widget);
        if (!w) throw new Error(`节点 ${label(n)} 没有参数「${cmd.widget}」（有：${(n.widgets || []).map((x) => x.name).join("、")}）`);
        let values = w.options?.values;
        if (typeof values === "function") { try { values = values(w, n); } catch (e) { values = null; } }
        if (w.type === "combo" && Array.isArray(values) && !values.includes(cmd.value)) {
            throw new Error(`「${cmd.value}」不在节点 ${label(n)} 的「${cmd.widget}」可选项里`);
        }
        const prev = w.value;
        w.value = cmd.value;
        try { w.callback?.(w.value, app.canvas, n); } catch (e) { /* 有的控件回调要更多参数，值已经改上了 */ }
        markChanged(graph);
        return { ok: true, prev, text: `节点 ${label(n)} 的「${cmd.widget}」：${prev} → ${cmd.value}（网页里还没保存，确认没问题按 Ctrl+S）` };
    }
    throw new Error(`不认识的指令 ${cmd.op}`);
}

api.addEventListener("wwy_bridge_command", (e) => {
    const cmd = e.detail || {};
    let res;
    try { res = applyCommand(cmd); } catch (err) { res = { ok: false, text: String(err?.message || err) }; }
    api.fetchApi("/wwy_bridge/ack", { method: "POST", body: JSON.stringify({ id: cmd.id, ...res }) }).catch(() => {});
    if (res.ok) report([]);
});

// 刚载入的工作流里，这个 ComfyUI 没有的节点（网页认不出的类型）。静音 / 绕过的不运行，单独数
function missingNow() {
    const registered = globalThis.LiteGraph?.registered_node_types || {};
    const nodes = new Map();
    let muted = 0;
    for (const node of graphNodes(app.rootGraph || app.graph)) {
        if (!node?.type || node.type in registered) continue;
        if (SKIP_MODES.has(node.mode)) { muted++; continue; }
        if (!nodes.has(node.type)) nodes.set(node.type, { type: node.type, cnr_id: node.properties?.cnr_id || "" });
    }
    return { missing_nodes: [...nodes.values()], muted_missing: muted };
}

// ---- 启动器「发送到 ComfyUI」：新开一个工作流标签页载入，不动用户当前打开的工作流 ----
async function loadItem(item) {
    const name = String(item.name || "WWY启动器").replace(/[\\/:*?"<>|]/g, "_");
    if (item.workflow) {
        await app.loadGraphData(item.workflow, true, true, name);
    } else if (item.api) {
        if (typeof app.loadApiJson !== "function") throw new Error("这个 ComfyUI 版本太旧，载入不了 API 格式的工作流，更新一下 ComfyUI");
        await app.loadApiJson(item.api, name);
    } else {
        throw new Error("没有收到工作流");
    }
    // 有的插件（rgthree）包了 loadApiJson 却没等它做完：稍等一下再查，免得查到的是上一个工作流
    await new Promise((r) => setTimeout(r, 300));
    let miss = { missing_nodes: [], muted_missing: 0 };
    try { miss = missingNow(); } catch (e) { /* 查不了也照样算载入成功 */ }
    return { ok: true, text: `已在 ComfyUI 新开工作流「${name}」`, ...miss };
}

const done = new Map();      // 同一份工作流只载入一次，重复收到就把上次的结果再回一遍
async function handleLoad(item) {
    if (!item || !item.id) return;
    let res = done.get(item.id);
    if (res) {
        api.fetchApi("/wwy_bridge/ack", { method: "POST", body: JSON.stringify({ id: item.id, ...res }) }).catch(() => {});
        return;
    }
    try { res = await loadItem(item); } catch (err) { res = { ok: false, text: String(err?.message || err) }; }
    if (res.ok) {
        try { app.extensionManager?.toast?.add?.({ severity: "success", summary: "WWY 启动器", detail: res.text, life: 4000 }); } catch (e) { /* 老版本没有 toast */ }
    }
    done.set(item.id, res);
    api.fetchApi("/wwy_bridge/ack", { method: "POST", body: JSON.stringify({ id: item.id, ...res }) }).catch(() => {});
}

// ---- 仙宫云：工作流由启动器在本机直接递过来，不绕云端（本机 ComfyUI 走上面的 websocket，不用这段）----
// 开着几个标签页时只让最后用过的那个去取（浏览器对同一地址最多 6 个连接，每页挂一个会互相堵死）
let focused = document.hasFocus() ? Date.now() : 0;
let steal = false, abort = null, queue = null, held = false;
function touch() {
    focused = Date.now();
    if (held) return;
    steal = true;
    if (queue) queue.abort();      // 正在排队：别等了，直接接过来
}
window.addEventListener("focus", touch);
document.addEventListener("pointerdown", touch, { passive: true, capture: true });
async function poll(url) {
    const ask = async () => {
        abort = new AbortController();
        try { return await fetch(url + "?t=" + focused, { cache: "no-store", signal: abort.signal }); }
        finally { abort = null; }
    };
    if (!navigator.locks) return ask();
    if (!held) await hold();
    if (!held) return null;
    try {
        return await ask();
    } catch (e) {
        if (e && e.name === "AbortError") return null;                                 // 让给了别的标签页
        throw e;
    }
}
// 拿到以后一直占着，别的标签页被点到时才让出去：每取一次就放手的话，排在后面的旧标签页会轮到
function hold() {
    queue = steal ? null : new AbortController();
    const opt = steal ? { steal: true } : { signal: queue.signal };
    steal = false;
    return new Promise((ready) => {
        navigator.locks.request("wwy-launcher-bridge", opt, () => {
            held = true;
            ready();
            return new Promise(() => {});
        }).catch(() => {
            held = false;
            if (abort) abort.abort();
            ready();
        });
    });
}

function offerReload() {
    const el = document.createElement("button");
    el.textContent = "WWY 启动器：界面有更新，点这里重新载入（先保存工作流）";
    el.style.cssText = "position:fixed;right:18px;bottom:18px;z-index:99999;padding:10px 14px;border:0;border-radius:8px;" +
        "font-size:14px;cursor:pointer;background:#1e3a8a;color:#dbeafe;";
    el.onclick = () => location.reload();
    document.body.appendChild(el);
    setTimeout(() => el.remove(), 60000);
}

async function pollLoop() {
    const wait = (ms) => new Promise((r) => setTimeout(r, ms));
    for (let fails = 0; ;) {
        let item = null;
        try {
            const r = await poll(api.apiURL("/wwy_bridge/poll"));
            if (!r) { await wait(300); continue; }
            if (r.status === 404) { await wait(30000); continue; }
            item = (await r.json())?.item;
            fails = 0;
        } catch (e) {
            await wait(Math.min(4000, 1000 * ++fails));
            continue;
        }
        if (!item) continue;
        if (item.op === "refresh") { try { await app.refreshComboInNodes?.(); } catch (e) { /* 下次按 R 也行 */ } continue; }
        if (item.op === "reload") { offerReload(); continue; }
        await handleLoad(item);
    }
}

api.addEventListener("wwy_bridge_load", (e) => handleLoad(e.detail || {}));

app.registerExtension({
    name: "wwy.launcher.bridge",
    async setup() {
        // 启动器发过来时网页还没打开：等网页把上次的工作流恢复完再载入
        setTimeout(async () => {
            try {
                const r = await api.fetchApi("/wwy_bridge/pending");
                const d = await r.json();
                if (d?.item) handleLoad(d.item);
                if (d?.poll) pollLoop();
            } catch (e) { /* 插件是旧版 / 没有待载入的 */ }
        }, 800);
    },
    async afterConfigureGraph(missingNodeTypes) {
        report(missingNodeTypes);
    },
    async refreshComboInNodes() {
        // 按 R 刷新模型列表（比如刚下好缺的模型）后再查一次
        report([]);
    },
});
