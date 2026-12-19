"""会话全文检索: SQLite FTS5 倒排索引, 替换 storage.search_sessions 的线性扫描。

背景: 170MB 文本全扫百来毫秒起步 + 170MB 正文常驻内存（storage 的
(mtime,size) 缓存）。倒排把查询降到毫秒级, 正文只落磁盘索引不占进程内存。
接口契约与 storage.search_sessions 完全一致: ``{sid: [摘录, ...]}``,
摘录带 … 边界、每会话 SEARCH_SNIPPET_LIMIT 条上限——前端零改动
（ws-handlers 的 /api/sessions/search 轮询逻辑原样工作）。

分词（路线 A）: jieba 懒安装（search_runtime, 不进安装包）, 装上并重建
索引后中文召回更好; 没有 jieba 时内置 bigram 兜底——纯 Python、离线
可用、测试基线。两种模式都给 CJK 串补 bigram（保子串语义: 搜"黎曼猜"
能命中"黎曼猜想"）, ASCII 按小写词索引。tokenizer 种类记进 meta 表,
变更自动全量重建。

首次使用: 索引未建时查询会踢后台线程构建, 构建期间回落旧线性扫描
（行为与历史版本一致, 建完自动切 FTS）。增量: 按 (mtime_ns, size)
对账, 追加消息即失效; 会话删除同步剔除。

agent 工具 session_search 注册在本文件（与 browser_tools 同构:
spec + handler + register_search_tools, main.build_registry 接线）。
"""
from __future__ import annotations

import importlib
import re
import sqlite3
import threading
import time
from contextlib import contextmanager, suppress
from datetime import datetime
from pathlib import Path
from typing import Optional

from aulos.models import TextContentBlock


@contextmanager
def suppress_sqlite_busy():
    """journal_mode=WAL 已生效时重设会报 locked——幂等容忍。"""
    try:
        yield
    except sqlite3.OperationalError:
        pass

_NL = chr(10)
# CJK 统一表意文字（含扩展A）+ 兼容表意: 分词的"中文串"边界
_CJK_RE = re.compile(r"([\u3400-\u9fff\uf900-\ufaff]+)")
_WORD_RE = re.compile(r"[A-Za-z0-9_]+")
# 单条消息正文入库上限: 会话动辄数百 KB, 索引只收前段（摘录窗口在 raw 上
# 取, 截断只影响超长尾部——历史消息尾部多为工具输出, 检索价值低）
_RAW_CAP = 100_000
# 冷静期: 5 分钟内仍在写入的会话延迟入索引（防"正在聊的对话"自我引用）
_FRESH_NS = 300 * 1e9
_FRESH_GATE = True


def set_fresh_gate(enabled: bool) -> None:
    """测试开关: 关掉冷静期, 让刚写入的会话立刻可索引。"""
    global _FRESH_GATE
    _FRESH_GATE = enabled

# 线程内一次 jieba 首载有锁; 分词器种类缓存
_TOK_LOCK = threading.Lock()
_TOK: Optional[tuple[str, object]] = None
_JIEBA = None

# 后台构建状态（与 browser_setup._JOB 同口味; 端点/工具读 phase）
_BG_LOCK = threading.Lock()
_BG: dict = {"phase": "idle", "built": 0, "total": 0, "error": None}


def _t(key: str, params: Optional[dict] = None) -> str:
    from aulos.i18n import t
    return t(key, params)


# --- 分词 ---

def reset_tokenizer() -> None:
    """jieba 装/卸后调用: 下次分词重新探测, tokenizer 变更触发全量重建。"""
    global _TOK, _JIEBA
    with _TOK_LOCK:
        _TOK = None
        _JIEBA = None


def get_tokenizer() -> tuple[str, object]:
    """返回 ("jieba"|"bigram", fn)。fn(cjk_run) -> list[str]。"""
    global _TOK, _JIEBA
    with _TOK_LOCK:
        if _TOK is not None:
            return _TOK
        try:
            from aulos import search_runtime
            if search_runtime.ensure_runtime_on_path():
                _JIEBA = importlib.import_module("jieba")
                _JIEBA.set_dictionary  # 触发属性存在性检查（防假包）
        except Exception:
            _JIEBA = None

        if _JIEBA is not None:
            def fn(run: str) -> list[str]:  # noqa: E306
                try:
                    words = _JIEBA.lcut(run, HMM=False)
                except Exception:
                    words = list(run)
                out = [w for w in words if w.strip()]
                # 补 bigram: 保子串语义（词级别搜不到"黎曼猜"这类截断词）
                out.extend(run[i:i + 2] for i in range(len(run) - 1))
                return out
            _TOK = ("jieba", fn)
        else:
            def fn(run: str) -> list[str]:
                if len(run) == 1:
                    return [run]
                return [run[i:i + 2] for i in range(len(run) - 1)]
            _TOK = ("bigram", fn)
        return _TOK


def _tokenize_text(text: str) -> str:
    """整段文本 → 空格分隔的 token 串（FTS body 列）。"""
    kind, fn = get_tokenizer()
    parts: list[str] = []
    pos = 0
    for m in _CJK_RE.finditer(text):
        if m.start() > pos:
            parts.extend(w.lower() for w in _WORD_RE.findall(text[pos:m.start()]))
        run = m.group(1)
        toks = fn(run)
        parts.extend(toks)
        parts.extend(run)          # 原串也收: 3+ 字连续子串可整串短语命中
        pos = m.end()
    if pos < len(text):
        parts.extend(w.lower() for w in _WORD_RE.findall(text[pos:]))
    return " ".join(p for p in parts if p)[:_RAW_CAP * 4]


def _words_of(text: str) -> tuple[list[str], list[str]]:
    """一段文本 → (全部 token, 词级 token)。
    全部 token = jieba 词 + CJK bigram + 整串（供 FTS OR 展开, 保子串召回）;
    词级 = jieba 词 + 整串（无 bigram——用于"至少命中 N 词"过滤与排序,
    bigram 计入会虚增命中数）。"""
    kind, fn = get_tokenizer()
    toks: list[str] = []
    ws: list[str] = []
    pos = 0
    for m in _CJK_RE.finditer(text):
        if m.start() > pos:
            ws.extend(w.lower() for w in _WORD_RE.findall(text[pos:m.start()]))
        run = m.group(1)
        rt = fn(run)
        toks.extend(rt)
        toks.extend(run[i:i + 2] for i in range(len(run) - 1))
        toks.append(run)
        ws.extend(rt)
        ws.append(run)
        pos = m.end()
    if pos < len(text):
        ws.extend(w.lower() for w in _WORD_RE.findall(text[pos:]))
        toks.extend(w.lower() for w in _WORD_RE.findall(text[pos:]))
    return toks, ws


def _dedup(seq: list[str]) -> list[str]:
    seen: set[str] = set()
    return [t for t in seq if not (t in seen or seen.add(t))]


def _phrase_words(text: str) -> list[str]:
    """引号短语的词序列: 按原文顺序的 jieba/ASCII 词（保序保重复,
    邻接匹配依赖顺序; 不掺 bigram/整串——那些不是原文里的相邻词）。"""
    kind, fn = get_tokenizer()
    out: list[str] = []
    pos = 0
    for m in _CJK_RE.finditer(text):
        if m.start() > pos:
            out.extend(w.lower() for w in _WORD_RE.findall(text[pos:m.start()]))
        out.extend(fn(m.group(1)))
        pos = m.end()
    if pos < len(text):
        out.extend(w.lower() for w in _WORD_RE.findall(text[pos:]))
    return [w for w in out if w.strip()]


def _parse_query(query: str) -> tuple[list[str], list[list[str]], list[str]]:
    """查询串 → (fts_tokens, phrases, words)。
    - 引号段 = 短语: 生成 FTS5 邻接短语表达式（词序即原文词序, 我们的
      body token 流按原文词序排列, 邻接匹配天然成立）
    - fts_tokens: 裸词/短语词的全部展开（OR 召回兜底）
    - words: 词级去重 probe（无 bigram）——多词查询要求至少命中 2 词"""
    fts: list[str] = []
    phrases: list[list[str]] = []
    words: list[str] = []
    for m in re.finditer(r'"([^"]+)"|(\S+)', query):
        quoted, bare = m.group(1), m.group(2)
        if quoted is not None:
            toks, ws = _words_of(quoted)
            pw = _phrase_words(quoted)
            if pw:
                phrases.append(pw)
            fts.extend(toks)
            words.extend(ws)
        else:
            toks, ws = _words_of(bare)
            fts.extend(toks)
            words.extend(ws)
    return _dedup(fts), phrases, _dedup(words)


def _phrase_expr(words: list[str]) -> str:
    """FTS5 邻接短语表达式: 词序 = 原文词序。"""
    return '"' + " ".join(w.replace('"', '""') for w in words) + '"'


# --- 索引库 ---

def db_path() -> Path:
    """默认索引库位置（无 store 上下文时兜底, 生产即 ~/.aulos/）。"""
    from aulos.config import USER_DIR
    return Path(USER_DIR) / "search_index.db"


def _db_path(store) -> Path:
    """索引库跟随会话库: <storage_dir 的父目录>/search_index.db。

    生产: ~/.aulos/sessions → ~/.aulos/search_index.db（不变）。
    测试: tmp 会话目录 → tmp 内索引, 与真实用户数据天然隔离。"""
    try:
        return Path(store.storage_dir).parent / "search_index.db"
    except Exception:
        return db_path()


def _connect(store=None, timeout: float = 30) -> sqlite3.Connection:
    # 只留 busy 超时: journal_mode 在并发写者在场时会撞锁, 挪进 _ensure_schema。
    # 写时索引（index_message）走持久化主路径, 用短超时——锁等待不能拖慢落盘。
    con = sqlite3.connect(_db_path(store) if store is not None else db_path(),
                          timeout=timeout)
    con.execute("PRAGMA synchronous=NORMAL")
    return con


def _ensure_schema(con: sqlite3.Connection) -> None:
    with suppress_sqlite_busy():
        con.execute("PRAGMA journal_mode=WAL")
    # 旧形状的 msgs 表（IF NOT EXISTS 不会改列）: 列对不上就 DROP 重建,
    # 并清空 state——让"首次使用踢后台重建"路径自然接管（meta 里的
    # schema 标记无法区分表形状, 这里以实际列为准）
    exists = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='msgs'"
    ).fetchone()
    if exists:
        cols = [r[1] for r in con.execute("PRAGMA table_info(msgs)").fetchall()]
        if cols[:2] != ["body", "aux"] or "araw" not in cols:
            con.execute("DROP TABLE msgs")
            con.execute("DELETE FROM state")
    con.execute(
        "CREATE VIRTUAL TABLE IF NOT EXISTS msgs USING fts5("
        "body, aux, sid UNINDEXED, role UNINDEXED, ts UNINDEXED, "
        "raw UNINDEXED, araw UNINDEXED)")
    con.execute(
        "CREATE TABLE IF NOT EXISTS state("
        "sid TEXT PRIMARY KEY, mtime_ns INTEGER, size INTEGER, nmsgs INTEGER, "
        "first_ts REAL DEFAULT 0, last_ts REAL DEFAULT 0)")
    # state 列形状升级: 缺 ts 列就重建（msgs 内容保留, state 由增量重建补回）
    scols = [r[1] for r in con.execute("PRAGMA table_info(state)").fetchall()]
    if "first_ts" not in scols:
        con.execute("DROP TABLE state")
        con.execute(
            "CREATE TABLE state("
            "sid TEXT PRIMARY KEY, mtime_ns INTEGER, size INTEGER, nmsgs INTEGER, "
            "first_ts REAL DEFAULT 0, last_ts REAL DEFAULT 0)")
    con.execute("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT)")
    con.commit()


_SCHEMA = "v3"   # v3 = 双列 + araw(工具I/O原文, 摘录回落显示用); 变更触发重建


def _need_rebuild(con: sqlite3.Connection) -> bool:
    kind, _ = get_tokenizer()
    rows = dict(con.execute(
        "SELECT k, v FROM meta WHERE k IN ('tokenizer','schema')").fetchall())
    return (rows.get("tokenizer") != kind or rows.get("schema") != _SCHEMA)


def reset_index(store=None) -> None:
    """全量清库（tokenizer/schema 变更 / 手动重建入口）。"""
    con = _connect(store)
    try:
        _ensure_schema(con)
        kind, _ = get_tokenizer()
        con.execute("DELETE FROM msgs")
        con.execute("DELETE FROM state")
        con.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('tokenizer',?)", (kind,))
        con.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('schema',?)", (_SCHEMA,))
        con.commit()
    finally:
        con.close()


# --- 写时索引（当前会话: 落盘即入索引, 毫秒级同步小事务）---

def _msg_index_parts(message) -> tuple[str, str]:
    """单条消息 → (正文, 工具I/O) 两股文本, 分支与 storage._searchable_text
    同款: Text 块/file 块归正文, tool_use.input/tool_result.output 归工具I/O
    （aux 命中不计入 body, 防 JSON 双计分——与 _index_one 的列语义一致）。"""
    parts_t: list[str] = []
    parts_a: list[str] = []
    for block in getattr(message, "content", None) or []:
        if isinstance(block, TextContentBlock):
            parts_t.append(block.text)
        elif getattr(block, "type", "") == "tool_use":
            parts_a.append(str(getattr(block, "input", "") or ""))
        elif getattr(block, "type", "") == "tool_result":
            parts_a.append(str(getattr(block, "output", "") or ""))
        elif getattr(block, "type", "") == "file":
            parts_t.append(f"{getattr(block, 'name', '')} {getattr(block, 'text', '')}")
    return "\n".join(parts_t), "\n".join(parts_a)


def index_message(store, sid: str, message, timestamp: str = "") -> bool:
    """写时索引: 一条消息刚追加进会话 JSONL, 同步把它补进 FTS 索引。

    时序是本函数的存在理由——"刚被压缩的内容恰好没被索引"的缺口靠它
    补上: 追加后立即可查（同步小事务, 单条消息毫秒级）, 不走后台批建
    队列。设计约束:
    - 刻意绕过冷静期（_FRESH_GATE 只管批量路径: 批量路径防"正在聊的
      对话"污染历史搜索, 而本路径的目的恰恰是让当前会话可搜）。
    - 不改写既有索引行的切分边界: 单条消息独立成行（body/aux/raw/araw）,
      与 _index_one 的会话级分块行并存; 对账键 (mtime_ns, size) 同事务
      推进, 后台 reindex 见 key 一致即跳过, 不会重复重建。
    - meta（tokenizer/schema）未落或不匹配时在本地引导: 后台 reindex 靠
      reset_index 引导, 但它被冷静期挡在活跃会话外——若在此让位, 当前
      会话就永远进不了索引。不匹配时复刻 reindex 的做法（清库再落 meta,
      旧 tokenizer 的行不能与新行共存）, 加 _BG_LOCK 与后台批写互斥。
    - 时间戳单位与 _index_one 对齐: msgs.ts 与 state.first/last_ts 都是
      epoch 纳秒（日期过滤按纳秒比较）。
    返回 True=已入索引; False=跳过或失败（调用方只打 WARN, 绝不阻断落盘）。"""
    try:
        con = _connect(store, timeout=2.0)
        try:
            _ensure_schema(con)
            if _need_rebuild(con):
                _bootstrap_meta(con, store)
            key = store.session_file_key(sid)
            if key is None:
                return False
            body_raw, aux_raw = _msg_index_parts(message)
            ts_ns = _entry_ts_ns(timestamp, fallback_ns=key[0])
            if con.execute("SELECT 1 FROM state WHERE sid=?", (sid,)).fetchone() is None:
                # 首条消息: 复用幂等全量建（含 Session Memory 摘要行）
                _index_one(con, store, sid)
                con.execute(
                    "UPDATE state SET mtime_ns=?, size=? WHERE sid=?",
                    (key[0], key[1], sid))
                con.commit()
                return True
            if body_raw.strip() or aux_raw.strip():
                con.execute(
                    "INSERT INTO msgs(body, aux, sid, role, ts, raw, araw) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (_tokenize_text(body_raw[:_RAW_CAP]),
                     _tokenize_text(aux_raw[:_RAW_CAP]),
                     sid, getattr(message, "role", ""), ts_ns,
                     body_raw[:_RAW_CAP], aux_raw[:_RAW_CAP]))
            con.execute(
                "UPDATE state SET mtime_ns=?, size=?, "
                "last_ts=MAX(COALESCE(last_ts,0),?) WHERE sid=?",
                (key[0], key[1], ts_ns, sid))
            con.commit()
            return True
        finally:
            con.close()
    except Exception:
        return False


def _bootstrap_meta(con: sqlite3.Connection, store) -> None:
    """写时路径的索引引导（见 index_message）。meta 为空: 直接落（无旧行可清）;
    不匹配: 清库再落——与 reindex 的 reset_index 分支同一套动作。只在这个
    罕见分支上拿 _BG_LOCK（与后台批写互斥）, 且限时获取: 持久化主路径不能
    被一轮 60 会话的批建卡住; 拿不到锁就放弃（返回, 下条消息再试）。"""
    empty = con.execute("SELECT count(*) FROM meta").fetchone()[0] == 0
    if empty:
        kind, _ = get_tokenizer()
        con.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('tokenizer',?)", (kind,))
        con.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('schema',?)", (_SCHEMA,))
        con.commit()
        return
    if not _BG_LOCK.acquire(timeout=2.0):
        raise RuntimeError("index rebuild in progress, skip live index")
    try:
        reset_index(store)
    finally:
        _BG_LOCK.release()


def _entry_ts_ns(timestamp: str, fallback_ns: float) -> float:
    """存储条目的 ISO 时间戳 → epoch 纳秒; 解析不了回退文件 mtime（同为 ns）。"""
    if timestamp:
        try:
            return datetime.fromisoformat(timestamp).timestamp() * 1e9
        except Exception:
            pass
    return fallback_ns


# --- 构建: 增量对账 ---

def reindex(store, max_sessions: int = 60) -> dict:
    """增量构建一轮（最多 max_sessions 个会话, 控制单次延迟）。

    返回 {"built": 本轮处理数, "total": 会话总数, "done": 是否已追平,
    "stale": 剩余未索引数}。多线程并发调用由 SQLite busy timeout +
    _BG_LOCK 串行化（后台线程是唯一批量写者）。"""
    con = _connect(store)
    try:
        _ensure_schema(con)
        if _need_rebuild(con):
            reset_index(store)
            con.close()
            con = _connect(store)
            _ensure_schema(con)
        sids = list(store.list_sessions())
        now_ns = time.time() * 1e9
        pending: list[str] = []
        for sid in sids:
            key = store.session_file_key(sid)
            row = con.execute(
                "SELECT mtime_ns, size FROM state WHERE sid=?", (sid,)).fetchone()
            if key is None:
                continue
            if row and row[0] == key[0] and row[1] == key[1]:
                continue
            # 冷静期: 5 分钟内还在写的会话不入索引——"正在进行的对话"
            # 会被实时捞进历史搜索结果（自我引用噪声, 2026-12-18 实测）。
            # 等它静默 5 分钟, 由后续查询的过期检测自然补录。
            if _FRESH_GATE and key[0] > now_ns - _FRESH_NS:
                continue
            pending.append(sid)
        # 已删除的会话: state 有、文件无 → 连带清理
        known = set(sids)
        for (sid,) in con.execute("SELECT sid FROM state").fetchall():
            if sid not in known:
                con.execute("DELETE FROM msgs WHERE sid=?", (sid,))
                con.execute("DELETE FROM state WHERE sid=?", (sid,))
        con.commit()
        batch = pending[:max_sessions]
        for sid in batch:
            _index_one(con, store, sid)
        con.commit()
        return {"built": len(batch), "total": len(sids),
                "done": len(batch) == len(pending), "stale": len(pending) - len(batch)}
    finally:
        con.close()


def _index_one(con: sqlite3.Connection, store, sid: str) -> None:
    key = store.session_file_key(sid)
    if key is None:
        return
    con.execute("DELETE FROM msgs WHERE sid=?", (sid,))
    con.execute("DELETE FROM state WHERE sid=?", (sid,))
    try:
        text, aux, first_ts, last_ts = store.session_index_parts(sid)
    except Exception:
        text, aux, first_ts, last_ts = "", "", 0.0, 0.0
    summary = ""
    try:
        summary = store.session_summary_text(sid)[:_RAW_CAP]
    except Exception:
        summary = ""
    # 摘要行: 干净的语义浓缩文本, 摘录直接取它（role=summary 便于辨识）
    if summary.strip():
        con.execute(
            "INSERT INTO msgs(body, aux, sid, role, ts, raw, araw) "
            "VALUES(?,?,?,?,?,?,?)",
            (_tokenize_text(summary), "", sid, "summary", "", summary, ""))
    # 正文/工具I/O 独立分块（100k 块、重叠 200）, 行数取两者较大者;
    # raw 列 = 正文块（摘录来源, 干净）; aux 命中的行摘录回落 aux 列。
    if text.strip() or aux.strip():
        step = _RAW_CAP - 200
        n_t = (len(text) + step - 1) // step if text else 0
        n_a = (len(aux) + step - 1) // step if aux else 0
        for i in range(min(max(n_t, n_a), 40)):
            t_chunk = text[i * step:i * step + _RAW_CAP] if i < n_t else ""
            a_chunk = aux[i * step:i * step + _RAW_CAP] if i < n_a else ""
            if not t_chunk and not a_chunk:
                break
            # body 只收正文 token——aux-only 块若回填 body, 工具 JSON 会
            # 双计分并享受 4 倍权重, 排名反转（2026-12-18 实测踩过）。
            # aux 列存分词 token（unicode61 不切中文, 只能喂 token）;
            # araw 列存原文——aux 命中回落摘录时显示原文, 不是 token 汤。
            body = _tokenize_text(t_chunk)
            con.execute(
                "INSERT INTO msgs(body, aux, sid, role, ts, raw, araw) "
                "VALUES(?,?,?,?,?,?,?)",
                (body, _tokenize_text(a_chunk) if a_chunk else "",
                 sid, "session", "", t_chunk, a_chunk))
    con.execute(
        "INSERT INTO state(sid, mtime_ns, size, nmsgs, first_ts, last_ts) "
        "VALUES(?,?,?,?,?,?)",
        (sid, key[0], key[1], 0,
         first_ts * 1e9 if first_ts else 0.0,
         last_ts * 1e9 if last_ts else 0.0))


def _kick_background(store) -> None:
    """索引缺失/过期时踢一轮后台构建（幂等; 查询线程绝不批量写）。"""
    with _BG_LOCK:
        if _BG.get("phase") == "building":
            return
        _BG.update(phase="building", built=0, total=0, error=None)
    def run():
        built = 0
        try:
            while True:
                r = reindex(store)
                built += r["built"]
                with _BG_LOCK:
                    _BG["built"] = built
                    _BG["total"] = r["total"]
                if r["done"]:
                    with _BG_LOCK:
                        _BG["phase"] = "ready"
                    return
        except Exception as e:  # noqa: BLE001
            with _BG_LOCK:
                _BG.update(phase="error", error=str(e)[:200])
    threading.Thread(target=run, daemon=True, name="aulos-search-index").start()


# 公共同义: REST 端点只踢一轮后台构建, 不碰私有实现
ensure_background_build = _kick_background


def index_status(store) -> dict:
    con = _connect(store)
    try:
        _ensure_schema(con)
        n_msg = con.execute("SELECT count(*) FROM msgs").fetchone()[0]
        n_sid = con.execute("SELECT count(*) FROM state").fetchone()[0]
        kind, _ = get_tokenizer()
        with _BG_LOCK:
            bg = dict(_BG)
        try:
            total = len(store.list_sessions())
        except Exception:
            total = None
        dbp = _db_path(store)
        return {"tokenizer": kind, "sessions_indexed": n_sid,
                "messages_indexed": n_msg, "sessions_total": total,
                "background": bg,
                "db_bytes": dbp.stat().st_size if dbp.exists() else 0}
    finally:
        con.close()


# --- 查询: 契约与 storage.search_sessions 一致 ---

def _match_expr(tokens: list[str], op: str) -> str:
    quoted = ['"' + t.replace('"', '""') + '"' for t in tokens]
    return f" {op} ".join(quoted)


_SENT_STOPS = "。！？!?；;\n"


def _snap_bounds(raw: str, start: int, end: int) -> tuple[int, int]:
    """窗口边缘向最近的句子边界吸附（±48 字符内找 。！？!?；;\n）,
    摘录不再切在半句话中间; 找不到边界保持原窗口。"""
    zone = raw[max(0, start - 48):start]
    k = max(zone.rfind(c) for c in _SENT_STOPS)
    if k >= 0:
        start = max(0, start - 48) + k + 1
    zone2 = raw[end:min(len(raw), end + 48)]
    k2 = min((zone2.find(c) for c in _SENT_STOPS if zone2.find(c) >= 0),
             default=-1)
    if k2 >= 0:
        end = end + k2 + 1
    return start, end


def _snippets(raw: str, tokens: list[str], alt_raw: str = "") -> list[str]:
    """在正文上取摘录: 命中词两侧各 SEARCH_CONTEXT 字符, 窗口向句子边界
    吸附, 压缩空白, … 起止——语义与 storage.search_sessions 对齐。
    正文没探到命中但 aux（工具I/O）命中时回落 alt_raw 出摘录——会话
    仍然召回, 只是这段摘录难免脏（已经是最不脏的取法）。"""
    limit = 3
    ctx = 60
    try:
        from aulos.storage import SessionStore
        limit = SessionStore.SEARCH_SNIPPET_LIMIT
        ctx = SessionStore.SEARCH_CONTEXT
    except Exception:
        pass
    probes = sorted({t.lower() for t in tokens}, key=len, reverse=True)
    out: list[str] = []
    for source in (raw, alt_raw):
        if not source:
            continue
        low = source.lower()
        pos = 0
        while len(out) < limit:
            hit = -1
            hitlen = 0
            for tk in probes:
                i = low.find(tk, pos)
                if i >= 0 and (hit < 0 or i < hit):
                    hit, hitlen = i, len(tk)
            if hit < 0:
                break
            s, e = _snap_bounds(source, max(0, hit - ctx),
                                min(len(source), hit + hitlen + ctx))
            snippet = " ".join(source[s:e].split())
            if s > 0:
                snippet = "…" + snippet
            if e < len(source):
                snippet += "…"
            if snippet not in out:
                out.append(snippet)
            pos = hit + max(hitlen, 1)
        if len(out) >= limit:
            break
    return out


_dt = None  # 延迟导入占位（避免模块顶部 import datetime 的噪音）


def _date_bounds(date_from: Optional[str],
                 date_to: Optional[str]) -> tuple[float, float]:
    """日期参数 → (lo_ns, hi_ns)。from 含起点, **to 含当天**（hi 取
    to 次日 00:00 的排他边界, 等价于"到 to 当天结束"——中文"到 X 日"
    的自然语义）; 非法格式抛 ValueError。"""
    import datetime as _dtmod
    lo = hi = None
    if date_from:
        lo = _dtmod.datetime.strptime(date_from, "%Y-%m-%d").timestamp() * 1e9
    if date_to:
        hi = (_dtmod.datetime.strptime(date_to, "%Y-%m-%d")
              + _dtmod.timedelta(days=1)).timestamp() * 1e9
    return (lo, hi)


def _apply_filters(results: dict[str, list[str]], store,
                   date_from: Optional[str], date_to: Optional[str],
                   offset: int, limit: Optional[int]) -> dict[str, list[str]]:
    """日期过滤 + 会话级翻页; bm25 排序不变。

    日期锚 = 会话消息自身的首/末条时间戳（索引时固化在 state 表）,
    不是文件 mtime——后台追加（摘要消化/续写）会把 mtime 推到与对话
    内容完全无关的日期上。语义取重叠: 会话区间与窗口相交即命中
    （跨窗口的长会话也算）。state 缺失时回退文件 mtime。"""
    bounds = None
    if date_from or date_to:
        bounds = _date_bounds(date_from, date_to)   # ValueError 上抛
    out: list[tuple[str, list[str]]] = []
    ts_map: dict[str, tuple[float, float]] = {}
    if bounds is not None:
        con = _connect(store)
        try:
            _ensure_schema(con)
            ts_map = {r[0]: (r[1], r[2]) for r in con.execute(
                "SELECT sid, first_ts, last_ts FROM state").fetchall()}
        finally:
            con.close()
    for sid, snips in results.items():
        if bounds is not None:
            lo, hi = bounds
            first_ts, last_ts = ts_map.get(sid, (0.0, 0.0))
            if not last_ts:   # state 缺失（增量未跑完）: 回退文件 mtime（同为 ns）
                try:
                    key = store.session_file_key(sid)
                    first_ts = last_ts = float(key[0]) if key else 0.0
                except Exception:
                    first_ts = last_ts = 0.0
            if lo is not None and last_ts < lo:
                continue
            if hi is not None and first_ts >= hi:
                continue
        out.append((sid, snips))
    if offset:
        out = out[offset:]
    if limit is not None:
        out = out[:limit]
    return dict(out)


def search_sessions_fts(store, query: str,
                        date_from: Optional[str] = None,
                        date_to: Optional[str] = None,
                        offset: int = 0,
                        limit: Optional[int] = None) -> dict[str, list[str]]:
    """FTS 查询入口。索引未就绪 → 回落 storage.search_sessions（旧行为）。

    过滤: date_from/date_to（YYYY-MM-DD, 锚 = 会话消息自身的首/末条时间,
    to 含当天）+ offset/limit 会话级翻页——先过滤后翻页, bm25 排序不变。
    过期检测: 对账全部会话文件 stat（253 个文件 ~几 ms）, 有变化踢后台
    增量, 当前查询先用已有索引（秒级新鲜度, 不阻塞）。"""
    q = (query or "").strip()
    if not q:
        return {}
    con = _connect(store)
    try:
        _ensure_schema(con)
        if _need_rebuild(con):
            reset_index(store)
            con.close()
            con = _connect(store)
            _ensure_schema(con)
        n = con.execute("SELECT count(*) FROM state").fetchone()[0]
        if n == 0:
            # 首次: 踢后台构建, 本查询按旧语义回答（行为无回退）
            _kick_background(store)
            return _apply_filters(store.search_sessions(q), store,
                                  date_from, date_to, offset, limit)
        # 过期对账（便宜: 纯 stat）
        try:
            sids = store.list_sessions()
            stale = 0
            for sid in sids:
                key = store.session_file_key(sid)
                row = con.execute(
                    "SELECT mtime_ns, size FROM state WHERE sid=?", (sid,)).fetchone()
                if key and (not row or row[0] != key[0] or row[1] != key[1]):
                    stale += 1
                    if stale >= 3:
                        break
            if stale:
                _kick_background(store)
        except Exception:
            pass
        tokens, phrases, words = _parse_query(q)
        if not tokens and not phrases:
            base = store.search_sessions(q)   # 1字CJK等无token场景: 旧行为兜底
            return _apply_filters(base, store, date_from, date_to, offset, limit)
        # 检索语义（2026-12-18 重构, 替换 AND→OR 两层——多词 AND 几乎必空,
        # 永远落到 OR 并集, 造成"三词查询 32 条 > 单词 20 条"的召回爆炸）:
        #   单层 OR + bm25(body=4, aux=1) 排序 + 词级过滤 + 双键排序。
        #   多词查询要求命中 ≥2 个不同查询词; 命中词数多者排前, bm25 决胜。
        #   引号短语 = FTS5 邻接匹配（body token 流按原文词序）。
        expr = None
        if phrases:
            expr = " AND ".join(_phrase_expr(p) for p in phrases)
            if tokens:
                expr = f"({expr}) AND ({_match_expr(tokens, 'OR')})"
        elif tokens:
            expr = _match_expr(tokens, "OR")
        probes = sorted({t.lower() for t in tokens}, key=len, reverse=True)
        try:
            rows = con.execute(
                "SELECT sid, raw, araw, aux, bm25(msgs, 4.0, 1.0) AS rnk "
                "FROM msgs WHERE msgs MATCH ? ORDER BY rnk LIMIT 400",
                (expr,)).fetchall()
        except sqlite3.OperationalError:
            rows = []
        best: dict[str, tuple[int, float, list[str]]] = {}
        for rank, (sid, raw, araw, aux, rnk) in enumerate(rows):
            hay = ((raw or "") + "\n" + (araw or "") + "\n" + (aux or "")).lower()
            # 词级命中数: 多词查询（≥2 词）至少要 2 词在场, 砍单泛词噪声
            wc = sum(1 for w in words if w.lower() in hay)
            if len(words) >= 2 and wc < 2:
                continue
            snips = _snippets(raw or "", tokens, alt_raw=(araw or "") or (aux or ""))
            if not snips:
                continue
            prev = best.get(sid)
            if prev is None or wc > prev[0]:
                best[sid] = (wc, float(rnk or rank), snips)
        ordered = sorted(best.items(), key=lambda kv: (-kv[1][0], kv[1][1]))
        results = {sid: snips for sid, (_, _, snips) in ordered}
        return _apply_filters(results, store, date_from, date_to, offset, limit)
    finally:
        con.close()


# --- agent 工具: session_search（与 browser_tools 同构） ---

_STORE_OVERRIDE = None


def set_store(store) -> None:
    """测试注入口。传 None 复位。"""
    global _STORE_OVERRIDE
    _STORE_OVERRIDE = store


def get_store():
    """CLI / Web / 测试三方共用的会话库解析: 注入 > server.store > 默认单例。"""
    if _STORE_OVERRIDE is not None:
        return _STORE_OVERRIDE
    try:
        from aulos import server
        store = getattr(server, "store", None)
        if store is not None:
            return store
    except Exception:
        pass
    from aulos.config import USER_DIR
    from aulos.storage import SessionStore
    return SessionStore(storage_dir=Path(USER_DIR) / "sessions")


def _fmt_session_label(store, sid: str) -> str:
    title = ""
    try:
        title = store.get_title(sid) or ""
    except Exception:
        title = ""
    date = sid[:8] if len(sid) >= 8 else sid
    return f"{date} {title} [{sid}]".strip()


def session_search_tool(params: dict, workdir: Optional[str] = None) -> str:
    """检索历史会话正文。同步做一轮小额增量（≤25 个会话）, 保证刚结束的
    会话立刻可搜; 首次全量构建走后台, 未就绪时如实告知。
    支持 from/to 日期过滤（锚 = 会话消息自身时间）与 offset 翻页。"""
    store = get_store()
    query = str(params.get("query") or "").strip()
    if not query:
        return "ERROR: query is required"
    limit = params.get("limit") or 8
    try:
        limit = max(1, min(20, int(limit)))
    except Exception:
        limit = 8
    offset = params.get("offset") or 0
    try:
        offset = max(0, int(offset))
    except Exception:
        offset = 0
    date_from = str(params.get("from") or "").strip() or None
    date_to = str(params.get("to") or "").strip() or None
    for label, v in (("from", date_from), ("to", date_to)):
        if v:
            try:
                _date_bounds(v, None if label == "from" else v)
            except ValueError:
                return f"ERROR: {label} must be YYYY-MM-DD, got {v!r}"
    try:
        reindex(store, max_sessions=25)
    except Exception:
        pass
    try:
        # offset 在 handler 侧切片: 需要知道 total 才能对越界给出诚实话术
        # （FTS 内部切片会丢掉 total, 越界时退化成误导性的"未命中"）
        results = search_sessions_fts(store, query, date_from=date_from,
                                      date_to=date_to)
    except ValueError as e:
        return f"ERROR: {e}"
    # 索引正在后台构建（首次/迁移/大量新会话）: 有界等待而不是把空结果
    # 丢给用户——构建完成即重查; 20s 仍未完成则如实告知稍后再试
    if not results:
        with _BG_LOCK:
            building = _BG.get("phase") == "building"
        if building:
            # _BG_LOCK 是普通 Lock 不可重入: 每次轮询单独加锁取快照,
            # 休眠在锁外——外层持锁再取内层会同线程死锁（已实测踩过）
            deadline = time.time() + 20
            while time.time() < deadline:
                time.sleep(0.5)
                with _BG_LOCK:
                    if _BG.get("phase") != "building":
                        break
            try:
                results = search_sessions_fts(store, query, date_from=date_from,
                                              date_to=date_to)
            except ValueError:
                results = {}
    total = len(results)
    page = dict(list(results.items())[offset:offset + limit])
    if not page:
        with _BG_LOCK:
            phase = _BG.get("phase")
        if phase == "building":
            return ("索引仍在后台构建（已等待 20 秒仍未完成）, 本次无命中"
                    "——稍后重试, 或用更具体的关键词。")
        if total and offset >= total:
            return (f"共 {total} 个会话命中, offset={offset} 超出范围"
                    f"（有效取值 0-{max(total - 1, 0)}）。"
                    f"减小 offset, 或收窄查询。查询: {query!r}")
        hint = ("范围内未命中（日期按会话消息时间计算, 去掉日期参数可全局重搜）。"
                if (date_from or date_to) else "换关键词重试; 中文建议 2 字以上。")
        return f"未命中。{hint}查询: {query!r}"
    lines: list[str] = []
    header = f"共 {total} 个会话命中"
    if offset:
        header += f"，本页为第 {offset + 1} 个起"
    lines.append(header + "（按相关性排序）:")
    for i, (sid, snips) in enumerate(page.items()):
        lines.append(f"## {offset + i + 1}. {_fmt_session_label(store, sid)}")
        for s in snips[:3]:
            lines.append(f"  - {s}")
    remain = total - offset - len(page)
    if remain > 0:
        lines.append(f"（还有 {remain} 个命中, 用 offset={offset + len(page)} 翻页）")
    with _BG_LOCK:
        phase = _BG.get("phase")
        built = _BG.get("built") or 0
    if phase == "building":
        detail = f"已处理 {built} 个会话, " if built else ""
        lines.append(f"（后台增量构建中, {detail}部分结果可能暂缺）")
    return _NL.join(lines)


SESSION_SEARCH_SPEC = {
    "name": "session_search",
    "description": (
        "Full-text search across past session transcripts (local SQLite "
        "FTS5 index, Chinese & English). Use it to recall earlier "
        "discussions, decisions, bug fixes or user preferences before "
        "redoing work. Matches conversation prose first (tool input/output "
        "is searchable but ranked lower); session summaries are indexed "
        "too. Returns matching sessions with excerpts. Read-only."),
    "input_schema": {
        "type": "object",
        "properties": {
            "query": {"type": "string",
                      "description": "Keywords, e.g. '遮罩 z-index' or 'syncRangeFill'"},
            "limit": {"type": "integer",
                      "description": "Max sessions to return, 1-20, default 8"},
            "from": {"type": "string",
                     "description": "Only conversations overlapping on/after "
                                    "this date, YYYY-MM-DD (optional)"},
            "to": {"type": "string",
                   "description": "Only conversations overlapping on or before "
                                  "this date (inclusive), YYYY-MM-DD (optional)"},
            "offset": {"type": "integer",
                       "description": "Skip first N matches to page through "
                                      "results, default 0"},
        },
        "required": ["query"],
    },
}

SEARCH_TOOL_SPECS = [SESSION_SEARCH_SPEC]


def register_search_tools(registry):
    """链式注册（对齐 register_browser_tools）。"""
    return registry.register(name="session_search", handler=session_search_tool)