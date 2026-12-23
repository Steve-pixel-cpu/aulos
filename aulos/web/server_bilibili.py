# server_bilibili.py — REST: 摸鱼电台 · B站视频（server 包拆分的第 3 步）
#
# 纯音频: 搜索/直链/音频流本地代理。从 server.py 原样搬移;
# 复用 server_music 的 _music_call 502 包装。
"""Aulos web — B 站音频代理 API。"""
from __future__ import annotations

from fastapi import Request
from fastapi.responses import StreamingResponse

from aulos.web.server_common import app
from aulos.web.server_music import _music_call
import aulos.radio.bilibili as _bili

# 顺序代理给 <audio> 用。前端 B 站播放与网易云共用一条播放条: 直链走
# 本地 /api/bili/stream, 不直连 B 站 CDN（防盗链只认 B 站 Referer,
# 浏览器从 localhost 会 403）。


@app.get("/api/bili/search")
async def api_bili_search(kw: str = "", limit: int = 30):
    return await _music_call(_bili.search_videos, kw, limit)


@app.get("/api/bili/url")
async def api_bili_url(bvid: str = ""):
    """拿音频直链信息; 前端不直接用它连 CDN, 而是拿 token 走 /stream。"""
    token = _bili.make_stream_token(bvid)
    url = await _music_call(_bili.get_audio_url, bvid)
    return {"source": "bili", "id": bvid, "token": token, "url": url}


@app.get("/api/bili/stream")
async def api_bili_stream(request: Request, token: str = ""):
    """音频流本地代理: 带 B 站 Referer 拉直链, 逐块转发给前端 <audio>。
    Range 透传: 浏览器读流会带 Range, seek 也会发二次 Range(206), 透传给 CDN。"""
    range_h = request.headers.get("range")
    status, ctype, crange, clen, chunks = await _music_call(
        _bili.stream_audio, token, range_h)
    headers = {"Content-Type": ctype}
    if crange:
        headers["Content-Range"] = crange
        headers["Accept-Ranges"] = "bytes"
    if clen:
        # 时长可求的关键: 没有 Content-Length 浏览器把流当无限流,
        # duration=Infinity, 播放条既画不了进度也 seek 不了。
        headers["Content-Length"] = clen
    return StreamingResponse(chunks, status_code=status, headers=headers)


@app.get("/api/bili/download")
async def api_bili_download(bvid: str = "", filename: str = "", save: int = 0):
    """下载 B 站视频的音轨: 换 token → stream_audio(token, None) 全量
    （不传 Range 即 200 整段流）→ attachment。防盗链由 stream_audio 消化,
    文件名/扩展名处理与 /api/music/download 共用同一套。
    save=1 与网易云同款: 服务器端直落配置目录, 返回 {saved, size}。"""
    from aulos.web.server_music import (_save_audio_file, disposition_headers,
                                        sanitize_filename)

    token = _bili.make_stream_token(bvid)
    status, ctype, crange, clen, chunks = await _music_call(
        _bili.stream_audio, token, None)
    base = sanitize_filename(filename, fallback="bili-audio")
    ext = ".flac" if "flac" in (ctype or "") else ".m4a"
    if not base.lower().endswith(ext):
        base = f"{base}{ext}"
    if save:
        return await _save_audio_file(chunks, base)
    return StreamingResponse(chunks, media_type=ctype,
                             headers=disposition_headers(base, clen))
