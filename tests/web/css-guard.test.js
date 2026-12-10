// tests/web/css-guard.test.js — 面板关键样式的存在性守卫
//
// 背景(2026-10-21 现场): 8cba453 重构 app.css 时误删 sa-panel 样式块
// (含 #sa-body 的 flex:1/overflow-y:auto/min-height:0 滚动三件套),
// 子代理面板滚动条消失; bcc8ed4 手工恢复, 但"再删一次"没有任何
// 测试会红。本文件用结构性断言把关键规则钉住: CSS 块可移动、可
// 改写, 但语义(滚动容器/网格布局/mica 透明)不可静默丢失。
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const CSS = fs.readFileSync(path.join(__dirname, "..", "..", "static", "app.css"), "utf-8");

function rule(sel) {
  // 锚定"选择器紧跟{"的声明位置, 跳过注释/正文中对选择器的提及
  const re = new RegExp(sel.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "\\s*\\{");
  const m = re.exec(CSS);
  assert.ok(m, `选择器必须存在: ${sel}`);
  const close = CSS.indexOf("}", m.index);
  return CSS.slice(m.index + m[0].length, close);
}

test("sa-body 是唯一的面板滚动容器(8cba453 误删回归守卫)", () => {
  const body = rule("#sa-body");
  assert.match(body, /flex:\s*1/, "flex:1 占满面板剩余高度");
  assert.match(body, /overflow-y:\s*auto/, "overflow-y:auto 溢出即滚");
  assert.match(body, /min-height:\s*0/, "min-height:0 允许 flex 子项收缩");
});

test("sa-panel 参与 #pane 网格并排(与计划面板同构)", () => {
  const p = rule("#pane.sa-open > #sa-panel");
  assert.match(p, /grid-column:\s*2/, "第 2 列");
  assert.match(p, /grid-row:\s*1\s*\/\s*-1/, "跨全部行");
  assert.match(p, /flex-direction:\s*column/, "纵向 flex 容器");
});

test("mica 模式: sa-panel 与 plan-panel 同坐裸云母(不透明底遮死右栏)", () => {
  assert.match(rule(':root[data-mica="1"] #pane.plan-open > #plan-panel'), /transparent/);
  assert.match(rule(':root[data-mica="1"] #pane.sa-open > #sa-panel'), /transparent/);
});

test("高级感架构精修: 内嵌画布 #pane、代码块去阴影与播放键悬浮显色存在", () => {
  assert.match(CSS, /#pane\s*\{[^}]*border-radius:\s*12px/, "#pane 应具内嵌画布圆角");
  assert.match(CSS, /\.msg\.assistant\.cont\s+\.avatar\s*\{[^}]*visibility:\s*hidden/, "同轮续写段落应隐藏重复头像");
  assert.match(CSS, /\.mb-btn\.mb-play:hover\s*\{[^}]*color:\s*#fff/, "播放按钮悬浮必须显式保持白色图标防消失");
  assert.match(CSS, /\.code-wrap\s*\{[^}]*box-shadow:\s*none/, "代码块采用扁平嵌入样式无厚重外阴影");
});

test("二轮雕塑级美化守卫: 800px 黄金共轨版心、左置 minimap 与居中回底浮钮", () => {
  assert.match(CSS, /--content-w:\s*min\(800px,/, "版心应收敛至 800px 黄金阅读与输入宽度");
  assert.match(CSS, /#msg-minimap\s*\{[^}]*left:\s*10px;\s*right:\s*auto/, "minimap 停靠画布左缘并向右展开波纹与预览卡");
  assert.match(CSS, /#scroll-btn\s*\{[^}]*left:\s*50%;\s*right:\s*auto/, "回到底部按钮应居中悬浮于输入舱正上方");
});

test("同轮连续 assistant 段落标记 .cont, 跨用户消息重置", () => {
  const { loadApp } = require("./helpers");
  const { window } = loadApp();
  const col = window.document.createElement("div");
  window.addUserBubble("第一问", null, col);
  window.addAssistantBubble("<p>首段</p>", "首段", col);
  const tg = window.document.createElement("div");
  tg.className = "tool-group";
  col.appendChild(tg);
  window.addAssistantBubble("<p>工具后续段</p>", "工具后续段", col);
  window.addUserBubble("第二问", null, col);
  window.addAssistantBubble("<p>新一轮首段</p>", "新一轮首段", col);

  const assts = [...col.querySelectorAll(".msg.assistant")];
  assert.equal(assts.length, 3);
  assert.equal(assts[0].classList.contains("cont"), false, "首段保留头像");
  assert.equal(assts[1].classList.contains("cont"), true, "同轮隔工具组的后续段落标记 .cont");
  assert.equal(assts[2].classList.contains("cont"), false, "用户新消息后的首段恢复头像");
});
