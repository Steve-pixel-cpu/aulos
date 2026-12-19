// tests/web/sidebar-reveal.test.js — 「显示更多」递进展开 / 折叠状态不应被
// renderSessionList 的签名早退吞掉（点击后必须重绘）。
const test = require("node:test");
const assert = require("node:assert/strict");
const { loadApp } = require("./helpers");

const EXTRA = `
window.__api = {
  get state() { return state; },
  renderSessionList, toggleProject, loadSessions, t,
};
`;

function jsonResp(data) {
  return { ok: true, status: 200, json: async () => data, text: async () => JSON.stringify(data) };
}

function mkSess(i, o = {}) {
  return {
    id: "20261218-12000" + i, title: "S" + i, mtime: 100 + i,
    message_count: 1, workdir: o.workdir === undefined ? null : o.workdir,
    archived: false, pinned: !!o.pinned, permission_mode: "default", plan_active: false,
  };
}

async function boot(sessions) {
  const { window } = loadApp(EXTRA);
  window.WebSocket = class { constructor() {} close() {} send() {} };
  window.fetch = async (url) => {
    const u = String(url);
    if (u.includes("/api/sessions")) {
      if (u.includes("/search")) return jsonResp({});
      return jsonResp({ sessions, remote_instances: [] });
    }
    return jsonResp({});
  };
  await window.eval("loadSessions()");
  const api = window.__api;
  api.state.tasksReveal = 5;
  api.state.projectReveal.clear();
  api.state.collapsedTasks = false;
  api.state.collapsedProjects.clear();
  api.renderSessionList();
  return { window, api };
}

test("任务区「显示更多」点击后应展开并逐步递增", async () => {
  const sessions = Array.from({ length: 7 }, (_, i) => mkSess(i));
  const { window, api } = await boot(sessions);
  const doc = window.document;
  const rows = () => [...doc.querySelectorAll(".session-item.in-tasks:not(.remote-item)")];
  assert.equal(rows().length, 5);
  const more = doc.querySelector(".show-more-row.in-tasks");
  assert.ok(more);
  more.click();
  assert.equal(api.state.tasksReveal, 7);
  assert.equal(rows().length, 7);
  // 全部展开后底部行变为「收起」(extra=0, .open)
  const more2 = doc.querySelector(".show-more-row.in-tasks");
  assert.ok(more2 && more2.classList.contains("open"));
  assert.equal(more2.querySelector(".sm-txt").textContent, window.__api.t("sidebar.093"));
  assert.equal(window.localStorage.getItem("xc-tasks-reveal"), "7");
  // 再点「收起」回到首屏 5 条
  more2.click();
  assert.equal(api.state.tasksReveal, 5);
  assert.equal(rows().length, 5);
  assert.ok(doc.querySelector(".show-more-row.in-tasks"));
});

test("项目区「显示更多」与项目折叠点击后应重绘", async () => {
  const wd = "D:\\work\\proj";
  const sessions = Array.from({ length: 7 }, (_, i) => mkSess(i, { workdir: wd }));
  sessions.push(mkSess(9));
  const { window, api } = await boot(sessions);
  const doc = window.document;
  const projItems = () => [...doc.querySelectorAll(".session-item.in-project")];
  assert.equal(projItems().length, 5);
  const more = doc.querySelector(".show-more-row:not(.in-tasks)");
  assert.ok(more, "项目组应有显示更多");
  more.click();
  assert.equal(api.state.projectReveal.get(wd), 7);
  assert.equal(projItems().length, 7);

  // 折叠项目: 只改 state.collapsedProjects, 必须触发重绘隐藏项目内会话
  api.toggleProject(wd);
  assert.equal(api.state.collapsedProjects.has(wd), true);
  assert.equal(projItems().length, 0);
  api.toggleProject(wd);
  assert.equal(api.state.collapsedProjects.has(wd), false);
  assert.equal(projItems().length, 7);
});
