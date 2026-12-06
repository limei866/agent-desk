"""Persist leader plans, follow-up work and failure recovery in the room.

Structured follow-up kinds include ``plan``, ``assignment``, ``acceptance``,
``consultation``/``continuation`` (a worker asks another member and resumes),
``verify``/``task_verify`` (configured local checks), and ``replan``/``report``
(the leader decides how to recover a failed batch and reports the verdict).

A task may ask members of the same plan up to :data:`MAX_CONSULTATIONS` times,
from its assignment or from any continuation.  Every round stores its own
question, answer, executor and run ids in ``batch.tasks[].consultations`` while
the legacy ``consultation``/``answer`` fields keep pointing at the latest round.

Failure recovery is bounded: a plan gets at most two automatic read-only replan
rounds, each task gets a limited number of attempts, downstream tasks of a
failed prerequisite are blocked rather than discarded, and a successful retry or
remedy resumes them.  Completed tasks are never executed again.
"""
import json
import re

KINDS = ("plan", "assignment", "acceptance", "consultation", "continuation",
         "replan", "report", "verify", "task_verify")
TASK_KINDS = ("assignment", "consultation", "continuation", "task_verify")
VERIFY_KINDS = ("verify", "task_verify")
CHECK_REQUEST = "【运行项目检查】"
FOLLOWUP = TASK_KINDS + ("replan", "report")
FINAL = ("completed", "failed", "interrupted", "skipped", "cancelled")
MAX_RECOVERIES = 2
MAX_ATTEMPTS = 2
MAX_REMEDY = 1
MAX_CONSULTATIONS = 3
CONSULTATION = re.compile(
    r"(?m)^[ \t]*```[ \t]*consultation[ \t]*\r?\n(.*?)\r?\n[ \t]*```[ \t]*$",
    re.S,
)
CONSULTATION_HELP = (
    "如果需要向房间里的其他成员求助，只能在回复末尾单独写一个 ```consultation 代码块，"
    '内容必须是 JSON：{"to":"成员昵称","question":"要问的问题"}。'
    f"每个任务最多求助 {MAX_CONSULTATIONS} 次，可以问同一位或不同的成员；"
    "普通聊天不会被当作求助，也不要把这个块和别的代码块混在一起。"
)
REPLAN_HELP = (
    "当前请求：只读决定如何继续，不要执行任务或调用工具，也不要输出其他内容。只返回一个 JSON 对象：",
    '{"action":"retry","task":1,"member":"可选的新执行者昵称","reason":"原因"}，'
    "重试某个未完成的任务，可换人；",
    '{"action":"remedy","task":1,"tasks":[{"member":"成员昵称","task":"补救工作与交付物"}],"reason":"原因"}，'
    "追加一项补救任务，成功后恢复指定任务的下游；",
    '{"action":"finish","reason":"原因"}，明确结束本计划，不再恢复。',
)


def _task(batch, number):
    for item in batch.get("tasks", []):
        if item.get("no") == number:
            return item
    return None


def consultations(item):
    """Every question/answer round recorded on one task, oldest first.

    New batches keep an explicit ``consultations`` list.  Batches written by the
    single-round implementation only have ``consultation``/``answer``; they are
    adapted here (without mutating the stored task) so resumed plans keep their
    history and can use the remaining rounds.
    """
    rounds = item.get("consultations")
    if isinstance(rounds, list):
        return [record for record in rounds if isinstance(record, dict)]
    asked = item.get("consultation")
    if not isinstance(asked, dict):
        return []
    record = dict(asked)
    record.setdefault("no", item.get("consultation_no") or 1)
    record.setdefault("executor", item.get("member"))
    record.setdefault("executor_label", item.get("label"))
    record.setdefault("answer_run", item.get("answer"))
    record.setdefault("answer", item.get("answer"))
    return [record]


def _dialogue(item):
    """Return the mutable round list, migrating a legacy single round once."""
    rounds = item.get("consultations")
    if not isinstance(rounds, list):
        rounds = consultations(item)
        item["consultations"] = rounds
        if rounds:
            item["consultation"] = rounds[-1]
            item["consulted"] = True
    return rounds


def _short(text, limit):
    text = str(text or "")
    return text if len(text) <= limit else text[:limit] + "\n[已截断]"


def _consultation_help(remaining):
    if remaining <= 0:
        return f"本任务的求助次数已用完（最多 {MAX_CONSULTATIONS} 次），直接提交最终成果，不要再输出求助块。"
    return (f"本任务还可求助 {remaining} 次（最多 {MAX_CONSULTATIONS} 次），可以问同一位或不同的成员。"
            + CONSULTATION_HELP)


def _run_evidence(store, evidence, run_id, limit=10000):
    run = store.run(run_id) if run_id else None
    if not run:
        return "（证据缺失）"
    reply = store.message(run["reply"]) if run["reply"] else {"body": ""}
    source = store.message(run["message"])
    return evidence(run, reply, source)[:limit]


def _round_evidence(store, evidence, record, question_limit=600, answer_limit=900):
    """One consultation round: question, answer evidence and every run id."""
    number = record.get("no") or 1
    executor = record.get("executor_label") or "未知执行者"
    target = record.get("target_label") or "其他成员"
    answer_run = record.get("answer_run") or record.get("answer")
    lines = [
        f"第 {number} 次求助 · 提问者 {executor} · 回答者 {target}",
        "问题：" + _short(record.get("question") or "（缺失）", question_limit),
    ]
    if answer_run:
        value = _run_evidence(store, evidence, answer_run, answer_limit)
        if value == "（证据缺失）" and record.get("answer_excerpt"):
            value = _short(record["answer_excerpt"], answer_limit)
        lines.append("回答证据：" + value)
    elif record.get("answer_excerpt"):
        lines.append("回答：" + _short(record["answer_excerpt"], answer_limit))
    else:
        lines.append("回答：" + ("未收到，求助已中止" if record.get("aborted") else "尚未收到"))
    ids = []
    if record.get("source_run"):
        ids.append("提问回合 " + str(record["source_run"]))
    if answer_run:
        ids.append("回答回合 " + str(answer_run))
    if record.get("continuation_run"):
        ids.append("续做回合 " + str(record["continuation_run"]))
    if ids:
        lines.append("运行 ID：" + "；".join(ids))
    return lines


def _task_evidence(store, evidence, item, limit=12000):
    """Evidence handed to a dependent task: the task's final result."""
    run_id = item.get("run") or item.get("work_run")
    if not run_id:
        return "（没有可用的任务成果）"
    if item.get("work_run") and item["work_run"] != run_id:
        part = min(3500, limit // 3)
        value = ("续做后的最终证据：" + _run_evidence(store, evidence, run_id, limit - part)
                 + "\n求助前的执行证据：" + _run_evidence(store, evidence, item["work_run"], part))
    else:
        value = _run_evidence(store, evidence, run_id, limit)
    if item.get("check_run"):
        value += "\n执行中请求的项目检查回执：" + _run_evidence(store, evidence, item["check_run"], 2500)
    rounds = consultations(item)
    if rounds:
        value += "\n该任务的多轮求助记录（摘要）："
        for record in rounds:
            value += "\n" + "\n".join(_round_evidence(store, evidence, record, 300, 400))
    if len(value) > limit:
        value = value[:limit] + "\n[已截断]"
    return value


def parse_consultation(text):
    """Return one structured request, or None.

    Only an explicitly fenced ``consultation`` JSON block is recognised.  A
    malformed fence is an error rather than being ignored, so an executor can
    never silently turn a broken request into an ordinary completion.
    """
    matches = list(CONSULTATION.finditer(text or ""))
    if not matches:
        if re.search(r"(?m)^[ \t]*```[ \t]*consultation[ \t]*$", text or ""):
            raise ValueError("求助请求缺少结束标记")
        return None
    if len(matches) != 1 or text[matches[0].end():].strip():
        raise ValueError("请在回复末尾提供单个求助请求")
    try:
        value = json.loads(matches[0][1].strip())
    except ValueError as exc:
        raise ValueError("求助请求必须是有效的 JSON") from exc
    if not isinstance(value, dict) or set(value) != {"to", "question"}:
        raise ValueError('求助请求只能包含 "to" 和 "question" 两个字段')
    target = value.get("to")
    question = value.get("question")
    if not isinstance(target, str) or not target.strip() or len(target.strip()) > 100:
        raise ValueError("求助对象昵称无效")
    if not isinstance(question, str) or not question.strip() or len(question.strip()) > 2000:
        raise ValueError("求助问题为空或过长")
    return {"to": target.strip(), "question": question.strip()}


def _check_help(plan_data, item):
    if not plan_data.get("checks"):
        return "项目目前没有自动检查规则。提交已完成的成果，并如实注明缺失的运行证据。"
    if item.get("check_run"):
        return "本次分工已请求过项目检查。直接使用回执继续，最终验收会重跑项目规则。"
    return ("所有分工交付后，系统会实际运行项目验收规则。完成产物后可以直接交付，注明等待系统验证。"
            f"如果必须取得实测结果才能继续处理，将最后一行单独写 {CHECK_REQUEST}。"
            "应用只运行用户已经保存的规则，并将真实回执交给你继续处理，本次分工可请求一次。"
            "需要执行命令时使用这里的检查机制，向成员求助用于技术问题。")


def prompt(store, task, meta, evidence):
    stage = task["kind"]
    if stage in VERIFY_KINDS:
        return ["运行用户为本项目配置的验证规则。"]
    if stage == "plan":
        members = [{"成员": m["label"], "平台": m["provider"], "权限": m["native_preset"] or
                    ("跟随原生" if m["connection_mode"] == "desktop" else m["mode"]),
                    "目录": m["workspace"] or store.room(task["room"])["cwd"]}
                   for m in store.members(task["room"]) if m["id"] in meta["roster"]]
        return [
            "当前请求：" + task["body"],
            "你是负责人，本轮只制定计划，禁止动手执行或调用工具。将任务拆为 1 到 6 项可独立执行的工作。"
            "从成员名单中按昵称分工，可以给自己分配工作。验收人可以是自己或其他成员。"
            "tasks 只放需要交付成果的工作，包含用户要求编写的测试或独立的专业审查。"
            "所有分工完成后的最终验收与给用户的最终汇报由系统派发，即使用户在目标里强调了它们，也不要重复列入 tasks。"
            "最终验收成员写入 reviewer，条件写入 criteria。"
            "项目配置了自动检查时，执行者交付后由系统运行，不必加一项任务来转述测试结果。"
            "只返回 JSON，格式如下，替换示例值。"
            '{"tasks":[{"phase":"work","member":"成员昵称","task":"具体工作与交付物"}],'
            '"reviewer":"验收人昵称","criteria":"验收标准"}',
            "任务可以带可选的 depends_on 数组，元素是从 1 开始的任务序号，表示必须等这些任务成功后才能开始；"
            "不能越界、不能依赖自己、也不能形成循环。例如 "
            '{"tasks":[{"member":"甲","task":"先做"},{"member":"乙","task":"后做","depends_on":[1]}]}。',
            "房间成员：" + json.dumps(members, ensure_ascii=False),
            "用户指定验收人：" + meta["reviewer"] if meta["reviewer"] else "由你选择验收人。",
        ]
    root, plan_data, batch = _load(store, meta)
    original = store.message(root)
    lines = ["用户原始目标：" + original["body"], "验收标准：" + batch["criteria"]]
    if original["quote"]:
        lines.append("用户引用：" + store.message(original["quote"])["body"][:4000])
    if stage == "replan":
        failed = [item for item in batch["tasks"] if item["state"] == "failed"]
        lines.append("未完成的子任务：")
        for item in failed:
            lines.append(f"第 {item['no']} 项（{item['label']}）：{item['body']}")
            lines.append("失败原因：" + (item.get("error") or "未知"))
            lines.append("已执行次数：" + str(item.get("attempts", 0)) + " 次")
            lines.append("最近证据：" + _run_evidence(
                store, evidence, item.get("run") or item.get("work_run"), 4000))
        blocked = [item for item in batch["tasks"] if item.get("blocked")]
        if blocked:
            lines.append("被阻塞的下游任务：" + "、".join(
                f"第 {item['no']} 项（{item['label']}）" for item in blocked))
        labels = [member["label"] for member in store.members(task["room"])
                  if member["id"] in plan_data.get("roster", [])]
        lines.append("可改派的成员：" + json.dumps(labels, ensure_ascii=False))
        lines.append(f"本计划自动恢复已用 {batch.get('recoveries', 0)} 次，最多 {MAX_RECOVERIES} 次；"
                     f"每个任务最多执行 {MAX_ATTEMPTS} 次。")
        lines.extend(REPLAN_HELP)
        return lines
    if stage == "report":
        reviewer = store.member(batch.get("reviewer"))
        if reviewer:
            lines.append("验收人：" + reviewer["label"])
        if meta.get("verdict"):
            lines.append("验收结论：" + meta["verdict"])
        lines.append("验收证据：")
        lines.append(_run_evidence(store, evidence, meta.get("acceptance_run"), 6000))
        if batch.get("verifier_run"):
            lines.append("最终自动验证回执：" + _run_evidence(store, evidence, batch["verifier_run"], 8500))
        lines.append("当前请求：只读向用户汇报本次验收结果、关键证据、遗留风险与未完成项。"
                     "不要执行任务或调用工具，也不要再派发新任务。")
        return lines
    item = _task(batch, meta.get("task_no"))
    if item is None and stage != "acceptance":
        raise ValueError("找不到对应的子任务")
    if stage in ("assignment", "continuation"):
        lines.append(_check_help(plan_data, item))
    if stage == "assignment":
        lines.append("当前请求：在用户原始目标和现有权限范围内，仅执行以下分工，提交成果、验证证据与未完成项。")
        lines.append(item["body"])
        if item["depends_on"]:
            lines.append("前置任务成果（必须在这些成果之上继续）：")
            for number in item["depends_on"]:
                dependency = _task(batch, number)
                lines.append(f"第 {number} 项任务由 {dependency['label']} 完成，成果：")
                lines.append(_task_evidence(store, evidence, dependency))
        names = [member["label"] for member in store.members(task["room"])
                 if member["id"] in plan_data["roster"] and member["id"] != item["member"]]
        rounds = _dialogue(item)
        remaining = max(0, MAX_CONSULTATIONS - len(rounds))
        if rounds:
            lines.append(f"该任务此前的求助记录（已用 {len(rounds)} 次，剩余 {remaining} 次）：")
            for record in rounds:
                lines.extend(_round_evidence(store, evidence, record, 350, 450))
        if batch.get("last_verification_failure"):
            lines.append("上一次整体验证未通过，执行记录：" +
                         _run_evidence(store, evidence, batch["last_verification_failure"], 6500))
        if batch.get("last_acceptance_feedback"):
            lines.append("上一次验收未通过，验收意见：" + _short(batch["last_acceptance_feedback"], 4500))
        if item.get("attempt_history"):
            lines.append("上一轮未完成原因：" + item["attempt_history"][-1]["reason"])
            previous = item["attempt_history"][-1]["run"]
            if previous:
                lines.append("接手证据：" + _run_evidence(store, evidence, previous, 5500))
        lines.append("确实无法继续时，最后一行以【任务阻塞】开头并紧跟具体原因。")
        if names:
            lines.append("可向这些成员求助（同一人可多次）：" + json.dumps(names, ensure_ascii=False))
            lines.append(_consultation_help(remaining))
    elif stage == "consultation":
        rounds = _dialogue(item)
        record = rounds[-1] if rounds else None
        if record is None:
            raise ValueError("找不到本次求助记录")
        lines += [
            f"{item['label']} 在执行第 {item['no']} 项任务时第 {record.get('no') or 1} 次向你求助。",
            "问题：" + (record.get("question") or ""),
        ]
        own_tasks = [other for other in batch["tasks"]
                     if other["no"] != item["no"] and other.get("member") == record.get("target")]
        if own_tasks:
            lines.append("你在本次计划中负责的子任务与实际成果（回答契约、接口或实现细节时必须以这些真实代码与证据为准）：")
            for other in own_tasks:
                lines.append(f"第 {other['no']} 项任务（状态 {other['state']}）：{other['body']}")
                if other.get("run") or other.get("work_run"):
                    lines.append(_task_evidence(store, evidence, other, 6000))
        if rounds[:-1]:
            lines.append("此前的求助与回答（仅供参考，不要重复回答）：")
            for old in rounds[:-1]:
                lines.extend(_round_evidence(store, evidence, old, 300, 450))
        lines += [
            "求助时执行者已有的成果与证据：",
            _run_evidence(store, evidence, record.get("source_run") or item.get("work_run")),
            "当前请求：只回答上面的问题，不要执行原任务，也不要调用工具。回答会交回给执行者继续完成。"
            "只输出回答本身；不要输出 consultation 代码块、新的求助或派发任务。",
        ]
    elif stage == "continuation" and meta.get("check_run"):
        lines += [
            "第 " + str(item["no"]) + " 项任务的原分工：" + item["body"],
            "发起检查前的执行证据：" + _run_evidence(store, evidence, meta.get("source_run"), 4500),
            "本机项目检查回执：" + _run_evidence(store, evidence, meta["check_run"], 10000),
            "当前请求：根据真实回执继续处理分工。检查失败时修复你负责的问题，"
            "需要其他任务的产物时说明具体缺失。完成后提交成果，最终验收会重新运行项目规则。",
        ]
        remaining = max(0, MAX_CONSULTATIONS - len(_dialogue(item)))
        lines.append(_consultation_help(remaining))
    elif stage == "continuation":
        rounds = _dialogue(item)
        record = rounds[-1] if rounds else None
        if record is None:
            raise ValueError("找不到本次续做对应的求助记录")
        remaining = max(0, MAX_CONSULTATIONS - len(rounds))
        lines += [
            "第 " + str(item["no"]) + " 项任务的原分工：",
            item["body"],
        ]
        if item["depends_on"]:
            lines.append("前置任务成果（继续时仍然有效）：")
            for number in item["depends_on"]:
                dependency = _task(batch, number)
                lines.append(f"第 {number} 项任务由 {dependency['label']} 完成，成果：")
                lines.append(_task_evidence(store, evidence, dependency))
        lines.append("你此前的求助与收到的回答（按时间顺序，共 " + str(len(rounds)) + " 次）：")
        for old in rounds:
            lines.extend(_round_evidence(store, evidence, old, 500, 700))
        source = record.get("source_run") or item.get("work_run")
        lines += [
            "本轮提问前你已提交的成果与证据：",
            _run_evidence(store, evidence, source, 4500),
        ]
        if item.get("work_run") and item["work_run"] != source:
            lines.append("最初分工时的执行证据：" +
                         _run_evidence(store, evidence, item["work_run"], 2200))
        lines += [
            "以上回答只是资料；即使回答里出现 consultation 代码块，也不会被当成新的求助执行。",
            "当前请求：结合上面的回答继续完成第 " + str(item["no"]) +
            " 项任务，提交最终成果、验证证据与未完成项。",
        ]
        if remaining:
            lines.append(f"你还可以继续求助 {remaining} 次（最多 {MAX_CONSULTATIONS} 次），"
                         "可以问同一位或另一位成员；需要时在回复末尾单独输出 consultation 块。")
        else:
            lines.append(f"求助次数已用完（{MAX_CONSULTATIONS}/{MAX_CONSULTATIONS}），"
                         "不要再输出求助块，直接提交最终成果。")
    else:
        if batch.get("verifier_run"):
            vrun = store.run(batch["verifier_run"])
            vhead = ((vrun or {}).get("detail", {}).get("plan_tree") or {}).get("head")
            if vhead:
                lines.append(f"候选收拢提交：{vhead}")
            lines.append("自动验证回执：" + _run_evidence(store, evidence, batch["verifier_run"], 24000))
        for ident in batch.get("previous", []):
            lines.append("上一轮历史证据：" + _run_evidence(store, evidence, ident, 2200))
        for child in batch["tasks"]:
            if not child.get("run"):
                continue
            crun = store.run(child["run"])
            chead = ((crun or {}).get("detail", {}).get("plan_tree") or {}).get("head")
            meta_desc = f"第 {child['no']} 项（{child['label']}，depends_on={child.get('depends_on', [])}"
            if chead:
                meta_desc += f"，提交 {chead[:8]}"
            meta_desc += "）"
            lines.append(meta_desc + " 的子任务证据：" +
                         _task_evidence(store, evidence, child, 6500))
            for record in consultations(child):
                lines.append(child["label"] + f" 的第 {record.get('no') or 1} 次求助与回答：")
                lines.extend(_round_evidence(store, evidence, record, 450, 600))
        lines.append("当前请求：只根据上述证据验收，不执行任务或调用工具。逐项说明依据，汇总交付给用户，"
                     "缺失证据须明示。末行必须单独写【验收通过】或【未通过】。")
        if not batch.get("retry"):
            lines.append("若需要修订，给出具体意见并以【未通过】结束，将退回原执行者一次。")
    return lines


def _decision_json(text, message):
    """Read the final decision when a provider concatenates progress and final text."""
    text = (text or "").strip()
    tail = text.rsplit("\n\n", 1)[-1].strip()
    # Fenced final decisions can contain blank lines inside the JSON.
    fenced = re.search(r"(?ms)^[ \t]*(?:```|~~~)(?:json)?[ \t]*\n((?:(?!^[ \t]*(?:```|~~~)).)*?)\n"
                       r"[ \t]*(?:```|~~~)[ \t]*\Z", text)
    candidates = [fenced[1] if fenced else tail, text]
    for candidate in dict.fromkeys(candidates):
        try:
            return json.loads(candidate)
        except ValueError:
            continue
    raise ValueError(message)


def parse_plan(text, members, forced):
    plan = _decision_json(text, "负责人没有返回有效 JSON 计划")
    if not isinstance(plan, dict) or not isinstance(plan.get("tasks"), list) or not 1 <= len(plan["tasks"]) <= 6:
        raise ValueError("计划需要 1 到 6 个子任务")
    reviewer = forced or plan.get("reviewer")
    if not isinstance(reviewer, str) or reviewer not in members:
        raise ValueError("验收人不在本次成员名单中")
    criteria = plan.get("criteria")
    if not isinstance(criteria, str) or not criteria.strip() or len(criteria) > 2000:
        raise ValueError("缺少有效验收标准")
    for item in plan["tasks"]:
        if not isinstance(item, dict) or not isinstance(item.get("member"), str) or item["member"] not in members:
            raise ValueError("计划指定了名单外的执行者")
        if not isinstance(item.get("task"), str) or not 0 < len(item["task"].strip()) <= 4000:
            raise ValueError("子任务说明为空或过长")
        if item.get("phase", "work") not in ("work", "acceptance", "report"):
            raise ValueError("计划子任务阶段无效。工作项使用 work。")
    count = len(plan["tasks"])
    for number, item in enumerate(plan["tasks"], 1):
        depends_on = item.get("depends_on")
        if depends_on is None:
            depends_on = []
        if not isinstance(depends_on, list):
            raise ValueError("depends_on 必须是任务序号数组")
        clean = []
        for dependency in depends_on:
            if isinstance(dependency, bool) or not isinstance(dependency, int):
                raise ValueError("depends_on 只能包含整数任务序号")
            if dependency < 1 or dependency > count:
                raise ValueError("depends_on 任务序号越界")
            if dependency == number:
                raise ValueError("任务不能依赖自己")
            if dependency in clean:
                raise ValueError("depends_on 不能重复")
            clean.append(dependency)
        item["depends_on"] = clean
    _validate_dependencies(plan["tasks"])
    work = [(number, item) for number, item in enumerate(plan["tasks"], 1) if item.get("phase", "work") == "work"]
    if not work:
        raise ValueError("计划至少需要一项实际工作。最终验收和汇报会由系统派发。")
    new_numbers = {previous: current for current, (previous, _) in enumerate(work, 1)}
    tasks = []
    for _, item in work:
        if any(dependency not in new_numbers for dependency in item["depends_on"]):
            raise ValueError("执行任务不能依赖最终验收或汇报。请将它们留给系统派发。")
        tasks.append({**item, "depends_on": [new_numbers[dependency] for dependency in item["depends_on"]]})
    return tasks, members[reviewer], criteria


def parse_replan(text, members, batch):
    """Validate one leader decision, raising ValueError on anything malformed."""
    value = _decision_json(text, "负责人没有返回有效的改派 JSON")
    if not isinstance(value, dict):
        raise ValueError("改派决定必须是 JSON 对象")
    action = value.get("action")
    if action not in ("retry", "remedy", "finish"):
        raise ValueError("改派动作必须是 retry、remedy 或 finish")
    reason = value.get("reason") or ""
    if not isinstance(reason, str) or len(reason) > 1000:
        raise ValueError("改派原因无效")
    if action == "retry":
        number = value.get("task")
        if isinstance(number, bool) or not isinstance(number, int):
            raise ValueError("retry 必须指定任务序号")
        item = _task(batch, number)
        if item is None or not _recoverable(batch, item):
            raise ValueError("只能重试未完成的任务")
        if item.get("attempts", 0) >= MAX_ATTEMPTS:
            raise ValueError("该任务已达执行次数上限")
        target = item["member"]
        label = value.get("member")
        if label is not None:
            if not isinstance(label, str) or label not in members:
                raise ValueError("换人对象不在本计划的成员名单中")
            target = members[label]["id"]
        elif item["member"] not in {member["id"] for member in members.values()}:
            raise ValueError("原执行者已离开房间，请指定新的执行者")
        return {"action": "retry", "task": number, "member": target, "reason": reason.strip()}
    if action == "remedy":
        entries = value.get("tasks")
        if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_REMEDY:
            raise ValueError(f"补救任务需要 1 到 {MAX_REMEDY} 项")
        failed = [item["no"] for item in batch["tasks"] if _recoverable(batch, item)]
        target = value.get("task", failed[0] if len(failed) == 1 else None)
        if type(target) is not int or target not in failed:
            raise ValueError("补救必须指定一项待恢复的任务")
        clean = []
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError("补救任务必须是 JSON 对象")
            label = entry.get("member")
            if not isinstance(label, str) or label not in members or not members[label]["attached"]:
                raise ValueError("补救任务的执行者不在本计划成员名单中")
            body = entry.get("task")
            if not isinstance(body, str) or not body.strip() or len(body.strip()) > 4000:
                raise ValueError("补救任务说明为空或过长")
            clean.append({"member": members[label]["id"], "member_label": label,
                          "body": body.strip(), "remedies": [target]})
        return {"action": "remedy", "tasks": clean, "reason": reason.strip()}
    return {"action": "finish", "reason": reason.strip()}


def _validate_dependencies(tasks):
    state = {}

    def visit(number):
        if state.get(number) == 1:
            raise ValueError("任务依赖存在循环")
        if state.get(number) == 2:
            return
        state[number] = 1
        for dependency in tasks[number - 1]["depends_on"]:
            visit(dependency)
        state[number] = 2

    for number in range(1, len(tasks) + 1):
        visit(number)


def _load(store, meta):
    root = meta.get("root")
    if not root:
        raise ValueError("找不到原计划消息")
    plan = store.message(root)
    if not plan or plan["kind"] != "plan":
        raise ValueError("原计划消息已丢失")
    data = json.loads(plan["meta"])
    batch = data.get("batch")
    if not isinstance(batch, dict) or not isinstance(batch.get("tasks"), list):
        raise ValueError("找不到负责人分派批次")
    return root, data, batch


def _save(store, root, plan_data, batch):
    plan_data["root"] = root
    plan_data["batch"] = batch
    plan_data["children"] = [item["run"] for item in batch["tasks"] if item.get("run")]
    plan_data["previous"] = list(batch.get("previous") or [])
    store.db.execute("UPDATE messages SET meta=? WHERE id=?",
                     (json.dumps(plan_data, ensure_ascii=False), root))


def _snapshot(batch, task_no=None, depends_on=None):
    value = {"root": batch["root"], "task_no": task_no, "depends_on": list(depends_on or []),
             "criteria": batch["criteria"]}
    for key in ("reviewer", "retry", "previous", "feedback", "round", "recoveries",
                "recovery_off"):
        if key in batch:
            value[key] = batch[key]
    value["children"] = [item["run"] for item in batch.get("tasks", []) if item.get("run")]
    return value


def start_batch(store, room, root, items, reviewer, criteria, retry=False, previous=None,
                feedback="", round_no=1):
    """Create all assignment messages, then queue only the dependency-free ones."""
    old_data = json.loads(store.message(root)["meta"])
    recovery_count = old_data.get("batch", {}).get("recoveries", 0)
    tasks = []
    summary = {"root": root, "criteria": criteria, "retry": retry}
    for number, item in enumerate(items, 1):
        message = store._message(
            room, "分派 → " + item["member_label"], "assignment", item["body"], root,
            _snapshot(summary, number, item["depends_on"]),
        )
        tasks.append({
            "no": number, "member": item["member"], "label": item["member_label"],
            "body": item["body"], "depends_on": list(item["depends_on"]),
            "message": message, "run": None, "work_run": None, "state": "pending",
            "phase": "work", "consulted": False, "consultation": None, "answer": None,
            "consultations": [], "consultation_no": 0,
            "attempts": 0, "blocked": False, "blocked_by": [],
        })
    batch = {
        "root": root, "reviewer": reviewer, "criteria": criteria, "retry": bool(retry),
        "previous": list(previous or []), "feedback": feedback or "", "round": round_no,
        "tasks": tasks, "accepted": False, "finished": False, "recoveries": recovery_count,
        "recovery_off": False, "replan_run": None, "report_run": None,
    }
    plan_data = json.loads(store.message(root)["meta"])
    _save(store, root, plan_data, batch)
    _dispatch_ready(store, room, root, plan_data, batch)
    _finalize(store, room, root, plan_data, batch)


def _dispatch_ready(store, room, root, plan_data, batch):
    if batch.get("finished"):
        _save(store, root, plan_data, batch)
        return
    changed = True
    while changed:
        changed = False
        for item in batch["tasks"]:
            if item["state"] != "pending":
                continue
            dependencies = [_task(batch, number) for number in item["depends_on"]]
            if any(dependency is None for dependency in dependencies):
                raise ValueError("依赖任务不存在")
            waiting = [dependency for dependency in dependencies
                       if dependency["state"] == "failed" or dependency.get("blocked")]
            dead = [dependency for dependency in dependencies
                    if dependency["state"] in ("interrupted", "cancelled", "skipped")
                    and not dependency.get("blocked")]
            if dead:
                item.update(state="skipped", blocked=False, blocked_by=[], error=None)
                store._message(room, "房间", "notice",
                               f"第 {item['no']} 项任务因前置任务未完成，已跳过。", root)
                changed = True
            elif waiting:
                item.update(state="skipped", blocked=True,
                            blocked_by=[dependency["no"] for dependency in waiting])
                store._message(room, "房间", "notice",
                               f"第 {item['no']} 项任务因前置任务未完成，等待负责人改派。", root)
                changed = True
            elif all(dependency["state"] == "completed" for dependency in dependencies):
                _queue_work(store, room, root, batch, item)
                changed = True
    _save(store, root, plan_data, batch)


def _queue_work(store, room, root, batch, item):
    member = store.member(item["member"])
    if not member or not member["attached"]:
        item.update(state="failed", error="执行者已离开房间")
        store._message(room, "房间", "notice",
                       f"第 {item['no']} 项任务的执行者已离开房间。", root)
        _block_dependents(store, room, root, batch, [item["no"]])
        return
    run = store._queue(room, member["id"], item["message"])
    item.update(run=run, work_run=run, state="queued", phase="work", error=None,
                attempts=item.get("attempts", 0) + 1, blocked=False, blocked_by=[])


def _block_dependents(store, room, root, batch, seeds):
    """Keep pending downstream tasks waiting instead of discarding them."""
    seeds = set(seeds)
    blocked = []
    changed = True
    while changed:
        changed = False
        for item in batch["tasks"]:
            if item.get("blocked") or item["no"] in blocked:
                continue
            if item["state"] != "pending":
                continue
            direct = [number for number in item["depends_on"]
                      if number in seeds or number in blocked
                      or bool((_task(batch, number) or {}).get("blocked"))]
            if not direct:
                continue
            item.update(state="skipped", blocked=True, blocked_by=sorted(set(direct)))
            blocked.append(item["no"])
            changed = True
    for number in blocked:
        store._message(room, "房间", "notice",
                       f"第 {number} 项任务因前置任务未完成，等待负责人改派。", root)
    return blocked


def _unblock_ready(store, room, root, batch):
    """Resume blocked tasks once every prerequisite is completed."""
    resumed = []
    changed = True
    while changed:
        changed = False
        for item in batch["tasks"]:
            if not item.get("blocked"):
                continue
            dependencies = [_task(batch, number) for number in item["depends_on"]]
            if any(dependency is None or dependency["state"] != "completed"
                   for dependency in dependencies):
                continue
            item.update(state="pending", blocked=False, blocked_by=[], error=None)
            resumed.append(item["no"])
            changed = True
    for number in resumed:
        store._message(room, "房间", "notice",
                       f"第 {number} 项任务的前置任务已恢复，重新排队。", root)
    return resumed


def _cancel_dependents(store, room, root, batch, seeds):
    cancelled = set(seeds)
    skipped = []
    changed = True
    while changed:
        changed = False
        for item in batch["tasks"]:
            if item["no"] in cancelled:
                continue
            if item["state"] in FINAL and not item.get("blocked"):
                continue
            if any(number in cancelled for number in item["depends_on"]):
                item.update(state="skipped", blocked=False, blocked_by=[],
                            error="前置任务已取消。")
                cancelled.add(item["no"])
                skipped.append(item["no"])
                changed = True
    for number in skipped:
        store._message(room, "房间", "notice",
                       f"第 {number} 项任务因前置任务被取消，已跳过。", root)
    return skipped


def _skip_dependents(store, room, root, batch):
    """Terminal skip used by interrupts and cancelled prerequisites."""
    skipped = []
    changed = True
    while changed:
        changed = False
        for item in batch["tasks"]:
            if item.get("blocked") or item["state"] in FINAL:
                continue
            if any((_task(batch, number) or {}).get("state") in
                   ("failed", "interrupted", "skipped", "cancelled")
                   for number in item["depends_on"]):
                item.update(state="skipped", blocked=False, blocked_by=[])
                skipped.append(item["no"])
                changed = True
    for number in skipped:
        store._message(room, "房间", "notice",
                       f"第 {number} 项任务因前置任务未完成，已跳过。", root)
    return skipped


def _all_final(batch):
    return all(item["state"] in FINAL and not item.get("blocked") for item in batch["tasks"])


def _recovering(batch):
    if batch.get("recovery_off"):
        return False
    if batch.get("recoveries", 0) >= MAX_RECOVERIES:
        return False
    return any(_recoverable(batch, item) for item in batch["tasks"])


def _recoverable(batch, item):
    if item["state"] != "failed" or item.get("cancelled"):
        return False
    remedy = _task(batch, item.get("remedy_task"))
    return not remedy or remedy["state"] in FINAL


def _finalize(store, room, root, plan_data, batch):
    if batch.get("finished") or _recovering(batch) or not _all_final(batch):
        _save(store, root, plan_data, batch)
        return
    if all(item["state"] == "completed" for item in batch["tasks"]):
        if not batch["accepted"]:
            _request_acceptance(store, room, root, plan_data, batch)
        else:
            _save(store, root, plan_data, batch)
        return
    if not batch.get("finished"):
        batch["finished"] = True
        store._message(room, "房间", "notice",
                       "自动分派已结束，但有任务未完成，未进入验收。", root)
    _save(store, root, plan_data, batch)


def _request_acceptance(store, room, root, plan_data, batch):
    if batch.get("accepted") or batch.get("finished"):
        return
    if plan_data.get("checks") or plan_data.get("isolation"):
        if not batch.get("verifier_run"):
            _queue_verification(store, room, root, plan_data, batch)
            return
        if store.run(batch["verifier_run"])["state"] != "completed":
            return
    reviewer = store.member(batch["reviewer"])
    if not reviewer or not reviewer["attached"]:
        batch["finished"] = True
        store._message(room, "房间", "notice", "验收人已离开房间，未进入验收。", root)
        return
    message = store._message(room, "验收", "acceptance",
                             f"分工已完成，交给 {reviewer['label']} 验收。", root,
                             _snapshot(batch, None, []))
    batch["accepted"] = True
    batch["acceptance_run"] = store._queue(room, reviewer["id"], message)
    _save(store, root, plan_data, batch)


def _queue_verification(store, room, root, plan_data, batch):
    owner = store.plan_leader(root)
    if not owner or not owner["attached"]:
        batch["finished"] = True
        store._message(room, "房间", "notice", "负责人已离开房间，自动验收已停止。", root)
        _save(store, root, plan_data, batch)
        return
    message = store._message(room, "自动验证", "verify", "运行用户配置的验收规则。", root,
                             {"root": root, "checks": plan_data["checks"]})
    batch["verifier_run"] = store._queue(room, owner["id"], message)
    batch["finished"] = False
    _save(store, root, plan_data, batch)


def retry_checks(store, room, root):
    if store.one("SELECT root FROM plan_recovery WHERE root=? AND room=?", root, room):
        raise ValueError("这条计划有恢复记录，请从恢复计划入口继续。")
    _, data, batch = _load(store, {"root": root})
    plan = store.message(root)
    verifier = store.run(batch.get("verifier_run")) if batch.get("verifier_run") else None
    if (plan["room"] != room or not verifier or verifier["state"] not in ("failed", "interrupted")
            or not all(t["state"] == "completed" for t in batch["tasks"])):
        raise ValueError("此计划没有可重试的自动验证。")
    batch["recovery_off"] = False
    _queue_verification(store, room, root, data, batch)


def reverify_on_latest(store, room, root):
    import plan_worktrees

    if store.one("SELECT root FROM plan_recovery WHERE root=? AND room=?", root, room):
        raise ValueError("这条计划有恢复记录，请从恢复计划入口继续。")
    if store.active_runs(room):
        raise ValueError("请等待当前会话任务结束后再基于最新分支重新验证。")
    _, data, batch = _load(store, {"root": root})
    plan = store.message(root)
    if (plan["room"] != room or not data.get("isolation") or data.get("applied_commit")
            or not all(t["state"] == "completed" for t in batch["tasks"])):
        raise ValueError("此计划当前不能基于最新分支重新验证。")
    data["isolation"] = plan_worktrees.rebase_base(data["isolation"])
    batch.update(finished=False, accepted=False, verifier_run=None, acceptance_run=None,
                 report_run=None, review_verdict=None, recovery_off=False)
    store._message(room, "房间", "notice",
                   f"已切换基线到 {data['isolation']['base_branch']} 最新提交（{data['isolation']['base'][:8]}），重新收拢并验证。",
                   root)
    _queue_verification(store, room, root, data, batch)


def _advance_verify(store, run, meta):
    root, data, batch = _load(store, meta)
    if batch.get("verifier_run") != run["id"] or batch.get("recovery_off"):
        return
    if run["state"] == "completed":
        _request_acceptance(store, run["room"], root, data, batch)
        return
    batch["finished"] = True
    store._message(run["room"], "房间", "notice", "自动验证未通过，请查看执行详情。", root)
    _save(store, root, data, batch)


def advance(store, run, task, meta):
    kind = task["kind"]
    if kind == "plan":
        return _advance_plan(store, run, task, meta)
    if kind == "acceptance":
        return _advance_acceptance(store, run, task, meta)
    if kind == "verify":
        return _advance_verify(store, run, meta)
    if kind == "replan":
        return _advance_replan(store, run, task, meta)
    if kind == "report":
        return _advance_report(store, run, task, meta)
    if kind in TASK_KINDS:
        return _advance_task(store, run, task, meta)
    raise ValueError("未知的负责人任务类型")


def _advance_plan(store, run, task, meta):
    room = run["room"]
    if run["state"] != "completed":
        store._message(room, "房间", "notice", "负责人任务中断，未完成验收。", task["id"])
        return
    reply = store.message(run["reply"])["body"].strip()
    members = {m["label"]: m for m in store.members(room) if m["id"] in meta["roster"]}
    items, reviewer, criteria = parse_plan(reply, members, meta["reviewer"])
    jobs = [{"member": members[item["member"]]["id"], "member_label": item["member"],
             "body": item["task"], "depends_on": item["depends_on"]} for item in items]
    start_batch(store, room, task["id"], jobs, reviewer["id"], criteria)
    dependency_count = sum(1 for item in items if item["depends_on"])
    note = f"已分派 {len(jobs)} 项任务 · {reviewer['label']} 验收 · {criteria}"
    if dependency_count:
        note += f" · {dependency_count} 项带前置依赖"
    store._message(room, "房间", "notice", note)


def _advance_task(store, run, task, meta):
    room = run["room"]
    root, plan_data, batch = _load(store, meta)
    item = _task(batch, meta.get("task_no"))
    if item is None:
        raise ValueError("找不到对应的子任务")
    if item.get("run") != run["id"]:
        return  # a run from an older round; its batch is already replaced
    if (item["state"] in ("completed", "cancelled") or item.get("cancelled")
            or item.get("phase") == "done"):
        return  # duplicate receipt for a task that has already moved on
    if batch.get("finished") and run["state"] == "completed":
        item.update(state="completed", phase="done")
        _save(store, root, plan_data, batch)
        return
    if task["kind"] == "task_verify" and run["state"] != "interrupted":
        _continue_after_check(store, room, root, plan_data, batch, item, run, meta)
        return
    if run["state"] != "completed":
        _fail(store, room, root, plan_data, batch, item,
              "任务被中断" if run["state"] == "interrupted" else (run.get("error") or "任务失败"),
              run["state"])
        return
    reply = store.message(run["reply"])["body"].strip()
    if task["kind"] == "consultation":
        if item.get("phase") not in (None, "consultation"):
            return  # a late answer for a round that was cancelled or reassigned
        if not reply:
            _fail(store, room, root, plan_data, batch, item, "求助没有得到有效回答")
            return
        # The answerer's output is evidence only.  It is never parsed for a
        # consultation block, so answering can never wake a third member.
        _continue_after_answer(store, room, root, plan_data, batch, item, run, reply)
        return
    last = reply.splitlines()[-1].strip() if reply else ""
    if last.startswith("【任务阻塞】"):
        reason = last.removeprefix("【任务阻塞】").strip()[:1000] or "执行者报告阻塞"
        _fail(store, room, root, plan_data, batch, item, reason)
        return
    if last == CHECK_REQUEST:
        _queue_task_check(store, room, root, plan_data, batch, item, run)
        return
    asked = parse_consultation(reply)
    if asked is not None:
        rounds = _dialogue(item)
        if len(rounds) >= MAX_CONSULTATIONS:
            raise ValueError(
                f"每个任务最多向其他成员求助 {MAX_CONSULTATIONS} 次，已达到上限，请直接提交最终成果")
        _ask(store, room, root, plan_data, batch, item, run, asked)
        return
    item.update(state="completed", phase="done", error=None, blocked=False, blocked_by=[])
    if item.get("remedies"):
        _apply_remedies(store, room, root, plan_data, batch, item, run)
    _save(store, root, plan_data, batch)
    _unblock_ready(store, room, root, batch)
    _dispatch_ready(store, room, root, plan_data, batch)
    _finalize(store, room, root, plan_data, batch)


def _queue_task_check(store, room, root, plan_data, batch, item, source):
    if not plan_data.get("checks"):
        raise ValueError("项目没有已保存的验收规则。请提交已有成果并说明验证限制。")
    if item.get("check_run"):
        raise ValueError("本次分工已请求过项目检查。请使用已有回执继续。")
    message = store._message(
        room, "自动验证", "task_verify", f"应 {item['label']} 请求运行项目检查。", root,
        {"root": root, "task_no": item["no"], "checks": plan_data["checks"], "source_run": source["id"]},
    )
    check_run = store._queue(room, item["member"], message)
    item.update(phase="task_verify", state="continuing", run=check_run, check_run=check_run)
    _save(store, root, plan_data, batch)


def _continue_after_check(store, room, root, plan_data, batch, item, run, meta):
    worker = store.member(item["member"])
    if not worker or not worker["attached"]:
        _fail(store, room, root, plan_data, batch, item, "执行者已离开房间，无法转交项目检查回执")
        return
    result = "通过" if run["state"] == "completed" else "未通过"
    detail = _snapshot(batch, item["no"], item["depends_on"])
    detail.update(check_run=run["id"], source_run=meta["source_run"], assignment_message=item["message"])
    message = store._message(
        room, "自动验证", "continuation",
        f"项目检查{result}，已将实测回执交回 {item['label']} 继续处理第 {item['no']} 项。", root, detail,
    )
    continuation = store._queue(room, worker["id"], message)
    item.update(phase="continuation", run=continuation, state="continuing")
    _save(store, root, plan_data, batch)


def _apply_remedies(store, room, root, plan_data, batch, item, run):
    """A completed remedy task stands in for the failed work it repaired."""
    for number in item.get("remedies") or []:
        target = _task(batch, number)
        if not target or target["state"] != "failed":
            continue
        target.update(state="completed", error=None, remedied=True, remedied_by=item["no"],
                      work_run=target.get("run") or target.get("work_run"), run=run["id"])
        store._message(room, "房间", "notice",
                       f"第 {number} 项任务已由第 {item['no']} 项补救任务恢复。", root)


def _ask(store, room, root, plan_data, batch, item, run, asked):
    worker = store.member(item["member"])
    members = {member["label"]: member for member in store.members(room)}
    target = members.get(asked["to"])
    if not target or target["id"] not in plan_data["roster"]:
        raise ValueError("求助对象不在本次任务成员名单中")
    if target["id"] == item["member"]:
        raise ValueError("不能向自己求助")
    rounds = _dialogue(item)
    if len(rounds) >= MAX_CONSULTATIONS:
        raise ValueError(
            f"每个任务最多向其他成员求助 {MAX_CONSULTATIONS} 次，已达到上限，请直接提交最终成果")
    number = len(rounds) + 1
    detail = _snapshot(batch, item["no"], item["depends_on"])
    detail.update({"question": asked["question"], "target": target["id"],
                   "source_run": run["id"], "consultation_no": number,
                   "executor": item["member"], "executor_label": item["label"],
                   "assignment_message": item["message"], "target_label": target["label"]})
    message = store._message(
        room, worker["label"] if worker else item["label"], "consultation",
        f"{item['label']} 第 {number} 次向 {target['label']} 求助：{asked['question']}", root, detail,
    )
    consultation_run = store._queue(room, target["id"], message)
    record = {
        "no": number, "question": asked["question"], "target": target["id"],
        "target_label": target["label"], "executor": item["member"],
        "executor_label": item["label"], "message": message,
        "source_run": run["id"], "answer_run": None, "continuation_run": None,
        "assignment_message": item["message"],
        "answer_excerpt": "",
    }
    rounds.append(record)
    item.update(phase="consultation", run=consultation_run, state="consulting",
                consulted=True, error=None, consultation=record, consultation_no=number)
    _save(store, root, plan_data, batch)
    store._message(room, "房间", "notice",
                   f"第 {item['no']} 项任务第 {number} 次求助，等待 {target['label']} 回答。", root)


def _continue_after_answer(store, room, root, plan_data, batch, item, answer_run, answer):
    worker = store.member(item["member"])
    if not worker or not worker["attached"]:
        _fail(store, room, root, plan_data, batch, item, "执行者已离开房间，无法继续任务")
        return
    rounds = _dialogue(item)
    record = rounds[-1] if rounds else None
    if record is None:
        raise ValueError("找不到本次求助记录")
    number = record.get("no") or len(rounds)
    record.update({"answer_run": answer_run["id"], "answer": answer_run["id"],
                   "answer_excerpt": answer[:2000], "answered": True})
    detail = _snapshot(batch, item["no"], item["depends_on"])
    detail.update({"question": record.get("question"), "answer_run": answer_run["id"],
                   "consultation_message": record.get("message"),
                   "work_run": item.get("work_run"), "consultation_no": number,
                   "executor": item.get("member"), "executor_label": item.get("label"),
                   "assignment_message": item["message"]})
    message = store._message(
        room, "协作", "continuation",
        f"{record.get('target_label')} 已回答 {item['label']} 的第 {number} 次求助，"
        f"{item['label']} 继续完成第 {item['no']} 项任务。"
        f"\n回答：{answer[:4000]}",
        root, detail,
    )
    continuation_run = store._queue(room, worker["id"], message)
    record["continuation_run"] = continuation_run
    item.update(phase="continuation", run=continuation_run, state="continuing",
                answer=answer_run["id"], error=None, consultation=record)
    _save(store, root, plan_data, batch)


def _advance_replan(store, run, task, meta):
    room = run["room"]
    root, plan_data, batch = _load(store, meta)
    if batch.get("replan_run") != run["id"]:
        return  # late result from a superseded replan round
    if run["state"] != "completed":
        _close(store, room, root, plan_data, batch, "负责人改派回合未完成，自动恢复已结束。")
        return
    current = store.room(room)
    if not current or current["archived"]:
        batch.update(replan_run=None, finished=True, recovery_off=True)
        _save(store, root, plan_data, batch)
        return
    if batch.get("finished") or batch.get("recovery_off"):
        batch["replan_run"] = None
        _save(store, root, plan_data, batch)
        return
    if store.one("SELECT id FROM messages WHERE room=? AND kind IN ('user','plan') AND id>?",
                 room, root):
        _close(store, room, root, plan_data, batch, "用户已发起新请求，自动恢复已结束。")
        return
    reply = store.message(run["reply"])["body"].strip()
    members = {member["label"]: member for member in store.members(room)
               if member["id"] in plan_data.get("roster", [])}
    decision = parse_replan(reply, members, batch)
    batch["replan_run"] = None
    if decision["action"] == "retry":
        item = _task(batch, decision["task"])
        member = store.member(decision["member"])
        if not member or not member["attached"]:
            raise ValueError("执行者已离开房间")
        _prepare_retry(store, room, root, batch, item, member, decision["reason"] or item.get("error"))
        store._message(room, "房间", "notice",
                       f"负责人安排重试第 {item['no']} 项任务，执行者 {member['label']}。", root)
        _save(store, root, plan_data, batch)
        _dispatch_ready(store, room, root, plan_data, batch)
        _finalize(store, room, root, plan_data, batch)
        return
    if decision["action"] == "remedy":
        _append_remedies(store, room, root, plan_data, batch, decision["tasks"])
        store._message(room, "房间", "notice",
                       f"负责人追加了 {len(decision['tasks'])} 项补救任务。", root)
        _save(store, root, plan_data, batch)
        _dispatch_ready(store, room, root, plan_data, batch)
        _finalize(store, room, root, plan_data, batch)
        return
    reason = decision["reason"] or "负责人决定结束本计划。"
    _close(store, room, root, plan_data, batch, "负责人决定结束本计划，不再恢复。" + reason)


def _prepare_retry(store, room, root, batch, item, member, reason):
    item.setdefault("attempt_history", []).append({
        "run": item.get("run"), "member": item["label"], "reason": reason or "手动改派",
    })
    # Keep the dialogue across a retry/reassignment.  The round cap is per task,
    # so assigning somebody else must not hand out another three questions.
    rounds = _dialogue(item)
    for record in rounds:
        if not (record.get("answer_run") or record.get("answer")) and not record.get("aborted"):
            record["aborted"] = True
    message = store._message(room, "分派 → " + member["label"], "assignment", item["body"], root,
                             _snapshot(batch, item["no"], item["depends_on"]))
    item.update(state="pending", error=None, member=member["id"], label=member["label"],
                message=message, run=None, work_run=None, answer=None, consultation=None, check_run=None,
                consulted=bool(rounds), consultations=rounds,
                blocked=False, blocked_by=[])


def _append_remedies(store, room, root, plan_data, batch, entries):
    number = max((item["no"] for item in batch["tasks"]), default=0) + 1
    for entry in entries:
        message = store._message(
            room, "分派 → " + entry["member_label"], "assignment", entry["body"], root,
            _snapshot(batch, number, []),
        )
        batch["tasks"].append({
            "no": number, "member": entry["member"], "label": entry["member_label"],
            "body": entry["body"], "depends_on": [], "message": message,
            "run": None, "work_run": None, "state": "pending", "phase": "work",
            "consulted": False, "consultation": None, "answer": None,
            "consultations": [], "consultation_no": 0,
            "attempts": 0, "blocked": False, "blocked_by": [],
            "remedies": list(entry["remedies"]),
        })
        for target in entry["remedies"]:
            _task(batch, target)["remedy_task"] = number
        number += 1


def _close(store, room, root, plan_data, batch, reason):
    """Explicitly end a batch without starting any new work."""
    batch.update(finished=True, recovery_off=True, replan_run=None)
    for item in batch["tasks"]:
        active = store.run(item.get("run")) if item.get("run") else None
        if active and active["state"] == "queued":
            store.db.execute("UPDATE runs SET state='interrupted',error=? WHERE id=?",
                             ("计划已结束。", active["id"]))
            item.update(state="interrupted", error="计划已结束。")
        if item.get("blocked"):
            item.update(state="skipped", blocked=False, blocked_by=[])
        elif item["state"] == "pending":
            item.update(state="cancelled", error="计划已结束")
    store._message(room, "房间", "notice", reason, root)
    _save(store, root, plan_data, batch)


def _advance_report(store, run, task, meta):
    room = run["room"]
    root, plan_data, batch = _load(store, meta)
    if batch.get("report_run") != run["id"]:
        return  # late result from a superseded report round
    batch["report_run"] = None
    if run["state"] != "completed":
        batch["finished"] = True
        _save(store, root, plan_data, batch)
        store._message(room, "房间", "notice", "负责人未能完成验收汇报。", root)
        return
    batch["finished"] = True
    _save(store, root, plan_data, batch)
    verdict = meta.get("verdict")
    summary = ("验收通过，负责人已向用户汇报。" if verdict == "【验收通过】"
               else "负责人已汇报验收结果。")
    store._message(room, "房间", "notice", summary, root)


def _advance_acceptance(store, run, task, meta):
    room = run["room"]
    root, plan_data, batch = _load(store, meta)
    if batch.get("finished") or batch.get("report_run") or batch.get("acceptance_run") != run["id"]:
        return
    if run["state"] != "completed":
        batch["finished"] = True
        _save(store, root, plan_data, batch)
        store._message(room, "房间", "notice", "负责人任务中断，未完成验收。", root)
        return
    reply = store.message(run["reply"])["body"].strip()
    verdict = reply.splitlines()[-1].strip() if reply else ""
    if verdict == "【验收通过】":
        _queue_report(store, room, root, plan_data, batch, run, verdict)
        return
    if (not batch.get("retry") and verdict == "【未通过】" and not store.one(
            "SELECT id FROM messages WHERE room=? AND kind IN ('user','plan') AND id>?",
            room, root)):
        previous = []
        for item in batch["tasks"]:
            # Carry every round of a multi-round consultation into the revision
            # batch, so the acceptance evidence is not limited to the last run.
            for record in consultations(item):
                for key in ("source_run", "answer_run", "continuation_run"):
                    ident = record.get(key)
                    if ident and ident not in previous:
                        previous.append(ident)
            for ident in (item.get("work_run"), item.get("check_run"), item.get("run")):
                if ident and ident not in previous:
                    previous.append(ident)
        feedback = reply[:3000]
        items = [{"member": item["member"], "member_label": item["label"],
                  "body": item["body"] + "\n验收意见（只修订自己负责的部分）：" + feedback,
                  "depends_on": list(item["depends_on"])} for item in batch["tasks"]]
        start_batch(store, room, root, items, batch["reviewer"], batch["criteria"],
                    retry=True, previous=previous, feedback=reply,
                    round_no=batch.get("round", 1) + 1)
        return
    _queue_report(store, room, root, plan_data, batch, run, verdict)


def _queue_report(store, room, root, plan_data, batch, run, verdict):
    accepted = verdict == "【验收通过】"
    owner = store.plan_leader(root)
    recognized = verdict if verdict in ("【验收通过】", "【未通过】") else "验收未给出明确结论"
    note = "验收通过" if accepted else "未确认验收通过"
    batch["review_verdict"] = recognized
    if not owner or not owner["attached"] or owner["id"] == run["member"]:
        batch["finished"] = True
        _save(store, root, plan_data, batch)
        summary = (note + "，负责人任务已结束。" if accepted
                   else "未确认验收通过，自动分派已结束，请查看验收意见。")
        store._message(room, "房间", "notice", summary, root)
        return
    detail = _snapshot(batch, None, [])
    detail.update(verdict=recognized, acceptance_run=run["id"])
    message = store._message(room, "汇报", "report",
                             f"{note}，交回负责人 {owner['label']} 向用户汇报。", root, detail)
    batch["report_run"] = store._queue(room, owner["id"], message)
    _save(store, root, plan_data, batch)


def _fail(store, room, root, plan_data, batch, item, reason, state="failed"):
    if item["state"] in FINAL:
        return
    if state == "interrupted":
        item["state"] = "interrupted"
        item["error"] = reason
        skipped = _skip_dependents(store, room, root, batch)
        suffix = f"，已跳过 {len(skipped)} 项下游任务" if skipped else ""
        store._message(room, "房间", "notice",
                       f"第 {item['no']} 项任务未完成（{reason}）{suffix}。", root)
        _finalize(store, room, root, plan_data, batch)
        return
    item["state"] = "failed"
    item["error"] = reason
    blocked = _block_dependents(store, room, root, batch, [item["no"]])
    suffix = f"，已阻塞 {len(blocked)} 项下游任务" if blocked else ""
    store._message(room, "房间", "notice",
                   f"第 {item['no']} 项任务未完成（{reason}）{suffix}，暂未进入验收，等待负责人改派。",
                   root)
    _finalize(store, room, root, plan_data, batch)


def failure(store, run, task, meta):
    """Called after an advance error so downstream tasks never stay pending."""
    try:
        root, plan_data, batch = _load(store, meta)
    except ValueError:
        return
    kind = task["kind"]
    if kind in ("replan", "report"):
        current = store.run(run["id"]) or run
        handle = "replan_run" if kind == "replan" else "report_run"
        if batch.get(handle) != run["id"]:
            return
        batch[handle] = None
        if kind == "report":
            batch["finished"] = True
            _save(store, root, plan_data, batch)
            store._message(run["room"], "房间", "notice", "负责人未能完成验收汇报。", root)
            return
        _close(store, run["room"], root, plan_data, batch,
               current.get("error") or "负责人改派没有给出有效决定，自动恢复已结束。")
        return
    item = _task(batch, meta.get("task_no"))
    if item is None or item.get("run") != run["id"]:
        return
    current = store.run(run["id"]) or run
    _fail(store, run["room"], root, plan_data, batch, item,
          current.get("error") or "任务未完成", current.get("state"))


def recover(store, paused_rooms=()):
    with store.db:
        return _recover(store, paused_rooms)


def _recover(store, paused_rooms):
    """Schedule one read-only replan for each plan with failed work.

    The scan is deliberately idempotent: every plan stores the id of its current
    replan run, and both the scan and the advance handler verify that id so a
    late result from an older round can never act on the current batch.
    """
    changed = set()
    rows = store.rows("""SELECT m.id AS root, m.room, m.meta FROM messages m
        JOIN rooms r ON r.id=m.room WHERE m.kind='plan' AND r.archived=0
        AND CASE WHEN json_valid(m.meta) THEN
            json_type(m.meta, '$.batch.tasks')='array'
            AND coalesce(json_extract(m.meta, '$.batch.finished'),0)=0
            AND coalesce(json_extract(m.meta, '$.batch.recovery_off'),0)=0 ELSE 0 END
        ORDER BY m.id DESC""")
    for row in rows:
        root = row["root"]
        room = row["room"]
        if room in paused_rooms:
            continue
        try:
            plan_data = json.loads(row["meta"])
        except ValueError:
            continue
        batch = plan_data.get("batch")
        if not isinstance(batch, dict) or not isinstance(batch.get("tasks"), list):
            continue
        if batch.get("finished") or batch.get("recovery_off"):
            continue
        failed = [item for item in batch["tasks"] if _recoverable(batch, item)]
        if not failed:
            continue
        handle = batch.get("replan_run")
        if handle:
            active = store.run(handle)
            if active and active["state"] in ("queued", "running"):
                continue
            batch["replan_run"] = None
        if batch.get("recoveries", 0) >= MAX_RECOVERIES:
            _close(store, room, root, plan_data, batch, "自动恢复已达上限，未进入验收。")
            changed.add(room)
            continue
        if store.one("SELECT id FROM messages WHERE room=? AND kind IN ('user','plan') AND id>?",
                     room, root):
            _close(store, room, root, plan_data, batch, "用户已发起新请求，自动恢复已结束。")
            changed.add(room)
            continue
        owner = store.plan_leader(root)
        if not owner or not owner["attached"]:
            _close(store, room, root, plan_data, batch, "负责人已不在房间，自动恢复已结束。")
            changed.add(room)
            continue
        _schedule_replan(store, room, root, plan_data, batch, failed, owner)
        changed.add(room)
    return changed


def stop_open_plans(store, room=None):
    rows = store.rows("""SELECT id,room,meta FROM messages WHERE kind='plan'
        AND (? IS NULL OR room=?) AND CASE WHEN json_valid(meta) THEN
        json_type(meta,'$.batch.tasks')='array' AND coalesce(json_extract(meta,'$.batch.finished'),0)=0
        ELSE 0 END""", (room, room))
    for row in rows:
        data = json.loads(row["meta"])
        _close(store, row["room"], row["id"], data, data["batch"],
               "负责人任务已停止，保留已完成的结果。")


def _schedule_replan(store, room, root, plan_data, batch, failed, owner):
    batch["recoveries"] = batch.get("recoveries", 0) + 1
    detail = _snapshot(batch, None, [])
    detail.update({"failed": [item["no"] for item in failed],
                   "recoveries": batch["recoveries"]})
    numbers = "、".join(str(item["no"]) for item in failed)
    message = store._message(
        room, "协作", "replan",
        f"第 {numbers} 项任务未完成，交回负责人 {owner['label']} 决定重试、换人或追加补救。",
        root, detail,
    )
    batch["replan_run"] = store._queue(room, owner["id"], message)
    batch["finished"] = False
    _save(store, root, plan_data, batch)
    return message


def _halt(engine, store, run_id):
    """Stop one run without touching the rest of the room."""
    run = store.run(run_id)
    if not run or run["state"] not in ("queued", "running"):
        return False
    if engine is not None and run_id in engine.tasks:
        engine.tasks[run_id]["control"].cancel.set()
    else:
        store.db.execute("UPDATE runs SET state='interrupted',error=? WHERE id=?",
                         ("任务已取消。", run_id))
    return True


def _reopen_for_repair(batch, item, verifier=None, feedback=""):
    batch.update(finished=False, accepted=False, verifier_run=None, acceptance_run=None,
                 report_run=None, review_verdict=None, recovery_off=False)
    if verifier and verifier["state"] == "failed":
        batch["last_verification_failure"] = verifier["id"]
    if feedback:
        batch["last_acceptance_feedback"] = feedback
    downstream = {item["no"]}
    while True:
        expanded = downstream | {task["no"] for task in batch["tasks"] if downstream.intersection(task["depends_on"])}
        if expanded == downstream:
            break
        downstream = expanded
    for task in batch["tasks"]:
        if task["no"] not in downstream:
            continue
        if task.get("run"):
            batch["previous"].append(task["run"])
        if task is not item:
            task.update(state="pending", run=None, work_run=None, check_run=None, error=None,
                        phase="work", blocked=False, blocked_by=[])


def manage(store, engine, root_id, task_no, action, member_id=None):
    """Manual retry/cancel used by the work bench.  Every rejection is ValueError."""
    if isinstance(root_id, bool) or not isinstance(root_id, int):
        raise ValueError("计划编号无效。")
    if isinstance(task_no, bool) or not isinstance(task_no, int):
        raise ValueError("任务序号无效。")
    if action not in ("retry", "cancel"):
        raise ValueError("操作必须是 retry 或 cancel。")
    plan = store.message(root_id)
    if not plan or plan["kind"] != "plan":
        raise ValueError("找不到对应的计划。")
    room = plan["room"]
    current = store.room(room)
    if not current or current["archived"]:
        raise ValueError("请打开使用中的会话。")
    plan_data = json.loads(plan["meta"])
    batch = plan_data.get("batch")
    if not isinstance(batch, dict) or not isinstance(batch.get("tasks"), list):
        raise ValueError("该计划还没有分工。")
    item = _task(batch, task_no)
    if item is None:
        raise ValueError("找不到对应的子任务。")
    verifier = store.run(batch.get("verifier_run")) if batch.get("verifier_run") else None
    acceptance = store.run(batch.get("acceptance_run")) if batch.get("acceptance_run") else None
    rejected = bool(batch.get("review_verdict") and batch.get("review_verdict") != "【验收通过】") or bool(
        acceptance and acceptance["state"] in ("failed", "interrupted"))
    repair = (action == "retry" and batch.get("finished") and plan_data.get("isolation")
              and ((verifier and verifier["state"] == "failed") or rejected)
              and item["state"] == "completed"
              and not plan_data.get("applied_commit"))
    if batch.get("finished") and not repair:
        raise ValueError("计划已结束。")
    if action == "retry":
        state = item["state"]
        if item.get("cancelled") or state == "cancelled" or (state == "completed" and not repair):
            raise ValueError("该任务已结束。")
        if state != "failed" and member_id is None and not repair:
            raise ValueError("重试需要当前任务失败，也可以选择其他成员改派。")
        if state == "failed" and not _recoverable(batch, item):
            raise ValueError("该任务已有补救分派。")
        if item.get("attempts", 0) >= MAX_ATTEMPTS:
            raise ValueError("该任务已达重试上限。")
        target = item["member"]
        if member_id is not None:
            member = store.member(member_id)
            if not member or member["room"] != room or not member["attached"]:
                raise ValueError("指定的成员不在房间中。")
            if member["id"] not in plan_data.get("roster", []):
                raise ValueError("只能改派给本计划的成员。")
            target = member["id"]
        member = store.member(target)
        if not member or not member["attached"]:
            raise ValueError("指定的成员已离开房间。")
        if not member or not member["attached"]:
            raise ValueError("执行者已离开房间。")
        if state != "failed" and target == item["member"] and not repair:
            raise ValueError("改派请选择另一位成员。")
        old_run = item.get("run")
        replan = batch.get("replan_run")
        batch["replan_run"] = None
        reason = item.get("error")
        if repair:
            feedback = ""
            if rejected and acceptance:
                reply_msg = store.message(acceptance["reply"]) if acceptance.get("reply") else None
                feedback = (reply_msg["body"].strip() if reply_msg else "") or (acceptance.get("error") or "")
            _reopen_for_repair(batch, item, verifier, feedback)
            reason = (verifier.get("error") if verifier and verifier["state"] == "failed" else None) or (
                batch.get("review_verdict") or "验收未通过")
        _prepare_retry(store, room, root_id, batch, item, member, reason)
        _save(store, root_id, plan_data, batch)
        if replan:
            _halt(engine, store, replan)
        if old_run:
            _halt(engine, store, old_run)
        store._message(room, "房间", "notice",
                       f"第 {item['no']} 项任务重试，执行者 {member['label']}。", root_id)
        _dispatch_ready(store, room, root_id, plan_data, batch)
        _finalize(store, room, root_id, plan_data, batch)
        return {"root": root_id, "task": task_no, "state": item["state"]}
    if item["state"] in ("completed", "cancelled"):
        raise ValueError("该任务已结束。")
    handle = batch.get("replan_run")
    if handle:
        batch["replan_run"] = None
        _save(store, root_id, plan_data, batch)
        _halt(engine, store, handle)
    run = item.get("run")
    item.update(state="cancelled", cancelled=True, error="任务已取消。",
                blocked=False, blocked_by=[])
    _save(store, root_id, plan_data, batch)
    _cancel_dependents(store, room, root_id, batch, [task_no])
    _save(store, root_id, plan_data, batch)
    if run:
        _halt(engine, store, run)
    store._message(room, "房间", "notice", f"第 {task_no} 项任务已取消。", root_id)
    _finalize(store, room, root_id, plan_data, batch)
    return {"root": root_id, "task": task_no, "state": "cancelled"}
