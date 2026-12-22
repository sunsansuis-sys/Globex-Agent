"""单操作者离线演练。只有内存 ASGI 传输，商家原始数据与本地审批分库。"""
import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import time

import httpx

from .acp import ACPClient, CheckoutApprovals, digest, quote_hash
from .sandbox import create_sandbox_merchant
from .sandbox_ledger import quote_lines

from .sandbox_buyer import BUYER, SESSION, buyer_service, confirm_intent, reverse_intent
MAX_AGE = 300


class SandboxDesk:
    def __init__(self, directory: Path, clock=time.time):
        self.buyer_path = directory / "simulation-buyer.db"
        self.clock = clock
        self.lock = asyncio.Lock()
        self.merchant = create_sandbox_merchant(directory / "simulation-merchant.db")
        self.ledger = self.merchant.state.ledger
        self.approvals = CheckoutApprovals(
            directory / "simulation-client.db",
            ACPClient("http://127.0.0.1", transport=httpx.ASGITransport(app=self.merchant)),
        )
        with self.approvals.db() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS buyer_links(
                approval TEXT PRIMARY KEY, intent TEXT UNIQUE, reversed INTEGER NOT NULL DEFAULT 0)""")
            c.execute("""CREATE TABLE IF NOT EXISTS stock_copy(
                id INTEGER PRIMARY KEY, revision INTEGER, fingerprint TEXT, observed INTEGER, body TEXT)""")

    def _local(self):
        with self.approvals.db() as c:
            row = c.execute("SELECT revision,fingerprint,observed,body FROM stock_copy WHERE id=1").fetchone()
            cards = [json.loads(r[0]) for r in c.execute(
                "SELECT body FROM acp_approvals WHERE buyer=? AND session=? ORDER BY rowid DESC", (BUYER, SESSION))]
            links = {k: (v, r) for k, v, r in c.execute("SELECT approval,intent,reversed FROM buyer_links")}
            for card in cards:
                if card["id"] in links:
                    order, reversed_flag = links[card["id"]]
                    card.update(buyer_order=order, buyer_reversed=bool(reversed_flag))
        return row, cards

    def overview(self):
        row, cards = self._local()
        statement = self.ledger.statement()
        revision, stock = statement["revision"], statement["stock"]
        snapshot = digest([revision, stock])
        issues = set(statement["issues"])
        observed = row[2] if row else None
        saved = json.loads(row[3]) if row and row[3] is not None else None
        previous = saved or {}
        if row and (row[0] > revision or (row[0] == revision and row[1] != snapshot)
                    or (saved is not None and digest([row[0], saved]) != row[1])):
            issues.add("revision")
        fresh = bool(saved is not None and observed is not None and row[1] == snapshot and 0 <= self.clock()-observed < MAX_AGE)
        differences = [dict(sku=sku, before=previous.get(sku), after=stock.get(sku))
                       for sku in sorted(previous.keys() | stock.keys()) if previous.get(sku) != stock.get(sku)]
        orders = statement.pop("orders")
        matched = set()
        for card in cards:
            checkout = card["checkout"]
            if card["merchant"] != self.approvals.client.base_url or quote_hash(checkout) != card["snapshot_hash"]:
                issues.add("approval")
            if card["status"] in {"executing", "uncertain"}:
                issues.add("uncertain")
            if card["status"] != "completed":
                continue
            key = checkout.get("order", {}).get("id")
            sale = orders.get(key)
            if (not sale or key in matched or sale["checkout"] != checkout["id"]
                    or checkout["status"] != "completed"
                    or checkout["order"]["checkout_session_id"] != sale["checkout"]
                    or card["snapshot_hash"] != sale["snapshot_hash"]):
                issues.add("approval")
            else:
                matched.add(key)
                card["sale"] = sale
        if matched != orders.keys():
            issues.add("unmatched")
        statement["issues"] = sorted(issues)
        return dict(**statement, sandbox=True, approvals=cards,
                    observed=observed, fresh=fresh and not issues, differences=differences,
                    snapshot=snapshot, max_age=MAX_AGE)

    def sync(self, snapshot):
        # 只更新演练端的镜像，未同步、过期或商家版本变化均不允许新报价。
        state = self.overview()
        if state["issues"] or snapshot != state["snapshot"]:
            raise ValueError("供给预览已变化或存在差异，请重新查单")
        with self.approvals.db() as c:
            c.execute("""INSERT INTO stock_copy VALUES(1,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                         revision=excluded.revision, fingerprint=excluded.fingerprint,
                         observed=excluded.observed, body=excluded.body WHERE stock_copy.revision<=excluded.revision""",
                      (state["revision"], snapshot, int(self.clock()), json.dumps(state["stock"])))

    def withdraw(self):
        with self.approvals.db() as c:
            # 仅清除可用镜像，保留已见的最高版本及摘要，防止撤回后倒灌旧数据。
            c.execute("UPDATE stock_copy SET observed=NULL, body=NULL WHERE id=1")

    async def prepare(self, items, key, snapshot):
        state = self.overview()
        if not state["fresh"] or snapshot != state["snapshot"]:
            raise ValueError("库存镜像未同步或已过期，请先核对差异")
        if any(state["stock"].get(sku, {}).get("stock", 0) < 1 for sku in items):
            raise ValueError("商品不可用")
        return await self.approvals.prepare(BUYER, SESSION, key, items)

    async def buyer_action(self, approval, snapshot_hash, reverse=False):
        """买家确认与商家结算分开授权。先落关联键，丢响应时按原键重放。"""
        state = self.overview()
        card = next((a for a in state["approvals"] if a["id"] == approval), None)
        if not card or card["snapshot_hash"] != snapshot_hash or quote_hash(card["checkout"]) != snapshot_hash:
            raise ValueError("沙箱报价不匹配")
        prices = quote_lines(card["checkout"])
        if state["issues"]:
            raise ValueError("请先查单对账")
        if reverse:
            if not card.get("buyer_order") or (card["status"] not in {"rejected", "stale"}
                    and card.get("sale", {}).get("state") not in {"refunded", "cancelled"}):
                raise ValueError("尚未核实拒绝或退款")
        elif card.get("buyer_order"):
            return
        elif "buyer_order" not in card:
            expiry = datetime.fromisoformat(card["checkout"]["expires_at"])
            if expiry <= datetime.now(timezone.utc):
                raise ValueError("报价已过期，请重新报价")
            if card["status"] != "pending" or not state["fresh"] or any(
                    state["stock"][k]["price_minor"] != p or state["stock"][k]["stock"] < 1
                    for k, p in prices.items()):
                raise ValueError("请重新同步库存并报价")
            with self.approvals.db() as c:
                c.execute("INSERT OR IGNORE INTO buyer_links(approval) VALUES(?)", (approval,))
        with self.ledger.db() as c:
            opening = json.loads(c.execute("SELECT opening FROM supply WHERE id=1").fetchone()[0])
        async with buyer_service(self.buyer_path, prices, opening) as (service, store):
            if reverse:
                await reverse_intent(service, store, card["buyer_order"])
                with self.approvals.db() as c:
                    c.execute("UPDATE buyer_links SET reversed=1 WHERE approval=?", (approval,))
            else:
                order = await confirm_intent(service, approval, prices)
                with self.approvals.db() as c:
                    c.execute("UPDATE buyer_links SET intent=? WHERE approval=?", (order, approval))

    async def resolve(self, approval, snapshot_hash, approved):
        with self.approvals.db() as c:
            link = c.execute("SELECT intent FROM buyer_links WHERE approval=?", (approval,)).fetchone()
            if link and not link[0]:
                raise ValueError("买家确认结果待核，请先重试原确认")
        card = self.approvals.read(BUYER, SESSION, approval)
        if approved and card["status"] == "pending":
            state = self.overview()
            if not state["fresh"]:
                raise ValueError("需重新同步库存或查单对账")
            for sku, unit in quote_lines(card["checkout"]).items():
                row = state["stock"].get(sku)
                if not row or row["stock"] < 1 or row["price_minor"] != unit:
                    raise ValueError("库存或价格已变化，请拒绝旧报价")
        return await self.approvals.resolve(BUYER, SESSION, approval, snapshot_hash, approved)

    def apply(self, approval, order, version, action, event):
        state = self.overview()
        if state["issues"]:
            raise ValueError("对账异常，暂停操作")
        card = next((a for a in state["approvals"] if a["id"] == approval), None)
        if not card or card.get("sale", {}).get("id") != order:
            raise LookupError("订单与审批不匹配")
        return self.ledger.transition(order, version, action, event)

    async def reconcile(self):
        _, cards = self._local()
        for card in cards:
            if card["status"] in {"uncertain", "executing"}:
                await self.approvals.reconcile(BUYER, SESSION, card["id"])
        return self.overview()
