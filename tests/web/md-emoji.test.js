// tests/web/md-emoji.test.js — Markdown 内联图标：彩色 emoji 统一为界面同语言线性图标
//
// 2026-12-17 用户反馈：回答里的 🔥 1️⃣ 2️⃣ ✅ 等彩色 emoji 和界面单色线性
// 图标语言不匹配。契约：renderMd 输出经 decorateTables/decorateMdIcons 把常见
// emoji 换成 .md-ico 描边 SVG（仅 ok/err/warn 用语义色），数字 keycap 换成
// .md-num 中性数字徽标，未收录 emoji 退化为去饱和 .md-emoji；代码区不动、幂等。
const test = require("node:test");
const assert = require("node:assert/strict");
const { loadApp } = require("./helpers");

function setup() {
  const { window } = loadApp("window.__api = { decorateTables, decorateMdIcons };");
  return { window, api: window.__api };
}

test("Markdown 渲染后: 常见 emoji 换成 .md-ico 描边 SVG, 语义色仅 ok/err/warn", () => {
  const { window, api } = setup();
  const div = window.document.createElement("div");
  div.innerHTML =
    '<h2>🔥 核心事件</h2><p>1️⃣ 第一条 ✅ 完成</p><p>2️⃣ 第二条 ❌ 失败 ⚠️ 注意</p>' +
    '<ul><li>🎯 目标 ⚡ 快速</li></ul>';
  api.decorateTables(div);

  const icos = div.querySelectorAll(".md-ico");
  assert.equal(icos.length, 6, "🔥✅❌⚠️🎯⚡ 均替换为 .md-ico");
  assert.equal(div.querySelectorAll(".md-ico svg").length, icos.length, "每个图标都是内联 SVG");
  assert.equal(icos[0].querySelector("svg").getAttribute("stroke"), "currentColor",
    "描边跟随文字色, 不再是彩色 emoji");
  assert.equal(div.querySelectorAll(".md-ico-ok").length, 1, "✅ 用语义成功色");
  assert.equal(div.querySelectorAll(".md-ico-err").length, 1, "❌ 用语义错误色");
  assert.equal(div.querySelectorAll(".md-ico-warn").length, 1, "⚠️ 用语义提醒色");
  const neutral = [...icos].filter(el =>
    !el.classList.contains("md-ico-ok") && !el.classList.contains("md-ico-err") && !el.classList.contains("md-ico-warn"));
  assert.equal(neutral.length, 3, "🔥🎯⚡ 等普通图标走中性 text-2, 不抢语义色");

  const nums = div.querySelectorAll(".md-num");
  assert.equal(nums.length, 2, "1️⃣ 2️⃣ 变成数字徽标");
  assert.deepEqual([...nums].map(n => n.textContent), ["1", "2"]);
  for (const raw of ["🔥", "✅", "❌", "⚠️", "1️⃣", "2️⃣"]) {
    assert.equal(div.textContent.includes(raw), false, "原文 emoji 已被替换: " + raw);
  }
});

test("代码区不替换, 未收录 emoji 去饱和兜底, 重复装饰幂等", () => {
  const { window, api } = setup();
  const div = window.document.createElement("div");
  div.innerHTML =
    '<p>行内 <code>🔥 code</code> 与 <span class="md-emoji-t">🦄</span> 稀有</p>' +
    '<pre><code>✅ block 🔥</code></pre><p>🦄 再测一次</p>';
  api.decorateTables(div);

  const codeTexts = [...div.querySelectorAll("code")].map(c => c.textContent);
  assert.ok(codeTexts.some(t => t.includes("🔥")), "行内代码/代码块里的 emoji 保持原样");
  const fallbacks = [...div.querySelectorAll(".md-emoji")].map(el => el.textContent);
  assert.ok(fallbacks.includes("🦄"), "未收录 emoji 包成 .md-emoji 去饱和");
  assert.equal(div.querySelector("code .md-emoji"), null, "代码区不生成 .md-emoji");

  const before = div.innerHTML;
  api.decorateTables(div);
  assert.equal(div.innerHTML, before, "重复装饰不套娃");
});

test("真实回答气泡路径: addAssistantBubble 内已装饰图标", () => {
  const { window } = setup();
  const col = window.colOf("s-emoji");
  col.classList.add("on");
  window.addAssistantBubble("<h3>🔥 核心事件</h3><p>1️⃣ 第一条 ✅ 完成</p>", "raw", col);
  const msg = col.querySelector(".msg.assistant");
  assert.ok(msg.querySelector(".md-ico"), "气泡内 emoji 已换成 .md-ico");
  assert.equal(msg.querySelector(".md-num").textContent, "1", "序号已换成数字徽标");
  assert.equal(msg.textContent.includes("🔥"), false, "气泡内不再残留彩色 emoji 文本");
});
