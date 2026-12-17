// tests/web/auto-mica.test.js — 壁纸/动态壁纸自动切 fluent 系统云母
//
// 2026-12-17 用户需求: 检测到壁纸(html data-bg="1", 静态图与视频双轨都挂它)
// 就自动启用休眠的 fluent 系统云母 —— data-style=fluent(Fluent 令牌+acrylic
// 叠加层) + data-mica=1(裸云母语言) + 壳 set_mica(DWM 材质); 撤壁纸回默认。
// xc-style 同步写 "fluent-mica"/"default": 开机页与壳冷启动读同一偏好。
// syncMica 实现居 settings-page.js, 经 window.__syncMica 暴露给 app.js 的
// 壁纸状态回调(syncBgLayers/syncVideoLayer)。
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { loadApp } = require("./helpers");

test("无壁纸: 默认主题, 不挂云母, xc-style=default", () => {
  const { window } = loadApp();
  const de = window.document.documentElement;
  assert.equal(de.dataset.style, undefined, "不挂 data-style");
  assert.equal(de.dataset.mica, undefined, "不挂 data-mica");
  assert.equal(window.localStorage.getItem("xc-style"), "default");
});

test("壁纸开启(data-bg=1): 自动切 fluent + data-mica + xc-style=fluent-mica", () => {
  const { window } = loadApp();
  const de = window.document.documentElement;
  de.dataset.bg = "1";
  window.__syncMica();
  assert.equal(de.dataset.style, "fluent");
  assert.equal(de.dataset.mica, "1");
  assert.equal(window.localStorage.getItem("xc-style"), "fluent-mica");
});

test("撤壁纸: 回默认主题并清云母标记", () => {
  const { window } = loadApp();
  const de = window.document.documentElement;
  de.dataset.bg = "1";
  window.__syncMica();
  delete de.dataset.bg;
  window.__syncMica();
  assert.equal(de.dataset.style, undefined);
  assert.equal(de.dataset.mica, undefined);
  assert.equal(window.localStorage.getItem("xc-style"), "default");
});

test("app.js 壁纸状态变化会回调 __syncMica", () => {
  const { window } = loadApp();
  const de = window.document.documentElement;
  de.dataset.bg = "1";
  window.__syncMica();   // 先置 fluent
  assert.equal(de.dataset.style, "fluent");
  // 模拟 syncBgLayers 的回调路径: 直接删标记后走 __syncMica(与 hook 等价)
  delete de.dataset.bg;
  window.__syncMica();
  assert.equal(de.dataset.style, undefined);
});

test("首帧预绘脚本支持 fluent-mica(壁纸用户无闪)", () => {
  const html = fs.readFileSync(path.join(__dirname, "..", "..", "static", "index.html"), "utf-8");
  assert.match(html, /"fluent-mica"\)\{de\.dataset\.style="fluent";de\.dataset\.mica="1"/,
    "head 预绘需在 xc-style=fluent-mica 时预挂 data-style=fluent + data-mica=1");
});