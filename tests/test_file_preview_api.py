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
