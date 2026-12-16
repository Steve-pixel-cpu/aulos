"""maxOutputTokens 配置化 + OpenAI max_completion_tokens 适配。

背景: max_tokens 历史硬编码 32768, 旗舰模型输出窗口远不止此; OpenAI
新系推理模型（gpt-5/6、o 系）只认 max_completion_tokens, 老模型/兼容
中转只认 max_tokens。三道防线:
① settings maxOutputTokens → RuntimeFeatureConfig.max_output_tokens;
② 客户端构造透传, 缺省回落 32768;
③ 参数名按模型前缀选 + 端点 400 时换名重建一次（与 reasoning_effort
   剥参同一模式）。
"""
import pytest

from aulos.api_client import (
    OpenAIApiClient,
    ClaudeApiClient,
    make_api_client,
    DEFAULT_MAX_OUTPUT_TOKENS,
    _uses_max_completion_tokens,
    _map_token_param_fallback,
)
from pathlib import Path

from aulos.config import ConfigError, ConfigLoader, RuntimeFeatureConfig


def _parse(merged: dict) -> RuntimeFeatureConfig:
    return ConfigLoader(Path("."), Path(".")).parse_feature_config(merged)


# --- ① 配置解析 ---

def test_解析_maxOutputTokens_数值生效():
    fc = _parse({"maxOutputTokens": 65536})
    assert fc.max_output_tokens == 65536


def test_解析_maxOutputTokens_缺省为None_客户端回落32768():
    fc = _parse({})
    assert fc.max_output_tokens is None
    c = OpenAIApiClient(api_key="k", model="m")
    assert c.max_output_tokens == DEFAULT_MAX_OUTPUT_TOKENS == 32768


def test_解析_maxOutputTokens_0视为未配置():
    fc = _parse({"maxOutputTokens": 0})
    assert fc.max_output_tokens is None


def test_解析_maxOutputTokens_负数与类型错拒绝():
    with pytest.raises(ConfigError):
        _parse({"maxOutputTokens": -1})
    with pytest.raises(ConfigError):
        _parse({"maxOutputTokens": "64k"})


# --- ② 构造透传 ---

def test_构造透传_openai():
    c = make_api_client("openai", api_key="k", model="m",
                        max_output_tokens=131072)
    assert c.max_output_tokens == 131072


def test_构造透传_anthropic():
    c = make_api_client("anthropic", api_key="k", model="m",
                        max_output_tokens=9999)
    assert c.max_output_tokens == 9999


def test_不传回落默认():
    c = make_api_client("openai", api_key="k", model="m")
    assert c.max_output_tokens == DEFAULT_MAX_OUTPUT_TOKENS


# --- ③ 参数名选择与 400 换名回退 ---

def test_前缀判定():
    assert _uses_max_completion_tokens("gpt-6.3-astra")
    assert _uses_max_completion_tokens("GPT-5.5")
    assert _uses_max_completion_tokens("o4-mini")
    assert not _uses_max_completion_tokens("gpt-4o")
    assert not _uses_max_completion_tokens("glm-5.3")
    assert not _uses_max_completion_tokens("deepseek-chat")
    assert not _uses_max_completion_tokens("")


def test_openai_kwargs_老模型用max_tokens():
    c = OpenAIApiClient(api_key="k", model="gpt-4o", max_output_tokens=4096)
    kw = c._build_kwargs([{"role": "user", "content": "hi"}], [],
                         include_tools=False)
    assert kw["max_tokens"] == 4096
    assert "max_completion_tokens" not in kw
    assert c._pending_token_param == "max_tokens"


def test_openai_kwargs_新系用max_completion_tokens():
    c = OpenAIApiClient(api_key="k", model="gpt-6.3-astra",
                        max_output_tokens=131072)
    kw = c._build_kwargs([{"role": "user", "content": "hi"}], [],
                         include_tools=False)
    assert kw["max_completion_tokens"] == 131072
    assert "max_tokens" not in kw
    assert c._pending_token_param == "max_completion_tokens"


def test_anthropic_kwargs_仍用max_tokens_带配置值():
    c = ClaudeApiClient(api_key="k", model="m", max_output_tokens=8192)
    kw = c._build_kwargs([{"role": "user", "content": "hi"}], [],
                         thinking_level=None, use_cache=False)
    assert kw["max_tokens"] == 8192


class _FakeCompletions:
    """前 N-1 次调用对 token 参数名报 400, 之后成功。记录每次 kwargs。"""

    def __init__(self, fail_first=1):
        self.calls: list[dict] = []
        self.fail_first = fail_first

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if len(self.calls) <= self.fail_first:
            raise _fake_bad_request(kwargs)
        return _fake_stream()


class _FakeBadRequest(Exception):
    pass


def _fake_bad_request(kwargs):
    e = _FakeBadRequest("Unrecognized request argument: tokens")
    e.status_code = 400
    e.__class__.__name__ = "FakeBadRequest"
    return e


class _FakeStream:
    def __iter__(self):
        return iter([])

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_400换名回退_纯函数语义():
    """老模型误判成新系（或中转改名）: max_completion_tokens 400 →
    换 max_tokens 重建一次, 本实例固定换名。"""
    c = OpenAIApiClient(api_key="k", model="fake-new-model")
    c._pending_token_param = "max_completion_tokens"
    kwargs = {"model": "fake-new-model",
              "messages": [{"role": "user", "content": "hi"}],
              "max_completion_tokens": 4096, "stream": True,
              "stream_options": {"include_usage": True}}
    rebuilt = _map_token_param_fallback(c, kwargs, _FakeBadRequest("x"))
    assert rebuilt is not None
    assert "max_tokens" in rebuilt and "max_completion_tokens" not in rebuilt
    assert rebuilt["max_tokens"] == 4096
    assert c._pending_token_param == "max_tokens"
    # 原 kwargs 不被原地修改
    assert "max_completion_tokens" in kwargs


def test_400换名回退_无pending返回None():
    c = OpenAIApiClient(api_key="k", model="gpt-4o")
    c._pending_token_param = None
    assert _map_token_param_fallback(
        c, {"max_tokens": 4096}, _FakeBadRequest("x")) is None
