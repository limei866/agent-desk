"""Create separate Git worktrees and verify merges away from the source checkout."""
import os
import subprocess
import tempfile
import uuid
from pathlib import Path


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
