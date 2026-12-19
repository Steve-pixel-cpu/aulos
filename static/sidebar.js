/* ============================================================
 * sidebar.js — 侧栏会话列表: 项目/分组两种模式 + 搜索 + 快捷键
 *
 * 从 app.js 外迁的功能域 (拆分路线见 README「代码组织与拆分路线」)。
 * 双向引用均为运行时解引用, app.js 之后 defer 加载即安全:
 *   - ws-handlers 的流式事件/会话改名/未读累计 调 renderSessionList 等;
 *   - 本文件调 app.js 的 startDraft/state/petTaskSid 与工作目录域。
 * 无顶层立即执行 (加载期只定义)。
 *
 * 读的前置全局: state / $ / startDraft / petTaskSid / refreshWorkdirTag /
 *               closeWs / openDirPop / dirName / escapeHtml / TRASH_SMALL_SVG
 * 暴露的全局:   renderSessionList / loadSessions / refreshDocTitle /
 *               markActiveSession / addProject / projectDisplayName /
 *               scheduleFulltextSearch / FOLDER_SVG
 * ============================================================ */
/* ============================================================
 * 侧栏会话列表（项目 / 分组 两种模式 + 搜索过滤）
 * ============================================================ */
function sessionDate(id) {
  // 会话 id 是 %Y%m%d-%H%M%S 的 UTC 时间戳（可能有 "w" 后缀防撞），
  // 必须按 UTC 解析再转本地，否则所有会话都会显示成多出时区差的"旧"会话
  const m = /^(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2})/.exec(id);
  return m ? new Date(Date.UTC(+m[1], +m[2] - 1, +m[3])) : null;
}
function relativeTime(id) {
  const m = /^(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2})/.exec(id);
  if (!m) return "";
  const then = new Date(Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +m[6]));
  const diff = (Date.now() - then.getTime()) / 1000;
  if (diff < 90) return t("sidebar.001");
  if (diff < 3600) return Math.floor(diff / 60) + t("sidebar.002");
  if (diff < 86400) return Math.floor(diff / 3600) + t("sidebar.003");
  if (diff < 172800) return t("sidebar.004");
  if (diff < 604800) return Math.floor(diff / 86400) + t("sidebar.005");
  return `${+m[2]}/${+m[3]}`;
}
function sessionBucket(id) {
  const d = sessionDate(id);
  if (!d) return 3;
  const today = new Date(); today.setHours(0, 0, 0, 0);
  const days = Math.floor((today - d) / 86400000);
  if (days <= 0) return 0;      // 今天
  if (days === 1) return 1;     // 昨天
  if (days < 7) return 2;       // 7 天内
  return 3;                     // 更早
}
const BUCKET_LABELS = () => [t("sidebar.006"), t("sidebar.007"), t("sidebar.008"), t("sidebar.009")];   // 工厂: 现取, 热切换后即时换语言
const FOLDER_SVG = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"><path d="M3 7a2 2 0 012-2h4l2 2h8a2 2 0 012 2v8a2 2 0 01-2 2H5a2 2 0 01-2-2V7z"/></svg>';
const PLUS_SMALL_SVG = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg>';
const UNTITLED_TITLE = () => t("sidebar.010");   // 工厂: 现取

/* 「显示更多」递进展开: 每次点 +5 条, 全部可见后变「收起」(重置回 5 条) */
const SIDEBAR_REVEAL_STEP = 5;
/* 项目组拖拽排序的模块级状态: 拖拽源 workdir / 最近一次渲染的组序快照 */
let projectDragFrom = null;
let renderedProjectOrder = [];
const SM_CHEV_SVG = '<svg class="sm-chev" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M6 9l6 6 6-6"/></svg>';

/* 「显示更多（N 条）」/「收起」行工厂: extra>0 = 还能再显示 extra 条;
 * extra===0 = 全部可见, 渲染收起。inTasks: 任务区块变体(缩进对齐) */
function makeShowMoreRow(extra, inTasks, onClick) {
  const row = document.createElement("div");
  row.className = "show-more-row" + (inTasks ? " in-tasks" : "") + (extra ? "" : " open");
  row.innerHTML = '<span class="sm-txt"></span>' + SM_CHEV_SVG;
  row.querySelector(".sm-txt").textContent =
    extra ? t("sidebar.092", { p0: extra }) : t("sidebar.093");
  row.onclick = ev => { ev.stopPropagation(); onClick(); };
  return row;
}

/* reveal 值统一口径: 缺省 5, 下限 5, 上限钳到总数; 无更多条目时无意义 */
function revealCount(stored, total) {
  return Math.min(Math.max(Number(stored) || SIDEBAR_REVEAL_STEP, SIDEBAR_REVEAL_STEP), total);
}

function displayTitle(s) {
  return (!s || s.title === t("sidebar.011")) ? UNTITLED_TITLE() : s.title;
}

let loadSessionsSeq = 0;     // 发出序号
let loadSessionsWritten = 0; // 已落地写入的最大序号
let sessionsPollTimer = null;
const SESSIONS_POLL_MS = 700;   // 渐进列表/远端未就绪时的补齐轮询间隔

function stopSessionsPoll() {
  if (sessionsPollTimer) { clearTimeout(sessionsPollTimer); sessionsPollTimer = null; }
}

function scheduleSessionsPoll() {
  if (sessionsPollTimer) return;
  // 页面隐藏时不轮询（省电/避免后台定时器堆积）; 切回前台由
  // visibilitychange/focus 立即触发一次 loadSessions 补齐。
  if (typeof document !== "undefined" && document.hidden) return;
  sessionsPollTimer = setTimeout(() => {
    sessionsPollTimer = null;
    loadSessions().catch(() => {});
  }, SESSIONS_POLL_MS);
}

/* 首屏启动等待: init() 用谓词决定何时可自动选会话/进草稿（渐进首屏
 * 首批可能只有部分会话或为空但 sessions_loading=true, 不能误判空库）。
 * 每次 loadSessions 落地都会通知检查, 谓词通过即 resolve。 */
const sessionsBootWaiters = [];
function sessionsBootTick() {
  for (let i = sessionsBootWaiters.length - 1; i >= 0; i--) {
    const w = sessionsBootWaiters[i];
    let ok = false;
    try { ok = !!w.check(); } catch (e) { ok = true; }
    if (!ok) continue;
    sessionsBootWaiters.splice(i, 1);
    w.resolve();
  }
}
function waitForSessions(check) {
  if (check()) return Promise.resolve();
  return new Promise(resolve => sessionsBootWaiters.push({ check, resolve }));
}
window.waitForSessions = waitForSessions;

function resumeSessionsLoading() {
  // 页面回到前台: 隐藏期间暂停了轮询, 此时补拉一次（若仍在加载）
  if (!state.sessionsLoaded) return;
  if (state.sessionsLoading || state.remoteLoading) {
    stopSessionsPoll();
    loadSessions().catch(() => {});
  }
}
window.addEventListener("visibilitychange", () => {
  if (!document.hidden) resumeSessionsLoading();
});
window.addEventListener("focus", resumeSessionsLoading);

async function loadSessions() {
  stopSessionsPoll();
  const seq = ++loadSessionsSeq;
  try {
    // partial=1: 渐进列表——后端按 mtime 倒序后台轻量扫描, 先返回已就绪
    // 的会话并带 sessions_loading; 远端未命中时带 remote_loading 而不阻塞
    // 本地首屏。前端据此短轮询补齐, 列表渲染用签名防重绘闪烁。
    const r = await fetch("/api/sessions?partial=1");
    const data = await r.json();
    if (seq < loadSessionsWritten) return;   // 已有更新的响应写过: 丢弃旧响应
    state.sessions = Array.isArray(data.sessions) ? data.sessions : [];
    state.remoteInstances = Array.isArray(data.remote_instances) ? data.remote_instances : [];
    state.sessionsLoading = !!data.sessions_loading;
    state.remoteLoading = !!data.remote_loading;
    state.sessionsLoaded = true;
    loadSessionsWritten = seq;
    // 会话列表同源回填: 顶栏工作区胶囊读 run.currentWorkdir, 而它只在
    // 首次切入会话时从 /messages 填充一次——发送首条消息落盘 workdir、
    // 或已开会话被移动项目后若不刷新, 胶囊与侧栏分组会各说各话。
    for (const s of state.sessions) {
      const run = state.runs?.[s.id];
      if (run) run.currentWorkdir = s.workdir || null;
    }
    renderSessionList();
    refreshWorkdirTag();
    if (state.sessionsLoading || state.remoteLoading) scheduleSessionsPoll();
    else stopSessionsPoll();
  } catch (e) {
    console.error("加载会话列表失败", e);
    if (seq >= loadSessionsWritten) {
      state.sessionsLoaded = true;
      if (state.sessionsLoading || state.remoteLoading) scheduleSessionsPoll();
      renderSessionList();   // 失败也要把加载行撤下, 露出已有列表/空态
    }
  } finally {
    sessionsBootTick();
  }
}

/* 首屏/渐进加载占位行: 本地扫描或远端首次拉取未就绪时给明确反馈,
 * 避免把「正在加载」误显示成空库。 */
function makeLoadingRow(text) {
  const row = document.createElement("div");
  row.className = "list-loading";
  row.setAttribute("role", "status");
  const sp = document.createElement("span");
  sp.className = "list-spinner";
  const tx = document.createElement("span");
  tx.className = "list-loading-text";
  tx.textContent = text;
  row.appendChild(sp);
  row.appendChild(tx);
  return row;
}
function listIsLoading() {
  return !state.sessionsLoaded || !!state.sessionsLoading || !!state.remoteLoading;
}
function appendLoadingRows() {
  const list = $("session-list");
  if (!list) return;
  if (!state.sessionsLoaded || state.sessionsLoading) {
    list.appendChild(makeLoadingRow(t("sidebar.101")));
  }
  if (state.remoteLoading) {
    list.appendChild(makeLoadingRow(t("sidebar.102")));
  }
}

const TRASH_SMALL_SVG = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M4 7h16M9.5 7V5h5v2M6.5 7l1 13h9l1-13"/></svg>';
/* 归档 = 追加式记录, 只在列表视图隐藏, 数据不丢; 恢复即回主列表 */
const ARCHIVE_BOX_SVG = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="4" rx="1"/><path d="M5 8v11a2 2 0 002 2h10a2 2 0 002-2V8M10 12h4"/></svg>';
const UNARCHIVE_SVG = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 14L4 9l5-5"/><path d="M4 9h10a6 6 0 016 6v4"/></svg>';
const MORE_SMALL_SVG = '<svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><circle cx="5" cy="12" r="1.8"/><circle cx="12" cy="12" r="1.8"/><circle cx="19" cy="12" r="1.8"/></svg>';
const PIN_SMALL_SVG = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 17v5"/><path d="M9 3h6l-1 6 3 3v2H7v-2l3-3-1-6z"/></svg>';
const CLOSE_SMALL_SVG = '<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18"/></svg>';
const REMOTE_SESS_SVG = '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="4" width="20" height="13" rx="2"/><path d="M8 21h8M12 17v4"/></svg>';

/* 远端条目标识: 侧栏小图标(data-tip 实例名) + 顶栏标题旁的实例标签。
 * 项目组内另有实例名徽标, 分组内组头已带实例名——图标让"这是远程会话"
 * 在任何视图(时间/项目/归档/搜索)都一眼可辨。 */
function applyRemoteMarker(item, s) {
  const mk = item.querySelector(".s-remote-ico");
  if (!mk) return;
  const name = s.instance_name || "";
  mk.dataset.tip = name ? t("sidebar.099", { p0: name }) : t("sidebar.100");
}

/* 归档/恢复: POST 后原地更新 state 并重绘（失败 toast, 不动列表） */
async function setSessionArchived(id, archived) {
  // 运行中的会话拒归档(后端 409): 先本地拦截, 友好提示且不让用户白点
  const run = state.runs[id];
  if (archived && run && run.busy) {
    toast(t("sidebar.091"));
    return;
  }
  try {
    const r = await fetch(`/api/sessions/${id}/archive`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ archived }),
    });
    if (!r.ok) {
      const err = await r.json().catch(() => ({}));
      // 后端 409(本地状态滞后, 如另一窗口正在跑): 转成友好文案
      if (r.status === 409) { toast(t("sidebar.091")); return; }
      throw new Error(err.detail || r.status);
    }
    const s = state.sessions.find(x => x.id === id);
    if (s) s.archived = archived;
    renderSessionList();
    toast(archived ? t("sidebar.012") : t("sidebar.013"));
  } catch (e) {
    toast(archived ? t("sidebar.014") : t("sidebar.015") + e.message);
  }
}

/* 批量归档: days 为正整数（弹层输入或预设档）, 结果 toast 计数后刷新 */
async function batchArchive(days) {
  try {
    const r = await fetch("/api/sessions/batch-archive", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ days }),
    });
    if (!r.ok) {
      const err = await r.json().catch(() => ({}));
      throw new Error(err.detail || r.status);
    }
    const body = await r.json();
    await loadSessions();
    toast(body.archived
      ? t("sidebar.016", { p0: body.archived })
        + (body.skipped_busy ? t("sidebar.017", { p0: body.skipped_busy }) : "")
      : t("sidebar.018"));
  } catch (e) {
    toast(t("sidebar.019") + e.message);
  }
}

function localArchivedIds() {
  return state.sessions.filter(s => !s.remote && s.archived).map(s => s.id);
}

/* 只删除确认时看到的本地归档。轮询或其他窗口在弹窗期间新增的归档不在本次范围内。 */
async function deleteAllArchived() {
  if (!state.sessionsLoaded || state.sessionsLoading) return;
  const sessionIds = localArchivedIds();
  if (!sessionIds.length) { toast(t("sidebar.020")); return; }
  const ok = await confirmDialog(
    t("sidebar.021", { p0: sessionIds.length }),
    { title: t("sidebar.022"), okText: t("sidebar.023"), danger: true });
  if (!ok) return;
  try {
    const r = await fetch("/api/sessions/batch-delete-archived", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ session_ids: sessionIds }),
    });
    if (!r.ok) {
      const err = await r.json().catch(() => ({}));
      throw new Error(err.detail || r.status);
    }
    const body = await r.json();
    await loadSessions();
    toast(body.deleted.length
      ? t("sidebar.024", { p0: body.deleted.length })
        + (body.skipped_busy ? t("sidebar.025", { p0: body.skipped_busy }) : "")
      : t("sidebar.026"));
  } catch (e) {
    toast(t("sidebar.027") + e.message);
  }
}

/* 归档视图开关: 不持久化, 刷新回主列表; 再点归档项/Esc 退出 */
function setArchiveView(on) {
  state.archiveView = on;
  const btn = $("btn-archive");
  if (btn) btn.classList.toggle("on", on);
  renderSessionList();
}
const PENCIL_SMALL_SVG = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 20l4.5-1L20 7.5 16.5 4 5 15.5 4 20z"/></svg>';
/* 会话状态图标: 运行中转圈 / 未读红点 / 空闲对话气泡 */
/* 运行中标(20261212 用户指定): 与消息区活折叠组同款渐变圆点标 */
const SPINNER_SVG = '<svg class="s-spin" width="14" height="14" viewBox="0 0 1024 1024" fill="currentColor"><path d="M802.133 288c10.667-12.8 10.667-29.867 0-42.667s-29.866-10.666-42.666 0c-10.667 10.667-10.667 29.867 0 40.534C770.133 300.8 789.333 300.8 802.133 288z m89.6 206.933c-23.466 0-42.666 19.2-42.666 42.667s19.2 40.533 42.666 40.533 42.667-19.2 42.667-40.533c0-25.6-19.2-42.667-42.667-42.667z m-145.066 268.8c-21.334 21.334-19.2 55.467 2.133 74.667s55.467 19.2 74.667-2.133 19.2-55.467-2.134-74.667C800 740.267 768 742.4 746.667 763.733zM512 851.2c-36.267 0-66.133 29.867-66.133 66.133s29.866 64 66.133 64 66.133-29.866 66.133-66.133-29.866-64-66.133-64zM187.733 750.933c-29.866 29.867-29.866 78.934 0 108.8s78.934 29.867 108.8 0c29.867-29.866 29.867-78.933 0-108.8-29.866-32-76.8-32-108.8 0zM221.867 537.6c0-49.067-40.534-89.6-89.6-89.6-49.067 0-89.6 40.533-89.6 89.6s40.533 89.6 89.6 89.6c49.066-2.133 89.6-40.533 89.6-89.6 0-2.133 0-2.133 0 0z m-51.2-341.333c-38.4 38.4-38.4 102.4 0 140.8s102.4 38.4 142.933 0c38.4-38.4 38.4-102.4 0-142.934-38.4-38.4-102.4-38.4-142.933 2.134zM512 42.667c-61.867 0-113.067 51.2-113.067 113.066S450.133 268.8 512 268.8s113.067-51.2 113.067-113.067S573.867 42.667 512 42.667z"/></svg>';
const CHAT_SVG = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"><path d="M21 11.5a8.5 8.5 0 01-8.5 8.5c-1.6 0-3.1-.4-4.3-1.2L3 20l1.2-5.2A8.5 8.5 0 1121 11.5z"/></svg>';
const DOT_RED_SVG = '<svg width="9" height="9" viewBox="0 0 24 24"><circle cx="12" cy="12" r="6" fill="currentColor"/></svg>';
function sessionStateIcon(s) {
  const run = state.runs[s.id];
  if (run && run.busy) return SPINNER_SVG;               // 运行中
  if (run && isAwaitingPlan(run)) return ICON_MODE_PLAN; // 卡在计划审批
  if (run && run.unread > 0) return DOT_RED_SVG;         // 有未读
  return CHAT_SVG;                                        // 空闲
}

async function renameSession(id, title) {
  try {
    const r = await fetch(`/api/sessions/${id}/rename`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title }),
    });
    if (!r.ok) {
      const err = await r.json().catch(() => ({}));
      throw new Error(err.detail || r.status);
    }
    const s = state.sessions.find(x => x.id === id);
    if (s) s.title = title;
    renderSessionList();
    if (id === state.sessionId) refreshDocTitle();
  } catch (e) {
    toast(t("sidebar.028") + e.message);
  }
}

/* 通用行内编辑框已移除: 改名统一走 promptDialog 弹窗(侧栏 … 菜单 +
 * 顶栏标题点击), 空间充足不折叠 */

function makeSessionItem(s, opts) {
  // 项目组/实例分组已在组头标明远程归属时, 条目传 noRemoteMark 省掉重复标识
  const markRemote = !!(s.remote && !(opts && opts.noRemoteMark));
  const item = document.createElement("div");
  const unnamed = s.title === t("sidebar.029");
  item.className = "session-item"
    + (s.id === state.sessionId ? " active" : "")
    + (unnamed ? " unnamed" : "");
  item.dataset.id = s.id;
  const archivedView = !!state.archiveView;
  /* 普通视图: 改名+归档; 归档视图: 行内不带操作钮——恢复/删除在子行,
   * 主行保持 标题+时间 两元素, 与 mock 一致 */
  item.innerHTML = '<span class="s-ico">' + sessionStateIcon(s) + '</span>'
    + '<span class="s-unread"></span>'
    + '<span class="s-pinned-ico">' + PIN_SMALL_SVG + '</span>'
    + t("sidebar.030")
    + '<span class="title"></span>'
    + (markRemote ? '<span class="s-remote-ico">' + REMOTE_SESS_SVG + '</span>' : '')
    + '<span class="meta"></span>'
    + '<div class="s-snippet"></div>'
    + (archivedView ? "" :
        '<button class="s-pin" data-tip="' + (s.pinned ? t("sidebar.087") : t("sidebar.086")) + '">' + PIN_SMALL_SVG + '</button>'
        // 远端会话不支持归档: 行内不渲染归档按钮
        + (s.remote ? "" : '<button class="s-arc" data-tip="' + t("sidebar.083") + '">' + ARCHIVE_BOX_SVG + '</button>'));
  item.querySelector(".title").textContent = displayTitle(s);
  if (markRemote) applyRemoteMarker(item, s);
  if (s.pinned) item.classList.add("pinned");
  item.querySelector(".meta").textContent = relativeTime(s.remote_id || s.id);
  // 全文命中摘录: 标题也命中时同样展示（"正文"前缀区分命中来源）。
  // 高亮用大小写不敏感正则逐段 append 文本节点/mark 节点——不用
  // innerHTML 拼接, 工具输出里的 HTML 片段不会被当标记解析
  const fts = state.fulltext;
  const q = ($("search-input").value || "").trim().toLowerCase();   // renderSessionList 的局部 q 不在本作用域, 自行读取
  const snipEl = item.querySelector(".s-snippet");
  const hitSnips = (q && fts && fts.query === q && fts.hits && fts.hits[s.id]) || null;
  if (hitSnips && hitSnips.length) {
    snipEl.textContent = "";
    const tag = document.createElement("span");
    tag.className = "snip-tag";
    tag.textContent = t("sidebar.033");
    snipEl.appendChild(tag);
    const text = document.createElement("span");
    const re = new RegExp(fts.query.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"), "gi");
    let last = 0, m;
    while ((m = re.exec(hitSnips[0])) !== null) {
      if (m.index > last) text.appendChild(document.createTextNode(hitSnips[0].slice(last, m.index)));
      const mark = document.createElement("mark");
      mark.textContent = m[0];
      text.appendChild(mark);
      last = m.index + m[0].length;
      if (m[0].length === 0) re.lastIndex++;   // 防空匹配死循环
    }
    if (last < hitSnips[0].length) text.appendChild(document.createTextNode(hitSnips[0].slice(last)));
    snipEl.appendChild(text);
  }
  const run = state.runs[s.id];
  if (run && run.busy) item.classList.add("running");
  // 卡在计划审批: 元信息让位给"待批计划"徽标, 错过弹窗也能从侧栏看出
  // 这个会话在等用户批准; 图标同步换成计划徽标（sessionStateIcon）
  const awaitingPlan = !!(run && isAwaitingPlan(run));
  if (awaitingPlan) item.classList.add("awaiting-plan");
  if (run && run.unread > 0) {
    item.classList.add("unread");
    item.querySelector(".s-unread").textContent = run.unread > 99 ? "99+" : run.unread;
  }
  item.onclick = () => selectSession(s.id);
  /* 归档视图: workdir 子行（第二行, 无项目显示 default）; 恢复/删除悬停
   * 出现在子行右侧——上下两行, 主行保持标题+时间的干净布局 */
  if (archivedView) {
    const wd = document.createElement("div");
    wd.className = "s-workdir";
    wd.innerHTML = FOLDER_SVG + '<span></span>'
      + t("sidebar.034") + UNARCHIVE_SVG + '</button>'
      + t("sidebar.035") + TRASH_SMALL_SVG + '</button>';
    wd.querySelector("span").textContent = s.workdir ? projectDisplayName(s.workdir) : "default";
    item.appendChild(wd);
    const unarcBtn = wd.querySelector(".s-unarc");
    if (unarcBtn) unarcBtn.onclick = ev => {
      ev.stopPropagation();
      setSessionArchived(s.id, false);
    };
    const delBtn2 = wd.querySelector(".s-del");
    if (delBtn2) delBtn2.onclick = ev => {
      ev.stopPropagation();
      deleteSession(s.id);
    };
  }
  /* 直操作按钮: 置顶(切换) + 归档。重命名在顶栏标题的…菜单里, 行内不放 */
  const pinBtn = item.querySelector(".s-pin");
  if (pinBtn) pinBtn.onclick = ev => {
    ev.stopPropagation();
    togglePin(s);
  };
  const arcBtn = item.querySelector(".s-arc");
  if (arcBtn) arcBtn.onclick = ev => {
    ev.stopPropagation();
    setSessionArchived(s.id, true);
  };
  const delBtn = item.querySelector(".s-del");
  if (delBtn) delBtn.onclick = ev => {
    ev.stopPropagation();
    deleteSession(s.id);
  };
  return item;
}

async function deleteSession(id) {
  const run = state.runs[id];
  if (run && run.busy) {
    toast(t("sidebar.036"));
    return;
  }
  const cur = state.sessions.find(s => s.id === id);
  if (!await confirmDialog(t("sidebar.037", { p0: displayTitle(cur) }),
      { title: t("sidebar.038"), okText: t("sidebar.039"), danger: true })) return;
  try {
    const r = await fetch(`/api/sessions/${id}`, { method: "DELETE" });
    if (!r.ok) {
      const err = await r.json().catch(() => ({}));
      throw new Error(err.detail || r.status);
    }
    state.sessions = state.sessions.filter(s => s.id !== id);
    closeWs(id);                 // 断掉该会话的 WS
    delete state.runs[id];       // 运行态一并清理
    const col = document.getElementById("msg-col-" + id);
    if (col) col.remove();       // 消息列一并清理
    renderSessionList();
    if (id === state.sessionId) {
      // 删的是当前会话: 自动切到最近的会话，没有则回草稿态
      state.sessionId = null;
      const next = state.sessions[0];
      if (next) await selectSession(next.id);
      else startDraft();
    }
    toast(t("sidebar.040"));
  } catch (e) {
    toast(t("sidebar.041") + e.message);
  }
}

/* 置顶/取消置顶: POST /pin, 成功更新本地 + 重排 + toast; 失败 toast 报错。
 * 侧栏…菜单与顶栏…菜单共用。 */
async function togglePin(s) {
  const target = !s.pinned;
  try {
    const r = await fetch(`/api/sessions/${s.id}/pin`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ pinned: target }),
    });
    if (!r.ok) throw new Error(r.status);
    s.pinned = target;
    renderSessionList();
    toast(target ? t("sidebar.088") : t("sidebar.089"));
  } catch (e) {
    toast(t("sidebar.090") + e.message);
  }
}

/* 桌宠专属会话 id(悬浮输入框任务的载体): 列表渲染/启动选中都要跳过它。
 * 读 localStorage 而非文件尾的 petTaskSid 变量——init 渲染可能早于其执行 */
function petTaskSidSaved() {
  return localStorage.getItem("xc-pet-task-sid") || "";
}

function renderSessionList() {
  const list = $("session-list");
  // 防闪签名: 输入(会话集+视图状态)未变化时不重建 DOM。loadSessions 的
  // 触发点很多(轮次收口/置顶/归档/重连…), 每次都 innerHTML 全量重建会
  // 让整列闪烁, 远端联邦条目加入后高频轮询放大了这个问题。
  const sig = JSON.stringify([
    state.archiveView, archiveSortMode(), state.sideTab, state.sessionId,
    [...state.projectOrder],
    $("search-input").value || "", state.fulltext && state.fulltext.hits || null,
    !!state.sessionsLoaded, !!state.sessionsLoading, !!state.remoteLoading,
    state.sessions.map(s => [s.id, s.mtime, s.title, s.pinned, s.archived,
                             s.workdir, s.message_count, !!s.remote,
                             s.instance_id || "", s.instance_name || ""]),
    (state.remoteInstances || []).map(m => [m.id, m.name, m.health && m.health.state || "unknown"]),
    // 折叠/展开进度也属于渲染输入: 「显示更多」与项目/任务折叠只改这些
    // 状态, 不纳入签名会被早退吞掉, 点按钮看起来毫无反应
    state.pinnedReveal, state.tasksReveal, !!state.collapsedTasks,
    [...state.projectReveal], [...state.collapsedProjects]]);
  if (sig === renderSessionList._lastSig) return;
  renderSessionList._lastSig = sig;
  const booting = !list.dataset.booted;   // 首次渲染播一次入场动画
  if (booting) list.classList.add("boot");
  list.innerHTML = "";
  if (booting) {   // 两帧后摘标记: 本次渲染的节点播完入场, 后续重绘不再播
    requestAnimationFrame(() => requestAnimationFrame(() => list.classList.remove("boot")));
    list.dataset.booted = "1";
  }
  const q = ($("search-input").value || "").trim().toLowerCase();
  // 全文搜索态: { query, hits: {sid: [摘录...]}, seq } —— 输入框有词且
  // 全文接口已返回时非空; 标题本地过滤即时反馈, 全文结果异步叠加
  const fts = state.fulltext;
  const ftsActive = q && fts && fts.query === q && fts.hits;
  // 桌宠专属会话不进任务列表: 它是悬浮输入框的对话载体, 混在用户
  // 任务里只会越积越长。会话本体照常存在(WS/轮次/落盘), 仅列表不渲染
  const petSid = petTaskSidSaved();
  // 归档视图: 只渲染已归档会话; 主视图: 过滤掉已归档的
  // （字段缺省视为未归档——旧响应/旧会话零迁移）
  let sessions = state.sessions.filter(s => s.id !== petSid && !!s.archived === (state.archiveView === true));
  sessions = sessions.filter(
    s => !q
      || (s.title || "").toLowerCase().includes(q)
      || (s.workdir || "").toLowerCase().includes(q));
  // 全文命中但标题没命中的会话也要显示（追加到过滤结果后面, 去重）
  if (ftsActive) {
    const seen = new Set(sessions.map(s => s.id));
    for (const s of state.sessions) {
      if (s.id !== petSid && !seen.has(s.id) && fts.hits[s.id]) sessions.push(s);
    }
  }
  // 远程实例联邦: 远端会话抽出独立分组, 不与本地会话混排(置顶块/项目
  // 组/时间桶都只看本地)。归档视图同样隔离。远端条目带 s.remote=true。
  const remoteAll = sessions.filter(s => s.remote);
  const localSessions = sessions.filter(s => !s.remote);
  // 远端子状态: 搜索词同样过滤标题/目录; 无命中则整组隐藏
  const remoteHits = q ? remoteAll.filter(s =>
    (s.title || "").toLowerCase().includes(q)
    || (s.workdir || "").toLowerCase().includes(q)) : remoteAll;
  if (!listIsLoading() && q && !sessions.length && ftsActive
      && !Object.keys(fts.hits).length && !fts.pending) {
    const e = document.createElement("div");
    e.className = "list-empty";
    e.textContent = t("sidebar.042");
    list.appendChild(e);
    return;
  }
  const addLabel = text => {
    const l = document.createElement("div");
    l.className = "list-label";
    l.textContent = text;
    list.appendChild(l);
  };
  /* 「已置顶」区块: 置顶会话集中提到列表顶部（📌 图标由 makeSessionItem
   * 的 .pinned 类自带）。项目/任务/分组三种视图共用; 无置顶时不渲染。
   * 「显示更多」递进展开, 进度存 pinnedReveal; 搜索态或激活会话在
   * 可见窗口之外时强制全量（口径与项目组/任务区一致） */
  function renderPinnedBlock(pool) {
    const pinned = pool.filter(s => s.pinned);
    if (!pinned.length) return;
    addLabel(t("sidebar.094"));
    const reveal = revealCount(state.pinnedReveal, pinned.length);
    const activeIdx = pinned.findIndex(s => s.id === state.sessionId);
    const forceAll = !!q || activeIdx >= reveal;
    const visible = forceAll ? pinned.length : reveal;
    for (const s of pinned.slice(0, visible)) {
      const it = makeSessionItem(s);
      attachRemoteBadge(it, s);
      list.appendChild(it);
    }
    if (!forceAll && pinned.length > SIDEBAR_REVEAL_STEP) {
      const extra = pinned.length - visible;
      list.appendChild(makeShowMoreRow(extra, false, () => {
        const total = pinned.length;
        const cur = revealCount(state.pinnedReveal, total);
        if (cur < total) {
          state.pinnedReveal = Math.min(cur + SIDEBAR_REVEAL_STEP, total);
          localStorage.setItem("xc-pinned-reveal", String(state.pinnedReveal));
        } else {
          state.pinnedReveal = SIDEBAR_REVEAL_STEP;
          localStorage.setItem("xc-pinned-reveal", String(state.pinnedReveal));
        }
        renderSessionList();
      }));
    }
  }
  /* ---- 归档视图: 排序 + 批量归档 + …菜单(全部删除) 工具行 ---- */
  if (state.archiveView) {
    /* 工具行始终渲染——空列表时批量归档正是入口
     * （把主列表的老会话收进来）, 不能只剩一句空态文案 */
    const toolRow = document.createElement("div");
    toolRow.className = "list-label-row archived-tools";
    toolRow.innerHTML = t("sidebar.043");
    const mkBtn = (tip, svg) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "icon-btn";
      b.dataset.tip = tip;
      b.innerHTML = svg;
      return b;
    };
    /* 排序: 更新时间(mtime) / 创建时间(id 前缀), 持久化; 图标即当前档位 */
    const sortBtn = mkBtn(
      t("sidebar.044") + (archiveSortMode() === "updated" ? t("sidebar.045") : t("sidebar.046")),
      '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 3"/></svg>');
    sortBtn.onclick = ev => {
      ev.stopPropagation();
      if (sortBtn._pop) { sortBtn._pop.close(); sortBtn._pop = null; return; }   // 再点 = 关
      const pop = anchoredPop(sortBtn, "dd-pop");
      sortBtn._pop = pop;
      const origClose = pop.close;
      pop.close = () => { origClose(); sortBtn._pop = null; };
      const mkOpt = (label, mode) => {
        const o = document.createElement("button");
        o.type = "button";
        o.className = "dd-opt" + (archiveSortMode() === mode ? " on" : "");
        o.innerHTML = '<span class="dd-check">' + CHECK_SVG + '</span><span class="dd-txt"></span>';
        o.querySelector(".dd-txt").textContent = label;
        o.onclick = () => { setArchiveSort(mode); pop.close(); };
        pop.appendChild(o);
      };
      mkOpt(t("sidebar.047"), "updated");
      mkOpt(t("sidebar.048"), "created");
    };
    /* 批量归档 */
    const batch = mkBtn(t("sidebar.049"), ARCHIVE_BOX_SVG);
    batch.onclick = async ev => {
      ev.stopPropagation();
      if (batch._pop) { batch._pop.close(); batch._pop = null; return; }   // 再点 = 关
      const days = await pickBatchDays(batch, p => { batch._pop = p; });
      batch._pop = null;
      if (days) batchArchive(days);
    };
    /* …菜单: 全部删除 */
    const more = mkBtn(t("sidebar.050"), MORE_SMALL_SVG);
    more.disabled = !state.sessionsLoaded || state.sessionsLoading;
    more.onclick = ev => {
      ev.stopPropagation();
      if (more._pop) { more._pop.close(); more._pop = null; return; }   // 再点 = 关
      const n = localArchivedIds().length;
      const pop = anchoredPop(more, "dd-pop");
      more._pop = pop;
      const origClose = pop.close;
      pop.close = () => { origClose(); more._pop = null; };
      const cnt = document.createElement("div");
      cnt.className = "dd-opt plain dd-head";
      cnt.textContent = n + t("sidebar.051");
      pop.appendChild(cnt);
      const del = document.createElement("button");
      del.type = "button";
      del.className = "dd-opt danger";
      del.disabled = !n;
      del.innerHTML = '<span class="dd-ico">' + TRASH_SMALL_SVG + '</span><span class="dd-txt"></span>';
      del.querySelector(".dd-txt").textContent = t("sidebar.052");
      del.onclick = () => { pop.close(); deleteAllArchived(); };
      pop.appendChild(del);
    };
    toolRow.appendChild(sortBtn);
    toolRow.appendChild(batch);
    toolRow.appendChild(more);
    list.appendChild(toolRow);
    if (!sessions.length) {
      if (listIsLoading()) {
        appendLoadingRows();
        return;
      }
      /* 空态跟随搜索语境: 搜索中是"没有匹配", 平时引导去批量归档。
       * 必须用 appendChild——innerHTML += 会销毁重建整个容器,
       * 工具行按钮的事件绑定随旧元素一起被抹掉（点击无反应） */
      const emptyEl = document.createElement("div");
      emptyEl.className = "list-empty";
      emptyEl.textContent = q ? t("sidebar.053") : t("sidebar.054");
      list.appendChild(emptyEl);
      return;
    }
    const sortMode = archiveSortMode();
    const sorted = [...localSessions].sort((a, b) => sortMode === "updated"
      ? (b.mtime || 0) - (a.mtime || 0) || b.id.localeCompare(a.id)
      : b.id.localeCompare(a.id));
    for (const s of sorted) {
      const it = makeSessionItem(s);
      it.classList.add("in-project", "archived-item");
      list.appendChild(it);
    }
    renderRemoteBlock(remoteHits);
    appendLoadingRows();
    return;
  }
  if (state.sideTab === "group") {
    if (!sessions.length) {
      if (listIsLoading()) { appendLoadingRows(); return; }
      list.innerHTML = '<div class="list-empty">' + (q ? t("sidebar.055") : t("sidebar.056")) + "</div>";
      return;
    }
    // 置顶会话独立成块: 集中提到列表顶部「已置顶」区块,
    // 不再参与时间分组（与项目/任务视图口径一致）
    // 已置顶块本地/远端统一: 远端置顶会话也提到顶部, 不再沉底/消失
    renderPinnedBlock(sessions);
    const rest = localSessions.filter(s => !s.pinned);
    // 会话按时间倒序，分组标签自然按 今天→更早 顺序出现
    let bucket = -1;
    for (const s of rest) {
      const b = sessionBucket(s.id);
      if (b !== bucket) { bucket = b; addLabel(BUCKET_LABELS()[b]); }
      list.appendChild(makeSessionItem(s));
    }
    // 置顶已在「已置顶」块展示: 远程分组只放未置顶, 避免重复
    renderRemoteBlock(remoteHits.filter(s => !s.pinned));
    appendLoadingRows();
    return;
  }

  /* ---- 项目视图: 置顶块 + 可折叠项目组 + 任务(未选择文件夹的会话) ---- */
  /* 置顶会话先上提到顶部「已置顶」区块（项目/任务/分组三种口径一致）,
   * 再渲染项目组与任务区——它们内部不再出现置顶会话 */
  // 已置顶块本地/远端统一: 远端置顶会话提到顶部(带远程图标+实例徽标)
  renderPinnedBlock(sessions);

  const headRow = document.createElement("div");
  headRow.className = "list-label-row";
  headRow.innerHTML = t("sidebar.057");
  const addBtn = document.createElement("button");
  addBtn.type = "button";
  addBtn.className = "icon-btn";
  addBtn.id = "btn-add-project";
  addBtn.dataset.tip = t("sidebar.058");
  addBtn.innerHTML = PLUS_SMALL_SVG;
  addBtn.onclick = async ev => {
    ev.stopPropagation();
    // 桌面端: 系统原生"选择文件夹"对话框; 浏览器/预览: 页面内目录选择兜底
    if (window.aulosPickFolder) {
      const dir = await pickNativeFolder();
      if (dir) addProject(dir);
      return;
    }
    openDirPop();
  };
  headRow.appendChild(addBtn);
  list.appendChild(headRow);

  if (!sessions.length && (q || !state.customProjects.length)
      && !listIsLoading()) {
    const e = document.createElement("div");
    e.className = "list-empty";
    e.textContent = q ? t("sidebar.059") : t("sidebar.060");
    list.appendChild(e);
  }

  // 项目目录 = 会话的 workdir ∪ 手动添加的项目。置顶会话已上提到「已置顶」
  // 区块, 不进组内列表——但项目组本身保留: 唯一会话被置顶时项目显示
  // 「暂无任务」而不是整行消失（取消置顶后会话即回到组内）。
  /* 项目组严格区分本地/远端: 本地组 key = workdir; 远端组 key =
   * remote:<instance_id>:<workdir>。本地与远端即使 workdir 字符串相同也分成
   * 两个独立项目组, 永不混排。远端组在组头带实例徽标, 组内条目不再逐条挂标识。 */
  const groups = new Map();       // groupKey → { key, wd, iid, instName, items }
  const groupLatest = new Map();  // groupKey → { mt, id } 最新会话(含置顶, 供排序)
  for (const s of sessions) {
    if (!s.workdir) continue;
    const iid = s.remote ? (s.instance_id || "") : null;
    const key = s.remote ? "remote:" + iid + ":" + s.workdir : s.workdir;
    if (!groups.has(key)) {
      groups.set(key, { key, wd: s.workdir, iid,
        instName: s.remote ? (s.instance_name || "") : "", items: [] });
    }
    const mt = s.mtime || 0;
    const cur = groupLatest.get(key);
    if (!cur || mt > cur.mt || (mt === cur.mt && s.id > cur.id)) {
      groupLatest.set(key, { mt, id: s.id });
    }
    if (!s.pinned) groups.get(key).items.push(s);
  }
  for (const wd of state.customProjects) {
    if (!groups.has(wd)) {
      groups.set(wd, { key: wd, wd, iid: null, instName: "", items: [] });
    }
  }
  const named = [...groups.values()];
  /* 组间排序: 手动拖过的项目按 projectOrder 排最前, 其余按最新会话倒序兜底
   * （Array.sort 稳定, 两段各自口径互不干扰）。最新口径含置顶会话——
   * 唯一会话被置顶的项目不会因组内清空而掉到列表底部 */
  const rankOf = key => {
    const i = state.projectOrder.indexOf(key);
    return i < 0 ? Number.MAX_SAFE_INTEGER : i;
  };
  named.sort((a, b) => rankOf(a.key) - rankOf(b.key)
    || ((groupLatest.get(b.key) || {}).mt || 0) - ((groupLatest.get(a.key) || {}).mt || 0)
    || ((groupLatest.get(b.key) || {}).id || "").localeCompare(
         (groupLatest.get(a.key) || {}).id || ""));
  renderedProjectOrder = named.map(g => g.key);   // 拖拽换位时的当前组序快照
  const instNames = new Map((state.remoteInstances || []).map(m => [m.id, m.name]));
  const chev = '<svg class="p-chev" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M6 9l6 6 6-6"/></svg>';
  for (const g of named) {
    const { key, wd, iid, items } = g;
    const remoteGroup = !!iid;
    const collapsed = state.collapsedProjects.has(key) && !q;   // 搜索时强制展开
    const header = document.createElement("div");
    header.className = "project-item" + (remoteGroup ? " remote-project" : "")
      + (collapsed ? " collapsed" : "") + (!items.length ? " is-empty" : "");
    header.innerHTML = FOLDER_SVG + '<span class="p-name"></span>'
      + '<span class="p-count"></span>'
      + t("sidebar.061") + PLUS_SMALL_SVG + '</button>'
      + (remoteGroup ? "" : t("sidebar.062") + TRASH_SMALL_SVG + '</button>')
      + chev;
    header.querySelector(".p-name").textContent = projectDisplayName(wd);
    header.querySelector(".p-count").textContent = items.length ? String(items.length) : "";
    if (remoteGroup) {
      /* 远程标识挂在项目头上: 图标 + 实例名徽标 */
      const nm = instNames.get(iid) || g.instName || t("sidebar.100");
      const pRemote = document.createElement("span");
      pRemote.className = "p-remote all";
      pRemote.innerHTML = REMOTE_SESS_SVG + '<span class="p-inst"></span>';
      pRemote.querySelector(".p-inst").textContent = nm;
      pRemote.dataset.tip = t("sidebar.099", { p0: nm });
      header.querySelector(".p-name").after(pRemote);
    }
    header.querySelector(".p-add").onclick = ev => {
      ev.stopPropagation();   // 别触发折叠/展开
      // 远端项目组: "+" 落到该实例并带上远端 workdir; 本地组照旧本地
      if (remoteGroup && typeof window.startRemoteDraft === "function") {
        window.startRemoteDraft(iid, wd);
        return;
      }
      startDraft(wd);
    };
    const pDel = header.querySelector(".p-del");
    if (pDel) {
      pDel.onclick = ev => {
        ev.stopPropagation();   // 别触发折叠/展开
        removeProject(wd, items.length);
      };
    }
    header.onclick = () => toggleProject(key);
    header.dataset.wd = wd;   // 组头身份标记（搜索态也设, 供测试/排查定位）
    if (remoteGroup) header.dataset.instanceId = iid;   // 同 workdir 本地/远端组区分
    /* 拖动排序: 搜索态禁用（过滤后的列表换位语义不明确） */
    if (!q) {
      header.draggable = true;
      header.addEventListener("dragstart", ev => {
        projectDragFrom = key;
        header.classList.add("dragging");
        if (ev.dataTransfer) { ev.dataTransfer.effectAllowed = "move"; ev.dataTransfer.setData("text/plain", key); }
      });
      header.addEventListener("dragend", () => {
        projectDragFrom = null;
        header.classList.remove("dragging");
        clearDropMarks();
      });
      header.addEventListener("dragover", ev => {
        if (!projectDragFrom || projectDragFrom === key) return;
        ev.preventDefault();
        if (ev.dataTransfer) ev.dataTransfer.dropEffect = "move";
        const rect = header.getBoundingClientRect();
        const before = ev.clientY < rect.top + rect.height / 2;
        header.classList.toggle("drop-above", before);
        header.classList.toggle("drop-below", !before);
      });
      header.addEventListener("dragleave", () => {
        header.classList.remove("drop-above", "drop-below");
      });
      header.addEventListener("drop", ev => {
        ev.preventDefault();
        clearDropMarks();
        if (!projectDragFrom || projectDragFrom === key) return;
        const rect = header.getBoundingClientRect();
        const before = ev.clientY < rect.top + rect.height / 2;
        reorderProjects(projectDragFrom, key, before);
      });
    }
    list.appendChild(header);
    if (collapsed) continue;
    /* 空项目减负: 常态下不再额外展开一行「暂无任务」造成多个空项目连续刷屏;
     * 仅在搜索过滤语境下若组头保留则静默跳过子项渲染 */
    if (!items.length) continue;
    /* 「显示更多」递进展开: 搜索态/激活会话在可见窗口之外时强制全量,
     * 避免点开的项目里当前对话条目"看不见" */
    const reveal = revealCount(state.projectReveal.get(key), items.length);
    const activeIdx = items.findIndex(s => s.id === state.sessionId);
    const forceAll = !!q || activeIdx >= reveal;
    const visible = forceAll ? items.length : reveal;
    for (const s of items.slice(0, visible)) {
      // 远端项目组已由组头标明实例, 组内条目不再逐条挂图标/实例名
      const it = makeSessionItem(s, { noRemoteMark: remoteGroup });
      it.classList.add("in-project");
      list.appendChild(it);
    }
    /* 总数超过单屏限额才出「显示更多/收起」行; 搜索态/激活项在窗口外
     * 时不渲染（激活项会话下"收起"会立刻再藏掉它, 等于按钮失效） */
    if (!forceAll && items.length > SIDEBAR_REVEAL_STEP) {
      const extra = items.length - visible;
      const row = makeShowMoreRow(extra, false, () => {
        /* 未全部展开: +5 直到顶满; 已全部展开: 收起重置 */
        const total = items.length;
        const cur = revealCount(state.projectReveal.get(key), total);
        if (cur < total) {
          state.projectReveal.set(key, Math.min(cur + SIDEBAR_REVEAL_STEP, total));
          localStorage.setItem("xc-project-reveal",
            JSON.stringify([...state.projectReveal]));
        } else {
          state.projectReveal.delete(key);
          localStorage.setItem("xc-project-reveal",
            JSON.stringify([...state.projectReveal]));
        }
        renderSessionList();
      });
      list.appendChild(row);
    }
  }

  // 任务 = 没有选择文件夹的会话; 标题行带 + 与项目分组一致
  // 标题行可点: 折叠/展开整个区块（与项目组折叠交互一致; 搜索时强制展开）
  // 置顶的会话已上提到顶部「已置顶」区块, 不再出现在任务区
  const taskCollapsed = state.collapsedTasks && !q;
  const loose = localSessions.filter(s => !s.workdir && !s.pinned);
  const taskRow = document.createElement("div");
  taskRow.className = "list-label-row" + (loose.length ? " tappable" : "")
    + (taskCollapsed ? " collapsed" : "");
  if (loose.length) taskRow.dataset.tip = t("sidebar.063");
  taskRow.innerHTML = t("sidebar.064")
    + (loose.length ? '<svg class="t-chev" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M6 9l6 6 6-6"/></svg>' : "");
  const taskAdd = document.createElement("button");
  taskAdd.type = "button";
  taskAdd.className = "icon-btn";
  taskAdd.dataset.tip = t("sidebar.065");
  taskAdd.innerHTML = PLUS_SMALL_SVG;
  taskAdd.onclick = ev => { ev.stopPropagation(); startDraft(); };
  taskRow.appendChild(taskAdd);
  if (loose.length) {
    taskRow.onclick = ev => {
      if (ev.target.closest(".icon-btn")) return;   // 点 + 不触发折叠
      state.collapsedTasks = !state.collapsedTasks;
      localStorage.setItem("xc-collapsed-tasks", state.collapsedTasks ? "1" : "0");
      renderSessionList();
    };
  }
  list.appendChild(taskRow);
  if (!loose.length) {
    const e = document.createElement("div");
    e.className = "list-empty in-tasks";
    e.textContent = t("sidebar.066");
    list.appendChild(e);
  } else if (taskCollapsed) {
    // 折叠态: 一行占位概要「N 个任务」, 点击同样展开
    const ph = document.createElement("div");
    ph.className = "task-collapsed-ph";
    ph.textContent = loose.length + t("sidebar.067");
    ph.onclick = () => {
      state.collapsedTasks = false;
      localStorage.setItem("xc-collapsed-tasks", "0");
      renderSessionList();
    };
    list.appendChild(ph);
  } else {
    /* 「显示更多」递进展开: 口径与项目组一致, 进度存 tasksReveal */
    const tReveal = revealCount(state.tasksReveal, loose.length);
    const activeIdx = loose.findIndex(s => s.id === state.sessionId);
    const forceAll = !!q || activeIdx >= tReveal;
    const visible = forceAll ? loose.length : tReveal;
    for (const s of loose.slice(0, visible)) {
      const it = makeSessionItem(s);
      it.classList.add("in-tasks");   // 与项目组子会话同一缩进栅格
      list.appendChild(it);
    }
    if (!forceAll && loose.length > SIDEBAR_REVEAL_STEP) {
      const extra = loose.length - visible;
      list.appendChild(makeShowMoreRow(extra, true, () => {
        if (tReveal < loose.length) {
          state.tasksReveal = Math.min(tReveal + SIDEBAR_REVEAL_STEP, loose.length);
          localStorage.setItem("xc-tasks-reveal", String(state.tasksReveal));
        } else {
          state.tasksReveal = SIDEBAR_REVEAL_STEP;
          localStorage.setItem("xc-tasks-reveal", String(state.tasksReveal));
        }
        renderSessionList();
      }));
    }
  }
  /* 远程实例分组压轴: 永远在列表最底部。项目视图里只放"没选目录"的
   * 远端任务（选了目录的已在上面按项目归组）; 其余视图仍全量展示 */
  renderRemoteBlock(state.sideTab === "project" && !state.archiveView
    ? remoteHits.filter(s => !s.workdir && !s.pinned)
    : remoteHits.filter(s => !s.pinned));
  appendLoadingRows();
}

/* 远端条目的实例徽标: 同一项目组里混排本地/远端时, 徽标说明这条任务
 * 属于哪个实例（remote 分组头已带实例名, 组内不再重复挂） */
function attachRemoteBadge(it, s) {
  if (!s.remote || !s.instance_name || !it) return;
  const meta = it.querySelector(".meta");
  if (!meta) return;
  const b = document.createElement("span");
  b.className = "s-inst";
  b.textContent = " · " + s.instance_name;
  meta.appendChild(b);
}

/* 远程实例联邦分组: 按实例独立成块(名称 + 健康状态点 + 折叠 + 条目),
 * 与本地会话不混排。折叠态按实例持久化 xc-remote-collapsed-<id>; 搜索态
 * 强制展开; 空组整块隐藏。条目复用 makeSessionItem, 加 .remote-item 供
 * 样式区分与测试定位。 */
function renderRemoteBlock(items) {
  if (!items || !items.length) return;
  const list = $("session-list");
  const searchQ = ($("search-input").value || "").trim();
  const metaById = new Map((state.remoteInstances || []).map(m => [m.id, m]));
  const groups = new Map();
  for (const s of items) {
    const iid = s.instance_id || "";
    if (!groups.has(iid)) groups.set(iid, []);
    groups.get(iid).push(s);
  }
  const order = (state.remoteInstances || []).map(m => m.id).filter(id => groups.has(id));
  for (const iid of groups.keys()) {
    if (!order.includes(iid)) order.push(iid);
  }
  for (const iid of order) {
    const arr = groups.get(iid);
    const meta = metaById.get(iid);
    const name = (meta && meta.name) || arr[0].instance_name || t("sidebar.096");
    const healthState = (meta && meta.health && meta.health.state) || "unknown";
    const collapsedKey = iid ? "xc-remote-collapsed-" + iid : "xc-remote-collapsed";
    const collapsed = localStorage.getItem(collapsedKey) === "1" && !searchQ;
    const row = document.createElement("div");
    row.className = "list-label-row tappable remote-group-head" + (collapsed ? " collapsed" : "");
    row.dataset.instanceId = iid;
    const dot = document.createElement("span");
    dot.className = "remote-dot " + healthState;
    const label = document.createElement("span");
    label.className = "remote-group-name";
    label.textContent = name;
    row.appendChild(dot);
    row.appendChild(label);
    if (iid) {
      const add = document.createElement("button");
      add.type = "button";
      add.className = "icon-btn remote-group-add";
      add.dataset.tip = t("sidebar.098");
      add.innerHTML = PLUS_SMALL_SVG;
      add.onclick = ev => {
        ev.stopPropagation();   // 别触发分组折叠
        if (typeof window.startRemoteDraft === "function") window.startRemoteDraft(iid);
      };
      row.appendChild(add);
    }
    row.insertAdjacentHTML("beforeend",
      '<svg class="t-chev" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M6 9l6 6 6-6"/></svg>');
    row.onclick = () => {
      localStorage.setItem(collapsedKey, collapsed ? "0" : "1");
      renderSessionList._lastSig = "";   // 折叠状态不在 state 里, 强制重绘
      renderSessionList();
    };
    list.appendChild(row);
    if (collapsed) {
      const ph = document.createElement("div");
      ph.className = "task-collapsed-ph";
      ph.textContent = arr.length + t("sidebar.097");
      ph.onclick = () => {
        localStorage.setItem(collapsedKey, "0");
        renderSessionList._lastSig = "";
        renderSessionList();
      };
      list.appendChild(ph);
      continue;
    }
    for (const s of arr) {
      // 没选目录的远端任务不在项目组里, 保留条目级远程图标标记
      const it = makeSessionItem(s);
      it.classList.add("in-tasks", "remote-item");
      list.appendChild(it);
    }
  }
}

/* 归档视图排序: "created" | "updated"（持久化, 重开归档视图保留选择） */
function archiveSortMode() {
  return localStorage.getItem("xc-archive-sort") || "created";
}
function setArchiveSort(mode) {
  localStorage.setItem("xc-archive-sort", mode);
  renderSessionList();
}

/* 通用小弹层: 锚定 trigger（默认下方, 空间不足翻上方）, 点击外部关闭 */
function anchoredPop(trigger, className) {
  const pop = document.createElement("div");
  pop.className = className;
  document.body.appendChild(pop);
  const r = trigger.getBoundingClientRect();
  const pw = pop.offsetWidth, ph = pop.offsetHeight;
  const left = Math.max(8, Math.min(r.left, window.innerWidth - pw - 8));
  let top = r.bottom + 6;                       // 默认向下弹（侧栏工具行）
  if (top + ph > window.innerHeight - 8) top = Math.max(8, r.top - ph - 6);
  pop.style.left = left + "px";
  pop.style.top = top + "px";
  const onDoc = ev => {
    // 点触发钮本体的 mousedown 不关: 让后续 click 事件走 toggle 逻辑,
    // 否则外点关闭后 click 再打开 = 再点一次弹窗不消失
    if (pop.contains(ev.target)) return;
    if (ev.target === trigger || trigger.contains(ev.target)) return;
    close();
  };
  const onKey = ev => { if (ev.key === "Escape") close(); };
  function close() {
    pop.remove();
    document.removeEventListener("mousedown", onDoc, true);
    document.removeEventListener("keydown", onKey, true);
  }
  document.addEventListener("mousedown", onDoc, true);
  document.addEventListener("keydown", onKey, true);
  pop.close = close;
  return pop;
}

/* 批量归档弹层: 预设 7/30/90 + 自定义天数输入, 锚定触发按钮。
 * onOpen(pop) 让调用方拿到引用, 供"再点一次关闭"的 toggle 用 */
function pickBatchDays(trigger, onOpen) {
  return new Promise(resolve => {
    const pop = anchoredPop(trigger, "dd-pop batch-pop");
    if (onOpen) onOpen(pop);
    pop.innerHTML = t("sidebar.068");
    const done = v => { pop.close(); resolve(v); };
    for (const d of [7, 30, 90]) {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "dd-opt";
      b.textContent = d + t("sidebar.069");
      b.onclick = () => done(d);
      pop.appendChild(b);
    }
    /* 自定义: 纯选项风格的最后一档, 点开就地变行内输入 */
    const sep = document.createElement("div");
    sep.className = "dd-sep";
    pop.appendChild(sep);
    const custom = document.createElement("button");
    custom.type = "button";
    custom.className = "dd-opt";
    custom.innerHTML = '<span class="dd-ico">' + PENCIL_SMALL_SVG + '</span><span class="dd-txt"></span>';
    custom.querySelector(".dd-txt").textContent = t("sidebar.070");
    custom.onclick = () => {
      custom.style.display = "none";
      sep.style.display = "none";
      const row = document.createElement("div");
      row.className = "dd-opt plain batch-custom";
      const inp = document.createElement("input");
      inp.type = "number";
      inp.min = "1";
      inp.placeholder = t("sidebar.071");
      inp.className = "batch-days-input";
      const submit = () => {
        const v = Math.floor(Number(inp.value));
        if (v >= 1) done(v);
        else inp.focus();
      };
      inp.onkeydown = ev => {
        if (ev.key === "Enter") { ev.stopPropagation(); submit(); }
        if (ev.key === "Escape") { ev.stopPropagation(); done(null); }
      };
      row.appendChild(inp);
      pop.appendChild(row);
      setTimeout(() => inp.focus(), 0);
    };
    pop.appendChild(custom);
  });
}

/* 项目组拖动排序（纯前端, 与 xc-projects 同层级 localStorage 持久化）:
 * 基于当前渲染组序把 fromWd 移到 toWd 前/后, 再物化为完整 order 数组。
 * 物化是刻意的: 排序生效后所有组都进入 order, 未拖拽项目的相对顺序
 * 由本次渲染快照保住, 后续新会话不再改变整体观感。 */
function reorderProjects(fromWd, toWd, before) {
  const order = renderedProjectOrder.filter(w => w !== fromWd);
  const ti = order.indexOf(toWd);
  if (ti < 0) return;
  order.splice(before ? ti : ti + 1, 0, fromWd);
  state.projectOrder = order;
  localStorage.setItem("xc-project-order", JSON.stringify(order));
  renderSessionList();
}
function clearDropMarks() {
  document.querySelectorAll(".project-item.drop-above, .project-item.drop-below")
    .forEach(el => el.classList.remove("drop-above", "drop-below"));
}

function toggleProject(wd) {  state.collapsedProjects.has(wd)
    ? state.collapsedProjects.delete(wd)
    : state.collapsedProjects.add(wd);
  localStorage.setItem("xc-collapsed", JSON.stringify([...state.collapsedProjects]));
  renderSessionList();
}
function addProject(wd) {
  if (!state.customProjects.includes(wd)) {
    state.customProjects.push(wd);
    localStorage.setItem("xc-projects", JSON.stringify(state.customProjects));
  }
  renderSessionList();
  toast(t("sidebar.072") + dirName(wd));
}

/* 移除项目: 空项目仅从侧栏消失; 有会话的项目先解绑其下会话
 * （会话保留为独立"任务", 磁盘文件不动）, 再清手动添加记录。 */
async function removeProject(wd, count) {
  const name = projectDisplayName(wd);
  if (count > 0) {
    const ok = await confirmDialog(
      t("sidebar.073", { p0: name, p1: count }),
      { title: t("sidebar.074"), okText: t("sidebar.075"), danger: true });
    if (!ok) return;
  } else {
    const ok = await confirmDialog(t("sidebar.076", { p0: name }),
      { title: t("sidebar.077"), okText: t("sidebar.078"), danger: true });
    if (!ok) return;
  }
  // 有会话的项目: 逐个解绑; 失败的（如恰在对话中）跳过并提示, 项目保留
  const sessions = state.sessions.filter(s => s.workdir === wd);
  let failed = 0;
  for (const s of sessions) {
    try {
      const r = await fetch(`/api/sessions/${s.id}/workdir`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ workdir: null }),
      });
      if (!r.ok) {
        const err = await r.json().catch(() => ({}));
        throw new Error(err.detail || r.status);
      }
      s.workdir = null;
      const run = state.runs[s.id];
      if (run) run.currentWorkdir = null;      // 顶栏标签/恢复对话不再绑回旧目录
      if (s.id === state.sessionId) refreshWorkdirTag();
    } catch (e) {
      failed++;
      console.error("[aulos] 解绑会话失败:", s.id, e);
    }
  }
  if (failed) {
    toast(t("sidebar.079", { p0: failed }));
    return;
  }
  state.customProjects = state.customProjects.filter(w => w !== wd);
  localStorage.setItem("xc-projects", JSON.stringify(state.customProjects));
  state.collapsedProjects.delete(wd);
  state.projectOrder = state.projectOrder.filter(w => w !== wd);   // 手动排序记录一并清掉
  localStorage.setItem("xc-project-order", JSON.stringify(state.projectOrder));
  localStorage.setItem("xc-collapsed", JSON.stringify([...state.collapsedProjects]));
  state.projectReveal.delete(wd);   // 「显示更多」进度一并清掉
  localStorage.setItem("xc-project-reveal", JSON.stringify([...state.projectReveal]));
  renderSessionList();
  toast(t("sidebar.080") + name);
}

/* 桌面端选文件夹统一入口（侧栏「添加项目」与工作区「打开文件夹…」共用）。
 * 失败不再静默: reject（ACL/IPC/桥缺失/对话框崩溃）→ console.error + toast 上屏;
 * 用户取消（桥返回 null）静默返回 null——只有真实失败才打扰用户。 */
async function pickNativeFolder() {
  try {
    return await window.aulosPickFolder();
  } catch (e) {
    console.error("[aulos] 打开文件夹失败:", e);
    toast(t("sidebar.081") + (e && e.message ? e.message : e), 4000);
    return null;
  }
}

/* 项目分组的组标题: 与顶栏 ws-tag 一致取目录名(末段), 空路径兜底 */
function projectDisplayName(wd) {
  return dirName(wd) || t("sidebar.082");
}

function markActiveSession() {
  document.querySelectorAll(".session-item").forEach(el => {
    el.classList.toggle("active", el.dataset.id === state.sessionId);
  });
}

function refreshDocTitle() {
  const cur = state.sessions.find(s => s.id === state.sessionId);
  $("doc-title").textContent = cur ? displayTitle(cur) : UNTITLED_TITLE();
  // 远程标识: 当前会话是远端时, 标题后挂实例小标签; 切走即摘
  let tag = document.getElementById("doc-remote-tag");
  if (cur && cur.remote) {
    const name = cur.instance_name || t("sidebar.100");
    if (!tag) {
      tag = document.createElement("span");
      tag.id = "doc-remote-tag";
      tag.innerHTML = REMOTE_SESS_SVG + '<span class="t"></span>';
      $("doc-title").after(tag);
    }
    tag.querySelector(".t").textContent = name;
    tag.title = cur.instance_name
      ? t("sidebar.099", { p0: cur.instance_name }) : t("sidebar.100");
  } else if (tag) {
    tag.remove();
  }
  // "…"菜单钮: 草稿态(无会话)隐藏, 有会话才可操作
  $("doc-more").hidden = !cur;
  refreshWorkdirTag();
}

/* 供 app.js 顶栏…菜单复用（script 顶层 const 不跨文件可见） */
window.anchoredPop = anchoredPop;
window.renameSession = renameSession;
window.setSessionArchived = setSessionArchived;
window.displayTitle = displayTitle;
window.PIN_SMALL_SVG = PIN_SMALL_SVG;
window.PENCIL_SMALL_SVG = PENCIL_SMALL_SVG;
window.ARCHIVE_BOX_SVG = ARCHIVE_BOX_SVG;
window.renderSessionList = renderSessionList;
window.togglePin = togglePin;
