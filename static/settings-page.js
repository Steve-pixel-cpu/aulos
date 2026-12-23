/* ============================================================
 * settings-page.js — 设置弹窗: 外观/通知/桌宠/模型/行为/MCP 配置节
 *
 * 从 app.js 外迁的功能域 (拆分路线见 README「代码组织与拆分路线」)。
 * 与 app.js 双向但都运行时解引用:
 *   - app.js 的入口绑定 (js-open-settings) 与 loadSettings() 调本文件;
 *   - 本文件调 app.js 的 applyTheme/syncBgLayers/makeDropdown/state。
 *   都是用户手势后才执行 —— app.js 之后 defer 加载即安全。
 *
 * 读的前置全局: state / $ / DESKTOP / makeDropdown / applyTheme /
 *               syncBgLayers / themePref / mqDark / escapeHtml / applyFx
 * 暴露的全局:   openSettings / closeSettings / renderProviderSettings /
 *               refreshAutoAccent / accentAutoOn 及本文件内全部设置节
 *               渲染与事件绑定
 * ============================================================ */
/* ============================================================
 * 设置弹窗: 主题外观（深色 / 浅色 / 跟随系统）
 * ============================================================ */
/* i18n: label 延迟求值(工厂函数)——顶层执行时语言未注入会固化 zh;
 * makeDropdown 原生支持 items 为函数, 打开/同步时现取 t() */
const THEME_ITEMS = () => [
  { value: "dark", label: t("settings_page.001") },
  { value: "light", label: t("settings_page.002") },
  { value: "system", label: t("settings_page.003") },
];
const themeDd = makeDropdown($("sel-theme"), {
  items: THEME_ITEMS, value: themePref(),
  onChange: v => {
    localStorage.setItem(THEME_KEY, v);
    applyTheme();
    applyFx();
    if (window.mirrorAppearance) window.mirrorAppearance();
    applyAccentVars();   // 自定义色的派生令牌跟随深浅主题
    syncAccentInput();
    syncMica();          // 云母明暗跟随深浅主题
  },
});

/* ---------- 语言: 中文 / English（i18n 骨架; 界面文案迁移在二期） ---------- */
const LANG_ITEMS = () => [
  { value: "zh", label: t("settings_page.004") },     // 语言名按惯例用各自语言书写,
  { value: "en", label: "English" },  // 与界面语言无关 → 无时序问题
];
const langDd = makeDropdown($("sel-lang"), {
  items: LANG_ITEMS, value: "zh",   // 真值由 loadSettings 回显（异步 fetch 后）
  onChange: async v => {
    const s = await saveSettings({ language: v });  // 失败: toast+回显真值
    if (s && s.language) applyLanguageHot(s.language); {   // 热切换, 不 reload
      // 弹窗开着时同步刷新头部大标题与已渲染的动态文案（记忆卡分类胶囊等）
      const m = $("settings-modal");
      if (m.classList.contains("open")) {
        const cur = m.querySelector(".nav-item.on") || m.querySelector(".nav-item");
        if (cur) syncSettingsSection(cur);
        const memList = $("mem-list");
        if (typeof loadMemories === "function" && memList && memList.children.length) loadMemories();
      }
    }
  },
});
window.__langDd = langDd;   // loadSettings 回显钩子（先例: __zenDd）

/* 开机动画开关: 持久键 bootAnim（settings.json）, 桌面壳下次启动时读取。
 * 失败: saveSettings 内 toast+回显真值, 这里再按返回值兜底回显 */
const bootAnimChk = $("boot-anim-chk");
if (bootAnimChk) bootAnimChk.onchange = async () => {
  const s = await saveSettings({ bootAnim: bootAnimChk.checked });
  if (s) bootAnimChk.checked = s.bootAnim !== false;
};
window.__bootAnimChk = bootAnimChk;   // loadSettings 回显钩子

/* 摸鱼电台下载文件夹: 持久键 musicDownloadDir（settings.json）。
 * 桌面壳: 「选择…」走原生文件夹对话框（复用 pickNativeFolder）;
 * 浏览器（无壳）: 没有原生气泡, 隐藏选择/清除按钮, 输入框放开手填。
 * 选完发现 __musicDlResume 挂着待下载的歌 → 自动续传下载流程。 */
const musicDlDirInput = $("set-music-dl-dir");
const musicDlDirBtn = $("btn-music-dl-dir");
const musicDlDirOpen = $("btn-music-dl-dir-open");
async function pickMusicDlDir(dir) {
  const s = await saveSettings({ music_download_dir: dir });
  if (s) musicDlDirInput.value = s.music_download_dir || "";
  window.__musicDownloadDir = (s && s.music_download_dir) || "";
  /* 下载流程弹窗引导到这里的场景: 配置完成自动继续下载 */
  const resume = window.__musicDlResume;
  if (resume && window.__musicDownloadDir) {
    window.__musicDlResume = null;
    downloadSong(resume);
  }
}
if (musicDlDirBtn) musicDlDirBtn.onclick = async () => {
  if (!window.aulosPickFolder) return;   // 浏览器: 按钮已隐藏, 理论到不了
  const dir = await pickNativeFolder();
  if (dir) pickMusicDlDir(dir);
};
/* 「打开」: 资源管理器/Finder 打开配置的下载文件夹。服务器在本机,
 * POST /api/music/open-dir 直开, 壳新旧/浏览器一致; 未配置/目录失效
 * (409) 与打开失败 (500) 都 toast 报 detail。 */
if (musicDlDirOpen) musicDlDirOpen.onclick = async () => {
  try {
    const r = await fetch("/api/music/open-dir", { method: "POST" });
    if (!r.ok) {
      const data = await r.json().catch(() => ({}));
      toast(t("music.127") + (data.detail || `HTTP ${r.status}`));
    }
  } catch (e) {
    toast(t("music.127") + (e && e.message || e));
  }
};if (musicDlDirInput) {
  if (window.aulosPickFolder) {   // 壳: 只读展示, 点输入框同「选择…」
    musicDlDirInput.onclick = () => musicDlDirBtn && musicDlDirBtn.click();
  } else {                        // 浏览器: 手填兜底, blur 保存
    musicDlDirInput.removeAttribute("readonly");
    musicDlDirInput.onblur = () => {
      const v = musicDlDirInput.value.trim();
      if (v !== (window.__musicDownloadDir || "")) pickMusicDlDir(v);
    };
  }
}
window.__musicDlDir = musicDlDirInput;   // loadSettings 回显钩子
/* i18n: 语言注入后所有设置下拉统一重同步 —— 构造时 label 固化了当时的
 * 语言快照; loadSettings 拿到后端语言后调用本函数现取 t() 刷新 */
window.__resyncSettingsDropdowns = () => {
  const mtd = [];
  if (typeof modeDd !== "undefined") mtd.push(modeDd);   // app.js 顶栏下拉(词法环境共享)
  if (typeof thinkDd !== "undefined") mtd.push(thinkDd);
  for (const dd of [...mtd, themeDd, langDd, hlDd, densityDd, msgstyleDd, zenDd, soundDd, desktopDd, memCatDd]) {
    try { dd.syncLabel ? dd.syncLabel() : dd.setValue(dd.value); } catch (e) { /* 容错: 单个失败不阻塞其余 */ }
  }
};

/* ---------- 界面风格: 手动入口已移除(20261212); xc-style 现由壁纸自动接管 ----------
 * 检测到壁纸/动态壁纸(html data-bg="1", 静态/视频双轨都挂它) → 自动切到休眠的
 * fluent 系统云母: data-style=fluent(Fluent 令牌+acrylic 叠加层) +
 * data-mica=1(裸云母语言: 正文/卡片坐 DWM 材质上) + 壳 set_mica(Win11
 * DWMWA_SYSTEMBACKDROP_TYPE)。撤掉壁纸 → 回默认主题并关云母。
 * xc-style 同步写 "fluent-mica"/"default": 开机页(loading.html)与壳冷启动
 * mica_pref_from_appearance 读同一偏好, 下次启动窗口一显示就有云母垫底。
 * 触发: app.js 壁纸状态变化回调 window.__syncMica; 本文件 init 与主题切换也调 */
const STYLE_KEY = "xc-style";
function tauriInvoke(cmd, payload) {
  const inv = window.__TAURI_INTERNALS__ && window.__TAURI_INTERNALS__.invoke;
  if (!inv) return Promise.reject(new Error("no tauri"));
  return inv(cmd, payload);
}
function syncMica() {
  const dark = resolvedTheme() === "dark";
  const de = document.documentElement;
  const on = de.dataset.bg === "1";
  if (on) {
    de.dataset.style = "fluent";
    de.dataset.mica = "1";
    try { localStorage.setItem(STYLE_KEY, "fluent-mica"); } catch (e) {}
  } else {
    delete de.dataset.style;
    delete de.dataset.mica;
    try { localStorage.setItem(STYLE_KEY, "default"); } catch (e) {}
  }
  tauriInvoke("set_mica", { on, dark }).catch(() => {});
  if (window.aulosSetMica) window.aulosSetMica(on).catch(() => {});
  if (window.mirrorAppearance) window.mirrorAppearance();   // 有效风格镜像到 settings.json(壳冷启动读)
}
syncMica();
window.__syncMica = syncMica;

/* ---------- 代码高亮主题: 默认跟随深浅主题, 或指定一套预设配色 ---------- */
const HL_KEY = "xc-hl";
function hlPref() { return localStorage.getItem(HL_KEY) || "auto"; }
function applyHl() {
  const de = document.documentElement, v = hlPref();
  if (v === "auto") delete de.dataset.hl;
  else de.dataset.hl = v;
}
const HL_ITEMS = () => [   // 工厂: 现取, 热切换后 syncLabel 即新语言
  { value: "auto", label: t("settings_page.007") },
  { value: "onedark", label: "One Dark" },
  { value: "dracula", label: "Dracula" },
  { value: "monokai", label: "Monokai" },
  { value: "github-light", label: "GitHub Light" },
  { value: "solarized-light", label: "Solarized Light" },
];
const hlDd = makeDropdown($("sel-hl"), {
  items: HL_ITEMS, value: hlPref(),
  onChange: v => { localStorage.setItem(HL_KEY, v); applyHl(); },
});
applyHl();

/* ---------- 聊天密度: 缩放聊天区垂直间距（--density 令牌） ---------- */
const DENSITY_KEY = "xc-density";
function densityPref() { return localStorage.getItem(DENSITY_KEY) || "comfortable"; }
function applyDensity() {
  const de = document.documentElement, v = densityPref();
  if (v === "comfortable") delete de.dataset.density;
  else de.dataset.density = v;
}
const DENSITY_ITEMS = () => [
  { value: "compact", label: t("settings_page.008") },
  { value: "comfortable", label: t("settings_page.009") },
  { value: "cozy", label: t("settings_page.010") },
];
const densityDd = makeDropdown($("sel-density"), {
  items: DENSITY_ITEMS, value: densityPref(),
  onChange: v => { localStorage.setItem(DENSITY_KEY, v); applyDensity(); },
});
applyDensity();

/* ---------- 气泡风格: AI 回复文档流（默认）或包进卡片 ---------- */
const MSGSTYLE_KEY = "xc-msgstyle";
function msgstylePref() { return localStorage.getItem(MSGSTYLE_KEY) || "document"; }
function applyMsgstyle() {
  const de = document.documentElement, v = msgstylePref();
  if (v === "document") delete de.dataset.msgstyle;
  else de.dataset.msgstyle = v;
}
const MSGSTYLE_ITEMS = () => [
  { value: "document", label: t("settings_page.011") },
  { value: "bubble", label: t("settings_page.012") },
];
const msgstyleDd = makeDropdown($("sel-msgstyle"), {
  items: MSGSTYLE_ITEMS, value: msgstylePref(),
  onChange: v => { localStorage.setItem(MSGSTYLE_KEY, v); applyMsgstyle(); },
});
applyMsgstyle();

/* ---------- 禅模式: 隐藏侧栏专注对话; 左缘热区悬停临时唤出侧栏 ---------- */
const ZEN_KEY = "xc-zen";
function zenPref() { return localStorage.getItem(ZEN_KEY) === "1"; }
function applyZen() {
  const de = document.documentElement;
  if (zenPref()) de.dataset.zen = "1";
  else { delete de.dataset.zen; $("sidebar").classList.remove("zen-peek"); }
  syncZenUi();
}
/* 禅模式的入口与回显: 按钮仅聊天视图显示（设置页有自己的开关下拉）,
 * 悬浮态 zen-peek 由热区悬停驱动, 与持久化开关互不影响 */
function syncZenUi() {
  const view = $("pane").dataset.view;
  $("btn-zen").style.display = (view !== "settings" && view !== "onboarding") ? "" : "none";
  if (window.__zenDd) window.__zenDd.setValue(zenPref() ? "1" : "0");
}
const zenDd = makeDropdown($("sel-zen"), {
  items: () => [{ value: "0", label: t("settings_page.013") }, { value: "1", label: t("settings_page.014") }],
  value: zenPref() ? "1" : "0",
  onChange: v => {
    localStorage.setItem(ZEN_KEY, v === "1" ? "1" : "0");
    applyZen();
  },
});
window.__zenDd = zenDd;
$("btn-zen").onclick = () => {
  localStorage.setItem(ZEN_KEY, zenPref() ? "0" : "1");
  applyZen();
};
/* 左缘热区: 悬停弹出真实侧栏（zen-peek 悬浮态）, 移出侧栏延时收回。
 * 延时防误关: 指针从侧栏滑向其内的弹层/滚动条时不立即消失。 */
(() => {
  const hz = $("zen-hotzone"), sb = $("sidebar");
  let hideTimer = null;
  hz.addEventListener("mouseenter", () => {
    clearTimeout(hideTimer);
    if (zenPref()) sb.classList.add("zen-peek");
  });
  sb.addEventListener("mouseleave", () => {
    if (!zenPref()) return;
    hideTimer = setTimeout(() => sb.classList.remove("zen-peek"), 260);
  });
})();
/* 全局快捷键 Ctrl+Alt+Z 切换禅模式 */
document.addEventListener("keydown", ev => {
  if ((ev.ctrlKey || ev.metaKey) && ev.altKey && ev.key.toLowerCase() === "z") {
    ev.preventDefault();
    localStorage.setItem(ZEN_KEY, zenPref() ? "0" : "1");
    applyZen();
  }
});
applyZen();

/* ---------- 通知: 完成提示音 + 桌面通知, 开关即时生效并持久化 ---------- */
const ONOFF_ITEMS = () => [{ value: "1", label: t("settings_page.015") }, { value: "0", label: t("settings_page.016") }];
const writeBoolPref = key => v => localStorage.setItem(key, v);
const soundDd = makeDropdown($("sel-notify-sound"), {
  items: ONOFF_ITEMS, value: notifySoundPref() ? "1" : "0",
  onChange: writeBoolPref(NOTIFY_SOUND_KEY),
});
const desktopDd = makeDropdown($("sel-notify-desktop"), {
  items: ONOFF_ITEMS, value: notifyDesktopPref() ? "1" : "0",
  onChange: v => {
    writeBoolPref(NOTIFY_DESKTOP_KEY)(v);
    if (v === "1") {
      // 用户手势上下文里才申请权限（浏览器禁止静默弹权限框）
      if (ensureNotifyPermission() !== "granted") toast(t("settings_page.017"));
    }
  },
});
$("btn-notify-test").onclick = () => {
  playChime();
  // 桌面壳: 直接发一条原生 toast, 让用户当场验证系统通知链路通不通
  if (DESKTOP) {
    nativeNotify(t("settings_page.018"), t("settings_page.019"));
    toast(t("settings_page.020"));
    return;
  }
  // 未授权时回落 toast, 让用户立刻知道桌面弹窗这条路通不通
  if ("Notification" in window && Notification.permission !== "granted") {
    ensureNotifyPermission();
    toast(t("settings_page.021") +
      (Notification.permission === "denied" ? t("settings_page.022") : t("settings_page.023")));
  }
};

/* ---------- 强调颜色: 预设色板 + 自定义调色盘, 覆盖 --accent 令牌 ---------- */
const ACCENT_KEY = "xc-accent";
const ACCENT_CUSTOM_KEY = "xc-accent-custom";
const ACCENTS = [   // name 经 accentName() 现取: 数组本身只存颜色与 id
  { id: "gray",   dark: "#b9bec7", light: "#18181b" },
  { id: "blue",   dark: "#6aa6ff", light: "#2f6fd6" },
  { id: "violet", dark: "#8b80f9", light: "#6a5be0" },
  { id: "green",  dark: "#4ade80", light: "#17803b" },
  { id: "orange", dark: "#f97316", light: "#e5622a" },
  { id: "rose",   dark: "#fb7185", light: "#cf3a5c" },
];
function accentName(id) {   // 现取 t(): 热切换后即时换语言
  const names = { gray: t("settings_page.024"), blue: t("settings_page.025"),
    violet: t("settings_page.026"), green: t("settings_page.027"),
    orange: t("settings_page.028"), rose: t("settings_page.029") };
  return names[id] || id;
}
function accentPref() { return localStorage.getItem(ACCENT_KEY) || "gray"; }
function customAccent() { return localStorage.getItem(ACCENT_CUSTOM_KEY) || "#8b80f9"; }

function hexToRgb(hex) {
  const m = /^#?([0-9a-fA-F]{6})$/.exec(hex.trim());
  if (!m) return { r: 139, g: 128, b: 249 };
  const n = parseInt(m[1], 16);
  return { r: (n >> 16) & 255, g: (n >> 8) & 255, b: n & 255 };
}
function mixHex(a, b, w) {   // w = b 的权重
  const A = hexToRgb(a), B = hexToRgb(b);
  const ch = (x, y) => Math.round(x + (y - x) * w);
  return "#" + [ch(A.r, B.r), ch(A.g, B.g), ch(A.b, B.b)]
    .map(v => v.toString(16).padStart(2, "0")).join("");
}
/* 由主色派生 deep/soft/border 令牌（纯函数, 自定义色与壁纸自动色共用） */
function deriveAccentTokens(hex, isDark) {
  const { r, g, b } = hexToRgb(hex);
  return {
    "--accent": hex,
    "--accent-deep": mixHex(hex, "#000000", isDark ? 0.16 : 0.2),
    "--accent-soft": isDark
      ? `rgba(${r}, ${g}, ${b}, .13)`
      : mixHex(hex, "#ffffff", 0.9),
    "--accent-border": isDark
      ? `rgba(${r}, ${g}, ${b}, .36)`
      : mixHex(hex, "#ffffff", 0.74),
  };
}
/* 自定义颜色: 由主色派生 deep/soft/border（深浅主题各自规则），内联覆盖令牌 */
function applyAccentVars() {
  const st = document.documentElement.style;
  const hex = effectiveAccentHex();
  if (!hex) {   // 无自定义色（预设/默认灰）: 移除内联, 让 CSS 预设生效
    ["--accent", "--accent-deep", "--accent-soft", "--accent-border"]
      .forEach(p => st.removeProperty(p));
    return;
  }
  const isDark = document.documentElement.dataset.theme === "dark";
  const tokens = deriveAccentTokens(hex, isDark);
  for (const k in tokens) st.setProperty(k, tokens[k]);
}
/* 当前生效的自定义主色: 壁纸自动色（开启且可用）优先于手动自定义 */
function effectiveAccentHex() {
  if (accentAutoOn()) {
    const auto = localStorage.getItem(ACCENT_AUTO_HEX_KEY);
    if (auto) return auto;
  }
  return accentPref() === "custom" ? customAccent() : null;
}
/* ---------- 壁纸自动取色: canvas 采样 + 色相桶统计, 与手动强调色并存 ---------- */
const ACCENT_AUTO_KEY = "xc-accent-auto";
const ACCENT_AUTO_HEX_KEY = "xc-accent-auto-hex";
function accentAutoOn() { return localStorage.getItem(ACCENT_AUTO_KEY) === "1"; }
/* 从 dataURL 提取代表色: 72px 缩样 → 按 24 个色相桶统计
 * 得分 = 像素量 × 饱和度²（偏爱浓色, 压制灰底）, 滤掉近黑/近白/近灰,
 * 取最高分桶的代表色并整定到舒适明度/饱和度。失败返回 null。 */
function extractAccentFromDataUrl(dataUrl, cb) {
  try {
    const img = new Image();
    img.onload = () => {
      try {
        const S = 72;
        const cv = document.createElement("canvas");
        cv.width = S; cv.height = S;
        const ctx = cv.getContext("2d", { willReadFrequently: true });
        if (!ctx) return cb(null);
        ctx.drawImage(img, 0, 0, S, S);
        const d = ctx.getImageData(0, 0, S, S).data;
        const buckets = Array.from({ length: 24 }, () => ({ w: 0, r: 0, g: 0, b: 0 }));
        for (let i = 0; i < d.length; i += 4) {
          const r = d[i], g = d[i + 1], b = d[i + 2];
          const mx = Math.max(r, g, b), mn = Math.min(r, g, b);
          const v = mx / 255, s = mx ? (mx - mn) / mx : 0;
          if (v < .16 || v > .94 || s < .18) continue;   // 近黑/近白/近灰不要
          let h = 0;
          if (mx !== mn) {
            const df = mx - mn;
            if (mx === r) h = ((g - b) / df + 6) % 6;
            else if (mx === g) h = (b - r) / df + 2;
            else h = (r - g) / df + 4;
          }
          const idx = Math.min(23, Math.floor(h * 4));
          const bk = buckets[idx];
          bk.w += s * s; bk.r += r; bk.g += g; bk.b += b;
        }
        let best = -1, bestW = 0;
        buckets.forEach((bk, i) => { if (bk.w > bestW) { bestW = bk.w; best = i; } });
        if (best < 0 || bestW <= 0) return cb(null);
        const bk = buckets[best];
        let { r, g, b } = { r: bk.r / bk.w, g: bk.g / bk.w, b: bk.b / bk.w };
        // RGB → HSL 整定: 饱和度钳到 .38-.62, 明度按深浅主题定档
        const mx = Math.max(r, g, b) / 255, mn = Math.min(r, g, b) / 255;
        const l0 = (mx + mn) / 2, s0 = mx === mn ? 0 : (mx - mn) / (1 - Math.abs(2 * l0 - 1));
        const h = bkToHue(best);
        const s = Math.min(.62, Math.max(.38, s0));
        const dark = document.documentElement.dataset.theme === "dark";
        const l = dark ? Math.min(.72, Math.max(.58, l0)) : Math.min(.48, Math.max(.34, l0));
        cb(hslToHex(h, s, l));
      } catch (e) { cb(null); }
    };
    img.onerror = () => cb(null);
    img.src = dataUrl;
  } catch (e) { cb(null); }
}
function bkToHue(idx) { return (idx + .5) / 24 * 360; }
function hslToHex(h, s, l) {
  const f = n => {
    const k = (n + h / 30) % 12;
    const a = s * Math.min(l, 1 - l);
    const c = l - a * Math.max(-1, Math.min(k - 3, Math.min(9 - k, 1)));
    return Math.round(255 * c).toString(16).padStart(2, "0");
  };
  return "#" + f(0) + f(8) + f(4);
}
/* 上传壁纸后重取色; 清壁纸后失效回落手动色 */
function refreshAutoAccent(dataUrl) {
  if (!dataUrl) { localStorage.removeItem(ACCENT_AUTO_HEX_KEY); applyAccentVars(); syncAccentSwatch(); return; }
  extractAccentFromDataUrl(dataUrl, hex => {
    if (!hex) return;   // 提取失败静默回落手动色
    localStorage.setItem(ACCENT_AUTO_HEX_KEY, hex);
    applyAccentVars();
    syncAccentSwatch();
    if (window.mirrorAppearance) window.mirrorAppearance();   // 自动取色 hex 镜像到壳
  });
}
const accentAutoChk = $("accent-auto-chk");
accentAutoChk.checked = accentAutoOn();
accentAutoChk.addEventListener("change", () => {
  localStorage.setItem(ACCENT_AUTO_KEY, accentAutoChk.checked ? "1" : "0");
  applyAccentVars();
  syncAccentSwatch();
  if (window.mirrorAppearance) window.mirrorAppearance();   // 自动取色开关镜像到壳
  syncAccentInput();
  toast(accentAutoChk.checked
    ? (localStorage.getItem(ACCENT_AUTO_HEX_KEY) ? t("settings_page.030") : t("settings_page.031"))
    : t("settings_page.032"));
});
function applyAccent() {
  const v = accentPref();
  if (v === "gray") delete document.documentElement.dataset.accent;
  else document.documentElement.dataset.accent = v;
  applyAccentVars();
  if (window.mirrorAppearance) window.mirrorAppearance();   // 镜像到壳(loading 页跨源读取)
}
function renderAccentDots() { }   // 已由 16 进制输入框取代（保留空实现防旧调用）
function syncAccentInput() {
  const inp = $("accent-hex-input");
  if (!inp) return;
  const v = accentPref();
  if (v === "custom") {
    inp.value = customAccent();
  } else {
    const a = ACCENTS.find(x => x.id === v);
    inp.value = a ? (document.documentElement.dataset.theme === "dark" ? a.dark : a.light) : "";
  }
  inp.classList.remove("invalid");
  syncAccentSwatch();
}
/* 色块预览: 取当前生效的 --accent 计算值（预设主题与自定义色都适用） */
function syncAccentSwatch() {
  const sw = $("accent-swatch");
  if (!sw) return;
  const c = getComputedStyle(document.documentElement).getPropertyValue("--accent").trim();
  const hex = /^#[0-9a-fA-F]{6}$/.test(c) ? c.toLowerCase() : "#8b80f9";
  sw.style.background = hex;
  sw.dataset.hex = hex;
}
$("accent-swatch").addEventListener("click", () => {
  const picker = $("accent-color-picker");
  const sw = $("accent-swatch");
  // Chrome 的取色弹层锚定在 input 自身位置: 先把它挪到色块旁, 否则会飞到页面左上角
  const r = sw.getBoundingClientRect();
  picker.style.left = r.left + "px";
  picker.style.top = (r.bottom + 6) + "px";
  const typed = $("accent-hex-input").value.trim();
  picker.value = /^#[0-9a-fA-F]{6}$/.test(typed) ? typed
    : (sw.dataset.hex || "#8b80f9");
  picker.click();
});
$("accent-color-picker").addEventListener("input", ev => {
  const v = ev.target.value.toLowerCase();
  localStorage.setItem(ACCENT_CUSTOM_KEY, v);
  localStorage.setItem(ACCENT_KEY, "custom");
  applyAccent();
  syncAccentInput();
});
$("accent-hex-input").addEventListener("input", () => {
  const inp = $("accent-hex-input");
  let v = inp.value.trim();
  if (v && !v.startsWith("#")) v = "#" + v;
  if (/^#[0-9a-fA-F]{6}$/.test(v)) {
    inp.classList.remove("invalid");
    localStorage.setItem(ACCENT_CUSTOM_KEY, v.toLowerCase());
    localStorage.setItem(ACCENT_KEY, "custom");
    applyAccent();
    syncAccentSwatch();
  } else {
    inp.classList.add("invalid");
  }
});
$("accent-hex-input").addEventListener("keydown", ev => {
  ev.stopPropagation();   // 别让 Enter/Esc 冒泡成全局快捷键
  if (ev.key === "Enter") ev.target.blur();
});
applyAccent();
mqDark.addEventListener("change", () => {
  applyAccentVars();   // 系统深浅切换: 自定义色的派生令牌跟随
  syncAccentInput();
});

/* ---------- 界面 / 聊天内容字号: 直接输入像素值, 各自独立 ----------
 * --fs-ui  界面文字（侧栏/设置/按钮等）, 基准 14px
 * --fs-chat 聊天内容（气泡正文/代码块/diff 行）, 基准 14px
 * 两个键、两个变量, 互不影响。 */
const FS_UI_KEY = "xc-fs-ui";
const FS_CHAT_KEY = "xc-fs-chat";
const FS_UI_BASE = 14;        // CSS 基准: 界面基础字号
const FS_CHAT_BASE = 14;      // CSS 基准: 聊天内容基础字号
const FS_UI_DEFAULT = 14.5;   // 出厂默认界面字号
const FS_CHAT_DEFAULT = 14;   // 出厂默认聊天字号
const FS_UI_RANGE = [10, 24];
const FS_CHAT_RANGE = [10, 24];
function fsPref(key, fallback, range) {
  const v = parseFloat(localStorage.getItem(key));
  return Number.isFinite(v) && v >= range[0] && v <= range[1] ? v : fallback;
}
function fsUiPref()   { return fsPref(FS_UI_KEY, FS_UI_DEFAULT, FS_UI_RANGE); }
function fsChatPref() { return fsPref(FS_CHAT_KEY, FS_CHAT_DEFAULT, FS_CHAT_RANGE); }
function applyFontSize() {
  const st = document.documentElement.style;
  st.setProperty("--fs-ui", (fsUiPref() / FS_UI_BASE).toFixed(4));
  st.setProperty("--fs-chat", (fsChatPref() / FS_CHAT_BASE).toFixed(4));
}
/* 输入即时生效; 清空或非法值在失焦时回退默认并回显 */
function bindFsInput(inpId, key, fallback, range) {
  const inp = $(inpId);
  inp.addEventListener("input", () => {
    const v = parseFloat(inp.value.trim());
    const ok = Number.isFinite(v) && v >= range[0] && v <= range[1];
    inp.classList.toggle("invalid", !ok);
    if (ok) { localStorage.setItem(key, String(v)); applyFontSize(); }
  });
  inp.addEventListener("keydown", ev => {
    ev.stopPropagation();   // 别让 Enter/Esc 冒泡成全局快捷键
    if (ev.key === "Enter") ev.target.blur();
  });
  inp.addEventListener("blur", () => {
    const v = parseFloat(inp.value.trim());
    if (!(Number.isFinite(v) && v >= range[0] && v <= range[1])) localStorage.removeItem(key);
    inp.value = String(fsPref(key, fallback, range));
    inp.classList.remove("invalid");
    applyFontSize();
  });
}
bindFsInput("fs-ui-input", FS_UI_KEY, FS_UI_DEFAULT, FS_UI_RANGE);
bindFsInput("fs-code-input", FS_CHAT_KEY, FS_CHAT_DEFAULT, FS_CHAT_RANGE);
applyFontSize();

/* ---------- 壁纸亮度: 0-100 滑块, 50=默认观感, 持久化 localStorage ----------
 * 只缩放压暗层(遮罩 alpha / 表面不透明度), 不动实底卡片:
 * --bg-dim = 2 - v/50 (v=50→1 现状, v=100→0 不压暗, v=0→2 加倍压暗)
 * --bg-surf = 1 - 0.26*clamp((v-50)/50) 限幅 (v>50 更透更亮, v<50 更实更暗;
 *   用减号: 若用加号 v=100 会算出 1.26, color-mix 份额超 100% 被归一化成全实底)
 * 注意: index.html head 预绘制脚本复制了同一套公式, 改这里必须同步改那边 */
const BG_BRIGHT_KEY = "xc-bg-bright";
const BG_BRIGHT_DEFAULT = 50;
function bgBrightPref() {
  const v = parseFloat(localStorage.getItem(BG_BRIGHT_KEY));
  return Number.isFinite(v) && v >= 0 && v <= 100 ? v : BG_BRIGHT_DEFAULT;
}
/* 滑轨填充同步: .set-row range 用 --val 画 accent 已过段(黑条替换, 20261211)。
 * 任何以代码改写 range.value 的地方都必须跟着调它, 否则 thumb 动了填充条不动
 * (20261215 bug: 启动/打开设置回显存储值 78, --val 还停在初始 50%)。 */
function syncRangeFill(el) {
  if (!el) return;
  const min = parseFloat(el.min || "0"), max = parseFloat(el.max || "100");
  const v = parseFloat(el.value);
  const pct = max > min && Number.isFinite(v) ? (v - min) / (max - min) * 100 : 100;
  el.style.setProperty("--val", Math.max(0, Math.min(100, pct)).toFixed(1) + "%");
}
function applyBgBrightness() {
  const v = bgBrightPref();
  const st = document.documentElement.style;
  st.setProperty("--bg-dim", (2 - v / 50).toFixed(4));
  st.setProperty("--bg-surf", (1 - 0.26 * Math.max(-1, Math.min(1, (v - 50) / 50))).toFixed(4)); // 与 index.html 预绘制脚本同步
  const inp = $("bg-bright"), out = $("bg-bright-val");
  if (inp) {
    inp.value = String(v);
    syncRangeFill(inp);
    out.textContent = String(v);
  }
}
{
  const inp = $("bg-bright");
  inp.addEventListener("input", () => {
    const v = Math.round(parseFloat(inp.value));
    localStorage.setItem(BG_BRIGHT_KEY, String(v));
    syncRangeFill(inp);
    applyBgBrightness();
  });
  inp.addEventListener("keydown", ev => ev.stopPropagation()); // 别冒泡成全局快捷键
}
/* 开场同步: 其余 .set-row range 也用同一套 --val 填充口径 */
document.querySelectorAll('.set-row input[type="range"]').forEach(syncRangeFill);
applyBgBrightness();

/* ---------- 设置 → MCP 服务器: 左列表 + 右表单, 防抖自动保存并热生效 ----------
 * 数据模型直接用 settings.json 的 mcpServers 原始结构（name → spec）,
 * 保存 POST /api/mcp/servers: 服务端校验 → 落盘 → 热应用（连接新服务器、
 * 断开删除的）。连接状态来自同一响应, 显示在每个列表项与表单头部。 */
let mcpCfg = { mcpServers: {} };   // 工作副本（编辑只动内存, 停顿后落盘）
let mcpStatuses = [];              // 最近一次服务端返回的连接状态
let mcpSelected = null;            // 左栏选中的服务器名
let mcpSaveTimer = null;
let mcpDirty = false;
const MCP_SAVE_DELAY = 800;
/* 显示名 → JSON key: 首次创建时用。key 决定工具名前缀 mcp__<key>__*, 只在
 * 建名时约束; 后续改名 = 删除旧服务器 + 新建, 不偷偷改 key（会断开重连） */
function mcpKeyFor(name) {
  const k = (name || "").trim().replace(/[^A-Za-z0-9_-]/g, "-")
    .replace(/^-+|-+$/g, "") || "server";
  // 撞名兜底: 追加序号保证 key 唯一
  let key = k, i = 2;
  while (mcpCfg.mcpServers[key] != null) key = `${k}-${i++}`;
  return key;
}
function mcpStatusOf(name) {
  return mcpStatuses.find(s => s.name === name);
}
function mcpStatus(text, isErr = false) {
  const el = $("mcp-save-status");
  if (!el) return;
  el.textContent = text || "";
  el.classList.toggle("err", isErr);
}
function scheduleMcpSave() {
  mcpDirty = true;
  mcpStatus(t("settings_page.033"));
  clearTimeout(mcpSaveTimer);
  mcpSaveTimer = setTimeout(persistMcpServers, MCP_SAVE_DELAY);
}
async function persistMcpServers() {
  clearTimeout(mcpSaveTimer);
  mcpSaveTimer = null;
  if (!mcpDirty) return;
  // 无效中间态不落盘（口径与 /api/mcp/servers 校验一致）, 红字提示待补全
  for (const [name, spec] of Object.entries(mcpCfg.mcpServers)) {
    const t = spec.type || "stdio";
    if (t === "stdio" && !(spec.command || "").trim()) {
      mcpStatus(t("settings_page.034", { p0: name }), true);
      return;
    }
    if (t !== "stdio" && !(spec.url || "").trim()) {
      mcpStatus(t("settings_page.035", { p0: name }), true);
      return;
    }
  }
  mcpStatus(t("settings_page.036"));
  try {
    const r = await fetch("/api/mcp/servers", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(mcpCfg),
    });
    if (!r.ok) {
      const err = await r.json().catch(() => ({}));
      mcpStatus(t("settings_page.037") + (err.detail || r.status), true);
      toast(t("settings_page.038") + (err.detail || r.status));
      return;
    }
    const saved = await r.json();
    mcpDirty = false;
    mcpCfg = { mcpServers: saved.mcpServers || mcpCfg.mcpServers };
    mcpStatus(saved.servers.every(s => s.status !== "connected")
      ? t("settings_page.039") : t("settings_page.040"));
    renderMcpSettings();
  } catch (e) {
    mcpStatus(t("settings_page.041") + e.message, true);
    toast(t("settings_page.042") + e.message);
  }
}
async function loadMcpServers() {
  try {
    const d = await fetch("/api/mcp/servers").then(r => r.json());
    mcpCfg = { mcpServers: d.mcpServers || {} };
    mcpStatuses = d.status || [];
    mcpDirty = false;
  } catch (e) { console.error("加载 MCP 配置失败", e); }
}
/* MCP 服务器选择: 详情卡上方的下拉框（原左栏服务器列表已移除） */
const mcpDd = makeDropdown($("sel-mcp"), {
  items: [],
  value: "",
  onChange: v => {
    if (mcpSelected === v) return;
    mcpSelected = v;
    renderMcpDetail();
  },
});
/* 下拉选项: 名称 + 连接状态圆点（绿=已连接, 红=失败, 灰=未连接） */
function mcpOptions() {
  return Object.keys(mcpCfg.mcpServers).map(name => {
    const st = mcpStatusOf(name);
    const status = st?.status;
    const tip = status === "failed" ? `${name} — ${st.error || ""}` : name;
    const icon = `<i class="dot${status === "connected" ? " on" : status === "failed" ? " bad" : ""}" title="${escapeHtml(tip)}"></i>`;
    return { value: name, label: name, icon };
  });
}
/* 单行字段: label + input（存取都走 spec 对象, 变更即标脏） */
function renderMcpDetail() {
  const wrap = $("mcp-detail");
  if (!wrap) return;
  wrap.innerHTML = "";
  const spec = mcpCfg.mcpServers[mcpSelected];
  if (!spec) {
    const empty = document.createElement("div");
    empty.className = "prov-empty";
    empty.textContent = t("settings_page.045");
    wrap.appendChild(empty);
    return;
  }
  const transport = spec.type || "stdio";
  const st = mcpStatusOf(mcpSelected);
  const card = document.createElement("div");
  card.className = "prov-card";

  /* 头部: 显示名（=key, 即工具前缀）/ 传输类型 / 连接状态 / 删除 */
  const head = document.createElement("div");
  head.className = "prov-head";
  const name = document.createElement("input");
  name.className = "prov-name";
  name.value = mcpSelected;
  name.title = t("settings_page.046");
  /* 改名 = 换 key。用 input 事件实时提交（而非 change）: change 只在失焦
   * 时触发, 用户改完名直接去点其他字段时, 后续编辑会写进旧 key（实测踩过:
   * 磁盘上是 new-server, UI 显示 time, 参数改了却不落盘）。实时换 key 后
   * renderMcpDetail 重建表单, 焦点会丢——所以仅在 key 真正变化时重建,
   * 且重建后把焦点还给名字框并移光标到末尾, 打字不中断。 */
  let lastName = name.value;
  name.addEventListener("input", () => {
    const nn = name.value.trim();
    if (nn === lastName) return;
    if (!nn) return;   // 清空过程中不动 key, 留给 blur 兜底恢复
    if (mcpCfg.mcpServers[nn] != null) {   // 撞名: 回退到上一个合法名
      name.value = lastName;
      toast(t("settings_page.047"));
      return;
    }
    const next = {};
    for (const [k, v] of Object.entries(mcpCfg.mcpServers)) {
      next[k === lastName ? nn : k] = v;
    }
    mcpCfg.mcpServers = next;
    const oldKey = lastName;
    lastName = nn;
    mcpSelected = nn;
    renderMcpSettings();
    const nameAgain = $("mcp-detail").querySelector(".prov-name");
    if (nameAgain) {
      nameAgain.focus();
      const L = nameAgain.value.length;
      nameAgain.setSelectionRange(L, L);
    }
    scheduleMcpSave();
  });
  name.addEventListener("blur", () => {
    // 兜底: 失焦时名字为空/非法 → 恢复成上一个合法名
    if (!name.value.trim() && lastName) {
      name.value = lastName;
      return;
    }
    if (name.value.trim() !== lastName) {
      name.value = lastName;
      mcpStatus(t("settings_page.048", { p0: lastName }), false);
    }
  });
  const badge = document.createElement("span");
  badge.className = "mcp-badge" + (st?.status === "connected" ? " ok"
    : st?.status === "failed" ? " bad" : "");
  badge.textContent = st?.status === "connected"
    ? t("settings_page.049", { p0: st.tools.length })
    : st?.status === "failed" ? t("settings_page.050") : t("settings_page.051");
  badge.title = st?.error || badge.textContent;
  const del = document.createElement("button");
  del.type = "button";
  del.className = "prov-del";
  del.innerHTML = TRASH_SMALL_SVG;
  del.dataset.tip = t("settings_page.052");
  del.onclick = async () => {
    if (!await confirmDialog(t("settings_page.053", { p0: mcpSelected }),
        { title: t("settings_page.054"), okText: t("settings_page.055"), danger: true })) return;
    delete mcpCfg.mcpServers[mcpSelected];
    mcpSelected = null;
    renderMcpSettings();
    scheduleMcpSave();
  };
  head.append(name, badge, del);
  card.appendChild(head);

  /* 传输类型: stdio 本地子进程 / http streamable / sse */
  const grid = document.createElement("div");
  grid.className = "prov-grid";
  const typeField = document.createElement("div");
  typeField.className = "prov-field";
  typeField.innerHTML = t("settings_page.056");
  /* 传输类型下拉: 用应用统一的自定义 dd（原生 select 弹层风格不符） */
  const typeSel = document.createElement("button");
  typeSel.type = "button";
  typeSel.className = "dd set-dd mem-cat-dd prov-field-dd";
  typeSel.innerHTML = '<span class="dd-label"></span>' + `<span class="dd-chev"><svg width="9" height="6" viewBox="0 0 9 6" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"><path d="M1 1l3.5 3.5L8 1"/></svg></span>`;
  makeDropdown(typeSel, {
    items: () => [
      { value: "stdio", label: t("settings_page.057") },
      { value: "http", label: t("settings_page.058") },
      { value: "sse", label: t("settings_page.059") },
    ],
    value: transport,
    onChange: v => {
      spec.type = v;
      renderMcpDetail();   // 字段集随类型切换（command/url 二选一）
      scheduleMcpSave();
    },
  });
  typeField.appendChild(typeSel);
  grid.appendChild(typeField);

  const timeoutField = document.createElement("div");
  timeoutField.className = "prov-field";
  timeoutField.innerHTML = t("settings_page.060");
  const timeout = document.createElement("input");
  timeout.type = "number"; timeout.min = "1"; timeout.className = "set-input";
  timeout.value = spec.timeout ?? 60;
  timeout.addEventListener("input", () => {
    const v = parseInt(timeout.value, 10);
    if (Number.isInteger(v) && v > 0) spec.timeout = v;
    scheduleMcpSave();
  });
  timeoutField.appendChild(timeout);
  grid.appendChild(timeoutField);
  card.appendChild(grid);

  if (transport === "stdio") {
    const cmdF = document.createElement("div");
    cmdF.className = "prov-field";
    cmdF.innerHTML = "<label>COMMAND</label>";
    const cmd = document.createElement("input");
    cmd.className = "set-input mono";
    cmd.placeholder = "npx / uvx / python";
    cmd.value = spec.command || "";
    cmd.addEventListener("input", () => { spec.command = cmd.value; scheduleMcpSave(); });
    cmdF.appendChild(cmd);
    card.appendChild(cmdF);

    const argsF = document.createElement("div");
    argsF.className = "prov-field";
    argsF.innerHTML = t("settings_page.061");
    const args = document.createElement("input");
    args.className = "set-input mono";
    args.placeholder = '["-y", "@modelcontextprotocol/server-everything"]';
    args.value = JSON.stringify(spec.args ?? []);
    args.addEventListener("input", () => {
      try {
        const v = JSON.parse(args.value || "[]");
        if (Array.isArray(v)) { spec.args = v; args.classList.remove("invalid"); scheduleMcpSave(); }
        else args.classList.add("invalid");
      } catch { args.classList.add("invalid"); }
    });
    argsF.appendChild(args);
    card.appendChild(argsF);

    const envF = document.createElement("div");
    envF.className = "prov-field";
    envF.innerHTML = t("settings_page.062");
    const env = document.createElement("input");
    env.className = "set-input mono";
    env.placeholder = '{"API_KEY": "${MY_KEY}"}';
    env.value = JSON.stringify(spec.env ?? {});
    env.addEventListener("input", () => {
      try {
        const v = JSON.parse(env.value || "{}");
        if (v && typeof v === "object" && !Array.isArray(v)) {
          spec.env = v; env.classList.remove("invalid"); scheduleMcpSave();
        } else env.classList.add("invalid");
      } catch { env.classList.add("invalid"); }
    });
    envF.appendChild(env);
    card.appendChild(envF);
  } else {
    const urlF = document.createElement("div");
    urlF.className = "prov-field";
    urlF.innerHTML = "<label>URL</label>";
    const url = document.createElement("input");
    url.className = "set-input mono";
    url.placeholder = "http://localhost:3000/mcp";
    url.value = spec.url || "";
    url.addEventListener("input", () => { spec.url = url.value; scheduleMcpSave(); });
    urlF.appendChild(url);
    card.appendChild(urlF);

    const hdF = document.createElement("div");
    hdF.className = "prov-field";
    hdF.innerHTML = t("settings_page.063");
    const hd = document.createElement("input");
    hd.className = "set-input mono";
    hd.placeholder = '{"Authorization": "Bearer ${TOKEN}"}';
    hd.value = JSON.stringify(spec.headers ?? {});
    hd.addEventListener("input", () => {
      try {
        const v = JSON.parse(hd.value || "{}");
        if (v && typeof v === "object" && !Array.isArray(v)) {
          spec.headers = v; hd.classList.remove("invalid"); scheduleMcpSave();
        } else hd.classList.add("invalid");
      } catch { hd.classList.add("invalid"); }
    });
    hdF.appendChild(hd);
    card.appendChild(hdF);
  }

  /* 连接失败原因就地显示（列表圆点 title 里也有, 这里给完整信息） */
  if (st?.status === "failed" && st.error) {
    const errLine = document.createElement("div");
    errLine.className = "mcp-error-line";
    errLine.textContent = st.error;
    card.appendChild(errLine);
  }
  wrap.appendChild(card);
}
function renderMcpSettings() {
  if (!$("mcp-detail")) return;
  const names = Object.keys(mcpCfg.mcpServers);
  if (mcpSelected == null || !names.includes(mcpSelected)) mcpSelected = names[0] ?? null;
  mcpDd.setItems(mcpOptions(), mcpSelected);
  renderMcpDetail();
}
$("btn-add-mcp").onclick = () => {
  const key = mcpKeyFor("new-server");
  mcpCfg.mcpServers[key] = { type: "stdio", command: "" };
  mcpSelected = key;
  renderMcpSettings();
  const name = $("mcp-detail").querySelector(".prov-name");
  if (name) { name.focus(); name.select(); }
  scheduleMcpSave();   // 新增即保存; 缺 command 时红字提示, 填好自动补存
};
$("btn-mcp-reload").onclick = async () => {
  // 有未保存编辑先强制落盘再重连——静默丢弃会让用户以为改好了,
  // 重连却跑在旧配置上（实测踩过: 改完参数点重连, 改动全丢）
  if (mcpDirty) await persistMcpServers();
  if (mcpSaveTimer) {   // 落盘被校验拦下(红字提示)时不再继续, 保留现场
    toast(t("settings_page.064"));
    return;
  }
  mcpStatus(t("settings_page.065"));
  try {
    const r = await fetch("/api/mcp/reload", { method: "POST" });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || r.status);
    mcpStatuses = d.servers || [];
    mcpStatus(d.servers.every(s => s.status !== "connected")
      ? t("settings_page.066") : t("settings_page.067"));
    renderMcpSettings();
  } catch (e) {
    mcpStatus(t("settings_page.068") + e.message, true);
    toast(t("settings_page.069") + e.message);
  }
};

/* ============================================================
 * 视觉归组: 每节里连续的 .set-row 包进同一张 .set-card 圆角卡片
 * （参考桌面端设置的分块卡片; 动态内容都注入专用容器如 #prov-list,
 *   不会漏包, 故仅在开场做一次）
 * ============================================================ */
document.querySelectorAll("#settings-page .sp-section-body").forEach(body => {
  let card = null;
  [...body.children].forEach(el => {
    if (!el.classList.contains("set-row")) { card = null; return; }
    if (!card) { card = document.createElement("div"); card.className = "set-card"; el.before(card); }
    card.appendChild(el);
  });
});

/* ===================== 远程实例联邦（多实例列表 + 健康状态）=====================
 * 参考桌面端 servers 管理: 列表 + 增删改 + 即时测试 + 状态点轮询。
 * token 绝不回传页面: 列表只回 has_token; 编辑时令牌留空仅当地址未变
 * 才由服务端沿用旧值(地址变更强制重填, 防旧凭据发给新主机)。 */
let remoteInstancesCache = [];
let remoteEditingId = null;      // null = 新增模式
let remoteEditorOpen = false;
let remotePollTimer = null;
let remotePollBusy = false;

function remoteStatus(msg, isErr) {
  const el = $("remote-save-status");
  if (!el) return;
  el.textContent = msg || "";
  el.classList.toggle("err", !!isErr);
}

function remoteHealthKey(state) {
  if (state === "healthy") return "settings_page.remote.019";
  if (state === "unauthorized") return "settings_page.remote.020";
  if (state === "unreachable") return "settings_page.remote.021";
  return "settings_page.remote.022";
}

function remoteStateOf(inst) {
  return (inst && inst.health && inst.health.state) || "unknown";
}

function remoteActionBtn(text, act, inst, onClick, extraClass) {
  const b = document.createElement("button");
  b.type = "button";
  b.className = "remote-act" + (extraClass ? " " + extraClass : "");
  b.dataset.act = act;
  b.dataset.id = inst ? inst.id : "";
  b.textContent = text;
  b.onclick = onClick;
  return b;
}

function renderRemoteList() {
  const list = $("remote-list");
  const empty = $("remote-empty");
  if (!list) return;
  if (empty) empty.style.display = remoteInstancesCache.length ? "none" : "";
  list.innerHTML = "";
  for (const inst of remoteInstancesCache) {
    const state = remoteStateOf(inst);
    const label = t(remoteHealthKey(state));
    const row = document.createElement("div");
    row.className = "remote-item-row";
    row.dataset.id = inst.id;

    const dot = document.createElement("span");
    dot.className = "remote-dot " + state;
    dot.title = label;
    dot.setAttribute("aria-label", label);

    const main = document.createElement("div");
    main.className = "remote-item-main";
    const name = document.createElement("div");
    name.className = "remote-item-name";
    name.textContent = inst.name || inst.url;
    const url = document.createElement("div");
    url.className = "remote-item-url";
    url.textContent = inst.url;
    main.appendChild(name);
    main.appendChild(url);

    const status = document.createElement("span");
    status.className = "remote-item-status"
      + (state === "healthy" ? " ok" : (state === "unauthorized" || state === "unreachable" ? " bad" : ""));
    status.textContent = label;

    const acts = document.createElement("div");
    acts.className = "remote-item-actions";
    acts.appendChild(remoteActionBtn(t("settings_page.remote.025"), "retry", inst,
      ev => { ev.stopPropagation(); retryRemoteInstance(inst.id, ev.currentTarget); }));
    acts.appendChild(remoteActionBtn(t("settings_page.remote.024"), "edit", inst,
      ev => { ev.stopPropagation(); openRemoteEditor(inst); }));
    acts.appendChild(remoteActionBtn(t("settings_page.remote.023"), "remove", inst,
      ev => { ev.stopPropagation(); removeRemoteInstance(inst); }, "danger"));

    row.appendChild(dot);
    row.appendChild(main);
    row.appendChild(status);
    row.appendChild(acts);
    list.appendChild(row);
  }
}

function openRemoteEditor(inst) {
  remoteEditorOpen = true;
  remoteEditingId = inst ? inst.id : null;
  const editor = $("remote-editor");
  if (editor) editor.style.display = "";
  $("remote-name").value = inst ? (inst.name || "") : "";
  $("remote-url").value = inst ? (inst.url || "") : "";
  const tokenEl = $("remote-token");
  tokenEl.value = "";
  tokenEl.placeholder = inst
    ? t("settings_page.remote.013")
    : t("settings_page.remote.004");
  const cancelBtn = $("btn-remote-cancel");
  if (cancelBtn) cancelBtn.style.display = "";
  remoteStatus("");
  try { $("remote-url").focus(); } catch (e) { }
}

function closeRemoteEditor() {
  remoteEditorOpen = false;
  remoteEditingId = null;
  const editor = $("remote-editor");
  if (editor) editor.style.display = "none";
  $("remote-name").value = "";
  $("remote-url").value = "";
  $("remote-token").value = "";
  remoteStatus("");
}

async function loadRemoteInstances() {
  try {
    const r = await fetch("/api/remote-instances");
    if (!r.ok) return;
    const d = await r.json();
    remoteInstancesCache = Array.isArray(d.instances) ? d.instances : [];
    renderRemoteList();
    if (remoteEditorOpen && remoteEditingId) {
      const cur = remoteInstancesCache.find(x => x.id === remoteEditingId);
      if (cur) {
        $("remote-token").placeholder = t("settings_page.remote.013");
      } else if (!remoteInstancesCache.some(x => x.id === remoteEditingId)) {
        closeRemoteEditor();
      }
    }
  } catch (e) { /* 静默: 设置页其余部分不受影响 */ }
}

async function saveRemoteInstance() {
  const name = $("remote-name").value.trim();
  const url = $("remote-url").value.trim();
  const token = $("remote-token").value.trim();
  const btn = $("btn-remote-save");
  if (btn) btn.disabled = true;
  remoteStatus(t("settings_page.remote.030"));
  try {
    const editing = remoteEditorOpen && remoteEditingId;
    const resp = await fetch(
      editing ? "/api/remote-instances/" + encodeURIComponent(remoteEditingId)
              : "/api/remote-instances",
      {
        method: editing ? "PUT" : "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name, url, token })
      });
    const d = await resp.json().catch(() => ({}));
    if (resp.ok && d.ok) {
      closeRemoteEditor();
      await loadRemoteInstances();
      if (typeof toast === "function") toast(t("settings_page.remote.026"));
      if (typeof loadSessions === "function") loadSessions();
    } else {
      remoteStatus(d.detail || String(resp.status), true);
    }
  } catch (e) {
    remoteStatus(String(e), true);
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function testRemoteInstance() {
  const btn = $("btn-remote-test");
  if (btn) btn.disabled = true;
  remoteStatus(t("settings_page.remote.005") + "…");
  try {
    const body = {
      url: $("remote-url").value.trim(),
      token: $("remote-token").value.trim()
    };
    if (remoteEditorOpen && remoteEditingId) body.instance_id = remoteEditingId;
    const r = await fetch("/api/remote-instances/test", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body)
    });
    const d = await r.json().catch(() => ({}));
    remoteStatus(d.detail || String(r.status), !d.ok || !r.ok);
  } catch (e) {
    remoteStatus(String(e), true);
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function retryRemoteInstance(id, btn) {
  if (btn) btn.disabled = true;
  try {
    const r = await fetch("/api/remote-instances/" + encodeURIComponent(id) + "/test", {
      method: "POST"
    });
    const d = await r.json().catch(() => ({}));
    if (r.ok) {
      const inst = remoteInstancesCache.find(x => x.id === id);
      if (inst) {
        inst.health = Object.assign({}, inst.health || {}, {
          state: d.state || "unknown", status: d.status,
          latency_ms: d.latency_ms, checked_at: Date.now() / 1000
        });
        renderRemoteList();
      }
      if (!d.ok && d.detail && typeof toast === "function") toast(d.detail);
    } else if (d.detail && typeof toast === "function") {
      toast(d.detail);
    }
  } catch (e) {
    if (typeof toast === "function") toast(String(e));
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function removeRemoteInstance(inst) {
  if (typeof confirmDialog === "function") {
    const ok = await confirmDialog(t("settings_page.remote.029", { p0: inst.name || inst.url }), {
      title: t("settings_page.remote.023"),
      okText: t("settings_page.remote.023"),
      danger: true
    });
    if (!ok) return;
  }
  try {
    const r = await fetch("/api/remote-instances/" + encodeURIComponent(inst.id), { method: "DELETE" });
    if (!r.ok) {
      const d = await r.json().catch(() => ({}));
      if (typeof toast === "function") toast(d.detail || String(r.status));
      return;
    }
    if (remoteEditingId === inst.id) closeRemoteEditor();
    await loadRemoteInstances();
    if (typeof loadSessions === "function") loadSessions();
    if (typeof toast === "function") toast(t("settings_page.remote.011"));
  } catch (e) {
    if (typeof toast === "function") toast(String(e));
  }
}

function startRemotePoll() {
  if (remotePollTimer) return;
  remotePollTimer = setInterval(async () => {
    const modal = $("settings-modal");
    if (!modal || !modal.classList.contains("open")) return;
    const sec = document.querySelector('.sp-section-body[data-section="remote"]');
    if (sec && sec.style.display === "none") return;
    if (remotePollBusy) return;
    remotePollBusy = true;
    try { await loadRemoteInstances(); } finally { remotePollBusy = false; }
  }, 4000);
}

function stopRemotePoll() {
  if (remotePollTimer) { clearInterval(remotePollTimer); remotePollTimer = null; }
}

{
  const addBtn = $("btn-remote-add");
  if (addBtn) addBtn.onclick = () => openRemoteEditor(null);
  const cancelBtn = $("btn-remote-cancel");
  if (cancelBtn) cancelBtn.onclick = closeRemoteEditor;
  const testBtn = $("btn-remote-test");
  if (testBtn) testBtn.onclick = testRemoteInstance;
  const saveBtn = $("btn-remote-save");
  if (saveBtn) saveBtn.onclick = saveRemoteInstance;
  for (const id of ["remote-name", "remote-url", "remote-token"]) {
    const el = $(id);
    if (el) el.addEventListener("input", () => remoteStatus(""));
  }
}

function openSettings() {  themeDd.setValue(themePref());   // 每次打开回显当前值
  $("fs-ui-input").value = String(fsUiPref());
  $("fs-code-input").value = String(fsChatPref());
  applyBgBrightness();   // 回显当前值并同步滑轨 --val 填充（含边界推导）
  syncAccentInput();  // 迭代次数: 未加载过(服务端值未知)时留空给 placeholder 兜底, 已知则回显
  if (state.serverMaxIter != null) $("set-max-iter").value = String(state.serverMaxIter);
  syncBrowserVisibilityControls();   // 浏览器可见性: 回显状态值, 未加载过给安全默认
  loadBrowserStatus();               // 浏览器工具运行时状态（失败静默）
  loadSearchStatus();                // 全文搜索: 分词器 + 索引状态（失败静默）
  loadProviders().then(renderProviderSettings);   // 拉取供应商配置并渲染
  loadMcpServers().then(renderMcpSettings);       // 拉取 MCP 配置与连接状态并渲染
  loadRemoteInstances();                         // 远程实例列表 + 健康状态（失败静默）
  startRemotePoll();                             // 设置页打开期间轮询健康状态
  renderAllowlistSettings();                      // 拉取命令白名单并渲染
  renderDenylistSettings();                       // 拒绝清单
  renderSensitivePathsSettings();                 // 用户敏感路径
  loadSkills();                                   // 拉取已装技能并渲染
  skillStatus("");                                // 清掉上次的安装状态
  loadMemories();                                 // 拉取记忆并渲染
  $("settings-modal").classList.add("open");
  const cur = document.querySelector("#settings-modal .nav-item.on")
    || document.querySelector("#settings-modal .nav-item");
  if (cur) syncSettingsSection(cur);   // 回显当前节 + 标题（语言切换后重取词）
}
function closeSettings() {
  stopRemotePoll();
  $("settings-modal").classList.remove("open");
  $("input").focus();
}
document.querySelectorAll(".js-open-settings").forEach(b => { b.onclick = openSettings; });
$("btn-settings-close").onclick = closeSettings;
/* 点遮罩空白处关闭（mousedown 判定, 防止从弹窗内拖选到外部时误关） */
$("settings-modal").addEventListener("mousedown", ev => {
  if (ev.target === ev.currentTarget) closeSettings();
});
