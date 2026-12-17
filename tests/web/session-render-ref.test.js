// tests/web/session-render-ref.test.js — 会话渲染参考 Codex 风格(2026-12-17)
//
// 用户给出参考截图: 行内代码是浅灰底+钢蓝等宽字; 文件引用是蓝色等宽链接+
// 语言图标(无胶囊底); 章节标题与正文近同号、中等字重、无下划线; 列表记号
// 跟随正文色。这里钉住关键令牌与选择器, 防止后续调样式时静默回退。
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const CSS = fs.readFileSync(path.join(__dirname, "..", "..", "static", "app.css"), "utf-8");

function rule(sel) {
  // 选择器文本里的换行/缩进在 CSS 里可变, 统一折叠成 \s* 再匹配
  const pat = sel.replace(/[.*+?^${}()|[\]\\]/g, "\\$&").replace(/\s+/g, "\\s*") + "\\s*\\{";
  const m = new RegExp(pat).exec(CSS);
  assert.ok(m, "选择器必须存在: " + sel);
  const close = CSS.indexOf("}", m.index);
  return CSS.slice(m.index + m[0].length, close);
}

test("Markdown 阅读色令牌: 深浅主题各有链接蓝与行内代码钢蓝", () => {
  assert.match(CSS, /--md-link:\s*#7ab0f0\s*;\s*--md-code-fg:\s*#a8bad6\s*;/, "深色主题令牌");
  assert.match(CSS, /--md-link:\s*#1d588e\s*;\s*--md-code-fg:\s*#3e5270\s*;/, "浅色主题令牌(取自参考图)");
});

test("行内代码: 中性浅灰底 + 钢蓝字, 无边框", () => {
  const body = rule(".bubble :not(pre) > code, #plan-body :not(pre) > code");
  assert.match(body, /background:\s*var\(--surface-2\)/);
  assert.match(body, /color:\s*var\(--md-code-fg\)/);
  assert.match(body, /border:\s*none/);
});

test("链接与文件引用: 统一链接蓝, 文件引用去胶囊底恢复链接外观", () => {
  assert.match(rule(".bubble a"), /color:\s*var\(--md-link\)/);
  assert.match(rule("#plan-body a"), /color:\s*var\(--md-link\)/);
  const fr = rule(".file-ref");
  assert.match(fr, /color:\s*var\(--md-link\)/);
  assert.match(fr, /background:\s*transparent/);
  const hover = rule(".file-ref:hover");
  assert.match(hover, /text-decoration:\s*underline/);
  assert.match(hover, /background:\s*transparent/);
});

test("文件引用语言徽标: Rust 橙 / JSON 花括号琥珀(对齐参考图)", () => {
  assert.match(rule(".fr-badge.ext-rs,   .fp-badge.ext-rs"), /color:\s*#ea580c/);
  assert.match(rule(".fr-badge.ext-cfg,  .fp-badge.ext-cfg"), /color:\s*#d97706/);
});

test("章节标题: 正文近同号、中等字重、去掉 h2 下划线(收在末尾覆盖段)", () => {
  const last = CSS.lastIndexOf("会话渲染对齐参考");
  assert.ok(last > 0, "末尾覆盖段存在");
  const override = CSS.slice(last);
  assert.match(override, /font-weight:\s*500/);
  assert.match(override, /\.bubble h2\s*\{[^}]*border-bottom:\s*none/);
  assert.match(override, /\.bubble li::marker\s*\{[^}]*color:\s*var\(--text\)/);
});

test("折叠组头部 chevron: 折叠态指向右(参考图 Worked for 1m ›)", () => {
  const JS = fs.readFileSync(path.join(__dirname, "..", "..", "static", "ws-handlers.js"), "utf-8");
  assert.doesNotMatch(JS, /rotate\(180deg\)/, "不再用 180° 上指折叠");
  assert.match(JS, /rotate\(-90deg\)/, "折叠态 -90° 右指");
});

test("installer.nsi 也识别为文件引用", () => {
  const { loadApp } = require("./helpers");
  const { window } = loadApp('window.__api = { decorateTables, get state() { return state; } };');
  // 会话绑定 workdir: fileRefInWorkdir 需要它做树内判定(与 explore 测试同法)
  const run = window.runOf("s-nsi");
  run.currentWorkdir = "D:/repo";
  window.__api.state.sessionId = "s-nsi";
  const div = window.document.createElement("div");
  div.innerHTML = "<p>已在 <code>installer.nsi</code> 确认</p>";
  window.__api.decorateTables(div);
  const ref = div.querySelector(".file-ref");
  assert.ok(ref, "installer.nsi 渲染成文件引用");
  assert.equal(ref.querySelector(".fr-badge").textContent, "NS");
  assert.equal(ref.dataset.filePath, "installer.nsi");
});