// tests/web/settings-scrim.test.js — 设置弹窗压暗主界面
//
// 背景(2026-12-16 用户反馈): 设置是"透明拦截层 + 居中卡片", 打开后主界面
// 亮度不变, 注意力散在聊天区。压暗层不能直接铺在 #settings-modal 上:
// 云母模式下设置卡是透明的(裸云母语言), 拦截层铺暗色会连卡片一起压暗,
// 卡内 --text-2 次要文字落在浅色云母上对比度掉到不可读。
// 方案: 压暗层做成卡片自身的 100vmax 零模糊外阴影, 只落在卡片之外,
// 两种材质下卡片区都保持原亮度。
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const CSS = fs.readFileSync(path.join(__dirname, "..", "..", "static", "app.css"), "utf-8");

// 行首锚定: #settings-page 还出现在 :root[data-bg="1"] #settings-page 等派生规则里
function block(selector) {
  const m = CSS.match(new RegExp("\\n  " + selector + " \\{([\\s\\S]*?)\\n  \\}"));
  assert.ok(m, selector + " 规则存在");
  return m[1];
}

test("压暗层由设置卡的外阴影铺满视口(主题令牌, 非硬编码色)", () => {
  const body = block("#settings-page");
  assert.match(body, /0 0 0 100vmax var\(--overlay\)/,
    "必须有 100vmax 零模糊外阴影, 颜色走 var(--overlay) 跟随深浅主题");
  // 阴影按书写顺序绘制: 浮起阴影在前, 压暗层在后, 否则浮起阴影被压暗层盖掉
  assert.match(body, /box-shadow:\s*var\(--shadow-pop\),\s*0 0 0 100vmax var\(--overlay\)/,
    "浮起阴影必须写在压暗层之前");
});

test("拦截层自身不加实底/模糊(云母透明卡片不能被一起压暗)", () => {
  const body = block("#settings-modal");
  assert.doesNotMatch(body, /(^|\n)\s*background\s*:/,
    "#settings-modal 不能有 background: 云母模式卡片透明, 实底会连带压暗卡内文字");
  assert.doesNotMatch(body, /backdrop-filter/,
    "#settings-modal 不能加 backdrop-filter: 云母模式下 blur 会把窗口内容搅成脏雾");
});

test("云母模式下设置卡仍为透明(阴影方案的前提)", () => {
  // 若哪天把云母卡片改成实底, 压暗层就可以换回常规全屏遮罩;
  // 这条断言固定住"当前必须靠卡片外阴影"的决策依据
  assert.match(CSS, /:root\[data-mica="1"\] #settings-page,\s*\n\s*:root\[data-mica="1"\] #onboarding-page \{ background: transparent; \}/,
    "云母模式设置卡保持透明, 压暗层只能落在卡片之外");
});

test("标题栏随设置弹窗一起压暗(打开时降到拦截层之下, 由同一层外阴影盖住)", () => {
  // 标题栏平时 z 900 在浮层之上(拖拽/窗口按钮优先), 卡片外阴影够不到它 ——
  // 用户反馈"你没包括标题栏"。做法不是再铺一层暗色, 而是打开设置时把标题栏降到
  // 弹窗(300)之下, 让同一条 100vmax 外阴影连标题栏一起盖住: 全窗一层暗, 无接缝。
  const modal = block("#settings-modal");
  const mz = modal.match(/z-index:\s*(\d+)/);
  assert.ok(mz, "#settings-modal 有 z-index");
  const tm = CSS.match(/body:has\(#settings-modal\.open\) #titlebar \{ z-index: (\d+); \}/);
  assert.ok(tm, "设置打开时标题栏要降 z-index");
  assert.ok(Number(tm[1]) < Number(mz[1]), "标题栏必须落在弹窗之下, 外阴影才盖得到它");
  // 拦截层从标题栏下沿起铺: 标题栏那条带子不在遮罩里, 拖拽/窗口按钮照旧
  assert.match(modal, /inset:\s*34px 0 0/, "拦截层顶边让开 34px 标题栏");
  // 不再给标题栏单铺暗层: 那层的下边缘在 125%/150% 缩放下落在半个设备像素上, 会出横线
  assert.doesNotMatch(CSS, /#titlebar::after/, "不能给标题栏单独叠暗层(会产生 1px 接缝线)");
});
