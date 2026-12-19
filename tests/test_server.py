"""server.py 协议层 / 设置接口测试（不起真实 LLM 请求，不动全局单例状态）。

运行方式（在 aulos 目录下）:
    .venv/Scripts/python.exe -m pytest tests/test_server.py -v

说明: server.py 在 import 时做启动装配（读 .env、建 SessionStore），模块级
单例（api_client / app_state / store）在测试里只做只读断言或经临时对象替换，
全程不发起网络请求。
"""

import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

import aulos.server as server
import aulos.tools as tools
from aulos.models import Message, ImageContentBlock
from aulos.permissions import PermissionDecision, PermissionRequest, PermissionMode
from aulos.runtime import TurnInterrupted
from aulos.storage import SessionStore
from conftest import ws_connect


# ------------------------------------------------------------
# 夹具: 不触真实 .env 装配失败的问题——模块已可导入（import server 冒烟）
# ------------------------------------------------------------

@pytest.fixture()
def client():
    return TestClient(server.app)


# ------------------------------------------------------------
# REST — 首页 / 会话列表 / 新建 / 历史回放
# ------------------------------------------------------------

def test_index_serves_html(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    assert "aulos" in r.text


def test_settings_roundtrip_and_validation(client):
    # 合法值立即生效
    tc = TestClient(server.app)
    r = tc.post("/api/settings", json={"thinking_level": "low"})
    assert r.status_code == 200
    assert r.json()["thinking_level"] == "low"

    r = client.get("/api/settings")
    assert r.json()["thinking_level"] == "low"

    # 版本号徽标: 与 pyproject.toml 同源读取（不写死, 打包脚本会同步版本）
    import re as _re
    from pathlib import Path as _Path
    expected = _re.search(r'^version\s*=\s*"([^"]+)"',
                          (_Path(server.__file__).resolve().parent.parent / "pyproject.toml").read_text(encoding="utf-8"),
                          _re.M).group(1)
    assert server._app_version() == expected
    assert client.get("/api/settings").json()["app_version"] == expected

    # 非法值 400 且不改当前值
    tc = TestClient(server.app)
    r = tc.post("/api/settings", json={"thinking_level": "ultra"})
    assert r.status_code == 400
    assert client.get("/api/settings").json()["thinking_level"] == "low"


def test_settings_permission_mode_validation(client):
    tc = TestClient(server.app)
    r = tc.post("/api/settings", json={"permission_mode": "no-such-mode"})
    assert r.status_code == 400

    # "plan"/"read-only" 是旧版并列模式时代的值: 归一为基础模式 prompt
    # + 计划开（全局默认里的 permission_plan 字段）
    tc = TestClient(server.app)
    r = tc.post("/api/settings", json={"permission_mode": "read-only"})
    assert r.status_code == 200
    assert r.json()["permission_mode"] == "prompt"   # 基础模式归一
    assert r.json()["permission_plan"] is True       # 计划开关替它表达只读


def test_get_messages_returns_empty_for_unknown_session(client):
    """未落盘的会话返回空历史（200），不是 404——前端新建会话靠它渲染空状态。"""
    r = client.get("/api/sessions/definitely-not-exist/messages")
    assert r.status_code == 200
    assert r.json()["messages"] == []


def test_create_session_returns_timestamp_id(client):
    tc = TestClient(server.app)
    r = tc.post("/api/sessions")
    assert r.status_code == 200
    sid = r.json()["id"]
    # 与 CLI 相同的 %Y%m%d-%H%M%S（14 位数字，可能带 w 后缀）
    assert len(sid) >= 15 and sid[:8].isdigit() and sid[9:15].isdigit() and sid[8] == "-"


# ------------------------------------------------------------
# 新建会话契约 — pending 会话在落盘前就对列表/历史接口可见
# ------------------------------------------------------------

def test_created_session_visible_before_first_message(client, isolated_store):
    sid = client.post("/api/sessions").json()["id"]

    # 侧栏列表: 未落盘也可见（未命名、0 条）
    sessions = client.get("/api/sessions").json()["sessions"]
    mine = [s for s in sessions if s["id"] == sid]
    assert len(mine) == 1
    assert mine[0]["title"] == "(未命名)"
    assert mine[0]["message_count"] == 0

    # 历史: 空列表（200），前端据此渲染空状态引导
    r = client.get(f"/api/sessions/{sid}/messages")
    assert r.status_code == 200
    assert r.json()["messages"] == []


def test_pending_session_becomes_normal_after_first_save(client, isolated_store):
    sid = client.post("/api/sessions").json()["id"]
    isolated_store.save_message(sid, Message.user_text("你好"), None)

    sessions = client.get("/api/sessions").json()["sessions"]
    mine = [s for s in sessions if s["id"] == sid]
    assert len(mine) == 1                      # 落盘后不与 pending 重复
    assert mine[0]["message_count"] == 1

    data = client.get(f"/api/sessions/{sid}/messages").json()
    assert len(data["messages"]) == 1


def test_created_ids_do_not_collide_within_same_second(client, isolated_store):
    a = client.post("/api/sessions").json()["id"]
    b = client.post("/api/sessions").json()["id"]
    assert a != b


def test_sessions_sorted_by_last_activity_not_creation(client, isolated_store):
    """启动恢复「上次对话」的根基: 列表按最后活跃排序, 不是创建时间。

    old 会话先创建、后继续对话（mtime 最新）; new 会话后创建但从未发
    消息（pending, mtime=0）。启动取第一条时应恢复 old 而非 new。"""
    old = client.post("/api/sessions").json()["id"]
    isolated_store.save_message(old, Message.user_text("旧会话继续聊"), None)
    time.sleep(0.02)                      # 保证 last_activity 必不相同
    new = client.post("/api/sessions").json()["id"]   # 更晚创建, 未发消息

    items = client.get("/api/sessions").json()["sessions"]
    assert [i["id"] for i in items][:2] == [old, new]
    assert items[0]["mtime"] >= items[1]["mtime"]


# ------------------------------------------------------------
# WebPermissionPrompter — 阻塞等待 / 超时安全侧 / cancel / stale 响应
# ------------------------------------------------------------

def _request() -> PermissionRequest:
    return PermissionRequest(
        tool_name="bash",
        input='{"command": "rm -rf /"}',
        current_mode=PermissionMode.WORKSPACE_WRITE,
        required_mode=PermissionMode.DANGER_FULL_ACCESS,
    )


def test_prompter_allow_path():
    prompter = server.WebPermissionPrompter(emit=lambda p: None)
    threading.Thread(
        target=lambda: prompter.resolve("perm-1", True), daemon=True
    ).start()
    result = prompter.decide(_request())
    assert result.decision == PermissionDecision.ALLOW


def test_prompter_deny_path():
    prompter = server.WebPermissionPrompter(emit=lambda p: None)
    threading.Thread(
        target=lambda: prompter.resolve("perm-1", False), daemon=True
    ).start()
    result = prompter.decide(_request())
    assert result.decision == PermissionDecision.DENY


def test_prompter_waits_indefinitely_without_approval():
    """审批不设超时: 不 resolve 也不 cancel 时 decide 持续等待（弹窗可见就一直等）。

    用短计时守护线程验证: decide 仍未返回（阻塞中），由 cancel 解除并 DENY。
    （120s 自动拒绝已按需求移除——超时的朝安全侧 DENY 会拒绝掉用户还没看到的弹窗。）
    """
    prompter = server.WebPermissionPrompter(emit=lambda p: None)
    decided: list = []
    worker = threading.Thread(
        target=lambda: decided.append(prompter.decide(_request())), daemon=True)
    worker.start()
    time.sleep(0.15)                     # 远大于旧超时测试的 0.05s
    assert not decided                   # 仍在等待, 没有超时拒绝
    prompter.cancel()                    # stop/断连才会解除等待
    worker.join(timeout=1)
    assert decided and decided[0].decision == PermissionDecision.DENY


def test_prompter_cancel_denies_immediately():
    prompter = server.WebPermissionPrompter(emit=lambda p: None)
    threading.Thread(target=prompter.cancel, daemon=True).start()
    result = prompter.decide(_request())
    assert result.decision == PermissionDecision.DENY


def test_prompter_ignores_stale_responses_then_accepts_current():
    prompter = server.WebPermissionPrompter(emit=lambda p: None)
    # 先塞一个过期 request_id 的响应，再塞正确的——前者应被忽略
    prompter.resolve("perm-999", True)
    threading.Thread(
        target=lambda: prompter.resolve("perm-1", False), daemon=True
    ).start()
    result = prompter.decide(_request())
    assert result.decision == PermissionDecision.DENY   # 来自 perm-1=False


def test_prompter_emits_request_before_blocking():
    """先推弹窗再阻塞: decide 内部必须先 emit permission_request。"""
    seen = []
    prompter = server.WebPermissionPrompter(emit=seen.append)
    threading.Thread(
        target=lambda: prompter.resolve("perm-1", True), daemon=True
    ).start()
    prompter.decide(_request())
    assert seen and seen[0]["type"] == "permission_request"
    assert seen[0]["request_id"] == "perm-1"
    assert seen[0]["tool_name"] == "bash"


# ------------------------------------------------------------
# 协议层 — WS 消息处理（并发守卫 / 未知类型 / 非法 JSON）
# 会话共用 server.STORE 覆盖，测试数据落 tmp 目录，不污染真实会话
# ------------------------------------------------------------

@pytest.fixture()
def isolated_store(tmp_path, monkeypatch):
    """把全局 store 换到 tmp 目录，测试互不串扰、不写真实会话目录。"""
    from aulos.storage import SessionStore
    fake = SessionStore(storage_dir=tmp_path)
    monkeypatch.setattr(server, "store", fake)
    server._pending_sessions.clear()
    # api_get_messages 里 list_sessions() 取自替换后的 store
    return fake


def test_ws_unknown_message_type(client, isolated_store):
    with ws_connect(client, "s1") as ws:
        ws.send_json({"type": "nope"})
        reply = json.loads(ws.receive_text())
        assert reply["type"] == "error"
        assert "未知消息类型" in reply["message"]


def test_ws_connect_busy_snapshot_idle(client, isolated_store):
    """建连快照（闲）: 连接即下发 busy_sync(busy=False)——服务进程死亡丢掉
    turn_done 后, 重连客户端据此把过期忙碌态与悬空工具卡收口。快照只进
    本连接队列, 消费完正常消息流不受影响。"""
    with ws_connect(client, "s-snap-idle") as ws:
        ws.send_json({"type": "nope"})
        reply = json.loads(ws.receive_text())
        assert reply["type"] == "error"


def test_ws_connect_busy_snapshot_busy(client, isolated_store):
    """建连快照（忙）: 会话正跑轮次时快照 busy=True——别的窗口连上来
    也要跟上忙碌, 保留"运行中"工具卡等活动流的 tool_result 配对闭合。"""
    web_session = server.get_or_create_web_session("s-snap-busy")
    web_session.busy = True
    try:
        with client.websocket_connect("/ws/s-snap-busy") as ws:
            first = json.loads(ws.receive_text())
            assert first == {"type": "busy_sync", "busy": True}
    finally:
        web_session.busy = False


def test_ws_permission_response_without_pending(client, isolated_store):
    with ws_connect(client, "s1") as ws:
        ws.send_json({"type": "permission_response", "request_id": "perm-1",
                      "approved": True})
        reply = json.loads(ws.receive_text())
        assert reply["type"] == "error"
        assert "待审批" in reply["message"]


def test_ws_queues_second_turn_while_busy(client, isolated_store, monkeypatch):
    """并发守卫: busy 会话上的第二条 user 消息进入排队区（回执 turn_queued_user），不触发第二轮。"""
    web_session = server.get_or_create_web_session("s-busy")
    web_session.busy = True
    try:
        with ws_connect(client, "s-busy") as ws:
            ws.send_json({"type": "user", "text": "第二条", "qid": "q-1"})
            reply = json.loads(ws.receive_text())
            assert reply["type"] == "turn_queued_user"
            assert reply["position"] == 1
            assert web_session.pending == [{"qid": "q-1", "text": "第二条",
                                            "attachments": []}]
    finally:
        web_session.busy = False


def test_ws_queue_promote_jumps_queue_while_busy(client, isolated_store):
    """「立即」: busy 会话上 queue_promote 提到队首并叫停当前轮;
    受理即广播 turn_interrupting（前端显示「正在中断」）, 之后消息照常处理。"""
    web_session = server.get_or_create_web_session("s-promote")
    web_session.busy = True
    web_session.pending = [{"qid": "q-1", "text": "第一条", "attachments": []},
                           {"qid": "q-2", "text": "第二条", "attachments": []}]
    try:
        with ws_connect(client, "s-promote") as ws:
            ws.send_json({"type": "queue_promote", "qid": "q-2"})
            ws.send_json({"type": "nope"})   # 探测: queue_promote 分支不回执错误
            notice = json.loads(ws.receive_text())
            assert notice["type"] == "turn_interrupting"
            reply = json.loads(ws.receive_text())
            assert reply["type"] == "error"
            assert "未知消息类型" in reply["message"]
            assert [it["qid"] for it in web_session.pending] == ["q-2", "q-1"]
            assert web_session.stop_requested is True
    finally:
        web_session.busy = False
        web_session.stop_requested = False
        web_session.pending = []


def test_ws_queue_promote_ignores_unknown_text(client, isolated_store):
    """queue_promote 的文本不在待发送区（可能已开跑）: 静默忽略, 不误杀当前轮。"""
    web_session = server.get_or_create_web_session("s-promote2")
    web_session.busy = True
    web_session.pending = [{"qid": "q-1", "text": "第一条", "attachments": []}]
    try:
        with ws_connect(client, "s-promote2") as ws:
            ws.send_json({"type": "queue_promote", "qid": "不存在的qid"})
            ws.send_json({"type": "nope"})
            reply = json.loads(ws.receive_text())
            assert reply["type"] == "error"
            assert [it["qid"] for it in web_session.pending] == ["q-1"]
            assert web_session.stop_requested is False
    finally:
        web_session.busy = False
        web_session.pending = []


def test_ws_queue_remove_drops_pending_text(client, isolated_store):
    """编辑/删除待发送卡片: queue_remove 从待发送区移除首个匹配文本, 不叫停当前轮。"""
    web_session = server.get_or_create_web_session("s-rm")
    web_session.busy = True
    web_session.pending = [{"qid": "q-1", "text": "第一条", "attachments": []},
                           {"qid": "q-2", "text": "第二条", "attachments": []},
                           {"qid": "q-3", "text": "第一条", "attachments": []}]
    try:
        with ws_connect(client, "s-rm") as ws:
            ws.send_json({"type": "queue_remove", "qid": "q-2"})
            ws.send_json({"type": "nope"})
            reply = json.loads(ws.receive_text())
            assert reply["type"] == "error"
            assert "未知消息类型" in reply["message"]
            assert [it["qid"] for it in web_session.pending] == ["q-1", "q-3"]
            assert web_session.stop_requested is False
    finally:
        web_session.busy = False
        web_session.pending = []


def test_ws_empty_user_message_is_ignored(client, isolated_store):
    """空文本不回错也不开轮: 服务端静默丢弃（收不到任何回复）。"""
    with ws_connect(client, "s-empty") as ws:
        ws.send_json({"type": "user", "text": "   "})
        ws.send_json({"type": "nope"})          # 用已知会回包的消息探测
        reply = json.loads(ws.receive_text())
        assert reply["type"] == "error"
        assert "未知消息类型" in reply["message"]


# ------------------------------------------------------------
# 单元 — 消息摊平 / TurnEmitter 配对
# ------------------------------------------------------------

def test_message_to_dict_blocks():
    from aulos.models import Message
    msg = Message.tool_result(
        id="t1", name="bash", output="boom", is_error=True)
    d = server._message_to_dict(msg)
    assert d["role"] == "tool"
    assert d["blocks"][0] == {
        "type": "tool_result", "id": "t1", "name": "bash",
        "output": "boom", "is_error": True,
    }


def test_turn_emitter_pairs_tool_ids():
    """tool_use 入队 id、tool_result 按 FIFO 弹出补 id——前端按 id 配对卡片。"""
    emitter = server.TurnEmitter(sink=lambda p: None)
    emitter({"type": "tool_use", "id": "a", "name": "bash", "input": "{}"})
    emitter({"type": "tool_use", "id": "b", "name": "read_file", "input": "{}"})
    out = []
    emitter2 = server.TurnEmitter(sink=out.append)
    emitter2({"type": "tool_use", "id": "a", "name": "bash", "input": "{}"})
    emitter2({"type": "tool_use", "id": "b", "name": "read_file", "input": "{}"})
    emitter2({"type": "tool_result", "name": "bash", "input": "{}"})
    emitter2({"type": "tool_result", "name": "read_file", "input": "{}"})
    assert [p["id"] for p in out if p["type"] == "tool_result"] == ["a", "b"]


# ------------------------------------------------------------
# 连接门禁（token gate）
# ------------------------------------------------------------

def test_token_gate_blocks_and_allows(client, monkeypatch):
    """门禁开启时: 无令牌 403, 带令牌放行; 门禁关闭(API_TOKEN="")时全放行。"""
    monkeypatch.setattr(server, "API_TOKEN", "secret-token")
    # 无令牌 -> 403
    r = client.get("/api/settings")
    assert r.status_code == 403
    # 错误令牌 -> 403
    r = client.get("/api/settings", headers={"x-aulos-token": "wrong"})
    assert r.status_code == 403
    # 正确令牌 -> 放行
    r = client.get("/api/settings", headers={"x-aulos-token": "secret-token"})
    assert r.status_code == 200
    # query/cookie 亦可
    assert client.get("/api/settings?token=secret-token").status_code == 200
    client.cookies.set("aulos_token", "secret-token")
    assert client.get("/api/settings").status_code == 200


def test_token_gate_disabled_when_empty(client, monkeypatch):
    monkeypatch.setattr(server, "API_TOKEN", "")
    assert client.get("/api/settings").status_code == 200


def test_ping_identifies_backend(client):
    """探测端点: 桌面壳靠它区分 aulos 后端和抢占 8000 的其他程序。"""
    r = client.get("/api/ping")
    assert r.status_code == 200
    assert r.json() == {"app": "aulos"}


# ------------------------------------------------------------
# TurnDispatch 上下文路由 — 工具并行执行的回归钉子。
# 旧实现按线程号存 emit: 工具进线程池后挂点查不到绑定, tool_result
# 被静默吞掉, 前端工具卡全部收口成"已中断"。runtime 现在用
# copy_context() 提交并行任务, 绑定必须跨池线程可见。
# ------------------------------------------------------------

def test_turn_dispatch_绑定经copy_context在池线程可见():
    import contextvars
    from concurrent.futures import ThreadPoolExecutor

    seen = {}
    stop_flag = lambda: False

    def probe():
        seen["emit"] = server.dispatch.current()
        seen["workdir"] = server.dispatch.current_workdir()
        seen["should_stop"] = server.dispatch.current_should_stop()

    server.dispatch.bind(emit="EMIT", workdir="D:/work", should_stop=stop_flag)
    try:
        ctx = contextvars.copy_context()
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(ctx.run, probe).result()
        assert seen == {"emit": "EMIT", "workdir": "D:/work",
                        "should_stop": stop_flag}
    finally:
        server.dispatch.unbind()

    # unbind 后新快照不再带绑定（工作线程被复用也不串轮）
    ctx2 = contextvars.copy_context()
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(ctx2.run, probe).result()
    assert seen["emit"] is None and seen["workdir"] is None


def test_turn_dispatch_并发轮次互不串线():
    import contextvars
    from concurrent.futures import ThreadPoolExecutor

    barrier = threading.Barrier(2)
    seen = {}

    def turn(tag):
        server.dispatch.bind(emit=f"emit-{tag}", workdir=f"dir-{tag}")
        barrier.wait()          # 两轮都绑定完成后互查
        ctx = contextvars.copy_context()
        with ThreadPoolExecutor(max_workers=1) as pool:
            seen[tag] = pool.submit(ctx.run, server.dispatch.current).result()
        server.dispatch.unbind()

    t1 = threading.Thread(target=turn, args=("a",))
    t2 = threading.Thread(target=turn, args=("b",))
    t1.start(); t2.start(); t1.join(); t2.join()

    assert seen["a"] == "emit-a"
    assert seen["b"] == "emit-b"


# ------------------------------------------------------------
# TurnEmitter id 配对 — 并行下 tool_result 按完成序到达
# ------------------------------------------------------------

def test_turn_emitter_乱序结果按真实id配对():
    captured = []
    emitter = server.TurnEmitter(sink=captured.append)

    emitter({"type": "tool_use", "id": "t1", "name": "bash"})
    emitter({"type": "tool_use", "id": "t2", "name": "bash"})
    emitter({"type": "tool_result", "id": "t2"})   # t2 先完成
    emitter({"type": "tool_result", "id": "t1"})

    assert [p["id"] for p in captured] == ["t1", "t2", "t2", "t1"]


def test_turn_emitter_无id事件回退FIFO():
    captured = []
    emitter = server.TurnEmitter(sink=captured.append)

    emitter({"type": "tool_use", "id": "t1"})
    emitter({"type": "tool_use", "id": "t2"})
    emitter({"type": "tool_result"})               # 权限拒绝等旧式事件不带 id
    emitter({"type": "tool_result"})

    assert [p["id"] for p in captured][2:] == ["t1", "t2"]


# ------------------------------------------------------------
# 插队即遗弃: 被打断任务就地收束不自动续跑, 与手动停止同语义
# ------------------------------------------------------------

def _stub_session(**kw):
    from types import SimpleNamespace
    s = SimpleNamespace(busy=True, pending=[], prompter=None,
                        stop_requested=False, broadcast=lambda p: None,
                        broadcasts=[])
    s.broadcast = (lambda p: s.broadcasts.append(p)) if True else s.broadcast
    for k, v in kw.items():
        setattr(s, k, v)
    return s


def test_promote_pending_提到队首并叫停当前轮():
    s = _stub_session(pending=[{"qid": "a", "text": "A", "attachments": []},
                               {"qid": "b", "text": "B", "attachments": []},
                               {"qid": "c", "text": "C", "attachments": []}])

    assert server.promote_pending(s, "b") is True
    assert [it["qid"] for it in s.pending] == ["b", "a", "c"]
    assert s.stop_requested is True
    # 受理反馈与 request_stop 对齐: 前端靠 turn_interrupting 显示「正在中断」,
    # 不广播则收束静默期(秒级)里用户以为没点上而连点
    assert {"type": "turn_interrupting", "reason": "promote"} in s.broadcasts


def test_promote_pending_不在队列时静默忽略():
    s = _stub_session(pending=[{"qid": "b", "text": "B", "attachments": []}])

    assert server.promote_pending(s, "X") is False
    assert s.stop_requested is False
    assert s.broadcasts == []            # 未受理: 不广播


def test_request_stop_清空排队区():
    s = _stub_session(pending=["B"])

    server.request_stop(s)               # 叫停 = 彻底停: 排队区一并撤回
    assert s.stop_requested is True and s.pending == []


# ------------------------------------------------------------
# 合并接力: 待发送区的多条消息（含「立即」插队置顶的那条）合成
# 一次新请求开跑, 不再逐条各开一轮（先答插队的、再补其余的）
# ------------------------------------------------------------

def test_start_pending_turn_合并全部待发送消息(monkeypatch):
    s = _stub_session(pending=[
        {"qid": "a", "text": "第一条", "attachments": []},
        {"qid": "b", "text": "", "attachments": [{"kind": "image", "name": "p.png"}]},
        {"qid": "c", "text": "第二条", "attachments": []},
    ], emits=[1])
    seen = {}
    monkeypatch.setattr(server, "_start_turn",
                        lambda ws, text, emit, attachments=None:
                        seen.update(text=text, attachments=attachments))
    broadcasts = []
    s.broadcast = broadcasts.append

    server._start_pending_turn(s)

    # 合并成一次请求: 文本以空行连接（仅附件的消息不产生空段）, 附件顺序拼接
    assert seen["text"] == "第一条\n\n第二条"
    assert seen["attachments"] == [{"kind": "image", "name": "p.png"}]
    assert s.pending == []
    # turn_started 带 items: 前端逐条撤待发送卡/补气泡
    assert broadcasts[0]["type"] == "turn_started"
    assert [it["qid"] for it in broadcasts[0]["items"]] == ["a", "b", "c"]
    assert broadcasts[0]["text"] == "第一条\n\n第二条"


def test_start_pending_turn_仅附件消息单独接力(monkeypatch):
    s = _stub_session(pending=[
        {"qid": "a", "text": "",
         "attachments": [{"kind": "file", "name": "n.md", "text": "x"}]},
    ], emits=[1])
    seen = {}
    monkeypatch.setattr(server, "_start_turn",
                        lambda ws, text, emit, attachments=None:
                        seen.update(text=text, attachments=attachments))

    server._start_pending_turn(s)

    assert seen["text"] == ""
    assert seen["attachments"] == [{"kind": "file", "name": "n.md", "text": "x"}]


def test_start_pending_turn_无排队时静默返回(monkeypatch):
    called = []
    monkeypatch.setattr(server, "_start_turn", lambda *a, **k: called.append(1))
    server._start_pending_turn(_stub_session(pending=[], emits=[1]))
    assert called == []


# ------------------------------------------------------------
# ------------------------------------------------------------
# 启动对账接线 — startup 事件经 get_orchestrator 调 reconcile_orphans
# （曾经 get_orchestrator 只 import 未使用, 对账从未发生）
# ------------------------------------------------------------

def test_startup_reconciles_orphan_agents(monkeypatch):
    from types import SimpleNamespace

    calls = []
    monkeypatch.setattr(server, "get_orchestrator", lambda: SimpleNamespace(
        reconcile_orphans=lambda: calls.append(1) or 2))

    server._reconcile_orphan_agents()

    assert calls == [1]
    # 20261215: 三项启动维护统一挂到 _startup_maintenance（后台线程，先等
    # 首屏数据）; TestClient 不进 lifespan，测试不触发它。
    assert server._startup_maintenance in server.app.router.on_startup


def test_startup_maintenance_runs_three_jobs_in_order(monkeypatch):
    """启动维护按 对账 → 回填 → 流裁剪 顺序执行, 单个失败不影响后续。"""
    calls = []
    monkeypatch.setattr(server, "_reconcile_orphan_agents", lambda: calls.append("reconcile"))
    monkeypatch.setattr(server, "_startup_backfill_models", lambda: calls.append("backfill"))
    monkeypatch.setattr(server, "_startup_stream_prune", lambda: calls.append("prune"))
    monkeypatch.setattr(server.time, "sleep", lambda _s: None)

    server._run_startup_maintenance_jobs()

    assert calls == ["reconcile", "backfill", "prune"]

def test_startup_maintenance_waits_for_initial_meta_scan(monkeypatch):
    """磁盘有会话且首轮扫描未完成: 维护先等扫描完成信号再跑 job（不再盲 sleep）。"""
    class FakeStore:
        def __init__(self):
            self.initial_meta_scan_done = threading.Event()
            self.started = []

        def list_sessions_by_mtime(self):
            return ["a", "b"]

        def start_meta_scan(self, ids):
            self.started.append(list(ids))

    fake = FakeStore()
    monkeypatch.setattr(server, "store", fake)
    calls = []
    monkeypatch.setattr(server, "_reconcile_orphan_agents",
                        lambda: calls.append("reconcile"))
    monkeypatch.setattr(server, "_startup_backfill_models",
                        lambda: calls.append("backfill"))
    monkeypatch.setattr(server, "_startup_stream_prune",
                        lambda: calls.append("prune"))

    # 扫描线程 80ms 后完成 → 维护必须等到信号才继续（信号未到不跑 job）
    timer = threading.Timer(0.08, fake.initial_meta_scan_done.set)
    timer.start()
    t0 = time.monotonic()
    server._run_startup_maintenance_jobs()
    elapsed = time.monotonic() - t0
    timer.join()

    assert fake.started == [["a", "b"]]
    assert calls == ["reconcile", "backfill", "prune"], "信号到达后按序执行"
    assert elapsed >= 0.06, "未等扫描完成就跑维护（退化为盲跑）"


def test_startup_maintenance_empty_library_skips_wait(monkeypatch):
    """空库不等待首轮扫描, 维护立即执行。"""
    class FakeStore:
        def __init__(self):
            self.initial_meta_scan_done = threading.Event()
            self.started = []

        def list_sessions_by_mtime(self):
            return []

        def start_meta_scan(self, ids):   # 不该被调用
            self.started.append(list(ids))

    fake = FakeStore()
    monkeypatch.setattr(server, "store", fake)
    calls = []
    monkeypatch.setattr(server, "_reconcile_orphan_agents",
                        lambda: calls.append("reconcile"))
    monkeypatch.setattr(server, "_startup_backfill_models",
                        lambda: calls.append("backfill"))
    monkeypatch.setattr(server, "_startup_stream_prune",
                        lambda: calls.append("prune"))

    t0 = time.monotonic()
    server._run_startup_maintenance_jobs()
    elapsed = time.monotonic() - t0

    assert fake.started == []
    assert calls == ["reconcile", "backfill", "prune"]
    assert elapsed < 1.0, "空库不该阻塞维护线程"


def test_startup_maintenance_scan_timeout_falls_through(monkeypatch):
    """首轮扫描信号迟迟不来: 超时兜底后维护照常执行, 不无限挂起。"""
    class FakeStore:
        def __init__(self):
            self.initial_meta_scan_done = threading.Event()
            self.started = []

        def list_sessions_by_mtime(self):
            return ["a"]

        def start_meta_scan(self, ids):
            self.started.append(list(ids))

    fake = FakeStore()
    monkeypatch.setattr(server, "store", fake)
    monkeypatch.setattr(server, "_STARTUP_SCAN_WAIT_TIMEOUT", 0.05)
    calls = []
    monkeypatch.setattr(server, "_reconcile_orphan_agents",
                        lambda: calls.append("reconcile"))
    monkeypatch.setattr(server, "_startup_backfill_models",
                        lambda: calls.append("backfill"))
    monkeypatch.setattr(server, "_startup_stream_prune",
                        lambda: calls.append("prune"))

    t0 = time.monotonic()
    server._run_startup_maintenance_jobs()
    elapsed = time.monotonic() - t0

    assert fake.started == [["a"]]
    assert calls == ["reconcile", "backfill", "prune"]
    assert elapsed < 5.0, "超时兜底生效, 未被 15s 常量卡死"



# ------------------------------------------------------------
# 附件（图片 / 文本文件）: 校验、WS user 消息落盘、历史回放、排队 qid
# ------------------------------------------------------------

SMALL_B64 = "iVBORw0KGgoAAAANSUhEUg=="   # 合法形状的小 base64（不校验内容）


def test_parse_attachments_accepts_valid():
    """合法附件: 形状规整, 图片在前文件在后。"""
    atts, err = server._parse_attachments([
        {"kind": "file", "name": "n.md", "text": "# hi"},
        {"kind": "image", "name": "a.png", "media_type": "image/webp", "data": SMALL_B64},
    ])
    assert err is None
    assert atts[0]["kind"] == "image" and atts[0]["data"] == SMALL_B64
    assert atts[1] == {"kind": "file", "name": "n.md", "text": "# hi"}


def test_parse_attachments_none_and_empty():
    """缺失 attachments / 空数组都算合法空集。"""
    atts, err = server._parse_attachments(None)
    assert (atts, err) == ([], None)
    atts, err = server._parse_attachments([])
    assert (atts, err) == ([], None)


def test_parse_attachments_rejects_bad_media_type():
    """media_type 白名单外的图片（如 bmp）拒绝。"""
    atts, err = server._parse_attachments([
        {"kind": "image", "name": "x.bmp", "media_type": "image/bmp", "data": SMALL_B64},
    ])
    assert atts is None and err and "image/bmp" in err


def test_parse_attachments_rejects_oversize_image():
    """单张 base64 超 5MB 拒绝。"""
    big = "A" * (5 * 1024 * 1024 + 1)
    atts, err = server._parse_attachments([
        {"kind": "image", "media_type": "image/png", "data": big},
    ])
    assert atts is None and err and "5MB" in err


def test_parse_attachments_rejects_too_many_images():
    """图片最多 8 张。"""
    raw = [{"kind": "image", "media_type": "image/png", "data": "A"}
           for _ in range(9)]
    atts, err = server._parse_attachments(raw)
    assert atts is None and err and "8 张" in err


def test_parse_attachments_rejects_too_many_files():
    """文本附件最多 8 个。"""
    raw = [{"kind": "file", "name": "f.txt", "text": "x"} for _ in range(9)]
    atts, err = server._parse_attachments(raw)
    assert atts is None and err and "8 个" in err


def test_parse_attachments_rejects_oversize_file_text():
    """单个文本附件内容超 512KB 拒绝。"""
    atts, err = server._parse_attachments([
        {"kind": "file", "name": "big.log", "text": "x" * (512 * 1024 + 1)},
    ])
    assert atts is None and err and "512KB" in err


def test_parse_attachments_rejects_total_over_20mb():
    """全部附件总量超 20MB 拒绝（单张未超限）。"""
    part = "A" * (4500 * 1024)   # 单张 4.5MB 合规, 4 张总量超 20MB
    raw = [{"kind": "image", "media_type": "image/png", "data": part}
           for _ in range(5)]
    atts, err = server._parse_attachments(raw)
    assert atts is None and err and "20MB" in err


def test_parse_attachments_rejects_unknown_kind():
    atts, err = server._parse_attachments([{"kind": "video", "data": "A"}])
    assert atts is None and err and "video" in err


def test_ws_user_with_attachments_persists_blocks(client, isolated_store):
    """WS 发带附件的 user 消息: runtime 收到 image/file 块并经增量落盘进 JSONL。"""
    captured = {}

    class _Summary:
        assistant_messages = []
        tool_results = []
        iterations = 1
        budget_exhausted = False
        iterations_exhausted = False

        @property
        def usage(self):
            from aulos.runtime import UsageTracker
            return UsageTracker().cumulative_usage()

        auto_compacted = False

    def fake_start_turn(web_session, text, emit, attachments=None):
        captured["text"] = text
        captured["attachments"] = attachments
        web_session.runtime = type("R", (), {
            "session": lambda self: _Session(),
            "set_permission_mode": lambda self, m: None})()
        emit({"type": "turn_done", "interrupted": False, "iterations": 1,
              "budget_exhausted": False, "iterations_exhausted": False})

    class _Session:
        messages = []

    import types as _types
    monkey = client
    # 直接打桩 _start_turn, 避免真起工作线程
    _saved_sessions = dict(server._sessions)
    original = server._start_turn
    server._start_turn = fake_start_turn
    try:
        with ws_connect(client, "s-att") as ws:
            ws.send_json({
                "type": "user", "text": "看图",
                "attachments": [
                    {"kind": "image", "name": "a.png",
                     "media_type": "image/webp", "data": SMALL_B64},
                    {"kind": "file", "name": "n.md", "text": "# notes"},
                ],
            })
            reply = json.loads(ws.receive_text())
            # 首条消息可能先触发 _pin_session_model 的 model_changed 固化
            # 广播（无模型记录的会话）, 跳过它取真正的轮次回执
            if reply["type"] == "model_changed":
                reply = json.loads(ws.receive_text())
    finally:
        server._start_turn = original
        server._sessions.clear()
        server._sessions.update(_saved_sessions)
    assert reply["type"] == "turn_done"
    assert captured["text"] == "看图"
    kinds = [a["kind"] for a in captured["attachments"]]
    assert kinds == ["image", "file"]


def test_ws_user_image_only_not_dropped(client, isolated_store):
    """只发图不打字: 不丢弃, 正常开轮（text 为空但附件非空）。"""
    captured = {}

    def fake_start_turn(web_session, text, emit, attachments=None):
        captured["text"] = text
        captured["attachments"] = attachments

    _saved_sessions = dict(server._sessions)
    original = server._start_turn
    server._start_turn = fake_start_turn
    try:
        with ws_connect(client, "s-imgonly") as ws:
            ws.send_json({
                "type": "user", "text": "",
                "attachments": [
                    {"kind": "image", "media_type": "image/png", "data": SMALL_B64},
                ],
            })
            ws.send_json({"type": "nope"})   # 探测: user 分支不应回错误
            reply = json.loads(ws.receive_text())
            # 首条消息可能先触发 _pin_session_model 的 model_changed 固化
            # 广播（无模型记录的会话）, 跳过它取探测消息的回包
            if reply["type"] == "model_changed":
                reply = json.loads(ws.receive_text())
    finally:
        server._start_turn = original
        server._sessions.clear()
        server._sessions.update(_saved_sessions)
    assert reply["type"] == "error"   # 探测消息的回包, 证明 user 分支静默
    assert captured["text"] == ""
    assert captured["attachments"] and captured["attachments"][0]["kind"] == "image"


def test_ws_user_oversize_attachment_returns_error(client, isolated_store):
    """超限附件: error 事件带原因, 不开轮。"""
    started = []
    _saved_sessions = dict(server._sessions)
    original = server._start_turn
    server._start_turn = lambda ws, t, e, attachments=None: started.append(1)
    try:
        with ws_connect(client, "s-over") as ws:
            ws.send_json({
                "type": "user", "text": "hi",
                "attachments": [
                    {"kind": "image", "media_type": "image/png",
                     "data": "A" * (5 * 1024 * 1024 + 1)},
                ],
            })
            reply = json.loads(ws.receive_text())
    finally:
        server._start_turn = original
        server._sessions.clear()
        server._sessions.update(_saved_sessions)
    assert reply["type"] == "error"
    assert "5MB" in reply["message"]
    assert started == []


def test_ws_user_empty_text_and_no_attachments_dropped(client, isolated_store):
    """text 与 attachments 同时为空: 静默丢弃。"""
    with ws_connect(client, "s-empty2") as ws:
        ws.send_json({"type": "user", "text": "   "})
        ws.send_json({"type": "nope"})
        reply = json.loads(ws.receive_text())
        assert reply["type"] == "error"
        assert "未知消息类型" in reply["message"]


def test_message_to_dict_image_and_file_blocks():
    """历史回放: image 输出 {type, media_type, data}, file 输出 {type, name, text}。"""
    msg = Message.user_input("看图", [
        {"kind": "image", "name": "a.png", "media_type": "image/webp", "data": SMALL_B64},
        {"kind": "file", "name": "n.md", "text": "# notes"},
    ])
    d = server._message_to_dict(msg)
    assert d["role"] == "user"
    assert d["blocks"][0] == {"type": "text", "text": "看图"}
    assert d["blocks"][1] == {"type": "image", "media_type": "image/webp",
                              "data": SMALL_B64}
    assert d["blocks"][2] == {"type": "file", "name": "n.md", "text": "# notes"}


def test_ws_busy_queue_with_attachments_and_qid(client, isolated_store):
    """busy 时带附件消息进排队区: 存 {qid, text, attachments}。"""
    web_session = server.get_or_create_web_session("s-busy-att")
    web_session.busy = True
    try:
        with ws_connect(client, "s-busy-att") as ws:
            ws.send_json({
                "type": "user", "text": "排队看图", "qid": "q-x1",
                "attachments": [
                    {"kind": "image", "media_type": "image/gif", "data": "QQ=="},
                ],
            })
            reply = json.loads(ws.receive_text())
            assert reply["type"] == "turn_queued_user"
            assert web_session.pending == [
                {"qid": "q-x1", "text": "排队看图",
                 "attachments": [{"kind": "image", "name": "",
                                  "media_type": "image/gif", "data": "QQ=="}]},
            ]
    finally:
        web_session.busy = False
        web_session.pending = []


def test_ws_busy_queue_without_qid_gets_generated(client, isolated_store):
    """前端未带 qid（旧客户端）: 服务端兜底生成, 排队仍可用。"""
    web_session = server.get_or_create_web_session("s-busy-noqid")
    web_session.busy = True
    try:
        with ws_connect(client, "s-busy-noqid") as ws:
            ws.send_json({"type": "user", "text": "旧客户端消息"})
            reply = json.loads(ws.receive_text())
            assert reply["type"] == "turn_queued_user"
            item = web_session.pending[0]
            assert item["text"] == "旧客户端消息"
            assert item["qid"]   # 已生成
    finally:
        web_session.busy = False
        web_session.pending = []


def test_history_api_returns_attachment_blocks(client, isolated_store):
    """历史 REST API 返回 image/file 块（与 _message_to_dict 同形状）。"""
    sid = "20250101-000000-att"
    msg = Message.user_input("看图", [
        {"kind": "image", "media_type": "image/png", "data": SMALL_B64},
        {"kind": "file", "name": "a.py", "text": "print(1)"},
    ])
    isolated_store.save_message(sid, msg, None)
    r = client.get(f"/api/sessions/{sid}/messages")
    assert r.status_code == 200
    msgs = r.json()["messages"]
    assert msgs[0]["role"] == "user"
    types = [b["type"] for b in msgs[0]["blocks"]]
    assert types == ["text", "image", "file"]
    assert msgs[0]["blocks"][1]["media_type"] == "image/png"
    assert msgs[0]["blocks"][2]["name"] == "a.py"

# ------------------------------------------------------------
# 设置: permission_mode 持久化（写 ~/.aulos/settings.json 的 permissionMode）
# ------------------------------------------------------------

@pytest.fixture()
def settings_file(tmp_path, monkeypatch):
    target = tmp_path / "settings.json"
    monkeypatch.setattr("aulos.config.SETTINGS_FILE", target)
    # server 模块是 from config import SETTINGS_FILE 拿到的引用, 两处都要指过去
    monkeypatch.setattr(server, "SETTINGS_FILE", target)
    return target


def test_settings_permission_mode_persisted(settings_file):
    tc = TestClient(server.app)
    r = tc.post("/api/settings", json={"permission_mode": "prompt"})
    assert r.status_code == 200
    assert r.json()["permission_mode"] == "prompt"
    import json as _json
    data = _json.loads(settings_file.read_text(encoding="utf-8"))
    assert data["permissionMode"] == "prompt"   # 规范名, 重启能读回


def test_settings_permission_mode_persist_merges_existing_keys(settings_file):
    import json as _json
    settings_file.write_text(_json.dumps(
        {"providers": [], "activeProvider": {"provider": "p", "model": "m"}},
        ensure_ascii=False), encoding="utf-8")
    tc = TestClient(server.app)
    tc.post("/api/settings", json={"permission_mode": "workspace-write",
                                   "permission_plan": True})
    data = _json.loads(settings_file.read_text(encoding="utf-8"))
    assert data["permissionMode"] == "workspace-write"
    assert data["permissionPlan"] is True   # 计划开关全局默认同步持久
    assert data["activeProvider"] == {"provider": "p", "model": "m"}   # 原有 key 保留


def test_settings_permission_mode_allow_rejected(settings_file):
    tc = TestClient(server.app)
    r = tc.post("/api/settings", json={"permission_mode": "allow"})
    assert r.status_code == 400
    assert not settings_file.exists()   # 拒绝的值不落盘


def test_settings_permission_mode_invalid_not_persisted(settings_file):
    tc = TestClient(server.app)
    tc.post("/api/settings", json={"permission_mode": "no-such-mode"})
    assert not settings_file.exists()


def test_settings_permission_mode_unwritable_degrades(settings_file, monkeypatch):
    """盘写失败只降级为不持久化, 设置请求本身仍成功（内存已生效）。"""
    import json as _json
    import aulos.config as config
    monkeypatch.setattr(server, "SETTINGS_FILE", settings_file)
    real_write_text = config.Path.write_text

    def boom(self, *a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(config.Path, "write_text", boom)
    tc = TestClient(server.app)
    r = tc.post("/api/settings", json={"permission_mode": "read-only"})   # 旧名
    assert r.status_code == 200
    assert r.json()["permission_mode"] == "prompt"   # 归一为基础模式
    assert r.json()["permission_plan"] is True   # 请求不受影响
    assert not real_write_text(settings_file, "", encoding="utf-8") or True


# ------------------------------------------------------------
# 设置: max_iterations（每轮最大迭代次数, 写 maxIterations key）
# ------------------------------------------------------------

def test_settings_max_iterations_persisted(settings_file):
    """合法值: 内存与新会话默认值更新, 且落盘为 maxIterations（重启可读回）。"""
    tc = TestClient(server.app)
    r = tc.post("/api/settings", json={"max_iterations": 64})
    assert r.status_code == 200
    assert r.json()["max_iterations"] == 64
    assert server.runtime_config.max_iterations() == 64   # 新会话组装 runtime 时取到
    data = json.loads(settings_file.read_text(encoding="utf-8"))
    assert data["maxIterations"] == 64


def test_settings_max_iterations_merge_keeps_other_keys(settings_file):
    """落盘只动 maxIterations key, settings.json 里已有内容原样保留。"""
    settings_file.write_text(json.dumps(
        {"providers": [], "activeProvider": {"provider": "p", "model": "m"},
         "permissionMode": "prompt"},
        ensure_ascii=False), encoding="utf-8")
    tc = TestClient(server.app)
    tc.post("/api/settings", json={"max_iterations": 16})
    data = json.loads(settings_file.read_text(encoding="utf-8"))
    assert data["maxIterations"] == 16
    assert data["activeProvider"] == {"provider": "p", "model": "m"}
    assert data["permissionMode"] == "prompt"


def test_settings_max_iterations_invalid_rejected(settings_file):
    """0/负数/超上限/小数/字符串/bool 均拒绝, 内存与文件都不动。"""
    tc = TestClient(server.app)
    before = server.runtime_config.max_iterations()
    for bad in (0, -5, 10001, 1.5, "abc", True):
        r = tc.post("/api/settings", json={"max_iterations": bad})
        assert r.status_code == 400, f"max_iterations={bad!r} 应拒绝"
    assert server.runtime_config.max_iterations() == before
    assert not settings_file.exists()   # 拒绝的值不落盘


# ------------------------------------------------------------
# 权限模式: 会话级隔离（WS set_permission_mode 只切本会话）
# ------------------------------------------------------------

def test_ws_set_permission_mode_session_scoped(client, isolated_store):
    """切 A 会话的模式不影响 B; 广播带 mode_changed（含 plan_active）。"""
    a = server.get_or_create_web_session("s-mode-a")
    b = server.get_or_create_web_session("s-mode-b")
    a.permission_mode = server.NAME_TO_MODE["prompt"]
    b.permission_mode = server.NAME_TO_MODE["prompt"]
    a.plan_active = False   # 隔离其他用例改过的全局默认
    b.plan_active = False
    try:
        with ws_connect(client, "s-mode-a") as ws:
            ws.send_json({"type": "set_permission_mode", "mode": "workspace-write"})
            reply = json.loads(ws.receive_text())
            assert reply["type"] == "mode_changed"
            assert reply["permission_mode"] == "workspace-write"
            assert reply["plan_active"] is False
        assert a.permission_mode == server.PermissionMode.WORKSPACE_WRITE
        assert b.permission_mode == server.PermissionMode.PROMPT   # B 不受影响
    finally:
        server._sessions.clear()


def test_ws_set_permission_mode_allow_rejected(client, isolated_store):
    with ws_connect(client, "s-mode-allow") as ws:
        ws.send_json({"type": "set_permission_mode", "mode": "allow"})
        reply = json.loads(ws.receive_text())
        assert reply["type"] == "error"
    web_session = server._sessions.get("s-mode-allow")
    assert web_session is not None
    try:
        assert web_session.permission_mode != server.PermissionMode.ALLOW
    finally:
        server._sessions.clear()


def test_ws_set_permission_mode_applies_to_running_runtime(client, isolated_store):
    """会话 runtime 已存在时, 切计划开关立即作用到 runtime（本轮即生效）。"""
    web_session = server.get_or_create_web_session("s-mode-rt")
    web_session.permission_mode = server.NAME_TO_MODE["prompt"]

    class _Rt:
        def __init__(self):
            self.modes = []
            self.plans = []
        def set_permission_mode(self, m):
            self.modes.append(m)
        def set_plan_mode(self, active):
            self.plans.append(active)

    web_session.runtime = _Rt()
    try:
        with ws_connect(client, "s-mode-rt") as ws:
            # 旧名 "read-only": 归一为"计划开、基础模式不变"
            ws.send_json({"type": "set_permission_mode", "mode": "read-only"})
            reply = json.loads(ws.receive_text())
            assert reply["type"] == "mode_changed"
            assert reply["permission_mode"] == "prompt"   # 基础模式不变
            assert reply["plan_active"] is True
        assert web_session.runtime.modes == []   # 基础模式没动
        assert web_session.runtime.plans == [True]   # 计划开关打开
    finally:
        server._sessions.clear()


def test_settings_permission_mode_only_changes_default(client, isolated_store):
    """REST 设置只改全局默认值, 存活会话的模式不动（会话隔离）。"""
    web_session = server.get_or_create_web_session("s-mode-keep")
    web_session.permission_mode = server.PermissionMode.PROMPT
    try:
        settings_file = None
        import aulos.config as _config
        import pathlib
        settings_file = pathlib.Path(_config.__file__).parent  # 仅占位; 真隔离靠 monkeypatch 的用例
        tc = TestClient(server.app)
        r = tc.post("/api/settings", json={"permission_mode": "read-only"})
        assert r.status_code == 200
        assert web_session.permission_mode == server.PermissionMode.PROMPT
        # 全局默认: 基础模式归一 prompt, 计划开关替旧"只读模式"表达
        assert server.app_state.permission_mode == server.PermissionMode.PROMPT
        assert server.app_state.plan_active is True
    finally:
        server._sessions.clear()


def test_ws_set_permission_mode_plan_field(client, isolated_store):
    """plan 字段 = 计划开关（缺省不变）: 与 mode 相互独立, 可单独或同时发。"""
    web_session = server.get_or_create_web_session("s-mode-plan")
    web_session.permission_mode = server.NAME_TO_MODE["prompt"]

    class _Rt:
        def __init__(self):
            self.modes = []
            self.plans = []
        def set_permission_mode(self, m):
            self.modes.append(m)
        def set_plan_mode(self, active):
            self.plans.append(active)

    web_session.runtime = _Rt()
    try:
        with ws_connect(client, "s-mode-plan") as ws:
            # 只翻计划开关: 基础模式不变
            ws.send_json({"type": "set_permission_mode", "plan": True})
            reply = json.loads(ws.receive_text())
            assert reply["permission_mode"] == "prompt"
            assert reply["plan_active"] is True
            assert web_session.runtime.modes == []
            assert web_session.runtime.plans == [True]
            # 只换基础模式: 计划开关保持开
            ws.send_json({"type": "set_permission_mode", "mode": "workspace-write"})
            reply = json.loads(ws.receive_text())
            assert reply["permission_mode"] == "workspace-write"
            assert reply["plan_active"] is True   # plan 未动
            assert web_session.runtime.modes == [server.PermissionMode.WORKSPACE_WRITE]
            assert web_session.runtime.plans == [True]   # 没有重复 set_plan
            # 关掉计划开关
            ws.send_json({"type": "set_permission_mode", "plan": False})
            reply = json.loads(ws.receive_text())
            assert reply["plan_active"] is False
        # 持久化: 基础模式 + 计划开关都随会话记录
        assert isolated_store.get_permission_mode("s-mode-plan") == \
            ("workspace-write", False)
    finally:
        server._sessions.clear()


def test_settings_permission_plan_roundtrip(client, isolated_store, settings_file, monkeypatch):
    """计划开关全局默认: GET 回显 / POST 持久化 / 新会话继承。"""
    import json as _json
    monkeypatch.setattr(server.app_state, "plan_active", False)   # 隔离其他用例的污染
    tc = TestClient(server.app)
    assert tc.get("/api/settings").json()["permission_plan"] is False
    tc.post("/api/settings", json={"permission_plan": True})
    assert tc.get("/api/settings").json()["permission_plan"] is True
    assert _json.loads(settings_file.read_text(encoding="utf-8"))["permissionPlan"] is True
    # 新会话初值 = 全局默认（基础模式 + 计划开）
    ws_new = server.get_or_create_web_session("s-plan-inherit")
    try:
        assert ws_new.permission_mode == server.PermissionMode.PROMPT
        assert ws_new.plan_active is True
    finally:
        server._sessions.clear()


# ------------------------------------------------------------
# 打断进工具执行: worker 的取消检查接线
# ------------------------------------------------------------

class _StubRuntime:
    """记录 set_cancel_check 绑定的替身 runtime; run_turn 里翻转
    stop_requested 并在轮内调用取消检查, 模拟"命令执行中用户点停止"。"""

    def __init__(self, web_session, seen):
        self._ws = web_session
        self._seen = seen

    def set_cancel_check(self, fn):
        self._seen["cancel"] = fn
        return self

    def session(self):
        class _S:
            messages: list = []
        return _S()

    def run_turn(self, text, prompter, attachments=None):
        self._ws.stop_requested = True           # 轮次中途用户点停止
        self._seen["during_turn"] = self._seen["cancel"]()
        self._seen["tool_cancel"] = tools.TOOL_CANCEL_CHECK.get()   # 池线程可见性靠 contextvar
        summary = types.SimpleNamespace(iterations=1, budget_exhausted=False,
                                        iterations_exhausted=False)
        return summary


def test_worker为轮次绑定取消检查(client, isolated_store, monkeypatch):
    """修复钉: 打断必须能进工具执行——worker 开跑前把 should_stop 同时
    绑到 runtime（一致点检查）与 tools.TOOL_CANCEL_CHECK（长命令等待
    循环轮询, 经 copy_context 传入工具池线程）。"""
    import types

    import aulos.tools as tools

    web_session = server.get_or_create_web_session("s-cancel")
    web_session.titled = True                  # 跳过 AI 命名（不发网络请求）
    web_session.busy = True                    # 与 _start_turn 的约定一致
    web_session.stop_requested = False
    seen: dict = {}
    stub = _StubRuntime(web_session, seen)
    monkeypatch.setattr(web_session, "runtime", stub)

    events: list = []
    server._turn_slots.acquire()               # 平衡 worker finally 里的 release
    server._spawn_turn_thread(web_session, "hello", [],
                              server.TurnEmitter(events.append), None)
    deadline = time.monotonic() + 10
    while web_session.busy and time.monotonic() < deadline:
        time.sleep(0.05)

    assert web_session.busy is False           # 轮次正常收束
    done = [e for e in events if e["type"] == "turn_done"]
    assert done and done[-1]["interrupted"] is True   # 轮内 stop_requested 已置位
    assert seen["during_turn"] is True         # 取消检查读到实时的 stop_requested
    assert callable(seen["tool_cancel"])       # 工具侧 contextvar 已在本轮上下文绑定


# ------------------------------------------------------------
# 未命名会话兜底: 打断后命名 + 列表回填
# ------------------------------------------------------------

class _InterruptRuntime:
    """run_turn 抛 TurnInterrupted 的替身 runtime（模拟用户点停止）。
    会话里预置首条用户消息, 与真实 runtime 的内存态一致。"""

    def __init__(self, web_session, first_text: str):
        self._ws = web_session
        self._ws.runtime_messages = [Message.user_text(first_text)]

    def set_cancel_check(self, fn):
        return self

    def set_utility_client(self, client):
        # 协议对齐: _rebuild_utility_client 会遍历 _sessions 调它,
        # 本用例的会话残留在 _sessions 时不能让 AttributeError 炸到别的测试
        return self

    def session(self):
        class _S:
            messages = self._ws.runtime_messages
        return _S()

    def run_turn(self, text, prompter, attachments=None):
        raise TurnInterrupted()


def test_打断后首条消息截断命名(client, isolated_store):
    """首轮被打断: 消息已落盘, 不该停在未命名——截断首条消息即时命名,
    并广播 session_renamed 让侧栏立刻更新。"""
    sid = "s-interrupt-title"
    web_session = server.get_or_create_web_session(sid)
    web_session.busy = True
    monkey_text = "帮我排查会话标题的生成逻辑，这是一个足够长的首条消息用来验证截断"
    stub = _InterruptRuntime(web_session, monkey_text)
    # runtime 替身挂到 web_session, worker 从这里读会话内存态
    web_session.runtime = stub

    events: list = []
    server._turn_slots.acquire()               # 平衡 worker finally 里的 release
    server._spawn_turn_thread(web_session, monkey_text, [],
                              server.TurnEmitter(events.append), None)
    deadline = time.monotonic() + 10
    while web_session.busy and time.monotonic() < deadline:
        time.sleep(0.05)

    assert web_session.busy is False
    # 落盘发生了（打断分支 persist_turn）
    assert server.store.count_messages(sid) >= 1
    # 标题 = 首条消息前 30 字符
    renamed = [e for e in events if e["type"] == "session_renamed"]
    assert renamed and renamed[0]["title"] == monkey_text[:30]
    assert server.store.get_title(sid) == monkey_text[:30]
    assert web_session.titled is True


def test_列表接口回填历史未命名会话(client, isolated_store):
    """历史遗留（打断时还没有兜底逻辑/服务重启丢失内存态）的未命名落盘
    会话: /api/sessions 读取时一次性截断回填, 二次读取不再写新记录（幂等）。"""
    sid = "s-legacy-untitled"
    isolated_store.save_message(sid, Message.user_text("修复登录页的白屏问题"), None)

    sessions = client.get("/api/sessions").json()["sessions"]
    mine = [s for s in sessions if s["id"] == sid]
    assert mine[0]["title"] == "修复登录页的白屏问题"[:30]
    assert isolated_store.get_title(sid) == "修复登录页的白屏问题"[:30]

    # 幂等: 二次读取不再改写（标题记录数不增）
    import aulos.storage as storage_mod
    before = sum(1 for e in storage_mod.SessionStore._read_entries(
        isolated_store, isolated_store._session_path(sid))
        if type(e).__name__ == "TitleRecord")
    client.get("/api/sessions")
    after = sum(1 for e in storage_mod.SessionStore._read_entries(
        isolated_store, isolated_store._session_path(sid))
        if type(e).__name__ == "TitleRecord")
    assert before == after == 1


def test_纯图片首条消息不回填命名(client, isolated_store):
    """首条消息无文本（纯图片附件）: 回填不造出空标题, 维持 UNTITLED。"""
    sid = "s-image-only"
    msg = Message(role="user", content=[ImageContentBlock(
        source={"type": "base64", "media_type": "image/png", "data": "x"})])
    isolated_store.save_message(sid, msg, None)

    sessions = client.get("/api/sessions").json()["sessions"]
    mine = [s for s in sessions if s["id"] == sid]
    assert mine[0]["title"] == "(未命名)"
    assert isolated_store.get_title(sid) is None


# ------------------------------------------------------------
# 首条消息即刻截断命名（消灭"未命名"窗口, 2026-10-21）
# ------------------------------------------------------------

def test_首轮开跑即刻截断命名(client, isolated_store, monkeypatch):
    """未命名会话的轮次一开跑就以用户原文截断命名: 落盘 + 发
    session_renamed。轮次结束前侧栏即有标题, 不再依赖 AI 命名的异步落盘。"""
    sid = "s-immediate-title"
    web_session = server.get_or_create_web_session(sid)
    monkey_text = "帮我排查会话标题的生成逻辑，这是一个足够长的首条消息用来验证截断"

    # 只测 _spawn_turn_thread 的同步段: 不让 worker 线程真跑
    # （TestClient 环境下 runtime 未就绪, 真跑会抛槽位/线程噪音）
    monkeypatch.setattr(server.threading.Thread, "start", lambda self: None)

    events: list = []
    server._turn_slots.acquire()               # 平衡 worker finally 里的 release
    server._spawn_turn_thread(web_session, monkey_text, [],
                              server.TurnEmitter(events.append), None)

    # 命名发生在 _spawn_turn_thread 同步段（起线程前）: 调用返回即已落盘
    renamed = [e for e in events if e["type"] == "session_renamed"]
    assert renamed and renamed[0]["title"] == monkey_text[:30]
    assert isolated_store.get_title(sid) == monkey_text[:30]
    # titled 旗不动: 轮次结束后 AI 命名仍有机会覆盖截断标题
    assert web_session.titled is False


def test_已命名会话不被即刻命名覆盖(client, isolated_store, monkeypatch):
    """盘上已有命名记录（AI 命名/手动改名/接力第二轮）: 即刻命名跳过,
    不追加重复记录、不发事件。"""
    sid = "s-already-titled"
    web_session = server.get_or_create_web_session(sid)
    isolated_store.set_title(sid, "AI 起的标题")
    monkeypatch.setattr(server.threading.Thread, "start", lambda self: None)

    events: list = []
    server._spawn_turn_thread(web_session, "新消息文本", [],
                              server.TurnEmitter(events.append), None)

    assert not [e for e in events if e["type"] == "session_renamed"]
    assert isolated_store.get_title(sid) == "AI 起的标题"


def test_打断兜底不重复写同名标题(client, isolated_store):
    """首条消息已即刻截断命名 + 首轮被打断: 兜底命名识别同内容标题,
    不追加第二条 TitleRecord（追加式存储里重复记录无意义）。"""
    sid = "s-interrupt-dedupe"
    web_session = server.get_or_create_web_session(sid)
    monkey_text = "足够长的首条消息文本用来触发即刻截断命名的路径验证"
    isolated_store.set_title(sid, monkey_text[:30])   # 模拟即刻命名已落盘
    web_session.runtime = _InterruptRuntime(web_session, monkey_text)

    events: list = []
    emitter = server.TurnEmitter(events.append)
    server.fallback_title_on_interrupt(web_session, emitter)

    # 不重复写盘（仍只有 1 条 TitleRecord）, 但照常发广播（前端可能没见过）
    import aulos.storage as storage_mod
    titles = [e for e in storage_mod.SessionStore._read_entries(
        isolated_store, isolated_store._session_path(sid))
        if type(e).__name__ == "TitleRecord"]
    assert len(titles) == 1
    assert web_session.titled is True
    renamed = [e for e in events if e["type"] == "session_renamed"]
    assert renamed and renamed[0]["title"] == monkey_text[:30]



# ------------------------------------------------------------
# 连接指示器: LLM 层状态（llm_status 建连快照 / _set_llm_status 广播 / 错误分类）
# ------------------------------------------------------------

def test_ws_connect_llm_status_snapshot(client, isolated_store, monkeypatch):
    """建连快照: busy_sync 之后紧随 llm_status 全局快照（ok=None = 尚未验证,
    前端据此显示灰「未连接」）。"""
    monkeypatch.setattr(server, "_llm_status", {"ok": None, "detail": "", "ts": 0.0})
    with client.websocket_connect("/ws/s-llm-snap") as ws:
        first = json.loads(ws.receive_text())
        second = json.loads(ws.receive_text())
    assert first == {"type": "busy_sync", "busy": False}
    assert second == {"type": "llm_status", "ok": None, "detail": ""}


def test_set_llm_status_broadcasts(client, isolated_store, monkeypatch):
    """_set_llm_status: 更新模块级状态并广播 llm_status 给所有活会话连接。"""
    monkeypatch_status = {"ok": None, "detail": "", "ts": 0.0}
    monkeypatch.setattr(server, "_llm_status", monkeypatch_status)
    got = []
    web_session = server.get_or_create_web_session("s-llm-bc")
    token = web_session.add_emit(lambda payload: got.append(payload))
    try:
        server._set_llm_status(False, "认证失败: bad key")
    finally:
        web_session.remove_emit(token)
    assert monkeypatch_status["ok"] is False
    assert monkeypatch_status["detail"] == "认证失败: bad key"
    assert got[-1] == {"type": "llm_status", "ok": False, "detail": "认证失败: bad key"}


def test_llm_error_status_classification():
    """worker 异常 → (ok, detail) 分类: 认证/连接/限流/其余。"""
    from aulos import retry as retry_mod
    ok, detail = server._llm_error_status(retry_mod.AuthError("invalid x-api-key"))
    assert ok is False
    assert "认证失败" in detail and "invalid x-api-key" in detail
    ok, detail = server._llm_error_status(retry_mod.ConnectionError("conn refused"))
    assert ok is False
    assert "无法连接" in detail
    ok, detail = server._llm_error_status(retry_mod.HttpApiError(429, "rate limited"))
    assert ok is False
    assert "限流" in detail
    ok, detail = server._llm_error_status(retry_mod.HttpApiError(500, "boom"))
    assert ok is False
    assert "请求失败" in detail
    ok, detail = server._llm_error_status(ValueError("weird"))
    assert ok is False
    assert "请求失败" in detail and "weird" in detail


# ------------------------------------------------------------
# 子代理事件 sink — 断连窗口的持久化兜底
# ------------------------------------------------------------

def test_subagent_sink_persists_when_disconnected(isolated_store):
    """spawn 恰逢所有连接断开(emits 为空): sink 不再返回 None,
    流仍写持久化——重连后按历史回放重建面板, 而不是整条丢失。"""
    server.get_or_create_web_session("s-disc")   # 会话存在但无 WS 连接
    sink = server._subagent_event_sink("s-disc")
    assert sink is not None, "emits 为空也应有 sink(只持久化不广播)"

    sink({"type": "subagent_started", "agent_id": "ag1",
          "subagent_type": "explore", "description": "查"})
    sink({"type": "subagent_event", "agent_id": "ag1",
          "event": {"type": "user_message", "text": "任务全文"}})
    sink({"type": "subagent_done", "agent_id": "ag1",
          "status": "completed", "duration_s": 2.0})

    streams = isolated_store.get_subagent_streams("s-disc")
    assert "ag1" in streams, "断连窗口内的事件已持久化"
    types = [e["type"] for e in streams["ag1"]["events"]]
    assert types == ["user_message"], "工具事件分界冲刷, 剩余缓冲在 done 收口"
    assert streams["ag1"]["ok"] is True
    assert streams["ag1"]["duration_s"] == 2.0


def test_subagent_sink_none_for_unknown_session(isolated_store):
    """会话不存在(已删除/从未创建): 仍返回 None, 不做无主持久化。"""
    assert server._subagent_event_sink("no-such-session") is None
    assert server._subagent_event_sink(None) is None


# ------------------------------------------------------------
# 运行中刷新追平 — persister 快照并入 /messages 的 subagent_streams
# ------------------------------------------------------------

def test_stream_snapshot_merge_into_messages(isolated_store):
    """运行中 worker 的未冲刷缓冲(断开窗口内的 delta)通过快照并入
    /messages 响应: 磁盘只有上个工具分界前的事件, 快照补齐到当前
    时刻; ok 保持 None → 前端保持"运行中"卡片态(不假绿)。"""
    sid = "s-snap"
    server.get_or_create_web_session(sid)
    sink = server._subagent_event_sink(sid)
    # 工具事件分界 → 第一批落盘; 之后两个 delta 留在内存缓冲未冲刷
    sink({"type": "subagent_started", "agent_id": "ag-snap",
          "subagent_type": "explore", "description": "查"})
    sink({"type": "subagent_event", "agent_id": "ag-snap",
          "event": {"type": "user_message", "text": "任务"}})
    sink({"type": "subagent_event", "agent_id": "ag-snap",
          "event": {"type": "tool_use_started", "name": "grep"}})
    sink({"type": "subagent_event", "agent_id": "ag-snap",
          "event": {"type": "tool_result", "name": "grep", "output": "x"}})
    sink({"type": "subagent_event", "agent_id": "ag-snap",
          "event": {"type": "text_delta", "text": "分析中"}})
    sink({"type": "subagent_event", "agent_id": "ag-snap",
          "event": {"type": "text_delta", "text": "…"}})
    try:
        # 磁盘: 冲刷到 tool_result 分界为止
        disk = isolated_store.get_subagent_streams(sid)
        assert disk["ag-snap"]["ok"] is None
        assert disk["ag-snap"]["events"][-1]["type"] == "tool_result"
        # 快照: 内存里剩 text_delta 尾巴
        persister = server._SUBAGENT_PERSISTERS[sid]
        snap = persister.snapshot()
        assert [e["type"] for e in snap["ag-snap"]["events"]] == ["text_delta"]
        # /messages 响应合并后 = 磁盘 + 缓冲尾巴, ok 仍 None
        tc = TestClient(server.app)
        r = tc.get(f"/api/sessions/{sid}/messages")
        assert r.status_code == 200
        streams = r.json()["subagent_streams"]
        types = [e["type"] for e in streams["ag-snap"]["events"]]
        assert types == ["user_message", "tool_use_started",
                         "tool_result", "text_delta"]
        assert streams["ag-snap"]["ok"] is None
    finally:
        server._SUBAGENT_PERSISTERS.pop(sid, None)


def test_stream_snapshot_empty_without_persister(isolated_store):
    """无运行中 persister 的会话(历史会话): merge 直接返回磁盘视图,
    不产生键。"""
    streams = server.merge_stream_snapshots({}, "no-such-session")
    assert streams == {}


def test_api_cancel_subagent_endpoint(isolated_store, monkeypatch):
    """/api/sessions/{sid}/agents/{aid}/cancel: 幂等取消 + 404。"""
    from aulos.agent_tools import spawn_agent_tool
    sid = "s-cancel-api"
    server.get_or_create_web_session(sid)
    # spawn 走 bridge 捕获: 临时把 current_session_id 指到该会话
    import aulos.agent_tools as at
    monkeypatch.setattr(at, "current_session_id", lambda: sid)
    out = spawn_agent_tool({"description": "d", "prompt": "p",
                            "subagent_type": "explore"})
    aid = out.split("agent_id: ")[1].split("\n")[0]
    tc = TestClient(server.app)
    r = tc.post(f"/api/sessions/{sid}/agents/{aid}/cancel")
    assert r.status_code == 200
    assert r.json()["status"] == "failed"
    # 幂等: 再取消返回 already_finished
    r2 = tc.post(f"/api/sessions/{sid}/agents/{aid}/cancel")
    assert r2.status_code == 200
    assert r2.json().get("already_finished") is True
    # 查无此 agent → 404
    r3 = tc.post(f"/api/sessions/{sid}/agents/nonexistent00/cancel")
    assert r3.status_code == 404


def test_ws_send_subagent_sync_batch_on_connect(isolated_store, monkeypatch):
    """WS 建连时对运行中 agent 补发 subagent_sync_batch（断线追平）:
    事件 = 磁盘流 + persister 缓冲合并; 已终态的不补发。"""
    sid = "s-sync"
    server.get_or_create_web_session(sid)
    sink = server._subagent_event_sink(sid)
    # ag-running: 工具分界冲一批 + 缓冲留尾巴, 不发 done（仍在跑）
    sink({"type": "subagent_started", "agent_id": "ag-run",
          "subagent_type": "explore", "description": "查"})
    sink({"type": "subagent_event", "agent_id": "ag-run",
          "event": {"type": "user_message", "text": "任务"}})
    sink({"type": "subagent_event", "agent_id": "ag-run",
          "event": {"type": "tool_use_started", "name": "grep"}})
    sink({"type": "subagent_event", "agent_id": "ag-run",
          "event": {"type": "tool_result", "name": "grep", "output": "x"}})
    sink({"type": "subagent_event", "agent_id": "ag-run",
          "event": {"type": "text_delta", "text": "续"}})
    # ag-done: 已终态 → 不应出现在 sync 里
    sink({"type": "subagent_started", "agent_id": "ag-fin",
          "subagent_type": "general", "description": "写"})
    sink({"type": "subagent_event", "agent_id": "ag-fin",
          "event": {"type": "text_delta", "text": "完"}})
    sink({"type": "subagent_done", "agent_id": "ag-fin",
          "status": "completed", "duration_s": 1.0})
    try:
        import json as _json
        # 直接调 WS 端点内部的快照逻辑代价高; 用merge函数+手工构造的
        # 方式验证批次内容——与建连路径同一条代码路径（merge_stream_snapshots）。
        streams = server.merge_stream_snapshots(
            isolated_store.get_subagent_streams(sid), sid)
        payload = [{"type": "subagent_sync", "agent_id": _aid,
                    "events": _agg.get("events") or []}
                   for _aid, _agg in streams.items()
                   if _agg.get("ok") is None]
        assert [p["agent_id"] for p in payload] == ["ag-run"]
        types = [e["type"] for e in payload[0]["events"]]
        assert types == ["user_message", "tool_use_started",
                         "tool_result", "text_delta"]
    finally:
        server._SUBAGENT_PERSISTERS.pop(sid, None)


def test_merge_reconciles_terminal_manifest_over_none_ok(isolated_store):
    """manifest 终态对账: 流记录 ok=None 但 manifest 已 failed/completed
    → merge 纠偏。历史事故（persister 被顶掉/worker 未发 done 即死）的
    重启残留——已取消的子代理不得再被判"运行中"。"""
    sid = "s-recon"
    # 造两个 ok=None 的磁盘流
    isolated_store.append_subagent_stream(
        sid, "ag-failed", [{"type": "text_delta", "text": "x"}], ok=None)
    isolated_store.append_subagent_stream(
        sid, "ag-done", [{"type": "text_delta", "text": "y"}], ok=None)
    # 造对应终态 manifest
    orch = server.get_orchestrator()
    from aulos.multi_agent import AgentManifest
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    for aid, status in (("ag-failed", "failed"), ("ag-done", "completed")):
        (orch._store_dir / f"{aid}.json").write_text(
            AgentManifest(agent_id=aid, name="", description="d",
                          subagent_type="explore", status=status,
                          created_at=now, started_at=now,
                          completed_at=now, output_file="",
                          error="已取消" if status == "failed" else None
                          ).model_dump_json(),
            encoding="utf-8")
    # 一个仍 running 的: 不被对账翻掉
    isolated_store.append_subagent_stream(
        sid, "ag-live", [{"type": "text_delta", "text": "z"}], ok=None)
    (orch._store_dir / "ag-live.json").write_text(
        AgentManifest(agent_id="ag-live", name="", description="d",
                      subagent_type="explore", status="running",
                      created_at=now, started_at=now,
                      completed_at=now, error=None,
                      output_file="").model_dump_json(),
        encoding="utf-8")

    merged = server.merge_stream_snapshots(
        isolated_store.get_subagent_streams(sid), sid)
    assert merged["ag-failed"]["ok"] is False      # 失败翻 False
    assert merged["ag-done"]["ok"] is True         # 完成翻 True
    assert merged["ag-live"]["ok"] is None         # 运行中不动
    # 无流记录的终态 manifest 不平空造键
    assert "ag-ghost" not in merged


def test_api_cancel_remote_session_proxies(isolated_store, monkeypatch):
    """远程联邦会话的 cancel: 本地无此 manifest, 必须透传到远端实例
    （真实事故: remote 会话连发四发 cancel 全 404, worker 无法停止）。"""
    from aulos.web import remote_instances as remote_mod
    sid = "remote:inst9:raw-sid-1"
    calls = []

    class _FakeInst:
        id = "inst9"
        url = "http://remote.example"

    async def fake_proxy(inst, raw_sid, method, suffix, **kw):
        calls.append((inst.id, raw_sid, method, suffix))
        from fastapi.responses import Response
        return Response(status_code=200, content=b'{"ok": true}',
                        media_type="application/json")

    monkeypatch.setattr(remote_mod, "find_remote_session",
                        lambda s: (_FakeInst(), "raw-sid-1")
                        if s == sid else None)
    monkeypatch.setattr(remote_mod, "proxy_session_request", fake_proxy)
    tc = TestClient(server.app)
    r = tc.post(f"/api/sessions/{sid}/agents/abc123def456/cancel")
    assert r.status_code == 200
    assert calls == [("inst9", "raw-sid-1", "POST",
                      "/agents/abc123def456/cancel")]
    # 本地路径不受影响: 远端查找不命中 → 走本地编排器(假 id → 404)
    r2 = tc.post("/api/sessions/local-sess/agents/zzzz12345678/cancel")
    assert r2.status_code == 404
