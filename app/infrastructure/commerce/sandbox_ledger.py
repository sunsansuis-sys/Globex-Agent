"""本地商家账簿。结账、订单、资金流水和库存都在商家的同一 SQLite 事务内。"""
from __future__ import annotations

from collections import Counter
import json
import re
import time

from .acp import digest, quote_hash


# 动作 -> 前态、后态、资金方向、每个 SKU 的库存变化。沙箱每 SKU 限一件。
TRANSITIONS = {
    "settle": ("quoted", "paid", 1, -1),
    "ship": ("paid", "shipped", 0, 0),
    "deliver": ("shipped", "delivered", 0, 0),
    "return": ("delivered", "returning", 0, 0),
    "receive": ("returning", "received", 0, 1),
    "refund": ("received", "refunded", -1, 0),
    "cancel": ("paid", "cancelled", -1, 1),
}


def quote_lines(checkout):
    """仅支持商家标价合计，无折扣、运税和分笔付款。"""
    lines = {}
    for line in checkout["line_items"]:
        sku, price = line["item"]["id"], line["item"]["unit_amount"]
        if (not isinstance(sku, str) or not re.fullmatch(r"[\w-]{1,100}", sku, re.ASCII)
                or sku in lines or type(price) is not int or not 0 < price <= 10**10
                or type(line["quantity"]) is not int or line["quantity"] != 1
                or len(line["totals"]) != 1 or line["totals"][0]["type"] != "total"
                or type(line["totals"][0]["amount"]) is not int or line["totals"][0]["amount"] != price):
            raise ValueError("沙箱报价明细不一致")
        lines[sku] = price
    totals = checkout["totals"]
    if (not lines or checkout["currency"] != "cny" or len(totals) != 1 or totals[0]["type"] != "total"
            or type(totals[0]["amount"]) is not int or totals[0]["amount"] != sum(lines.values())):
        raise ValueError("沙箱结算总额与明细不一致")
    return lines


def _entry(action, amount, skus):
    _, state, sign, units = TRANSITIONS[action]
    return dict(action=action, state=state, amount_minor=sign * amount,
                stock={sku: units for sku in skus} if units else {})


def _inventory(c):
    rows = c.execute("SELECT sku, price, stock FROM inventory ORDER BY sku")
    return {sku: dict(price_minor=price, stock=stock) for sku, price, stock in rows}


class MerchantLedger:
    def __init__(self, db):
        self.db = db
        with db() as c:
            c.execute("CREATE TABLE IF NOT EXISTS supply (id INTEGER PRIMARY KEY, rev INTEGER, opening TEXT)")
            opening = {sku: row["stock"] for sku, row in _inventory(c).items()}
            c.execute("INSERT OR IGNORE INTO supply VALUES(1, 1, ?)", (json.dumps(opening),))
            for operation in ("INSERT", "UPDATE", "DELETE"):
                c.execute(f"""CREATE TRIGGER IF NOT EXISTS rev_{operation} AFTER {operation} ON inventory
                    BEGIN UPDATE supply SET rev=rev+1 WHERE id=1; END""")
            c.execute("""CREATE TABLE IF NOT EXISTS sales(
                id TEXT PRIMARY KEY, checkout TEXT UNIQUE, body TEXT NOT NULL)""")
            c.execute("""CREATE TABLE IF NOT EXISTS movements(
                event TEXT PRIMARY KEY, sale TEXT, seq INTEGER, signature TEXT, body TEXT,
                UNIQUE(sale,seq))""")

    @staticmethod
    def _record(c, sale, action, key, signature):
        event = _entry(action, sale["total_minor"], sale["lines"])
        sale["version"] += 1
        sale["state"] = event["state"]
        if event["amount_minor"] < 0:
            sale["refunded_minor"] += -event["amount_minor"]
        event.update(version=sale["version"], at=int(time.time()))
        c.execute("INSERT INTO movements VALUES(?,?,?,?,?)",
                  (key, sale["id"], sale["version"], signature, json.dumps(event)))
        c.execute("UPDATE sales SET body=? WHERE id=?", (json.dumps(sale), sale["id"]))

    def settle(self, c, checkout):
        # 库存已由 ACP complete 在同一事务按原价扣减。任何异常均回滚整笔。
        lines = quote_lines(checkout)
        order = checkout["order"]["id"]
        sale = dict(id=order, checkout=checkout["id"], snapshot_hash=quote_hash(checkout),
                    lines=lines, currency="cny", total_minor=sum(lines.values()),
                    refunded_minor=0, version=0)
        c.execute("INSERT INTO sales VALUES(?,?,?)", (order, checkout["id"], "{}"))
        self._record(c, sale, "settle", "settle:" + order, sale["snapshot_hash"])

    def transition(self, order, version, action, event_id):
        if (action not in TRANSITIONS or action == "settle" or type(version) is not int
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", event_id)):
            raise ValueError("沙箱动作参数无效")
        signature = digest([order, version, action])
        with self.db() as c:
            saved = c.execute("SELECT signature FROM movements WHERE event=?", (event_id,)).fetchone()
            if saved:
                if saved[0] != signature:
                    raise ValueError("事件编号已用于其他操作")
                return False
            row = c.execute("SELECT body FROM sales WHERE id=?", (order,)).fetchone()
            if not row:
                raise LookupError("找不到沙箱订单")
            sale = json.loads(row[0])
            source, _, _, units = TRANSITIONS[action]
            if sale["state"] != source or sale["version"] != version:
                raise ValueError("已处理或履约顺序不符，请查单")
            if self._statement(c)["issues"]:
                raise ValueError("商家账实不符，已暂停处理")
            if units == 1:
                for sku in sale["lines"]:
                    if c.execute("UPDATE inventory SET stock=stock+1 WHERE sku=?", (sku,)).rowcount != 1:
                        raise ValueError("退回商品缺少库存记录")
            self._record(c, sale, action, event_id, signature)
            return True

    def statement(self):
        with self.db() as c:
            return self._statement(c)

    def _statement(self, c):
        revision, initial = c.execute("SELECT rev,opening FROM supply WHERE id=1").fetchone()
        expected = Counter(json.loads(initial))
        stock = _inventory(c)
        issues = set()
        orders, timeline = {}, {}
        for key, raw in c.execute("SELECT id,body FROM sales"):
            orders[key] = json.loads(raw)
        for order, seq, raw in c.execute("SELECT sale,seq,body FROM movements ORDER BY seq"):
            if order not in orders:
                issues.add("orphan_event")
            timeline.setdefault(order, []).append((seq, json.loads(raw)))
        receipts = {}
        for key, raw in c.execute("SELECT id,body FROM sessions"):
            checkout = json.loads(raw)
            if checkout["status"] == "completed":
                receipts[key] = checkout
        if set(receipts) != {s["checkout"] for s in orders.values()} or len(receipts) != len(orders):
            issues.add("missing_receipt")
        captured = refunded = 0
        for key, sale in orders.items():
            receipt = receipts.get(sale["checkout"])
            if receipt:
                try:
                    if (receipt["id"] != sale["checkout"] or receipt["order"]["id"] != key
                            or receipt["order"]["checkout_session_id"] != receipt["id"]
                            or quote_hash(receipt) != sale["snapshot_hash"]
                            or quote_lines(receipt) != sale["lines"]):
                        issues.add("receipt")
                except (KeyError, TypeError, ValueError):
                    issues.add("receipt")
            amount = sum(sale["lines"].values())
            if sale["id"] != key or sale["currency"] != "cny" or sale["total_minor"] != amount:
                issues.add("amount")
            state, balance, history = "quoted", 0, []
            for index, (seq, event) in enumerate(timeline.get(key, []), 1):
                action = event["action"]
                if (seq != index or event["version"] != index or action not in TRANSITIONS
                        or TRANSITIONS[action][0] != state):
                    issues.add("sequence")
                    break
                entry = _entry(action, amount, sale["lines"])
                if any(event.get(k) != v for k, v in entry.items()):
                    issues.add("movement")
                state = entry["state"]
                expected.update(entry["stock"])
                balance += entry["amount_minor"]
                captured += max(0, entry["amount_minor"])
                refunded += max(0, -entry["amount_minor"])
                history.append(event)
            if (not history or sale["state"] != state or sale["version"] != len(history)
                    or sale["refunded_minor"] != amount - balance):
                issues.add("order_state")
            sale["history"] = history
            sale["actions"] = [a for a, edge in TRANSITIONS.items() if edge[0] == state and a != "settle"]
        if (dict(expected) != {sku: item["stock"] for sku, item in stock.items()}
                or any(type(row["stock"]) is not int or row["stock"] < 0 or type(row["price_minor"]) is not int
                       or not 0 < row["price_minor"] <= 10**10 for row in stock.values())):
            issues.add("inventory")
        return dict(revision=revision, stock=stock, orders=orders, issues=sorted(issues),
                    captured_minor=captured, refunded_minor=refunded, net_minor=captured-refunded)
