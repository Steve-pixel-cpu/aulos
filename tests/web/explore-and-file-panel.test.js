// tests/web/explore-and-file-panel.test.js — 探索过程自动折叠 & 文件名胶囊右侧预览
const test = require("node:test");
const assert = require("node:assert/strict");
const { loadApp } = require("./helpers");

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
  assert.match(exp.querySelector(".eg-worked-txt").textContent, /^(12s| 2 项操作)$/, "头部主行显示耗时或操作数(回放无 _ms 用操作数)");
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
