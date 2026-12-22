"""共享灰度状态。SQLite 原子变更，按实际曝光版本结算，故障时不分配候选。"""
import asyncio
from contextlib import contextmanager
from dataclasses import dataclass
import math
import secrets
import sqlite3
import time

from app.application.harness.canary_inference import analyze
from app.infrastructure.latency_budget import LatencyPolicy
from app.application.harness.policy_canary import (
    MAX_AGE, MAX_TURNS, STEPS, approved_contract, cohort, compare,
)


class Conflict(ValueError):
    pass


@dataclass(frozen=True)
class Exposure:
    request: str
    revision: int
    arm: str
    cap: int | None


class CanaryStore:
    def __init__(self, path, experiment, contract, context, *, clock=time.time, slow_ms=LatencyPolicy.slow_ms):
        self.path, self.experiment, self.contract = path, experiment, contract
        self.context, self.clock = context, clock
        self.slow_ms = slow_ms
        with self._write() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS experiments(
                id TEXT PRIMARY KEY, contract TEXT NOT NULL, salt BLOB NOT NULL,
                revision INTEGER NOT NULL, phase TEXT NOT NULL, bps INTEGER NOT NULL,
                changed REAL NOT NULL, reason TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS turns(
                request TEXT PRIMARY KEY, experiment TEXT NOT NULL, revision INTEGER NOT NULL,
                subject TEXT NOT NULL, arm TEXT NOT NULL, status TEXT, elapsed REAL, tokens INTEGER,
                limited INTEGER, unsafe INTEGER)""")
            db.execute("CREATE INDEX IF NOT EXISTS stage ON turns(experiment,revision)")
            db.execute("""CREATE TABLE IF NOT EXISTS audit(
                experiment TEXT, revision INTEGER, phase TEXT, bps INTEGER, changed REAL, reason TEXT,
                actor TEXT, PRIMARY KEY(experiment, revision))""")
            db.execute("INSERT OR IGNORE INTO experiments VALUES (?,?,?,0,'draft',0,?,'created')",
                       (experiment, contract, secrets.token_bytes(32), clock()))
            self._state(db)

    @contextmanager
    def _write(self):
        db = sqlite3.connect(self.path, timeout=.25)
        db.row_factory = sqlite3.Row
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        finally:
            db.close()

    def _state(self, db):
        row = db.execute("SELECT * FROM experiments WHERE id=?", (self.experiment,)).fetchone()
        if row is None or row["contract"] != self.contract:
            raise Conflict("相同实验标识的策略或证据不一致")
        return row

    def _change(self, db, state, phase, bps, reason, actor="system"):
        version = state["revision"]+1
        at = self.clock()
        db.execute("UPDATE experiments SET revision=?,phase=?,bps=?,changed=?,reason=? WHERE id=?",
                   (version,phase,bps,at,reason,self.experiment))
        db.execute("INSERT INTO audit VALUES (?,?,?,?,?,?,?)",
                   (self.experiment,version,phase,bps,at,reason,actor))
        return self._state(db)

    def _rows(self, db, state):
        # 当前曝光表仅追加，结算原地更新。按插入顺序取首曝，不按响应先后筛选。
        return db.execute("""SELECT subject,arm,status,elapsed,tokens,limited FROM turns
            WHERE experiment=? AND revision=? ORDER BY rowid""",
            (self.experiment,state["revision"])).fetchall()

    def _stats(self, db, state):
        return compare(self._rows(db,state),state["bps"])

    def _expire(self, db, state):
        if state["phase"]=="running" and self.clock()-state["changed"] >= MAX_AGE:
            return self._change(db,state,"rolled_back",0,"expired")
        return state

    def action(self, version, action, actor):
        with self._write() as db:
            state = self._state(db)
            # 先在同一写事务落盘过期事件，再拒绝来自旧页面的操作，避免异常回滚保护记录。
            if self._expire(db, state)["revision"] == state["revision"]:
                return self._action(db, state, version, action, actor)
        raise Conflict("阶段已过期并回滚，请刷新")

    def _action(self, db, state, version, action, actor):
        if version != state["revision"]:
            raise Conflict("版本已变化")
        phase, bps = state["phase"],state["bps"]
        if action=="rollback" and phase in ("running","paused"):
            phase,bps = "rolled_back",0
        elif action=="pause" and phase=="running":
            phase = "paused"
        elif (action,phase) in (("start","draft"),("resume","paused")):
            if action == "resume":
                prior = db.execute("""SELECT revision,bps FROM audit WHERE experiment=? AND phase='running'
                    ORDER BY revision DESC LIMIT 1""", (self.experiment,)).fetchone()
                stats = self._stats(db,prior)
                if stats["trips"] or "pending" in stats["blocked"]:
                    raise Conflict("存在未结算请求或熔断信号")
            if db.execute("SELECT 1 FROM experiments WHERE phase='running' AND id<>?",
                          (self.experiment,)).fetchone():
                raise Conflict("已有其他运行中的实验")
            phase,bps = "running",bps or STEPS[0]
        elif action=="advance" and phase=="running" and bps in STEPS[:-1]:
            result = self._stats(db,state)
            if (result["blocked"] or result["trips"] or self.clock()-state["changed"] >= MAX_AGE):
                raise Conflict("样本不足或阶段门禁拦截")
            bps = STEPS[STEPS.index(bps)+1]
        else:
            raise Conflict("不允许的阶段变更")
        return self._change(db,state,phase,bps,action,actor)["revision"]

    def trip(self, reason):
        with self._write() as db:
            state = self._state(db)
            if state["phase"]=="running":
                self._change(db,state,"rolled_back",0,reason)

    def assign(self, buyer, cap):
        with self._write() as db:
            state = self._expire(db,self._state(db))
            if state["phase"] != "running":
                return None
            rev = state["revision"]
            count = db.execute("SELECT COUNT(*) FROM turns WHERE experiment=? AND revision=?",
                               (self.experiment,rev)).fetchone()[0]
            if count >= MAX_TURNS:
                self._change(db,state,"paused",state["bps"],"limit")
                return None
            key, bucket = cohort(state["salt"],self.experiment,buyer)
            arm = "B" if bucket < state["bps"] else "A"
            request = secrets.token_hex(16)
            db.execute("INSERT INTO turns(request,experiment,revision,subject,arm) VALUES(?,?,?,?,?)",
                       (request,self.experiment,rev,key,arm))
            return Exposure(request,rev,arm,cap if arm=="B" else None)

    def settle(self, exposure, summary, limited, unsafe):
        elapsed = summary["elapsed_ms"]
        status = summary["status"]
        if not math.isfinite(elapsed) or elapsed<0 or status not in ("success","degraded","error","cancelled"):
            raise ValueError("灰度指标无效")
        counts = [summary.get("input_tokens"),summary.get("output_tokens")]
        known = summary.get("usage_complete") is True and all(type(v) is int and 0 <= v <= 10**12 for v in counts)
        with self._write() as db:
            state = self._state(db)
            updated = db.execute("""UPDATE turns SET status=?,elapsed=?,tokens=?,limited=?,unsafe=?
                 WHERE request=? AND experiment=? AND revision=? AND arm=? AND status IS NULL""",
                 (status,elapsed,sum(counts) if known else None,int(limited),int(unsafe),
                  exposure.request,self.experiment,exposure.revision,exposure.arm))
            if not updated.rowcount:
                return
            reason = "safety" if unsafe else "usage_unknown" if not known and status!="cancelled" else None
            if not reason and exposure.arm=="B" and status=="error":
                reason = "candidate_error"
            if state["phase"]=="paused" and state["revision"]==exposure.revision+1 and reason:
                self._change(db,state,"rolled_back",0,reason)
                return
            if state["phase"]!="running" or state["revision"]!=exposure.revision:
                return
            if not reason:
                # 每十个回合复核分布和尾延迟，扩流前再全量检查。
                count = db.execute("SELECT COUNT(*) FROM turns WHERE experiment=? AND revision=? AND status IS NOT NULL",
                                   (self.experiment,state["revision"])).fetchone()[0]
                if count % 10 == 0:
                    trips = self._stats(db,state)["trips"]
                    reason = trips[0] if trips else None
            if reason:
                self._change(db,state,"rolled_back",0,reason)

    def snapshot(self):
        with self._write() as db:
            state = self._expire(db,self._state(db))
            events = db.execute("""SELECT revision,phase,bps,changed,reason FROM audit
                WHERE experiment=? ORDER BY revision DESC LIMIT 24""",(self.experiment,)).fetchall()
            prior = db.execute("""SELECT * FROM audit WHERE experiment=? AND phase='running'
                ORDER BY revision DESC LIMIT 1""",(self.experiment,)).fetchone()
            stage = dict(prior or state)
            if prior:
                # 只数同档运行，不受暂停版本和展示用的 24 条事件上限影响。
                stage["attempt"] = db.execute("""SELECT COUNT(*) FROM audit WHERE experiment=?
                    AND bps=? AND phase='running'""",(self.experiment,stage["bps"])).fetchone()[0]
            rows = self._rows(db,stage)
        # 锁内仅取一致快照。推断不进入分配、结算或人工操作路径。
        stats = compare(rows,stage["bps"])
        inference = analyze(rows,stats,stage,state["phase"],state["reason"],self.slow_ms)
        return dict(experiment=self.experiment, contract=self.contract, context=self.context,
                    phase=state["phase"], revision=state["revision"], reason=state["reason"],
                    bps=state["bps"] if state["phase"]=="running" else 0,
                    measured_revision=stage["revision"], target=stage["bps"],
                    events=[dict(r) for r in events], stats=stats, inference=inference)


class OnlineCanary:
    def __init__(self, store, memory):
        self.store, self.memory = store, memory
        self.failed = False

    @classmethod
    def build(cls, settings, memory):
        policy = settings.policy_canary
        contract = approved_contract(settings)
        return cls(CanaryStore(settings.data_dir/"policy_canary.sqlite3", policy.experiment,
                               contract, policy.context, slow_ms=settings.latency_policy.slow_ms), memory)

    async def enter(self, buyer):
        if self.failed or not buyer:
            return None
        try:
            context, cap = self.memory.canary_limits()
            if not context:
                await asyncio.to_thread(self.store.trip, "pressure")
            elif context==self.store.context:
                # 取消时保留原分组，结算为取消，避免留下永久未结算的曝光。
                task = asyncio.create_task(asyncio.to_thread(self.store.assign, buyer, cap))
                try:
                    return await asyncio.shield(task)
                except asyncio.CancelledError:
                    try:
                        exposure = await task
                        if exposure:
                            await asyncio.to_thread(self.store.settle, exposure,
                                dict(status="cancelled", elapsed_ms=0), False, False)
                    except Exception:
                        self.failed = True
                    raise
        except Exception:
            self.failed = True
        return None

    async def protect(self, reason="pressure"):
        try:
            await asyncio.to_thread(self.store.trip, reason)
        except Exception:
            self.failed = True

    async def finish(self, budget, summary):
        if budget.exposure is None:
            return
        try:
            await asyncio.to_thread(self.store.settle, budget.exposure, summary,
                                    budget.canary_limited, budget.canary_unsafe)
        except Exception:
            self.failed = True
            await self.protect("settlement_failed")
