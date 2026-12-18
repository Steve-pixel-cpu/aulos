"""LLM 摘要主路径测试: 压缩激活后首次构建视图时, 用 side-call 生成结构化
摘要; 规则摘要（compact.summarize_messages）只作端点故障回退。重算时只把
增量部分交给模型与上一摘要合并——重算发生在会话逼近阈值时, 全量重喂既慢
又贵。

side-call 卫生（钉死）: include_tools=False（摘要器不该有工具可调）、
emit_output=False（不在终端回放）、thinking=low（摘要是整理不是推理）。

运行: uv run pytest tests/test_llm_summary.py -v
"""

import pytest

from aulos.api_client import MessageStopEvent, TextDeltaEvent, UsageInfo
from aulos.models import Message, Session, ToolContentBlock
from aulos.permissions import ALLOW_MODE, PermissionPolicy
from aulos.runtime import ConversationRuntime


class SummaryFakeClient:
    """正文调用（include_tools 缺省 True）返回固定文本事件;
    摘要 side-call（include_tools=False）按 fail/empty 剧本响应, 并记录入参。"""

    def __init__(self, summary_text: str = "LLM 摘要内容",
                 mode: str = "ok"):
        self.summary_text = summary_text
        self.mode = mode          # ok | raise | empty
        self.thinking_level = "medium"
        self.summary_calls: list[dict] = []
        self.body_calls = 0

    def stream(self, system_prompt, messages, thinking_level=None, *,
               include_tools=True, emit_output=None):
        if not include_tools:
            if self.mode == "raise":
                raise RuntimeError("endpoint down")
            self.summary_calls.append({
                "system_prompt": list(system_prompt),
                "messages": list(messages),
                "thinking_level": thinking_level,
                "emit_output": emit_output,
            })
            if self.mode == "empty":
                return [MessageStopEvent(usage=None)]
            return [
                TextDeltaEvent(text=self.summary_text),
                MessageStopEvent(usage=UsageInfo(input_tokens=5_000, output_tokens=100)),
            ]
        self.body_calls += 1
        return [
            TextDeltaEvent(text="ok"),
            MessageStopEvent(usage=UsageInfo(input_tokens=1_000, output_tokens=10)),
        ]


class NoopExecutor:
    def execute(self, tool_name, input, tool_use_id=None) -> str:
        return ""


def make_session(n: int = 12) -> Session:
    return Session(messages=[
        Message.user_text(f"旧消息{i} " + "x" * 40) for i in range(n)
    ])


def make_runtime(session, client) -> ConversationRuntime:
    return ConversationRuntime(
        session=session,
        api_client=client,
        tool_executor=NoopExecutor(),
        permission_policy=PermissionPolicy(active_mode=ALLOW_MODE),
        system_prompt=["助手"],
    )


# ------------------------------------------------------------
# 主路径: 摘要 = LLM 输出; side-call 卫生; 摘要按切割点缓存
# ------------------------------------------------------------

def test_compact_view_uses_llm_summary_and_caches():
    client = SummaryFakeClient(summary_text="1. Primary request: 修压缩 bug")
    runtime = make_runtime(make_session(), client)
    runtime._compact_active = True          # 直接激活, 专测视图构建

    view = runtime._model_view()

    assert len(client.summary_calls) == 1
    call = client.summary_calls[0]
    # side-call 卫生: 终端静默 + 低档思考
    assert call["emit_output"] is False
    assert call["thinking_level"] == "low"
    # 输入 = 被归档的前 4 条原样消息（12 - 保留 8）+ 末尾摘要指令
    assert len(call["messages"]) == 5
    assert call["messages"][0].content[0].text.startswith("旧消息0")
    assert "summary of this conversation" in call["messages"][-1].content[0].text
    # 视图首条 = 续接说明 + LLM 摘要正文（不是规则摘要的 "Summary:" 前缀）
    assert view[0].content[0].text.startswith("This session is being continued")
    assert "1. Primary request: 修压缩 bug" in view[0].content[0].text
    assert "Summary:" not in view[0].content[0].text

    # 缓存: 历史未推进超余量时, 再次构建视图不重发 side-call
    runtime._model_view()
    assert len(client.summary_calls) == 1


# ------------------------------------------------------------
# 回退: 端点异常 / 空返回 → 规则摘要接管, 视图照常可用
# ------------------------------------------------------------

@pytest.mark.parametrize("mode", ["raise", "empty"])
def test_llm_summary_failure_falls_back_to_rule_summary(mode):
    client = SummaryFakeClient(mode=mode)
    runtime = make_runtime(make_session(), client)
    runtime._compact_active = True

    view = runtime._model_view()

    # 回退 = 规则摘要: format_compact_summary 的 "Summary:" 前缀,
    # 且内容覆盖归档区（归档区末尾的用户请求 旧消息3 在列; 旧消息9 属于
    # 保留区, 不进摘要）
    assert "Summary:" in view[0].content[0].text
    assert "旧消息3" in view[0].content[0].text
    assert len(view) == 9                    # 摘要 + 保留 8 条
    # 回退摘要同样进缓存, 不至于每次构建视图都重试失败调用
    assert runtime._compact_cache is not None


# ------------------------------------------------------------
# 压缩后文件重注入 — 归档区最近读过的文件随续接摘要带回, 免立刻重读
# ------------------------------------------------------------

def test_压缩视图重注入最近读过的文件(tmp_path):
    target = tmp_path / "auth.py"
    target.write_text("MARKER_RESTORE_CONTENT = 1\n" + "y" * 200, encoding="utf-8")

    read_use = Message(role="assistant", content=[
        ToolContentBlock(id="r1", name="read_file",
                         input='{"path": "%s"}' % str(target).replace("\\", "\\\\")),
    ])
    msgs = [Message.user_text("排查鉴权"), read_use,
            Message.tool_result(id="r1", name="read_file", output="...", is_error=False)]
    msgs += [Message.user_text(f"填充{i}") for i in range(12)]
    client = SummaryFakeClient()
    runtime = make_runtime(Session(messages=msgs), client)
    runtime._compact_active = True

    view = runtime._model_view()

    # 重注入文本并入续接消息: 文件内容原文在列, 且带"不必重读"指引
    assert "Recently read files" in view[0].content[0].text
    assert "MARKER_RESTORE_CONTENT" in view[0].content[0].text
    assert "do not" in view[0].content[0].text


def test_重注入文件缺失时静默跳过(tmp_path):
    read_use = Message(role="assistant", content=[
        ToolContentBlock(id="r1", name="read_file",
                         input='{"path": "%s"}' % str(tmp_path / "ghost.py")),
    ])
    msgs = [Message.user_text("q"), read_use,
            Message.tool_result(id="r1", name="read_file", output="...", is_error=False)]
    msgs += [Message.user_text(f"填充{i}") for i in range(12)]
    client = SummaryFakeClient()
    runtime = make_runtime(Session(messages=msgs), client)
    runtime._compact_active = True

    view = runtime._model_view()

    assert "Recently read files" not in view[0].content[0].text


# ------------------------------------------------------------
# 增量重算: 只把新归档部分交给模型, 与上一摘要合并
# ------------------------------------------------------------

def test_resumary_passes_previous_summary_and_increment_only():
    client = SummaryFakeClient()
    session = make_session()
    runtime = make_runtime(session, client)
    runtime._compact_active = True

    runtime._model_view()                    # 首次: 无上一摘要, 全量归档 12 条
    first = client.summary_calls[0]
    assert len(client.summary_calls) == 1
    assert first["messages"][0].content[0].text.startswith("旧消息0")
    assert "Previous summary" not in first["messages"][0].content[0].text
    first_cut = runtime._compact_cache[0]

    # 追加 22 条: 34-4=30 > 8+6（余量）→ 重算。切割点 4 → 26, 增量 = 22 条
    for i in range(22):
        session.messages.append(Message.user_text(f"新{i}"))
    view = runtime._model_view()

    assert len(client.summary_calls) == 2
    second = client.summary_calls[1]
    # 首条 = 上一摘要引导; 其后 = 增量消息（从旧切割点起）; 末条 = 指令
    assert second["messages"][0].content[0].text.startswith("Previous summary")
    assert "LLM 摘要内容" in second["messages"][0].content[0].text
    assert second["messages"][1].content[0].text.startswith("旧消息4")
    assert second["messages"][-1].content[0].text.count("summary of this conversation") == 1
    assert len(second["messages"]) == 1 + (26 - first_cut) + 1
    # 新视图 = [续接摘要] + 保留 8 条
    assert len(view) == 9


# --- 压缩摘要机械提取 spill 路径（纯 CPU, 不经模型）---

def _spill_result(i: int, path: str) -> Message:
    from aulos.runtime import MICROCOMPACT_PLACEHOLDER
    return Message.tool_result(
        id=f"t{i}", name="bash",
        output=MICROCOMPACT_PLACEHOLDER
              + f"\n[Full output saved to `{path}` — recover with read_file]",
        is_error=False)


def _session_with_spills(n_users: int = 12) -> Session:
    msgs = [Message.user_text(f"旧消息{i} " + "x" * 40) for i in range(n_users)]
    msgs += [
        Message(role="assistant", content=[
            ToolContentBlock(id="t1", name="bash", input="cat big.txt")]),
        _spill_result(1, "C:/spill/one.txt"),
        Message(role="assistant", content=[
            ToolContentBlock(id="t2", name="bash", input="cat big2.txt")]),
        _spill_result(2, "C:/spill/two.txt"),
        Message.user_text("最近一条"),
    ]
    return Session(messages=msgs)


def test_LLM摘要路径_输出追加spill路径节():
    """占位符被 Full Compact 归档后, 路径只能活在 LLM 摘要里——指令不保证
    保留它。机械追加一节: 零信任模型, 路径必在。"""
    rt = make_runtime(_session_with_spills(), SummaryFakeClient())
    msgs = rt.session().messages
    keep_from = len(msgs) - 1                  # 归档区含两条带路径占位符

    summary = rt._build_compact_summary(msgs, keep_from)

    assert "LLM 摘要内容" in summary            # LLM 主路径照常
    section = "Archived tool output files (recover with read_file):"
    assert section in summary
    tail = summary[summary.index(section):]
    assert "  - C:/spill/one.txt" in tail and "  - C:/spill/two.txt" in tail
    assert summary.index("LLM 摘要内容") < summary.index(section)   # 节在摘要之后


def test_规则回退路径_输出同样带spill节():
    """端点故障回退规则摘要: 模型根本没看过归档区——最需要机械节的地方。"""
    rt = make_runtime(_session_with_spills(), SummaryFakeClient(mode="raise"))
    msgs = rt.session().messages

    summary = rt._build_compact_summary(msgs, len(msgs) - 1)

    assert "Archived tool output files (recover with read_file):" in summary
    assert "C:/spill/one.txt" in summary and "C:/spill/two.txt" in summary


def test_SessionMemory零调用路径_输出同样带spill节():
    client = SummaryFakeClient()
    rt = make_runtime(_session_with_spills(), client)
    msgs = rt.session().messages
    rt._session_memory.summary = "滚动摘要"
    rt._session_memory.digested = len(msgs)    # 已覆盖整个归档区

    summary = rt._build_compact_summary(msgs, len(msgs) - 1)

    assert summary.startswith("滚动摘要")
    assert "Archived tool output files (recover with read_file):" in summary
    assert client.summary_calls == []           # 零调用路径仍是零调用


def test_归档区无spill路径_不加节():
    rt = make_runtime(make_session(12), SummaryFakeClient())
    msgs = rt.session().messages

    summary = rt._build_compact_summary(msgs, 8)

    assert summary == "LLM 摘要内容"
    assert "Archived tool output files" not in summary


def test_保留区的spill路径不进摘要节():
    """节只覆盖归档区（msgs[:keep_from]）——保留区占位符仍带路径, 自身可寻。"""
    rt = make_runtime(_session_with_spills(), SummaryFakeClient())
    msgs = rt.session().messages
    # 切割点落在第一条 spill 之前: 两条带路径结果都在保留区
    keep_from = 12

    summary = rt._build_compact_summary(msgs, keep_from)

    assert "Archived tool output files" not in summary
