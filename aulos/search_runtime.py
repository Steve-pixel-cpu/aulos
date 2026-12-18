"""中文分词运行时懒安装: jieba 按需从 PyPI 装到用户目录（路线 A）。

默认安装包不携带 jieba（sdist ~18MB, 词典是大头——撑大安装包, 与
playwright 同一打包纪律）。全文搜索在没有 jieba 时用内置 bigram 分词
兜底（search_index）, 装上 jieba 并重建索引后获得更好的中文召回。
下载校验 SHA256; tar 成员拒绝绝对路径与 ``..``、拒绝链接成员
（防 tar-slip）。与 browser_setup 的分工: 那边管 playwright（wheel,
zip）, 这边只有 jieba（PyPI 上只有 sdist tar.gz）, 自带安全解包;
网络原语（httpx2 优先/urllib 回退 + 重试）直接复用那边的 _pypi_json
与 _download——单一下载路径, 不再自造轮子。

线程模型: 安装跑在后台 daemon 线程里, REST 端点只启动任务/查询状态;
同一时刻只允许一个任务（start_* 返回 False, 调用方 409）。
"""
from __future__ import annotations

import importlib
import shutil
import tarfile
import threading
from pathlib import Path
from typing import Callable, Optional

# 下载/元数据原语复用 browser_setup 的 hardened 实现: 项目自带 httpx2
# （api_client 同款, 连接/读取超时与代理处理可靠, 本机 urllib 连
# files.pythonhosted.org 会撞 IPv6 黑洞挂数分钟——见 _httpx 文档串）,
# 缺 httpx2 时那边自动回退 urllib; 4 次指数退避重试也在里面。
from aulos.browser_setup import (  # noqa: E402  同包私有复用, 单一下载路径
    _download as _bs_download,
    _pypi_json as _bs_pypi_json,
)

_USER_AGENT = "aulos-search-installer/1"
# jieba 纯 Python, PyPI 上只有 sdist; 解包总量上限（词典是大头, 放宽些）
_TARBALL_CAP = 64 * 1024 * 1024


def _t(key: str, params: Optional[dict] = None) -> str:
    from aulos.i18n import t   # call-time: 免安装器模块导入即拉 i18n
    return t(key, params)


# --- 路径: 运行时安装目录（调用时读 USER_DIR, 测试可 monkeypatch） ---

def runtime_root() -> Path:
    from aulos.config import USER_DIR
    return Path(USER_DIR) / "search_runtime"


def runtime_site_packages() -> Path:
    return runtime_root() / "site-packages"


def ensure_runtime_on_path() -> bool:
    """jieba 装好时把 site-packages 插到 sys.path 头部（幂等）。

    返回是否已就位。调用方必须用 importlib.import_module("jieba") 拿
    模块——字面量 import 会被 PyInstaller 静态分析追进依赖图。"""
    pkg = runtime_site_packages()
    if not pkg.is_dir():
        return False
    import sys
    s = str(pkg)
    if s not in sys.path:
        sys.path.insert(0, s)
    return True


def tokenizer_installed() -> bool:
    if not ensure_runtime_on_path():
        return False
    try:
        importlib.import_module("jieba")
        return True
    except Exception:
        return False


# --- 任务状态: 与 browser_setup 的 _JOB 同形状, 前端/REST 同口味 ---

_JOB_LOCK = threading.Lock()
_JOB: dict = {"kind": None, "phase": "idle", "detail": "",
              "done": 0, "total": 0, "percent": None, "error": None}


def _set_job(**kw) -> None:
    with _JOB_LOCK:
        _JOB.update(kw)


def _busy() -> bool:
    return _JOB.get("kind") in ("install", "uninstall") and \
        _JOB.get("phase") not in ("idle", "error", "done")


def status() -> dict:
    with _JOB_LOCK:
        snap = dict(_JOB)
    snap["tokenizer"] = "jieba" if tokenizer_installed() else "built-in"
    return snap


def start_install() -> bool:
    """启动 jieba 懒安装。已有任务在跑返回 False（调用方 409）。"""
    with _JOB_LOCK:
        if _busy():
            return False
        _JOB.update(kind="install", phase="starting", detail="", done=0,
                    total=0, percent=None, error=None)
    threading.Thread(target=_worker, args=(True,), daemon=True,
                     name="aulos-search-install").start()
    return True


def start_uninstall() -> bool:
    with _JOB_LOCK:
        if _busy():
            return False
        _JOB.update(kind="uninstall", phase="starting", detail="", done=0,
                    total=0, percent=None, error=None)
    threading.Thread(target=_worker, args=(False,), daemon=True,
                     name="aulos-search-uninstall").start()
    return True


def _worker(install: bool) -> None:
    try:
        if install:
            _install_jieba()
            _set_job(kind="install", phase="done", detail="", percent=100)
        else:
            _uninstall()
            _set_job(kind="uninstall", phase="done", detail="", percent=100)
    except Exception as e:  # noqa: BLE001  端点把 message 原样回给前端
        _set_job(kind="install" if install else "uninstall",
                 phase="error", error=str(e))


# --- PyPI 元数据: jieba 的 JSON 端点（下载用 _bs_download） ---

_PYPI_JIEBA = "https://pypi.org/pypi/jieba/json"


def _pick_jieba(files: list[dict]) -> Optional[dict]:
    """最新非 yanked 的 jieba sdist（纯 Python, 平台无关）。"""
    best: Optional[dict] = None
    for f in files:
        name = str(f.get("filename") or "")
        if not (name.startswith("jieba-") and name.endswith(".tar.gz")):
            continue
        if f.get("yanked"):
            continue
        if not (f.get("digests") or {}).get("sha256"):
            continue
        if best is None or name > best["filename"]:   # 0.x 串字典序≈版本序
            best = f
    return best


def _download(url: str, dest: Path, sha256: Optional[str],
              progress: Callable[[int, int], None]) -> None:
    """流式下载 + SHA256 校验（校验不过删残件再抛）。urllib 默认跟随重定向
    （PyPI 文件在 files.pythonhosted.org）。"""
    import hashlib
    import urllib.request
    h = hashlib.sha256()
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            total = int(r.headers.get("Content-Length") or 0)
            done = 0
            dest.parent.mkdir(parents=True, exist_ok=True)
            with open(dest, "wb") as f:
                while True:
                    chunk = r.read(64 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    h.update(chunk)
                    done += len(chunk)
                    progress(done, total)
    except Exception as e:
        dest.unlink(missing_ok=True)
        raise RuntimeError(_t("search.002", {"p0": str(e)[:120]})) from e
    if sha256 and h.hexdigest() != sha256:
        dest.unlink(missing_ok=True)
        raise RuntimeError(_t("search.003", {"p0": "sha256 mismatch"}))


def _safe_extract_tar(tar_path: Path, target: Path) -> None:
    """tar.gz 安全解包: 拒绝绝对路径/``..``/链接成员, 总量上限。

    sdist 顶层是 ``jieba-<ver>/``, 把其中的 jieba 包目录重定位到
    target 根（site-packages 直用, 免一层版本目录）。"""
    target.mkdir(parents=True, exist_ok=True)
    total = 0
    with tarfile.open(tar_path, "r:gz") as tf:
        members = tf.getmembers()
        for m in members:
            name = m.name.replace("\\", "/")
            if name.startswith("/") or ".." in name.split("/"):
                raise RuntimeError(_t("search.004", {"p0": name[:80]}))
            if m.issym() or m.islnk():
                continue          # sdist 不应有链接; 有就跳过不冒险
        # 只收 <ver>/jieba/ 子树重定位到 target 根（setup.py 等不落盘）
        pkg_prefix = None
        for m in members:
            parts = m.name.split("/", 1)
            if len(parts) == 2 and parts[1].startswith("jieba/"):
                pkg_prefix = parts[0] + "/jieba/"
                break
        if pkg_prefix is None:
            raise RuntimeError(_t("search.004", {"p0": "jieba package dir not found"}))
        for m in members:
            if not m.name.startswith(pkg_prefix) or not m.isfile():
                continue
            total += m.size
            if total > _TARBALL_CAP:
                raise RuntimeError(_t("search.004", {"p0": "size cap"}))
            rel = "jieba/" + m.name[len(pkg_prefix):]
            out = target / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            src = tf.extractfile(m)
            if src is None:
                continue
            with open(out, "wb") as f:
                shutil.copyfileobj(src, f)


def _install_jieba() -> None:
    meta = _bs_pypi_json(_PYPI_JIEBA)
    pick = _pick_jieba(meta.get("urls") or [])
    if pick is None:
        raise RuntimeError(_t("search.002", {"p0": "no jieba sdist on PyPI"}))
    dest = runtime_root() / "jieba.tar.gz"
    _set_job(phase="downloading", total=int(pick.get("size") or 0))

    def progress(done: int, total: int) -> None:
        pct = int(done * 100 / total) if total else None
        _set_job(done=done, total=total, percent=pct)

    _bs_download(pick["url"], dest, (pick.get("digests") or {}).get("sha256"), progress)
    _set_job(phase="extracting")
    try:
        _safe_extract_tar(dest, runtime_site_packages())
    except Exception as e:
        raise RuntimeError(_t("search.004", {"p0": str(e)[:120]})) from e
    finally:
        dest.unlink(missing_ok=True)
    # 新分词器就位: 让 search_index 下次取用并按需重建索引
    try:
        from aulos import search_index
        search_index.reset_tokenizer()
    except Exception:
        pass


def _uninstall() -> None:
    root = runtime_root()
    import time
    for _ in range(6):
        try:
            shutil.rmtree(root)
            break
        except OSError:
            time.sleep(0.3)
    try:
        from aulos import search_index
        search_index.reset_tokenizer()
    except Exception:
        pass