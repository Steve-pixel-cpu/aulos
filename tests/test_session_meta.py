"""SessionStore.get_session_meta 单遍读盘 + mtime 缓存测试。

背景: GET /api/sessions 旧实现每会话连调 5 个 getter, 每个都整文件读盘
解析——会话库一大, 每次列表就是几十 MB 的读盘大户。get_session_meta
一次读盘取齐全部字段, 按 (mtime_ns, size) 缓存（与 _search_text_cache
同一失效哲学）。

验证三件事: 字段与旧 getter 逐一对齐（含旧数据归一/兜底文本）、
追加与外部修改后缓存正确失效、命中缓存时零读盘。
"""

import json
import os
import threading

import pytest
from fastapi.testclient import TestClient

from aulos.models import Message, TextContentBlock
from aulos.storage import (PermissionModeRecord, SessionStore, StorageEntry,
                     TitleRecord)


def add_msg(store: SessionStore, sid: str, role: str, text: str,
            parent: str = None) -> str:
    msg = Message(role=role,
                  content=[TextContentBlock(text=text)] if text else [])
    return store.save_message(sid, msg, parent)


def empty_meta() -> dict:
    return {"title": None, "count": 0, "workdir": None, "mode": None,
            "plan": False, "provider_id": None, "model_id": None,
            "first_user_text": None, "archived": False, "pinned": False}


# ------------------------------------------------------------
# 字段语义: 与对应 getter 逐一对齐
# ------------------------------------------------------------

def test_meta_matches_getters(tmp_path):
    store = SessionStore(tmp_path)
    p1 = add_msg(store, "s1", "user", "帮我看看这个项目的整体结构")
    add_msg(store, "s1", "assistant", "好的", parent=p1)
    store.set_title("s1", "项目结构")
    store.set_workdir("s1", "D:/proj")
    store.set_permission_mode("s1", "prompt", plan=True)
    store.set_model("s1", "prov-a", "model-1")

    meta = store.get_session_meta("s1")
    assert meta["title"] == store.get_title("s1") == "项目结构"
    assert meta["count"] == store.count_messages("s1") == 2
    assert meta["workdir"] == store.get_workdir("s1") == "D:/proj"
    assert (meta["mode"], meta["plan"]) == store.get_permission_mode("s1")
    assert (meta["provider_id"], meta["model_id"]) == store.get_model("s1")
    assert meta["first_user_text"] == "帮我看看这个项目的整体结构"


def test_meta_defaults_missing_and_metadata_only(tmp_path):
    store = SessionStore(tmp_path)
    # 未落盘的会话（pending）: 全默认值
    assert store.get_session_meta("nope") == empty_meta()
    # 只有元数据记录、没有消息: count 0, 其余按记录
    store.set_title("s2", "只有标题")
    store.set_workdir("s2", "D:/x")
    meta = store.get_session_meta("s2")
    assert meta["title"] == "只有标题"
    assert meta["count"] == 0
    assert meta["workdir"] == "D:/x"
    assert meta["first_user_text"] is None


def test_meta_legacy_mode_normalization(tmp_path):
    """plan/read-only 旧记录归一必须与 get_permission_mode 同规则。"""
    store = SessionStore(tmp_path)
    store._append_entry(store._session_path("s"), PermissionModeRecord(
        mode="read-only", plan=False,
        timestamp="2026-01-01T00:00:00+00:00"))
    meta = store.get_session_meta("s")
    assert (meta["mode"], meta["plan"]) == ("prompt", True)
    assert store.get_permission_mode("s") == ("prompt", True)


def test_meta_first_user_text_guards(tmp_path):
    store = SessionStore(tmp_path)
    # 首条不是用户消息 → 不做兜底命名素材
    p = add_msg(store, "s", "assistant", "我先说话")
    add_msg(store, "s", "user", "文本", parent=p)
    assert store.get_session_meta("s")["first_user_text"] is None
    # 首条用户消息无文本（纯图/空）→ 同样不用
    add_msg(store, "s2", "user", "")
    assert store.get_session_meta("s2")["first_user_text"] is None


# ------------------------------------------------------------
# 缓存: 失效正确、命中零读盘
# ------------------------------------------------------------

def test_meta_cache_invalidates_on_append(tmp_path):
    store = SessionStore(tmp_path)
    p1 = add_msg(store, "s", "user", "第一条")
    assert store.get_session_meta("s")["count"] == 1
    add_msg(store, "s", "assistant", "第二条", parent=p1)
    assert store.get_session_meta("s")["count"] == 2
    store.set_title("s", "新名字")
    assert store.get_session_meta("s")["title"] == "新名字"


def test_meta_cache_hits_no_reread(tmp_path, monkeypatch):
    store = SessionStore(tmp_path)
    add_msg(store, "s", "user", "hi")
    store.get_session_meta("s")   # 预热
    calls = {"n": 0}
    real = store._read_entries
    def counting(path):
        calls["n"] += 1
        return real(path)
    monkeypatch.setattr(store, "_read_entries", counting)
    assert store.get_session_meta("s")["count"] == 1
    assert store.get_session_meta("s")["title"] is None
    assert calls["n"] == 0, "缓存命中时不得再读盘"


def test_meta_external_write_visible(tmp_path):
    """跨进程语义: 另一进程的追加（改 mtime/size）必须被本进程看到。"""
    store_a = SessionStore(tmp_path)
    store_b = SessionStore(tmp_path)
    add_msg(store_a, "s", "user", "hi")
    assert store_b.get_session_meta("s")["count"] == 1
    store_b.set_title("s", "B 进程命名")
    assert store_a.get_session_meta("s")["title"] == "B 进程命名"


def test_delete_session_clears_meta(tmp_path):
    store = SessionStore(tmp_path)
    add_msg(store, "s", "user", "hi")
    store.get_session_meta("s")
    store.delete_session("s")
    assert store.get_session_meta("s") == empty_meta()


def test_meta_returns_copy(tmp_path):
    """调用方改返回值不得污染缓存。"""
    store = SessionStore(tmp_path)
    add_msg(store, "s", "user", "hi")
    meta = store.get_session_meta("s")
    meta["count"] = 999
    assert store.get_session_meta("s")["count"] == 1


# ------------------------------------------------------------
# 端点装配: GET /api/sessions 用 meta 取齐字段, 兜底命名照旧落盘
# ------------------------------------------------------------

@pytest.fixture()
def meta_client(tmp_path, monkeypatch):
    import aulos.server as server
    store = SessionStore(tmp_path)
    monkeypatch.setattr(server, "store", store)
    monkeypatch.setattr(server, "_pending_sessions", set())
    return TestClient(server.app), store


def test_list_endpoint_wiring(meta_client):
    client, store = meta_client
    add_msg(store, "s1", "user", "第一个会话的消息")
    store.set_workdir("s1", "D:/proj")
    r = client.get("/api/sessions")
    assert r.status_code == 200
    item = next(i for i in r.json()["sessions"] if i["id"] == "s1")
    assert item["title"] == "第一个会话的消息", "未命名会话按首条消息截断兜底"
    assert item["message_count"] == 1
    assert item["workdir"] == "D:/proj"
    # 兜底命名已照旧落盘（一次性回填语义不变）
    assert store.get_title("s1") == "第一个会话的消息"


def test_list_endpoint_pending_session(meta_client):
    client, store = meta_client
    import aulos.server as server
    server._pending_sessions.add("pending-1")
    r = client.get("/api/sessions")
    item = next(i for i in r.json()["sessions"] if i["id"] == "pending-1")
    assert item["title"] == "(未命名)"
    assert item["message_count"] == 0


def test_meta_cache_persists_across_store_instances(tmp_path, monkeypatch):
    """20261215: 会话元数据缓存落盘, 新进程 stat 命中即可复用, 不重解析 JSONL。"""
    store = SessionStore(tmp_path)
    p1 = add_msg(store, "s", "user", "第一条")
    p2 = add_msg(store, "s", "assistant", "第二条", parent=p1)
    store.set_title("s", "持久标题")
    first = store.get_session_meta("s")
    assert first["count"] == 2
    store.flush_meta_cache()
    assert (tmp_path / ".session-meta-cache.json").exists()

    store2 = SessionStore(tmp_path)
    calls = {"n": 0}
    real = store2._scan_session_meta
    def counting(path):
        calls["n"] += 1
        return real(path)
    monkeypatch.setattr(store2, "_scan_session_meta", counting)
    cached = store2.get_session_meta("s")
    assert calls["n"] == 0, "持久缓存命中时不得重读 JSONL"
    assert cached["title"] == "持久标题"
    assert cached["count"] == 2

    # 追加后 (mtime_ns, size) 变化 → 必须重算, 不能吃旧缓存
    add_msg(store2, "s", "user", "第三条", parent=p2)
    assert store2.get_session_meta("s")["count"] == 3
    assert calls["n"] >= 1


def test_meta_cache_corrupt_file_is_ignored(tmp_path):
    store = SessionStore(tmp_path)
    add_msg(store, "s", "user", "hi")
    (tmp_path / ".session-meta-cache.json").write_text("{not json", encoding="utf-8")
    assert SessionStore(tmp_path).get_session_meta("s")["count"] == 1

# ------------------------------------------------------------
# 20261220: 轻量扫描 / v2 缓存指纹 / 渐进式列表回归
# ------------------------------------------------------------

def test_meta_scan_skips_pydantic_message_validation(tmp_path, monkeypatch):
    """轻量元数据扫描不再对消息条目做 StorageEntry/Message 全量校验。"""
    from aulos import storage as storage_mod
    store = SessionStore(tmp_path)
    p = add_msg(store, "s", "user", "你好")
    add_msg(store, "s", "assistant", "收到", parent=p)
    store.set_title("s", "标题")

    def boom(*_a, **_kw):
        raise AssertionError("轻量扫描不应调用 Pydantic 消息校验")

    monkeypatch.setattr(storage_mod.StorageEntry, "model_validate", boom)
    monkeypatch.setattr(storage_mod.Message, "model_validate", boom)
    meta = store.get_session_meta("s")
    assert meta["count"] == 2
    assert meta["title"] == "标题"
    assert meta["first_user_text"] == "你好"


def test_meta_cache_fingerprint_hit_after_copy_mtime_change(tmp_path, monkeypatch):
    """跨机器复制/还原导致 mtime 变化但 size/首尾内容相同: 指纹兜底命中并写回新 mtime。"""
    store = SessionStore(tmp_path)
    add_msg(store, "s", "user", "搬运前")
    store.set_title("s", "搬运标题")
    assert store.get_session_meta("s")["title"] == "搬运标题"
    store.flush_meta_cache()
    path = store._session_path("s")
    old_ns = path.stat().st_mtime_ns
    os.utime(path, ns=(old_ns + 1_000_000_000, old_ns + 2_000_000_000))
    new_ns = path.stat().st_mtime_ns
    assert new_ns != old_ns

    store2 = SessionStore(tmp_path)
    calls = {"n": 0}
    real = store2._scan_session_meta

    def counting(p):
        calls["n"] += 1
        return real(p)

    monkeypatch.setattr(store2, "_scan_session_meta", counting)
    meta = store2.get_session_meta("s")
    assert meta["title"] == "搬运标题"
    assert meta["count"] == 1
    assert calls["n"] == 0, "内容未变时指纹兜底应命中缓存"
    assert store2._meta_cache["s"][0] == (new_ns, path.stat().st_size)


def test_v1_meta_cache_entries_are_rescanned_for_internal_fields(tmp_path):
    """旧 v1 缓存缺内部字段（_has_model_record 等）: 不能直接复用导致回填误判。"""
    store = SessionStore(tmp_path)
    add_msg(store, "s", "user", "你好")
    store.set_model("s", "p1", "m1")
    path = store._session_path("s")
    st = path.stat()
    (tmp_path / ".session-meta-cache.json").write_text(json.dumps({
        "version": 1,
        "entries": {"s": {
            "key": [st.st_mtime_ns, st.st_size],
            "meta": {"title": None, "count": 0, "workdir": None, "mode": None,
                     "plan": False, "provider_id": None, "model_id": None,
                     "first_user_text": None, "archived": False,
                     "pinned": False, "last_activity": 0.0},
        }},
    }), encoding="utf-8")

    fresh = SessionStore(tmp_path)
    meta = fresh.get_session_meta("s")
    assert meta["count"] == 1
    assert fresh.session_has_model_record("s") is True
    assert fresh._meta_cache["s"][2]["_has_model_record"] is True


def test_meta_record_append_does_not_patch_stale_cache(tmp_path):
    """缓存过期后追加元数据记录: 不得拿旧快照打上新 key（会丢消息数）。"""
    store = SessionStore(tmp_path)
    p1 = add_msg(store, "s", "user", "第一条")
    assert store.get_session_meta("s")["count"] == 1
    other = SessionStore(tmp_path)
    add_msg(other, "s", "assistant", "第二条", parent=p1)
    store.set_title("s", "改名")
    meta = store.get_session_meta("s")
    assert meta["count"] == 2
    assert meta["title"] == "改名"


def test_session_has_model_record_distinguishes_clear_from_absent(tmp_path):
    store = SessionStore(tmp_path)
    store.set_title("absent", "只有标题")
    store.set_model("cleared", None, None)
    assert store.session_has_model_record("absent") is False
    assert store.session_has_model_record("cleared") is True
    assert store.get_model("cleared") == (None, None)
    store.set_model("cleared", "p1", "m1")
    assert store.get_session_meta("cleared")["model_id"] == "m1"
    store.set_model("cleared", None, None)
    assert store.get_session_meta("cleared")["model_id"] is None
    assert store.session_has_model_record("cleared") is True


def test_meta_scan_progressive_api(tmp_path):
    """后台渐进扫描: peek 未就绪返回 None, 扫描完成后可取并置初始完成事件。"""
    store = SessionStore(tmp_path)
    add_msg(store, "s1", "user", "one")
    add_msg(store, "s2", "user", "two")
    assert store.peek_session_meta("s1") is None
    ordered = store.list_sessions_by_mtime()
    assert set(ordered) == {"s1", "s2"}
    store.start_meta_scan(ordered)
    assert store.wait_meta_scan_idle(timeout=5.0)
    assert store.initial_meta_scan_done.is_set()
    assert store.peek_session_meta("s1")["count"] == 1
    assert store.peek_session_meta("s2")["count"] == 1


def test_list_endpoint_partial_progressive_and_default_complete(meta_client, monkeypatch):
    """partial=1 返回已就绪子集 + sessions_loading; 默认模式仍返回完整列表。"""
    import aulos.server as server
    client, store = meta_client
    monkeypatch.setattr(server.remote, "remote_sessions",
                        lambda wait_first=False, timeout=2.0: [])
    monkeypatch.setattr(server.remote, "remote_sessions_loading", lambda: False)
    add_msg(store, "old", "user", "旧会话")
    add_msg(store, "new", "user", "新会话")
    old_path = store._session_path("old")
    new_path = store._session_path("new")
    ns = old_path.stat().st_mtime_ns
    os.utime(old_path, ns=(ns, ns))
    os.utime(new_path, ns=(ns + 5_000_000_000, ns + 5_000_000_000))
    assert store.get_session_meta("new")["count"] == 1
    gate = threading.Event()
    real_scan = store._scan_session_meta

    def slow_scan(path):
        if path.stem == "old":
            gate.wait(5)
        return real_scan(path)

    monkeypatch.setattr(store, "_scan_session_meta", slow_scan)
    try:
        r = client.get("/api/sessions?partial=1")
        assert r.status_code == 200
        data = r.json()
        assert [s["id"] for s in data["sessions"]] == ["new"]
        assert data["sessions_loading"] is True
    finally:
        gate.set()
        store.wait_meta_scan_idle(timeout=5)

    data2 = client.get("/api/sessions?partial=1").json()
    assert {s["id"] for s in data2["sessions"]} == {"old", "new"}
    assert data2["sessions_loading"] is False

    full = client.get("/api/sessions").json()
    assert {s["id"] for s in full["sessions"]} == {"old", "new"}
    assert full["sessions_loading"] is False
