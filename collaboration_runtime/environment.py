"""Verified host dependency waits, distinct from human questions and approvals."""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time

from .workflow import iso


logger = logging.getLogger(__name__)
TOOLS = frozenset({"read_file", "create_file", "update_file", "apply_patch", "delete_file",
                   "run_command", "run_validation", "verify_package", "publish_artifact"})
ACTIONS = {
    "model_context": "任务所需信息超出了模型容量。请核对 llm.toml 的窗口设置，或选择容量更大的模型并重启工作台。",
    "docker": "暂时连不上 Docker。请启动 Docker Desktop，确认容器引擎可以运行。",
    "docker_cli": "工作台未能调用 Docker。请检查 Docker 是否安装并可在本机运行。",
    "sandbox_image": "沙箱镜像不可用。请在本机检查并准备工作台配置的沙箱镜像。",
    "browser_image": "浏览器测试镜像不可用。请检查并准备工作台配置的浏览器镜像。",
}
RECHECK = 15
WAIT_LIMIT = 30 * 60


class EnvironmentWaits:
    def __init__(self, runtime):
        self.runtime = runtime
        self.db = runtime.db
        self._lock = asyncio.Lock()
        self._healthy_until = {}
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS environment_waits (
                turn_id TEXT NOT NULL REFERENCES turns(id),
                generation INTEGER NOT NULL,
                team_id TEXT NOT NULL,
                dependency TEXT NOT NULL,
                browser INTEGER NOT NULL,
                started_at REAL NOT NULL,
                deadline REAL NOT NULL,
                confirmed_at REAL,
                ended_at REAL,
                outcome TEXT,
                PRIMARY KEY(turn_id,generation)
            );
            CREATE INDEX IF NOT EXISTS environment_open ON environment_waits(team_id,dependency)
                WHERE ended_at IS NULL;
        """)

    async def _probe(self, browser, *, force=False):
        async with self._lock:
            if not force and time.monotonic() < self._healthy_until.get(browser, 0):
                return None
            probe = getattr(self.runtime.sandbox, "probe_environment", None)
            if not probe:
                return "docker_cli"
            problem = await asyncio.to_thread(probe, browser=browser)
            if problem is None:
                self._healthy_until[browser] = time.monotonic() + 10
            else:
                self._healthy_until.clear()
            return problem

    async def preflight(self, turn, step, position, call):
        """Only pause a command we know has not been attempted, before start_tool."""
        name = call["function"]["name"]
        if (name not in TOOLS or not hasattr(self.runtime.sandbox, "probe_environment")
                or self.runtime.journal.receipt(turn.id, step, position)
                or not self.db.execute("SELECT 1 FROM work_recovery WHERE turn_id=? AND state='running'",
                                       (turn.id,)).fetchone()):
            return None
        browser = False
        if name in {"run_validation", "verify_package"}:
            try:
                args = json.loads(call["function"]["arguments"])
            except (ValueError, TypeError):
                return None
            browser = isinstance(args, dict) and args.get("browser") is True
        problem = await self._probe(browser)
        return (problem, browser) if problem in ACTIONS else None

    def pause(self, turn, problem, browser):
        work = self.runtime.recovery.scheduled(turn.id)
        now = time.time()
        self.db.execute("INSERT INTO environment_waits VALUES (?,?,?,?,?,?,?,NULL,NULL,NULL)",
                        (turn.id, turn.generation, work["team_id"], problem, int(browser), now, now + WAIT_LIMIT))
        self.runtime._write_finish(turn.id, "waiting_environment")
        self.runtime.recovery._set(turn.id, "waiting_environment", "checking_environment", next_at=now + 3)

    def _context_settings(self):
        identity = getattr(self.runtime.model, "identity", {})
        return {"mode": identity.get("mode"), "model": identity.get("model"),
                "input_limit_tokens": self.runtime.context_policy.limit}

    def hold_context(self, turn_id):
        """Only a failed, fully committed decision may wait for a larger route."""
        recovery = self.runtime.recovery
        if not recovery.context_blocked(turn_id) or self.db.execute(
                "SELECT 1 FROM environment_waits WHERE turn_id=? AND dependency='model_context'", (turn_id,)).fetchone():
            return False
        work = recovery.scheduled(turn_id)
        checkpoint = self.runtime.journal.checkpoint(turn_id)
        if (not work or work["delivery_status"] != "failed" or
                not recovery.current(work, json.loads(checkpoint["history"][0]["content"]))):
            return False
        now = time.time()
        self.db.execute("INSERT INTO environment_waits VALUES (?,?,?,'model_context',0,?,?,?,NULL,NULL)",
                        (turn_id, checkpoint["generation"], work["team_id"], now, now + WAIT_LIMIT, now))
        self.db.execute("UPDATE turns SET status='waiting_environment' WHERE id=?", (turn_id,))
        self.db.execute("""UPDATE message_deliveries SET status='waiting_environment'
            WHERE event_id=? AND session_id=? AND purpose=?""", (work["event_id"], work["role"], work["purpose"]))
        self.runtime._event(turn_id, "model.context_wait", **self._context_settings())
        self.runtime._event(turn_id, "environment.requested", dependency="model_context", occurred_at=iso(now))
        self.runtime._event(turn_id, "turn.waiting_environment")
        recovery._set(turn_id, "waiting_environment", "waiting_environment", next_at=now + RECHECK)
        return True

    def _context_problem(self, turn_id):
        previous = self.db.execute("""SELECT payload FROM events WHERE turn_id=? AND type='model.context_wait'
                                      ORDER BY seq DESC LIMIT 1""", (turn_id,)).fetchone()
        if previous:
            previous = json.loads(previous[0])
            current = self._context_settings()
            if (current["input_limit_tokens"] > previous["input_limit_tokens"]
                    or any(current[k] != previous[k] for k in ("mode", "model"))):
                return None
        return "model_context"

    def requests(self, team_id):
        return [
            {"dependency": r["dependency"], "action": ACTIONS[r["dependency"]],
             "affected": r["affected"], "next_check_at": iso(r["due"]), "expires_at": iso(r["expires"]),
             "condition": ("检测到可用输入容量增加或模型切换后，系统会从原进度自动继续。"
                           if r["dependency"] == "model_context" else
                           "系统会定期复检，环境可用后自动继续，其他工作照常进行。")}
            for r in self.db.execute("""SELECT e.dependency,COUNT(*) AS affected,
                MIN(r.next_at) AS due,MIN(e.deadline) AS expires FROM environment_waits e
                JOIN work_recovery r USING(turn_id,generation)
                WHERE e.team_id=? AND r.state='waiting_environment'
                    AND e.confirmed_at IS NOT NULL AND e.ended_at IS NULL
                GROUP BY e.dependency ORDER BY MIN(e.started_at)""", (team_id,))]

    def end(self, turn_id, outcome):
        self.db.execute("UPDATE environment_waits SET ended_at=?,outcome=? WHERE turn_id=? AND ended_at IS NULL",
                        (time.time(), outcome, turn_id))

    def _resolve(self, row, problem):
        turn_id, now = row["turn_id"], time.time()
        recovery = self.runtime.recovery
        work = recovery.scheduled(turn_id)
        if (not work or work["delivery_status"] != "waiting_environment"
                or not self.runtime.journal.current(turn_id, row["generation"])):
            return
        checkpoint = self.runtime.journal.checkpoint(turn_id)
        payload = json.loads(checkpoint["history"][0]["content"])
        current = recovery.current(work, payload)
        if not current or now >= row["deadline"]:
            expired = now >= row["deadline"] and current
            self.end(turn_id, "expired" if expired else "superseded")
            self.db.execute("UPDATE turns SET status='interrupted' WHERE id=?", (turn_id,))
            self.db.execute("""UPDATE message_deliveries SET status='cancelled'
                            WHERE event_id=? AND session_id=? AND purpose=?""",
                            (work["event_id"], work["role"], work["purpose"]))
            if expired:
                replan = payload.get("work_purpose", work["purpose"]) == "task.replan"
                origin = recovery.handoffs.origin(payload) if replan else None
                recovery.handoffs.fail(turn_id, origin, allow_context_wait=False)
            else:
                recovery._set(turn_id, "finished", "superseded")
            return
        if not problem:
            self.end(turn_id, "restored")
            recovery.continue_checkpoint(turn_id, "environment_restored")
            return
        if not row["confirmed_at"] or problem != row["dependency"]:
            other = self.db.execute("""SELECT 1 FROM environment_waits WHERE team_id=? AND dependency=?
                AND confirmed_at IS NOT NULL AND ended_at IS NULL""", (row["team_id"], problem)).fetchone()
            if not other:
                self.runtime._event(turn_id, "environment.requested", dependency=problem, occurred_at=iso(now))
            self.db.execute("""UPDATE environment_waits SET dependency=?,confirmed_at=?
                WHERE turn_id=? AND generation=?""", (problem, now, turn_id, row["generation"]))
            recovery._set(turn_id, "waiting_environment", "waiting_environment",
                          next_at=min(now + RECHECK, row["deadline"]))
        else:
            self.db.execute("UPDATE work_recovery SET next_at=? WHERE turn_id=?",
                            (min(now + RECHECK, row["deadline"]), turn_id))

    async def recheck_due(self):
        rows = self.db.execute("""SELECT e.* FROM environment_waits e
            JOIN work_recovery r USING(turn_id,generation)
            WHERE r.state='waiting_environment' AND e.ended_at IS NULL AND r.next_at<=?""",
            (time.time(),)).fetchall()
        checks = {}
        for row in rows:
            if row["dependency"] == "model_context":
                with self.db:
                    self.db.execute("BEGIN IMMEDIATE")
                    self._resolve(row, self._context_problem(row["turn_id"]))
                continue
            browser = bool(row["browser"])
            if browser not in checks:
                checks[browser] = await self._probe(browser, force=True)
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                self._resolve(row, checks[browser])

    async def run(self):
        while not self.runtime.closing:
            try:
                await self.recheck_due()
            except (sqlite3.Error, OSError):
                logger.exception("Unable to refresh environment waits")
            await asyncio.sleep(1)
