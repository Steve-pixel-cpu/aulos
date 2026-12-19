// tests/web/browser-uninstall.test.js — 设置页「浏览器工具」卸载入口
// 只有用户级运行时（runtime_installed）存在时才给卸载按钮; 确认后才发请求。
const test = require("node:test");
const assert = require("node:assert/strict");
const { loadApp } = require("./helpers");

function boot(statusPayload, uninstallStatus) {
  const { window } = loadApp();
  window.__calls = [];
  window.fetch = async (url, init = {}) => {
    const u = String(url);
    window.__calls.push([init.method || "GET", u]);
    let body;
    if (u.includes("/api/browser/status")) body = statusPayload;
    else if (u.includes("/api/browser/uninstall")) body = uninstallStatus;
    else if (u.includes("/api/sessions")) body = { sessions: [] };
    else body = [];
    return { ok: true, status: 200, json: async () => body };
  };
  return window;
}

const btnUn = (w) => w.document.getElementById("btn-browser-uninstall");
const btnInstall = (w) => w.document.getElementById("btn-browser-install");
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const READY = {
  available: true, found: true, driver_ok: true, source: "runtime",
  runtime_installed: true, chromium_installed: false,
  local_channels: ["msedge"], job: { kind: null, phase: "idle" },
};

const UNINSTALLED = {
  available: false, found: false, driver_ok: false, source: null,
  runtime_installed: false, chromium_installed: false,
  local_channels: ["msedge"],
  job: { kind: null, phase: "done", detail: "", done: 0, total: 0, percent: 100, error: null },
};

test("运行时已安装: 显示卸载按钮", async () => {
  const w = boot(READY, { ok: true, status: UNINSTALLED });
  await w.loadBrowserStatus();
  assert.equal(btnUn(w).hidden, false);
  assert.equal(btnUn(w).disabled, false);
});

test("未安装: 不显示卸载按钮", async () => {
  const w = boot(UNINSTALLED, { ok: true, status: UNINSTALLED });
  await w.loadBrowserStatus();
  assert.equal(btnUn(w).hidden, true);
});

test("确认后 POST 卸载并刷新为未安装", async () => {
  const w = boot(READY, { ok: true, status: UNINSTALLED });
  await w.loadBrowserStatus();
  w.confirmDialog = async () => true;
  btnUn(w).click();
  await sleep(80);
  const posts = w.__calls.filter(([m]) => m === "POST");
  assert.deepEqual(posts.map(([, u]) => u), ["/api/browser/uninstall"]);
  assert.equal(btnUn(w).hidden, true);
  assert.equal(btnInstall(w).hidden, false);
});

test("取消确认不发请求", async () => {
  const w = boot(READY, { ok: true, status: UNINSTALLED });
  await w.loadBrowserStatus();
  w.confirmDialog = async () => false;
  btnUn(w).click();
  await sleep(60);
  assert.equal(w.__calls.filter(([m]) => m === "POST").length, 0);
  assert.equal(btnUn(w).hidden, false);
});
