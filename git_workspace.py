"""Create separate Git worktrees and verify merges away from the source checkout."""
import os
import re
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from urllib.parse import quote, urlparse


def git(cwd, *args, check=True):
    process = subprocess.run(["git", "-c", "core.hooksPath=" + os.devnull, "-c", "user.name=Agent Desk",
                              "-c", "user.email=agent-desk@localhost", *args], cwd=cwd,
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                             errors="replace", timeout=80, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if check and process.returncode:
        raise ValueError(process.stdout.strip()[-4500:] or "Git 操作失败。")
    return process


def output(cwd, *args):
    return git(cwd, *args).stdout.strip()


def add(cwd, parent, title):
    root = Path(output(cwd, "rev-parse", "--show-toplevel")).resolve()
    branch = output(root, "symbolic-ref", "--short", "HEAD")
    token = uuid.uuid4().hex[:12]
    feature = f"agentdesk/{token}"
    target = Path(parent).resolve() / f"agentdesk-{token}"
    target.parent.mkdir(parents=True, exist_ok=True)
    git(root, "worktree", "add", "-b", feature, str(target), "HEAD")
    return {"source": str(root), "target": str(target), "branch": feature,
            "base_branch": branch, "name": title}


def snapshot(tree, *, sign=None):
    path = tree["target"]
    if output(path, "symbolic-ref", "--short", "HEAD") != tree["branch"]:
        raise ValueError("当前工作树分支已经切换。")
    if not output(path, "status", "--porcelain", "--untracked-files=normal"):
        return output(path, "rev-parse", "HEAD")
    git(path, "add", "--all")
    options = ("--no-gpg-sign",) if sign is False else ()
    git(path, "commit", *options, "-m", "Agent Desk workspace snapshot")
    return output(path, "rev-parse", "HEAD")


def review(tree):
    target = tree["target"]
    if output(target, "symbolic-ref", "--short", "HEAD") != tree["branch"]:
        raise ValueError("工作树当前分支与记录不符。")
    sections = {
        "status": output(target, "status", "--porcelain", "--untracked-files=all"),
        "committed": output(target, "diff", "--no-ext-diff", "--no-color", tree["base_branch"] + "...HEAD", "--"),
        "uncommitted": output(target, "diff", "--no-ext-diff", "--no-color", "HEAD", "--"),
    }
    return {key: value if len(value) <= 50000 else value[:50000] + "\n[已截断]"
            for key, value in sections.items()}


def checked_merge(tree, rules, control):
    import verify_plan

    def checks(path):
        events = []
        try:
            if rules:
                verify_plan.run({"cwd": str(path), "checks": rules}, lambda key, data: events.append((key, data)), control)
        except RuntimeError as exc:
            output = "\n".join(str(data.get("output", "")) for key, data in events if key == "command")
            raise ValueError(f"{exc}\n{output[-2200:]}") from exc

    return verified_merge(tree, checks, cancelled=control.cancel.is_set)


def verified_merge(tree, run_checks, *, cancelled=lambda: False):
    """Run merge and checks in an isolated checkout. The source receives a fast-forward."""
    source, leaf = Path(tree["source"]), Path(tree["target"])
    if output(leaf, "status", "--porcelain", "--untracked-files=normal"):
        raise ValueError("请先提交工作树内的更改。")
    if output(source, "status", "--porcelain", "--untracked-files=normal"):
        raise ValueError("目标工作区有未提交的更改。")
    base_branch = output(source, "symbolic-ref", "--short", "HEAD")
    if base_branch != tree["base_branch"]:
        raise ValueError("目标工作区当前分支与创建工作树时的分支不同。")
    base = output(source, "rev-parse", "HEAD")
    revision = output(leaf, "rev-parse", "HEAD")
    if output(leaf, "symbolic-ref", "--short", "HEAD") != tree["branch"]:
        raise ValueError("工作树当前分支与记录不符。")
    with tempfile.TemporaryDirectory(prefix="agentdesk-merge-", dir=leaf.parent) as temporary:
        candidate = Path(temporary) / "candidate"
        git(source, "worktree", "add", "--detach", str(candidate), base)
        try:
            merge = git(candidate, "merge", "--no-edit", "--no-ff", revision, check=False)
            if merge.returncode:
                conflicts = output(candidate, "diff", "--name-only", "--diff-filter=U")
                raise ValueError("合并冲突\n" + (conflicts or merge.stdout[-2200:]))
            git(candidate, "diff", "--check", base, "HEAD")
            final = output(candidate, "rev-parse", "HEAD")
            run_checks(candidate)
            if (output(candidate, "rev-parse", "HEAD") != final
                    or output(candidate, "status", "--porcelain", "--untracked-files=no")):
                raise ValueError("验证命令修改了候选提交或已跟踪文件。")
            if (output(source, "rev-parse", "HEAD") != base
                    or output(source, "symbolic-ref", "--short", "HEAD") != base_branch
                    or output(source, "status", "--porcelain", "--untracked-files=normal")):
                raise ValueError("验证期间目标分支发生变化，请重新合并。")
            if cancelled():
                raise ValueError("合并操作已取消。")
            git(source, "merge", "--ff-only", final)
            return final
        finally:
            git(source, "worktree", "remove", "--force", str(candidate))


def _run_shell(cwd, command, timeout):
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(
        command, shell=True, cwd=str(cwd), stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        encoding="utf-8", errors="replace", creationflags=flags,
    )
    try:
        out, _ = proc.communicate(timeout=timeout)
        return proc.returncode, out or "", False
    except subprocess.TimeoutExpired:
        if sys.platform == "win32":
            try:
                subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], timeout=5,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
            except (OSError, subprocess.TimeoutExpired):
                pass
        if proc.poll() is None:
            proc.kill()
        try:
            out, _ = proc.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            out = ""
        return 124, out or "", True


def run_setup(cwd, command, timeout=180):
    if not isinstance(command, str) or not command.strip():
        return ""
    code, out, timed_out = _run_shell(cwd, command.strip(), timeout)
    tail = out.strip()[-3000:]
    if timed_out:
        raise ValueError(f"工作树初始化命令超时（{timeout}s）。" + (f"\n{tail}" if tail else ""))
    if code:
        raise ValueError(f"工作树初始化命令失败（退出码 {code}）。" + (f"\n{tail}" if tail else ""))
    return out


def _build_pr_url(remote_url, branch):
    if not remote_url or not branch:
        return ""
    url = remote_url.strip()
    host = path = ""
    if "://" in url:
        parsed = urlparse(url)
        if parsed.scheme in ("http", "https", "ssh"):
            host = (parsed.hostname or "").lower()
            path = parsed.path
    else:
        match = re.match(r"^[^@\s/:]+@([^:\s/]+):(.+)$", url)
        if match:
            host = match.group(1).lower()
            path = match.group(2)
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    if not host or not path:
        return ""
    encoded = quote(branch, safe="/")
    if host == "github.com":
        return f"https://github.com/{path}/compare/{encoded}?expand=1"
    if host == "gitlab.com":
        return f"https://gitlab.com/{path}/-/merge_requests/new?merge_request[source_branch]={encoded}"
    return ""


def remote_info(cwd):
    empty = {"is_git": False, "branch": "", "remote_url": "", "pr_url": "", "dirty": False, "ahead": 0, "behind": 0}
    try:
        top = git(cwd, "rev-parse", "--show-toplevel", check=False)
    except (OSError, subprocess.TimeoutExpired):
        return empty
    if top.returncode != 0:
        return empty
    root = top.stdout.strip()
    branch_proc = git(root, "symbolic-ref", "--short", "HEAD", check=False)
    branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else ""
    remote_proc = git(root, "remote", "get-url", "origin", check=False)
    remote_url = remote_proc.stdout.strip() if remote_proc.returncode == 0 else ""
    status_proc = git(root, "status", "--porcelain", "--untracked-files=normal", check=False)
    dirty = bool(status_proc.stdout.strip()) if status_proc.returncode == 0 else False
    ahead = behind = 0
    upstream = git(root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}", check=False)
    if upstream.returncode == 0:
        counts = git(root, "rev-list", "--left-right", "--count", "HEAD...@{u}", check=False)
        if counts.returncode == 0:
            parts = counts.stdout.strip().split()
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                ahead, behind = int(parts[0]), int(parts[1])
    return {
        "is_git": True,
        "branch": branch,
        "remote_url": remote_url,
        "pr_url": _build_pr_url(remote_url, branch),
        "dirty": dirty,
        "ahead": ahead,
        "behind": behind,
    }


def push_branch(cwd, branch=None, remote="origin"):
    root = Path(output(cwd, "rev-parse", "--show-toplevel")).resolve()
    target_branch = branch.strip() if isinstance(branch, str) and branch.strip() else output(root, "symbolic-ref", "--short", "HEAD")
    remote_name = remote.strip() if isinstance(remote, str) and remote.strip() else "origin"
    proc = git(root, "push", "-u", remote_name, target_branch)
    remote_proc = git(root, "remote", "get-url", remote_name, check=False)
    remote_url = remote_proc.stdout.strip() if remote_proc.returncode == 0 else ""
    return {
        "branch": target_branch,
        "output": proc.stdout.strip()[-4500:],
        "pr_url": _build_pr_url(remote_url, target_branch),
    }


def run_terminal_command(cwd, command, timeout=60):
    if not isinstance(command, str) or not command.strip() or len(command.strip()) > 1000:
        raise ValueError("请输入有效的命令（1–1000 字符）。")
    folder = Path(cwd)
    if not folder.is_dir():
        raise ValueError("工作目录不存在。")
    cmd = command.strip()
    code, out, timed_out = _run_shell(folder, cmd, timeout)
    if timed_out:
        out = (out.rstrip() + f"\n[命令执行超时（{timeout}s）]").lstrip()
    return {"command": cmd, "cwd": str(folder), "exit": code, "output": out[-16000:]}
