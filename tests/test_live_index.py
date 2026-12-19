# -*- coding: utf-8 -*-
"""写时索引: 消息一落盘（save_message）即可被 session_search 查到。

时序是本特性的存在理由——压缩归档区的内容若无址可寻, 且当前会话不在
后台批建索引里（冷静期挡住活跃会话）, "刚被压缩的内容恰好没被索引"。
契约:
- save_message 返回后, 不经 reindex, search_sessions_fts 立即命中
- 首条消息（索引库全新 / 该会话无 state 行）也走通: 空库自举 meta
- 后续后台 reindex 幂等: 对账键一致即跳过, 不重复、不清掉实时行
- 工具结果（aux 列）同样可查
- best-effort: 索引路径抛异常, save_message 仍成功返回 uuid

运行: uv run pytest tests/test_live_index.py -v
"""
import pytest

import aulos.search_index as si
from aulos.models import Message
from aulos.storage import SessionStore


@pytest.fixture(autouse=True)
def _isolate_db(monkeypatch, tmp_path):
    """与 test_search_index 同款隔离: 索引库/分词运行时全指 tmp。"""
    import aulos.config as config
    monkeypatch.setattr(config, "USER_DIR", tmp_path)
    si.reset_tokenizer()
    si.set_fresh_gate(True)       # 生产默认: 冷静期开着, 写时路径须绕过它
    yield
    si.reset_tokenizer()
    si.set_fresh_gate(True)


@pytest.fixture()
def store(tmp_path):
    return SessionStore(storage_dir=tmp_path / "sessions")


def test_落盘即可查_不经reindex(store):
    # 冷静期开着: 批量路径不会收录这个活跃会话——写时路径是唯一来路
    store.save_message("s1", Message.user_text("刚压缩掉的配额阈值讨论 qx7"), None)

    assert "s1" in si.search_sessions_fts(store, "配额阈值")
    assert si.search_sessions_fts(store, "完全不相关的词") == {}


def test_连续追加每条可查且无重复(store):
    parent = None
    for i, text in enumerate(["第一条 alpha", "第二条 beta", "第三条 gamma"]):
        parent = store.save_message("s1", Message.user_text(text), parent)
        # 每条追加后立即可查（不是只有最后一条才可查）
        assert "s1" in si.search_sessions_fts(store, ["alpha", "beta", "gamma"][i])

    con = si._connect(store)
    n = con.execute("SELECT count(*) FROM msgs WHERE sid='s1'").fetchone()[0]
    con.close()
    assert n == 3


def test_首条消息_索引库全新也走通(store, tmp_path):
    # 全新库: meta 还没落 tokenizer/schema（后台 reindex 未跑过）
    db = si._db_path(store)
    assert not db.exists()
    store.save_message("s-first", Message.user_text("冷启动第一条 delta"), None)

    assert "s-first" in si.search_sessions_fts(store, "冷启动")


def test_工具结果进aux列可查(store):
    parent = store.save_message("s1", Message.user_text("查一下 eps"), None)
    tr = Message.tool_result(id="t1", name="grep", output="zz9_match_in_tool_output",
                             is_error=False)
    store.save_message("s1", tr, parent)

    assert "s1" in si.search_sessions_fts(store, "zz9_match")


def test_后台reindex幂等_不清实时行不重复(store):
    parent = None
    for text in ["幂等一 theta", "幂等二 theta"]:
        parent = store.save_message("s1", Message.user_text(text), parent)
    con = si._connect(store)
    before = con.execute(
        "SELECT count(*) FROM msgs WHERE sid='s1'").fetchone()[0]
    con.close()

    r = si.reindex(store)           # 对账键已由写时路径推进 → 本轮无事可做

    assert r["built"] == 0 and r["stale"] == 0
    con = si._connect(store)
    after = con.execute("SELECT count(*) FROM msgs WHERE sid='s1'").fetchone()[0]
    con.close()
    assert after == before
    assert "s1" in si.search_sessions_fts(store, "theta")


def test_索引故障不阻断落盘(store, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("sqlite exploded")
    monkeypatch.setattr(si, "index_message", boom)

    # 不抛、照常返回 uuid
    u1 = store.save_message("s1", Message.user_text("主路径必须活着 kappa"), None)
    assert isinstance(u1, str) and u1
    # 消息确已持久化（文件里有）
    con = si._connect(store)
    si._ensure_schema(con)
    con.close()
    assert (store.storage_dir / "s1.jsonl").exists()
    # 失败时对账键落后 → 后台 reindex 自愈
    import os, time
    f = store.storage_dir / "s1.jsonl"
    old = time.time() - 600
    os.utime(f, (old, old))
    si.reindex(store)
    assert "s1" in si.search_sessions_fts(store, "kappa")


def test_index_message_自身吞异常返回False(store, monkeypatch):
    monkeypatch.setattr(si, "_connect", lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
    assert si.index_message(store, "s1", Message.user_text("x"), "") is False


# --- 时间戳单位与日期过滤（state.first/last_ts 为 epoch 纳秒）---

def test_实时行时间戳为纳秒_日期过滤可用(store):
    """state.first/last_ts 与日期过滤都按 epoch 纳秒比较（_index_one 同口径）;
    实时行的 msgs.ts 也写纳秒（与 state 对齐）。"""
    import datetime as _dt
    store.save_message("s1", Message.user_text("首条 omega"), None)        # 走 _index_one
    store.save_message("s1", Message.user_text("增量行 pi"), None)         # 走实时 INSERT

    con = si._connect(store)
    last_ts, first_ts = con.execute(
        "SELECT last_ts, first_ts FROM state WHERE sid='s1'").fetchone()
    live_ts = con.execute(
        "SELECT ts FROM msgs WHERE sid='s1' AND raw LIKE '增量行%'").fetchone()[0]
    con.close()
    now_ns = _dt.datetime.now(_dt.timezone.utc).timestamp() * 1e9
    # 纳秒量级（秒量级会差 1e9 倍）, 落在今天前后一天
    for v in [last_ts, first_ts, live_ts]:
        assert isinstance(v, (int, float)), f"ts not numeric: {v!r}"
        assert abs(v - now_ns) < 2 * 86400 * 1e9, f"ts not in ns: {v}"
    assert last_ts >= first_ts
    # 日期过滤按纳秒比较: 今天的会话用今天的日期能查到, 明天的窗口查不到
    # 日期口径与 _date_bounds 一致: naive 本地日期（strptime.timestamp 按本地时区取当天边界）
    today = _dt.datetime.now().strftime("%Y-%m-%d")
    assert "s1" in si.search_sessions_fts(store, "omega", date_from=today, date_to=today)
    assert si.search_sessions_fts(store, "omega", date_from="2099-01-01", date_to="2099-01-02") == {}


def test_坏时间戳回退文件mtime且不抛(store, monkeypatch):
    """timestamp 解析失败 → 回退文件 mtime（ns）, 不抛、不写 0。"""
    parent = store.save_message("s1", Message.user_text("首条 sigma"), None)   # 先建 state 行
    monkeypatch.setattr(si, "datetime", None)                                   # 让 fromisoformat 必炸
    store.save_message("s1", Message.user_text("第二条 tau"), parent)           # 实时路径

    con = si._connect(store)
    last_ts = con.execute("SELECT last_ts FROM state WHERE sid='s1'").fetchone()[0]
    con.close()
    key = store.session_file_key("s1")
    # 回退值 = 追加后的 mtime_ns。state 列是 REAL, 1.8e18 量级的 double 只剩
    # ~256ns 精度（既有存储口径, 日期过滤是秒粒度, 无影响）——按微秒容差比。
    assert abs(last_ts - key[0]) < 1_000
    assert "s1" in si.search_sessions_fts(store, "tau")


# --- meta 不匹配（tokenizer/schema 变更）: 本地清库引导, 不等后台 ---

def test_meta不匹配_写时路径自己重建_不等后台(store):
    store.save_message("s1", Message.user_text("旧 tokenizer 下的行 lambda"), None)
    con = si._connect(store)
    # 模拟 tokenizer 变更: meta 指向别的分词器, 库里留着旧行
    con.execute("UPDATE meta SET v='stale-tokenizer' WHERE k='tokenizer'")
    con.commit()
    con.close()

    # 活跃会话（冷静期内）再追加: 后台 reindex 不会碰它, 写时路径必须自举
    store.save_message("s1", Message.user_text("新分词器下的消息 mu"), None)

    con = si._connect(store)
    assert not si._need_rebuild(con)
    kinds = {k for (k,) in con.execute("SELECT DISTINCT 'x' FROM meta")}
    n = con.execute("SELECT count(*) FROM msgs WHERE sid='s1'").fetchone()[0]
    con.close()
    assert "s1" in si.search_sessions_fts(store, "新分词器")


def test_meta不匹配_后台批建持锁时_放弃而不卡落盘(store, monkeypatch):
    """持久化主路径不能被一轮批建卡住: _BG_LOCK 拿不到（限时 2s）就跳过。"""
    import time as _t
    store.save_message("s1", Message.user_text("初始 nu"), None)
    con = si._connect(store)
    con.execute("UPDATE meta SET v='stale' WHERE k='tokenizer'")
    con.commit(); con.close()
    si._BG_LOCK.acquire()          # 模拟后台正在批建
    try:
        t0 = _t.perf_counter()
        u = store.save_message("s1", Message.user_text("持锁期间 xi"), None)   # 不能抛, 不能卡 30s
        dt = _t.perf_counter() - t0
        assert isinstance(u, str)
        assert dt < 5.0
    finally:
        si._BG_LOCK.release()
    # 锁释放后下一条消息自举成功
    store.save_message("s1", Message.user_text("锁释放后 omicron"), None)
    assert "s1" in si.search_sessions_fts(store, "omicron")
