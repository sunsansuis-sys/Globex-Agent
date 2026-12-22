"""运行期诊断与开发评测分区。买家原话只在本地用于判断，不交给模型或调度器。"""
import asyncio
import json
import logging
import time

from app.application.learning import LearningWorker
from app.application import rsi_semantic as semantic
from app.application.trajectory_analysis import journal_trace
from app.domain.trajectory import CATEGORIES
from app.domain.catalog.product_attributes import query_intent
from app.domain.critic import PLANS
from app.domain.learning import canonical, digest, input_fingerprint
from app.infrastructure.learning_store import LearningStore, job_identity

logger = logging.getLogger(__name__)
# 规则只给出待核查的方向，不能把低分、空结果或反馈当成训练金标。
ISSUES = {
    **semantic.ISSUES,
    "evidence": ("证据不完整", "先核对投影和消息边界，暂不归因。", "workflow"),
    "execution": ("执行异常", "检查服务可用性和终态错误，使用合成请求复现。", "workflow"),
    "interrupted": ("运行中断", "检查重启和恢复记录，验证重连不会重复操作。", "context"),
    "mismatch": ("疑似错类推荐", "核对主商品与配件，缺货时不要混入相近品类。", "facts"),
    "repeat": ("疑似重复追问", "保留已回答的字段，仅追问尚缺的条件。", "context"),
    "budget": ("疑似预算冲突", "按报价口径重新核对预算与数量。", "constraint"),
    "empty": ("检索无结果待核对", "先核查库存和硬条件，合理停推无需修复。", "retrieval"),
    "wrong": ("买家反馈推荐不符", "复查需求和商品功能是否相符。", "facts"),
    "unmet": ("买家反馈未解决", "复核任务目标和最终回答，检查遗漏。", "workflow"),
    "repeated": ("买家反馈重复追问", "核查跨轮条件继承与澄清。", "context"),
    "price": ("买家反馈价格问题", "复查币种、数量、运费和税费。", "constraint"),
}


def diagnose(row, previous):
    if row["status"] != "completed":
        return "interrupted" if row["status"] == "interrupted" else "execution"
    state = json.loads(row["projection_json"])["state"]
    task = state.get("shoppingTask") or {}
    if state.get("toolApprovals"):
        return ""
    questions = task.get("questions")
    if questions and previous and task.get("stage") == "clarify":
        before = json.loads(previous["projection_json"])["state"].get("shoppingTask") or {}
        if before.get("stage") == "clarify" and questions == before.get("questions"):
            return "repeat"
    if state.get("searchCompleted") and task.get("stage") != "clarify":
        cards = state.get("products") or []
        if not cards:
            # 本地无货但已取得可引用的外部结果，不能直接判作整轮检索失败。
            if any(str(step.get("id", "")).endswith(":progress:shopping_web") and step.get("status") == "completed"
                   for step in state.get("progress") or []):
                return ""
            return "empty"
        if any((p.get("pricing") or {}).get("within_budget") is False for p in cards):
            return "budget"
        query = json.loads(row["input_json"])["messages"][-1]["content"]
        if isinstance(query, str) and len(query) <= 512:
            expected = query_intent(query).named_kind
            if expected and any(p.get("product_type") and p["product_type"] != expected for p in cards):
                return "mismatch"
    return ""


async def backfill(journal):
    async with journal._db(True) as db:
        result = await db.execute("""INSERT OR IGNORE INTO business_runs(run_id,origin)
            SELECT run_id,'history' FROM agui_runs WHERE status IN ('completed','error','interrupted')""")
        return result.rowcount


async def feedback(journal, buyer, run, vote):
    async with journal._db(True) as db:
        row = journal._owned(await journal._one(db, "SELECT buyer_id,status FROM agui_runs WHERE run_id=?", (run,)), buyer)
        if row["status"] not in ("completed", "error", "interrupted"):
            raise ValueError("仅可评价已结束的对话")
        await db.execute("""INSERT INTO business_runs(run_id,origin,vote) VALUES(?,'feedback',?)
            ON CONFLICT(run_id) DO UPDATE SET vote=excluded.vote,dirty=1,revision=revision+1,
            review='',reviewed_at=NULL WHERE vote<>excluded.vote""", (run, vote))


async def failure_trace(journal, db, row):
    # 仅读取诊断必要的有限词表，不从终态错误正文猜测异常。
    if row["status"] == "completed":
        return ""
    if row["last_seq"] > 1000:
        return "evidence_gap"
    async with db.execute("SELECT seq,event_json FROM agui_events WHERE run_id=? ORDER BY seq",
                          (row["run_id"],)) as cursor:
        events = [(r[0],json.loads(r[1])) for r in await cursor.fetchall()]
    pending = bool(json.loads(row["projection_json"])["state"].get("toolApprovals"))
    return journal_trace(1,dict(row, pending=pending),events).primary or "unknown"


async def queue_semantic_upgrade(journal):
    """每版只补扫一次既有的未标记成功轮次。不重置已反馈、已登记或已复核的案例。"""
    async with journal._db(True) as db:
        await db.execute("CREATE TABLE IF NOT EXISTS business_diagnosis_versions(version TEXT PRIMARY KEY)")
        added = await db.execute("INSERT OR IGNORE INTO business_diagnosis_versions VALUES(?)", (semantic.VERSION,))
        if not added.rowcount:
            return 0
        changed = await db.execute("""UPDATE business_runs SET dirty=1
            WHERE dirty=0 AND issue='' AND job_id IS NULL AND vote='' AND review='' AND revision=0
            AND run_id IN (SELECT run_id FROM agui_runs WHERE status='completed')""")
        return changed.rowcount


async def classify(journal):
    # 每次只锁一条，投递与标记同事务。中断后可重扫未处理项。
    async with journal._db(True) as db:
        row = await journal._one(db, """SELECT r.*,r.rowid AS pos,b.vote,b.origin FROM business_runs b
            JOIN agui_runs r USING(run_id) WHERE b.dirty=1 LIMIT 1""")
        if not row:
            return False
        previous = await journal._one(db, """SELECT projection_json FROM agui_runs WHERE buyer_id=?
            AND session_id=? AND rowid<? ORDER BY rowid DESC LIMIT 1""",
            (row["buyer_id"], row["session_id"], row["pos"]))
        analysis = None
        try:
            issue = diagnose(row, previous)
            if row["status"] == "completed" and issue in ("", "repeat", "mismatch"):
                # 只读取工具名称和事件计数。日志不完整时不能据此判定未调用。
                stats = await journal._one(db, """SELECT COUNT(*),
                    COUNT(CASE WHEN json_extract(event_json,'$.type')='TOOL_CALL_START'
                    AND json_extract(event_json,'$.toolCallName')='product_search_tool' THEN 1 END)
                    FROM agui_events WHERE run_id=? AND json_valid(event_json)""", (row["run_id"],))
                if stats[0] == row["last_seq"]:
                    analysis = semantic.inspect_run(row, stats[1])
                    if analysis:
                        issue = analysis["issue"]
            trace = await failure_trace(journal, db, row)
            query = json.loads(row["input_json"])["messages"][-1]["content"]
            key = input_fingerprint([row["buyer_id"], query]) if isinstance(query,str) and query.strip() else None
        except (ValueError, TypeError, IndexError, KeyError, AttributeError):
            issue, key, trace, analysis = "evidence", None, "evidence_gap", None
        vote = row["vote"]
        issue = issue or (vote if vote in ISSUES else "")
        job = None
        if issue:
            ref = digest(["business", row["buyer_id"], row["run_id"]])
            source = digest([ref, row["last_seq"], issue, vote] + ([semantic.VERSION, analysis] if analysis else []))
            buyer, session = digest(row["buyer_id"]), digest(row["session_id"])
            job = job_identity("business", ref, source, buyer, session)
            _, suggestion, area = ISSUES[issue]
            evidence = dict(outcome="failure", failure_type=issue, split="runtime",
                            learning_allowed=False, input={"case":ref}, output={"status":row["status"]},
                            checks={"feedback":vote, "trace":trace, "hypothesis":suggestion, "retest":PLANS[area][-2:]},
                            privacy="codes_only", versions={"rules":"business-v1"})
            if analysis:
                report = semantic.explain(analysis)
                evidence["versions"]["semantics"] = semantic.VERSION
                evidence["checks"].update(diagnosis=analysis, hypothesis="".join(report["suggestions"]),
                                          retest=report["tests"])
            await db.execute("""INSERT OR IGNORE INTO learning_jobs
                (id,source_kind,source_ref,buyer_id,session_id,source_hash,payload_json,created_at,updated_at)
                VALUES(?,'business',?,?,?,?,?,?,?)""",
                (job, ref, buyer, session, source, canonical(evidence), time.time(), time.time()))
        await db.execute("UPDATE business_runs SET dirty=0,issue=?,job_id=?,fingerprint=? WHERE run_id=?",
                         (issue, job, key, row["run_id"]))
        return True


async def drain(journal, limit=32):
    worker = LearningWorker(LearningStore(journal.path))
    for _ in range(limit):
        if not await classify(journal):
            break
    for _ in range(limit):
        if not await worker.run_once(business_only=True):
            break


async def watch(journal):
    # 两条通道独立运行，外部审查延迟不能阻塞本地诊断。
    from app.application import rsi_ai_review
    async with asyncio.TaskGroup() as group:
        group.create_task(rsi_ai_review.watch(journal))
        group.create_task(watch_rules(journal))


async def watch_rules(journal):
    upgraded = False
    while True:
        try:
            if not upgraded:
                await queue_semantic_upgrade(journal)
                upgraded = True
            # 空闲时不申请写锁，不重复初始化学习库。
            async with journal._db() as db:
                work = await journal._one(db, """SELECT 1 FROM business_runs WHERE dirty=1
                    UNION ALL SELECT 1 FROM learning_jobs WHERE source_kind='business' AND
                    ((status='pending' AND available_at<=?) OR (status='running' AND lease_until<=?)) LIMIT 1""",
                    (time.time(), time.time()))
            if work:
                await drain(journal)
        except Exception as exc:
            logger.warning("业务诊断暂不可用 %s", type(exc).__name__)
        await asyncio.sleep(5)


async def review(journal, actor, job, revision, action, evidence):
    transitions = {"": {"investigate", "dismiss"}, "investigate": {"fixed","dismiss"},
                   "fixed": {"passed","failed"}, "failed": {"investigate"}, "dismiss": {"investigate"},
                   "passed": {"investigate"}}
    async with journal._db(True) as db:
        row = await journal._one(db, """SELECT b.* FROM business_runs b JOIN learning_jobs j ON b.job_id=j.id
            WHERE b.job_id=? AND b.revision=? AND b.dirty=0 AND j.status='done'""", (job,revision))
        if not row or action not in transitions[row["review"]]:
            raise ValueError("案例状态已变化")
        stamp = time.time()
        await db.execute("INSERT INTO business_reviews VALUES(?,?,?,?,?,?)",
                         (job,revision,digest(actor),action,evidence,stamp))
        await db.execute("""UPDATE business_runs SET review=?,revision=revision+1,
            reviewed_at=CASE WHEN ?='fixed' THEN ? WHEN ?='investigate' THEN NULL ELSE reviewed_at END
            WHERE job_id=?""", (action,action,stamp,action,job))


async def dashboard(journal, buyer, offset=0, job=None):
    # 演示仅显示当前买家；签名指标读取人可以查看跨账号脱敏摘要。
    scope = " FROM business_runs b JOIN agui_runs r USING(run_id) WHERE (? IS NULL OR r.buyer_id=?)"
    async with journal._db() as db:
        stats = await journal._one(db, """SELECT count(*) total, coalesce(sum(dirty),0) pending,
            count(CASE WHEN vote='helpful' THEN 1 END) helpful,
            count(CASE WHEN vote IN ('wrong','unmet','price','repeated') THEN 1 END) negative,
            count(CASE WHEN issue<>'' AND dirty=0 THEN 1 END) cases""" + scope, (buyer,buyer))
        async with db.execute("""SELECT b.*,r.created_at,r.buyer_id,
            (SELECT status FROM learning_jobs WHERE id=b.job_id) job_status,
            (SELECT json_extract(payload_json,'$.checks.trace') FROM learning_jobs WHERE id=b.job_id) trace,
            (SELECT json_extract(payload_json,'$.checks.diagnosis') FROM learning_jobs WHERE id=b.job_id) diagnosis,
            (SELECT evidence FROM business_reviews WHERE job_id=b.job_id AND revision=b.revision-1) proof,
            (SELECT id FROM training_samples WHERE job_id=b.job_id AND sample_type='diagnostic') sample,
            EXISTS (SELECT 1 FROM business_runs x JOIN agui_runs y USING(run_id)
                WHERE x.fingerprint=b.fingerprint AND y.buyer_id=r.buyer_id AND y.status='completed'
                AND x.vote='helpful' AND x.issue='' AND x.dirty=0 AND y.created_at>b.reviewed_at) followup
            """ + scope + " AND b.issue<>'' AND b.dirty=0 AND (? IS NULL OR b.job_id=?) ORDER BY r.created_at DESC,r.rowid DESC LIMIT 50 OFFSET ?",
            (buyer,buyer,job,job,offset)) as cursor:
            rows = await cursor.fetchall()
    items = []
    for row in rows:
        title, suggestion, area = ISSUES[row["issue"]]
        if row["trace"] in CATEGORIES:
            title, suggestion = CATEGORIES[row["trace"]]
        analysis = semantic.explain(json.loads(row["diagnosis"])) if row["diagnosis"] else None
        if analysis:
            suggestion = "".join(analysis["suggestions"])
        items.append(dict(id=row["job_id"], title=title, issue=row["issue"], vote=row["vote"],
                          origin=row["origin"], created=row["created_at"], sample=row["sample"],
                          job=row["job_status"], suggestion=suggestion, tests=analysis["tests"] if analysis else PLANS[area][-2:],
                          analysis=analysis,
                          proof=row["proof"], revision=row["revision"], review=row["review"], followup=bool(row["followup"])))
    return {"enabled":journal.business_enabled, "stats":dict(stats), "items":items}
