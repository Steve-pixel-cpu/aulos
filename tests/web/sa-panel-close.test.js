"use strict";
/* 面板 ✕ = 关面板 + 终止 worker（20261219: 只收面板思考流还在动的现场） */
const test = require("node:test").test;
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { makeDom } = require("./helpers");

const STATIC = path.join(__dirname, "..", "..", "static");
const FILES = ["i18n/zh.js", "i18n/en.js", "i18n/i18n.js", "vendor/marked.umd.js",
  "ui-dialogs.js", "notify.js", "app.js", "settings-extras.js",
  "desktop.js", "bubbles.js", "msg-extras.js", "ws-handlers.js",
  "sidebar.js", "settings-page.js"];

function loadApp() {
  const html = fs.readFileSync(path.join(STATIC, "index.html"), "utf-8")
    .replace(/<script[\s\S]*?<\/script>/g, "")
    .replace(/<link[^>]*rel="stylesheet"[^>]*>/g, "");
  const window = makeDom(html);
  const src = FILES.map(f => fs.readFileSync(path.join(STATIC, f), "utf-8")).join("\n;\n");
  window.eval(src + "\n;\nwindow.__state = () => state;");
  return window;
}

test("面板 ✕: 关面板并对运行中 worker 发 cancel", async () => {
  const w = loadApp();
  const st = w.__state();
  st.sessionId = "sp1";
  const posts = [];
  w.fetch = async (u, opts) => {
    const url = String(u);
    if (url.includes("/api/sessions") && !url.includes("/agents/")) {
      return { ok: true, status: 200, json: async () => ({ sessions: [] }) };
    }
    if (opts && opts.method === "POST") posts.push([url, opts.method]);
    return { ok: true, status: 200, json: async () => ({}) };
  };
  w.onSubagentStarted({ agent_id: "agP", subagent_type: "general",
                        description: "调研比尔猜想" }, "sp1");
  w.eval("openSaPanel")("agP");
  assert.match(w.document.getElementById("pane").className, /sa-open/,
               "面板已开");
  assert.equal(posts.length, 0, "打开不发请求");
  w.document.getElementById("sa-close").click();
  assert.ok(!w.document.getElementById("pane").className.includes("sa-open"),
            "面板已收");
  await new Promise(r => setTimeout(r, 10));
  assert.equal(posts.length, 1, "✕ 触发一次 cancel");
  assert.match(posts[0][0],
    /\/api\/sessions\/sp1\/agents\/agP\/cancel$/, "cancel 路径正确");
  assert.equal(posts[0][1], "POST");
  // UI 立即止血: 状态行当场停住(不等终态信封——remote 404 时信封永不来)
  const runP = st.runs["sp1"];
  const cP = runP && runP.subagents ? runP.subagents.agP : null;
  assert.equal(cP.dataset.state, "run", "真正状态仍由 done 翻转");
  assert.match(cP.querySelector(".tstate").textContent, /已中断/,
               "思考滚动当场停住");
});

test("面板 ✕: 已终态的 worker 不发 cancel", async () => {
  const w = loadApp();
  const st = w.__state();
  st.sessionId = "sp2";
  const posts = [];
  w.fetch = async (u, opts) => {
    const url = String(u);
    if (url.includes("/api/sessions") && !url.includes("/agents/")) {
      return { ok: true, status: 200, json: async () => ({ sessions: [] }) };
    }
    if (opts && opts.method === "POST") posts.push(url);
    return { ok: true, status: 200, json: async () => ({}) };
  };
  w.onSubagentStarted({ agent_id: "agQ", subagent_type: "explore",
                        description: "查" }, "sp2");
  w.onSubagentDone({ agent_id: "agQ", status: "completed",
                     duration_s: 1 }, "sp2");
  w.openSaPanel("agQ");
  w.document.getElementById("sa-close").click();
  await new Promise(r => setTimeout(r, 10));
  assert.equal(posts.length, 0, "终态 worker 关面板不发 cancel");
});

test("切会话收起面板: 不取消 worker(skipCancel)", async () => {
  const w = loadApp();
  const st = w.__state();
  st.sessionId = "sp3";
  const posts = [];
  w.fetch = async (u, opts) => {
    const url = String(u);
    if (url.includes("/api/sessions") && !url.includes("/agents/")) {
      return { ok: true, status: 200, json: async () => ({ sessions: [] }) };
    }
    if (opts && opts.method === "POST") posts.push(url);
    return { ok: true, status: 200, json: async () => ({}) };
  };
  w.onSubagentStarted({ agent_id: "agR", subagent_type: "explore",
                        description: "查" }, "sp3");
  w.openSaPanel("agR");
  w.syncSaPanelForActiveSession();   // 切会话路径
  await new Promise(r => setTimeout(r, 10));
  assert.equal(posts.length, 0, "切会话收面板不杀 worker");
});
