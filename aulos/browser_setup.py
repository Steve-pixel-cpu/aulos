"""浏览器工具运行时: 按需安装 Playwright（设置页「一键安装」）。

默认安装包/冻结产物不再携带 playwright（driver 里的 node.exe 约 90MB）。
需要 browser_* 工具时，设置页调用本模块从 PyPI 下载官方 wheel
（playwright + pyee + greenlet + typing-extensions），解压到
``~/.aulos/browser_runtime/site-packages`` 并加入 sys.path——无需重新打包,
也不依赖系统 Python。下载校验 SHA256，按当前解释器/平台挑选兼容 wheel。

线程模型: 安装跑在后台 daemon 线程里，REST 端点只负责启动/查询；前端轮询
status() 拿进度。同一时刻只允许一个安装任务。

安全: 只信任 pypi.org 返回的 wheel URL 与 SHA256；解压前拒绝绝对路径与
``..``，避免 zip slip。
"""
from __future__ import annotations

import importlib
import importlib.util
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path, PurePosixPath
from typing import Optional

_PYPI = "https://pypi.org/pypi"
_USER_AGENT = "aulos-browser-installer/1"


def _t(key: str, params: Optional[dict] = None) -> str:
    from aulos.i18n import t   # call-time: 避免安装器模块导入即拉 i18n
    return t(key, params)


class InstallError(RuntimeError):
    """安装失败（网络/兼容性/解压/子进程），message 已本地化为用户可读文案。"""


# --- 路径: 运行时安装目录（调用时读 USER_DIR, 测试可 monkeypatch） ---

def runtime_root() -> Path:
    from aulos.config import USER_DIR
    return Path(USER_DIR) / "browser_runtime"


def runtime_site_packages() -> Path:
    return runtime_root() / "site-packages"


def _find_spec(name: str):
    try:
        return importlib.util.find_spec(name)
    except (ImportError, ValueError):
        return None


def ensure_runtime_on_path(force: bool = False) -> bool:
    """把用户级运行时加入 sys.path。

    仅在运行时目录里确实有 playwright 时才加; 默认不与已安装（源码 venv /
    打包内置）的 playwright 抢优先级——只有当前找不到时才插到最前面。
    force=True 用于刚解压完、需要强制激活的场景。
    """
    sp = runtime_site_packages()
    if not (sp / "playwright").is_dir():
        return False
    if str(sp) in sys.path:
        return True
    if not force and _find_spec("playwright") is not None:
        return False
    sys.path.insert(0, str(sp))
    importlib.invalidate_caches()
    return True


def _playwright_dir() -> Optional[Path]:
    spec = _find_spec("playwright")
    origin = getattr(spec, "origin", None) if spec else None
    return Path(origin).parent if origin else None


def _driver_present(pkg_dir: Optional[Path]) -> bool:
    if not pkg_dir:
        return False
    driver = pkg_dir / "driver"
    node = driver / ("node.exe" if os.name == "nt" else "node")
    return node.is_file() and (driver / "package" / "cli.js").is_file()


def _read_version(pkg_dir: Optional[Path]) -> Optional[str]:
    if not pkg_dir:
        return None
    try:
        text = (pkg_dir / "_repo_version.py").read_text("utf-8", "replace")
        m = re.search(r"version\s*=\s*['\"]([^'\"]+)", text)
        if m:
            return m.group(1)
    except OSError:
        pass
    try:
        from importlib.metadata import version
        return version("playwright")
    except Exception:
        return None


# --- 浏览器探测: playwright 自带 chromium / 本机 Chrome、Edge ---

def _browsers_dir(pkg_dir: Optional[Path] = None) -> Path:
    env = (os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or "").strip()
    if env and env != "0":
        return Path(env)
    if env == "0" and pkg_dir:
        return pkg_dir / "driver" / "package" / ".local-browsers"
    if os.name == "nt":
        base = os.environ.get("LocalAppData") or (Path.home() / "AppData" / "Local")
        return Path(base) / "ms-playwright"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "ms-playwright"
    return Path.home() / ".cache" / "ms-playwright"


def _chromium_installed(pkg_dir: Optional[Path] = None) -> bool:
    base = _browsers_dir(pkg_dir)
    try:
        for entry in base.iterdir():
            name = entry.name
            if entry.is_dir() and (name.startswith("chromium-")
                                   or name.startswith("chromium_headless_shell-")):
                return True
    except OSError:
        return False
    return False


def _local_channels() -> list[str]:
    """本机可用的 Chromium 渠道（playwright 可用 channel 名）。"""
    found: list[str] = []

    def add(kind: str, path: Optional[Path]) -> None:
        if kind not in found and path and path.is_file():
            found.append(kind)

    if os.name == "nt":
        roots = [os.environ.get(n) for n in
                 ("ProgramFiles", "ProgramFiles(x86)", "LocalAppData")]
        for root in roots:
            if not root:
                continue
            base = Path(root)
            add("chrome", base / "Google" / "Chrome" / "Application" / "chrome.exe")
            add("msedge", base / "Microsoft" / "Edge" / "Application" / "msedge.exe")
    elif sys.platform == "darwin":
        add("chrome", Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"))
        add("msedge", Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"))
    else:
        for kind, names in (("chrome", ("google-chrome", "google-chrome-stable")),
                            ("msedge", ("microsoft-edge", "microsoft-edge-stable")),
                            ("chromium", ("chromium", "chromium-browser"))):
            for name in names:
                exe = shutil.which(name)
                if exe:
                    add(kind, Path(exe))
                    break
    return found


# --- 安装任务状态（全局单任务 + 锁） ---

_TRASH_CLEANED = False
_JOB_LOCK = threading.Lock()
_JOB: dict = {"kind": None, "phase": "idle", "detail": "",
              "done": 0, "total": 0, "percent": None, "error": None}


def _set_job(**kw) -> None:
    with _JOB_LOCK:
        _JOB.update(kw)


def _job_snapshot() -> dict:
    with _JOB_LOCK:
        return dict(_JOB)


def status() -> dict:
    _cleanup_trash()   # 上次卸载时有文件被占用, 已改名到 .trash-*, 这里补删
    ensure_runtime_on_path()
    pkg_dir = _playwright_dir()
    driver_ok = _driver_present(pkg_dir)
    source = None
    if pkg_dir:
        sp = runtime_site_packages()
        if pkg_dir == sp / "playwright":
            source = "runtime"
        elif getattr(sys, "frozen", False):
            source = "bundled"
        else:
            source = "system"
    return {
        "available": bool(pkg_dir and driver_ok),
        "found": bool(pkg_dir),
        "driver_ok": bool(driver_ok),
        "source": source,
        "version": _read_version(pkg_dir),
        "runtime_installed": (runtime_site_packages() / "playwright").is_dir(),
        "runtime_dir": str(runtime_root()),
        "chromium_installed": _chromium_installed(pkg_dir),
        "local_channels": _local_channels(),
        "job": _job_snapshot(),
    }


def start_install(kind: str = "playwright") -> bool:
    """启动后台安装; 已有任务在跑时返回 False。"""
    if kind not in ("playwright", "chromium"):
        raise ValueError(f"unknown install kind: {kind!r}")
    with _JOB_LOCK:
        if _JOB["kind"] is not None:
            return False
        _JOB.update(kind=kind, phase="starting", detail="",
                    done=0, total=0, percent=None, error=None)
    threading.Thread(target=_worker, args=(kind,),
                     name="aulos-browser-install", daemon=True).start()
    return True


def start_uninstall() -> bool:
    """启动后台卸载; 已有任务在跑时返回 False。"""
    with _JOB_LOCK:
        if _JOB["kind"] is not None:
            return False
        _JOB.update(kind="uninstall", phase="starting", detail="",
                    done=0, total=0, percent=None, error=None)
    threading.Thread(target=_worker, args=("uninstall",),
                     name="aulos-browser-uninstall", daemon=True).start()
    return True


def _worker(kind: str) -> None:
    try:
        if kind == "uninstall":
            _uninstall_runtime()
        elif kind == "chromium":
            _install_chromium()
        else:
            _install_playwright()
        _set_job(kind=None, phase="done", detail="", percent=100)
    except Exception as e:   # noqa: BLE001  后台线程: 任何异常都要落到 status
        _set_job(kind=None, phase="error", detail="", percent=None,
                 error=str(e) or e.__class__.__name__)


# --- wheel 选择（纯函数, 可单测） ---

def _platform_info() -> dict:
    return {
        "system": sys.platform,
        "machine": (platform.machine() or "").lower(),
        "py": f"cp{sys.version_info[0]}{sys.version_info[1]}",
    }


def _platform_label(info: Optional[dict] = None) -> str:
    info = info or _platform_info()
    return f"{info['system']}/{info['machine'] or '?'}/{info['py']}"


_ARCH = {"amd64": "x86_64", "x86_64": "x86_64", "arm64": "arm64",
         "aarch64": "aarch64", "x86": "i686", "i386": "i686", "i686": "i686"}


def _plat_score(plat: str, info: dict) -> int:
    """当前平台对该 wheel 平台标签的兼容分; -1 = 不兼容。"""
    if plat == "any":
        return 1
    machine = info["machine"]
    arch = _ARCH.get(machine, machine)
    for part in plat.split("."):
        if info["system"] == "win32":
            if arch == "x86_64" and part == "win_amd64":
                return 10
            if arch == "arm64" and part == "win_arm64":
                return 10
            if arch == "i686" and part == "win32":
                return 10
        elif info["system"] == "darwin":
            if not part.startswith("macosx"):
                continue
            if "universal2" in part:
                return 8
            if arch == "arm64" and "arm64" in part:
                return 10
            if arch == "x86_64" and "x86_64" in part:
                return 10
        else:
            if not (part.startswith("manylinux") or part.startswith("musllinux")
                    or part.startswith("linux")):
                continue
            if arch == "x86_64" and ("x86_64" in part or "amd64" in part):
                return 9 if part.startswith("manylinux") else 7
            if arch == "aarch64" and ("aarch64" in part or "arm64" in part):
                return 9 if part.startswith("manylinux") else 7
            if arch == "i686" and part.endswith("i686"):
                return 9 if part.startswith("manylinux") else 7
    return -1


def _py_ok(py_tag: str, info: dict) -> bool:
    return any(tag == "py3" or tag == info["py"] for tag in py_tag.split("."))


def _parse_wheel(filename: str):
    if not filename.endswith(".whl"):
        return None
    parts = filename[:-4].split("-")
    if len(parts) < 5:
        return None
    return parts[-4], parts[-3], parts[-2], parts[-1]   # version, py, abi, plat


def _pick_wheel(files: list[dict], info: Optional[dict] = None) -> Optional[dict]:
    """从 PyPI 文件列表挑当前解释器/平台最合适的 wheel。"""
    info = info or _platform_info()
    best, best_score = None, -1
    for f in files:
        if f.get("yanked"):
            continue
        parsed = _parse_wheel(f.get("filename") or "")
        if not parsed:
            continue
        _, py_tag, abi, plat = parsed
        if not _py_ok(py_tag, info) or abi not in ("none", info["py"]):
            continue
        score = _plat_score(plat, info)
        if score < 0:
            continue
        if abi != "none":
            score += 2      # 精确 ABI 优先于 py3-none
        if score > best_score:
            best, best_score = f, score
    return best


def _ver_key(value: str) -> tuple:
    m = re.match(r"^[vV]?(\d+(?:\.\d+)*)", str(value).strip())
    nums = [int(x) for x in m.group(1).split(".")] if m else [0]
    while len(nums) < 4:
        nums.append(0)
    return tuple(nums)


def _satisfies(version: str, spec: str) -> bool:
    spec = (spec or "").strip()
    if not spec:
        return True
    v = _ver_key(version)
    for raw in spec.split(","):
        part = raw.strip()
        if not part:
            continue
        m = re.match(r"^(>=|<=|==|!=|~=|>|<)\s*(.+)$", part)
        if not m:
            return False
        op, target = m.group(1), m.group(2).strip()
        t = _ver_key(target)
        if op == ">=" and not v >= t:
            return False
        if op == "<=" and not v <= t:
            return False
        if op == "==" and v != t:
            return False
        if op == "!=" and v == t:
            return False
        if op == ">" and not v > t:
            return False
        if op == "<" and not v < t:
            return False
        if op == "~=":
            if not v >= t:
                return False
            nums = [int(x) for x in re.findall(r"\d+", target)]
            if len(nums) <= 1:
                upper = ((nums[0] + 1) if nums else 1,)
            else:
                prefix = nums[:-1]
                upper = tuple(prefix[:-1] + [prefix[-1] + 1])
            if not v < upper:
                return False
    return True


def _py_dotted() -> str:
    return ".".join(str(x) for x in sys.version_info[:3])


def _parse_requirement(req: str):
    text = str(req or "").strip()
    if not text:
        return None
    if ";" in text:
        head, marker = text.split(";", 1)
        if "extra" in marker:   # 可选依赖（docs/dev 等）不装
            return None
        text = head.strip()
    m = re.match(r"^([A-Za-z0-9_.-]+)\s*(?:\[[^\]]*\])?\s*(.*)$", text)
    if not m:
        return None
    name = m.group(1).lower().replace("_", "-")
    spec = m.group(2).strip()
    if spec and spec[0] not in "<>=!~":
        return None
    return name, spec


_PYPI_CACHE: dict = {}
_PYPI_LOCK = threading.Lock()


def _httpx():
    """项目自带的 httpx2（api_client 同款）。

    不用标准库 urllib: 本机实测它连 files.pythonhosted.org 会先被 IPv6
    黑洞挂住数分钟（Happy Eyeballs 不生效）; httpx2 的连接/读取超时与
    代理处理都更可靠。极端环境缺 httpx2 时回退 urllib。
    """
    try:
        import httpx2 as httpx
        return httpx
    except ImportError:
        return None


def _pypi_json(url: str) -> dict:
    import time

    with _PYPI_LOCK:
        if url in _PYPI_CACHE:
            return _PYPI_CACHE[url]
    httpx = _httpx()
    headers = {"Accept": "application/json", "User-Agent": _USER_AGENT}
    last = None
    data = None
    for attempt in range(4):
        try:
            if httpx is not None:
                with httpx.stream("GET", url, headers=headers,
                                  timeout=httpx.Timeout(30.0, read=60.0),
                                  follow_redirects=True, trust_env=True) as resp:
                    resp.raise_for_status()
                    data = json.loads(resp.read().decode("utf-8"))
            else:
                import urllib.request
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=30) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
            break
        except Exception as e:   # noqa: BLE001  网络抖动重试, 尽量不打扰用户
            last = e
            if attempt < 3:
                time.sleep(min(5.0, 0.8 * (2 ** attempt)))
    if data is None:
        raise InstallError(_t("browser.001", {"p0": last})) from last
    with _PYPI_LOCK:
        _PYPI_CACHE[url] = data
    return data


def resolve_plan(root_pkg: str = "playwright") -> list[dict]:
    """解析 root_pkg 及其运行依赖, 返回要下载的 wheel 清单。"""
    chosen: dict = {}
    return _resolve(root_pkg, "", chosen)


def _resolve(pkg: str, spec: str, chosen: dict) -> list[dict]:
    if pkg in chosen:
        return []
    data = _pypi_json(f"{_PYPI}/{pkg}/json")
    info = data.get("info") or {}
    releases = data.get("releases") or {}
    ordered = sorted(releases, key=_ver_key, reverse=True)
    latest = info.get("version")
    if latest in ordered:
        ordered.remove(latest)
        ordered.insert(0, latest)

    picked, wheel = None, None
    for ver in ordered:
        if not _satisfies(ver, spec):
            continue
        if ver == latest:
            requires_py = info.get("requires_python") or ""
            if requires_py and not _satisfies(_py_dotted(), requires_py):
                continue
        files = releases.get(ver) or []
        wheel = _pick_wheel(files)
        if wheel:
            picked = ver
            break
    if not wheel:
        raise InstallError(_t("browser.002", {
            "p0": _platform_label(), "p1": pkg}))
    chosen[pkg] = picked

    vinfo = (_pypi_json(f"{_PYPI}/{pkg}/{picked}/json").get("info") or {})
    plan = [{
        "name": pkg,
        "version": picked,
        "filename": wheel["filename"],
        "url": wheel["url"],
        "sha256": (wheel.get("digests") or {}).get("sha256"),
    }]
    for req in vinfo.get("requires_dist") or []:
        parsed = _parse_requirement(req)
        if not parsed:
            continue
        dep, dep_spec = parsed
        if dep in chosen or dep == pkg:
            continue
        plan.extend(_resolve(dep, dep_spec, chosen))
    return plan


# --- 下载 / 解压 / 安装 ---

def _download(url: str, dest: Path, sha256: Optional[str], progress) -> None:
    import hashlib
    import time

    httpx = _httpx()
    headers = {"User-Agent": _USER_AGENT}
    tmp = dest.with_name(dest.name + ".part")
    last = None
    hasher = hashlib.sha256()
    for attempt in range(4):
        hasher = hashlib.sha256()
        done = 0
        try:
            if httpx is not None:
                with httpx.stream("GET", url, headers=headers,
                                  timeout=httpx.Timeout(30.0, read=60.0),
                                  follow_redirects=True, trust_env=True) as resp:
                    resp.raise_for_status()
                    total = int(resp.headers.get("content-length") or 0)
                    with open(tmp, "wb") as fh:
                        for chunk in resp.iter_bytes(256 * 1024):
                            fh.write(chunk)
                            hasher.update(chunk)
                            done += len(chunk)
                            if progress:
                                progress(done, total)
            else:
                import urllib.request
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=60) as resp:
                    total = int(resp.headers.get("Content-Length") or 0)
                    with open(tmp, "wb") as fh:
                        while True:
                            chunk = resp.read(256 * 1024)
                            if not chunk:
                                break
                            fh.write(chunk)
                            hasher.update(chunk)
                            done += len(chunk)
                            if progress:
                                progress(done, total)
            break
        except Exception as e:   # noqa: BLE001
            last = e
            tmp.unlink(missing_ok=True)
            if attempt < 3:
                time.sleep(min(5.0, 0.8 * (2 ** attempt)))
    else:
        raise InstallError(_t("browser.003", {"p0": last})) from last
    if sha256 and hasher.hexdigest().lower() != str(sha256).lower():
        tmp.unlink(missing_ok=True)
        raise InstallError(_t("browser.004", {"p0": dest.name}))
    tmp.replace(dest)


def _safe_extract(wheel: Path, target: Path) -> None:
    import zipfile

    try:
        with zipfile.ZipFile(wheel) as zf:
            for item in zf.infolist():
                parts = PurePosixPath(item.filename).parts
                if (not parts or item.filename.startswith(("/", "\\"))
                        or ".." in parts or ":" in parts[0]):
                    raise InstallError(_t("browser.008", {"p0": wheel.name}))
            zf.extractall(target)
    except InstallError:
        raise
    except Exception as e:   # noqa: BLE001
        raise InstallError(_t("browser.008", {"p0": e})) from e


def _install_playwright() -> None:
    _set_job(phase="resolving", detail="pypi.org", percent=None)
    plan = resolve_plan("playwright")

    root = runtime_root()
    site = runtime_site_packages()
    downloads = root / "downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    try:
        for item in plan:
            _set_job(phase="downloading",
                     detail=f"{item['name']} {item['version']}",
                     done=0, total=0, percent=None)
            dest = downloads / item["filename"]

            def _progress(done: int, total: int) -> None:
                _set_job(done=done, total=total,
                         percent=int(done * 100 / total) if total else None)

            _download(item["url"], dest, item.get("sha256"), _progress)
            item["path"] = dest

        _set_job(phase="extracting", detail="", percent=None)
        site.mkdir(parents=True, exist_ok=True)
        for item in plan:
            _safe_extract(item["path"], site)
    finally:
        shutil.rmtree(downloads, ignore_errors=True)

    _set_job(phase="activating", detail="")
    ensure_runtime_on_path(force=True)
    importlib.invalidate_caches()
    if _find_spec("playwright") is None:
        raise InstallError(_t("browser.009"))

    import time
    manifest = {
        "installed_at": int(time.time()),
        "python": _py_dotted(),
        "platform": _platform_label(),
        "packages": [{k: item.get(k) for k in ("name", "version", "filename")}
                     for item in plan],
    }
    (root / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")


def _install_chromium() -> None:
    ensure_runtime_on_path()
    pkg_dir = _playwright_dir()
    if not pkg_dir or not _driver_present(pkg_dir):
        raise InstallError(_t("browser.007"))
    from playwright._impl._driver import compute_driver_executable

    node, cli = compute_driver_executable()
    _set_job(phase="downloading", detail="chromium", percent=0)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    proc = subprocess.Popen(
        [str(node), str(cli), "install", "chromium"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        creationflags=flags)
    last = ""
    try:
        for raw in proc.stdout or []:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            last = line
            m = re.search(r"(\d+)\s*%", line)
            _set_job(detail=line[:200],
                     percent=int(m.group(1)) if m else None)
    finally:
        code = proc.wait()
    if code != 0:
        raise InstallError(_t("browser.005", {"p0": last or f"exit {code}"}))

# --- 卸载: 删除用户级运行时（不碰系统 venv / 打包内置的 playwright） ---

def _close_browser() -> None:
    """先关浏览器与 driver 的 node 进程, 否则 Windows 上文件锁住删不掉。"""
    try:
        from aulos.browser_tools import shutdown_browser
        shutdown_browser()
    except Exception:
        pass


def _purge_runtime_modules(site: Path) -> None:
    """只清理确实从运行时目录加载的模块, 避免误伤系统 venv 的安装。"""
    base = os.path.normcase(str(site))
    for name, mod in list(sys.modules.items()):
        if not (name == "playwright" or name.startswith("playwright.")
                or name == "greenlet" or name.startswith("greenlet.")
                or name == "pyee" or name.startswith("pyee.")):
            continue
        path = getattr(mod, "__file__", None) or ""
        if path and os.path.normcase(path).startswith(base):
            sys.modules.pop(name, None)


def _remove_runtime_root(root: Path, attempts: int = 6) -> None:
    """删运行时目录; 仍被占用（已加载的 greenlet.dll）时改名待下次启动清理。"""
    import time

    last = None
    for attempt in range(attempts):
        try:
            shutil.rmtree(root)
            return
        except FileNotFoundError:
            return
        except OSError as e:   # 驱动 node.exe 还在退出, 或 DLL 被映射
            last = e
            if attempt < attempts - 1:
                time.sleep(0.4 * (attempt + 1))
    trash = root.with_name(f"{root.name}.trash-{int(time.time())}")
    try:
        root.rename(trash)
    except OSError as e:
        raise InstallError(_t("browser.010", {"p0": last or e})) from (last or e)


def _cleanup_trash() -> None:
    global _TRASH_CLEANED
    if _TRASH_CLEANED:
        return
    _TRASH_CLEANED = True
    try:
        for old in runtime_root().parent.glob("browser_runtime.trash-*"):
            shutil.rmtree(old, ignore_errors=True)
    except OSError:
        pass


def _uninstall_runtime() -> None:
    root = runtime_root()
    site = runtime_site_packages()
    if root.name != "browser_runtime":   # 防手滑改错 USER_DIR 把家目录删了
        raise InstallError(_t("browser.010", {"p0": root}))
    if not root.exists():
        _set_job(phase="done", detail="", percent=100)
        return

    _set_job(phase="removing", detail="closing", percent=None)
    _close_browser()

    sp = str(site)
    while sp in sys.path:
        sys.path.remove(sp)
    _purge_runtime_modules(site)
    importlib.invalidate_caches()

    _set_job(phase="removing", detail="", percent=None)
    _remove_runtime_root(root)
