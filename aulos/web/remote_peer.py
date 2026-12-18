# ============================================================================
# 远程实例联邦: 本地 server 把配置的远程 aulos 实例的会话列表合并进来,
# 点开远程会话时本地 server 透明代理(历史走 REST 透传, 实时对话走 WS 双向
# 中继)。壳与前端零改动——侧栏一个列表, 两边会话同样操作。
#
# 配置: 本机 ~/.aulos/settings.json 新键
#   {"remote": {"url": "http://192.168.x.x:8000", "token": "<远端 token>"}}
# 缺失/损坏 → None = 纯本地模式。删除该键即回到纯本地。
#
# 安全: remote token 只存在于本地 server 的出站请求头里, 不进前端页面;
# 本地 /api/* 的连接门禁(_token_gate)照常独立生效。
# ============================================================================

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from typing import Optional

import aiohttp

from aulos.config import SETTINGS_FILE

log = logging.getLogger("aulos.remote_peer")

_LIST_TTL = 5.0        # 远端会话列表缓存秒数(侧栏轮询频率量级)
_LIST_TIMEOUT = aiohttp.ClientTimeout(total=4.0)   # 列表拉取超时: 失败即降级纯本地, 不拖慢首屏
_STALE_TTL = 60.0      # 刷新失败后旧列表最长保留时长, 过后从侧栏剔除
_PROXY_TIMEOUT = aiohttp.ClientTimeout(total=30, connect=5)


# ---------------------------------------------------------------------------
# peer 配置
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RemotePeer:
    base: str    # 规范化 base(无尾斜杠, http(s)://)
    token: str   # 远端实例的 aulos token(64-hex)


def load_peer(settings_file=None) -> Optional[RemotePeer]:
    """读本机 settings.json 的 remote 键, 规范化为 RemotePeer; 缺/坏 → None。

    每次调用都重读文件(轻量), 配置改动无需重启进程。settings_file 参数
    供测试注入隔离文件。
    """
    path = settings_file or SETTINGS_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    cfg = data.get("remote")
    if not isinstance(cfg, dict):
        return None
    url = str(cfg.get("url") or "").strip()
    token = str(cfg.get("token") or "").strip()
    if not url or not token:
        return None
    if "://" not in url:
        url = "http://" + url
    return RemotePeer(base=url.rstrip("/"), token=token)


def _auth(peer: RemotePeer) -> dict:
    return {"x-aulos-token": peer.token}


# ---------------------------------------------------------------------------
# 远端会话列表(带 TTL 缓存 + 失败降级)
# ---------------------------------------------------------------------------

class _ListCache:
    """远端列表缓存: (items, fetched_at, failed_at)。

    - 新鲜期内直接用缓存; 过期后后台刷新(不阻塞调用方, stale-while-revalidate)
    - 刷新失败: 保留旧数据至 stale_ttl(60s) 后剔除 → 远端短暂失联时列表
      不闪空; 长期失联则从列表消失, 不报错(纯本地降级)
    - id 集合供 is_remote() 判定(与 items 同生命周期)"""

    def __init__(self) -> None:
        self.items: list[dict] = []
        self.ids: frozenset = frozenset()
        self.fetched_at: float = 0.0
        self.failed_at: float = 0.0
        self._task: Optional[asyncio.Task] = None

    def get(self) -> list:
        if load_peer() is None:
            return []
        now = time.monotonic()
        fresh = bool(self.fetched_at) and now - self.fetched_at < _LIST_TTL
        stale_expired = bool(self.failed_at) and now - self.failed_at > _STALE_TTL
        if not fresh:
            self._kick_refresh()
        if stale_expired:
            self.items = []
            self.ids = frozenset()
        return self.items

    def _kick_refresh(self) -> None:
        if self._task and not self._task.done():
            return   # 已有刷新在途
        try:
            loop = asyncio.get_running_loop()
            self._task = loop.create_task(self._refresh())
            return
        except RuntimeError:
            pass   # 线程池上下文: 走下面的主 loop 投递
        if _MAIN_LOOP is not None and _MAIN_LOOP.is_running():
            fut = asyncio.run_coroutine_threadsafe(self._refresh(), _MAIN_LOOP)
            self._task = _FutureDone(fut)   # 主 loop 挂了: 下次调用重试

    async def _refresh(self) -> None:
        peer = load_peer()
        if peer is None:
            self.items, self.ids, self.failed_at = [], frozenset(), time.monotonic()
            return
        try:
            async with aiohttp.ClientSession(timeout=_LIST_TIMEOUT) as s:
                async with s.get(f"{peer.base}/api/sessions",
                                 headers=_auth(peer)) as r:
                    if r.status != 200:
                        raise ConnectionError(
                            f"remote /api/sessions -> HTTP {r.status}")
                    data = await r.json()
            items = [it for it in (data.get("sessions") or [])
                     if isinstance(it, dict) and it.get("id")]
            for it in items:
                it["remote"] = True   # 前端分组依据(s.remote); 旧前端忽略该字段
            # 防闪: 内容比对——与缓存里现值完全一致时保持旧 items 引用不变,
            # 下游(合并响应/前端签名比对)据此跳过无谓重绘, 远端轮询不再
            # 引发侧栏抖动
            if _same_items(self.items, items):
                self.items = self.items   # 引用保持
            else:
                self.items = items
            self.ids = frozenset(str(it.get("id")) for it in items)
            self.fetched_at = time.monotonic()
            self.failed_at = 0.0
            log.info("remote peer %s: %d sessions", peer.base, len(items))
        except Exception as e:
            # 保留旧 items 供 stale 窗口内展示; failed_at 供剔除判定
            if not self.failed_at:
                self.failed_at = time.monotonic()
            log.warning("remote peer list refresh failed: %s", e)


def _same_items(a: list, b: list) -> bool:
    """列表内容等价(忽略 dict 顺序): id/mtime/title/pinned/archived/
    message_count/workdir 任一变化即不等。"""
    if len(a) != len(b):
        return False
    key = lambda it: (it.get("id"), it.get("mtime"), it.get("title"),
                      it.get("pinned"), it.get("archived"),
                      it.get("message_count"), it.get("workdir"))
    return [key(it) for it in a] == [key(it) for it in b]


_cache = _ListCache()

_MAIN_LOOP = None   # uvicorn 主事件循环, 供线程池上下文投递刷新任务


def set_main_loop(loop) -> None:
    global _MAIN_LOOP
    _MAIN_LOOP = loop


class _FutureDone:
    """concurrent.futures.Future 适配: 只暴露缓存踢发需要的 done()。"""

    __slots__ = ("_f",)

    def __init__(self, f) -> None:
        self._f = f

    def done(self) -> bool:
        return self._f.done()


async def _refresh_once() -> None:
    """等待一次列表刷新完成(去重: 复用在途任务)。供 is_remote 有界等待。

    _task 可能是 asyncio.Task(主 loop 内踢发)或 _FutureDone(线程池经
    run_coroutine_threadsafe 投递)——后者不能 shield, 轮询等完成。"""
    t = _cache._task
    if t is not None and not t.done():
        if isinstance(t, _FutureDone):
            while not t.done():
                await asyncio.sleep(0.05)
            return
        await asyncio.shield(t)
        return
    _cache._task = asyncio.get_running_loop().create_task(_cache._refresh())
    await asyncio.shield(_cache._task)


def remote_sessions_sync() -> list:
    """远端会话列表(缓存优先, 过期后台刷新)。失败/未配置 → 空列表。"""
    return _cache.get()


def remote_sessions(wait_first: bool = False, timeout: float = 2.0) -> list:
    """远端会话列表: 缓存优先; 空/过期时踢后台刷新。

    wait_first=True(同步线程池上下文, 如 /api/sessions 列表处理器):
    首次调用(从未拉过)阻塞至多 timeout 让刷新落地, 避免首屏恒空;
    之后永不阻塞(TTL 后台刷新兜底)。跨线程用 concurrent 等待替代
    loop.run_until_complete(主 loop 由 uvicorn 持有, 不能从工作线程驱动)。
    """
    if load_peer() is None:
        return []
    cache = _cache
    cache.get()   # 未过期时直接返回; 过期则踢后台任务
    if cache.items or cache.fetched_at or cache.failed_at or not wait_first:
        return cache.items
    # 冷启动首屏: 轮询等后台任务首次落地(任务跑在主 loop, 这里只是等结果)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cache.fetched_at or cache.failed_at:
            break
        time.sleep(0.05)
    return cache.items


async def is_remote(sid: str, timeout: float = 6.0) -> bool:
    """sid 是否属于远端实例。分流短路用, 处处都在 async 处理器内。

    未命中且缓存过期/为空时, 有界等待一次刷新再判——覆盖"进程刚启动、
    首次列表还在路上, 用户已点开远端会话"的时序。远端不可达时按 False
    处理(退回本地语义, 本地 handler 自然 404)。
    """
    if sid and sid in _cache.ids:
        return True
    if load_peer() is None:
        return False
    try:
        await asyncio.wait_for(_refresh_once(), timeout=timeout)
    except (asyncio.TimeoutError, Exception):
        return False
    return sid in _cache.ids


# ---------------------------------------------------------------------------
# REST 透传
# ---------------------------------------------------------------------------

async def proxy_request(method: str, path: str,
                        *, json_body=None, params=None) -> "Response":
    """把本地收到的请求原样转发到远端同路径, 响应原样回传。

    返回 fastapi.Response(状态码/body/content-type 保真), 调用方直接
    return。远端不可达 → 502, 超时 → 504(detail 会被前端 toast 显示)。
    每次“请求建一个 ClientSession”——V1 取简单; 服务端单 loop, 后续
    可换模块级共享 session。"""
    from fastapi.responses import Response
    peer = load_peer()
    if peer is None:
        return Response(status_code=502, content=json.dumps(
            {"detail": "remote peer not configured"}),
            media_type="application/json")
    try:
        async with aiohttp.ClientSession(timeout=_PROXY_TIMEOUT) as s:
            async with s.request(method, f"{peer.base}{path}",
                                 json=json_body, params=params,
                                 headers=_auth(peer)) as r:
                body = await r.read()
                return Response(status_code=r.status, content=body,
                                media_type=r.headers.get(
                                    "content-type", "application/json"))
    except (asyncio.TimeoutError, TimeoutError):
        return Response(status_code=504, content=json.dumps(
            {"detail": "remote peer timeout"}),
            media_type="application/json")
    except Exception as e:
        return Response(status_code=502, content=json.dumps(
            {"detail": f"remote peer unreachable: {e}"}),
            media_type="application/json")


# ---------------------------------------------------------------------------
# WS 中继
# ---------------------------------------------------------------------------

async def relay_ws(browser_ws, session_id: str) -> None:
    """本地 /ws/{sid} 连接双向中继到远端 /ws/{sid}。

    纯透传 JSON 文本帧(协议不懂析): busy_sync / permission_response /
    set_* / 事件流全部类型天然兼容。任一侧断开即双侧清理。
    附件以 base64 内嵌在 user 帧里, 文本帧直通, 无特殊处理。"""
    peer = load_peer()
    if peer is None:
        await browser_ws.close(code=1013)
        return
    try:
        async with aiohttp.ClientSession(timeout=_PROXY_TIMEOUT) as s:
            async with s.ws_connect(f"{peer.base}/ws/{session_id}",
                                    headers=_auth(peer)) as rws:

                async def pump_local_to_remote() -> None:
                    while True:
                        raw = await browser_ws.receive_text()
                        await rws.send_str(raw)

                async def pump_remote_to_local() -> None:
                    async for msg in rws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            await browser_ws.send_text(msg.data)
                        elif msg.type in (aiohttp.WSMsgType.CLOSE,
                                          aiohttp.WSMsgType.ERROR,
                                          aiohttp.WSMsgType.CLOSED):
                            break

                done, pending = await asyncio.wait(
                    [asyncio.ensure_future(pump_local_to_remote()),
                     asyncio.ensure_future(pump_remote_to_local())],
                    return_when=asyncio.FIRST_COMPLETED)
                for t in pending:
                    t.cancel()
                for t in done:   # 唤醒已完成任务的异常, 避免悬挂告警
                    try:
                        t.result()
                    except (asyncio.CancelledError, Exception):
                        pass
    except Exception as e:
        log.info("relay /ws/%s closed: %s", session_id, e)
        try:
            await browser_ws.close(code=1011)
        except Exception:
            pass
