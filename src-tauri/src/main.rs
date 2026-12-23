// aulos 桌面壳（Tauri 版）, 对齐 electron/main.js 的全部行为:
//   1. 令牌: 与后端共享 ~/.aulos/token, 打开页面时经 ?token= 传入（index.html 里种成 cookie）
//   2. 端口: 开发态读 ~/.aulos/port（缺省 8000, 避让 8010–8019）; 发布态读
//      ~/.aulos/release-port（缺省 18080, 避让 18090–18099, 以 --port/--port-file
//      显式传给后端）——不与开发/测试后端常占的 8000 撞车, 两种形态可同时存活
//   3. 探活: GET /api/ping 须 200 且 body 含 "aulos"（8000 被 C-Lodop 等抢占时不能误判为就绪）
//   4. 复用: 已有 aulos 服务在跑 → 直接连, 不拉进程、退出时不杀
//   5. 拉起: 打包态用冻结后端（resources/server/aulos-server.exe, cwd=~/.aulos）,
//            开发态用 .venv 的 python server.py; 退出整树杀
//   6. 前端: 窗口加载本地服务; 注入 window.aulosDesktop 标记 + aulosPickFolder 原生选文件夹桥;
//            外部链接转交系统浏览器
//   7. 诊断: 后端输出与壳侧启动步骤追加写 ~/.aulos/boot.log; 后端提前退出立即报错
//            （带退出码）而非干等超时; 首启探活窗 60s（杀软首扫 + onefile 解压很慢）
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::io::{BufRead, BufReader, Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicU8, AtomicU64, Ordering};
use std::sync::{LazyLock, Mutex, OnceLock};
use std::time::{Duration, Instant};

use tauri::{AppHandle, Manager, RunEvent, WindowEvent, WebviewUrl, WebviewWindowBuilder};
use tauri_plugin_opener::OpenerExt;

// ==== i18n (spec §6): UI 文案语言跟随 ~/.aulos/settings.json; boot_log 日志保持中文 ====
static LANG_EN: LazyLock<bool> = LazyLock::new(|| {
    let home = std::env::var_os("HOME")
        .or_else(|| std::env::var_os("USERPROFILE"))
        .map(std::path::PathBuf::from)
        .unwrap_or_default();
    let path = home.join(".aulos").join("settings.json");
    std::fs::read_to_string(path).ok()
        .and_then(|s| serde_json::from_str::<serde_json::Value>(&s).ok())
        .and_then(|v| v.get("language").and_then(|l| l.as_str()).map(|l| l == "en"))
        .unwrap_or(false)
});

// ==== 开机动画开关: settings.json 的 bootAnim(布尔, 缺省 true)。
// 关闭时 loading 页以 ?boot=min 打开 → 极简 spinner 而非品牌动画。
// 缺文件/解析失败/值非布尔一律按开（动画是缺省体验, 与后端口径一致） ====
static BOOT_ANIM_OFF: LazyLock<bool> = LazyLock::new(|| {
    let home = std::env::var_os("HOME")
        .or_else(|| std::env::var_os("USERPROFILE"))
        .map(std::path::PathBuf::from)
        .unwrap_or_default();
    let path = home.join(".aulos").join("settings.json");
    std::fs::read_to_string(path).ok()
        .and_then(|s| serde_json::from_str::<serde_json::Value>(&s).ok())
        .and_then(|v| v.get("bootAnim").and_then(|b| b.as_bool()))
        .map(|on| !on)
        .unwrap_or(false)
});

// ==== 外观偏好镜像: settings.json 的 appearance 对象(主界面防抖镜像写入)。
// loading 页(tauri.localhost)与主界面(127.0.0.1:port)的 localStorage 互相
// 独立——主题/语言/云母/强调色跨源必须经 settings.json 中转, 壳在此读出
// 并注入 loading 页(缺键/损坏 → "{}", 页面回退自身 localStorage 与缺省值) ====
static APPEARANCE_JSON: LazyLock<String> = LazyLock::new(|| {
    let home = std::env::var_os("HOME")
        .or_else(|| std::env::var_os("USERPROFILE"))
        .map(std::path::PathBuf::from)
        .unwrap_or_default();
    let path = home.join(".aulos").join("settings.json");
    std::fs::read_to_string(path).ok()
        .and_then(|s| serde_json::from_str::<serde_json::Value>(&s).ok())
        .and_then(|v| v.get("appearance").cloned())
        .filter(|a| a.is_object())
        .and_then(|a| serde_json::to_string(&a).ok())
        .unwrap_or_else(|| "{}".to_string())
});

// ==== 自定义开机动画视频: aulosboot:// 协议读取 ~/.aulos/appearance/ 下的
// boot-anim.mp4|webm（后端未起时 loading 页就要拿到视频, 只能壳侧供）。
// 页面经 <video src="aulosboot://boot-anim.mp4"> 探测: 200=有自定义动画,
// 404=用内置 CSS 动画。Windows 上 origin 表现为 http://aulosboot.localhost ====
fn boot_anim_video_response(request: http::Request<Vec<u8>>) -> http::Response<Vec<u8>> {
    // 路径仅认固定文件名, 不拼接用户输入（无路径穿越面）
    let name = request.uri().path().trim_start_matches('/');
    // 用户上传的应用图标: loading 页 logo 优先用它(后端未起, /api/icon 不可达),
    // 404 时页面回退出厂 icon-256.png。magic bytes 判型(扩展名一律 .png 落盘)
    if name == "user-icon" {
        let home = std::env::var_os("HOME")
            .or_else(|| std::env::var_os("USERPROFILE"))
            .map(std::path::PathBuf::from)
            .unwrap_or_default();
        let path = home.join(".aulos").join("appearance").join("icon.png");
        return match std::fs::read(&path) {
            Ok(bytes) => {
                // 服务端落盘前已校验 PNG/JPEG/WebP, 这里按 magic bytes 复核 mime
                let mime = if bytes.starts_with(b"\x89PNG") {
                    "image/png"
                } else if bytes.starts_with(&[0xFF, 0xD8, 0xFF]) {
                    "image/jpeg"
                } else if bytes.starts_with(b"RIFF") {
                    "image/webp"
                } else {
                    return http::Response::builder()
                        .status(http::StatusCode::NOT_FOUND)
                        .body(Vec::new())
                        .unwrap();
                };
                http::Response::builder()
                    .header(http::header::CONTENT_TYPE, mime)
                    .header(http::header::CACHE_CONTROL, "no-cache")
                    .header(http::header::ACCESS_CONTROL_ALLOW_ORIGIN, "*")
                    .body(bytes)
                    .unwrap()
            }
            Err(_) => http::Response::builder()
                .status(http::StatusCode::NOT_FOUND)
                .body(Vec::new())
                .unwrap(),
        };
    }
    let (path, mime) = match name {
        "boot-anim.mp4" => ("boot-anim.mp4", "video/mp4"),
        "boot-anim.webm" => ("boot-anim.webm", "video/webm"),
        _ => {
            return http::Response::builder()
                .status(http::StatusCode::NOT_FOUND)
                .body(Vec::new())
                .unwrap();
        }
    };
    let home = std::env::var_os("HOME")
        .or_else(|| std::env::var_os("USERPROFILE"))
        .map(std::path::PathBuf::from)
        .unwrap_or_default();
    match std::fs::read(home.join(".aulos").join("appearance").join(path)) {
        Ok(bytes) => http::Response::builder()
            .header(http::header::CONTENT_TYPE, mime)
            .header(http::header::CACHE_CONTROL, "no-cache")
            // <video> 跨源播放需要 CORS 头（Windows 上 origin 是 http://tauri.localhost）
            .header(http::header::ACCESS_CONTROL_ALLOW_ORIGIN, "*")
            .body(bytes)
            .unwrap(),
        Err(_) => http::Response::builder()
            .status(http::StatusCode::NOT_FOUND)
            .body(Vec::new())
            .unwrap(),
    }
}

/// UI 文案双语选择: zh_en("中文", "English")
fn zh_en(zh: &str, en: &str) -> String {
    if *LANG_EN { en.to_string() } else { zh.to_string() }
}

/// 本壳拉起的后端子进程; None = 复用外部已运行的服务（退出时不杀）
static CHILD: LazyLock<Mutex<Option<Child>>> = LazyLock::new(|| Mutex::new(None));

// ---------- ~/.aulos/{token,port} ----------

fn data_dir() -> PathBuf {
    let home = std::env::var_os("USERPROFILE")
        .or_else(|| std::env::var_os("HOME"))
        .map(PathBuf::from)
        .expect("no home dir");
    home.join(".aulos")
}

fn read_trim(path: &PathBuf) -> Option<String> {
    std::fs::read_to_string(path)
        .ok()
        .map(|s| s.trim().to_string())
}

/// 连接门禁令牌: 不存在则生成 64 位 hex（与 Electron 壳同规格, 双壳可共用同一后端）
fn ensure_token() -> String {
    let file = data_dir().join("token");
    if let Some(t) = read_trim(&file) {
        if !t.is_empty() {
            return t;
        }
    }
    let t = random_hex32();
    let _ = std::fs::create_dir_all(data_dir());
    let _ = std::fs::write(&file, &t);
    t
}

fn random_hex32() -> String {
    #[cfg(windows)]
    {
        use std::ffi::c_void;
        #[link(name = "bcrypt")]
        extern "system" {
            fn BCryptGenRandom(
                halgorithm: *mut c_void,
                pbbuffer: *mut u8,
                cbbuffer: u32,
                dwflags: u32,
            ) -> i32;
        }
        let mut buf = [0u8; 32];
        let ok = unsafe { BCryptGenRandom(std::ptr::null_mut(), buf.as_mut_ptr(), 32, 0x2) };
        if ok == 0 {
            return buf.iter().map(|b| format!("{b:02x}")).collect();
        }
    }
    // 兜底: 时间熵 + 进程号（几乎不会走到）
    let t = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default()
        .as_nanos();
    format!("{t:032x}{:016x}deadbeefdeadbeef", std::process::id() as u128,)[..64].to_string()
}

/// 发布态判定: 后端 sidecar 随包分发在资源目录的 resources/server/ 下。
/// 发布态与开发态用不同的缺省端口/端口文件（见 port_file），互不抢占。
///
/// 资源目录解析: 各平台布局不同（Windows NSIS=安装目录; Linux
/// AppImage=$APPDIR/usr/lib/<产品名>; macOS=.app/Contents/Resources）,
/// 手工 current_exe 拼路径只在 NSIS 成立——AppImage 上解析失败会误入
/// 开发态拉 python, 实测 (Ubuntu 24.04)。此处用 setup 阶段从 AppHandle
/// 拿到的 resource_dir (Tauri 负责各平台正确性) 作为首选候选。
static RESOURCE_DIR: OnceLock<Option<PathBuf>> = OnceLock::new();

fn set_resource_dir(app: &AppHandle) {
    let dir = app.path().resource_dir().ok();
    boot_log(
        "shell",
        &format!(
            "resource_dir = {}",
            dir.as_ref()
                .map(|d| d.display().to_string())
                .unwrap_or_else(|| zh_en("(解析失败)", "(parse failed)")),
        ),
    );
    let _ = RESOURCE_DIR.set(dir);
}

/// 剥掉 AppImage/linuxdeploy 注入的媒体环境污染 (仅 Linux 编译进二进制):
/// - 删除 GST_PLUGIN_SYSTEM_PATH(_1_0) / GI_TYPELIB_PATH (指向 APPDIR 内
///   不存在的插件/typelib 目录, 系统插件扫描因此一无所获)。
///
/// 刻意不动 LD_LIBRARY_PATH: APPDIR 挂载目录里除了旧版 libgstreamer, 还有
/// WebKitWebProcess/WebKitNetworkProcess 运行必需的捆绑库 (libicudata 等)
/// —— 剥掉挂载条目会让 WebKit 辅助进程加载失败, 整窗空白, 比"音乐卡死"
/// 更糟 (v4.0.6 实测回归)。旧版 libgstreamer 遮蔽导致的音频不可用, 由前端
/// 播放前的静音探测拦截 (music.js), 降级为"电台停用"而非卡死/空白。
#[cfg(target_os = "linux")]
fn sanitize_media_env() {
    for var in [
        "GST_PLUGIN_SYSTEM_PATH",
        "GST_PLUGIN_SYSTEM_PATH_1_0",
        "GI_TYPELIB_PATH",
    ] {
        std::env::remove_var(var);
    }
}

/// tao 的 cursor_position 只在 X11 后端下有真实值——纯 Wayland 恒返回
/// (0,0), 命中测试无意义。apply_linux_gdk_backend 启动时按会话类型回填;
/// 非 Linux 平台不设置, 读取处 unwrap_or(true) 视为可查。
static CURSOR_TRACKABLE: OnceLock<bool> = OnceLock::new();

/// Linux 显示兼容: 两件事都在 main() 最前处理 (GTK/WebKit 初始化之前)。
/// ① DMABUF 渲染器: WebKitGTK 2.42+ 默认的 DMABUF 渲染路径在 VMware 等
///    无 3D 加速的虚拟机里失效——窗口停留在过期帧 (loading 页), 而页面
///    网络活动一切正常, Ubuntu 24.04 实测。恒设
///    WEBKIT_DISABLE_DMABUF_RENDERER=1 回退非 DMABUF 渲染路径; 文本
///    应用观感无差, 用户显式设置过该变量则尊重。
/// ② Wayland 会话下桌宠的两个问题: 置顶失效 (被其他窗口遮挡) 与拖不动 ——
/// Wayland 协议不允许客户端置顶/编程挪窗, GTK 的 set_keep_above 与
/// gtk_window_move 在原生 Wayland 后端上是空操作。检测到 Wayland 且有
/// XWayland (DISPLAY 存在) 时强制 GDK_BACKEND=x11 走 XWayland, 恢复 X11
/// 语义; 三种不强制/退出的情形都写 boot.log 留痕:
///   - AULOS_GDK_BACKEND 已显式设置: 尊重用户选择 (含 =wayland 回原生
///     Wayland, 代价是桌宠可能被遮挡、拖不动);
///   - Wayland 但无 DISPLAY: 无 XWayland 的纯 Wayland, 保应用至少能启动;
///   - 非 Wayland 会话 (X11): 现状即正确。
/// 必须在 main() 最前、任何 gtk 初始化之前调用 (GTK 读 GDK_BACKEND 的
/// 时机在 gdk 初始化)。

#[cfg(target_os = "linux")]
fn apply_linux_gdk_backend() {
    // ① DMABUF 渲染器回退 (见函数文档): 仅虚拟机内生效——真机硬件的
    //    默认 GPU 渲染路径流畅, 无差别回退反而造成窗口拖动拖影 (软件
    //    渲染 + 虚拟显卡的固有代价)。systemd-detect-virt 缺失或报
    //    "none" 视为真机, 保留默认路径。
    if std::env::var_os("WEBKIT_DISABLE_DMABUF_RENDERER").is_none() {
        let in_vm = std::process::Command::new("systemd-detect-virt")
            .output()
            .map(|o| o.status.success() && !o.stdout.is_empty())
            .unwrap_or(false);
        if in_vm {
            std::env::set_var("WEBKIT_DISABLE_DMABUF_RENDERER", "1");
            boot_log(
                "shell",
                "虚拟机环境: 已设 WEBKIT_DISABLE_DMABUF_RENDERER=1 (防窗口停帧; 窗口拖动在无 3D 加速的 VM 里可能有拖影)",
            );
        }
    }
    // ② Wayland 桌宠置顶/拖动
    let on_wayland = std::env::var_os("WAYLAND_DISPLAY").is_some()
        || std::env::var("XDG_SESSION_TYPE")
            .map(|t| t.eq_ignore_ascii_case("wayland"))
            .unwrap_or(false);
    if !on_wayland {
        let _ = CURSOR_TRACKABLE.set(true);
        boot_log("shell", "非 Wayland 会话: 不调整 GDK_BACKEND");
        return;
    }
    if let Some(backend) = std::env::var_os("AULOS_GDK_BACKEND") {
        // 用户显式指定后端: 只有 x11 系才有全局光标坐标可查
        let trackable = backend.to_string_lossy().contains("x11");
        let _ = CURSOR_TRACKABLE.set(trackable);
        boot_log(
            "shell",
            "AULOS_GDK_BACKEND 已显式设置: 不调整 GDK_BACKEND (桌宠置顶/拖动在原生 Wayland 下受限)",
        );
        return;
    }
    if std::env::var_os("DISPLAY").is_none() {
        let _ = CURSOR_TRACKABLE.set(false);
        boot_log(
            "shell",
            "Wayland 会话且无 XWayland (无 DISPLAY): 不强制 GDK_BACKEND, 保应用启动; 桌宠置顶/拖动将受限",
        );
        return;
    }
    std::env::set_var("GDK_BACKEND", "x11");
    let _ = CURSOR_TRACKABLE.set(true);
    boot_log(
        "shell",
        "Wayland 会话: 已设 GDK_BACKEND=x11 走 XWayland (恢复桌宠置顶/拖动; 启动前 export AULOS_GDK_BACKEND=wayland 可回原生 Wayland)",
    );
}

fn sidecar_exe() -> Option<PathBuf> {
    let mut candidates: Vec<PathBuf> = Vec::new();
    if let Some(base) = RESOURCE_DIR.get().and_then(|o| o.as_ref()) {
        candidates.push(base.join("resources/server/aulos-server.exe"));
    }
    if let Ok(exe) = std::env::current_exe() {
        // 兜底: exe 同级的 resources/server/（NSIS 布局; 亦覆盖 setup 前
        // 极早期调用 resource_dir 未初始化的窗口期）
        if let Some(d) = exe.parent() {
            candidates.push(d.join("resources/server/aulos-server.exe"));
        }
    }
    candidates.into_iter().find(|p| p.exists())
}

fn release_mode() -> bool {
    sidecar_exe().is_some()
}

fn default_port() -> u16 {
    if release_mode() { 18080 } else { 8000 }
}

fn port_file() -> PathBuf {
    data_dir().join(if release_mode() { "release-port" } else { "port" })
}

fn read_port() -> u16 {
    // 开发旁路: AULOS_PORT 显式指定时优先——dev 壳与正式版后端隔离
    // (与 server.py 读的同名变量同义), 不旁路会复用 release-port 的
    // 正式版后端, 连带的静态资源也是打包时的旧版
    if let Ok(s) = std::env::var("AULOS_PORT") {
        if let Ok(p) = s.trim().parse::<u16>() {
            if p > 0 {
                return p;
            }
        }
    }
    read_trim(&port_file())
        .and_then(|s| s.parse::<u16>().ok())
        .filter(|p| *p > 0)
        .unwrap_or_else(default_port)
}

// ---------- 探活 ----------

/// GET /api/ping: 200 且 body 含 "aulos" 才算就绪。
/// 不能只看连接成功: 8000 可能被 C-Lodop 等服务抢占, 它们对任何路径都回自己的页面。
fn ping_server(port: u16, token: &str, timeout: Duration) -> bool {
    // connect 也要封顶: 冷启动时 release-port 文件往往还留着上次的端口,
    // 该端口已无监听者, 但部分 Windows 防火墙/安全软件下阻塞 connect 要
    // 等 ~2s 才失败——正好卡在拉起后端之前。本地监听者 150ms 足够握手。
    let addr = SocketAddr::from(([127, 0, 0, 1], port));
    let Ok(stream) = TcpStream::connect_timeout(&addr, Duration::from_millis(150)) else {
        return false;
    };
    let mut stream = stream;
    let _ = stream.set_read_timeout(Some(timeout));
    let _ = stream.set_write_timeout(Some(timeout));
    let req = format!(
        "GET /api/ping HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\nx-aulos-token: {token}\r\n\r\n"
    );
    if stream.write_all(req.as_bytes()).is_err() {
        return false;
    }
    let mut buf = Vec::new();
    let _ = stream.read_to_end(&mut buf);
    if buf.is_empty() {
        return false;
    }
    let text = String::from_utf8_lossy(&buf);
    let Some((head, body)) = text.split_once("\r\n\r\n") else {
        return false;
    };
    head.starts_with("HTTP/") && head.contains(" 200 ") && body.contains("aulos")
}

// ---------- 拉起后端 ----------

/// 启动诊断日志: 打包态没有控制台, 后端 stdout/stderr 此前只进 eprint（= 蒸发）,
/// 用户只能看到"30 秒未就绪"的兜底弹窗, 真实死因（杀软拦截/缺文件/端口占用）无从定位。
/// 壳侧关键步骤与后端输出都追加到 ~/.aulos/boot.log, 追加式以保留最近几次启动记录。
fn boot_log_path() -> PathBuf {
    data_dir().join("boot.log")
}

static BOOT_LOG: LazyLock<Mutex<Option<std::fs::File>>> = LazyLock::new(|| {
    let _ = std::fs::create_dir_all(data_dir());
    Mutex::new(
        std::fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(boot_log_path())
            .ok(),
    )
});

/// UTC 时间戳, 专供 boot.log。不引第三方时间库, civil 算法（Howard Hinnant）直接算。
fn utc_now_string() -> String {
    let secs = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs();
    fmt_utc(secs)
}

fn fmt_utc(secs: u64) -> String {
    let (h, m, s) = ((secs / 3600) % 24, (secs % 3600) / 60, secs % 60);
    let z = (secs / 86400) as i64 + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
    let mut y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let mth = if mp < 10 { mp + 3 } else { mp - 9 };
    if mth <= 2 {
        y += 1;
    }
    format!("{y:04}-{mth:02}-{d:02} {h:02}:{m:02}:{s:02} UTC")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn utc_epoch为零() {
        assert_eq!(fmt_utc(0), "1970-01-01 00:00:00 UTC");
    }

    #[test]
    fn utc_已知时刻() {
        // 2026-09-20 00:00:00 UTC = 20716 天 × 86400
        assert_eq!(fmt_utc(20_716 * 86_400), "2026-09-20 00:00:00 UTC");
        // 闰年日: 2024-02-29 12:00:00 UTC
        assert_eq!(fmt_utc(1_709_208_000), "2024-02-29 12:00:00 UTC");
    }

    /// 防回归: BRIDGE_JS 是 raw string, 若有人把换行写成字面 `\n`, 注入的
    /// JS 顶层会出现反斜杠 → 整段脚本语法错误 → 桌面桥(aulosDesktop/
    /// aulosPickFolder/更新/桌宠桥)全军覆没, 设置页"关于"静默显示
    /// "浏览器运行"。唯一允许的转义是 cookie 解析正则里的 `\s`, 其余
    /// 反斜杠一律不允许。
    #[test]
    fn bridge_js_不得含字面反斜杠() {
        let code = BRIDGE_JS.to_string();
        assert!(code.contains("(() => {"), "BRIDGE_JS 应为可执行 JS");
        let rest = code.replace("\\s", "");
        assert!(
            !rest.contains('\\'),
            "BRIDGE_JS 内含 {:#?} 处的字面反斜杠\n注: 注入脚本发生顶层语法错误时, 设置页关于栏会显示\"浏览器运行\"",
            rest.find('\\'),
        );
        assert!(code.lines().count() > 50, "BRIDGE_JS 应为多行实际换行");
    }
}

fn boot_log(tag: &str, line: &str) {
    if let Ok(mut f) = BOOT_LOG.lock() {
        if let Some(f) = f.as_mut() {
            let _ = writeln!(f, "[{}][{tag}] {}", utc_now_string(), line);
        }
    }
}

/// 后端输出转发到控制台（调试可见, 对齐 Electron 壳的 [server] 前缀行为）+ boot.log
fn drain_output(mut pipe: impl BufRead + Send + 'static) {
    std::thread::spawn(move || {
        let mut line = String::new();
        loop {
            line.clear();
            match pipe.read_line(&mut line) {
                Ok(0) | Err(_) => break,
                Ok(_) => {
                    eprint!("[server] {line}");
                    boot_log("server", line.trim_end());
                }
            }
        }
    });
}

fn spawn_backend(program: PathBuf, args: Vec<String>, cwd: PathBuf) -> Result<Child, String> {
    let mut cmd = Command::new(&program);
    cmd.args(&args)
        .current_dir(&cwd)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    }
    let mut child = cmd.spawn().map_err(|e| {
        let msg = zh_en(
            &format!("启动后端 {} 失败: {e}\n发布版常见原因: 杀毒软件已隔离 resources\\\\server\\aulos-server.exe, 或安装目录缺少该文件。", program.display()),
            &format!("Failed to start backend {}: {e}\nCommon causes in release builds: the antivirus quarantined resources\\\\server\\aulos-server.exe, or the file is missing from the install directory.", program.display()),
        );
        boot_log("shell", &msg);
        msg
    })?;
    if let Some(out) = child.stdout.take() {
        drain_output(BufReader::new(out));
    }
    if let Some(err) = child.stderr.take() {
        drain_output(BufReader::new(err));
    }
    Ok(child)
}

fn start_server() -> Result<Child, String> {
    // 打包态: 冻结后端随包分发在 <exe>\resources\\\\server\; cwd 指向 ~/.aulos（.env/会话/配置在那里）
    if let Some(exe_path) = sidecar_exe() {
        let _ = std::fs::create_dir_all(data_dir());
        boot_log("shell", &format!("打包态: 拉起冻结后端 {}", exe_path.display()));
        // --parent-pid: 后端内置看门狗, 壳死亡(含崩溃/被强杀)时后端立刻退出,
        // 端口随之释放——ExitRequested 清理只覆盖正常退出路径。
        // --port/--port-file: 发布版固定用 18080 段（写 release-port 文件）,
        // 不与开发/测试后端常占的 8000 撞车, 两种形态可同时存活
        return spawn_backend(
            exe_path,
            vec![
                "--port".to_string(),
                // AULOS_PORT 旁路时透传给后端, 保证壳探活/导航与后端监听一致
                // (否则壳连 AULOS_PORT、后端监听 default_port, 永远错位)
                read_port().to_string(),
                "--port-file".to_string(),
                port_file().to_string_lossy().to_string(),
                "--parent-pid".to_string(),
                std::process::id().to_string(),
            ],
            data_dir(),
        );
    }
    // 开发态: 项目 .venv 的 python 跑 server.py。
    // 兼容三种启动: cargo run（cwd=src-tauri）、项目根跑 target 下的 exe、任意目录启动
    let cwd = std::env::current_dir().map_err(|e| e.to_string())?;
    let exe_dir = std::env::current_exe()
        .ok()
        .and_then(|e| e.parent().map(|d| d.to_path_buf()));
    let mut root = cwd.join("..");
    let candidates = std::iter::once(cwd.join(".."))
        .chain(std::iter::once(cwd.clone()))
        .chain(exe_dir.map(|d| d.join("../../..")).into_iter());
    for cand in candidates {
        if cand.join("server.py").exists() {
            root = cand;
            break;
        }
    }
    // venv 的 python 路径: Windows=Scripts/python.exe, POSIX=bin/python
    #[cfg(windows)]
    let venv = root.join(".venv/Scripts/python.exe");
    #[cfg(not(windows))]
    let venv = root.join(".venv/bin/python");
    let python = if venv.exists() {
        venv
    } else {
        PathBuf::from("python")
    };
    boot_log(
        "shell",
        &format!(
            "开发态: {} {}（无 .venv 时回落 PATH 里的 python, 找不到会 spawn 失败）",
            python.display(),
            root.join("server.py").display()
        ),
    );
    spawn_backend(
        python,
        vec![
            root.join("server.py").to_string_lossy().to_string(),
            "--parent-pid".to_string(),
            std::process::id().to_string(),
        ],
        root,
    )
}

/// 工具执行（bash 等）会产生 python 的子进程, Windows 上必须整树杀
fn kill_tree(pid: u32) {
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        let _ = Command::new("taskkill")
            .args(["/pid", &pid.to_string(), "/T", "/F"])
            .creation_flags(0x0800_0000) // CREATE_NO_WINDOW
            .status();
    }
    #[cfg(not(windows))]
    {
        let _ = Command::new("kill").arg(pid.to_string()).status();
    }
}

// ---------- 自动更新（tauri-plugin-updater） ----------

/// 检查到的待安装更新; install_update 消费后置 None（复用 CHILD 的静态模式）。
/// Update 非 Clone, 装进 Option 整体替换; INSTALLED 标记防止双击按钮二连装。
static PENDING_UPDATE: LazyLock<Mutex<Option<tauri_plugin_updater::Update>>> =
    LazyLock::new(|| Mutex::new(None));
static INSTALL_STARTED: LazyLock<Mutex<bool>> = LazyLock::new(|| Mutex::new(false));
/// 已下载待安装的更新包（后台下载的产物）。Update.clone() 留在队列里是为了
/// install(bytes) 需要元数据（extract_path/安装器参数）; 字节是包本体。
/// apply_update 消费; 失败放回可重试。
static PENDING_INSTALL: LazyLock<
    Mutex<Option<(tauri_plugin_updater::Update, Vec<u8>)>>,
> = LazyLock::new(|| Mutex::new(None));

/// 下载进度: install_update 的回调线程写入, update_status 由前端轮询读取。
/// phase: 0=空闲 1=下载中 2=下载完成 3=下载失败 4=已下载待安装(apply_update 消费)
static DL_PHASE: AtomicU8 = AtomicU8::new(0);
static DL_RECEIVED: AtomicU64 = AtomicU64::new(0);
static DL_TOTAL: AtomicU64 = AtomicU64::new(0);

/// 检查更新: 有无更新都正常返回（has_update 区分）, 网络失败返回 Err。
#[tauri::command]
async fn check_update(app: AppHandle) -> Result<serde_json::Value, String> {
    use tauri_plugin_updater::UpdaterExt;
    let current = app.package_info().version.to_string();
    boot_log("updater", &format!("检查更新（当前 {current}）"));
    let update = app
        .updater()
        .map_err(|e| {
            boot_log("updater", &format!("ERROR: updater 未就绪: {e}"));
            zh_en("更新器未就绪: ", "Updater not ready: ") + &e.to_string()
        })?
        .check()
        .await;
    match update {
        Ok(Some(update)) => {
            boot_log("updater", &format!("发现新版本 {}", update.version));
            *PENDING_UPDATE.lock().unwrap() = Some(update);
            Ok(serde_json::json!({
                "hasUpdate": true,
                "currentVersion": current,
                "version": PENDING_UPDATE.lock().unwrap().as_ref().map(|u| u.version.clone()),
                "notes": PENDING_UPDATE.lock().unwrap().as_ref().map(|u| u.body.clone()).flatten(),
            }))
        }
        Ok(None) => {
            boot_log("updater", "已是最新版本");
            *PENDING_UPDATE.lock().unwrap() = None;
            Ok(serde_json::json!({ "hasUpdate": false, "currentVersion": current }))
        }
        Err(e) => {
            boot_log("updater", &format!("ERROR: {e}"));
            Err(zh_en("检查更新失败: ", "Update check failed: ") + &e.to_string())
        }
    }
}

/// 开始后台下载: 下载在后台线程推进（进度写 DL_* 原子量, 前端轮询
/// update_status）, 期间用户可正常使用应用; 完成后 DL_PHASE=4（已下载待
/// 安装）, 由前端调 apply_update 拉起 NSIS 安装器（passive 模式）——旧进程
/// 退出、新版本启动, 后端子进程由 --parent-pid 看门狗随壳退出。
/// 失败时 PENDING_UPDATE 里留有 clone, 前端可直接重试（无需重新 check）。
#[tauri::command]
async fn install_update(_app: AppHandle) -> Result<(), String> {
    let update = {
        let mut pending = PENDING_UPDATE.lock().unwrap();
        let Some(update) = pending.take() else {
            return Err(zh_en("没有待安装的更新（请先检查更新）", "No update pending install (check for updates first)"));
        };
        // clone 留底: 下载失败重试不需要重新 check（Update: Clone）
        *pending = Some(update.clone());
        update
    };
    {
        let mut started = INSTALL_STARTED.lock().unwrap();
        if *started {
            return Err(zh_en("更新已在进行中", "An update is already in progress"));
        }
        *started = true;
    }
    DL_TOTAL.store(0, Ordering::SeqCst);
    DL_RECEIVED.store(0, Ordering::SeqCst);
    DL_PHASE.store(1, Ordering::SeqCst);
    boot_log("updater", "开始后台下载更新");
    // download 只取字节并验签, 不安装——放 tauri 异步运行时的独立任务里跑,
    // 命令立刻返回, 用户继续用应用; 进度靠前端轮询 DL_*
    tauri::async_runtime::spawn(async move {
        let result = update
            .download(
                |chunk, total| {
                    if let Some(t) = total {
                        DL_TOTAL.store(t as u64, Ordering::SeqCst);
                    }
                    DL_RECEIVED.fetch_add(chunk as u64, Ordering::SeqCst);
                },
                || boot_log("updater", "下载完成（已验签）"),
            )
            .await;
        match result {
            Ok(bytes) => {
                *PENDING_INSTALL.lock().unwrap() = Some((update, bytes));
                DL_PHASE.store(4, Ordering::SeqCst);
                boot_log("updater", "更新包就绪, 等待用户确认安装");
            }
            Err(e) => {
                boot_log("updater", &format!("ERROR: 下载失败: {e}"));
                DL_PHASE.store(3, Ordering::SeqCst);
                *INSTALL_STARTED.lock().unwrap() = false;
            }
        }
    });
    Ok(())
}

/// 安装已下载的更新包: 消费 PENDING_INSTALL → 拉起 NSIS 安装器 → 重启。
/// 失败时包放回 PENDING_INSTALL（DL_PHASE 保持 4）, 前端可重试。
#[tauri::command]
async fn apply_update(app: AppHandle) -> Result<(), String> {
    let Some((update, bytes)) = PENDING_INSTALL.lock().unwrap().take() else {
        return Err(zh_en("没有已下载的更新包（请先下载）", "No downloaded update package (download first)"));
    };
    DL_PHASE.store(2, Ordering::SeqCst);
    boot_log("updater", "拉起安装器");
    // install 在阻塞线程跑（写注册表/落盘安装器）, 不占异步运行时
    let r = tauri::async_runtime::spawn_blocking(move || update.install(bytes)).await;
    match r {
        Ok(Ok(())) => {
            boot_log("updater", "更新安装完成, 重启应用");
            // restart 请求退出后本进程很快终止, 其后的 Ok(()) 实际不可达;
            // 返回值仅为满足签名。
            #[allow(unreachable_code)]
            {
                let _ = app.restart();
                Ok(())
            }
        }
        Ok(Err(e)) => {
            boot_log("updater", &format!("ERROR: 安装失败: {e}"));
            DL_PHASE.store(4, Ordering::SeqCst);
            Err(zh_en("安装失败: ", "Install failed: ") + &e.to_string())
        }
        Err(e) => {
            boot_log("updater", &format!("ERROR: 安装任务失败: {e}"));
            DL_PHASE.store(4, Ordering::SeqCst);
            Err(zh_en("安装任务失败: ", "Install task failed: ") + &e.to_string())
        }
    }
}

/// 前端轮询的进度快照
#[tauri::command]
fn update_status() -> serde_json::Value {
    serde_json::json!({
        "phase": DL_PHASE.load(Ordering::SeqCst),
        "received": DL_RECEIVED.load(Ordering::SeqCst),
        "total": DL_TOTAL.load(Ordering::SeqCst),
    })
}

// ---------- 对话框 ----------

fn error_box(title: &str, text: &str) {
    #[cfg(windows)]
    {
        use std::iter::once;
        use std::os::windows::ffi::OsStrExt;
        fn wide(s: &str) -> Vec<u16> {
            std::ffi::OsStr::new(s)
                .encode_wide()
                .chain(once(0))
                .collect()
        }
        #[link(name = "user32")]
        extern "system" {
            fn MessageBoxW(hwnd: isize, text: *const u16, caption: *const u16, utype: u32) -> i32;
        }
        unsafe {
            MessageBoxW(0, wide(text).as_ptr(), wide(title).as_ptr(), 0x10);
        }
    }
    #[cfg(not(windows))]
    {
        eprintln!("{title}: {text}");
    }
}

/// pick_folder 链路日志 tag（落 ~/.aulos/boot.log, 打包版无控制台时的可见性兜底）
const PICK_LOG: &str = "pick_folder";

/// 原生"选择文件夹"对话框（前端经 window.aulosPickFolder() 调用）
///
/// 必须是 async + spawn_blocking: 同步命令在主线程执行, 阻塞式 rfd 对话框
/// 会在主线程上等窗口消息——而消息循环正是被它自己卡住的 → 对话框永远
/// 弹不出来, 前端 await 悬死。挪进阻塞线程池后主线程照常泵消息。
///
/// set_parent(主窗口): 打包版 windows_subsystem=windows 没有控制台, 无父窗口的
/// 对话框可能落在桌面层/被主窗口挡住——用户看来就是"点击无反应"。
/// 返回 Result<Option<String>, String>: Ok(None)=用户取消, Err=真实失败。
/// 此前所有失败路径（JoinError/窗口缺失/ACL/IPC）都被折叠成 null, 无从排查。
/// 系统原生桌面通知。WebView2 未实现 Web Notification API——前端的
/// new Notification() 在壳里静默失败, 桌面端的通知统一走这里代发。
/// 不直接用插件自己的 JS 命令: 远程上下文(127.0.0.1 页面)调插件命令
/// 会被 ACL 拒(实测过 plugin:app), 包成应用命令走 capabilities 白名单。
#[tauri::command]
fn notify_desktop(app: AppHandle, title: String, body: String) -> Result<(), String> {
    use tauri_plugin_notification::NotificationExt;
    app.notification()
        .builder()
        .title(title)
        .body(body)
        .show()
        .map_err(|e| e.to_string())
}

/// 读系统剪贴板文本（前端经 window.aulosReadClipboard() 调用, 右键菜单"粘贴"用）。
/// 不直接用插件自己的 JS 命令: 远程上下文(127.0.0.1 页面)调插件命令会被 ACL 拒
/// （同 notify_desktop 的教训）, 包成应用命令走 capabilities 白名单。
/// 没有这个桥, 前端会回退到 navigator.clipboard.readText()——WebView2 对网页读
/// 剪贴板必弹"是否允许"权限窗, 这就是用户看到的粘贴弹窗。
#[tauri::command]
fn read_clipboard_text(app: AppHandle) -> Result<String, String> {
    use tauri_plugin_clipboard_manager::ClipboardExt;
    app.clipboard().read_text().map_err(|e| e.to_string())
}

/// 读系统剪贴板图片（前端经 window.aulosReadClipboardImage() 调用, 右键菜单
/// "粘贴"对纯图片剪贴板——系统截图 Win+Shift+S 等——转附件用）。
/// 有图返回 PNG dataURL, 无图/读取失败一律 Ok(None)（前端据此回退到
/// "剪贴板是空的"提示, 不弹错误）。async: 插件文档明确 read_image 不可在
/// 主线程调用（Linux 下与 WebView 剪贴板互操作可能死锁）, Tauri 的 async
/// 命令跑在独立线程池。包成应用命令而非插件 JS 命令, 理由同上（remote ACL）。
#[tauri::command]
async fn read_clipboard_image(app: AppHandle) -> Result<Option<String>, String> {
    use base64::Engine as _;
    use tauri_plugin_clipboard_manager::ClipboardExt;
    let img = match app.clipboard().read_image() {
        Ok(img) => img,
        Err(e) => {
            // 无图片格式（纯文本剪贴板/空剪贴板）是最常见情形, 不算错误
            boot_log("clipboard", &format!("read_image 无图或失败: {e}"));
            return Ok(None);
        }
    };
    // RGBA 原始像素 → PNG（无损, 尺寸小）→ base64 dataURL 传给渲染层
    let mut png = std::io::Cursor::new(Vec::new());
    use image::ImageEncoder as _;
    image::codecs::png::PngEncoder::new(&mut png)
        .write_image(
            img.rgba().as_ref(),
            img.width(),
            img.height(),
            image::ExtendedColorType::Rgba8,
        )
        .map_err(|e| zh_en("剪贴板图片编码 PNG 失败: ", "Failed to encode clipboard image as PNG: ") + &e.to_string())?;
    Ok(Some(format!(
        "data:image/png;base64,{}",
        base64::engine::general_purpose::STANDARD.encode(png.into_inner())
    )))
}

#[tauri::command]
async fn pick_folder(app: AppHandle) -> Result<Option<String>, String> {
    boot_log(PICK_LOG, "called");
    eprintln!("[pick_folder] called");
    let Some(win) = app.get_webview_window("main") else {
        boot_log(PICK_LOG, "ERROR: main 窗口不存在");
        eprintln!("[pick_folder] ERROR: main window not found");
        return Err(zh_en("主窗口不存在，无法打开选择对话框", "Main window not found; cannot open the picker dialog"));
    };
    // spawn_blocking: rfd 的阻塞式对话框不能跑在主线程——会卡死 UI 消息泵
    let picked = tauri::async_runtime::spawn_blocking(move || {
        rfd::FileDialog::new()
            .set_title(&zh_en("选择文件夹", "Choose a folder"))
            .set_parent(&win)
            .pick_folder()
            .map(|p| p.to_string_lossy().to_string())
    })
    .await
    .map_err(|e| {
        // JoinError（任务 panic/运行时关闭）: 此前被 .ok() 静默折叠成 null
        boot_log(PICK_LOG, &format!("ERROR: 对话框线程失败: {e}"));
        eprintln!("[pick_folder] ERROR: dialog task failed: {e}");
        zh_en("对话框线程失败: ", "Dialog thread failed: ") + &e.to_string()
    })?;
    match picked {
        Some(p) => {
            boot_log(PICK_LOG, &format!("picked: {p}"));
            eprintln!("[pick_folder] picked: {p}");
            Ok(Some(p))
        }
        None => {
            boot_log(PICK_LOG, "cancelled");
            eprintln!("[pick_folder] cancelled");
            Ok(None)
        }
    }
}

/// 摸鱼电台「下载歌曲」: base64 落盘。前端（music.js downloadSong）把
/// 音频 blob 转成 base64 经 window.aulosSaveFile(file_name, data_b64, dir)
/// 传进来; WebView2 不处理导航式下载, 桌面端落盘必须走壳。
/// dir = 设置里的下载文件夹 (musicDownloadDir):
/// - 已配置且目录存在 → **直接写盘, 不弹对话框**（配置了就要言出必行）
/// - 未配置/目录已消失 → 弹原生另存为对话框（未配置时本来就先引导去
///   设置; 目录被删则回退问一次, 对话框默认位置 = 系统下载目录）
/// 返回 Ok(Some(落盘路径)) / Ok(None)=用户取消; 失败 reject（zh_en 双语
/// 错误, 前端 toast 可见）。
#[tauri::command]
async fn save_music_file(
    app: AppHandle,
    file_name: String,
    data_b64: String,
    dir: Option<String>,
) -> Result<Option<String>, String> {
    use base64::Engine as _;
    const SAVE_LOG: &str = "save_music_file";

    let bytes = base64::engine::general_purpose::STANDARD
        .decode(data_b64.as_bytes())
        .map_err(|e| zh_en("音频数据解码失败: ", "Audio data decode failed: ") + &e.to_string())?;

    // 快路径: 配置了有效目录 → 免对话框直写。重名不覆盖: 自动追加 (2)(3)…
    if let Some(d) = dir.as_deref().map(str::trim).filter(|s| !s.is_empty()) {
        let base = std::path::Path::new(d);
        if base.is_dir() {
            let mut target = base.join(&file_name);
            let stem = target.file_stem().and_then(|s| s.to_str()).map(str::to_owned);
            let ext = target.extension().and_then(|s| s.to_str()).map(str::to_owned);
            let mut n = 2usize;
            while target.exists() {
                let name = match (&stem, &ext) {
                    (Some(s), Some(e)) => format!("{s} ({n}).{e}"),
                    (Some(s), None) => format!("{s} ({n})"),
                    _ => format!("audio ({n})"),
                };
                target = base.join(name);
                n += 1;
            }
            std::fs::write(&target, &bytes).map_err(|e| {
                zh_en("写入文件失败: ", "Failed to write file: ") + &e.to_string()
            })?;
            let saved = target.to_string_lossy().to_string();
            boot_log(SAVE_LOG, &format!("saved (no dialog): {saved} ({} bytes)", bytes.len()));
            return Ok(Some(saved));
        }
        boot_log(SAVE_LOG, &format!("dir missing, fallback to dialog: {d}"));
    }

    // 慢路径: 未配置或目录失效 → 原生另存为对话框（默认打开在配置目录,
    // 失效则系统默认位置）。阻塞式对话框不能跑主线程（会卡死 UI 消息泵）。
    let Some(win) = app.get_webview_window("main") else {
        return Err(zh_en("主窗口不存在，无法打开保存对话框", "Main window not found; cannot open the save dialog"));
    };
    let picked = {
        let file_name = file_name.clone();
        let dir2 = dir.clone();
        tauri::async_runtime::spawn_blocking(move || {
            let mut dlg = rfd::FileDialog::new()
                .set_title(&zh_en("保存音频", "Save audio"))
                .set_file_name(&file_name);
            if let Some(d) = dir2.as_deref().map(str::trim).filter(|s| !s.is_empty()) {
                let p = std::path::Path::new(d);
                if p.is_dir() {
                    dlg = dlg.set_directory(p);
                }
            }
            dlg.set_parent(&win)
                .save_file()
                .map(|p| p.to_string_lossy().to_string())
        })
        .await
        .map_err(|e| {
            zh_en("对话框线程失败: ", "Dialog thread failed: ") + &e.to_string()
        })?
    };
    let Some(path) = picked else {
        boot_log(SAVE_LOG, "cancelled");
        return Ok(None);   // 用户取消: 不是错误, 前端按「已取消保存」提示
    };
    std::fs::write(&path, &bytes).map_err(|e| {
        zh_en("写入文件失败: ", "Failed to write file: ") + &e.to_string()
    })?;
    boot_log(SAVE_LOG, &format!("saved: {path} ({} bytes)", bytes.len()));
    Ok(Some(path))
}

// ---------- 自绘标题栏的窗口控制（decorations: false 后自己实现） ----------

/// Win11 系统级云母 (Mica) 材质: DWMWA_SYSTEMBACKDROP_TYPE = DWMSBT_MAINWINDOW。
/// 与 apply_win11_rounding 同一套 DWM API。要求: 窗口本体透明 + WebView 背景透明
/// (apply_desktop_webview_settings 已把 WebView2 底色调成透明)。仅 Win11 22H2+;
/// 老系统调用失败 → 静默留痕 boot.log, 前端保持纯 CSS Fluent 观感。
#[cfg(windows)]
fn apply_win11_mica(win: &tauri::WebviewWindow, on: bool, dark: bool) -> bool {
    use windows::Win32::Graphics::Dwm::{
        DwmSetWindowAttribute, DWMWA_SYSTEMBACKDROP_TYPE, DWMWA_USE_IMMERSIVE_DARK_MODE,
        DWMSBT_MAINWINDOW, DWMSBT_NONE,
    };
    let Ok(hwnd) = win.hwnd() else { return false };
    let backdrop = if on { DWMSBT_MAINWINDOW } else { DWMSBT_NONE }.0 as u32;   // 2=Mica / 0=无
    let hr1 = unsafe {
        DwmSetWindowAttribute(
            windows::Win32::Foundation::HWND(hwnd.0),
            DWMWA_SYSTEMBACKDROP_TYPE,
            &backdrop as *const u32 as *const _,
            std::mem::size_of::<u32>() as u32,
        )
    };
    if let Err(e) = hr1 {
        boot_log("shell", &format!("DWM 云母设置失败(非 Win11 22H2? 由 CSS 兜底): {e}"));
        return false;
    }
    // 深浅跟随: 云母的明暗由应用主题决定（暗色应用配暗云母）
    let dark = dark as u32;
    let hr2 = unsafe {
        DwmSetWindowAttribute(
            windows::Win32::Foundation::HWND(hwnd.0),
            DWMWA_USE_IMMERSIVE_DARK_MODE,
            &dark as *const u32 as *const _,
            std::mem::size_of::<u32>() as u32,
        )
    };
    if let Err(e) = hr2 {
        boot_log("shell", &format!("DWM 云母深浅跟随失败: {e}"));
    }
    true
}

#[cfg(not(windows))]
fn apply_win11_mica(_win: &tauri::WebviewWindow, _on: bool, _dark: bool) -> bool { false }

/// 前端通知云母状态: on=true 打开 DWM 云母(DWMSBT_MAINWINDOW), false 关闭
/// (DWMSBT_NONE)。窗口透明由 builder 期设定(Tauri 2 运行期无 set_transparent,
/// 主窗在 Windows 上常透明; loading/普通风格下页面自带不透明底, 观感不变),
/// 这里只切系统 backdrop——幂等, 深浅主题切换时重申明暗。
/// 返回 true = DWM 已确认开启; 前端凭此才挂 data-mica(非 Win 壳/老系统
/// 返回 false, 前端保持纯 CSS Fluent, 不残留半透明)。
#[tauri::command]
fn set_mica(app: AppHandle, on: bool, dark: bool) -> bool {
    let Some(win) = app.get_webview_window("main") else { return false };
    #[cfg(windows)]
    return apply_win11_mica(&win, on, dark);
    #[cfg(not(windows))]
    let _ = (on, dark);
    #[cfg(not(windows))]
    false
}

/// Win11 原生窗口圆角: DWMWA_WINDOW_CORNER_PREFERENCE = DWMWCP_ROUND。
/// 由 DWM 绘制, 抗锯齿、带系统 1px 边框光晕, 与系统应用一致; 窗口
/// 最大化/贴边时系统自动回方角。Win10 的 DWM 不认识该属性 → 调用
/// 失败(HRESULT 错误), 静默留痕 boot.log, 圆角由前端 CSS clip-path 兜底。
#[cfg(windows)]
fn apply_win11_rounding(win: &tauri::WebviewWindow) {
    use windows::Win32::Graphics::Dwm::{DwmSetWindowAttribute, DWMWA_WINDOW_CORNER_PREFERENCE, DWMWCP_ROUND};
    let Ok(hwnd) = win.hwnd() else { return };
    let pref = DWMWCP_ROUND.0 as u32;
    let hr = unsafe {
        DwmSetWindowAttribute(
            windows::Win32::Foundation::HWND(hwnd.0),
            DWMWA_WINDOW_CORNER_PREFERENCE,
            &pref as *const u32 as *const _,
            std::mem::size_of::<u32>() as u32,
        )
    };
    if let Err(e) = hr {
        boot_log("shell", &format!("DWM 圆角设置失败(非 Win11? 由 CSS 兜底): {e}"));
    }
}

/// 把主窗最大化状态推给前端(html.dataset.max), CSS 圆角据此回方角——
/// Win10 无 DWM 圆角时靠 CSS 裁切, 必须自己跟踪状态; Win11 原生圆角
/// 下推了也无妨(与系统行为重合)。static 去重: Resized 高频触发。
fn push_max_state(win: &tauri::WebviewWindow) {
    static LAST: std::sync::atomic::AtomicU8 = std::sync::atomic::AtomicU8::new(255);
    let max = win.is_maximized().map(|b| b as u8).unwrap_or(0);
    if LAST.swap(max, Ordering::Relaxed) == max {
        return;
    }
    let _ = win.eval(&format!("document.documentElement.dataset.max='{max}'"));
}

#[tauri::command]
fn minimize_main(app: AppHandle) {
    if let Some(win) = app.get_webview_window("main") {
        let _ = win.minimize();
    }
}

#[tauri::command]
fn toggle_maximize_main(app: AppHandle) {
    if let Some(win) = app.get_webview_window("main") {
        let _ = win.is_maximized()
            .map(|max| if max { win.unmaximize() } else { win.maximize() });
        push_max_state(&win);   // 自定义命令路径: 切完立即推(CSS 回方角/复原)
    }
}

#[tauri::command]
fn close_main(app: AppHandle) {
    if let Some(win) = app.get_webview_window("main") {
        let _ = win.close();
    }
}

#[tauri::command]
fn start_drag_main(app: AppHandle) {
    if let Some(win) = app.get_webview_window("main") {
        let _ = win.start_dragging();
    }
}

// ---------- 桌宠悬浮窗（pet） ----------

/// 桌宠悬浮窗基准尺寸（逻辑像素, ×"宠物大小"滑杆倍率）。内容自底向上:
/// 精灵格 208 + 状态行/气泡 ~150(权限气泡带命令, 最坏 4-5 行) - 下沉
/// 重叠 22 + 间距 6 ≈ 342, 留余量取 360——窗口必须装得下最坏内容,
/// 否则长气泡/大倍率时贴边被裁(用户观感即"放大到最大会截断")。
const PET_BASE_W: f64 = 280.0;
const PET_BASE_H: f64 = 360.0;

/// 宠物大小滑杆合法区间（pet.js clampScale 同值）
fn clamp_pet_scale(scale: Option<f64>) -> f64 {
    match scale {
        Some(s) if s.is_finite() => s.clamp(0.5, 2.0),
        _ => 1.0,
    }
}

/// 把窗口整体夹回它所在的显示器。桌宠是无边框透明小窗, 用户可拖到
/// 任意位置, 但创建/改尺寸后必须保证整窗在屏——默认位置(1200,600)
/// 在小屏/高缩放下会把一半窗口开出屏幕外。
fn clamp_pet_into_monitor(win: &tauri::WebviewWindow) {
    let Ok(Some(mon)) = win.current_monitor() else {
        return;
    };
    let (Ok(pos), Ok(size)) = (win.outer_position(), win.inner_size()) else {
        return;
    };
    let sf = win.scale_factor().unwrap_or(1.0);
    let p = pos.to_logical::<f64>(sf);
    let s = size.to_logical::<f64>(sf);
    let msf = mon.scale_factor();
    let mo = mon.position().to_logical::<f64>(msf);
    let ms = mon.size().to_logical::<f64>(msf);
    let x = (p.x.max(mo.x)).min(mo.x + ms.width - s.width).max(mo.x);
    let y = (p.y.max(mo.y)).min(mo.y + ms.height - s.height).max(mo.y);
    let _ = win.set_position(tauri::LogicalPosition::new(x, y));
}

/// pet.html 的完整地址: 后端端口 + token。cb 时间戳与主窗同理,
/// 绕开 WebView2 对同 URL 的启发式缓存（否则改版后可能加载旧页面）。
fn pet_url(token: &str) -> String {
    let cb = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis())
        .unwrap_or(0);
    format!(
        "http://127.0.0.1:{}/pet.html?token={}&cb={}",
        read_port(),
        urlencode(token),
        cb
    )
}

/// 开关桌宠悬浮窗: 没开着则创建——透明 + 无边框 + 置顶 + 不进任务栏,
/// 尺寸只够放下 192x208 的精灵图与其上方的状态行/两行气泡; 已开着则关闭
/// (再点一次桌宠按钮 = 收起)。
/// scale: 宠物大小(0.5–2.0), 主窗设置页滑杆的当前值, 决定开窗尺寸。
/// 必须 async: 同步命令在主线程执行, 而 WebviewWindowBuilder::build()
/// 内部要向主线程派发创建——同步形态自己等自己, 实测整个应用卡死
/// (点了按钮页面无响应)。async 命令跑在异步线程池, 创建正常派发。
#[tauri::command]
async fn open_pet_window(
    app: AppHandle,
    token: String,
    scale: Option<f64>,
) -> Result<(), String> {
    if let Some(win) = app.get_webview_window("pet") {
        let _ = win.close();
        return Ok(());
    }
    let s = clamp_pet_scale(scale);
    let url = pet_url(&token);
    let builder = WebviewWindowBuilder::new(
        &app,
        "pet",
        WebviewUrl::External(url.parse().map_err(|e| zh_en(&format!("桌宠地址非法: {e}"), &format!("Invalid pet URL: {e}")))?),
    )
    .title(&zh_en("Aulos 桌宠", "Aulos Desktop Pet"))
    .decorations(false)
    .always_on_top(true)
    .skip_taskbar(true)
    .resizable(false)
    .shadow(false)
    .inner_size(PET_BASE_W * s, PET_BASE_H * s)   // 基准尺寸 × 宠物大小
    // 右下角附近出生, 用户可拖到任意位置
    .position(1200.0, 600.0)
    .visible(true)
    // 开宠不抢主窗焦点: builder 默认 focused(true), 开出的瞬间会把
    // 主窗压到身后 (Linux 窗管下观感即"主窗口消失")。输入框真正需要
    // 焦点时由 focus_pet 按需 set_focus (IME 跟随), 不差出生这一下
    .focused(false);
    // 透明窗: transparent 方法在 macOS 的 builder 上不存在 (透明走
    // macOSPrivateApi + 配置式窗口), v1 先接受 mac 桌宠带背景
    #[cfg(not(target_os = "macos"))]
    let builder = builder.transparent(true);
    // 悬浮窗自身也需要桥: startDragPet（拖动）/ petClose（双击收起）/
    // setClickThrough（右键穿透）都经 window.aulosDesktopPet 走 IPC
    builder
    .initialization_script(BRIDGE_JS)
    .build()
    .map_err(|e| zh_en("创建桌宠窗口失败: ", "Failed to create the pet window: ") + &e.to_string())?;
    // 默认出生点(1200,600)在大尺寸/小屏组合下可能开出屏幕外, 夹回来
    if let Some(w) = app.get_webview_window("pet") {
        clamp_pet_into_monitor(&w);
        // X11 下 builder 期的 keep-above 在窗口映射 (map) 时存在丢失的时序
        // 问题 (Wayland 走 XWayland 后尤甚)——建好后幂等重申一次;
        // set_always_on_top 对 Windows/macOS 无副作用
        let _ = w.set_always_on_top(true);
        // 环境快照: 真机上显隐再出问题时, 这行 + hit_test 翻转行即可
        // 定位是哪条通道 (事件/轮询/:hover) 在何种环境下失效
        boot_log("pet", &format!(
            "pet window: session={} gdk={} scale={} pos={:?}",
            std::env::var("XDG_SESSION_TYPE").unwrap_or_default(),
            std::env::var("GDK_BACKEND").unwrap_or_default(),
            w.scale_factor().unwrap_or(1.0),
            w.outer_position().map(|p| (p.x, p.y)),
        ));
    }
    Ok(())
}

#[tauri::command]
fn close_pet(app: AppHandle) {
    if let Some(win) = app.get_webview_window("pet") {
        let _ = win.close();
    }
}

/// 按住宠物拖动 = 移动悬浮窗（复用系统级 start_dragging, 与自绘标题栏同源）
#[tauri::command]
fn start_drag_pet(app: AppHandle) {
    if let Some(win) = app.get_webview_window("pet") {
        let _ = win.start_dragging();
    }
}

/// 光标是否悬停在桌宠窗口内: Linux WebKitGTK 的 pointerleave 会丢
/// (程序化挪窗/XWayland 场景), 前端对输入框显隐做轮询纠偏时不依赖
/// 事件投递, 直接以全局光标坐标对窗口矩形做命中测试。
/// 开销: 进程内 IPC + 一次光标坐标查询 + 矩形比较, 合计 <1ms; 前端
/// 500ms 一轮。
/// 必须 async: cursor_position/outer_position/outer_size 都是阻塞式
/// getter (向 GTK 主线程派发并等回包), 同步命令本身在主线程执行会
/// 自己等自己 (open_pet_window 同款教训)。
#[tauri::command]
async fn pet_hit_test(app: AppHandle) -> Result<bool, String> {
    if !CURSOR_TRACKABLE.get().copied().unwrap_or(true) {
        // 纯 Wayland (无 XWayland): tao 的 cursor_position 恒返回 (0,0),
        // 命中测试无意义——报错让前端停轮询, 显隐交回事件通道
        return Err(zh_en("全局光标坐标不可用 (纯 Wayland)", "Global cursor position unavailable (pure Wayland)"));
    }
    let Some(win) = app.get_webview_window("pet") else {
        return Ok(false);
    };
    let cursor = win.cursor_position().map_err(|e| e.to_string())?;
    let pos = win.outer_position().map_err(|e| e.to_string())?;
    let size = win.outer_size().map_err(|e| e.to_string())?;
    // 命中测试: 三者同为物理像素, 直接比较。cursor_position 返回的就
    // 是物理坐标 (tao 内部已按 scale_factor 转换过), 再乘 sf 是双重
    // 缩放——缩放≠1 的屏幕上命中矩形会整体偏移, 光标在宠上判不在、
    // 在左上方 1/sf 倍距离处反而判在。
    let (cx, cy) = (cursor.x, cursor.y);
    // Position 是 i32 / Size 是 u32, 先归一 f64 再算右/下边界
    let (px, py, rw, rh) = (pos.x as f64, pos.y as f64,
                            size.width as f64, size.height as f64);
    let hit = cx >= px && cx < px + rw && cy >= py && cy < py + rh;
    // 打点只在进出翻转时落一行: 前端 500ms 一轮, 逐轮写盘会刷爆
    // boot.log (0=未知, 1=在窗内, 2=窗外)
    let now = if hit { 1 } else { 2 };
    if HIT_TEST_LAST.swap(now, Ordering::Relaxed) != now {
        boot_log("pet", &format!(
            "hit_test: cursor=({cx:.0},{cy:.0}) rect=({px:.0},{py:.0} {rw:.0}x{rh:.0}) -> {hit}",
        ));
    }
    Ok(hit)
}

/// pet_hit_test 上次命中状态 (打点降频用)
static HIT_TEST_LAST: AtomicU8 = AtomicU8::new(0);

/// 鼠标穿透开关: 右键开启后点宠物以外的区域都落到下层窗口;
/// 恢复靠主窗的召唤按钮（open_pet_window 会先关穿透）
#[tauri::command]
fn set_pet_click_through(app: AppHandle, ignore: bool) {
    if let Some(win) = app.get_webview_window("pet") {
        let _ = win.set_ignore_cursor_events(ignore);
    }
}

/// 把桌宠窗带到前台并聚焦: 悬浮输入框获得焦点时调用。透明置顶小窗
/// 默认不抢前台——原生窗口不在前台时, IME 上下文挂不到 WebView2 上,
/// 实测候选框飘到屏幕左上角、Ctrl+Space/Wn+Space 也切不动输入法;
/// set_focus 后输入法正常跟随输入框, 切换也归本窗。
/// async 形态理由同 move_pet_window: set_focus 要向主线程派发。
#[tauri::command]
async fn focus_pet(app: AppHandle) {
    if let Some(win) = app.get_webview_window("pet") {
        let _ = win.unminimize();
        let _ = win.set_focus();
    }
}

/// 手动拖动: pet 页按指针位移调这里挪窗（逻辑坐标, 与 JS 的
/// screenX/screenY 同参照）。必须 async——同步命令在主线程执行,
/// set_position 又要向主线程派发, 会与 open_pet_window 同款互等卡死。
#[tauri::command]
async fn move_pet_window(app: AppHandle, x: f64, y: f64) {
    if let Some(win) = app.get_webview_window("pet") {
        let _ = win.set_position(tauri::LogicalPosition::new(x, y));
    }
}

/// 宠物大小热调: 主窗滑杆 / pet 页启动时把缩放同步到窗口尺寸。
/// async 形态理由同 move_pet_window——set_size 要向主线程派发。
/// 等值跳过: 窗口创建时已按目标尺寸建好, 无谓的 set_size 会触发
/// WebView2 重排, 有把透明底打回白色"框"的风险。
#[tauri::command]
async fn resize_pet_window(app: AppHandle, scale: f64) {
    let s = clamp_pet_scale(Some(scale));
    if let Some(win) = app.get_webview_window("pet") {
        let target = tauri::LogicalSize::new(PET_BASE_W * s, PET_BASE_H * s);
        let sf = win.scale_factor().unwrap_or(1.0);
        let cur = win.inner_size().ok().map(|p| p.to_logical::<f64>(sf));
        if let Some(cur) = &cur {
            if (cur.width - target.width).abs() < 0.5
                && (cur.height - target.height).abs() < 0.5
            {
                return;
            }
        }
        // 底边锚定: 宠物站在窗口底部, 高度变化必须朝上伸缩——保持左上角
        // 不动的话, 变大后底锚内容整体沉进屏幕外, 只剩头顶露在旧窗口里。
        let old = win.outer_position().ok().map(|p| p.to_logical::<f64>(sf));
        let mut new_x = old.as_ref().map(|p| p.x).unwrap_or(0.0);
        let mut new_y = old.as_ref().map(|p| p.y).unwrap_or(0.0)
            + cur.map(|c| c.height - target.height).unwrap_or(0.0);
        // 再夹回所在显示器, 别缩放完一半在屏幕外
        if let Ok(Some(mon)) = win.current_monitor() {
            let msf = mon.scale_factor();
            let mo = mon.position().to_logical::<f64>(msf);
            let ms = mon.size().to_logical::<f64>(msf);
            new_x = (new_x.max(mo.x)).min(mo.x + ms.width - target.width);
            new_y = (new_y.max(mo.y)).min(mo.y + ms.height - target.height);
        }
        let _ = win.set_size(target);
        let _ = win.set_position(tauri::LogicalPosition::new(new_x, new_y));
    }
}

// ---------- 注入页面的桥（对齐 electron/preload.js） ----------

/// 桌面桥: window.aulosDesktop 标记（app.js 入口守卫依赖）+
/// window.aulosPickFolder() 原生选文件夹桥 + 掐掉浏览器行为。
/// 幂等（__aulosBridgeInstalled 哨兵）: initialization_script 之外,
/// on_page_load 还会 eval 重申一次——注入偶发失效时兜底。
const BRIDGE_JS: &str = r#"
(() => {
  // 结构即健壮性: 哨兵必须在全部安装完成后才置位。此前哨兵在最前, 脚本中途
  // 抛错(注入脚本跑在文档解析前, documentElement 可能为 null → classList
  // 抛 TypeError)会留下"哨兵已装、桥没装"的半安装态, on_page_load 的重申
  // 也被哨兵拦截 → aulosPickFolder 永远缺失, 页面静默走进浏览器兜底
  // (#dir-pop), 用户看到的就是"弹不出原生文件夹对话框"。
  // 1) 桥最优先: 后面任何一步失败都不影响 aulosPickFolder 存在
  if (!window.aulosPickFolder) {
    window.aulosPickFolder = async () => {
      // 失败必须可见: Promise reject = 真实失败（ACL/IPC/对话框崩溃）,
      // 页面 catch 据此 toast 报错; 用户取消由 Rust 返回 null 表达, 不走 reject。
      if (!window.__TAURI_INTERNALS__) {
        console.error('[aulos] __TAURI_INTERNALS__ 缺失: pick_folder 无法调用');
        throw new Error('桌面桥未就绪（__TAURI_INTERNALS__ 缺失）');
      }
      try {
        return await window.__TAURI_INTERNALS__.invoke('pick_folder');
      } catch (e) {
        console.error('[aulos] pick_folder IPC 失败:', e);
        throw e;
      }
    };
  }
  // 摸鱼电台「下载歌曲」桥: 原生另存为对话框落盘。前端把音频 blob 转
  // base64 传进来, dir=设置的下载文件夹（对话框默认打开在此, 可省略）;
  // 返回落盘路径, null=用户取消。页面在浏览器里预览（无壳）时返回
  // null —— music.js 据此回退 a[download] 浏览器下载。
  if (!window.aulosSaveFile) {
    window.aulosSaveFile = async (fileName, dataB64, dir) => {
      if (!window.__TAURI_INTERNALS__) return null;
      try {
        return await window.__TAURI_INTERNALS__.invoke('save_music_file', {
          fileName: String(fileName || 'audio'),
          dataB64: String(dataB64 || ''),
          dir: dir ? String(dir) : null,
        });
      } catch (e) {
        console.error('[aulos] save_music_file IPC 失败:', e);
        throw e;   // 失败必须可见: 前端 catch 后 toast「下载失败」
      }
    };
  }
  if (!window.aulosDesktop) {
    Object.defineProperty(window, 'aulosDesktop', { value: true });
  }
  // 剪贴板读取桥（右键菜单"粘贴"用）: 必须走 Rust 侧 clipboard API。
  // 缺桥时前端回退 navigator.clipboard.readText(), WebView2 对网页读剪贴板
  // 会弹"是否允许"权限窗——用户看到的粘贴弹窗就是它。
  if (!window.aulosReadClipboard) {
    window.aulosReadClipboard = async () => {
      if (!window.__TAURI_INTERNALS__) return null;   // 页面在浏览器里预览: 无壳
      try {
        return await window.__TAURI_INTERNALS__.invoke('read_clipboard_text');
      } catch (e) {
        console.error('[aulos] read_clipboard_text IPC 失败:', e);
        throw e;
      }
    };
  }
  // 剪贴板图片桥（右键粘贴对纯图片剪贴板——系统截图——转附件用）:
  // 有图返回 PNG dataURL, 无图/失败返回 null（不 reject, 前端据此提示"剪贴板是空的"）
  if (!window.aulosReadClipboardImage) {
    window.aulosReadClipboardImage = async () => {
      if (!window.__TAURI_INTERNALS__) return null;   // 页面在浏览器里预览: 无壳
      try {
        return await window.__TAURI_INTERNALS__.invoke('read_clipboard_image');
      } catch (e) {
        console.error('[aulos] read_clipboard_image IPC 失败:', e);
        return null;
      }
    };
  }
  // 应用版本号桥: 标题栏徽标用。打包后的 Python 后端不带 pyproject.toml,
  // 服务端读不到版本 → 壳内一律问壳自己。版本号由 Rust 在注入脚本头部
  // 烤成 window.__AULOS_VERSION__（create_main_window 处拼接）, 这里直接读;
  // invoke('plugin:app|version') 做兜底（remote 上下文的 ACL 曾实测拒掉该命令,
  // 故不作为主路径）。
  if (!window.aulosAppVersion) {
    window.aulosAppVersion = async () => {
      if (window.__AULOS_VERSION__) return window.__AULOS_VERSION__;
      if (!window.__TAURI_INTERNALS__) return null;   // 页面在浏览器里预览: 无壳
      try {
        return await window.__TAURI_INTERNALS__.invoke('plugin:app|version');
      } catch (e) {
        console.error('[aulos] get app version 失败:', e);
        return null;
      }
    };
  }
  // 桌宠悬浮窗桥: petFloat 打开/聚焦悬浮窗（token 从本页 cookie 取——
  // 后端门禁认它）; petClose 关窗; startDragPet 把拖动交给系统;
  // setClickThrough 右键鼠标穿透。全部走"失败必须可见": reject 而非静默 null。
  if (!window.aulosDesktopPet) {
    const petInvoke = async (cmd, payload) => {
      if (!window.__TAURI_INTERNALS__) {
        throw new Error('桌面桥未就绪（__TAURI_INTERNALS__ 缺失）');
      }
      try {
        return await window.__TAURI_INTERNALS__.invoke(cmd, payload);
      } catch (e) {
        console.error('[aulos] ' + cmd + ' IPC 失败:', e);
        throw e;
      }
    };
    window.aulosDesktopPet = {
      petFloat: (scale) => petInvoke('open_pet_window', {
        token: (document.cookie.match(/(?:^|;\s*)aulos_token=([^;]*)/) || [])[1]
          ? decodeURIComponent((document.cookie.match(/(?:^|;\s*)aulos_token=([^;]*)/) || [])[1])
          : '',
        scale: Number(scale) || 1
      }),
      petClose: () => petInvoke('close_pet'),
      startDragPet: () => petInvoke('start_drag_pet'),
      setClickThrough: (ignore) => petInvoke('set_pet_click_through', { ignore: !!ignore }),
      focusPet: () => petInvoke('focus_pet'),
      petHitTest: () => petInvoke('pet_hit_test'),
      movePet: (x, y) => petInvoke('move_pet_window', { x: Number(x), y: Number(y) }),
      resizePet: (scale) => petInvoke('resize_pet_window', { scale: Number(scale) || 1 }),
    };
  }
  // 自动更新桥: 检查/安装/进度查询。安装进度走轮询而非事件监听——
  // 远端上下文的事件 ACL 曾实测拒过插件命令, invoke 应用命令是已验证的路子。
  if (!window.aulosDesktopUpdater) {
    const updInvoke = async (cmd) => {
      if (!window.__TAURI_INTERNALS__) {
        throw new Error('桌面桥未就绪（__TAURI_INTERNALS__ 缺失）');
      }
      try {
        return await window.__TAURI_INTERNALS__.invoke(cmd);
      } catch (e) {
        console.error('[aulos] ' + cmd + ' IPC 失败:', e);
        throw e;
      }
    };
    window.aulosDesktopUpdater = {
      check: () => updInvoke('check_update'),
      install: () => updInvoke('install_update'),
      apply: () => updInvoke('apply_update'),
      status: () => updInvoke('update_status'),
    };
  }
  // 2) DOM 相关: 注入时机 documentElement 可能尚未创建 → 空值安全 + 就绪后补挂
  const installDom = () => {
    if (document.documentElement.dataset.aulosDomInstalled) return;  // 重申幂等
    document.documentElement.dataset.aulosDomInstalled = '1';
    // 桌面应用形态, 三层配合:
    // 1) Rust: SetAreDefaultContextMenusEnabled(false) + SetAreBrowserAcceleratorKeysEnabled(false)
    // 2) 这里: contextmenu 捕获阶段 preventDefault（右键菜单由 app.js 自建）
    // 3) 这里: F5/Ctrl+R 兜底拦截——设置应用前的窗口期也不许刷新
    document.documentElement.classList.add('aulos-desktop');   // 显示自绘标题栏
    document.addEventListener('contextmenu', e => e.preventDefault(), true);
    document.addEventListener('keydown', e => {
      const isReload = e.key === 'F5' || (e.ctrlKey && e.key.toLowerCase() === 'r');
      if (isReload) { e.preventDefault(); e.stopPropagation(); }
    }, true);
    ['dragover', 'drop'].forEach(t =>
      document.addEventListener(t, e => e.preventDefault()));
  };
  if (document.documentElement) installDom();
  else document.addEventListener('DOMContentLoaded', installDom, { once: true });
  // 3) 哨兵最后: 只有全部装完才标记——半安装态不再拦截重申, 重申反而能自愈
  window.__aulosBridgeInstalled = true;
})();
"#;

// ---------- 启动流程 ----------

fn main() {
    // dev 旁路配套: 独立 WebView2 用户数据目录。dev 调试壳与正式安装版
    // 共用默认目录会被 WebView2 的进程锁挡住(窗口开不出来), 且环境变量
    // 必须在首个 WebView2 创建前设置——放在 main() 最前面。仅 dev 生效。
    if std::env::var("AULOS_NO_SINGLE_INSTANCE").as_deref() == Ok("1") {
        std::env::set_var(
            "WEBVIEW2_USER_DATA_FOLDER",
            std::env::temp_dir().join("aulos-dev-webview"),
        );
        // dev 附加: 禁 HTTP 缓存。loading.html 等壳侧资产经 tauri.localhost
        // 协议加载, WebView2 会缓存旧响应——改完资产重启壳看到的还是旧页
        // (2026-11-01 调试启动动画时反复踩坑)。dev 壳性能无所谓, 一律禁用;
        // 正式安装版不受影响(不走此分支)。
        let extra = std::env::var("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS")
            .unwrap_or_default();
        if !extra.contains("--disable-http-cache") {
            std::env::set_var(
                "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS",
                format!("{extra} --disable-http-cache"),
            );
        }
    }
    // 自动播放政策放开(全环境): 自定义开机动画有声播放——浏览器手势要求
    // 会拦截 vid.play()(页面降级 muted, 但用户明确要声音)。幂等防重。
    {
        let extra = std::env::var("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS")
            .unwrap_or_default();
        if !extra.contains("--autoplay-policy") {
            std::env::set_var(
                "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS",
                format!("{extra} --autoplay-policy=no-user-gesture-required"),
            );
        }
    }
    // 必须先于一切 gtk 初始化 (GTK 读 GDK_BACKEND 的时机在 gdk 初始化)
    #[cfg(target_os = "linux")]
    apply_linux_gdk_backend();
    // 必须先于一切 tauri/gtk 初始化: AppImage 的 linuxdeploy GTK 钩子注入的
    // 环境变量会让随后派生的 WebKitWebProcess 加载 APPDIR 内的旧版
    // gstreamer/glib (遮蔽系统库) 且插件扫描指向空目录 → 音频管线创建失败
    // → 页面假死 (Ubuntu 24.04 实测)。剥掉污染, 让 WebKit 用回系统栈。
    // 仅 Linux: Windows 的 WebView2 与 macOS 的 WKWebView 无此依赖链。
    #[cfg(target_os = "linux")]
    sanitize_media_env();

    let token = ensure_token();

    let mut builder = tauri::Builder::default()
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_clipboard_manager::init())
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_updater::Builder::new().build());
    // 单实例: 二次启动只把已有窗口带到前台。
    // 开发旁路: AULOS_NO_SINGLE_INSTANCE=1 时跳过——dev 调试壳与正式安装版
    // 共用应用标识, 不旁路则 dev 实例会把启动权让给正式版后直接退出。
    // 仅影响本进程是否参与锁竞争, 正式版不受任何影响。
    if std::env::var("AULOS_NO_SINGLE_INSTANCE").as_deref() != Ok("1") {
        builder = builder.plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            if let Some(win) = app.get_webview_window("main") {
                let _ = win.unminimize();
                let _ = win.set_focus();
            }
        }));
    }
    builder
        .manage(())
        // 自定义开机动画视频源: 后端未起时 loading 页经此读用户上传的动画
        .register_uri_scheme_protocol("aulosboot", |_ctx, request| {
            boot_anim_video_response(request)
        })
        .invoke_handler(tauri::generate_handler![
            pick_folder,
            save_music_file,
            read_clipboard_text,
            read_clipboard_image,
            notify_desktop,
            check_update,
            install_update,
            apply_update,
            update_status,
            minimize_main,
            toggle_maximize_main,
            close_main,
            start_drag_main,
            open_pet_window,
            close_pet,
            start_drag_pet,
            set_pet_click_through,
            focus_pet,
            move_pet_window,
            resize_pet_window,
            pet_hit_test,
            set_mica
        ])
        .setup(|app| {
            // 资源目录一次性注入: 之后 sidecar_exe/端口判定全走它
            // (AppImage/.app/NSIS 的正确布局由 Tauri 解析, 见 RESOURCE_DIR 注释)
            set_resource_dir(app.handle());
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error while building tauri application")
        .run(move |app, event| match event {
            RunEvent::Ready => {
                let app = app.clone();
                let token = token.clone();
                // 窗口先开（秒级, 显示 loading 页）, 后端在后台线程拉起
                if let Err(e) = create_main_window(&app) {
                    error_box(&zh_en("aulos 启动失败", "Aulos failed to start"), &e.to_string());
                    app.exit(1);
                    return;
                }
                std::thread::spawn(move || {
                    if let Err(e) = bootstrap(&token) {
                        error_box(&zh_en("aulos 启动失败", "Aulos failed to start"), &e.to_string());
                        app.exit(1);
                        return;
                    }
                    // 就绪信号: 优先通知 loading 页"后端好了"——自定义开机动画
                    // 播完才跳转（页面里 __aulosNavigate 收到即跳; 无自定义动画
                    // 或页面没挂监听时 1s 兜底直跳, 行为与旧直跳等价）。
                    if let Some(win) = app.get_webview_window("main") {
                        let nav = format!("window.__aulosReady && window.__aulosReady('{}')", app_url(&token));
                        let _ = win.eval(&nav);
                        let fallback = format!(
                            "setTimeout(() => {{ if (!window.__aulosNavigated) location.replace('{}'); }}, 1000)",
                            app_url(&token)
                        );
                        let _ = win.eval(&fallback);
                    }
                });
            }
            RunEvent::ExitRequested { .. } => {
                // 退出: 杀掉自己拉起的后端（复用的外部服务不动）
                if let Some(child) = CHILD.lock().unwrap().take() {
                    kill_tree(child.id());
                }
            }
            RunEvent::WindowEvent { label, event: WindowEvent::Focused(focused), .. }
                if label == "main" =>
            {
                // 取证: 曾报"鼠标移到桌宠上主窗被压下去"——代码里不存在
                // 隐藏主窗的路径, 焦点翻转落盘, 真机复现时可对照时间线
                boot_log("main", &format!("window focused={focused}"));
            }
            RunEvent::WindowEvent { label, event: WindowEvent::Resized(_), .. }
                if label == "main" =>
            {
                // Win+方向键 / Aero Snap / 系统菜单等不经 toggle_maximize_main
                // 的尺寸变化: 在此同步最大化状态给前端(CSS 圆角回方角/复原),
                // static 去重后重复事件只是读一次 is_maximized
                if let Some(win) = app.get_webview_window("main") {
                    push_max_state(&win);
                }
            }
            RunEvent::WindowEvent { label, event: WindowEvent::CloseRequested { .. }, .. }
                if label == "main" =>
            {
                // 主窗关闭 = 整个应用退出: 桌宠窗若还开着, "所有窗口已关"
                // 永远不成立, ExitRequested(杀后端清理)就不会来——壳和后端
                // 双双残留。主窗关时把桌宠一并带上, 走正常退出路径。
                if let Some(pet) = app.get_webview_window("pet") {
                    let _ = pet.close();
                }
            }
            _ => {}
        });
}

fn bootstrap(token: &str) -> Result<(), String> {
    let log = boot_log_path();
    boot_log("shell", "=== 壳启动, 开始引导后端 ===");
    // 端口已有 aulos 在跑 → 复用（另一实例/用户手动起的服务）, 不重复拉
    let mut port = read_port();
    if ping_server(port, token, Duration::from_millis(1200)) {
        boot_log("shell", &format!("复用已运行的后端 port={port}"));
        return Ok(());
    }
    let child = start_server()?;
    *CHILD.lock().unwrap() = Some(child);
    boot_log("shell", "后端进程已拉起, 开始探活");
    let t0 = Instant::now();
    // 60s 而非 30s: 杀软首次深度扫描 + onefile 解压在低端机/冷盘上会超 30s。
    // 期间每轮先看后端是否已退出——死了就不干等, 退出码 + boot.log 才是答案。
    while t0.elapsed() < Duration::from_secs(60) {
        {
            let mut guard = CHILD.lock().unwrap();
            if let Some(child) = guard.as_mut() {
                match child.try_wait() {
                    Ok(Some(status)) => {
                        let msg = zh_en(
                            &format!("后端进程启动后即退出（{status}）。\n常见原因: 杀毒软件拦截/隔离了 resources\\\\server\\aulos-server.exe（请在杀软隔离区找回并加入白名单）, 或安装目录缺少该文件。\n后端完整输出已写入 {}", log.display()),
                            &format!("The backend process exited right after starting ({status}).\nCommon causes: the antivirus blocked/quarantined resources\\\\server\\aulos-server.exe (recover it from quarantine and allowlist it), or the file is missing.\nFull backend output was written to {}", log.display()),
                        );
                        boot_log("shell", &format!("后端提前退出: {status}"));
                        return Err(msg);
                    }
                    Ok(None) => {}
                    Err(e) => boot_log("shell", &format!("try_wait 失败: {e}")),
                }
            }
        }
        port = read_port(); // 后端避让后会把实际端口写进 port 文件, 每轮重读
        if ping_server(port, token, Duration::from_millis(800)) {
            boot_log("shell", &format!("后端就绪 port={port}"));
            return Ok(());
        }
        std::thread::sleep(Duration::from_millis(300));
    }
    Err(zh_en(
        &format!("Python 后端在 60 秒内未能就绪。\n可能原因: ① {}-{} 端口被其他程序占用; ② 杀毒软件拦截后端进程（请查杀软隔离区并加白名单）。\n后端完整输出已写入 {}", default_port(), default_port() + 19, log.display()),
        &format!("The Python backend did not become ready within 60 seconds.\nPossible causes: ① ports {}-{} are occupied by another program; ② the antivirus is blocking the backend process (check the quarantine and allowlist it).\nFull backend output was written to {}", default_port(), default_port() + 19, log.display()),
    ))
}

/// 从外观镜像取云母偏好: (style=="fluent-mica", dark)。
/// 镜像键与 static/app.js mirrorAppearance 同一套(localStorage 是页面级,
/// 壳侧冷启动只能读 settings.json 的 appearance 镜像)。
fn mica_pref_from_appearance() -> (bool, bool) {
    let v = serde_json::from_str::<serde_json::Value>(&APPEARANCE_JSON)
        .ok()
        .unwrap_or_default();
    let style = v.get("style").and_then(|s| s.as_str()).unwrap_or("");
    let dark = v.get("dark").and_then(|d| d.as_bool()).unwrap_or(false);
    (style == "fluent-mica", dark)
}

fn create_main_window(app: &AppHandle) -> Result<(), String> {
    // 首屏 = 内嵌 loading 页（tauri:// 资产协议, 不依赖后端进程）。
    // 此前窗口要等后端就绪才创建——Python 冷启动约 3s, 用户对着空白。
    // 现在窗口秒开, bootstrap 完成后由启动线程导航到真正的应用地址。
    let app_for_nav = app.clone();   // 闭包要求 'static: 捕获克隆而非函数引用
    // 版本号烤进注入脚本头部: 编译期常量（tauri.conf.json 的 version）,
    // 前端 window.__AULOS_VERSION__ 直接读, 不经 IPC——remote 页面对
    // plugin:app 命令的 ACL 曾实测不放行, invoke 路线不可靠。
    let version = &app.package_info().version;
    let bridge_js = format!("window.__AULOS_VERSION__ = '{version}';\n{BRIDGE_JS}");
    // 开机动画开关: 关闭时以 ?boot=min 打开 loading 页（下次启动生效）
    // 外观偏好经 URL 参数带给 loading 页(跨源 localStorage 中转, 见
    // APPEARANCE_JSON 注释): base64 编码避免 JSON 花括号/& 干扰参数解析
    let appearance_b64 = {
        use base64::Engine as _;
        base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(APPEARANCE_JSON.as_bytes())
    };
    let loading_url = format!(
        "loading.html?boot={}&ap={}",
        if *BOOT_ANIM_OFF { "min" } else { "full" },
        appearance_b64
    );
    let builder = WebviewWindowBuilder::new(app, "main", WebviewUrl::App(loading_url.into()))
        .title("Aulos")
        .decorations(false)   // 自绘标题栏: 高度可控, 主题跟随应用深浅色
        .inner_size(1440.0, 900.0)
        .min_inner_size(960.0, 600.0)
        .visible(false) // 页面就绪后再显示, 避免白屏闪烁
        // 关掉 Tauri 原生文件拖放接管: 它默认开启, 会在 WebView2 层吞掉
        // 页面内全部 HTML5 dragstart/dragover/drop——侧栏项目拖动排序、
        // 附件拖入输入卡因此在桌面端失效。Rust 侧无 DragDrop 事件消费者、
        // 前端无人监听 tauri://drag-drop（已核查）, 关闭无回归; document 层
        // BRIDGE_JS 的 dragover/drop preventDefault 兜底仍在, 文件拖进
        // 窗口不会触发整页跳转。
        .disable_drag_drop_handler()
        .initialization_script(&bridge_js);
    let builder = if let Some(ico) = app.default_window_icon().cloned() {
        builder.icon(ico).map_err(|e| e.to_string())?
    } else {
        builder
    };
    // Windows 上主窗常透明: 系统云母(Fluent·系统云母风格)要求窗口本体透明,
    // DWM 才能把壁纸采样垫到底下。运行期无法切换透明(Tauri 2 无该 API),
    // 故一律透明——loading 页与普通风格页面自带不透明底, 观感不受影响;
    // macOS 无此项 API(Linux 上 transparent 走 GTK, 桌宠窗已有先例), 不动。
    #[cfg(windows)]
    let builder = builder.transparent(true);
    builder
        .on_navigation(move |url| {
            let s = url.as_str();
            // 内部导航放行: 后端地址（任意端口）+ tauri 内嵌资产 + 浏览器内部页。
            // 内嵌资产在 Windows WebView2 上是 http(s)://tauri.localhost,
            // 在 macOS/Linux 上是 tauri://localhost——漏了前者会把启动页
            // 误判为外部链接, 每次启动都用系统浏览器开一遍 loading.html
            if s.starts_with("http://127.0.0.1")
                || s.starts_with("http://tauri.localhost")
                || s.starts_with("https://tauri.localhost")
                || s.starts_with("tauri://localhost")
                || s.starts_with("about:")
            {
                true
            } else {
                // 外部链接（markdown 链接等）转交系统浏览器, 并拒绝壳内导航。
                // 返回值语义是"是否允许 WebView 继续导航"——绝不能因打开成功
                // 而返回 true: 那样系统浏览器打开的同时, 壳内主文档也会被
                // 外部网页替换, 自绘标题栏（含关闭按钮）随之消失 → 窗口关不掉
                // （对齐 Electron 壳 will-navigate 的 preventDefault 语义）
                if let Err(e) = app_for_nav.opener().open_url(s, None::<&str>) {
                    boot_log("shell", &format!("外部链接转交系统浏览器失败 {s}: {e}"));
                }
                false
            }
        })
        .on_page_load(move |win, payload| {
            if payload.event() == tauri::webview::PageLoadEvent::Finished {
                let _ = win.show();
                let _ = win.set_focus();
                // 桥的重申: initialization_script 偶发不注入时在此兜底
                let _ = win.eval(&bridge_js);
                apply_desktop_webview_settings(&win);
                // 每次页面加载(loading→应用跳转/刷新)重申最大化状态:
                // 新文档的 documentElement.dataset 会被重置
                push_max_state(&win);
            }
        })
        .build()
        .map_err(|e| e.to_string())?;

    // 冷启动即按镜像偏好开系统云母: loading 页确认制会在页面帧里 invoke
    // set_mica 重申(幂等), 这里先行开启确保窗口一显示就有 DWM 垫底——
    // 否则 loading 页确认成功前窗口/WebView2/body 三层全透明(2026-11-03 现场 bug)
    let (want_mica, dark) = mica_pref_from_appearance();
    if let Some(win) = app.get_webview_window("main") {
        #[cfg(windows)]
        apply_win11_rounding(&win);
        #[cfg(windows)]
        {
            let (on, dark) = (want_mica, dark);
            let ok = apply_win11_mica(&win, on, dark);
            boot_log("shell", &format!("冷启动窗口云母(镜像): want={want_mica} ok={ok}"));
        }
        push_max_state(&win);
    }

    Ok(())
}

/// 把 WebView2 的浏览器行为关成桌面应用形态:
/// - 默认右键菜单（"刷新/返回/打印"等浏览器项）→ 前端自建菜单替代
/// - 浏览器加速键（F5/Ctrl+R 刷新、Ctrl+P 打印、Ctrl+F 查找等）
/// - 表单自动填充（搜索框上"保存的信息"弹层）
///
/// 每次页面加载完成都调用: 一次性 with_webview 在窗口创建期有竞态
/// （实测偶发不执行, debug-nav.txt 里可见）, on_page_load 则必然触发;
/// Set* 幂等, 重复只是重申。设置是 webview 级的, 导航后持续生效。
#[cfg(windows)]
fn apply_desktop_webview_settings(win: &tauri::WebviewWindow) {
    use webview2_com::Microsoft::Web::WebView2::Win32::{ICoreWebView2Settings3, ICoreWebView2Settings4, ICoreWebView2Controller2};
    use windows::core::Interface;

    let scheduled = win.with_webview(|wv| {
        let r = unsafe {
            (|| -> windows::core::Result<()> {
                let core = wv.controller().CoreWebView2()?;
                let settings = core.Settings()?;
                settings.SetAreDefaultContextMenusEnabled(false)?;
                let s3 = settings.cast::<ICoreWebView2Settings3>()?;
                s3.SetAreBrowserAcceleratorKeysEnabled(false)?;
                let s4 = settings.cast::<ICoreWebView2Settings4>()?;
                s4.SetIsGeneralAutofillEnabled(false)?;
                s4.SetIsPasswordAutosaveEnabled(false)?;
                // WebView2 默认背景白色: Win10 无 DWM 圆角、由 CSS clip-path
                // 裁切时, 四角缺口会露出这块白底。设为透明后缺口直接透出
                // 桌面, 才是真"圆角窗口"。win11 原生圆角路径不依赖此设置,
                // 设置失败(老版本 WebView2)仅退化为"角缺口填白"。
                // 注意 Controller2 是 Controller 的派生接口, 从 core 上
                // cast 会 E_NOINTERFACE
                let c2 = wv.controller().cast::<ICoreWebView2Controller2>()?;
                c2.SetDefaultBackgroundColor(webview2_com::Microsoft::Web::WebView2::Win32::COREWEBVIEW2_COLOR {
                    A: 0, R: 0, G: 0, B: 0,
                })?;
                Ok(())
            })()
        };
        if let Some(err) = r.err() {
            diag_log(&format!("webview-settings error: {err}"));
        }
    });
    if let Err(e) = scheduled {
        diag_log(&format!("webview-settings schedule error: {e}"));
    }
}

#[cfg(not(windows))]
fn apply_desktop_webview_settings(_win: &tauri::WebviewWindow) {}

/// 壳的诊断日志: ~/.aulos/debug-nav.txt（排查原生菜单/刷新复发用）
fn diag_log(msg: &str) {
    use std::io::Write as _;
    if let Ok(mut f) = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(data_dir().join("debug-nav.txt"))
    {
        let _ = writeln!(f, "{msg}");
    }
}

/// 应用真实入口: 本地 FastAPI 服务（页面/静态/API/WS 同源）。
/// 必须在 bootstrap 之后再调——端口以后端避让后写出的 port 文件为准。
fn app_url(token: &str) -> String {
    // cb 时间戳: 每次 launches URL 唯一, 绕开 WebView2 对主文档的启发式
    // 缓存——后端虽发 no-cache, 实测同 URL 导航仍可能吃旧缓存
    let cb = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis())
        .unwrap_or(0);
    format!(
        "http://127.0.0.1:{}/?token={}&desktop=1&cb={}",
        read_port(),
        urlencode(token),
        cb
    )
}

fn urlencode(s: &str) -> String {
    let mut out = String::new();
    for b in s.as_bytes() {
        match b {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => {
                out.push(*b as char)
            }
            _ => out.push_str(&format!("%{b:02X}")),
        }
    }
    out
}
