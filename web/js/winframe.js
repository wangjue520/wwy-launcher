/* winframe.js —— 系统标题栏藏掉之后，页面右上角的最小化 / 最大化 / 关闭，和拖动窗口
 *
 * 后端 app/window_frame.py 只去掉标题栏那一条，窗口还是普通窗口。拖动区在 style.css 里用
 * app-region: drag 标出来（页头、侧栏的标志、看图层的工具条），WebView2 直接当标题栏处理；
 * 没生效的电脑上改成按下鼠标通知后端去拖。
 * 页面画好按钮后才报到（win_ready），后端等不到就把系统标题栏还回来。 */
(function () {
  "use strict";
  const root = document.documentElement;
  const DRAG = "#topbar, #dx-axis, .brand, .lb-tools, .cmp-tools, .wf-tools, #splash";
  const KEEP = "button, a, input, select, textarea, label, [data-no-drag]";
  const ICON = {
    min: '<svg viewBox="0 0 10 10"><path d="M0 5.5h10"/></svg>',
    max: '<svg viewBox="0 0 10 10"><path d="M.5.5h9v9h-9z"/></svg>',
    restore: '<svg viewBox="0 0 10 10"><path d="M.5 2.5h7v7h-7zM2.5 2.5v-2h7v7h-2"/></svg>',
    close: '<svg viewBox="0 0 10 10"><path d="M0 0l10 10M10 0L0 10"/></svg>',
  };
  let api = null, box = null, st = { on: false }, timer = 0, started = false;

  function build() {
    box = document.createElement("div");
    box.id = "win-ctl";
    box.innerHTML =
      `<button type="button" data-win="minimize" title="最小化" aria-label="最小化">${ICON.min}</button>` +
      `<button type="button" data-win="toggle" title="最大化" aria-label="最大化">${ICON.max}</button>` +
      `<button type="button" data-win="close" title="关闭" aria-label="关闭">${ICON.close}</button>`;
    box.addEventListener("click", (e) => {
      const b = e.target.closest("[data-win]");
      if (b) { b.blur(); api.win_command(b.dataset.win); }
    });
    const edge = document.createElement("div");      // 上边缘被网页盖住了，拖它改高度要转交给系统
    edge.id = "win-edge";
    edge.addEventListener("pointerdown", (e) => { if (e.button === 0) { e.preventDefault(); api.win_drag("top"); } });
    document.body.append(edge, box);
  }

  function apply(next) {
    st = next || st;
    root.classList.toggle("no-titlebar", !!st.on);
    root.classList.toggle("win-zoomed", !!st.zoomed);
    if (!box) return;
    const b = box.querySelector('[data-win="toggle"]'), text = st.zoomed ? "向下还原" : "最大化";
    b.innerHTML = st.zoomed ? ICON.restore : ICON.max;
    b.title = text;
    b.setAttribute("aria-label", text);
  }

  // app-region 生效时这些地方的鼠标事件归系统，页面收不到；收得到就说明没生效（WebView2 太旧等），自己转给后端。
  // 所以一直绑着，两条路不会同时走
  function bindDrag() {
    document.addEventListener("mousedown", (e) => {
      if (!st.on || e.button !== 0 || !e.target.closest(DRAG) || e.target.closest(KEEP)) return;
      if (e.detail === 2) api.win_command("toggle");
      else if (e.detail < 2) api.win_drag("caption");
    });
  }

  async function init() {
    api = window.pywebview && window.pywebview.api;      // 一直是本机的接口，控制远程主机时也不转发
    if (!api || !api.win_ready || started) return;
    started = true;
    let s;
    try {
      s = await api.win_state();
      if (!s || !s.available) return;
      build();
      apply(s);
      s = await api.win_ready();
    } catch (e) { return; }
    apply(s);
    const row = document.getElementById("s-titlebar-row"), chk = document.getElementById("s-titlebar");
    if (row && chk) {
      row.hidden = false;
      chk.checked = !!s.on;
      chk.addEventListener("change", async () => {
        try { apply(await api.win_titlebar(!chk.checked)); } catch (e) { /* 忽略 */ }
        chk.checked = !!st.on;
      });
    }
    bindDrag();
    window.addEventListener("resize", () => {
      clearTimeout(timer);
      timer = setTimeout(async () => { try { apply(await api.win_state()); } catch (e) { /* 忽略 */ } }, 80);
    });
  }

  init();
  window.addEventListener("pywebviewready", init);
})();
