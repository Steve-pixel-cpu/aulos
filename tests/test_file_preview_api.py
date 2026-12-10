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


def test_api_file_handles_missing_and_binary(tmp_path: Path):
    bin_file = tmp_path / "demo.bin"
    bin_file.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")

    with pytest.raises(HTTPException) as exc_miss:
        server._read_preview_file("nope.py", str(tmp_path))
    assert exc_miss.value.status_code == 404

    with pytest.raises(HTTPException) as exc_bin:
        server._read_preview_file("demo.bin", str(tmp_path))
    assert exc_bin.value.status_code == 415
