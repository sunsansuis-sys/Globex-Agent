"""管理端任务。数据库保存审批依据，归档只保存脱敏假设和独立评测材料。"""
import asyncio
import hashlib
import json
import os
import sqlite3
import uuid
from contextlib import closing, contextmanager
from datetime import timedelta

from app.application.business_rsi import drain
from app.application.skill_optimizer import compare
from app.domain.learning import canonical, digest
from app.domain.skill_optimization import RULES, build_documents
from app.infrastructure.capability_registry import CapabilityRegistry, now, parse_time, validate
from app.infrastructure.rsi_schedule_store import ScheduleStore, stamp, today


class Rejected(ValueError):
    """可直接展示给操作人的固定错误。"""


class TransactionRegistry(CapabilityRegistry):
    """在一次短事务中复用注册表三步校验与审计。仅供本次请求使用。"""
    connection = None

    @contextmanager
    def _transaction(self):
        if self.connection is not None:
            yield self.connection
        else:
            with super()._transaction() as db:
                yield db

    def approve(self, doc, author, reviewer, actor, archive, report):
        with super()._transaction() as db:
            self.connection = db
            try:
                identity = doc["kind"], doc["id"], doc["version"]
                self.import_draft(doc, author=author)
                self.review(*identity, reviewer=reviewer, evidence=archive)
                self.publish(*identity, publisher=actor, evidence=archive, report=report)
            finally:
                self.connection = None


def catalog(data):
    exposures = {}
    path = data/"ag_ui_runs.db"
    if path.is_file():
        with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='strategy_feedback'").fetchone():
                for key, version, fingerprint, count in db.execute(
                        "SELECT strategy_id,version,content_hash,sum(exposure) FROM strategy_feedback GROUP BY 1,2,3"):
                    exposures[key, version, fingerprint] = count
    registry = CapabilityRegistry(data/"capabilities.db")
    result = []
    for row in registry.inspect() if registry.path.is_file() else []:
        count = exposures.get((row["id"], row["version"], row["content_hash"])) if row["kind"] == "strategy" else None
        result.append(dict(kind=row["kind"], id=row["id"], version=row["version"], status=row["state"],
                           expires_at=row["expires_at"], exposure=count))
    return result


async def collect(journal, cases):
    # 后台线程用独立连接及事件循环锁，不跨循环共用在线写锁。
    from app.infrastructure.ag_ui_journal import AGUIJournal
    journal = AGUIJournal(journal.path)
    journal.business_enabled = True
    await drain(journal)
    evidence = []
    async with journal._db() as db:
        for case in cases:
            row = await journal._one(db, """SELECT b.issue FROM business_runs b
                JOIN learning_jobs l ON l.id=b.job_id JOIN training_samples t ON t.job_id=l.id
                WHERE b.job_id=? AND b.revision=? AND b.dirty=0 AND b.review NOT IN ('passed','dismiss')
                AND l.source_kind='business' AND l.status='done' AND t.sample_type='diagnostic'""",
                (case.id, case.revision))
            if not row:
                raise Rejected("案例已变化或未完成诊断，请刷新问题池。")
            evidence.append(dict(case=digest(case.id), revision=case.revision, issue=row["issue"]))
    return evidence


def propose(evidence, baseline=None):
    mapping = {"budget":"price_max_major", "price":"target_currency", "empty":"missing_search",
               "wrong":"missing_search", "mismatch":"missing_search", "unmet":"missing_search"}
    checks = sorted({mapping[x["issue"]] for x in evidence if x["issue"] in mapping})
    if not checks:
        raise Rejected("这些问题需要排查服务或对话流程，暂无适用的检索规则。")
    docs, changes = build_documents(dict.fromkeys(checks), digest(evidence), baseline)
    if not docs:
        raise Rejected("基线已有这些规则，未生成重复版本。")
    for arm, doc in docs.items():
        if arm == "baseline" and baseline:
            continue
        doc["evidence"][-1] = dict(reference="business-sha256:"+digest(evidence),
                                   summary="脱敏问题提炼的假设，尚未验证。")
        if arm == "candidate":
            doc["expires_at"] = (now()+timedelta(days=90)).replace(microsecond=0).isoformat()
        doc["version"] = ("opt-" if arm == "candidate" else "ref-")+digest(doc)[:20]
        docs[arm] = validate(doc)
    return docs, changes


def fingerprint(folder):
    hashes = {}
    for p in sorted(folder.rglob("*")):
        if p.resolve() != p:
            raise Rejected("归档包含外部链接。")
        if p.is_file():
            hashes[p.relative_to(folder).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return digest(hashes)


def describe(key, docs, changes):
    return dict(id=key, version=docs["candidate"]["version"], baseline=digest(docs["baseline"]),
                content_hash=digest(docs["candidate"]), changes=changes)


class WebJobs(ScheduleStore):
    def __init__(self, store):
        super().__init__(store.data)
        self.store = store
        self.limit = max(0, int(os.getenv("RSI_DAILY_MODEL_LIMIT", "1")))
        self.initialize()
        with self._write() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS web_jobs(
                id TEXT PRIMARY KEY, kind TEXT, created INTEGER, actor TEXT, status TEXT,
                result TEXT, archive TEXT, review TEXT, reviewer TEXT, reviewed INTEGER)""")

    def remaining(self, db):
        used = db.execute("SELECT count(*) FROM attempts WHERE day=? AND uses_model=1", (today(),)).fetchone()[0]
        return max(0, self.limit-used)

    def folder(self, key):
        return self.store.root/("web-"+key)

    def report(self, content_hash):
        return self.store.data/"approved-reports"/content_hash

    def reserve(self, kind, actor):
        key, started = uuid.uuid4().hex, stamp()
        with self._write() as db:
            if db.execute("SELECT paused FROM control").fetchone()[0]:
                raise Rejected("调度已暂停。")
            if kind != "distill" and not self.remaining(db):
                raise Rejected("今日模型评测额度已用完。")
            db.execute("INSERT INTO web_jobs(id,kind,created,actor,status,result) VALUES(?,?,?,?,'running','{}')",
                       (key, kind, started, actor))
            db.execute("INSERT INTO attempts(job,number,output,day,uses_model,started,status) VALUES(?,1,?,?,?,?,'running')",
                       (key, "web-"+key, today(), int(kind != "distill"), started))
        return key

    def complete(self, key, status, result, archive=None):
        with self._write() as db:
            db.execute("UPDATE web_jobs SET status=?,result=?,archive=? WHERE id=?",
                       (status, canonical(result), archive, key))
            db.execute("UPDATE attempts SET finished=?,status=? WHERE job=?", (stamp(), status, key))

    def recover(self):
        # 只有取得调度独占锁才能判定此前的运行已中断。保留尝试与额度，不重试付费任务。
        with self._write() as db:
            stale = db.execute("SELECT id FROM web_jobs WHERE status='running'").fetchall()
        for row in stale:
            self.complete(row[0], "failed", {"message":"服务中断，请核对归档后手动重试。"})

    def listing(self):
        with self.exclusive() as owned:
            if owned:
                self.recover()
        with self._write() as db:
            rows = db.execute("SELECT * FROM web_jobs ORDER BY created DESC LIMIT 100").fetchall()
            remaining = self.remaining(db)
            paused = bool(db.execute("SELECT paused FROM control").fetchone()[0])
        jobs, candidates = [], []
        for row in rows:
            job = {k:row[k] for k in ("id","kind","created","status","archive","review")}
            job.update(json.loads(row["result"]))
            jobs.append(job)
            if job["status"] == "done" and job["kind"] == "distill":
                candidates.append(job.copy())
            if job["review"] == "accept":
                registry = CapabilityRegistry(self.store.data/"capabilities.db")
                existing = registry.inspect() if registry.path.is_file() else []
                job["ready"] = (not any(x["content_hash"] == job["content_hash"] and x["state"] != "draft" for x in existing)
                                and (self.report(job["content_hash"])/"release.json").is_file()
                                and (not job["expires_at"] or parse_time(job["expires_at"]) > now()))
        for run in self.store.dashboard()["runs"]:
            if run.get("historical_source") or run["profile"] != "offline":
                continue
            for r in run["rounds"]:
                if r["decision"] == "draft" and r["candidate_sha256"]:
                    candidates.append(dict(id=run["id"]+"-"+str(r["number"]), version=r["version"],
                        content_hash=r["candidate_sha256"], baseline=run["baseline"],
                        changes=[RULES[k][1] for k in r["checks"]]))
        return dict(jobs=jobs, candidates=candidates, remaining=remaining, paused=paused)

    def checked(self, key, archive):
        folder = self.folder(key)
        if folder.resolve() != folder or not archive or fingerprint(folder) != archive:
            raise Rejected("归档指纹已变化，禁止继续。")
        docs = {arm:validate(json.loads((folder/(arm+".json")).read_bytes())) for arm in ("baseline","candidate")}
        if any(d["expires_at"] and parse_time(d["expires_at"]) <= now() for d in docs.values()):
            raise Rejected("版本已过期，请重新提炼。")
        return docs

    def resolve(self, body):
        if "-" in body.id:
            run, number = body.id.split("-")
            docs, _ = self.store.documents(run, int(number), body.baseline, body.content_hash)
        else:
            with self._write() as db:
                row = db.execute("SELECT archive FROM web_jobs WHERE id=? AND kind='distill' AND status='done'",
                                 (body.id,)).fetchone()
            if not row:
                raise Rejected("找不到草稿。")
            docs = self.checked(body.id, row[0])
        if digest(docs["candidate"]) != body.content_hash or digest(docs["baseline"]) != body.baseline:
            raise Rejected("版本内容已变化。")
        return docs

    def execute(self, kind, actor, body, journal, notify):
        with self.exclusive() as owned:
            if not owned:
                raise Rejected("已有任务正在执行。")
            self.recover()
            docs = None if kind == "distill" else self.resolve(body)
            key = self.reserve(kind, actor)
            notify(key)
            folder = self.folder(key)
            try:
                folder.mkdir(parents=True, exist_ok=False)
                if kind == "distill":
                    evidence = asyncio.run(collect(journal, body.cases))
                    (folder/"issues.json").write_text(canonical(evidence), encoding="utf8")
                    registry = CapabilityRegistry(self.store.data/"capabilities.db")
                    base = None
                    if registry.path.is_file():
                        with registry._transaction() as db:
                            current = registry._published_base(db, "skill", "shopping-search-review")
                            if current:
                                base = json.loads(current["payload"])
                    docs, changes = propose(evidence, base)
                    result = dict(describe(key, docs, changes), message="已生成检索假设，请用独立任务验证。")
                for arm, doc in docs.items():
                    (folder/(arm+".json")).write_text(canonical(doc), encoding="utf8")
                if kind != "distill":
                    from scripts.skill_optimizer import evaluate
                    asyncio.run(evaluate(folder, kind))
                    assessment = compare(folder/"evaluation", docs, kind)
                    (folder/"assessment.json").write_text(canonical(assessment), encoding="utf8")
                    result = {k:assessment[k] for k in ("decision","wins","losses","metrics","pairs")}
                    result.update(describe(key, docs, []), expires_at=docs["candidate"]["expires_at"])
                    result["message"] = {"blocked":"证据不足或执行异常，禁止送审。","regression":"存在退化，保留旧版。",
                        "smoke_only":"冒烟仅验证链路，请运行开发评测。","review_candidate":"符合开发预审条件。",
                        "inconclusive":"未同时满足质量与消耗要求，保留旧版。"}[result["decision"]]
                self.complete(key, "done", result, fingerprint(folder))
            except Exception as exc:
                reason = str(exc) if isinstance(exc, Rejected) else "执行失败，请检查服务配置与本次归档。"
                self.complete(key, "failed", dict(message=reason))
                if folder.is_dir() and folder.resolve() == folder:
                    (folder/"failure.json").write_text(canonical({"error":type(exc).__name__}), encoding="utf8")

    def decide(self, body, actor, publish=False):
        with self._write() as db:
            row = db.execute("SELECT * FROM web_jobs WHERE id=? AND archive=? AND kind='dev' AND status='done'",
                             (body.id, body.archive)).fetchone()
            if not row or (row["review"] != "accept" if publish else row["review"] is not None):
                raise Rejected("该候选不符合当前操作条件。")
            docs = self.checked(body.id, row["archive"])
            doc = docs["candidate"]
            if (digest(doc) != body.content_hash or compare(self.folder(body.id)/"evaluation",docs,"dev")["decision"]
                    != "review_candidate" or fingerprint(self.folder(body.id)) != row["archive"]):
                raise Rejected("评测结果或指纹不符合预审条件。")
            if not publish:
                db.execute("UPDATE web_jobs SET review=?,reviewer=?,reviewed=? WHERE id=?",
                           (body.decision, actor, stamp(), body.id))
                return
            if body.expires_at != doc["expires_at"]:
                raise Rejected("有效期已变化。")
            registry = TransactionRegistry(self.store.data/"capabilities.db")
            registry.approve(doc, row["actor"], row["reviewer"], actor, row["archive"], self.report(body.content_hash))
