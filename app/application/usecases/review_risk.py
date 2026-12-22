"""模拟统计，不参与排序。开发集冻结前，所有样本仅展示有限观察。"""
import re
from dataclasses import asdict
from datetime import datetime, timedelta

from app.domain.catalog.ports.review_risk import ReviewReader, ReviewScope

TOPICS = ("fit", "fabric", "fading", "finish")


async def summarize_reviews(reader: ReviewReader, scope: ReviewScope, now: datetime) -> dict | None:
    if not all(value.strip() for value in asdict(scope).values()):
        return None
    batch = await reader.read(scope, now)
    if batch.allow_summary is not True or batch.retain_until <= now:
        return None
    start = now - timedelta(days=90)
    rows = [r for r in batch.rows if r.scope == scope]
    revoked = {r.duplicate_group for r in rows if r.withdrawn}
    revoked_refs = {r.ref for r in rows if r.withdrawn}
    samples = {}
    groups = set()
    for row in sorted(rows, key=lambda r: r.observed_at, reverse=True):
        if (not row.relevant or row.ref in revoked_refs or not start <= row.observed_at <= now or not row.duplicate_group
                or row.duplicate_group in revoked or row.duplicate_group in groups
                or not re.fullmatch(r"demo-[1-9][0-9]{0,5}", row.ref)
                or any(label not in TOPICS for label in row.labels)):
            continue
        if row.ref in samples:
            return None
        groups.add(row.duplicate_group)
        samples[row.ref] = set(row.labels)
    if not samples:
        return None
    topics = []
    for topic in TOPICS:
        refs = [ref for ref, labels in samples.items() if topic in labels]
        if refs:
            topics.append(dict(topic=topic, mentions=len(refs), evidence_refs=refs))
    if not topics:
        return None
    return dict(**asdict(scope), scope="sku", source="simulation", limited=True,
                window=[start.isoformat(), now.isoformat()], expires_at=batch.retain_until.isoformat(),
                sample_size=len(samples), topics=topics, evidence_refs=list(samples))
