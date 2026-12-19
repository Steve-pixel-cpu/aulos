// tests/web/browser-install.test.js — 设置页「浏览器工具」状态渲染
// 默认包不带 playwright: 未安装要给出安装按钮; 就绪时收起按钮并显示来源。
const test = require("node:test");
const assert = require("node:assert/strict");
const { loadApp } = require("./helpers");

function boot(statusPayload) {
  const { window } = loadApp();
  window.fetch = async (url) => ({
    ok: true, status: 200,
    json: async () => (String(url).includes("/api/browser/status")
      ? statusPayload
      : String(url).includes("/api/sessions")
        ? { sessions: [] }
        : []),
  });
  return window;
}

const statusText = (w) =>
  w.document.getElementById("browser-status-text").textContent;
const installBtn = (w) => w.document.getElementById("btn-browser-install");

async function settle(w) {
  await w.loadBrowserStatus();
  await new Promise((r) => setTimeout(r, 30));
}

test("未安装: 显示说明并给出安装按钮", async () => {
  const w = boot({ available: false, chromium_installed: false,
                   local_channels: ["msedge"],
                   job: { kind: null, phase: "idle" } });
  await settle(w);
  assert.match(statusText(w), /未安装/);
  assert.equal(installBtn(w).hidden, false);
  assert.equal(installBtn(w).disabled, false);
});

test("就绪且用本机 Edge: 收起安装按钮", async () => {
  const w = boot({ available: true, chromium_installed: false,
                   local_channels: ["msedge"],
                   job: { kind: null, phase: "idle" } });
  await settle(w);
  assert.match(statusText(w), /Edge/);
  assert.equal(installBtn(w).hidden, true);
});

test("安装中: 按钮禁用并显示进度", async () => {
  const w = boot({ available: false, chromium_installed: false,
                   local_channels: [],
                   job: { kind: "playwright", phase: "downloading",
                          detail: "playwright 1.70", percent: 42 } });
  await settle(w);
  assert.match(statusText(w), /42%/);
  assert.equal(installBtn(w).disabled, true);
});
