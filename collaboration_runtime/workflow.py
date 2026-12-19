"""A safe, role-aware view of execution. No tool payloads, provider errors, or private text."""
from collections import defaultdict
from datetime import datetime, timezone
import json
import time

from .journal import WORK_TURNS
from .local_auth import OPERATOR_ID, Principal


def iso(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat() if at is not None else None


DETAIL = {
    "started": "正在处理任务。",
    "queued": "已保存进度，等待执行。",
    "unfinished": "本阶段尚未交付，系统将接续处理。",
    "waiting_human": "正在等待你回答问题。",
    "waiting_approval": "正在等待你决定是否授权。",
    "checking_environment": "运行环境暂不可用，系统正在自动复检。",
    "waiting_environment": "正在等待环境恢复，系统将自动复检并继续。",
    "environment_restored": "运行环境已恢复，将从原进度继续。",
    "waiting_dependencies": "上游成果通过验收后，下游会自动开始。",
    "uncertain": "操作结果需要核对，系统已暂停重复执行。",
    "transient": "请求暂时中断，已保存进度，系统将自动继续。",
    "incomplete": "审核尚未完成，系统将安排原审核人继续。",
    "resuming": "已从上次进度继续。",
    "blocked": "自动恢复已暂停，已保留现有成果。需要维护人员检查。",
    "handoff": "已保留进度，负责人正在安排下一步。",
    "revision": "正在等待任务修订获得确认。",
    "exhausted": "本阶段自动恢复失败。系统将在 90 秒后复查剩余工作。若届时仍无法继续，将结束目标并保留运行记录和已有成果。",
    "finished": "本阶段已处理。",
    "superseded": "工作状态已变化，已跳过旧操作。",
    "publication": "已保存一个交付版本。",
    "verified": "已完成版本验证。",
    "checked_change": "已检查工作区改动。",
    "finding": "发现新的验证问题。",
    "transition": "已更新协作进度。",
    "reviewing": "审核人正在核对提交版本与验收条件。",
    "directed": "负责人已安排从原检查点继续。",
    "budget": "本目标已达到模型额度，等待你决定是否继续。",
    "checkpoint": "已保存检查点，等待继续执行。",
    "nudged": "任务尚未交付，已提醒成员继续执行。",
    "refocused": "已收窄本轮工作范围。",
    "stalled": "当前步骤缺少新进展，已暂停重复尝试。",
    "paused": "模型服务已暂停，进度已保存。",
}
PRIORITY = ("waiting_human", "waiting_approval", "waiting_environment", "blocked", "replanning", "retrying", "reviewing", "running", "queued",
            "waiting_dependencies")


def _live_activity(runtime, row):
    turn = runtime.active.get(row["session_id"])
    if not turn or turn.id != row["turn_id"] or turn.generation != row["generation"]:
        return None
    signal = turn.model_activity
    if not signal or signal["phase"] not in ("waiting", "reasoning", "answer", "tool"):
        return None
    return {"phase": signal["phase"], "started_at": iso(signal["started_at"]),
            "last_output_at": iso(signal["last_output_at"]),
            "idle_timeout_seconds": signal["idle_timeout_seconds"],
            "prolonged": time.time() - signal["started_at"] >= 240,
            "repetitive": bool(signal["repetitive"])}


def _projection(row, runtime=None):
    state, reason = row["state"], row["reason"]
    intent = json.loads(row["action_key"] or "[]")
    if reason in ("handoff", "revision"):
        state = "replanning"
    if state == "running" and intent and intent[1] == "review":
        state = reason = "reviewing"
    result = {"role_id": row["role_id"], "status": state, "detail": DETAIL[reason],
              "updated_at": iso(row["updated_at"]),
              "next_attempt_at": iso(row["next_at"]) if state in ("retrying", "waiting_environment") else None}
    if reason == "handoff" and row["next_at"]:
        result.update(expires_at=iso(row["next_at"]), detail="正在等负责人接手，5 分钟内无人领取将自动复核。")
    if runtime is not None:
        if (state in ("queued", "retrying", "replanning") and
                runtime.model_limits.paused(runtime.db, row["source_id"])):
            result.update(status="blocked", detail=DETAIL["budget"], next_attempt_at=None)
            result.pop("expires_at", None)
        elif getattr(runtime.model, "paused_reason", None) and state in ("running", "queued", "retrying", "reviewing"):
            result.update(status="blocked", detail=DETAIL["paused"], next_attempt_at=None)
        elif state in ("running", "reviewing") and (signal := _live_activity(runtime, row)):
            result["model_activity"] = signal
        if result["status"] in ("running", "reviewing", "retrying", "replanning"):
            fact = runtime.db.execute(f"""SELECT kind, occurred_at FROM work_evidence
                WHERE turn_id IN ({WORK_TURNS}) AND kind != 'edit'
                ORDER BY occurred_at DESC LIMIT 1""", {"turn": row["turn_id"]}).fetchone()
            if fact and fact["kind"] in DETAIL:
                result["last_progress"] = {"detail": DETAIL[fact["kind"]], "at": fact["occurred_at"]}
    return result


def task_execution(db, task, runtime=None):
    """Called only after task visibility is established. Never return raw events."""
    row = db.execute("""SELECT r.*,m.role_id FROM work_recovery r JOIN members m USING(session_id)
            JOIN team_goals g ON g.source_message_id=r.source_id AND g.team_id=m.team_id
            WHERE g.status='active' AND g.id=? AND r.state!='finished'
              AND json_extract(r.action_key,'$[1]') IN ('owner','review','recheck')
              AND json_extract(r.action_key,'$[2]')=? AND json_extract(r.action_key,'$[3]')=?
            ORDER BY r.updated_at DESC LIMIT 1""", (task["goal_id"], task["id"], task["revision"])).fetchone()
    return _projection(row, runtime) if row else None


def _records(db, source_id, team_id):
    result = []
    for row in db.execute("""SELECT m.role_id, e.type, e.payload FROM work_recovery r
        JOIN members m USING(session_id) JOIN events e ON e.turn_id=r.turn_id
        WHERE r.source_id=? AND m.team_id=? AND e.type IN ('work.transition','work.progress','work.stalled',
                                                            'work.narrowed','work.focused')
        ORDER BY e.seq DESC LIMIT 12""", (source_id, team_id)):
        data = json.loads(row["payload"])
        reason = {"work.stalled": "stalled", "work.narrowed": "refocused", "work.focused": "refocused"}.get(
            row["type"], data.get("reason", data.get("kind")))
        if reason in DETAIL:
            result.append({"at": data.get("occurred_at"), "role_id": row["role_id"],
                           "kind": reason, "detail": DETAIL[reason]})
    return result


def activity(runtime, team_id, members):
    db = runtime.db
    by_source = defaultdict(list)
    by_role = {m["role_id"]: m for m in members}
    for row in db.execute("""SELECT r.*, m.role_id FROM work_recovery r
            JOIN members m USING(session_id)
            LEFT JOIN goal_terminal_facts f ON f.source_message_id=r.source_id
            WHERE m.team_id=? AND f.source_message_id IS NULL AND r.state!='finished'
            ORDER BY r.updated_at DESC""", (team_id,)):
        projected = _projection(row, runtime)
        state = projected["status"]
        member = by_role[row["role_id"]]
        if member["status"] in ("idle", "paused", "retrying") and state in ("retrying", "blocked", "waiting_environment", "replanning"):
            member["status"] = state
        elif member["status"] == "paused" and state == "queued" and row["reason"] == "checkpoint":
            member["status"] = "queued"
        by_source[row["source_id"]].append(projected)

    result = {}
    for source, items in by_source.items():
        first = min(items, key=lambda i: (PRIORITY.index(i["status"]), "model_activity" not in i,
                                          i["next_attempt_at"] or ""))
        result[source] = {**first, "records": _records(db, source, team_id)}
    for row in db.execute("""SELECT id, source_message_id, created_at, status FROM team_goals
            WHERE team_id=? AND status IN ('queued','active')""", (team_id,)):
        source = row["source_message_id"]
        if row["status"] == "active":
            plan = runtime.collaboration.delegation.plan.view(team_id, row["id"], Principal(OPERATOR_ID))
            if plan:
                entry = result.setdefault(source, {
                    "status": "running", "detail": "正在协调交付计划。", "next_attempt_at": None,
                    "updated_at": row["created_at"], "records": _records(db, source, team_id),
                })
                entry["delivery_plan"] = [{k: v for k, v in i.items() if k != "task_id"} for i in plan]
                if not by_source.get(source) and any(i.get("status") == "waiting_dependencies" for i in plan):
                    entry.update(status="waiting_dependencies", detail=DETAIL["waiting_dependencies"])
        if source in result:
            continue
        status = None
        if row["status"] == "queued":
            status = "queued"
        else:
            service = runtime.collaboration.delegation
            tasks = [json.loads(r[0]) for r in db.execute("""SELECT v.data FROM delegation_tasks t
                JOIN delegation_revisions v ON v.task_id=t.id AND v.revision=t.revision
                WHERE t.goal_id=?""", (row["id"],))]
            if any(service.results.status(t) == "waiting_dependencies" for t in tasks):
                status = "waiting_dependencies"
        if status:
            result[source] = {"status": status, "detail": DETAIL[status], "next_attempt_at": None,
                              "updated_at": row["created_at"], "records": _records(db, source, team_id)}
    for row in db.execute("""SELECT DISTINCT r.source_id FROM work_recovery r
            JOIN members m USING(session_id)
            JOIN goal_terminal_facts f ON f.source_message_id=r.source_id
            WHERE m.team_id=?""", (team_id,)):
        records = _records(db, row["source_id"], team_id)
        if records:
            for record in records:
                record["detail"] = {
                    "started": "曾开始处理任务。",
                    "queued": "曾保存进度并等待执行。",
                    "transient": "曾发生请求中断，进度已保存。",
                    "unfinished": "该阶段曾未交付。",
                    "waiting_human": "曾等待答复。",
                    "waiting_approval": "曾等待授权。",
                    "waiting_dependencies": "曾等待上游成果。",
                    "incomplete": "审核曾未完成。",
                    "blocked": "自动恢复曾暂停。",
                    "retrying": "曾尝试恢复。",
                    "resuming": "曾从上次进度继续。",
                    "uncertain": "操作结果曾等待核对。",
                    "finished": "该阶段曾处理结束。",
                    "superseded": "曾跳过旧操作。",
                    "publication": "曾保存交付版本。",
                    "verified": "曾完成版本验证。",
                    "checked_change": "曾检查工作区改动。",
                    "finding": "曾发现验证问题。",
                    "transition": "曾更新协作进度。",
                    "reviewing": "曾审核提交版本。",
                    "directed": "负责人曾安排从原检查点继续。",
                    "budget": "曾等待模型额度决定。",
                    "checkpoint": "曾保存检查点并让出执行名额。",
                    "nudged": "系统曾提醒成员继续交付。",
                    "refocused": "曾收窄工作范围。",
                    "stalled": "曾暂停缺少进展的步骤。",
                    "paused": "模型服务曾暂停，进度已保存。",
                }.get(record["kind"], "曾记录运行状态变化。")
            result[row["source_id"]] = {"status": "finished", "detail": "历史运行记录。",
                                        "updated_at": None, "next_attempt_at": None, "records": records}
    return result
