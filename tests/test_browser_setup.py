"""浏览器运行时一键安装: wheel 选择、版本约束、路径激活、解压与 REST。

不联网: 只测纯函数/隔离路径; resolve_plan 的真实 PyPI 请求留给手工验证。
"""
import types
import zipfile

import pytest
from fastapi.testclient import TestClient

import aulos.browser_setup as bs
import aulos.server as server

WIN = {"system": "win32", "machine": "amd64", "py": "cp314"}
MAC = {"system": "darwin", "machine": "arm64", "py": "cp314"}
LINUX = {"system": "linux", "machine": "x86_64", "py": "cp314"}


def _f(name, **kw):
    item = {"filename": name, "url": "https://example.invalid/" + name,
            "yanked": False, "digests": {"sha256": "00"}}
    item.update(kw)
    return item


def _reset_job():
    with bs._JOB_LOCK:
        bs._JOB.update(kind=None, phase="idle", detail="",
                       done=0, total=0, percent=None, error=None)


class TestPickWheel:
    def test_windows_cp314_beats_cp313(self):
        files = [_f("greenlet-3.5.6-cp313-cp313-win_amd64.whl"),
                 _f("greenlet-3.5.6-cp314-cp314-win_amd64.whl")]
        picked = bs._pick_wheel(files, WIN)
        assert picked["filename"].endswith("cp314-cp314-win_amd64.whl")

    def test_macos_arm64_prefers_native_over_universal2(self):
        files = [_f("greenlet-3.5.6-cp314-cp314-macosx_11_0_universal2.whl"),
                 _f("greenlet-3.5.6-cp314-cp314-macosx_11_0_arm64.whl")]
        picked = bs._pick_wheel(files, MAC)
        assert picked["filename"].endswith("macosx_11_0_arm64.whl")

    def test_linux_prefers_manylinux_over_musllinux(self):
        files = [_f("greenlet-3.5.6-cp314-cp314-manylinux_2_24_x86_64.manylinux_2_28_x86_64.whl"),
                 _f("greenlet-3.5.6-cp314-cp314-musllinux_1_2_x86_64.whl")]
        picked = bs._pick_wheel(files, LINUX)
        assert "manylinux" in picked["filename"]

    def test_pure_python_prefers_platform_wheel(self):
        files = [_f("playwright-1.63.0-py3-none-any.whl"),
                 _f("playwright-1.63.0-py3-none-win_amd64.whl")]
        picked = bs._pick_wheel(files, WIN)
        assert picked["filename"].endswith("win_amd64.whl")

    def test_wrong_arch_returns_none(self):
        files = [_f("greenlet-3.5.6-cp314-cp314-win_amd64.whl")]
        assert bs._pick_wheel(files, MAC) is None

    def test_yanked_and_sdist_ignored(self):
        files = [_f("playwright-1.63.0-py3-none-win_amd64.whl", yanked=True),
                 _f("playwright-1.63.0.tar.gz")]
        assert bs._pick_wheel(files, WIN) is None


class TestSpecifiers:
    def test_pyee_upper_bound(self):
        assert bs._satisfies("13.0.1", "<14,>=13")
        assert not bs._satisfies("16.1.0", "<14,>=13")

    def test_compatible_release(self):
        assert bs._satisfies("1.2.9", "~=1.2.3")
        assert not bs._satisfies("1.3.0", "~=1.2.3")

    def test_requires_python(self):
        assert bs._satisfies("3.14.7", ">=3.10")
        assert not bs._satisfies("3.9.18", ">=3.10")

    def test_parse_requirement_drops_markers_and_extras(self):
        assert bs._parse_requirement(
            "pyee[rfc]<14,>=13 ; python_version >= '3.10'") == \
            ("pyee", "<14,>=13")
        assert bs._parse_requirement("Sphinx ; extra == 'docs'") is None
        assert bs._parse_requirement("typing_extensions") == \
            ("typing-extensions", "")


class TestRuntimePath:
    def test_inserts_when_runtime_exists_and_nothing_else_does(
            self, tmp_path, monkeypatch):
        site = tmp_path / "site-packages"
        (site / "playwright").mkdir(parents=True)
        monkeypatch.setattr(bs, "runtime_site_packages", lambda: site)
        monkeypatch.setattr(bs, "_find_spec", lambda name: None)
        monkeypatch.setattr(bs.sys, "path", list(bs.sys.path))
        assert bs.ensure_runtime_on_path() is True
        assert str(site) in bs.sys.path

    def test_noop_when_runtime_absent(self, tmp_path, monkeypatch):
        monkeypatch.setattr(bs, "runtime_site_packages",
                            lambda: tmp_path / "missing")
        assert bs.ensure_runtime_on_path() is False

    def test_does_not_shadow_existing_install(self, tmp_path, monkeypatch):
        site = tmp_path / "site-packages"
        (site / "playwright").mkdir(parents=True)
        monkeypatch.setattr(bs, "runtime_site_packages", lambda: site)
        monkeypatch.setattr(bs, "_find_spec", lambda name: object())
        monkeypatch.setattr(bs.sys, "path", list(bs.sys.path))
        assert bs.ensure_runtime_on_path() is False
        assert str(site) not in bs.sys.path


class TestExtraction:
    def test_rejects_zip_slip(self, tmp_path):
        wheel = tmp_path / "bad.whl"
        with zipfile.ZipFile(wheel, "w") as zf:
            zf.writestr("../evil.txt", "x")
        with pytest.raises(bs.InstallError):
            bs._safe_extract(wheel, tmp_path / "out")

    def test_extracts_package(self, tmp_path):
        wheel = tmp_path / "good.whl"
        with zipfile.ZipFile(wheel, "w") as zf:
            zf.writestr("playwright/__init__.py", "")
        out = tmp_path / "out"
        bs._safe_extract(wheel, out)
        assert (out / "playwright" / "__init__.py").is_file()


class TestUninstall:
    def test_rejects_unexpected_root_name(self, tmp_path, monkeypatch):
        monkeypatch.setattr(bs, "runtime_root", lambda: tmp_path / "not-runtime")
        with pytest.raises(bs.InstallError):
            bs._uninstall_runtime()

    def test_removes_runtime_and_unlinks_path(self, tmp_path, monkeypatch):
        root = tmp_path / "browser_runtime"
        site = root / "site-packages"
        (site / "playwright").mkdir(parents=True)
        (root / "manifest.json").write_text("{}", encoding="utf-8")
        monkeypatch.setattr(bs, "runtime_root", lambda: root)
        monkeypatch.setattr(bs, "runtime_site_packages", lambda: site)
        monkeypatch.setattr(bs, "_close_browser", lambda: True)
        monkeypatch.setattr(bs.sys, "path", [str(site), *bs.sys.path])
        bs._uninstall_runtime()
        assert not root.exists()
        assert str(site) not in bs.sys.path

    def test_purges_only_runtime_modules(self, tmp_path):
        site = tmp_path / "site-packages"
        site.mkdir()
        runtime_mod = types.ModuleType("playwright")
        runtime_mod.__file__ = str(site / "playwright" / "__init__.py")
        other_mod = types.ModuleType("playwright_other")
        other_mod.__file__ = "C:/elsewhere/playwright_other/__init__.py"
        orig = bs.sys.modules.get("playwright")
        orig_other = bs.sys.modules.get("playwright_other")
        bs.sys.modules["playwright"] = runtime_mod
        bs.sys.modules["playwright_other"] = other_mod
        try:
            bs._purge_runtime_modules(site)
            assert "playwright" not in bs.sys.modules
            assert "playwright_other" in bs.sys.modules
        finally:
            for name, value in (("playwright", orig),
                                ("playwright_other", orig_other)):
                if value is None:
                    bs.sys.modules.pop(name, None)
                else:
                    bs.sys.modules[name] = value

    def test_locked_runtime_is_renamed_aside(self, tmp_path, monkeypatch):
        root = tmp_path / "browser_runtime"
        (root / "driver").mkdir(parents=True)

        def boom(path):
            raise PermissionError("greenlet dll in use")

        monkeypatch.setattr(bs.shutil, "rmtree", boom)
        bs._remove_runtime_root(root, attempts=1)
        assert not root.exists()
        trash = list(tmp_path.glob("browser_runtime.trash-*"))
        assert len(trash) == 1
        assert (trash[0] / "driver").is_dir()

    def test_cleanup_trash(self, tmp_path, monkeypatch):
        root = tmp_path / "browser_runtime"
        trash = tmp_path / "browser_runtime.trash-123"
        trash.mkdir()
        monkeypatch.setattr(bs, "runtime_root", lambda: root)
        monkeypatch.setattr(bs, "_TRASH_CLEANED", False)
        bs._cleanup_trash()
        assert not trash.exists()


class TestHttpBackend:
    def test_uses_project_httpx2(self):
        assert bs._httpx() is not None


class TestStatus:
    def test_shape_and_states(self, tmp_path, monkeypatch):
        monkeypatch.setattr(bs, "runtime_root", lambda: tmp_path / "rt")
        monkeypatch.setattr(bs, "runtime_site_packages",
                            lambda: tmp_path / "rt" / "site-packages")
        monkeypatch.setattr(bs, "_find_spec", lambda name: None)
        monkeypatch.setattr(bs, "_chromium_installed", lambda pkg=None: False)
        monkeypatch.setattr(bs, "_local_channels", lambda: ["msedge"])
        st = bs.status()
        for key in ("available", "found", "driver_ok", "runtime_installed",
                    "chromium_installed", "local_channels", "job"):
            assert key in st
        assert st["available"] is False
        assert st["local_channels"] == ["msedge"]


class TestStartInstall:
    def test_single_flight(self, monkeypatch):
        started = []

        class FakeThread:
            def __init__(self, target=None, args=(), **kw):
                self.args = args

            def start(self):
                started.append(self.args)

        monkeypatch.setattr(bs.threading, "Thread", FakeThread)
        _reset_job()
        try:
            assert bs.start_install("playwright") is True
            assert bs.start_install("playwright") is False
            assert started == [("playwright",)]
        finally:
            _reset_job()

    def test_unknown_kind_rejected(self):
        with pytest.raises(ValueError):
            bs.start_install("firefox")


@pytest.fixture()
def client():
    return TestClient(server.app)


class TestRest:
    def test_status_endpoint(self, client):
        r = client.get("/api/browser/status")
        assert r.status_code == 200
        body = r.json()
        assert "available" in body and "job" in body

    def test_install_conflict_409(self, client, monkeypatch):
        monkeypatch.setattr(bs, "start_install", lambda kind: False)
        r = client.post("/api/browser/install")
        assert r.status_code == 409

    def test_install_starts(self, client, monkeypatch):
        monkeypatch.setattr(bs, "start_install", lambda kind: True)
        r = client.post("/api/browser/install")
        assert r.status_code == 200
        assert r.json()["ok"] is True

    def test_uninstall_conflict_409(self, client, monkeypatch):
        monkeypatch.setattr(bs, "start_uninstall", lambda: False)
        r = client.post("/api/browser/uninstall")
        assert r.status_code == 409

    def test_uninstall_starts(self, client, monkeypatch):
        monkeypatch.setattr(bs, "start_uninstall", lambda: True)
        r = client.post("/api/browser/uninstall")
        assert r.status_code == 200
        assert r.json()["ok"] is True

    def test_install_chromium_starts(self, client, monkeypatch):
        monkeypatch.setattr(bs, "start_install", lambda kind: True)
        r = client.post("/api/browser/install-chromium")
        assert r.status_code == 200
        assert r.json()["ok"] is True