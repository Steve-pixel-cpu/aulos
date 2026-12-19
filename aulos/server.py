# --- aulos Web UI 后端 (FastAPI) ---
# 复用现有 agent 内核（runtime / api_client / permissions / storage），这里只做"皮":
# 把同步阻塞的 run_turn 丢进工作线程，内核事件经事件循环推回 WebSocket。
#
# 线程模型:
#   事件循环线程 —— WS 收发、REST、把队列里的 JSON 发给浏览器
#   工作线程     —— runtime.run_turn（同步阻塞），内部跑完整工具循环
# 跨线程通道:
#   emit(payload) 用 loop.call_soon_threadsafe 把事件塞进该连接的 asyncio.Queue，
#   sender 协程专职消费队列发送；权限审批回传走 queue.Queue（decide 阻塞等待）。
# 内核零改动挂点（三个代理，全部在事件发生处镜像一份给浏览器）:
#   _LiveClientProxy  — 包住 anthropic 客户端，SSE 流逐事件镜像（真流式正文）
#   EmittingToolRegistry — 工具执行完镜像 tool_result
#   WebPermissionPrompter — 权限询问转发成弹窗，阻塞等浏览器审批

import sys

if __name__ == "__main__":
    # 入口防双执行自举: 本文件作为 PyInstaller 入口 / `python server.py`
    # 以 __main__ 执行时, 下方功能域模块 (server_settings 等) 回投
    # `import server` 会把本文件再完整执行一遍——两份模块副本状态分裂,
    # 第二份在 re-export 处撞上半初始化的 server_settings 直接
    # ImportError (v5.1.0 打包版启动即崩, 2026-10-11)。这里先把真正的
    # 模块副本初始化出来, 入口副本只当跳板: main() 在模块副本的命名
    # 空间里拿 app/全局单例, 全程只有一份状态。
    import os as _os_boot

    sys.path.insert(0, _os_boot.path.dirname(_os_boot.path.dirname(_os_boot.path.abspath(__file__))))
    from aulos.server import main

    sys.exit(main())

import asyncio
# --- AppImage 环境清洗: 必须早于其它导入与任何子进程派生 ---
# Tauri 壳已在启动前剥掉 AppImage/linuxdeploy 注入的污染, 但 onefile
# bootloader 会把 /tmp/_MEIxxx 重新塞回本进程的 LD_LIBRARY_PATH —— 在这里
# 再清洗一次, 工具子进程 (bash 等) 继承干净环境, 不再出现 gst-inspect
# 崩溃于 _gst_value_unique_list_type、音频管线假死 (Ubuntu 24.04 实测)。
# 只删环境变量与过滤路径条目, 无新依赖; 非 AppImage 场景全是无害空跑。
import os as _os_env

_ld_path = _os_env.environ.get("LD_LIBRARY_PATH", "")
_kept = [p for p in _ld_path.split(":")
         if p and ".mount_" not in p and "_MEI" not in p]
if _kept != _ld_path.split(":"):
    _os_env.environ["LD_LIBRARY_PATH"] = ":".join(_kept)
for _gst_var in ("GST_PLUGIN_SYSTEM_PATH", "GST_PLUGIN_SYSTEM_PATH_1_0",
                 "GI_TYPELIB_PATH"):
    _os_env.environ.pop(_gst_var, None)

import base64
import errno
import json
import os
import platform
import queue
import re
import secrets
import select
import shutil
import subprocess
import sys
import threading
import time
import uuid
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from fastapi import Body, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from aulos.api_client import (
    ClaudeApiClient,
    OpenAIApiClient,
    make_api_client,
    normalize_protocol,
    KNOWN_PROTOCOLS,
    THINKING_LEVELS,
    StreamInterrupted,
    WireEvent,
    WireTextDelta,
    WireThinkingStart,
    WireThinkingDelta,
    WireThinkingEnd,
    WireToolStart,
    WireToolEnd,
    WireUsage,
    WireStop,
)
from aulos.config import (USER_DIR, SETTINGS_FILE, ConfigLoader, McpServerConfig,
                    RuntimeConfig, load_providers, save_providers,
                    load_utility_provider, load_utility_provider_setting,
                    save_utility_provider_setting,
                    load_command_allowlist, save_command_allowlist,
                    load_additional_directories, save_additional_directories,
                    load_command_denylist, save_command_denylist,
                    load_sensitive_paths, save_sensitive_paths)
from aulos.main import (
    AUTO_TITLE_LEN,
    TOOLS,
    _attach_mcp_tools,
    build_registry,
    build_runtime,
    repair_interrupted_turn,
    resolve_permission_mode,
    setup_console,
)
from aulos.mcp_client import MCP_TOOL_PREFIX, get_mcp_manager
from aulos import retry

# 远程实例联邦: 多实例注册表 + 会话级请求透传(历史/改题/归档/WS 等)
from aulos.web import remote_instances as remote

from aulos.models import (
    Message,
    Session,
    TextContentBlock,
    ToolContentBlock,
    ToolResultContentBlock,
    ImageContentBlock,
    FileContentBlock,
)
from aulos.permissions import (
    ALLOW_MODE,
    MODE_TO_NAME,
    NAME_TO_MODE,
    PermissionDecision,
    PermissionMode,
    PermissionRequest,
    PermissionResult,
)
from aulos.prompt import ProjectContext, SystemPromptBuilder
from aulos.i18n import t
from aulos.storage import SessionStore
from aulos.tools import ToolRegistry, git_bash_unavailable_reason, TOOL_CANCEL_CHECK
from aulos.runtime import result_meta
from aulos.runtime import TurnInterrupted
from aulos.skills import (SkillError, delete_user_skill, discover_skills,
                    expand_skill_command, install_from_repo,
                    match_skill_command, register_skill_tools,
                    render_skills_section, skill_info, sync_skill_tools)
from aulos.multi_agent import set_api_config_provider
from aulos.agent_tools import get_orchestrator, set_subagent_event_bridge
from aulos import plans as plans_mod
import aulos.radio.music as _music
import aulos.radio.bilibili as _bili

setup_console()  # Windows 控制台 UTF-8 兜底（服务器日志不乱码，与 CLI 同一入口）

# --- 配置来源: 只有 ~/.aulos/settings.json 的 providers/activeProvider
#     （设置页/初始化页写入, 读写逻辑在 config.py）。
#     没有 .env 兜底——未配置时 api_key 为空串照常起服务,
#     前端检测到(/api/settings.configured=false)会弹初始化页引导填写 ---
# --- 装配与共享基座（store/api_client/app/dispatch/镜像）已上移 server_common.py;
# --- 功能域路由（music/bili/pets）拆分至 server_music/_bilibili/_pets。此处
# --- re-export 全部共享名, 既有 `import server` 调用点与测试零改动 ---
from aulos.web.server_common import (  # noqa: E402,F401  re-export
    STORAGE_DIR, store, _pending_sessions, runtime_config,
    API_TOKEN, system_prompt, _mirror_rate_limit_retry, _should_stop_now,
    api_client, _utility_client, app, STATIC_DIR,
    dispatch, _wire_to_frontend, _mirror_on_event,
    _TurnBinding, TurnDispatch,
)


@app.middleware("http")
async def _token_gate(request: Request, call_next):
    """连接门禁: 缺少有效令牌的请求一律 403（API_TOKEN 为空 = 门禁关闭, 供测试）。
    刻意读本模块命名空间的 API_TOKEN 而非 server_common 的——测试以
    monkeypatch.setattr(server, "API_TOKEN", "") 关门禁, patch 的是这里。"""
    if API_TOKEN:
        provided = (request.headers.get("x-aulos-token")
                    or request.cookies.get("aulos_token")
                    or request.query_params.get("token"))
        if provided != API_TOKEN:
            return JSONResponse(
                status_code=403,
                content={"detail": t("server.034")},
            )
    return await call_next(request)


@app.middleware("http")
async def no_cache_shell(request: Request, call_next):
    """页面壳与静态资源禁缓存: 前端迭代频繁, 保证刷新即最新（ETag 未变时仍 304）。"""
    response = await call_next(request)
    p = request.url.path
    if p == "/" or p == "/pet.html" or p.startswith("/static"):
        response.headers["Cache-Control"] = "no-cache"
    return response

# ============================================================================
# 模型供应商配置: 读写归口 config.py（~/.aulos/settings.json 的
# providers / activeProvider 两个 key）, 这里只保留运行态副本
# ============================================================================

# base_url 规范化已上移 api_client.normalize_base_url（CLI 装配 utilityProvider
# 也要用）; 这里留兼容别名, 既有调用点/测试不动。
from aulos.api_client import normalize_base_url as _normalize_base_url  # noqa: E402



def _provider_ready(cfg: dict) -> bool:
    """active 指向的供应商是否可用（启用 + 有接口地址 + 有 key）, 即是否已初始化。
    模型不作为就绪条件: 由用户在「设置 → 模型」里显式添加, 不设默认值。"""
    active = cfg.get("active") or {}
    prov = next((p for p in cfg.get("providers", [])
                 if p.get("id") == active.get("provider")), None)
    return bool(prov and prov.get("enabled") and prov.get("api_key")
                and str(prov.get("base_url") or "").strip())


def _protocol_of(prov: dict) -> str:
    """供应商条目的协议标识（缺失/空 = anthropic, 向后兼容旧配置）。"""
    try:
        return normalize_protocol(prov.get("protocol"))
    except ValueError:
        return normalize_protocol(None)


# LLM 层连通状态（连接指示器的权威源）: ok=True 探测/最近一轮成功,
# False 探测/请求失败, None 未配置或尚未验证。detail = 失败原因摘要。
# 广播给全部活会话连接（全局态, 非会话态）。
_llm_status: dict = {"ok": None, "detail": "", "ts": 0.0}


def _set_llm_status(ok, detail: str = "") -> None:
    """更新 LLM 连通状态并即时广播到所有活会话连接。线程安全:
    worker/探测线程调用, 字典赋值原子; 广播自身逐 emit 容错。"""
    _llm_status["ok"] = ok
    _llm_status["detail"] = detail
    _llm_status["ts"] = time.time()
    for ws in list(_sessions.values()):
        ws.broadcast({"type": "llm_status", "ok": ok, "detail": detail})


def _llm_error_status(e: Exception) -> tuple:
    """worker 轮次异常 → (ok=False, 分类文案+摘要)。认证/连接/限流各说各话,
    其余折叠「请求失败」。文案走 i18n, 摘要截断 120 字符。"""
    if isinstance(e, retry.AuthError):
        reason = t("server.053")
    elif isinstance(e, retry.ConnectionError):
        reason = t("server.054")
    elif isinstance(e, retry.HttpApiError) and e.status_code == 429:
        reason = t("server.055")
    else:
        reason = t("server.056")
    return (False, f"{reason}: {str(e)[:120]}")


def _session_provider_dict(web_session) -> Optional[dict]:
    """会话实际生效的供应商条目: 会话级覆盖优先, 无覆盖回落全局 active。
    与 _resolve_client 的回落逻辑同口径——usage 聚合语义(cache_in_input)
    必须按真正发请求的协议判定, 用全局 active 会在「会话覆盖 A 协议、
    全局是 B 协议」时给错(实测 kithara 会话 glm-anthropic + 全局
    glm-openAI → cache_in_input 误判 true, 命中率 30338%)。"""
    cfg_provider = web_session.model_provider
    active = _provider_cfg.get("active") or {}
    target = cfg_provider or active.get("provider")
    return next((p for p in _provider_cfg.get("providers", [])
                 if p.get("id") == target), None)


def _apply_provider_config(cfg: dict) -> None:
    """把 active 指向的启用供应商应用到 api_client, 并重挂浏览器镜像观察者。

    active 缺失/指向不存在或被禁用的供应商时: 保持未配置空 key（初始化页接管）。
    active 无 model: 只应用连接信息, 模型留待用户显式添加。
    协议与当前单例不同（如 anthropic → openai）时经工厂重建实例; 同协议
    走 configure() 原地换连接信息, 保留 cache 降级等实例内运行态。

    重建实例时必须回写 server_common.api_client: 功能域（server_pets 等）
    `from server_common import api_client` 持有的是那份绑定——只改本模块
    命名空间会让它们拿过期实例（用户配 openai 供应商时桌宠点评永远走
    空 key 兜底, 5 条 test_pets 用例同时假失败, 20261015 实测）。"""
    global api_client
    import aulos.web.server_common as _common   # noqa: PLC0415
    if _provider_ready(cfg):
        active = cfg.get("active") or {}
        prov = next((p for p in cfg.get("providers", [])
                     if p.get("id") == active.get("provider")), None)
        protocol = _protocol_of(prov)
        base_url = _normalize_base_url(prov.get("base_url"), protocol=protocol) or None
        api_key = prov.get("api_key")
        model = active.get("model")   # None/缺失 = 保持当前模型
        if protocol != api_client.protocol:
            # 跨协议切换: 线格式完全不同, 必须换实现（重试/打断/镜像钩子原样平移）。
            # 思考等级保留当前运行值——runtime_config 是启动快照, 用它会把
            # 设置页在运行期改过的全局默认打回旧档。
            api_client = make_api_client(
                protocol, api_key=api_key, model=model or "", base_url=base_url,
                tools=TOOLS, emit_output=False,
                thinking_level=api_client.thinking_level,
                on_retry=_mirror_rate_limit_retry,
                should_stop_provider=_should_stop_now,
                on_event_provider=lambda: _mirror_on_event(dispatch.current_sink()),
            )
            _common.api_client = api_client   # 同步给功能域的 from-import 绑定
        else:
            api_client.configure(
                base_url=base_url,
                api_key=api_key,
                model=model,
            )
    else:
        api_client.reset_to(api_key="", model="", base_url=None)
    _rebuild_utility_client()
    # subagent worker 跟随同一份供应商配置: 每次 spawn 时实时读 api_client
    # 的连接信息（apply 在运行期可反复发生, 工厂闭包引用而非快照）
    set_api_config_provider(_subagent_api_config)
    # 全局 active 变更的可见性: "跟随全局"的会话（runtime._model=None,
    # 通常是还没有模型记录的存量会话）从这一刻起实际请求的就是新全局
    # 模型——不发广播, 前端还显示旧回显值, 就是"显示 A 调用 B"
    # （20261030 实测: 草稿态切 4.7 → 切到老会话续聊, 实际用的 4.7）。
    # 只通知跟随态的会话: 有显式模型记录/固化值的会话不受全局影响。
    # 20261210 加固: 已开过对话（runtime 已组装）的跟随态会话完全不动——
    # 不翻模型也不改显示。它显示的旧值就是它正在执行的值, 一致; 全局切换
    # 后若发 model_changed 会把显示改成新全局, 而执行端 runtime._model
    # 仍是旧值, 又退回「显示 A 调用 B」。跟随态历史会话的下一次轮次入口
    # （user 分支）有 _pin_session_model 兜底固化, 那时才跟着全局走一次。
    active = cfg.get("active") or {}
    if active.get("provider") and active.get("model"):
        for ws in list(_sessions.values()):
            if (ws.model_provider is None and ws.model_id is None
                    and ws.runtime is None):
                ws.broadcast({
                    "type": "model_changed",
                    "session_id": ws.session_id,
                    "provider_id": str(active["provider"]),
                    "model_id": str(active["model"]),
                })


def _rebuild_utility_client() -> None:
    """side-call 专用 client: 主供应商配置变化时一并重建。未配置/无效 =
    None, side-call 回落主模型（与未配置前一致）。"""
    global _utility_client
    uprov = load_utility_provider()
    if not uprov:
        _utility_client = None
    else:
        protocol = _protocol_of(uprov)
        _utility_client = make_api_client(
            protocol, api_key=uprov.get("api_key") or "",
            model=uprov.get("model") or api_client.model or "",
            base_url=_normalize_base_url(uprov.get("base_url"), protocol=protocol) or None,
            tools=TOOLS, emit_output=False,
            thinking_level="low",
        )
    # 即时热更新到所有活会话: load_runtime_for 仅在组装时拷贝一次引用,
    # 不推的话已开会话（尤其配置前组装的, 引用还是 None）永远拿旧值,
    # "立即生效"沦为只在重启后成立。图片转述缓存按图 sha 键, 新旧
    # client 通用, 无需清理。
    for ws in _sessions.values():
        if ws.runtime is not None:
            ws.runtime.set_utility_client(_utility_client)


def _subagent_api_config() -> tuple[str, Optional[str], str, str]:
    """multi_agent worker 工厂: 直接镜像 Leader 的 api_client 连接信息
    （key/base_url/model/protocol）。"""
    return (api_client.api_key, api_client.base_url, api_client.model,
            api_client.protocol)


def _api_client_for(web_session):
    """会话请求所用的 api_client: 模型跟随全局（含同 provider 内换模型,
    per-call model 参数覆盖）→ 共享全局单例; 指向其他 provider → 按该
    供应商配置构建会话专属 client（钩子与全局一致, 浏览器镜像/限流退避/
    打断）。会话专属实例缓存复用, provider 配置变化时重建。"""
    cfg_provider = web_session.model_provider
    active = _provider_cfg.get("active") or {}
    if not cfg_provider or cfg_provider == active.get("provider"):
        web_session.api_client = None
        return api_client
    prov = next((p for p in _provider_cfg.get("providers", [])
                 if p.get("id") == cfg_provider), None)
    if not prov or not prov.get("enabled"):
        # 供应商被删/禁用: 回落全局 client, 清掉无效覆盖。回落必须广播:
        # 此前是静默的——UI 还显示已删供应商的旧模型, 实际请求已换全局
        # active 的模型（显示 A 调用 B, 20261030 实测）。幂等: 记录本来
        # 就是空（已是跟随态）时不重复发。
        had_override = web_session.model_provider is not None
        web_session.model_provider = None
        web_session.model_id = None
        web_session.api_client = None
        if had_override:
            active_now = _provider_cfg.get("active") or {}
            web_session.broadcast({
                "type": "model_changed",
                "session_id": web_session.session_id,
                "provider_id": active_now.get("provider"),
                "model_id": active_now.get("model"),
            })
        return api_client
    protocol = _protocol_of(prov)
    base_url = _normalize_base_url(prov.get("base_url"), protocol=protocol) or None
    cached = web_session.api_client
    if (cached is not None and cached.protocol == protocol
            and cached.api_key == (prov.get("api_key") or "")
            and (cached.base_url or None) == base_url):
        return cached
    web_session.api_client = make_api_client(
        protocol, api_key=prov.get("api_key") or "",
        model=web_session.model_id or "", base_url=base_url,
        tools=TOOLS, emit_output=False,
        thinking_level=runtime_config.thinking_level(),
        max_output_tokens=runtime_config.max_output_tokens(),
        on_retry=_mirror_rate_limit_retry,
        should_stop_provider=_should_stop_now,
        on_event_provider=lambda: _mirror_on_event(dispatch.current_sink()),
    )
    return web_session.api_client


# --- 会话级系统提示（拆分时从装配段归位到此: 仅 server 主流程使用）---
def _session_system_prompt(workdir: Optional[str]) -> list:
    """按会话工作目录构建系统提示: 注入真实的 cwd/日期/CLAUDE.md 指令
    文件。没有 workdir 时回落全局默认（与旧行为一致）。环境段位于缓存
    边界之后, 会话间不同不影响静态前缀的 prompt 缓存。没有这一步, 模型
    看到的 Working directory 是 unknown——正是它开局跑 pwd && ls 探路、
    用散弹枪 glob 乱扫的直接原因。"""
    if not workdir:
        base = list(system_prompt)
    else:
        ctx = ProjectContext.discover(
            Path(workdir), datetime.now().strftime("%Y-%m-%d"))
        base = (
            SystemPromptBuilder()
            .with_os(platform.system(), platform.release())
            .with_project_context(ctx)
            .build()
        )
    # 技能清单挂在尾部追加段: name+description 而已, 量级小且不碰静态前缀
    skills_section = render_skills_section(
        discover_skills(Path(workdir) if workdir else Path.cwd(), USER_DIR))
    if skills_section:
        base.append(skills_section)
    return base

MAX_CONCURRENT_TURNS = 4  # 已废弃硬编码默认值, 仅为向后兼容保留常量名
def _untitled() -> str:
    return t("server.001")  # 函数化: import 期固化会把宿主语言冻结进常量
_CANCEL_SENTINEL = "__cancelled__"


def _api_config_for_session(session_id: Optional[str]
                            ) -> tuple[str, Optional[str], str, str]:
    """会话的 API 连接四元组（供 multi_agent worker 跟随会话模型）。

    从会话解析连接信息, 不构建新 client: 存活会话 → 其专属 client（跨
    provider 模型）或全局 client; 未知/无绑定 → 全局 client。模型取会话
    覆盖值（同 provider 的覆盖只存在于 per-call 参数, 不在 client.model
    上, 必须显式带上）, 无覆盖则跟随 client 默认。子代理由此与 Leader
    用同一份连接信息与模型。"""
    web_session = _sessions.get(session_id) if session_id else None
    if web_session is not None:
        client = _api_client_for(web_session)
        model = web_session.model_id or client.model
    else:
        client = api_client
        model = client.model
    return (client.api_key, client.base_url, model, client.protocol)


# 活会话注册表: 声明必须早于首次 _apply_provider_config（模块装载期即
# 调用, 其内部 _rebuild_utility_client 要遍历活会话热更新 utility
# client 引用）——原先在 WebSession 类之后才初始化, 那条路径会踩
# NameError。导入期不可能有请求进来, 空 dict 即正确初值; 带引号的注解
# 不求值, WebSession 在文件后部定义也不受影响。
_sessions: "dict[str, WebSession]" = {}

_provider_cfg = load_providers()
_apply_provider_config(_provider_cfg)


def _reconcile_orphan_agents() -> None:
    """启动对账: 上次进程死亡遗留的 running 孤儿标记为 failed。

    挂 startup 事件而非 import 时执行: 测试的 TestClient 不进 lifespan,
    跑测试不会动真实的 agents 目录。"""
    n = get_orchestrator().reconcile_orphans()
    if n:
        print(f"[aulos] 启动对账: {n} 个上次进程遗留的 running agent 已标记为 failed")


# 20261215: 不再直接挂 startup——见文件后部 _startup_maintenance（后台线程执行，
# Application startup complete 不再等 250+ 会话文件扫盘）。


def _subagent_event_sink(session_id: Optional[str]):
    """agent_tools 的 spawn 路径经此捕获当前会话的事件 sink（Web 端）。

    返回的 callable 可从任意线程调用（worker 线程事件镜像）: 逐个 emit
    包 try/except, 单个连接断开不影响其余订阅者。CLI 未设置 bridge,
    不会走到这里。

    (2026-10-21) 双写: 广播的同时把事件累积进持久化缓冲, 定期冲刷成
    SessionStore 的 subagent_stream 记录——重启/回放时子代理面板按真实
    流重建, 替代旧 manifest 摘要回填。缓冲以工具事件(tool_use/tool_result)
    为分界批量冲刷: text/thinking delta 原地合并, 文件不随 delta 条数
    膨胀。worker 线程调用 → 缓冲操作全程持锁。"""
    if not session_id or session_id not in _sessions:
        return None

    web_session = _sessions[session_id]
    # 同会话复用已有 persister, 不新建——每次调用都换实例会让 worker
    # 手里攥着旧实例、终态 ok 写进被顶掉的缓冲, 磁盘上永远 ok=None
    # （真实事故: cancel 端点另取 sink → 新 persister 空缓冲, finish()
    # 无流可冲, 已取消的子代理重启后仍被判"运行中"）。persister 全程
    # 持锁, 跨线程共用同一实例是设计内的。
    persister = _SUBAGENT_PERSISTERS.get(session_id)
    if persister is None:
        persister = _StreamPersister(session_id)
        _SUBAGENT_PERSISTERS[session_id] = persister

    # emits 为空（spawn 恰逢所有连接断开）不再整条丢弃: 广播空转
    # (broadcast 对零连接安全), 流仍写持久化缓冲——重连后走历史
    # 回放路径重建面板。此前这里直接 return None, worker 的整条
    # 事件流既不广播也不入库, 断连窗口内 spawn 的子代理重连后面板
    # 空白、卡片永远"运行中"。
    def _sink(payload: dict) -> None:
        web_session.broadcast(payload)
        persister.feed(payload)

    return _sink


class _StreamPersister:
    """单会话的子代理流持久化缓冲（多 agent 共用一把锁）。

    feed() 由 worker 线程经事件镜像调用; finish() 由终态广播点调用。
    持久化失败一律吞掉——它是增强路径, 绝不能影响实时广播/任务执行。"""

    def __init__(self, session_id: str):
        self._session_id = session_id
        self._lock = threading.Lock()
        # agent_id -> {"events": [...], "ok": None, "dur": None}
        self._buf: dict[str, dict] = {}

    def feed(self, payload: dict) -> None:
        ptype = payload.get("type", "")
        if ptype == "subagent_done":
            # 终态信封: 冲刷剩余缓冲并补 ok/duration（worker 收尾点）
            agent_id = payload.get("agent_id") or ""
            status = payload.get("status", "")
            if agent_id and status in ("completed", "failed", "error"):
                self.finish(agent_id, status == "completed",
                            payload.get("duration_s"))
            return
        if ptype != "subagent_event":
            return
        agent_id = payload.get("agent_id") or ""
        event = payload.get("event") or {}
        etype = event.get("type", "")
        with self._lock:
            b = self._buf.setdefault(
                agent_id, {"events": [], "ok": None, "dur": None})
            # delta 原地合并: 同类型连续 delta 拼接, 大幅减少记录条数
            if etype in ("text_delta", "thinking_delta") and b["events"]:
                last = b["events"][-1]
                if last.get("type") == etype:
                    last["text"] = str(last.get("text", "")) + \
                        str(event.get("text", ""))
                    return
            b["events"].append(event)
            # 工具事件是自然分界: 冲刷缓冲, 避免进程崩溃丢整段流
            if etype in ("tool_use_started", "tool_use", "tool_result",
                         "user_message"):
                self._flush_locked(agent_id, b)

    def finish(self, agent_id: str, ok: bool, duration_s=None) -> None:
        """worker 终态: 冲刷剩余缓冲并补 ok/duration。"""
        with self._lock:
            b = self._buf.get(agent_id)
            if b is None:
                return
            b["ok"] = ok
            b["dur"] = duration_s
            self._flush_locked(agent_id, b)
            self._buf.pop(agent_id, None)

    def _flush_locked(self, agent_id: str, b: dict) -> None:
        if not b["events"] and b["ok"] is None:
            return
        try:
            store.append_subagent_stream(
                self._session_id, agent_id, b["events"],
                ok=b["ok"], duration_s=b["dur"])
        except Exception:
            pass
        b["events"] = []

    def snapshot(self) -> dict[str, dict]:
        """各 agent 未冲刷缓冲的只读快照（运行中刷新追平用）。

        delta 在工具事件分界才落盘, 断开窗口内新连接只能从磁盘读到
        上一个分界之前的内容——这里把仍在内存里的尾部事件并进去,
        /messages 响应即可覆盖"上次冲刷 → 现在"的缺口。不清空缓冲:
        下一批冲刷会整段重复写, 由 get_subagent_streams 的续接语义
        聚合（重复事件由前端幂等渲染, 文本 delta 重放只是重画同段）。"""
        with self._lock:
            return {aid: {"events": list(b["events"]),
                          "ok": b["ok"], "duration_s": b["dur"]}
                    for aid, b in self._buf.items() if b["events"]}


def merge_stream_snapshots(streams: dict[str, dict],
                           session_id: Optional[str]) -> dict[str, dict]:
    """磁盘流记录 + 运行中 persister 内存缓冲 → 前端回放用的完整视图。

    运行中的 agent 磁盘上可能只有到上个工具分界的事件; 快照尾部
    (未冲刷 delta) 追加到对应 agent 的 events 之后, ok 保持 None——
    前端据此保持"运行中"卡片态而不是假绿。

    Manifest 终态对账（兜底）: ok=None 且 manifest 已终态 → 按 manifest
    纠偏（ok/duration）。历史事故链路造成的 ok 丢失（persister 被顶掉/
    worker 卡在长工具调用里没发 done 就被杀）会让流记录永远 None, 重启
    后回放把已死的 worker 当运行中——manifest 的 failed/completed 是
    终态权威（_persist_terminal_state 原子落盘, 且不可降级覆盖）。"""
    merged = {aid: dict(s) for aid, s in streams.items()}
    try:
        for m in get_orchestrator().list_agents():
            aid = m.agent_id
            if m.status not in ("completed", "failed"):
                continue
            agg = merged.get(aid)
            if agg is not None and agg.get("ok") is None:
                failed = m.status == "failed"
                merged[aid] = dict(agg, ok=not failed,
                                   duration_s=agg.get("duration_s"))
    except Exception:
        pass                       # 编排器不可用（CLI/测试桩）: 原样返回
    p = _SUBAGENT_PERSISTERS.get(session_id or "")
    if p is None:
        return merged
    snap = p.snapshot()
    if not snap:
        return merged
    for aid, tail in snap.items():
        agg = merged.setdefault(
            aid, {"events": [], "ok": None, "duration_s": None})
        agg["events"] = list(agg.get("events") or []) + list(tail["events"])
    return merged


_SUBAGENT_PERSISTERS: dict[str, _StreamPersister] = {}


set_subagent_event_bridge(_subagent_event_sink)


def _session_stop_flag(session_id: str) -> Optional[Callable[[], bool]]:
    """agent_tools 的 spawn 路径经此捕获当前会话的停止旗标（B3: 用户点
    停止 → stop_requested=True → worker 的 run_cancel_check 打断）。

    返回的 callable 可从 worker 线程调用（读布尔字段, 无锁安全）。
    CLI 未设置 bridge, 不会走到这里。"""
    if not session_id or session_id not in _sessions:
        return None
    web_session = _sessions[session_id]
    return lambda: web_session.stop_requested


from aulos.agent_tools import set_session_stop_bridge
set_session_stop_bridge(_session_stop_flag)


def _stream_tail_of(session_id: str, agent_id: str,
                    max_chars: int = 1500) -> str:
    """agent_tools 的流尾部桥: 指定子代理最近活动的紧凑文本视图。

    数据源 = 磁盘流记录 + persister 未冲刷缓冲（同 /messages 的合并
    口径）, 从尾往前收集事件直到字符预算。agent_status 运行中附加此
    尾部, Leader 在对话通道即可"随时看输出"。查无流返回空串。"""
    try:
        streams = merge_stream_snapshots(
            store.get_subagent_streams(session_id), session_id)
    except Exception:
        return ""
    agg = streams.get(agent_id)
    if not agg:
        return ""
    lines: list[str] = []
    used = 0
    for ev in reversed(agg.get("events") or []):
        et = ev.get("type", "")
        if et == "tool_use_started":
            line = f"→ {ev.get('name', '?')} (started)"
        elif et == "tool_use":
            inp = str(ev.get("input", ""))[:120]
            line = f"→ {ev.get('name', '?')} {inp}".rstrip()
        elif et == "tool_result":
            mark = "!" if ev.get("is_error") else "✓"
            out = str(ev.get("output", ""))
            line = f"{mark} {ev.get('name', '?')} -> {out[:120]}".rstrip()
        elif et == "text_delta":
            line = f"» {str(ev.get('text', ''))[:200]}"
        elif et == "thinking_delta":
            line = f"… {str(ev.get('text', ''))[:120]}"
        elif et == "user_message":
            line = f"task: {str(ev.get('text', ''))[:120]}"
        else:
            continue
        if used + len(line) > max_chars:
            break
        lines.append(line)
        used += len(line) + 1
    lines.reverse()
    return "\n".join(lines)


from aulos.agent_tools import set_stream_tail_bridge
set_stream_tail_bridge(_stream_tail_of)


class EmittingToolRegistry(ToolRegistry):
    """委托真实 registry 执行；执行完把 tool_result 推给浏览器。

    被权限拒绝的工具到不了这里（runtime 直接生成 error result），不会产生假结果。
    执行时从 dispatch 取本轮绑定的会话工作目录注入工具（bash 的 cwd、
    读写文件的相对路径解析基点）。并行执行时本方法跑在池线程上, 依靠
    runtime 提交任务时的 contextvars 快照拿到本轮绑定。
    """

    def __init__(self, inner: ToolRegistry):
        super().__init__()
        self._inner = inner

    def execute(self, name: str, tool_input_json: str,
                tool_use_id: Optional[str] = None) -> str:
        emit = dispatch.current()
        t0 = time.monotonic()
        try:
            result = self._inner.execute(
                name, tool_input_json, workdir=dispatch.current_workdir())
        except Exception as e:
            if emit:
                emit({"type": "tool_result", "id": tool_use_id, "name": name,
                      "input": tool_input_json, "output": str(e), "is_error": True,
                      "duration_ms": int((time.monotonic() - t0) * 1000)})
            raise
        if emit:
            payload = {"type": "tool_result", "id": tool_use_id, "name": name,
                       "input": tool_input_json, "output": str(result),
                       "is_error": False,
                       "duration_ms": int((time.monotonic() - t0) * 1000)}
            meta = result_meta(result)   # ToolOutput._meta（write_file 的 diff 等）
            if meta:
                payload["result_meta"] = meta
            emit(payload)
        return result


# MCP 连接是启动最慢的一环（用户 5 台服务器实测 ~1.3s）且只影响工具能力,
# 不该挡首屏: 这里的 registry 先只装内置/浏览器/技能工具, MCP 由 main()
# 在 uvicorn 起来前启动的后台线程补挂（见 _warm_mcp_tools）。测试不跑
# main(), event 预置为已就绪, 不会卡住任何用例。
registry = EmittingToolRegistry(build_registry(
    skills=discover_skills(Path.cwd(), USER_DIR)))

_mcp_ready = threading.Event()
_mcp_ready.set()   # 默认就绪: 未触发预热（测试/CLI import）时不阻塞首轮


def _warm_mcp_tools() -> None:
    """后台连接 MCP 并补挂工具; 首轮若先到会等 _mcp_ready（最多 4s）。

    连接失败/超时也置 event: MCP 是增强能力, 不能挡住对话。"""
    servers = runtime_config.mcp_servers()
    try:
        if servers:
            _attach_mcp_tools(registry._inner, servers)
    except Exception as exc:
        print(f"[aulos] MCP 后台连接跳过: {exc}", flush=True)
    finally:
        _mcp_ready.set()


# ============================================================================
# 事件出口包装 + 权限桥接
# ============================================================================

class TurnEmitter:
    """每轮事件出口: 线程安全转发 + 补齐 tool_use/tool_result 的配对 id。

    runtime 直传 tool_use_id 时（并行执行后结果按完成序到达, FIFO 不可靠）
    按显式 id 配对并从待配队列摘除; 旧式无 id 的事件（权限拒绝路径）退回
    FIFO——弹出最老的一个补进去, 前端按 id 精确配对卡片。
    """

    def __init__(self, sink: Callable):
        self._sink = sink
        self._pending_tool_ids: list[str] = []

    def __call__(self, payload: dict) -> None:
        ptype = payload.get("type")
        if ptype == "tool_use":
            if payload.get("id"):
                self._pending_tool_ids.append(payload["id"])
        elif ptype == "tool_result":
            if payload.get("id"):
                # 并行下结果乱序到达: 按真实 id 摘除, 不按到达序猜
                if payload["id"] in self._pending_tool_ids:
                    self._pending_tool_ids.remove(payload["id"])
            else:
                payload["id"] = (
                    self._pending_tool_ids.pop(0) if self._pending_tool_ids else None
                )
        self._sink(payload)


def _deny(tool_name: str, reason: str) -> PermissionResult:
    return PermissionResult(decision=PermissionDecision.DENY, reason=reason)


class WebPermissionPrompter:
    """阻塞式 prompter: decide() 在工作线程挂起等待，浏览器审批结果经 resolve() 送达。

    超时 / stale 响应 / 被打断（stop、断连）一律朝安全侧 DENY。
    每轮对话新建一个实例，同一时刻只有一个 decide 在等（runtime 串行处理 tool_use）。
    """

    def __init__(self, emit: Callable,
                 on_plan_approved: Optional[Callable[[], None]] = None,
                 session_id: str = ""):
        self._emit = emit
        self._on_plan_approved = on_plan_approved
        self._session_id = session_id or ""
        self._responses: "queue.Queue[tuple[str, bool]]" = queue.Queue()
        self._seq = 0
        self._cancelled = False
        self._pending_plan_id: Optional[str] = None   # 挂起中的 present_plan 请求 id
        self._plan_record_id: Optional[str] = None    # 本请求对应的 plans 记录 id
        # 本轮已批准的 (request_id, plan_record_id): worker 正常收口时
        # 逐个回写 completed 并广播 plan_completed（打断/异常轮不回写）
        self._approved_plans: list[tuple[str, str]] = []

    def decide(self, request: PermissionRequest) -> PermissionResult:
        if self._cancelled:
            return self._finish_deny(request, t("server.002"))
        self._seq += 1
        request_id = f"perm-{self._seq}"
        if request.tool_name == "present_plan":
            self._pending_plan_id = request_id
            # 弹卡即存盘: 计划全文持久化到 ~/.aulos/plans/, 决议落地后
            # 回写状态（下方覆盖批准/拒绝/隐性否决/cancel 全部出口）。
            # 存储抖动绝不影响权限链: save/set 内部均吞异常。
            try:
                plan_input = request.input
                if isinstance(plan_input, str):
                    plan_input = json.loads(plan_input)
                self._plan_record_id = plans_mod.save_plan(
                    self._session_id,
                    str((plan_input or {}).get("plan") or ""))
            except Exception:
                self._plan_record_id = None
        else:
            self._plan_record_id = None
        try:
            result = self._decide_inner(request, request_id)
            # 决议落地: 按结果回写计划状态（仅 present_plan 请求有记录）
            if (request.tool_name == "present_plan"
                    and self._plan_record_id is not None):
                approved = (result is not None
                            and result.decision == PermissionDecision.ALLOW)
                plans_mod.set_plan_status(
                    self._plan_record_id,
                    "approved" if approved else "rejected")
                if approved:
                    self._approved_plans.append((request_id, self._plan_record_id))
            return result
        finally:
            if request.tool_name == "present_plan":
                self._pending_plan_id = None

    def _decide_inner(self, request: PermissionRequest,
                      request_id: str) -> PermissionResult:
        # 先推弹窗再阻塞等待——顺序反了浏览器永远收不到弹窗
        self._emit({
            "type": "permission_request",
            "request_id": request_id,
            "tool_name": request.tool_name,
            "input": request.input,
            "current_mode": request.current_mode.as_str(),
            "required_mode": request.required_mode.as_str(),
            "detail": request.detail,
            "escalation": request.escalation,
        })
        # 不设超时地等待审批（用户明确要求取消 120s 自动拒绝）:
        # 只被 resolve() / cancel()（stop、断连）解除, 弹窗可见就一直等。
        result = None
        approved_flag = False
        while True:
            try:
                got_id, approved = self._responses.get()
            except queue.Empty:
                continue
            if got_id == _CANCEL_SENTINEL:
                # cancel 打断（stop/断连/计划追加接力）: 与手动拒绝走同一
                # 理由回流（"修订后再弹"）, 但 stop_requested 已置位, 内核
                # 在下一个流事件即抛 TurnInterrupted, 模型不会真的修订。
                result = self._finish_deny(
                    request,
                    "Plan rejected by the user. Revise the plan per the "
                    "feedback and present it again with present_plan.")
                break
            if got_id != request_id:
                continue  # stale/重放的响应，忽略
            approved_flag = approved
            if approved:
                # 计划批准 = 模式升级的触发点: plan → workspace-write,
                # 升级回调在 _start_turn 注入（拿得到 web_session）。
                # 先升级再回事件, 前端收卡时 mode_changed 已在路上。
                if (request.tool_name == "present_plan"
                        and self._on_plan_approved is not None):
                    try:
                        self._on_plan_approved()
                    except Exception:
                        pass
                    result = PermissionResult(
                        decision=PermissionDecision.ALLOW,
                        reason="Plan approved. Implement it now.")
                else:
                    result = PermissionResult(
                        decision=PermissionDecision.ALLOW, reason="user said yes!")
            elif request.tool_name == "present_plan":
                # 计划被拒: 不产生 tool_result 卡, 理由回流让模型修订计划
                result = self._finish_deny(
                    request,
                    "Plan rejected by the user. Revise the plan per the "
                    "feedback and present it again with present_plan.")
            else:
                result = self._finish_deny(
                    request, f"User denied permission to run {request.tool_name}!")
            break
        # 决议落地即广播: 多窗口/桌宠/REST 任一处批复、或打断自动拒绝,
        # 所有连接的审批卡统一定格（前端 onPermissionResolved 消费）。
        # 此前从不广播, 别处批过的请求主窗永远停在"待确认", 按钮点击
        # 全部落空——打断后残留的死卡就是这么来的。
        self._emit_resolved(request_id, approved_flag)
        return result

    def _emit_resolved(self, request_id: str, approved: bool) -> None:
        """permission_resolved 广播。决议已定, 广播失败不影响结果本身。"""
        try:
            self._emit({"type": "permission_resolved",
                        "request_id": request_id, "approved": approved})
        except Exception:
            pass

    def resolve(self, request_id: str, approved: bool) -> None:
        """事件循环侧: 浏览器的审批结果送达。"""
        self._responses.put((request_id, approved))

    def pending_plan_request_id(self) -> Optional[str]:
        """事件循环侧: 当前挂起的 present_plan 请求 id（无则 None）。

        decide() 在工作线程阻塞等待, _pending_request_id 由它写入;
        事件循环线程只读, 供"继续聊天隐性否决计划"判断用。"""
        return self._pending_plan_id

    def approved_plan_ids(self) -> list[tuple[str, str]]:
        """本轮已批准的 (request_id, plan_record_id) 列表（拷贝）。

        worker 正常收口时消费: 回写 completed + 广播 plan_completed。
        打断/异常轮次不消费——实施没跑完, 语义上不算完成, 保留 approved。"""
        return list(self._approved_plans)

    def cancel(self) -> None:
        """打断等待（stop / 断连）: 立即解除 decide 阻塞并朝安全侧拒绝。"""
        self._cancelled = True
        self._responses.put((_CANCEL_SENTINEL, False))

    def _finish_deny(self, request: PermissionRequest, reason: str) -> PermissionResult:
        # 拒绝结果的 tool_result 镜像不再从这里发: 终局结果统一由
        # runtime 的 on_tool_finalized 回调发射（带显式 tool_use_id,
        # 多工具批次下 FIFO 补 id 会错位配对）。present_plan 的
        # plan_rejected 标记同样移到回调侧（见 _emit_finalized_tool_result）。
        return _deny(request.tool_name, reason)


# ============================================================================
# 每连接会话状态 + runtime 装配
# ============================================================================

class WebSession:
    """一个会话的运行态。字段各归各线程读写，无需加锁:

    - 事件循环侧: prompter 登记、busy/stop 标记
    - 工作线程侧: runtime、persisted_count（本轮落盘起点）、last_uuid（落盘链尾）
    """

    def __init__(self, session_id: str):
        self.session_id = session_id
        self.runtime = None            # 懒构建: 首条消息时才组装（恢复历史）
        self.last_uuid: Optional[str] = None
        self.persisted_count = 0       # 已落盘的消息条数（本轮从这之后保存）
        self.busy = False              # 并发守卫: 一轮对话进行中
        self.stop_requested = False
        self.titled = store.get_title(session_id) is not None  # 自动命名一次
        self.workdir = store.get_workdir(session_id)  # 会话工作目录（项目）
        # 会话级思考等级: 初值取"运行中的全局默认"（api_client; POST
        # /api/settings 维护的那份）。runtime_config 持有的是启动时的
        # 磁盘快照——设置页在运行期改档后, 快照不会跟着变, 用它会让
        # 新会话静默回落旧档位。切换只影响本会话（runtime 注入）。
        self.thinking_level = api_client.thinking_level
        # 会话级权限模式: 基础模式 + 计划开关, 双状态独立叠加。持久值优先
        # （重启不丢）, 没有记录回落全局默认; 下拉框切换只影响本会话,
        # 全局设置页改的是"新会话的默认值"。旧记录里的 "plan"/"read-only"
        # （只读模式时代）已在存储层归一为基础模式 + 计划开。
        persisted_mode_name, persisted_plan = store.get_permission_mode(session_id)
        persisted_mode = NAME_TO_MODE.get(persisted_mode_name or "")
        self.permission_mode = persisted_mode or app_state.permission_mode
        self.plan_active = (persisted_plan if persisted_mode is not None
                            else app_state.plan_active)
        # 会话级模型: 持久值优先（重启不丢）; 无记录的会话在首轮开跑时把
        # 当时的全局 active 固化为自己的模型并落盘（见 _pin_session_model）
        # ——不再"跟随全局", 全局切换只影响之后新建的会话
        self.model_provider, self.model_id = store.get_model(session_id)
        self.api_client = None          # 会话专属 client（跨 provider 模型时构建）
        self.prompter: Optional[WebPermissionPrompter] = None
        # 排队区: 本轮进行中用户追加的后续消息（事件循环线程读写）,
        # 当前轮结束后由 _start_pending_turn 接力开跑。
        # 项为 {qid, text, attachments}——qid 由前端生成、随消息透传,
        # 排队操作（立即/删除/接力开跑）都按 qid 配对, 不再按文本匹配
        self.pending: list[dict] = []
        # 事件出口集合: 同一会话可能被多个窗口/标签打开, 事件广播给所有连接,
        # 连接断开时自动移除（key 为连接序号）
        self.emits: dict[int, Callable] = {}
        self._conn_seq = 0
        self.loop = None                       # 事件循环（worker 用它调度接力）

    def add_emit(self, emit: Callable) -> int:
        self._conn_seq += 1
        self.emits[self._conn_seq] = emit
        return self._conn_seq

    def remove_emit(self, token: int) -> None:
        self.emits.pop(token, None)

    def broadcast(self, payload: dict) -> None:
        for em in list(self.emits.values()):
            try:
                em(payload)
            except Exception:
                pass


class AppState:
    """全局生效的设置（Web 顶栏）: 思考等级在 api_client 上，权限模式在这里。
    权限 = 基础模式 + 计划开关双状态——设置页是"新会话的默认值"。"""

    def __init__(self, mode: PermissionMode, plan: bool = False):
        self._mode = mode
        self.plan_active = plan

    @property
    def permission_mode(self) -> PermissionMode:
        return self._mode

    def set_permission_mode(self, mode: PermissionMode) -> None:
        self._mode = mode


app_state = AppState(*resolve_permission_mode(runtime_config))


def get_or_create_web_session(session_id: str) -> WebSession:
    if session_id not in _sessions:
        _sessions[session_id] = WebSession(session_id)
    return _sessions[session_id]


def _emit_finalized_tool_result(tool_block, result_msg) -> None:
    """runtime 终局回调: 拒绝/拦截的 tool_result 镜像（带显式 id 精确配对）。

    工作线程内调用, dispatch.current() 拿到本轮 TurnEmitter; CLI/无绑定时
    静默。present_plan 被拒保留 plan_rejected 标记——前端计划卡自渲染拒绝态,
    收到该标记不再补失败工具卡。"""
    emit = dispatch.current()
    if emit is None:
        return
    outputs = [b.output for b in result_msg.content
               if isinstance(b, ToolResultContentBlock)]
    payload = {
        "type": "tool_result",
        "id": tool_block.id,
        "name": tool_block.name,
        "input": tool_block.input,
        "output": "\n".join(outputs),
        "is_error": True,
        "denied": True,
    }
    if tool_block.name == "present_plan":
        payload["plan_rejected"] = True
    emit(payload)


def _pin_session_model(web_session: WebSession) -> None:
    """无显式模型记录的会话: 把当前全局 active 固化为该会话的模型并落盘。

    全局 active 的改动（草稿态下拉 / 设置页）只应影响之后新建的会话; 此前
    无记录的会话持续"跟随全局", 改一次全局会把所有存量会话的模型一起掀翻
    （显示与执行同时变）。在首轮 runtime 组装前调用, 组装取的就是固化值。
    已有显式记录的会话不动; 全局未配置时不落垃圾记录, 维持跟随语义。

    20261210 修复: 原实现要求 active 模型在该供应商 models 列表里枚举过,
    否则静默 return——自定义 OpenAI 兼容端点常常不枚举模型, 这些会话永远
    固化不了, 之后任何一次全局切换都会把正在对话的它连模型带显示一起掀翻
    （"另一会话的模型干扰本会话"）。改为: 供应商存在且启用即固化, 模型
    不在列表也照记——列表只是展示辅助, 不是有效性判据。"""
    if web_session.model_id is not None:
        return
    active = _provider_cfg.get("active") or {}
    prov = next((p for p in _provider_cfg.get("providers", [])
                 if p.get("id") == active.get("provider") and p.get("enabled")), None)
    if prov is None or not active.get("model"):
        return
    web_session.model_provider = str(active["provider"])
    web_session.model_id = str(active["model"])
    store.set_model(web_session.session_id,
                    web_session.model_provider, web_session.model_id)
    # 固化即广播: 固化发生在首条用户消息的处理途中, 此前该会话在前端的
    # 模型显示多半是"跟随全局"的回显值——全局切换后旧值就错了。不发这条,
    # 用户看到的是显示 A、调用 B（20261030 实测）。
    web_session.broadcast({
        "type": "model_changed",
        "session_id": web_session.session_id,
        "provider_id": web_session.model_provider,
        "model_id": web_session.model_id,
    })


def _backfill_session_models() -> int:
    """存量无模型记录的会话按当前全局 active 回填（启动时一次）。

    "创建即固化"（api_create_session）之前建的会话可能一直没有模型记录:
    固化机制要等首条消息, 空窗期内被全局切换波及过、或固化时全局无效的
    会话永远缺记录。回填让"全局切换只影响之后新建的会话"对所有存量会话
    立即成立。跟随语义本身仍保留: 空窗期后依然可能出现无记录会话（如
    固化时全局无效）, 这类会话续聊时 _pin_session_model 兜底。
    返回回填的会话数（供启动日志）。"""
    active = _provider_cfg.get("active") or {}
    prov = next((p for p in _provider_cfg.get("providers", [])
                 if p.get("id") == active.get("provider") and p.get("enabled")), None)
    if prov is None or not active.get("model"):
        return 0   # 全局无效: 维持跟随语义, 不落垃圾记录
    n = 0
    for sid in store.list_sessions():
        # 复用元数据缓存的 _has_model_record: 区分「无记录」与「显式清空
        # 覆盖」（有 ModelRecord 但 model_id=None 表示用户主动跟随全局, 不
        # 应被启动回填改写成 active）
        if not store.session_has_model_record(sid):
            store.set_model(sid, str(active["provider"]), str(active["model"]))
            n += 1
    return n


def _startup_backfill_models() -> None:
    try:
        n = _backfill_session_models()
        if n:
            print(f"[aulos] backfilled session models: {n} session(s) "
                  f"pinned to global active", flush=True)
    except Exception as exc:   # 回填失败不挡启动
        print(f"[aulos] session model backfill skipped: {exc}", flush=True)


# 20261215: 与孤儿对账一起挪到 _startup_maintenance 后台线程。


def load_runtime_for(web_session: WebSession) -> None:
    """组装 runtime: 有历史则先恢复（与 CLI 共享同一份存储）。"""
    if web_session.runtime is not None:
        return
    msgs, last_uuid = store.load_session(web_session.session_id)
    web_session.runtime = build_runtime(
        session=Session(messages=msgs),
        api_client=_api_client_for(web_session),
        registry=registry,
        system_prompt=_session_system_prompt(web_session.workdir),
        hooks_config=runtime_config,
        permission_mode=web_session.permission_mode,
    )
    # 计划开关: 与基础模式独立, 组装后立即恢复（plan 开 → 生效档位
    # READ_ONLY + 系统提示词注入计划段）
    web_session.runtime.set_plan_mode(web_session.plan_active)
    web_session.runtime.set_thinking_level(web_session.thinking_level)
    web_session.runtime.set_model(web_session.model_id)
    # 调用耗时日志带上会话 id——多会话共用一个日志文件时分得清谁是谁
    web_session.runtime.set_log_tag(web_session.session_id)
    # workspace 根: 会话工作目录 + 全局附加目录（写路径分级/敏感扫描基准）
    web_session.runtime.set_workspace_roots(
        _workspace_roots_for(web_session.workdir))
    # deny 规则与用户敏感路径: 与 CLI 同源 settings.json, 组装即生效
    web_session.runtime.set_command_denylist(load_command_denylist())
    web_session.runtime.set_sensitive_paths(load_sensitive_paths())
    # side-call（压缩摘要/记忆摘要）走 utilityProvider 小模型（未配置回落主模型）
    web_session.runtime.set_utility_client(_utility_client)
    # Session Memory 持久化: 恢复 + 消化即追加落盘（与 CLI 同一套 storage 方法;
    # storage 层做消息链对齐校验, 错位弃用回落现场摘要）
    restored = store.load_session_memory(
        web_session.session_id, web_session.runtime.session().messages)
    if restored:
        web_session.runtime.load_session_memory(*restored)
    web_session.runtime.set_on_session_memory(
        lambda summary, digested: store.save_session_memory(
            web_session.session_id, summary, digested,
            web_session.runtime.session().messages))
    # 未经执行就被终局的工具（权限拒绝 / hook 拦截 / prompter 拒绝）:
    # 补发 tool_result 镜像, 前端工具卡才能闭合——否则永远"运行中"。
    # executed 路径不经此处（EmittingToolRegistry 已发）, 不会双发。
    web_session.runtime.set_on_tool_finalized(_emit_finalized_tool_result)
    web_session.last_uuid = last_uuid
    # 增量落盘: 历史一致点即写盘, 输出中强杀/崩溃最多丢最后一次一致点
    # 之后的内容, 不再是整轮。存储永远只追加——压缩只是给模型的请求期
    # 视图, 历史不被改写, persisted_count 永不失准。
    web_session.runtime.set_on_iterate(lambda: persist_turn(web_session))
    # 压缩视图激活: 纯通知——前端当场插一张"已自动压缩"提示卡
    # （历史照常显示, 摘要只给模型）; 不再重写会话文件。
    web_session.runtime.set_on_compacted(
        lambda: web_session.broadcast({"type": "context_compacted"}))


# ============================================================================
# 落盘: 与 run_repl 一致 — 每轮结束后按 parent_uuid 链保存新增消息
# ============================================================================

def persist_turn(web_session: WebSession) -> None:
    messages = web_session.runtime.session().messages
    for msg in messages[web_session.persisted_count:]:
        web_session.last_uuid = store.save_message(
            session_id=web_session.session_id,
            message=msg,
            parent_uuid=web_session.last_uuid,
        )
    web_session.persisted_count = len(messages)


def _ai_title(first_text: str) -> Optional[str]:
    """让模型为对话起标题。失败/空结果返回 None，由调用方回退截断。"""
    prompt = (
        "请为下面这段用户与编程助手的对话拟一个简洁标题："
        "不超过 16 个字，概括主题，只输出标题本身，"
        "不要引号、句号或任何解释。\n\n用户消息：" + first_text[:500]
    )
    title_text = (_utility_client or api_client).generate_text(
        system=[], user=prompt, max_tokens=512)
    title = " ".join(title_text.split()).strip(t("server.003"))
    return title[:30] or None


def _truncated_title(messages: list[Message]) -> Optional[str]:
    """首条用户消息的文本截断标题；无文本（纯图片等）返回 None。"""
    if not messages or messages[0].role != "user":
        return None
    first_text = " ".join(
        b.text for b in messages[0].content if isinstance(b, TextContentBlock)
    ).strip()
    return first_text[:AUTO_TITLE_LEN] or None


def backfill_title(session_id: str, meta: Optional[dict] = None) -> str:
    """兜底回填: 已落盘但从未命名的会话 → 截断首条用户消息命名（一次性的）。

    覆盖所有漏网路径：打断/异常分支只落盘不命名、排队跳过、历史遗留。
    返回最终展示标题；无消息或首条无文本则维持 UNTITLED。
    meta 可传 store.get_session_meta 的结果（列表接口每会话只读一次盘,
    首条消息文本已在其中）, 缺省现场取。
    """
    if meta is None:
        meta = store.get_session_meta(session_id)
    if meta["title"] is not None:
        return meta["title"]
    title = (meta["first_user_text"] or "")[:AUTO_TITLE_LEN] or None
    if not title:
        return _untitled()
    store.set_title(session_id, title)
    return title


def maybe_auto_title(web_session: WebSession) -> bool:
    """首轮对话成功后自动命名: AI 总结标题，失败回退前 30 字符截断。

    返回是否设置了标题（供工作线程决定是否广播 session_renamed）。
    调用点在工作线程、turn_done 已发出之后——多花几秒不阻塞前端收尾。
    """
    if web_session.titled:
        return False
    messages = web_session.runtime.session().messages
    fallback = _truncated_title(messages)
    if not fallback:
        return False
    title = None
    try:
        first_text = " ".join(
            b.text for b in messages[0].content if isinstance(b, TextContentBlock)
        ).strip()
        title = _ai_title(first_text)
    except Exception as e:
        print(f"⚠ AI 命名失败，回退截断标题: {e}")
    if not title:
        title = fallback
    store.set_title(web_session.session_id, title)
    web_session.titled = True
    return True


def fallback_title_on_interrupt(web_session: WebSession, emitter: TurnEmitter) -> None:
    """打断/异常路径的兜底命名: 截断首条消息命名, 不发 AI 请求。

    停止语义下再挂 LLM 调用违背直觉且可能撞限流; 正常完成路径仍走 AI 命名。
    若这里跳过（首条无文本等）, 列表接口的 backfill_title 仍会在下次刷新兜底。
    """
    if web_session.titled:
        return
    title = _truncated_title(web_session.runtime.session().messages)
    if not title:
        return
    # 首条消息已即时截断命名（发送路径）: 内容相同则只补广播不重复写盘
    if store.get_title(web_session.session_id) != title:
        store.set_title(web_session.session_id, title)
    web_session.titled = True
    emitter({
        "type": "session_renamed",
        "session_id": web_session.session_id,
        "title": title,
    })


# ============================================================================
# 附件（图片 / 文本文件）校验
# ============================================================================

# 图片: 白名单 media_type + 张数/单张/总量上限; 文本附件: 个数/单内容上限
ATTACH_IMAGE_TYPES = ("image/png", "image/jpeg", "image/webp", "image/gif")
MAX_IMAGES = 8
MAX_IMAGE_B64_BYTES = 5 * 1024 * 1024      # 单张 base64 ≤5MB
MAX_TOTAL_ATTACH_BYTES = 20 * 1024 * 1024  # 全部附件总量 ≤20MB
MAX_FILES = 8
MAX_FILE_TEXT_BYTES = 512 * 1024           # 单个文本附件内容 ≤512KB


def _parse_attachments(raw) -> tuple[Optional[list[dict]], Optional[str]]:
    """校验 WS user 消息里的 attachments 数组, 规整成可入库的形状。

    返回 (attachments, None) = 合法（可能是空列表）; (None, 错误信息) = 超限,
    错误信息经现有 error 事件发给前端。只做形状与限额校验, 不解压图片、
    不识别内容——传输信任前端压缩结果, 视觉理解归服务端模型。
    """
    if raw is None:
        return [], None
    if not isinstance(raw, list):
        return None, t("server.035")
    images: list[dict] = []
    files: list[dict] = []
    total_bytes = 0
    for att in raw:
        if not isinstance(att, dict):
            return None, t("server.037")
        kind = att.get("kind")
        if kind == "image":
            name = str(att.get("name") or "").strip()
            media_type = str(att.get("media_type") or "").strip().lower()
            data = att.get("data")
            if media_type not in ATTACH_IMAGE_TYPES:
                return None, t("server.038", {"p0": media_type or t("server.050")}) + t("server.039")
            if not isinstance(data, str) or not data:
                return None, t("server.040", {"p0": name or media_type}) + t("server.041")
            b64_len = len(data)
            total_bytes += b64_len
            if b64_len > MAX_IMAGE_B64_BYTES:
                return None, t("server.040", {"p0": name or media_type}) + t("server.042")
            images.append({"kind": "image", "name": name,
                           "media_type": media_type, "data": data})
            if len(images) > MAX_IMAGES:
                return None, t("server.043", {"p0": MAX_IMAGES}) + t("server.044")
        elif kind == "file":
            name = str(att.get("name") or "").strip()
            text = att.get("text")
            if not isinstance(text, str):
                return None, t("server.046", {"p0": name or t("server.051")}) + t("server.047")
            total_bytes += len(text.encode("utf-8", "replace"))
            if len(text) > MAX_FILE_TEXT_BYTES:
                return None, t("server.046", {"p0": name or t("server.051")}) + t("server.048")
            files.append({"kind": "file", "name": name, "text": text})
            if len(files) > MAX_FILES:
                return None, t("server.043", {"p0": MAX_FILES}) + t("server.049")
        else:
            return None, t("server.045", {"p0": repr(kind)})
    if total_bytes > MAX_TOTAL_ATTACH_BYTES:
        return None, t("server.036")
    return images + files, None


# ============================================================================
# 工作线程: 同步 run_turn + 事件桥接
# ============================================================================

class _TurnSlots:
    """可调容量的轮次槽位。threading.BoundedSemaphore 的容量在创建后
    不可调, 设置页热改并发上限需要可变上限的等价物。

    语义对齐 BoundedSemaphore: acquire 非阻塞试占, release 归还。
    set_limit 可随时调整: 缩小不影响已占用槽位（在跑轮次自然结束后,
    新轮次按新上限进入）; 调大立即产生可用槽位。"""
    __slots__ = ("_lock", "_limit", "_count")

    def __init__(self, limit: int):
        self._lock = threading.Lock()
        self._limit = limit
        self._count = 0

    def acquire(self, blocking: bool = False) -> bool:
        # 仅非阻塞试占（现有调用点全部如此）
        with self._lock:
            if self._count < self._limit:
                self._count += 1
                return True
            return False

    def release(self) -> None:
        with self._lock:
            if self._count <= 0:
                raise ValueError("release of unacquired turn slot")
            self._count -= 1

    def __enter__(self):
        # 兼容旧 BoundedSemaphore 的 with 用法（测试里 `with _turn_slots:`）
        if not self.acquire():
            raise RuntimeError("turn slot context requires a free slot")
        return self

    def __exit__(self, *exc):
        self.release()
        return False

    @property
    def limit(self) -> int:
        return self._limit

    def set_limit(self, limit: int) -> int:
        """调整上限, 返回新增的可用槽位数（>0 时调用方应唤醒排队轮次）。"""
        with self._lock:
            old = self._limit
            self._limit = limit
            return max(0, limit - old)

    def reset(self) -> None:
        """计数归零（保留当前上限）。仅供测试隔离: 清掉前序用例泄漏的
        未释放槽位。"""
        with self._lock:
            self._count = 0


# 全局并发上限（settings.json maxConcurrentTurns, 默认 4; 设置页可热调）
_turn_slots = _TurnSlots(runtime_config.feature_config.max_concurrent_turns)


def _upgrade_after_plan_impl(web_session: WebSession) -> None:
    """计划批准的落盘+内存回退（闭包与测试复用）。只动状态, 不广播——
    广播归调用方（需要 emitter）。落盘与 set_permission_mode 消息处理
    同口径: 不写 store 的话刷新页面后会话列表读回 plan=true, 下拉框
    假显示计划档而服务端实际已退出（"再进计划不出计划"的脱节源）。"""
    web_session.plan_active = False
    store.set_permission_mode(
        web_session.session_id,
        MODE_TO_NAME[web_session.permission_mode], False)
    if web_session.runtime is not None:
        web_session.runtime.set_plan_mode(False)


def _start_turn(web_session: WebSession, text: str, emit: Callable,
                attachments: Optional[list[dict]] = None) -> None:
    """开一轮对话: 占坑、准备事件出口、起工作线程。调用方已确认 !busy。

    并发上限: 信号量在事件循环线程 try_acquire——拿不到就把本轮标记为
    queued 后直接 return, 由一个专职协程等槽位再真正起线程。busy 在排队
    期就置位（会话仍不允许并发第二轮）, 队列等价于"每个会话自己的等待室"。
    """
    web_session.busy = True
    web_session.stop_requested = False
    web_session.persisted_count = len(web_session.runtime.session().messages)
    # 斜杠技能命令: /<技能名> [请求…] 在进 runtime 前确定性展开成
    # skill_read 提示词（气泡仍显示用户原始输入）。唯一咽喉点——普通发送、
    # 排队、插队、合并接力全经此处, 且此刻 workdir 已绑定, 项目级技能同样命中。
    skill = match_skill_command(text, discover_skills(
        Path(web_session.workdir) if web_session.workdir else Path.cwd(),
        USER_DIR))
    if skill is not None:
        text = expand_skill_command(skill, text)
    emitter = TurnEmitter(emit)

    def _upgrade_after_plan() -> None:
        """计划批准: 关闭本会话的计划开关, 生效档位回落基础模式（本轮立即
        生效, 持久到会话）。落盘逻辑在 _upgrade_after_plan_impl（与测试
        共用）; 这里补 mode_changed 广播让前端下拉框跟随。
        不写全局设置（会话级隔离）。"""
        _upgrade_after_plan_impl(web_session)
        web_session.broadcast({
            "type": "mode_changed",
            "session_id": web_session.session_id,
            "permission_mode": MODE_TO_NAME[web_session.permission_mode],
            "plan_active": False,
        })

    prompter = WebPermissionPrompter(emitter, on_plan_approved=_upgrade_after_plan,
                                     session_id=web_session.session_id)
    web_session.prompter = prompter

    if not _turn_slots.acquire(blocking=False):
        # 全局槽位已满: 前端显示排队中, 等有轮结束释放槽位后再起线程
        emit({"type": "turn_queued", "max_concurrent": _turn_slots.limit})
        _queued_turns.append((web_session, text, attachments, emitter, prompter))
        return

    _spawn_turn_thread(web_session, text, attachments, emitter, prompter)


# (web_session, text, attachments, emitter, prompter) 五元组队列;
# 事件循环线程独占读写
_queued_turns: list = []


def _spawn_turn_thread(web_session: WebSession, text: str,
                       attachments: Optional[list[dict]],
                       emitter: TurnEmitter, prompter: WebPermissionPrompter) -> None:
    """真正起工作线程跑一轮。槽位已由调用方持有。"""
    # 首条消息即刻截断命名: 消灭"未命名"窗口——旧时序里标题要等轮次结束
    # 才落盘（AI 命名还比 turn_done 晚几秒）, 前端漏收 session_renamed 时
    # 侧栏要等用户下次操作才显形（实测 2026-10-21: 标题 02:08 已落盘,
    # UI 到 02:12 二次发消息才显示）。以用户原文截断落盘并广播; titled
    # 不动, 轮次结束后 maybe_auto_title 的 AI 标题照常覆盖。判断看盘上
    # 是否已有命名记录（而非 titled 旗）: 普通发送/排队接力/插队全经此
    # 咽喉点, 接力轮也不会把已命名的标题覆盖掉。
    if text and store.get_title(web_session.session_id) is None:
        title = text[:AUTO_TITLE_LEN]
        store.set_title(web_session.session_id, title)
        # 与轮末 AI 命名同一事件出口（定向来源连接, 不 broadcast——
        # 广播会让同会话的其他连接重复收到 emitter 已发的一份）
        emitter({
            "type": "session_renamed",
            "session_id": web_session.session_id,
            "title": title,
        })

    def worker():
        # 必须在工作线程内绑定（按线程号路由）; should_stop 让流式代理逐事件检查打断;
        # session_id 给 agent 工具做收割的会话隔离（A 会话不收 B 会话的结果）
        dispatch.bind(emitter, web_session.workdir,
                      lambda: web_session.stop_requested,
                      session_id=web_session.session_id)
        # 打断进工具执行: runtime 在一致点（迭代顶/工具批次前）检查,
        # 长命令在等待循环里轮询 contextvar——工具池线程经 copy_context()
        # 快照读到同一份 should_stop。命令跑一半点停止 → 杀树即刻收束。
        if web_session.runtime is not None:
            web_session.runtime.set_cancel_check(
                lambda: web_session.stop_requested)
        TOOL_CANCEL_CHECK.set(lambda: web_session.stop_requested)
        # 首轮赶在 MCP 后台连接完成前: 等一小会儿让工具补挂到位（通常已
        # 就绪）。超时则照常开跑, 本轮可能暂时没有 mcp__ 工具, 下一轮恢复。
        _mcp_ready.wait(timeout=4.0)
        try:
            summary = web_session.runtime.run_turn(text, prompter,
                                                   attachments=attachments)
        except (TurnInterrupted, StreamInterrupted):
            # 用户主动打断: 修补悬空 tool_use 后照常落盘（朝安全侧, 与 CLI Ctrl+C 同路径）
            # StreamInterrupted = 打断落在重试退避/建连静默窗口（retry 轮询点抛出）
            repair_interrupted_turn(web_session.runtime.session())
            persist_turn(web_session)
            fallback_title_on_interrupt(web_session, emitter)
            # 插队与手动停止同语义: 被打断的任务就地收束, 不自动续跑
            # （被打断的进度留在历史里, 是否继续由用户下一次消息决定）
            emitter({"type": "turn_done", "interrupted": True, "iterations": 0,
                     "budget_exhausted": False, "iterations_exhausted": False})
        except Exception as e:
            # 异常中断（网络断 / API 报错）: 修补悬空 tool_use 后照常落盘
            # （朝安全侧，与 CLI Ctrl+C 同路径）
            repair_interrupted_turn(web_session.runtime.session())
            persist_turn(web_session)
            fallback_title_on_interrupt(web_session, emitter)
            # 连接指示器: 轮次异常即 LLM 层失败——按异常类型分类原因,
            # 悬停可见（认证失败/无法连接/限流/请求失败）
            try:
                ok, detail = _llm_error_status(e)
                _set_llm_status(ok, detail)
            except Exception:
                pass
            emitter({"type": "error", "message": str(e)})
            emitter({"type": "turn_done", "interrupted": True, "iterations": 0,
                     "budget_exhausted": False, "iterations_exhausted": False})
        else:
            persist_turn(web_session)
            # 连接指示器: 一轮正常返回 = LLM 已验证可用
            try:
                _set_llm_status(True, "")
            except Exception:
                pass
            needs_title = not web_session.titled
            # 上下文容量卡口径: 最近一次 API 调用的单次用量(latest_call)
            # ——每次调用的输入都携带全量历史, 单次才是"此刻上下文多大"。
            # turn 级累加器(summary.usage)把多工具轮的 N 次请求相加,
            # 前端缓存命中率曾算出 1029%(分子累加 N 次/分母单次)
            u = web_session.runtime.usage().latest_call_usage()
            emitter({
                "type": "turn_done",
                "interrupted": web_session.stop_requested,
                "iterations": summary.iterations,
                "budget_exhausted": summary.budget_exhausted,
                "iterations_exhausted": summary.iterations_exhausted,
                # 本轮 token 用量（前端展示"本轮消耗"）: input/output +
                # 缓存读写四项原样下发, 聚合口径由前端决定
                "usage": {
                    "input_tokens": u.input_tokens,
                    "output_tokens": u.output_tokens,
                    "cache_creation_input_tokens": u.cache_creation_input_tokens,
                    "cache_read_input_tokens": u.cache_read_input_tokens,
                },
                # 配置的上下文窗口大小: 前端「上下文容量」卡片算占比用
                "context_window": runtime_config.context_window(),
                # 缓存字段语义: openai 协议 input(prompt_tokens)已含缓存读
                # (cache_read 拆自 prompt_tokens_details.cached_tokens),
                # anthropic 协议 input 与缓存段互斥相加——前端算占用按此区分。
                # 按会话实际生效的供应商判定(覆盖优先), 非全局 active
                "cache_in_input": _protocol_of(_session_provider_dict(web_session) or {}) == "openai",
            })
            # 计划实施完成终态: 本轮批准过的计划随正常收口回写 completed 并
            # 广播 plan_completed（前端把计划卡推进"已完成"）。放在 turn_done
            # 之后、与 AI 命名同式的追加动作; 只在正常路径执行——打断/异常轮
            # 次不走这里, 计划保留 approved（实施没跑完不算完成）。
            for req_id, plan_id in prompter.approved_plan_ids():
                plans_mod.set_plan_status(plan_id, "completed")
                try:
                    emitter({
                        "type": "plan_completed",
                        "plan_id": plan_id,
                        "request_id": req_id,
                        "session_id": web_session.session_id,
                    })
                except Exception:
                    pass   # 广播失败不影响收口
            # AI 命名放在 turn_done 之后: 前端先收尾，标题好了再单独广播。
            # 排队区非空 = 用户正在连续驱动: 跳过命名请求, 避免与接力的下一轮
            # 撞同一账户限流窗口（本次拿不到 AI 标题, 截断回退仍在, UI 无感）
            if needs_title and not web_session.pending and maybe_auto_title(web_session):
                emitter({
                    "type": "session_renamed",
                    "session_id": web_session.session_id,
                    "title": store.get_title(web_session.session_id),
                })
        finally:
            dispatch.unbind()
            web_session.busy = False
            web_session.prompter = None
            # 释放槽位并唤醒排队的会话（FIFO; 断连/停止的排队项被跳过）
            _turn_slots.release()
            _drain_queued_turns()
            # 本会话还有排队的后续消息: 回事件循环线程接力开跑下一轮
            if (web_session.pending and web_session.emits
                    and web_session.loop is not None):
                web_session.loop.call_soon_threadsafe(_start_pending_turn, web_session)

    threading.Thread(target=worker, name=f"turn-{web_session.session_id}", daemon=True).start()


def _drain_queued_turns() -> None:
    """槽位释放后按 FIFO 唤醒排队轮次。事件循环线程独占调用。

    排队期间被叫停（request_stop / 立即发送插队）或已断连的会话直接跳过:
    prompter.cancel 已经把它的等待权限请求全部 DENY, 轮次起了也会立刻
    收束, 不如不起。跳过时给会话收尾——排队区还有消息（如插队消息）就归队
    被跳过的轮次文本并调度接力开跑; 否则复位忙碌并补发 turn_done,
    不然前端永远停在忙碌态。
    """
    while _queued_turns and _turn_slots.acquire(blocking=False):
        web_session, text, attachments, emitter, prompter = _queued_turns.pop(0)
        if web_session.stop_requested or not web_session.busy:
            if web_session.busy:
                if web_session.pending:
                    # 被跳过的轮次归队, 不丢失
                    web_session.pending.append(
                        {"qid": str(uuid.uuid4()), "text": text,
                         "attachments": attachments})
                    if web_session.emits and web_session.loop is not None:
                        web_session.loop.call_soon_threadsafe(
                            _start_pending_turn, web_session)
                else:
                    web_session.busy = False
                    emitter({"type": "turn_done", "interrupted": True, "iterations": 0,
                             "budget_exhausted": False, "iterations_exhausted": False})
            continue
        _spawn_turn_thread(web_session, text, attachments, emitter, prompter)


def set_max_concurrent_turns(limit: int) -> int:
    """设置页热调全局并发上限。调整信号量容量; 调大且队列非空时唤醒
    排队轮次。_drain_queued_turns 约定由事件循环线程独占调用——
    REST handler 本身就跑在事件循环线程（FastAPI async 端点）, 可直接
    调用; 若从其他线程调（测试等场景）, 则跳过唤醒, 槽位释放时自然
    会补跑。返回调整前的旧上限。"""
    old = _turn_slots.limit
    gained = _turn_slots.set_limit(limit)
    if gained > 0 and _queued_turns:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return old
        loop.call_soon_threadsafe(_drain_queued_turns)
    return old


def _start_pending_turn(web_session: WebSession) -> None:
    """事件循环线程: 取出该会话待发送区的全部后续消息, 合并成一次新请求接力开跑。

    由上一轮工作线程在 finally 里经 call_soon_threadsafe 调度——
    此时槽位已释放, _start_turn 拿不到槽位会自行进入全局排队。
    合并语义: 「立即」插队或自然回落时, 待发送区里攒下的多条消息不再
    逐条各开一轮（先答插队的那条、再补其余的）, 而是合成一条 user 输入
    （文本以空行连接、附件顺序拼接）, 一次响应同时覆盖全部消息。
    """
    if not web_session.pending:
        return
    items, web_session.pending = web_session.pending, []
    if not web_session.emits:
        return
    text = "\n\n".join(t for t in (str(it.get("text") or "").strip()
                                   for it in items) if t)
    attachments = [a for it in items for a in (it.get("attachments") or [])]
    # 前端把"已排队"气泡转正（按 qid 配对去重, 多窗口同步补气泡）,
    # 并重新进入忙碌态
    web_session.broadcast({
        "type": "turn_started",
        "qid": items[0].get("qid"),
        "text": text,
        "attachments": attachments,
        "items": [{"qid": it.get("qid"), "text": it.get("text") or "",
                   "attachments": it.get("attachments") or []} for it in items],
    })
    _start_turn(web_session, text, web_session.broadcast, attachments=attachments)


def request_stop(web_session: WebSession) -> None:
    """stop / 断连: 朝安全侧叫停——解除权限等待，后续工具调用全部自动拒绝。

    打断生效点（按当前轮所处阶段）:
    - 重试退避/建连静默: retry 分片轮询 should_stop, 立即抛 StreamInterrupted;
      建连 stalled 由 connect 超时（15s）兜底进重试轮询
    - 正文/思考/工具参数流式: api_client 消费循环逐事件检查, 下一个事件即
      break 并返回带 stop_reason="interrupted" 的部分结果（已流出内容保留）
    - 工具执行: bash 等待循环轮询 contextvar, 触发即杀整棵进程树
    - 权限等待: prompter.cancel 立即 DENY 解除
    - 摘要 side-call: 进入前查一次, 已在跑的由流内打断收束
    同时清空排队区: 用户叫停的意图是整轮停下, 排队的后续消息一并撤回。
    """
    if not web_session.busy:
        return
    web_session.stop_requested = True
    # 即时反馈: 打断请求已受理。静默窗口（退避/建连/工具执行）内不会立刻
    # 收尾, 不告诉用户"正在中断"就会被当成没点上而连点多次
    # reason=user_stop: 用户手动停止——前端据此提前定格「已停止」终态,
    # 不等后端秒级收束; promote(插队)场景仍是"正在中断"过程提示
    web_session.broadcast({"type": "turn_interrupting", "reason": "user_stop"})
    if web_session.pending:
        web_session.pending.clear()
        web_session.broadcast({"type": "turn_queue_cleared"})
    if web_session.prompter is not None:
        web_session.prompter.cancel()


def promote_pending(web_session: WebSession, qid: str) -> bool:
    """「立即」插队: 把待发送区里的这条提到最前并叫停当前轮。

    回落后待发送区的全部消息合并成一次新请求接力开跑（朝安全侧,
    同 request_stop 但不清空待发送区）。qid 不在待发送区时静默忽略
    （返回 False）——它可能已经开跑, 此刻叫停只会误杀当前轮。
    与手动停止一致: 被打断的任务就地收束不自动续跑, 是否继续由用户
    下一次消息决定。
    """
    if not (qid and web_session.busy):
        return False
    idx = next((i for i, it in enumerate(web_session.pending)
                if it.get("qid") == qid), -1)
    if idx < 0:
        return False
    web_session.pending.insert(0, web_session.pending.pop(idx))
    web_session.stop_requested = True
    # 受理反馈与 request_stop 对齐: 工具收束(杀树/泵排干)有秒级延迟,
    # 不广播 turn_interrupting 前端就静默无反馈, 用户以为没点上而连点。
    # reason=promote: 排队插队场景——收束后待发送消息立即接力开跑,
    # 前端保持"正在中断"过程文案, 不提前定格"已停止"终态
    web_session.broadcast({"type": "turn_interrupting", "reason": "promote"})
    if web_session.prompter is not None:
        web_session.prompter.cancel()
    return True


# ============================================================================
# REST: 会话列表 / 新建 / 历史回放
# ============================================================================

def _message_to_dict(msg: Message, ts: Optional[str] = None) -> dict:
    """历史回放: 按块类型摊平成前端易消费的形状。

    image 输出 {type, media_type, data}: 前端拼 data URI 渲染缩略图;
    file 输出 {type, name, text}: 前端渲染成文件 chip。
    ts 为该条消息的落盘时间(ISO 字符串), 供前端 minimap 显示相对时间。"""
    blocks = []
    for b in msg.content:
        if isinstance(b, TextContentBlock):
            blocks.append({"type": "text", "text": b.text})
        elif isinstance(b, ImageContentBlock):
            source = b.source or {}
            blocks.append({
                "type": "image",
                "media_type": source.get("media_type"),
                "data": source.get("data"),
            })
        elif isinstance(b, FileContentBlock):
            blocks.append({"type": "file", "name": b.name, "text": b.text})
        elif isinstance(b, ToolContentBlock):
            blocks.append({"type": "tool_use", "id": b.id, "name": b.name, "input": b.input})
        elif isinstance(b, ToolResultContentBlock):
            entry = {
                "type": "tool_result",
                "id": b.id,
                "name": b.name,
                "output": b.output,
                "is_error": bool(b.is_error),
            }
            if msg.result_meta:
                entry["result_meta"] = msg.result_meta   # 历史回放重建 diff 卡
            blocks.append(entry)
    ret = {"role": msg.role, "blocks": blocks}
    if ts:
        ret["ts"] = ts
    return ret


@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/pet.html", include_in_schema=False)
async def pet_page():
    # 桌宠悬浮窗页面（Tauri pet 窗口加载）; 与 index 同一令牌门禁,
    # 页面自己用 ?token= 种 cookie, 不跑 app.js 因此不经过桌面壳守卫
    return FileResponse(STATIC_DIR / "pet.html")


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    # 浏览器/工具的默认图标请求路径兜底（页面里已用 <link> 指到 /api/icon）
    if _ICON_LIVE.exists():
        return FileResponse(_ICON_LIVE)
    return FileResponse(_ICON_DEFAULT)


# --- 外观资产（应用图标/壁纸）: 用户上传件一律落在 APPEARANCE_DIR
#     (~/.aulos/appearance/)。绝对不能写进 STATIC_DIR——PyInstaller
#     onefile 模式下那是 _MEIxxxx 临时解包目录, 进程退出即焚, 用户上传
#     的壁纸/头像重启全丢（实测 4 个历史 _MEI 目录里全是残骸）。
#     icon-default.png 是打包进来的出厂副本, 只读。 ---
APPEARANCE_DIR = USER_DIR / "appearance"
_ICON_LIVE = APPEARANCE_DIR / "icon.png"
_BG_LIVE = APPEARANCE_DIR / "bg-user.png"
# 动态壁纸（视频）: 与静态壁纸同目录双轨, mp4/webm 二选一（后传者胜）
_BGV_LIVE = APPEARANCE_DIR / "bg-video.mp4"
_BGV_LIVE_WEBM = APPEARANCE_DIR / "bg-video.webm"
# 自定义开机动画视频: 同为视频双轨。启动时后端未起, 由壳经 aulosboot:// 读
_BA_LIVE = APPEARANCE_DIR / "boot-anim.mp4"
_BA_LIVE_WEBM = APPEARANCE_DIR / "boot-anim.webm"
_ICON_DEFAULT = STATIC_DIR / "icon-default.png"
_ICON_RE = re.compile(r"^data:image/(png|jpeg|webp);base64,(.+)$", re.S)
_BGV_RE = re.compile(r"^data:video/(mp4|webm);base64,(.+)$", re.S)


def _migrate_legacy_appearance() -> None:
    """升级迁移: 旧版把用户上传件写在 STATIC_DIR。源码态运行时那里有
    真实残留, 一次性搬进用户目录; 冻结态 _MEI 每次全新解包不会有旧文件,
    本函数自然跳过。图标与出厂副本逐字节相同时无需迁移。失败静默——
    迁移失败只影响旧文件延续, 不影响新写入。"""
    try:
        legacy_icon = STATIC_DIR / "icon.png"
        legacy_bg = STATIC_DIR / "bg-user.png"
        if legacy_bg.exists() and not _BG_LIVE.exists():
            APPEARANCE_DIR.mkdir(parents=True, exist_ok=True)
            shutil.move(str(legacy_bg), str(_BG_LIVE))
        if (legacy_icon.exists() and _ICON_DEFAULT.exists()
                and legacy_icon.read_bytes() != _ICON_DEFAULT.read_bytes()
                and not _ICON_LIVE.exists()):
            APPEARANCE_DIR.mkdir(parents=True, exist_ok=True)
            shutil.move(str(legacy_icon), str(_ICON_LIVE))
    except OSError:
        pass


_migrate_legacy_appearance()


def _icon_ver() -> int:
    """图标文件 mtime 当版本号: 前端拿它做缓存穿透 (?v=ver)。0 = 出厂图标。"""
    try:
        return int(_ICON_LIVE.stat().st_mtime)
    except OSError:
        return 0


_APP_VERSION: Optional[str] = None   # None = 尚未读取; "" = 两处来源都失败(前端隐藏徽标)


def _app_version() -> str:
    """应用版本号: 优先读源码旁的 pyproject.toml(开发/源码运行),
    退包元数据(pip 安装); 打包壳里两者皆无则返回空串, 前端不显示徽标。
    结果缓存——版本在进程生命周期内不变。"""
    global _APP_VERSION
    if _APP_VERSION is None:
        ver = ""
        try:
            m = re.search(r'^version\s*=\s*"([^"]+)"',
                          (Path(__file__).resolve().parent.parent / "pyproject.toml").read_text(encoding="utf-8"),
                          re.M)
            if m:
                ver = m.group(1)
        except OSError:
            pass
        if not ver:
            with suppress(Exception):
                from importlib.metadata import version as _pkgver
                ver = _pkgver("aulos")
        _APP_VERSION = ver
    return _APP_VERSION


@app.get("/api/icon", include_in_schema=False)
async def api_get_icon():
    """应用图标: 有用户上传件给上传件, 否则出厂兜底。"""
    if _ICON_LIVE.exists():
        return FileResponse(_ICON_LIVE, headers={"Cache-Control": "no-cache"})
    return FileResponse(_ICON_DEFAULT, headers={"Cache-Control": "no-cache"})


@app.post("/api/icon")
async def api_post_icon(request: dict):
    """data 为 dataURL 时覆盖应用图标, null 恢复出厂; 返回新版本号。
    恢复出厂 = 删除用户副本, 读取端自动回落出厂件。"""
    data = request.get("data")
    if data is None:
        _ICON_LIVE.unlink(missing_ok=True)
    else:
        m = _ICON_RE.match(str(data))
        if not m:
            raise HTTPException(status_code=400, detail=t("server.004"))
        raw = base64.b64decode(m.group(2))
        if len(raw) > 512 * 1024:
            raise HTTPException(status_code=400, detail=t("server.005"))
        APPEARANCE_DIR.mkdir(parents=True, exist_ok=True)
        _ICON_LIVE.write_bytes(raw)
    return {"ok": True, "ver": _icon_ver()}


# --- 背景图片: 设置 → 外观 可上传; 存用户目录, 经 GET /api/bg 读取 ---
_BG_MAX = 20 * 1024 * 1024
# --- 动态壁纸（视频）: 同目录双轨, 上限放宽到 80MB ---
_BGV_MAX = 80 * 1024 * 1024


def _bg_ver() -> int:
    try:
        return int(_BG_LIVE.stat().st_mtime)
    except OSError:
        return 0


def _video_asset_live(live_mp4: "Path", live_webm: "Path") -> "Path | None":
    """当前生效的视频资产文件（mp4 优先, 无则 webm, 都没有返回 None）。

    两个格式文件不会共存——写入前先清对方; 双保险兜底防御手工摆放。
    /api/bg-video 与 /api/boot-anim 共用（同构双轨）。"""
    if live_mp4.exists():
        return live_mp4
    if live_webm.exists():
        return live_webm
    return None


def _video_asset_clear(live_mp4: "Path", live_webm: "Path") -> None:
    """删除视频资产两格式文件（Windows 文件占用重试, 照 /api/bg 模式）。"""
    for path in (live_mp4, live_webm):
        for _ in range(4):
            try:
                path.unlink(missing_ok=True)
                break
            except PermissionError:
                time.sleep(0.05)


def _video_asset_ver(live_mp4: "Path", live_webm: "Path") -> int:
    live = _video_asset_live(live_mp4, live_webm)
    if live is None:
        return 0
    try:
        return int(live.stat().st_mtime)
    except OSError:
        return 0


def _video_asset_write(live_mp4: "Path", live_webm: "Path", ext: str, raw: bytes) -> None:
    """写入视频资产（先清另一格式, 保证任一时刻只有一份）。"""
    APPEARANCE_DIR.mkdir(parents=True, exist_ok=True)
    target = live_mp4 if ext == "mp4" else live_webm
    other = live_webm if target is live_mp4 else live_mp4
    other.unlink(missing_ok=True)
    try:
        target.write_bytes(raw)
    except PermissionError:
        raise HTTPException(status_code=409, detail=t("server.007"))


def _bgv_live() -> "Path | None":
    return _video_asset_live(_BGV_LIVE, _BGV_LIVE_WEBM)


def _bg_etag(path: "Path") -> str:
    """壁纸/视频资产的弱 ETag: mtime-size 组合, 换文件即失效。"""
    try:
        st = path.stat()
    except OSError:
        return ""
    return 'W/"%d-%d"' % (int(st.st_mtime), st.st_size)


def _bg_respond_file(request: Request, path: "Path") -> "FileResponse":
    """GET /api/bg 与 /api/bg-video 共用: 带 ETag/Last-Modified + 单区间 Range。

    缓存语义: 弱 ETag 来自 mtime+size, 后端重启/文件未变时跨进程稳定;
    带 If-None-Match/Last-Modified-Since 回 304, 命中磁盘缓存不重下全量。
    视频 Range: 浏览器起播/seek 会带 Range, 回 206 + Content-Range +
    Accept-Ranges——冷启动时不再等 80MB(上限) 全量到位才能出首帧。
    """
    etag = _bg_etag(path)
    headers = {"Cache-Control": "no-cache", "ETag": etag, "Accept-Ranges": "bytes"}
    inm = request.headers.get("if-none-match")
    if inm and etag and inm == etag:
        # 304 必须无 body(HTTP 语义), 不能用 FileResponse(status_code=304)
        # —— starlette 的 FileResponse 仍会把文件 body 流式发出
        return Response(status_code=304, headers=headers)
    lm = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
    headers["Last-Modified"] = lm
    size = path.stat().st_size
    rng = request.headers.get("range")
    if rng:
        m = re.match(r"bytes=(\d*)-(\d*)", rng)
        if m:
            start_s, end_s = m.group(1), m.group(2)
            if start_s == "":
                # suffix-range: bytes=-N → 最后 N 字节
                n = int(end_s)
                start = max(0, size - n)
                end = size - 1
            else:
                start = int(start_s)
                end = int(end_s) if end_s else size - 1
                end = min(end, size - 1)
            if start <= end and start < size:
                return FileResponse(
                    path,
                    status_code=206,
                    headers={
                        **headers,
                        "Content-Range": f"bytes {start}-{end}/{size}",
                        "Content-Length": str(end - start + 1),
                    },
                    background=None,
                )
    return FileResponse(path, headers=headers)


def _bgv_clear_files() -> None:
    _video_asset_clear(_BGV_LIVE, _BGV_LIVE_WEBM)


def _bgv_ver() -> int:
    return _video_asset_ver(_BGV_LIVE, _BGV_LIVE_WEBM)


@app.get("/api/bg-video", include_in_schema=False)
async def api_get_bg_video(request: Request):
    """动态壁纸视频: 未设置时 404（前端以 bg_video_ver=0 为"无"口径）。

    带 ETag/Last-Modified + 单区间 Range(206), 冷启动避免 80MB 全量重下、
    视频可流式起播——动态背景出首帧的延迟主因(2026-11-03 现场)。"""
    live = _bgv_live()
    if live is None:
        raise HTTPException(status_code=404, detail=t("server.058"))
    return _bg_respond_file(request, live)


@app.post("/api/bg-video")
async def api_post_bg_video(request: dict):
    """data 为 dataURL（video/mp4|webm）时写入视频壁纸, null 删除; 返回新版本号。"""
    data = request.get("data")
    if data is None:
        _bgv_clear_files()
    else:
        m = _BGV_RE.match(str(data))
        if not m:
            raise HTTPException(status_code=400, detail=t("server.059"))
        raw = base64.b64decode(m.group(2))
        if len(raw) > _BGV_MAX:
            raise HTTPException(status_code=400, detail=t("server.060"))
        _video_asset_write(_BGV_LIVE, _BGV_LIVE_WEBM, m.group(1), raw)
    return {"ok": True, "ver": _bgv_ver()}


# --- 自定义开机动画视频: 设置→外观 上传; 启动时壳经 aulosboot:// 协议读取 ---
_BA_MAX = 50 * 1024 * 1024
_BA_RE = _BGV_RE   # 格式约束与壁纸视频一致（video/mp4|webm dataURL）


def _ba_live() -> "Path | None":
    return _video_asset_live(_BA_LIVE, _BA_LIVE_WEBM)


def _ba_ver() -> int:
    return _video_asset_ver(_BA_LIVE, _BA_LIVE_WEBM)


@app.post("/api/boot-anim")
async def api_post_boot_anim(request: dict):
    """data 为 dataURL（video/mp4|webm）时写入开机动画, null 删除; 返回新版本号。

    无 GET 端点: 启动时后端未起, 壳经自定义协议 aulosboot:// 直接读文件。"""
    data = request.get("data")
    if data is None:
        _video_asset_clear(_BA_LIVE, _BA_LIVE_WEBM)
    else:
        m = _BA_RE.match(str(data))
        if not m:
            raise HTTPException(status_code=400, detail=t("server.061"))
        raw = base64.b64decode(m.group(2))
        if len(raw) > _BA_MAX:
            raise HTTPException(status_code=400, detail=t("server.062"))
        _video_asset_write(_BA_LIVE, _BA_LIVE_WEBM, m.group(1), raw)
    return {"ok": True, "ver": _ba_ver()}


@app.get("/api/bg", include_in_schema=False)
async def api_get_bg(request: Request):
    """壁纸: 未设置时 404（前端以 bg_ver=0 为"无壁纸"口径, 不会盲拉）。

    与 /api/bg-video 同款 ETag/Last-Modified + Range(206), 见 _bg_respond_file。"""
    if not _BG_LIVE.exists():
        raise HTTPException(status_code=404, detail=t("server.006"))
    return _bg_respond_file(request, _BG_LIVE)


@app.post("/api/bg")
async def api_post_bg(request: dict):
    """data 为 dataURL 时写入背景图, null 删除; 返回新版本号。"""
    data = request.get("data")
    if data is None:
        # Windows: 若恰好有 GET /api/bg 的 FileResponse 尚在发送, unlink 会
        # 撞 WinError 32（文件被占用）。短暂重试几轮, 覆盖响应写完的间隙
        for _ in range(4):
            try:
                _BG_LIVE.unlink(missing_ok=True)
                break
            except PermissionError:
                time.sleep(0.05)
        else:
            raise HTTPException(status_code=409, detail=t("server.007"))
    else:
        m = _ICON_RE.match(str(data))
        if not m:
            raise HTTPException(status_code=400, detail=t("server.008"))
        raw = base64.b64decode(m.group(2))
        if len(raw) > _BG_MAX:
            raise HTTPException(status_code=400, detail=t("server.009"))
        APPEARANCE_DIR.mkdir(parents=True, exist_ok=True)
        _BG_LIVE.write_bytes(raw)
    return {"ok": True, "ver": _bg_ver()}


_PARTIAL_SCAN_WAIT = 0.35   # 渐进列表首次请求等待首个会话可用的上限(秒)


@app.get("/api/sessions")
def api_list_sessions(partial: bool = False, local_only: bool = False):
    # 同步 def（不是 async def）: 冷启动首次列表要整库解析 250+ 个 JSONL
    # （真实库 184MB ≈ 2.7s）。async def 里跑同步 IO 会卡住整个事件循环——
    # 首屏期间 WS/静态资源/其他接口全排队; 走线程池则只占一个工作线程。
    #
    # partial=1: 渐进式首屏——按文件 mtime 倒序触发后台轻量元数据扫描,
    # 只返回本次已经就绪的会话 + sessions_loading 标记; 前端短间隔轮询
    # 直到补齐。默认全量模式保持原契约（返回完整列表, 无 loading）。
    # 远端实例列表不再同步等首次拉取（wait_first=False）, 缓存命中直接
    # 合并、未命中后台刷新并由 remote_loading 告知前端轮询补齐。
    def _mode_name_for(sid: str, meta: dict) -> str:
        """列表回显的会话权限模式: 存活会话取运行值, 否则取持久值,
        再否则全局默认——前端下拉框据此跟随各会话, 不再停留在上一个会话的值。"""
        live = _sessions.get(sid)
        if live is not None:
            return MODE_TO_NAME[live.permission_mode]
        persisted = NAME_TO_MODE.get(meta["mode"] or "")
        return MODE_TO_NAME[persisted or app_state.permission_mode]

    def _session_plan(sid: str, meta: dict) -> bool:
        """列表回显的会话计划开关: 存活取运行值, 否则持久值/全局默认。"""
        live = _sessions.get(sid)
        if live is not None:
            return live.plan_active
        return bool(meta["plan"]) \
            if NAME_TO_MODE.get(meta["mode"] or "") is not None \
            else app_state.plan_active

    def _session_thinking(sid: str) -> str:
        """列表回显的会话思考等级: 存活取运行值, 否则全局默认（新会话语义）。"""
        live = _sessions.get(sid)
        if live is not None:
            return live.thinking_level
        return api_client.thinking_level

    def _session_model(sid: str, meta: dict) -> tuple[Optional[str], Optional[str]]:
        """列表回显的会话模型 (provider_id, model_id): 存活取运行值,
        否则持久值; (None, None) = 跟随全局 active。"""
        live = _sessions.get(sid)
        if live is not None:
            return (live.model_provider, live.model_id)
        return (meta["provider_id"], meta["model_id"])

    def _disk_item(sid: str, meta: dict) -> dict:
        return {
            "id": sid,
            # 兜底回填: 打断/异常/排队跳过等路径漏掉的命名, 在列表读取时
            # 一次性补齐（截断首条用户消息; 无文本则维持 UNTITLED）
            "title": backfill_title(sid, meta),
            "message_count": meta["count"],
            # 项目归属: 会话的工作目录(WorkdirRecord, 取最新一条); 未设置时 None
            "workdir": meta["workdir"],
            # 归档状态: 追加式 ArchiveRecord 取最新; 前端据此过滤/渲染归档视图
            "archived": meta["archived"],
            # 置顶状态: 追加式 PinRecord 取最新; 前端据此置顶排序
            "pinned": meta["pinned"],
            # 归档视图排序用「最后活动时间」: 最后一条消息的落盘时间——
            # mtime 会被归档动作污染（批量归档瞬间所有文件 mtime 同刷新）
            "mtime": meta.get("last_activity") or 0,
            "permission_mode": _mode_name_for(sid, meta),
            "plan_active": _session_plan(sid, meta),
            "thinking_level": _session_thinking(sid),
            "model_provider": _session_model(sid, meta)[0],
            "model_id": _session_model(sid, meta)[1],
        }

    sessions_loading = False
    if partial:
        ordered_all = store.list_sessions_by_mtime()
        store.start_meta_scan(ordered_all)
        metas: dict[str, dict] = {}
        unresolved = list(ordered_all)
        if unresolved:
            deadline = time.monotonic() + _PARTIAL_SCAN_WAIT
            while True:
                still: list[str] = []
                for sid in unresolved:
                    meta = store.peek_session_meta(sid)
                    if meta is None:
                        still.append(sid)
                    else:
                        metas[sid] = meta
                unresolved = still
                if metas or not unresolved:
                    break
                if not store.meta_scan_active():
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                tick = store.meta_scan_tick()
                store.wait_meta_scan_progress(min(remaining, 0.05), tick)
        on_disk = set(ordered_all)
        ordered = [sid for sid in ordered_all if sid in metas]
        sessions_loading = len(metas) < len(ordered_all)
    else:
        ordered_all = store.list_sessions()
        on_disk = set(ordered_all)
        # 单遍读盘: 命名/消息数/工作目录/持久模式/模型一次取齐, 不再逐
        # 字段整文件解析（会话库一大, 旧写法每次列表读几十 MB）
        metas = {sid: store.get_session_meta(sid) for sid in ordered_all}
        ordered = ordered_all
    # 已落盘的会话由 store 覆盖，pending 里不再需要；未落盘的保持 pending
    _pending_sessions.difference_update(on_disk)
    items = [_disk_item(sid, metas[sid]) for sid in ordered]
    for sid in _pending_sessions:
        meta = store.get_session_meta(sid)   # 未落盘: 全默认值, 仅一次 stat
        items.append({"id": sid, "title": _untitled(), "message_count": 0,
                      "workdir": None, "archived": False, "pinned": False,
                      "mtime": 0,
                      "permission_mode": _mode_name_for(sid, meta),
                      "plan_active": _session_plan(sid, meta),
                      "thinking_level": _session_thinking(sid),
                      "model_provider": _session_model(sid, meta)[0],
                      "model_id": _session_model(sid, meta)[1]})
    # 按最近活跃排序: mtime=最后一条消息落盘时间为主键(启动恢复/「最新会话」
    # 语义都是最近活跃而非最新创建), id 作同秒创建的兜底; pending(mtime=0)沉底
    items.sort(key=lambda item: (item["mtime"], item["id"]), reverse=True)
    # 远程实例联邦: 各实例远端会话带命名空间 id(remote:<iid>:<raw>)合并进
    # 同一响应, 多实例同 raw id 不冲突; 本地条目 id 永不撞命名空间。
    # 不在此处阻塞等首次远端拉取: 应先让本地首屏出图, 远端由缓存/后台刷新
    # 与前端轮询补齐（存在 remote_loading 标记）。
    # 实例之间只取本地数据。互相添加时不能再次聚合对方的会话。
    remote_loading = False
    if not local_only:
        items.extend(remote.remote_sessions(wait_first=False))
        with suppress(Exception):
            remote_loading = bool(remote.remote_sessions_loading())
    # 防抖排序: mtime 主键不变; 同 mtime 时本地条目恒排远端之前(reverse
    # 降序下 remote 后缀取值更大=沉后), 杜绝两侧并列条目在多次响应间翻转
    items.sort(key=lambda item: (item["mtime"],
                                 1 if not item.get("remote") else 0,
                                 item["id"]), reverse=True)
    store.flush_meta_cache()   # 下次启动免去 250+ 会话整文件重解析
    return {"sessions": items,
            "remote_instances": [] if local_only else remote.remote_instance_summaries(),
            "sessions_loading": bool(sessions_loading),
            "remote_loading": bool(remote_loading)}


@app.post("/api/sessions")
async def api_create_session(payload: Optional[dict] = Body(None)):
    """新建会话: 与 CLI 相同的 %Y%m%d-%H%M%S 时间戳 id（UTC）。

    文件在首条消息落盘时才创建，与 CLI 行为一致；id 记入 _pending_sessions，
    让列表/历史接口在落盘前就能认出它。可选携带 workdir: 侧栏项目行"新建任务"
    进入时预选的目录，创建即绑定，列表立刻归组（WS 首条消息的绑定仍是兜底）。
    """
    payload = payload or {}
    # 远程联邦: 显式 instance_id = 在该远端实例上新建会话。透传远端
    # POST /api/sessions(本地只做命名空间包装), workdir 合法性由远端校验;
    # 成功后注入列表缓存, 侧栏立即可见, 不等远端列表 TTL 刷新。
    instance_id = str(payload.get("instance_id") or "").strip()
    if instance_id:
        inst = remote.get_instance(instance_id)
        if inst is None:
            raise HTTPException(status_code=404,
                                detail=remote.RemoteNotFound().detail())
        raw_wd = str(payload.get("workdir") or "").strip()
        resp = await remote.proxy_request(
            inst, "POST", "/api/sessions",
            json_body={"workdir": raw_wd} if raw_wd else None)
        if resp.status_code != 200:
            return resp
        raw_sid = ""
        workdir = None
        try:
            data = json.loads(resp.body)
            raw_sid = str(data.get("id") or "").strip()
            if data.get("workdir"):
                workdir = str(data["workdir"])
        except Exception:
            raw_sid = ""
        if not raw_sid:
            raise HTTPException(status_code=502, detail=t(
                "server_settings.048", {"p0": "invalid session payload"}))
        remote.note_remote_session_created(inst, raw_sid, workdir)
        return {"id": remote.make_remote_sid(inst.id, raw_sid),
                "workdir": workdir, "remote": True,
                "instance_id": inst.id, "instance_name": inst.name}
    existing = set(store.list_sessions()) | _pending_sessions
    sid = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    while sid in existing:  # 同秒重建撞 id → 追加后缀区分
        sid += "w"
    workdir = None
    raw_wd = str((payload or {}).get("workdir") or "").strip()
    if raw_wd:
        wd = Path(raw_wd)
        if not wd.is_dir():
            raise HTTPException(status_code=400, detail=t("server.010", {"p0": raw_wd}))
        workdir = str(wd.resolve())
        store.set_workdir(sid, workdir)
    # 桌宠会话: 固化 danger-full-access + 关计划开关并立即持久化。
    # 桌宠是无人值守的摸鱼挂件（点歌/闲聊/悬浮输入）, 权限弹卡没人批
    # 就是死锁; 不落盘的话 WebSession 会回落全局默认（可能是 prompt+plan）,
    # 播放音乐都要审批。用户仍可在会话里手动降档（记录追加式, 后写覆盖）。
    if (payload or {}).get("pet"):
        store.set_permission_mode(sid, "danger-full-access", plan=False)
    # 创建即固化模型（回归 20261030）: 此前模型要等首条消息才固化全局
    # active, 空窗期（创建→首条消息）内全局切换会波及这个会话——它没有
    # 自己的记录, 一直在"跟随全局"。创建瞬间把当前全局 active 钉进去,
    # 之后全局切换只影响更新的会话。active 未配置/供应商无效时不落垃圾
    # 记录, 维持跟随语义（同 _pin_session_model 的守卫）。
    # 20261210: 去掉「模型必须在 models 列表枚举过」的校验（同
    # _pin_session_model）——自定义 OpenAI 兼容端点常不枚举模型, 校验
    # 会让这类会话固化失败, 永远跟随全局, 被任何全局切换掀翻。
    active = _provider_cfg.get("active") or {}
    prov = next((p for p in _provider_cfg.get("providers", [])
                 if p.get("id") == active.get("provider") and p.get("enabled")), None)
    if prov is not None and active.get("model"):
        store.set_model(sid, str(active["provider"]), str(active["model"]))
    _pending_sessions.add(sid)
    return {"id": sid, "workdir": workdir}


@app.delete("/api/sessions/{session_id}")
async def api_delete_session(session_id: str):
    """删除会话: 删磁盘 JSONL + 清内存态。对话进行中的会话拒删。"""
    # 远程会话: 命名空间 id 确定性路由透传删除(本地 store 无此 id)
    if session_id not in _sessions and session_id not in _pending_sessions:
        target = remote.find_remote_session(session_id)
        if target:
            inst, raw_sid = target
            return await remote.proxy_session_request(inst, raw_sid, "DELETE")
    web_session = _sessions.get(session_id)
    if web_session is not None and web_session.busy:
        raise HTTPException(status_code=409, detail=t("server.011"))
    _pending_sessions.discard(session_id)
    _sessions.pop(session_id, None)
    try:
        store.delete_session(session_id)
    except KeyError:
        # 本就不存在（旧 pending 未落盘等）: 按幂等成功处理，内存态已清
        pass
    return {"ok": True}


@app.post("/api/sessions/batch-delete-archived")
async def api_batch_delete_archived(request: Request, payload: Optional[dict] = Body(None)):
    """仅删除确认时选中的本地归档。兼容旧版不带请求体的全部删除操作。"""
    confirmed = None
    if await request.body():
        # 空数组不删除任何会话。无效的快照不能回退到全部删除。
        ids = (payload or {}).get("session_ids")
        if not isinstance(ids, list) or not all(isinstance(sid, str) for sid in ids):
            raise HTTPException(status_code=422, detail="Expected session_ids: list[str]")
        confirmed = set(ids)
    deleted: list[str] = []
    skipped_busy = 0
    for sid in store.list_sessions():
        if confirmed is not None and sid not in confirmed:
            continue
        if not store.get_session_meta(sid)["archived"]:
            continue
        web_session = _sessions.get(sid)
        if web_session is not None and web_session.busy:
            skipped_busy += 1
            continue
        try:
            store.delete_session(sid)
        except KeyError:
            pass
        _sessions.pop(sid, None)
        _pending_sessions.discard(sid)
        deleted.append(sid)
    return {"deleted": deleted, "skipped_busy": skipped_busy}


@app.post("/api/sessions/batch-archive")
async def api_batch_archive_sessions(request: dict):
    """批量归档: N 天前的未归档会话一次性收进归档视图。

    days 必须为正整数（前端固定 7/30/90 三档）。逐会话追加 ArchiveRecord
    （与单会话归档同一通道）; 对话中的会话跳过并在结果里计数, 不部分失败。
    """
    try:
        days = int(request.get("days"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=422, detail=t("server.012"))
    if days <= 0:
        raise HTTPException(status_code=422, detail=t("server.013"))
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    archived = 0
    skipped_busy = 0
    for sid in store.list_sessions():
        # 会话 id 是 %Y%m%d-%H%M%S 的 UTC 时间戳, 字典序即时间序
        try:
            created = datetime.strptime(sid.split("w")[0], "%Y%m%d-%H%M%S")\
                .replace(tzinfo=timezone.utc)
        except ValueError:
            continue   # 非 timestamp 形状的 id 不碰
        if created >= cutoff:
            continue
        web_session = _sessions.get(sid)
        if web_session is not None and web_session.busy:
            skipped_busy += 1
            continue
        meta = store.get_session_meta(sid)
        if meta["archived"]:
            continue   # 已归档: 不重复追加记录
        store.archive_session(sid, True)
        archived += 1
    return {"archived": archived, "skipped_busy": skipped_busy}


@app.post("/api/sessions/{session_id}/archive")
async def api_archive_session(session_id: str, request: dict):
    """归档/恢复: 追加一条 archive 记录（展示取最新）。对话中的会话拒归档。"""
    target = remote.find_remote_session(session_id)
    if target:
        # 远端会话不支持归档(本地不收藏远程归档); 仅保留 archived=false
        # 的恢复语义, 让此前已被归档的远端会话能正常回主列表。
        if request.get("archived") is not False:
            raise HTTPException(status_code=400, detail=t("server.030"))
        inst, raw_sid = target
        return await remote.proxy_session_request(
            inst, raw_sid, "POST", "/archive",
            json_body={"archived": False})
    archived = request.get("archived")
    if not isinstance(archived, bool):
        raise HTTPException(status_code=422, detail=t("server.014"))
    web_session = _sessions.get(session_id)
    if web_session is not None and web_session.busy and archived:
        raise HTTPException(status_code=409, detail=t("server.015"))
    if session_id not in set(store.list_sessions()) \
            and session_id not in _pending_sessions:
        raise HTTPException(status_code=404, detail=t("server.016"))
    store.archive_session(session_id, archived)
    return {"ok": True, "archived": archived}


@app.post("/api/sessions/{session_id}/pin")
async def api_pin_session(session_id: str, request: dict):
    """置顶/取消: 追加一条 pin 记录（展示取最新）。置顶不影响对话, busy 不拒。"""
    target = remote.find_remote_session(session_id)
    if target:
        inst, raw_sid = target
        return await remote.proxy_session_request(
            inst, raw_sid, "POST", "/pin",
            json_body={"pinned": request.get("pinned")})
    pinned = request.get("pinned")
    if not isinstance(pinned, bool):
        raise HTTPException(status_code=422, detail=t("server.052"))
    if session_id not in set(store.list_sessions()) \
            and session_id not in _pending_sessions:
        raise HTTPException(status_code=404, detail=t("server.016"))
    store.pin_session(session_id, pinned)
    return {"ok": True, "pinned": pinned}


@app.post("/api/sessions/{session_id}/rename")
async def api_rename_session(session_id: str, request: dict):
    """手动重命名: 追加一条 title 记录（展示取最新）。未落盘的会话不可重命名。"""
    title = str(request.get("title") or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail=t("server.017"))
    target = remote.find_remote_session(session_id)
    if target:
        inst, raw_sid = target
        return await remote.proxy_session_request(
            inst, raw_sid, "POST", "/rename",
            json_body={"title": title[:60]})
    title = title[:60]
    if session_id not in set(store.list_sessions()):
        raise HTTPException(status_code=404, detail=t("server.018"))
    store.set_title(session_id, title)
    # 手动命名优先: 标记已命名，首轮 AI 命名不再覆盖它
    web_session = _sessions.get(session_id)
    if web_session is not None:
        web_session.titled = True
    return {"ok": True, "title": title}


@app.post("/api/sessions/{session_id}/workdir")
async def api_set_session_workdir(session_id: str, request: dict):
    """改绑/解绑会话的项目目录: 追加一条 workdir 记录（展示取最新一条）。

    workdir 传目录路径 = 改绑（校验存在并 resolve）; 传 null/空串 = 解绑,
    会话退为"任务"。解除绑定常由"移除项目"批量调用——不删会话, 磁盘文件不动。
    未落盘的会话（pending）同样允许解绑: 记录落盘, 与首条消息共处一个 JSONL。
    """
    target = remote.find_remote_session(session_id)
    if target:
        inst, raw_sid = target
        return await remote.proxy_session_request(
            inst, raw_sid, "POST", "/workdir",
            json_body={"workdir": request.get("workdir")})
    web_session = _sessions.get(session_id)
    if web_session is not None and web_session.busy:
        raise HTTPException(status_code=409, detail=t("server.019"))
    exists = session_id in set(store.list_sessions()) or session_id in _pending_sessions
    if not exists:
        raise HTTPException(status_code=404, detail=t("server.020"))

    raw_wd = str(request.get("workdir") or "").strip()
    if raw_wd:
        wd = Path(raw_wd)
        if not wd.is_dir():
            raise HTTPException(status_code=400, detail=t("server.021", {"p0": raw_wd}))
        workdir: Optional[str] = str(wd.resolve())
    else:
        workdir = None
    store.set_workdir(session_id, workdir)
    if web_session is not None:
        web_session.workdir = workdir   # 运行态同步, 恢复对话时不再绑回旧目录
        # workspace 根跟着改绑走（runtime 未组装时下次组装会带上新值）
        if web_session.runtime is not None:
            web_session.runtime.set_workspace_roots(_workspace_roots_for(workdir))
    return {"ok": True, "workdir": workdir}


@app.get("/api/dirs")
async def api_list_dirs(path: str = ""):
    """列出某目录下的子目录（前端工作目录选择器浏览用）。path 缺省为服务进程 cwd。"""
    target = Path(path) if path.strip() else Path.cwd()
    if not target.is_dir():
        raise HTTPException(status_code=400, detail=t("server.022", {"p0": target}))
    try:
        target = target.resolve()
        dirs = sorted(
            (p.name for p in target.iterdir() if p.is_dir() and not p.name.startswith(".")),
            key=str.lower,
        )
    except OSError as e:
        raise HTTPException(status_code=400, detail=t("server.023", {"p0": e}))
    return {"path": str(target), "dirs": dirs}


_FILE_PREVIEW_MAX_BYTES = 512 * 1024
_FILE_SEARCH_SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", ".venv", "venv", "node_modules", "target", "build",
    "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", "site-packages",
    ".worktrees", ".tox", ".next", ".nuxt",
})
# 模糊定位预算: 目录层级、遍历条目数与墙钟。宁可 404 也不让点击卡住事件线程。
# 目录后缀探测只跳过真·重目录(VCS/依赖/构建缓存); build/dist/target 仍进入,
# 否则 `build/x.js` 这类缺失前导目录的引用找不到。按文件名全树扫描那一阶段
# 仍用上面的 _FILE_SEARCH_SKIP_DIRS(避免百万级产物文件拖垮兜底扫描)。
_FILE_SEARCH_SKIP_HEAVY = frozenset({
    ".git", ".hg", ".svn", ".venv", "venv", "node_modules", "site-packages",
    ".next", ".nuxt", ".worktrees", ".tox",
})
_FILE_SEARCH_MAX_DEPTH = 10
_FILE_SEARCH_MAX_DIRS = 100000      # 目录后缀探测: 只扫目录, 不看文件
_FILE_SEARCH_MAX_ENTRIES = 300000   # 兜底按文件名全树扫描
_FILE_SEARCH_MAX_SECONDS = 2.5


def _is_in_tree(target: Path, base: Path) -> bool:
    """resolve 后必须是 base 的后代（或 base 本身的文件）。"""
    return target == base or target.is_relative_to(base)


def _walk_ci(cur: Path, parts: tuple[str, ...]) -> Optional[Path]:
    """按小写名逐级进入(已确定起点)子目录, 末级要求是文件; 任一级缺失/失败返回 None。

    用于目录后缀探测: 找到名为 want_dirs[0] 的目录后, 以大小写不敏感方式
    验证剩余路径是否真实存在(POSIX 上大小写敏感文件系统也同口径)。
    """
    import os

    for part in parts:
        try:
            with os.scandir(cur) as it:
                nxt = None
                for e in it:
                    if e.name.lower() == part:
                        nxt = Path(e.path)
                        break
        except OSError:
            return None
        if nxt is None:
            return None
        cur = nxt
    try:
        return cur.resolve() if cur.is_file() else None
    except OSError:
        return None


def _locate_preview_file(raw_path: str, workdir: str = "") -> tuple[Path, Path, str]:
    """定位前端点击的文件（支持 file:///、绝对/相对路径、站点根路径与模糊匹配）。

    20261210 权限收敛: 只允许读取当前会话 workdir 树内的文件。workdir
    未设置/无效 → 一律 400 拒绝（不再退化到 Path.cwd() 搜全仓库——那会
    让任何会话读到 aulos 安装目录源码）。workdir 树外的绝对路径同样拒绝。
    前端在渲染阶段已做同口径校验（树外的文件名不渲染成链接）, 这里是
    服务端兜底。

    20261215 修复"点文件却 file not found": 模型常写站点根路径
    (/static/app.css)、少写一层目录 (src-tauri/main.rs)、或引用隐藏目录
    (.cargo/config.toml)、构建目录 (dist/latest.json) 下的真实文件。
    直连路径未命中时按"文件名 + 目录公共前后缀"在树内打分定位, 返回
    第三个值 "exact"/"name" 供前端提示已按文件名匹配。
    """
    import os
    import time
    from urllib.parse import unquote

    p = unquote((raw_path or "").strip())
    if "#" in p:
        p = p.split("#", 1)[0]
    explicit_file = p.lower().startswith("file://") or p.startswith("~")
    if p.lower().startswith("file:///"):
        p = p[8:]
        # POSIX 路径 file:///etc/hosts 保留前导斜杠; Windows file:///D:/... 去掉前导斜杠
        if not (len(p) >= 2 and p[1] == ":"):
            p = "/" + p
    elif p.lower().startswith("file://"):
        p = p[7:]
    if p.startswith("~"):
        # ~/.aulos/... 这类家目录引用: 展开后走树内校验(通常 403), 不要当成
        # 相对路径去/workdir下面找 ~ 目录。
        p = os.path.expanduser(p)

    if not p:
        raise HTTPException(status_code=400, detail="empty file path")
    if not workdir.strip() or not Path(workdir).is_dir():
        # 会话没有可用 workdir: 无法界定可读范围, 直接拒绝（不退化到 cwd）
        raise HTTPException(status_code=400, detail="session has no workdir")

    base = Path(workdir).resolve()
    cand = Path(p)
    # Windows 上 /static/app.css 不是绝对路径(is_absolute=False); POSIX 上是。
    # 站点路径优先匹配工作目录下的同路径文件。显式文件 URI、家目录引用
    # 只按文件路径解释。树外的绝对路径不能继续按文件名模糊匹配。
    root_relative = p.startswith("/") and not explicit_file
    tries: list[Path] = []
    if root_relative:
        tries.append((base / p.lstrip("/\\")).resolve())
    if cand.is_absolute():
        tries.append(cand.resolve())
    elif not root_relative:
        tries.append((base / cand).resolve())

    for target in tries:
        if not _is_in_tree(target, base):
            raise HTTPException(status_code=403, detail="file outside session workdir")
        if target.is_file():
            return target, base, "exact"

    # 树内但原路径不存在 → 模糊定位
    import time

    want = cand.name.lower()
    if not want or want in (".", "..") or any(ch in want for ch in "*?<>"):
        raise HTTPException(status_code=404, detail=f"file not found: {p}")
    want_dirs = tuple(x.lower() for x in cand.parts[:-1]
                      if x not in ("", "/", "\\"))
    deadline = time.monotonic() + _FILE_SEARCH_MAX_SECONDS

    # 2) 目录后缀探测: 模型常省略前导目录(A/SRC/D/W.txt 写成 SRC/D/W.txt)。
    #    只扫目录(比扫文件快一个量级、不受文件数预算影响): 找名为 want_dirs[0]
    #    的目录, 再验证其下"剩余目录/文件名"是否存在。数万文件的仓库也能秒中。
    if want_dirs:
        first = want_dirs[0]
        rest = want_dirs[1:] + (want,)
        suffix_hits: list[tuple[int, str, Path]] = []
        dstack: list[tuple[Path, int]] = [(base, 0)]
        dirs_seen = 0
        while dstack and dirs_seen < _FILE_SEARCH_MAX_DIRS:
            if time.monotonic() > deadline:
                break
            cur, depth = dstack.pop()
            dirs_seen += 1
            try:
                with os.scandir(cur) as it:
                    for e in it:
                        try:
                            if not e.is_dir(follow_symlinks=False):
                                continue
                        except OSError:
                            continue
                        name = e.name.lower()
                        nxt_depth = depth + 1
                        sub = Path(e.path)
                        if name == first:
                            hit = _walk_ci(sub, rest)
                            if hit is not None and _is_in_tree(hit, base):
                                suffix_hits.append((nxt_depth, str(hit).lower(), hit))
                        if (nxt_depth < _FILE_SEARCH_MAX_DEPTH
                                and name not in _FILE_SEARCH_SKIP_HEAVY):
                            dstack.append((sub, nxt_depth))
            except OSError:
                continue
        if suffix_hits:
            suffix_hits.sort(key=lambda m: (m[0], m[1]))
            return suffix_hits[0][2], base, "name"

    # 3) 兜底: 全树按文件名扫描, 目录按公共前缀/后缀打分(少写中间层/裸文件名)
    found: list[tuple[int, int, int, str, Path]] = []
    stack: list[tuple[Path, tuple[str, ...]]] = [(base, ())]
    visited = 0
    dirs_exact = False
    while stack and visited < _FILE_SEARCH_MAX_ENTRIES:
        if time.monotonic() > deadline:
            break
        cur, rel = stack.pop()
        try:
            entries = list(os.scandir(cur))
        except OSError:
            continue
        for entry in entries:
            visited += 1
            name = entry.name.lower()
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if is_dir:
                if (len(rel) < _FILE_SEARCH_MAX_DEPTH
                        and name not in _FILE_SEARCH_SKIP_DIRS):
                    stack.append((Path(entry.path), rel + (name,)))
                continue
            if name != want or not entry.is_file():
                continue
            prefix = 0
            for a, b in zip(want_dirs, rel):
                if a != b:
                    break
                prefix += 1
            suffix = 0
            for a, b in zip(reversed(want_dirs), reversed(rel)):
                if a != b:
                    break
                suffix += 1
            if len(found) < 500:
                found.append((prefix, suffix, len(rel), entry.path.lower(),
                              Path(entry.path)))
            if want_dirs and prefix == len(want_dirs):
                dirs_exact = True
        if dirs_exact:
            break

    if not found:
        raise HTTPException(status_code=404, detail=f"file not found: {p}")
    found.sort(key=lambda m: (-m[0], -m[1], m[2], m[3]))
    best_prefix, best_suffix = found[0][0], found[0][1]
    if want_dirs and best_prefix == 0 and best_suffix == 0:
        # 有多个同名文件、且与原路径毫无目录关联: 不猜, 保持 404。
        if len(found) > 1:
            raise HTTPException(status_code=404, detail=f"file not found: {p}")
    target = found[0][4].resolve()
    if not _is_in_tree(target, base) or not target.is_file():
        raise HTTPException(status_code=404, detail=f"file not found: {p}")
    return target, base, "name"


def _resolve_preview_file(raw_path: str, workdir: str = "") -> tuple[Path, Path]:
    """兼容入口: 只返回 (target, base); 需要匹配方式时用 _locate_preview_file。"""
    target, base, _ = _locate_preview_file(raw_path, workdir)
    return target, base


def _read_preview_file(path: str = "", workdir: str = "") -> dict:
    """同步读取并校验预览文件内容（供 /api/file 线程池执行及单测直调）。"""
    target, base, matched_by = _locate_preview_file(path, workdir)
    try:
        size = target.stat().st_size
        with target.open("rb") as f:
            raw = f.read(_FILE_PREVIEW_MAX_BYTES + 1)
    except OSError as e:
        raise HTTPException(status_code=400, detail=str(e))
    truncated = len(raw) > _FILE_PREVIEW_MAX_BYTES
    if truncated:
        raw = raw[:_FILE_PREVIEW_MAX_BYTES]
    if b"\x00" in raw[:4096]:
        raise HTTPException(status_code=415, detail="binary file preview is not supported")
    text = raw.decode("utf-8", errors="replace")
    try:
        rel_path = target.relative_to(base).as_posix()
    except ValueError:
        rel_path = target.as_posix()
    ext = target.suffix.lstrip(".").lower()
    return {
        "path": target.as_posix(),
        "rel_path": rel_path,
        "name": target.name,
        "ext": ext,
        "size": size,
        "total_lines": text.count("\n") + (1 if text else 0),
        "truncated": truncated,
        "content": text,
        "matched_by": matched_by,
    }


@app.get("/api/file")
async def api_read_file(path: str = "", workdir: str = ""):
    """只读文件预览接口（供聊天区点击文件名后在右侧分栏预览源码/文档）。"""
    import anyio
    return await anyio.to_thread.run_sync(_read_preview_file, path, workdir)


@app.get("/api/sessions/search")
async def api_search_sessions(q: str = "", local_only: bool = False):
    """会话全文搜索: FTS5 倒排索引（毫秒级 + 相关性排序）, 返回
    {会话id: [摘录...]}——契约与旧线性扫描完全一致, 前端零改动。
    索引未就绪时回落 store.search_sessions 旧行为（首次使用踢后台
    建索引, 建完自动切 FTS）。文件 IO 阻塞, 丢线程池跑不卡事件循环。"""
    import anyio

    from aulos.search_index import search_sessions_fts
    local_hits = await anyio.to_thread.run_sync(search_sessions_fts, store, q)
    # 远程联邦: 远端索引在其本机, 本地查不到——把 q 透传所有实例, 复用
    # 共享连接池(不再每次新建 ClientSession), 结果 key 带命名空间前缀合并
    if not local_only and q.strip():
        try:
            remote_hits = await remote.search_remote_sessions(q)
            for k, v in remote_hits.items():
                local_hits.setdefault(k, v)
        except Exception as e:
            log.debug("remote search skipped: %s", e)
    return local_hits


@app.get("/api/sessions/{session_id}/messages")
async def api_get_messages(session_id: str):
    # 远程会话: 历史透传(两侧返回结构同构, 前端无感)
    target = remote.find_remote_session(session_id)
    if target:
        inst, raw_sid = target
        return await remote.proxy_session_request(
            inst, raw_sid, "GET", "/messages")
    if session_id not in set(store.list_sessions()):
        # 新建后尚未落盘的会话: 返回空历史而不是 404——否则前端"新建会话"
        # 会走加载失败分支，渲染成空白
        return {"session_id": session_id, "messages": [],
                "workdir": store.get_workdir(session_id),
                "subagent_streams": {}}
    detail, _ = store.load_session_detail(session_id)
    return {"session_id": session_id,
            "messages": [_message_to_dict(m, ts) for m, ts in detail],
            "workdir": store.get_workdir(session_id),
            # 子代理流持久化: 回放时前端按真实流重建面板（替代 /api/agents
            # 摘要回填）。旧会话无流记录 → 空 dict, 前端跳过回放。
            # merge_stream_snapshots: 运行中 agent 的未冲刷缓冲尾部并入,
            # 刷新/重开页面追平到当前时刻, ok=None 让前端保持运行态。
            "subagent_streams": merge_stream_snapshots(
                store.get_subagent_streams(session_id), session_id)}


def _prune_subagent_streams_once() -> int:
    """会话流按保留期清理一轮: 与 manifest 的 DEFAULT_RETENTION_DAYS
    同一个口径(7 天)。以会话为粒度剔除(见 store.prune_subagent_streams),
    返回发生重写的会话数。"""
    n = 0
    try:
        for sid in store.list_sessions():
            try:
                if store.prune_subagent_streams(
                        sid, retention_days=_STREAM_RETENTION_DAYS):
                    n += 1
            except Exception:
                continue
    except Exception:
        pass
    return n


_STREAM_RETENTION_DAYS = 7   # 与 orchestrator.DEFAULT_RETENTION_DAYS 同口径


async def _daily_stream_prune_loop() -> None:
    """每日一轮: 会话子代理流超期清理。首轮延迟 10s(让位启动探测), 之后
    每 24h 重跑。异常吞掉——清理失败不影响服务。"""
    import asyncio
    while True:
        try:
            await asyncio.sleep(24 * 3600)
        except Exception:
            return
        try:
            _prune_subagent_streams_once()
        except Exception:
            pass


def _startup_stream_prune() -> None:
    """启动清一轮(由后台维护线程调用; 只对有流记录的会话重写)。"""
    try:
        _prune_subagent_streams_once()
    except Exception:
        pass


_STARTUP_SCAN_WAIT_TIMEOUT = 15.0   # 等待首轮元数据扫描完成的兜底上限(秒)


def _run_startup_maintenance_jobs() -> None:
    """孤儿对账 + 模型回填 + 子代理流裁剪: 三项都是幂等、可并发的维护。

    以前挂在 startup 事件里同步跑: 每个会话要整文件读 JSONL, 250 个会话
    (约 184MB) 实测 2~3s, uvicorn 的 "Application startup complete" 一直
    等着, 首屏白白延后。20261215 起交给后台线程, 但此前固定 sleep(2.5)
    是盲等: 慢机首屏扫描还没完就开始回填/裁剪抢磁盘, 快机又白等。
    20261220 改为等待首轮轻量元数据扫描的完成信号（无会话/已完成立即
    继续, 超时兜底继续）, 之后 backfill/prune 复用元数据缓存不再重解析。
    写路径已有 _append_lock 与 os.replace 原子替换, 与读请求并发安全。"""
    try:
        if not store.initial_meta_scan_done.is_set():
            ordered = store.list_sessions_by_mtime()
            if ordered:
                store.start_meta_scan(ordered)
                if not store.initial_meta_scan_done.wait(
                        _STARTUP_SCAN_WAIT_TIMEOUT):
                    print("[aulos] 会话元数据首轮扫描超时, 启动维护先继续",
                          flush=True)
    except Exception as exc:
        print(f"[aulos] 启动维护等待首轮扫描跳过: {exc}", flush=True)
    for job in (_reconcile_orphan_agents, _startup_backfill_models,
                _startup_stream_prune):
        try:
            job()
        except Exception as exc:   # 维护失败不挡运行
            print(f"[aulos] 启动维护 {job.__name__} 跳过: {exc}", flush=True)


def _startup_maintenance() -> None:
    import threading
    threading.Thread(target=_run_startup_maintenance_jobs,
                     name="aulos-startup-maintenance", daemon=True).start()


async def _start_daily_stream_prune() -> None:
    """每日裁剪循环留在事件循环线程: 后台线程里 get_event_loop 拿不到 loop。"""
    import asyncio
    asyncio.create_task(_daily_stream_prune_loop())


async def _register_main_loop() -> None:
    """联邦后台刷新/健康轮询需要主 loop 引用并启动周期探测。"""
    remote.set_main_loop(asyncio.get_running_loop())
    remote.start_health_monitor()


async def _close_remote_session() -> None:
    """进程退出时停止健康轮询并释放联邦共享连接池。"""
    await remote.stop_health_monitor()
    await remote.aclose_shared_session()


app.router.add_event_handler("startup", _startup_maintenance)
app.router.add_event_handler("startup", _start_daily_stream_prune)
app.router.add_event_handler("startup", _register_main_loop)
app.router.add_event_handler("shutdown", _close_remote_session)


@app.get("/api/plans")
async def api_list_plans():
    """实施计划摘要: 供历史计划列表/回放回填可点开的计划卡。

    计划由 WebPermissionPrompter 在弹卡时持久化（~/.aulos/plans/）,
    决议落地回写状态。返回摘要字段（全文走详情接口, 点开才拉）。
    失败时返回空列表, 不阻塞前端。"""
    import anyio
    try:
        return await anyio.to_thread.run_sync(plans_mod.list_plans)
    except Exception:
        return []


@app.get("/api/plans/{plan_id}")
async def api_get_plan(plan_id: str):
    """计划全文详情: {plan_id, session_id, ts, status, plan_markdown}。"""
    import anyio
    try:
        record = await anyio.to_thread.run_sync(plans_mod.load_plan, plan_id)
    except Exception:
        record = None
    if record is None:
        raise HTTPException(status_code=404, detail="plan not found")
    return record


# ============================================================================
# REST: 子代理（Rune 运行中视角的 HTTP 面）
# ============================================================================

@app.post("/api/sessions/{session_id}/agents/{agent_id}/cancel")
async def api_cancel_subagent(session_id: str, agent_id: str):
    """前端 #sa-live 停止按钮: 取消单个运行中子代理。

    编排器置位 cancel_event（worker 在下一个历史一致点被打断, 已产出的
    部分证据保留）+ running manifest 立即落盘 failed + subagent_done
    经该会话 sink 广播翻卡片。幂等: 终态 agent 取消是 no-op。

    远程联邦会话（sid = remote:{inst}:{raw_sid}）: worker 跑在远端实例
    的编排器里, 本地 manifest 根本不存在——不透传的话 get_status 直接
    404, 用户点 ✕ 永远"取消不生效"（真实事故 20261219: remote 会话的
    连续四发 cancel 全 404）。转发到远端的同路径, raw_sid 还原后拼接。"""
    target = remote.find_remote_session(session_id)
    if target:
        inst, raw_sid = target
        from urllib.parse import quote as _q
        return await remote.proxy_session_request(
            inst, raw_sid, "POST",
            f"/agents/{_q(agent_id, safe='')}/cancel")
    sink = _subagent_event_sink(session_id)
    from aulos.agent_tools import get_orchestrator
    try:
        outcome = get_orchestrator().cancel_agent(agent_id, sink=sink)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="agent not found")
    return outcome


# ============================================================================
# REST: 设置（思考等级 + 权限模式 + 激活模型）
# ============================================================================# ============================================================================
# 功能域路由: 摸鱼电台(网易云+B站)与桌宠, 拆分至独立模块（挂同一 app）。
# import 即注册; 兼容别名供既有测试/调用点使用。
# ============================================================================

from aulos.web.server_music import (  # noqa: E402  _music_call/_library_call 测试引用
    _music_call,
    _library_call,
)
import aulos.web.server_bilibili  # noqa: E402,F401  import 即挂路由
import aulos.web.server_stats  # noqa: E402,F401  import 即挂路由
import aulos.web.server_settings  # noqa: E402,F401  import 即挂路由
import aulos.web.server_browser  # noqa: E402,F401  import 即挂路由
import aulos.web.server_search  # noqa: E402,F401  import 即挂路由
import aulos.web.server_policy  # noqa: E402,F401  import 即挂路由

# --- re-export 拆分域的全部共享名: 既有 `from server import X` 调用点
# --- 与测试零改动（名字仍以本模块命名空间为准） ---
from aulos.web.server_settings import (  # noqa: E402,F401  re-export
    _resync_session_prompts, _rebind_skill_tools,
    api_get_skills, api_install_skills, api_delete_skill,
    api_get_memory, api_add_memory, api_update_memory, api_delete_memory,
    api_mcp_status, _mcp_servers_setting, api_get_mcp_servers,
    _validate_mcp_entry, api_save_mcp_servers, api_mcp_reload,
    api_get_settings, api_post_settings,
    _save_setting, _save_permission_mode,
    api_get_providers, api_get_utility_provider, api_save_utility_provider,
    api_get_worker_provider, api_save_worker_provider,
    api_save_providers, api_open_config,
)
from aulos.web.server_browser import (  # noqa: E402,F401  re-export
    api_browser_status, api_browser_install, api_browser_install_chromium,
    api_browser_uninstall,
)
from aulos.web.server_policy import (  # noqa: E402,F401  re-export
    _apply_allowlist_to_runtimes, _workspace_roots_for,
    _apply_workspace_roots_to_runtimes, _apply_policy_list,
    api_get_allowlist, api_add_allowlist_rule, api_delete_allowlist_rule,
    api_add_session_allow_rule,
    api_get_denylist, api_add_denylist_rule, api_delete_denylist_rule,
    api_get_sensitive_paths, api_add_sensitive_path, api_delete_sensitive_path,
    api_get_additional_dirs, api_add_additional_dir, api_delete_additional_dir,
    api_permission_respond,
)
from aulos.web.server_pets import (  # noqa: E402,F401  测试引用内部函数
    _pets_dirs,
    _pet_sheets,
    _list_pets,
    _scan_pet_folder,
    _pet_persona,
    _image_size,
    _pet_api_client,
    _pet_system_prompt,
    _pet_quip_prompt,
    _pet_parse_reply,
    api_ping,
)


# ============================================================================
# WebSocket: 双向通道（服务端推事件 + 浏览器回审批/停止）
# ============================================================================

@app.websocket("/ws/{session_id}")
async def ws_endpoint(websocket: WebSocket, session_id: str):
    # WS 握手同样过门禁: 令牌可在 query 或 cookie（页面已种入）
    provided = (websocket.query_params.get("token")
                or websocket.cookies.get("aulos_token"))
    if API_TOKEN and provided != API_TOKEN:
        await websocket.close(code=1008)
        return
    # 远程联邦: 远端会话的 WS 在门禁后短路——本地 accept 后双向中继到
    # 远端 /ws/{raw_sid}(帧 session_id 命名空间重写, busy/权限/模型切换全兼容),
    # 不创建本地 web_session、不进本地 dispatch。
    # 远端实例可能刚被移除。仍交给中继关闭失效连接，绝不能落回本地执行。
    if remote.parse_remote_sid(session_id):
        await websocket.accept()
        await remote.relay_ws(websocket, session_id)
        return
    await websocket.accept()
    web_session = get_or_create_web_session(session_id)
    loop = asyncio.get_running_loop()
    out_queue: asyncio.Queue = asyncio.Queue()

    async def sender():
        # 专职发送协程: 收发分离，避免与 receive 循环交错写同一 socket
        while True:
            payload = await out_queue.get()
            await websocket.send_text(json.dumps(payload, ensure_ascii=False))

    sender_task = asyncio.create_task(sender())

    def emit(payload) -> None:
        """工作线程调用: 事件路由到本连接的发送队列（线程安全、非阻塞）。"""
        loop.call_soon_threadsafe(out_queue.put_nowait, payload)

    # 注册本连接的事件出口: 会话事件广播给所有连接（多窗口/标签同时打开同一会话）
    token = web_session.add_emit(emit)
    web_session.loop = loop

    # 连接即下发权威 busy 快照: 客户端 busy 的唯一清除途径是 turn_done/error,
    # 服务进程死亡丢掉收尾事件后, 重连客户端会带着过期的本地 busy 把死轮次
    # 的悬空工具卡永远保留"运行中"（历史回放的收口被 !busy 跳过）。快照只进
    # 本连接的队列（非广播）: false 而本地忙碌 → 按轮次终点收口; true → 跟上。
    out_queue.put_nowait({"type": "busy_sync", "busy": web_session.busy})
    # 子代理运行中快照紧随其后（Rune 视角的断线追平）: /messages 只回
    # 磁盘已冲刷的流 + 刷新时刻的缓冲快照, 纯 WS 重连（不刷新页面）走
    # 这里——当前仍在跑的子代理逐个补发 {agent_id, events}(磁盘流 +
    # 缓冲快照合并后的全量事件)。前端按卡上已渲染的事件数去重续播;
    # 卡片不存在时前端先按 agent_id 建卡再续播。已终态的 agent 不补发:
    # done 早晚随回放/已完成卡片就位, 补发反而把终态卡翻回运行态。
    # has_card 判断刻意不放后端——DOM 状态只有前端知道。
    try:
        _sync_streams = merge_stream_snapshots(
            store.get_subagent_streams(session_id), session_id)
        _sync_payloads = []
        for _aid, _agg in _sync_streams.items():
            if _agg.get("ok") is not None:
                continue                      # 已终态: 不补发
            _sync_payloads.append({
                "type": "subagent_sync", "agent_id": _aid,
                "events": _agg.get("events") or []})
        if _sync_payloads:
            out_queue.put_nowait({"type": "subagent_sync_batch",
                                  "agents": _sync_payloads})
    except Exception:
        pass                                  # 快照失败不阻塞建连
    # LLM 层全局快照紧随 busy_sync: 指示器要在建连瞬间就是真实值,
    # 不等下一次状态变化才有。
    out_queue.put_nowait({"type": "llm_status", "ok": _llm_status["ok"],
                          "detail": _llm_status["detail"]})

    def emit_error(message: str) -> None:
        emit({"type": "error", "message": message})

    try:
        while True:
            try:
                raw = await websocket.receive_json()
            except WebSocketDisconnect:
                raise
            except ValueError:  # JSON 解析失败（WebSocketDisconnect 不是 ValueError）
                emit_error(t("server.024"))
                continue
            msg_type = raw.get("type")

            if msg_type == "user":
                text = str(raw.get("text") or "").strip()
                attachments, att_err = _parse_attachments(raw.get("attachments"))
                if att_err:
                    emit_error(att_err)
                    continue
                # text 与 attachments 同时为空才丢弃（允许只发图不打字）
                if not text and not attachments:
                    continue
                if web_session.busy:
                    plan_rid = (web_session.prompter.pending_plan_request_id()
                                if web_session.prompter is not None else None)
                    if plan_rid is not None:
                        # 卡在计划审批上时用户继续发消息 = 隐性否决当前计划:
                        # 新消息置顶排队 + stop_requested + prompter.cancel——
                        # 与「立即」插队同款打断语义（cancel 使 decide 以 DENY
                        # 解除, 模型收到计划被拒后就地收束, 不会盲目修订）。
                        # 当前轮 turn_done 后 finally 经 _start_pending_turn
                        # 接力, 待发送区的全部消息合并成一次新请求开跑。
                        web_session.pending.insert(0, {
                            "qid": str(raw.get("qid") or uuid.uuid4()),
                            "text": text,
                            "attachments": attachments,
                        })
                        web_session.stop_requested = True
                        web_session.prompter.cancel()
                        emit({"type": "turn_interrupting"})
                        continue
                    # 本轮还在跑: 静默追加进会话级排队区, 当前轮结束后自动接力;
                    # 前端在待发送气泡上提供「立即」按钮, 需要插队时发 queue_promote。
                    # qid 由前端生成（本地排队卡片与后端排队区对齐）, 缺失时兜底生成
                    if len(web_session.pending) >= 10:
                        emit_error(t("server.025"))
                        continue
                    web_session.pending.append({
                        "qid": str(raw.get("qid") or uuid.uuid4()),
                        "text": text,
                        "attachments": attachments,
                    })
                    emit({"type": "turn_queued_user", "position": len(web_session.pending)})
                    continue
                # 首条消息可携带工作目录（项目的意义）: 只在未设置时落一次
                raw_wd = str(raw.get("workdir") or "").strip()
                if web_session.workdir is None and raw_wd:
                    wd = Path(raw_wd)
                    if not wd.is_dir():
                        emit_error(t("server.026", {"p0": raw_wd}))
                        continue
                    web_session.workdir = str(wd.resolve())
                    store.set_workdir(web_session.session_id, web_session.workdir)
                # 给已归档的会话发消息 = 恢复它: 自动取消归档并广播,
                # 防止"我在归档列表里发了消息, 主列表却没有它"的困惑
                if store.get_session_meta(web_session.session_id)["archived"]:
                    store.archive_session(web_session.session_id, False)
                    web_session.broadcast({"type": "session_unarchived"})
                # 首轮固化会话模型（在 runtime 组装前: 组装即取固化值）
                _pin_session_model(web_session)
                try:
                    load_runtime_for(web_session)
                except Exception as e:
                    emit_error(t("server.027", {"p0": e}))
                    continue
                # runtime 已存在且本会话仍是跟随态（历史固化被跳过的会话）:
                # 组装后全局可能变过多次, runtime._model 停在组装那一刻——
                # 对齐到当前固化值, 否则显示 A（固化回显）执行 B（旧组装值）
                if (web_session.runtime is not None
                        and web_session.model_id is not None
                        and web_session.runtime.model != web_session.model_id):
                    web_session.runtime.set_model(web_session.model_id)
                _start_turn(web_session, text, web_session.broadcast,
                            attachments=attachments)

            elif msg_type == "queue_promote":
                # 「立即」: 把待发送区里的这条提到最前, 并叫停当前轮——
                # 回落后待发送区的全部消息合并成一次新请求接力开跑。
                # 被打断的当前任务就地收束, 不自动续跑（与手动停止一致）。按 qid 配对
                qid = str(raw.get("qid") or "").strip()
                promote_pending(web_session, qid)

            elif msg_type == "queue_remove":
                # 编辑/删除待发送卡片: 按 qid 从待发送区移除, 静默无回执
                qid = str(raw.get("qid") or "").strip()
                if qid:
                    web_session.pending = [
                        it for it in web_session.pending
                        if it.get("qid") != qid
                    ]

            elif msg_type == "set_permission_mode":
                # 会话内下拉框: 只切本会话（全局默认值走 REST /api/settings）。
                # 载荷: mode = 基础模式名（缺省 = 不变）; plan = 计划开关
                # （缺省 = 不变）。两者相互独立, 可单独或同时设置。
                # "plan"/"read-only" 是旧版并列模式时代的值——归一为
                # "计划开、基础模式不变"（兼容旧前端标签页）。
                raw_mode = str(raw.get("mode") or "").strip().lower()
                raw_plan = raw.get("plan")
                legacy_plan = raw_mode in ("plan", "read-only")
                mode = NAME_TO_MODE.get(raw_mode) if raw_mode else None
                if raw_mode and not legacy_plan \
                        and (mode is None or mode == ALLOW_MODE):
                    emit_error(t("server.028", {"p0": repr(raw.get('mode'))}))
                    continue
                if legacy_plan:
                    mode = None   # 基础模式不变（"plan"/"read-only" 只是开计划的旧写法）
                if mode is not None:
                    web_session.permission_mode = mode
                if isinstance(raw_plan, bool):
                    web_session.plan_active = raw_plan
                elif legacy_plan:
                    web_session.plan_active = True
                plan_now = web_session.plan_active
                # 持久化: 重启后该会话保持自己的模式与计划状态, 不回落全局默认
                store.set_permission_mode(
                    web_session.session_id,
                    MODE_TO_NAME[web_session.permission_mode], plan_now)
                if web_session.runtime is not None:
                    if mode is not None:
                        web_session.runtime.set_permission_mode(mode)
                    # set_plan 只在消息真动了计划状态时调（set_permission_mode
                    # 内部已联动 _rebuild_effective_prompt, 无需重复）
                    if isinstance(raw_plan, bool) or legacy_plan:
                        web_session.runtime.set_plan_mode(plan_now)
                web_session.broadcast({
                    "type": "mode_changed",
                    "session_id": web_session.session_id,
                    "permission_mode":
                        MODE_TO_NAME[web_session.permission_mode],
                    "plan_active": plan_now,
                })

            elif msg_type == "set_thinking_level":
                # 会话内下拉框: 只切本会话（全局默认值走 REST /api/settings）。
                # 下一轮迭代立即生效（stream 按轮携带, 与模式升级同步）。
                level = str(raw.get("level") or "").strip().lower()
                if level not in THINKING_LEVELS:
                    emit_error(t("server.029", {"p0": repr(raw.get('level'))}))
                    continue
                web_session.thinking_level = level
                if web_session.runtime is not None:
                    web_session.runtime.set_thinking_level(level)
                web_session.broadcast({
                    "type": "thinking_changed",
                    "session_id": web_session.session_id,
                    "thinking_level": level,
                })

            elif msg_type == "set_model":
                # 会话内下拉框: 只切本会话。同 provider → per-call model 覆盖;
                # 跨 provider → 换绑会话专属 client。运行中下一迭代立即生效。
                provider_id = str(raw.get("provider_id") or "").strip()
                model_id = str(raw.get("model_id") or "").strip()
                if not provider_id or not model_id:
                    emit_error(t("server.030", {"p0": repr(raw.get('provider_id')), "p1": repr(raw.get('model_id'))}))
                    continue
                prov = next((p for p in _provider_cfg.get("providers", [])
                             if p.get("id") == provider_id and p.get("enabled")), None)
                if prov is None or not any(
                        m.get("id") == model_id for m in (prov.get("models") or [])):
                    emit_error(t("server.031", {"p0": provider_id, "p1": model_id}))
                    continue
                web_session.model_provider = provider_id
                web_session.model_id = model_id
                store.set_model(web_session.session_id, provider_id, model_id)
                if web_session.runtime is not None:
                    web_session.runtime.set_api_client(_api_client_for(web_session))
                    web_session.runtime.set_model(model_id)
                web_session.broadcast({
                    "type": "model_changed",
                    "session_id": web_session.session_id,
                    "provider_id": provider_id,
                    "model_id": model_id,
                })

            elif msg_type == "permission_response":
                prompter = web_session.prompter
                if prompter is None:
                    emit_error(t("server.032"))
                else:
                    prompter.resolve(str(raw.get("request_id")), bool(raw.get("approved")))

            elif msg_type == "stop":
                request_stop(web_session)

            else:
                emit_error(t("server.033", {"p0": repr(msg_type)}))

    except WebSocketDisconnect:
        # 断连但一轮对话可能还在跑: 朝安全侧叫停；落盘由工作线程完成
        request_stop(web_session)
    finally:
        web_session.remove_emit(token)   # 本连接注销: 不再接收广播
        sender_task.cancel()
        with suppress(asyncio.CancelledError):
            await sender_task


def _resolve_host(args: list) -> str:
    """监听地址: 缺省 127.0.0.1 不变(本地壳直连)。远程联邦场景由远端
    部署方显式放开(--host 0.0.0.0 或 AULOS_HOST), CLI 优先于环境变量。"""
    if "--host" in args:
        return args[args.index("--host") + 1]
    return os.getenv("AULOS_HOST") or "127.0.0.1"


def main() -> int:
    """启动入口: 参数解析 / 父进程看门狗 / 端口避让 / uvicorn 服务循环。

    只被文件头部的 __main__ 自举跳板调用（`from server import main`）,
    保证运行态永远在模块副本的命名空间里, 与测试/功能域模块看到的
    `import server` 是同一份状态。"""
    import socket
    import uvicorn

    # 命令执行器依赖 Git Bash: 没有就拒绝启动。原因落盘到 ~/.aulos/,
    # 桌面壳只显示通用的"后端未就绪", 具体原因以这里为准
    reason = git_bash_unavailable_reason()
    if reason:
        print(f"✗ {reason}")
        try:
            USER_DIR.mkdir(parents=True, exist_ok=True)
            (USER_DIR / "startup-error.log").write_text(reason, encoding="utf-8")
        except OSError:
            pass
        return 1

    args = sys.argv[1:]
    port = int(args[args.index("--port") + 1]) if "--port" in args \
        else int(os.getenv("AULOS_PORT") or 8000)
    host = _resolve_host(args)
    # 端口文件: 壳由此得知避让后的实际端口。发布壳与开发态各用各的文件
    # （发布壳以 --port/--port-file 显式传入, 两种形态可同时存活互不抢占）
    port_file = USER_DIR / "port"
    if "--port-file" in args:
        port_file = Path(args[args.index("--port-file") + 1])

    # 父进程看门狗: 桌面壳拉起后端时把自己的 PID 传进来。壳无论怎么死
    # （正常退出/崩溃/被任务管理器强杀, RunEvent 清理都来不及跑）, OS 都会
    # 关闭它持有的内核句柄 → WaitForSingleObject 返回 → 后端立刻自杀,
    # 端口随之释放。没有它, 壳被强杀时后端孤儿化, 端口占用一直挂着。
    if "--parent-pid" in args:
        ppid = int(args[args.index("--parent-pid") + 1])

        def _watch_parent(pid: int) -> None:
            if os.name != "nt":
                return                      # 非 Windows 暂无对应实现, 行为同旧版
            import ctypes
            SYNCHRONIZE, INFINITE = 0x00100000, 0xFFFFFFFF
            handle = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE, False, pid)
            if not handle:
                os._exit(0)                 # 父进程已不存在: 拉起即失联, 直接退出
            ctypes.windll.kernel32.WaitForSingleObject(handle, INFINITE)
            os._exit(0)                     # 父进程死亡: 立刻退出, 释放端口

        threading.Thread(target=_watch_parent, args=(ppid,), daemon=True).start()

    def _port_free(p: int) -> bool:
        # 非阻塞 connect + 150ms 封顶探测。阻塞 connect_ex 在部分 Windows
        # 防火墙/杀软环境下对"无人监听的本地端口"要等 2s 才返回（实测
        # 2.04s, 占启动时间一半）。本地监听者一定能在 150ms 内完成握手:
        # 可写即已连接(占用), 超时或立即失败(拒绝/不可达)都视为空闲。
        # 与随后的 uvicorn 绑定之间仍有极小竞态窗口——原实现相同。
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setblocking(False)
            err = s.connect_ex(("127.0.0.1", p))
            if err == 0:
                return False
            if err not in (errno.EWOULDBLOCK, errno.EINPROGRESS,
                           getattr(errno, "WSAEWOULDBLOCK", 10035),
                           getattr(errno, "WSAEINPROGRESS", 10036)):
                return True
            try:
                _, writable, _ = select.select([], [s], [], 0.15)
            except OSError:
                return True
            if not writable:
                return True
            return s.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) != 0

    # 端口被占则向后避让（基准+10 起的 10 个）: 开发态 8000 → 8010–8019
    # （与既有行为一致）, 发布版 18080 → 18090–18099。实际端口写 port 文件,
    # 桌面壳由此得知该访问哪个端口
    candidates = [port] + [q for q in range(port + 10, port + 20) if q != port]
    chosen = next((q for q in candidates if _port_free(q)), None)
    if chosen is None:
        print(f"✗ {port}–{port + 19} 端口全部被占用（如 C-Lodop 打印服务）, 请释放后重试")
        return 1
    USER_DIR.mkdir(parents=True, exist_ok=True)
    port_file.parent.mkdir(parents=True, exist_ok=True)
    port_file.write_text(str(chosen), encoding="utf-8")
    (USER_DIR / "startup-error.log").unlink(missing_ok=True)   # 启动成功: 旧原因作废
    print(f"✓ aulos 服务: http://{host}:{chosen}")
    if host not in ("127.0.0.1", "localhost"):
        print("⚠ 非回环监听: token 门禁是唯一防线, 建议置于反代/TLS 之后,"
              "勿裸暴露公网")
    # MCP 连接与 uvicorn 启动并行: 首屏不再等外部服务器握手。测试/CLI
    # 不经过 main(), _mcp_ready 保持预置就绪。
    if runtime_config.mcp_servers():
        _mcp_ready.clear()
        threading.Thread(target=_warm_mcp_tools, name="aulos-mcp-warm",
                         daemon=True).start()
    uvicorn.run(app, host=host, port=chosen)
    return 0


if __name__ == "__main__":
    sys.exit(main())
