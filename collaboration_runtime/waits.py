"""Reconcile a committed human/approval wait even if its model turn stopped mid-tool."""
import json


def _committed_wait(runtime, row):
    db = runtime.db
    question = db.execute("""
        SELECT r.request_id, r.receipt, q.closed_at FROM human_questions q
        JOIN collaboration_requests r ON r.team_id=? AND r.actor_id=q.asker_id AND r.operation='ask_human'
            AND json_extract(r.receipt, '$.question.question_id')=q.question_id
        WHERE q.work_event_id=? AND q.session_id=? AND q.work_purpose=?
        ORDER BY q.rowid DESC LIMIT 1
    """, (row["team_id"], row["event_id"], row["session_id"], row["purpose"])).fetchone()
    if question:
        return ("waiting_human", "ask_human", question["request_id"], json.loads(question["receipt"]),
                bool(question["closed_at"]))
    if runtime.git_approvals is not None:
        action = db.execute("""SELECT * FROM git_actions WHERE turn_id=? AND session_id=? AND team_id=?
                               ORDER BY rowid DESC LIMIT 1""",
                            (row["turn_id"], row["session_id"], row["team_id"])).fetchone()
        if action:
            return ("waiting_approval", "request_push", action["request_id"],
                    {**runtime.git_approvals._view(action), "pause": True}, action["status"] == "superseded")
    return None


def repair_waits(runtime):
    """An existing domain receipt is conclusive. Never re-issue the tool or the answer."""
    db = runtime.db
    rows = db.execute("""
        SELECT s.*, d.status AS delivery_status, m.team_id FROM scheduled_turns s
        JOIN turns t ON t.id=s.turn_id JOIN message_deliveries d USING(event_id,session_id,purpose)
        JOIN team_messages m ON m.id=d.message_id
        WHERE t.status IN ('running','recoverable') AND d.status IN ('blocked','resolved','cancelled')
    """).fetchall()
    for row in rows:
        if row["session_id"] in runtime.active:
            continue
        turn_id = row["turn_id"]
        fact = _committed_wait(runtime, row)
        if not fact:
            # Do not infer a decision or rerun a tool from a delivery status.
            runtime._write_finish(turn_id, "needs_reconciliation", error="Waiting work requires verification")
            continue
        status, name, request_id, result, closed = fact
        for call in db.execute("""SELECT * FROM execution_receipts
                WHERE turn_id=? AND name=? AND state='started'""", (turn_id, name)).fetchall():
            arguments = json.loads(json.loads(call["arguments"]))
            if arguments.get("request_id") != request_id:
                continue
            receipt = {"ok": True, "result": result}
            if runtime.journal.complete_tool(turn_id, call["generation"], call["step"], call["position"], receipt):
                runtime._event(turn_id, "tool.completed", generation=call["generation"], name=name,
                               tool_call_id=call["call_id"], result=receipt, recovered=True)
        # Avoid persisting an incomplete assistant/tool pair in subsequent model history.
        if closed or row["delivery_status"] == "cancelled":
            runtime._write_finish(turn_id, "interrupted", error="Waiting work has closed")
        else:
            runtime._write_finish(turn_id, status)
