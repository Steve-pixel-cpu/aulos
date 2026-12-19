"""全文检索运维 REST: 索引状态 / 手动重建 / 中文分词（jieba）懒安装。

GET  /api/search/status               索引规模 + 分词器种类 + 后台构建进度
POST /api/search/reindex              踢一轮后台增量构建（幂等, 构建中直接返回状态）
POST /api/search/tokenizer/install    从 PyPI 安装 jieba（409 若任务中）
POST /api/search/tokenizer/uninstall  删除 jieba 运行时（索引自动降级 bigram 重建）

会话搜索本体在 server.py 的 /api/sessions/search（前端既有轮询契约不动）,
这里只管索引运维。安装/构建都在后台线程, 端点不阻塞事件循环。
"""
from fastapi import HTTPException

from aulos import search_index, search_runtime
from aulos.i18n import t
from aulos.web.server_common import app


def _store():
    """会话库: 沿用 server.store（测试 conftest 隔离即自动生效）。"""
    try:
        from aulos import server as srv
        store = getattr(srv, "store", None)
        if store is not None:
            return store
    except Exception:
        pass
    return search_index.get_store()


@app.get("/api/search/status")
async def api_search_status():
    st = search_index.index_status(_store())
    st["install_job"] = {k: v for k, v in search_runtime.status().items()
                         if k != "tokenizer"}
    return st


@app.post("/api/search/reindex")
async def api_search_reindex():
    search_index.ensure_background_build(_store())
    return {"ok": True, "status": search_index.index_status(_store())}


@app.post("/api/search/tokenizer/install")
async def api_search_tokenizer_install():
    if not search_runtime.start_install():
        raise HTTPException(status_code=409, detail=t("search.001"))
    return {"ok": True, "status": search_runtime.status()}


@app.post("/api/search/tokenizer/uninstall")
async def api_search_tokenizer_uninstall():
    if not search_runtime.start_uninstall():
        raise HTTPException(status_code=409, detail=t("search.001"))
    return {"ok": True, "status": search_runtime.status()}