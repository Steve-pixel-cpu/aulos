# ============================================================================
# 远程实例联邦: 多实例注册表 + 健康探测 + 会话列表聚合 + REST/WS 透传
#
# 参考 opencode-rune 的 servers 设计:
#   - 规范化 URL 作为实例身份(小写 scheme/host、去默认端口/尾斜杠/query)
#   - 具名实例列表(可增删改), token 只落 settings.json、绝不回传前端
#   - /api/ping 健康状态机: unknown / healthy / unauthorized / unreachable
#   - 会话 id 命名空间 remote:<instance_id>:<raw_sid>: 路由确定, 不依赖
#     缓存命中; 多实例同 raw_sid 也不冲突
#   - 统一共享 aiohttp 连接池 + 禁用重定向 + DummyCookieJar, 凭据不泄漏
#   - 远端 WS 使用 Cookie: aulos_token=... 认证, 不走 ?token= query
#
# 配置兼容:
#   ~/.aulos/settings.json 新键 {"remote_instances": [{id,name,url,token}]}
#   旧键 {"remote": {url, token}} 只读迁移为 id="legacy"; 写入新键时移除旧键。
# ============================================================================

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
import urllib.parse
import uuid
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Optional

import aiohttp

from aulos.fsatomic import atomic_write_text
from aulos.i18n import t

log = logging.getLogger("aulos.remote_instances")

SETTINGS_KEY = "remote_instances"
LEGACY_KEY = "remote"
# 显式路径覆盖(测试可 monkeypatch); 默认 None = 调用时动态读 config.SETTINGS_FILE
SETTINGS_FILE = None
INSTANCE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")

_LIST_TTL = 15.0
_LIST_TIMEOUT = aiohttp.ClientTimeout(total=4.0)
_STALE_TTL = 60.0
_PROXY_TIMEOUT = aiohttp.ClientTimeout(total=30, connect=5)
_PROBE_TIMEOUT = aiohttp.ClientTimeout(total=4.0, connect=2.0)
_BACKOFF_BASE = 4.0
_BACKOFF_MAX = 120.0
_HEALTH_INTERVAL = 10.0


# ---------------------------------------------------------------------------
# 错误类型: 携带 i18n key, 由 REST 层翻译成 HTTPException
# ---------------------------------------------------------------------------

class RemoteConfigError(ValueError):
    def __init__(self, key: str, **params) -> None:
        self.key = key
        self.params = params
        super().__init__(key)

    def detail(self) -> str:
        return t(self.key, self.params)


class RemoteNotFound(LookupError):
    def detail(self) -> str:
        return t("server_settings.056")


# ---------------------------------------------------------------------------
# URL 规范化 / 实例模型
# ---------------------------------------------------------------------------

def canonicalize_url(raw) -> str:
    """规范化实例 base URL。

    接受无 scheme(补 http://)、去尾斜杠、去 query/fragment、去默认端口
    (http:80 / https:443)、scheme/host 小写; 拒绝非 http(s)、内嵌凭据、
    缺 host、非法端口、空白/控制字符。保留反向代理子路径。
    """
    s = str(raw or "").strip()
    if not s:
        raise RemoteConfigError("server_settings.047")
    if len(s) > 2048 or any(c.isspace() or ord(c) < 0x20 for c in s):
        raise RemoteConfigError("server_settings.053", p0=s[:80])
    if "://" not in s:
        s = "http://" + s
    try:
        parts = urllib.parse.urlsplit(s)
    except ValueError:
        raise RemoteConfigError("server_settings.053", p0=s[:80])
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise RemoteConfigError("server_settings.053", p0=s[:80])
    if parts.username is not None or parts.password is not None:
        raise RemoteConfigError("server_settings.053", p0=s[:80])
    try:
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise RemoteConfigError("server_settings.053", p0=s[:80])
    if not host:
        raise RemoteConfigError("server_settings.053", p0=s[:80])
    host = host.lower()
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        raise RemoteConfigError("server_settings.053", p0=s[:80])
    if port is not None and not (1 <= port <= 65535):
        raise RemoteConfigError("server_settings.053", p0=s[:80])
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None
    host_part = f"[{host}]" if ":" in host else host
    netloc = host_part + (f":{port}" if port is not None else "")
    path = (parts.path or "").rstrip("/")
    if path and not path.startswith("/"):
        path = "/" + path
    return f"{scheme}://{netloc}{path}"


def default_name(canonical_url: str) -> str:
    try:
        return (urllib.parse.urlsplit(canonical_url).netloc
                or canonical_url)[:80]
    except ValueError:
        return canonical_url[:80]


def _clean_name(name) -> str:
    return " ".join(str(name or "").split())[:80]


@dataclass(frozen=True)
class RemoteInstance:
    id: str
    name: str
    url: str
    token: str = field(repr=False)

    def auth_headers(self) -> dict:
        return {"x-aulos-token": self.token}


# ---------------------------------------------------------------------------
# 配置读写(mtime 缓存 + 旧键只读迁移 + 原子写)
# ---------------------------------------------------------------------------

_config_lock = threading.RLock()
_config_cache: dict = {"path": None, "stamp": None, "instances": ()}


def _invalidate_config_cache() -> None:
    with _config_lock:
        _config_cache["path"] = None
        _config_cache["stamp"] = None
        _config_cache["instances"] = ()


def _parse_new_instances(raw_list: list) -> list[RemoteInstance]:
    out: list[RemoteInstance] = []
    seen_ids: set[str] = set()
    seen_urls: set[str] = set()
    for raw in raw_list:
        if not isinstance(raw, dict):
            continue
        iid = str(raw.get("id") or "").strip()
        if not INSTANCE_ID_RE.match(iid) or iid in seen_ids:
            continue
        token = str(raw.get("token") or "").strip()
        if not token:
            continue
        try:
            url = canonicalize_url(raw.get("url"))
        except RemoteConfigError:
            continue
        if url in seen_urls:
            continue
        name = _clean_name(raw.get("name")) or default_name(url)
        seen_ids.add(iid)
        seen_urls.add(url)
        out.append(RemoteInstance(iid, name, url, token))
    return out


def _parse_legacy(data: dict) -> list[RemoteInstance]:
    cfg = data.get(LEGACY_KEY)
    if not isinstance(cfg, dict):
        return []
    token = str(cfg.get("token") or "").strip()
    if not token:
        return []
    try:
        url = canonicalize_url(cfg.get("url"))
    except RemoteConfigError:
        return []
    return [RemoteInstance("legacy", default_name(url), url, token)]


def _settings_path(settings_file=None) -> Path:
    if settings_file is not None:
        return Path(settings_file)
    if SETTINGS_FILE is not None:
        return Path(SETTINGS_FILE)
    from aulos import config
    return Path(config.SETTINGS_FILE)


def load_instances(settings_file=None) -> list[RemoteInstance]:
    """读实例注册表。settings_file 供测试注入; 缺/坏 → []。"""
    path = _settings_path(settings_file)
    try:
        st = path.stat()
        stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        with _config_lock:
            if _config_cache["path"] == str(path):
                _invalidate_config_cache()
        return []
    with _config_lock:
        if (_config_cache["path"] == str(path)
                and _config_cache["stamp"] == stamp):
            return list(_config_cache["instances"])
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    if not isinstance(data, dict):
        instances: list[RemoteInstance] = []
    elif isinstance(data.get(SETTINGS_KEY), list):
        instances = _parse_new_instances(data[SETTINGS_KEY])
    else:
        instances = _parse_legacy(data)
    with _config_lock:
        _config_cache["path"] = str(path)
        _config_cache["stamp"] = stamp
        _config_cache["instances"] = tuple(instances)
    return list(instances)


def _save_instances(instances: list[RemoteInstance], settings_file=None) -> None:
    path = _settings_path(settings_file)
    with _config_lock:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}
        data[SETTINGS_KEY] = [
            {"id": i.id, "name": i.name, "url": i.url, "token": i.token}
            for i in instances
        ]
        data.pop(LEGACY_KEY, None)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(
                path, json.dumps(data, ensure_ascii=False, indent=2))
        except OSError as e:
            raise RemoteConfigError("server_settings.058", p0=str(e))
        _invalidate_config_cache()


# ---------------------------------------------------------------------------
# 共享 HTTP 会话: 连接池复用 + 永跟重定向 + 不回写任何远端 cookie
# ---------------------------------------------------------------------------

class _NoRedirectSession(aiohttp.ClientSession):
    """强制 allow_redirects=False: 带凭据的健康探测/透传/WS 握手都不跟
    302——避免 token 被重定向到另一主机或落入中继日志目标。"""

    async def _request(self, method, str_or_url, **kwargs):
        kwargs["allow_redirects"] = False
        return await super()._request(method, str_or_url, **kwargs)


_session: Optional[aiohttp.ClientSession] = None


def _shared_session() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        _session = _NoRedirectSession(
            timeout=_PROXY_TIMEOUT,
            connector=aiohttp.TCPConnector(
                limit=16, ttl_dns_cache=300, enable_cleanup_closed=True),
            cookie_jar=aiohttp.DummyCookieJar(),
        )
    return _session


async def aclose_shared_session() -> None:
    global _session
    if _session is not None and not _session.closed:
        await _session.close()
    _session = None


# ---------------------------------------------------------------------------
# 会话 id 命名空间与确定性路由
# ---------------------------------------------------------------------------

def make_remote_sid(instance_id: str, raw_sid: str) -> str:
    return f"remote:{instance_id}:{raw_sid}"


def parse_remote_sid(sid: str) -> Optional[tuple[str, str]]:
    if not sid or not isinstance(sid, str) or not sid.startswith("remote:"):
        return None
    rest = sid[len("remote:"):]
    if ":" not in rest:
        return None
    iid, raw = rest.split(":", 1)
    if not iid or not raw or not INSTANCE_ID_RE.match(iid):
        return None
    return iid, raw


def _peer_local_sessions(data: dict) -> Iterator[tuple[str, dict]]:
    """旧版实例会忽略 local_only，过滤它聚合的其他实例会话，避免重复套前缀。"""
    for item in data.get("sessions") or []:
        if not isinstance(item, dict) or item.get("remote"):
            continue
        sid = str(item.get("id") or "")
        if sid and not sid.startswith("remote:"):
            yield sid, item


# ---------------------------------------------------------------------------
# 健康状态机
# ---------------------------------------------------------------------------

class HealthState(str, Enum):
    UNKNOWN = "unknown"
    HEALTHY = "healthy"
    UNAUTHORIZED = "unauthorized"
    UNREACHABLE = "unreachable"


@dataclass
class HealthReport:
    state: HealthState = HealthState.UNKNOWN
    detail: str = ""
    status: Optional[int] = None
    checked_at: float = 0.0
    latency_ms: Optional[int] = None
    session_count: Optional[int] = None

    def to_api(self, instance_id: str) -> dict:
        return {
            "instance_id": instance_id,
            "state": self.state.value,
            "detail": self.detail,
            "status": self.status,
            "checked_at": self.checked_at,
            "latency_ms": self.latency_ms,
            "session_count": self.session_count,
        }


async def probe_instance(instance: RemoteInstance, *, timeout: float = 4.0,
                         fetch_count: bool = False) -> HealthReport:
    """探测 GET /api/ping: 只有 200 + JSON app=aulos 才算 healthy。"""
    t0 = time.monotonic()
    tmo = aiohttp.ClientTimeout(total=timeout, connect=min(2.0, timeout))

    def _elapsed_ms() -> int:
        return int((time.monotonic() - t0) * 1000)

    try:
        sess = _shared_session()
        async with sess.get(f"{instance.url}/api/ping",
                            headers=instance.auth_headers(),
                            timeout=tmo) as r:
            status = r.status
            if status in (401, 403):
                return HealthReport(HealthState.UNAUTHORIZED, "unauthorized",
                                    status, time.time(), _elapsed_ms())
            if status != 200:
                return HealthReport(HealthState.UNREACHABLE, f"http_{status}",
                                    status, time.time(), _elapsed_ms())
            try:
                body = await r.json(content_type=None)
            except Exception:
                return HealthReport(HealthState.UNREACHABLE, "invalid_json",
                                    status, time.time(), _elapsed_ms())
        if not isinstance(body, dict) or body.get("app") != "aulos":
            return HealthReport(HealthState.UNREACHABLE, "not_aulos",
                                status, time.time(), _elapsed_ms())
        count = None
        if fetch_count:
            try:
                async with sess.get(f"{instance.url}/api/sessions",
                                    params={"local_only": "1"},
                                    headers=instance.auth_headers(),
                                    timeout=tmo) as r2:
                    if r2.status == 200:
                        d2 = await r2.json(content_type=None)
                        if isinstance(d2, dict):
                            count = sum(1 for _ in _peer_local_sessions(d2))
            except Exception:
                pass
        return HealthReport(HealthState.HEALTHY, "ok", status, time.time(),
                            _elapsed_ms(), count)
    except (asyncio.TimeoutError, TimeoutError):
        return HealthReport(HealthState.UNREACHABLE, "timeout", None,
                            time.time(), _elapsed_ms())
    except asyncio.CancelledError:
        raise
    except Exception as e:
        return HealthReport(HealthState.UNREACHABLE,
                            str(e) or type(e).__name__, None,
                            time.time(), _elapsed_ms())


class HealthManager:
    """按实例保存最近一次健康报告; 单飞探测 + 短窗口去重。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._reports: dict[str, HealthReport] = {}
        self._sigs: dict[str, tuple[str, str]] = {}
        self._inflight: dict[str, asyncio.Task] = {}

    def reset(self) -> None:
        with self._lock:
            tasks = list(self._inflight.values())
            self._inflight.clear()
            self._reports.clear()
            self._sigs.clear()
        for task in tasks:
            with suppress(Exception):
                task.cancel()

    def _ensure_locked(self, inst: RemoteInstance) -> tuple[str, str]:
        sig = (inst.url, inst.token)
        if self._sigs.get(inst.id) != sig:
            self._sigs[inst.id] = sig
            self._reports.pop(inst.id, None)
        return sig

    def ensure(self, inst: RemoteInstance) -> None:
        with self._lock:
            self._ensure_locked(inst)

    def reconcile(self, instances: list[RemoteInstance]) -> None:
        ids = {i.id for i in instances}
        with self._lock:
            for iid in list(self._sigs):
                if iid not in ids:
                    self._sigs.pop(iid, None)
                    self._reports.pop(iid, None)
            for inst in instances:
                self._ensure_locked(inst)

    def report(self, inst: RemoteInstance) -> HealthReport:
        self.ensure(inst)
        with self._lock:
            return self._reports.get(inst.id) or HealthReport()

    def snapshot(self, inst: RemoteInstance) -> dict:
        return self.report(inst).to_api(inst.id)

    def record(self, inst: RemoteInstance, report: HealthReport) -> None:
        self.ensure(inst)
        sig = (inst.url, inst.token)
        with self._lock:
            if self._sigs.get(inst.id) == sig:
                self._reports[inst.id] = report

    async def probe(self, inst: RemoteInstance, *, force: bool = False,
                    dedup: float = 0.75, timeout: float = 4.0,
                    fetch_count: bool = False) -> HealthReport:
        self.ensure(inst)
        now = time.time()
        with self._lock:
            rep = self._reports.get(inst.id)
            if (rep is not None and not force and rep.checked_at
                    and now - rep.checked_at < dedup):
                return rep
        task = self._inflight.get(inst.id)
        if task is not None and not task.done():
            try:
                return await asyncio.shield(task)
            except Exception:
                pass
        sig = (inst.url, inst.token)
        task = asyncio.create_task(probe_instance(
            inst, timeout=timeout, fetch_count=fetch_count))
        self._inflight[inst.id] = task
        try:
            rep = await task
        finally:
            if self._inflight.get(inst.id) is task:
                self._inflight.pop(inst.id, None)
        with self._lock:
            if self._sigs.get(inst.id) == sig:
                self._reports[inst.id] = rep
        return rep


# ---------------------------------------------------------------------------
# 远端会话列表缓存(按实例独立 TTL/退避/防抖)
# ---------------------------------------------------------------------------

class _FutureDone:
    __slots__ = ("_f",)

    def __init__(self, f) -> None:
        self._f = f

    def done(self) -> bool:
        return self._f.done()


def _cache_sig(inst: RemoteInstance) -> tuple[str, str, str]:
    return (inst.url, inst.token, inst.name)


class _InstanceCache:
    def __init__(self, inst: RemoteInstance) -> None:
        self.instance_id = inst.id
        self.instance = inst
        self.sig = _cache_sig(inst)
        self.items: list[dict] = []
        self.fetched_at: float = 0.0
        self.failed_at: float = 0.0
        self._failures: int = 0
        self._task = None
        self.active = True

    def get(self) -> list:
        if not self.active:
            return []
        now = time.monotonic()
        backoff = (min(_BACKOFF_BASE * (2 ** self._failures), _BACKOFF_MAX)
                   if self._failures else 0.0)
        fresh = bool(self.fetched_at) and now - self.fetched_at < _LIST_TTL
        cooled = bool(self.failed_at) and now - self.failed_at < backoff
        stale_expired = bool(self.failed_at) and now - self.failed_at > _STALE_TTL
        if not fresh and not cooled:
            self._kick_refresh()
        if stale_expired:
            self.items = []
        return self.items

    def _kick_refresh(self):
        if self._task is not None and not self._task.done():
            return self._task
        try:
            loop = asyncio.get_running_loop()
            self._task = loop.create_task(self._refresh())
            return self._task
        except RuntimeError:
            pass
        if _MAIN_LOOP is not None and _MAIN_LOOP.is_running():
            fut = asyncio.run_coroutine_threadsafe(self._refresh(), _MAIN_LOOP)
            self._task = _FutureDone(fut)
            return self._task
        return None

    async def _refresh(self) -> None:
        inst = self.instance
        try:
            async with _shared_session().get(
                    f"{inst.url}/api/sessions",
                    params={"local_only": "1"},
                    headers=inst.auth_headers(),
                    timeout=_LIST_TIMEOUT) as r:
                if r.status != 200:
                    raise ConnectionError(
                        f"remote /api/sessions -> HTTP {r.status}")
                data = await r.json(content_type=None)
            if not isinstance(data, dict):
                raise ConnectionError("remote /api/sessions invalid payload")
            items: list[dict] = []
            for raw_id, it in _peer_local_sessions(data):
                new = dict(it)
                new["remote"] = True
                new["instance_id"] = inst.id
                new["instance_name"] = inst.name
                new["remote_id"] = raw_id
                new["id"] = make_remote_sid(inst.id, raw_id)
                items.append(new)
            if not self.active:
                return
            if not _same_items(self.items, items):
                self.items = items
            self.fetched_at = time.monotonic()
            self.failed_at = 0.0
            self._failures = 0
            log.info("remote instance %s: %d sessions", inst.id, len(items))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if not self.active:
                return
            self._failures += 1
            if not self.failed_at:
                self.failed_at = time.monotonic()
            log.warning("remote instance %s list refresh failed (x%d, backoff %.0fs): %s",
                        inst.id, self._failures,
                        min(_BACKOFF_BASE * (2 ** self._failures), _BACKOFF_MAX), e)


def _same_items(a: list, b: list) -> bool:
    if len(a) != len(b):
        return False
    key = lambda it: (it.get("id"), it.get("instance_id"),
                      it.get("instance_name"), it.get("mtime"),
                      it.get("title"), it.get("pinned"), it.get("archived"),
                      it.get("message_count"), it.get("workdir"))
    return [key(it) for it in a] == [key(it) for it in b]


# ---------------------------------------------------------------------------
# 全局联邦管理器
# ---------------------------------------------------------------------------

_MAIN_LOOP = None
_monitor_task: Optional[asyncio.Task] = None


class RemoteManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._caches: dict[str, _InstanceCache] = {}
        self.health = HealthManager()

    def reset(self) -> None:
        with self._lock:
            for cache in self._caches.values():
                cache.active = False
            self._caches.clear()
        self.health.reset()

    def reconcile(self, instances: list[RemoteInstance]) -> None:
        self.health.reconcile(instances)
        with self._lock:
            current = {i.id: i for i in instances}
            for iid in list(self._caches):
                cache = self._caches[iid]
                inst = current.get(iid)
                if inst is None or cache.sig != _cache_sig(inst):
                    cache.active = False
                    del self._caches[iid]
            for inst in instances:
                if inst.id not in self._caches:
                    self._caches[inst.id] = _InstanceCache(inst)

    def cache_for(self, inst: RemoteInstance) -> _InstanceCache:
        with self._lock:
            cache = self._caches.get(inst.id)
            if cache is None or cache.sig != _cache_sig(inst):
                if cache is not None:
                    cache.active = False
                cache = _InstanceCache(inst)
                self._caches[inst.id] = cache
            return cache


_manager = RemoteManager()


def set_main_loop(loop) -> None:
    global _MAIN_LOOP
    _MAIN_LOOP = loop


def reset_state() -> None:
    """测试/重载用: 清配置缓存、会话缓存、健康报告与在途任务。"""
    _invalidate_config_cache()
    _manager.reset()


def _sync_instances() -> list[RemoteInstance]:
    instances = load_instances()
    _manager.reconcile(instances)
    return instances


def prewarm_remote_lists(instances: Optional[list[RemoteInstance]] = None
                         ) -> None:
    """预热各实例会话列表缓存（后台刷新, 不阻塞）。

    健康监控周期与实例增改后调用: 首个 /api/sessions 到达时远端数据通常
    已在缓存里, 或刷新任务在途由 remote_sessions_loading 告知前端轮询。"""
    try:
        insts = _sync_instances() if instances is None else instances
    except Exception:
        return
    for inst in insts:
        try:
            _manager.cache_for(inst).get()
        except Exception:
            pass


def remote_sessions_loading() -> bool:
    """是否有远端实例处于首次会话列表拉取在途（前端据此轮询补齐）。"""
    instances = _sync_instances()
    for inst in instances:
        cache = _manager.cache_for(inst)
        task = cache._task
        if (task is not None and not task.done()
                and not cache.fetched_at and not cache.failed_at):
            return True
    return False


def remote_sessions(wait_first: bool = False, timeout: float = 2.0) -> list:
    """合并所有实例的远端会话(各自缓存优先; 过期后台刷新)。"""
    instances = _sync_instances()
    items: list[dict] = []
    pending: list[_InstanceCache] = []
    for inst in instances:
        cache = _manager.cache_for(inst)
        items.extend(cache.get())
        if (cache._task is not None and not cache._task.done()
                and not cache.fetched_at and not cache.failed_at):
            pending.append(cache)
    if pending and wait_first:
        # 事件循环线程里不能 sleep 等自己投递的任务; 仅同步线程池上下文等待
        running_loop = False
        try:
            asyncio.get_running_loop()
            running_loop = True
        except RuntimeError:
            pass
        if not running_loop:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if not any(c._task is not None and not c._task.done()
                           and not c.fetched_at and not c.failed_at
                           for c in pending):
                    break
                time.sleep(0.05)
            items = []
            for inst in instances:
                items.extend(_manager.cache_for(inst).items)
    return items


def note_remote_session_created(inst: RemoteInstance, raw_sid: str,
                                workdir: Optional[str] = None) -> None:
    """远端刚建的会话注入该实例的列表缓存。

    本地 GET /api/sessions 立即可见, 不等 ≤15s 的 TTL 刷新; 远端真实列表
    回来后条数变多, _same_items 判不等即被真实数据自然覆盖。
    """
    raw_sid = str(raw_sid or "").strip()
    if not raw_sid:
        return
    cache = _manager.cache_for(inst)
    full = make_remote_sid(inst.id, raw_sid)
    if any(it.get("id") == full for it in cache.items):
        return
    cache.items = [{
        "id": full, "remote": True, "instance_id": inst.id,
        "instance_name": inst.name, "remote_id": raw_sid,
        "title": "", "mtime": time.time(), "message_count": 0,
        "workdir": str(workdir) if workdir else None,
        "pinned": False, "archived": False,
    }] + list(cache.items)


def find_remote_session(session_id: str
                        ) -> Optional[tuple[RemoteInstance, str]]:
    """命名空间 id 确定性路由: 不依赖会话列表缓存是否已加载。"""
    parsed = parse_remote_sid(session_id)
    if parsed is None:
        return None
    iid, raw = parsed
    instances = _sync_instances()
    inst = next((i for i in instances if i.id == iid), None)
    if inst is None:
        return None
    return inst, raw


def sanitize_providers_payload(cfg) -> dict:
    """把远端 /api/providers 响应裁剪成前端可安全使用的模型清单。

    远端响应原本含 api_key / base_url 等凭据与拓扑信息，转发给本地页面时
    只保留模型下拉所需字段（id/name/enabled/models + active 默认模型），
    绝不把远端 API Key 带到浏览器。
    """
    out_providers: list[dict] = []
    active_provider = ""
    active_model = ""
    if isinstance(cfg, dict):
        for p in (cfg.get("providers") or []):
            if not isinstance(p, dict):
                continue
            pid = str(p.get("id") or "").strip()
            if not pid:
                continue
            models: list[dict] = []
            for m in (p.get("models") or []):
                if isinstance(m, dict):
                    mid = str(m.get("id") or "").strip()
                    if not mid:
                        continue
                    models.append({
                        "id": mid,
                        "name": str(m.get("name") or mid),
                    })
                elif isinstance(m, str) and m.strip():
                    models.append({"id": m.strip(), "name": m.strip()})
            out_providers.append({
                "id": pid,
                "name": str(p.get("name") or pid),
                "enabled": p.get("enabled") is not False,
                "models": models,
            })
        active = cfg.get("active")
        if isinstance(active, dict):
            active_provider = str(active.get("provider") or "")
            active_model = str(active.get("model") or "")
    return {
        "active": {"provider": active_provider, "model": active_model},
        "providers": out_providers,
    }


def remote_instance_summaries() -> list[dict]:
    instances = _sync_instances()
    return [{
        "id": inst.id,
        "name": inst.name,
        "url": inst.url,
        "has_token": True,
        "health": _manager.health.snapshot(inst),
    } for inst in instances]


# ---------------------------------------------------------------------------
# 注册表 CRUD / 探测 / 测试连接(供 REST 层调用)
# ---------------------------------------------------------------------------

def list_instances() -> list[RemoteInstance]:
    return _sync_instances()


def get_instance(instance_id: str) -> Optional[RemoteInstance]:
    return next((i for i in _sync_instances() if i.id == instance_id), None)


def instance_view(inst: RemoteInstance) -> dict:
    return {
        "id": inst.id,
        "name": inst.name,
        "url": inst.url,
        "has_token": True,
        "health": _manager.health.snapshot(inst),
    }


def create_instance(*, url, token, name=None) -> RemoteInstance:
    instances = list_instances()
    canonical = canonicalize_url(url)
    tok = str(token or "").strip()
    if not tok:
        raise RemoteConfigError("server_settings.054")
    if any(i.url == canonical for i in instances):
        raise RemoteConfigError("server_settings.055")
    existing_ids = {i.id for i in instances}
    iid = uuid.uuid4().hex[:8]
    while iid in existing_ids:
        iid = uuid.uuid4().hex[:8]
    display = _clean_name(name) or default_name(canonical)
    inst = RemoteInstance(iid, display, canonical, tok)
    _save_instances([*instances, inst])
    _sync_instances()
    prewarm_remote_lists()
    return inst


def update_instance(instance_id: str, *, url=None, token=None,
                    name=None) -> RemoteInstance:
    instances = list_instances()
    idx = next((n for n, i in enumerate(instances)
                if i.id == instance_id), None)
    if idx is None:
        raise RemoteNotFound()
    old = instances[idx]
    if url is None:
        new_url = old.url
    else:
        raw_url = str(url or "").strip()
        if not raw_url:
            raise RemoteConfigError("server_settings.047")
        new_url = canonicalize_url(raw_url)
    new_token = str(token or "").strip()
    if not new_token:
        if new_url == old.url:
            new_token = old.token
        else:
            # 地址变化绝不静默沿用旧 token(防止把旧凭据发给新主机)
            raise RemoteConfigError("server_settings.057")
    if any(n != idx and i.url == new_url for n, i in enumerate(instances)):
        raise RemoteConfigError("server_settings.055")
    if name is None:
        new_name = old.name
    else:
        new_name = _clean_name(name) or default_name(new_url)
    inst = RemoteInstance(old.id, new_name, new_url, new_token)
    instances[idx] = inst
    _save_instances(instances)
    _sync_instances()
    prewarm_remote_lists()
    return inst


def delete_instance(instance_id: str) -> None:
    instances = list_instances()
    remaining = [i for i in instances if i.id != instance_id]
    if len(remaining) == len(instances):
        raise RemoteNotFound()
    _save_instances(remaining)
    _sync_instances()


def _test_payload(rep: HealthReport) -> dict:
    if rep.state == HealthState.HEALTHY:
        count = rep.session_count if rep.session_count is not None else "?"
        detail = t("server_settings.052", {"p0": count})
    elif rep.state == HealthState.UNAUTHORIZED:
        detail = t("server_settings.049")
    elif rep.detail == "not_aulos":
        detail = t("server_settings.051")
    elif rep.detail == "timeout":
        detail = t("server_settings.059")
    elif rep.status is not None:
        detail = t("server_settings.050", {"p0": rep.status})
    else:
        detail = t("server_settings.048", {"p0": rep.detail})
    return {
        "ok": rep.state == HealthState.HEALTHY,
        "state": rep.state.value,
        "status": rep.status,
        "latency_ms": rep.latency_ms,
        "session_count": rep.session_count,
        "detail": detail,
    }


async def test_connection(instance_id=None, url="", token="") -> dict:
    """测试连接: url/token 各自独立解析生效值。

    - 给了 url 就测新 url(不回落旧配置);
    - token 留空时, 仅当编辑的是已存实例且 url 规范化后未变才沿用旧 token;
      地址变更必须重新填写 token;
    - 探测成功后回带远端会话数。
    """
    iid = str(instance_id or "").strip()
    stored = None
    if iid:
        stored = get_instance(iid)
        if stored is None:
            raise RemoteNotFound()
    raw_url = str(url or "").strip()
    if raw_url:
        effective_url = canonicalize_url(raw_url)
    elif stored is not None:
        effective_url = stored.url
    else:
        raise RemoteConfigError("server_settings.047")
    raw_token = str(token or "").strip()
    if raw_token:
        effective_token = raw_token
    elif stored is not None and effective_url == stored.url:
        effective_token = stored.token
    elif stored is not None:
        raise RemoteConfigError("server_settings.057")
    else:
        raise RemoteConfigError("server_settings.054")
    inst = RemoteInstance(
        id=iid or "_test",
        name=stored.name if stored is not None else default_name(effective_url),
        url=effective_url,
        token=effective_token,
    )
    rep = await probe_instance(inst, timeout=5.0, fetch_count=True)
    if (stored is not None and stored.url == effective_url
            and stored.token == effective_token):
        _manager.health.record(stored, rep)
    return _test_payload(rep)


def trigger_probe(inst: RemoteInstance, max_age: float = 5.0):
    rep = _manager.health.report(inst)
    if rep.checked_at and time.time() - rep.checked_at < max_age:
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    task = loop.create_task(_manager.health.probe(inst, force=False))

    def _consume(t: asyncio.Task) -> None:
        if not t.cancelled():
            with suppress(Exception):
                t.exception()
    task.add_done_callback(_consume)
    return task


def trigger_probes(instances: Optional[list[RemoteInstance]] = None) -> None:
    for inst in (instances if instances is not None else _sync_instances()):
        trigger_probe(inst)


async def _monitor_loop() -> None:
    while True:
        try:
            instances = _sync_instances()
            if instances:
                prewarm_remote_lists(instances)
                await asyncio.gather(
                    *(_manager.health.probe(i, force=True) for i in instances),
                    return_exceptions=True)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("remote health monitor error: %s", e)
        await asyncio.sleep(_HEALTH_INTERVAL)


def start_health_monitor() -> None:
    global _monitor_task
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if (_monitor_task is not None and not _monitor_task.done()
            and _monitor_task.get_loop() is loop):
        return
    _monitor_task = loop.create_task(_monitor_loop())


async def stop_health_monitor() -> None:
    global _monitor_task
    task = _monitor_task
    _monitor_task = None
    if task is not None and not task.done():
        task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await task


# ---------------------------------------------------------------------------
# REST 透传 / 会话搜索透传
# ---------------------------------------------------------------------------

async def proxy_request(instance: RemoteInstance, method: str, path: str, *,
                        json_body=None, params=None,
                        timeout: Optional[aiohttp.ClientTimeout] = None
                        ) -> "Response":
    """把请求转发到指定远端实例, 响应原样回传(状态码/body/content-type)。"""
    from fastapi.responses import Response
    tmo = timeout or _PROXY_TIMEOUT
    try:
        async with _shared_session().request(
                method, f"{instance.url}{path}", json=json_body, params=params,
                headers=instance.auth_headers(), timeout=tmo) as r:
            body = await r.read()
            return Response(status_code=r.status, content=body,
                            media_type=r.headers.get(
                                "content-type", "application/json"))
    except (asyncio.TimeoutError, TimeoutError):
        return Response(status_code=504, content=json.dumps(
            {"detail": "remote instance timeout"}),
            media_type="application/json")
    except Exception as e:
        return Response(status_code=502, content=json.dumps(
            {"detail": f"remote instance unreachable: {e}"}),
            media_type="application/json")


async def proxy_session_request(instance: RemoteInstance, raw_sid: str,
                                method: str, suffix: str = "", *,
                                json_body=None, params=None) -> "Response":
    quoted = urllib.parse.quote(str(raw_sid), safe="")
    return await proxy_request(
        instance, method, f"/api/sessions/{quoted}{suffix}",
        json_body=json_body, params=params)


async def search_remote_sessions(q: str, timeout: float = 6.0) -> dict:
    """透传全文搜索到所有实例, 结果 key 加命名空间前缀后合并。"""
    instances = _sync_instances()
    if not instances or not q.strip():
        return {}
    tmo = aiohttp.ClientTimeout(total=timeout)

    async def _one(inst: RemoteInstance) -> dict:
        try:
            async with _shared_session().get(
                    f"{inst.url}/api/sessions/search",
                    params={"q": q, "local_only": "1"}, headers=inst.auth_headers(),
                    timeout=tmo) as r:
                if r.status != 200:
                    return {}
                data = await r.json(content_type=None)
            if not isinstance(data, dict):
                return {}
            out = {}
            for k, v in data.items():
                if isinstance(k, str) and k and not k.startswith("remote:"):
                    out[make_remote_sid(inst.id, k)] = v
            return out
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.debug("remote search skipped (%s): %s", inst.id, e)
            return {}

    parts = await asyncio.gather(*(_one(i) for i in instances))
    merged: dict = {}
    for part in parts:
        merged.update(part)
    return merged


# ---------------------------------------------------------------------------
# WS 中继: Cookie 认证 + 帧 session_id 命名空间重写 + 双向清理
# ---------------------------------------------------------------------------

def _rewrite_ws_obj(obj, old_sid: str, new_sid: str, changed: list) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "session_id" and v == old_sid:
                obj[k] = new_sid
                changed.append(True)
            else:
                _rewrite_ws_obj(v, old_sid, new_sid, changed)
    elif isinstance(obj, list):
        for item in obj:
            _rewrite_ws_obj(item, old_sid, new_sid, changed)


def _rewrite_ws_text(raw: str, old_sid: str, new_sid: str) -> str:
    """把 JSON 中的 session_id 在 raw/namespace 之间改写(含嵌套事件字段)。"""
    if old_sid not in raw:
        return raw
    try:
        obj = json.loads(raw)
    except (ValueError, TypeError):
        return raw
    changed: list = []
    _rewrite_ws_obj(obj, old_sid, new_sid, changed)
    if changed:
        return json.dumps(obj, ensure_ascii=False)
    return raw


_VALID_WS_CLOSE_CODES = frozenset({1000, 1001, 1002, 1003, 1007, 1008, 1009,
                                   1010, 1011, 1012, 1013, 1014})


def _close_code_for_browser(code) -> int:
    if isinstance(code, int) and (code in _VALID_WS_CLOSE_CODES
                                  or 3000 <= code <= 4999):
        return code
    return 1000


async def relay_ws(browser_ws, session_id: str) -> None:
    """本地 /ws/{sid} 双向中继到远端 /ws/{raw_sid}。

    token 走 Cookie 头(远端 ws_endpoint 接受 aulos_token cookie), 不放
    query 避免进访问日志; 本次共享会话禁用重定向, 防凭据转发。
    """
    target = find_remote_session(session_id)
    if target is None:
        await browser_ws.close(code=1013)
        return
    inst, raw_sid = target
    full_sid = make_remote_sid(inst.id, raw_sid)
    ws_url = f"{inst.url}/ws/{urllib.parse.quote(raw_sid, safe='')}"
    cookie = f"aulos_token={urllib.parse.quote(inst.token, safe='')}"
    headers = {"Cookie": cookie, "x-aulos-token": inst.token}
    try:
        async with _shared_session().ws_connect(ws_url, headers=headers) as rws:
            async def pump_local_to_remote() -> None:
                while True:
                    raw = await browser_ws.receive_text()
                    await rws.send_str(_rewrite_ws_text(raw, full_sid, raw_sid))

            async def pump_remote_to_local():
                async for msg in rws:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        await browser_ws.send_text(
                            _rewrite_ws_text(msg.data, raw_sid, full_sid))
                    elif msg.type == aiohttp.WSMsgType.CLOSE:
                        return msg.data
                    elif msg.type in (aiohttp.WSMsgType.ERROR,
                                      aiohttp.WSMsgType.CLOSED):
                        break
                return rws.close_code

            t_local = asyncio.ensure_future(pump_local_to_remote())
            t_remote = asyncio.ensure_future(pump_remote_to_local())
            done, pending = await asyncio.wait(
                [t_local, t_remote], return_when=asyncio.FIRST_COMPLETED)
            remote_finished = t_remote in done
            local_finished = t_local in done
            for task in pending:
                task.cancel()
            for task in pending:
                with suppress(asyncio.CancelledError, Exception):
                    await task
            remote_code = None
            for task in done:
                if task is t_remote and not task.cancelled():
                    with suppress(Exception):
                        remote_code = task.result()
            # 远端先关闭: 把远端 close code 透传回浏览器侧
            if remote_finished and not local_finished:
                if remote_code is None:
                    remote_code = rws.close_code
                with suppress(Exception):
                    await browser_ws.close(code=_close_code_for_browser(remote_code))
    except asyncio.CancelledError:
        with suppress(Exception):
            await browser_ws.close(code=1000)
        raise
    except Exception as e:
        log.info("relay /ws/%s closed: %s", session_id, e)
        with suppress(Exception):
            await browser_ws.close(code=1011)
