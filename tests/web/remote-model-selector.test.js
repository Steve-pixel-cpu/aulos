// tests/web/remote-model-selector.test.js — 远端会话模型下拉使用远端实例 providers
//
// 2026-12-18: 远端会话由远端实例执行, 本地 /api/providers 不一定与远端一致。
// 选中远端会话时改为拉取 /api/remote-instances/{id}/providers, 用远端清单渲染;
// 切换模型仍通过 WS set_model 原样发给远端。本地会话保持使用本地 providers。
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { makeDom, pageHtml } = require("./helpers");

const STATIC = path.join(__dirname, "..", "..", "static");
const FILES = ["i18n/zh.js", "i18n/en.js", "i18n/i18n.js",
  "ui-dialogs.js", "notify.js", "app.js", "settings-extras.js", "desktop.js",
  "bubbles.js", "msg-extras.js", "ws-handlers.js", "sidebar.js", "settings-page.js"];

const EXTRA = `
window.__api = {
  get state() { return state; },
  selectSession, loadSettings, runOf, modelDd,
};
`;

function jsonResp(data, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => data,
    text: async () => JSON.stringify(data),
  };
}

function boot() {
  const window = makeDom(pageHtml());
  const sent = [];
  const calls = [];
  window.WebSocket = class {
    constructor() { this.readyState = 1; }
    send(payload) { sent.push(JSON.parse(payload)); }
    close() {}
  };
  window.fetch = async (url) => {
    const u = String(url);
    calls.push(u);
    if (u === "/api/settings") {
      return jsonResp({ permission_mode: "prompt", permission_plan: false,
        thinking_level: "medium", provider_id: "lp1", model_id: "lm1",
        language: "zh", configured: true });
    }
    if (u === "/api/providers") {
      return jsonResp({
        providers: [{ id: "lp1", name: "LocalProv", enabled: true,
          models: [{ id: "lm1", name: "LocalModel" }] }],
        active: { provider: "lp1", model: "lm1" },
      });
    }
    if (u === "/api/remote-instances/n1/providers") {
      return jsonResp({
        providers: [{ id: "rp1", name: "RemoteProv", enabled: true,
          models: [{ id: "rm1", name: "RemoteOne" },
                   { id: "rm2", name: "RemoteTwo" }] }],
        active: { provider: "rp1", model: "rm1" },
      });
    }
    if (u.includes("/messages")) return jsonResp({ messages: [], workdir: null });
    if (u.startsWith("/api/sessions")) return jsonResp({ sessions: [] });
    return jsonResp({});
  };
  const src = FILES.map(f => fs.readFileSync(path.join(STATIC, f), "utf-8")).join("\n;\n");
  window.eval(src + "\n;\n" + EXTRA);
  return { window, api: window.__api, sent, calls };
}

async function setup() {
  const ctx = boot();
  await tick(); await tick();
  const { api } = ctx;
  api.state.remoteInstances = [
    { id: "n1", name: "Box", url: "http://box:8000", health: { state: "healthy" } },
  ];
  api.state.sessions = [
    { id: "local-1", title: "L", model_provider: "lp1", model_id: "lm1",
      permission_mode: "prompt", plan_active: false, archived: false, pinned: false },
    { id: "remote:n1:r1", title: "R", remote: true, instance_id: "n1",
      instance_name: "Box", remote_id: "r1",
      model_provider: "rp1", model_id: "rm1",
      permission_mode: "prompt", plan_active: false, archived: false, pinned: false },
  ];
  api.modelDd.setItems([], undefined);
  return ctx;
}

const tick = () => new Promise(r => setTimeout(r, 0));

function openModelOptions(window) {
  window.document.getElementById("sel-model").click();
  return [...window.document.querySelectorAll(".dd-pop .dd-opt")];
}

test("远端会话: 用远端 providers 渲染下拉并显示远端当前模型", async () => {
  const { window, api, calls } = await setup();
  await api.selectSession("remote:n1:r1");
  await tick(); await tick();
  assert.ok(calls.includes("/api/remote-instances/n1/providers"),
    "应请求远端 providers 代理端点");
  assert.equal(api.modelDd.getValue(), "rp1|rm1");
  const opts = openModelOptions(window);
  const texts = opts.map(o => o.textContent);
  assert.ok(texts.some(x => x.includes("RemoteOne")), "应显示远端模型 RemoteOne");
  assert.ok(texts.some(x => x.includes("RemoteTwo")), "应显示远端模型 RemoteTwo");
  assert.ok(!texts.some(x => x.includes("LocalModel")), "不应出现本地模型");
});

test("远端会话: 切换模型走 WS set_model, 选项不被本地模型覆盖", async () => {
  const { window, api, sent } = await setup();
  await api.selectSession("remote:n1:r1");
  await tick(); await tick();
  const opts = openModelOptions(window);
  const target = opts.find(o => o.textContent.includes("RemoteTwo"));
  assert.ok(target);
  target.click();
  assert.equal(api.modelDd.getValue(), "rp1|rm2");
  assert.ok(sent.some(m => m.type === "set_model"
    && m.provider_id === "rp1" && m.model_id === "rm2"),
    "应向远端发送远端 provider/model");
});

test("本地会话: 仍用本地 providers, 不请求远端模型端点", async () => {
  const { window, api, calls } = await setup();
  await api.loadSettings();
  await api.selectSession("local-1");
  await tick(); await tick();
  assert.equal(api.modelDd.getValue(), "lp1|lm1");
  assert.ok(!calls.some(u => u.includes("/api/remote-instances/n1/providers")));
  const texts = openModelOptions(window).map(o => o.textContent);
  assert.ok(texts.some(x => x.includes("LocalModel")));
  assert.ok(!texts.some(x => x.includes("RemoteOne")));
});
