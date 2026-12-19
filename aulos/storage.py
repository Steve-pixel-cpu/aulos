import json
import hashlib
import os
import threading
import time
import uuid
from collections import deque
from typing import Literal, List, Optional
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, ValidationError

from aulos.fsatomic import atomic_write_text, read_text_with_retry
from aulos.models import Message, TextContentBlock


class StorageEntry(BaseModel):
    uuid: str
    parent_uuid: Optional[str] = None
    message: dict  # Message.model_dump() 的结果
    timestamp: str


class TitleRecord(BaseModel):
    """命名记录: 与消息条目并存于同一 JSONL, 不进消息链。追加式改名:
    同一会话可有多条 title 记录, 展示永远取最新一条。"""
    type: Literal["title"] = "title"
    title: str
    timestamp: str


class WorkdirRecord(BaseModel):
    """工作目录记录: 会话所属"项目"。与 title 同一套追加式设计, 取最新一条。
    workdir=None 表示"清除归属"(解除会话与项目的绑定), 旧目录记录保留在文件里。"""
    type: Literal["workdir"] = "workdir"
    workdir: Optional[str] = None
    timestamp: str


class PermissionModeRecord(BaseModel):
    """权限模式记录: 会话级隔离的持久化。追加式取最新一条;
    没有记录的会话回落全局默认（app_state）。
    mode 是基础权限模式名（MODE_TO_NAME 的值）; plan 是计划开关,
    与基础模式独立叠加。旧记录（引入 plan 字段之前）缺 plan → False;
    旧数据里 mode="plan"/"read-only" 的读取时归一为 ("prompt", True)——
    见 get_permission_mode。"""
    type: Literal["permission_mode"] = "permission_mode"
    mode: str
    plan: bool = False
    timestamp: str


class ModelRecord(BaseModel):
    """会话模型记录: 会话级模型选择的持久化。追加式取最新一条;
    没有记录的会话跟随全局 active 模型。model_id=None 表示"清除覆盖"
    （回到跟随全局）, 旧记录保留在文件里。"""
    type: Literal["model"] = "model"
    provider_id: Optional[str] = None
    model_id: Optional[str] = None
    timestamp: str


class ArchiveRecord(BaseModel):
    """会话归档记录: 追加式（同 title/workdir）, 取最新一条为准。
    archived=True 进归档视图, False 恢复主列表。不挪文件、不动消息链——
    列表视图层面的"眼不见", 恢复/搜索/历史回放零感知。"""
    type: Literal["archive"] = "archive"
    archived: bool
    timestamp: str


class PinRecord(BaseModel):
    """会话置顶记录: 追加式（同 archive）, 取最新一条为准。
    pinned=True 在侧栏列表置顶显示, False 取消置顶。不挪文件、不动消息链。"""
    type: Literal["pin"] = "pin"
    pinned: bool
    timestamp: str


class SessionMemoryRecord(BaseModel):
    """Session Memory（三层压缩中间层的滚动摘要）记录: 后台消化每合并
    一步追加一条, 恢复时取最新。last_sha = 第 digested-1 条消息内容的
    稳定哈希——恢复时校验消息链对齐（repair/中断修补可能改变消息数,
    错位的摘要宁可弃用: 覆盖不全回落现场摘要, 不劣于没有持久化）。"""
    type: Literal["session_memory"] = "session_memory"
    summary: str
    digested: int
    last_sha: str = ""
    timestamp: str


class SubagentStreamRecord(BaseModel):
    """子代理流持久化: worker 的线级事件(user_message prompt/思考/正文/
    工具)经事件镜像落盘, 会话回放时据此原样重建子代理面板, 替代 manifest
    摘要回填。追加式: 同一 agent_id 可有多条记录(工具事件为分界分批冲刷),
    读取侧按 agent_id 聚合、后者续接前者。events 为前端 onSubagentEvent
    消费的事件数组(Wire 事件原样), ok/err 终态随最后一批落盘。"""
    type: Literal["subagent_stream"] = "subagent_stream"
    agent_id: str
    events: list[dict] = []
    ok: Optional[bool] = None       # 终态: True 完成 / False 出错 / None 未完(续)
    duration_s: Optional[float] = None
    timestamp: str


class SessionStore:

    # 进程内互斥: 大记录(几十 KB 的工具结果)经缓冲写入可能拆成多次
    # write() 系统调用, 并发线程交错时另一条记录的半截插进中间——
    # JSONL 出现"一行撕成多行"的结构性损坏(20260925-022538 实测)。
    _append_lock = threading.Lock()

    # 全文搜索: 每会话摘录上限; 摘录前后上下文宽度。量级考虑:
    # 会话列表一屏放得下, 没必要做分页; 摘录太长反而淹没关键词。
    SEARCH_SNIPPET_LIMIT = 3
    SEARCH_CONTEXT = 60

    def __init__(self, storage_dir: Path):
        self._storage_dir = storage_dir
        # 全文搜索的可搜文本缓存: (mtime_ns, size) -> 拼接后的正文。
        # 文件追加(新消息)必改 mtime/size, 缓存自然失效; 进程重启清零,
        # 无持久化——派生数据不落盘, 永不与 JSONL 失同步。
        self._search_text_cache: dict[Path, tuple[int, int, str]] = {}
        # 会话列表元数据缓存: session_id -> ((mtime_ns, size), 内容指纹, meta)。
        # 同一套失效哲学, 供 get_session_meta 单遍读盘用。
        # 20261215: 增加磁盘持久化（首屏 /api/sessions 250+ 会话冷启动读
        # 184MB JSONL 约 2.6s）——进程重启后 key 仍匹配的会话直接复用,
        # 只有追加过/被重写的会话重算; mtime_ns+size 变了自然失效, 不会
        # 与 JSONL 失同步。
        # 20261220: 增加首尾片段指纹。搬机器/复制目录后 mtime 会变但内容
        # 未变, 指纹兜底命中并把新 mtime 写回缓存; 只在 mtime 失配时读首尾
        # 各 4KB, 正常缓存命中路径零额外读盘。
        self._meta_cache: dict[str, tuple[tuple[int, int], Optional[str], dict]] = {}
        self._meta_cache_path = storage_dir / ".session-meta-cache.json"
        self._meta_cache_loaded = False
        self._meta_cache_dirty = False
        self._meta_cache_lock = threading.RLock()   # RLock: 载入/写入可能被同一线程重入
        # 渐进式首屏扫描: 后台线程按 mtime 倒序逐会话填充元数据缓存,
        # 部分响应只读已就绪缓存, 不阻塞整个会话库解析。
        self._meta_scan_cond = threading.Condition()
        self._meta_scan_thread: Optional[threading.Thread] = None
        self._meta_scan_pending: deque[str] = deque()
        self._meta_scan_seen: set[str] = set()
        self._meta_scan_active = False
        self._meta_scan_generation = 0
        self._meta_scan_progress_tick = 0
        self.initial_meta_scan_done = threading.Event()

    def _load_meta_cache(self) -> None:
        """惰性载入持久化元数据缓存; 缺文件/损坏/版本不符一律当没有。"""
        with self._meta_cache_lock:
            if self._meta_cache_loaded:
                return
            self._meta_cache_loaded = True
        try:
            raw = read_text_with_retry(self._meta_cache_path)
            data = json.loads(raw)
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        version = data.get("version")
        entries = data.get("entries")
        if version not in (1, 2) or not isinstance(entries, dict):
            return
        loaded: dict[str, tuple[tuple[int, int], Optional[str], dict]] = {}
        for sid, item in entries.items():
            try:
                if not isinstance(item, dict):
                    continue
                key, meta = item["key"], item["meta"]
                if (not isinstance(key, list) or len(key) != 2
                        or not isinstance(meta, dict)):
                    continue
                fp = item.get("fp") if version == 2 else None
                if fp is not None and not isinstance(fp, str):
                    fp = None
                loaded[str(sid)] = ((int(key[0]), int(key[1])), fp, meta)
            except (KeyError, TypeError, ValueError):
                continue
        with self._meta_cache_lock:
            # 已有条目优先（载入期间别的线程可能刚算过, 以更新者为准）
            for sid, value in loaded.items():
                self._meta_cache.setdefault(sid, value)

    def flush_meta_cache(self) -> None:
        """把重算过的会话元数据原子落盘（/api/sessions 结束后调用一次）。"""
        with self._meta_cache_lock:
            if not self._meta_cache_dirty:
                return
            data = {
                "version": 2,
                "entries": {
                    sid: {"key": [key[0], key[1]], "fp": fp, "meta": meta}
                    for sid, (key, fp, meta) in self._meta_cache.items()
                },
            }
            text = json.dumps(data, ensure_ascii=False)
            self._meta_cache_dirty = False
        try:
            self._meta_cache_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(self._meta_cache_path, text)
        except OSError:
            pass   # 缓存写失败只是下次启动慢一点, 不影响主流程

    def _write_entry_payload(self, path: Path, entry) -> None:
        """真正落盘的一段追加（调用方须已持有 _append_lock）。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        data = entry.model_dump() if isinstance(entry, BaseModel) else entry
        text = json.dumps(data, ensure_ascii=False)
        payload = (text.encode("utf-8", errors="surrogatepass")
                   .decode("utf-8", errors="replace")
                   .encode("utf-8") + b"\n")
        with open(path, "ab") as f:
            f.write(payload)

    def _append_entry(self, path: Path, entry):
        """追加一条 JSONL 记录。entry 是已 dump 的 dict 或 pydantic 模型。

        整条记录序列化成一段 bytes 后**单次** write 追加: json.dumps 的
        输出不可能含裸换行(字符串内控制字符一律转义), 单次写入再配合
        O_APPEND 语义, 记录要么整行落下要么不落, 不会被别的并发写半路
        撕开。代理字符(上游 errors="surrogateescape" 之类漏进来的)在
        编码时就地转 U+FFFD, 保证 utf-8 编码永不抛错、永不吐裸字节。"""
        with self._append_lock:
            self._write_entry_payload(path, entry)

    def _invalidate_meta_cache(self, session_id: str) -> None:
        with self._meta_cache_lock:
            if self._meta_cache.pop(session_id, None) is not None:
                self._meta_cache_dirty = True

    def _append_meta_record(self, session_id: str, record, changes: dict) -> None:
        """追加元数据记录并同步刷新内存元数据缓存。

        列表渐进扫描期间, 列表接口自己会回填标题/归档等（追加记录改
        mtime/size）。如果不同步缓存, 下一次 peek 会因 key 失配短暂看不到
        这个会话（闪烁）。仅当写前缓存项与旧文件完全对齐且字段完整时才
        打补丁; 若写前文件已发生外部追加（缓存本就过期）, 直接丢弃缓存
        让下次扫描按完整文件重算（避免把旧 count 等字段打上新 key）。"""
        path = self._session_path(session_id)
        with self._append_lock:
            try:
                st0 = path.stat()
                pre_key = (st0.st_mtime_ns, st0.st_size)
            except OSError:
                pre_key = None
            self._write_entry_payload(path, record)
            try:
                st = path.stat()
                new_key = (st.st_mtime_ns, st.st_size)
            except OSError:
                new_key = None
            fp = (self._meta_fingerprint(path, new_key[1])
                  if new_key is not None else None)
            with self._meta_cache_lock:
                entry = self._meta_cache.get(session_id)
                if entry is None:
                    return
                if (new_key is not None and pre_key is not None
                        and entry[0] == pre_key
                        and self._meta_cache_complete(entry[2])):
                    meta = dict(entry[2])
                    meta.update(changes)
                    self._meta_cache[session_id] = (new_key, fp, meta)
                    self._meta_cache_dirty = True
                elif entry[0] != new_key:
                    # 写前缓存已过期/不完整: 不能补丁, 丢弃让下次重算
                    self._meta_cache.pop(session_id, None)
                    self._meta_cache_dirty = True

    def save_message(self, session_id: str, message: Message, parent_uuid: Optional[str]) -> str:
        file_path = self._session_path(session_id)
        msg = message.model_dump()
        curr_id = str(uuid.uuid4())
        entry = StorageEntry(
            uuid=curr_id,
            parent_uuid=parent_uuid,
            message=msg,
            timestamp=datetime.now(timezone.utc).isoformat()
        ).model_dump()
        self._append_entry(file_path, entry)
        # 写时索引: 落盘后同步补进 FTS（追加后立即可查——压缩归档的内容
        # 靠它找回, 时序是本钩子的存在理由）。best-effort: 索引故障只打
        # WARN, 绝不阻断持久化主路径; 失败时对账键落后, 后台 reindex 自愈。
        try:
            from aulos.search_index import index_message  # 延迟导入: 解模块环
            index_message(self, session_id, message, entry["timestamp"])
        except Exception as e:
            print(f"[WARN] live search index failed: {e}")
        return curr_id

    # 注: 曾有 rewrite_session(压缩后重写整个会话文件)。压缩已改为
    # "给模型的请求期视图"(runtime._model_view), 历史不再被改写,
    # 存储永远只追加, 该函数随之退役。

    def load_session(self, session_id:str) -> tuple[list[Message], Optional[str]]:
        file_path = self._session_path(session_id)
        result : list[Message] = []
        entries = [e for e in self._read_entries(file_path)
                   if isinstance(e, StorageEntry)]
        if not entries:
            return result, None
        chain = self._rebuild_chain(entries)
        for entry in chain:
            result.append(Message.model_validate(entry.message))

        last_uuid = chain[-1].uuid

        return result, last_uuid

    def load_session_detail(self, session_id: str) -> tuple[list[tuple[Message, str]], Optional[str]]:
        """与 load_session 相同的消息链, 但逐条携带落盘 timestamp。
        供历史回放场景（如 minimap 快速定位）展示相对时间, 不影响
        请求构造链路——后者继续用 load_session。"""
        file_path = self._session_path(session_id)
        entries = [e for e in self._read_entries(file_path)
                   if isinstance(e, StorageEntry)]
        if not entries:
            return [], None
        chain = self._rebuild_chain(entries)
        detail = [(Message.model_validate(entry.message), entry.timestamp)
                  for entry in chain]
        return detail, chain[-1].uuid

    def list_sessions(self) -> list[str]:
        """列出所有会话 ID。"""
        if not self._storage_dir.exists():
            return []
        return sorted(
            p.stem for p in self._storage_dir.glob("*.jsonl")
        )

    def session_mtime(self, session_id: str) -> float:
        """会话文件最后写入时间（epoch 秒）; 未落盘返回 0。
        归档视图「更新时间」排序用——追加式写入必改 mtime。"""
        p = self._session_path(session_id)
        try:
            return p.stat().st_mtime
        except OSError:
            return 0.0

    # --- 索引器接口（search_index 用; 与 _search_text_cache 共享缓存） ---

    @property
    def storage_dir(self) -> Path:
        """会话 JSONL 目录（索引库等派生数据按此定位, 测试随之隔离）。"""
        return self._storage_dir

    def session_search_text(self, session_id: str) -> str:
        """会话可搜正文（供倒排索引构建; 复用线性扫描的 mtime 缓存）。"""
        return self._session_search_text(self._session_path(session_id))

    def session_file_key(self, session_id: str) -> Optional[tuple[int, int]]:
        """会话文件的 (mtime_ns, size) 对账键; 文件不存在返回 None。
        追加式写入必改 mtime/size → 增量索引据此识别变更。"""
        try:
            st = self._session_path(session_id).stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def session_index_parts(self, session_id: str) -> tuple[str, str, float, float]:
        """(正文, 工具I/O, 首条消息ts, 末条消息ts), 供 FTS 索引。
        ts 为 epoch 秒——日期过滤的锚点。用消息自身的 timestamp 而非文件
        mtime: 后台进程（session_memory 消化/compact/恢复续写）会在会话
        结束数天后追加文件, mtime 被推到完全无关的日期上（2026-12-18
        实测: from+to 组合三种坏法全部源于此）。"""
        parts_t: list[str] = []
        parts_a: list[str] = []
        first_ts: Optional[float] = None
        last_ts: Optional[float] = None
        for entry in self._read_entries(self._session_path(session_id)):
            if not isinstance(entry, StorageEntry):
                continue
            try:
                msg = Message.model_validate(entry.message)
            except ValidationError:
                continue
            if entry.timestamp:
                try:
                    ts = datetime.fromisoformat(entry.timestamp).timestamp()
                    if first_ts is None:
                        first_ts = ts
                    if last_ts is None or ts > last_ts:
                        last_ts = ts
                except ValueError:
                    pass
            for block in msg.content:
                if isinstance(block, TextContentBlock):
                    parts_t.append(block.text)
                elif block.type == "tool_use":
                    parts_a.append(str(getattr(block, "input", "") or ""))
                elif block.type == "tool_result":
                    parts_a.append(str(getattr(block, "output", "") or ""))
                elif block.type == "file":
                    parts_t.append(f"{block.name} {block.text}")
        return ("\n".join(parts_t), "\n".join(parts_a),
                first_ts or 0.0, last_ts or 0.0)

    def session_summary_text(self, session_id: str) -> str:
        """最近一条 Session Memory 摘要（无记录/空返回 ""）。
        不做恢复时的消息链对齐校验——索引用途只要"这会话聊过什么"的
        浓缩文本, 摘要哪怕轻微错位也远比没有干净。"""
        latest = ""
        for entry in self._read_entries(self._session_path(session_id)):
            if isinstance(entry, SessionMemoryRecord) and entry.summary:
                latest = entry.summary
        return latest

    def delete_session(self, session_id: str) -> None:
        """删除会话（消息 + 命名记录同在一个 JSONL，删文件即可）。文件不存在抛 KeyError。"""
        file_path = self._session_path(session_id)
        if not file_path.exists():
            raise KeyError(session_id)
        file_path.unlink()
        self._invalidate_meta_cache(session_id)

    # --- 子代理流持久化 (2026-10-21) ---
    # 单会话子代理流的总字节预算: 超限重写丢弃最老的整条流(以 agent
    # 为粒度, 不撕裂单条流)。量级: delta 已在 sink 侧合并, 单代理流
    # 通常 10~100KB; 2MB ≈ 数十个完整子代理会话, 深挖型长会话也够用。
    SUBAGENT_STREAM_BUDGET = 2 * 1024 * 1024

    def append_subagent_stream(self, session_id: str, agent_id: str,
                               events: list[dict],
                               ok: Optional[bool] = None,
                               duration_s: Optional[float] = None) -> None:
        """追加一段子代理流事件（一批 = 一条记录）。写入前做字节预算:
        超限时重写会话文件, 丢最老的整条流记录, 保住预算内最新内容。
        消息链(StorageEntry)与其余记录类型原样保留, 不受清理影响。"""
        path = self._session_path(session_id)
        self._append_entry(path, SubagentStreamRecord(
            agent_id=agent_id, events=events, ok=ok,
            duration_s=duration_s,
            timestamp=datetime.now(timezone.utc).isoformat(),
        ))
        self._enforce_stream_budget(session_id)

    def _enforce_stream_budget(self, session_id: str) -> None:
        """字节预算: 会话文件里 subagent_stream 记录总量超预算时, 从最老
        的整条流开始丢弃, 直到回到预算内。重写在 _append_lock 内进行,
        与追加互斥; 先写临时文件再原子替换, 半途崩溃不损原文件。"""
        path = self._session_path(session_id)
        try:
            size = path.stat().st_size
        except OSError:
            return
        if size <= self.SUBAGENT_STREAM_BUDGET:
            return
        with self._append_lock:
            # 重新读全文件(含锁外新追加的), 按行分拣
            text = read_text_with_retry(path)
            lines = text.split("\n")
            kept: list[str] = []
            stream_lines: list[str] = []   # (json_text, approx_bytes) 有序
            approx: list[int] = []
            for line in lines:
                if not line.strip():
                    continue
                if '"subagent_stream"' in line[:60]:
                    stream_lines.append(line)
                    approx.append(len(line.encode("utf-8")) + 1)
                else:
                    kept.append(line)
            # 非流记录本体也可能超预算(工具结果大头): 流全丢也救不了时
            # 不做无谓重写(丢光流后仍超限, 说明主体是消息, 不归这里管)
            total = sum(approx)
            i = 0
            while total > self.SUBAGENT_STREAM_BUDGET and i < len(stream_lines):
                total -= approx[i]
                i += 1
            if i == 0:
                return   # 流记录总量本就未超限: 超的是消息本体, 放弃
            # i 之前的流整条丢弃
            new_lines = kept + stream_lines[i:]
            # 注意: kept 与流的原相对顺序被打乱(流统一挪到尾部)。所有
            # 读者都按"消息链 + 类型记录"分流, 不依赖行序, 安全。
            tmp = path.with_suffix(".jsonl.tmp")
            tmp.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
            os.replace(tmp, path)
        self._invalidate_meta_cache(session_id)

    def get_subagent_streams(self, session_id: str) -> dict[str, dict]:
        """读取会话的全部子代理流, 聚合为 agent_id -> {
        events: [...合并后...], ok: bool|None, duration_s } 。
        同一 agent 多条记录按文件序续接; 旧会话无流记录返回空 dict。"""
        file_path = self._session_path(session_id)
        out: dict[str, dict] = {}
        for e in self._read_entries(file_path):
            if not isinstance(e, SubagentStreamRecord):
                continue
            agg = out.setdefault(e.agent_id,
                                 {"events": [], "ok": None, "duration_s": None})
            agg["events"].extend(e.events or [])
            if e.ok is not None:
                agg["ok"] = e.ok
            if e.duration_s is not None:
                agg["duration_s"] = e.duration_s
        return out

    def prune_subagent_streams(self, session_id: str,
                               retention_days: int) -> bool:
        """按保留期清理: 会话文件最老记录时间距今超期时, 剔除该会话全部
        subagent_stream 记录(以会话为粒度——流只为回放服务, 半新半旧的
        会话留一半流没有消费场景)。返回是否发生重写。

        走元数据缓存的轻量扫描结果（_oldest_stream_ts）判断, 不再为裁剪
        一次性整库 Pydantic 解析所有消息条目。"""
        import time as _time
        path = self._session_path(session_id)
        if not path.exists():
            return False
        # 元数据缓存缺失时轻量扫描一遍（仍不触碰 _read_entries）
        meta = self._get_session_meta_raw(session_id)
        oldest = meta.get("_oldest_stream_ts")
        if not oldest:
            return False
        try:
            ts = datetime.fromisoformat(oldest)
            age_days = (_time.time() - ts.timestamp()) / 86400
        except (ValueError, TypeError):
            return False
        if age_days <= retention_days:
            return False
        with self._append_lock:
            text = read_text_with_retry(path)
            kept = [ln for ln in text.split("\n")
                    if ln.strip() and '"subagent_stream"' not in ln[:60]]
            tmp = path.with_suffix(".jsonl.tmp")
            tmp.write_text("\n".join(kept) + "\n", encoding="utf-8")
            os.replace(tmp, path)
        self._invalidate_meta_cache(session_id)
        return True
        # 注: 不手动清 _meta_cache——重写必改 (mtime_ns, size), 缓存键
        # 自然失配, get_meta 下次自动重算。与按预算裁剪路径同一哲学。

    # --- 会话命名 (prompt_dev/session_title.md) ---
    # 存储方案: 标题作为独立记录类型与消息条目共存于同一 JSONL 文件。
    # 改名 = 追加一条新 title 记录, 旧记录保留——追加式哲学不被破坏,
    # 消息链(parent_uuid)完全不受影响, _read_entries 按字段校验会
    # 自动跳过 title 行, load_session 行为不变。

    def set_title(self, session_id: str, title: str) -> None:
        """追加一条命名记录。改名不删旧记录, 展示层取最新。"""
        record = TitleRecord(
            title=title,
            timestamp=datetime.now(timezone.utc).isoformat(),
        )
        self._append_meta_record(session_id, record, {"title": title})

    def archive_session(self, session_id: str, archived: bool) -> None:
        """追加一条归档记录（归档/恢复共用, 展示层取最新）。
        不挪文件、不动消息链——恢复/搜索/历史回放零感知。"""
        record = ArchiveRecord(
            archived=bool(archived),
            timestamp=datetime.now(timezone.utc).isoformat(),
        )
        self._append_meta_record(session_id, record,
                                 {"archived": bool(archived)})

    def pin_session(self, session_id: str, pinned: bool) -> None:
        """追加一条置顶记录（置顶/取消共用, 展示层取最新）。
        不挪文件、不动消息链——仅列表排序层面的提升。"""
        record = PinRecord(
            pinned=bool(pinned),
            timestamp=datetime.now(timezone.utc).isoformat(),
        )
        self._append_meta_record(session_id, record,
                                 {"pinned": bool(pinned)})

    @staticmethod
    def _message_sha(message: Message) -> str:
        """消息内容的稳定哈希（sort_keys 保证跨进程/跨次 dump 一致）。"""
        payload = json.dumps(message.model_dump(), ensure_ascii=False,
                             sort_keys=True)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def save_session_memory(self, session_id: str, summary: str,
                            digested: int, messages: List[Message]) -> None:
        """追加一条 Session Memory 记录（后台消化每合并一步调用一次）。
        last_sha 取第 digested-1 条消息的哈希供恢复时校验对齐; digested
        越界时不记 sha（恢复时的在界校验必然弃用, 等价于没有持久化）。"""
        last_sha = (self._message_sha(messages[digested - 1])
                    if 0 < digested <= len(messages) else "")
        record = SessionMemoryRecord(
            summary=summary, digested=digested, last_sha=last_sha,
            timestamp=datetime.now(timezone.utc).isoformat(),
        )
        self._append_entry(self._session_path(session_id), record)

    def load_session_memory(self, session_id: str,
                            messages: List[Message]) -> Optional[tuple[str, int]]:
        """返回 (summary, digested) 或 None。恢复校验三连: 有记录且非空、
        digested 在界、尾部消息哈希一致——消息链被修补/改写过就视为摘要
        错位, 宁可弃用（回落现场摘要, 行为不劣于没有持久化）。"""
        latest: Optional[SessionMemoryRecord] = None
        for entry in self._read_entries(self._session_path(session_id)):
            if isinstance(entry, SessionMemoryRecord):
                latest = entry
        if latest is None or not latest.summary:
            return None
        if not 0 < latest.digested <= len(messages):
            return None
        if self._message_sha(messages[latest.digested - 1]) != latest.last_sha:
            return None
        return latest.summary, latest.digested

    def count_messages(self, session_id: str) -> int:
        """会话消息数（活跃链长度）。无记录/空会话返回 0。"""
        entries = [e for e in self._read_entries(self._session_path(session_id))
                   if isinstance(e, StorageEntry)]
        if not entries:
            return 0
        return len(self._rebuild_chain(entries))

    def get_title(self, session_id: str) -> Optional[str]:
        """返回会话名; 没有命名记录返回 None（旧会话 → 展示"(未命名)"）。"""
        entries = self._read_entries(self._session_path(session_id))
        latest: Optional[str] = None
        for entry in entries:
            if isinstance(entry, TitleRecord):
                latest = entry.title
        return latest

    def set_workdir(self, session_id: str, workdir: str) -> None:
        """追加一条工作目录记录（会话的项目目录）。"""
        record = WorkdirRecord(
            workdir=workdir,
            timestamp=datetime.now(timezone.utc).isoformat(),
        )
        self._append_meta_record(session_id, record, {"workdir": workdir})

    def get_workdir(self, session_id: str) -> Optional[str]:
        """返回会话工作目录; 没有记录返回 None（工具回退到服务进程 cwd）。"""
        entries = self._read_entries(self._session_path(session_id))
        latest: Optional[str] = None
        for entry in entries:
            if isinstance(entry, WorkdirRecord):
                latest = entry.workdir
        return latest

    def set_permission_mode(self, session_id: str, mode: str,
                            plan: bool = False) -> None:
        """追加一条权限模式记录（会话级隔离的持久化）。mode 为基础权限
        模式名（MODE_TO_NAME 的值）; plan 为计划开关。非法值由调用方校验。"""
        record = PermissionModeRecord(
            mode=mode,
            plan=bool(plan),
            timestamp=datetime.now(timezone.utc).isoformat(),
        )
        norm_mode, norm_plan = mode, bool(plan)
        if norm_mode in ("plan", "read-only"):
            norm_mode, norm_plan = "prompt", True
        self._append_meta_record(session_id, record,
                                 {"mode": norm_mode, "plan": norm_plan})

    def get_permission_mode(self, session_id: str) -> tuple:
        """返回 (基础权限模式名, 计划开关); 没有记录返回 (None, False)
        （调用方回落全局默认）。旧数据归一在此单一收口:
        mode="plan"/"read-only"（只读模式时代的记录——当时计划是并列
        模式）→ ("prompt", True): 基础模式回落 prompt, 计划开关保持开。"""
        entries = self._read_entries(self._session_path(session_id))
        latest: Optional[PermissionModeRecord] = None
        for entry in entries:
            if isinstance(entry, PermissionModeRecord):
                latest = entry
        if latest is None:
            return None, False
        if latest.mode in ("plan", "read-only"):
            return "prompt", True
        return latest.mode, bool(latest.plan)

    def set_model(self, session_id: str, provider_id: Optional[str],
                  model_id: Optional[str]) -> None:
        """追加一条会话模型记录。model_id=None 表示清除覆盖（跟随全局）。"""
        record = ModelRecord(
            provider_id=provider_id,
            model_id=model_id,
            timestamp=datetime.now(timezone.utc).isoformat(),
        )
        self._append_meta_record(session_id, record, {
            "provider_id": provider_id, "model_id": model_id,
            "_has_model_record": True,
        })

    def get_model(self, session_id: str) -> tuple[Optional[str], Optional[str]]:
        """返回会话模型 (provider_id, model_id); 没有记录返回 (None, None)
        （调用方回落全局 active）。"""
        entries = self._read_entries(self._session_path(session_id))
        latest: Optional[ModelRecord] = None
        for entry in entries:
            if isinstance(entry, ModelRecord):
                latest = entry
        if latest is None:
            return (None, None)
        return (latest.provider_id, latest.model_id)

    @staticmethod
    def _empty_meta() -> dict:
        return {"title": None, "count": 0, "workdir": None, "mode": None,
                "plan": False, "provider_id": None, "model_id": None,
                "first_user_text": None, "archived": False, "pinned": False}

    @staticmethod
    def _public_meta(meta: dict) -> dict:
        """返回给调用方的元数据: 去掉 _ 开头的内部缓存字段（是否已有模型
        记录 / 子代理流最老时间等, 只供缓存与启动维护复用）。"""
        return {k: v for k, v in meta.items() if not k.startswith("_")}

    @staticmethod
    def _meta_cache_complete(meta: dict) -> bool:
        """v2 缓存字段完整性: v1 旧缓存缺 _has_model_record/_oldest_stream_ts,
        不能当有效记录复用（否则启动回填/流裁剪会误判无记录）。"""
        return "_has_model_record" in meta and "_oldest_stream_ts" in meta

    @classmethod
    def _meta_fingerprint(cls, file_path: Path, size: int) -> Optional[str]:
        """会话内容指纹: size + 首 4KB + 尾 4KB 的 SHA-256。仅用于
        mtime 变化（复制/搬机器/还原）时的兜底命中; 读取失败返回 None。"""
        try:
            h = hashlib.sha256()
            h.update(str(size).encode("ascii"))
            with open(file_path, "rb") as f:
                h.update(f.read(cls._META_FP_EDGE))
                if size > cls._META_FP_EDGE:
                    f.seek(max(0, size - cls._META_FP_EDGE))
                    h.update(f.read(cls._META_FP_EDGE))
            return h.hexdigest()
        except OSError:
            return None

    _META_FP_EDGE = 4096

    def _scan_session_meta(self, file_path: Path) -> dict:
        """轻量冷扫描: 直接 json.loads 每行并按 dict 读取元数据, 消息条目
        只做与 StorageEntry 等价的必要字段校验 + 活跃链摘要, 不再为每条
        消息构造 Pydantic Message/嵌套模型（大库首装的主要耗时来源）。

        字段语义与 _read_entries + getter 逐一对齐; 额外记录两个内部字段
        供缓存复用: _has_model_record（区分无记录与清空覆盖）与
        _oldest_stream_ts（按保留期裁剪子代理流时免整库 Pydantic 解析）。
        """
        title: Optional[str] = None
        workdir: Optional[str] = None
        mode: Optional[str] = None
        plan = False
        provider_id: Optional[str] = None
        model_id: Optional[str] = None
        has_model_record = False
        archived = False
        pinned = False
        oldest_stream_ts: Optional[str] = None
        last_activity: float = 0.0
        # (uuid, parent_uuid, role, 首条用户文本候选)
        msg_entries: list[tuple[str, Optional[str], object, Optional[str]]] = []

        try:
            text = read_text_with_retry(file_path)
        except OSError:
            return self._empty_meta()
        for line_no, line in enumerate(text.split("\n"), 1):
            if line.strip() == "":
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError as e:
                print(f"[WARN] line {line_no}: JSON 解析失败 - {e}")
                continue
            if not isinstance(data, dict):
                continue
            rtype = data.get("type")
            try:
                if rtype == "title":
                    title = TitleRecord.model_validate(data).title
                elif rtype == "workdir":
                    workdir = WorkdirRecord.model_validate(data).workdir
                elif rtype == "permission_mode":
                    rec = PermissionModeRecord.model_validate(data)
                    mode, plan = rec.mode, bool(rec.plan)
                elif rtype == "model":
                    rec = ModelRecord.model_validate(data)
                    provider_id, model_id = rec.provider_id, rec.model_id
                    has_model_record = True
                elif rtype == "archive":
                    archived = bool(ArchiveRecord.model_validate(data).archived)
                elif rtype == "pin":
                    pinned = bool(PinRecord.model_validate(data).pinned)
                elif rtype == "session_memory":
                    # 列表元数据不需要摘要正文; 损坏记录老实现也只是跳过
                    continue
                elif rtype == "subagent_stream":
                    if oldest_stream_ts is None:
                        rec = SubagentStreamRecord.model_validate(data)
                        oldest_stream_ts = rec.timestamp
                    continue
                else:
                    # StorageEntry 等价校验: uuid/timestamp 为 str;
                    # parent_uuid 可缺省或 None/str; message 必须是 dict。
                    # 注意 Pydantic 不校验 message 内部结构, 这里同样保持。
                    uid = data.get("uuid")
                    parent = data.get("parent_uuid")
                    message = data.get("message")
                    ts_val = data.get("timestamp")
                    if (not isinstance(uid, str)
                            or not isinstance(message, dict)
                            or not isinstance(ts_val, str)
                            or (parent is not None and not isinstance(parent, str))):
                        continue
                    try:
                        last_activity = datetime.fromisoformat(ts_val).timestamp()
                    except (ValueError, TypeError):
                        pass
                    role = message.get("role")
                    first_text: Optional[str] = None
                    if role == "user":
                        content = message.get("content", [])
                        if isinstance(content, list):
                            parts: list[str] = []
                            for b in content:
                                if isinstance(b, dict) and b.get("type") == "text":
                                    tv = b.get("text", "")
                                    if isinstance(tv, str):
                                        parts.append(tv)
                            joined = " ".join(parts).strip()
                            first_text = joined or None
                    msg_entries.append((uid, parent, role, first_text))
            except ValidationError as e:
                print(f"[WARN] line {line_no}: 校验失败 - {e}")
                continue
        if mode in ("plan", "read-only"):   # 旧数据归一: 同 get_permission_mode
            mode, plan = "prompt", True
        count = 0
        first_user_text: Optional[str] = None
        if msg_entries:
            uuid_map = {e[0]: e for e in msg_entries}
            referenced = {e[1] for e in msg_entries if e[1]}
            leaf_set = set(uuid_map) - referenced
            if not leaf_set:
                tip = msg_entries[-1]
            else:
                tip = msg_entries[-1]
                for e in reversed(msg_entries):
                    if e[0] in leaf_set:
                        tip = e
                        break
            seen: set[str] = set()
            cur = tip[0]
            chain: list[tuple] = []
            while cur:
                if cur in seen:
                    break
                seen.add(cur)
                entry = uuid_map.get(cur)
                if entry is None:
                    break
                chain.append(entry)
                cur = entry[1] or ""
            chain.reverse()
            count = len(chain)
            if chain and chain[0][2] == "user":
                first_user_text = chain[0][3]
        return {"title": title, "count": count, "workdir": workdir,
                "mode": mode, "plan": plan,
                "provider_id": provider_id, "model_id": model_id,
                "first_user_text": first_user_text, "archived": archived,
                "pinned": pinned, "last_activity": last_activity,
                "_has_model_record": has_model_record,
                "_oldest_stream_ts": oldest_stream_ts}

    def _get_session_meta_raw(self, session_id: str) -> dict:
        """内部缓存通道: 返回含 _ 内部字段的原始元数据副本。"""
        empty = self._empty_meta()
        file_path = self._session_path(session_id)
        try:
            st = file_path.stat()
        except OSError:
            return empty   # 未落盘（pending 会话）/已被删除: 全默认值
        key = (st.st_mtime_ns, st.st_size)
        self._load_meta_cache()
        with self._meta_cache_lock:
            cached = self._meta_cache.get(session_id)
            if (cached and cached[0] == key
                    and self._meta_cache_complete(cached[2])):
                return dict(cached[2])
        # mtime 变了但 size 相同: 可能是复制/还原导致 mtime 变化, 用首尾
        # 片段指纹确认内容未变; 命中则刷新 key（写回新 mtime）直接复用。
        if (cached and cached[0][1] == key[1] and cached[1]
                and self._meta_cache_complete(cached[2])):
            fp = self._meta_fingerprint(file_path, key[1])
            if fp is not None and fp == cached[1]:
                with self._meta_cache_lock:
                    self._meta_cache[session_id] = (key, fp, dict(cached[2]))
                    self._meta_cache_dirty = True
                return dict(cached[2])
        meta = self._scan_session_meta(file_path)
        fp = self._meta_fingerprint(file_path, key[1])
        with self._meta_cache_lock:
            self._meta_cache[session_id] = (key, fp, meta)
            self._meta_cache_dirty = True
        return dict(meta)

    def get_session_meta(self, session_id: str) -> dict:
        """会话列表元数据: 单遍读盘一次提取 title/消息数/workdir/权限
        模式/模型等。返回公开字段副本（不含内部缓存字段）。"""
        return self._public_meta(self._get_session_meta_raw(session_id))

    def peek_session_meta(self, session_id: str) -> Optional[dict]:
        """只读已就绪缓存（不触发整文件扫描）; 不可用返回 None。
        供渐进式首屏立即返回已缓存/已扫完的会话。"""
        file_path = self._session_path(session_id)
        try:
            st = file_path.stat()
        except OSError:
            return None
        key = (st.st_mtime_ns, st.st_size)
        self._load_meta_cache()
        with self._meta_cache_lock:
            cached = self._meta_cache.get(session_id)
        if (cached and cached[0] == key
                and self._meta_cache_complete(cached[2])):
            return self._public_meta(cached[2])
        if (cached and cached[0][1] == key[1] and cached[1]
                and self._meta_cache_complete(cached[2])):
            fp = self._meta_fingerprint(file_path, key[1])
            if fp is not None and fp == cached[1]:
                with self._meta_cache_lock:
                    self._meta_cache[session_id] = (key, fp, dict(cached[2]))
                    self._meta_cache_dirty = True
                return self._public_meta(cached[2])
        return None

    def session_has_model_record(self, session_id: str) -> bool:
        """是否已有 ModelRecord（区分"无记录"与显式清空覆盖）。"""
        return bool(self._get_session_meta_raw(session_id)
                    .get("_has_model_record"))

    # --- 渐进式元数据扫描（按 mtime 倒序后台填充缓存） ---

    def list_sessions_by_mtime(self) -> list[str]:
        """按文件 mtime 倒序（同时间按 id 倒序）列出会话 ID。"""
        if not self._storage_dir.exists():
            return []
        entries: list[tuple[int, str]] = []
        for p in self._storage_dir.glob("*.jsonl"):
            try:
                entries.append((p.stat().st_mtime_ns, p.stem))
            except OSError:
                continue
        entries.sort(key=lambda it: (it[0], it[1]), reverse=True)
        return [sid for _mt, sid in entries]

    def start_meta_scan(self, ordered_ids: list[str]) -> None:
        """确保后台扫描覆盖 ordered_ids（最近活跃在前）。已有扫描进行中
        时把尚未排入的 ID 追加到队列; 空闲则起一个新扫描线程。"""
        ids = list(dict.fromkeys(str(s) for s in ordered_ids if s))
        if not ids:
            with self._meta_scan_cond:
                if not self._meta_scan_active:
                    self.initial_meta_scan_done.set()
            return
        with self._meta_scan_cond:
            if self._meta_scan_active:
                added = False
                for sid in ids:
                    if sid not in self._meta_scan_seen:
                        self._meta_scan_seen.add(sid)
                        self._meta_scan_pending.append(sid)
                        added = True
                if added:
                    self.initial_meta_scan_done.clear()
                    self._meta_scan_cond.notify_all()
                return
            self._meta_scan_generation += 1
            gen = self._meta_scan_generation
            self._meta_scan_seen = set(ids)
            self._meta_scan_pending = deque(ids)
            self._meta_scan_active = True
            self.initial_meta_scan_done.clear()
            t = threading.Thread(target=self._meta_scan_worker, args=(gen,),
                                 name="aulos-meta-scan", daemon=True)
            self._meta_scan_thread = t
            t.start()

    def _meta_scan_worker(self, generation: Optional[int] = None) -> None:
        try:
            while True:
                with self._meta_scan_cond:
                    if not self._meta_scan_pending:
                        self._meta_scan_active = False
                        self._meta_scan_cond.notify_all()
                        break
                    sid = self._meta_scan_pending.popleft()
                try:
                    self.get_session_meta(sid)
                except Exception as exc:
                    print(f"[WARN] 会话元数据扫描失败 {sid}: {exc}")
                with self._meta_scan_cond:
                    self._meta_scan_progress_tick += 1
                    self._meta_scan_cond.notify_all()
        finally:
            # 空闲与「初始扫描完成」信号必须同一临界区可见: 启动维护
            # event.wait 首轮扫描信号, 若 set 晚于 active=False（如被
            # flush 落盘拖住), 等待方可能在信号前被放行（竞态）。
            with self._meta_scan_cond:
                current = (generation is None
                           or generation == self._meta_scan_generation)
                if current and self._meta_scan_active:
                    self._meta_scan_active = False
                    self._meta_scan_cond.notify_all()
                if current and not self._meta_scan_active:
                    self.initial_meta_scan_done.set()
            try:
                self.flush_meta_cache()
            except Exception:
                pass

    def meta_scan_active(self) -> bool:
        with self._meta_scan_cond:
            return self._meta_scan_active

    def meta_scan_tick(self) -> int:
        with self._meta_scan_cond:
            return self._meta_scan_progress_tick

    def wait_meta_scan_progress(self, timeout: float,
                                seen_tick: Optional[int] = None) -> bool:
        """等待一次扫描进度（完成一个会话）或超时; 返回期间是否有进度。"""
        with self._meta_scan_cond:
            tick = self._meta_scan_progress_tick
            if seen_tick is not None and tick != seen_tick:
                return True
            if not self._meta_scan_active:
                return False
            self._meta_scan_cond.wait(timeout)
            return (self._meta_scan_progress_tick != seen_tick
                    if seen_tick is not None else True)

    def wait_meta_scan_idle(self, timeout: Optional[float] = None) -> bool:
        """等待后台扫描线程空闲; timeout=None 无限等。返回是否空闲。"""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._meta_scan_cond:
            while self._meta_scan_active:
                if deadline is None:
                    self._meta_scan_cond.wait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._meta_scan_cond.wait(remaining)
            return True

    def _session_path(self, session_id: str) -> Path:
        return self._storage_dir / f"{session_id}.jsonl"

    # --- 会话全文搜索 (2026-10-10) ---
    # 定位: "记得聊过什么但忘了是哪个会话"的兜底查找。线性扫描 + mtime
    # 缓存, 不建倒排索引——几十 MB 量级全扫 <200ms(本机 84 会话/35MB 实测
    # 110ms), 子串语义天然支持(倒排需分词且丢子串命中), 派生数据不落盘
    # 永不漏命中。数据量涨到数百 MB 再考虑换实现, 接口不变。

    @staticmethod
    def _searchable_text(message: Message) -> str:
        """拼接一条消息的可搜文本: text 块 + tool_use.input +
        tool_result.output + file 块。image 无文本自然跳过;
        title/workdir 等元数据记录不是 Message, 天然不参与。"""
        parts: list[str] = []
        for block in message.content:
            if isinstance(block, TextContentBlock):
                parts.append(block.text)
            elif block.type == "tool_use":
                parts.append(str(getattr(block, "input", "") or ""))
            elif block.type == "tool_result":
                parts.append(str(getattr(block, "output", "") or ""))
            elif block.type == "file":
                parts.append(f"{block.name} {block.text}")
        return "\n".join(parts)

    def _session_search_text(self, path: Path) -> str:
        """取会话文件的可搜正文, 按 (mtime_ns, size) 缓存。
        追加消息必改 mtime/size → 缓存自动失效; 校验不过就整文件重解析。"""
        try:
            st = path.stat()
            key = (st.st_mtime_ns, st.st_size)
        except OSError:
            return ""
        cached = self._search_text_cache.get(path)
        if cached and cached[0] == key[0] and cached[1] == key[1]:
            return cached[2]
        parts: list[str] = []
        for entry in self._read_entries(path):
            if isinstance(entry, StorageEntry):
                try:
                    msg = Message.model_validate(entry.message)
                    parts.append(self._searchable_text(msg))
                except ValidationError:
                    continue
        text = "\n".join(parts)
        self._search_text_cache[path] = (key[0], key[1], text)
        return text

    def search_sessions(self, query: str) -> dict[str, list[str]]:
        """全库子串搜索消息正文, 返回 {会话id: [摘录, ...]}。

        - 大小写不敏感(与前端标题过滤的 includes 语义一致)
        - 摘录压缩空白为单行, 命中词两侧各留 SEARCH_CONTEXT 字符,
          被截断的一侧以 … 起止; 每会话最多 SEARCH_SNIPPET_LIMIT 条
        - query 去除首尾空白后为空 → 返回 {} (调用方回落标题过滤)
        """
        q = (query or "").strip().lower()
        if not q:
            return {}
        results: dict[str, list[str]] = {}
        if not self._storage_dir.exists():
            return results
        for path in sorted(self._storage_dir.glob("*.jsonl")):
            text = self._session_search_text(path).lower()
            if q not in text:
                continue
            snippets: list[str] = []
            pos = 0
            while len(snippets) < self.SEARCH_SNIPPET_LIMIT:
                idx = text.find(q, pos)
                if idx < 0:
                    break
                start = max(0, idx - self.SEARCH_CONTEXT)
                end = min(len(text), idx + len(q) + self.SEARCH_CONTEXT)
                # 大写原文按同一坐标切摘录, 大小写在摘录里保真
                raw = self._session_search_text(path)[start:end]
                snippet = " ".join(raw.split())  # 压换行/多空白为单空格
                if start > 0:
                    snippet = "…" + snippet
                if end < len(text):
                    snippet += "…"
                snippets.append(snippet)
                pos = idx + len(q)
            if snippets:
                results[path.stem] = snippets
        return results

    def _read_entries(self, file_path: Path) -> list[StorageEntry]:

        result : list[StorageEntry] = []
        if not file_path.exists(): return result
        # 读走重试: 原子替换的过渡窗口里, Windows 新开读句柄会瞬时被拒
        # （delete pending）; 整体读入再按行解析
        text = read_text_with_retry(file_path)
        # 必须按物理行("\n")切分, 不能用 str.splitlines(): 后者把 U+0085/
        # U+2028/U+2029 也当行边界, 而 json.dumps(ensure_ascii=False) 不转义
        # 这些字符——工具结果里嵌了二进制/特殊 Unicode 时, 一条合法记录会被
        # 切成多段假告警, 消息条目丢失导致 parent_uuid 链断裂（历史回放丢失）。
        # 写入方 _append_entry 只写 "\n", 读取侧与写入侧对齐。
        for line_no, line in enumerate(text.split("\n"), 1):
            if line.strip() == "":
                continue
            try:
                data = json.loads(line)
                # title/workdir/permission_mode 记录与消息条目共存一个文件, 按类型分流
                if data.get("type") == "title":
                    result.append(TitleRecord.model_validate(data))
                elif data.get("type") == "workdir":
                    result.append(WorkdirRecord.model_validate(data))
                elif data.get("type") == "permission_mode":
                    result.append(PermissionModeRecord.model_validate(data))
                elif data.get("type") == "model":
                    result.append(ModelRecord.model_validate(data))
                elif data.get("type") == "session_memory":
                    result.append(SessionMemoryRecord.model_validate(data))
                elif data.get("type") == "archive":
                    result.append(ArchiveRecord.model_validate(data))
                elif data.get("type") == "pin":
                    result.append(PinRecord.model_validate(data))
                elif data.get("type") == "subagent_stream":
                    result.append(SubagentStreamRecord.model_validate(data))
                else:
                    result.append(StorageEntry.model_validate(data))
            except json.JSONDecodeError as e:
                print(f"[WARN] line {line_no}: JSON 解析失败 - {e}")
                continue
            except ValidationError as e:
                print(f"[WARN] line {line_no}: 校验失败 - {e}")
                continue
        return result

    def detect_interruption(self, session_id: str) -> Optional[str]:
        """检测中断类型。

               CC 的恢复逻辑: 根据最后一条消息的 role 判断:
               - "user" → 用户发了消息但 AI 没回复
               - "tool" → 工具执行完但 AI 没继续
               - "assistant" → 正常结束，无中断
               - None → 空会话
        """
        path = self._session_path(session_id)
        entries = [e for e in self._read_entries(path)
                   if isinstance(e, StorageEntry)]
        if not entries:
            return None

        chain = self._rebuild_chain(entries)
        if not chain:
            return None

        last_role = chain[-1].message.get("role", "")
        if last_role in ("user", "tool"):
            return last_role
        return None

    @classmethod
    def _rebuild_chain(cls, entries: list[StorageEntry])-> list[StorageEntry]:
        uuid_map = {e.uuid: e for e in entries}
        referenced: set[str] = set()
        chain : list [StorageEntry] = []

        for entry in entries:
            if entry.parent_uuid:
                referenced.add(entry.parent_uuid)

        leaf_set = set(uuid_map.keys()) - referenced
        if not leaf_set:
            return [entries[-1]]

        tip : Optional[StorageEntry] = None
        for entry in reversed(entries):
            if entry.uuid in leaf_set:
                tip = entry
                break


        seen = set()  # 环检测（防止损坏的链指针导致无限循环）
        current_uuid = tip.uuid

        while current_uuid:
            if current_uuid in seen:
                print(f"    [WARNING] 检测到循环引用 {current_uuid}，停止遍历")
                break
            seen.add(current_uuid)

            entry = uuid_map.get(current_uuid)
            if entry is None:
                break

            chain.append(entry)
            current_uuid = entry.parent_uuid if entry.parent_uuid else ""
        chain.reverse()
        return chain



if __name__ == "__main__":
    store = SessionStore(Path("test_storage"))
    session_id = "s2"

    msgs,last_uuid =  store.load_session(session_id)
    u4 = store.save_message(session_id,  Message.user_text("答案是1"), last_uuid)
    print(msgs)





