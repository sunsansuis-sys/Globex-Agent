"""只读导购的回合内降级。只使用本轮商品工具交付的完整业务卡。"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import re

from app.application.harness.agent_latency import simple_target
from app.application.harness.degradation_policy import CURRENT
from app.application.harness.task_budget import classify_task
from app.application.harness.search_planner import _evidence_gap
from app.infrastructure.context import ShoppingContext
from app.infrastructure.latency_budget import current_budget

_current = ContextVar("graceful_reply", default=None)


def _owner():
    ctx = ShoppingContext.current()
    return (ctx.buyer_id, ctx.shopping_session_id, ctx.session_fence) if ctx else None


def current_reply():
    state = _current.get()
    if (state and state.active and state.owner == _owner()
            and state.budget is current_budget() and state.budget.finished is None):
        return state
    return None


@contextmanager
def graceful_scope(agent, intent, bus, has_trade_state):
    budget = current_budget()
    state = None
    if (budget and budget.policy.graceful_enabled and not has_trade_state
            and not intent.confirmations and not intent.selected_skill
            and (_owner() or ())[:2] == (intent.buyer_id, intent.shopping_session_id)):
        target = simple_target(intent.raw_query)
        if target and not target.sku and target.goal.kind:
            state = GracefulReply(agent, target.goal, budget, bus, classify_task(intent.raw_query).kind)
    token = _current.set(state)
    try:
        yield state
    finally:
        if state:
            state.active = False
        _current.reset(token)


class GracefulReply:
    def __init__(self, agent, goal, budget, bus, kind="catalog"):
        self.agent, self.goal, self.budget, self.bus = agent, goal, budget, bus
        self.owner = _owner()
        self.active = True
        self.pending = False
        self.lines = []
        self.enforce = budget.policy.mode == "enforce"
        self.shadow = dict(budget.policy.graceful_shadow).get(kind)
        self.summary = budget.degradation = {
            "kind": kind, "decision_count": 0, "shadow_changes": 0,
            "mode": "normal", "reason": "none", "verified": 0, "preview_ms": None,
            "applied": False, "would_compact": False, "would_fallback": False,
        }

    def observe(self, event):
        if not self.active or event.shopping_session_id != self.owner[1]:
            return
        data = event.payload if isinstance(event.payload, dict) else {}
        if event.type == "agent.dispatch" and data.get("agent") == "search_agent":
            return
        if event.type == "tool.result" and data.get("tool") == "task_dispatch" and data.get("agent") == "search_agent":
            return
        if event.type in {"agent.dispatch", "confirmation.required", "confirmation.resolved", "ui.surface"}:
            self.active = False
        if event.type not in {"tool.invoke", "tool.result"}:
            return
        if data.get("tool") != "product_search_tool" or data.get("error"):
            self.active = False
        elif event.type == "tool.invoke":
            # 重叠批次无法仅凭完成次序确定最终证据，交还原流程。
            if self.pending:
                self.active = False
            self.pending = True
            self.lines.clear()
            self.summary["verified"] = 0

    def accept(self, spec, result, plan):
        """从真实工具返回路径调用。事件、模型正文和历史引用均不能单独生成证据。"""
        if not self.pending:
            return
        self.pending = False
        goal = self.goal
        if (spec.exact_identifiers() or result.get("recall_strategy") == "exact_id_lookup"
                or spec.ship_to != goal.destination or spec.price_max_major != goal.budget
                or (goal.currency and goal.currency != spec.target_currency)
                or (spec.product_type and spec.product_type != goal.kind)
                or (plan and plan.get("action") not in {"compare", "expand", "clarify"})):
            return
        seen = set()
        lines = []
        for card in result.get("hits", []):
            if not isinstance(card, dict) or _evidence_gap(card, spec, goal.kind):
                continue
            product = card["product_id"]
            sku = card["default_sku_id"]
            key = card.get("canonical_product_id") or product
            if (not all(isinstance(v, str) for v in (key, product, sku, card["currency"]))
                    or key in seen or not re.fullmatch(r"P[0-9]{4,}", product)
                    or not re.fullmatch(product + r"-S[0-9]+", sku)
                    or not re.fullmatch(r"[A-Z]{3}", card["currency"])):
                continue
            seen.add(key)
            # 商品标题可能携带外部文本。只展示固定字段，按编号对应已下发的商品卡。
            line = f"- {sku} · 单价 {card['price_major']} {card['currency']}"
            if spec.quantity != 1:
                line += f"，{spec.quantity} 件商品合计 {card['pricing']['subtotal_major']} {card['currency']}"
            if spec.ship_to:
                quote = card["landed_price"]
                line += f"，寄往 {spec.ship_to} 的预估到手价 {quote['landed_total_major']} {card['currency']}"
            lines.append(line)
            if len(lines) >= min(5, goal.count):
                break
        self.lines = lines
        self.summary["verified"] = len(lines)
        if lines:
            if self.summary["preview_ms"] is None:
                self.summary["preview_ms"] = self.budget.elapsed_ms()
            self._progress("preview")

    def _progress(self, stage):
        if self.enforce:
            self.bus.publish(self.owner[1], "response.progress", {"stage": stage, "count": len(self.lines)})

    def ready(self, agent):
        return (agent is self.agent and current_reply() is self and bool(self.lines)
                and not self.pending and not agent.state.has_awaiting_tool_calls(agent.name))

    def decide(self):
        work = self.budget.available_ms()
        # 只减少可选取证。预测不足时使用已有回答预留作为保守阈值。
        prediction = None
        if self.budget.policy.adaptive_enabled:
            sample = self.budget.predictor.predict(("retrieval", "product_search_tool"))
            if sample.samples >= self.budget.policy.min_samples:
                prediction = max(sample.p95_ms, sample.ewma_ms)
        context = dict(work_ms=work, answer_ms=self.budget.policy.answer_ms, retrieval_ms=prediction,
                       verified=len(self.lines), requested=self.goal.count)
        action = CURRENT.action(**context)
        alternative = self.shadow.action(**context) if self.shadow else None
        self.summary["decision_count"] += 1
        self.summary["shadow_changes"] += int(alternative is not None and action != alternative)
        self.summary["last_decision"] = dict(context, action=action, shadow=alternative)
        # 受控评测可从诊断流取得决策点，不发送商品字段、买家文字或身份。
        from app.infrastructure.context_usage import record_context_diagnostic
        record_context_diagnostic({"type": "degradation_decision", "kind": self.summary["kind"],
                                   "mode": self.budget.policy.mode, **self.summary["last_decision"]})
        if action == "partial":
            self.summary["would_fallback"] = True
            return "partial" if self.enforce else "normal"
        if action == "compact":
            self.summary["would_compact"] = True
            if self.enforce:
                reason = "retrieval_prediction" if prediction and prediction > work else "low_budget"
                self.summary.update(mode="compact", reason=reason, applied=True)
                self._progress("compact")
                return "compact"
        return "normal"

    def partial(self, reason):
        self.summary.update(mode="partial", reason=reason, applied=True, would_fallback=True)
        self._progress("partial")
        return ("本轮比较尚未完成，先列出已核对的规格和报价。\n\n"
                + "\n".join(self.lines)
                + "\n\n其余候选尚未核实。价格和库存可能变化，下单前请重新确认。"
                  "你可以指定其中一个规格继续比较。")
