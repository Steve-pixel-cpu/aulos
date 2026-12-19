"""MicroCompact 测试: 估算 token 超过软阈值时, 保留窗口之外的可复现工具
结果替换为占位符（借鉴 Claude Code microCompact 设计）。

关键不变量:
- 块结构与 role 原样保留（tool_use/tool_result 配对不破坏, API 不 400）
- 最近 MICROCOMPACT_KEEP_RECENT 条原文保留
- 白名单外（todo/plan/agent）结果不动
- 纯视图操作: session.messages 原样, 展示层看不到占位符
- 清完即稳定: 视图骤降, 重复构建视图不二次改动

运行: uv run pytest tests/test_microcompact.py -v
"""

import pytest

from aulos.models import Message, Session
from aulos.permissions import ALLOW_MODE, PermissionPolicy
from aulos.runtime import ConversationRuntime, MICROCOMPACT_PLACEHOLDER


class ScriptedClient:
    def __init__(self):
        self.thinking_level = "medium"

    def stream(self, system_prompt, messages, thinking_level=None, *, model=None, include_tools=True, emit_output=None, on_event=None):
        return []


class NoopExecutor:
    def execute(self, tool_name, input, tool_use_id=None) -> str:
        return ""


def make_runtime(session) -> ConversationRuntime:
    return ConversationRuntime(
        session=session,
        api_client=ScriptedClient(),
        tool_executor=NoopExecutor(),
        permission_policy=PermissionPolicy(active_mode=ALLOW_MODE),
        system_prompt=["s"],
    )


def big_result(i: int, name: str = "read_file", chars: int = 30_000) -> Message:
    return Message.tool_result(id=f"t{i}", name=name, output="x" * chars,
                               is_error=False)


def big_session(n: int) -> Session:
    return Session(messages=[big_result(i) for i in range(n)])


def test_超过阈值清除旧工具结果保留最近8条():
    rt = make_runtime(big_session(12))        # 12 × 30k 字符 ≈ 90k 估算 token

    view = rt._model_view()

    assert view is not rt.session().messages          # 纯视图: 会话原样
    assert len(view) == 12
    cleared = [m for m in view if m.content[0].output.startswith(MICROCOMPACT_PLACEHOLDER)]
    assert len(cleared) == 12 - 8                     # 最近 8 条原文保留
    for m in view[-8:]:
        assert not m.content[0].output.startswith(MICROCOMPACT_PLACEHOLDER)
    # 块结构与 role 原样: 配对不破坏, API 不会 400
    assert all(m.role == "tool" and m.content[0].type == "tool_result" for m in view)
    # 展示层看不到占位符
    assert all(m.content[0].output == "x" * 30_000
               for m in rt.session().messages)


def test_低于阈值不触发():
    rt = make_runtime(big_session(4))         # 4 × 7.5k ≈ 30k < 60k 阈值

    view = rt._model_view()

    assert all(m.content[0].output == "x" * 30_000 for m in view)


def test_白名单外的工具结果不动():
    msgs = [big_result(0, name="todo")] + [big_result(i) for i in range(1, 13)]
    rt = make_runtime(Session(messages=msgs))

    view = rt._model_view()

    # todo 最老且超长, 但不在可清除白名单
    assert view[0].content[0].output == "x" * 30_000
    assert view[0].content[0].name == "todo"


def test_短结果不清除():
    msgs = [big_result(0, chars=100)] + [big_result(i) for i in range(1, 12)] \
        + [big_result(99, chars=100)]
    rt = make_runtime(Session(messages=msgs))

    view = rt._model_view()

    # 两个短结果（首尾）即使落在清除窗口外也原文保留
    assert view[0].content[0].output == "x" * 100
    assert view[-1].content[0].output == "x" * 100


def test_清完即稳定_重复构建视图无二次改动():
    rt = make_runtime(big_session(12))

    view1 = rt._model_view()
    view2 = rt._model_view()

    assert view1 == view2
    assert sum(1 for m in view2
               if m.content[0].output.startswith(MICROCOMPACT_PLACEHOLDER)) == 4


def test_压缩视图同样过microcompact():
    """压缩视图 = [续接摘要] + 保留区; 保留区膨胀后旧工具结果同样被清。"""
    msgs = [big_result(i) for i in range(14)]
    session = Session(messages=msgs)
    rt = make_runtime(session)
    rt._compact_active = True
    rt._compact_cache = (2, "压缩摘要")       # 保留区 = msgs[2:], 12 条结果

    view = rt._model_view()

    body = view[1:]
    assert len(body) == 12
    cleared = [m for m in body if m.content[0].output.startswith(MICROCOMPACT_PLACEHOLDER)]
    assert len(cleared) == 12 - 8


# --- 搜索类工具进白名单（可复现: 重跑即得; 输出常达 10-20K token）---

SEARCH_TOOL_NAMES = [
    "session_search",                      # 名字固定, 直接列进白名单
    "mcp__anysearch__search",              # MCP 远程名运行时才可知 → 按 server 段收录
    "mcp__anysearch__batch_search",
    "mcp__anysearch__extract",
    "mcp__anysearch__get_sub_domains",
    "mcp__kb-local__kb_search",
    "mcp__kb-local__kb_stats",
]
NON_SEARCH_TOOL_NAMES = [
    "todo",                                # 低产出、不可复现
    "mcp__other-server__tool",             # 非搜索类 MCP 服务器: 不收录
    "task_output",                         # 只读但任务绑定, 任务结束即不可复现
    "memory_write",                        # 写入型
]


def test_白名单判定函数_搜索类命中_其余不动():
    from aulos.runtime import (
        MICROCOMPACT_COMPACTABLE_TOOLS, _microcompact_compactable)

    assert "session_search" in MICROCOMPACT_COMPACTABLE_TOOLS
    for n in ["read_file", "grep", "glob", "bash", "powershell"] + SEARCH_TOOL_NAMES:
        assert _microcompact_compactable(n), n
    for n in NON_SEARCH_TOOL_NAMES:
        assert not _microcompact_compactable(n), n


@pytest.mark.parametrize("name", SEARCH_TOOL_NAMES)
def test_搜索工具结果同样被清_块结构原样(name):
    msgs = [big_result(i, name=name) for i in range(12)]     # 12 × 30k ≈ 90k token

    view = make_runtime(Session(messages=msgs))._model_view()

    assert len(view) == 12
    cleared = [m for m in view if m.content[0].output.startswith(MICROCOMPACT_PLACEHOLDER)]
    assert len(cleared) == 12 - 8
    # 块结构与 role 原样: 配对不破坏, API 不 400
    assert all(m.role == "tool" and m.content[0].type == "tool_result" for m in view)
    assert all(m.content[0].name == name for m in view)
    # 纯视图: 会话原样
    assert all(m.content[0].output == "x" * 30_000 for m in msgs)


@pytest.mark.parametrize("name", NON_SEARCH_TOOL_NAMES)
def test_白名单外的搜索邻近工具不动(name):
    msgs = [big_result(0, name=name)] + [big_result(i) for i in range(1, 13)]
    rt = make_runtime(Session(messages=msgs))

    view = rt._model_view()

    assert view[0].content[0].output == "x" * 30_000


def test_搜索工具被清时占位符带spill路径可找回(tmp_path, monkeypatch):
    """搜索类输出常 10-20K: 高于清除线 1K、低于入口层落盘线 → 清除前补落盘,
    占位符带路径, read_file 可找回（与 bash 同一条路径, 见 test_microcompact_spill）。"""
    import re
    import aulos.tools as tools
    d = tmp_path / "tool-results"
    d.mkdir(parents=True)
    monkeypatch.setattr(tools, "TOOL_RESULTS_DIR", d)
    out = "result0 " + "y" * 22_000
    msgs = [Message.tool_result(id=f"t{i}", name="session_search",
                                output=(out if i == 0 else f"r{i} " + "y" * 22_000),
                                is_error=False) for i in range(12)]

    view = make_runtime(Session(messages=msgs))._model_view()

    old = view[0].content[0].output
    assert MICROCOMPACT_PLACEHOLDER in old
    path = re.search(r"saved to `([^`]+)`", old)
    assert path is not None, "被清的搜索类结果应带落盘路径"
    assert open(path.group(1), encoding="utf-8").read() == out
