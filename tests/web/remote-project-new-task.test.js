// tests/web/remote-project-new-task.test.js — 远端会话按项目归组 + 远端新建任务
//
// 2026-12-19: 项目视图里本地/远端会话按 workdir 同组归类（远端条目带实例徽标）;
// 远程分组头"+"进入带目标实例的草稿, 发送首条消息经 POST /api/sessions
// {instance_id} 在远端建会话, 预选模型先于首条消息走 WS set_model。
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
  renderSessionList, refreshDocTitle, startRemoteDraft, sendCurrent, modelDd, runOf,
  openWsPop, startDraftForTest: () => startDraft(),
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
  const posts = [];
  window.WebSocket = class {
    constructor() { this.readyState = 1; }
    send(payload) { sent.push(JSON.parse(payload)); }
    close() {}
  };
  window.fetch = async (url, opt = {}) => {
    const u = String(url);
    const method = (opt.method || "GET").toUpperCase();
    if (u === "/api/settings") {
      return jsonResp({ permission_mode: "prompt", permission_plan: false,
        thinking_level: "medium", provider_id: "lp1", model_id: "lm1",
        language: "zh", configured: true });
    }
    if (u === "/api/providers") {
      return jsonResp({ providers: [{ id: "lp1", name: "LocalProv",
        enabled: true, models: [{ id: "lm1", name: "LocalModel" }] }],
        active: { provider: "lp1", model: "lm1" } });
    }
    if (u === "/api/remote-instances/n1/providers") {
      return jsonResp({ providers: [{ id: "rp1", name: "RemoteProv",
        enabled: true, models: [{ id: "rm1", name: "RemoteOne" }] }],
        active: { provider: "rp1", model: "rm1" } });
    }
    if (u === "/api/sessions" && method === "POST") {
      const body = JSON.parse(opt.body);
      posts.push(body);
      return jsonResp({ id: "remote:n1:raw-9", workdir: body.workdir || null,
        remote: true, instance_id: "n1", instance_name: "Box" });
    }
    if (u.startsWith("/api/sessions")) return jsonResp({ sessions: [] });
    return jsonResp({});
  };
  const src = FILES.map(f => fs.readFileSync(path.join(STATIC, f), "utf-8")).join("\n;\n");
  window.eval(src + "\n;\n" + EXTRA);
  return { window, api: window.__api, sent, posts };
}

const tick = () => new Promise(r => setTimeout(r, 0));

function seed(api) {
  api.state.remoteInstances = [
    { id: "n1", name: "Box", url: "http://box:8000", health: { state: "healthy" } },
  ];
  api.state.sessions = [
    { id: "remote:n1:20261218-090000", remote: true, instance_id: "n1",
      instance_name: "Box", remote_id: "20261218-090000", title: "RemoteP",
      workdir: "D:\\proj", mtime: 300, pinned: false, archived: false },
    { id: "20261219-010000", title: "LocalP", workdir: "D:\\proj", mtime: 200,
      pinned: false, archived: false },
    { id: "remote:n1:20261218-080000", remote: true, instance_id: "n1",
      instance_name: "Box", remote_id: "20261218-080000", title: "Loose",
      workdir: null, mtime: 100, pinned: false, archived: false },
  ];
}

test("项目视图: 本地/远端严格分项目组, 远程标识只挂项目头", async () => {
  const { window, api } = boot();
  await tick(); await tick();
  seed(api);
  api.renderSessionList();
  const doc = window.document;
  // 同一 workdir 的本地/远端会话分属两个独立项目组, 不混排
  const heads = [...doc.querySelectorAll(".project-item")]
    .filter(e => e.dataset.wd === "D:\\proj");
  assert.equal(heads.length, 2, "同路径应分成本地组与远端组两个项目组");
  const localHead = heads.find(e => !e.dataset.instanceId);
  const remoteHead = heads.find(e => e.dataset.instanceId === "n1");
  assert.ok(localHead && remoteHead);
  assert.equal(localHead.querySelector(".p-count").textContent, "1");
  assert.equal(localHead.querySelector(".p-remote"), null, "本地项目组不应有远程标识");
  assert.ok(localHead.querySelector(".p-del"), "本地项目组保留移除按钮");
  assert.equal(remoteHead.querySelector(".p-count").textContent, "1");
  const badge = remoteHead.querySelector(".p-remote");
  assert.ok(badge && badge.classList.contains("all"), "远端项目组头带实例徽标");
  assert.equal(badge.querySelector(".p-inst").textContent, "Box");
  assert.equal(badge.dataset.tip, "远程会话 · Box");
  assert.equal(remoteHead.querySelector(".p-del"), null, "远端项目组不提供移除项目");

  const itemsOf = head => {
    const out = [];
    let n = head.nextElementSibling;
    while (n && n.classList.contains("session-item")) { out.push(n); n = n.nextElementSibling; }
    return out;
  };
  const localItems = itemsOf(localHead);
  assert.deepEqual(localItems.map(e => e.dataset.id), ["20261219-010000"]);
  const remoteItems = itemsOf(remoteHead);
  assert.deepEqual(remoteItems.map(e => e.dataset.id), ["remote:n1:20261218-090000"]);
  assert.equal(remoteItems[0].querySelector(".s-inst"), null);
  assert.equal(remoteItems[0].querySelector(".s-remote-ico"), null);
  assert.ok(remoteItems[0].querySelector(".s-pin"), "远端会话仍可置顶");
  assert.equal(remoteItems[0].querySelector(".s-arc"), null, "远端会话无归档按钮");
  assert.equal(localItems[0].querySelector(".s-inst"), null);
  assert.equal(localItems[0].querySelector(".s-remote-ico"), null);
  // 项目视图压轴的远程分组只剩"没选目录"的远端任务
  const looseRemote = [...doc.querySelectorAll(".session-item.remote-item")];
  assert.deepEqual(looseRemote.map(e => e.dataset.id),
    ["remote:n1:20261218-080000"]);
});

test("远程分组头 '+': 进入带目标实例的草稿, 模型下拉切远端清单", async () => {
  const { window, api } = boot();
  await tick(); await tick();
  seed(api);
  api.renderSessionList();
  const doc = window.document;
  const add = doc.querySelector('.remote-group-head[data-instance-id="n1"] .remote-group-add');
  assert.ok(add, "远程分组头应有新建任务按钮");
  add.click();
  assert.equal(api.state.draft, true);
  assert.equal(api.state.draftRemote, "n1");
  const chip = doc.getElementById("draft-remote-chip");
  assert.ok(chip, "草稿态应出现远端目标 chip");
  assert.equal(chip.querySelector(".ws-name").textContent, "Box");
  await tick(); await tick();
  assert.equal(api.modelDd.getValue(), "rp1|rm1", "模型应预选远端 active");
});

test("远端草稿发送: POST 带 instance_id, 预选模型先于首条消息下发", async () => {
  const { window, api, sent, posts } = boot();
  await tick(); await tick();
  seed(api);
  api.startRemoteDraft("n1");
  await tick(); await tick();
  api.state.draftRemoteModel = "rp1|rm1";   // 模拟用户在下拉里选过
  window.document.getElementById("input").value = "hello remote";
  await api.sendCurrent();
  await tick(); await tick();
  assert.equal(api.state.draft, false);
  assert.equal(posts.length, 1);
  assert.equal(posts[0].instance_id, "n1");
  const modelIdx = sent.findIndex(m => m.type === "set_model"
    && m.provider_id === "rp1" && m.model_id === "rm1");
  const userIdx = sent.findIndex(m => m.type === "user" && m.text === "hello remote");
  assert.ok(modelIdx >= 0, "应下发 set_model");
  assert.ok(userIdx > modelIdx, "set_model 必须先于首条消息");
});

test("项目组 '+' 与折叠: 远端组走该实例, 本地组走本地, 同路径互不干扰", async () => {
  const { window, api, posts } = boot();
  await tick(); await tick();
  api.state.remoteInstances = [
    { id: "n1", name: "Box", url: "http://box:8000", health: { state: "healthy" } },
  ];
  api.state.sessions = [
    { id: "remote:n1:20261218-091000", remote: true, instance_id: "n1",
      instance_name: "Box", remote_id: "20261218-091000", title: "RemoteOnly",
      workdir: "D:\\workplace\\zhihuiyuanqu", mtime: 300,
      pinned: false, archived: false },
    { id: "20261219-020000", title: "SamePathLocal",
      workdir: "D:\\both\\proj", mtime: 200, pinned: false, archived: false },
    { id: "remote:n1:20261218-090500", remote: true, instance_id: "n1",
      instance_name: "Box", remote_id: "20261218-090500", title: "SamePathRemote",
      workdir: "D:\\both\\proj", mtime: 210, pinned: false, archived: false },
  ];
  api.renderSessionList();
  const doc = window.document;
  const headOf = (wd, iid) => [...doc.querySelectorAll(".project-item")]
    .find(e => e.dataset.wd === wd && (e.dataset.instanceId || null) === (iid || null));

  // 远端标识在项目头, 组内条目不再重复图标/实例名
  const remoteHead = headOf("D:\\workplace\\zhihuiyuanqu", "n1");
  const pBadge = remoteHead.querySelector(".p-remote");
  assert.ok(pBadge && pBadge.classList.contains("all"), "远端项目组头应有实例徽标");
  assert.equal(pBadge.querySelector(".p-inst").textContent, "Box");
  assert.ok(pBadge.querySelector("svg"));
  const remoteRow = [...doc.querySelectorAll(".session-item.in-project")]
    .find(e => e.dataset.id === "remote:n1:20261218-091000");
  assert.ok(remoteRow, "远端会话应归入该项目组");
  assert.equal(remoteRow.querySelector(".s-remote-ico"), null);
  assert.equal(remoteRow.querySelector(".s-inst"), null);

  // 点 "+" 进远端草稿, 带该 workdir 与远端 chip; 发送 POST 带 instance_id + workdir
  remoteHead.querySelector(".p-add").click();
  assert.equal(api.state.draft, true);
  assert.equal(api.state.draftRemote, "n1");
  assert.equal(api.state.draftDir, "D:\\workplace\\zhihuiyuanqu");
  const chip = doc.getElementById("draft-remote-chip");
  assert.ok(chip, "应出现远端目标 chip");
  const wsChip = doc.getElementById("ws-chip");
  assert.ok(wsChip.classList.contains("on"), "目录 chip 应为已选态");
  assert.equal(wsChip.querySelector(".ws-name").textContent, "zhihuiyuanqu");
  assert.equal(wsChip.title, "D:\\workplace\\zhihuiyuanqu");
  assert.ok(wsChip.classList.contains("remote-locked"),
    "远端草稿的目录 chip 应为只读锁定态");
  assert.equal(wsChip.querySelector(".ws-x"), null, "不应提供清除目录按钮");
  // 点目录 chip 不能弹出本机目录选择器/已有项目列表
  wsChip.click();
  assert.equal(doc.getElementById("ws-pop"), null, "远端草稿不能打开本机目录选择");
  assert.equal(api.state.draftDir, "D:\\workplace\\zhihuiyuanqu");
  await tick(); await tick();
  // 发送后后台 loadSessions 会重拉列表: 模拟服务端列表已含新建会话
  // (真实后端 note_remote_session_created 已注入缓存, 这里回显 state)
  const origFetch = window.fetch;
  window.fetch = async (url, opt = {}) => {
    if (String(url).startsWith("/api/sessions")
        && (opt.method || "GET").toUpperCase() === "GET") {
      return jsonResp({ sessions: api.state.sessions,
        remote_instances: api.state.remoteInstances });
    }
    return origFetch(url, opt);
  };
  window.document.getElementById("input").value = "远端新任务";
  await api.sendCurrent();
  await tick(); await tick();
  assert.equal(posts.length, 1);
  assert.equal(posts[0].instance_id, "n1");
  assert.equal(posts[0].workdir, "D:\\workplace\\zhihuiyuanqu");
  const created = api.state.sessions.find(s => s.id === "remote:n1:raw-9");
  assert.ok(created, "乐观条目应入库");
  assert.equal(created.workdir, "D:\\workplace\\zhihuiyuanqu",
    "乐观条目应带远端返回 workdir, 归入远端项目组而非无目录分组");
  api.renderSessionList();
  assert.equal(headOf("D:\\workplace\\zhihuiyuanqu", "n1").querySelector(".p-count").textContent, "2");

  // 同路径本地组/远端组各自独立: 本地 "+" 走本地, 远端 "+" 走远端
  headOf("D:\\both\\proj", null).querySelector(".p-add").click();
  assert.equal(api.state.draft, true);
  assert.equal(api.state.draftRemote, null);
  assert.equal(api.state.draftDir, "D:\\both\\proj");
  headOf("D:\\both\\proj", "n1").querySelector(".p-add").click();
  assert.equal(api.state.draftRemote, "n1");
  assert.equal(api.state.draftDir, "D:\\both\\proj");
  // 项目头折叠态互不影响: 折叠远端组后本地组仍展开
  headOf("D:\\both\\proj", "n1").click();
  api.renderSessionList();
  assert.ok(api.state.collapsedProjects.has("remote:n1:D:\\both\\proj"));
  assert.ok(!api.state.collapsedProjects.has("D:\\both\\proj"));
  assert.ok(headOf("D:\\both\\proj", null).nextElementSibling.classList.contains("session-item"));
});

test("远端置顶会话: 项目/时间视图都进已置顶块, 不隐藏不重复", async () => {
  const { window, api } = boot();
  await tick(); await tick();
  api.state.remoteInstances = [
    { id: "n1", name: "Box", url: "http://box:8000", health: { state: "healthy" } },
  ];
  api.state.sessions = [
    { id: "remote:n1:20261218-100000", remote: true, instance_id: "n1",
      instance_name: "Box", remote_id: "20261218-100000", title: "PinnedLoose",
      workdir: null, mtime: 300, pinned: true, archived: false },
    { id: "remote:n1:20261218-100100", remote: true, instance_id: "n1",
      instance_name: "Box", remote_id: "20261218-100100", title: "PinnedProj",
      workdir: "D:\\rproj", mtime: 290, pinned: true, archived: false },
    { id: "remote:n1:20261218-090000", remote: true, instance_id: "n1",
      instance_name: "Box", remote_id: "20261218-090000", title: "NormalLoose",
      workdir: null, mtime: 200, pinned: false, archived: false },
    { id: "20261219-010000", title: "LocalPinned", workdir: null,
      mtime: 280, pinned: true, archived: false },
  ];
  api.renderSessionList();
  const doc = window.document;

  // 项目视图: 两条远端置顶均在「已置顶」块, 不在底部远程分组/项目组重复出现
  const items = [...doc.querySelectorAll(".session-item")];
  const pinnedIds = ["remote:n1:20261218-100000", "remote:n1:20261218-100100",
    "20261219-010000"];
  for (const id of pinnedIds) {
    const hits = items.filter(e => e.dataset.id === id);
    assert.equal(hits.length, 1, id + " 应且仅应出现一次");
    assert.ok(hits[0].classList.contains("pinned"));
  }
  const projItem = items.find(e => e.dataset.id === "remote:n1:20261218-100100");
  assert.ok(projItem.querySelector(".s-remote-ico"), "置顶块里远端条目仍带远程图标");
  assert.equal(projItem.querySelector(".s-inst").textContent, " · Box");
  const remoteGroupItems = [...doc.querySelectorAll(".session-item.remote-item")];
  assert.deepEqual(remoteGroupItems.map(e => e.dataset.id),
    ["remote:n1:20261218-090000"]);
  // 已置顶块在列表最前(位于项目组/远程分组之前)
  assert.ok(items.indexOf(projItem) < items.indexOf(remoteGroupItems[0]));

  // 时间视图: 远端置顶同样进已置顶块, 不落入底部远程分组
  api.state.sideTab = "group";
  api.renderSessionList();
  const items2 = [...doc.querySelectorAll(".session-item")];
  for (const id of pinnedIds) {
    assert.equal(items2.filter(e => e.dataset.id === id).length, 1,
      "时间视图 " + id + " 应出现一次");
  }
  const rg2 = [...doc.querySelectorAll(".session-item.remote-item")];
  assert.deepEqual(rg2.map(e => e.dataset.id),
    ["remote:n1:20261218-090000"]);
});

test("远端会话无归档入口: 行内无归档钮, 顶栏菜单无归档项, 本地保留", async () => {
  const { window, api } = boot();
  await tick(); await tick();
  seed(api);
  const doc = window.document;
  api.state.draft = false;
  api.state.sessionId = "remote:n1:20261218-090000";
  api.renderSessionList();
  api.refreshDocTitle();
  const remoteRow = doc.querySelector('.session-item[data-id="remote:n1:20261218-090000"]');
  assert.ok(remoteRow, "远端会话行存在");
  assert.ok(remoteRow.querySelector(".s-pin"), "远端会话仍可置顶");
  assert.equal(remoteRow.querySelector(".s-arc"), null, "远端会话行内不应有归档钮");
  const localRow = doc.querySelector('.session-item[data-id="20261219-010000"]');
  assert.ok(localRow.querySelector(".s-arc"), "本地会话保留归档钮");

  doc.getElementById("doc-more").click();
  let opts = [...doc.querySelectorAll(".dd-pop .dd-opt .dd-txt")]
    .map(e => e.textContent);
  assert.ok(opts.some(x => x.includes("置顶")), "菜单应有置顶项");
  assert.ok(!opts.some(x => x.includes("归档")), "远端会话菜单不应有归档项");
  doc.getElementById("doc-more").click();   // 关闭菜单

  api.state.sessionId = "20261219-010000";
  api.refreshDocTitle();
  doc.getElementById("doc-more").click();
  opts = [...doc.querySelectorAll(".dd-pop .dd-opt .dd-txt")]
    .map(e => e.textContent);
  assert.ok(opts.some(x => x.includes("归档")), "本地会话菜单保留归档项");
});

test("远端草稿禁止选本机目录: 无目录时隐藏目录 chip, 点开实例无本机目录入口", async () => {
  const { window, api } = boot();
  await tick(); await tick();
  seed(api);
  api.renderSessionList();
  const doc = window.document;
  doc.querySelector('.remote-group-head[data-instance-id="n1"] .remote-group-add').click();
  assert.equal(api.state.draft, true);
  assert.equal(api.state.draftRemote, "n1");
  assert.equal(api.state.draftDir, null);
  const chip = doc.getElementById("ws-chip");
  assert.equal(chip.style.display, "none", "无远端目录时隐藏目录 chip");
  assert.ok(!chip.classList.contains("on"));
  chip.click();
  assert.equal(doc.getElementById("ws-pop"), null, "不应打开本机目录选择器");
  assert.equal(api.state.draftDir, null);

  // 刚性守卫: 即使直接调用 openWsPop 也不会在远端草稿里弹本机目录
  api.openWsPop(chip);
  assert.equal(doc.getElementById("ws-pop"), null, "openWsPop 在远端草稿下应直接拒绝");

  // 切回本地新建仍可选择本机目录(入口正常)
  api.startDraftForTest();
  const localChip = doc.getElementById("ws-chip");
  assert.notEqual(localChip.style.display, "none");
  localChip.click();
  assert.ok(doc.getElementById("ws-pop"), "本地草稿目录 chip 仍可打开选择");
});
