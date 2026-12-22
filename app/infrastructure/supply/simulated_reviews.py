"""仅本地合成，引用为模拟条目编号，不对应真实评价。"""
from datetime import datetime, timedelta

from app.domain.catalog.ports.review_risk import Observation, ReviewBatch, ReviewScope

HOODIE = ReviewScope("P820010", "YF110", "P820010-S1")
SHIRT = ReviewScope("P820021", "YF121", "P820021-S2")
SPECS = {HOODIE: "连帽卫衣 灰色 M码", SHIRT: "浅蓝 棉 牛津纺 M码"}


class SimulatedReviews:
    async def read(self, scope: ReviewScope, now: datetime) -> ReviewBatch:
        if scope not in SPECS:
            return ReviewBatch(False, now, ())
        labels = (("fit", "fabric"), ("fit",), (), ("fading", "finish")) if scope == HOODIE else (
            ("finish",), (), ("fabric", "finish"),
        )
        rows = tuple(
            Observation(scope, f"demo-{i}", str(i), now - timedelta(days=i), topics)
            for i, topics in enumerate(labels, 1 if scope == HOODIE else 5)
        )
        return ReviewBatch(True, now + timedelta(minutes=5), rows)
