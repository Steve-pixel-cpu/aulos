// tests/web/loading-mica.test.js — 开机动画页云母模式透明回归守卫
//
// 背景(2026-11-03 现场): 外观设「云母效果」后冷启动, 开机动画窗口完全透明。
// 根因链: ①loading 页预置脚本仅凭 localStorage(xc-style==="fluent-mica")
// 就无条件挂 html.fluent-mica → CSS 把 body 背景置 transparent; ②而 DWM 云母
// backdrop 全仓唯一开启点是主界面的 set_mica 确认制(syncMica), 冷启动 loading
// 阶段窗口下无垫底; ③Tauri 壳 Windows 主窗恒透明 + WebView2 底 alpha=0 →
// 三层全透明直接透视桌面。
// 本文件把它钉死: 与主界面 syncMica 相同语义的「确认制」——loading 页自己
// 向壳 invoke set_mica, 确认成功才挂让位类; 失败/无壳一律实底。
//
// 注意: 预置脚本(loading.html <head> 内联 IIFE)在测试里是真实源码逐字执行,
// 不是模拟实现; CSS 断言的是同一份真实样式文本。
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const HTML = fs.readFileSync(path.join(__dirname, "..", "..", "static", "loading.html"), "utf-8");

// 预置脚本: loading.html 第一个 <script>...</script>, 逐字截取进 jsdom
const HEAD_SCRIPT = (() => {
  const open = HTML.indexOf("<script>");
  const close = HTML.indexOf("</script>", open);
  return HTML.slice(open + "<script>".length, close);
})();
assert.ok(HEAD_SCRIPT.includes("fluent-mica"), "预置脚本应含云母处理(脚本结构变化需同步本文件)");

// 样式块: loading.html 内 <style>...</style> 原文
const CSS_RULE = (() => {
  const start = HTML.indexOf("<style>");
  const end = HTML.indexOf("</style>", start);
  return HTML.slice(start + "<style>".length, end);
})();

function makeDom() {
  const { JSDOM } = require("jsdom");
  const dom = new JSDOM("<!doctype html><html><head></head><body></body></html>", {
    url: "http://tauri.localhost/loading.html?boot=full",   // 壳内资产页同源语义
    runScripts: "outside-only",
  });
  const window = dom.window;
  window.matchMedia = window.matchMedia || (q => ({
    matches: false, media: q, addEventListener() {}, removeEventListener() {},
  }));
  window.__TAURI_INTERNALS__ = undefined;   // 无壳默认(浏览器/老系统)
  return dom;
}

// 执行 pre-script: 返回其暴露的确认 Promise(脚本内 window.__micaConfirmed)
function runHeadScript(dom) {
  dom.window.eval(HEAD_SCRIPT);
  return dom.window.__micaConfirmed || Promise.resolve();
}

test("无云母偏好: 页面保持实底, 不透(默认路径)", () => {
  const dom = makeDom();
  runHeadScript(dom);
  const de = dom.window.document.documentElement;
  assert.ok(!de.classList.contains("fluent-mica"), "不得挂云母让位类");
  assert.ok(!de.classList.contains("data-mica"), "不得挂 data-mica");
  assert.match(CSS_RULE, /background:\s*#fcfcfd/, "浅色实底规则存在(对齐 app.css --bg)");
  assert.match(CSS_RULE, /html\.dark body\s*\{[^}]*background:\s*#0b0c0f/, "深色实底规则存在(开机页底色)");
});

test("默认开机动画包含矢量双管声波 SVG 演绎且无色带背景光晕圈", () => {
  assert.match(HTML, /<svg class="boot-svg" viewBox="0 0 512 512"/, "内联 512 基准矢量 SVG 徽标存在");
  assert.match(HTML, /class="svg-pipe-trace"/, "双管流光勾勒路径存在");
  assert.match(HTML, /class="svg-wave inner"/, "声波谐振圆弧存在");
  assert.match(HTML, /class="boot-eq"/, "微型声谱律动指示器存在");
  assert.match(HTML, /has-user-icon/, "用户上传自定义图标切换逻辑存在");
  assert.ok(!/\.boot-glow/.test(CSS_RULE), "不得包含会产生色带圈的全屏径向光晕层");
  assert.ok(!/\.boot-ripple/.test(CSS_RULE), "不得包含图标外围扩散边框光晕圈");
});

test("持云母偏好但无壳: 不得透明(本 bug 主断言)", async () => {
  const dom = makeDom();
  dom.window.localStorage.setItem("xc-style", "fluent-mica");
  await runHeadScript(dom);
  const de = dom.window.document.documentElement;
  assert.ok(!de.classList.contains("fluent-mica"), "确认失败不得挂类");
  assert.ok(!de.classList.contains("data-mica"), "确认失败不得挂 data-mica");
});

test("持云母偏好且壳确认成功: 才挂让位类(云母路径回归)", async () => {
  const dom = makeDom();
  dom.window.localStorage.setItem("xc-style", "fluent-mica");
  dom.window.__TAURI_INTERNALS__ = {
    invoke: async (cmd, payload) => {
      if (cmd === "set_mica") return true;
      throw new Error("unexpected cmd " + cmd);
    },
  };
  await runHeadScript(dom);
  const de = dom.window.document.documentElement;
  assert.ok(de.classList.contains("fluent-mica"), "确认成功应挂 fluent-mica");
  assert.ok(de.classList.contains("data-mica"), "确认成功应挂 data-mica");
});

test("壳确认失败(非 Win11 22H2): 不得透明", async () => {
  const dom = makeDom();
  dom.window.localStorage.setItem("xc-style", "fluent-mica");
  dom.window.__TAURI_INTERNALS__ = {
    invoke: async () => false,
  };
  await runHeadScript(dom);
  const de = dom.window.document.documentElement;
  assert.ok(!de.classList.contains("fluent-mica"), "确认失败不得挂类");
});

test("让位规则存在: html.fluent-mica body → transparent(确认制生效后的唯一透明点)", () => {
  const m = /html\.fluent-mica body\s*\{([^}]*)\}/.exec(CSS_RULE);
  assert.ok(m, "html.fluent-mica body 规则存在");
});

/* 开机页标题栏已移除（用户要求开机页不显示顶部元素）: 仅保留不可见拖拽热区。 */

test("开机页不再渲染标题栏: 无 #titlebar 标记, 仅有不可见拖拽热区", () => {
  assert.ok(!/id="titlebar"/.test(HTML), "标题栏标记应已移除");
  assert.ok(!/\.tb-btn\s*\{/.test(CSS_RULE), "窗口按钮样式应已移除");
  assert.match(CSS_RULE, /#boot-drag\s*\{[^}]*position:\s*fixed/, "拖拽热区规则存在");
  assert.match(CSS_RULE, /html\.aulos-desktop #boot-drag\s*\{\s*display:\s*block/, "壳内才启用热区");
});