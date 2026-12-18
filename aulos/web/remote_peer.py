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
import urllib.parse
from dataclasses import dataclass
from typing import Optional

import aiohttp

from aulos.config import SETTINGS_FILE

log = logging.getLogger("aulos.remote_peer")

_LIST_TTL = 15.0       # 远端会话列表缓存秒数(远端轮询频率量级; 过期踢后台刷新, 永不阻塞请求)
_LIST_TIMEOUT = aiohttp.ClientTimeout(total=4.0)   # 列表拉取超时: 失败即降级纯本地, 不拖慢首屏
_STALE_TTL = 60.0      # 刷新失败后旧列表最长保留时长, 过后从侧栏剔除
_PROXY_TIMEOUT = aiohttp.ClientTimeout(total=30, connect=5)
_BACKOFF_BASE = 4.0    # 刷新失败退避基数(秒): 4→8→16→…封顶 120
_BACKOFF_MAX = 120.0


# ---------------------------------------------------------------------------
# 共享 HTTP 会话(连接池复用): 经慢速隧道(UU 映射等)每次新建 ClientSession
# 都要重付 TCP 握手; 单例 + keepalive 让列表刷新/透传/WS 复用同一条连接。
# 绑定主 loop; 关闭钩子见 aclose_shared_session(app shutdown 时调用)。
# ---------------------------------------------------------------------------

_session: Optional[aiohttp.ClientSession] = None


def _shared_session() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(
            timeout=_PROXY_TIMEOUT,
            connector=aiohttp.TCPConnector(limit=8, ttl_dns_cache=300,
                                           enable_cleanup_closed=True))
    return _session


async def aclose_shared_session() -> None:
    global _session
    if _session is not None and not _session.closed:
        await _session.close()
    _session = None


# ---------------------------------------------------------------------------
# peer 配置
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RemotePeer:
    base: str    # 规范化 base(无尾斜杠, http(s)://)
    token: str   # 远端实例的 aulos token(64-hex)


def load_peer(settings_file=None) -> Optional[RemotePeer]:
    """读本机 settings.json 的 remote 键, 规范化为 RemotePeer; 缺/坏 → None。

    带 mtime 缓存: 文件未变化时零磁盘 IO(此前每请求读两次盘——
    is_remote 与 proxy_request 各一次, 高频列表轮询下纯属浪费)。
    settings_file 参数供测试注入隔离文件(绕过缓存)。
    """
    path = settings_file or SETTINGS_FILE
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        _peer_cache.clear()
        return None
    if _peer_cache.get("mtime") == mtime:
        return _peer_cache.get("peer")
    peer = _load_peer_uncached(path)
    _peer_cache.clear()
    if peer is not None:
        _peer_cache["mtime"] = mtime
        _peer_cache["peer"] = peer
    return peer


_peer_cache: dict = {}


def _load_peer_uncached(path) -> Optional[RemotePeer]:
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
        self._failures: int = 0   # 连续失败次数(指数退避)

    def get(self) -> list:
        if load_peer() is None:
            return []
        now = time.monotonic()
        # 失败退避: 距上次失败不足 backoff 秒则不再踢刷新(隧道抖动/远端
        # 停机时避免每 15s 空打一次超时任务在 loop 里堆积)
        backoff = min(_BACKOFF_BASE * (2 ** self._failures), _BACKOFF_MAX) \
            if self._failures else 0.0
        fresh = bool(self.fetched_at) and now - self.fetched_at < _LIST_TTL
        cooled = self.failed_at and now - self.failed_at < backoff
        stale_expired = bool(self.failed_at) and now - self.failed_at > _STALE_TTL
        if not fresh and not cooled:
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
            async with _shared_session().get(
                    f"{peer.base}/api/sessions",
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
            if not _same_items(self.items, items):
                self.items = items
            self.ids = frozenset(str(it.get("id")) for it in items)
            self.fetched_at = time.monotonic()
            self.failed_at = 0.0
            self._failures = 0
            log.info("remote peer %s: %d sessions", peer.base, len(items))
        except Exception as e:
            # 保留旧 items 供 stale 窗口内展示; failed_at 供剔除判定;
            # 失败计数驱动指数退避(4→8→16…封顶 120s), 打不通就少打
            self._failures += 1
            if not self.failed_at:
                self.failed_at = time.monotonic()
            log.warning("remote peer list refresh failed (x%d, backoff %.0fs): %s",
                        self._failures,
                        min(_BACKOFF_BASE * (2 ** self._failures), _BACKOFF_MAX), e)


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

    **纯读缓存, 永不阻塞**: 命中远端 id 集合 → True; 否则立即 False
    (踢一个后台刷新供后续请求使用)。此前实现会在未命中时同步等一次
    远端列表拉取(最长 timeout 秒)——9 个热点端点(messages/WS/rename/
    archive/pin/workdir/delete/allow-rules/permissions)每个本地会话
    请求都可能被远端 RTT 拖住, 走慢速隧道(UU 映射等)时整页卡顿。
    代价: 进程刚启动、首次列表还在路上的几百毫秒窗口内, 点开远端会话
    会落回本地语义 404——远端列表由 /api/sessions 的首屏 wait_first
    兜底(侧栏先于一切交互渲染), 实际影响可忽略。
    """
    if not sid:
        return False
    if sid in _cache.ids:
        return True
    if load_peer() is None:
        return False
    _cache.get()   # TTL 过期则踢后台刷新(不等待), 供后续请求命中
    return False


# ---------------------------------------------------------------------------
# REST 透传
# ---------------------------------------------------------------------------

async def proxy_request(method: str, path: str,
                        *, json_body=None, params=None) -> "Response":
    """把本地收到的请求原样转发到远端同路径, 响应原样回传。

    返回 fastapi.Response(状态码/body/content-type 保真), 调用方直接
    return。远端不可达 → 502, 超时 → 504(detail 会被前端 toast 显示)。
    用模块级共享 ClientSession(连接池复用)——经隧道每次新建要重付握手。"""
    from fastapi.responses import Response
    peer = load_peer()
    if peer is None:
        return Response(status_code=502, content=json.dumps(
            {"detail": "remote peer not configured"}),
            media_type="application/json")
    try:
        async with _shared_session().request(
                method, f"{peer.base}{path}", json=json_body, params=params,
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
    # 远端 WS 门禁只认 query token 或 cookie(浏览器 WS 无法自定义 header,
    # 当年就这么设计的——见 server.py ws_endpoint), header 会被 403 拒掉。
    # 中继与浏览器同通道: token 走 ?token= query。
    url = (f"{peer.base}/ws/{session_id}"
           + "?token=" + urllib.parse.quote(peer.token, safe=""))
    try:
        async with _shared_session().ws_connect(url,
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
