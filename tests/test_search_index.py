# -*- coding: utf-8 -*-
"""会话全文检索: FTS5 索引构建/增量/查询契约/agent 工具/REST 运维端点。

不联网: jieba 未装时走内置 bigram 分词（测试基线）; PyPI 相关只测纯函数
（_pick_jieba 选包）与 tar 安全解包（本地构造恶意 tar 验证 tar-slip 防护）。
"""
import io
import tarfile

import pytest
from fastapi.testclient import TestClient

import aulos.search_index as si
import aulos.search_runtime as sr
import aulos.server as server
from aulos.models import Message, ToolContentBlock, ToolResultContentBlock
from aulos.storage import SessionStore


@pytest.fixture(autouse=True)
def _isolate_db(monkeypatch, tmp_path):
    """索引库/分词运行时全部指到 tmp: 不碰真实 ~/.aulos。
    冷静期默认关闭——绝大多数用例测的是索引/查询本身, 刚写入就要可搜。"""
    import aulos.config as config
    monkeypatch.setattr(config, "USER_DIR", tmp_path)
    si.reset_tokenizer()
    si.set_fresh_gate(False)
    yield
    si.set_fresh_gate(True)
    si.reset_tokenizer()
    si.set_store(None)


@pytest.fixture()
def store(tmp_path):
    return SessionStore(storage_dir=tmp_path / "sessions")


def _add(store, sid, texts):
    parent = None
    for t in texts:
        parent = store.save_message(sid, Message.user_text(t), parent)


class TestTokenizer:
    def test_bigram_cjk_and_ascii(self):
        out = si._tokenize_text("我爱北京天安门 SQLite3!")
        # bigram 模式: 相邻两字全在
        assert "我爱" in out and "北京" in out and "天安" in out
        # ASCII 按词小写
        assert "sqlite3" in out

    def test_substring_semantics_via_bigrams(self):
        out = si._tokenize_text("黎曼猜想很有意思")
        assert "黎曼" in out and "曼猜" in out and "猜想" in out

    def test_jieba_absent_uses_bigram(self):
        kind, _ = si.get_tokenizer()
        assert kind == "bigram"   # 测试环境无 jieba


class TestIndexAndQuery:
    def test_zh_roundtrip(self, store):
        _add(store, "20261210-090000", ["设置面板的遮罩层挡住了标题栏", "已修复 z-index"])
        _add(store, "20261211-100000", ["聊聊晚饭吃什么"])
        si.reindex(store)
        r = si.search_sessions_fts(store, "遮罩")
        assert "20261210-090000" in r
        assert any("遮罩" in s for s in r["20261210-090000"])

    def test_substring_hit(self, store):
        _add(store, "20261210-090000", ["黎曼猜想很有意思"])
        si.reindex(store)
        r = si.search_sessions_fts(store, "黎曼猜")
        assert "20261210-090000" in r

    def test_ascii_case_insensitive(self, store):
        _add(store, "20261210-090000", ["Fixed the z-index bug in ws-handlers.js"])
        si.reindex(store)
        r = si.search_sessions_fts(store, "Z-INDEX")
        assert "20261210-090000" in r

    def test_snippet_edges(self, store):
        long = "前缀铺垫" + "x" * 80 + "关键词出现" + "y" * 80 + "后缀"
        _add(store, "20261210-090000", [long])
        si.reindex(store)
        r = si.search_sessions_fts(store, "关键词")
        snip = r["20261210-090000"][0]
        assert snip.startswith("…") and snip.endswith("…")
        assert "关键词" in snip

    def test_incremental_append(self, store):
        _add(store, "20261210-090000", ["天气不错"])
        si.reindex(store)
        assert si.search_sessions_fts(store, "syncRangeFill") == {}
        _add(store, "20261210-090000", ["修好了 syncRangeFill 的写入路径"])
        si.reindex(store)
        r = si.search_sessions_fts(store, "syncRangeFill")
        assert "20261210-090000" in r

    def test_deleted_session_removed(self, store):
        _add(store, "20261210-090000", ["要被删掉的关键词组合"])
        si.reindex(store)
        store.delete_session("20261210-090000")
        si.reindex(store)
        assert si.search_sessions_fts(store, "关键词条组") == {}

    def test_first_use_falls_back_to_legacy_scan(self, store):
        # 全新索引库: 契约仍是 {sid: [摘录]}, 由旧线性扫描兜底
        _add(store, "20261210-090000", ["后台建索引期间的子串命中"])
        r = si.search_sessions_fts(store, "子串命中")
        assert "20261210-090000" in r

    def test_empty_query(self, store):
        assert si.search_sessions_fts(store, "  ") == {}


class TestAgentTool:
    def test_roundtrip(self, store):
        si.set_store(store)
        _add(store, "20261210-090000", ["遮罩层挡住了标题栏的修复讨论"])
        out = si.session_search_tool({"query": "遮罩"}, None)
        assert "20261210-090000" in out
        assert "遮罩" in out

    def test_limit_clamps(self, store):
        si.set_store(store)
        out = si.session_search_tool({"query": "词", "limit": 0}, None)
        assert isinstance(out, str)

    def test_empty_query_error(self, store):
        si.set_store(store)
        assert si.session_search_tool({"query": ""}, None).startswith("ERROR")

    def test_spec_shape(self):
        assert si.SEARCH_TOOL_SPECS[0]["name"] == "session_search"
        assert si.SEARCH_TOOL_SPECS[0]["input_schema"]["required"] == ["query"]


class TestRest:
    @pytest.fixture()
    def client(self):
        return TestClient(server.app)

    def test_search_endpoint_contract(self, client):
        # conftest autouse 已把 server.store 指到 tmp
        server.store.save_message(
            "20261215-120000", Message.user_text("检索接口的契约保持不变"), None)
        r = client.get("/api/sessions/search", params={"q": "契约保持"})
        assert r.status_code == 200
        body = r.json()
        assert isinstance(body, dict) and "20261215-120000" in body
        assert isinstance(body["20261215-120000"], list)
        assert all(isinstance(s, str) for s in body["20261215-120000"])

    def test_status_endpoint(self, client):
        r = client.get("/api/search/status")
        assert r.status_code == 200
        body = r.json()
        assert body["tokenizer"] in ("jieba", "bigram")
        assert "sessions_total" in body and "install_job" in body

    def test_reindex_endpoint(self, client):
        r = client.post("/api/search/reindex")
        assert r.status_code == 200
        assert r.json()["ok"] is True

    def test_tokenizer_install_conflict_free(self, client):
        # 不联网: 只验证端点存在与 409/200 二态之一（安装线程被 mock 掉）
        r = client.post("/api/search/tokenizer/install")
        assert r.status_code in (200, 409)


class TestSearchRuntime:
    def test_pick_jieba_prefers_latest_sdist(self):
        files = [
            {"filename": "jieba-0.40.0.tar.gz", "yanked": False,
             "digests": {"sha256": "0"}},
            {"filename": "jieba-0.42.1.tar.gz", "yanked": False,
             "digests": {"sha256": "1"}},
            {"filename": "somepkg-1.0.tar.gz", "yanked": False,
             "digests": {"sha256": "2"}},
        ]
        assert sr._pick_jieba(files)["filename"] == "jieba-0.42.1.tar.gz"

    def test_pick_jieba_skips_yanked(self):
        files = [{"filename": "jieba-0.42.1.tar.gz", "yanked": True,
                  "digests": {"sha256": "1"}}]
        assert sr._pick_jieba(files) is None

    def _make_tar(self, tmp_path, members):
        path = tmp_path / "fake.tar.gz"
        with tarfile.open(path, "w:gz") as tf:
            for name, data in members:
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
        return path

    def test_safe_extract_relocates_package(self, tmp_path):
        p = self._make_tar(tmp_path, [
            ("jieba-0.42.1/jieba/__init__.py", b"# init"),
            ("jieba-0.42.1/jieba/dict.txt", b"dict"),
            ("jieba-0.42.1/setup.py", b"setup"),
        ])
        dest = tmp_path / "out"
        sr._safe_extract_tar(p, dest)
        assert (dest / "jieba" / "__init__.py").read_bytes() == b"# init"
        assert (dest / "jieba" / "dict.txt").exists()
        assert not (dest / "setup.py").exists()

    def test_safe_extract_rejects_traversal(self, tmp_path):
        p = self._make_tar(tmp_path, [("jieba-0.1/../evil.txt", b"x")])
        with pytest.raises(Exception):
            sr._safe_extract_tar(p, tmp_path / "out2")

    def test_safe_extract_rejects_absolute(self, tmp_path):
        p = self._make_tar(tmp_path, [("/abs/evil.txt", b"x")])
        with pytest.raises(Exception):
            sr._safe_extract_tar(p, tmp_path / "out3")
# ===== v2: 双列加权 + 摘要行 + 过滤/翻页 + 断句吸附 (2026-12-18) =====

import datetime as _dt


class TestCleanIndex:
    """工具 I/O 进 aux 列: 可搜但不出摘录, 正文摘录保持干净。"""

    def test_aux_searchable_body_snippet_clean(self, store):
        # 会话 A: 只有工具调用含关键词（正文无）; 会话 B: 正文含关键词
        store.save_message("s-aux", Message(role="assistant", content=[
            ToolContentBlock(id="t1", name="grep",
                             input='{"pattern":"lampGlow|light|glow"}'),
        ]), None)
        store.save_message("s-body", Message.user_text(
            "讨论 lampGlow 的光照实现"), None)
        si.reindex(store)
        r = si.search_sessions_fts(store, "lampGlow")
        assert "s-aux" in r and "s-body" in r
        # 正文命中的摘录必须干净: 不含 JSON 碎片
        for s in r["s-body"]:
            assert '{"' not in s and "pattern" not in s

    def test_summary_row_recall(self, store):
        # 正文没提"面光源", 只有 Session Memory 摘要提了 → 也能召回
        msg = Message.user_text("普通消息")
        store.save_message("s-mem", msg, None)
        store.save_session_memory("s-mem", "光照迭代脉络总结：从点光源到面光源",
                                  digested=1, messages=[msg])
        si.reindex(store)
        r = si.search_sessions_fts(store, "面光源")
        assert "s-mem" in r

    def test_ranking_body_over_aux(self, store):
        # 纯 aux 命中与 body 命中并存时, body 命中的会话排前（bm25 权重 4:1）
        store.save_message("s-aux-only", Message(role="assistant", content=[
            ToolContentBlock(id="t1", name="grep", input="夜光模式")]), None)
        store.save_message("s-body-first", Message.user_text("夜光模式的实现"), None)
        store.save_message("s-unrel", Message.user_text("无关内容"), None)
        si.reindex(store)
        r = si.search_sessions_fts(store, "夜光")
        sids = list(r.keys())
        assert sids.index("s-body-first") < sids.index("s-aux-only")


class TestFilters:
    def test_date_from_filters(self, store):
        _add(store, "s1", ["光照讨论"])
        today = _dt.date.today().isoformat()
        tomorrow = (_dt.date.today() + _dt.timedelta(days=1)).isoformat()
        assert si.search_sessions_fts(store, "光照", date_from=today)
        assert si.search_sessions_fts(store, "光照", date_from=tomorrow) == {}

    def test_date_to_exclusive(self, store):
        _add(store, "s1", ["光照讨论"])
        today = _dt.date.today().isoformat()
        assert si.search_sessions_fts(store, "光照", date_to=today)
        yesterday = (_dt.date.today() - _dt.timedelta(days=1)).isoformat()
        assert si.search_sessions_fts(store, "光照", date_to=yesterday) == {}

    def test_bad_date_format_raises(self, store):
        import pytest
        with pytest.raises(ValueError):
            si.search_sessions_fts(store, "x", date_from="2026/01/01")

    def test_offset_paging(self, store):
        for i, sid in enumerate(("p1", "p2", "p3")):
            _add(store, sid, [f"共同关键词{i} 迭代"])
        si.reindex(store)
        page0 = si.search_sessions_fts(store, "迭代")
        page1 = si.search_sessions_fts(store, "迭代", offset=1)
        assert len(page0) == 3 and len(page1) == 2
        assert list(page0)[1:] == list(page1)   # 翻页不打乱排序


class TestSentenceSnap:
    def test_snippet_snaps_to_sentence_boundary(self, store):
        # 构造: 窗口起点(命中-60)落在"回"标记串中间, 而句号在其 48 字符
        # 回看窗内 → 吸附后摘录应从句号后整段"回"*30 开始（而不是半截）
        text = "A。" + "回" * 30 + "长" * 40 + "关键词" + "丙" * 80
        _add(store, "s-snap", [text])
        si.reindex(store)
        r = si.search_sessions_fts(store, "关键词")
        snip = r["s-snap"][0]
        assert snip.startswith("…" + "回" * 30)

    def test_snippet_still_marks_truncation(self, store):
        text = "开头。" + "x" * 80 + "关键词" + "y" * 80 + "。结尾"
        _add(store, "s-snap2", [text])
        si.reindex(store)
        snip = si.search_sessions_fts(store, "关键词")["s-snap2"][0]
        assert snip.startswith("…") and snip.endswith("…")

class TestFreshGate:
    """冷静期: 活跃中的会话延迟入索引, 静默后自动补录。"""

    def test_active_session_deferred_then_indexed(self, store, tmp_path, monkeypatch):
        import os
        import time
        # 写时索引钩子（save_message → index_message）刻意绕过冷静期, 它会让
        # 活跃会话立刻有 state 行——本用例验证的是**批量路径**的冷静期语义,
        # 故关掉写时钩子。写时路径自身的时序契约见 test_live_index.py。
        monkeypatch.setattr(si, "index_message", lambda *a, **k: False)
        si.set_fresh_gate(True)
        try:
            _add(store, "s-hot", ["刚刚发生的讨论"])
            si.reindex(store)
            con = si._connect(store)
            si._ensure_schema(con)
            n = con.execute(
                "SELECT count(*) FROM state WHERE sid='s-hot'").fetchone()[0]
            con.close()
            assert n == 0          # 冷静期内: 不入索引
            f = tmp_path / "sessions" / "s-hot.jsonl"
            old = time.time() - 600
            os.utime(f, (old, old))
            si.reindex(store)
            con = si._connect(store)
            si._ensure_schema(con)
            n = con.execute(
                "SELECT count(*) FROM state WHERE sid='s-hot'").fetchone()[0]
            con.close()
            assert n == 1          # 静默后: 正常补录
        finally:
            si.set_fresh_gate(False)

class TestMessageTimeAnchor:
    """日期过滤锚 = 消息自身时间戳, 与文件 mtime 无关——后台进程数天后
    追加会话文件（摘要消化/续写）不得污染日期窗口（用户实测坏法②③）。"""

    def test_file_mtime_not_the_anchor(self, store, tmp_path, monkeypatch):
        import aulos.storage as stmod
        from aulos.models import Message as M

        # 伪造成"10 月 24 日保存的消息"（文件实际写入时间是现在）
        real_dt = stmod.datetime

        class FakeDateTime(real_dt):
            @classmethod
            def now(cls, tz=None):
                import datetime as _d
                return _d.datetime(2026, 10, 24, 12, 0, 0, tzinfo=_d.timezone.utc)

        monkeypatch.setattr(stmod, "datetime", FakeDateTime)
        _add(store, "s-oct", ["光照迭代讨论"])
        monkeypatch.setattr(stmod, "datetime", real_dt)
        # 回拨文件 mtime 到 12 月, 排除 mtime 侥幸
        import os
        import time
        f = tmp_path / "sessions" / "s-oct.jsonl"
        now = time.time()
        os.utime(f, (now, now))
        si.reindex(store)

        # 消息时间锚: 消息在 10/24-26 → [10-24, 10-26] 窗口命中
        # （to 含当天）; mtime(12 月)若被误用为锚, 11 月窗口就会错误放行
        r = si.search_sessions_fts(store, "光照", date_from="2026-10-24",
                                   date_to="2026-10-26")
        assert "s-oct" in r
        assert si.search_sessions_fts(store, "光照", date_from="2026-11-01") == {}

    def test_overlap_semantics(self, store):
        # 长会话（首条早于窗口起点、末条晚于它）与窗口重叠 → 命中
        # 构造: 消息跨两天不可行（同刻保存）, 退而验证窗口包含消息时间即可
        _add(store, "s-span", ["跨越讨论"])
        today = _dt.date.today().isoformat()
        r = si.search_sessions_fts(store, "跨越", date_from=today)
        assert "s-span" in r

class TestRankedOr:
    """OR 召回爆炸遏制（用户实测: 三词查询 32 > 单词 20）+ 引号短语。"""

    def _seed(self, store):
        store.save_message("d-core", Message.user_text(
            "洞穴的光照系统整体重构，光照系统分层了"), None)
        store.save_message("d-two", Message.user_text(
            "洞穴和光照联调"), None)
        store.save_message("d-sys", Message.user_text("系统配置"), None)
        store.save_message("d-cave", Message.user_text("洞穴生成"), None)
        store.save_message("d-light", Message.user_text("光照参数"), None)

    def test_multi_word_query_requires_two_words(self, store):
        self._seed(store)
        si.reindex(store)
        r = si.search_sessions_fts(store, "洞穴 光照系统")
        # 只命中 1 个查询词的会话（d-sys/d-cave/d-light）被过滤
        assert set(r.keys()) == {"d-core", "d-two"}
        # 命中词数多者居前（core 3 词 > two 2 词）
        assert list(r.keys())[0] == "d-core"

    def test_single_word_recall_unchanged(self, store):
        self._seed(store)
        si.reindex(store)
        r = si.search_sessions_fts(store, "洞穴")
        assert "d-cave" in r and "d-core" in r   # 单词查询召回不打折

    def test_quoted_phrase_is_adjacency(self, store):
        # d-phrase 正文含连续"光照系统"; d-scrambled 只有分离的"系统"和"光照"
        store.save_message("d-phrase", Message.user_text(
            "洞穴的光照系统与新增光照"), None)
        store.save_message("d-scrambled", Message.user_text(
            "重写了系统的光照相关模块"), None)
        si.reindex(store)
        r = si.search_sessions_fts(store, '"光照系统"')
        assert set(r.keys()) == {"d-phrase"}
