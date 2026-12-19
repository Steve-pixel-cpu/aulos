// tests/web/explore-and-file-panel.test.js — 探索过程自动折叠 & 文件名胶囊右侧预览
const test = require("node:test");
const assert = require("node:assert/strict");
const { loadApp } = require("./helpers");

/* 秒表收口: 活折叠组(beginTurnLiveGroup)与 #thinking 的 interval 不清
 * 会吊住 node --test; 必须用 jsdom 自己的 clearInterval */
test.afterEach(() => {
  const w = (globalThis.__lastWin || {});
  const doc = w.document;
  doc && doc.querySelectorAll && doc.querySelectorAll(".explore-group").forEach(g => {
    if (g._timer && w.clearInterval) { w.clearInterval(g._timer); g._timer = null; }
  });
  const th = doc && doc.getElementById && doc.getElementById("thinking");
  if (th && th._timer && w.clearInterval) { w.clearInterval(th._timer); th._timer = null; }
  (w.__runs || []).forEach(r => { r._turnT0 = null; });
});

test("探索过程自动折叠: 最终答复前的工具组、思考行与过渡说明收口为单行 .explore-group", () => {
  const { window } = loadApp();
  const col = window.colOf("s-exp-1");
  col.classList.add("on");

  window.addUserBubble("帮我改音量条", null, col);

  const think = window.document.createElement("div");
  think.className = "think-row";
  think.textContent = "思考 · 3秒";
  col.appendChild(think);

  window.addAssistantBubble("<p>我先看一下 music.js</p>", "我先看一下 music.js", col);

  const tg = window.document.createElement("div");
  tg.className = "tool-group";
  tg._ms = 12400;
  tg.innerHTML = '<div class="tg-body"><div class="tool-row" data-tool="read_file" data-state="ok"></div><div class="tool-row" data-tool="edit_file" data-state="ok"></div></div>';
  col.appendChild(tg);

  window.addAssistantBubble("<p>已完成音量条进度填充。</p>", "已完成音量条进度填充。", col);

  window.collapseFinishedToolGroups(col);

  const exp = col.querySelector(".explore-group");
  assert.ok(exp, "生成 .explore-group 折叠容器");
  assert.equal(exp.classList.contains("collapsed"), true, "默认折叠");
  // 参考形态两层折叠: 第一层=耗时行; 展开后第二层=摘要行(灰底条),
  // 再展开第二层才见完整轨迹(.eg-trace)
  assert.match(exp.querySelector(".eg-worked-txt").textContent, /^(12s| 2 项操作)$/, "头部主行显示耗时或操作数(无 ts 时墙钟回落工具累计 12.4s)");
  assert.match(exp.querySelector(".eg-label").textContent, /查阅了 1 个文件、修改了 1 个文件/, "摘要行按工具类型生成自然短语");

  // 最终答复留在外层(无头像形态)
  const topAsst = col.querySelectorAll(":scope > .msg.assistant");
  assert.equal(topAsst.length, 1, "外层只保留最终一条助手答复");
  assert.equal(topAsst[0].querySelector(".avatar"), null, "无头像形态");

  // 第一层展开: body 显示摘要条, 但轨迹仍隐藏(二层收起)
  exp.querySelector(".eg-head").click();
  assert.equal(exp.classList.contains("collapsed"), false, "一层点击展开");
  const sub = exp.querySelector(".eg-sub");
  const trace = exp.querySelector(".eg-trace");
  assert.ok(sub, "二层摘要条存在");
  assert.equal(trace.hidden, true, "二层默认收起, 不直接暴露轨迹");

  // 第二层展开: 轨迹可见, 思考行 + 过渡说明 + 工具组均收进 .eg-trace
  sub.click();
  assert.equal(sub.classList.contains("collapsed"), false, "二层点击展开");
  assert.equal(trace.hidden, false, "展开后轨迹可见");
  assert.equal(trace.children.length, 3, "思考行 + 过渡说明 + 工具组均收进 .eg-trace");
});

test("整轮墙钟: 落盘 ts 差值驱动「Worked for」——工具全短但思考久的轮次也显示", () => {
  const { window } = loadApp();
  const col = window.colOf("s-exp-wall");
  col.classList.add("on");

  // 轮首 user 气泡带落盘 ts; 之后仅 0.2s 的工具 + 一条 4s 后落盘的最终答复
  // (工具累计 <1s、墙钟 4s: 旧逻辑不显示耗时行, 新逻辑按墙钟显示)
  window.addUserBubble("查一下", null, col, "2026-12-12T10:00:00+08:00");
  const tg = window.document.createElement("div");
  tg.className = "tool-group";
  tg.innerHTML = '<div class="tg-body"><div class="tool-row" data-tool="grep" data-state="ok"></div></div>';
  col.appendChild(tg);
  window.addAssistantBubble("<p>查完了。</p>", "查完了。", col, "2026-12-12T10:00:04+08:00");

  window.collapseFinishedToolGroups(col);

  const exp = col.querySelector(".explore-group");
  assert.ok(exp, "生成折叠容器");
  const txt = exp.querySelector(".eg-worked-txt");
  assert.ok(txt, "墙钟 4s ≥1s: 头部出现耗时行(旧工具口径 0.2s 不会出现)");
  assert.match(txt.textContent, /^4s$/, "耗时取 user→最终答复落盘 ts 差值 4s");

  // 墙钟 <1s 的短轮次: 耗时行仍按门槛隐藏, 不出 "0.x s" 噪音
  const col2 = window.colOf("s-exp-short");
  col2.classList.add("on");
  window.addUserBubble("在吗", null, col2, "2026-12-12T11:00:00+08:00");
  window.addAssistantBubble("<p>在。</p>", "在。", col2, "2026-12-12T11:00:00+08:00");
  window.collapseFinishedToolGroups(col2);
  const exp2 = col2.querySelector(".explore-group");
  if (exp2) {
    const t2 = exp2.querySelector(".eg-worked-txt");
    assert.ok(!t2 || t2.textContent === "", "同秒轮次墙钟 <1s: 不显示耗时行");
  }
});

test("文件名胶囊渲染与右侧 #file-panel 预览定位行号", async () => {
  // 注入 __api: state 是 eval 词法环境的顶层 const, 不挂 window;
  // 经 extra 代码暴露 getter 才能设置 state.sessionId(20261210 权限收敛测试需要)
  const { window } = loadApp('window.__api = { get state() { return state; } };');
  // 会话绑定 workdir: fileRefInWorkdir 需要它做树内判定(20261210 权限收敛)
  const run = window.runOf("s-fp-1");
  run.currentWorkdir = "D:/repo";
  window.__api.state.sessionId = "s-fp-1";
  const calls = [];
  const origFetch = window.fetch;
  window.fetch = async (url, opt) => {
    calls.push(String(url));
    if (String(url).startsWith("/api/file")) {
      return {
        ok: true,
        json: async () => ({
          path: "D:/repo/static/app.css",
          rel_path: "static/app.css",
          name: "app.css",
          ext: "css",
          total_lines: 3,
          truncated: false,
          content: "body {\n  color: red;\n}\n",
        }),
      };
    }
    return origFetch(url, opt);
  };

  const col = window.colOf("s-fp-1");
  window.addAssistantBubble(
    '<p>已修改 <a href="file:///D:/repo/static/app.css#L2-L3">app.css</a>、<code>music.js:12</code>，版本号 <code>v5.6.1</code> 不应误判。外部文件 <a href="file:///E:/elsewhere/x.py">x.py</a> 不该成胶囊。</p>',
    "已修改",
    col,
  );

  const refs = col.querySelectorAll(".file-ref");
  assert.equal(refs.length, 2, "树内两处(链接+行内代码)成胶囊; 树外 x.py 与 v5.6.1 不该");
  assert.equal(refs[0].querySelector(".fr-badge").textContent, "{}", "CSS 徽标为 {}");
  assert.equal(refs[1].querySelector(".fr-badge").textContent, "JS", "JS 徽标为 JS");

  // 点击第一枚文件胶囊 -> 打开右侧 #file-panel 并高亮 L2-L3
  refs[0].click();
  await new Promise(r => setTimeout(r, 30));

  const pane = window.document.getElementById("pane");
  assert.equal(pane.classList.contains("file-open"), true, "右侧文件面板已打开");
  assert.ok(calls.some(u => u.startsWith("/api/file?")), "调用了 /api/file 接口");
  assert.equal(window.document.getElementById("file-name").textContent, "app.css");
  assert.equal(window.document.getElementById("file-lines").textContent, "L2-3");
  const hlLines = [...window.document.querySelectorAll("#file-body .fp-line.hl")].map(el => el.dataset.line);
  assert.deepEqual(hlLines, ["2", "3"], "高亮目标行号区间 L2-L3");

  // 点关闭钮收起
  window.document.getElementById("file-close").click();
  assert.equal(pane.classList.contains("file-open"), false, "点击关闭收起面板");
});

test("活折叠组: 发送即建组全程折叠, 收口定格; 纯聊天轮次撤组", () => {
  const { window } = loadApp();
  const col = window.colOf("s-live-1");
  col.classList.add("on");
  const run = window.runOf("s-live-1");

  // 发送瞬间: 建组, 头部 spinner + 秒表, 组折叠
  window.beginTurnLiveGroup(run, "s-live-1", col);
  const live = col.querySelector(".explore-group.live");
  assert.ok(live, "发送即出现活组");
  assert.equal(live.classList.contains("collapsed"), true, "组至始至终折叠");
  assert.ok(live.querySelector(".eg-spin"), "组头有 spinner");
  assert.ok(live._timer, "秒表 interval 已启动");
  assert.ok(run._liveGroup === live, "run 挂活组引用");

  // 工作过程实时收进组内: 思考行 + 工具组 + 中间解说(正文气泡)
  const body = live.querySelector(".eg-body");
  const think = window.document.createElement("div");
  think.className = "think-row";
  body.appendChild(think);
  const tg = window.document.createElement("div");
  tg.className = "tool-group";
  tg.innerHTML = '<div class="tg-body"><div class="tool-row" data-tool="grep" data-state="ok"></div></div>';
  body.appendChild(tg);
  const mid = window.addAssistantBubble("<p>中间解说</p>", "中间解说", window.liveBodyOf(run, "s-live-1"));
  assert.ok(body.contains(think) && body.contains(tg) && body.contains(mid), "思考/工具/中间解说全在组内");

  // 收口: 定格时长、摘 spinner、最终答复(组外新建的)不被吞, 组保持折叠可回看
  window.addAssistantBubble("<p>最终结论</p>", "最终结论", window.liveBodyOf(run, "s-live-1"));
  window.finalizeLiveExploreGroups(run, col);
  assert.equal(run._liveGroup, null, "引用已清(幂等基础)");
  assert.equal(live.classList.contains("live"), false, "活态标记摘除");
  assert.equal(live.querySelector(".eg-spin"), null, "spinner 已摘");
  assert.equal(live._timer, null, "秒表已停");
  assert.equal(live.textContent.includes("工作了"), true, "头部定格「工作了 Xs」");
  assert.equal(live.classList.contains("collapsed"), true, "收口后仍折叠, 手动展开可回看");
  // 最终结论气泡在组外(组后), 中间解说留在组内
  const sib = live.nextElementSibling;
  assert.ok(sib && sib.classList.contains("msg") && sib.classList.contains("assistant"),
    "最终答复移出组外紧随组后");
  assert.equal(live.querySelector(".eg-body").textContent.includes("中间解说"), true, "过程留在组内");

  // 纯聊天轮次: 组内无过程内容 → 撤组
  const run2 = window.runOf("s-live-2");
  const col2 = window.colOf("s-live-2");
  col2.classList.add("on");
  window.beginTurnLiveGroup(run2, "s-live-2", col2);
  const live2 = col2.querySelector(".explore-group.live");
  window.finalizeLiveExploreGroups(run2, col2);
  assert.equal(col2.querySelector(".explore-group"), null, "纯聊天轮次撤组恢复平铺");
  assert.equal(run2._liveGroup, null, "引用已清");
});

test("审批到达: 活折叠组自动展开且不随收口折回(工具组同理)", () => {
  const { window } = loadApp();
  const col = window.colOf("s-perm-1");
  col.classList.add("on");
  const run = window.runOf("s-perm-1");

  // 活组开着 + 组内有一个运行中的工具组
  window.beginTurnLiveGroup(run, "s-perm-1", col);
  const live = col.querySelector(".explore-group.live");
  const body = live.querySelector(".eg-body");
  const tg = window.document.createElement("div");
  tg.className = "tool-group collapsed";
  tg.innerHTML = '<div class="tg-body"><div class="tool-row" data-tool="bash" data-state="run"></div></div>';
  body.appendChild(tg);
  run.activeToolCard = tg.querySelector(".tool-row");

  // 审批到达: 内层工具组展开 + 外层活组展开, 都标 _userOpen
  window.onPermissionRequest({
    request_id: "req-1", tool_name: "bash",
    input: { command: "npm test" },
  }, "s-perm-1");

  assert.equal(tg.classList.contains("collapsed"), false, "内层工具组展开");
  assert.equal(tg._userOpen, true, "内层标 _userOpen");
  assert.equal(live.classList.contains("collapsed"), false, "外层活组展开(用户能直接看到审批卡)");
  assert.equal(live._userOpen, true, "外层也标 _userOpen");
  const permRow = tg.parentElement.querySelector(".perm-row");
  assert.ok(permRow, "审批卡插在工具卡之后");

  // 审批卡在活组内且可见: 组保持展开(不会被任何收起逻辑吞掉)
  assert.ok(live.contains(permRow), "审批卡在活组内");
});

test("纯思考轮被打断: 思考行/活组撤除不留空壳; 有工具的打断保留标签", () => {
  const { window } = loadApp();
  const col = window.colOf("s-stop-1");
  col.classList.add("on");
  const run = window.runOf("s-stop-1");

  // 场景1: 思考中被停——活组内只有思考行, 无工具/正文
  window.beginTurnLiveGroup(run, "s-stop-1", col);
  const live = col.querySelector(".explore-group.live");
  const think = window.document.createElement("div");
  think.className = "think-row thinking";
  live.querySelector(".eg-body").appendChild(think);
  run.curThinking = { el: think, t0: Date.now(), optimistic: false };
  run.lastThinkRow = think;

  window.markStoppedTag(run, "s-stop-1");

  assert.equal(col.querySelector(".explore-group"), null, "空活组已撤(纯思考不留壳)");
  assert.equal(run.curThinking, null, "思考行指针清零");
  assert.equal(run.lastThinkRow, null, "lastThinkRow 清零");
  assert.equal(col.querySelector(".note.stopped"), null, "「Stopped」小字也去掉: 什么都不留(用户气泡即痕迹)");
  assert.equal(col.textContent.includes("思考 · 持续了"), false, "不出「思考 X 秒」定格胶囊");

  // 场景2: 工具跑完思考时被停——活组内有工具组, 保留组+标签
  const col2 = window.colOf("s-stop-2");
  col2.classList.add("on");
  const run2 = window.runOf("s-stop-2");
  window.beginTurnLiveGroup(run2, "s-stop-2", col2);
  const live2 = col2.querySelector(".explore-group.live");
  const tg = window.document.createElement("div");
  tg.className = "tool-group";
  tg.innerHTML = '<div class="tg-body"><div class="tool-row" data-tool="bash" data-state="ok"></div></div>';
  live2.querySelector(".eg-body").appendChild(tg);
  const think2 = window.document.createElement("div");
  think2.className = "think-row";
  live2.querySelector(".eg-body").appendChild(think2);
  run2.curThinking = { el: think2, t0: Date.now(), optimistic: false };
  run2.lastThinkRow = think2;

  window.markStoppedTag(run2, "s-stop-2");

  assert.ok(col2.querySelector(".explore-group"), "有工具的打断: 组保留");
  assert.equal(live2.querySelector(".t-stopped") != null ||
               col2.querySelector(".note.stopped") != null, true, "有标签");
  assert.ok(run2.stoppedTagEl, "标签引用已挂");
});

test("思考先定格、打断后到: lastThinkRow 就近找回已定格的组并整组撤除", () => {
  const { window } = loadApp();
  const col = window.colOf("s-stop-3");
  col.classList.add("on");
  const run = window.runOf("s-stop-3");

  // 思考中: 活组 + 思考行
  window.beginTurnLiveGroup(run, "s-stop-3", col);
  const live = col.querySelector(".explore-group.live");
  const think = window.document.createElement("div");
  think.className = "think-row thinking";
  live.querySelector(".eg-body").appendChild(think);
  run.curThinking = { el: think, t0: Date.now(), optimistic: false };
  run.lastThinkRow = think;

  // 思考先自然结束: 胶囊定格进组内, 活组收口定格, run._liveGroup 清空
  window.onThinkingEnd({}, "s-stop-3");
  window.finalizeLiveExploreGroups(run, col);
  assert.equal(run._liveGroup, null, "收口后活组引用已清(复现原 bug 前提)");
  assert.equal(col.querySelector(".explore-group").classList.contains("live"), false,
    "组已定格(头部 Worked for Xs)");
  assert.ok(col.querySelector(".think-row"), "定格思考胶囊在组内");

  // 打断后到: 靠 lastThinkRow.closest 找回组, 整组撤掉
  window.markStoppedTag(run, "s-stop-3");
  assert.equal(col.querySelector(".explore-group"), null, "已定格的空壳组也撤掉");
  assert.equal(col.querySelector(".think-row"), null, "定格胶囊一起消失");
  assert.equal(col.querySelector(".note.stopped"), null, "不留任何残迹");
});

test("站点根路径可点, 通配/家目录不成胶囊, 近似匹配有提示", async () => {
  const { window } = loadApp('window.__api = { get state() { return state; } };');
  const run = window.runOf("s-fp-2");
  run.currentWorkdir = "D:/repo";
  window.__api.state.sessionId = "s-fp-2";
  const calls = [];
  const toasts = [];
  const origToast = window.toast;
  const origFetch = window.fetch;
  window.toast = (msg) => toasts.push(String(msg));
  window.fetch = async (url, opt) => {
    calls.push(String(url));
    if (String(url).startsWith("/api/file")) {
      return {
        ok: true,
        json: async () => ({
          path: "D:/repo/static/app.css",
          rel_path: "static/app.css",
          name: "app.css",
          ext: "css",
          total_lines: 1,
          truncated: false,
          content: "body {}\n",
          matched_by: "name",
        }),
      };
    }
    return origFetch(url, opt);
  };

  const col = window.colOf("s-fp-2");
  window.addAssistantBubble(
    '<p>改了 <code>/static/app.css</code>，跑 <code>*.py</code>，看 <code>~/.aulos/settings.json</code></p>',
    "改了", col);

  const refs = col.querySelectorAll(".file-ref");
  assert.equal(refs.length, 1, "只有站点根路径成胶囊; 通配符与家目录引用保持纯文本");

  refs[0].click();
  await new Promise(r => setTimeout(r, 30));
  assert.ok(calls.some(u => u.includes("path=%2Fstatic%2Fapp.css")),
    "点击按原路径请求, 由服务端解析为 workdir 内文件");
  assert.equal(toasts.some(m => m.includes("static/app.css")), true,
    "matched_by=name 时提示已按文件名匹配");
  window.toast = origToast;
});

test("本地化 404: 文件不存在时面板显示可读提示而非英文原文", async () => {
  const { window } = loadApp('window.__api = { get state() { return state; } };');
  const run = window.runOf("s-fp-3");
  run.currentWorkdir = "D:/repo";
  window.__api.state.sessionId = "s-fp-3";
  const origFetch = window.fetch;
  window.fetch = async (url, opt) => {
    if (String(url).startsWith("/api/file")) {
      return { ok: false, status: 404, json: async () => ({ detail: "file not found: gone.md" }) };
    }
    return origFetch(url, opt);
  };
  const col = window.colOf("s-fp-3");
  window.addAssistantBubble('<p>旧文件 <code>gone.md</code></p>', "旧文件", col);
  const refs = col.querySelectorAll(".file-ref");
  assert.equal(refs.length, 1);
  refs[0].click();
  await new Promise(r => setTimeout(r, 30));
  const err = window.document.querySelector("#file-body .fp-err");
  assert.ok(err, "面板出现错误态");
  assert.equal(err.textContent.includes("gone.md"), true, "保留文件名");
  assert.equal(err.textContent.includes("file not found:"), false, "不直接显示英文原文");
});


/* 2026-12-17 用户反馈: "实施计划好像一直未折叠进去" —— 收口时 foldTurnExplorations
 * 显式跳过 .plan-card, 轮次结束后实施计划卡永远挂在折叠组外面。现在已决议计划卡
 * 随其它探索节点一起收进组内; 本轮已有活折叠组时补收进去, 不另起第二个组。 */
const PLAN_PERM = (rid) => ({
  type: "permission_request", request_id: rid, tool_name: "present_plan",
  input: JSON.stringify({ plan: "# 计算器实现计划\n## 目标\n创建单文件网页计算器" }),
  current_mode: "plan", required_mode: "workspace-write",
});

test("计划卡随轮次收口折叠进探索组(新建组路径)", () => {
  const { window } = loadApp('window.__api = { get state() { return state; }, runOf };');
  const api = window.__api;
  const doc = window.document;
  api.state.sessions.push({ id: "s1", title: "t" });
  api.state.sessionId = "s1";
  const col = window.colOf("s1");
  col.classList.add("on");

  window.addUserBubble("做个计算器", null, col);
  const tg = doc.createElement("div");
  tg.className = "tool-group";
  tg.innerHTML = '<div class="tg-body"><div class="tool-row" data-tool="read_file" data-state="ok"></div></div>';
  col.appendChild(tg);
  window.onPermissionRequest(PLAN_PERM("perm-fold-1"), "s1");
  window.onPermissionResolved({ request_id: "perm-fold-1", approved: true }, "s1");
  window.addAssistantBubble("<p>已完成。</p>", "已完成。", col);

  window.collapseFinishedToolGroups(col);

  const groups = col.querySelectorAll(".explore-group");
  assert.equal(groups.length, 1, "只生成一个折叠组");
  const trace = groups[0].querySelector(".eg-trace");
  const card = col.querySelector('.plan-card[data-req-id="perm-fold-1"]');
  assert.ok(card, "计划卡仍在列内");
  assert.equal(card.parentNode, trace, "计划卡收进折叠组轨迹 .eg-trace");
  assert.ok(card.classList.contains("allowed"), "保留已批准定格态");
  assert.equal(col.querySelectorAll(":scope > .plan-card").length, 0, "折叠组外不再挂计划卡");
  assert.equal(trace.children.length, 2, "工具组 + 计划卡按序在轨迹内");
  assert.equal(trace.children[1], card, "计划卡位于工具组之后(时间顺序)");
});

test("待批计划卡不折叠: 还挂着 .pr-choices, 要留在组外可当场批准/拒绝", () => {
  const { window } = loadApp('window.__api = { get state() { return state; }, runOf };');
  const api = window.__api;
  api.state.sessions.push({ id: "s1", title: "t" });
  api.state.sessionId = "s1";
  const col = window.colOf("s1");
  col.classList.add("on");
  window.addUserBubble("做个计划", null, col);
  window.onPermissionRequest(PLAN_PERM("perm-pending-fold"), "s1");
  const card = col.querySelector('.plan-card[data-req-id="perm-pending-fold"]');
  assert.ok(card.querySelector(".pr-choices"), "前置: 待批卡有审批按钮");
  window.collapseFinishedToolGroups(col);
  assert.equal(card.closest(".explore-group"), null, "待批计划卡留在折叠组外");
});

test("实时轮次计划卡: 收口后补收进活折叠组, 按锚点保持时间顺序且不另起组", () => {
  const { window } = loadApp('window.__api = { get state() { return state; }, runOf };');
  const api = window.__api;
  const doc = window.document;
  api.state.sessions.push({ id: "s1", title: "t" });
  api.state.sessionId = "s1";
  const run = api.runOf("s1");
  run.busy = true;
  const col = window.colOf("s1");
  col.classList.add("on");

  window.addUserBubble("先规划再实施", null, col);
  const wrap = window.beginTurnLiveGroup(run, "s1", col);
  const ebody = wrap.querySelector(".eg-body");
  const mkTg = tool => {
    const g = doc.createElement("div");
    g.className = "tool-group collapsed";
    g.innerHTML = '<div class="tg-body"><div class="tool-row" data-tool="' + tool + '" data-state="ok"></div></div>';
    return g;
  };
  const tgBefore = mkTg("read_file");
  ebody.appendChild(tgBefore);

  window.onPermissionRequest(PLAN_PERM("perm-live-fold"), "s1");
  const card = col.querySelector('.plan-card[data-req-id="perm-live-fold"]');
  assert.equal(card.parentNode, col, "待批时计划卡在组外可见");

  window.onPermissionResolved({ request_id: "perm-live-fold", approved: true }, "s1");
  const tgAfter = mkTg("write_file");
  ebody.appendChild(tgAfter);
  // 真实流式: 最终答复气泡落在活组 .eg-body 里, 收口时被 finalize 移到组外
  // (紧跟组后), 而计划卡挂在组外更后面 —— 计划卡落在最终答复之后, 此前
  // "只收最终答复之前"的边界会把它漏在组外(2026-12-17 用户复现)
  const finalBubble = window.addAssistantBubble("<p>实施完成。</p>", "实施完成。", ebody);
  const finalMsg = finalBubble.closest(".msg");

  window.finalizeLiveExploreGroups(run, col);
  assert.equal(finalMsg.previousElementSibling, wrap, "前置: 最终答复已移到活组之后");
  assert.equal(finalMsg.nextElementSibling, card, "前置: 计划卡落在最终答复之后(DOM 序)");
  window.collapseFinishedToolGroups(col);

  const groups = col.querySelectorAll(".explore-group");
  assert.equal(groups.length, 1, "不另起第二个折叠组");
  assert.equal(card.parentNode, ebody, "计划卡补收进活折叠组 .eg-body");
  assert.deepEqual(Array.from(ebody.children), [tgBefore, card, tgAfter],
    "按锚点插回: 计划之前的工具组 → 计划卡 → 之后的实施工具组");
  assert.equal(col.querySelectorAll(":scope > .plan-card").length, 0, "组外不再挂计划卡");
  assert.equal(finalMsg.parentNode, col, "最终答复仍留在组外");
});

test("最终答复之后才落定的计划卡: 无既有组时也收进新建折叠组, 不再挂在答复下方", () => {
  const { window } = loadApp('window.__api = { get state() { return state; }, runOf };');
  const api = window.__api;
  api.state.sessions.push({ id: "s1", title: "t" });
  api.state.sessionId = "s1";
  const col = window.colOf("s1");
  col.classList.add("on");

  window.addUserBubble("先给结论", null, col);
  window.addAssistantBubble("<p>结论在此。</p>", "结论在此。", col);
  window.onPermissionRequest(PLAN_PERM("perm-trail-fold"), "s1");
  window.onPermissionResolved({ request_id: "perm-trail-fold", approved: true }, "s1");
  const card = col.querySelector('.plan-card[data-req-id="perm-trail-fold"]');

  window.collapseFinishedToolGroups(col);

  const group = col.querySelector(".explore-group");
  assert.ok(group, "单独一张已决议计划卡也要生成折叠组");
  assert.equal(card.parentNode, group.querySelector(".eg-trace"), "计划卡收进 .eg-trace");
  assert.equal(col.querySelectorAll(":scope > .plan-card").length, 0, "组外不再挂计划卡");
  assert.equal(col.querySelectorAll(":scope > .msg.assistant").length, 1, "最终答复仍在组外");
});
