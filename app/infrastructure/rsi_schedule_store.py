"""单机 RSI 调度账本。独立的 SQLite 写锁随进程退出释放，长实验不锁住状态查询。"""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.domain.learning import canonical, digest
from app.domain.meta_optimization import BLOCKED, REASONS

SHANGHAI = timezone(timedelta(hours=8))
CYCLE_WINDOW = 64
SCHEMA = """
CREATE TABLE IF NOT EXISTS control(
    id INTEGER PRIMARY KEY CHECK(id=1), paused INTEGER NOT NULL DEFAULT 0, scan TEXT
);
INSERT OR IGNORE INTO control(id) VALUES(1);
CREATE TABLE IF NOT EXISTS jobs(
    id TEXT PRIMARY KEY, source TEXT NOT NULL, plan TEXT NOT NULL, failures INTEGER NOT NULL,
    status TEXT NOT NULL, updated INTEGER NOT NULL, attempt INTEGER NOT NULL DEFAULT 0,
    run TEXT, decision TEXT
);
CREATE TABLE IF NOT EXISTS attempts(
    job TEXT NOT NULL, number INTEGER NOT NULL, output TEXT UNIQUE NOT NULL,
    day TEXT NOT NULL, uses_model INTEGER NOT NULL, started INTEGER NOT NULL,
    finished INTEGER, status TEXT NOT NULL, reason TEXT,
    PRIMARY KEY(job,number)
);
CREATE TABLE IF NOT EXISTS cycles(
    id INTEGER PRIMARY KEY, finished INTEGER NOT NULL, status TEXT NOT NULL, elapsed_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_pending ON jobs(status,updated);
CREATE INDEX IF NOT EXISTS attempts_daily ON attempts(day,uses_model);
"""


def today():
    return datetime.now(SHANGHAI).date().isoformat()


def stamp():
    return int(time.time() * 1000)


class ScheduleStore:
    def __init__(self, data_dir):
        self.path = Path(data_dir)/"rsi_schedule.db"

    @contextmanager
    def _write(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    def initialize(self):
        with self._write() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def exclusive(self):
        self.initialize()
        # 单独的锁库仅用于领取到执行结束的互斥，不依赖定时续约或 PID。
        with closing(sqlite3.connect(self.path.with_suffix(".lock"), timeout=0)) as lock:
            try:
                lock.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                    raise
                yield False
                return
            yield True

    def pause(self, paused):
        self.initialize()
        with self._write() as db:
            db.execute("UPDATE control SET paused=?", (paused,))

    def paused(self):
        with self._write() as db:
            return bool(db.execute("SELECT paused FROM control").fetchone()[0])

    def retry(self, job):
        self.initialize()
        with self._write() as db:
            changed = db.execute("UPDATE jobs SET status='waiting',updated=? WHERE id=? AND status='failed'",
                                 (stamp(), job))
            if not changed.rowcount:
                raise ValueError("只能重新排队失败或中断的任务")

    def interrupted(self):
        with self._write() as db:
            return [dict(row) for row in db.execute(
                "SELECT j.*,a.output FROM jobs j JOIN attempts a ON a.job=j.id AND a.number=j.attempt "
                "WHERE j.status='running'")]

    def scan(self, items, stats):
        with self._write() as db:
            # 暂停、变更策略或移走输入不能偷偷消耗旧队列。相同输入恢复后才重新参与。
            queued = {row[0] for row in db.execute("SELECT id FROM jobs WHERE status='queued'")}
            db.executemany("UPDATE jobs SET status='waiting' WHERE id=?", ((k,) for k in queued-items.keys()))
            for key, item in items.items():
                if key in queued:
                    continue
                db.execute("""INSERT INTO jobs(id,source,plan,failures,status,updated)
                    VALUES(?,?,?,?,'queued',?) ON CONFLICT(id) DO UPDATE SET status='queued'
                    WHERE jobs.status='waiting'""",
                           (key, item["source"], canonical(item["plan"]), item["failures"], stamp()))
            db.execute("UPDATE control SET scan=?", (canonical({**stats, "at": stamp()}),))

    def claim(self, daily_limit, *, group=None):
        with self._write() as db:
            if db.execute("SELECT paused FROM control").fetchone()[0]:
                return "paused", None
            row = db.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY updated,rowid LIMIT 1").fetchone()
            if not row:
                return "idle", None
            plan = json.loads(row["plan"])
            uses_model = bool(plan["evaluate"] or plan["with_model"])
            day = today()
            if uses_model and db.execute("SELECT COUNT(*) FROM attempts WHERE day=? AND uses_model=1",
                                         (day,)).fetchone()[0] >= daily_limit:
                return "daily_limit", None
            job, number = row["id"], row["attempt"] + 1
            output = job[:16] + "-" + str(number) + "-" + uuid.uuid4().hex[:10]
            if group:
                output = (Path(group)/output).as_posix()
            db.execute("INSERT INTO attempts(job,number,output,day,uses_model,started,status) "
                       "VALUES(?,?,?,?,?,?,'running')", (job, number, output, day, uses_model, stamp()))
            db.execute("UPDATE jobs SET status='running',attempt=?,updated=? WHERE id=?", (number, stamp(), job))
            return "running", {**dict(row), "attempt": number, "output": output}

    def finish(self, job, *, run=None, decision=None, error=None):
        status = "failed" if error else "blocked" if decision in BLOCKED else "completed"
        args = (job["id"], job["attempt"])
        with self._write() as db:
            changed = db.execute("UPDATE jobs SET status=?,updated=?,run=?,decision=? "
                                 "WHERE id=? AND attempt=? AND status='running'",
                                 (status, stamp(), run, decision, *args))
            if not changed.rowcount:
                raise ValueError("任务状态已变更")
            db.execute("UPDATE attempts SET status=?,finished=?,reason=? WHERE job=? AND number=?",
                       (status, stamp(), error or decision, *args))
        return {"status": status, "job": job["id"], "decision": decision, "run": run, "error": error}

    def record_cycle(self, status, elapsed_ms):
        with self._write() as db:
            cursor = db.execute("INSERT INTO cycles(finished,status,elapsed_ms) VALUES(?,?,?)",
                                (stamp(), status, elapsed_ms))
            db.execute("DELETE FROM cycles WHERE id<=?", (cursor.lastrowid-CYCLE_WINDOW,))

    @staticmethod
    def _health(db):
        # 兼容首次升级前的只读查询。只统计实际获得调度锁的周期，不推断进程在线。
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cycles'").fetchone():
            return None
        rows = db.execute("SELECT * FROM cycles ORDER BY id DESC LIMIT ?", (CYCLE_WINDOW,)).fetchall()
        if not rows:
            return None
        timings = sorted(row["elapsed_ms"] for row in rows)
        states = [row["status"] for row in rows]
        return {"samples": len(rows), "lastAt": rows[0]["finished"], "last": states[0],
                "p95Ms": timings[(95*len(rows)-1)//100], "peakMs": timings[-1],
                "scanErrors": states.count("scan_error"), "cancelled": states.count("cancelled"),
                "reconciled": states.count("recovered"), "limited": states.count("daily_limit")}

    def status(self, *, verified=None):
        if not self.path.is_file():
            return None
        with closing(sqlite3.connect(self.path.resolve().as_uri()+"?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            control = db.execute("SELECT * FROM control").fetchone()
            counts = dict(db.execute("SELECT status,COUNT(*) FROM jobs GROUP BY status"))
            used = db.execute("SELECT COUNT(*) FROM attempts WHERE day=? AND uses_model=1", (today(),)).fetchone()[0]
            rows = db.execute("""SELECT j.*,a.reason FROM jobs j LEFT JOIN attempts a
                ON a.job=j.id AND a.number=j.attempt
                ORDER BY j.status='running' DESC,j.updated DESC,j.rowid DESC LIMIT 30""")
            jobs = []
            for row in rows:
                plan = json.loads(row["plan"])
                label = REASONS[row["decision"]][0] if row["decision"] else None
                jobs.append({"id": row["id"], "source": row["source"], "status": row["status"],
                             "updated": row["updated"], "failures": row["failures"], "attempt": row["attempt"],
                             "profile": plan["evaluate"] or "offline", "withModel": plan["with_model"],
                             "run": row["run"], "label": label,
                             "error": row["reason"] if row["status"] == "failed" else None})
                if verified is not None and row["status"] in {"completed", "blocked"}:
                    # 历史任务状态并不保证当前仍能重放。仅关联来源、计划及结论一致的运行。
                    run = verified.get(row["run"])
                    if not run:
                        jobs[-1]["evidence"] = "unverified"
                    elif (row["id"] == digest([row["source"], plan]) == run["task"]
                          and row["source"] == run["source"] and row["decision"] == run["decision"]):
                        jobs[-1]["evidence"] = "linked"
                    else:
                        jobs[-1].update(evidence="conflict", run=None)
            return {"paused": bool(control["paused"]), "scan": json.loads(control["scan"] or "null"),
                    "counts": counts, "modelJobsToday": used, "jobs": jobs, "health": self._health(db)}
