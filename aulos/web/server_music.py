# server_music.py — REST: 摸鱼电台（server 包拆分的第 2 步）
#
# 在线只读代理（搜索/直链/歌词）+ 本地曲库读写, 不碰会话/模型状态。
# 从 server.py 原样搬移; 路由挂在 server_common.app 上, server.py import
# 本模块完成注册。
"""Aulos web — 摸鱼电台 API。"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from fastapi import Body, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from aulos.web.server_common import app
import aulos.radio.music as _music
from aulos.i18n import t

# 在线部分（搜索/直链/歌词）上游失败转 502; 本地曲库是文件读写:
# KeyError→404（歌单/收藏不存在）, ValueError→400（参数非法）,
# 不走 _music_call（那是给上游 502 用的包装）。


async def _music_call(fn, *args, **kwargs):
    """统一的 502 包装: 上游失败不往客户端抛裸 500。"""
    try:
        return fn(*args, **kwargs)
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))


def _library_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except KeyError as e:
        raise HTTPException(status_code=404, detail=t("server_music.001", {"p0": e.args[0]}))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/music/library")
async def api_music_library():
    """整个本地曲库（收藏 + 自定义歌单）。"""
    return _music.list_library()


# ---- 收藏 ----

@app.post("/api/music/favorites")
async def api_music_fav_add(payload: Optional[dict] = Body(None)):
    if not isinstance(payload, dict) or not isinstance(payload.get("songs"), list):
        raise HTTPException(status_code=400, detail=t("server_music.002"))
    return _music.add_favorites(payload["songs"])


@app.delete("/api/music/favorites/{song_id}")
async def api_music_fav_remove(song_id: str, source: str = "netease"):
    return _library_call(_music.remove_favorite, song_id, source)


# ---- 自定义播放列表 ----

@app.post("/api/music/playlists")
async def api_music_pl_create(payload: Optional[dict] = Body(None)):
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail=t("server_music.003"))
    return _library_call(_music.create_playlist,
                         payload.get("name"), payload.get("songs"))


@app.patch("/api/music/playlists/{pid}")
async def api_music_pl_rename(pid: int, payload: Optional[dict] = Body(None)):
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail=t("server_music.004"))
    return _library_call(_music.rename_playlist, pid, payload.get("name"))


@app.delete("/api/music/playlists/{pid}")
async def api_music_pl_delete(pid: int):
    return _library_call(_music.delete_playlist, pid)


@app.post("/api/music/playlists/{pid}/songs")
async def api_music_pl_add_songs(pid: int, payload: Optional[dict] = Body(None)):
    if not isinstance(payload, dict) or not isinstance(payload.get("songs"), list):
        raise HTTPException(status_code=400, detail=t("server_music.005"))
    return _library_call(_music.add_to_playlist, pid, payload["songs"])


@app.delete("/api/music/playlists/{pid}/songs/{song_id}")
async def api_music_pl_remove_song(pid: int, song_id: str, source: str = "netease"):
    return _library_call(_music.remove_from_playlist, pid, [song_id], source)


@app.get("/api/music/search")
async def api_music_search(kw: str = "", limit: int = 30):
    return await _music_call(_music.search_songs, kw, limit)


@app.get("/api/music/url")
async def api_music_url(id: int, br: int = 128000):
    """播放直链。VIP/无版权歌 url 为 None, 前端按「跳过」处理。"""
    return await _music_call(_music.song_url, id, br)


# ---- 下载（流式代理转 attachment）----
# 直链带时效签名且防盗链, 浏览器拿 url 直连不可靠 → 由后端现取现用转发。
# 前端把想要的文件名放在 query 上, 最终名以 sanitize 后的为准（服务端
# 统一负责扩展名, 前端不用猜 content-type）。

_FILENAME_CLEAN_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def sanitize_filename(name: str, fallback: str = "audio") -> str:
    """文件名白名单化: 去 Windows 非法字符/控制符, 压缩空白, 限长。
    纯标题近 80 字符 + 扩展名, 任何文件系统都放得下。"""
    s = _FILENAME_CLEAN_RE.sub(" ", str(name or ""))
    s = re.sub(r"\s+", " ", s).strip().strip(".")
    if len(s) > 80:
        s = s[:80].rstrip()
    return s or fallback


def disposition_headers(filename: str, clen: Optional[int]) -> dict:
    """attachment 头: RFC 5987 编码中文文件名, ASCII 兜底防老解析器乱码。"""
    ascii_name = filename.encode("ascii", "ignore").decode("ascii").strip() or "audio"
    headers = {
        "Content-Disposition":
            f'attachment; filename="{ascii_name}"; '
            f"filename*=UTF-8''{quote(filename)}",
    }
    if clen:
        headers["Content-Length"] = str(clen)
    return headers


@app.get("/api/music/download")
async def api_music_download(id: int, br: int = 320000, filename: str = "",
                             save: int = 0):
    """下载网易云歌曲: 现取直链 → 流式转发为 attachment。
    VIP/无版权（url=None）拿不到直链, 与播放同一限制 → 404。
    save=1: 服务器端直落配置的下载文件夹（settings.json musicDownloadDir）
    —— 页面跑在壳里, 服务器就是本机进程, 直接写盘比 blob/原生对话框链
    路可靠（旧壳/浏览器都没有 save_music_file 桥）。成功返回 JSON:
    {saved: 落盘路径, size}; 目录未配置/已失效 → 409, 前端回退浏览器下载。
    重名自动追加 (2)(3)… 不覆盖已有文件。"""
    info = await _music_call(_music.song_url, id, br)
    if not info.get("url"):
        raise HTTPException(status_code=404, detail=t("server_music.006"))
    ext = str(info.get("type") or "mp3").split("?")[0]
    ext = re.sub(r"[^A-Za-z0-9]", "", ext)[:5] or "mp3"
    base = sanitize_filename(filename)
    if not base.lower().endswith("." + ext.lower()):
        base = f"{base}.{ext}"
    ctype, clen, chunks = await _music_call(
        _music.open_audio_stream, info["url"])
    if save:
        return await _save_audio_file(chunks, base)
    return StreamingResponse(chunks, media_type=ctype,
                             headers=disposition_headers(base, clen))


def _download_dir() -> Path:
    """settings.json musicDownloadDir → Path; 未配置/非目录返回 None。
    惰性 import server（本模块被 server.py 尾部 import, 顶层反向 import
    会循环）; 读 SETTINGS_FILE 与 _read_setting 同源, 测试 monkeypatch
    server.SETTINGS_FILE 即可隔离。"""
    import aulos.server as server
    try:
        data = json.loads(server.SETTINGS_FILE.read_text(encoding="utf-8"))
        d = str(data.get("musicDownloadDir") or "").strip()
    except (OSError, ValueError, AttributeError):
        return None
    if not d:
        return None
    p = Path(d)
    return p if p.is_dir() else None


def _unique_target(directory: Path, filename: str) -> Path:
    """目标文件重名时追加 (2)(3)…: 下载是"再来一次"的常见操作, 覆盖会
    静默丢掉上一次的文件, 用户很难接受。"""
    target = directory / filename
    if not target.exists():
        return target
    stem = target.stem
    suffix = target.suffix
    n = 2
    while True:
        cand = directory / f"{stem} ({n}){suffix}"
        if not cand.exists():
            return cand
        n += 1


async def _save_audio_file(chunks, filename: str):
    """把音频块序列写到下载文件夹。目录未配置/失效 → 409（前端按"没配
    置"处理, 走浏览器下载兜底）; 写盘失败 → 500（真实 IO 错误, 要可见）。"""
    directory = _download_dir()
    if directory is None:
        raise HTTPException(
            status_code=409,
            detail=t("server_music.007"),
        )
    target = _unique_target(directory, filename)
    size = 0
    # 线程池里逐块写, 不阻塞事件循环（音频几 MB, 64KB 一块）
    import anyio

    def _write() -> int:
        n = 0
        with open(target, "wb") as f:
            for block in chunks:
                f.write(block)
                n += len(block)
        return n

    try:
        size = await anyio.to_thread.run_sync(_write)
    except OSError as e:
        raise HTTPException(
            status_code=500,
            detail=t("server_music.008", {"p0": str(e)}),
        ) from e
    return JSONResponse({"saved": str(target), "size": size})


@app.post("/api/music/open-dir")
async def api_music_open_dir():
    """设置页「打开下载文件夹」: 资源管理器/Finder 打开 musicDownloadDir。
    未配置/目录不存在 → 409（按钮调用方据此 toast）; 打开失败 → 500。
    跨平台打开与 /api/open-config 同一套打法。"""
    directory = _download_dir()
    if directory is None:
        raise HTTPException(status_code=409, detail=t("server_music.007"))
    import sys
    try:
        if sys.platform == "win32":
            os.startfile(str(directory))
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(directory)])
        else:
            subprocess.Popen(["xdg-open", str(directory)])
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=t("server_settings.061", {"p0": e}),
        ) from e
    return {"ok": True}


@app.get("/api/music/lyric")
async def api_music_lyric(id: int):
    return await _music_call(_music.song_lyric, id)
