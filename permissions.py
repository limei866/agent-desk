"""Member-level settings persisted separately from provider login and global defaults."""

MODES = {"只读": "read-only", "工作区可写": "workspace-write", "完全访问": "danger-full-access"}
APPROVALS = {"按需询问": "on-request", "非信任命令先询问": "untrusted", "不请求额外授权": "never"}
CONNECTIONS = {"DSH Desktop": "desktop", "DSH Headless": "headless"}


def default_approval(provider, mode):
    if provider in ("deepseek", "workbuddy", "antigravity", "claude", "acp") or mode == "danger-full-access":
        return "never"
    return "on-request"


def validate(provider, mode, approval, connection="headless"):
    if provider not in ("codex", "claude", "deepseek", "workbuddy", "trae", "antigravity", "acp") or mode not in MODES.values():
        raise ValueError("无法识别该成员的原生权限档位。")
    if provider == "workbuddy" and (mode == "danger-full-access" or approval != "never" or connection != "headless"):
        raise ValueError("WorkBuddy Code 支持只读或文件编辑，无交互审批。")
    if provider == "antigravity" and (mode == "danger-full-access" or approval != "never" or connection != "headless"):
        raise ValueError("Antigravity CLI 支持规划或工作区编辑，额外授权由原生 CLI 策略处理。")
    if provider == "claude" and (approval != "never" or connection != "headless"):
        raise ValueError("Claude Code 通过原生权限模式控制读写，仅支持独立 CLI 会话且不请求额外授权。")
    if provider == "acp" and (approval != "never" or connection != "headless"):
        raise ValueError("ACP Agent 通过原生运行时处理权限，仅支持独立 CLI 会话且不请求额外授权。")
    if provider == "trae" and connection != "headless":
        raise ValueError("Trae 当前使用独立 CLI 会话。")
    if connection not in CONNECTIONS.values():
        raise ValueError("无法识别该成员的运行方式。")
    if approval not in APPROVALS.values():
        raise ValueError("当前运行时不支持此审批策略。")
    if provider == "deepseek" and connection == "headless" and approval != "never":
        raise ValueError("DeepSeek 无界面运行时不支持交互式审批，只接受“不请求额外授权”。")


def describe(mode, approval):
    level = next((label for label, code in MODES.items() if code == mode), mode)
    policy = next((label for label, code in APPROVALS.items() if code == approval), approval)
    return f"{level} · {policy}"
