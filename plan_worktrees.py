"""Isolated checkouts for a leader plan and its verified integration commit."""
import json
import subprocess
import threading
import uuid
from pathlib import Path

import git_workspace

_git_changes = threading.Lock()


def configure(cwd):
    try:
        source = Path(git_workspace.output(cwd, "rev-parse", "--show-toplevel")).resolve()
        branch = git_workspace.output(source, "symbolic-ref", "--short", "HEAD")
        base = git_workspace.output(source, "rev-parse", "HEAD")
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("独立工作树需要有当前分支和提交的 Git 仓库。") from exc
    if git_workspace.output(source, "status", "--porcelain", "--untracked-files=normal"):
        raise ValueError("请先处理主工作区的未提交改动，再从已提交版本开启独立工作树计划。")
    return {"source": str(source), "base_branch": branch, "base": base,
            "relative": str(Path(cwd).resolve().relative_to(source)), "key": uuid.uuid4().hex[:14]}


def layout(config, slot):
    source = Path(config["source"])
    target = source.parent / "Agent Desk Worktrees" / ("plan-" + config["key"]) / slot
    return {**config, "branch": f"agentdesk/plan-{config['key']}/{slot}", "target": str(target),
            "cwd": str(target / config["relative"])}


def commit_of(store, item):
    run = store.run(item["run"]) if item.get("run") else None
    tree = (run or {}).get("detail", {}).get("plan_tree")
    if not tree or not tree.get("head"):
        raise ValueError(f"第 {item['no']} 项缺少工作树提交，请核对任务执行记录。")
    return tree["head"]


def context(store, run, task):
    stage = task["kind"]
    if stage not in ("assignment", "continuation", "task_verify", "consultation", "verify", "acceptance"):
        return None
    meta = json.loads(task["meta"])
    root = store.message(meta.get("root"))
    if not root:
        return None
    data = json.loads(root["meta"])
    config = data.get("isolation")
    if not config:
        return None
    batch = data["batch"]
    items = {item["no"]: item for item in batch["tasks"]}
    if stage == "acceptance":
        verified = store.run(batch["verifier_run"])
        candidate = verified["detail"]["plan_tree"]
        return {"tree": candidate, "ref": candidate["head"], "inputs": [], "prepare": False}
    if stage == "verify":
        inputs = [commit_of(store, item) for item in items.values()]
        tree = layout(config, "verify-" + run["id"])
    else:
        item = items[meta["task_no"]]
        inputs = [commit_of(store, items[number]) for number in item["depends_on"]]
        tree = layout(config, "task-" + str(item["no"]))
    return {"tree": tree, "inputs": inputs, "prepare": True}


def previous_session(store, run, context):
    workspace = context["tree"]["cwd"]
    row = store.one("""SELECT json_extract(detail, '$.isolated_session') AS session FROM runs
        WHERE member=? AND id<>? AND json_extract(detail, '$.workspace')=?
          AND json_extract(detail, '$.isolated_session') IS NOT NULL ORDER BY rowid DESC LIMIT 1""",
                    run["member"], run["id"], workspace)
    return row["session"] if row else None


def expected_checkout(tree):
    target, source = Path(tree["target"]), Path(tree["source"])
    actual = git_workspace.output(target, "symbolic-ref", "--short", "HEAD")
    common = git_workspace.output(target, "rev-parse", "--path-format=absolute", "--git-common-dir")
    source_common = git_workspace.output(source, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if actual != tree["branch"] or Path(common).resolve() != Path(source_common).resolve():
        raise ValueError(f"工作树目录或分支已变更。请检查 {target}。")
    return target


def prepare(tree, inputs, cancelled):
    source, target = Path(tree["source"]), Path(tree["target"])
    created = False
    with _git_changes:
        if cancelled():
            raise ValueError("工作树准备已取消。")
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            # The deterministic branch and directory let an interrupted task reuse its checkout.
            ref = "refs/heads/" + tree["branch"]
            present = git_workspace.git(source, "show-ref", "--verify", "--quiet", ref, check=False).returncode == 0
            if present:
                git_workspace.git(source, "worktree", "add", str(target), tree["branch"])
            else:
                git_workspace.git(source, "worktree", "add", "-b", tree["branch"], str(target), tree["base"])
            created = True
        expected_checkout(tree)
        for revision in dict.fromkeys(inputs):
            if cancelled():
                raise ValueError("工作树准备已取消。")
            if git_workspace.git(target, "merge-base", "--is-ancestor", revision, "HEAD", check=False).returncode == 0:
                continue
            if git_workspace.output(target, "status", "--porcelain", "--untracked-files=normal"):
                raise ValueError(f"工作树有未提交改动，无法合并前置成果。请检查 {target}。")
            merge = git_workspace.git(target, "-c", "commit.gpgsign=false", "merge", "--no-edit", "--no-ff", revision, check=False)
            if merge.returncode:
                files = git_workspace.output(target, "diff", "--name-only", "--diff-filter=U")
                if git_workspace.git(target, "rev-parse", "--verify", "--quiet", "MERGE_HEAD", check=False).returncode == 0:
                    git_workspace.git(target, "merge", "--abort")
                raise ValueError(f"收拢工作树时发生冲突。请检查 {target}。\n{files or merge.stdout[-2000:]}")
    if created and tree.get("setup_command"):
        if cancelled():
            raise ValueError("工作树准备已取消。")
        git_workspace.run_setup(tree["cwd"], tree["setup_command"])


def capture(tree, writable):
    with _git_changes:
        target = expected_checkout(tree)
        if not writable and git_workspace.output(target, "status", "--porcelain", "--untracked-files=no"):
            raise ValueError(f"只读任务的工作树有未提交改动。请检查 {target}。")
        head = git_workspace.snapshot(tree, sign=False) if writable else git_workspace.output(target, "rev-parse", "HEAD")
    return {**tree, "head": head}


def ensure_verified(tree, head):
    target = expected_checkout(tree)
    if (git_workspace.output(target, "rev-parse", "HEAD") != head
            or git_workspace.output(target, "status", "--porcelain", "--untracked-files=no")):
        raise ValueError("已验证工作树内容发生变化，请重新验证。")


def diff(tree):
    return git_workspace.output(tree["target"], "diff", "--no-ext-diff", "--no-color", tree["base"], tree["head"], "--")


def verify_candidate(tree, run_checks, on_diff=None):
    target = expected_checkout(tree)
    head = git_workspace.output(target, "rev-parse", "HEAD")
    if on_diff is not None:
        on_diff(diff({**tree, "head": head}))
    git_workspace.git(target, "diff", "--check", tree["base"], head)
    run_checks()
    if (git_workspace.output(target, "rev-parse", "HEAD") != head
            or git_workspace.output(target, "status", "--porcelain", "--untracked-files=no")):
        raise ValueError("验收规则修改了候选提交或已跟踪文件。")
    return {**tree, "head": head}


def target_status(config, applied_commit=None):
    if applied_commit:
        return {"state": "applied", "head": applied_commit, "message": ""}
    source = Path(config["source"])
    try:
        branch = git_workspace.output(source, "symbolic-ref", "--short", "HEAD")
        current = git_workspace.output(source, "rev-parse", "HEAD")
        dirty = bool(git_workspace.output(source, "status", "--porcelain", "--untracked-files=normal"))
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        return {"state": "error", "message": f"无法读取目标仓库状态：{exc}"}
    if branch != config["base_branch"]:
        return {"state": "branch_changed", "current_branch": branch, "base_branch": config["base_branch"],
                "message": f"目标仓库当前位于分支 {branch}，请切回 {config['base_branch']} 后再合并。"}
    if current != config["base"]:
        return {"state": "branch_updated", "current_head": current, "base": config["base"],
                "message": f"目标分支 {branch} 自计划启动后已有新提交（当前 {current[:8]}，计划基线 {config['base'][:8]}）。请基于最新分支重新验证后再合并。"}
    if dirty:
        return {"state": "dirty", "current_head": current,
                "message": "目标工作区有未提交改动，请先提交或清理后再合并。"}
    return {"state": "ready", "current_branch": branch, "current_head": current, "message": ""}


def rebase_base(config):
    source = Path(config["source"])
    with _git_changes:
        branch = git_workspace.output(source, "symbolic-ref", "--short", "HEAD")
        if branch != config["base_branch"]:
            raise ValueError(f"请先切回计划目标分支 {config['base_branch']}。")
        if git_workspace.output(source, "status", "--porcelain", "--untracked-files=normal"):
            raise ValueError("目标工作区有未提交改动，请先清理后再重新验证。")
        current = git_workspace.output(source, "rev-parse", "HEAD")
    return {**config, "base": current}


def apply(candidate, cancelled):
    source = Path(candidate["source"])
    with _git_changes:
        current = git_workspace.output(source, "rev-parse", "HEAD")
        branch = git_workspace.output(source, "symbolic-ref", "--short", "HEAD")
        if branch != candidate["base_branch"]:
            raise ValueError("请切回计划开始时的目标分支。")
        if current == candidate["head"]:
            return current
        if current != candidate["base"]:
            raise ValueError("目标分支自计划启动后已有新提交。请在最新基线上重新验证。")
        if git_workspace.output(source, "status", "--porcelain", "--untracked-files=normal"):
            raise ValueError("目标工作区有未提交改动。")
        if cancelled():
            raise ValueError("合并已取消。")
        git_workspace.git(source, "merge", "--ff-only", candidate["head"])
        return candidate["head"]


def _inspect_plan_worktrees(config):
    source = Path(config["source"]).resolve()
    plan_dir = (source.parent / "Agent Desk Worktrees" / ("plan-" + config["key"])).resolve()
    branch_prefix = f"agentdesk/plan-{config['key']}/"
    worktrees = []
    proc = git_workspace.git(source, "worktree", "list", "--porcelain", check=False)
    if proc.returncode == 0:
        blocks, current = [], {}
        for raw in proc.stdout.splitlines():
            line = raw.strip()
            if not line:
                if current:
                    blocks.append(current)
                    current = {}
                continue
            key, _, val = line.partition(" ")
            current[key] = val
        if current:
            blocks.append(current)
        for item in blocks:
            wt = item.get("worktree")
            if not wt:
                continue
            wt_path = Path(wt).resolve()
            if wt_path == source:
                continue
            branch_ref = item.get("branch", "")
            if wt_path.is_relative_to(plan_dir) or branch_ref.startswith("refs/heads/" + branch_prefix):
                worktrees.append(str(wt_path))
    branches = []
    br_proc = git_workspace.git(source, "branch", "--format=%(refname:short)", "--list", branch_prefix + "*", check=False)
    if br_proc.returncode == 0:
        branches = [line.strip() for line in br_proc.stdout.splitlines() if line.strip()]
    return source, plan_dir, worktrees, branches


def plan_worktrees_info(config):
    if not config or not config.get("source") or not config.get("key"):
        return {"worktrees": [], "branches": [], "count": 0}
    try:
        _, _, worktrees, branches = _inspect_plan_worktrees(config)
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return {"worktrees": [], "branches": [], "count": 0}
    return {"worktrees": worktrees, "branches": branches, "count": len(worktrees) + len(branches)}


def cleanup_plan(config):
    if not config or not config.get("source") or not config.get("key"):
        return {"removed_worktrees": 0, "removed_branches": 0}
    with _git_changes:
        source, plan_dir, worktrees, branches = _inspect_plan_worktrees(config)
        removed_worktrees = 0
        for path in worktrees:
            proc = git_workspace.git(source, "worktree", "remove", "--force", path, check=False)
            if proc.returncode == 0 or not Path(path).exists():
                removed_worktrees += 1
        git_workspace.git(source, "worktree", "prune", check=False)
        _, _, _, remaining_branches = _inspect_plan_worktrees(config)
        removed_branches = 0
        for branch in dict.fromkeys([*branches, *remaining_branches]):
            if git_workspace.git(source, "branch", "-D", branch, check=False).returncode == 0:
                removed_branches += 1
        if plan_dir.is_dir():
            try:
                if not any(plan_dir.iterdir()):
                    plan_dir.rmdir()
            except OSError:
                pass
    return {"removed_worktrees": removed_worktrees, "removed_branches": removed_branches}
