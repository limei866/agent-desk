# @local/agent-desk-bridge

Agent Desk 与正在运行的 DeepSeek Harness 桌面端之间的本机桥接。

- 安装：DSH 插件管理 → 添加本地目录，或 `plugin_manager install_bundle` 指向本目录
- 连接信息写入 `%LOCALAPPDATA%\AgentDesk\bridge.json`
- 接口、审批语义与限制：见 `docs/DETAIL.md`
- 只在回环地址提供 `/agent-desk/*`，所有请求需要发现文件里的 Bearer 令牌
