// tests/web/remote-instances.test.js — 多实例联邦前端: 侧栏分组/健康点/折叠
// + 设置页列表/增删改/测试/轮询收尾。
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { loadApp } = require("./helpers");

const CSS = fs.readFileSync(path.join(__dirname, "..", "..", "static", "app.css"), "utf-8");

const EXTRA = `
window.__api = {
  get state() { return state; },
  get polling() { return !!remotePollTimer; },
  get editingId() { return remoteEditingId; },
  get editingOpen() { return remoteEditorOpen; },
  get cache() { return remoteInstancesCache; },
  openSettings, closeSettings, loadRemoteInstances, loadSessions,
  renderSessionList, relativeTime, t,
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

function mkSess(id, o = {}) {
  return {
    id, title: o.title || id, mtime: o.mtime || 100,
    message_count: 1, workdir: o.workdir === undefined ? null : o.workdir,
    archived: !!o.archived, pinned: !!o.pinned,
    permission_mode: "default", plan_active: false,
    ...(o.remote ? {
      remote: true, remote_id: o.remote_id || id,
      instance_id: o.instance_id, instance_name: o.instance_name || o.instance_id,
    } : {}),
  };
}

async function bootSidebar(sessions, remoteInstances) {
  const { window } = loadApp(EXTRA);
  window.WebSocket = class { constructor() {} close() {} send() {} };
  window.fetch = async (url) => {
    const u = String(url);
    if (u.includes("/api/sessions")) {
      if (u.includes("/search")) return jsonResp({});
      return jsonResp({ sessions, remote_instances: remoteInstances });
    }
    return jsonResp({});
  };
  await window.eval("loadSessions()");
  return window;
}

test("侧栏: 项目视图里远端会话按 workdir 归组并带实例徽标; 无目录远端进实例分组", async () => {
  const remoteId = "20200101-010101";
  const sessions = [
    mkSess("20261218-120000", { title: "Local", mtime: 500 }),
    mkSess("remote:n1:" + remoteId, {
      title: "Remote A", workdir: "D:\\w\\ra", remote: true,
      remote_id: remoteId, instance_id: "n1", instance_name: "Box",
    }),
    mkSess("remote:n2:" + remoteId, {
      title: "Remote B", workdir: "D:\\w\\rb", remote: true,
      remote_id: remoteId, instance_id: "n2", instance_name: "Nas",
    }),
    mkSess("remote:n1:20200101-020202", {
      title: "Remote Loose", workdir: null, remote: true,
      remote_id: "20200101-020202", instance_id: "n1", instance_name: "Box",
    }),
  ];
  const metas = [
    { id: "n1", name: "Box", url: "http://box:8000", has_token: true,
      health: { state: "healthy", detail: "ok" } },
    { id: "n2", name: "Nas", url: "http://nas:8000", has_token: true,
      health: { state: "unauthorized", detail: "unauthorized" } },
  ];
  const w = await bootSidebar(sessions, metas);
  const api = w.__api;
  assert.deepEqual(api.state.remoteInstances.map(m => m.id), ["n1", "n2"]);

  const doc = w.document;
  // 选了目录的远端会话进入各自项目组: 远程标识上提到项目头, 条目不再逐条重复
  const projOf = wd => [...doc.querySelectorAll(".project-item")]
    .find(e => e.dataset.wd === wd);
  const itemsOf = wd => {
    const head = projOf(wd);
    const out = [];
    let n = head.nextElementSibling;
    while (n && n.classList.contains("session-item")) { out.push(n); n = n.nextElementSibling; }
    return out;
  };
  const headRa = projOf("D:\\w\\ra");
  const badgeRa = headRa.querySelector(".p-remote");
  assert.ok(badgeRa && badgeRa.classList.contains("all"), "纯远端项目组头应带实例徽标");
  assert.equal(badgeRa.querySelector(".p-inst").textContent, "Box");
  assert.ok(badgeRa.querySelector("svg"), "项目头徽标应含远程图标");
  assert.ok(badgeRa.dataset.tip.includes("Box"));
  const inRa = itemsOf("D:\\w\\ra");
  assert.deepEqual(inRa.map(e => e.dataset.id), ["remote:n1:" + remoteId]);
  assert.equal(inRa[0].querySelector(".s-inst"), null, "纯远端项目组内不再逐条挂实例名");
  assert.equal(inRa[0].querySelector(".s-remote-ico"), null, "纯远端项目组内不再逐条挂远程图标");
  assert.equal(inRa[0].querySelector(".meta").textContent,
    api.relativeTime(remoteId));   // 时间按 raw remote_id, 无冗余实例后缀
  assert.deepEqual(itemsOf("D:\\w\\rb").map(e => e.dataset.id),
    ["remote:n2:" + remoteId]);
  assert.equal(projOf("D:\\w\\rb").querySelector(".p-inst").textContent, "Nas");

  // 本地会话在任务区, 不带徽标/图标
  const local = doc.querySelector('.session-item[data-id="20261218-120000"]');
  assert.ok(local && !local.classList.contains("remote-item"));
  assert.equal(local.querySelector(".s-inst"), null);
  assert.equal(local.querySelector(".s-remote-ico"), null);

  // 远端实例分组只剩"没选目录"的远端任务; 组头带健康点/名称/新建任务按钮
  const heads = [...doc.querySelectorAll(".remote-group-head")];
  assert.equal(heads.length, 1);
  assert.equal(heads[0].dataset.instanceId, "n1");
  assert.equal(heads[0].querySelector(".remote-group-name").textContent, "Box");
  assert.ok(heads[0].querySelector(".remote-dot").classList.contains("healthy"));
  assert.ok(heads[0].querySelector(".remote-group-add"), "分组头应有新建任务按钮");
  const remoteItems = [...doc.querySelectorAll(".session-item.remote-item")];
  assert.deepEqual(remoteItems.map(e => e.dataset.id),
    ["remote:n1:20200101-020202"]);
  assert.equal(remoteItems[0].querySelector(".meta").textContent,
    api.relativeTime("20200101-020202"));
  assert.ok(remoteItems[0].querySelector(".s-remote-ico"),
    "无项目的远端会话也要带远程图标标记");
  assert.ok(remoteItems[0].querySelector(".s-remote-ico").dataset.tip.includes("Box"));
});

test("侧栏: 每实例独立折叠状态; 搜索态强制展开; 归档视图不重复渲染远端", async () => {
  const remoteId = "20200101-010101";
  const sessions = [
    mkSess("remote:n1:" + remoteId, {
      title: "Alpha", remote: true, remote_id: remoteId,
      instance_id: "n1", instance_name: "Box",
    }),
    mkSess("remote:n2:" + remoteId, {
      title: "Beta", remote: true, remote_id: remoteId,
      instance_id: "n2", instance_name: "Nas",
    }),
  ];
  const metas = [
    { id: "n1", name: "Box", health: { state: "healthy" } },
    { id: "n2", name: "Nas", health: { state: "unreachable" } },
  ];
  const w = await bootSidebar(sessions, metas);
  const api = w.__api;
  const doc = w.document;
  // 折叠 n1
  doc.querySelector('.remote-group-head[data-instance-id="n1"]').click();
  assert.equal(w.localStorage.getItem("xc-remote-collapsed-n1"), "1");
  assert.equal(w.localStorage.getItem("xc-remote-collapsed-n2"), null);
  assert.ok(!doc.querySelector('.session-item[data-id="remote:n1:' + remoteId + '"]'));
  assert.ok(doc.querySelector('.session-item[data-id="remote:n2:' + remoteId + '"]'));
  assert.equal(doc.querySelector(".task-collapsed-ph").textContent,
    "1" + api.t("sidebar.097"));

  // 搜索态强制展开
  doc.getElementById("search-input").value = "alpha";
  api.renderSessionList();
  assert.ok(doc.querySelector('.session-item[data-id="remote:n1:' + remoteId + '"]'));
  doc.getElementById("search-input").value = "";
  api.renderSessionList();
  assert.ok(!doc.querySelector('.session-item[data-id="remote:n1:' + remoteId + '"]'));

  // 归档视图: 已归档远端只出现一次(远端分组里), 不作本地归档条目重复渲染
  const arch = await bootSidebar([
    mkSess("20200101-000001", { title: "OldLocal", archived: true }),
    mkSess("remote:n1:20200101-000002", {
      title: "ArchRemote", archived: true, remote: true,
      remote_id: "20200101-000002", instance_id: "n1", instance_name: "Box",
    }),
  ], [metas[0]]);
  arch.__api.state.archiveView = true;
  arch.__api.renderSessionList();
  const archItems = [...arch.document.querySelectorAll(".session-item")];
  const remoteMatches = archItems.filter(e => e.dataset.id === "remote:n1:20200101-000002");
  assert.equal(remoteMatches.length, 1);
  assert.ok(remoteMatches[0].classList.contains("remote-item"));
  assert.ok(arch.document.querySelector('.session-item[data-id="20200101-000001"]:not(.remote-item)'));
});

function bootSettings(configs, handler) {
  const { window } = loadApp(EXTRA);
  window.WebSocket = class { constructor() {} close() {} send() {} };
  const calls = [];
  window.fetch = async (url, opt = {}) => {
    const u = String(url);
    const method = (opt.method || "GET").toUpperCase();
    calls.push({ url: u, method, opt });
    if (handler) {
      const r = await handler(u, method, opt, calls.length);
      if (r) return r;
    }
    if (u === "/api/remote-instances" && method === "GET") {
      return jsonResp({ instances: configs.slice() });
    }
    if (u === "/api/remote-instances" && method === "POST") {
      return jsonResp({ ok: true, instance: { id: "new1", name: "N", url: "http://n.test", has_token: true, health: { state: "unknown" } } });
    }
    if (u.includes("/api/remote-instances") && method === "PUT") {
      return jsonResp({ ok: true, instance: { id: "n1", name: "Edited", url: "http://box.test", has_token: true, health: { state: "unknown" } } });
    }
    if (u.includes("/api/remote-instances") && method === "DELETE") {
      return jsonResp({ ok: true });
    }
    if (u === "/api/remote-instances/test") {
      return jsonResp({ ok: false, state: "unauthorized", detail: "令牌不匹配（远端返回 401/403）" });
    }
    if (u.includes("/api/remote-instances") && u.endsWith("/test")) {
      return jsonResp({ ok: true, state: "healthy", status: 200, latency_ms: 5,
                        session_count: 2, detail: "ok" });
    }
    if (u.includes("/api/sessions")) return jsonResp({ sessions: [], remote_instances: [] });
    return jsonResp({});
  };
  window.confirmDialog = async () => true;
  return { window, calls };
}

const flush = () => new Promise(r => setTimeout(r, 0));

test("设置页: 列表渲染状态点/操作按钮, 不回显 token, 打开轮询/关闭停止", async () => {
  const configs = [
    { id: "n1", name: "Box", url: "http://box.test:8000", has_token: true,
      health: { state: "healthy" } },
    { id: "n2", name: "Nas", url: "http://nas.test", has_token: true,
      health: { state: "unauthorized" } },
    { id: "n3", name: "Dead", url: "http://dead.test", has_token: true,
      health: { state: "unreachable" } },
    { id: "n4", name: "New", url: "http://new.test", has_token: true,
      health: { state: "unknown" } },
  ];
  const { window, calls } = bootSettings(configs);
  const api = window.__api;
  api.openSettings();
  await flush();
  const doc = window.document;
  const rows = [...doc.querySelectorAll("#remote-list .remote-item-row")];
  assert.equal(rows.length, 4);
  assert.deepEqual(rows.map(r => r.dataset.id), ["n1", "n2", "n3", "n4"]);
  assert.ok(rows[0].querySelector(".remote-dot").classList.contains("healthy"));
  assert.ok(rows[1].querySelector(".remote-dot").classList.contains("unauthorized"));
  assert.ok(rows[2].querySelector(".remote-dot").classList.contains("unreachable"));
  assert.ok(rows[3].querySelector(".remote-dot").classList.contains("unknown"));
  assert.equal(rows[0].querySelector(".remote-item-name").textContent, "Box");
  assert.equal(rows[0].querySelector(".remote-item-url").textContent, "http://box.test:8000");
  assert.equal(rows[0].querySelector(".remote-item-status").textContent,
    api.t("settings_page.remote.019"));
  assert.ok(rows[1].querySelector(".remote-item-status").classList.contains("bad"));
  // 行内三枚操作按钮
  assert.deepEqual([...rows[0].querySelectorAll(".remote-act")].map(b => b.dataset.act),
    ["retry", "edit", "remove"]);
  assert.ok(!doc.getElementById("remote-list").textContent.includes("token"));
  assert.equal(api.polling, true);
  api.closeSettings();
  assert.equal(api.polling, false);
  assert.equal(doc.getElementById("remote-empty").style.display, "none");
});

test("设置页: 新增表单提交 POST, 编辑留空令牌 placeholder, 取消收起", async () => {
  const { window, calls } = bootSettings([]);
  const api = window.__api;
  api.openSettings();
  await flush();
  const doc = window.document;
  assert.equal(doc.getElementById("remote-empty").style.display, "");
  doc.getElementById("btn-remote-add").click();
  assert.equal(doc.getElementById("remote-editor").style.display, "");
  assert.equal(api.editingId, null);
  doc.getElementById("remote-name").value = "Home";
  doc.getElementById("remote-url").value = "http://home.test:8000";
  doc.getElementById("remote-token").value = "tok123";
  doc.getElementById("btn-remote-save").click();
  await flush(); await flush();
  const post = calls.find(c => c.method === "POST" && c.url === "/api/remote-instances");
  assert.ok(post, "应发起 POST /api/remote-instances");
  assert.deepEqual(JSON.parse(post.opt.body),
    { name: "Home", url: "http://home.test:8000", token: "tok123" });
  assert.equal(doc.getElementById("remote-editor").style.display, "none");
  assert.equal(api.editingOpen, false);

  // 编辑已有实例: 令牌框清空并提示地址不变可留空
  const cfg = { id: "n1", name: "Box", url: "http://box.test", has_token: true,
                health: { state: "healthy" } };
  window.fetch = async (url, opt = {}) => {
    const u = String(url), method = (opt.method || "GET").toUpperCase();
    calls.push({ url: u, method, opt });
    if (u === "/api/remote-instances" && method === "GET") {
      return jsonResp({ instances: [cfg] });
    }
    if (u.includes("/api/sessions")) return jsonResp({ sessions: [], remote_instances: [] });
    return jsonResp({ ok: true });
  };
  await window.eval("loadRemoteInstances()");
  doc.querySelector('#remote-list .remote-act[data-act="edit"]').click();
  assert.equal(doc.getElementById("remote-editor").style.display, "");
  assert.equal(doc.getElementById("remote-token").value, "");
  assert.equal(doc.getElementById("remote-token").placeholder,
    api.t("settings_page.remote.013"));
  assert.equal(doc.getElementById("remote-url").value, "http://box.test");
  doc.getElementById("btn-remote-cancel").click();
  assert.equal(doc.getElementById("remote-editor").style.display, "none");
  api.closeSettings();
});

test("设置页: 测试连接展示错误, 重试/移除调用接口并刷新列表", async () => {
  const cfg = { id: "n1", name: "Box", url: "http://box.test", has_token: true,
                health: { state: "unauthorized" } };
  const { window, calls } = bootSettings([cfg]);
  const api = window.__api;
  api.openSettings();
  await flush();
  const doc = window.document;
  doc.getElementById("btn-remote-add").click();
  doc.getElementById("remote-url").value = "http://box.test";
  doc.getElementById("remote-token").value = "wrong";
  doc.getElementById("btn-remote-test").click();
  await flush(); await flush();
  const testCall = calls.find(c => c.method === "POST" && c.url === "/api/remote-instances/test");
  assert.ok(testCall);
  assert.deepEqual(JSON.parse(testCall.opt.body), { url: "http://box.test", token: "wrong" });
  const status = doc.getElementById("remote-save-status");
  assert.ok(status.textContent.includes("401/403"));
  assert.ok(status.classList.contains("err"));
  doc.getElementById("btn-remote-cancel").click();

  // 行内重试: 使用已存配置端点, 更新状态点
  const retryBtn = doc.querySelector('#remote-list .remote-act[data-act="retry"]');
  retryBtn.click();
  await flush(); await flush();
  assert.ok(calls.some(c => c.method === "POST" && c.url === "/api/remote-instances/n1/test"));
  assert.ok(doc.querySelector('#remote-list .remote-dot').classList.contains("healthy"));

  // 移除: 经 confirmDialog 确认后 DELETE, 并刷新列表
  const removeBtn = doc.querySelector('#remote-list .remote-act[data-act="remove"]');
  removeBtn.click();
  await flush(); await flush(); await flush();
  assert.ok(calls.some(c => c.method === "DELETE" && c.url === "/api/remote-instances/n1"));
  api.closeSettings();
});

test("CSS: 健康状态点仅用中性/ok/err 语义色", () => {
  assert.match(CSS, /\.remote-dot\.healthy\s*\{[^}]*background:\s*var\(--ok\)/);
  assert.match(CSS, /\.remote-dot\.unauthorized,\s*[\s\S]*?\.remote-dot\.unreachable\s*\{[^}]*background:\s*var\(--err\)/);
  assert.doesNotMatch(CSS, /\.remote-dot[^}]*var\(--accent\)/);
});
