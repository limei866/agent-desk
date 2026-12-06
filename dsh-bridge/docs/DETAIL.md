# Agent Desk 桥接

把**正在运行**的 DeepSeek Harness 桌面端接到独立的 Agent Desk 应用。桥接是 Host 插件，跑在 DSH 主进程里，和桌面界面共用同一批原生会话、同一套工具、权限和审批。

## 为什么不是另一个 headless 进程

headless / SDK / ACP 都是从零启动一个运行时，再按 session id 恢复历史；正在桌面里打开的会话会被占用，无法共享上下文和实时状态。这个桥接直接调用桌面端自己的 Host 服务：

| 能力 | 使用的 DSH 服务 |
|---|---|
| 列出 / 新建 / 恢复会话 | `ctx.sessionController.list / create / resolveAgent` |
| 发送消息 | `ctx.sessionController.prompt`（带 requestId，幂等） |
| 实时回复与工具事件 | `session/event` + `agent/assistant-stream` |
| 取消回合 | `ctx.sessionController.cancel` |
| 权限预设 | `ctx.permissionPresets.catalog / current / set` |
| 审批 | `approval/request` waterfall 与 `approval/asked / decided` 日志事件 |
| 模型 | `ctx.sessionController.modelCatalog / selectModel` |

因此桌面端看到的会话、Agent Desk 看到的会话是**同一个会话**；在任一端继续对话，历史都连续。

## 连接方式

插件只在本机回环地址上注册 `/agent-desk/*` 路由，沿用 DSH 自带的 Web 服务器端口（不固定端口）。

激活时写入发现文件：

```text
%LOCALAPPDATA%\AgentDesk\bridge.json
```

```json
{
  "protocol": 1,
  "plugin": "agent-desk-bridge",
  "version": "0.1.0",
  "pid": 12345,
  "startedAt": "2026-12-04T07:00:00.000Z",
  "url": "http://127.0.0.1:59826",
  "token": "<随机 48 位十六进制>"
}
```

Agent Desk 读取该文件得到地址和令牌；DSH 重启后文件被新进程覆盖，Agent Desk 自动重连。所有请求必须带 `Authorization: Bearer <token>` 或 `X-Agent-Desk-Token`。令牌只写在本机用户目录，路由不做浏览器 CORS 放行。

## 路由

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/agent-desk/health` | 协议版本、DSH 版本、能力、待审批数 |
| GET | `/agent-desk/sessions` | 可绑定的原生会话（排除 subagent），含标题、目录、运行状态、权限预设 |
| POST | `/agent-desk/sessions` | `{cwd, agentPreset?}` 新建原生会话 |
| POST | `/agent-desk/prompt` | `{sessionId, text, requestId?, mode?}` 投递消息，返回 durable 入队回执 |
| GET | `/agent-desk/events?sessionId=&since=` | SSE：快照/增量、文本 delta、工具、审批、回合结束 |
| GET | `/agent-desk/history?sessionId=&afterSeq=` | 断线补课 |
| POST | `/agent-desk/cancel` | 取消当前回合（保留排队） |
| GET | `/agent-desk/permissions?sessionId=` | 预设目录 + 当前预设/沙箱/审批策略 |
| POST | `/agent-desk/permissions` | `{sessionId, preset}` 切换原生权限预设并回读确认 |
| GET | `/agent-desk/models` | 原生模型目录 |
| POST | `/agent-desk/model` | `{sessionId, provider, model, reasoningEffort?}` 切换会话模型 |
| GET | `/agent-desk/approvals` | 当前待审批 |
| POST | `/agent-desk/approval` | `{approvalId, decision}`，`allow_once` / `reject` / `cancel` |
| POST | `/agent-desk/watch` | 绑定/解绑需要同步的会话（审批只在 watch 的会话上接管） |
| POST | `/agent-desk/reload` | 重新加载 `bridge.js`（开发用，可用配置禁用） |

## 审批怎么工作

DSH 的审批是 Host 内部的 waterfall：桌面 UI 通过转发的 `approval/request` 回答，没有回答者时 fail-closed。

桥接注册一个回答者，并且：

1. 只在 Agent Desk 明确 watch 的会话上介入；
2. 仍然调用 `next()`，所以桌面端的审批卡片照常出现；
3. 桌面端先答（`allowed-once` / `rejected` / `cancelled`）就采用桌面端结果；
4. 桌面端返回 `unavailable`（没有打开的客户端能回答）时，等待 Agent Desk 的答复；
5. 任一端先答，另一端收到 `approval_resolved` 并清除待办；
6. 10 分钟无人答复或回合被取消，按 `cancelled` 收尾。

## 已知限制

- 桥接路由是回环 + 令牌，不是 DSH 的浏览器登录体系；能读该令牌的本机进程可以调用。仅在本机使用。
- 桌面端和 Agent Desk 同时回答同一条审批时，先到者生效，另一端可能短暂显示已失效的卡片。
- 会话列表来自 DSH 的列表快照；没有标题的会话显示 id 短码。
- 插件不代替桌面端做决策：权限提升仍由用户在 Agent Desk 或 DSH 里显式操作。
- 重新安装/替换插件包仍需要重启 DSH；日常修改 `bridge.js` 可走 `/agent-desk/reload`。
