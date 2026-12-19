// tests/web/progressive-sessions.test.js — 渐进式首屏会话列表回归
//
// 2026-12-20 场景: 新装电脑本地已有大量会话, 冷启动轻量元数据扫描需要
// 数秒。契约:
//   1. init() 首屏解耦: loadSettings 与 loadSessions 并行, 互不等待;
//      列表 pending 时侧栏立即显示加载态(不把「加载中」渲染成空库,
//      更不能误判空库直接开草稿);
//   2. GET /api/sessions?partial=1 带 sessions_loading/remote_loading:
//      任一为 true 时前端约 700ms 轮询补齐, 补齐后停止; 加载行随渲染
//      签名更新消失;
//   3. 响应缺 loading 字段(旧测试桩/旧服务端)时不调度轮询——兼容不破;
//   4. 远端首次拉取非阻塞: 本地首屏照常出图, 远端加载行提示 + 轮询补齐;
//   5. 上次会话(xc-cur-session)在补齐批次里到达后才自动选中;
//      无会话且加载结束才 startDraft;
//   6. 列表 fetch 失败兜底: sessionsLoaded 置位, init 不挂起。
// 手段: fetch 手闸桩 + FakeWS, 真实源码拼接 eval(与 send-current-race
// 同 boot 思路), 定时轮询走真实 setTimeout(700ms 量级可接受)。
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { makeDom } = require("./helpers");

const STATIC = path.join(__dirname, "..", "..", "static");
const FILES = ["i18n/zh.js", "i18n/en.js", "i18n/i18n.js", "ui-dialogs.js", "notify.js", "app.js", "settings-extras.js",
  "desktop.js", "bubbles.js", "msg-extras.js", "ws-handlers.js",
  "sidebar.js", "settings-page.js"];   // = index.html 完整 defer 序

class FakeWS {
  constructor(url) {
    this.url = url;
    this.readyState = 0;
    this.sent = [];
    queueMicrotask(() => {
      this.readyState = 1;
      if (this.onopen) this.onopen();
    });
  }
  send(data) { this.sent.push(data); }
  close() { this.readyState = 3; if (this.onclose) this.onclose(); }
}

function boot() {
  FakeWS.all = [];
  const html = fs.readFileSync(path.join(STATIC, "index.html"), "utf-8")
    .replace(/<script[\s\S]*?<\/script>/g, "")
    .replace(/<link[^>]*rel="stylesheet"[^>]*>/g, "");
  const window = makeDom(html);
  window.WebSocket = FakeWS;
  const calls = [];
  window.fetch = (url, opts) => {
    opts = opts || {};
    const rec = {
      url: String(url), method: (opts.method || "GET").toUpperCase(),
      body: opts.body ? JSON.parse(opts.body) : null,
    };
    calls.push(rec);
    return new Promise((resolve, reject) => {
      rec.resolve = (json) => {
        rec.done = true;
        resolve({ ok: true, json: async () => json });
      };
      rec.reject = (err) => { rec.done = true; reject(err); };
    });
  };
  const src = FILES.map(f => fs.readFileSync(path.join(STATIC, f), "utf-8")).join("\n;\n");
  window.eval(src + "\n;\nwindow.__api = { get state() { return state; } };");
  return { window, calls };
}

const tick = (ms = 0) => new Promise(r => setTimeout(r, ms));
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const listEl = w => w.document.getElementById("session-list");
const loadingRows = w => [...listEl(w).querySelectorAll(".list-loading")]
  .map(el => el.querySelector(".list-loading-text")?.textContent || "");
// 精确匹配列表接口: 不含 selectSession 触发的 /api/sessions/<id>/messages
const sessCalls = calls => calls.filter(c => c.method === "GET"
  && c.url === "/api/sessions?partial=1");
const SETTINGS = { permission_mode: "prompt", permission_plan: false,
  thinking_level: "medium", language: "zh", configured: true };
const PROVIDERS = { providers: [], active: {} };
function sessItem(id, over) {
  return Object.assign({ id, title: "t-" + id, mtime: 5, message_count: 1,
    workdir: null, archived: false, pinned: false, remote: false }, over);
}

// ---- 1. 首屏解耦 + 加载态 ----

test("首屏并行: 列表 pending 时侧栏立即出加载态, 不误开草稿", async () => {
  const { window, calls } = boot();
  const api = window.__api;

  // settings 立即放行; /api/sessions 挂起 → 首屏加载态可见
  for (const rec of calls.slice()) {
    if (rec.url === "/api/settings") rec.resolve(SETTINGS);
    if (rec.url === "/api/providers") rec.resolve(PROVIDERS);
  }
  await tick(); await tick(); await tick();

  assert.ok(calls.some(c => c.url === "/api/settings"), "settings 已发出");
  assert.ok(sessCalls(calls).length >= 1, "列表走渐进接口");
  assert.equal(api.state.sessionsLoaded, false, "列表未落地");
  assert.deepEqual(loadingRows(window), ["正在加载会话…"],
            "侧栏显示加载中, 而不是空态文案");
  assert.equal(api.state.sessionId, null);
  assert.ok(!api.state.draft, "加载中不得误判空库开草稿");
});

// ---- 2. sessions_loading 轮询补齐 ----

test("sessions_loading=true: 轮询补齐后加载行消失并自动选首会话, 之后停轮询", async () => {
  const { window, calls } = boot();
  const api = window.__api;
  for (const rec of calls.slice()) {
    if (rec.url === "/api/settings") rec.resolve(SETTINGS);
    if (rec.url === "/api/providers") rec.resolve(PROVIDERS);
  }
  await tick(); await tick();

  sessCalls(calls)[0].resolve({ sessions: [], remote_instances: [],
    sessions_loading: true, remote_loading: false });
  await tick(); await tick();
  assert.equal(api.state.sessionsLoading, true);
  assert.deepEqual(loadingRows(window), ["正在加载会话…"]);
  assert.equal(api.state.sessionId, null, "扫描未完成不自动选择");

  await sleep(750);   // 等轮询 timer 触发第二次拉取
  const second = sessCalls(calls)[1];
  assert.ok(second, "自动轮询补齐已发起");
  second.resolve({ sessions: [sessItem("s1")], remote_instances: [],
    sessions_loading: false, remote_loading: false });
  await tick(); await tick();

  assert.equal(api.state.sessionId, "s1", "补齐后自动选中最近会话");
  assert.deepEqual(loadingRows(window), [], "加载行已清除");
  assert.ok(!api.state.draft);

  const before = sessCalls(calls).length;
  await sleep(750);
  assert.equal(sessCalls(calls).length, before, "补齐完成后停止轮询");
});

// ---- 3. 缺 loading 字段: 兼容旧桩, 不轮询 ----

test("响应无 loading 字段: 不调度轮询, init 正常选会话", async () => {
  const { window, calls } = boot();
  const api = window.__api;
  for (const rec of calls.slice()) {
    if (rec.url === "/api/settings") rec.resolve(SETTINGS);
    if (rec.url === "/api/providers") rec.resolve(PROVIDERS);
  }
  await tick(); await tick();

  sessCalls(calls)[0].resolve({ sessions: [sessItem("a1")],
    remote_instances: [] });   // 无 sessions_loading/remote_loading
  await tick(); await tick();

  assert.equal(api.state.sessionsLoaded, true);
  assert.equal(api.state.sessionsLoading, false);
  assert.equal(api.state.remoteLoading, false);
  assert.deepEqual(loadingRows(window), [], "无加载标志不得渲染加载行");
  assert.equal(api.state.sessionId, "a1");

  const before = sessCalls(calls).length;
  await sleep(750);
  assert.equal(sessCalls(calls).length, before,
    "无 loading 标志不启动轮询定时器（第二次请求是 selectSession 的历史拉取）");
});

// ---- 4. 远端非阻塞 + 补齐 ----

test("remote_loading 非阻塞: 本地先出图, 远端加载行轮询补齐", async () => {
  const { window, calls } = boot();
  const api = window.__api;
  for (const rec of calls.slice()) {
    if (rec.url === "/api/settings") rec.resolve(SETTINGS);
    if (rec.url === "/api/providers") rec.resolve(PROVIDERS);
  }
  await tick(); await tick();

  sessCalls(calls)[0].resolve({
    sessions: [sessItem("loc-1")],
    remote_instances: [{ id: "n1", name: "Box", health: { state: "ok" } }],
    sessions_loading: false,
    remote_loading: true,
  });
  await tick(); await tick();

  assert.equal(api.state.sessionId, "loc-1", "远端未就绪不阻塞本地首屏");
  assert.deepEqual(loadingRows(window), ["正在加载远端会话…"],
            "仅远端加载行, 无本地加载行");

  await sleep(750);
  const second = sessCalls(calls)[1];
  assert.ok(second, "远端加载中触发轮询");
  second.resolve({
    sessions: [sessItem("loc-1"),
               sessItem("remote:n1:r1", { remote: true, instance_id: "n1",
                                          instance_name: "Box", mtime: 9 })],
    remote_instances: [{ id: "n1", name: "Box", health: { state: "ok" } }],
    sessions_loading: false,
    remote_loading: false,
  });
  await tick(); await tick();

  assert.deepEqual(loadingRows(window), [], "远端补齐后加载行消失");
  assert.ok(api.state.sessions.some(s => s.id === "remote:n1:r1"),
            "远端会话已并入列表");
});

// ---- 5. 上次会话补齐后才自动选择 ----

test("上次会话在补齐批次到达后才自动选中; 加载中不误开草稿", async () => {
  const { window, calls } = boot();
  const api = window.__api;
  window.localStorage.setItem("xc-cur-session", "s9");
  for (const rec of calls.slice()) {
    if (rec.url === "/api/settings") rec.resolve(SETTINGS);
    if (rec.url === "/api/providers") rec.resolve(PROVIDERS);
  }
  await tick(); await tick();

  sessCalls(calls)[0].resolve({ sessions: [], remote_instances: [],
    sessions_loading: true, remote_loading: false });
  await tick(); await tick();
  assert.equal(api.state.sessionId, null);
  assert.ok(!api.state.draft, "上次会话未到且扫描中: 继续等待不开草稿");

  await sleep(750);
  const second = sessCalls(calls)[1];
  assert.ok(second);
  second.resolve({ sessions: [sessItem("s9", { mtime: 9 })],
    remote_instances: [], sessions_loading: false, remote_loading: false });
  await tick(); await tick();

  assert.equal(api.state.sessionId, "s9", "恢复上次会话而非列表第一条");
});

// ---- 6. 列表 fetch 失败兜底 ----

test("列表请求失败: sessionsLoaded 兜底置位, init 空库开草稿不挂起", async () => {
  const { window, calls } = boot();
  const api = window.__api;
  for (const rec of calls.slice()) {
    if (rec.url === "/api/settings") rec.resolve(SETTINGS);
    if (rec.url === "/api/providers") rec.resolve(PROVIDERS);
  }
  await tick(); await tick();

  sessCalls(calls)[0].reject(new TypeError("boom"));
  await tick(); await tick(); await tick();

  assert.equal(api.state.sessionsLoaded, true, "失败也标记加载结束防挂起");
  assert.deepEqual(loadingRows(window), [], "失败后无加载行残留");
  assert.ok(api.state.draft, "空库语义: init 完成开草稿");

  await sleep(750);
  assert.equal(sessCalls(calls).length, 1, "失败且无 loading 标志不轮询");
});