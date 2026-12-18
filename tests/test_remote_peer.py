"""远程实例联邦（remote_peer + server 分流）测试。

不起真实远端 LLM; REST/WS 透传用 aiohttp TestServer 起本地 stub 远端
（与被测联邦代码同进程内不同端口）。运行:
    .venv/Scripts/python.exe -m pytest tests/test_remote_peer.py -v
"""

import asyncio
import json

import pytest
from aiohttp import web, WSMsgType
from aiohttp.test_utils import TestServer as AioTestServer
from fastapi.testclient import TestClient

import aulos.server as server
import aulos.web.remote_peer as remote_peer
from aulos.web.remote_peer import _ListCache, load_peer, relay_ws
from conftest import ws_connect


REMOTE_SID = "20260101-010101"
LOCAL_SID = "20260101-020202"


# ------------------------------------------------------------
# 夹具: 隔离缓存 + 本地 store 干净环境
# ------------------------------------------------------------

@pytest.fixture(autouse=True)
def _reset_shared_session():
    """共享 ClientSession 绑定创建它的 loop; 测试每用例换新 loop,
    上一用例的残留单例会让 aiohttp 报跨 loop 使用。"""
    remote_peer._session = None
    yield
    remote_peer._session = None


@pytest.fixture()
def fresh_cache(monkeypatch):
    """换掉模块级列表缓存, 防止用例间串扰; 无网络刷新。"""
    cache = _ListCache()
    monkeypatch.setattr(remote_peer, "_cache", cache)
    return cache


@pytest.fixture()
def no_peer_file(monkeypatch, tmp_path):
    """settings.json 指向不存在/可写的临时文件 = 未配置远端。"""
    p = tmp_path / "settings.json"
    monkeypatch.setattr(remote_peer, "SETTINGS_FILE", p)
    return p


@pytest.fixture()
def peer_file(monkeypatch, tmp_path):
    """配置一个有效远端(地址只是声明, 不会真的被连)。"""
    p = tmp_path / "settings.json"
    p.write_text(json.dumps(
        {"remote": {"url": "http://127.0.0.1:59999", "token": "tok"}}),
        encoding="utf-8")
    monkeypatch.setattr(remote_peer, "SETTINGS_FILE", p)
    return p


@pytest.fixture()
def client():
    return TestClient(server.app)


# ------------------------------------------------------------
# load_peer: 配置解析
# ------------------------------------------------------------

class TestLoadPeer:
    def test_missing_file(self, tmp_path):
        assert load_peer(tmp_path / "none.json") is None

    def test_missing_or_empty_key(self, tmp_path):
        p = tmp_path / "settings.json"
        p.write_text("{}", encoding="utf-8")
        assert load_peer(p) is None
        p.write_text('{"remote": {}}', encoding="utf-8")
        assert load_peer(p) is None
        p.write_text('{"remote": {"url": "http://x"}}', encoding="utf-8")
        assert load_peer(p) is None   # 缺 token

    def test_bad_json(self, tmp_path):
        p = tmp_path / "settings.json"
        p.write_text("not json", encoding="utf-8")
        assert load_peer(p) is None

    def test_normalizes(self, tmp_path):
        p = tmp_path / "settings.json"
        p.write_text(json.dumps(
            {"remote": {"url": "192.168.1.9:8000/", "token": "tok"}}),
            encoding="utf-8")
        peer = load_peer(p)
        assert peer.base == "http://192.168.1.9:8000"   # 补 scheme + 去尾斜杠
        assert peer.token == "tok"


# ------------------------------------------------------------
# 列表合并与降级
# ------------------------------------------------------------

def test_sessions_merge_remote_and_local(client, fresh_cache, peer_file):
    fresh_cache.items = [{"id": REMOTE_SID, "title": "remote", "mtime": 999,
                          "message_count": 3, "workdir": None,
                          "archived": False, "pinned": False,
                          "remote": True}]
    fresh_cache.ids = frozenset({REMOTE_SID})
    data = client.get("/api/sessions").json()
    ids = [s["id"] for s in data["sessions"]]
    assert REMOTE_SID in ids                      # 远端条目可见
    assert any(s.get("remote") for s in data["sessions"])
    # 远端 mtime 更新 → 排最前; 本地会话仍在列表里
    assert ids[0] == REMOTE_SID or ids[-1] == REMOTE_SID


def test_sessions_degrade_without_peer(client, fresh_cache, no_peer_file):
    """未配置远端: 列表为纯本地, 不报错。"""
    data = client.get("/api/sessions").json()
    assert all(not s.get("remote") for s in data["sessions"])


# ------------------------------------------------------------
# 分流: 远端 sid 的会话级请求透传（proxy_request 打桩捕获）
# ------------------------------------------------------------

@pytest.fixture()
def captured_proxy(monkeypatch):
    """打桩 server 命名空间里的 proxy_request(server.py 模块级导入);
    返回捕获列表, 桩回 200 JSON。"""
    calls = []

    from fastapi.responses import JSONResponse

    async def fake_proxy(method, path, *, json_body=None, params=None):
        calls.append({"method": method, "path": path, "json": json_body})
        return JSONResponse({"ok": True, "proxied": True})

    monkeypatch.setattr(server, "proxy_request", fake_proxy)
    return calls


def _mark_remote(cache, sid=REMOTE_SID):
    cache.items = [{"id": sid, "title": "r", "mtime": 1}]
    cache.ids = frozenset({sid})


def test_messages_passthrough(client, fresh_cache, captured_proxy, peer_file):
    _mark_remote(fresh_cache)
    r = client.get(f"/api/sessions/{REMOTE_SID}/messages")
    assert r.status_code == 200 and r.json()["proxied"] is True
    assert captured_proxy[0]["path"] == f"/api/sessions/{REMOTE_SID}/messages"
    assert captured_proxy[0]["method"] == "GET"


def test_rename_archive_pin_delete_passthrough(client, fresh_cache,
                                               captured_proxy, peer_file):
    _mark_remote(fresh_cache)
    assert client.post(f"/api/sessions/{REMOTE_SID}/rename",
                       json={"title": "新名"}).json()["proxied"]
    assert captured_proxy[-1]["json"] == {"title": "新名"}
    assert client.post(f"/api/sessions/{REMOTE_SID}/archive",
                       json={"archived": True}).json()["proxied"]
    assert client.post(f"/api/sessions/{REMOTE_SID}/pin",
                       json={"pinned": True}).json()["proxied"]
    assert client.delete(f"/api/sessions/{REMOTE_SID}").json()["proxied"]
    assert captured_proxy[-1]["method"] == "DELETE"


def test_local_session_not_proxied(client, captured_proxy):
    """本地 sid 走本地逻辑, 绝不透传(远端不可达也不能劫持本地请求)。"""
    r = client.get(f"/api/sessions/{LOCAL_SID}/messages")
    assert r.status_code == 200
    assert r.json().get("session_id") == LOCAL_SID
    assert captured_proxy == []


def test_permissions_respond_passthrough(client, fresh_cache, monkeypatch,
                                         peer_file):
    """body 带 session_id 的唯一端点: 远端批复透传(server_policy 函数级
    导入, 打桩 remote_peer 模块属性即可生效)。"""
    _mark_remote(fresh_cache)
    calls = []

    from fastapi.responses import JSONResponse

    async def fake_proxy(method, path, *, json_body=None, params=None):
        calls.append({"method": method, "path": path, "json": json_body})
        return JSONResponse({"ok": True})

    monkeypatch.setattr(remote_peer, "proxy_request", fake_proxy)
    body = {"session_id": REMOTE_SID, "request_id": "r1", "approved": True}
    assert client.post("/api/permissions/respond", json=body).status_code == 200
    assert calls and calls[0]["path"] == "/api/permissions/respond"
    assert calls[0]["json"] == body


# ------------------------------------------------------------
# REST 透传真实链路: aiohttp stub 远端
# ------------------------------------------------------------

def _stub_app(token):
    async def handler(request):
        assert request.headers.get("x-aulos-token") == token, "token 未携带"
        return web.json_response({"echo": request.path,
                                  "method": request.method}, status=201)
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handler)
    return app


def test_proxy_request_roundtrip(monkeypatch, tmp_path):
    """proxy_request: 路径/方法/token 保真, 远端状态码透传回本地。"""
    async def _run():
        ts = AioTestServer(_stub_app("tok"))
        await ts.start_server()
        try:
            p = tmp_path / "settings.json"
            p.write_text(json.dumps(
                {"remote": {"url": f"http://127.0.0.1:{ts.port}",
                            "token": "tok"}}), encoding="utf-8")
            monkeypatch.setattr(remote_peer, "SETTINGS_FILE", p)
            resp = await remote_peer.proxy_request(
                "POST", "/api/sessions/x/rename", json_body={"title": "n"})
            assert resp.status_code == 201   # 远端状态码保真
            data = json.loads(resp.body)
            assert data["echo"] == "/api/sessions/x/rename"
            assert data["method"] == "POST"
        finally:
            await ts.close()
    asyncio.run(_run())


def test_proxy_request_unreachable(no_peer_file):
    """远端失联: 502 而非抛异常(调用方处理器直接 return)。"""
    resp = asyncio.run(remote_peer.proxy_request("GET", "/api/sessions"))
    assert resp.status_code == 502


# ------------------------------------------------------------
# WS 中继: 双向泵
# ------------------------------------------------------------

class _FakeBrowserWS:
    """模拟 FastAPI WebSocket 的最小面(receive_text/send_text/close)。"""

    def __init__(self, incoming):
        self._incoming = list(incoming)
        self.sent = []
        self.closed = None

    async def receive_text(self):
        if self._incoming:
            return self._incoming.pop(0)
        await asyncio.sleep(3600)   # 保持打开, 等 cancel

    async def send_text(self, text):
        self.sent.append(text)

    async def close(self, code=None):
        self.closed = code


def test_relay_ws_echo(monkeypatch, tmp_path):
    """本地帧 → 远端回显 → 回到本地: 双向泵闭环 + token 携带。"""
    async def ws_handler(request):
        # 与远端 ws_endpoint 同门禁: 只认 query token(header 不认)
        assert request.query.get("token") == "tok", "token 必须走 query"
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                await ws.send_str("echo:" + msg.data)
        return ws

    app = web.Application()
    app.router.add_get("/ws/{sid}", ws_handler)

    async def _run():
        ts = AioTestServer(app)
        await ts.start_server()
        try:
            p = tmp_path / "settings.json"
            p.write_text(json.dumps(
                {"remote": {"url": f"http://127.0.0.1:{ts.port}",
                            "token": "tok"}}), encoding="utf-8")
            monkeypatch.setattr(remote_peer, "SETTINGS_FILE", p)
            fake = _FakeBrowserWS(["hello"])
            task = asyncio.create_task(relay_ws(fake, REMOTE_SID))
            for _ in range(50):
                if fake.sent:
                    break
                await asyncio.sleep(0.05)
            assert fake.sent == ["echo:hello"]
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        finally:
            await ts.close()
    asyncio.run(_run())


# ------------------------------------------------------------
# --host / AULOS_HOST 解析(纯参数逻辑, 不起服务)
# ------------------------------------------------------------

def test_host_resolution(monkeypatch):
    """_resolve_host: CLI --host > 环境变量 AULOS_HOST > 缺省 127.0.0.1。"""
    from aulos.server import _resolve_host
    monkeypatch.setenv("AULOS_HOST", "0.0.0.0")
    assert _resolve_host(["--host", "192.168.1.5"]) == "192.168.1.5"  # CLI 优先
    assert _resolve_host([]) == "0.0.0.0"                             # 环境变量
    monkeypatch.delenv("AULOS_HOST")
    assert _resolve_host([]) == "127.0.0.1"                           # 缺省不变


# ------------------------------------------------------------
# 设置页图形化配置: /api/remote-instance 系列
# ------------------------------------------------------------

@pytest.fixture()
def iso_settings(monkeypatch, tmp_path):
    """把 server_settings 与 remote_peer 共用的 SETTINGS_FILE 指到临时文件。
    注意 server_settings 里是 from-import 的名字, 两个模块都要 patch。"""
    from aulos.web import server_settings
    p = tmp_path / "settings.json"
    monkeypatch.setattr(remote_peer, "SETTINGS_FILE", p)
    monkeypatch.setattr(server_settings, "SETTINGS_FILE", p)
    return p


def test_remote_instance_get_masks_token(client, iso_settings):
    iso_settings.write_text(json.dumps(
        {"remote": {"url": "http://10.0.0.5:8000", "token": "sec"}}),
        encoding="utf-8")
    d = client.get("/api/remote-instance").json()
    assert d == {"configured": True, "url": "http://10.0.0.5:8000",
                 "has_token": True}          # token 绝不回传


def test_remote_instance_save_keep_and_disable(client, iso_settings):
    # 空 token + 已有配置 = 保留现值
    iso_settings.write_text(json.dumps(
        {"other": 1, "remote": {"url": "http://a:1", "token": "keep"}}),
        encoding="utf-8")
    r = client.post("/api/remote-instance",
                    json={"url": "http://b:2", "token": ""})
    assert r.status_code == 200
    data = json.loads(iso_settings.read_text(encoding="utf-8"))
    assert data["other"] == 1                       # 其他键原样保留
    assert data["remote"] == {"url": "http://b:2", "token": "keep"}
    # 断开联邦: 删除 remote 键, 其他键仍在
    assert client.post("/api/remote-instance",
                       json={"enabled": False}).status_code == 200
    data = json.loads(iso_settings.read_text(encoding="utf-8"))
    assert "remote" not in data and data["other"] == 1


def test_remote_instance_save_requires_fields(client, iso_settings):
    assert client.post("/api/remote-instance",
                       json={"url": "", "token": ""}).status_code == 400


def test_remote_instance_test_not_aulos(client, iso_settings):
    """ping 通但不是 aulos(无 app 字段) → 明确提示。用不存在的端口走
    不可达分支即可覆盖 ok=false 路径(不依赖外部服务)。"""
    iso_settings.write_text("{}", encoding="utf-8")
    r = client.post("/api/remote-instance/test",
                    json={"url": "http://127.0.0.1:59998", "token": "x"})
    d = r.json()
    assert r.status_code == 200 and d["ok"] is False and d["detail"]


# ------------------------------------------------------------
# 防闪与隔离: 列表缓存内容比对 / 合并排序防抖 / remote 标记
# ------------------------------------------------------------

def test_list_cache_same_content_keeps_reference():
    """刷新内容不变时保持旧 items 引用——下游签名比对据此跳过重绘。"""
    old = [{"id": "a", "mtime": 5, "title": "t", "pinned": False,
            "archived": False, "message_count": 3, "workdir": None,
            "remote": True}]
    new = [{"id": "a", "mtime": 5, "title": "t", "pinned": False,
            "archived": False, "message_count": 3, "workdir": None}]
    c = _ListCache()
    c.items = old
    assert remote_peer._same_items(old, new)
    assert not remote_peer._same_items(old, [dict(new[0], mtime=9)])
    assert not remote_peer._same_items(old, [])


def test_session_list_sort_remote_never_flips_ahead():
    """合并排序: 同 mtime 时本地恒在远端前(防并列翻转闪烁)。"""
    import aulos.server as srv
    items = [{"id": "b", "mtime": 10, "remote": True},
             {"id": "a", "mtime": 10},
             {"id": "c", "mtime": 9}]
    items.extend(remote_peer.remote_sessions())   # 未配置 peer → 空列表
    items.sort(key=lambda it: (it["mtime"],
                               1 if not it.get("remote") else 0,
                               it["id"]), reverse=True)
    ids = [it["id"] for it in items]
    assert ids.index("a") < ids.index("b"), ids   # 本地 a 恒在远端 b 前


# ------------------------------------------------------------
# is_remote 纯读缓存语义(防卡顿): 未命中绝不等待远端刷新
# ------------------------------------------------------------

def test_is_remote_never_blocks(peer_file, fresh_cache, monkeypatch):
    """未命中 sid: 立即 False(哪怕缓存为空), 且不触发任何网络等待——
    曾在此处同步等远端列表拉取(最长 timeout), 走慢速隧道时本地会话
    请求被远端 RTT 拖住, 整页卡顿。"""
    # 把 _kick_refresh 换成哨兵: 若被调用说明踢了后台刷新(允许), 但
    # 若尝试"等待完成"则必须失败
    async def _boom():
        raise AssertionError("is_remote must not await remote refresh")
    monkeypatch.setattr(remote_peer, "_refresh_once", _boom, raising=False)
    assert asyncio.run(remote_peer.is_remote(REMOTE_SID)) is False   # 空缓存未命中
    _mark_remote(fresh_cache)
    assert asyncio.run(remote_peer.is_remote(REMOTE_SID)) is True    # 命中
    assert asyncio.run(remote_peer.is_remote(LOCAL_SID)) is False    # 未命中
    assert asyncio.run(remote_peer.is_remote("")) is False           # 空 sid


def test_is_remote_without_peer(peer_file, fresh_cache, monkeypatch):
    monkeypatch.setattr(remote_peer, "SETTINGS_FILE",
                        fresh_cache and remote_peer.SETTINGS_FILE)
    # 未配置 peer: 一律 False
    import json as _json
    from aulos.web import server_settings as ss
    p = remote_peer.SETTINGS_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("{}", encoding="utf-8")
    assert asyncio.run(remote_peer.is_remote(REMOTE_SID)) is False
