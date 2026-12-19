# aulos 打包成 exe 指南

## 一键打包

```cmd
build-exe.cmd            REM 默认: Tauri 壳
build-exe.cmd tauri      REM 同上, 显式指定
build-exe.cmd electron   REM Electron 壳 (NSIS 安装包 + portable 免安装版)
build-exe.cmd both       REM 两种都打
```

两种壳共用同一条后端流水线：装 PyInstaller → 把 `server.py` 冻结成
`build\server\aulos-server\` 目录（onedir：目录里是 `aulos-server.exe` + `_internal\`，
`static/` 已打入），之后按目标分别走 Tauri 或 electron-builder。产物统一在 `dist\`。

> **onedir（不是 onefile）**：启动时不需要把整个归档解到临时目录，也少一个
> bootloader 父进程——启动更快、内存峰值更低、退出不留子进程。代价是后端从单个
> exe 变成一个目录，安装包/资源映射都按目录处理（构建脚本已配好）。

> **浏览器工具默认不打包**：需要 `browser_*` 工具时先 `set AULOS_BUNDLE_BROWSER=1`
> （macOS/Linux: `AULOS_BUNDLE_BROWSER=1`）再跑打包脚本。默认包不含 playwright
> driver，体积小约 100MB；此时调用浏览器工具会返回明确的"本构建未包含"提示。

### Tauri（默认）

| 文件 | 说明 |
|---|---|
| `aulos_0.1.0_x64-setup.exe` | NSIS 安装包（当前用户安装, 可选安装目录） |

技术栈：**Tauri 2 壳（Rust + 系统 WebView2）+ PyInstaller 冻结的 Python 后端**。
启动时 Tauri 拉起 `resources\server\aulos-server.exe`（默认监听 127.0.0.1:8000），
WebView2 窗口加载本地服务；如果 8000 端口已有 aulos 在跑则直接复用，不重复拉进程。

### Electron（`electron` / `both` 参数）

| 文件 | 说明 |
|---|---|
| `aulos Setup 0.1.0.exe` | NSIS 安装包 |
| `aulos 0.1.0.exe` | portable 免安装版，双击即用 |

技术栈：**Electron 壳（自带 Chromium）+ 同一个冻结后端**（electron-builder 经
`extraResources` 自动把 `build\server` 打进安装包）。运行行为与 Tauri 版一致：
端口探测/复用、令牌门禁、单实例都由 `electron/main.js` 提供。
需要 Rust 工具链的只有 Tauri 目标；Electron 目标只依赖 Node.js。
体积较大（~130MB+），但不需要系统 WebView2。

> 项目已从 Electron 迁移到 Tauri（安装包从 ~133MB 降到 ~28MB），Tauri 仍是默认目标。
> Electron 壳保留为可选项：`build-exe.cmd electron` 即可启用，无需清理相关文件。

## 端口自动避让

8000 端口常被其他程序抢占（**C-Lodop 云打印服务默认占 8000/18000**，装了它的电脑
最容易撞上）。因此后端绑定失败会自动尝试 8010–8019，并把最终端口写入
`~/.aulos/port`；桌面壳读取该文件动态访问，无需人工干预。想固定端口可给后端传
`--port` 参数或设置 `AULOS_PORT` 环境变量。

## 桌面端的浏览器测试工具（可选）

`browser_navigate` / `browser_snapshot` / `browser_click` / `browser_type` /
`browser_console` 等浏览器工具由 Playwright 驱动 headless Chromium，让 Agent
能实际操作 Web 系统做功能测试。Playwright 不是基础依赖（`pyproject.toml` 的
`browser` extra），默认安装/打包**不包含**它：

- **默认构建**：不含 driver，后端体积小约 100MB。第一次调用浏览器工具会
  提示未安装；打开 设置 → 行为 → 浏览器工具，点「安装浏览器支持」即可从
  PyPI 下载官方 wheel（约 40MB，含 driver）解压到
  `~/.aulos/browser_runtime`，无需重新打包。装好后可直接用本机 Chrome/Edge
  运行；没有本机 Chromium 渠道时，可再点「安装 Chromium 内核」下载
  Playwright 自带 Chromium（约 130MB）。不需要时点同一行的「卸载」即可删除
  运行时（约 90MB；下次启动会顺带清掉被 DLL 占用而暂时改名的残留目录）。
  Chromium 内核缓存会保留，因为它可能被其它 Playwright 安装共用。
- **需要离线/开箱即用的构建**：
  ```cmd
  set AULOS_BUNDLE_BROWSER=1
  build-exe.cmd
  ```
  （macOS/Linux 用 `AULOS_BUNDLE_BROWSER=1 ./scripts/build-xxx-tauri.sh`。）
  这样会把 Playwright driver（`--collect-all playwright`，约 100MB）收进包，
  无需 `playwright install`。启动渠道自动回退 chromium → 本机 Chrome →
  本机 Edge（Win10/11 必有 Edge，等效零额外下载）；`AULOS_BROWSER_CHANNEL`
  环境变量可强制指定渠道。
- **源码运行**：`uv sync --extra browser` 然后 `playwright install chromium`。

## 分发给别人时要带的配置

不需要带任何配置文件。拿到 exe 的人首次打开会进入**初始化页**，填入 API Key
（和可选的接口地址）即可；配置保存在 `C:\Users\<用户名>\.aulos\settings.json`。

会话记录、多 agent 存档同样存于 `~/.aulos\`，与 exe 安装位置无关，升级覆盖安装不丢数据。

**运行前提**：Windows 10/11 自带 WebView2 运行时（Tauri 渲染层）。极少数精简系统
可能没有，安装包会引导安装，或从微软官网下载 WebView2 Runtime。

## 运行前提：Git for Windows（工具执行器 / 中文编码）

**启动时强校验**：CLI 与后端服务启动都会检测 Git Bash，检测不到就拒绝启动
（CLI 打印说明后退出；桌面端后端退出时把原因写入 `~/.aulos/startup-error.log`，
启动成功会自动删除该文件）。安装 [Git for Windows](https://git-scm.com/download/win)
后重启即可，默认选项、无需配置。

为什么强依赖 Git Bash：MSYS2 的 coreutils（cat/grep/ls）对文件内容字节直通，
UTF-8 不经转码；PowerShell 5.1 的 cmdlet 会按 ANSI(GBK) 转码，读 UTF-8 源码
必乱。选壳顺序（`tools._git_bash_candidates`）：

1. `AULOS_BASH_HOME` 环境变量指向的目录（预留的打包/定制入口）
2. `~/.aulos/git-bash/bin/bash.exe`（预留的内置副本位置）
3. 系统安装的 Git for Windows（从 `git.exe` 推导根目录）← 绝大多数机器走这里
4. PATH 里的 bash（排除 System32 的 WSL 启动器）
5. 都没有才退回 PowerShell——但正常情况下启动门禁已经把这条路挡住了

## 各部分职责

| 文件 | 作用 |
|---|---|
| `build-exe.cmd` | 一键打包入口：装 PyInstaller → 冻结后端 → 按目标走 Tauri 或 Electron 打包 |
| `scripts/make-latest.js` | 生成自动更新清单 `dist\latest.json`（版本号 + .sig 签名内容 + 下载直链） |
| `scripts/publish.cmd` | 发布一个版本：校验在最新 main 上 → 打 `v<版本>` tag 推送（触发 CI 三平台构建发 Release）→ 本地兜底上传 |
| `build/server/aulos-server/` | PyInstaller onedir 产物（中间产物）：`aulos-server.exe` + `_internal\` |
| `src-tauri/tauri.conf.json` | Tauri 配置：窗口、NSIS 打包、后端 exe 经 `bundle.resources` 进安装包 |
| `src-tauri/src/main.rs` | 桌面壳主体：探活/拉后端/整树杀、令牌门禁、单实例、外部链接转系统浏览器、自动更新命令 |
| `src-tauri/icons/icon.ico` | 应用图标（由 `static/icon.png` 转制，256px PNG 直嵌 ICO） |
| `src-tauri/server/` | 打包前从 `build/server/aulos-server/` 整个目录镜像来的后端（打包脚本自动做） |

## 自动更新（Tauri 版）

发布新版后，已安装旧版的用户**重启应用**即可收到更新提示：启动时静默检查
GitHub Release 上的更新清单，发现新版本 → 标题栏版本号出现红点 + toast 提示 →
点击版本号弹更新框（版本号/更新说明/进度条）→「立即更新」应用内下载并自动
运行安装包（NSIS passive 模式，无交互）→ 重启进入新版。数据都在 `~/.aulos/`，
更新不丢配置与会话。

### 更新链路

```
build-exe.cmd tauri <版本>          ← .tauri\aulos.key 签名, 产出 .exe + .exe.sig
  └─ node scripts\make-latest.js   ← 生成 dist\latest.json（签名内容 + 下载直链）
scripts\publish.cmd <版本> "说明"    ← 校验 main 已同步 → 打 v<版本> tag 推送 → CI 三平台构建并自动发 Release
                                        ↓
用户端应用启动 → 读 releases/latest/download/latest.json
  → 比对版本 → 校验 minisign 签名 → 下载 → 校验 → NSIS 静默装 → 重启
```

### 签名密钥（重要）

- 私钥 `.tauri/aulos.key`（已 gitignore，**绝不能提交、不能丢**）；公钥已烤进
  `tauri.conf.json` 的 `plugins.updater.pubkey`，升级包必须持私钥签名，否则用户端
  拒绝安装（防篡改，无法关闭）。
- 丢了私钥 = 已发布的老用户收不到自动更新，只能官网重下，且必须换公钥重发一版。
- 打包时 `build-exe.cmd` 自动把私钥注入 `TAURI_SIGNING_PRIVATE_KEY`；CI 环境改为
  设置该环境变量即可。无密钥也能打包，但产物没有 `.sig`，无法作为更新目标。

### 发布清单（每次发版）

main 是保护分支，**版本号改动也要走 PR**，发版必须在合并后的最新 main 上打 tag：

1. `git checkout main && git pull origin main`（开工先同步）
2. `git checkout -b feature/release-x.y.z`，然后 `build-exe.cmd tauri <新版本>`
   （同步版本号到四处配置文件；可顺便本地构建自测）
3. 推分支 → 发 PR → 协作者 Approve → **Squash and merge**
4. `git checkout main && git pull origin main`（拿到合并结果——tag 必须打在这上面）
5. `scripts\publish.cmd <版本> "更新说明"`（需要 gh CLI 并已 `gh auth login`）：
   脚本校验「在 main 且与 origin/main 一致」→ 打 `v<版本>` tag 并推送 → CI（release.yml）
   三平台构建、自动创建 Release；本地 `dist\` 三件套齐全时脚本会立即上传 Windows 包
   （`Aulos_<版本>_x64-setup.exe`、同名 `.sig`、`latest.json`），CI 稍后归一化全部资产
6. 盯进度：`gh run list --workflow Release --limit 1`；完成后 `gh release view v<版本>`
7. 资产名是约定：tag 必须 `v<版本>`、安装包名不能改——`latest.json` 里的直链靠它定位

> 脚本会拒绝两种情况：不在 main 或落后于 origin/main 时打 tag；覆盖已存在的 tag
> （`-f` 已移除——tag 与 Release 一一对应，发布了就不可变）。真要作废一个误推的
> tag：删 Release → 删远端 tag → **换新版本号**重发，不要复用旧版本号。

### 实现位置

| 侧 | 文件 | 内容 |
|---|---|---|
| Rust | `src-tauri/src/main.rs` | `check_update` / `install_update`（后台下载）/ `apply_update`（安装重启）/ `update_status` 四个命令 + `window.aulosDesktopUpdater` 桥 |
| 壳配置 | `tauri.conf.json` | `bundle.createUpdaterArtifacts` + `plugins.updater`（公钥/端点/passive 安装） |
| 前端 | `static/desktop.js`（UPD 段） | 启动静默检查、徽标红点、更新弹窗、全局进度轮询、标题栏进度 pill、设置→关于节 |
| 进度 | 轮询 `update_status` | 下载进度经静态原子量传递（不用插件事件——远端页面事件 ACL 不可靠） |

### 两阶段下载/安装协议

更新拆成「下载」与「安装」两个命令，中间可断开（后台下载）：

1. `install_update`：只下载。Rust 后台任务逐块拉包并验签，进度写 `DL_*` 原子量；
   命令立即返回，用户可关弹窗继续使用应用。失败时 `PENDING_UPDATE` 留有 clone，
   前端直接重试本命令即可（无需重新检查）。
2. `update_status.phase`：`0` 空闲 / `1` 下载中 / `2` 安装进行中 / `3` 下载失败 /
   `4` 已下载待安装（包暂存内存 `PENDING_INSTALL`，约百 MB）。
3. `apply_update`：用户确认后消费 `PENDING_INSTALL` 拉起 NSIS 安装器（passive）→
   壳重启到新版本。失败时包放回可重试。中途退出应用则丢弃已下载包，下次重新检查。

入口：标题栏版本徽标 / 更新 pill（下载中=查看进度，就绪=点击安装，失败=点击重试）/
设置 → 关于（版本号 + 检查更新按钮 + 状态行）。浏览器（无壳）模式下关于节只显示
版本，更新按钮隐藏。

更新检查失败的常见原因看 `~/.aulos/boot.log` 的 `[updater]` 段：无网/清单 404
（还没发过版）/签名不匹配（私钥换过）。

 |

## 常见问题

- **启动弹「Python 后端在 30 秒内未能就绪」**：一般是 8000–8019 端口全被占用，或后端
  进程启动即崩（查看 `~/.aulos/` 下的日志）。按提示关闭占用端口的程序后重试。
  机器没装 Git 时后端也会拒绝启动，具体原因看 `~/.aulos/startup-error.log`；
  装 [Git for Windows](https://git-scm.com/download/win) 后重启即可。
- **端口**：默认 8000，被占自动避让 8010–8019（实际端口见 `~/.aulos/port`）；
  可用 `--port` 参数或 `AULOS_PORT` 环境变量固定。
- **杀毒软件误报**：PyInstaller 产物偶有误报（onedir 已比 onefile 少很多），必要时对
  exe 做代码签名，或把安装目录加入白名单。
- **改了前端代码要重新打包吗**：要。`static/` 是打进展物内部的，不是运行时从磁盘读的。
