// tests/web/settings-range-fill.test.js — 壁纸亮度滑块启动回显: 填充条 --val 必须跟随存储值
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { loadApp, makeDom, pageHtml } = require("./helpers");

const STATIC = path.join(__dirname, "..", "..", "static");
const FILES = ["i18n/zh.js", "i18n/en.js", "i18n/i18n.js",
  "ui-dialogs.js", "notify.js", "app.js",
  "settings-extras.js", "desktop.js", "bubbles.js",
  "msg-extras.js", "ws-handlers.js", "sidebar.js", "settings-page.js"];

test("壁纸亮度启动回显: 存储 78 时 value 与 --val 填充一致(不再停在 50%)", () => {
  const window = makeDom(pageHtml());
  window.localStorage.setItem("xc-bg-bright", "78");
  const src = FILES.map(f => fs.readFileSync(path.join(STATIC, f), "utf-8")).join("\n;\n");
  window.eval(src);
  const inp = window.document.getElementById("bg-bright");
  assert.equal(inp.value, "78");
  assert.equal(inp.style.getPropertyValue("--val").trim(), "78.0%");
  assert.equal(window.document.getElementById("bg-bright-val").textContent, "78");
  window.__dom.window.close();
});

test("壁纸亮度重放 set: applyBgBrightness 同步 value 与 --val(边界 0/50/100)", () => {
  const { window } = loadApp();
  const inp = window.document.getElementById("bg-bright");
  for (const [v, pct] of [[0, "0.0%"], [50, "50.0%"], [100, "100.0%"], [78, "78.0%"]]) {
    window.localStorage.setItem("xc-bg-bright", String(v));
    window.applyBgBrightness();
    assert.equal(inp.value, String(v));
    assert.equal(inp.style.getPropertyValue("--val").trim(), pct);
    assert.equal(window.document.getElementById("bg-bright-val").textContent, String(v));
  }
  window.__dom.window.close();
});
