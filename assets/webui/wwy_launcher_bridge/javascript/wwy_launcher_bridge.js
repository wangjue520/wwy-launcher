// WWY 启动器桥接扩展：接住启动器「发送到 WebUI」发来的生成参数，用 WebUI 自己的 ↙ 粘贴按钮套用
(function () {
    "use strict";
    if (window.__wwyLauncherBridge) return;
    window.__wwyLauncherBridge = true;

    const root = () => (typeof gradioApp === "function" ? gradioApp() : document);
    const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
    const PASTE_SYMBOL = "↙";      // ↙

    async function waitUi() {
        for (let i = 0; i < 1200; i++) {
            if (root().querySelector("#txt2img_prompt textarea")) return true;
            await sleep(500);
        }
        return false;
    }

    function switchTab(tab) {
        if (tab === "img2img" && typeof switch_to_img2img === "function") { switch_to_img2img(); return; }
        if (typeof switch_to_txt2img === "function") { switch_to_txt2img(); return; }
        // 兜底：顶部第一个 / 第二个标签按钮
        const btns = root().querySelectorAll("#tabs > .tab-nav > button, #tabs > div > button");
        const b = btns[tab === "img2img" ? 1 : 0];
        if (b) b.click();
    }

    function pasteButton(tab) {
        const r = root();
        const inTools = r.querySelector(`#${tab}_tools #paste`) || r.querySelector(`#${tab}_paste`);
        if (inTools) return inTools;
        const all = Array.from(r.querySelectorAll("#paste"));
        if (all.length) return all[tab === "img2img" && all.length > 1 ? 1 : 0];
        // 再兜底：按钮上的 ↙ 图标，在对应页面里找
        const page = r.querySelector(`#tab_${tab}`) || r;
        return Array.from(page.querySelectorAll("button")).find((b) => (b.textContent || "").includes(PASTE_SYMBOL)) || null;
    }

    function notice(text, ok) {
        const el = document.createElement("div");
        el.textContent = text;
        el.style.cssText = "position:fixed;right:18px;bottom:18px;z-index:99999;max-width:420px;padding:10px 14px;" +
            "border-radius:8px;font-size:14px;line-height:1.5;box-shadow:0 4px 16px rgba(0,0,0,.35);" +
            (ok ? "background:#14532d;color:#dcfce7;" : "background:#7f1d1d;color:#fee2e2;");
        document.body.appendChild(el);
        setTimeout(() => el.remove(), ok ? 4000 : 9000);
    }

    // 参数文本拆成正向 / 负向，规则和 WebUI 的 parse_generation_parameters 一样：最后一行像参数就去掉
    function splitInfotext(text) {
        const lines = text.trim().split("\n");
        if ((lines[lines.length - 1].match(/\s*(\w[\w \-/]+):\s*("(?:\\.|[^\\"])+"|[^,]*)(?:,|$)/g) || []).length >= 3) lines.pop();
        const at = lines.findIndex((l) => l.trim().startsWith("Negative prompt:"));
        const pos = at < 0 ? lines : lines.slice(0, at);
        const neg = at < 0 ? [] : lines.slice(at);
        if (neg.length) neg[0] = neg[0].trim().slice("Negative prompt:".length).trim();
        return [pos.join("\n").trim(), neg.join("\n").trim()];
    }

    async function apply(item) {
        const tab = item.tab === "img2img" ? "img2img" : "txt2img";
        switchTab(tab);
        await sleep(150);
        const ta = root().querySelector(`#${tab}_prompt textarea`);
        if (!ta) throw new Error(`页面上找不到${tab === "img2img" ? "图生图" : "文生图"}的提示词框`);
        const btn = pasteButton(tab);
        if (!btn) throw new Error("页面上找不到 ↙ 粘贴参数按钮（这个 WebUI 版本可能改过界面）");
        const input = (el) => {
            if (typeof updateInput === "function") updateInput(el);
            else el.dispatchEvent(new Event("input", { bubbles: true }));
        };
        // Forge Neo：负向提示词框里有字时 ↙ 按钮是灰的（防止误粘贴覆盖）。先清空负向，
        // 等它把按钮放开再按——反正粘贴会把负向提示词换成图里的
        const neg = root().querySelector(`#${tab}_neg_prompt textarea`);
        if (neg && neg.value.trim()) { neg.value = ""; input(neg); }
        ta.value = item.infotext;
        input(ta);
        for (let i = 0; i < 40 && btn.disabled; i++) await sleep(100);
        if (btn.disabled) throw new Error("↙ 粘贴参数按钮是灰的按不了：把负向提示词框清空后再发一次");
        await sleep(80);
        btn.click();
        // 有的 Forge Neo 版本 ↙ 只认步数、尺寸，正负提示词原样留在框里。等它几秒，没拆开就替它填好
        const raw = ta.value, [pos, negText] = splitInfotext(item.infotext);
        const deadline = Date.now() + 5000;
        while (Date.now() < deadline && ta.value === raw && raw !== pos) await sleep(100);
        if (ta.value === raw && raw !== pos) {
            ta.value = pos; input(ta);
            if (neg) { neg.value = negText; input(neg); }
        }
        const where = tab === "img2img" ? "图生图" : "文生图";
        return { ok: true, text: `已套用到 WebUI 的${where}${item.title ? `（${item.title}）` : ""}` };
    }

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

    // 启动器刚把模型传上去：按一下页面自带的刷新按钮，列表里就有了
    function refreshLists() {
        for (const id of ["forge_refresh_checkpoint", "refresh_sd_model_checkpoint", "txt2img_lora_extra_refresh",
                          "img2img_lora_extra_refresh"]) {
            const b = root().querySelector("#" + id);
            if (b) b.click();
        }
    }

    function offerReload() {
        const el = document.createElement("button");
        el.textContent = "WWY 启动器：界面有更新，点这里重新载入（会清空没保存的填写）";
        el.style.cssText = "position:fixed;right:18px;bottom:18px;z-index:99999;max-width:420px;padding:10px 14px;" +
            "border:0;border-radius:8px;font-size:14px;line-height:1.5;cursor:pointer;background:#1e3a8a;color:#dbeafe;";
        el.onclick = () => location.reload();
        document.body.appendChild(el);
        setTimeout(() => el.remove(), 60000);
    }

    // ---- 连接断了不吓人：页面自带的「连接出错」换成一条「正在等它恢复」，恢复后不用刷新页面 ----
    const LOST = /Connection errored out|连接出错|連線錯誤|接続エラー/i;
    function sticky(text) {
        const el = document.createElement("div");
        el.textContent = text;
        el.style.cssText = "position:fixed;right:18px;bottom:18px;z-index:99999;max-width:420px;padding:10px 14px;" +
            "border-radius:8px;font-size:14px;line-height:1.5;box-shadow:0 4px 16px rgba(0,0,0,.35);" +
            "background:#1e3a8a;color:#dbeafe;";
        document.body.appendChild(el);
        return el;
    }

    let relinking = false;
    async function relink() {
        if (relinking) return;
        relinking = true;
        const tip = sticky("WWY 启动器：连接断了一下，正在自动重连。页面不用刷新，填好的内容都还在。");
        const started = Date.now();
        let refused = 0;
        for (;;) {
            try {
                const r = await fetch("./internal/ping", { cache: "no-store" });
                if (r.ok) break;
                refused = 0;                      // 503：通道还开着，启动器正在把线路接回去
            } catch (e) {
                refused++;                        // 本机端口没人接：实例关机了，或者启动器没开
            }
            if (refused >= 15) {
                tip.textContent = "WWY 启动器：还没连上。实例可能已关机，或启动器没开；恢复以后这里会自动连上，不用刷新页面。";
                tip.style.background = "#7f1d1d";
                tip.style.color = "#fee2e2";
            }
            await sleep(refused >= 15 ? 5000 : 2000);
        }
        tip.remove();
        notice(Date.now() - started < 3000
            ? "WWY 启动器：连接断了一下，已经恢复。刚才那一步没成功的话再点一次。"
            : "WWY 启动器：已重新连上，可以继续用了。刚才那一步没成功的话再点一次。", true);
        relinking = false;
    }

    function guard() {
        const scan = (node) => {
            if (!node || node.nodeType !== 1) return;
            const toasts = node.matches && node.matches(".toast-body") ? [node] : Array.from(node.querySelectorAll ? node.querySelectorAll(".toast-body") : []);
            for (const t of toasts) {
                if (!LOST.test(t.textContent || "")) continue;
                t.style.display = "none";
                relink();
            }
        };
        const watch = new MutationObserver((list) => { for (const m of list) m.addedNodes.forEach(scan); });
        const target = root() === document ? document.body : root();
        watch.observe(target, { childList: true, subtree: true });
    }

    // ---- 提示词草稿：页面万一被刷新（浏览器回收标签页、手滑按了 F5），可以一键拿回刚才填的 ----
    const DRAFT = "wwy_bridge_draft";
    const FIELDS = ["txt2img_prompt", "txt2img_neg_prompt", "img2img_prompt", "img2img_neg_prompt"];
    const area = (id) => root().querySelector("#" + id + " textarea");
    function drafts() {
        let saved = null;
        try { saved = JSON.parse(localStorage.getItem(DRAFT) || "null"); } catch (e) { saved = null; }
        let timer = 0;
        const keep = () => {
            const now = {};
            for (const id of FIELDS) { const a = area(id); if (a) now[id] = a.value; }
            try { localStorage.setItem(DRAFT, JSON.stringify({ at: Date.now(), text: now })); } catch (e) { /* 存满了就算了 */ }
        };
        root().addEventListener("input", (e) => {
            const box = e.target && e.target.closest && FIELDS.some((id) => e.target.closest("#" + id));
            if (!box) return;
            clearTimeout(timer);
            timer = setTimeout(keep, 800);
        }, true);
        if (!saved || !saved.text || Date.now() - (saved.at || 0) > 3 * 86400000) return;
        setTimeout(() => {       // 等 WebUI 把自己的默认值填完再比
            const differs = FIELDS.some((id) => { const a = area(id); return a && (saved.text[id] || "") && a.value !== saved.text[id]; });
            if (!differs) return;
            const el = document.createElement("button");
            el.textContent = "WWY 启动器：页面重新载入过，点这里拿回刚才填的提示词";
            el.style.cssText = "position:fixed;right:18px;bottom:64px;z-index:99999;max-width:420px;padding:10px 14px;" +
                "border:0;border-radius:8px;font-size:14px;line-height:1.5;cursor:pointer;background:#14532d;color:#dcfce7;";
            el.onclick = () => {
                for (const id of FIELDS) {
                    const a = area(id);
                    if (!a || !(saved.text[id] || "")) continue;
                    a.value = saved.text[id];
                    a.dispatchEvent(new Event("input", { bubbles: true }));
                }
                el.remove();
            };
            document.body.appendChild(el);
            setTimeout(() => el.remove(), 120000);
        }, 4000);
    }

    const done = new Map();      // 同一份参数只套用一次，重复收到就把上次的结果再回一遍
    async function loop() {
        if (!(await waitUi())) return;
        try { guard(); drafts(); } catch (e) { /* 这两样是锦上添花，出错不能耽误正事 */ }
        let fails = 0;
        for (;;) {
            let d = null;
            try {
                const r = await poll("./wwy_bridge/poll");
                if (!r) { await sleep(300); continue; }
                if (r.status === 404) { await sleep(60000); continue; }   // 扩展没加载上接口
                d = await r.json();
                fails = 0;
            } catch (e) {
                fails++;
                await sleep(Math.min(4000, 1000 * fails));                // WebUI 重启中 / 启动器还没连上
                continue;
            }
            const item = d && d.item;
            if (!item) continue;
            if (item.op === "refresh") { refreshLists(); continue; }
            if (item.op === "reload") { offerReload(); continue; }
            let res = done.get(item.id);
            if (!res) {
                try { res = await apply(item); } catch (err) { res = { ok: false, text: String((err && err.message) || err) }; }
                notice((res.ok ? "WWY 启动器：" : "WWY 启动器发送失败：") + res.text, res.ok);
                done.set(item.id, res);
            }
            fetch("./wwy_bridge/ack", {
                method: "POST", headers: { "Content-Type": "application/json" },
                body: JSON.stringify(Object.assign({ id: item.id }, res)),
            }).catch(() => {});
        }
    }

    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", loop);
    else loop();
})();
