"""浏览器工具运行时 REST: 设置页「行为」分区的状态查询与一键安装。

GET  /api/browser/status            可用性 + 安装进度（前端轮询）
POST /api/browser/install           从 PyPI 安装 playwright 运行时
POST /api/browser/install-chromium  下载 playwright 自带 Chromium 内核
POST /api/browser/uninstall         删除用户级运行时（浏览器工具恢复为不可用）

安装本身在 browser_setup 的后台线程里跑，端点只启动任务/返回状态，
不阻塞事件循环。同一时刻只允许一个任务（409）。
"""
from fastapi import HTTPException

from aulos import browser_setup
from aulos.i18n import t
from aulos.web.server_common import app


@app.get("/api/browser/status")
async def api_browser_status():
    return browser_setup.status()


@app.post("/api/browser/install")
async def api_browser_install():
    if not browser_setup.start_install("playwright"):
        raise HTTPException(status_code=409, detail=t("browser.006"))
    return {"ok": True, "status": browser_setup.status()}


@app.post("/api/browser/install-chromium")
async def api_browser_install_chromium():
    if not browser_setup.start_install("chromium"):
        raise HTTPException(status_code=409, detail=t("browser.006"))
    return {"ok": True, "status": browser_setup.status()}

@app.post("/api/browser/uninstall")
async def api_browser_uninstall():
    if not browser_setup.start_uninstall():
        raise HTTPException(status_code=409, detail=t("browser.006"))
    return {"ok": True, "status": browser_setup.status()}
