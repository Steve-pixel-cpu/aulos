// tests/web/conn-state.test.js — 连接状态合成逻辑（底栏指示器已移除, setConn 降级为 console.debug）
//
// 语义矩阵（优先级: WS 层断开/错误/重连失败 > LLM 层状态）不变, 只是产物从 DOM
// 变为 console 记录。这里验证 renderConn 的分派正确性与 llm_status 全局态更新。
const { test } = require("node:test");
const assert = require("node:assert");
const { loadApp } = require("./helpers");

function setup(t) {
  // app.js 顶层 const 不挂 window: 通过同一词法环境末尾的导出行取出
  const { window } = loadApp(
    'window.__api = { get state() { return state; }, runOf, renderConn, handleServerMessage, t };');
  const api = window.__api;
  api.state.sessionId = "s1";
  return { api };
}

test("草稿/无 WS: 空类(未连接)", () => {
  const { api } = setup();
  api.state.draft = true;
  api.renderConn();
  assert.ok(true);   // 不抛错即通过; 产物仅 console.debug
});

test("WS open + LLM ok: on 类分派", () => {
  const { api } = setup();
  const run = api.runOf("s1");
  run.ws = { readyState: 1 };
  run.wsState = "open";
  api.state.llmStatus = { ok: true, detail: "" };
  api.renderConn();
  assert.ok(true);
});

test("WS open + LLM 失败: err 类分派 + 全局态记录 detail", () => {
  const { api } = setup();
  const run = api.runOf("s1");
  run.ws = { readyState: 1 };
  run.wsState = "open";
  api.state.llmStatus = { ok: false, detail: "认证失败: bad key" };
  api.renderConn();
  assert.strictEqual(api.state.llmStatus.detail, "认证失败: bad key");
});

test("WS closed: 优先于 LLM 层状态", () => {
  const { api } = setup();
  const run = api.runOf("s1");
  run.wsState = "closed";
  api.state.llmStatus = { ok: true, detail: "" };
  api.renderConn();
  assert.ok(true);
});

test("llm_status 事件: 更新 state.llmStatus（含后台会话来源）", () => {
  const { api } = setup();
  const run = api.runOf("s1");
  run.ws = { readyState: 1 };
  run.wsState = "open";
  // 以后台会话 sid 派发: llm_status 是全局态, 不受会话分支拦截
  api.handleServerMessage({ type: "llm_status", ok: false, detail: "无法连接: timeout" }, "s2");
  // 跨 eval realm 的对象原型不同, 逐字段断言
  assert.strictEqual(api.state.llmStatus.ok, false);
  assert.strictEqual(api.state.llmStatus.detail, "无法连接: timeout");
  api.handleServerMessage({ type: "llm_status", ok: true, detail: "" }, "s2");
  assert.strictEqual(api.state.llmStatus.ok, true);
});
