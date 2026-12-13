"""测试全局夹具:
- 默认关闭连接门禁（API_TOKEN 置空）, 避免每个用例都要携带 x-aulos-token;
  门禁自身的行为在 test_server 里单独验证。
- 掐断真实供应商连接: server 导入时会应用用户真实 ~/.aulos/settings.json
  （api_client 带真 key/base_url）, multi_agent 的 subagent
  工厂镜像同一份连接信息——测试里泄漏的工作线程会拿真实额度打真网
  （表现为用户账户莫名 1302 限流、测试进程被 300s 的 SSL 读拖住）。
  这里在每条用例前统一清空连接信息, 用后恢复。"""
import json
from contextlib import contextmanager

import pytest

import aulos.server as server
import aulos.multi_agent as multi_agent


@pytest.fixture(autouse=True)
def _disable_token_gate(monkeypatch):
    monkeypatch.setattr(server, "API_TOKEN", "")


@pytest.fixture(autouse=True)
def _force_zh_language(monkeypatch, tmp_path):
    """测试基线语言 = zh。

    用户真实 ~/.aulos/settings.json 可能 language=en（i18n 生效后 detail/
    toast 文案变英文）——断言中文字面量的既有用例会因宿主环境翻车。
    每条用例强制 zh + 隔离 settings 文件, 保证文案断言稳定。"""
    import aulos.i18n as i18n
    from aulos import config
    monkeypatch.setattr(config, "SETTINGS_FILE", tmp_path / "none.json")
    i18n._current["lang"] = "zh"
    yield
    i18n._current["lang"] = None


@pytest.fixture(autouse=True)
def _isolate_session_store(monkeypatch, tmp_path):
    """会话存储全局隔离: server.store / _pending_sessions / _sessions 一律指向 tmp。

    真实事故(2026-12-12): 用例只要碰到 POST /api/sessions 而没挂局部
    isolated_store（如 test_server 的 id 格式用例）, 「创建即固化模型」就在
    POST 时往用户真实 ~/.aulos/sessions 写一个"只有 model 记录"的会话文件
    ——跑一次测试, 桌面端侧栏平白多出"未命名任务"。
    autouse 全局兜底; 各文件自己的 isolated_store 更晚 monkeypatch, 仍优先生效。"""
    from aulos.storage import SessionStore
    fake = SessionStore(storage_dir=tmp_path / "sessions")
    monkeypatch.setattr(server, "store", fake)
    monkeypatch.setattr(server, "_pending_sessions", set())
    monkeypatch.setattr(server, "_sessions", {})
    return fake


@pytest.fixture(autouse=True)
def _no_user_mcp_in_tools():
    """测试进程内全局 TOOLS 不携带用户真实 MCP 工具。

    server 在 import 时按用户真实 ~/.aulos/settings.json 装配; 若用户
    配了 MCP 服务器, mcp__* spec 会混进共享的 main.TOOLS —— 依赖
    "TOOLS 末尾四位是 agent 四件套"之类结构断言的用例就会假失败
    (本地复现不了、只在配了 MCP 的机器上翻车)。会话内清一次即可:
    server 的模块级装配已完成, 这里只动列表内容, 不碰连接。"""
    from aulos.main import TOOLS
    saved = list(TOOLS)
    TOOLS[:] = [t for t in TOOLS if not t["name"].startswith("mcp__")]
    yield
    TOOLS[:] = saved


@pytest.fixture(autouse=True)
def _isolate_plans_store(monkeypatch, tmp_path):
    """实施计划存储指向 tmp, 不污染用户真实 ~/.aulos/plans/。

    server 的 WebPermissionPrompter.decide() 对 present_plan 弹卡即存盘
    (plans_mod.save_plan 直读模块级 PLANS_DIR); 不隔离的话跑一次
    test_plan_mode 就会在前端"历史计划"里留下 "# t"、"# A 的计划" 等
    测试残渣（真实事故: 2026-10-20 的历史面板全是 pp-a/pp-b 假数据）。
    plans.py 所有读写都在调用时取 PLANS_DIR, monkeypatch 即生效。"""
    import aulos.plans as plans_mod
    monkeypatch.setattr(plans_mod, "PLANS_DIR", tmp_path / "plans")


@pytest.fixture(autouse=True)
def _no_real_api():
    """连接信息置空: 真实调用会在首次请求时立即认证失败（不可重试）,
    泄漏线程秒退, 不再拖住测试进程或烧真实额度。"""
    saved_key = server.api_client._api_key
    saved_url = server.api_client._base_url
    saved_model = server.api_client.model
    saved_provider_fn = multi_agent._api_config_provider

    # 占位 key 不能用 "": openai>=3.x 的客户端构造期就校验凭据,
    # 空 key 直接抛 Missing credentials（夹具 setup 即失败, 整套测试全灭）。
    # 用非空占位串保持语义不变——真实调用在服务端 401, 照样秒退不打真网。
    dead_key = "test-no-real-api-placeholder"

    def _dead_provider():
        return (dead_key, None, saved_model, "anthropic")

    def _apply(key: str, url):
        server.api_client.reset_to(api_key=key, model=saved_model, base_url=url)

    _apply(dead_key, None)
    multi_agent.set_api_config_provider(_dead_provider)
    yield
    _apply(saved_key, saved_url)
    multi_agent.set_api_config_provider(saved_provider_fn)


@contextmanager
def ws_connect(client, session_id: str):
    """建连并消费服务端的首条 busy_sync 快照, 用例内的消息流回到
    "第一条收到的就是首条回复"的既有假设。快照语义本身在 test_server
    的专项用例里验证。"""
    with client.websocket_connect(f"/ws/{session_id}") as ws:
        first = json.loads(ws.receive_text())
        assert first["type"] == "busy_sync", f"expected busy_sync, got {first}"
        second = json.loads(ws.receive_text())
        assert second["type"] == "llm_status", f"expected llm_status, got {second}"
        yield ws
