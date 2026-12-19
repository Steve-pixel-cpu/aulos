# 远程实例联邦（多实例会话列表同步）

把其他机器上运行的 aulos 实例的会话列表合并到本地侧栏，并在本地侧栏透明
操作远端会话：列表合并、历史透传、实时对话 WS 中继全部交由远端实例执行。
**前端无需感知**：侧栏里远端会话与本地会话同样展示，但可同时接入多个远端
实例（多实例注册表 + 每实例健康状态点 + 独立分组折叠）。

```
浏览器/桌面壳 ──► 本地 aulos 实例 (server.py)
                    ├── 本地会话: 本地 runtime 执行
                    └── 远端会话: REST 透传 + WS 双向中继 ──► 远端 aulos 实例
```

## 部署

**远端机器**：照常启动会话服务，监听局域网地址：

```bash
python server.py --host 0.0.0.0 --port 8000    # 或环境变量 AULOS_HOST=0.0.0.0
```

端口被占用、`port` 文件归属等行为不变；`--parent-pid` 等进程托管参数
保持不变。远端 `~/.aulos/token` 是访问凭据（`API_TOKEN` 非空时强制校验）。

**本地机器**：在设置页「远程实例」卡片中图形化管理（推荐），或编辑
`~/.aulos/settings.json`：

```json
{
  "remote_instances": [
    {
      "id": "legacy",
      "name": "家里主机",
      "url": "http://192.168.1.9:8000",
      "token": "<远端机器 ~/.aulos/token 的内容>"
    }
  ]
}
```

- 支持任意多个实例；每个实例有 `id`、`name`、`url`、`token`。
  `id` 由服务端生成（8 位 hex，旧配置迁移时为 `legacy`）。
- URL 规范化：缺 scheme 自动补 `http://`；仅允许 http/https；拒绝内嵌
  凭据/空白/控制字符；host 小写、去默认端口（80/443）、去 query/fragment
  与尾斜杠；保留反向代理子路径（如 `https://host/aulos`）。规范化后重复
  的地址会被拒绝。
- token 只保存在本地 `settings.json`，列表/详情 API 只返回 `has_token`，
  绝不回传页面。编辑时令牌留空仅当**地址未变**才沿用旧 token；地址变更
  必须重新填写 token（防止旧凭据发给新主机）。
- 兼容旧单实例配置：`{"remote": {"url": "...", "token": "..."}}` 只读
  映射为 `id="legacy"`；首次通过设置页/API 保存时迁移到新键
  `remote_instances` 并移除旧 `remote` 键。若 `remote_instances` 键存在
  （即使是空数组），以新键为准。
- 旧单实例 REST 端点 `/api/remote-instance`、`/api/remote-instance/test`
  保留为兼容薄壳，映射到首个实例；新 UI 全部使用 `/api/remote-instances`。

## 健康状态模型

每个实例维护 `unknown / healthy / unauthorized / unreachable` 状态：

- 探测 `GET {base}/api/ping`，携带 `x-aulos-token`；只有 HTTP 200 且 JSON
  中 `app == "aulos"` 才算 healthy；401/403 判定为 unauthorized；超时、
  非 200、非 aulos 等判定为 unreachable。
- 服务端启动后每 ~10 秒周期探测；设置页打开时也会按需探测并轮询刷新；
  并发探测按实例单飞并做短窗口（0.75s）去重。设置页「测试连接」还会
  额外拉取远端会话数。
- 侧栏远端分组头显示对应健康状态点；设置页列表显示状态文本与重试/编辑/
  移除操作。移除实例需二次确认，并立即重置其列表缓存与健康报告。

## 行为细节

| 场景 | 行为 |
|---|---|
| 会话列表 | 本地 + 所有远端实例合并，按 mtime 统一排序；远端条目带 `remote: true`、`instance_id`、`instance_name`、`remote_id`，且 `id` 为命名空间格式 `remote:<instance_id>:<raw_sid>`；响应附带 `remote_instances` 元数据（id/name/url/health）供侧栏分组 |
| 项目分组 | 本地/远端严格分开成组：本地组 key=workdir，远端组 key=`remote:<instance_id>:<workdir>`，同路径也分成两个独立项目组、折叠/展开/排序互不影响；远端组头显示远程实例徽标（图标 + 实例名），组内条目不重复挂图标/实例名，本地组不显示远程标识；未选目录的远端任务归入底部远程实例分组（组头已标明实例，条目不再重复图标；分组头"+"可新建任务）。远端项目组"+"直接进入带目标实例与 workdir 的远端草稿、本地项目组"+"走本地；远端组不提供移除项目按钮；顶栏当前远端会话仍挂实例标签 |
| 路由 | 命名空间 id 确定性解析出实例与 raw sid（不依赖列表缓存命中），多实例同 raw id 不冲突；构建远端 URL 时 raw sid 做 URL 编码 |
| 看远端会话 | 历史 GET 透传远端；实时对话 WS 中继（busy/权限/模型切换全兼容）；WS 帧中的 `session_id`（含嵌套字段）在命名空间与 raw 之间双向改写 |
| 模型下拉 | 本地会话使用本地 `/api/providers`；选中远端会话时前端拉取 `GET /api/remote-instances/{id}/providers`（后端代理远端 `/api/providers`，仅保留 id/name/enabled/models 与 active，**剥离 api_key/base_url**），按远端清单渲染并保留当前值，按实例缓存 30s；切换模型仍通过 WS `set_model` 发远端，由远端校验 |
| 改标题/置顶/删除/改项目目录 | 透传到对应远端实例，由远端处理 |
| 归档 | 远程会话不支持归档：前端隐藏归档入口（行内按钮 + 顶栏菜单项），后端 `POST /api/sessions/{id}/archive` 对远端会话 `archived=true` 返回 400；仅保留 `archived=false` 恢复透传，兼容此前已归档的远端会话 |
| 权限批复 / 会话白名单 | WS 或 REST `/api/permissions/respond`（session_id 还原为 raw）与 `/api/sessions/{id}/allow-rules` 透传远端 |
| 会话搜索 | 本地 FTS + 所有远端实例搜索透传；远端命中 key 加命名空间前缀后合并 |
| 列表缓存 | 每实例独立缓存：TTL 15s、stale 最长 60s、失败指数退避 4–120s；内容未变时保持列表引用稳定；配置变化（地址/token/名称）或删除实例立即重置缓存 |
| 渐进式首屏 | `GET /api/sessions?partial=1` 返回已就绪子集并带 `sessions_loading`（本地元数据后台扫描中）与 `remote_loading`（远端首次拉取在途）；前端约 700ms 轮询补齐、页面隐藏时暂停、补齐后停止，加载行占位不闪空态。默认（不带 partial）仍返回完整列表且两个标记恒为 `false`，旧客户端不受影响 |
| 列表非阻塞 | 列表接口不再同步等待远端首次拉取（`remote_sessions(wait_first=False)`）：远端未命中时先回本地首屏，由 `remote_loading` 通知前端轮询补齐。实例增改与健康周期探测会预热各实例列表缓存（`prewarm_remote_lists`），首个列表请求时远端数据通常已在缓存 |
| 新建会话 | 远程实例分组头"+"→ 带目标实例的草稿：发送首条消息时 `POST /api/sessions {instance_id}` 透传远端建会话并回命名空间 id（远端建好后即注入本地列表缓存，侧栏立即可见）；草稿预选的权限/模型在 WS 首条消息前下发到远端。远端草稿的工作目录在远端机器上：目录 chip 只读展示（来自远端项目组"+"），无目录时隐藏，不提供选择/清除本机目录的入口（`openWsPop` 在远端草稿下直接拒绝，`/api/browse` 选中本机目录也不会写入草稿）。其余写操作（改标题/置顶/删除）照旧透传；归档不支持远端会话 |
| 远端失联 | 列表保留旧数据至 stale 上限后剔除，不报错；远端会话操作返回 502/504；健康状态显示 unreachable |
| 统计页/plans/其他 | 仍只覆盖本地会话（V1 边界） |

## 安全

- **remote token 只存在于服务端出站请求**（`x-aulos-token` 头 / WS 的
  `Cookie: aulos_token=...`），不进入前端页面、不进入 URL query（避免
  访问日志泄漏）。
- 所有联邦 HTTP/WS 共用一个 aiohttp 连接池（`DummyCookieJar`，不回写
  远端 cookie），且**禁止跟随重定向**，避免凭据被 302 引到其他主机。
- 本地实例自身的 `API_TOKEN` 门禁独立生效；远端 token 与本地 token 可
  分别配置。
- 远端务必监听 `0.0.0.0` 时确认 token 门禁开启，并建议部署在可信内网
  或反向代理 + TLS 之后，不要直接暴露公网。
- 多实例下每个实例的 `token` 只在对应请求使用，不共享给其他地址；地址
  变更要求重新填写 token。
