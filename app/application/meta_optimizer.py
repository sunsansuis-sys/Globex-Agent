"""有界的证据驱动迭代。运行与离线复核共用同一决策函数。"""
from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

from app.application import trajectory_analysis
from app.application.critic import CriticAgent
from app.application.skill_optimizer import distill, read, require
from app.domain.learning import canonical, digest
from app.domain.meta_optimization import Plan, after_assessment, content_key, preflight
from app.domain.rsi_progress import ImprovementHistory
from app.domain.skill_optimization import SEARCH, extract_rules
from app.infrastructure.capability_registry import validate
from app.infrastructure.critic_reviewer import AgentScopeReviewer
from app.infrastructure.trajectory_sources import digest as file_digest
from scripts import critic, skill_optimizer, trajectory


def _snapshot(source, target, names):
    target.mkdir()
    for name in names:
        (target / name).write_bytes(read(source, name))


def _experiment(folder):
    manifest = json.loads(read(folder, "manifest.json"))
    settings = {k: manifest.get(k) for k in (
        "model", "gateway_sha256", "dataset_sha256", "profile", "repetitions", "selected_ids")}
    settings["source_sha256"] = manifest.get("source", {}).get("sha256")
    return digest(settings) if all(settings.values()) else None


def prepare(root, *, manifest=None, trajectory_dir=None, critic_dir=None, baseline_skill=None, **options):
    if (manifest is None) == (trajectory_dir is None):
        raise ValueError("必须指定一种轨迹来源")
    base = None
    if baseline_skill is not None:
        base = validate(json.loads(baseline_skill.read_bytes()))
        require(base["kind"] == "skill" and base["allowed_tools"] == [SEARCH], "基线必须是只读商品检索方案")
    plan = Plan(**options, archived_critic=critic_dir is not None,
                baseline_sha256=digest(base) if base else None)
    first = root / "round-01"
    first.mkdir()
    if base:
        (root / "initial-skill.json").write_text(canonical(base), encoding="utf8")
    if manifest is not None:
        require(json.loads(manifest.read_bytes()).get("source_stable", True) is True, "输入评测期间源码发生变化")
        trajectory.generate(first/"trajectory", manifest=manifest)
    else:
        critic.load_bundle(trajectory_dir)
        _snapshot(trajectory_dir, first/"trajectory",
                  ("manifest.json", "summary.json", "trajectories.jsonl", "failures.json", "report.html"))
    summary, _, identity = critic.load_bundle(first/"trajectory")
    require(summary.get("source_status") != "unstable", "输入评测期间源码稳定性未确认")
    if critic_dir is not None:
        _review_stats(critic_dir, identity)
        _snapshot(critic_dir, first/"critic",
                  ("manifest.json", "summary.json", "reviews.json", "proposals.json", "attempts.jsonl", "report.html"))
    (root/"plan.json").write_text(canonical(asdict(plan)), encoding="utf8")
    return plan


def _review_stats(folder, identity):
    receipt = json.loads(read(folder, "manifest.json"))
    require(receipt["trajectory_manifest_sha256"] == identity and receipt["schema_version"] == "critic-v1"
            and receipt["diagnostic_only"] is True, "反思和轨迹未绑定")
    for name in ("summary.json", "reviews.json", "proposals.json", "attempts.jsonl", "report.html"):
        require(receipt["outputs"][name] == file_digest(read(folder, name)), "反思证据指纹不匹配")
    stats = json.loads(read(folder, "summary.json"))
    require(stats["mode"] in ("model", "rules") and type(stats["review_calls"]) is int
            and stats["review_calls"] == len(read(folder, "attempts.jsonl").splitlines()), "模型复核记录不完整")
    return stats


def _validate_feedback(source, summary, rows):
    info, expected = trajectory_analysis.analyze(manifest=source)
    require(canonical(rows) == canonical(expected)
            and canonical(summary) == canonical(trajectory_analysis.summarize(info, expected)),
            "本轮反馈不是上轮实际评测结果")


class MetaOptimizer:
    def __init__(self, root: Path, plan: Plan, *, replay=False):
        self.root, self.plan, self.replay = root, plan, replay
        self.baseline = root/"initial-skill.json" if plan.baseline_sha256 else None
        self.base_hash = plan.baseline_sha256
        self.seen = set()
        self.reviews = 0
        self.experiment = None
        self.progress = ImprovementHistory()
        self.history = []
        self.stage = "prepare"

    def _base(self):
        if self.baseline is None:
            return None
        doc = validate(json.loads(self.baseline.read_bytes()))
        require(digest(doc) == self.base_hash, "冻结基线发生变化")
        return doc

    async def run(self):
        for number in range(1, self.plan.max_rounds+1):
            entry = {"number": number}
            self.history.append(entry)
            decision = await self._step(entry)
            if number > 1 and decision in {"no_evidence", "no_change", "excluded"}:
                decision = "unresolved"
            entry["decision"] = decision
            if decision != "retry":
                break
        selected = None
        if decision == "review_candidate":
            selected = {"round": number, "sha256": entry["candidate_sha256"]}
        return {"schema_version": "meta-optimizer-v1", "diagnostic_only": True, "published": False,
                "selected_for_review": selected, "decision": decision, "rounds": self.history,
                "baseline_sha256": self.base_hash, "new_review_groups": self.reviews,
                "plan": asdict(self.plan)}

    async def _step(self, entry):
        number = entry["number"]
        folder = self.root / f"round-{number:02d}"
        traces, review, skill = folder/"trajectory", folder/"critic", folder/"skill"
        self.stage = "trajectory"
        if number > 1:
            source = self.root / f"round-{number-1:02d}" / "skill/evaluation/manifest.json"
            if not self.replay:
                trajectory.generate(traces, manifest=source)
        summary, rows, identity = critic.load_bundle(traces)
        if number > 1:
            _validate_feedback(source, summary, rows)
        entry.update(source=summary["source"], runs=summary["runs"], trajectory_sha256=identity)
        self.stage = "critic"
        # 对安全、服务和缺证记录先作本地检查，不因其他业务行符合条件而向模型提交整批。
        local = await CriticAgent().review(summary, rows)
        stop = preflight(summary, local["summary"]["routes"])
        archived = number == 1 and self.plan.archived_critic
        remaining = self.plan.max_reviews - self.reviews
        eligible, _ = extract_rules(local["proposals"], rows, summary["source"])
        use_model = self.plan.with_model and not stop and bool(eligible)
        if not archived and use_model and remaining == 0:
            return "review_limit"
        if not archived and not self.replay:
            reviewer = AgentScopeReviewer() if use_model else None
            try:
                await critic.generate(traces, review, reviewer=reviewer, max_reviews=max(1, remaining))
            finally:
                if reviewer:
                    await reviewer.close()
        stats = _review_stats(review, identity)
        if not archived:
            require(stats["mode"] == ("model" if use_model else "rules")
                    and stats["review_calls"] <= remaining, "复核模式或组数不匹配")
            self.reviews += stats["review_calls"]
        entry.update(critic_mode=stats["mode"], archived=archived, routes=stats["routes"],
                     proposals=stats["proposals"], review_groups=stats["review_calls"])
        if stats["incomplete"]:
            return "critic_error" if stats["routes"].get("model_error") else "review_limit"
        self.stage = "distill"
        expected, docs = await distill(review, traces, self._base())
        if stop:
            return stop
        if not docs:
            return expected["status"]
        key = content_key(docs["candidate"])
        entry.update(checks=list(expected["matches"]), content_sha256=key)
        if key in self.seen:
            return "repeat"
        self.seen.add(key)
        self.stage = "evaluation"
        if not self.replay:
            await skill_optimizer.generate(critic=review, trajectory=traces, output=skill,
                                           baseline_skill=self.baseline, evaluate_profile=self.plan.evaluate)
        result = skill_optimizer.verify(skill)
        require(all(canonical(result[k]) == canonical(v) for k, v in expected.items()),
                "评测文档与本轮提炼结果不匹配")
        if not self.baseline:
            self.baseline = skill/"baseline.json"
            self.base_hash = result["documents"]["baseline"]
        self._base()
        require(result["documents"]["baseline"] == self.base_hash, "对照版本已变化")
        assessment = result["assessment"]
        require(assessment.get("profile") == self.plan.evaluate, "评测档位不匹配")
        entry.update(candidate_sha256=result["documents"]["candidate"], version=docs["candidate"]["version"],
                     assessment={k: v for k, v in assessment.items() if k != "pairs"})
        decision = after_assessment(assessment, number, self.plan.max_rounds)
        if assessment["decision"] not in {"blocked", "not_run"}:
            context = _experiment(skill/"evaluation")
            entry["experiment_sha256"] = context
            if context is None or (self.experiment is not None and context != self.experiment):
                return "environment_changed"
            self.experiment = context
            rows = json.loads(read(skill/"evaluation", "results.json"))
            calls = sum(len(row["usage"]) for row in rows if row["execution"] == "real_model")
            entry["outcome"] = self.progress.observe(assessment["pairs"], assessment["metrics"], calls)
            # 当前对照也失败时，单轮损失数可能为零。不能把曾经通过的场景悄悄丢掉。
            if entry["outcome"]["hidden"] and decision == "review_candidate":
                return "history_gap"
        # 归档模型结论可复用，但后续轮次不能在无授权时改用规则替代模型复核。
        if decision == "retry" and archived and stats["mode"] == "model" and not self.plan.with_model:
            return "unresolved"
        return decision
