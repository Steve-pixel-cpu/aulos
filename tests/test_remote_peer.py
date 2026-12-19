"""远程实例联邦（remote_instances + server 分流）测试。

多实例注册表: URL 规范化、旧配置只读迁移、CRUD、token 规则、健康状态机、
会话 id 命名空间确定性路由、共享连接池透传、Cookie 认证 WS 中继、
搜索透传命名空间、列表缓存与配置变更重置。
不访问真实远程 LLM / 外部网络; 需要 HTTP 时用本地 aiohttp TestServer stub。
"""

import asyncio
import json
import re
import socket

import pytest
from aiohttp import web, WSMsgType
from aiohttp.test_utils import TestServer as AioTestServer
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

import aulos.server as server
from aulos.web import remote_instances as ri
from aulos.web.remote_instances import (
    HealthReport,
    HealthState,
    RemoteConfigError,
    RemoteInstance,
    RemoteNotFound,
    canonicalize_url,
    make_remote_sid,
    parse_remote_sid,
)


REMOTE_SID = "20260101-010101"
LOCAL_SID = "20260101-020202"


# ------------------------------------------------------------
# 隔离: 每个测试独立 settings 文件 + 清空模块全局状态
# ------------------------------------------------------------

@pytest.fixture(autouse=True)
def _iso_remote(monkeypatch, tmp_path):
    p = tmp_path / "settings.json"
    monkeypatch.setattr(ri, "SETTINGS_FILE", p)
    ri.reset_state()
    ri._session = None
    ri._MAIN_LOOP = None
    ri._monitor_task = None
    yield p
    ri.reset_state()
    ri._session = None
    ri._MAIN_LOOP = None
    ri._monitor_task = None


@pytest.fixture()
def client():
    return TestClient(server.app)


def write_settings(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    ri.reset_state()


def run_async(coro):
    async def _wrapper():
        try:
            return await coro()
        finally:
            await ri.aclose_shared_session()
    return asyncio.run(_wrapper())


def unused_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture()
def no_probe(monkeypatch):
    probes = []
    monkeypatch.setattr(ri, "trigger_probe",
                        lambda inst, *a, **k: probes.append(("one", inst.id)))
    monkeypatch.setattr(ri, "trigger_probes",
                        lambda instances=None: probes.append(
                            ("all", [i.id for i in (instances or [])])))
    return probes


# ------------------------------------------------------------
# URL 规范化 / 实例 id 命名空间
# ------------------------------------------------------------

class TestCanonicalizeUrl:
    def test_adds_default_scheme_and_trims(self):
        assert canonicalize_url("192.168.1.9:8000/") == "http://192.168.1.9:8000"
        assert canonicalize_url("  http://a.b:8000///  ") == "http://a.b:8000"

    def test_lowercases_and_strips_default_ports(self):
        assert canonicalize_url("HTTPS://Example.COM:443/Path/") == "https://example.com/Path"
        assert canonicalize_url("http://x.test:80") == "http://x.test"
        assert canonicalize_url("https://x.test:443") == "https://x.test"
        assert canonicalize_url("http://x.test:8080") == "http://x.test:8080"

    def test_drops_query_and_fragment_keeps_subpath(self):
        assert canonicalize_url("https://x.test/proxy/a/?x=1#top") == "https://x.test/proxy/a"
        assert canonicalize_url("https://x.test/") == "https://x.test"

    def test_rejects_invalid(self):
        for bad in ["", "   ", "ftp://x.test", "ws://x.test",
                    "http://user:pass@x.test", "http://x.test/a b",
                    "http://x.test/a\x00b", "http://", "http://x.test:99999"]:
            with pytest.raises(RemoteConfigError):
                canonicalize_url(bad)

    def test_idna_host_lowercase(self):
        assert canonicalize_url("http://BÜCHER.example/") == "http://xn--bcher-kva.example"


def test_remote_sid_namespace_roundtrip():
    sid = make_remote_sid("node1", "2026-01:raw")
    assert sid == "remote:node1:2026-01:raw"
    assert parse_remote_sid(sid) == ("node1", "2026-01:raw")
    assert parse_remote_sid("20260101-010101") is None
    assert parse_remote_sid("remote:") is None
    assert parse_remote_sid("remote:node1:") is None
    assert parse_remote_sid("remote:BAD:id") is None
    assert parse_remote_sid(None) is None


# ------------------------------------------------------------
# 配置读写 / 旧格式迁移 / 缓存
# ------------------------------------------------------------

class TestLoadInstances:
    def test_missing_bad_and_empty(self, tmp_path):
        assert ri.load_instances(tmp_path / "none.json") == []
        p = tmp_path / "s.json"
        p.write_text("not json", encoding="utf-8")
        assert ri.load_instances(p) == []
        for raw in [{}, {"remote": {}}, {"remote": {"url": "http://x"}, "remote_instances": []}]:
            p.write_text(json.dumps(raw), encoding="utf-8")
            assert ri.load_instances(p) == []

    def test_legacy_read_as_legacy_id(self, tmp_path):
        p = tmp_path / "s.json"
        p.write_text(json.dumps(
            {"remote": {"url": "192.168.1.9:8000/", "token": "tok"},
             "other": 1}), encoding="utf-8")
        insts = ri.load_instances(p)
        assert len(insts) == 1
        inst = insts[0]
        assert inst.id == "legacy"
        assert inst.url == "http://192.168.1.9:8000"
        assert inst.name == "192.168.1.9:8000"
        assert inst.token == "tok"
        assert "tok" not in repr(inst)

    def test_new_key_wins_even_when_empty(self, tmp_path):
        p = tmp_path / "s.json"
        p.write_text(json.dumps({
            "remote": {"url": "http://old.test", "token": "old"},
            "remote_instances": [],
        }), encoding="utf-8")
        assert ri.load_instances(p) == []

    def test_parse_skips_bad_and_duplicate_entries(self, tmp_path):
        p = tmp_path / "s.json"
        p.write_text(json.dumps({"remote_instances": [
            {"id": "good", "name": "  Home   box ", "url": "http://a.test/", "token": "t1"},
            {"id": "good", "url": "http://b.test", "token": "t2"},      # 重复 id
            {"id": "dupurl", "url": "http://a.test", "token": "t3"},    # 重复规范化 URL
            {"id": "notoken", "url": "http://c.test", "token": ""},
            {"id": "BadId", "url": "http://d.test", "token": "t4"},
            {"id": "badurl", "url": "ftp://e.test", "token": "t5"},
            "junk",
        ]}), encoding="utf-8")
        insts = ri.load_instances(p)
        assert [(i.id, i.name, i.url) for i in insts] == [
            ("good", "Home box", "http://a.test")]

    def test_cache_invalidated_by_save(self, tmp_path):
        p = tmp_path / "s.json"
        p.write_text(json.dumps({"other": 1}), encoding="utf-8")
        assert ri.load_instances(p) == []
        ri._save_instances([RemoteInstance("a", "A", "http://a.test", "t")], p)
        assert [i.id for i in ri.load_instances(p)] == ["a"]
        data = json.loads(p.read_text(encoding="utf-8"))
        assert data["other"] == 1
        assert data["remote_instances"] == [
            {"id": "a", "name": "A", "url": "http://a.test", "token": "t"}]


# ------------------------------------------------------------
# 注册表 CRUD / token 规则
# ------------------------------------------------------------

class TestCrud:
    def test_create_defaults_and_duplicate(self):
        p = ri.SETTINGS_FILE
        p.write_text(json.dumps({
            "remote": {"url": "http://old.test", "token": "old"}, "keep": 2,
        }), encoding="utf-8")
        ri.reset_state()
        inst = ri.create_instance(url="Example.COM:8000", token="tok")
        assert re.match(r"^[0-9a-f]{8}$", inst.id)
        assert inst.name == "example.com:8000"
        assert inst.url == "http://example.com:8000"
        data = json.loads(p.read_text(encoding="utf-8"))
        assert "remote" not in data and data["keep"] == 2
        # 旧键只读配置在首次写入时迁移为 id=legacy, 新实例追加在后
        assert [i["id"] for i in data["remote_instances"]] == ["legacy", inst.id]
        assert data["remote_instances"][1]["url"] == "http://example.com:8000"
        with pytest.raises(RemoteConfigError) as ei:
            ri.create_instance(url="http://example.com:8000/", token="x")
        assert ei.value.key == "server_settings.055"
        with pytest.raises(RemoteConfigError) as ei2:
            ri.create_instance(url="http://other.test", token="  ")
        assert ei2.value.key == "server_settings.054"
        with pytest.raises(RemoteConfigError) as ei3:
            ri.create_instance(url="ftp://bad", token="x")
        assert ei3.value.key == "server_settings.053"

    def test_update_token_rules(self, tmp_path):
        inst = ri.create_instance(url="http://a.test", token="keep", name="A")
        # 地址不变 + 空 token -> 保留旧 token
        u1 = ri.update_instance(inst.id, name="Renamed", url="http://a.test/", token="")
        assert u1.token == "keep" and u1.name == "Renamed" and u1.url == "http://a.test"
        # 地址变化 + 空 token -> 拒绝, 防止把旧凭据发给新主机
        with pytest.raises(RemoteConfigError) as ei:
            ri.update_instance(inst.id, url="http://b.test", token="")
        assert ei.value.key == "server_settings.057"
        assert ri.get_instance(inst.id).url == "http://a.test"
        # 地址变化 + 新 token -> 更新
        u2 = ri.update_instance(inst.id, url="http://b.test", token="new")
        assert u2.url == "http://b.test" and u2.token == "new"
        # 仅改 token
        u3 = ri.update_instance(inst.id, token="new2")
        assert u3.url == "http://b.test" and u3.token == "new2"
        # 重复 URL 拒绝
        other = ri.create_instance(url="http://c.test", token="t")
        with pytest.raises(RemoteConfigError) as ei2:
            ri.update_instance(other.id, url="http://b.test", token="t")
        assert ei2.value.key == "server_settings.055"

    def test_update_delete_not_found(self):
        with pytest.raises(RemoteNotFound):
            ri.update_instance("nope", token="t")
        with pytest.raises(RemoteNotFound):
            ri.delete_instance("nope")
        inst = ri.create_instance(url="http://a.test", token="t")
        ri.delete_instance(inst.id)
        assert ri.list_instances() == []

    def test_instance_view_never_exposes_token(self):
        inst = ri.create_instance(url="http://a.test", token="secret-token")
        view = ri.instance_view(inst)
        assert view["id"] == inst.id
        assert view["name"] == inst.name
        assert view["url"] == inst.url
        assert view["has_token"] is True
        assert "token" not in view
        assert "secret-token" not in json.dumps(view)
        summaries = ri.remote_instance_summaries()
        assert summaries[0]["id"] == inst.id and summaries[0]["health"]["state"] == "unknown"
        assert "secret-token" not in json.dumps(summaries)


# ------------------------------------------------------------
# 健康探测 / 状态机
# ------------------------------------------------------------

def _ping_stub_app():
    captured = {}

    async def ping(request):
        token = request.headers.get("x-aulos-token")
        captured["ping_token"] = token
        captured["ping_redirect"] = request.headers.get("X-Follow")
        if token == "tok":
            return web.json_response({"app": "aulos"})
        if token == "forbidden":
            return web.json_response({"detail": "no"}, status=403)
        if token == "unauthorized":
            return web.json_response({"detail": "no"}, status=401)
        if token == "other":
            return web.json_response({"app": "not-aulos"})
        if token == "err500":
            return web.json_response({"detail": "boom"}, status=500)
        if token == "badjson":
            return web.Response(text="not json", content_type="text/plain")
        if token == "redirect":
            raise web.HTTPFound("/api/ping-ok")
        if token == "slow":
            await asyncio.sleep(1)
            return web.json_response({"app": "aulos"})
        return web.json_response({"app": "aulos"})

    async def ping_ok(request):
        captured["followed_redirect"] = True
        return web.json_response({"app": "aulos"})

    async def sessions(request):
        assert request.headers.get("x-aulos-token") == "tok"
        captured["sessions_token"] = request.headers.get("x-aulos-token")
        captured["local_only"] = request.query.get("local_only")
        # 旧实例忽略 local_only，计数也应排除它聚合的其他实例。
        return web.json_response({"sessions": [
            {"id": "a"}, {"id": "b"}, {"id": "remote:other:c"},
            {"id": "d", "remote": True},
        ]})

    app = web.Application()
    app.router.add_get("/api/ping", ping)
    app.router.add_get("/api/ping-ok", ping_ok)
    app.router.add_get("/api/sessions", sessions)
    return app, captured


def test_probe_state_machine():
    async def _run():
        app, captured = _ping_stub_app()
        ts = AioTestServer(app)
        await ts.start_server()
        base = f"http://127.0.0.1:{ts.port}"

        def inst(token, timeout=2.0):
            return RemoteInstance("x", "X", base, token)

        try:
            rep = await ri.probe_instance(inst("tok"), timeout=2.0)
            assert rep.state == HealthState.HEALTHY and rep.status == 200
            assert captured["ping_token"] == "tok"
            assert rep.session_count is None

            rep = await ri.probe_instance(inst("tok"), timeout=2.0, fetch_count=True)
            assert rep.state == HealthState.HEALTHY and rep.session_count == 2
            assert captured["sessions_token"] == "tok"
            assert captured["local_only"] == "1"

            for tok in ("forbidden", "unauthorized"):
                rep = await ri.probe_instance(inst(tok), timeout=2.0)
                assert rep.state == HealthState.UNAUTHORIZED
                assert rep.status in (401, 403)

            rep = await ri.probe_instance(inst("other"), timeout=2.0)
            assert rep.state == HealthState.UNREACHABLE and rep.detail == "not_aulos"

            rep = await ri.probe_instance(inst("err500"), timeout=2.0)
            assert rep.state == HealthState.UNREACHABLE and rep.detail == "http_500"

            rep = await ri.probe_instance(inst("badjson"), timeout=2.0)
            assert rep.state == HealthState.UNREACHABLE and rep.detail == "invalid_json"

            # allow_redirects=False: 302 不跟随, 不能把 token 带去重定向目标
            rep = await ri.probe_instance(inst("redirect"), timeout=2.0)
            assert rep.state == HealthState.UNREACHABLE and rep.detail == "http_302"
            assert "followed_redirect" not in captured
        finally:
            await ts.close()
    run_async(_run)


def test_probe_timeout_and_unreachable():
    async def _run():
        app, _ = _ping_stub_app()
        ts = AioTestServer(app)
        await ts.start_server()
        try:
            rep = await ri.probe_instance(
                RemoteInstance("x", "X", f"http://127.0.0.1:{ts.port}", "slow"),
                timeout=0.05)
            assert rep.state == HealthState.UNREACHABLE and rep.detail == "timeout"
        finally:
            await ts.close()
    run_async(_run)
    rep = run_async(lambda: ri.probe_instance(
        RemoteInstance("x", "X", f"http://127.0.0.1:{unused_port()}", "tok"),
        timeout=0.5))
    assert rep.state == HealthState.UNREACHABLE


def test_health_manager_singleflight_dedup_and_config_reset(monkeypatch):
    async def _run():
        hm = ri.HealthManager()
        calls = []

        async def fake_probe(inst, *, timeout=4.0, fetch_count=False):
            calls.append((inst.id, inst.url))
            await asyncio.sleep(0.05)
            return HealthReport(HealthState.HEALTHY, "ok", 200, time_now())

        monkeypatch.setattr(ri, "probe_instance", fake_probe)
        inst = RemoteInstance("n1", "N1", "http://a.test", "t1")
        r1, r2 = await asyncio.gather(hm.probe(inst), hm.probe(inst))
        assert r1.state == HealthState.HEALTHY and r2.state == HealthState.HEALTHY
        assert len(calls) == 1                      # 并发单飞
        # 短窗口去重: 0.75s 内再次探测不再发请求
        await hm.probe(inst)
        assert len(calls) == 1
        # force 跳过短窗口去重
        await hm.probe(inst, force=True)
        assert len(calls) == 2
        # 配置 URL/token 变化: 旧报告立即失效, 下次重新探测
        inst2 = RemoteInstance("n1", "N1", "http://b.test", "t2")
        assert hm.report(inst2).state == HealthState.UNKNOWN
        await hm.probe(inst2)
        assert len(calls) == 3
        hm.reconcile([])
        assert hm.report(inst).state == HealthState.UNKNOWN
    run_async(_run)


def time_now():
    import time
    return time.time()


# ------------------------------------------------------------
# REST 透传 / 搜索透传 / WS 中继
# ------------------------------------------------------------

def _echo_stub_app(token="tok"):
    captured = []

    async def handler(request):
        if request.path == "/api/sessions/search":
            assert request.headers.get("x-aulos-token") == token
            captured.append({"path": request.path, "query": dict(request.query)})
            return web.json_response({"raw1": [{"title": "hit"}],
                                      "remote:other:raw2": [{"title": "nested"}]})
        assert request.headers.get("x-aulos-token") == token, "token 未携带"
        body = await request.text()
        captured.append({
            "method": request.method,
            "raw_path": request.raw_path,
            "path": request.path,
            "query": dict(request.query),
            "body": body,
            "token": request.headers.get("x-aulos-token"),
        })
        return web.json_response(
            {"echo": request.path, "method": request.method,
             "raw": request.raw_path.split("?")[0]}, status=201)

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handler)
    return app, captured


def test_proxy_request_roundtrip_and_session_quoting():
    async def _run():
        app, captured = _echo_stub_app()
        ts = AioTestServer(app)
        await ts.start_server()
        inst = RemoteInstance("i1", "I1", f"http://127.0.0.1:{ts.port}", "tok")
        try:
            resp = await ri.proxy_request(
                inst, "POST", "/api/sessions/x/rename",
                json_body={"title": "n"}, params={"a": "1"})
            assert resp.status_code == 201
            data = json.loads(resp.body)
            assert data == {"echo": "/api/sessions/x/rename", "method": "POST",
                            "raw": "/api/sessions/x/rename"}
            assert captured[-1]["token"] == "tok"
            assert captured[-1]["query"] == {"a": "1"}
            assert json.loads(captured[-1]["body"]) == {"title": "n"}

            resp = await ri.proxy_session_request(inst, "a/b c", "GET", "/messages")
            assert resp.status_code == 201
            raw = json.loads(resp.body)["raw"]
            assert raw == "/api/sessions/a%2Fb%20c/messages"
        finally:
            await ts.close()
    run_async(_run)


def test_proxy_unreachable_502():
    async def _run():
        inst = RemoteInstance("i1", "I1", f"http://127.0.0.1:{unused_port()}", "tok")
        resp = await ri.proxy_request(inst, "GET", "/api/sessions")
        assert resp.status_code == 502
        assert json.loads(resp.body)["detail"]
    run_async(_run)


def test_search_remote_sessions_namespaces_and_skips_unreachable(tmp_path):
    async def _run():
        app1, cap1 = _echo_stub_app("t1")
        app2, cap2 = _echo_stub_app("t2")
        ts1 = AioTestServer(app1)
        ts2 = AioTestServer(app2)
        await ts1.start_server()
        await ts2.start_server()
        try:
            write_settings(tmp_path / "settings.json", {"remote_instances": [
                {"id": "one", "name": "One", "url": f"http://127.0.0.1:{ts1.port}", "token": "t1"},
                {"id": "two", "name": "Two", "url": f"http://127.0.0.1:{ts2.port}", "token": "t2"},
                {"id": "dead", "name": "Dead", "url": f"http://127.0.0.1:{unused_port()}", "token": "t3"},
            ]})
            hits = await ri.search_remote_sessions("hello")
            assert hits == {
                make_remote_sid("one", "raw1"): [{"title": "hit"}],
                make_remote_sid("two", "raw1"): [{"title": "hit"}],
            }
            assert cap1[-1]["query"] == cap2[-1]["query"] == {
                "q": "hello", "local_only": "1"}
        finally:
            await ts1.close()
            await ts2.close()
    run_async(_run)


class _FakeBrowserWS:
    def __init__(self, incoming):
        self._incoming = list(incoming)
        self.sent = []
        self.closed = None

    async def receive_text(self):
        if self._incoming:
            return self._incoming.pop(0)
        await asyncio.sleep(3600)

    async def send_text(self, text):
        self.sent.append(text)

    async def close(self, code=None):
        self.closed = code


def test_relay_ws_cookie_auth_rewrite_and_cleanup(tmp_path):
    captured = {}

    async def ws_handler(request):
        captured["cookie"] = request.headers.get("Cookie", "")
        captured["x_token"] = request.headers.get("x-aulos-token")
        captured["query"] = dict(request.query)
        captured["path"] = request.path
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                data = json.loads(msg.data)
                # 浏览器 -> 远端: 命名空间 id 还原为 raw id
                captured.setdefault("incoming", []).append(data)
                await ws.send_str(json.dumps({
                    "type": "turn_done", "session_id": "raw-1",
                    "echo": data.get("n"),
                }))
        return ws

    app = web.Application()
    app.router.add_get("/ws/{sid}", ws_handler)

    async def _run():
        ts = AioTestServer(app)
        await ts.start_server()
        try:
            write_settings(tmp_path / "settings.json", {"remote_instances": [
                {"id": "node1", "name": "Node", "url": f"http://127.0.0.1:{ts.port}", "token": "tok"},
            ]})
            full = make_remote_sid("node1", "raw-1")
            fake = _FakeBrowserWS([json.dumps(
                {"type": "send", "session_id": full, "n": 7})])
            task = asyncio.create_task(ri.relay_ws(fake, full))
            for _ in range(100):
                if fake.sent:
                    break
                await asyncio.sleep(0.02)
            assert len(fake.sent) == 1
            echo = json.loads(fake.sent[0])
            # 远端 -> 浏览器: raw id 改为命名空间 id
            assert echo["session_id"] == full and echo["echo"] == 7
            assert captured["incoming"][0]["session_id"] == "raw-1"
            # token 走 Cookie 头, 不走 query; 用户名含 token
            assert "aulos_token=tok" in captured["cookie"]
            assert captured["x_token"] == "tok"
            assert "token" not in captured["query"]
            assert captured["path"] == "/ws/raw-1"
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            assert fake.closed == 1000
        finally:
            await ts.close()
    run_async(_run)


def test_rewrite_ws_text_handles_nested_session_ids():
    raw = json.dumps({
        "type": "event", "session_id": "raw",
        "nested": {"session_id": "raw", "items": [{"session_id": "raw"}]},
    })
    out = json.loads(ri._rewrite_ws_text(raw, "raw", "remote:n:raw"))
    assert out["session_id"] == "remote:n:raw"
    assert out["nested"]["session_id"] == "remote:n:raw"
    assert out["nested"]["items"][0]["session_id"] == "remote:n:raw"
    assert ri._rewrite_ws_text(raw, "other", "remote:n:other") == raw


def test_relay_ws_remote_close_code_propagated(tmp_path):
    async def ws_handler(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.close(code=4401, message=b"expired")
        return ws

    app = web.Application()
    app.router.add_get("/ws/{sid}", ws_handler)

    async def _run():
        ts = AioTestServer(app)
        await ts.start_server()
        try:
            write_settings(tmp_path / "settings.json", {"remote_instances": [
                {"id": "node1", "name": "Node",
                 "url": f"http://127.0.0.1:{ts.port}", "token": "tok"},
            ]})
            fake = _FakeBrowserWS([])
            await ri.relay_ws(fake, make_remote_sid("node1", "raw-1"))
            assert fake.closed == 4401
        finally:
            await ts.close()
    run_async(_run)


def test_relay_ws_unknown_session_closes_1013():
    async def _run():
        fake = _FakeBrowserWS([])
        await ri.relay_ws(fake, make_remote_sid("nope", "raw"))
        assert fake.closed == 1013
    run_async(_run)


def test_ws_unknown_instance_never_creates_local_session(client):
    """删除实例后，浏览器重连原远端会话不能进入本机的工作目录。"""
    sid = make_remote_sid("removed", REMOTE_SID)
    with client.websocket_connect(f"/ws/{sid}") as ws:
        message = ws.receive()
        assert message["type"] == "websocket.close"
        assert message["code"] == 1013
    assert sid not in server._sessions


# ------------------------------------------------------------
# 列表缓存 / 管理器配置变更重置
# ------------------------------------------------------------

def test_instance_cache_namespaces_reconciles_and_preserves_ref():
    async def _run():
        state = {"title": "one", "fail": False}

        async def sessions(request):
            assert request.headers.get("x-aulos-token") == "tok"
            if state["fail"]:
                return web.json_response({"detail": "no"}, status=500)
            return web.json_response({"sessions": [{
                "id": "raw1", "title": state["title"], "mtime": 5,
                "message_count": 2, "pinned": False, "archived": False,
                "workdir": None,
            }]})

        app = web.Application()
        app.router.add_get("/api/sessions", sessions)
        ts = AioTestServer(app)
        await ts.start_server()
        try:
            inst = RemoteInstance("iid1", "Name", f"http://127.0.0.1:{ts.port}", "tok")
            cache = ri._InstanceCache(inst)
            await cache._refresh()
            items = cache.get()
            assert len(items) == 1
            item = items[0]
            assert item["id"] == "remote:iid1:raw1"
            assert item["remote"] is True
            assert item["instance_id"] == "iid1"
            assert item["instance_name"] == "Name"
            assert item["remote_id"] == "raw1"
            assert item["title"] == "one"
            # 内容相等刷新保持列表引用稳定(避免前端整表重绘抖动)
            await cache._refresh()
            assert cache.items is items
            # 内容变化才替换
            state["title"] = "two"
            await cache._refresh()
            assert cache.items[0]["title"] == "two"
            assert cache.items is not items
            # 失败: 保留 stale 数据并递增退避
            state["fail"] = True
            await cache._refresh()
            assert cache._failures == 1 and cache.failed_at > 0
            assert cache.items[0]["title"] == "two"
        finally:
            await ts.close()
    run_async(_run)


def test_reciprocal_peers_do_not_multiply_sessions():
    """两台机器互相添加，模拟旧端总会返回本地会话和上一轮聚合结果。"""
    async def _run():
        caches = {}

        async def sessions(request):
            assert request.query.get("local_only") == "1"
            node = request.match_info["node"]
            return web.json_response({"sessions": [
                {"id": node}, *caches[node].items,
                {"id": "remote:legacy:nested"}, {"id": "other", "remote": True},
            ]})

        app = web.Application()
        app.router.add_get("/{node}/api/sessions", sessions)
        async with AioTestServer(app) as ts:
            for node, peer in (("a", "b"), ("b", "a")):
                inst = RemoteInstance(peer, peer, str(ts.make_url(f"/{peer}")), "tok")
                caches[node] = ri._InstanceCache(inst)
            for _ in range(3):
                for node, peer in (("a", "b"), ("b", "a")):
                    await caches[node]._refresh()
                    assert [row["id"] for row in caches[node].items] == [
                        make_remote_sid(peer, peer)]

    run_async(_run)


def test_manager_reuses_and_resets_cache_on_config_change():
    mgr = ri.RemoteManager()
    inst = RemoteInstance("n", "N", "http://a.test", "t")
    mgr.reconcile([inst])
    c1 = mgr.cache_for(inst)
    c2 = mgr.cache_for(RemoteInstance("n", "N", "http://a.test", "t"))
    assert c1 is c2
    # name 变化: 缓存也重置(响应里的 instance_name / 展示名要更新)
    inst2 = RemoteInstance("n", "N2", "http://a.test", "t")
    mgr.reconcile([inst2])
    assert c1.active is False
    c3 = mgr.cache_for(inst2)
    assert c3 is not c1
    # 删除实例: 缓存与健康报告清空
    mgr.health.record(inst2, HealthReport(HealthState.HEALTHY, "ok", 200, time_now()))
    mgr.reconcile([])
    assert c3.active is False
    assert mgr.health.report(inst2).state == HealthState.UNKNOWN
    assert "n" not in mgr._caches


def test_same_items_and_remote_sessions_without_instances(tmp_path):
    old = [{"id": "remote:n:a", "instance_id": "n", "instance_name": "N",
            "mtime": 5, "title": "t", "pinned": False, "archived": False,
            "message_count": 3, "workdir": None}]
    new = [dict(old[0])]
    assert ri._same_items(old, new)
    assert not ri._same_items(old, [dict(new[0], mtime=9)])
    assert not ri._same_items(old, [])
    assert ri.remote_sessions() == []


# ------------------------------------------------------------
# REST API: /api/remote-instances 系列
# ------------------------------------------------------------

def test_api_instances_crud_and_errors(client, no_probe):
    r = client.get("/api/remote-instances")
    assert r.status_code == 200 and r.json() == {"instances": []}

    r = client.post("/api/remote-instances", json={
        "name": "Home", "url": "HTTPS://Example.COM:443/", "token": "secret"})
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True
    inst = d["instance"]
    iid = inst["id"]
    assert inst["url"] == "https://example.com" and inst["name"] == "Home"
    assert inst["has_token"] is True and inst["health"]["state"] == "unknown"
    assert "secret" not in json.dumps(d)

    r = client.get("/api/remote-instances")
    assert [x["id"] for x in r.json()["instances"]] == [iid]
    assert "secret" not in r.text
    assert no_probe  # 列表/创建触发了健康探测

    # 校验失败分支
    assert client.post("/api/remote-instances",
                       json={"url": "ftp://x", "token": "t"}).status_code == 400
    r = client.post("/api/remote-instances",
                    json={"url": "https://example.com/", "token": "t"})
    assert r.status_code == 400 and "已存在" in r.json()["detail"]
    r = client.post("/api/remote-instances",
                    json={"url": "https://other.test", "token": ""})
    assert r.status_code == 400 and "令牌" in r.json()["detail"]

    # 仅改名 / 仅改地址不带 token 拒绝 / 改地址带 token 成功
    r = client.put(f"/api/remote-instances/{iid}", json={"name": "Biz"})
    assert r.status_code == 200 and r.json()["instance"]["name"] == "Biz"
    assert json.loads(ri.SETTINGS_FILE.read_text(encoding="utf-8"))["remote_instances"][0]["token"] == "secret"
    r = client.put(f"/api/remote-instances/{iid}", json={"url": "http://new.test"})
    assert r.status_code == 400 and "重新填写" in r.json()["detail"]
    r = client.put(f"/api/remote-instances/{iid}",
                   json={"url": "http://new.test", "token": "t2"})
    assert r.status_code == 200
    u = r.json()["instance"]
    assert u["url"] == "http://new.test" and u["name"] == "Biz"
    assert "t2" not in r.text

    assert client.put("/api/remote-instances/nope", json={"token": "t"}).status_code == 404
    assert client.post("/api/remote-instances/nope/test").status_code == 404
    assert client.delete("/api/remote-instances/nope").status_code == 404

    r = client.delete(f"/api/remote-instances/{iid}")
    assert r.status_code == 200 and r.json()["ok"] is True
    assert client.get("/api/remote-instances").json()["instances"] == []
    data = json.loads(ri.SETTINGS_FILE.read_text(encoding="utf-8"))
    assert data["remote_instances"] == [] and "remote" not in data


def test_api_test_connection_rules_and_payloads(client, monkeypatch, no_probe):
    calls = []

    async def fake_probe(inst, *, timeout=4.0, fetch_count=False):
        calls.append({"id": inst.id, "url": inst.url, "token": inst.token,
                      "fetch_count": fetch_count})
        assert fetch_count is True
        return HealthReport(HealthState.HEALTHY, "ok", 200, time_now(), 12, 4)

    monkeypatch.setattr(ri, "probe_instance", fake_probe)

    # 未保存表单: url 补 scheme, 独立使用填写的 token
    r = client.post("/api/remote-instances/test",
                    json={"url": "Example.COM:9000/", "token": "t1"})
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True and d["state"] == "healthy" and d["session_count"] == 4
    assert "4" in d["detail"]
    assert calls[-1]["url"] == "http://example.com:9000" and calls[-1]["token"] == "t1"

    # 空字段校验
    assert client.post("/api/remote-instances/test",
                       json={"url": "", "token": "t"}).status_code == 400
    assert client.post("/api/remote-instances/test",
                       json={"url": "http://a.test", "token": ""}).status_code == 400

    # 已存实例: 地址不变 + 空 token 沿用旧 token
    created = client.post("/api/remote-instances", json={
        "name": "A", "url": "http://a.test", "token": "saved",
    }).json()["instance"]
    iid = created["id"]
    r = client.post("/api/remote-instances/test",
                    json={"instance_id": iid, "url": "http://a.test/", "token": ""})
    assert r.status_code == 200 and calls[-1]["token"] == "saved"
    # 地址变化 + 空 token 拒绝
    r = client.post("/api/remote-instances/test",
                    json={"instance_id": iid, "url": "http://b.test", "token": ""})
    assert r.status_code == 400 and "重新填写" in r.json()["detail"]
    # 地址变化 + 新 token 允许
    r = client.post("/api/remote-instances/test",
                    json={"instance_id": iid, "url": "http://b.test", "token": "new"})
    assert r.status_code == 200 and calls[-1]["url"] == "http://b.test" and calls[-1]["token"] == "new"
    # 未知实例 id
    assert client.post("/api/remote-instances/test",
                       json={"instance_id": "nope", "url": "http://a.test",
                             "token": "t"}).status_code == 404

    # 已存实例重试: 用已存配置, 并回写健康状态
    r = client.post(f"/api/remote-instances/{iid}/test")
    assert r.status_code == 200 and r.json()["ok"] is True
    assert calls[-1]["url"] == "http://a.test" and calls[-1]["token"] == "saved"
    listed = client.get("/api/remote-instances").json()["instances"][0]
    assert listed["health"]["state"] == "healthy"
    assert listed["health"]["session_count"] == 4
    assert listed["health"]["latency_ms"] == 12


def test_sanitize_providers_payload_strips_secrets():
    out = ri.sanitize_providers_payload({
        "active": {"provider": "p2", "model": "m2"},
        "providers": [
            {"id": "p1", "name": "P1", "enabled": True,
             "api_key": "sk-secret-1", "base_url": "https://secret.example",
             "protocol": "anthropic",
             "models": [{"id": "m1", "name": "M1", "tags": ["x"]}, "m2"]},
            {"id": "p2", "name": "", "enabled": False, "api_key": "sk-secret-2",
             "models": [{"id": "m2"}, {"id": ""}]},
            {"name": "no-id"},
            "junk",
        ],
    })
    assert out == {
        "active": {"provider": "p2", "model": "m2"},
        "providers": [
            {"id": "p1", "name": "P1", "enabled": True,
             "models": [{"id": "m1", "name": "M1"}, {"id": "m2", "name": "m2"}]},
            {"id": "p2", "name": "p2", "enabled": False,
             "models": [{"id": "m2", "name": "m2"}]},
        ],
    }
    blob = json.dumps(out)
    assert "sk-secret" not in blob and "secret.example" not in blob
    assert ri.sanitize_providers_payload(None) == {
        "active": {"provider": "", "model": ""}, "providers": []}


def test_note_remote_session_created_injects_cache_and_dedups():
    inst = ri.create_instance(url="http://node.test", token="tok")
    ri.note_remote_session_created(inst, "raw-1", "D:\\w")
    items = ri.remote_sessions()
    assert len(items) == 1
    it = items[0]
    assert it["id"] == make_remote_sid(inst.id, "raw-1")
    assert it["remote_id"] == "raw-1" and it["remote"] is True
    assert it["instance_id"] == inst.id and it["workdir"] == "D:\\w"
    assert it["pinned"] is False and it["archived"] is False
    # 重复注入不重复
    ri.note_remote_session_created(inst, "raw-1")
    assert len(ri.remote_sessions()) == 1
    # 空 raw sid 忽略
    ri.note_remote_session_created(inst, "  ")
    assert len(ri.remote_sessions()) == 1
    # 真实列表回来后覆盖注入条目
    cache = ri._manager.cache_for(inst)
    cache.fetched_at = 1.0   # 跳过 get() 的后台刷新触发
    cache.items = []
    assert ri.remote_sessions() == []


def test_api_create_session_remote_proxied(client, monkeypatch, no_probe):
    inst = ri.create_instance(url="http://node.test", token="tok")
    calls = []

    async def fake_proxy(target, method, path, *, json_body=None,
                         params=None, timeout=None):
        calls.append((target.id, method, path, json_body))
        return JSONResponse({"id": "raw-9", "workdir": "D:\\r"})

    monkeypatch.setattr(ri, "proxy_request", fake_proxy)
    r = client.post("/api/sessions",
                    json={"workdir": "", "instance_id": inst.id})
    assert r.status_code == 200
    assert calls == [(inst.id, "POST", "/api/sessions", None)]
    d = r.json()
    assert d["id"] == make_remote_sid(inst.id, "raw-9")
    assert d["remote"] is True and d["instance_id"] == inst.id
    assert d["instance_name"] == inst.name and d["workdir"] == "D:\\r"
    # 注入缓存: 立刻出现在合并列表
    assert any(s["remote_id"] == "raw-9" for s in ri.remote_sessions())

    # 未知实例 404
    assert client.post("/api/sessions",
                       json={"instance_id": "nope"}).status_code == 404

    # 远端报错原样透传
    async def bad_proxy(target, method, path, **kw):
        return JSONResponse({"detail": "no such dir"}, status_code=400)

    monkeypatch.setattr(ri, "proxy_request", bad_proxy)
    r = client.post("/api/sessions", json={"instance_id": inst.id,
                                           "workdir": "D:\\bad"})
    assert r.status_code == 400 and "no such dir" in r.text

    # 远端 payload 无 id → 502
    async def empty_proxy(target, method, path, **kw):
        return JSONResponse({}, status_code=200)

    monkeypatch.setattr(ri, "proxy_request", empty_proxy)
    assert client.post("/api/sessions",
                       json={"instance_id": inst.id}).status_code == 502


def test_api_remote_instance_providers_proxied_and_sanitized(client, monkeypatch,
                                                              no_probe):
    inst = ri.create_instance(url="http://node.test", token="tok")
    calls = []

    async def fake_proxy(target, method, path, *, json_body=None,
                         params=None, timeout=None):
        calls.append((target.id, method, path))
        return JSONResponse({
            "active": {"provider": "rp1", "model": "rm1"},
            "providers": [{
                "id": "rp1", "name": "RemoteProv", "enabled": True,
                "api_key": "remote-secret-key", "base_url": "http://secret",
                "models": [{"id": "rm1", "name": "RemoteModel"}],
            }],
        })

    monkeypatch.setattr(ri, "proxy_request", fake_proxy)
    r = client.get(f"/api/remote-instances/{inst.id}/providers")
    assert r.status_code == 200
    assert calls == [(inst.id, "GET", "/api/providers")]
    d = r.json()
    assert d == {
        "active": {"provider": "rp1", "model": "rm1"},
        "providers": [{"id": "rp1", "name": "RemoteProv", "enabled": True,
                       "models": [{"id": "rm1", "name": "RemoteModel"}]}],
    }
    assert "remote-secret-key" not in r.text and "secret" not in r.text

    assert client.get("/api/remote-instances/nope/providers").status_code == 404

    async def bad_payload(target, method, path, **kw):
        class R:
            status_code = 200
            body = b"not json"
        return R()

    monkeypatch.setattr(ri, "proxy_request", bad_payload)
    assert client.get(f"/api/remote-instances/{inst.id}/providers").status_code == 502

    async def upstream_error(target, method, path, **kw):
        return JSONResponse({"detail": "remote instance unreachable"}, status_code=502)

    monkeypatch.setattr(ri, "proxy_request", upstream_error)
    r = client.get(f"/api/remote-instances/{inst.id}/providers")
    assert r.status_code == 502 and "unreachable" in r.json()["detail"]


@pytest.mark.parametrize("rep,state,detail_part", [
    (HealthReport(HealthState.UNAUTHORIZED, "unauthorized", 403, 1.0), "unauthorized", "401/403"),
    (HealthReport(HealthState.UNREACHABLE, "not_aulos", 200, 1.0), "unreachable", "不是 aulos"),
    (HealthReport(HealthState.UNREACHABLE, "timeout", None, 1.0), "unreachable", "超时"),
    (HealthReport(HealthState.UNREACHABLE, "http_500", 500, 1.0), "unreachable", "HTTP 500"),
    (HealthReport(HealthState.UNREACHABLE, "boom", None, 1.0), "unreachable", "boom"),
])
def test_test_connection_error_payloads(client, monkeypatch, no_probe,
                                        rep, state, detail_part):
    async def fake_probe(inst, *, timeout=4.0, fetch_count=False):
        return rep

    monkeypatch.setattr(ri, "probe_instance", fake_probe)
    r = client.post("/api/remote-instances/test",
                    json={"url": "http://a.test", "token": "t"})
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is False and d["state"] == state
    assert detail_part in d["detail"]


def test_legacy_endpoints_and_migration(client, no_probe, monkeypatch):
    # 无配置
    assert client.get("/api/remote-instance").json() == {
        "configured": False, "url": "", "has_token": False}

    # 旧配置只读兼容, 不立刻改写文件; 返回不含 token
    write_settings(ri.SETTINGS_FILE, {
        "other": 1,
        "remote": {"url": "http://10.0.0.5:8000/", "token": "sec"},
    })
    d = client.get("/api/remote-instance").json()
    assert d == {"configured": True, "url": "http://10.0.0.5:8000", "has_token": True}
    assert "sec" not in json.dumps(d)
    listed = client.get("/api/remote-instances").json()["instances"]
    assert [(x["id"], x["name"], x["url"]) for x in listed] == [
        ("legacy", "10.0.0.5:8000", "http://10.0.0.5:8000")]
    assert "sec" not in json.dumps(listed)

    # 首次写入迁移到 remote_instances 并移除旧键, 其它设置保留
    r = client.post("/api/remote-instance",
                    json={"url": "http://10.0.0.5:8000", "token": "newtok"})
    assert r.status_code == 200 and r.json()["configured"] is True
    data = json.loads(ri.SETTINGS_FILE.read_text(encoding="utf-8"))
    assert data["other"] == 1 and "remote" not in data
    assert data["remote_instances"][0]["id"] == "legacy"
    assert data["remote_instances"][0]["token"] == "newtok"

    # 新安全语义: 地址变化 + 空 token -> 400 (不再静默沿用旧 token)
    r = client.post("/api/remote-instance",
                    json={"url": "http://other:2", "token": ""})
    assert r.status_code == 400 and "重新填写" in r.json()["detail"]

    # 旧测试端点: 省略 url/token 时测当前已存实例
    seen = []

    async def fake_probe(inst, *, timeout=4.0, fetch_count=False):
        seen.append((inst.id, inst.url, inst.token))
        return HealthReport(HealthState.HEALTHY, "ok", 200, time_now(), 1, 2)

    monkeypatch.setattr(ri, "probe_instance", fake_probe)
    r = client.post("/api/remote-instance/test", json={})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert seen[-1][1] == "http://10.0.0.5:8000" and seen[-1][2] == "newtok"

    # enabled=false 删除并回到纯本地
    r = client.post("/api/remote-instance", json={"enabled": False})
    assert r.status_code == 200 and r.json()["configured"] is False
    data = json.loads(ri.SETTINGS_FILE.read_text(encoding="utf-8"))
    assert data["remote_instances"] == [] and "remote" not in data
    assert data["other"] == 1
    assert client.get("/api/remote-instance").json()["configured"] is False


def test_legacy_post_creates_when_empty(client, no_probe):
    r = client.post("/api/remote-instance",
                    json={"url": "http://a.test:8000/", "token": "tok"})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "configured": True,
                        "url": "http://a.test:8000", "has_token": True}
    data = json.loads(ri.SETTINGS_FILE.read_text(encoding="utf-8"))
    assert len(data["remote_instances"]) == 1
    assert data["remote_instances"][0]["url"] == "http://a.test:8000"


# ------------------------------------------------------------
# server 集成: 会话列表合并 / 确定性路由透传 / 搜索 / 权限
# ------------------------------------------------------------

def _seed_one(tmp_path, iid="node1", name="Node"):
    write_settings(tmp_path / "settings.json", {"remote_instances": [{
        "id": iid, "name": name, "url": "http://node.test:8000", "token": "tok",
    }]})
    return iid


@pytest.fixture()
def captured_session_proxy(monkeypatch):
    calls = []

    async def fake(inst, raw_sid, method, suffix="", *, json_body=None, params=None):
        calls.append({"inst": inst.id, "raw": raw_sid, "method": method,
                      "suffix": suffix, "json": json_body, "params": params})
        return JSONResponse({"ok": True, "proxied": True})

    monkeypatch.setattr(ri, "proxy_session_request", fake)
    return calls


def test_server_sessions_list_merges_remote_metadata(client, monkeypatch, _iso_remote):
    iid = _seed_one(ri.SETTINGS_FILE.parent)
    remote_item = {
        "id": make_remote_sid(iid, REMOTE_SID), "title": "remote", "mtime": 999,
        "message_count": 3, "workdir": None, "archived": False, "pinned": False,
        "remote": True, "instance_id": iid, "instance_name": "Node",
        "remote_id": REMOTE_SID,
    }
    monkeypatch.setattr(ri, "remote_sessions",
                        lambda wait_first=False, timeout=2.0: [dict(remote_item)])
    data = client.get("/api/sessions").json()
    ids = [s["id"] for s in data["sessions"]]
    assert make_remote_sid(iid, REMOTE_SID) in ids
    assert [m["id"] for m in data["remote_instances"]] == [iid]
    meta = data["remote_instances"][0]
    assert meta["name"] == "Node" and meta["url"] == "http://node.test:8000"
    assert meta["has_token"] is True and "\"token\"" not in data
    assert "\"tok\"" not in json.dumps(data)
    assert meta["health"]["state"] == "unknown"


def test_local_only_list_and_search_never_contact_peers(client, monkeypatch, tmp_path):
    """收到对端的列表和搜索请求时，即使已配置对端也不能继续转发。"""
    import aulos.search_index as search_index

    _seed_one(tmp_path)
    server._pending_sessions.add(LOCAL_SID)
    hits = {LOCAL_SID: [{"title": "needle"}]}
    monkeypatch.setattr(search_index, "search_sessions_fts", lambda store, q: hits)

    def unexpected(*args, **kwargs):
        pytest.fail("local_only 请求不应访问远程实例")

    for name in ("remote_sessions", "remote_sessions_loading",
                 "remote_instance_summaries", "search_remote_sessions"):
        monkeypatch.setattr(ri, name, unexpected)

    data = client.get("/api/sessions?local_only=1").json()
    assert [item["id"] for item in data["sessions"]] == [LOCAL_SID]
    assert data["remote_instances"] == []
    assert data["remote_loading"] is False
    assert client.get("/api/sessions/search?q=needle&local_only=1").json() == hits


def test_server_session_routes_proxy_by_namespaced_id(client, captured_session_proxy,
                                                      tmp_path):
    iid = _seed_one(tmp_path)
    sid = make_remote_sid(iid, REMOTE_SID)

    r = client.get(f"/api/sessions/{sid}/messages")
    assert r.status_code == 200 and r.json()["proxied"] is True
    assert captured_session_proxy[-1] == {
        "inst": iid, "raw": REMOTE_SID, "method": "GET",
        "suffix": "/messages", "json": None, "params": None}

    assert client.post(f"/api/sessions/{sid}/rename",
                       json={"title": "新名"}).json()["proxied"]
    assert captured_session_proxy[-1]["suffix"] == "/rename"
    assert captured_session_proxy[-1]["json"] == {"title": "新名"}

    # 远端会话不支持归档(本地不收藏远程归档): 拒绝且不代理
    n_proxy = len(captured_session_proxy)
    r = client.post(f"/api/sessions/{sid}/archive", json={"archived": True})
    assert r.status_code == 400
    assert len(captured_session_proxy) == n_proxy
    # 恢复 archived=false 仍透传, 兼容此前已归档的远端会话
    assert client.post(f"/api/sessions/{sid}/archive",
                       json={"archived": False}).json()["proxied"]
    assert captured_session_proxy[-1]["suffix"] == "/archive"
    assert captured_session_proxy[-1]["json"] == {"archived": False}

    assert client.post(f"/api/sessions/{sid}/pin",
                       json={"pinned": True}).json()["proxied"]
    assert captured_session_proxy[-1]["suffix"] == "/pin"
    assert captured_session_proxy[-1]["json"] == {"pinned": True}

    assert client.post(f"/api/sessions/{sid}/workdir",
                       json={"workdir": "/tmp/w"}).json()["proxied"]
    assert captured_session_proxy[-1]["suffix"] == "/workdir"
    assert captured_session_proxy[-1]["json"] == {"workdir": "/tmp/w"}

    assert client.delete(f"/api/sessions/{sid}").json()["proxied"]
    assert captured_session_proxy[-1]["method"] == "DELETE"
    assert captured_session_proxy[-1]["suffix"] == ""

    # 远端实例不存在 -> 不走本地 store, 消息端点返回空历史(保持本地空白语义)
    ghost = make_remote_sid("ghost", REMOTE_SID)
    n = len(captured_session_proxy)
    r = client.get(f"/api/sessions/{ghost}/messages")
    assert r.status_code == 200
    assert len(captured_session_proxy) == n


def test_server_local_session_not_proxied(client, captured_session_proxy, tmp_path):
    _seed_one(tmp_path)
    r = client.get(f"/api/sessions/{LOCAL_SID}/messages")
    assert r.status_code == 200
    assert r.json().get("session_id") == LOCAL_SID
    assert captured_session_proxy == []


def test_server_permissions_respond_rewrites_session_id(client, monkeypatch,
                                                        tmp_path):
    iid = _seed_one(tmp_path)
    calls = []

    async def fake_proxy(inst, method, path, *, json_body=None, params=None,
                         timeout=None):
        calls.append({"inst": inst.id, "method": method, "path": path,
                      "json": json_body})
        return JSONResponse({"ok": True})

    monkeypatch.setattr(ri, "proxy_request", fake_proxy)
    sid = make_remote_sid(iid, REMOTE_SID)
    body = {"session_id": sid, "request_id": "r1", "approved": True}
    r = client.post("/api/permissions/respond", json=body)
    assert r.status_code == 200
    assert calls[-1]["path"] == "/api/permissions/respond"
    assert calls[-1]["json"] == {
        "session_id": REMOTE_SID, "request_id": "r1", "approved": True}


def test_server_allow_rule_proxied_for_remote(client, captured_session_proxy,
                                              tmp_path):
    iid = _seed_one(tmp_path)
    sid = make_remote_sid(iid, REMOTE_SID)
    r = client.post(f"/api/sessions/{sid}/allow-rules", json={"rule": "cmd"})
    assert r.status_code == 200 and r.json()["proxied"] is True
    assert captured_session_proxy[-1]["suffix"] == "/allow-rules"
    assert captured_session_proxy[-1]["json"] == {"rule": "cmd"}


def test_server_search_merges_namespaced_remote_hits(client, monkeypatch, tmp_path):
    _seed_one(tmp_path)

    async def fake_search(q, timeout=6.0):
        assert q == "needle"
        return {make_remote_sid("node1", REMOTE_SID): [{"title": "hit"}]}

    import aulos.search_index as search_index
    monkeypatch.setattr(ri, "search_remote_sessions", fake_search)
    monkeypatch.setattr(search_index, "search_sessions_fts",
                        lambda store, q: {"local-sid": [{"title": "local"}]})
    data = client.get("/api/sessions/search", params={"q": "needle"}).json()
    assert data == {
        "local-sid": [{"title": "local"}],
        make_remote_sid("node1", REMOTE_SID): [{"title": "hit"}],
    }


# ------------------------------------------------------------
# --host / AULOS_HOST 解析 (与联邦无关但同文件历史保留)
# ------------------------------------------------------------

def test_host_resolution(monkeypatch):
    from aulos.server import _resolve_host
    monkeypatch.setenv("AULOS_HOST", "0.0.0.0")
    assert _resolve_host(["--host", "192.168.1.5"]) == "192.168.1.5"
    assert _resolve_host([]) == "0.0.0.0"
    monkeypatch.delenv("AULOS_HOST")
    assert _resolve_host([]) == "127.0.0.1"

# ------------------------------------------------------------
# 20261220: 远端列表预温 / 首次拉取 loading 标记 / 列表非阻塞
# ------------------------------------------------------------

def test_remote_sessions_loading_first_fetch_in_flight(tmp_path):
    """首次拉取在途(无 fetched_at/failed_at 且任务未完成)→ True;
    拉取完成或无实例 → False。"""
    _seed_one(tmp_path)
    insts = ri._sync_instances()
    assert len(insts) == 1
    cache = ri._manager.cache_for(insts[0])

    class _NeverDone:
        def done(self):
            return False

    cache._task = _NeverDone()
    cache.fetched_at = 0.0
    cache.failed_at = 0.0
    assert ri.remote_sessions_loading() is True

    cache.fetched_at = 1.0   # 已成功拉过一轮: 不再算首次在途
    assert ri.remote_sessions_loading() is False

    ri.reset_state()
    assert ri.remote_sessions_loading() is False, "无实例时恒为 False"


def test_prewarm_remote_lists_triggers_cache_get(monkeypatch):
    """预热遍历实例触发 cache.get(); 单实例异常静默不外泄。"""
    inst = RemoteInstance(id="n1", name="N", url="http://n1.test", token="t")
    gets = []

    class FakeCache:
        def get(self):
            gets.append(inst.id)
            return []

    class Boom:
        def get(self):
            raise RuntimeError("refresh failed")

    monkeypatch.setattr(type(ri._manager), "cache_for",
                        lambda self, i: FakeCache())
    ri.prewarm_remote_lists([inst])
    assert gets == ["n1"]

    monkeypatch.setattr(type(ri._manager), "cache_for",
                        lambda self, i: Boom())
    ri.prewarm_remote_lists([inst])   # 不抛


def test_server_sessions_partial_no_wait_and_loading_flag(client, monkeypatch):
    """/api/sessions(partial 与默认)不再同步等远端首拉(wait_first=False),
    并带 remote_loading 标记供前端轮询补齐。"""
    wait_args = []

    def fake_remote_sessions(*, wait_first=False, timeout=2.0):
        wait_args.append(wait_first)
        return []

    monkeypatch.setattr(ri, "remote_sessions", fake_remote_sessions)
    monkeypatch.setattr(ri, "remote_sessions_loading", lambda: True)

    data = client.get("/api/sessions?partial=1").json()
    assert data["remote_loading"] is True
    assert wait_args == [False], "partial 列表不得阻塞等远端首拉"

    full = client.get("/api/sessions").json()
    assert full["remote_loading"] is True
    assert wait_args == [False, False], "默认列表同样非阻塞"

    monkeypatch.setattr(ri, "remote_sessions_loading", lambda: False)
    assert client.get("/api/sessions").json()["remote_loading"] is False
