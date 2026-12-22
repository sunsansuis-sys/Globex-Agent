"""与规则发现、学习任务和人工裁决分区。仅预审员可为自己的选购轮次授权。"""
import asyncio
import json
import logging
import os
import re
import time

import httpx

from app.domain.learning import digest
from app.infrastructure import rsi_reviewer as reviewer

logger = logging.getLogger(__name__)
VERSION = "independent-3"
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS rsi_ai_windows(
       buyer TEXT PRIMARY KEY, since REAL, expires REAL, remaining INTEGER, target TEXT)""",
    """CREATE TABLE IF NOT EXISTS rsi_ai_reviews(
       run_id TEXT PRIMARY KEY, stamp REAL, state TEXT, report TEXT, version TEXT)""",
    """CREATE TRIGGER IF NOT EXISTS rsi_ai_forget AFTER DELETE ON agui_runs BEGIN
       DELETE FROM rsi_ai_reviews WHERE run_id=old.run_id;
       DELETE FROM rsi_ai_windows WHERE target=old.run_id;
       END""",
)
CARD = ("name", "title", "product_id", "product_type", "brand", "material", "color", "size",
        "default_sku_id", "stock", "price", "currency", "shipping_days", "weight")
SKU = ("sku_id", "name", "spec", "stock", "color", "size", "price")
PRICE = ("currency", "unit_price_major", "landed_total_major", "quantity", "sku_id",
         "freight_major", "tariff_major", "within_budget")


def subset(data, keys):
    return {k: data[k] for k in keys if type(data.get(k)) in (str, int, float, bool)}


def evidence(row, calls):
    """只读取当前轮，绝不把规则标签、期望结论、原始工具参数和内部推理交给模型。"""
    projection = json.loads(row["projection_json"])
    state = projection["state"]
    task = state.get("shoppingTask") or {}
    if (state.get("toolApprovals") or state.get("shoppingForm") or state.get("confirmations")
            or task.get("source") in ("automation", "approval") or len(calls) > 20):
        return None
    request = json.loads(row["input_json"])["messages"][-1]
    answer = projection["messages"][-1]
    if (request["role"] != "user" or answer["role"] != "assistant"
            or answer.get("runId") != row["run_id"]):
        return None
    question, reply = request["content"], answer["content"]
    if (not isinstance(question, str) or not isinstance(reply, str)
            or not 0 < len(question.strip()) <= 1200 or not 0 < len(reply.strip()) <= 4500):
        return None
    facts = {"需求": question, "回答": reply,
             "调用": "、".join(name for name in calls if re.fullmatch(r"[a-z_]{2,48}", name)) or "未记录"}
    cards = state.get("products") or []
    if len(cards) > 12:
        return None
    for i, card in enumerate(cards, 1):
        product = subset(card, CARD)
        product["pricing"] = subset(card.get("pricing") or {}, PRICE)
        product["skus"] = [subset(s, SKU) for s in card.get("skus") or []]
        facts[f"商品{i}"] = json.dumps(product, ensure_ascii=False, allow_nan=False)
    if sum(map(len, facts.values())) > 12000 or any(map(reviewer.sensitive, facts.values())):
        return None
    return facts


async def initialize(journal):
    async with journal._db(True) as db:
        for statement in SCHEMA:
            await db.execute(statement)
        columns = await db.execute_fetchall("PRAGMA table_info(rsi_ai_windows)")
        if not any(r[1] == "locale" for r in columns):
            await db.execute("ALTER TABLE rsi_ai_windows ADD COLUMN locale TEXT NOT NULL DEFAULT 'zh-CN'")


async def ensure(journal):
    async with journal._db() as db:
        ready = await journal._one(db, "SELECT 1 FROM pragma_table_info('rsi_ai_windows') WHERE name='locale'")
    if not ready:
        await initialize(journal)


async def configure(journal, actor, mode, count, locale="zh-CN"):
    from app.application.localization import LANGUAGES
    if locale not in LANGUAGES:
        raise ValueError("不支持的报告语言")
    if mode != "stop" and (not journal.business_enabled or not reviewer.model_name()):
        raise ValueError("业务采集或独立审查网关未启用")
    async with journal._db(True) as db:
        if mode == "stop":
            await db.execute("DELETE FROM rsi_ai_windows WHERE buyer=?", (actor,))
            return
        now = time.time()
        active = await journal._one(db, """SELECT 1 FROM rsi_ai_windows
            WHERE buyer=? AND remaining>0 AND expires>?""", (actor, now))
        if active:
            raise ValueError("请先停止现有审查计划")
        target = None
        if mode == "latest":
            last = await journal._one(db, """SELECT r.run_id FROM agui_runs r JOIN business_runs b USING(run_id)
                WHERE r.buyer_id=? AND r.status='completed' ORDER BY r.created_at DESC,r.rowid DESC LIMIT 1""",
                (actor,))
            if not last:
                raise ValueError("本账号还没有已完成的选购轮次")
            target = last[0]
            if await journal._one(db, "SELECT 1 FROM rsi_ai_reviews WHERE run_id=?", (target,)):
                raise ValueError("最近一轮已有审查记录，不会重复调用")
            count = 1
        elif mode != "next" or count not in (1, 5, 10):
            raise ValueError("审查次数无效")
        await db.execute("INSERT OR REPLACE INTO rsi_ai_windows(buyer,since,expires,remaining,target,locale) VALUES(?,?,?,?,?,?)",
                         (actor, now, now + 3600, count, target, locale))


def public_item(row, actor):
    data = json.loads(row["report"]) if row["report"] else {}
    return dict(id=digest(["business", actor, row["run_id"]])[:16], created=row["created_at"],
                state=row["state"], version=row["version"], reason=data.get("reason"),
                usage=data.get("usage"), result=data if row["state"] in ("issue", "clear", "uncertain") else None)


async def status(journal, actor):
    async with journal._db() as db:
        window = await journal._one(db, """SELECT remaining, expires, target IS NOT NULL FROM rsi_ai_windows
            WHERE buyer=? AND expires>? AND remaining>0""", (actor, time.time()))
        rows = await db.execute_fetchall("""SELECT a.*, r.created_at FROM rsi_ai_reviews a
            JOIN agui_runs r USING(run_id) WHERE r.buyer_id=? ORDER BY a.stamp DESC LIMIT 30""", (actor,))
    return dict(model=reviewer.model_name() if journal.business_enabled else "",
                remaining=window[0] if window else 0, expires=window[1] if window else None,
                latest=bool(window and window[2]),
                items=[public_item(r, actor) for r in rows])


async def claim(journal, authorized):
    # 先持久化占位并扣减次数。任务中断只标记未知，不自动重发可能已计费的请求。
    async with journal._db(True) as db:
        now = time.time()
        await db.execute("UPDATE rsi_ai_reviews SET state='interrupted' WHERE state='running' AND stamp<?",
                         (now-90,))
        row = await journal._one(db, """SELECT r.*,w.locale AS report_locale FROM rsi_ai_windows w
            JOIN agui_runs r ON r.buyer_id=w.buyer JOIN business_runs b USING(run_id)
            LEFT JOIN rsi_ai_reviews a USING(run_id)
            WHERE w.remaining>0 AND w.expires>? AND a.run_id IS NULL AND r.status='completed'
            AND ((w.target IS NULL AND r.created_at>=w.since AND b.origin='live') OR w.target=r.run_id)
            ORDER BY r.updated_at,r.rowid LIMIT 1""", (now,))
        if not row:
            return None
        buyer, run = row["buyer_id"], row["run_id"]
        if not authorized(buyer) or not reviewer.model_name() or not journal.business_enabled:
            await db.execute("DELETE FROM rsi_ai_windows WHERE buyer=?", (buyer,))
            return None
        await db.execute("UPDATE rsi_ai_windows SET remaining=remaining-1 WHERE buyer=?", (buyer,))
        await db.execute("INSERT INTO rsi_ai_reviews VALUES(?,?,'running',NULL,?)", (run, now, VERSION))
        events = await db.execute_fetchall("""SELECT json_extract(event_json,'$.toolCallName')
            FROM agui_events WHERE run_id=? AND json_valid(event_json)
            AND json_extract(event_json,'$.type')='TOOL_CALL_START' ORDER BY seq LIMIT 21""", (run,))
        return row, [e[0] for e in events]


async def step(journal, authorized):
    claimed = await claim(journal, authorized)
    if not claimed:
        return False
    row, calls = claimed
    report, state = None, "skipped"
    try:
        facts = evidence(row, calls)
        if facts:
            state = "invalid"
            locale = row["report_locale"]
            result = await reviewer.inspect(facts, locale) if locale != "zh-CN" else await reviewer.inspect(facts)
            report = json.dumps(result, ensure_ascii=False)
            state = result["verdict"]
    except (TimeoutError, httpx.HTTPError):
        state = "unavailable"
    except (ValueError, KeyError, TypeError, IndexError, AttributeError):
        pass
    async with journal._db(True) as db:
        await db.execute("UPDATE rsi_ai_reviews SET report=?,state=? WHERE run_id=? AND state='running'",
                         (report, state, row["run_id"]))
    return True


def authorized_actor(actor):
    return (os.getenv("IDENTITY_MODE") == "hmac" and
            all(actor in {v.strip() for v in os.getenv(key, "").split(",")}
                for key in ("RSI_REVIEWER_BUYERS", "METRICS_READER_BUYERS")))


async def watch(journal):
    ready = False
    while True:
        try:
            if not ready:
                await initialize(journal)
                ready = True
            async with journal._db() as db:
                work = await journal._one(db, """SELECT 1 FROM rsi_ai_windows WHERE remaining>0 AND expires>?
                    UNION ALL SELECT 1 FROM rsi_ai_reviews WHERE state='running' AND stamp<? LIMIT 1""",
                    (time.time(), time.time()-90))
            if work and await step(journal, authorized_actor):
                continue
        except Exception as exc:
            logger.warning("独立审查暂不可用 %s", type(exc).__name__)
        await asyncio.sleep(4)
