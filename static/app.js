"use strict";
/* 桌面态判定: 壳注入的标记优先, URL 参数 desktop=1 兜底——
 * initialization_script 偶发不注入时菜单/标题栏照常工作 */
const DESKTOP = window.aulosDesktop
  || new URLSearchParams(location.search).has("desktop");
/* ============================================================
 * 入口守卫: 网页入口已关闭, 仅允许 aulos 桌面壳打开
 * （桌面壳注入 window.aulosDesktop 标记或 URL 带 desktop=1;
 *   浏览器直接访问 127.0.0.1:8000 只会看到提示, 应用不初始化）
 * ============================================================ */
if (!DESKTOP) {
  document.documentElement.innerHTML =
    '<head><meta charset="UTF-8"><title>Aulos</title></head>' +
    '<body style="margin:0;background:#0b0c0f">' +
    '<div style="height:100vh;display:flex;flex-direction:column;gap:10px;' +
    'align-items:center;justify-content:center;font-family:system-ui,' +
    '"Microsoft YaHei",sans-serif;color:#a0a1ab;font-size:15px">' +
    '<img src="/api/icon" alt="" style="width:56px;height:56px;' +
    'border-radius:14px;object-fit:cover">' +
    t("app.001");
  throw new Error(t("app.002"));
}
if (DESKTOP) document.documentElement.classList.add("aulos-desktop");
/* ============================================================
 * 状态
 * ============================================================ */
const $ = id => document.getElementById(id);
const state = {
  sessionId: null,          // 当前"可见"的会话 id（null = 草稿/无）
  sessions: [],             // 全量会话列表（loadSessions 填充）
  sessionsLoaded: false,    // 首次列表响应已到达（渐进首屏加载态判定）
  sessionsLoading: false,   // 本地会话元数据仍在后台渐进扫描（自动轮询补齐）
  remoteLoading: false,     // 远端实例首次会话列表在后台拉取（不阻塞本地首屏）
  sideTab: "project",       // 侧栏列表模式: project | group
  archiveView: false,       // 归档视图开关（不持久化, 刷新回主列表）
  draft: false,             // 草稿态: 已点"新建"但还没发首条消息（不建条目）
  draftAttach: [],          // 草稿态未发送的附件（跟随会话切换）
  draftInput: "",           // 草稿态未发送的输入（跟随会话切换）
  draftDir: null,           // 草稿态预选的项目目录（侧栏项目行 + 进入时带上）
  draftMode: null,          // 草稿态预选的权限模式: 建会话后先于首条消息下发
  draftPlan: null,          // 草稿态预选的计划开关（与 draftMode 配对下发）
  draftRemote: null,        // 草稿态目标远端实例: 远程分组"+"新建任务时带上, 首条消息在远端建会话
  draftRemoteModel: null,   // 草稿态预选的远端模型（provider|model, WS 首条消息前下发）
  serverWorkspace: null,    // 服务进程工作区名（无会话目录时的兜底展示）
  // 三设置的全局默认值（loadSettings 从 /api/settings 填充）: 无自己覆盖值的
  // 会话/草稿态, 下拉框回落到这里——否则会残留上一个会话的显示值,
  // 与该会话实际用的值不一致（用户看到的"串值"大多是这条路径）
  globalDefaults: { permissionMode: "prompt", permissionPlan: false, thinkingLevel: null, modelKey: null },
  runs: {},                 // sessionId → 运行态（多会话并行: 各自 WS/流式指针/审批）
  llmStatus: { ok: null, detail: "" },  // 后端↔大模型服务连通态（llm_status 事件/建连快照更新）
  fulltext: null,           // 全文搜索态: { query, hits, pending, seq }（null = 无）
  remoteInstances: [],      // 远程实例摘要: [{id, name, url, health:{state,...}}]
  remoteProviders: new Map(), // 远端 provider 清单缓存: "id|url" -> {at,data,inflight}
  browserStatus: null,      // 浏览器工具运行时状态（设置页「行为」分区）
  browserJobKind: null,     // 最近一次任务: playwright | chromium | uninstall（决定完成提示）
};

/* 一个会话的运行态。多会话并行的核心: 每个会话有自己的 WebSocket、
   流式 DOM 指针、权限审批、未读数。切换会话只是换"可见"的 id,
   后台会话的 WS 与轮次照常跑; 回到前台时按需重拉历史对齐。 */
function runOf(id) {
  if (!state.runs[id]) {
    state.runs[id] = {
      ws: null,               // 该会话的 WebSocket
      busy: false,            // 一轮对话进行中（含排队等待槽位）
      queued: false,          // 在全局并发队列中等待槽位
      pendingPerms: {},       // 待审批的 permission_request: request_id → msg
      activeToolCard: null,   // 当前流式中的工具卡片（配对 tool_result）
      liveToolCards: {},      // 流式中全部待完成工具卡: tool_use id → 卡片（防乱序/丢事件漏配）
      curBubble: null,        // 当前流式中的正文气泡
      curThinking: null,      // 当前流式中的思考行 { el, t0, raw?, live? }（raw/live: 实时思考文本累计与滚动容器）
      toolResultIndex: {},    // 历史回放: tool_use id → 卡片（等结果块配对）
      reconnectTimer: null,   // WS 断线重连定时器
      reconnectAttempts: 0,   // 连续重连次数（成功后归零）
      currentWorkdir: null,   // 该会话的工作目录（messages 接口返回）
      pendingSends: [],       // WS 建立期间待发的消息（onopen 后冲刷）
      queue: [],              // 待发送消息（本轮进行中追加, 停在输入框上方卡片）
      unread: 0,              // 后台完成/待审批的未读计数
      permissionMode: null,   // 该会话生效的权限模式（mode_changed / 切会话回显）
      planActive: false,      // 该会话的计划开关（与基础模式独立叠加）
      thinkingLevel: null,    // 该会话生效的思考等级（thinking_changed / 切会话回显）
      modelKey: null,         // 该会话生效的模型 "provider_id|model_id"（model_changed / 切会话回显）
      loaded: false,          // 历史是否已加载过（首次切入必拉）
      loading: false,         // 历史加载进行中（防并发重复拉取）
      everConnected: false,   // 该会话 WS 是否成功连过（区分首次连接与断线重连）
      wsState: null,          // 传输层态: connecting/open/closed/error/gaveup（renderConn 优先于 LLM 层）
      reconnected: false,     // 当前连接是否重连（busy_sync 的 busy=false 校正只信重连）
      rlNote: null,           // 限流退避提示行（原地更新, 轮次有进展/收口即撤）
      awaiting: false,        // 忙碌中且正处于等待模型输出的空窗（await_output 起止）
      stopping: false,        // 已收到停止请求、后端仍在秒级收束中（提前定格终态用, turn_done 权威清零）
      subagents: {},          // 子智能体卡片路由: agent_id → 卡片（subagent_event 按 id 落进对应卡片的嵌套流）
    };
  }
  return state.runs[id];
}
const curRun = () => (state.sessionId ? runOf(state.sessionId) : null);

/* 手动添加的项目 / 项目折叠状态: localStorage 持久化 */
state.customProjects = JSON.parse(localStorage.getItem("xc-projects") || "[]");
state.collapsedProjects = new Set(JSON.parse(localStorage.getItem("xc-collapsed") || "[]"));
state.collapsedTasks = localStorage.getItem("xc-collapsed-tasks") === "1";   // 「任务」区块折叠态
/* 「显示更多」递进展开进度: workdir → 已展开条数 / 任务区块已展开条数 /
 * 「已置顶」区块已展开条数。值为"当前可见条数"（初始缺省 = 5),
 * 每次 +5 直到全部可见后按钮变「收起」 */
state.projectReveal = new Map(JSON.parse(localStorage.getItem("xc-project-reveal") || "[]"));
state.tasksReveal = Number(localStorage.getItem("xc-tasks-reveal")) || 5;
/* 项目组手动排序: workdir 数组, 在数组中的组按其顺序排最前; 不在其中的
 * 项目（从未拖拽过/新建的）排其后, 组间仍按最新会话倒序兜底 */
state.projectOrder = JSON.parse(localStorage.getItem("xc-project-order") || "[]");
state.pinnedReveal = Number(localStorage.getItem("xc-pinned-reveal")) || 5;
state.draftInput = "";   // 草稿态未发送的输入
state.skillCache = null; // 当前工作目录的技能清单（refreshSkillCache 填充, 斜杠补全数据源）

/* 输入框内容跟随会话: 切走前保存, 切回后恢复 */
function saveCurrentInput() {
  const v = $("input").value;
  const atts = attachDraftOf();
  if (state.draft) {
    state.draftInput = v;
    state.draftAttach = atts;
  } else if (state.sessionId) {
    const run = runOf(state.sessionId);
    run.inputDraft = v;
    run.attachDraft = atts;
  }
}
function restoreCurrentInput() {
  const v = state.draft ? state.draftInput
    : (state.sessionId ? runOf(state.sessionId).inputDraft : "");
  const atts = state.draft ? state.draftAttach
    : (state.sessionId ? runOf(state.sessionId).attachDraft : null);
  $("input").value = v || "";
  setAttachDraft(atts || []);
  autoGrow($("input"));
  updateSendBtn();
}

/* ============================================================
 * 附件（图片 / 文本文件）: 暂存 → 预览 → 随 user 消息内联发送。
 * 本地不做任何图像识别: 图片经 Canvas 压缩后 base64 内联在 WS 消息里,
 * 后端包成 Anthropic image 内容块, 由视觉模型在服务端看图。
 * ============================================================ */
const ATTACH_IMAGE_TYPES = ["image/png", "image/jpeg", "image/webp", "image/gif"];
/* 文本附件扩展白名单: 命中才读入内容, 其余类型 toast 拒绝 */
const ATTACH_TEXT_EXTS = [
  "txt", "md", "markdown", "py", "js", "mjs", "cjs", "ts", "tsx", "jsx",
  "json", "csv", "tsv", "log", "xml", "yml", "yaml", "html", "htm", "css",
  "scss", "less", "sh", "bash", "bat", "cmd", "ps1", "sql", "ini", "toml",
  "cfg", "conf", "env", "java", "c", "h", "cpp", "hpp", "go", "rs", "rb",
  "php", "swift", "kt", "vue", "svg", "diff", "patch",
];
const ATTACH_MAX_IMAGES = 8;
const ATTACH_MAX_FILES = 8;
const ATTACH_MAX_FILE_CHARS = 512 * 1024;   // 与后端 _parse_attachments 上限对齐

/* 附件草稿读写: 与输入文字同一节奏（切会话保存/恢复, 发送后清空） */
function attachDraftOf() {
  return state.draft ? state.draftAttach
    : (state.sessionId ? (runOf(state.sessionId).attachDraft || []) : []);
}
function setAttachDraft(list) {
  if (state.draft) state.draftAttach = list;
  else if (state.sessionId) runOf(state.sessionId).attachDraft = list;
  renderAttachPreview();
  updateSendBtn();
}

function extOf(name) {
  const i = name.lastIndexOf(".");
  return i >= 0 ? name.slice(i + 1).toLowerCase() : "";
}

/* 本地排队 qid: 与后端排队区对齐, 接力/立即/删除都按它配对 */
function genQid() {
  return "q-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 8);
}

function readAsDataURL(file) {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(r.result);
    r.onerror = () => reject(r.error || new Error("read failed"));
    r.readAsDataURL(file);
  });
}
function readAsText(file) {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(r.result);
    r.onerror = () => reject(r.error || new Error("read failed"));
    r.readAsText(file);
  });
}
function loadImageEl(src) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = () => reject(new Error("decode failed"));
    img.src = src;
  });
}

/* Canvas 压缩: 长边 >2000px 或体积 >1MB 时缩放并重编码 webp(quality 0.85);
 * gif 重编码会丢动画帧, 恒走原图; 解码/编码任何一步失败都回退原图。
 * 输出 {kind:"image", name, media_type, data(base64 无头)} */
async function compressImage(file) {
  const dataUrl = await readAsDataURL(file);
  const strip = s => s.slice(s.indexOf(",") + 1);
  const keep = () => ({
    kind: "image", name: file.name,
    media_type: ATTACH_IMAGE_TYPES.includes(file.type) ? file.type : "image/png",
    data: strip(dataUrl),
  });
  if (file.type === "image/gif") return keep();   // 动图不重编码
  let img;
  try { img = await loadImageEl(dataUrl); } catch (e) { return keep(); }
  const longSide = Math.max(img.naturalWidth, img.naturalHeight);
  if (longSide <= 2000 && file.size <= 1024 * 1024) return keep();
  try {
    const scale = longSide > 2000 ? 2000 / longSide : 1;
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.round(img.naturalWidth * scale));
    canvas.height = Math.max(1, Math.round(img.naturalHeight * scale));
    canvas.getContext("2d").drawImage(img, 0, 0, canvas.width, canvas.height);
    let out = canvas.toDataURL("image/webp", 0.85);
    let media = "image/webp";
    if (!out.startsWith("data:image/webp")) {
      // 浏览器不支持 webp 编码时 toDataURL 静默回退 png
      out = canvas.toDataURL("image/png");
      media = "image/png";
    }
    return { kind: "image", name: file.name, media_type: media, data: strip(out) };
  } catch (e) {
    return keep();   // 编码失败: 回退原图
  }
}

/* 附件批量入口: 📎 / 拖拽 / 粘贴 三个入口都汇到这里。
 * 白名单外类型 toast 拒绝; 超 个数/大小 限制时提示并跳过。 */
async function addFiles(fileList) {
  const files = Array.from(fileList || []);
  if (!files.length) return;
  const draft = attachDraftOf();
  let added = 0;
  for (const f of files) {
    const ext = extOf(f.name);
    if (ATTACH_IMAGE_TYPES.includes(f.type)) {
      if (draft.filter(a => a.kind === "image").length >= ATTACH_MAX_IMAGES) {
        toast(t("app.003") + ATTACH_MAX_IMAGES + t("app.004"));
        break;
      }
      try { draft.push(await compressImage(f)); added++; }
      catch (e) { toast(t("app.005") + f.name); }
    } else if (ATTACH_TEXT_EXTS.includes(ext)) {
      if (draft.filter(a => a.kind === "file").length >= ATTACH_MAX_FILES) {
        toast(t("app.006") + ATTACH_MAX_FILES + t("app.007"));
        break;
      }
      try {
        const text = await readAsText(f);
        if (text.length > ATTACH_MAX_FILE_CHARS) {
          toast(t("app.008") + f.name);
          continue;
        }
        draft.push({ kind: "file", name: f.name, text });
        added++;
      } catch (e) { toast(t("app.009") + f.name); }
    } else {
      toast(t("app.010") + f.name);
    }
  }
  if (added) {
    setAttachDraft(draft);
    saveCurrentInput();
  }
}

function removeAttachment(idx) {
  const draft = attachDraftOf().slice();
  draft.splice(idx, 1);
  setAttachDraft(draft);
  saveCurrentInput();
}

/* 文件 chip（名 + 可选大小）: 预览行 / 用户气泡共用 */
function fmtBytes(n) {
  if (n < 1024) return n + " B";
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
  return (n / 1024 / 1024).toFixed(1) + " MB";
}
function fileChipEl(name, sizeBytes) {
  const chip = document.createElement("span");
  chip.className = "file-chip";
  chip.innerHTML = ICON_FILE + '<span class="fc-name"></span>'
    + (sizeBytes ? '<span class="fc-size"></span>' : "");
  chip.querySelector(".fc-name").textContent = name;
  const sizeEl = chip.querySelector(".fc-size");
  if (sizeEl) sizeEl.textContent = fmtBytes(sizeBytes);
  return chip;
}

/* 预览行: 图片缩略图 + 文件 chip, 每项带 × 删除钮 */
function renderAttachPreview() {
  const box = $("attach-preview");
  if (!box) return;
  box.innerHTML = "";
  const draft = attachDraftOf();
  const imgAtts = draft.filter(a => a.kind === "image");   // 传整组给灯箱, 支持左右切换
  draft.forEach((att, idx) => {
    const item = document.createElement("div");
    item.className = "att-item";
    if (att.kind === "image") {
      const img = document.createElement("img");
      img.className = "att-thumb";
      img.alt = att.name || "";
      img.title = t("app.011");
      img.src = "data:" + (att.media_type || "image/png") + ";base64," + att.data;
      img.onclick = () => openLightbox(imgAtts, imgAtts.indexOf(att));
      item.appendChild(img);
    } else {
      item.classList.add("att-file");
      item.appendChild(fileChipEl(att.name, att.text ? att.text.length : 0));
    }
    const del = document.createElement("button");
    del.type = "button";
    del.className = "att-del";
    del.innerHTML = "&#215;";
    del.dataset.tip = t("app.012");
    del.onclick = () => removeAttachment(idx);
    item.appendChild(del);
    box.appendChild(item);
  });
}

/* ============================================================
 * 会话消息列: 每个会话一个常驻 DOM 列, 切换会话只做显隐。
 * 后台会话的流式事件继续写进自己的隐藏列, 切回原样恢复——
 * 不再"回前台重拉历史", 流式进行中的回复也不丢字、不冻结。
 * ============================================================ */
let pinnedCol = null;   // 历史回放期间固定写入列（JS 单线程, 用完置回）
let pinnedRun = null;   // 回放期间 toolResultIndex 写入的目标 run

function colOf(id) {
  if (typeof id === "string" && id.startsWith("sub:")) return saColFor(id);
  let col = document.getElementById("msg-col-" + id);
  if (!col) {
    col = document.createElement("div");
    col.id = "msg-col-" + id;
    col.className = "msg-col";
    $("messages").appendChild(col);
  }
  return col;
}
function showCol(id) {
  document.querySelectorAll("#messages .msg-col").forEach(c => {
    c.classList.toggle("on", c.id === "msg-col-" + id);
  });
  // 列显隐不影响 #messages 自身盒尺寸, ResizeObserver 不会触发;
  // 必须显式重建, 否则 minimap 留着上一个会话的刻度
  mmScheduleRebuild();
}

/* ============================================================
 * 主题: dark | light | system（跟随系统），localStorage 持久化
 * ============================================================ */
const THEME_KEY = "xc-theme";
const mqDark = window.matchMedia("(prefers-color-scheme: dark)");
function themePref() { return localStorage.getItem(THEME_KEY) || "system"; }
function resolvedTheme() {
  const pref = themePref();
  return pref === "system" ? (mqDark.matches ? "dark" : "light") : pref;
}
/* 背景图开关状态: 启动早期就会经 syncBgLayers 读到, 必须先于此初始化 */
const BG_KEY = "xc-bg";
let bgVer = 0;
/* 动态壁纸（视频）: 同构双轨。xc-bgv 标记同被首帧预绘脚本抢读 */
const BGV_KEY = "xc-bgv";
let bgvVer = 0;
function applyFx() {
  syncBgLayers();
}
function applyTheme() {
  document.documentElement.dataset.theme = resolvedTheme();
}
// 跟随系统时, 系统深浅切换实时生效
mqDark.addEventListener("change", () => {
  if (themePref() === "system") { applyTheme(); syncBgLayers(); }
});
applyTheme();
applyFx();

/* ---------- 外观偏好镜像到 settings.json(壳 → loading 页的跨源中转) ----------
 * 壳内资产页(tauri.localhost)与主界面(127.0.0.1:port)的 localStorage 互相
 * 独立——主题/语言/云母/强调色在主界面改了, 启动页读不到。统一在此打包
 * appearance 键 POST /api/settings(壳下次启动读取), 任意外观变更后防抖
 * 500ms 同步一次; loadSettings 启动时也校准一轮(补齐从未手动改过的键) */
function mirrorAppearance() {
  clearTimeout(mirrorAppearance._t);
  mirrorAppearance._t = setTimeout(async () => {
    try {
      const appearance = {
        theme: themePref(),
        lang: localStorage.getItem("xc-lang") || "zh",
        style: localStorage.getItem("xc-style") || "default",
        accent: localStorage.getItem("xc-accent") || "gray",
        accentCustom: localStorage.getItem("xc-accent-custom") || "",
        accentAuto: localStorage.getItem("xc-accent-auto") === "1",
        accentAutoHex: localStorage.getItem("xc-accent-auto-hex") || "",
        dark: resolvedTheme() === "dark",
      };
      await fetch("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ appearance }),
      });
    } catch (e) { /* 镜像失败无感知必要: 下次外观变更会再试 */ }
  }, 500);
}
mirrorAppearance();
window.mirrorAppearance = mirrorAppearance;   // settings-page.js 外观变更入口调用

/* ============================================================
 * markdown 渲染: marked.js 优先，加载失败降级为转义纯文本;
 * 代码块外加语言标签/复制按钮，hljs 可用时做语法高亮
 * ============================================================ */
function renderMd(text) {
  if (window.marked && window.marked.parse) {
    try {
      let src = text;
      // 1) 保护代码段（围栏/行内）: 公式解析不碰 `$` 出现在代码里的情况
      const codeSlots = [];
      src = src.replace(/```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]*`/g, m => {
        codeSlots.push(m);
        return "\u0000CODE" + (codeSlots.length - 1) + "\u0000";
      });
      // 2) 抽出公式（$$...$$ 块级 / $...$ 行内）为占位符, 免遭 markdown 转义
      const mathSlots = [];
      if (src.includes("$")) {
        src = src.replace(/\$\$([\s\S]+?)\$\$/g, (_, tex) => {
          mathSlots.push({ tex: tex.trim(), display: true });
          return "\u0000MATH" + (mathSlots.length - 1) + "\u0000";
        });
        src = src.replace(/\$([^\s$][^$\n]*?)\$/g, (_, tex) => {
          mathSlots.push({ tex: tex.trim(), display: false });
          return "\u0000MATH" + (mathSlots.length - 1) + "\u0000";
        });
      }
      // 3) 还原代码段, 交给 marked 正常解析
      src = src.replace(/\u0000CODE(\d+)\u0000/g, (_, i) => codeSlots[+i]);
      let html = window.marked.parse(src, { breaks: true, gfm: true });
      // 4) 解析完成后用 KaTeX 还原公式（KaTeX 未加载/解析失败则回退原文）
      html = html.replace(/\u0000MATH(\d+)\u0000/g, (_, i) => {
        const slot = mathSlots[+i];
        if (!window.katex) return "$" + slot.tex + "$";
        try {
          return window.katex.renderToString(slot.tex, {
            displayMode: slot.display, throwOnError: false,
          });
        } catch (e) {
          return "$" + slot.tex + "$";
        }
      });
      return html;
    } catch (e) { /* 落到降级 */ }
  }
  return "<p>" + escapeHtml(text).replace(/\n/g, "<br>") + "</p>";
}

const COPY_SVG = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V5a2 2 0 012-2h10"/></svg>';
const CHECK_SVG = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M4.5 12.5l5 5 10-11"/></svg>';

/* 长代码块折叠: 超高时限高 + 底部渐隐, 点击展开。
 * 幂等: 每个 pre 只跑一次(data-dec 挡在外层);
 * 展开方向: 高度变化发生在 wrap 上, scrollHeight 由 pre 提供 */
const CODE_COLLAPSE_MAX = 420;
/* 对单个已装饰的 code-wrap 执行折叠判定并落地限高。
 * 量不到高度(游离列无布局盒, scrollHeight 恒 0, 见 bubbles.js 同款教训)
 * 时按字符数兜底: >2000 字符视作超长, 打开面板后点展开可正常收放 */
function applyCodeCollapse(wrap, pre) {
  const tall = pre.scrollHeight > 0
    ? pre.scrollHeight > CODE_COLLAPSE_MAX + 80       // 80px 缓冲避免"刚超一点就折叠"
    : pre.textContent.length > 2000;
  if (!tall) return false;
  wrap.classList.add("folded");
  pre.style.maxHeight = CODE_COLLAPSE_MAX + "px";
  return true;
}
function setupCollapse(wrap, pre) {
  requestAnimationFrame(() => {
    if (!applyCodeCollapse(wrap, pre)) return;
    if (wrap.querySelector(".code-expand")) return;  // 流式重建 DOM 后重复保护
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "code-expand";
    btn.innerHTML = CHEVRON_SVG + t("app.013");
    const fade = document.createElement("div");
    fade.className = "code-body-fade";
    wrap.appendChild(fade);
    let open = false;
    btn.addEventListener("click", () => {
      open = !open;
      wrap.classList.toggle("open", open);
      btn.classList.toggle("open", open);
      // 内联 maxHeight 必须同步切换: 类规则 .code-wrap.open pre {max-height:none}
      // 压不过内联样式, 只 toggle 类的话展开永远无效（镜像 bubbles.js applyTextFold）
      pre.style.maxHeight = open ? "none" : CODE_COLLAPSE_MAX + "px";
      btn.querySelector("span").textContent = open ? t("app.014") : t("app.015");
    });
    // 挂头部栏复制按钮左侧: 正文上方, 不遮挡任何代码行
    const head = wrap.querySelector(".code-head");
    const copyBtn = head.querySelector(".code-copy");
    head.insertBefore(btn, copyBtn);
  });
}
/* 流式收口折叠: 对气泡内所有「流式期间只装饰未折叠」的代码块补折叠。
 * 流式中每条 delta 都全量重建 DOM, 若此时折叠: 限高→全高→限高随 delta
 * 反复横跳(max-height .3s 过渡), 页面高度振荡=子代理面板抖动的根源。
 * 故 decorateCode 打 data-collapse-pending, 收口(flushAssistantBubble)
 * 在 DOM 定型后统一补折叠。 */
function collapsePendingCode(root) {
  if (!root || !root.querySelectorAll) return;
  root.querySelectorAll(".code-wrap[data-collapse-pending]").forEach(wrap => {
    wrap.removeAttribute("data-collapse-pending");
    const pre = wrap.querySelector("pre");
    if (pre) setupCollapse(wrap, pre);
  });
}
const CHEVRON_SVG = '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M6 9l6 6 6-6"/></svg>';

function decorateCode(root, streaming = false) {
  if (!root || !root.querySelectorAll) return;
  root.querySelectorAll("pre:not([data-dec])").forEach(pre => {
    pre.setAttribute("data-dec", "1");
    const code = pre.querySelector("code");
    let lang = "";
    if (code) {
      const m = /language-([\w+-]+)/.exec(code.className || "");
      if (m) lang = m[1];
      if (window.hljs && pre.textContent.length < 60000) {
        try { window.hljs.highlightElement(code); } catch (e) { /* 高亮失败静默 */ }
      }
    }
    const wrap = document.createElement("div");
    wrap.className = "code-wrap";
    wrap.dataset.lang = (lang || "text").toLowerCase();
    // 流式输出中: 只装饰不折叠, 标记待收口（避免每 delta 限高↔全高振荡）
    if (streaming) wrap.setAttribute("data-collapse-pending", "1");
    const head = document.createElement("div");
    head.className = "code-head";
    head.innerHTML =
      '<span class="code-lang"></span>' +
      '<button class="code-copy" type="button">' + COPY_SVG + t("app.016");
    head.querySelector(".code-lang").textContent = lang || t("app.017");
    // 复制按钮: 复制代码原文（textContent, 非高亮后的 HTML）, 成功短暂反馈
    head.querySelector(".code-copy").addEventListener("click", async e => {
      const btn = e.currentTarget;
      const ok = await copyText(code ? code.textContent : pre.textContent);
      toast(ok ? t("app.018") : t("app.019"));
      if (ok) {
        btn.classList.add("copied");
        btn.innerHTML = CHECK_SVG + t("app.020");
        setTimeout(() => {
          btn.classList.remove("copied");
          btn.innerHTML = COPY_SVG + t("app.021");
        }, 1400);
      }
    });
    pre.replaceWith(wrap);
    wrap.appendChild(head);
    wrap.appendChild(pre);
    if (!streaming) setupCollapse(wrap, pre);   // 流式中跳过, 收口时 collapsePendingCode 统一补
  });
}

/* Markdown 内联图标(2026-12-17): 模型爱输出的彩色 emoji(🔥 ✅ 1️⃣ …)和界面
 * 的单色线性图标语言不搭。渲染后把常见 emoji 换成同一套描边 SVG
 * (currentColor; 仅 ok/err/warn 用语义色), 数字 keycap 变成中性数字徽标;
 * 未收录的 emoji 退化为去饱和的 .md-emoji。跳过代码区, 幂等(替换后无 emoji 文本)。 */
/* 图标集: Lucide (ISC) 24x24 2px 圆头描边, 与界面图标同语言;
 * inner 内容剔除根节点属性, 由 mdEmojiNode 统一包 stroke=currentColor 的 svg */
const MD_ICO_PATHS = {
  check: '<path d="M20 6 9 17l-5-5" />',
  checkCircle: '<circle cx="12" cy="12" r="11" fill="currentColor" stroke="none"/><path d="M7.2 12.4l3.2 3 6.2-6.4" fill="none" stroke="#fff" stroke-width="2.6"/>',
  xCircle: '<circle cx="12" cy="12" r="10" /> <path d="m15 9-6 6" /> <path d="m9 9 6 6" />',
  alert: '<path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3" /> <path d="M12 9v4" /> <path d="M12 17h.01" />',
  flame: '<path d="M8.5 14.5A2.5 2.5 0 0 0 11 12c0-1.38-.5-2-1-3-1.072-2.143-.224-4.054 2-6 .5 2.5 2 4.9 4 6.5 2 1.6 3 3.5 3 5.5a7 7 0 1 1-14 0c0-1.153.433-2.294 1-3a2.5 2.5 0 0 0 2.5 2.5z" />',
  zap: '<path d="M4 14a1 1 0 0 1-.78-1.63l9.9-10.2a.5.5 0 0 1 .86.46l-1.92 6.02A1 1 0 0 0 13 10h7a1 1 0 0 1 .78 1.63l-9.9 10.2a.5.5 0 0 1-.86-.46l1.92-6.02A1 1 0 0 0 11 14z" />',
  bulb: '<path d="M15 14c.2-1 .7-1.7 1.5-2.5 1-.9 1.5-2.2 1.5-3.5A6 6 0 0 0 6 8c0 1 .2 2.2 1.5 3.5.7.7 1.3 1.5 1.5 2.5" /> <path d="M9 18h6" /> <path d="M10 22h4" />',
  target: '<circle cx="12" cy="12" r="10" /> <circle cx="12" cy="12" r="6" /> <circle cx="12" cy="12" r="2" />',
  arrowUpRight: '<path d="M7 7h10v10" /> <path d="M7 17 17 7" />',
  star: '<path d="M11.525 2.295a.53.53 0 0 1 .95 0l2.31 4.679a2.123 2.123 0 0 0 1.595 1.16l5.166.756a.53.53 0 0 1 .294.904l-3.736 3.638a2.123 2.123 0 0 0-.611 1.878l.882 5.14a.53.53 0 0 1-.771.56l-4.618-2.428a2.122 2.122 0 0 0-1.973 0L6.396 21.01a.53.53 0 0 1-.77-.56l.881-5.139a2.122 2.122 0 0 0-.611-1.879L2.16 9.795a.53.53 0 0 1 .294-.906l5.165-.755a2.122 2.122 0 0 0 1.597-1.16z" />',
  sparkle: '<path d="M9.937 15.5A2 2 0 0 0 8.5 14.063l-6.135-1.582a.5.5 0 0 1 0-.962L8.5 9.936A2 2 0 0 0 9.937 8.5l1.582-6.135a.5.5 0 0 1 .963 0L14.063 8.5A2 2 0 0 0 15.5 9.937l6.135 1.581a.5.5 0 0 1 0 .964L15.5 14.063a2 2 0 0 0-1.437 1.437l-1.582 6.135a.5.5 0 0 1-.963 0z" /> <path d="M20 3v4" /> <path d="M22 5h-4" /> <path d="M4 17v2" /> <path d="M5 18H3" />',
  pin: '<path d="M12 17v5" /> <path d="M9 10.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V16a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V7a1 1 0 0 1 1-1 2 2 0 0 0 0-4H8a2 2 0 0 0 0 4 1 1 0 0 1 1 1z" />',
  edit: '<path d="M12 20h9" /> <path d="M16.376 3.622a1 1 0 0 1 3.002 3.002L7.368 18.635a2 2 0 0 1-.855.506l-2.872.838a.5.5 0 0 1-.62-.62l.838-2.872a2 2 0 0 1 .506-.854z" />',
  chart: '<path d="M3 3v16a2 2 0 0 0 2 2h16" /> <path d="M18 17V9" /> <path d="M13 17V5" /> <path d="M8 17v-3" />',
  trendingUp: '<polyline points="22 7 13.5 15.5 8.5 10.5 2 17" /> <polyline points="16 7 22 7 22 13" />',
  trendingDown: '<polyline points="22 17 13.5 8.5 8.5 13.5 2 7" /> <polyline points="16 17 22 17 22 11" />',
  search: '<circle cx="11" cy="11" r="8" /> <path d="m21 21-4.3-4.3" />',
  tool: '<path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z" />',
  bug: '<path d="m8 2 1.88 1.88" /> <path d="M14.12 3.88 16 2" /> <path d="M9 7.13v-1a3.003 3.003 0 1 1 6 0v1" /> <path d="M12 20c-3.3 0-6-2.7-6-6v-3a4 4 0 0 1 4-4h4a4 4 0 0 1 4 4v3c0 3.3-2.7 6-6 6" /> <path d="M12 20v-9" /> <path d="M6.53 9C4.6 8.8 3 7.1 3 5" /> <path d="M6 13H2" /> <path d="M3 21c0-2.1 1.7-3.9 3.8-4" /> <path d="M20.97 5c0 2.1-1.6 3.8-3.5 4" /> <path d="M22 13h-4" /> <path d="M17.2 17c2.1.1 3.8 1.9 3.8 4" />',
  folder: '<path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z" />',
  file: '<path d="M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z" /> <path d="M14 2v4a2 2 0 0 0 2 2h4" /> <path d="M10 9H8" /> <path d="M16 13H8" /> <path d="M16 17H8" />',
  link: '<path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71" /> <path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71" />',
  message: '<path d="M7.9 20A9 9 0 1 0 4 16.1L2 22Z" />',
  clock: '<circle cx="12" cy="12" r="10" /> <polyline points="12 6 12 12 16 14" />',
  calendar: '<path d="M8 2v4" /> <path d="M16 2v4" /> <rect width="18" height="18" x="3" y="4" rx="2" /> <path d="M3 10h18" />',
  arrowRight: '<path d="M5 12h14" /> <path d="m12 5 7 7-7 7" />',
  arrowLeft: '<path d="m12 19-7-7 7-7" /> <path d="M19 12H5" />',
  arrowUp: '<path d="m5 12 7-7 7 7" /> <path d="M12 19V5" />',
  arrowDown: '<path d="M12 5v14" /> <path d="m19 12-7 7-7-7" />',
  help: '<circle cx="12" cy="12" r="10" /> <path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3" /> <path d="M12 17h.01" />',
  info: '<circle cx="12" cy="12" r="10" /> <path d="M12 16v-4" /> <path d="M12 8h.01" />',
  bell: '<path d="M10.268 21a2 2 0 0 0 3.464 0" /> <path d="M3.262 15.326A1 1 0 0 0 4 17h16a1 1 0 0 0 .74-1.673C19.41 13.956 18 12.499 18 8A6 6 0 0 0 6 8c0 4.499-1.411 5.956-2.738 7.326" />',
  lock: '<rect width="18" height="11" x="3" y="11" rx="2" ry="2" /> <path d="M7 11V7a5 5 0 0 1 10 0v4" />',
  trophy: '<path d="M6 9H4.5a2.5 2.5 0 0 1 0-5H6" /> <path d="M18 9h1.5a2.5 2.5 0 0 0 0-5H18" /> <path d="M4 22h16" /> <path d="M10 14.66V17c0 .55-.47.98-.97 1.21C7.85 18.75 7 20.24 7 22" /> <path d="M14 14.66V17c0 .55.47.98.97 1.21C16.15 18.75 17 20.24 17 22" /> <path d="M18 2H6v7a6 6 0 0 0 12 0V2Z" />',
  globe: '<circle cx="12" cy="12" r="10" /> <path d="M12 2a14.5 14.5 0 0 0 0 20 14.5 14.5 0 0 0 0-20" /> <path d="M2 12h20" />',
  monitor: '<rect width="20" height="14" x="2" y="3" rx="2" /> <line x1="8" x2="16" y1="21" y2="21" /> <line x1="12" x2="12" y1="17" y2="21" />',
  bot: '<path d="M12 8V4H8" /> <rect width="16" height="12" x="4" y="8" rx="2" /> <path d="M2 14h2" /> <path d="M20 14h2" /> <path d="M15 13v2" /> <path d="M9 13v2" />',
  shield: '<path d="M20 13c0 5-3.5 7.5-7.66 8.95a1 1 0 0 1-.67-.01C7.5 20.5 4 18 4 13V6a1 1 0 0 1 1-1c2 0 4.5-1.2 6.24-2.72a1.17 1.17 0 0 1 1.52 0C14.51 3.81 17 5 19 5a1 1 0 0 1 1 1z" />',
  rocket: '<path d="M4.5 16.5c-1.5 1.26-2 5-2 5s3.74-.5 5-2c.71-.84.7-2.13-.09-2.91a2.18 2.18 0 0 0-2.91-.09z" /> <path d="m12 15-3-3a22 22 0 0 1 2-3.95A12.88 12.88 0 0 1 22 2c0 2.72-.78 7.5-6 11a22.35 22.35 0 0 1-4 2z" /> <path d="M9 12H4s.55-3.03 2-4c1.62-1.08 5 0 5 0" /> <path d="M12 15v5s3.03-.55 4-2c1.08-1.62 0-5 0-5" />',
  brain: '<path d="M12 5a3 3 0 1 0-5.997.125 4 4 0 0 0-2.526 5.77 4 4 0 0 0 .556 6.588A4 4 0 1 0 12 18Z" /> <path d="M12 5a3 3 0 1 1 5.997.125 4 4 0 0 1 2.526 5.77 4 4 0 0 1-.556 6.588A4 4 0 1 1 12 18Z" /> <path d="M15 13a4.5 4.5 0 0 1-3-4 4.5 4.5 0 0 1-3 4" /> <path d="M17.599 6.5a3 3 0 0 0 .399-1.375" /> <path d="M6.003 5.125A3 3 0 0 0 6.401 6.5" /> <path d="M3.477 10.896a4 4 0 0 1 .585-.396" /> <path d="M19.938 10.5a4 4 0 0 1 .585.396" /> <path d="M6 18a4 4 0 0 1-1.967-.516" /> <path d="M19.967 17.484A4 4 0 0 1 18 18" />',
  compass: '<path d="m16.24 7.76-1.804 5.411a2 2 0 0 1-1.265 1.265L7.76 16.24l1.804-5.411a2 2 0 0 1 1.265-1.265z" /> <circle cx="12" cy="12" r="10" />',
  dot: '<circle cx="12" cy="12" r="5" fill="currentColor" stroke="none"/>',
};
const MD_EMOJI = {
  "✅": ["checkCircle", "ok"], "☑": ["checkCircle", "ok"], "✔": ["check", "ok"],
  "❌": ["xCircle", "err"], "✖": ["xCircle", "err"], "❎": ["xCircle", "err"],
  "⚠": ["alert", "warn"], "❗": ["alert", "warn"], "‼": ["alert", "warn"], "💥": ["zap", "warn"],
  "🔥": ["flame", ""],
  "⚡": ["zap", ""],
  "💡": ["bulb", ""],
  "🧠": ["brain", ""],
  "🎯": ["target", ""], "🧭": ["compass", ""],
  "🚀": ["rocket", ""],
  "⭐": ["star", ""], "🌟": ["star", ""], "🏆": ["trophy", ""], "🥇": ["trophy", ""], "🏅": ["trophy", ""],
  "✨": ["sparkle", ""], "🎉": ["sparkle", ""], "🎊": ["sparkle", ""],
  "📌": ["pin", ""], "📍": ["pin", ""],
  "📝": ["edit", ""], "✍": ["edit", ""],
  "📊": ["chart", ""], "📈": ["trendingUp", ""], "📉": ["trendingDown", ""],
  "🔍": ["search", ""], "🔎": ["search", ""],
  "🛠": ["tool", ""], "🔧": ["tool", ""], "⚙": ["tool", ""],
  "🐛": ["bug", ""], "🪲": ["bug", ""],
  "📁": ["folder", ""], "📂": ["folder", ""], "🗂": ["folder", ""],
  "📄": ["file", ""], "📃": ["file", ""], "📑": ["file", ""], "📋": ["file", ""], "🧾": ["file", ""],
  "🔗": ["link", ""], "📎": ["link", ""],
  "💬": ["message", ""], "💭": ["message", ""], "📢": ["message", ""],
  "⏰": ["clock", ""], "⏳": ["clock", ""], "⏱": ["clock", ""],
  "📅": ["calendar", ""], "📆": ["calendar", ""], "🗓": ["calendar", ""],
  "👉": ["arrowRight", ""], "➡": ["arrowRight", ""],
  "👈": ["arrowLeft", ""], "⬅": ["arrowLeft", ""],
  "⬆": ["arrowUp", ""], "🔼": ["arrowUp", ""],
  "⬇": ["arrowDown", ""], "🔽": ["arrowDown", ""],
  "🔴": ["dot", "err"], "🟢": ["dot", "ok"], "🟡": ["dot", "warn"], "🟠": ["dot", "warn"],
  "🔵": ["dot", ""], "🟣": ["dot", ""], "⚪": ["dot", ""], "⚫": ["dot", ""],
  "❓": ["help", ""], "❔": ["help", ""], "ℹ": ["info", ""],
  "🔔": ["bell", ""], "🔕": ["bell", ""],
  "🔒": ["lock", ""], "🔐": ["lock", ""], "🔏": ["lock", ""], "🔓": ["lock", ""],
  "🌐": ["globe", ""],
  "💻": ["monitor", ""], "🖥": ["monitor", ""],
  "🤖": ["bot", ""],
  "🛡": ["shield", ""],
};
let MD_EMOJI_LOOKUP = null;
let MD_EMOJI_RE = null;
function mdEmojiRegex() {
  if (MD_EMOJI_RE) return MD_EMOJI_RE;
  MD_EMOJI_LOOKUP = {};
  const parts = [];
  for (const raw of Object.keys(MD_EMOJI)) {
    const key = raw.replace(/\uFE0F/g, "");
    if (MD_EMOJI_LOOKUP[key]) continue;
    MD_EMOJI_LOOKUP[key] = MD_EMOJI[raw];
    parts.push(Array.from(key).map(c =>
      c.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "\\uFE0F?").join(""));
  }
  parts.sort((a, b) => b.length - a.length);
  MD_EMOJI_RE = new RegExp(
    "([0-9#*])\\uFE0F?\\u20E3|" + parts.join("|") +
    "|\\p{Emoji_Presentation}(?:\\uFE0F|\\u200D\\uFE0F?\\p{Emoji_Presentation})*", "gu");
  return MD_EMOJI_RE;
}
function mdEmojiNode(doc, m) {
  if (m[1] !== undefined) {   // keycap 序号 1️⃣ → 中性数字徽标
    const num = doc.createElement("span");
    num.className = "md-num";
    num.textContent = m[1];
    return num;
  }
  const raw = m[0];
  const info = MD_EMOJI_LOOKUP && MD_EMOJI_LOOKUP[raw.replace(/\uFE0F/g, "")];
  const span = doc.createElement("span");
  if (info) {
    span.className = "md-ico" + (info[1] ? " md-ico-" + info[1] : "");
    span.setAttribute("aria-hidden", "true");
    span.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">' +
      (MD_ICO_PATHS[info[0]] || MD_ICO_PATHS.sparkle) + '</svg>';
    return span;
  }
  span.className = "md-emoji";
  span.textContent = raw;
  return span;
}
function decorateMdIcons(root) {
  if (!root || !root.ownerDocument) return;
  const doc = root.ownerDocument;
  const re = mdEmojiRegex();
  const walker = doc.createTreeWalker(root, 4, {
    acceptNode(node) {
      const p = node.parentElement;
      if (!p || p.closest("pre, code, kbd, samp, script, style, .md-ico, .md-num, .md-emoji")) return 2;
      return 1;
    },
  });
  const nodes = [];
  while (walker.nextNode()) nodes.push(walker.currentNode);
  for (const node of nodes) {
    const text = node.nodeValue;
    if (!text) continue;
    re.lastIndex = 0;
    let m, last = 0, out = null;
    while ((m = re.exec(text))) {
      if (!m[0]) { re.lastIndex++; continue; }
      if (!out) out = [];
      if (m.index > last) out.push(doc.createTextNode(text.slice(last, m.index)));
      out.push(mdEmojiNode(doc, m));
      last = m.index + m[0].length;
    }
    if (!out) continue;
    if (last < text.length) out.push(doc.createTextNode(text.slice(last)));
    node.replaceWith(...out);
  }
}
/* 表格外包滚动容器: 宽表(时间线/对比表)不再撑破气泡, 窄表不受影响。
 * data-dec 幂等, 流式重渲染重复调用不会套双层 wrapper */
function decorateTables(root) {
  if (!root || !root.querySelectorAll) return;
  root.querySelectorAll("table:not([data-dec])").forEach(tb => {
    if (tb.closest(".table-wrap")) return;   // 双保险
    tb.setAttribute("data-dec", "1");
    const wrap = document.createElement("div");
    wrap.className = "table-wrap";
    tb.replaceWith(wrap);
    wrap.appendChild(tb);
  });
  decorateMdIcons(root);
  decorateFileRefs(root);
}

/* ============================================================
 * 文件名胶囊 & 右侧源码预览面板（参考 Antigravity 点击文件名右栏直看）
 * - 自动识别 Markdown 中的 file:// 链接、相对路径链接以及行内代码文件引用
 *   （如 `static/app.css`、`music.js:946`、`app.css`）
 * - 渲染带语言微标的轻量内联胶囊（{} app.css / JS music.js / </> index.html）
 * - 点击经 /api/file 读取并在右侧 #file-panel 语法高亮 + 行号定位高亮展示
 * ============================================================ */
const FILE_EXT_META = {
  css: { tag: "{}", cls: "ext-css", lang: "css" },
  scss: { tag: "{}", cls: "ext-css", lang: "scss" },
  less: { tag: "{}", cls: "ext-css", lang: "less" },
  js: { tag: "JS", cls: "ext-js", lang: "javascript" },
  mjs: { tag: "JS", cls: "ext-js", lang: "javascript" },
  cjs: { tag: "JS", cls: "ext-js", lang: "javascript" },
  ts: { tag: "TS", cls: "ext-ts", lang: "typescript" },
  tsx: { tag: "TS", cls: "ext-ts", lang: "typescript" },
  jsx: { tag: "JS", cls: "ext-js", lang: "javascript" },
  html: { tag: "</>", cls: "ext-html", lang: "xml" },
  htm: { tag: "</>", cls: "ext-html", lang: "xml" },
  xml: { tag: "</>", cls: "ext-html", lang: "xml" },
  svg: { tag: "</>", cls: "ext-html", lang: "xml" },
  py: { tag: "PY", cls: "ext-py", lang: "python" },
  pyi: { tag: "PY", cls: "ext-py", lang: "python" },
  rs: { tag: "RS", cls: "ext-rs", lang: "rust" },
  json: { tag: "{}", cls: "ext-cfg", lang: "json" },
  toml: { tag: "{}", cls: "ext-cfg", lang: "ini" },
  yaml: { tag: "{}", cls: "ext-cfg", lang: "yaml" },
  yml: { tag: "{}", cls: "ext-cfg", lang: "yaml" },
  ini: { tag: "{}", cls: "ext-cfg", lang: "ini" },
  cfg: { tag: "{}", cls: "ext-cfg", lang: "ini" },
  md: { tag: "MD", cls: "ext-md", lang: "markdown" },
  markdown: { tag: "MD", cls: "ext-md", lang: "markdown" },
  txt: { tag: "TX", cls: "ext-md", lang: "plaintext" },
  log: { tag: "LG", cls: "ext-md", lang: "plaintext" },
  sh: { tag: ">_", cls: "ext-sh", lang: "bash" },
  bash: { tag: ">_", cls: "ext-sh", lang: "bash" },
  cmd: { tag: ">_", cls: "ext-sh", lang: "dos" },
  bat: { tag: ">_", cls: "ext-sh", lang: "dos" },
  ps1: { tag: ">_", cls: "ext-sh", lang: "powershell" },
  go: { tag: "GO", cls: "ext-py", lang: "go" },
  java: { tag: "JV", cls: "ext-rs", lang: "java" },
  c: { tag: "C", cls: "ext-ts", lang: "c" },
  h: { tag: "H", cls: "ext-ts", lang: "c" },
  cpp: { tag: "C+", cls: "ext-ts", lang: "cpp" },
  hpp: { tag: "H+", cls: "ext-ts", lang: "cpp" },
  sql: { tag: "SQ", cls: "ext-css", lang: "sql" },
  nsh: { tag: ">_", cls: "ext-sh", lang: "plaintext" },
  nsi: { tag: "NS", cls: "ext-md", lang: "plaintext" },
};

function parseFileTarget(raw) {
  if (!raw || typeof raw !== "string") return null;
  let s = raw.trim();
  if (!s || /\s/.test(s) || s.length > 260) return null;
  if (/^(https?|mailto|data|javascript):/i.test(s) || s.startsWith("#")) return null;

  let lineStart = 0, lineEnd = 0;
  // 提取 #L10-L20 / #L10 / :10-20 / :10 行号后缀
  const hashM = /#L(\d+)(?:-L?(\d+))?$/i.exec(s);
  if (hashM) {
    lineStart = parseInt(hashM[1], 10) || 0;
    lineEnd = parseInt(hashM[2] || hashM[1], 10) || lineStart;
    s = s.slice(0, hashM.index);
  } else {
    const colM = /:(\d+)(?:-(\d+))?$/.exec(s);
    if (colM && !(s.length === 2 && /^[a-zA-Z]:$/.test(s))) {
      lineStart = parseInt(colM[1], 10) || 0;
      lineEnd = parseInt(colM[2] || colM[1], 10) || lineStart;
      s = s.slice(0, colM.index);
    }
  }

  let cleanPath = s;
  if (/^file:\/\//i.test(cleanPath)) {
    try { cleanPath = decodeURIComponent(cleanPath); } catch (e) { /* 保留原串 */ }
    cleanPath = cleanPath.replace(/^file:\/\/\//i, "");
    if (!/^[a-zA-Z]:/.test(cleanPath) && !cleanPath.startsWith("/")) cleanPath = "/" + cleanPath;
  }
  const base = cleanPath.split(/[\\/]/).pop() || "";
  const dot = base.lastIndexOf(".");
  if (dot <= 0 || dot === base.length - 1) return null;
  const ext = base.slice(dot + 1).toLowerCase();
  if (!FILE_EXT_META[ext]) return null;
  // 过滤明显版本号/域名(如 v5.6.1 / 127.0.0.1)
  if (/^v?\d+(\.\d+)+$/i.test(base)) return null;
  return { path: cleanPath, name: base, ext, lineStart, lineEnd };
}

function makeFileRefBadge(ext) {
  const m = FILE_EXT_META[ext] || { tag: "F", cls: "ext-md" };
  const sp = document.createElement("span");
  sp.className = "fr-badge " + m.cls;
  sp.textContent = m.tag;
  return sp;
}

/* 会话 workdir 树内判定: 与服务端 /api/file 同口径(20261210 权限收敛)。
 * 树外的文件名不渲染成链接——点了必然 404/403, 与其给个死链接不如纯文本。
 * 相对路径、以及站点根相对的 /static/app.css 都交给服务端按 workdir 解析
 * (20261215: 后者此前被当成盘符绝对路径, 点了 403)。
 * ~/... 家目录引用、通配符/占位符不是可打开文件, 不渲染。 */
function fileRefInWorkdir(parsedPath) {
  const wd = activeSessionWorkdir();
  if (!wd) return false;   // 会话无 workdir: 服务端也会 400, 不给链接
  const p = parsedPath.replace(/^file:\/\/\//, "").replace(/^file:\/\//, "");
  if (p.startsWith("~")) return false;            // 家目录引用必然在树外
  if (/[*?<>]/.test(p)) return false;             // 通配/占位符(如 *.py、<id>.md)
  if (/(^|[\\/])\.\.([\\/]|$)/.test(p)) return false;   // .. 越界必然 403
  if (!/^[A-Za-z]:[\\/]/.test(p)) return true;    // 相对路径或站点根路径
  try {
    const norm = (s) => s.replace(/[\\/]+/g, "/").replace(/[\\/]$/, "").toLowerCase();
    const w = norm(wd), t = norm(p);
    return t === w || t.startsWith(w + "/");
  } catch (e) { return false; }
}

function decorateFileRefs(root) {
  if (!root || !root.querySelectorAll) return;
  // 1) Markdown 链接: [app.css](file:///...#L10-L20) 或 [server.py](aulos/server.py)
  root.querySelectorAll("a[href]:not([data-file-dec])").forEach(a => {
    const href = a.getAttribute("href") || "";
    const parsed = parseFileTarget(href);
    if (!parsed) return;
    if (!fileRefInWorkdir(parsed.path)) return;   // 树外/无 workdir: 保持纯链接外观但不做文件胶囊
    a.setAttribute("data-file-dec", "1");
    a.classList.add("file-ref");
    a.dataset.filePath = parsed.path;
    if (parsed.lineStart) a.dataset.lineStart = String(parsed.lineStart);
    if (parsed.lineEnd) a.dataset.lineEnd = String(parsed.lineEnd);
    const rawLabel = (a.textContent || "").trim() || parsed.name;
    a.textContent = "";
    a.appendChild(makeFileRefBadge(parsed.ext));
    const nameEl = document.createElement("span");
    nameEl.className = "fr-name";
    nameEl.textContent = rawLabel;
    a.appendChild(nameEl);
    a.addEventListener("click", ev => {
      ev.preventDefault();
      ev.stopPropagation();
      openFilePanel(parsed.path, parsed.lineStart, parsed.lineEnd);
    });
  });

  // 2) 行内代码文件名: `static/app.css` / `music.js:946` / `app.css`
  root.querySelectorAll(":not(pre) > code:not([data-file-dec])").forEach(code => {
    if (code.closest("a, pre, .file-ref")) return;
    const raw = (code.textContent || "").trim();
    const parsed = parseFileTarget(raw);
    if (!parsed) return;
    if (!fileRefInWorkdir(parsed.path)) return;   // 树外/无 workdir: 保留普通行内代码外观
    code.setAttribute("data-file-dec", "1");
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "file-ref";
    btn.setAttribute("data-file-dec", "1");
    btn.dataset.filePath = parsed.path;
    if (parsed.lineStart) btn.dataset.lineStart = String(parsed.lineStart);
    if (parsed.lineEnd) btn.dataset.lineEnd = String(parsed.lineEnd);
    btn.title = parsed.path + (parsed.lineStart ? ":" + parsed.lineStart : "");
    btn.appendChild(makeFileRefBadge(parsed.ext));
    const nameEl = document.createElement("span");
    nameEl.className = "fr-name";
    nameEl.textContent = raw;
    btn.appendChild(nameEl);
    btn.addEventListener("click", ev => {
      ev.preventDefault();
      ev.stopPropagation();
      openFilePanel(parsed.path, parsed.lineStart, parsed.lineEnd);
    });
    code.replaceWith(btn);
  });
}

/* 将 hljs 高亮 HTML 按行安全拆分(跨行 <span class="hljs-comment"> 等在行尾闭合、下行为续开) */
function splitHighlightedHtmlLines(html) {
  const lines = [];
  let cur = "";
  const openTags = [];
  const re = /(<\/?span\b[^>]*>|\n)/g;
  let last = 0, m;
  while ((m = re.exec(html)) !== null) {
    cur += html.slice(last, m.index);
    const tok = m[1];
    if (tok === "\n") {
      for (let i = openTags.length - 1; i >= 0; i--) cur += "</span>";
      lines.push(cur);
      cur = openTags.join("");
    } else if (tok.startsWith("</")) {
      openTags.pop();
      cur += tok;
    } else {
      openTags.push(tok);
      cur += tok;
    }
    last = m.index + tok.length;
  }
  cur += html.slice(last);
  for (let i = openTags.length - 1; i >= 0; i--) cur += "</span>";
  lines.push(cur);
  return lines;
}

let _filePanelPath = "";
let _filePanelSeq = 0;

function closeFilePanel() {
  const pane = $("pane");
  if (pane) pane.classList.remove("file-open");
}

/* ---------- diff 侧栏视图: 点 diff 卡头部在 #file-panel 里看完整变更 ----------
 * 复用文件面板的开合/拖宽/关闭。
 * 20261211: 显示文件全文——通过 /api/file 拉取整个文件渲染全部行,
 * 变更行叠 ± 着色、删除行以删除样式插在新文件对应位置之前;
 * 拉不到全文(文件已删/超 512KB/无 workdir)时回落纯 diff 渲染。 */
function openDiffPanel(diffText, meta) {
  const pane = $("pane");
  const body = $("file-body");
  if (!pane || !body || !diffText) return;
  pane.classList.remove("plan-open", "sa-open");
  pane.classList.add("file-open");

  const lines = diffText.split(String.fromCharCode(10));
  let add = 0, del = 0, newPath = "";
  for (const l of lines) {
    if (l.startsWith("+++") && l.includes("/")) { newPath = l.replace(/^\+\+\+\s*/, ""); continue; }
    if (l.startsWith("---")) continue;                    // 旧文件头不计 del(20261211 修复)
    if (l.startsWith("@@") || l.startsWith("\\")) continue;
    if (l.startsWith("+")) add++;
    else if (l.startsWith("-")) del++;
  }
  const dispPath = newPath.replace(/^[ab]\//, "");
  const fName = dispPath.split(/[\\/]/).pop() || "diff";

  const dot = fName.lastIndexOf(".");
  const ext = dot > 0 ? fName.slice(dot + 1).toLowerCase() : "";
  const fm = FILE_EXT_META[ext] || { tag: "F", cls: "ext-md" };
  const badgeEl = $("file-badge");
  if (badgeEl) {
    badgeEl.className = "fp-badge " + fm.cls;
    badgeEl.textContent = fm.tag;
  }
  $("file-name").textContent = fName;
  $("file-rel").textContent = dispPath || fName;
  const linesEl = $("file-lines");
  if (linesEl) {
    linesEl.textContent = "+" + add + " -" + del;
    linesEl.hidden = false;
  }
  _filePanelPath = dispPath;
  const copyBtn = $("file-copy-path");
  if (copyBtn) copyBtn.hidden = false;

  body.innerHTML = '<div class="fp-state">…</div>';

  // 解析 diff: 每个 hunk 记录 新文件行号→角色, 删除行挂在其新位置之前
  const hunks = [];
  let cur = null, oldLn = 0, newLn = 0;
  for (const l of lines) {
    if (l.startsWith("---") || l.startsWith("+++")) continue;
    if (l.startsWith("@@")) {
      const m = l.match(/-(\d+)/);
      oldLn = m ? parseInt(m[1], 10) - 1 : 0;
      const m2 = l.match(/\+(\d+)/);
      newLn = m2 ? parseInt(m2[1], 10) - 1 : 0;
      cur = { newStart: newLn + 1, marks: new Map(), delLines: [] };
      hunks.push(cur);
      continue;
    }
    if (!cur) continue;
    if (l.startsWith("+")) { cur.marks.set(newLn + 1, "add"); newLn++; }
    else if (l.startsWith("-")) { cur.delLines.push(l.slice(1)); oldLn++; }
    else { newLn++; oldLn++; }
  }

  const renderPureDiff = () => {
    const wrap = document.createElement("div");
    wrap.className = "fp-code-wrap fp-diff";
    let o = 0, n = 0;
    for (const l of lines) {
      if (l.startsWith("---") || l.startsWith("+++")) continue;
      if (l.startsWith("@@")) {
        const m = l.match(/-(\d+)/);
        o = m ? parseInt(m[1], 10) - 1 : 0;
        const m2 = l.match(/\+(\d+)/);
        n = m2 ? parseInt(m2[1], 10) - 1 : 0;
        const h = document.createElement("div");
        h.className = "fp-line fp-hunk";
        h.innerHTML = '<span class="fp-ln"></span><span class="fp-code"></span>';
        h.querySelector(".fp-code").textContent = l;
        wrap.appendChild(h);
        continue;
      }
      const kind = l.startsWith("+") ? "add" : l.startsWith("-") ? "del" : "ctx";
      if (kind !== "del") n++;
      if (kind !== "add") o++;
      const row = document.createElement("div");
      row.className = "fp-line " + kind;
      row.innerHTML = '<span class="fp-ln"></span><span class="fp-code"></span>';
      row.querySelector(".fp-ln").textContent = kind === "del" ? String(o) : String(n);
      row.querySelector(".fp-code").textContent = l.length ? l : " ";
      wrap.appendChild(row);
    }
    body.innerHTML = "";
    body.appendChild(wrap);
    body.scrollTop = 0;
  };

  (async () => {
    try {
      const wd = activeSessionWorkdir();
      if (!wd || !dispPath) throw new Error("no workdir");
      const qs = new URLSearchParams({ path: dispPath, workdir: wd });
      const r = await fetch("/api/file?" + qs.toString());
      if (!r.ok) throw new Error("no full text");
      const data = await r.json();
      if (data.truncated) throw new Error("too large");

      const content = data.content || "";
      const ext2 = (fName.lastIndexOf(".") > 0 ? fName.slice(fName.lastIndexOf(".") + 1) : "").toLowerCase();
      const langMeta = FILE_EXT_META[ext2];
      // 代码高亮: 与文件预览同管线(hljs 整段高亮→按行拆分, 跨行 token 开闭补齐)
      let highlighted = escapeHtml(content);
      if (typeof hljs !== "undefined" && content.length <= 200 * 1024) {
        try {
          const lang = langMeta && langMeta.lang;
          if (lang && lang !== "plaintext" && hljs.getLanguage(lang)) {
            highlighted = hljs.highlight(content, { language: lang, ignoreIllegals: true }).value;
          }
        } catch (e) { /* 回退纯文本转义 */ }
      }
      const htmlLines = splitHighlightedHtmlLines(highlighted);

      const fileLines = content.split("\n");
      const delAt = new Map();   // 新文件行号 -> 该行位之前的删除行文本数组
      for (const h of hunks) {
        if (h.delLines.length) delAt.set(h.newStart, h.delLines.slice());
      }
      const wrap = document.createElement("div");
      wrap.className = "fp-code-wrap fp-diff fp-full";
      for (let i = 0; i < fileLines.length; i++) {
        const ln = i + 1;
        let role = "ctx";
        for (const h of hunks) if (h.marks.has(ln)) { role = h.marks.get(ln); break; }
        const dels = delAt.get(ln);
        if (dels) {
          for (const dt of dels) {
            const dr = document.createElement("div");
            dr.className = "fp-line del";
            dr.innerHTML = '<span class="fp-ln">·</span><span class="fp-code"></span>';
            dr.querySelector(".fp-code").textContent = dt;
            wrap.appendChild(dr);
          }
          delAt.delete(ln);
        }
        const row = document.createElement("div");
        row.className = "fp-line " + role;
        row.innerHTML = '<span class="fp-ln">' + ln + '</span><span class="fp-code">' + (htmlLines[i] || " ") + '</span>';
        wrap.appendChild(row);
      }
      body.innerHTML = "";
      body.appendChild(wrap);
      const first = wrap.querySelector(".fp-line.add, .fp-line.del");
      if (first) {
        // 手动滚容器: scrollIntoView 会沿祖先链把 #messages 也滚进视野,
        // 刻度(minimap)随之跳变(用户反馈「点预览后左侧刻度跳到上面」)
        body.scrollTop = Math.max(0, first.offsetTop - body.clientHeight / 2);
      }
    } catch (e) {
      renderPureDiff();
    }
  })();
}
window.openDiffPanel = openDiffPanel;

function activeSessionWorkdir() {
  if (state.draft) return state.draftDir || "";
  const run = curRun();
  if (run && run.currentWorkdir) return run.currentWorkdir;
  const s = state.sessions && state.sessions.find(x => x.id === state.sessionId);
  return (s && s.workdir) || "";
}

async function openFilePanel(filePath, lineStart = 0, lineEnd = 0) {
  const pane = $("pane");
  const body = $("file-body");
  if (!pane || !body) return;

  pane.classList.remove("plan-open", "sa-open");
  pane.classList.add("file-open");
  const seq = ++_filePanelSeq;

  const fallbackName = String(filePath || "").split(/[\\/]/).pop() || filePath;
  const dot = fallbackName.lastIndexOf(".");
  const ext = dot > 0 ? fallbackName.slice(dot + 1).toLowerCase() : "";
  const meta = FILE_EXT_META[ext] || { tag: "F", cls: "ext-md", lang: "plaintext" };

  const badgeEl = $("file-badge");
  if (badgeEl) {
    badgeEl.className = "fp-badge " + meta.cls;
    badgeEl.textContent = meta.tag;
  }
  $("file-name").textContent = fallbackName;
  $("file-rel").textContent = filePath;
  const linesEl = $("file-lines");
  if (linesEl) {
    if (lineStart > 0) {
      linesEl.textContent = lineEnd > lineStart ? `L${lineStart}-${lineEnd}` : `L${lineStart}`;
      linesEl.hidden = false;
    } else {
      linesEl.hidden = true;
    }
  }
  // 复制路径钮: diff 视图藏掉过, 文件视图恢复(视图切换共用面板)
  const copyBtn = $("file-copy-path");
  if (copyBtn) copyBtn.hidden = false;
  body.innerHTML = '<div class="fp-state">…</div>';

  try {
    const wd = activeSessionWorkdir();
    const qs = new URLSearchParams({ path: filePath });
    if (wd) qs.set("workdir", wd);
    const r = await fetch("/api/file?" + qs.toString());
    if (seq !== _filePanelSeq) return;
    if (!r.ok) {
      const err = await r.json().catch(() => ({}));
      throw new Error(err.detail || ("HTTP " + r.status));
    }
    const data = await r.json();
    if (seq !== _filePanelSeq) return;

    _filePanelPath = data.path || filePath;
    const realMeta = FILE_EXT_META[data.ext] || meta;
    if (badgeEl) {
      badgeEl.className = "fp-badge " + realMeta.cls;
      badgeEl.textContent = realMeta.tag;
    }
    $("file-name").textContent = data.name || fallbackName;
    $("file-rel").textContent = data.rel_path || data.path || filePath;
    if (data.matched_by === "name") {
      // 原路径不存在, 服务端按文件名/目录片段找到了近似文件: 明确告知,
      // 免得用户以为打开的是自己点的那个路径。
      toast(t("app.179", { p0: data.rel_path || data.path || filePath }));
    }

    let highlighted = escapeHtml(data.content || "");
    if (typeof hljs !== "undefined" && data.content && data.content.length <= 200 * 1024) {
      try {
        const lang = realMeta.lang;
        if (lang && lang !== "plaintext" && hljs.getLanguage(lang)) {
          highlighted = hljs.highlight(data.content, { language: lang, ignoreIllegals: true }).value;
        }
      } catch (e) { /* 回退纯文本转义 */ }
    }

    const htmlLines = splitHighlightedHtmlLines(highlighted);
    const frag = document.createDocumentFragment();
    const table = document.createElement("div");
    table.className = "fp-code-wrap";
    const ls = Number(lineStart) || 0;
    const le = Number(lineEnd) || ls;
    let firstHl = null;
    for (let i = 0; i < htmlLines.length; i++) {
      const ln = i + 1;
      const row = document.createElement("div");
      const hit = ls > 0 && ln >= ls && ln <= le;
      row.className = "fp-line" + (hit ? " hl" : "");
      row.dataset.line = String(ln);
      row.innerHTML = '<span class="fp-ln">' + ln + '</span><span class="fp-code">' + (htmlLines[i] || " ") + '</span>';
      if (hit && !firstHl) firstHl = row;
      table.appendChild(row);
    }
    if (data.truncated) {
      const note = document.createElement("div");
      note.className = "fp-trunc";
      note.textContent = "… (file truncated at 512 KB)";
      table.appendChild(note);
    }
    frag.appendChild(table);
    body.innerHTML = "";
    body.appendChild(frag);

    if (firstHl) {
      // 手动滚容器(scrollIntoView 会连带滚 #messages, minimap 刻度跳变)
      body.scrollTop = Math.max(0, firstHl.offsetTop - body.clientHeight / 2);
    } else {
      body.scrollTop = 0;
    }
  } catch (e) {
    if (seq !== _filePanelSeq) return;
    body.innerHTML = '<div class="fp-state fp-err"></div>';
    body.querySelector(".fp-err").textContent = fileErrorText(e);
  }
}

/* /api/file 的 detail 是英文原文, 面板里直接展示太生硬; 两类常见失败换成
 * 可操作的中文说明(其余未知错误保留原文, 方便排查)。 */
function fileErrorText(e) {
  const raw = e && e.message ? e.message : String(e);
  const miss = /^file not found: (.*)$/.exec(raw);
  if (miss) return t("app.180", { p0: miss[1] });
  if (raw === "file outside session workdir") return t("app.181");
  return raw;
}

if ($("file-close")) $("file-close").onclick = closeFilePanel;
if ($("file-copy-path")) {
  $("file-copy-path").onclick = async () => {
    if (!_filePanelPath) return;
    const ok = await copyText(_filePanelPath);
    toast(ok ? t("app.018") : t("app.019"));
  };
}
window.openFilePanel = openFilePanel;
window.closeFilePanel = closeFilePanel;
window.decorateFileRefs = decorateFileRefs;
window.parseFileTarget = parseFileTarget;


/* ============================================================
 * 工作目录（项目）: 草稿态选择 + 顶栏标签展示
 * ============================================================ */
function dirName(p) { return p ? p.split(/[\\/]/).filter(Boolean).pop() : null; }

function refreshWorkdirTag() {
  // 顶栏标签: 草稿 → 预选项目; 会话 → 其运行态里的工作目录。
  // 任务类会话（无工作目录）不显示标签——服务进程的目录名与会话无关。
  // currentWorkdir 仅首次切入时从 /messages 填充; loadSessions 会同源
  // 回填, 但两条链路时序上仍可能一新一旧（loadSessions 非每次都触发）,
  // 以侧栏列表值兜底, 保证胶囊与项目分组永远一致。
  const wd = state.draft ? state.draftDir
    : (curRun() ? (curRun().currentWorkdir
        ?? state.sessions.find(s => s.id === state.sessionId)?.workdir ?? null)
      : null);
  const name = dirName(wd);
  $("ws-tag").style.display = name ? "" : "none";
  if (name) $("ws-tag-text").textContent = name;
}

const dirPop = $("dir-pop");
let dirBrowsePath = null;

async function browseDir(path) {
  const err = $("dir-err");
  err.classList.remove("show");
  try {
    const q = path ? "?path=" + encodeURIComponent(path) : "";
    const r = await fetch("/api/dirs" + q);
    if (!r.ok) {
      const e = await r.json().catch(() => ({}));
      throw new Error(e.detail || r.status);
    }
    const data = await r.json();
    dirBrowsePath = data.path;
    $("dir-path-input").value = data.path;
    const list = $("dir-list");
    list.innerHTML = "";
    if (!data.dirs.length) {
      list.innerHTML = t("app.022");
      return;
    }
    for (const name of data.dirs) {
      const it = document.createElement("div");
      it.className = "dir-item";
      it.innerHTML = FOLDER_SVG + '<span></span>';
      it.querySelector("span").textContent = name;
      it.onclick = () => browseDir(dirBrowsePath.replace(/[\\/]+$/, "") + "\\" + name);
      list.appendChild(it);
    }
  } catch (e) {
    err.textContent = t("app.023") + e.message;
    err.classList.add("show");
  }
}

function openDirPop(anchor = $("btn-add-project")) {
  const r = anchor.getBoundingClientRect();
  dirPop.classList.add("open");
  const left = Math.max(10, Math.min(r.left, window.innerWidth - 352));
  dirPop.style.left = left + "px";
  dirPop.style.top = "auto";
  dirPop.style.bottom = (window.innerHeight - r.top + 8) + "px";
  browseDir("");
}
function closeDirPop() { dirPop.classList.remove("open"); }

$("dir-up").onclick = () => {
  const parts = (dirBrowsePath || "").split(/[\\/]/).filter(Boolean);
  if (!parts.length) return;
  parts.pop();
  if (!parts.length) return;
  // 只剩盘符（如 "D:"）时补上根斜杠，避免 Path("D:") 落到盘符当前目录
  browseDir(parts.length === 1 && /^[a-zA-Z]:$/.test(parts[0]) ? parts[0] + "\\" : parts.join("\\"));
};
function goDirInput() { browseDir($("dir-path-input").value.trim()); }
$("dir-go").onclick = goDirInput;
$("dir-path-input").addEventListener("keydown", ev => {
  ev.stopPropagation();
  if (ev.key === "Enter") goDirInput();
});
$("dir-pick").onclick = () => {
  if (!dirBrowsePath) return;
  addProject(dirBrowsePath);
  if (state.draft && !state.draftRemote) {   // 从欢迎页打开: 选中的目录同时作为草稿的工作区
    state.draftDir = dirBrowsePath;
    showEmptyState();
  }
  closeDirPop();
};
document.addEventListener("click", ev => {
  if (!dirPop.classList.contains("open")) return;
  const addBtn = $("btn-add-project");
  if (!dirPop.contains(ev.target)
      && !(addBtn && addBtn.contains(ev.target))) closeDirPop();
});

/* 顶栏标题旁"…"钮 → 菜单(重命名/置顶/归档), 锚定按钮, 复用 dd-pop 样式 */
$("doc-more").onclick = ev => {
  ev.stopPropagation();
  if (state.draft || !state.sessionId) return;   // 草稿态没有可命名的会话
  const cur = state.sessions.find(s => s.id === state.sessionId);
  if (!cur) return;
  const moreBtn = $("doc-more");
  if (moreBtn._pop) { moreBtn._pop.close(); moreBtn._pop = null; return; }   // 再点 = 关
  const pop = window.anchoredPop(moreBtn, "dd-pop title-pop");
  moreBtn._pop = pop;
  const origClose = pop.close;
  pop.close = () => { origClose(); moreBtn._pop = null; };
  const mkOpt = (icoSvg, labelKey, act) => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "dd-opt";
    b.innerHTML = '<span class="dd-ico">' + icoSvg + '</span><span class="dd-txt"></span>';
    b.querySelector(".dd-txt").textContent = t(labelKey);
    b.onclick = async ev2 => { ev2.stopPropagation(); pop.close(); await act(); };
    pop.appendChild(b);
  };
  mkOpt(window.PENCIL_SMALL_SVG, "sidebar.085", async () => {
    const title = await window.promptDialog(t("sidebar.085"), { title: t("sidebar.085"), value: window.displayTitle(cur) });
    if (title && title !== window.displayTitle(cur)) window.renameSession(state.sessionId, title);
  });
  mkOpt(window.PIN_SMALL_SVG, cur.pinned ? "sidebar.087" : "sidebar.086", () => window.togglePin(cur));
  // 远端会话不提供归档入口
  if (!cur.remote) {
    mkOpt(window.ARCHIVE_BOX_SVG, "sidebar.083", () => window.setSessionArchived(cur.id, true));
  }
};

/* ============================================================
 * 会话切换 / 新建 / 历史回放
 * ============================================================ */
/* 拉取并渲染会话历史。首次切入与断线重同步共用:
 * 重同步会替换整列 DOM, 旧的流式指针一并作废——
 * 断连窗口内丢掉的事件以服务端落盘的历史为准。 */
async function loadSessionHistory(id) {
  const run = runOf(id), col = colOf(id);
  run.loading = true;
  col.innerHTML = t("app.024");
  run.toolResultIndex = {};
  try {
    const r = await fetch(`/api/sessions/${id}/messages`);
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const data = await r.json();
    run.currentWorkdir = data.workdir || null;
    flushAssistantBubble(run);
    run.curBubble = null;
    run.curThinking = null;
    run.activeToolCard = null;
    run.liveToolCards = {};
    // 时间分片回放: 长会话几百条历史一次同步渲染会阻塞主线程数秒——
    // 界面冻结、切不了别的会话。每渲染一条查一次耗时, 超过阈值就主动
    // 让出主线程。分片渲染写进游离列 buf（不在文档树: 不排版不绘制,
    // 加载中占位保持可见）, 渲染完一次性换入真列再同步滚到底——
    // 用户只经历"加载中→最新内容", 没有逐条刷出和滚动跳动。
    // pinned 只在同步渲染片段内置好、让出前置回 null: 分片间隙的 WS
    // 事件仍按 state.sessionId 路由到可见列(占位符后追加, 换入时保留)。
    const buf = document.createElement("div");
    buf.className = "msg-col";
    const placeholder = col.firstElementChild;   // "加载中…"占位
    const CHUNK_MS = 50;
    let t0 = performance.now();
    for (const m of data.messages) {
      pinnedCol = buf; pinnedRun = run;
      renderHistoryMessage(m);
      if (performance.now() - t0 > CHUNK_MS) {
        pinnedCol = null; pinnedRun = null;
        await new Promise(res => setTimeout(res, 0));
        t0 = performance.now();
      }
    }
    pinnedCol = null; pinnedRun = null;
    // 悬空 tool_use 收口: 轮次早已结束的, 结果永远来不了;
    // 仍在跑的轮次保留"运行中", 等活动流的 tool_result 按 id 配对闭合。
    // .sa-card(子代理卡)豁免: 运行态由 subagent_done/回放 ok/cancel 管理
    // ——agent_wait 收尾后 worker 可能还在跑, 回放收口不扫它
    // (20261219: 回执置 run 后在这里被扫成 stopped, 胶囊永不出现)。
    if (!run.busy) {
      buf.querySelectorAll('.tool-row[data-state="run"]:not(.sa-card)')
        .forEach(el => setToolState(el, "stopped"));
    }
    collapseFinishedToolGroups(buf);   // 历史回放: 已结束的分组回到默认折叠
    // 一次性换入: 摘掉占位符, 历史整体进真列; 加载中间隙实时追加的
    // 流式节点(在占位符之后)挪到历史尾部——时序天然更晚, 且
    // run.curBubble 等指针指向的仍是原节点, 清空重绘会丢在途轮次
    const live = Array.from(col.childNodes).filter(n => n !== placeholder);
    col.textContent = "";
    while (buf.firstChild) col.appendChild(buf.firstChild);
    for (const n of live) col.appendChild(n);
    run.loaded = true;
    // 子代理流回放: 服务端已把 worker 线级事件持久化(subagent_stream),
    // 随 messages 一次性带回。对每条流把事件喂给现有 onSubagentEvent
    // 渲染管线(伪会话 id), 面板按真实流重建——prompt 气泡/思考/工具
    // 全文都在, 不再用 manifest 摘要兜底。旧会话无流记录则跳过。
    if (data.subagent_streams && Object.keys(data.subagent_streams).length) {
      replaySubagentStreams(id, data.subagent_streams);
    }
    // 回放收尾统一刷一次运行中胶囊: spawn 回执置 run 的卡在
    // completeToolCard 时 pinnedRun 可能尚未回填/卡片时序未定,
    // 这里全部就位后重绘一次, 胶囊(输入卡左上)才会在刷新后出现。
    if (typeof saRenderLiveBar === "function") saRenderLiveBar();
    // selectSession 不再 await 本函数: 滚动到底在这里补——同一任务内
    // 先滚后绘制, 观感即"加载中"直接跳到最新, 无滚动过程
    if (state.sessionId === id) scrollToBottom(true);
  } catch (e) {
    col.innerHTML = "";
    pinnedCol = col; pinnedRun = run;
    addNoteBubble("err", t("app.025") + e.message);
    pinnedCol = null; pinnedRun = null;
  } finally {
    run.loading = false;
  }
}

/* 历史回放后: 按持久化的子代理流重建面板内容。
 * data.subagent_streams: { agent_id -> {events, ok, duration_s} }。
 * 事件与实时 subagent_event 的 event 字段同构——逐条喂给 onSubagentEvent
 * (伪会话 id "sub:"+agent_id), 复用现有渲染管线零新渲染代码。
 * 卡片本身已由 spawn 回执路径(renderHistoryMessage 的 tool_result
 * 升级)建好; 这里只填流内容 + 置终态。 */
function replaySubagentStreams(id, streams) {
  for (const [agentId, s] of Object.entries(streams)) {
    const pseudo = "sub:" + agentId;
    const events = (s && s.events) || [];
    for (const ev of events) {
      try { onSubagentEvent({ type: "subagent_event",
                              agent_id: agentId, event: ev }, id); }
      catch (e) { /* 单条事件坏不拖垮整段回放 */ }
    }
    // 终态: 流记录带 ok 说明 worker 已收尾(历史会话必然如此);
    // 按现有生命周期函数置卡片绿/红 + 耗时, 与实时路径同一出口。
    // ok == null: worker 仍在跑(运行中刷新, /messages 已并入 persister
    // 缓冲快照)——spawn 回执路径已把卡翻绿, 这里纠正回"运行中"且不喂
    // onSubagentDone, 等 WS 的真实 done 事件翻转。
    if (s && s.ok !== null && s.ok !== undefined) {
      try { onSubagentDone({ type: "subagent_done", agent_id: agentId,
                             status: s.ok ? "completed" : "failed",
                             duration_s: s.duration_s }, id); }
      catch (e) { /* 同上 */ }
    } else if (s && events.length) {
      try {
        const run = runOf(id);
        const card = saCardOf(run, agentId);
        if (card) {
          card.classList.remove("sa-done-ok", "sa-done-err");
          setToolState(card, "run");
          if (id === state.sessionId) {
            saRenderTabs(run);
            saRenderLiveBar();
          }
        }
      } catch (e) { /* 同上 */ }
    }
  }
}

async function selectSession(id) {
  saveCurrentInput();           // 切走前保存当前会话的未发送输入
  state.draft = false;
  state.draftMode = null;       // 草稿态预选的模式/计划作废: 不带到别的会话
  state.draftPlan = null;
  state.draftRemote = null;     // 远端草稿目标作废: 会话切换即离开草稿
  state.draftRemoteModel = null;
  state.sessionId = id;
  localStorage.setItem("xc-cur-session", id);   // 桌宠悬浮窗直连 WS 回退时用
  if (window.ctxSwitchSession) window.ctxSwitchSession(id);   // 上下文容量读数切到该会话
  $("pane").classList.remove("empty-view");   // 真实会话: 输入卡回到常规底部布局
  renderDraftChrome();                        // 顺带清掉草稿态的工作区条/建议 chips
  const run = runOf(id);
  markActiveSession();
  refreshDocTitle();
  renderSessionList();          // 未读标识切换
  connectWs(id);                // 已有连接则复用; 旧会话的 WS 原样保留, 后台继续跑
  colOf(id);   // 确保该会话的消息列已创建（惰性建列）
  showCol(id);
  run.unread = 0;               // 打开即已读: 不等历史加载完（否则徽标挂几秒）
  // 历史只在首次切入时拉一次; 之后切换不再重拉——流式 DOM 一直活着,
  // 后台轮次的内容就写在本列里, 切回即所见。
  // 例外(20261212): 切语言时该会话正忙被标脏 → 切入(空闲后)补刷历史,
  // 让工具卡/折叠组头等标签跟上新语言。
  if (!run.loaded && !run.loading) loadSessionHistory(id);
  else if (run.loaded && run._langDirty && !run.busy && !run.loading) {
    run._langDirty = false;
    loadSessionHistory(id).catch(() => {});
  }
  renderSessionList();
  refreshWorkdirTag();
  setBusyUi(run.busy);
  renderQueueCards();   // 待发送卡片跟随会话: 重绘为本会话的排队（无则清掉上个会话的残留）
  syncPlanPanelForActiveSession();   // 切回的会话若有未决计划: 恢复面板弹窗
  syncSaPanelForActiveSession();     // 子代理面板: 跟随当前会话恢复/收起
  syncSaLiveBarForActiveSession();   // 运行中胶囊: 重绘为本会话的（防残留上个会话的）
  // 三设置回显: 会话运行值 → 会话列表缓存（/api/sessions 每项都带持久值/
  // 全局默认）→ 全局默认值。必须无条件 setValue: 否则下拉框残留上一个
  // 会话的显示值, 与本会话实际用的值不一致（"跟随全局"的会话尤其如此）。
  // 权限下拉 value 编码 "base|plan"（splitModeValue 解析）; 会话自己的
  // plan 态在 run.planActive（mode_changed 维护）, 列表缓存在 s.plan_active
  {
    const s = state.sessions.find(x => x.id === id);
    const gd = state.globalDefaults;
    const base = run.permissionMode ? splitModeValue(run.permissionMode)[0]
      : (s && s.permission_mode) || gd.permissionMode;
    const plan = run.permissionMode ? splitModeValue(run.permissionMode)[1]
      : (s && s.plan_active) || gd.permissionPlan || false;
    modeDd.setValue(mkModeValue(base, plan));
    thinkDd.setValue(run.thinkingLevel || (s && s.thinking_level) || gd.thinkingLevel || "medium");
    // 模型下拉与会话所属实例匹配: 本地用本地 providers, 远端用远端清单
    applyModelDropdownForSession(s);
  }
  syncThinkingIndicator();   // 切会话必须重算: 转圈只属于"正在等待输出的那个会话"
  renderConn();
  restoreCurrentInput();        // 输入框恢复成该会话未发送的内容
  skillMenuDestroy();           // 切会话收起斜杠菜单; 目录变了下次输入自动重拉
  skillCacheDir = null;         // 会话可能换项目: 强制下次输入重拉技能清单
  scrollToBottom(true);
}

/* 建议 chips: 图标 + 短分类名(参考截图风格), 点击填入完整指令。
   没选工作区给本 app 独有能力, 选了给项目向任务 */
const SUG_SVG = k => '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">' + ({
  music: '<path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/>',
  search: '<circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/>',
  calendar: '<rect x="3" y="4" width="18" height="18" rx="2"/><line x1="16" y1="2" x2="16" y2="6"/><line x1="8" y1="2" x2="8" y2="6"/><line x1="3" y1="10" x2="21" y2="10"/>',
  wrench: '<path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z"/>',
  layers: '<polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/>',
  play: '<circle cx="12" cy="12" r="10"/><polygon points="10 8 16 12 10 16 10 8"/>',
  eye: '<path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/>',
}[k]) + '</svg>';
/* 建议 chips 定义为键名(标签/完整指令两键): 渲染瞬间才查字典——原实现
 * 加载期就调 t() 把译文烤死, 而语言切换发生在 loadSettings 之后, 英文
 * 模式下 chips 永远是中文。问候语(showEmptyState)本就是渲染期取词, 对齐。 */
const SUGS_BLANK = [
  { i: "music", t: "app.029", p: "app.030" },
  { i: "search", t: "app.031", p: "app.032" },
  { i: "calendar", t: "app.033", p: "app.034" },
];
const SUGS_PROJECT = [
  { i: "wrench", t: "app.035", p: "app.036" },
  { i: "layers", t: "app.037", p: "app.038" },
  { i: "play", t: "app.039", p: "app.040" },
  { i: "eye", t: "app.041", p: "app.042" },
];

function showEmptyState() {
  $("pane").classList.add("empty-view");   // 欢迎态: 输入卡随欢迎内容垂直居中
  const col = msgCol();
  const h = new Date().getHours();
  const greet = h < 6 ? t("app.043") : h < 12 ? t("app.044") : h < 14 ? t("app.045") : h < 18 ? t("app.046") : t("app.047");
  col.innerHTML =
    "<div class='empty-state welcome'>" +
    "<img class='watermark' src='" + iconUrl() + "' alt=''>" +
    "<h2>" + greet + t("app.048") + "</h2>" +
    "</div>";
  renderDraftChrome();   // 工作区条/建议 chips 挂在输入卡上下, 不随消息列重绘
}

/* 草稿态: 工作区选择条贴输入卡顶部, 建议 chips 挂输入卡下方; 非草稿态清空 */
function renderDraftChrome() {
  const dock = $("ws-dock"), sug = $("sug-dock");
  if (!state.draft) {
    dock.innerHTML = "";
    sug.innerHTML = "";
    return;
  }
  dock.innerHTML = "<button class='ws-chip' id='ws-chip'></button>"
    + (state.draftRemote ? "<button class='ws-chip remote' id='draft-remote-chip'></button>" : "");
  renderWsChip();
  renderDraftRemoteChip();
  renderSugChips();
}

/* 建议 chips 随已选工作区切换两套文案; ws-chip 选择变化时也要重渲染 */
function renderSugChips() {
  const sug = $("sug-dock");
  if (!state.draft) return;
  const sugs = state.draftDir ? SUGS_PROJECT : SUGS_BLANK;
  sug.innerHTML = sugs.map(s =>
    `<button class='sug-chip'>${SUG_SVG(s.i)}<span>${escapeHtml(t(s.t))}</span></button>`).join("");
  sug.querySelectorAll(".sug-chip").forEach((chip, i) => {
    chip.onclick = () => {
      const input = $("input");
      input.value = t(sugs[i].p);   // 短标签背后填完整指令; 点击即覆盖输入框
      autoGrow(input);
      input.focus();
    };
  });
}

/* ---------- 工作区 chip + 下拉: 选了文件夹归项目, 不选归独立任务 ---------- */
const WS_CHEV = '<svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M6 9l6 6 6-6"/></svg>';

function renderWsChip() {
  const chip = $("ws-chip");
  if (!chip) return;
  /* 远端草稿: 工作目录必须在远端机器上, 禁止选本机目录。
   * 从远端项目组"+"进入时 draftDir 是远端路径 -> 只读展示目录名;
   * 从远端实例分组"+"进入时无目录 -> 隐藏目录 chip, 由远端校验/默认。 */
  if (state.draft && state.draftRemote) {
    chip.style.display = "";
    if (state.draftDir) {
      chip.classList.add("on", "remote-locked");
      chip.innerHTML = FOLDER_SVG + "<span class='ws-name'></span>";
      chip.querySelector(".ws-name").textContent = projectDisplayName(state.draftDir);
      chip.title = state.draftDir;
      chip.onclick = ev => ev.stopPropagation();
    } else {
      chip.classList.remove("on", "remote-locked");
      chip.style.display = "none";
      chip.onclick = null;
      chip.title = "";
    }
    return;
  }
  chip.style.display = "";
  chip.classList.remove("remote-locked");
  if (state.draftDir) {
    chip.classList.add("on");
    chip.innerHTML = FOLDER_SVG + "<span class='ws-name'></span>" +
      t("app.049") + WS_CHEV;
    chip.querySelector(".ws-name").textContent = projectDisplayName(state.draftDir);
    chip.title = state.draftDir;
    chip.querySelector(".ws-x").onclick = ev => {
      ev.stopPropagation();
      state.draftDir = null;
      renderWsChip();
      renderSugChips();   // 清除项目: 建议 chips 换回通用文案
    };
  } else {
    chip.classList.remove("on");
    chip.innerHTML = FOLDER_SVG + t("app.050") + WS_CHEV;
    chip.title = "";
  }
  chip.onclick = ev => { ev.stopPropagation(); openWsPop(chip); };
}

/* 远端草稿目标 chip: 显示将在哪个实例上建任务; 点击退回本地草稿 */
const REMOTE_DRAFT_SVG = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="4" width="20" height="13" rx="2"/><path d="M8 21h8M12 17v4"/></svg>';
function renderDraftRemoteChip() {
  const chip = $("draft-remote-chip");
  if (!chip) return;
  if (!state.draft || !state.draftRemote) { chip.remove(); return; }
  const meta = (state.remoteInstances || []).find(m => m.id === state.draftRemote);
  chip.innerHTML = REMOTE_DRAFT_SVG + "<span class='ws-name'></span>"
    + "<span class='ws-x'>×</span>";
  chip.querySelector(".ws-name").textContent = (meta && meta.name) || state.draftRemote;
  chip.title = (meta && meta.url) || state.draftRemote;
  chip.onclick = ev => {
    ev.stopPropagation();
    state.draftRemote = null;
    state.draftRemoteModel = null;
    renderDraftChrome();
    modelDd.setItems(modelItems(), state.globalDefaults.modelKey || undefined);
  };
}

function knownWorkspaces() {
  const set = new Set(state.customProjects);
  for (const s of state.sessions) if (s.workdir) set.add(s.workdir);
  return [...set];
}

function openWsPop(anchor) {
  if (state.draft && state.draftRemote) return;   // 远端草稿禁止选本机目录
  closeWsPop();
  const known = knownWorkspaces();
  const pop = document.createElement("div");
  pop.id = "ws-pop";
  pop.innerHTML = t("app.051") +
    "<div class='ws-item ws-act' data-act='browse'>" + FOLDER_SVG + t("app.052") +
    "<div class='ws-item ws-act' data-act='none'>" + FOLDER_SVG + t("app.053");
  document.body.appendChild(pop);
  const list = pop.querySelector(".ws-list");
  const renderList = q => {
    const items = known.filter(w => !q || w.toLowerCase().includes(q.toLowerCase()));
    list.innerHTML = items.length
      ? items.map(w =>
          `<div class="ws-item${w === state.draftDir ? " on" : ""}">` +
          FOLDER_SVG + "<span>" + escapeHtml(projectDisplayName(w)) + "</span>" +
          (w === state.draftDir ? "<span class='ws-check'>✓</span>" : "") + "</div>").join("")
      : t("app.054");
    const els = list.querySelectorAll(".ws-item");
    items.forEach((w, i) => {
      els[i].onclick = () => {
        state.draftDir = w;
        closeWsPop();
        renderWsChip();
        renderSugChips();   // 选了项目: 建议 chips 换项目向文案
      };
    });
  };
  renderList("");
  pop.querySelector(".ws-search").addEventListener("input", ev => renderList(ev.target.value));
  pop.querySelector("[data-act='browse']").onclick = async () => {
    closeWsPop();
    if (window.aulosPickFolder) {   // 桌面端: 原生文件夹对话框
      const dir = await pickNativeFolder();
      if (dir) { addProject(dir); state.draftDir = dir; renderWsChip(); renderSugChips(); }
      return;
    }
    openDirPop(anchor);             // 浏览器/预览: 页面内目录浏览兜底
  };
  pop.querySelector("[data-act='none']").onclick = () => {
    state.draftDir = null;
    closeWsPop();
    renderWsChip();
    renderSugChips();   // 清掉项目: 换回通用文案
  };
  // 定位: chip 下方优先, 放不下翻到上方; 两向都放不下时限高让列表内滚
  const r = anchor.getBoundingClientRect();
  pop.style.visibility = "hidden";
  requestAnimationFrame(() => {
    const W = pop.offsetWidth, H = pop.offsetHeight;
    const left = Math.max(10, Math.min(r.left, window.innerWidth - W - 10));
    const M = 10;                                   // 视口安全边距
    const below = r.bottom + 6;
    const fitsBelow = below + H <= window.innerHeight - M;
    const fitsAbove = r.top - 6 - H >= M;
    let top = below;
    if (!fitsBelow && fitsAbove) {
      top = r.top - 6 - H;                          // 上方空间更充裕: 翻转
    } else if (below + H > window.innerHeight - M) {
      // 两向都放不下: 就地限高, 搜索框和操作项固定, 列表内部滚动
      const avail = Math.max(160, window.innerHeight - below - M);
      pop.style.maxHeight = avail + "px";
      pop.style.display = "flex";
      pop.style.flexDirection = "column";
      const lst = pop.querySelector(".ws-list");
      lst.style.flex = "1";
      lst.style.minHeight = "0";
      lst.style.maxHeight = "none";
    }
    pop.style.left = left + "px";
    pop.style.top = Math.max(M, top) + "px";
    pop.style.visibility = "";
    pop.querySelector(".ws-search").focus();
  });
}
function closeWsPop() { const p = $("ws-pop"); if (p) p.remove(); }
document.addEventListener("click", ev => {
  const pop = $("ws-pop");
  if (!pop) return;
  const chip = $("ws-chip");
  if (!pop.contains(ev.target) && !(chip && chip.contains(ev.target))) closeWsPop();
});

function startDraft(draftDir = null) {
  saveCurrentInput();          // 离开原会话: 保存其未发送输入
  state.draft = true;
  state.draftRemote = null;    // 本地"新建"不落实例; 远端入口用 startRemoteDraft
  state.draftRemoteModel = null;
  state.sessionId = null;
  if (window.ctxSwitchSession) window.ctxSwitchSession(null);   // 草稿态: 无读数, 环形按钮隐藏
  state.draftDir = draftDir;   // 侧栏项目行 + 进入: 首条消息据此把会话归入该项目
  markActiveSession();
  refreshDocTitle();
  const col = colOf("__draft__");
  col.innerHTML = "";
  showCol("__draft__");
  showEmptyState();
  setBusyUi(false);
  renderQueueCards();   // 草稿态没有会话队列: 清掉上个会话残留的待发送卡片
  syncPlanPanelForActiveSession();   // 草稿态没有未决计划: 收起面板
  syncSaPanelForActiveSession();     // 草稿态: 收起子代理面板
  syncThinkingIndicator();     // 草稿态没有 run: 收掉从原会话带来的"思考中"转圈
                                 // （切走瞬间原会话正在 prefill 空窗, 否则没人再碰这个 DOM,
                                 //   后台轮次的空窗事件都带 sid 守卫, 不会点亮这里）
  state.draft = true;   // 指示器按草稿态走灰「未连接」
  renderConn();
  skillMenuDestroy();           // 切草稿收起斜杠菜单; 预选项目变了下次输入自动重拉
  skillCacheDir = null;
  // 草稿态下拉 = 新会话将用的全局默认值。必须显式重置: 否则残留上一个
  // 会话的显示值, 而首条消息实际按全局默认起跑 → 显示与实际不一致
  {
    const gd = state.globalDefaults;
    // 草稿预选优先（模式+计划对）; 都没有才回落全局默认
    modeDd.setValue(state.draftMode || state.draftPlan != null
      ? mkModeValue(state.draftMode || "prompt", !!state.draftPlan)
      : mkModeValue(gd.permissionMode, !!gd.permissionPlan));
    thinkDd.setValue(gd.thinkingLevel || "medium");
    modelDd.setItems(modelItems(), gd.modelKey || undefined);
  }
  restoreCurrentInput();       // 恢复草稿态自己的输入
  $("input").focus();
}

/* 远端"新建任务": 草稿态带上目标实例, 首条消息经 POST /api/sessions
 * {instance_id} 在远端建会话, 之后一切与远端会话同链路（WS 中继）。
 * 模型下拉此刻就切到远端清单, 预选远端 active——本地模型对远端无意义。 */
function startRemoteDraft(instanceId, workdir) {
  startDraft(workdir || null);
  const meta = (state.remoteInstances || []).find(m => m.id === instanceId);
  if (!meta) return;
  state.draftRemote = instanceId;
  renderDraftChrome();
  const cached = cachedRemoteProviderConfig(instanceId);
  if (cached) setDraftRemoteModelItems(cached.data);
  loadRemoteProviders(instanceId).then(cfg => {
    if (cfg && state.draft && state.draftRemote === instanceId) {
      setDraftRemoteModelItems(cfg);
    }
  });
}
function setDraftRemoteModelItems(cfg) {
  if (!cfg) return;
  const items = modelItems(cfg);
  const act = cfg.active && cfg.active.provider && cfg.active.model
    ? cfg.active.provider + "|" + cfg.active.model : null;
  const desired = act && items.some(i => i.value === act) ? act
    : ((items.find(i => i.value) || {}).value || null);
  if (state.draft && state.draftRemote) modelDd.setItems(items, desired);
}

/* 历史消息回放: role + blocks（text / tool_use / tool_result） */
function renderHistoryMessage(m) {
  if (m.role === "user") {
    const text = m.blocks.filter(b => b.type === "text").map(b => b.text).join("\n");
    // 旧版压缩持久化的续接指令: 模型专用文本, 渲染为一行提示卡而非气泡
    if (text && isCompactNotice(text)) { addCompactNotice(); return; }
    // [System note] 内部导向文案（收束提醒/预算耗尽/截断恢复等）:
    // 仅供模型读取, 对用户不可行动——直接不渲染
    if (text && isSystemNote(text)) return;
    // 附件块转成与 WS 同形状: image 拼缩略图网格, file 渲染文件 chip
    const atts = m.blocks
      .filter(b => b.type === "image" || b.type === "file")
      .map(b => b.type === "image"
        ? { kind: "image", media_type: b.media_type, data: b.data }
        : { kind: "file", name: b.name, text: b.text });
    if (text || atts.length) addUserBubble(text, atts, null, m.ts);
    return;
  }
  if (m.role === "assistant") {
    // text 与 tool_use 交替出现: text → 气泡, tool_use → 卡片（登记待配对）
    let buf = [];
    const flush = () => {
      // 透传落盘 ts: 探索组「Worked for」整轮墙钟终点(20261212)
      if (buf.length) { addAssistantBubble(buf.join(""), null, null, m.ts); buf = []; }
    };
    const run = pinnedRun || curRun();
    for (const b of m.blocks) {
      if (b.type === "text") {
        buf.push(renderMd(b.text));
      } else if (b.type === "tool_use") {
        flush();
        // present_plan 特判: 渲染为可点击计划卡（点开面板看全文）,
        // 而非只有截断描述的通用工具卡——像子代理会话一样可回看
        if (b.name === "present_plan") {
          const card = renderHistoryPlanCard(b, run);
          msgCol().appendChild(card);   // 回放期 pinned 到缓冲列, 按数组序就位;
          run.toolResultIndex[b.id] = card;   // 若写 colOf(真列) 会被换入逻辑
          continue;                         // 当作"实时节点"挪到整个历史之后
        }
        const card = addToolCard({ id: b.id, name: b.name, input: b.input });
        run.toolResultIndex[b.id] = card;   // 等 tool 角色的结果块配对
      }
    }
    flush();
    return;
  }
  if (m.role === "tool") {
    const run = pinnedRun || curRun();
    for (const b of m.blocks) {
      if (b.type !== "tool_result") continue;
      const card = run.toolResultIndex[b.id];
      if (card) {
        completeToolCard(card, { output: b.output, is_error: b.is_error,
                                 denied: false, result_meta: b.result_meta,
                                 duration_ms: b.result_meta?.duration_ms });
      } else {
        // 配不上对（旧数据/截断）: 独立卡片兜底
        addToolCard({ id: b.id, name: b.name, input: "(—)",
                      result: { output: b.output, is_error: b.is_error,
                                denied: false, result_meta: b.result_meta,
                                duration_ms: b.result_meta?.duration_ms } });
      }
    }
  }
}

/* ============================================================
 * WebSocket
 * ============================================================ */
function setConn(cls, text, title) {
  /* 底栏连接状态指示已移除(常亮绿点无用): 转为 console 记录,
   * 异常时用户仍可从 F12 看到; renderConn 各调用点无需感知 */
  console.debug("[conn]", cls, text, title || "");
}

/* 连接指示器合成显示: 「传输层(WS) × 模型层(LLM)」按语义矩阵取优先。
 * WS 层断开/错误/重连失败优先——传输不通时 LLM 状态无从谈起;
 * WS 正常时看 state.llmStatus: true 绿已连接 / false 红异常(悬停原因) /
 * null 灰未连接(未配置或探测中)。全部 6 处旧 setConn 调用点改由它收口。 */
function renderConn() {
  const run = curRun();
  if (state.draft || !run) { setConn("", t("app.055")); return; }
  const ws = run.ws;
  // 显式 wsState（WS 回调登记）优先于 readyState 推断——断线重连期间
  // readyState 可能已回到 0/1, 但回调声明的是 error/gaveup 事实。
  const wsState = run.wsState || (ws
    ? (ws.readyState === 1 ? "open" : ws.readyState === 0 ? "connecting" : "closed")
    : null);
  if (wsState === "error") { setConn("err", t("app.058")); return; }
  if (wsState === "gaveup") { setConn("err", t("app.059")); return; }
  if (wsState === "connecting") { setConn("wait", t("app.027")); return; }
  if (wsState === "closed") { setConn("", t("app.057")); return; }
  if (wsState !== "open") { setConn("", t("app.055")); return; }   // 无 WS: 未连接
  const s = state.llmStatus || {};
  if (s.ok === true) { setConn("on", t("app.026")); return; }
  if (s.ok === false) { setConn("err", t("app.160"), s.detail || ""); return; }
  setConn("", t("app.055"));
}

function connectWs(id) {
  if (!id) return;
  const run = runOf(id);
  // 已连接或连接中就不动——切换会话不再断开后台会话的 WS
  if (run.ws && (run.ws.readyState === 0 || run.ws.readyState === 1)) return;
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws/${id}`);
  run.ws = ws;

  ws.onopen = () => {
    if (id === state.sessionId) { run.wsState = "open"; renderConn(); }
    run.reconnectAttempts = 0;
    // 首连/重连标记: busy_sync 校正只信重连——首连的快照早于在途的乐观
    // 发送（草稿首发先置忙碌再建连）, 快照 false 不能否掉本地忙碌
    const reconnected = run.everConnected;
    run.reconnected = reconnected;
    run.everConnected = true;
    // 首条消息在 WS 建立期间入队，连接好了统一发出
    const pending = run.pendingSends;
    run.pendingSends = [];
    for (const p of pending) ws.send(JSON.stringify(p));
    // 断线重连后的重同步: 断连窗口内的工具/正文事件已丢,
    // 重拉历史替换整列, 丢配的卡片不会以"运行中"僵住。
    // 仅在重连时做——草稿首发是"先画乐观气泡再 connectWs",
    // 而 turn 落盘只在结束时, 首连就重拉会拿空历史把用户消息抹掉
    if (reconnected && run.loaded && !run.loading) loadSessionHistory(id);
  };
  ws.onclose = () => {
    if (id === state.sessionId) { run.wsState = "closed"; renderConn(); }
    if (run.ws === ws) run.ws = null;
    scheduleReconnect(id);
  };
  ws.onerror = () => { if (id === state.sessionId) { run.wsState = "error"; renderConn(); } };
  ws.onmessage = ev => {
    let msg;
    try { msg = JSON.parse(ev.data); } catch { return; }
    handleServerMessage(msg, id);
  };
}

function closeWs(id) {
  const run = id ? state.runs[id] : null;
  if (run) {
    if (run.reconnectTimer) { clearTimeout(run.reconnectTimer); run.reconnectTimer = null; }
    if (run.ws) {
      const ws = run.ws;
      run.ws = null;
      ws.onclose = null;   // 防止触发断连提示
      ws.close();
    }
  }
}

/* 断线自动重连（服务重启 / 网络闪断）: 指数退避至 10s, 最多 40 次。
 * 恢复后的历史对齐在 ws.onopen 里做——丢掉的事件以落盘历史为准。 */
function scheduleReconnect(id) {
  const run = runOf(id);
  if (run.reconnectTimer) return;
  if (++run.reconnectAttempts > 40) {
    if (id === state.sessionId) { run.wsState = "gaveup"; renderConn(); }
    return;
  }
  const delay = Math.min(2500 * run.reconnectAttempts, 10000);
  run.reconnectTimer = setTimeout(() => {
    run.reconnectTimer = null;
    if (run.ws) return;   // 已被 selectSession / 手动重连抢先
    connectWs(id);
  }, delay);
}

/* ============================================================
 * 设置（输入卡片内的下拉）
 * ============================================================ */
function prettyModel(name) {
  // glm-5.3-flash → GLM 5.3 Flash（首段全大写，其余词首字母大写）
  if (!name) return t("app.060");
  return name.split("-").map((w, i) => {
    if (/^\d/.test(w)) return w;
    return i === 0 ? w.toUpperCase() : w.charAt(0).toUpperCase() + w.slice(1);
  }).join(" ");
}

/* 自定义下拉组件: 触发按钮 + 定位弹层（输入卡片贴底, 默认向上弹出）。
   程序侧 setValue 只改显示不触发 onChange; 用户点选才回调。 */
function makeDropdown(trigger, opts) {
  let items = opts.items;
  let value = opts.value;
  let pop = null, onDocClick = null, onKey = null;

  function syncLabel() {
    // labelFor 钩子（modeDd 的组合态文案）: value 是复合编码
    // "基础档|计划态", 不对应任何单一菜单项, 文案由调用方组合渲染
    if (opts.labelFor) {
      trigger.querySelector(".dd-label").textContent = opts.labelFor(value);
      return;
    }
    // items 可为函数（modeDd 的动态菜单）: label 由调用方的渲染器给出
    const view = typeof items === "function" ? items(value) : items;
    const it = view.find(i => i.value === value);
    // 未命中时显示键的 model 段而非原始 provider|model（值被改名/删除后
    // 的过渡态）: 前半段是内部供应商 id, 整段铺出来用户看到的就是"乱码"
    const text = it ? it.label
      : (typeof value === "string" && value.includes("|")
        ? value.slice(value.indexOf("|") + 1)
        : String(value ?? ""));
    trigger.querySelector(".dd-label").textContent = text;
  }
  function close() {
    if (!pop) return;
    pop.remove(); pop = null;
    trigger.classList.remove("open");
    document.removeEventListener("click", onDocClick, true);
    document.removeEventListener("keydown", onKey, true);
  }
  function choose(v) {
    const changed = v !== value;
    value = v; syncLabel(); close();
    if (changed && opts.onChange) opts.onChange(v);
  }
  function renderPop() {
    // 返回本次弹层的菜单项视图: modeDd 传入动态函数——计划开关行显示
    // 当前会话/草稿态的 plan 状态（勾号 + 文案）, 基础模式行打基础勾
    return typeof items === "function" ? items(value) : items;
  }
  function open() {
    if (pop) { close(); return; }
    const view = renderPop();
    pop = document.createElement("div");
    pop.className = "dd-pop" + (view.some(i => i.desc) ? " rich" : "");
    for (const it of view) {
      if (it.sep) {
        const s = document.createElement("div");
        s.className = "dd-sep";
        pop.appendChild(s);
        continue;
      }
      if (it.head) {
        const h = document.createElement("div");
        h.className = "dd-opt dd-head plain";
        h.textContent = it.head;
        pop.appendChild(h);
        continue;
      }
      const o = document.createElement("button");
      o.type = "button";
      o.className = "dd-opt" + (it.desc ? " rich" : "") + (it.on ? " on" : "");
      o.innerHTML = '<span class="dd-check">' + CHECK_SVG + '</span>'
        + (it.icon ? '<span class="dd-ico">' + it.icon + '</span>' : '')
        + '<span class="dd-col"><span class="dd-txt"></span>'
        + (it.desc ? '<span class="dd-desc"></span>' : '')
        + '</span>';
      o.querySelector(".dd-txt").textContent = it.label;
      if (it.desc) o.querySelector(".dd-desc").textContent = it.desc;
      o.onclick = () => choose(it.value);
      pop.appendChild(o);
    }
    document.body.appendChild(pop);
    const r = trigger.getBoundingClientRect();
    const pw = pop.offsetWidth, ph = pop.offsetHeight;
    const left = Math.max(8, Math.min(r.left, window.innerWidth - pw - 8));
    let top = r.top - ph - 8;   // 输入卡片贴底: 默认向上弹
    if (top < 8) top = Math.min(r.bottom + 8, window.innerHeight - ph - 8);
    pop.style.left = left + "px";
    pop.style.top = top + "px";
    trigger.classList.add("open");
    onDocClick = ev => {
      if (!pop.contains(ev.target) && !trigger.contains(ev.target)) close();
    };
    onKey = ev => { if (ev.key === "Escape") close(); };
    document.addEventListener("click", onDocClick, true);
    document.addEventListener("keydown", onKey, true);
  }
  trigger.addEventListener("click", ev => { ev.stopPropagation(); open(); });
  syncLabel();
  return {
    setValue(v) { value = v; syncLabel(); },
    syncLabel,
    getValue: () => value,
    setItems(newItems, newValue) {
      items = newItems;
      if (newValue !== undefined) value = newValue;
      syncLabel();
    },
    close,
  };
}

/* 权限模式: 富菜单（图标 + 名称 + 描述, 当前项打勾） */
const ICON_MODE_EYE = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M2.5 12S6 5.5 12 5.5 21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12z"/><circle cx="12" cy="12" r="3"/></svg>';
const ICON_MODE_HAND = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M8 12.5V5.5a1.5 1.5 0 013 0V11m0-5.5v-1a1.5 1.5 0 013 0V11m0-4.5a1.5 1.5 0 013 0V12m-9 .5l-2.4-2.2c-.9-.8-2.2-.4-2.5.8-.1.5 0 1 .3 1.4L10 19c1 1.3 2.3 2 4.2 2 3.2 0 4.8-2 4.8-5v-3.5"/></svg>';
const ICON_MODE_PENCIL = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4 20l4.5-1L20 7.5 16.5 4 5 15.5 4 20z"/></svg>';
const ICON_MODE_SHIELD = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l7 2.8v5.4c0 4.4-2.9 7.8-7 9.8-4.1-2-7-5.4-7-9.8V5.8L12 3z"/></svg>';
// 基础权限模式: 三档。"计划"不是档位而是叠加开关（顶部分隔的开关行）,
// 生效时表现为只读 + 计划工作流, 批准后回落基础档。
// i18n: label 工厂函数(makeDropdown 原生支持 items 为函数)——顶层 t() 会
// 在语言注入前求值固化 zh, en 用户顶栏将停留中文(终审 Important#1)。
const MODE_ITEMS = () => [
  { value: "prompt", label: t("app.061"), icon: ICON_MODE_HAND,
    desc: t("app.062") },
  { value: "workspace-write", label: t("app.063"), icon: ICON_MODE_PENCIL,
    desc: t("app.064") },
  { value: "danger-full-access", label: t("app.065"), icon: ICON_MODE_SHIELD,
    desc: t("app.066") },
  // allow 不提供: 后端拒绝从设置/会话进入（连将来需要问的工具也一并放行,
  // 只允许 CLI REPL /mode allow 临时开启）
];
function baseModeLabel(base) {   // 现取, 不固化
  const labels = { "prompt": t("app.067"), "workspace-write": t("app.068"),
                   "danger-full-access": t("app.069") };
  return labels[base] || base;
}
// 触发按钮文案: 计划开 → 「计划 · <基础档>」; 关 → 纯基础档名
function modeLabel(base, plan) {
  return plan ? t("app.070") + baseModeLabel(base) : baseModeLabel(base);
}
// 动态菜单视图: items 为函数时, open() 每次展开重新取——计划行的
// 勾号/文案反映当下 plan 状态, 基础模式行打基础勾（两态独立）。
// 每行 value 都用复合编码保住当前计划态: 点基础档行只换基础档,
// 不会把计划开关悄悄带成 false。
function modeMenuItems(value) {
  const [base, plan] = splitModeValue(value);
  return [
    { value: mkModeValue(base, !plan), label: plan ? t("app.071") : t("app.072"),
      icon: ICON_MODE_PLAN, on: plan,
      desc: t("app.073") },
    { sep: true },
    ...MODE_ITEMS().map(it => ({
      ...it, value: mkModeValue(it.value, plan), on: it.value === base,
    })),
  ];
}
// 下拉框的 value 编码: "prompt|1" = 基础档 prompt + 计划开。
// 单字符串模式名是旧形态（无计划态）, splitModeValue 兼容。
function mkModeValue(base, plan) { return base + (plan ? "|1" : "|0"); }
function splitModeValue(v) {
  if (typeof v === "string" && v.includes("|")) {
    const [b, p] = v.split("|");
    return [b, p === "1"];
  }
  return [v, false];
}
const modeDd = makeDropdown($("sel-mode"), {
  items: modeMenuItems, value: "prompt|0",
  // 触发按钮文案: value 是复合编码（"prompt|1"）, 不对应单一菜单项,
  // 走组合渲染——「计划 · 每次询问」/「每次询问」。没有这个钩子,
  // syncLabel 会落到 provider|model 的兜底分支, 把计划态显示成 "0"
  labelFor: v => modeLabel(...splitModeValue(v)),
  onChange: v => {
    // 会话级: 切的是当前会话的模式（全局默认值在设置页改, 是新会话初值）。
    // 菜单两行互不相扰: 点计划行 = 翻转 plan、基础档不变; 点基础档行 =
    // 换基础档、plan 不变（服务端同语义: mode/plan 字段缺省 = 不变）
    const [base, plan] = splitModeValue(v);
    const run = curRun();
    if (run) {
      const [curBase, curPlan] = splitModeValue(run.permissionMode || "prompt|0");
      const patch = {};
      if (base !== curBase) patch.mode = base;
      if (plan !== curPlan) patch.plan = plan;
      run.permissionMode = v;
      if (Object.keys(patch).length) {
        sendWs({ type: "set_permission_mode", ...patch });
      }
    } else {
      // 草稿态: 暂存, 建会话后先于首条消息下发（sendCurrent）
      state.draftMode = base;
      state.draftPlan = plan;
    }
  },
});
const THINK_ITEMS = () => [   // 工厂函数: 语言注入后现取(同 MODE_ITEMS)
  { value: "low", label: t("app.074") },
  { value: "medium", label: t("app.075") },
  { value: "high", label: t("app.076") },
  { value: "max", label: t("app.077") },
];
function onModeChanged(msg, sid) {
  const run = runOf(sid);
  // 服务端回包: 基础模式 + plan 开关双状态, 编码进下拉框 value
  run.permissionMode = mkModeValue(msg.permission_mode, !!msg.plan_active);
  run.planActive = !!msg.plan_active;
  // 列表缓存同步: 否则下次 renderSessionList/loadSessions 会用旧值,
  // 切会话时下拉框停留在别的会话的模式上（看起来像串了）
  const s = state.sessions.find(x => x.id === sid);
  if (s) {
    s.permission_mode = msg.permission_mode;
    s.plan_active = !!msg.plan_active;
  }
  if (sid === state.sessionId) {
    modeDd.setValue(run.permissionMode);
    if (typeof renderDraftChrome === "function") renderDraftChrome();   // 草稿条随 plan 态刷新
  }
}
const thinkDd = makeDropdown($("sel-thinking"), {
  items: THINK_ITEMS, value: "medium",
  onChange: v => {
    // 会话级: 有会话切本会话; 草稿态（无会话）切全局默认（新会话初值）
    const run = curRun();
    if (run) {
      run.thinkingLevel = v;
      sendWs({ type: "set_thinking_level", level: v });
    } else {
      saveSettings({ thinking_level: v });
    }
  },
});
function onThinkingChanged(msg, sid) {
  const run = runOf(sid);
  run.thinkingLevel = msg.thinking_level;
  const s = state.sessions.find(x => x.id === sid);
  if (s) s.thinking_level = msg.thinking_level;
  if (sid === state.sessionId) thinkDd.setValue(msg.thinking_level);
}
/* 模型下拉: 选项来自所有启用供应商的模型（loadProviders 后填充） */
const modelDd = makeDropdown($("sel-model"), {
  items: [], value: "",
  onChange: v => {
    const [provider_id, model_id] = v.split("|");
    // 会话级: 有会话切本会话; 草稿态（无会话）切全局 active（新会话初值）
    const run = curRun();
    if (run) {
      run.modelKey = v;
      sendWs({ type: "set_model", provider_id, model_id });
    } else if (state.draft && state.draftRemote) {
      state.draftRemoteModel = v;   // 远端草稿: WS 首条消息前下发, 绝不写本地全局默认
    } else {
      saveSettings({ provider_id, model_id });
    }
  },
});
function onModelChanged(msg, sid) {
  const run = runOf(sid);
  const key = msg.provider_id + "|" + msg.model_id;
  run.modelKey = key;
  const s = state.sessions.find(x => x.id === sid);
  if (s) { s.model_provider = msg.provider_id; s.model_id = msg.model_id; }
  if (sid === state.sessionId) modelDd.setValue(key);
}

async function loadSettings() {
  try {
    const [r, pr] = await Promise.all([fetch("/api/settings"), fetch("/api/providers")]);
    const s = await r.json();
    setI18nLang(s.language);                    // i18n: 后端语言（缺省/非法 → 保持 zh）
    try { localStorage.setItem("xc-lang", s.language || "zh"); } catch (e) {}   // 卫星页(pet/stats)与首帧 <html lang> 的镜像源
    if (window.__resyncSettingsDropdowns) window.__resyncSettingsDropdowns();   // 设置下拉 label 现取 t() 刷新(构造时固化了 zh 快照)
    if (window.__langDd) window.__langDd.setValue(s.language || "zh");
    if (window.__bootAnimChk) window.__bootAnimChk.checked = s.bootAnim !== false;   // 旧服务端无此字段: 缺省开
    if (window.__musicDlDir) window.__musicDlDir.value = s.music_download_dir || "";   // 摸鱼电台下载文件夹回显
    window.__musicDownloadDir = s.music_download_dir || "";   // music.js 下载流程读
    applyI18n();   // 二期 data-i18n 落地后开始真正改写 DOM; 现在是空扫描
    state.providerCfg = await pr.json();
    loadUtilityProvider();   // side-call 小模型设置（下拉项依赖供应商列表）
    loadWorkerProvider();    // 子代理模型设置（下拉项同样依赖供应商列表）
    syncModelDropdown(s.provider_id, s.model_id);
    // 权限回显只属于"无会话"态（全局默认的展示窗口）: 草稿预选优先,
    // 无预选显示全局默认（与 startDraft 草稿条回显同口径）。会话运行中
    // 不碰——会话级显示归 selectSession/onModeChanged, 在这里刷全局默认
    // 会把显示串回「每次询问」（2026-10-21: 切模型等触发本函数的场景）
    if (!state.sessionId) {
      modeDd.setValue(state.draftMode || state.draftPlan != null
        ? mkModeValue(state.draftMode || "prompt", !!state.draftPlan)
        : mkModeValue(s.permission_mode || "prompt", !!s.permission_plan));
    }
    thinkDd.setValue(s.thinking_level);
    // 全局默认值快照: 供切会话/草稿态回显兜底（见 state.globalDefaults 注释）
    state.globalDefaults = {
      permissionMode: s.permission_mode || "prompt",
      permissionPlan: !!s.permission_plan,
      thinkingLevel: s.thinking_level || null,
      modelKey: s.provider_id && s.model_id ? s.provider_id + "|" + s.model_id : null,
    };
    if (s.max_iterations != null) {
      state.serverMaxIter = s.max_iterations;
      $("set-max-iter").value = String(s.max_iterations);
    }
    if (s.max_concurrent_turns != null) {
      state.serverMaxConcurrent = s.max_concurrent_turns;
      $("set-max-concurrent").value = String(s.max_concurrent_turns);
    }
    state.serverBrowserHeaded = s.browser_headless === false;
    state.serverBrowserSlowMo = s.browser_slow_mo ?? null;
    syncBrowserVisibilityControls();
    if (s.workspace) $("ws-tag-text").textContent = s.workspace;
    state.serverWorkspace = s.workspace || null;
    state.configured = s.configured !== false;   // 旧服务端无此字段时视为已配置
    state.defaultModel = s.model || null;
    refreshWorkdirTag();
    if (s.icon_ver) { iconVer = s.icon_ver; applyIconEverywhere(iconUrl()); }
    if (s.bg_ver) { bgVer = s.bg_ver; syncBgLayers(); }
    else { bgVer = 0; syncBgLayers(); }   // 服务端无壁纸: 重置(预取可能已设过残留版本号)
    if (s.bg_video_ver != null) { bgvVer = s.bg_video_ver; syncVideoLayer(); }
    else syncVideoLayer();   // 同上: 清掉本地标记残留的效果
    // 标题栏版本徽标: 桌面壳优先（打包后的后端不带 pyproject.toml, 服务端读不到）,
    // 服务端值兜底（浏览器/源码运行）。都拿不到就藏着, 不留空壳。
    const ver = $("tb-version");
    let v = null;
    if (window.aulosAppVersion) {
      try { v = await window.aulosAppVersion(); } catch (_) { /* 壳异常 → 兜底 */ }
    }
    if (!v) v = s.app_version || null;
    if (ver && v) { ver.textContent = "v" + v; ver.hidden = false; }
  } catch (e) { console.error("加载设置失败", e); }
}

/* 语言热切换: 不整页 reload —— reload 断开 WS, 后端 WebSocketDisconnect
 * 一律 request_stop(等于用户点停止): 运行中轮次被掐、排队清空。
 * 步骤 = loadSettings 语言相关五步 + 动态 UI 重渲染。 */
window.applyLanguageHot = function (v) {
  setI18nLang(v);
  try { localStorage.setItem("xc-lang", v); } catch (e) {}   // 卫星页镜像
  if (window.mirrorAppearance) window.mirrorAppearance();   // 语言镜像到壳(loading 页跨源读取)
  const de = document.documentElement;                        // 对齐首帧内联脚本
  de.lang = v === "en" ? "en" : "zh-CN";
  de.dataset.lang = v === "en" ? "en" : "zh";
  if (window.__resyncSettingsDropdowns) window.__resyncSettingsDropdowns();
  if (window.__langDd) window.__langDd.setValue(v);
  applyI18n();                       // 静态 data-i18n(177 处)一次刷完
  // 动态 UI: 各渲染入口现取 t(), 重复调用安全
  try { renderDraftChrome(); renderSugChips(); renderWsChip(); } catch (e) {}
  try { if (typeof renderQueueCards === "function") renderQueueCards(); } catch (e) {}
  try { renderSessionList(); } catch (e) {}
  try {
    syncBrowserVisibilityControls(); renderUtilityStatus(); renderWorkerStatus();
    if (state.browserStatus) renderBrowserStatus(state.browserStatus);
  } catch (e) {}
  try { if (typeof renderProviderSettings === "function") renderProviderSettings(); } catch (e) {}
  try { if (typeof renderMcpSettings === "function") renderMcpSettings(); } catch (e) {}
  try { if (typeof window.__mmRebuild === "function") window.__mmRebuild(); } catch (e) {}
  // 消息区: 空闲时重拉历史让工具卡等标签换语言; 忙碌时不打扰流式 DOM
  // (20261212) 忙碌跳过的会话标脏 _langDirty: 轮次收口/切入该会话时补刷,
  // 否则忙碌会话的历史永远停在旧语言(用户实测: 切语言后「工作了」不翻)
  const run = state.runs && state.runs[state.sessionId];
  if (state.sessionId && (!run || !run.busy)) {
    loadSessionHistory(state.sessionId).catch(() => {});
  } else if (run && run.busy) {
    run._langDirty = true;
  }
};

/* ---------- 应用图标: 设置 → 外观 可上传替换, 服务端落盘 ~/.aulos/appearance/icon.png ---------- */
let iconVer = 0;   // 图标文件版本（mtime）: 用 ?v= 穿透浏览器缓存
const iconUrl = () => "/api/icon" + (iconVer ? `?v=${iconVer}` : "");
function applyIconEverywhere(src) {
  document.querySelectorAll("img.mark, img.avatar").forEach(el => { el.src = src; });
  const fav = document.querySelector('link[rel="icon"]');
  if (fav) fav.href = src;
  const prev = $("icon-preview");
  if (prev) prev.src = src;
}

/* ---------- 模型供应商配置: 渲染 / 编辑 / 保存 ---------- */
function modelItems(cfg) {
  const source = cfg || state.providerCfg;
  const items = [];
  for (const p of (source?.providers || [])) {
    if (p.enabled === false) continue;
    const ms = p.models || [];
    if (!ms.length) continue;
    // 按供应商分组: 组头（品牌名）+ 组内模型, 多供应商时不再平铺成一锅粥
    if (items.length) items.push({ sep: true });
    items.push({ head: p.name || t("app.078") });
    for (const m of ms) {
      items.push({
        value: p.id + "|" + m.id,
        label: m.name || prettyModel(m.id),   // 只显示模型名, 不带供应商前缀
      });
    }
  }
  return items;
}
const REMOTE_PROVIDERS_TTL = 30000;
function remoteProviderCacheKey(iid) {
  const meta = (state.remoteInstances || []).find(m => m.id === iid);
  return iid + "|" + ((meta && meta.url) || "");
}
function cachedRemoteProviderConfig(iid) {
  if (!iid || !state.remoteProviders) return null;
  const hit = state.remoteProviders.get(remoteProviderCacheKey(iid));
  return hit && hit.data ? hit : null;
}
async function loadRemoteProviders(iid, { force = false } = {}) {
  if (!iid) return null;
  if (!state.remoteProviders) state.remoteProviders = new Map();
  const key = remoteProviderCacheKey(iid);
  let entry = state.remoteProviders.get(key);
  if (entry && entry.data && !force
      && Date.now() - entry.at < REMOTE_PROVIDERS_TTL) return entry.data;
  if (entry && entry.inflight) return entry.inflight;
  entry = entry || { at: 0, data: null, inflight: null };
  state.remoteProviders.set(key, entry);
  const req = (async () => {
    try {
      const r = await fetch(
        `/api/remote-instances/${encodeURIComponent(iid)}/providers`);
      if (!r.ok) throw new Error("HTTP " + r.status);
      const data = await r.json();
      if (!data || !Array.isArray(data.providers)) {
        throw new Error("bad providers payload");
      }
      entry.data = data;
      entry.at = Date.now();
      return data;
    } catch (e) {
      console.debug("加载远端模型配置失败", iid, e);
      return entry.data || null;
    } finally {
      entry.inflight = null;
    }
  })();
  entry.inflight = req;
  return req;
}
function applyRemoteProvidersToDropdown(s, cfg) {
  if (!cfg) return;
  const items = modelItems(cfg);
  const s2 = state.sessions.find(x => x.id === s.id) || s;
  const run = state.sessionId === s2.id ? runOf(s2.id) : null;
  const candidates = [
    run && run.modelKey,
    s2.model_provider && s2.model_id
      ? s2.model_provider + "|" + s2.model_id : null,
    cfg.active && cfg.active.provider && cfg.active.model
      ? cfg.active.provider + "|" + cfg.active.model : null,
    ...items.filter(it => it.value).map(it => it.value),
  ].filter(Boolean);
  const desired = candidates.find(k => items.some(it => it.value === k));
  if (state.sessionId === s2.id) {
    modelDd.setItems(items, desired || "");
  }
}
function applyModelDropdownForSession(s) {
  const run = s && state.sessionId === s.id ? runOf(s.id) : null;
  if (s && s.remote && s.instance_id) {
    const hit = cachedRemoteProviderConfig(s.instance_id);
    if (hit) {
      applyRemoteProvidersToDropdown(s, hit.data);
      loadRemoteProviders(s.instance_id).then(data => {
        if (data && state.sessionId === s.id) {
          applyRemoteProvidersToDropdown(s, data);
        }
      });
    } else {
      // 首次选中远端会话: 不展示本地模型(避免误选), 仅保留当前值占位,
      // 拉到远端清单后立即渲染远端模型
      const mKey = (run && run.modelKey)
        || (s.model_provider && s.model_id
            ? s.model_provider + "|" + s.model_id : null)
        || state.globalDefaults.modelKey;
      modelDd.setItems([], mKey || undefined);
      loadRemoteProviders(s.instance_id).then(data => {
        if (data && state.sessionId === s.id) {
          applyRemoteProvidersToDropdown(s, data);
        }
      });
    }
    return;
  }
  const mKey = (run && run.modelKey)
    || (s && s.model_provider && s.model_id
        ? s.model_provider + "|" + s.model_id : null)
    || state.globalDefaults.modelKey;
  modelDd.setItems(modelItems(), mKey || undefined);
}
function syncModelDropdown(pid, mid) {
  if (state.draft && state.draftRemote) {
    const iid = state.draftRemote;
    const cached = cachedRemoteProviderConfig(iid);
    if (cached) setDraftRemoteModelItems(cached.data);
    loadRemoteProviders(iid).then(cfg => {
      if (cfg && state.draft && state.draftRemote === iid) {
        setDraftRemoteModelItems(cfg);
      }
    });
    return;
  }
  if (state.sessionId && !state.draft) {
    const s = state.sessions.find(x => x.id === state.sessionId);
    if (s && s.remote && s.instance_id) {
      applyModelDropdownForSession(s);
      return;
    }
  }
  modelDd.setItems(modelItems(), pid && mid ? pid + "|" + mid : undefined);
}
async function loadProviders() {
  try {
    state.providerCfg = await fetch("/api/providers").then(r => r.json());
  } catch (e) { console.error("加载供应商配置失败", e); }
}
/* 左栏当前选中的供应商（仅前端内存, 切换只是换右侧表单, 不丢未保存修改） */
let provSelectedId = null;
function provById(id) {
  return (state.providerCfg?.providers || []).find(p => p.id === id);
}
/* 供应商选择: 模型表格上方的下拉框（原左栏列表已移除） */
const provDd = makeDropdown($("sel-provider"), {
  items: [],
  value: "",
  onChange: v => {
    if (provSelectedId === v) return;
    provSelectedId = v;
    renderProvDetail();
  },
});
/* 下拉选项: 名称 + 启用状态圆点（绿=启用, 灰=停用） */
function provOptions() {
  return (state.providerCfg?.providers || []).map(p => ({
    value: p.id,
    label: p.name || t("app.079"),
    icon: `<i class="dot${p.enabled !== false ? " on" : ""}"></i>`,
  }));
}
/* 右侧详情: 无选中时给空态提示 */
function renderProvDetail() {
  const wrap = $("prov-detail");
  if (!wrap) return;
  wrap.innerHTML = "";
  const p = provById(provSelectedId);
  if (!p) {
    const empty = document.createElement("div");
    empty.className = "prov-empty";
    empty.textContent = t("app.080");
    wrap.appendChild(empty);
    return;
  }
  wrap.appendChild(buildProviderCard(p));
}
function renderProviderSettings() {
  if (!$("prov-detail")) return;
  const ps = state.providerCfg?.providers || [];
  // 选中项校验: 空或已被删除时回退到第一个供应商
  if (!ps.some(p => p.id === provSelectedId)) provSelectedId = ps[0]?.id ?? null;
  provDd.setItems(provOptions(), provSelectedId);
  renderProvDetail();
}
/* 名称/启用状态就地同步到下拉（不重绘详情卡, 避免打断输入焦点） */
function syncProvOption() {
  provDd.setItems(provOptions(), provSelectedId);
}
function buildProviderCard(p) {
  const card = document.createElement("div");
  card.className = "prov-card";

  /* 头部: 行内名称 / 启用开关 / 删除 */
  const head = document.createElement("div");
  head.className = "prov-head";
  const name = document.createElement("input");
  name.className = "prov-name";
  name.value = p.name || "";
  name.placeholder = t("app.082");
  name.addEventListener("input", () => { p.name = name.value; syncProvOption(); scheduleProvSave(); });
  const en = document.createElement("label");
  en.className = "prov-switch";
  const enBox = document.createElement("input");
  enBox.type = "checkbox";
  enBox.checked = p.enabled !== false;
  enBox.addEventListener("change", () => { p.enabled = enBox.checked; syncProvOption(); scheduleProvSave(); });
  const track = document.createElement("i");
  track.className = "track";
  en.append(enBox, track, document.createTextNode(t("app.083")));
  const del = document.createElement("button");
  del.type = "button";
  del.className = "prov-del";
  del.innerHTML = TRASH_SMALL_SVG;
  del.dataset.tip = t("app.084");
  del.onclick = async () => {
    if (!await confirmDialog(t("app.085", { p0: p.name }),
        { title: t("app.086"), okText: t("app.087"), danger: true })) return;
    state.providerCfg.providers = state.providerCfg.providers.filter(x => x !== p);
    if (state.providerCfg.active && state.providerCfg.active.provider === p.id) {
      state.providerCfg.active = {};
    }
    if (provSelectedId === p.id) provSelectedId = null;   // 回退逻辑在 renderProviderSettings 里
    renderProviderSettings();
    scheduleProvSave();   // 删除也自动保存
  };
  head.append(name, en, del);
  card.appendChild(head);

  /* 连接配置: Base URL / API KEY / 接口协议 三列 */
  const grid = document.createElement("div");
  grid.className = "prov-grid";
  const urlField = document.createElement("div");
  urlField.className = "prov-field";
  urlField.innerHTML = "<label>BASE URL</label>";
  const url = document.createElement("input");
  url.className = "set-input mono";
  url.value = p.base_url || "";
  // 占位示例按协议切换: 两个端点形状不同, 配错是 403/404 的常见根源
  const URL_HINTS = {
    anthropic: "https://open.bigmodel.cn/api/anthropic",
    openai: "https://open.bigmodel.cn/api/coding/paas/v4",
  };
  url.placeholder = URL_HINTS[p.protocol || "anthropic"] || "https://...";
  url.addEventListener("input", () => { p.base_url = url.value; scheduleProvSave(); });
  urlField.appendChild(url);
  const protoField = document.createElement("div");
  protoField.className = "prov-field";
  protoField.innerHTML = t("app.088");
  /* 协议下拉: 用应用统一的自定义 dd（原生 select 的系统弹层与整体风格不符） */
  const proto = document.createElement("button");
  proto.type = "button";
  proto.className = "dd set-dd mem-cat-dd prov-field-dd";
  proto.title = t("app.089");
  proto.innerHTML = '<span class="dd-label"></span>' + `<span class="dd-chev"><svg width="9" height="6" viewBox="0 0 9 6" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"><path d="M1 1l3.5 3.5L8 1"/></svg></span>`;
  makeDropdown(proto, {
    items: () => [
      { value: "anthropic", label: t("app.090") },
      { value: "openai", label: t("app.091") },
    ],
    value: p.protocol || "anthropic",
    onChange: v => {
      p.protocol = v;
      url.placeholder = URL_HINTS[v] || "https://...";
      scheduleProvSave();
    },
  });
  protoField.appendChild(proto);
  const keyField = document.createElement("div");
  keyField.className = "prov-field";
  keyField.innerHTML = "<label>API KEY</label>";
  const keyRow = document.createElement("div");
  keyRow.className = "key-row";
  const key = document.createElement("input");
  key.type = "password";
  key.className = "set-input mono";
  key.value = p.api_key || "";
  key.addEventListener("input", () => { p.api_key = key.value; scheduleProvSave(); });
  const eye = document.createElement("button");
  eye.type = "button";
  eye.className = "key-eye";
  eye.textContent = "👁";
  eye.onclick = () => { key.type = key.type === "password" ? "text" : "password"; };
  keyRow.append(key, eye);
  keyField.appendChild(keyRow);
  grid.append(urlField, protoField, keyField);
  card.appendChild(grid);

  /* 模型列表: 列头 + 行 */
  const mField = document.createElement("div");
  mField.className = "prov-models";
  mField.innerHTML =
    t("app.092") +
    t("app.093");
  const rows = document.createElement("div");
  rows.className = "model-rows";
  const buildModelRow = m => {
    const row = document.createElement("div");
    row.className = "model-row";
    const nm = document.createElement("input");
    nm.className = "set-input m-name";
    nm.value = m.name || "";
    nm.placeholder = t("app.094");
    nm.addEventListener("input", () => { m.name = nm.value; scheduleProvSave(); });
    const id = document.createElement("input");
    id.className = "set-input m-id mono";
    id.value = m.id || "";
    id.placeholder = t("app.095");
    id.addEventListener("input", () => { m.id = id.value; scheduleProvSave(); });
    const tg = document.createElement("input");
    tg.className = "set-input m-tags";
    tg.value = (m.tags || []).join(",");
    tg.placeholder = t("app.096");
    tg.addEventListener("input", () => {
      m.tags = tg.value.split(/[,，]/).map(x => x.trim()).filter(Boolean);
      scheduleProvSave();
    });
    const delB = document.createElement("button");
    delB.type = "button";
    delB.className = "m-del";
    delB.textContent = "✕";
    delB.dataset.tip = t("app.097");
    delB.onclick = () => {
      p.models = p.models.filter(x => x !== m);
      row.remove();
      scheduleProvSave();
    };
    row.append(nm, id, tg, delB);
    return row;
  };
  for (const m of (p.models || [])) rows.appendChild(buildModelRow(m));
  mField.appendChild(rows);
  const addM = document.createElement("button");
  addM.type = "button";
  addM.className = "m-add";
  addM.textContent = t("app.098");
  addM.onclick = () => {
    const m = { id: "", name: "", tags: [] };
    p.models.push(m);
    rows.appendChild(buildModelRow(m));
    scheduleProvSave();   // 新行落盘; 模型 id 允许为空, 服务端只校验列表存在
  };
  mField.appendChild(addM);
  card.appendChild(mField);
  return card;
}

$("btn-add-provider").onclick = () => {
  const id = "prov-" + Date.now().toString(36);
  const p = {
    id, name: t("app.099"), base_url: "", api_key: "", enabled: true,
    protocol: "anthropic",
    models: [{ id: "", name: "", tags: [] }],
  };
  state.providerCfg.providers.push(p);
  provSelectedId = id;   // 新增即选中
  renderProviderSettings();
  const name = $("prov-detail").querySelector(".prov-name");
  if (name) { name.focus(); name.select(); }
  scheduleProvSave();   // 新增即自动保存; 缺 Base URL 时红字提示, 填好自动补存
};

/* ---------- 设置 → 外观: 背景图片（壁纸） ----------
 * 与应用图标同模式: POST /api/bg 落盘 ~/.aulos/appearance/bg-user.png, localStorage 只存
 * 启用标记（xc-bg=1）。应用方式: <html data-bg="1"> 让遮罩/半透明令牌生效
 * （预绘制脚本抢在首帧前设置, 避免闪烁）; 壁纸本体由 syncBgLayers 预加载
 * 成功后再写到 body 内联背景上, 避免解码期间半成品闪烁。 */
const bgUrl = () => "/api/bg" + (bgVer ? `?v=${bgVer}` : "");
function bgPref() { return localStorage.getItem(BG_KEY) === "1"; }

/* 壁纸状态变化 → 同步自动 fluent 云母(实现居 settings-page.js 的 window.__syncMica;
 * 模块求值序 app.js 在 settings-page 之前, 冷启动此处尚未暴露 —— 该场景由
 * settings-page 的 init syncMica 兜底, 这里只管运行时的壁纸开关路径) */
function syncAutoMica() {
  if (typeof window.__syncMica === "function") window.__syncMica();
}

/* ---------- 动态壁纸（视频）: 与静态壁纸同构的双轨层 ---------- */
const bgvUrl = () => "/api/bg-video" + (bgvVer ? `?v=${bgvVer}` : "");
function bgvPref() { return localStorage.getItem(BGV_KEY) === "1"; }
let _bgvSeq = 0;   // 会话序号: 丢弃慢于新一轮同步的旧 video 事件

/* 亮度滑块可用性: 任一壁纸(静态图或视频)存在即有意义。
 * 被 syncBgLayers / syncVideoLayer 双向调用——任一层开关后都要重算 */
function syncBgBrightAvail() {
  const bi = $("bg-bright");
  if (bi) bi.disabled = !((bgPref() && bgVer > 0) || (bgvPref() && bgvVer > 0));
}

function syncVideoLayer() {
  const vid = $("bg-video");
  if (!vid) return;
  const seq = ++_bgvSeq;
  const on = bgvPref() && bgvVer > 0;
  syncBgBrightAvail();
  if (!on) {
    vid.pause();
    vid.removeAttribute("src");   // removeAttribute 而非置空串: 避免触发 error 事件
    vid.load();
    delete document.documentElement.dataset.bgv;
    // 摘 data-bg 要慎重: 静态壁纸可能还在, 交给 syncBgLayers 重算归属
    if (!(bgPref() && bgVer > 0)) delete document.documentElement.dataset.bg;
    syncAutoMica();
    return;
  }
  // canplay 后才亮标记: 元数据/首帧未就绪时不闪黑块
  vid.oncanplay = () => {
    if (seq !== _bgvSeq || !bgvPref()) return;
    document.documentElement.dataset.bgv = "1";
    // 同时点亮 data-bg: 亮度滑块(--bg-dim/--bg-surf)与 UI 半透明化体系
    // 只被 :root[data-bg="1"] 消费, 纯视频壁纸不挂它则滑块完全无效
    document.documentElement.dataset.bg = "1";
    vid.play().catch(() => {});   // muted 已满足自动播放策略; 失败静默
  };
  vid.onerror = () => {
    if (seq !== _bgvSeq) return;
    delete document.documentElement.dataset.bgv;   // 回落: 视频坏则露静态壁纸
    if (!(bgvPref() && bgvVer > 0) && !(bgPref() && bgVer > 0)) delete document.documentElement.dataset.bg;
    syncAutoMica();
  };
  const url = bgvUrl();
  // 预取(prefetchBg)已挂同一 URL 时跳过重设: 重新 load() 会打断
  // 缓冲/播放, 造成一帧黑闪(2026-11-03 同版本冷启动场景)。URL 不同
  // (版本更新)才换源。oncanplay 仍会被下面的 handler 覆盖(幂等)。
  if (vid.getAttribute("src") === url) return;
  vid.src = url;
  vid.load();
}

/* 启动预取: 不等 /api/settings —— 用上次持久化的版本号(xc-bg-ver /
 * xc-bgv-ver, 上传时写入)提前并行拉取壁纸/视频, 下载与 settings RTT +
 * 列表加载并行, 首帧后背景尽早出现, 消除「切动态背景」的明显等待
 * (2026-11-03 现场)。settings 返回后 loadSettings 里的校准流程照常
 * (syncBgLayers/syncVideoLayer) —— 版本号变了就换新 URL 重载, 没变则
 * 缓冲复用, 无缝; 预取期间挂的 oncanplay 会被 syncVideoLayer 的新
 * handler(_bgvSeq 门控)替换, 无串扰。 */
const _bgPreloads = [];   // 持引用防 GC 中止请求(Image 无引用会被回收)
function prefetchBg() {
  try {
    const bv = localStorage.getItem("xc-bg-ver");
    if (bgPref() && bv && bgVer === 0 && bgvVer === 0) {
      bgVer = Number(bv) || 0;
      document.documentElement.dataset.bg = "1";
      const img = new Image();
      _bgPreloads.push(img);
      img.onload = () => {   // 下载完立即上背景, 不等 settings 校准
        if (!bgPref()) return;
        document.body.style.backgroundImage = `url("${bgUrl()}")`;
        document.body.style.backgroundSize = "cover";
        document.body.style.backgroundPosition = "center";
      };
      img.src = bgUrl();
    }
    const vv = localStorage.getItem("xc-bgv-ver");
    if (bgvPref() && vv && bgvVer === 0) {
      bgvVer = Number(vv) || 0;
      // 半透明体系立即就绪: data-bg 不再等 canplay 才挂, 否则 UI 会
      // 先以实底显示、视频就绪瞬间翻成半透明 —— 即用户能看到的
      // 「切背景」硬切换(2026-11-03 现场)。此处先挂, canplay 只补
      // data-bgv(视频层浮现, 已有 fadein 动画), 视觉连续。
      // 纯视频壁纸(无静态图)同样要挂 data-bg: UI 半透明化体系只认 data-bg
      document.documentElement.dataset.bg = "1";
      const vid = $("bg-video");
      if (vid) {
        vid.oncanplay = () => {
          document.documentElement.dataset.bgv = "1";
          if (!document.documentElement.dataset.bg) document.documentElement.dataset.bg = "1";
          vid.play().catch(() => {});
        };
        vid.src = bgvUrl();
        vid.load();
      }
    }
  } catch (e) { /* 本地无持久化版本(首次/被清)或不满足: 静默走原等待路径 */ }
}

function syncBgLayers() {
  const on = bgPref() && bgVer > 0;
  syncBgBrightAvail();   // 视频壁纸也算数(只传视频时滑块同样可用)
  if (on) document.documentElement.dataset.bg = "1";
  else delete document.documentElement.dataset.bg;
  if (!on) {
    document.body.style.backgroundImage = "";
    syncAutoMica();
    return;
  }
  const img = new Image();
  img.onload = () => {
    if (!bgPref()) return;               // 加载期间被清除了
    document.body.style.backgroundImage = `url("${bgUrl()}")`;
    document.body.style.backgroundSize = "cover";
    document.body.style.backgroundPosition = "center";
  };
  img.src = bgUrl();
  syncAutoMica();
}
/* 启动装载: 本地标记开启才发请求拿壁纸（版本号稍后由 /api/settings 校准,
 * 校准值若不同, loadSettings 里会再跑一遍本函数换新地址）。
 * 注意此处不再直接 syncBgLayers()/syncVideoLayer(): 首帧预绘脚本已按
 * localStorage 挂好 data-bg, 模块求值期再 sync 会因为 bgVer=0 先把它
 * 删掉——制造一次"半透明→实底"翻转, 叠加 canplay 后"实底→半透明"
 * 就是用户看到的切背景硬切换(2026-11-03 现场根因)。预取(prefetchBg)
 * 已负责视频 src 与 data-bg; settings 校准由 loadSettings 触发。
 * 唯一例外: 纯视频壁纸(无静态图)首帧没有 data-bg, 但 canplay 分支
 * 里已补挂, 不依赖此处。 */
/* 自动取色: localStorage 只有 hex 无图（持久化的原始图不落前端）,
 * 开关开启且缺 hex 时拉一次壁纸现算。setTimeout 延到脚本求值完成后:
 * ACCENT_AUTO_* 常量声明在文件后部, 此处直接引用会踩 TDZ */
setTimeout(() => {
  // accentAutoOn/refreshAutoAccent 随设置弹窗域外迁 settings-page.js
  // (同批 defer 在本文件之后) —— setTimeout(0) 可能抢在其求值前触发,
  // 守卫跳过本轮: loadSettings 校准壁纸版本后会再跑一遍本函数
  if (typeof accentAutoOn !== "function") return;
  if (accentAutoOn() && bgPref() && bgVer > 0 && !localStorage.getItem(ACCENT_AUTO_HEX_KEY)) {
    const img = new Image();
    img.onload = () => {
      const cv = document.createElement("canvas");
      cv.width = img.naturalWidth; cv.height = img.naturalHeight;
      cv.getContext("2d").drawImage(img, 0, 0);
      try { refreshAutoAccent(cv.toDataURL("image/png")); } catch (e) { /* 同源外图片: 静默 */ }
    };
    img.src = bgUrl();
  }
}, 0);

$("btn-bg-upload").onclick = () => $("bg-file").click();
$("bg-file").addEventListener("change", () => {
  const file = $("bg-file").files[0];
  $("bg-file").value = "";   // 清空: 允许重复选择同一文件
  if (!file) return;
  if (file.size > 20 * 1024 * 1024) { toast(t("app.100")); return; }
  const rd = new FileReader();
  rd.onload = async () => {
    const data = String(rd.result || "");
    if (!/^data:image\/(png|jpeg|webp);base64,/.test(data)) {
      toast(t("app.101"));
      return;
    }
    try {
      const r = await fetch("/api/bg", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ data }),
      });
      if (!r.ok) throw new Error((await r.json()).detail || "HTTP " + r.status);
      bgVer = (await r.json()).ver;
      localStorage.setItem(BG_KEY, "1");   // 上传即启用
      try { localStorage.setItem("xc-bg-ver", String(bgVer)); } catch (e) {}   // 启动预取用
      syncBgLayers();
      if (accentAutoOn()) refreshAutoAccent(data);   // 壁纸自动取色
      toast(t("app.102"));
    } catch (e) { toast(t("app.103") + e.message); }
  };
  rd.readAsDataURL(file);
});
$("btn-bg-clear").onclick = async () => {
  try {
    const r = await fetch("/api/bg", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ data: null }),
    });
    if (!r.ok) throw new Error((await r.json()).detail || "HTTP " + r.status);
    bgVer = 0;
    localStorage.removeItem(BG_KEY);
    syncBgLayers();
    refreshAutoAccent(null);   // 壁纸已清: 自动取色失效, 回落手动强调色
    toast(t("app.104"));
  } catch (e) { toast(t("app.105") + e.message); }
};

$("btn-bgv-upload").onclick = () => $("bgv-file").click();
$("bgv-file").addEventListener("change", () => {
  const file = $("bgv-file").files[0];
  $("bgv-file").value = "";   // 清空: 允许重复选择同一文件
  if (!file) return;
  if (file.size > 80 * 1024 * 1024) { toast(t("app.161")); return; }
  const rd = new FileReader();
  rd.onload = async () => {
    const data = String(rd.result || "");
    if (!/^data:video\/(mp4|webm);base64,/.test(data)) {
      toast(t("app.162"));
      return;
    }
    try {
      const r = await fetch("/api/bg-video", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ data }),
      });
      if (!r.ok) throw new Error((await r.json()).detail || "HTTP " + r.status);
      bgvVer = (await r.json()).ver;
      localStorage.setItem(BGV_KEY, "1");   // 上传即启用
      try { localStorage.setItem("xc-bgv-ver", String(bgvVer)); } catch (e) {}   // 启动预取用
      syncVideoLayer();
      toast(t("app.163"));
    } catch (e) { toast(t("app.164") + e.message); }
  };
  rd.readAsDataURL(file);
});
$("btn-bgv-clear").onclick = async () => {
  try {
    const r = await fetch("/api/bg-video", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ data: null }),
    });
    if (!r.ok) throw new Error((await r.json()).detail || "HTTP " + r.status);
    bgvVer = 0;
    localStorage.removeItem(BGV_KEY);
    syncVideoLayer();
    toast(t("app.165"));
  } catch (e) { toast(t("app.166") + e.message); }
};

/* ---------- 设置 → 外观: 自定义开机动画视频（/api/boot-anim, 50MB） ---------- */
$("btn-ba-upload").onclick = () => $("ba-file").click();
$("ba-file").addEventListener("change", () => {
  const file = $("ba-file").files[0];
  $("ba-file").value = "";   // 清空: 允许重复选择同一文件
  if (!file) return;
  if (file.size > 50 * 1024 * 1024) { toast(t("app.167")); return; }
  const rd = new FileReader();
  rd.onload = async () => {
    const data = String(rd.result || "");
    if (!/^data:video\/(mp4|webm);base64,/.test(data)) { toast(t("app.162")); return; }
    try {
      const r = await fetch("/api/boot-anim", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ data }),
      });
      if (!r.ok) throw new Error((await r.json()).detail || "HTTP " + r.status);
      toast(t("app.169"));
    } catch (e) { toast(t("app.170") + e.message); }
  };
  rd.readAsDataURL(file);
});
$("btn-ba-clear").onclick = async () => {
  try {
    const r = await fetch("/api/boot-anim", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ data: null }),
    });
    if (!r.ok) throw new Error((await r.json()).detail || "HTTP " + r.status);
    toast(t("app.171"));
  } catch (e) { toast(t("app.172") + e.message); }
};

/* ---------- 设置 → 外观: 应用图标上传 / 恢复默认 ---------- */
$("btn-icon-upload").onclick = () => $("icon-file").click();
$("icon-file").addEventListener("change", () => {
  const file = $("icon-file").files[0];
  $("icon-file").value = "";   // 清空: 允许重复选择同一文件
  if (!file) return;
  if (file.size > 384 * 1024) { toast(t("app.106")); return; }
  const rd = new FileReader();
  rd.onload = async () => {
    const data = String(rd.result || "");
    if (!/^data:image\/(png|jpeg|webp);base64,/.test(data)) {
      toast(t("app.107"));
      return;
    }
    try {
      const r = await fetch("/api/icon", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ data }),
      });
      if (!r.ok) throw new Error((await r.json()).detail || "HTTP " + r.status);
      iconVer = (await r.json()).ver;
      applyIconEverywhere(data);   // dataURL 即时生效, 无缓存问题
      toast(t("app.108"));
    } catch (e) { toast(t("app.109") + e.message); }
  };
  rd.readAsDataURL(file);
});
$("btn-icon-reset").onclick = async () => {
  try {
    const r = await fetch("/api/icon", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ data: null }),
    });
    if (!r.ok) throw new Error((await r.json()).detail || "HTTP " + r.status);
    iconVer = (await r.json()).ver;
    applyIconEverywhere(iconUrl());
    toast(t("app.110"));
  } catch (e) { toast(t("app.111") + e.message); }
};

/* ---------- 设置 → 行为: 每轮最大迭代次数（新会话的默认值） ---------- */
function maxIterValid(v) { return Number.isInteger(v) && v >= 1 && v <= 10000; }
function currentMaxIter() {
  const v = parseInt($("set-max-iter").value, 10);
  return maxIterValid(v) ? v : null;
}
{
  const inp = $("set-max-iter");
  const submit = async () => {
    const cur = state.serverMaxIter;
    if (inp.value.trim() === "") {   // 清空 = 放弃编辑, 回显当前值
      if (cur != null) inp.value = String(cur);
      inp.classList.remove("invalid");
      return;
    }
    const v = parseInt(inp.value, 10);
    if (!maxIterValid(v)) { inp.classList.add("invalid"); return; }
    inp.classList.remove("invalid");
    await saveSettings({ max_iterations: v });
    toast(t("app.112"));
  };
  inp.addEventListener("blur", submit);
  inp.addEventListener("keydown", ev => {
    ev.stopPropagation();   // 别让 Enter/Esc 冒泡成全局快捷键
    if (ev.key === "Enter") ev.target.blur();
  });
}

/* ---------- 设置 → 行为: 全局并发上限（保存即热生效） ---------- */
function maxConcurrentValid(v) {
  return Number.isInteger(v) && v >= 1 && v <= 64;
}
{
  const inp = $("set-max-concurrent");
  const submit = async () => {
    const cur = state.serverMaxConcurrent;
    if (inp.value.trim() === "") {   // 清空 = 放弃编辑, 回显当前值
      if (cur != null) inp.value = String(cur);
      inp.classList.remove("invalid");
      return;
    }
    const v = parseInt(inp.value, 10);
    if (!maxConcurrentValid(v)) { inp.classList.add("invalid"); return; }
    inp.classList.remove("invalid");
    await saveSettings({ max_concurrent_turns: v });
    toast(t("app.159"));
  };
  inp.addEventListener("blur", submit);
  inp.addEventListener("keydown", ev => {
    ev.stopPropagation();   // 别让 Enter/Esc 冒泡成全局快捷键
    if (ev.key === "Enter") ev.target.blur();
  });
}

/* ---------- 设置 → 行为: 浏览器可见性与动作延迟 ---------- */
function browserSlowMoValid(v) {
  return Number.isInteger(v) && v >= 0 && v <= 10000;
}
function syncBrowserVisibilityControls() {
  // 服务端值未知时给安全默认（undefined → 关）, 避免开关显示假状态
  $("set-browser-headed").checked = state.serverBrowserHeaded === true;
  $("set-browser-slowmo").value =
      state.serverBrowserSlowMo != null ? String(state.serverBrowserSlowMo) : "";
}
{
  const chk = $("set-browser-headed");
  chk.addEventListener("change", async () => {
    const s = await saveSettings({ browser_headless: !chk.checked });
    if (s) toast(chk.checked ? t("app.113") : t("app.114"));
  });
  const inp = $("set-browser-slowmo");
  const submit = async () => {
    const cur = state.serverBrowserSlowMo;
    if (inp.value.trim() === "") {   // 清空 = 回显当前值
      if (cur != null) inp.value = String(cur);
      inp.classList.remove("invalid");
      return;
    }
    const v = parseInt(inp.value, 10);
    if (!browserSlowMoValid(v)) { inp.classList.add("invalid"); return; }
    inp.classList.remove("invalid");
    await saveSettings({ browser_slow_mo: v });
    toast(t("app.115"));
  };
  inp.addEventListener("blur", submit);
  inp.addEventListener("keydown", ev => {
    ev.stopPropagation();   // 别让 Enter/Esc 冒泡成全局快捷键
    if (ev.key === "Enter") ev.target.blur();
  });
}

/* ---------- 设置 → 行为: 浏览器工具运行时（状态 + 一键安装） ----------
 * 默认包不带 playwright（driver 约 90MB）。状态里区分: 运行时是否可用 /
 * 自带 Chromium 是否下载 / 本机是否装了 Chrome、Edge。安装走后台线程,
 * 这里轮询 /api/browser/status 更新进度。 */
let _browserStatusPoll = null;

function browserChannelName(ch) {
  if (ch === "msedge") return "Edge";
  if (ch === "chrome") return "Chrome";
  if (ch === "chromium") return "Chromium";
  return ch || "";
}

function browserInstallKind(st) {
  if (!st || !st.available) return "playwright";
  if (!st.chromium_installed && !(st.local_channels || []).length) return "chromium";
  return null;
}

function renderBrowserStatus(st) {
  const text = $("browser-status-text");
  const btn = $("btn-browser-install");
  const label = $("browser-install-label");
  const un = $("btn-browser-uninstall");
  const unLabel = $("browser-uninstall-label");
  if (!text || !btn || !label) return;
  if (!st) {   // 请求失败: 保持初始文案, 不误报"未安装"、也不放开按钮
    btn.disabled = true;
    if (un) un.hidden = true;
    return;
  }
  state.browserStatus = st;
  const job = st.job || {};
  const busy = !!job.kind;
  const uninstalling = job.kind === "uninstall";
  const kind = browserInstallKind(st);
  const canUninstall = !!st.runtime_installed;

  if (un) {
    // 安装中不显示卸载; 卸载中就由它承载"卸载中…"
    un.hidden = !canUninstall || (busy && !uninstalling);
    un.disabled = busy;
    if (unLabel) unLabel.textContent = uninstalling ? t("index.t226") : t("index.t224");
  }

  if (busy) {
    btn.hidden = uninstalling;
    btn.disabled = true;
    label.textContent = t("index.t218");
    const pct = job.percent != null ? " " + job.percent + "%" : "";
    text.textContent = (uninstalling ? t("index.t226")
      : job.phase === "downloading" && job.detail
        ? t("index.t223", { p0: job.detail }) : t("index.t218")) + pct;
    return;
  }
  btn.hidden = false;
  btn.disabled = false;
  if (!kind) {
    // 就绪: 收起安装按钮, 只显示实际使用的来源
    btn.hidden = true;
    const local = st.chromium_installed ? null : (st.local_channels || [])[0];
    text.textContent = local
      ? t("index.t219", { p0: browserChannelName(local) })
      : t("index.t220");
    return;
  }
  label.textContent = kind === "chromium" ? t("index.t217") : t("index.t216");
  const base = kind === "chromium" ? t("index.t222") : t("index.t221");
  text.textContent = (job.phase === "error" && job.error)
    ? base + " (" + job.error + ")" : base;
}

async function fetchBrowserStatus() {
  try {
    const r = await fetch("/api/browser/status");
    if (!r.ok) return null;
    return await r.json();
  } catch (e) {
    return null;
  }
}

async function loadBrowserStatus() {
  const st = await fetchBrowserStatus();
  renderBrowserStatus(st);
  // 刷新/重开设置页时若任务还在跑, 接着轮询（否则进度会停在快照上）
  if (st && st.job && st.job.kind) pollBrowserStatus(st.job.kind);
}

function pollBrowserStatus(kind) {
  if (kind) state.browserJobKind = kind;
  if (_browserStatusPoll) return;
  const step = async () => {
    _browserStatusPoll = null;
    const st = await fetchBrowserStatus();
    if (!st) return;
    renderBrowserStatus(st);
    if (st.job && st.job.kind) {
      state.browserJobKind = st.job.kind;
      _browserStatusPoll = setTimeout(step, 700);
      return;
    }
    const done = state.browserJobKind;
    if (st.job && st.job.phase === "error") {
      toast(t(done === "uninstall" ? "app.178" : "app.174") + (st.job.error || ""));
    } else if (done === "uninstall") {
      toast(t("app.177"));
    } else {
      toast(t(done === "chromium" ? "app.176" : "app.173"));
    }
  };
  _browserStatusPoll = setTimeout(step, 400);
}

{
  const btn = $("btn-browser-install");
  if (btn) {
    btn.addEventListener("click", async () => {
      const kind = browserInstallKind(state.browserStatus) || "playwright";
      state.browserJobKind = kind;
      btn.disabled = true;
      try {
        const url = kind === "chromium"
          ? "/api/browser/install-chromium" : "/api/browser/install";
        const r = await fetch(url, { method: "POST" });
        if (!r.ok) {
          const err = await r.json().catch(() => ({}));
          toast(t("app.174") + (err.detail || r.status));
          btn.disabled = false;
          return;
        }
        const body = await r.json().catch(() => ({}));
        if (body.status) renderBrowserStatus(body.status);
        pollBrowserStatus(kind);
      } catch (e) {
        toast(t("app.174") + e.message);
        btn.disabled = false;
      }
    });
  }

  const un = $("btn-browser-uninstall");
  if (un) {
    un.addEventListener("click", async () => {
      const ok = await confirmDialog(t("index.t225"), {
        okText: t("index.t224"), danger: true,
      });
      if (!ok) return;
      state.browserJobKind = "uninstall";
      un.disabled = true;
      try {
        const r = await fetch("/api/browser/uninstall", { method: "POST" });
        if (!r.ok) {
          const err = await r.json().catch(() => ({}));
          toast(t("app.178") + (err.detail || r.status));
          un.disabled = false;
          return;
        }
        const body = await r.json().catch(() => ({}));
        if (body.status) renderBrowserStatus(body.status);
        pollBrowserStatus("uninstall");
      } catch (e) {
        toast(t("app.178") + e.message);
        un.disabled = false;
      }
    });
  }
}
/* ---------- 设置 → 行为: 全文搜索（jieba 分词 + 索引状态） ----------
 * 后端 /api/search/*: 分词器懒安装与索引重建都跑在后台线程, 这里轮询
 * /api/search/status 更新两行状态（分词器一行、索引一行）。终止态判定
 * 显式列 done/error/idle——error 时 kind 仍驻留, 只看 kind 会死轮询。 */
let _searchStatusPoll = null;
let _searchBgPoll = null;
const _SEARCH_JOB_IDLE = ["done", "error", "idle"];

function renderSearchStatus(st) {
  const jText = $("jieba-status-text");
  const jBtn = $("btn-jieba-install");
  const jLabel = $("jieba-install-label");
  const jUn = $("btn-jieba-uninstall");
  const jUnLabel = $("jieba-uninstall-label");
  const sText = $("search-status-text");
  const rBtn = $("btn-search-reindex");
  const rLabel = $("search-reindex-label");
  if (!jText || !jBtn || !jLabel || !sText || !rBtn) return;
  if (!st) {   // 请求失败: 保持初始文案, 不误报也不放开按钮
    jBtn.disabled = true;
    if (jUn) jUn.hidden = true;
    rBtn.disabled = true;
    return;
  }
  const job = st.install_job || {};
  const jBusy = !!job.kind && !_SEARCH_JOB_IDLE.includes(job.phase);
  const uninstalling = job.kind === "uninstall";
  const bg = st.background || {};
  const building = bg.phase === "building";
  // 分词器一行
  if (jUn) {
    jUn.hidden = st.tokenizer !== "jieba" || (jBusy && !uninstalling);
    jUn.disabled = jBusy;
    if (jUnLabel) jUnLabel.textContent = uninstalling ? t("index.t226") : t("index.t224");
  }
  if (jBusy) {
    jBtn.hidden = uninstalling;
    jBtn.disabled = true;
    jLabel.textContent = t("index.t218");
    const pct = job.percent != null ? " " + job.percent + "%" : "";
    jText.textContent = (uninstalling ? t("index.t226") : t("index.t218")) + pct;
  } else if (st.tokenizer === "jieba") {
    jBtn.hidden = true;
    jText.textContent = t("index.t234");
  } else {
    jBtn.hidden = false;
    jBtn.disabled = false;
    jLabel.textContent = t("index.t230");
    jText.textContent = (job.phase === "error" && job.error)
      ? t("index.t233") + " (" + job.error + ")" : t("index.t233");
  }
  // 索引一行
  rBtn.disabled = building || jBusy;
  rLabel.textContent = building ? t("index.t236") : t("index.t232");
  sText.textContent = building
    ? t("index.t236") + " " + (bg.built || 0) + "/" + (bg.total || st.sessions_total || 0)
    : t("index.t235", { p0: st.sessions_indexed != null ? st.sessions_indexed : 0,
                        p1: st.sessions_total != null ? st.sessions_total : 0 });
}

async function fetchSearchStatus() {
  try {
    const r = await fetch("/api/search/status");
    if (!r.ok) return null;
    return await r.json();
  } catch (e) {
    return null;
  }
}

async function loadSearchStatus() {
  const st = await fetchSearchStatus();
  renderSearchStatus(st);
  // 刷新/重开设置页时任务还在跑就接着轮询（否则进度停在快照上）
  const job = (st && st.install_job) || {};
  if (job.kind && !_SEARCH_JOB_IDLE.includes(job.phase)) pollSearchJob(job.kind);
  else if ((st && st.background || {}).phase === "building") pollSearchBg();
}

function pollSearchJob(kind) {
  if (_searchStatusPoll) return;
  const step = async () => {
    _searchStatusPoll = null;
    const st = await fetchSearchStatus();
    if (!st) return;
    renderSearchStatus(st);
    const job = st.install_job || {};
    if (job.kind && !_SEARCH_JOB_IDLE.includes(job.phase)) {
      _searchStatusPoll = setTimeout(step, 700);
      return;
    }
    if (job.phase === "error") {
      toast(t("app.174") + (job.error || ""));
    } else {
      toast(t(kind === "uninstall" ? "app.183" : "app.182"));
      // 分词器变化后端不主动重建（等下次搜索才触发）——这里主动踢一轮,
      // 否则装完 jieba 索引停在"已清空"状态, 要等用户搜一次才回来
      fetch("/api/search/reindex", { method: "POST" }).catch(() => {});
    }
    pollSearchBg();   // 卸载/安装后的按需重建: 接着盯索引状态
  };
  _searchStatusPoll = setTimeout(step, 400);
}

function pollSearchBg() {
  if (_searchBgPoll) return;
  const step = async () => {
    _searchBgPoll = null;
    const st = await fetchSearchStatus();
    if (!st) return;
    renderSearchStatus(st);
    const bg = st.background || {};
    if (bg.phase === "building") {
      _searchBgPoll = setTimeout(step, 700);
      return;
    }
    if (bg.phase === "error") toast(t("app.174") + (bg.error || ""));
  };
  _searchBgPoll = setTimeout(step, 500);
}

{
  const jBtn = $("btn-jieba-install");
  if (jBtn) {
    jBtn.addEventListener("click", async () => {
      jBtn.disabled = true;
      try {
        const r = await fetch("/api/search/tokenizer/install", { method: "POST" });
        if (!r.ok) {
          const err = await r.json().catch(() => ({}));
          toast(t("app.174") + (err.detail || r.status));
          jBtn.disabled = false;
          return;
        }
        const body = await r.json().catch(() => ({}));
        if (body.status) {
          renderSearchStatus({ tokenizer: body.status.tokenizer,
                               install_job: body.status, background: {} });
        }
        pollSearchJob("install");
      } catch (e) {
        toast(t("app.174") + e.message);
        jBtn.disabled = false;
      }
    });
  }

  const jUn = $("btn-jieba-uninstall");
  if (jUn) {
    jUn.addEventListener("click", async () => {
      const ok = await confirmDialog(t("index.t237"), {
        okText: t("index.t224"), danger: true,
      });
      if (!ok) return;
      jUn.disabled = true;
      try {
        const r = await fetch("/api/search/tokenizer/uninstall", { method: "POST" });
        if (!r.ok) {
          const err = await r.json().catch(() => ({}));
          toast(t("app.178") + (err.detail || r.status));
          jUn.disabled = false;
          return;
        }
        pollSearchJob("uninstall");
      } catch (e) {
        toast(t("app.178") + e.message);
        jUn.disabled = false;
      }
    });
  }

  const rBtn = $("btn-search-reindex");
  if (rBtn) {
    rBtn.addEventListener("click", async () => {
      rBtn.disabled = true;
      try {
        const r = await fetch("/api/search/reindex", { method: "POST" });
        if (!r.ok) {
          const err = await r.json().catch(() => ({}));
          toast(t("app.174") + (err.detail || r.status));
          rBtn.disabled = false;
          return;
        }
        toast(t("app.184"));
        const body = await r.json().catch(() => ({}));
        if (body.status) renderSearchStatus(body.status);
        pollSearchBg();
      } catch (e) {
        toast(t("app.174") + e.message);
        rBtn.disabled = false;
      }
    });
  }
}
/* ---------- 设置 → 模型: 辅助模型（utilityProvider） ----------
 * 压缩摘要/会话记忆摘要/自动命名等"整理型"调用专用。独立端点读写原始
 * 设置（不含供应商 key），保存后服务端即时重建 utility client。
 * 供应商下拉复用 makeDropdown（与记忆分类/权限模式同款弹层）。 */
const utProviderDd = makeDropdown($("ut-provider"), {
  items: [{ value: "", label: t("app.116") }],
  value: "",
  onChange(v) {
    // 选"不使用"时 model 无意义（服务端保存时整键丢弃）: 清空 + 锁定,
    // 避免界面上残留"看着配了实际不生效"的模型名
    const m = $("ut-model");
    if (!v) m.value = "";
    m.disabled = !v;
    m.placeholder = v ? t("app.117") : t("app.118");
    scheduleUtilitySave();
  },
});
async function loadUtilityProvider() {
  try {
    state.utilityCfg = await fetch("/api/utility-provider").then(r => r.json());
    syncUtilityControls();
  } catch (e) { console.error("加载辅助模型配置失败", e); }
}
function syncUtilityControls() {
  const items = [{ value: "", label: t("app.119") }];
  for (const p of (state.providerCfg?.providers || [])) {
    items.push({ value: p.id, label: p.name || p.id });
  }
  utProviderDd.setItems(items, state.utilityCfg?.provider || "");
  $("ut-model").value = state.utilityCfg?.model || "";
  $("ut-model").disabled = !state.utilityCfg?.provider;
  $("ut-model").placeholder = state.utilityCfg?.provider ? t("app.120") : t("app.121");
  renderUtilityStatus();
}
function renderUtilityStatus() {
  const s = state.utilityCfg;
  const el = $("ut-status");
  if (!s || !el) return;
  el.classList.remove("err");
  /* 说明性文案（"当前使用…/未选择…"）不再展示; 仅配置异常时提示 */
  if (s.provider && !s.valid) {
    el.textContent = t("app.124"); el.classList.add("err"); el.style.display = "";
  } else {
    el.textContent = ""; el.style.display = "none";
  }
}
let utSaveTimer = null;
function scheduleUtilitySave() {
  clearTimeout(utSaveTimer);
  utSaveTimer = setTimeout(saveUtilityProvider, 800);   // 与供应商表单同一防抖口径
}
async function saveUtilityProvider() {
  clearTimeout(utSaveTimer);
  utSaveTimer = null;
  try {
    state.utilityCfg = await fetch("/api/utility-provider", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        provider: utProviderDd.getValue(),
        model: $("ut-model").value.trim(),
      }),
    }).then(async r => {
      if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || `HTTP ${r.status}`);
      return r.json();
    });
    renderUtilityStatus();
  } catch (e) {
    const el = $("ut-status");
    if (el) { el.textContent = t("app.125") + e.message; el.classList.add("err"); el.style.display = ""; }
  }
}
{
  const model = $("ut-model");
  model.addEventListener("input", scheduleUtilitySave);
  model.addEventListener("keydown", ev => {
    ev.stopPropagation();   // 别让 Enter/Esc 冒泡成全局快捷键
    if (ev.key === "Enter") saveUtilityProvider();
  });
}

/* ---------- 设置 → 模型: 子代理模型（workerProvider） ----------
 * 派出去的 subagent 专用（执行层分层: 主对话强模型, worker 便宜模型）。
 * 保存无需重建任何 client——worker 每次派生时现读设置, 保存即对下一次
 * 派发生效。UI 结构与辅助模型（utilityProvider）同款。 */
const wkProviderDd = makeDropdown($("wk-provider"), {
  items: [{ value: "", label: t("app.126") }],
  value: "",
  onChange(v) {
    // 同辅助模型: "不使用"时清空 + 锁定输入框
    const m = $("wk-model");
    if (!v) m.value = "";
    m.disabled = !v;
    m.placeholder = v ? t("app.127") : t("app.128");
    scheduleWorkerSave();
  },
});
async function loadWorkerProvider() {
  try {
    state.workerCfg = await fetch("/api/worker-provider").then(r => r.json());
    syncWorkerControls();
  } catch (e) { console.error("加载子代理模型配置失败", e); }
}
function syncWorkerControls() {
  const items = [{ value: "", label: t("app.129") }];
  for (const p of (state.providerCfg?.providers || [])) {
    items.push({ value: p.id, label: p.name || p.id });
  }
  wkProviderDd.setItems(items, state.workerCfg?.provider || "");
  $("wk-model").value = state.workerCfg?.model || "";
  $("wk-model").disabled = !state.workerCfg?.provider;
  $("wk-model").placeholder = state.workerCfg?.provider ? t("app.130") : t("app.131");
  renderWorkerStatus();
}
function renderWorkerStatus() {
  const s = state.workerCfg;
  const el = $("wk-status");
  if (!s || !el) return;
  el.classList.remove("err");
  /* 同辅助模型: 只保留异常提示 */
  if (s.provider && !s.valid) {
    el.textContent = t("app.134"); el.classList.add("err"); el.style.display = "";
  } else {
    el.textContent = ""; el.style.display = "none";
  }
}
let wkSaveTimer = null;
function scheduleWorkerSave() {
  clearTimeout(wkSaveTimer);
  wkSaveTimer = setTimeout(saveWorkerProvider, 800);   // 与辅助模型同一防抖口径
}
async function saveWorkerProvider() {
  clearTimeout(wkSaveTimer);
  wkSaveTimer = null;
  try {
    state.workerCfg = await fetch("/api/worker-provider", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        provider: wkProviderDd.getValue(),
        model: $("wk-model").value.trim(),
      }),
    }).then(async r => {
      if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || `HTTP ${r.status}`);
      return r.json();
    });
    renderWorkerStatus();
  } catch (e) {
    const el = $("wk-status");
    if (el) { el.textContent = t("app.135") + e.message; el.classList.add("err"); el.style.display = ""; }
  }
}
{
  const model = $("wk-model");
  model.addEventListener("input", scheduleWorkerSave);
  model.addEventListener("keydown", ev => {
    ev.stopPropagation();
    if (ev.key === "Enter") saveWorkerProvider();
  });
}

/* ---------- 设置 → 配置文件: 用系统默认编辑器打开 settings.json ---------- */
$("btn-open-config").onclick = async () => {
  try {
    const r = await fetch("/api/open-config", { method: "POST" });
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || "HTTP " + r.status);
    toast(t("app.136"));
  } catch (e) { toast(t("app.137") + e.message); }
};
/* ---------- 自动保存: 脏标记 + 800ms 防抖, 合并连续输入为一次请求 ----------
 * 编辑只改内存 state.providerCfg; 防抖窗口内反复触发只重置计时器, 停顿后才
 * 真正 POST。启用的供应商缺 Base URL 属无效中间态: 置脏但不发请求, 红字提示,
 * 待填好停顿后自动补存 —— 打字/粘贴中途绝不打扰后端。 */
let provSaveTimer = null;
let provDirty = false;
const PROV_SAVE_DELAY = 800;
function provStatus(text, isErr = false) {
  const el = $("prov-save-status");
  if (!el) return;
  el.textContent = text || "";
  el.classList.toggle("err", isErr);
}
function scheduleProvSave() {
  provDirty = true;
  provStatus(t("app.138"));
  clearTimeout(provSaveTimer);
  provSaveTimer = setTimeout(persistProviders, PROV_SAVE_DELAY);
}
async function persistProviders() {
  clearTimeout(provSaveTimer);
  provSaveTimer = null;
  if (!provDirty || !state.providerCfg) return;
  // 接口地址必填: 留空会回退到错误的服务端点, 是 403 类问题的根源。
  // 无效中间态不落盘, 等用户填好后的下一次防抖自动保存。
  for (const p of (state.providerCfg.providers || [])) {
    if (p.enabled !== false && !(p.base_url || "").trim()) {
      provStatus(t("app.139", { p0: p.name || "未命名供应商" }), true);
      return;
    }
  }
  provStatus(t("app.140"));
  try {
    const r = await fetch("/api/providers", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(state.providerCfg),
    });
    if (!r.ok) {
      const err = await r.json().catch(() => ({}));
      provStatus(t("app.141") + (err.detail || r.status), true);
      toast(t("app.142") + (err.detail || r.status));
      return;
    }
    const saved = await r.json();
    provDirty = false;
    /* 不重绘表单（重建 DOM 会丢输入焦点）: 只把服务端归一化后的
     * base_url / protocol 按 id 原位写回现有对象, 保持引用不变,
     * 输入框闭包依旧生效; 名称等非归一化字段以本地为准, 避免覆盖正在输入的内容 */
    for (const sp of (saved.providers || [])) {
      const lp = (state.providerCfg.providers || []).find(x => x.id === sp.id);
      if (!lp) continue;
      lp.base_url = sp.base_url;
      lp.protocol = sp.protocol;
    }
    provStatus(t("app.143"));
    syncUtilityControls();   // 供应商改名/增删后刷新 side-call 下拉选项
    syncWorkerControls();    // 子代理模型下拉同此
    // 刷新 composer 模型下拉。模型改名/删除（防抖自动保存期间是常态）会让
    // 当前显示的键从列表里消失, syncLabel 找不到就把原始 provider|model 键
    // 铺在界面上（用户看到的"乱码"）。按会话显示链回填第一个仍存在的键,
    // 全部失效才走 loadSettings（同步全局 active）; active 也可能刚被改名,
    // 最后兜底选列表第一项——任何路径都不留裸键。
    const activeSess = state.sessionId
      ? state.sessions.find(x => x.id === state.sessionId) : null;
    const activeRemote = !!(state.draft && state.draftRemote)
      || !!(activeSess && activeSess.remote && activeSess.instance_id);
    const cur = modelDd.getValue();
    if (!activeRemote) modelDd.setItems(modelItems(), cur);
    if (!activeRemote && cur && !modelItems().some(i => i.value === cur)) {
      const run = curRun();
      const s = state.sessions.find(x => x.id === state.sessionId);
      const gd = state.globalDefaults;
      const candidates = [
        run ? run.modelKey : null,
        s && s.model_provider && s.model_id
          ? s.model_provider + "|" + s.model_id : null,
        gd.modelKey,
      ].filter(Boolean);
      const kept = candidates.find(k => modelItems().some(i => i.value === k));
      if (kept) {
        modelDd.setValue(kept);
      } else {
        await loadSettings();
        if (!modelItems().some(i => i.value === modelDd.getValue())) {
          const first = modelItems()[0];
          if (first) modelDd.setValue(first.value);
        }
        // loadSettings 已把 state.providerCfg 换成新对象图: 开着未关的供应商
        // 表单还握着旧图的闭包, 继续编辑会写进脱钩对象, 防抖保存发的是新图
        // （改动静默丢失、状态栏却报"已保存"）。此刻防抖已结束、无输入在途,
        // 重渲染表单对齐新配置, 焦点丢失可接受。
        renderProviderSettings();
      }
    }
  } catch (e) {
    provStatus(t("app.144") + e.message, true);
    toast(t("app.145") + e.message);
  }
}

async function saveSettings(patch) {
  try {
    const r = await fetch("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
    if (!r.ok) {
      const err = await r.json().catch(() => ({}));
      toast(t("app.146") + (err.detail || r.status));
      await loadSettings();   // 回显真实值
      return;
    }
    const s = await r.json();
    thinkDd.setValue(s.thinking_level);
    // 草稿态: 无会话, 显示全局默认（基础模式 + 计划开关双状态）;
    // 草稿预选优先（同 startDraft 口径）——切模型走的正是本函数,
    // 不能把用户预选的权限档显示刷回全局默认
    if (!state.sessionId) {
      modeDd.setValue(state.draftMode || state.draftPlan != null
        ? mkModeValue(state.draftMode || "prompt", !!state.draftPlan)
        : mkModeValue(s.permission_mode || "prompt", !!s.permission_plan));
    }
    // 草稿态下 REST 修改的全局默认, 同步进快照（切会话/下次进草稿的兜底值）
    if (s.thinking_level != null) state.globalDefaults.thinkingLevel = s.thinking_level;
    if (s.permission_mode) state.globalDefaults.permissionMode = s.permission_mode;
    if (s.permission_plan != null) state.globalDefaults.permissionPlan = !!s.permission_plan;
    if (s.max_iterations != null) $("set-max-iter").value = String(s.max_iterations);
    if (s.max_concurrent_turns != null) {
      state.serverMaxConcurrent = s.max_concurrent_turns;
      $("set-max-concurrent").value = String(s.max_concurrent_turns);
    }
    if (s.browser_headless != null || s.browser_slow_mo != null) {
      if (s.browser_headless != null) state.serverBrowserHeaded = s.browser_headless === false;
      if (s.browser_slow_mo != null) state.serverBrowserSlowMo = s.browser_slow_mo;
      syncBrowserVisibilityControls();
    }
    if (s.provider_id && s.model_id) {
      state.globalDefaults.modelKey = s.provider_id + "|" + s.model_id;
      if (!state.sessionId) modelDd.setValue(state.globalDefaults.modelKey);
    }
    return s;
  } catch (e) { toast(t("app.147") + e.message); }
}

/* ============================================================
 * 初始化引导页: 无可用供应商配置时弹出, 填 API Key 后立即可用
 * ============================================================ */
function openOnboarding() {
  $("pane").dataset.view = "onboarding";
  setTimeout(() => $("ob-key").focus(), 50);
}
/* 初始化页: 协议切换 → Base URL 默认值联动（智谱 Coding Plan 三端点中
 * aulos 用得到两个; /api/v1 是 OpenAI Response 协议, 供 Codex, 不适用）。
 * 只改"用户还没手动输入过"的值, 避免覆盖用户粘贴的地址。 */
const OB_BASE_DEFAULTS = {
  anthropic: "https://open.bigmodel.cn/api/anthropic",
  openai: "https://open.bigmodel.cn/api/coding/paas/v4",
};
let _ob_base_touched = false;
$("ob-proto").addEventListener("change", () => {
  const baseInput = $("ob-base");
  if (!_ob_base_touched) baseInput.value = OB_BASE_DEFAULTS[$("ob-proto").value];
});
$("ob-base").addEventListener("input", () => { _ob_base_touched = true; });

async function saveOnboarding() {
  const key = $("ob-key").value.trim();
  const base = $("ob-base").value.trim();
  const model = $("ob-model").value.trim();
  const proto = $("ob-proto").value;
  const err = $("ob-err");
  err.textContent = "";
  if (!key) { err.textContent = t("app.148"); return; }
  if (!base) { err.textContent = t("app.149"); return; }
  if (!model) { err.textContent = t("app.150"); return; }   // 不发明默认值
  const btn = $("ob-save");
  btn.disabled = true;
  try {
    // 合并进现有配置: 只更新/追加 id=default 的供应商, 不动用户已配的其他条目
    const cfg = state.providerCfg || { providers: [], active: {} };
    const providers = [...(cfg.providers || [])];
    let prov = providers.find(p => p.id === "default");
    if (prov) {
      prov.api_key = key;
      prov.enabled = true;
      if (base) prov.base_url = base;
      prov.protocol = proto;   // 协议变化时覆盖旧值（init 页是显式选择）
      prov.models = prov.models || [];
      if (!prov.models.some(m => m.id === model)) prov.models.push({ id: model, name: model, tags: [] });
    } else {
      providers.push({
        id: "default", name: t("app.151"),
        base_url: base, api_key: key, enabled: true,
        protocol: proto,
        models: [{ id: model, name: model, tags: [] }],
      });
    }
    const r = await fetch("/api/providers", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ providers, active: { provider: "default", model } }),
    });
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || `HTTP ${r.status}`);
    state.providerCfg = await r.json();
    state.configured = true;
    syncModelDropdown("default", model);
    $("pane").dataset.view = "chat";
    startDraft();   // 配置完成: 跳转新任务欢迎页
    $("input").focus();
  } catch (e) {
    err.textContent = t("app.152") + e.message;
  } finally {
    btn.disabled = false;
  }
}
$("ob-save").onclick = saveOnboarding;
$("ob-key").addEventListener("keydown", ev => {
  ev.stopPropagation();
  if (ev.key === "Enter") saveOnboarding();
});
/* 设置导航项切换: 弹窗左栏切节, 头部大标题跟随节名（参考桌面端设置弹窗） */
function syncSettingsSection(btn) {
  document.querySelectorAll("#settings-modal .nav-item")
    .forEach(x => x.classList.toggle("on", x === btn));
  document.querySelectorAll("#settings-page .sp-section-body").forEach(s => {
    s.style.display = s.dataset.section === btn.dataset.section ? "" : "none";
  });
  const label = btn.querySelector("span");
  $("sp-title").textContent = label ? label.textContent : btn.textContent.trim();
  /* 模型页不显示任何说明性文字（含头部描述）: 按用户要求清空并隐藏 */
  const descEl = $("sp-desc");
  if (descEl) {
    const desc = btn.dataset.section === "models" ? "" : t("settings_page.desc_" + btn.dataset.section);
    descEl.textContent = desc;
    descEl.style.display = desc ? "" : "none";
  }
}
document.querySelectorAll("#settings-modal .nav-item").forEach(b => {
  b.onclick = () => syncSettingsSection(b);
});
document.addEventListener("keydown", ev => {
  const m = $("settings-modal");
  if (!m || !m.classList.contains("open")) return;
  if (ev.key === "Escape") { ev.preventDefault(); closeSettings(); }
});


/* ============================================================
 * 桌宠任务桥: 悬浮窗输入框 = 全功能任务入口(与主界面输入框同一条链路)
 * pet 发文本 → 专属会话「桌宠」(没有则建) → 完整 agent 轮次: 全局模型
 * + 工具。点歌由 music_play 工具执行(onToolResult 已接), 权限请求会顶到
 * 悬浮窗的"等你批条子"(点宠物批准)。轮次正文(text_delta)攒缓冲,
 * turn_done/error 时把最后一段回复回传给桌宠气泡。
 * 通道与桌宠状态转发同一条: xc-pet-cmd 的 storage 事件, to 字段分方向。
 * ============================================================ */
let petTaskSid = null;        // 桌宠专属会话 id(记忆在 localStorage, 失效重建)
let petReplyBuf = "";         // 本轮 assistant 正文累积
let petBridgeSeq = 0;

function petBridgeSend(cmd) {
  try {
    localStorage.setItem("xc-pet-cmd",
      JSON.stringify({ ...cmd, to: "pet", __n: ++petBridgeSeq }));
  } catch { }
}

/* 整轮正文可能多段(工具之间都有说明), 末段通常是收尾答复——取它。
 * 截 200: 聊天面板可滚动, 比气泡的 80 字宽裕 */
function petTaskReply() {
  const parts = petReplyBuf.split(/\n+/).map(s => s.trim()).filter(Boolean);
  petReplyBuf = "";
  return (parts[parts.length - 1] || "").slice(0, 200);
}

function petTaskObserve(msg) {
  if (msg.type === "text_delta") {
    petReplyBuf += msg.text || "";
  } else if (msg.type === "turn_done") {
    petBridgeSend({ type: "chat", text: msg.interrupted ? t("app.153") : petTaskReply() });
  } else if (msg.type === "error") {
    petReplyBuf = "";
    petBridgeSend({ type: "chat",
                    text: (t("app.154") + String(msg.message || "")).slice(0, 200) });
  }
}

/* 桌宠专属模型: 设置页「桌宠模型」存 xc-pet.aiProvider/aiModel, 主窗与
 * 悬浮窗同源共享。返回 "provider|model" 或空串(=跟随全局) */
function petModelKey() {
  try {
    const p = JSON.parse(localStorage.getItem("xc-pet") || "{}");
    if (p.aiProvider && p.aiModel) return `${p.aiProvider}|${p.aiModel}`;
  } catch { }
  return "";
}

/* 桌宠会话轮换上限: 单会话任务数到顶即换新——点歌/闲聊/任务全进同一个
 * 会话会无限膨胀, 压缩频繁触发、会话文件越滚越大。跨天也轮换。 */
const PET_SESSION_ROTATE_TASKS = 50;

async function petTaskRun(text) {
  // 轮换: 记住的会话跨了天 / 任务数到顶 → 弃旧建新, 旧的删掉
  // (桌宠会话不在任务列表显示, 只藏不删会纯漏盘)。删是尽力而为:
  // 失败也就是多留一个隐藏会话, 不挡新任务。
  const day = new Date().toDateString();
  let sid = localStorage.getItem("xc-pet-task-sid") || "";
  let count = parseInt(localStorage.getItem("xc-pet-task-count") || "0", 10) || 0;
  if (sid && (localStorage.getItem("xc-pet-task-day") !== day
              || count >= PET_SESSION_ROTATE_TASKS)) {
    const old = sid;
    sid = "";
    count = 0;
    localStorage.removeItem("xc-pet-task-sid");
    localStorage.removeItem("xc-pet-task-count");
    fetch(`/api/sessions/${old}`, { method: "DELETE" })
      .then(() => loadSessions()).catch(() => { });
  }
  // 会话定位: 记住的 id 还活着就复用; 会话列表尚未加载完时不误判
  // (空列表≠会话没了, 直接连, 服务端不认再重建不迟)
  const alive = sid && (state.sessions.length === 0
    || state.sessions.some(s => s.id === sid));
  if (!alive) {
    try {
      const r = await fetch("/api/sessions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        // pet=true: 后端给该会话固化 danger-full-access + 关计划开关——
        // 桌宠是无人值守挂件, 权限弹卡等于故障（弹了没人批, 任务卡死）
        body: JSON.stringify({ workdir: "", pet: true }),
      });
      if (!r.ok) throw new Error("HTTP " + r.status);
      sid = (await r.json()).id;
    } catch (e) {
      petBridgeSend({ type: "chat", text: t("app.155") + (e.message || e) });
      return;
    }
    try {
      await fetch(`/api/sessions/${sid}/rename`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ title: t("app.156") }),
      });
    } catch { /* 命名失败不挡任务 */ }
    localStorage.setItem("xc-pet-task-sid", sid);
    loadSessions().catch(() => { });   // 侧栏立即可见, 不阻塞发送
  }
  localStorage.setItem("xc-pet-task-day", day);
  localStorage.setItem("xc-pet-task-count", String(count + 1));
  petTaskSid = sid;
  petReplyBuf = "";
  connectWs(sid);   // 后台会话也要有 WS 才能收发(已有则复用)
  // 旧桌宠会话迁移: 固化权限之前创建的会话没有权限记录（回落全局默认,
  // 可能是 prompt+plan → 播歌弹审批）。走 WS set_permission_mode 幂等
  // 补一条并同步 runtime; 新建的会话本来就带这条, 覆盖无副作用。
  // 必须在 connectWs 之后: sendWs 需要已就绪的 run.ws, 否则静默丢弃。
  sendWs({ type: "set_permission_mode",
           mode: "danger-full-access", plan: false }, sid);
  // 「桌宠」会话跟随桌宠模型: 每次派活前都 sync 一条 set_model——
  // 用户改了设置立即生效, 且后端按会话缓存 client, 等值是轻操作。
  // 配置过期的(供应商被删/禁用)本地能查就先拦下, 免得弹错误事件
  const mk = petModelKey();
  if (mk) {
    const bar = mk.indexOf("|");
    const pid = mk.slice(0, bar), mid = mk.slice(bar + 1);
    const provs = (state.providerCfg && state.providerCfg.providers) || null;
    const prov = provs && provs.find(p => p.id === pid && p.enabled !== false);
    if (!provs || (prov && (prov.models || []).some(m => m.id === mid))) {
      sendWs({ type: "set_model", provider_id: pid, model_id: mid }, sid);
    }
  }
  sendWs({ type: "user", text, qid: genQid() }, sid);
}

window.addEventListener("storage", (e) => {
  if (e.key !== "xc-pet-cmd" || !e.newValue) return;
  let cmd = null;
  try { cmd = JSON.parse(e.newValue); } catch { return; }
  if (!cmd || cmd.to !== "main") return;
  if (cmd.type === "task") {
    const text = String(cmd.text || "").trim();
    if (text) petTaskRun(text.slice(0, 2000));
  } else if (cmd.type === "music_toggle") {
    // 桌宠点击 = 开/关音乐: 结果回传, 桌宠气泡回显歌名/暂停态
    const st = window.aulosMusicToggle ? window.aulosMusicToggle() : null;
    petBridgeSend({
      type: "chat",
      text: !st ? t("app.157")
        : st.playing ? "♪ " + String(st.title || "").slice(0, 40)
        : t("app.158"),
    });
  }
});

/* ============================================================
 * 启动
 * ============================================================ */
(async function init() {
  prefetchBg();   // 先于 settings: 用本地版本号并行预取壁纸/视频, 消除切换等待
  // 首屏解耦: 设置与会话列表并行拉取, 互不等待; 侧栏先出加载态再渐进补齐。
  // app.js 在 index.html 中先于 sidebar.js defer 求值——必须等全部 defer
  // 脚本执行完（DOMContentLoaded / 下一个宏任务）再调用 sidebar.js 定义的
  // renderSessionList/loadSessions, 否则浏览器里会 ReferenceError。
  const settingsReady = loadSettings();
  await new Promise(resolve => {
    if (document.readyState === "complete") setTimeout(resolve, 0);
    else document.addEventListener("DOMContentLoaded", resolve, { once: true });
  });
  try { renderSessionList(); } catch (e) {}   // 立即显示侧栏加载态
  const listReady = loadSessions();            // 不等 settings, 先拉列表
  // 恢复上次关闭时的对话: selectSession 会把当前会话写入 xc-cur-session,
  // 启动时优先精确恢复它; 记录已失效(被删/仅桌宠)则回退列表第一条——
  // 列表已按最近活跃倒序, 第一条即最近对话过的会话。
  // 桌宠专属会话要跳过——它不在任务列表里, 却常常是最新(悬浮输入框一直
  // 在用), 不跳过的话每次重启都自动打开它。
  // 渐进首屏: 等上次会话出现在列表里, 或本地元数据扫描完成（期间首批
  // 已出图, 用户也可直接点选; 这里只在用户还没选任何会话时才自动选择）。
  const lastSid = localStorage.getItem("xc-cur-session");
  const petSid = typeof petTaskSidSaved === "function" ? petTaskSidSaved() : "";
  const wantLast = !!(lastSid && lastSid !== petSid);
  const sessionsSettled = typeof waitForSessions === "function"
    ? waitForSessions(() => {
        if (!state.sessionsLoaded) return false;
        if (!state.sessionsLoading) return true;
        if (wantLast) return state.sessions.some(s => s.id === lastSid);
        return state.sessions.some(s => !s.remote && s.id !== petSid);
      })
    : listReady;
  await Promise.all([settingsReady, sessionsSettled, listReady]);
  refreshSkillCache();   // 斜杠补全数据源: 预取一次（cwd 视图; 切会话后按需重拉）
  if (!state.sessionId && !state.draft) {
    const last = wantLast
      && state.sessions.find(s => s.id === lastSid && s.id !== petSid);
    const first = last || state.sessions.find(s => s.id !== petSid);
    if (first) await selectSession(first.id);
    else startDraft();
  }
  if (state.configured === false) openOnboarding();   // 首次使用: 先引导配置供应商
  $("input").focus();
  initUpdateCheck();   // 桌面壳: 静默检查更新（浏览器/源码运行无桥, 内部直接跳过）
})();
(() => {
/* ===== 悬浮循环滚动(跑马灯): 侧栏被截断的项目名 / 任务标题, 悬浮时循环滚动展示全文 ===== */
  const HS_SEL = ".session-item .title, .project-item .p-name";
  const HS_SPEED = 40;    // 滚动速度 px/s
  const HS_GAP = 56;      // 首尾相接处的间距 px
  const HS_DELAY = 300;   // 悬停多久后开始滚动 ms
  let hsCur = null;       // { el, html, timer }

  if (!document.getElementById("hs-marquee-style")) {   // 一次性注入样式
    const st = document.createElement("style");
    st.id = "hs-marquee-style";
    st.textContent =
      ".hs-on{text-overflow:clip}" +
      ".hs-track{display:inline-flex;white-space:nowrap;will-change:transform;animation:hs-marquee 10s linear infinite}" +
      ".hs-track>span{flex:none;padding-right:" + HS_GAP + "px}" +
      "@keyframes hs-marquee{from{transform:translateX(0)}to{transform:translateX(-50%)}}";
    document.head.appendChild(st);
  }

  const hsStop = () => {
    if (!hsCur) return;
    clearTimeout(hsCur.timer);
    const el = hsCur.el, html = hsCur.html;
    hsCur = null;
    if (!el.isConnected) return;   // 列表已重渲染, 元素已丢弃, 无需还原
    el.classList.remove("hs-on");
    el.innerHTML = html;           // 移除轨道, 还原原始内容
  };

  document.addEventListener("pointerover", e => {
    const el = e.target.closest && e.target.closest(HS_SEL);
    if (hsCur && el === hsCur.el) return;
    hsStop();
    if (!el) return;
    hsCur = { el, html: el.innerHTML, timer: setTimeout(() => {
      const dist = el.scrollWidth - el.clientWidth;
      if (!el.isConnected || dist < 3) return;   // 未截断(或已被重渲染移除)则不滚动
      const dur = Math.max(3, Math.round((el.scrollWidth + HS_GAP) / HS_SPEED));   // 一圈的秒数
      el.classList.add("hs-on");
      el.innerHTML =
        '<span class="hs-track" style="animation-duration:' + dur + 's">' +
        "<span>" + hsCur.html + "</span><span>" + hsCur.html + "</span></span>";
    }, HS_DELAY) };
  });

  document.addEventListener("pointerout", e => {
    if (hsCur && !hsCur.el.contains(e.relatedTarget)) hsStop();   // 离开该标题才停
  });
  window.addEventListener("blur", () => hsStop());
})();
