"""把 AgentOrchestrator 包装成 Leader 可调用的工具（接线层）。

multi_agent.py 提供编排能力，但 Leader（LLM）只能通过工具调它 —— 本模块
就是中间那根线: agent_tool / agent_status / agent_wait / agent_reap /
agent_list 五个工具的 spec、handler 与注册函数。CLI 和 Web 共用同一份。

命名说明: 工具名是 agent_tool / agent_status / agent_reap / agent_list
（不是 spawn_agent），Leader 视角这是"操作 subagent 的工具"，动词放前缀
更一致; test_no_whitelist_contains_agent_tool 检查白名单里不含 "Agent"
字面量，与这里的命名不冲突 —— 递归防护靠"白名单不含 agent 工具 + 规格过
滤"（multi_agent._tool_specs_for），不靠名字。

并发模型: spawn 只起 daemon 线程立刻返回，Leader 可在对话中途并行派多个
worker。取结果优先 agent_wait——一次调用阻塞到终态、结果直达（等待发生
在 Python 层，不烧模型回合）；agent_status 用于非阻塞偷看；没等到、没
轮到的由 agent_reap 在收尾时收割。
"""
import threading
from pathlib import Path
from typing import Callable, Optional

from aulos.multi_agent import AgentOrchestrator

# 状态字段在 spec 的 enum 里写死（pydantic 枚举不进 schema）
_AGENT_STATUSES = ("pending", "running", "completed", "failed")
_AGENT_TYPES = ("explore", "plan", "verification", "general")

# 子 agent 产出文件的存放位置（用户目录下, 与会话存储平级）
def default_agents_dir() -> Path:
    from aulos.config import USER_DIR
    return USER_DIR / "agents"


spawn_agent_spec = {
    "name": "agent_tool",
    "description": (
        "Spawn a subagent worker to handle a self-contained subtask "
        "asynchronously, then continue your own work. The worker runs in "
        "an isolated context (it cannot see this conversation) with a "
        "tool whitelist chosen by subagent_type:\n"
        "- explore: read-only investigation (read_file, grep, glob)\n"
        "- plan: read-only design/analysis (read_file, grep, glob)\n"
        "- verification: run checks without editing (bash, read_file)\n"
        "- general: full abilities (bash, powershell, read_file, write_file)\n"
        "explore/plan workers are read-only and stay available in plan "
        "mode — delegate investigation there instead of grinding inline.\n"
        "The worker cannot spawn further subagents. Returns immediately "
        "with the agent id. For parallel investigation, issue several "
        "agent_tool calls in the SAME message, then collect them all "
        "with a single agent_wait call listing every id (preferred — "
        "one blocking call instead of a poll loop)."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "description": {
                "type": "string",
                "description": "Short human-readable summary of the task "
                               "(shown in status listings).",
            },
            "prompt": {
                "type": "string",
                "description": "The full self-contained task instructions "
                               "for the worker. It shares your working "
                               "directory but NOT your conversation, so "
                               "include every needed detail: file paths, "
                               "expected output, constraints.",
            },
            "subagent_type": {
                "type": "string",
                "enum": list(_AGENT_TYPES),
                "description": "Worker capability profile. Defaults to general.",
            },
            "name": {
                "type": "string",
                "description": "Optional short name for the worker.",
            },
        },
        "required": ["description", "prompt"],
    },
}

agent_status_spec = {
    "name": "agent_status",
    "description": (
        "Get the current status of a spawned subagent by id. Returns "
        "status (pending/running/completed/failed) and, once completed, "
        "the worker's final report text. Check back after doing other "
        "work — repeated checks in the same turn are discouraged."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "agent_id": {
                "type": "string",
                "description": "The agent id returned by agent_tool.",
            },
        },
        "required": ["agent_id"],
    },
}

agent_wait_spec = {
    "name": "agent_wait",
    "description": (
        "Block until one or more spawned subagents reach a terminal state "
        "(completed/failed), then return their manifests — completed "
        "results come back in full within this single call. This replaces "
        "polling agent_status in a loop: each poll is a whole LLM turn, "
        "while the waiting here happens in a cheap blocking call. "
        "mode=all (default) waits for every id; mode=any returns as soon "
        "as the first one finishes. On timeout returns the current "
        "running snapshot (no error) — call again or use agent_status. "
        "After collecting results, call agent_reap to inject them into "
        "the conversation as tool-result blocks."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "agent_ids": {
                "type": "string",
                "description": "Comma-separated agent ids to wait for, "
                               "e.g. \"a1b2,c3d4\".",
            },
            "timeout_s": {
                "type": "number",
                "description": "Max seconds to wait (default 180, "
                               "clamped to 1-600).",
            },
            "mode": {
                "type": "string",
                "enum": ["all", "any"],
                "description": "all (default): wait until every agent "
                               "finishes; any: first terminal state "
                               "returns.",
            },
        },
        "required": ["agent_ids"],
    },
}

agent_cancel_spec = {
    "name": "agent_cancel",
    "description": (
        "Cancel a running subagent (single-agent stop). The worker is "
        "interrupted at its next safe checkpoint; partial evidence it "
        "already produced (files written, command outputs) is still "
        "delivered to you. Use when a spawned worker is stuck, no longer "
        "needed, or the user asks to stop one specific subagent. "
        "Cancelling an already-finished agent is a no-op."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "agent_id": {
                "type": "string",
                "description": "Id of the subagent to cancel (from agent_tool / agent_list).",
            },
        },
        "required": ["agent_id"],
    },
}

agent_reap_spec = {
    "name": "agent_reap",
    "description": (
        "Harvest results from completed subagents whose outputs have not "
        "been delivered into this conversation yet (e.g. workers you "
        "spawned but never polled, including from before a restart). "
        "Returns each result with its agent id and marks them delivered. "
        "Call this when you have spawned workers whose results you have "
        "not yet collected."
    ),
    "input_schema": {
        "type": "object",
        "properties": {},
    },
}

agent_list_spec = {
    "name": "agent_list",
    "description": (
        "List all subagents spawned in this project with their ids, "
        "types, statuses and errors. Use it to re-discover agent ids or "
        "check for unfinished workers."
    ),
    "input_schema": {
        "type": "object",
        "properties": {},
    },
}


class _AgentToolbox:
    """持有一个懒构建的 AgentOrchestrator（线程安全的单例入口）。

    agent 存储在用户级目录（~/.aulos/agents）, 跨会话/跨启动共享;
    workdir 不在这里设置 —— spawn 时按调用参数传入（无共享中间状态）。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._orchestrator: Optional[AgentOrchestrator] = None

    def get(self) -> AgentOrchestrator:
        with self._lock:
            if self._orchestrator is None:
                self._orchestrator = AgentOrchestrator(
                    store_dir=default_agents_dir())
            return self._orchestrator


_toolbox = _AgentToolbox()


def get_orchestrator() -> AgentOrchestrator:
    """CLI 与 Web 共用同一个编排器（同一个 agent 存储目录）。"""
    return _toolbox.get()


# --- 会话归属: 每个 worker 记录派它的会话, 收割时按会话隔离 ---
# key = session_id; CLI 恒为 DEFAULT_SESSION（单会话进程）。
# 跨进程不持久: 重启后历史 agent 不在任何会话桶里, 无法按会话收割,
# reconcile（进程启动对账）会把它们的未交付 completed 一并标记交付归档。
_session_bindings: dict[str, set[str]] = {}
DEFAULT_SESSION = "cli"


def bind_agent_to_session(agent_id: str, session_id: str) -> None:
    """spawn 后登记归属。只在 spawn 同步路径调用（worker 线程不碰它）,
    dict 单写者无并发问题。"""
    _session_bindings.setdefault(session_id, set()).add(agent_id)


def current_session_id() -> Optional[str]:
    """当前 turn 绑定的会话 id。server 端由 dispatch 提供绑定; CLI 恒 None。

    延迟导入 + 异常兜底: agent_tools 被 CLI（main）导入时不能反向依赖
    server 模块（FastAPI 导入重, 且 CLI 场景没有 dispatch 绑定）。"""
    try:
        from aulos.server import dispatch
        return dispatch.current_session_id()
    except Exception:
        return None


def current_session_api_config() -> Optional[tuple[str, Optional[str], str, str]]:
    """当前会话的 API 连接信息 (api_key, base_url, model, protocol)。

    无会话绑定（CLI）→ None: worker 回落全局工厂（原行为）。Web 端解析
    派生会话的专属 client（跨 provider 模型）或全局 client; 解析失败也
    回落 None, 不阻断 spawn。"""
    sid = current_session_id()
    if not sid:
        return None
    try:
        from aulos.server import _api_config_for_session
        return _api_config_for_session(sid)
    except Exception:
        return None


def worker_api_config() -> Optional[tuple[str, Optional[str], str, str]]:
    """workerProvider（settings.json）→ worker 的连接元组。

    强模型 Leader + 便宜模型 worker 的分层执行: 配置了 workerProvider 时
    子代理走它的供应商和模型（与主对话不同也可）, 未配置/无效返回 None
    → 回落会话继承（原行为）。每次 spawn 现读设置: 设置页保存后无需重启,
    对下一次派生即生效。协议/base_url 归一与 CLI 装配 utilityProvider 同
    口径; 协议非法同样视为未配置, 不阻断 spawn。"""
    from aulos.config import load_worker_provider
    wprov = load_worker_provider()
    if not wprov:
        return None
    from aulos.api_client import normalize_base_url, normalize_protocol
    try:
        protocol = normalize_protocol(wprov.get("protocol"))
    except ValueError:
        return None
    base_url = normalize_base_url(wprov.get("base_url"), protocol=protocol)
    return (str(wprov.get("api_key")), base_url or None,
            wprov["model"], protocol)


# --- handlers: 签名与其他工具一致 (params: dict, workdir: Optional[str]) ---

def _fmt_manifest(m) -> str:
    import json
    d = json.loads(m.model_dump_json())
    return json.dumps(d, ensure_ascii=False, indent=2)


# --- 前端事件桥: spawn 同步路径上捕获当前 turn 的事件 sink ---

# bridge(session_id) -> sink 或 None。由宿主（Web 端 server）注入; CLI 不
# 设置 → 恒 None → job.event_sink=None → worker 完全静默（行为不变）。
# 放 agent_tools 而非 multi_agent: 与 set_api_config_provider 同款"宿主
# 注入钩子"模式, 且 spawn_agent_tool 是唯一组装 job 的接线点。
_event_bridge: Optional[Callable] = None


def set_subagent_event_bridge(bridge: Optional[Callable]) -> None:
    """宿主注入事件桥。bridge(session_id) 须返回当前会话的事件 sink
    （callable(dict)），取不到（无连接/无绑定）返回 None。"""
    global _event_bridge
    _event_bridge = bridge


def _current_event_sink() -> Optional[Callable]:
    if _event_bridge is None:
        return None
    try:
        # 无 turn 绑定（测试/CLI 线程）时用默认会话兜底: bridge 按 id 查
        # 会话, 查不到自然返回 None——绑定缺席不该让 bridge 直接收 None。
        return _event_bridge(current_session_id() or DEFAULT_SESSION)
    except Exception:
        return None


# --- 会话停止旗标桥（B3: stop 传播到 worker）---

# stop_flag_bridge(session_id) -> Callable[[], bool] 或 None。由宿主（Web
# 端 server）注入, 与 _event_bridge 同款模式: spawn 同步路径捕获进
# cancel_check 闭包, 用户点停止 → web_session.stop_requested=True →
# worker 的 run_turn 在迭代顶/工具批次前打断。CLI 不设置 → 恒 None。
_stop_flag_bridge: Optional[Callable] = None


def set_session_stop_bridge(bridge: Optional[Callable]) -> None:
    """宿主注入停止旗标桥。bridge(session_id) 须返回可调用旗标
    （True = 用户已请求停止），取不到返回 None。"""
    global _stop_flag_bridge
    _stop_flag_bridge = bridge


def _current_session_stop_check() -> Optional[Callable[[], bool]]:
    if _stop_flag_bridge is None:
        return None
    try:
        return _stop_flag_bridge(current_session_id() or DEFAULT_SESSION)
    except Exception:
        return None


# --- 子代理流尾部桥（agent_status 的"随时看输出"）---

# 子代理流尾部桥（agent_status 的"随时看输出"）: 桥定义见下方。
_STREAM_TAIL_MAX_CHARS = 1500

# stream_tail_bridge(session_id, agent_id, max_chars) -> str 或 None。由宿主
# （Web 端 server）注入, 从该会话的流记录（磁盘 + persister 缓冲）取指定
# 子代理最近的事件尾部; CLI 不设置 → 恒 None → agent_status 不带尾部。
_stream_tail_bridge: Optional[Callable] = None


def set_stream_tail_bridge(bridge: Optional[Callable]) -> None:
    """宿主注入流尾部桥。实现方负责容错（查无流/会话返回空串或 None）。"""
    global _stream_tail_bridge
    _stream_tail_bridge = bridge


def _stream_tail(session_id: str, agent_id: str, max_chars: int) -> str:
    if _stream_tail_bridge is None:
        return ""
    try:
        return str(_stream_tail_bridge(session_id, agent_id, max_chars) or "")
    except Exception:
        return ""


def _render_stream_tail(tail: str) -> str:
    """把尾部事件渲染成 Leader 可读的紧凑文本（空事件列表 → 空串）。"""
    if not tail:
        return ""
    return "\n\n--- recent activity (stream tail) ---\n" + tail


def spawn_agent_tool(params: dict, workdir: Optional[str] = None) -> str:
    orch = get_orchestrator()
    # workdir 由调用点按次传入: CLI = None（进程 cwd）; Web = 当前会话的项目
    # 目录（EmittingToolRegistry 从 dispatch.current_workdir() 取）。走参数
    # 而非先 set_workdir 再 spawn: orchestrator 跨会话共享, 参数传递无竞态。
    # 事件 sink 同样在此捕获（此刻仍在 Leader turn 线程、dispatch 绑定
    # 还在; worker 线程没有绑定, 取不到 contextvar, 必须显式传）。
    manifest = None
    try:
        manifest = orch.spawn_agent(
            description=params.get("description", ""),
            prompt=params.get("prompt", ""),
            name=params.get("name") or None,
            subagent_type=params.get("subagent_type") or "general",
            workdir=workdir,
            # 分层执行: workerProvider（便宜模型专职执行）优先; 未配置时
            # worker 跟随派生会话的模型/供应商（会话专属模型对子代理同样
            # 生效）; CLI / 无会话绑定时为 None → 回落全局工厂, 行为不变
            api_config=worker_api_config() or current_session_api_config(),
            event_sink=_current_event_sink(),
            # B3: 会话级停止旗标 → worker 的 cancel_check。此刻仍在 Leader
            # turn 线程、dispatch 绑定还在——按当前会话 id 取旗标捕获进闭包;
            # CLI / 无会话绑定为 None（worker 不打断, 行为不变）。
            cancel_check=_current_session_stop_check(),
        )
    except ValueError as e:
        return f"ERROR: {e}"
    # 登记会话归属: 收割按会话隔离（Web 多会话不互抢结果）
    bind_agent_to_session(manifest.agent_id,
                          current_session_id() or DEFAULT_SESSION)
    return (
        f"Subagent spawned.\n"
        f"agent_id: {manifest.agent_id}\n"
        f"type: {manifest.subagent_type}\n"
        f"status: {manifest.status}\n"
        f"Call agent_wait with this agent_id to block until it finishes "
        f"and get the result in one call (preferred). Use agent_status "
        f"only for a non-blocking peek while doing other work."
    )


def agent_status_tool(params: dict, workdir: Optional[str] = None) -> str:
    orch = get_orchestrator()
    agent_id = (params.get("agent_id") or "").strip()
    if not agent_id:
        return "ERROR: agent_id is required"
    try:
        manifest = orch.get_status(agent_id)
    except FileNotFoundError:
        return f"ERROR: no such agent: {agent_id}"
    body = _fmt_manifest(manifest)
    if manifest.status == "running":
        body += "\n(Still running — prefer agent_wait to block until it finishes.)"
        # 运行中附最近活动尾部: 不必开面板/等终态, 对话通道直接看它在跑
        # 什么。查无流（旧会话/CLI）为空串, 不附加。
        tail = _stream_tail(current_session_id() or DEFAULT_SESSION,
                            agent_id, _STREAM_TAIL_MAX_CHARS)
        body += _render_stream_tail(tail)
    return body


def agent_wait_tool(params: dict, workdir: Optional[str] = None) -> str:
    """阻塞等待到终态。终态 → manifest 全文（结果随本次调用直达）;
    超时 → running 快照 + 重试指引。等待发生在 Python 阻塞层,
    不消耗模型回合——这是它优于 agent_status 轮询的全部理由。"""
    orch = get_orchestrator()
    raw_ids = (params.get("agent_ids") or "").strip()
    if not raw_ids:
        return "ERROR: agent_ids is required (comma-separated ids)"
    agent_ids = [a.strip() for a in raw_ids.split(",") if a.strip()]
    try:
        # 显式 0/0.0 应走钳制下限 1s, 而非被 or 回落成默认 180s
        timeout_s = float(params["timeout_s"]) if "timeout_s" in params else 180.0
    except (TypeError, ValueError):
        return "ERROR: timeout_s must be a number"
    timeout_s = max(1.0, min(600.0, timeout_s))
    mode = params.get("mode") or "all"
    try:
        manus = orch.wait_agents(agent_ids, timeout_s=timeout_s, mode=mode)
    except FileNotFoundError as e:
        return f"ERROR: {e}"
    except ValueError as e:
        return f"ERROR: {e}"
    blocks = [_fmt_manifest(m) for m in manus]
    body = "\n\n".join(blocks)
    if any(m.status in ("running", "pending") for m in manus):
        body += ("\n(timeout reached, still running — call agent_wait "
                 "again, or agent_status for a non-blocking peek)")
    else:
        body += ("\nAll reached terminal state — call agent_reap to "
                 "inject results into the conversation.")
    return body


def reap_ready_tool(params: dict, workdir: Optional[str] = None) -> str:
    """收割: completed 未交付的结果注入对话, 并标记 delivered。

    会话隔离: 只收当前会话派出的 worker——Web 端多会话并存, A 会话不该
    收走 B 会话的结果（B 的 Leader 还要靠 agent_status 轮询它们）。CLI
    是单会话进程, 恒用 DEFAULT_SESSION。"""
    orch = get_orchestrator()
    session_id = current_session_id() or DEFAULT_SESSION
    my_ids = _session_bindings.get(session_id, set())
    ready = [m for m in orch.reap_ready() if m.agent_id in my_ids]
    if not ready:
        return ("(no pending results — all spawned agents in this session "
                "are either still running or already delivered)")
    orch.mark_delivered([m.agent_id for m in ready])
    blocks = []
    for m in ready:
        result = m.result or "(worker completed but returned no text)"
        blocks.append(
            f"[{m.agent_id}] {m.subagent_type} :: {m.description}\n"
            f"result:\n{result}"
        )
    return "\n\n".join(blocks)


def agent_list_tool(params: dict, workdir: Optional[str] = None) -> str:
    orch = get_orchestrator()
    agents = orch.list_agents()
    if not agents:
        return "(no subagents yet)"
    lines = []
    for m in sorted(agents, key=lambda x: x.created_at):
        err = f"  error: {m.error}" if m.error else ""
        result = f"  result: {m.result}" if m.result else ""
        undelivered = "  (undelivered)" if (
            m.status == "completed" and not m.delivered) else ""
        lines.append(
            f"- {m.agent_id} [{m.status}] type={m.subagent_type} "
            f"name={m.name or '-'} :: {m.description}{undelivered}{err}{result}"
        )
    return "\n".join(lines)


def agent_cancel_tool(params: dict, workdir: Optional[str] = None) -> str:
    """取消单个子代理（agent_cancel）。

    编排器置位 cancel_event → worker 在下一个历史一致点被打断, 终态落
    failed("已取消"); running manifest 同步翻盘（不等 worker 撞检查点,
    长工具调用里 worker 可能几十秒不回主循环）。会话隔离与 reap 同口径:
    只允许取消本会话派出的 worker——跨会话误取消会让 B 会话的 Leader
    莫名丢掉自己的 worker。终态 agent 取消是 no-op（回执说明, 不报错）。"""
    orch = get_orchestrator()
    agent_id = str(params.get("agent_id") or "").strip()
    if not agent_id:
        return "ERROR: agent_id is required"
    # 会话隔离: 绑定表查不到（别的会话派的/重启前的孤儿）→ 拒绝。
    sid = current_session_id() or DEFAULT_SESSION
    if agent_id not in _session_bindings.get(sid, set()):
        return (f"ERROR: agent {agent_id} does not belong to this session "
                f"(cancel refused)")
    try:
        outcome = orch.cancel_agent(
            agent_id, sink=_current_event_sink())
    except FileNotFoundError as e:
        return f"ERROR: {e}"
    if outcome.get("already_finished"):
        return (f"Agent {agent_id} already finished "
                f"({outcome['status']}) — nothing to cancel.")
    return (f"Agent {agent_id} cancelled.\n"
            f"status: failed (已取消)\n"
            f"Partial evidence produced so far stays available via "
            f"agent_reap if the worker managed to write anything.")


AGENT_TOOL_SPECS = [spawn_agent_spec, agent_status_spec, agent_wait_spec,
                    agent_cancel_spec, agent_reap_spec, agent_list_spec]


def register_agent_tools(registry):
    """把六个 agent 工具注册进 ToolRegistry（供 main.build_registry 调用）。"""
    return (registry
            .register(name="agent_tool", handler=spawn_agent_tool)
            .register(name="agent_status", handler=agent_status_tool)
            .register(name="agent_wait", handler=agent_wait_tool)
            .register(name="agent_cancel", handler=agent_cancel_tool)
            .register(name="agent_reap", handler=reap_ready_tool)
            .register(name="agent_list", handler=agent_list_tool))
