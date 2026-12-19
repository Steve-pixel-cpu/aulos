"""Tests for GET /api/file read-only file preview logic."""
from __future__ import annotations

from pathlib import Path
import pytest
from fastapi import HTTPException

from aulos import server


def test_api_file_reads_relative_bare_and_file_uri(tmp_path: Path):
    sub = tmp_path / "static"
    sub.mkdir()
    target = sub / "app.css"
    target.write_text("body {\n  color: red;\n}\n", encoding="utf-8")

    # 1. 相对路径
    d1 = server._read_preview_file("static/app.css", str(tmp_path))
    assert d1["name"] == "app.css"
    assert d1["rel_path"] == "static/app.css"
    assert d1["ext"] == "css"
    assert d1["total_lines"] == 4
    assert "color: red;" in d1["content"]

    # 2. 裸文件名自动浅搜定位
    d2 = server._read_preview_file("app.css", str(tmp_path))
    assert d2["rel_path"] == "static/app.css"

    # 3. file:/// URI + #L 行号锚点
    uri = target.as_uri() + "#L2-L3"
    d3 = server._read_preview_file(uri, str(tmp_path))
    assert d3["name"] == "app.css"


def test_api_file_workdir_guard(tmp_path: Path):
    """权限收敛: 只读会话 workdir 树内文件(20261210)。"""
    inside = tmp_path / "src"
    inside.mkdir()
    (inside / "ok.py").write_text("print('hi')\n", encoding="utf-8")

    # workdir 树外的绝对路径: 403（用 tmp_path 的兄弟目录, 真正的树外）
    outside = tmp_path.parent / "aulos-guard-outside"
    outside.mkdir(exist_ok=True)
    secret = outside / "secret.txt"
    secret.write_text("top secret\n", encoding="utf-8")

    # 无 workdir: 一律 400(不再退化到 cwd 搜全仓库)
    with pytest.raises(HTTPException) as exc_nowd:
        server._read_preview_file("ok.py", "")
    assert exc_nowd.value.status_code == 400

    # 无效 workdir 目录: 同样 400
    with pytest.raises(HTTPException) as exc_bad:
        server._read_preview_file("ok.py", str(tmp_path / "nonexistent"))
    assert exc_bad.value.status_code == 400

    # workdir 树外的绝对路径: 403
    with pytest.raises(HTTPException) as exc_out:
        server._read_preview_file(str(secret), str(tmp_path))
    assert exc_out.value.status_code == 403

    # 树内相对路径正常读
    d = server._read_preview_file("src/ok.py", str(tmp_path))
    assert d["name"] == "ok.py"

    # 树内 file:/// URI 正常读
    d2 = server._read_preview_file((inside / "ok.py").as_uri(), str(tmp_path))
    assert d2["rel_path"] == "src/ok.py"


def test_api_file_handles_missing_and_binary(tmp_path: Path):
    bin_file = tmp_path / "demo.bin"
    bin_file.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")

    with pytest.raises(HTTPException) as exc_miss:
        server._read_preview_file("nope.py", str(tmp_path))
    assert exc_miss.value.status_code == 404

    with pytest.raises(HTTPException) as exc_bin:
        server._read_preview_file("demo.bin", str(tmp_path))
    assert exc_bin.value.status_code == 415


def test_api_file_web_root_path(tmp_path: Path):
    """20261215: Web 项目里常见的站点根路径 /static/app.css 应按 workdir 根解析。"""
    sub = tmp_path / "static"
    sub.mkdir()
    (sub / "app.css").write_text("body {}\n", encoding="utf-8")
    d = server._read_preview_file("/static/app.css", str(tmp_path))
    assert d["rel_path"] == "static/app.css"
    assert d["matched_by"] == "exact"


def test_api_file_fuzzy_paths(tmp_path: Path):
    """原路径缺失时按文件名+目录片段定位真实文件（模型常少写一层/用隐藏目录）。"""
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "latest.json").write_text("{}", encoding="utf-8")
    d = server._read_preview_file("latest.json", str(tmp_path))
    assert d["rel_path"] == "dist/latest.json"
    assert d["matched_by"] == "name"

    cargo = tmp_path / "src-tauri" / ".cargo"
    cargo.mkdir(parents=True)
    (cargo / "config.toml").write_text("[build]\n", encoding="utf-8")
    d = server._read_preview_file(".cargo/config.toml", str(tmp_path))
    assert d["rel_path"] == "src-tauri/.cargo/config.toml"

    # 少写一层目录: src-tauri/main.rs → src-tauri/src/main.rs（公共前缀打分）
    rs = tmp_path / "src-tauri" / "src"
    rs.mkdir(parents=True)
    (rs / "main.rs").write_text("fn main() {}\n", encoding="utf-8")
    d = server._read_preview_file("src-tauri/main.rs", str(tmp_path))
    assert d["rel_path"] == "src-tauri/src/main.rs"
    assert d["matched_by"] == "name"

    # 深层(>4 层)文件也能按裸文件名找到, 旧实现只有 4 层
    deep = tmp_path / "a" / "b" / "c" / "d" / "e"
    deep.mkdir(parents=True)
    (deep / "deep.txt").write_text("deep\n", encoding="utf-8")
    d = server._read_preview_file("deep.txt", str(tmp_path))
    assert d["rel_path"] == "a/b/c/d/e/deep.txt"


def test_api_file_fuzzy_ambiguity_and_globs(tmp_path: Path):
    """多个同名文件且与原路径毫无目录关联时不猜; 通配符/家目录引用不解析。"""
    for name in ("a", "b"):
        d = tmp_path / name
        d.mkdir()
        (d / "dup.py").write_text("x = 1\n", encoding="utf-8")

    with pytest.raises(HTTPException) as exc_dup:
        server._read_preview_file("elsewhere/dup.py", str(tmp_path))
    assert exc_dup.value.status_code == 404

    with pytest.raises(HTTPException) as exc_glob:
        server._read_preview_file("a/*.py", str(tmp_path))
    assert exc_glob.value.status_code == 404

    with pytest.raises(HTTPException) as exc_tilde:
        server._read_preview_file("~/.aulos/settings.json", str(tmp_path))
    assert exc_tilde.value.status_code == 403


def test_api_file_suffix_dirs_budget_independent(tmp_path: Path, monkeypatch):
    """20261215 用户反馈: 根目录 KB, 真文件 KB/A/SRC/D/W.txt, 会话显示 SRC/D/W.txt。
    省略前导目录的引用走目录后缀探测, 不受文件扫描预算/无关文件数量影响。"""
    target = tmp_path / "A" / "SRC" / "D" / "W.txt"
    target.parent.mkdir(parents=True)
    target.write_text("hello\n", encoding="utf-8")
    noise = tmp_path / "Znoise"
    for i in range(20):
        d = noise / f"d{i:02d}"
        d.mkdir(parents=True)
        for j in range(10):
            (d / f"f{j}.dat").write_text("", encoding="utf-8")

    # 文件扫描预算压到 1: 旧实现(只靠全树扫描)必然找不到
    monkeypatch.setattr(server, "_FILE_SEARCH_MAX_ENTRIES", 1)
    for ref in ("SRC/D/W.txt", "src/d/w.txt"):
        d = server._read_preview_file(ref, str(tmp_path))
        assert d["rel_path"] == "A/SRC/D/W.txt"
        assert d["matched_by"] == "name"
