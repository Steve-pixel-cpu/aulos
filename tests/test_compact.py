"""compact_session 切割边界的规格钉子: 切割点绝不落在 tool_use 与它的
tool_result 之间——悬空 tool_result 会让下一轮请求被 API 400 掉整轮。

运行方式（在 aulos 目录下）:
    uv run pytest tests/test_compact.py -v
"""

from aulos.compact import CompactionConfig, compact_session
from aulos.models import Message, TextContentBlock, ToolContentBlock


def _assistant_tool_use(tool_id: str) -> Message:
    return Message(role="assistant",
                   content=[ToolContentBlock(id=tool_id, name="bash", input="ls")])


def _no_dangling_tool_result(messages) -> bool:
    """不变量: 每个 tool_result 引用的 tool_use 必须在同一段历史里出现过。"""
    tool_use_ids = set()
    for m in messages:
        for b in m.content:
            if b.type == "tool_use":
                tool_use_ids.add(b.id)
        if m.role == "tool":
            for b in m.content:
                if b.type == "tool_result" and b.id not in tool_use_ids:
                    return False
    return True


def _exchange_chain() -> list[Message]:
    """两组完整的工具交换 + 文本, 共 8 条。"""
    return [
        Message.user_text("任务"),
        _assistant_tool_use("t1"),
        Message.tool_result(id="t1", name="bash", output="out1", is_error=False),
        Message.user_text("继续"),
        Message.user_text("再来"),
        _assistant_tool_use("t2"),
        Message.tool_result(id="t2", name="bash", output="out2", is_error=False),
        Message.user_text("总结一下"),
    ]


def test_切割点避开工具交换块():
    # 8 条保 2 条: 朴素切割落在 t2 的 tool_use(5) 和 result(6) 之间,
    # 必须回退到交换块起点(5), 让 t2 的 tool_use/result 同生共死
    messages = _exchange_chain()
    result = compact_session(messages, CompactionConfig(
        preserve_recent_messages=2, max_estimated_tokens=0))

    assert result.removed_count == 5
    preserved = result.compacted_messages[1:]          # [0] 是摘要消息
    assert preserved[0].role == "assistant"
    assert preserved[0].content[0].id == "t2"          # 交换块整体进保留区
    assert _no_dangling_tool_result(result.compacted_messages)


def test_安全边界不受调整影响():
    messages = [Message.user_text(f"消息{i}") for i in range(6)]
    result = compact_session(messages, CompactionConfig(
        preserve_recent_messages=4, max_estimated_tokens=0))

    assert result.removed_count == 2                   # 纯文本: 条数切割照旧
    assert len(result.compacted_messages) == 5         # 摘要 + 保留 4 条
    assert _no_dangling_tool_result(result.compacted_messages)


def test_回退到头时宁可不压():
    # 整段历史就是一个工具交换链: 回退到 0 意味着没有可安全切割的位置,
    # removed 为空 → removed_count=0, 调用方按"没压掉东西"处理
    messages = [
        _assistant_tool_use("t1"),
        Message.tool_result(id="t1", name="bash", output="out1", is_error=False),
        _assistant_tool_use("t2"),
        Message.tool_result(id="t2", name="bash", output="out2", is_error=False),
        Message.user_text("总结"),
    ]
    result = compact_session(messages, CompactionConfig(
        preserve_recent_messages=4, max_estimated_tokens=0))

    assert result.removed_count == 0
    assert result.compacted_messages == messages

# --- 续接消息植入检索指针 / 压缩摘要机械提取 spill 路径 ---

def test_续接消息含检索指针文案():
    """模型不知道自己忘了什么——续接消息是唯一能植入「先搜再问」意识的时机。"""
    from aulos.compact import continuation_message

    msg = continuation_message("摘要正文", preserved=True)
    text = msg.content[0].text
    assert "session_search tool (this session included)" in text
    assert "search first instead of asking the user or re-doing work" in text
    # 原有文案不变: 情况说明 / 摘要正文 / verbatim 说明 / 行为指令
    assert text.startswith("This session is being continued from a previous conversation")
    assert "摘要正文" in text
    assert "Recent messages are preserved verbatim." in text
    assert "Continue the conversation from where it left off" in text
    # 无保留区时同样带指针
    text2 = continuation_message("摘要正文", preserved=False).content[0].text
    assert "session_search" in text2 and "preserved verbatim" not in text2


def _spilled_result(tool_id: str, path: str) -> Message:
    """MicroCompact 占位符形态的工具结果: 占位符 + 落盘路径。"""
    from aulos.runtime import MICROCOMPACT_PLACEHOLDER
    return Message.tool_result(
        id=tool_id, name="bash",
        output=MICROCOMPACT_PLACEHOLDER
              + f"\n[Full output saved to `{path}` — recover with read_file]",
        is_error=False)


def test_extract_spill_paths_去重保序_只看tool结果():
    from aulos.compact import extract_spill_paths

    msgs = [
        Message.user_text("user"),
        Message(role="assistant", content=[TextContentBlock(
            text="output says Full output saved to `C:/not-a-tool-result.txt`")]),
        _spilled_result("t1", "C:/spill/b.txt"),
        _spilled_result("t2", "C:/spill/a.txt"),
        _spilled_result("t3", "C:/spill/b.txt"),      # 重复路径
        Message.tool_result(id="t4", name="bash", output="[Old tool result content cleared]",
                            is_error=False),           # 占位符无路径
    ]
    assert extract_spill_paths(msgs) == ["C:/spill/b.txt", "C:/spill/a.txt"]
    assert extract_spill_paths([Message.user_text("x")]) == []


def test_format_spill_section_空列表返回空串_有路径成节():
    from aulos.compact import format_spill_section

    assert format_spill_section([]) == ""
    out = format_spill_section(["C:/a.txt", "C:/b.txt"])
    assert out.startswith("Archived tool output files (recover with read_file):")
    assert "  - C:/a.txt" in out and "  - C:/b.txt" in out


def test_SUMMARY_INSTRUCTION_不再宣称永远丢失():
    from aulos.compact import SUMMARY_INSTRUCTION

    assert "lost forever" not in SUMMARY_INSTRUCTION
    assert "re-derivable or recoverable" in SUMMARY_INSTRUCTION
    # 保留项没丢: 用户意图逐字 / 精确路径行号 / 决策
    assert "intent verbatim" in SUMMARY_INSTRUCTION
    assert "all decisions" in SUMMARY_INSTRUCTION
    assert "do not pad" in SUMMARY_INSTRUCTION
