// tests/web/sa-stream-replay.test.js — 子代理流持久化回放
//
// 契约（subagent_stream 持久化后, 历史回放按真实流重建面板）:
//   1. replaySubagentStreams: 逐事件喂现有渲染管线——卡片获得 _saStream
//      游离列, 内含 prompt 气泡(user_message)/思考/正文/工具卡;
//   2. 终态: ok=true → onSubagentDone 路径置"已完成"+耗时, 侧栏 tab
//      done-ok;
//   3. openSaPanel 后面板内容 = 流列本身（不再是摘要气泡）;
//   4. /api/agents 端点已删: loadSessionHistory 不再 fetch 它。
//
// 测真实产物: jsdom + index.html 骨架 + 完整 defer 序脚本 + marked。
const test = require("node:test");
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

async function setup(sid) {
  const w = loadApp();
  const fetched = [];
  // /api/sessions/{id}/messages 回带持久化流; 其余启动链给空值
  w.fetch = async (url) => {
    fetched.push(String(url));
    return { ok: true, status: 200, json: async () => (
      String(url).includes("/messages") ? {
        session_id: sid,
        // 消息链: 主 agent 派工的 tool_use + tool_result 回执
        // （回执文本带 agent_id, 渲染时工具卡升级成子代理卡）。
        // 格式对齐 renderHistoryMessage: {role, blocks:[...]}
        messages: [{
          role: "assistant", blocks: [
            { type: "tool_use", id: "tu1", name: "agent_tool",
              input: { subagent_type: "explore",
                       description: "调查侧边栏渲染逻辑" } },
          ],
        }, {
          role: "tool", blocks: [
            { type: "tool_result", id: "tu1", name: "agent_tool",
              output: "spawned agent_id: ag1 ok" },
          ],
        }],
        workdir: null,
        subagent_streams: {
          ag1: { events: [
            { type: "user_message", text: "调查侧边栏渲染逻辑" },
            { type: "thinking_start" },
            { type: "thinking_delta", text: "先看 app.js" },
            { type: "thinking_end" },
            { type: "text_delta", text: "调研完毕: " },
            { type: "text_delta", text: "渲染链在 bubbles.js" },
          ], ok: true, duration_s: 35 },
        },
      }
      : String(url).includes("/api/sessions") ? { sessions: [] }
      : {}) };
  };
  await new Promise(r => setTimeout(r, 30));
  w.__state().sessionId = sid;
  return { w, fetched };
}

test("replaySubagentStreams: 流事件重建面板内容(prompt/思考/正文)+终态", async () => {
  const { w } = await setup("s-rp1");
  // 建卡（回放时 spawn 回执升级路径等价: 直接走 started）
  w.onSubagentStarted({ agent_id: "ag1", subagent_type: "explore",
                        description: "调查侧边栏渲染逻辑" }, "s-rp1");
  const card = w.runOf("s-rp1").subagents.ag1;

  w.replaySubagentStreams("s-rp1", {
    ag1: { events: [
      { type: "user_message", text: "调查侧边栏渲染逻辑" },
      { type: "thinking_start" },
      { type: "thinking_delta", text: "先看 app.js" },
      { type: "thinking_end" },
      { type: "text_delta", text: "调研完毕: " },
      { type: "text_delta", text: "渲染链在 bubbles.js" },
    ], ok: true, duration_s: 35 },
  });

  // 流列已建: 卡片持有游离 _saStream
  const stream = card._saStream;
  assert.ok(stream && stream.isConnected !== undefined, "卡片获得流列");
  assert.match(stream.textContent, /调查侧边栏渲染逻辑/, "prompt 气泡在流里");
  assert.match(stream.textContent, /调研完毕: 渲染链在 bubbles.js/,
               "text_delta 顺序拼接");

  // 终态: completed + 耗时
  assert.equal(card.dataset.state, "ok", "ok=true 置已完成");
  assert.match(card.textContent, /已完成/, "状态文本");
  assert.match(card.textContent, /35/, "耗时写入");
});

test("loadSessionHistory 不再请求 /api/agents, 流随 messages 到达", async () => {
  const { w, fetched } = await setup("s-rp2");
  await w.loadSessionHistory("s-rp2");
  assert.ok(!fetched.some(u => u.includes("/api/agents")),
            "不再 fetch /api/agents");
  assert.ok(fetched.some(u => u.includes("/messages")), "拉了 messages");
  const card = w.runOf("s-rp2").subagents && w.runOf("s-rp2").subagents.ag1;
  assert.ok(card, "卡片已建（流回放前需有卡）");
  assert.ok(card._saStream, "流已回放进卡片");
  assert.equal(card.dataset.state, "ok", "终态已置");
});

test("openSaPanel: 面板内容是流列, 摘要机制不复存在", async () => {
  const { w } = await setup("s-rp3");
  w.onSubagentStarted({ agent_id: "ag1", subagent_type: "explore",
                        description: "调查" }, "s-rp3");
  w.replaySubagentStreams("s-rp3", {
    ag1: { events: [{ type: "user_message", text: "查一下" }], ok: true,
           duration_s: 2 },
  });
  const card = w.runOf("s-rp3").subagents.ag1;
  w.openSaPanel("ag1");
  const body = w.document.getElementById("sa-body");
  assert.ok(body.contains(card._saStream), "面板装的是流列本身");
  assert.ok(!body.querySelector(".sa-summary"), "无摘要气泡残留");
  assert.match(body.textContent, /查一下/, "prompt 可见");
});

// ------------------------------------------------------------
// Rune 运行中实时视角: ok=null 保持运行态(不假绿) + 卡片"在跑什么"
// ------------------------------------------------------------

test("ok=null 的运行中流: 回执假绿被纠正回运行态, 不喂 done", async () => {
  const { w } = await setup("s-live1");
  w.onSubagentStarted({ agent_id: "ag1", subagent_type: "explore",
                        description: "调查" }, "s-live1");
  const card = w.runOf("s-live1").subagents.ag1;
  // 模拟 completeToolCard 回执路径翻绿（运行中刷新时 /messages 回执
  // 会先走这条; 无 done 事件纠正就成了假绿）
  w.setToolState(card, "ok");

  w.replaySubagentStreams("s-live1", {
    ag1: { events: [
      { type: "user_message", text: "查" },
      { type: "tool_use_started", name: "grep", input: "x" },
      { type: "tool_result", name: "grep", output: "2 files" },
    ], ok: null, duration_s: null },
  });

  assert.equal(card.dataset.state, "run", "纠正回运行中");
  assert.ok(!card.classList.contains("sa-done-ok"), "无完成绿样式");
  assert.match(card.textContent, /运行中/, "状态文本是运行中");
  assert.ok(!/已完成/.test(card.textContent), "不显示已完成");
});

test("tool_use_started 更新卡片状态行显示当前工具, tool_result 恢复", async () => {
  const { w } = await setup("s-live2");
  w.onSubagentStarted({ agent_id: "ag1", subagent_type: "general",
                        description: "写脚本" }, "s-live2");
  const card = w.runOf("s-live2").subagents.ag1;
  const tstate = () => card.querySelector(".tstate").textContent;

  w.onSubagentEvent({ agent_id: "ag1",
    event: { type: "tool_use_started", name: "bash" } }, "s-live2");
  assert.match(tstate(), /运行中 · bash/, "状态行显示当前工具");

  w.onSubagentEvent({ agent_id: "ag1",
    event: { type: "tool_result", name: "bash", output: "ok" } }, "s-live2");
  assert.equal(tstate(), "运行中", "工具结束恢复运行中");
});

test("#sa-live 悬浮胶囊: 锚在 composer 内输入卡左上角, spawn +1, done 消失", async () => {
  const { w } = await setup("s-live3");
  const bar = w.document.getElementById("sa-live");
  assert.ok(bar, "index.html 有 sa-live 容器");
  assert.ok(bar.hidden, "初始隐藏");
  assert.equal(bar.parentElement.id, "composer",
               "胶囊锚定在 composer 内（绝对定位到输入卡左上角外侧）");
  assert.equal(bar.closest("#input-card"), null,
               "不在输入卡内部（不占对话框布局）");

  w.onSubagentStarted({ agent_id: "ag1", subagent_type: "explore",
                        description: "调查侧边栏" }, "s-live3");
  w.onSubagentStarted({ agent_id: "ag2", subagent_type: "general",
                        description: "写脚本" }, "s-live3");

  assert.ok(!bar.hidden, "有运行中代理时显示");
  // ≥2 代理: 显示计数头 + 逐代理胶囊; 单代理只有胶囊（小, 不喧宾夺主）
  assert.match(bar.textContent, /2 个子智能体运行中/, "多代理计数头");
  assert.equal(bar.querySelectorAll(".sa-live-pill").length, 2, "逐代理胶囊");

  // 点击胶囊直接开对应面板
  bar.querySelectorAll(".sa-live-pill")[1].click();
  assert.match(w.document.getElementById("pane").className, /sa-open/,
               "胶囊点击开侧栏");

  // 切走会话: 胶囊立即重绘——它只显示**当前会话**的运行中代理
  // （全局回合队列同一时刻只有一个会话在跑, 跨会话聚合没有意义）。
  // state 是脚本闭包变量, 经 loadApp 暴露的 __state() 取存取器。
  const visibleBefore = !bar.hidden;
  w.__state().sessionId = "s-other";
  w.syncSaLiveBarForActiveSession();
  assert.ok(bar.hidden, "切到无代理的会话: 胶囊隐藏（不残留上个会话的）");
  w.__state().sessionId = "s-live3";
  w.syncSaLiveBarForActiveSession();
  assert.ok(!bar.hidden && visibleBefore, "切回后胶囊恢复");

  w.onSubagentDone({ agent_id: "ag1", status: "completed",
                     duration_s: 1 }, "s-live3");
  // 剩 1 个: 计数头收起, 只剩单胶囊
  assert.equal(bar.querySelectorAll(".sa-live-pill").length, 1, "终态后 -1");
  assert.doesNotMatch(bar.textContent, /个子智能体运行中/, "单代理无计数头");
  w.onSubagentDone({ agent_id: "ag2", status: "failed",
                     duration_s: 2 }, "s-live3");
  assert.ok(bar.hidden, "全部终态后整颗隐藏");
});

// ------------------------------------------------------------
// 已知限制修复: WS 重连追平（subagent_sync_batch 去重续播）
// ------------------------------------------------------------

test("subagent_sync_batch: 按 _saEvCount 游标去重, 只补缺口", async () => {
  const { w } = await setup("s-sync1");
  w.onSubagentStarted({ agent_id: "ag1", subagent_type: "explore",
                        description: "调查" }, "s-sync1");
  // 断线前已渲染 2 条
  w.onSubagentEvent({ agent_id: "ag1",
    event: { type: "user_message", text: "任务" } }, "s-sync1");
  w.onSubagentEvent({ agent_id: "ag1",
    event: { type: "text_delta", text: "部分" } }, "s-sync1");
  const card = w.runOf("s-sync1").subagents.ag1;
  assert.equal(card._saEvCount, 2);

  // 重连: 服务端补发全量 4 条 → 只应续播 [2,4) 两条
  w.onSubagentSyncBatch({ agents: [{ agent_id: "ag1", events: [
    { type: "user_message", text: "任务" },
    { type: "text_delta", text: "部分" },
    { type: "text_delta", text: "续" },
    { type: "tool_use_started", name: "grep" },
  ]}]}, "s-sync1");

  assert.equal(card._saEvCount, 4, "续播后总数 = 全量");
  const col = card._saStream;
  const text = col.textContent;
  assert.ok(text.includes("续"), "缺口内容补上");
  // user_message 只出现一次（开头 2 条没有重放两遍）
  const bubbles = col.querySelectorAll(".msg-user, [class*='user']");
  const taskText = (col.textContent.match(/任务/g) || []).length;
  assert.equal(taskText, 1, "已渲染的事件不重放");
});

test("subagent_sync_batch: 无卡时兜底建卡再续播", async () => {
  const { w } = await setup("s-sync2");
  // started 丢失（断线窗口内 spawn 的极端时序）: sync 直接到
  w.onSubagentSyncBatch({ agents: [{ agent_id: "ag-new", events: [
    { type: "user_message", text: "窗口内任务" },
  ]}]}, "s-sync2");
  const run = w.runOf("s-sync2");
  assert.ok(run.subagents["ag-new"], "兜底建卡");
  assert.equal(run.subagents["ag-new"].dataset.state, "run", "运行态");
  assert.equal(run.subagents["ag-new"]._saEvCount, 1);
});

test("subagent_sync_batch: 终态后到达不翻状态", async () => {
  const { w } = await setup("s-sync3");
  w.onSubagentStarted({ agent_id: "ag1", subagent_type: "general",
                        description: "写" }, "s-sync3");
  w.onSubagentEvent({ agent_id: "ag1",
    event: { type: "user_message", text: "t" } }, "s-sync3");
  w.onSubagentDone({ agent_id: "ag1", status: "completed",
                     duration_s: 2 }, "s-sync3");
  const card = w.runOf("s-sync3").subagents.ag1;
  assert.equal(card.dataset.state, "ok");
  // done 之后迟到的 sync（服务端只对运行中补发, 这是防御）不应翻回 run
  w.onSubagentSyncBatch({ agents: [{ agent_id: "ag1", events: [
    { type: "user_message", text: "t" },
  ]}]}, "s-sync3");
  assert.equal(card.dataset.state, "ok", "终态不被 sync 翻转");
});

// ------------------------------------------------------------
// 已知限制修复: #sa-live 胶囊上的单代理停止按钮
// ------------------------------------------------------------

test("sa-live 停止按钮: POST cancel, 不冒泡开面板", async () => {
  const { w } = await setup("s-stop1");
  const posts = [];
  w.fetch = async (url, opts) => { posts.push([String(url), opts]); 
    return { ok: true, status: 200, json: async () => ({}) }; };
  w.onSubagentStarted({ agent_id: "ag1", subagent_type: "explore",
                        description: "调查" }, "s-stop1");
  const bar = w.document.getElementById("sa-live");
  const stop = bar.querySelector(".sa-live-stop");
  assert.ok(stop, "胶囊上有停止按钮");
  assert.equal(stop.title, "取消此子智能体");
  stop.click();
  await new Promise(r => setTimeout(r, 10));
  assert.equal(posts.length, 1);
  assert.match(posts[0][0], /\/api\/sessions\/s-stop1\/agents\/ag1\/cancel$/);
  assert.equal(posts[0][1].method, "POST");
});
