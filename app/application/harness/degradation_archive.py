"""RSI 降级实验归档。重新计算后才投影固定聚合字段，禁止从归档加载代码或运行配置。"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
import json

from app.application.harness.degradation_learning import Study, digest, evaluate, train


def _load(path):
    if not path.is_file() or path.resolve() != path or path.stat().st_size > 12_000_000:
        raise ValueError("实验文件不可用")
    return json.loads(path.read_text(encoding="utf8"))


def _save(path, obj):
    with path.open("x", encoding="utf8") as handle:
        json.dump(obj, handle, ensure_ascii=False, sort_keys=True, allow_nan=False, indent=2)


def write_study(study, folder, source, *, replay=None):
    _save(folder/"matrix.json", study.model_dump())
    frozen = train(study)
    _save(folder/"frozen.json", frozen)
    report = evaluate(study, frozen)
    _save(folder/"benefit.json", report)
    meta = {"version": "degradation-archive-v1", "source": source, "benefit_sha256": digest(report)}
    if replay is not None:
        meta["replay"] = replay
    _save(folder/"degradation.json", meta)
    return report


def run(study, folder, source):
    folder.mkdir(parents=True, exist_ok=False)
    return write_study(study, folder, source)


def verify(folder):
    folder = folder.resolve(strict=True)
    study = Study.model_validate(_load(folder/"matrix.json"))
    frozen = train(study)
    if digest(frozen) != digest(_load(folder/"frozen.json")):
        raise ValueError("冻结候选与训练数据不一致")
    report = evaluate(study, frozen)
    archive = _load(folder/"degradation.json")
    if (not isinstance(archive, dict) or archive.get("version") != "degradation-archive-v1"
            or digest(report) != archive.get("benefit_sha256")
            or digest(report) != digest(_load(folder/"benefit.json"))):
        raise ValueError("留出验证与归档不一致")
    if "replay" not in archive and (folder/"plan.json").exists():
        raise ValueError("回放归档缺少账本引用")
    if "replay" in archive:
        from app.application.harness.degradation_acceptance import acceptance
        plan = _load(folder/"plan.json")
        if (not isinstance(plan, dict) or plan.get("source") != archive.get("source")
                or digest(plan.get("environment")) != digest(study.model_dump(exclude={"rows"}))
                or digest(plan.get("frames")) != study.dataset_sha256
                or plan.get("requests") != 2 * len(study.rows)):
            raise ValueError("回放计划与矩阵不一致")
        summary = acceptance(study, report)
        if (archive["replay"] != replay_files(folder) or digest(summary) != digest(_load(folder/"acceptance.json"))
                or digest(frozen) != digest(_load(folder/"training.json"))):
            raise ValueError("回放账本与验收结果不一致")
        report["acceptance"] = summary
    return report


def replay_files(folder):
    from hashlib import sha256
    result = {}
    for name in ("plan.json", "attempts.jsonl", "training.json", "acceptance.json", "failures.jsonl"):
        file = folder/name
        if not file.is_file() or file.resolve() != file or file.stat().st_size > 12_000_000:
            raise ValueError("回放证据文件不可用")
        result[name] = sha256(file.read_bytes()).hexdigest()
    return result


def project(report):
    groups = []
    for kind, group in report["groups"].items():
        point = group["validation"]
        groups.append({"kind": kind, "rule": group["rule"], "families": point["families"],
                       "changed": point.get("changed_families", 0), "blocked": point["blocked"],
                       "saved": point.get("saved"), "losses": point.get("completion_losses"),
                       "harm": point.get("harmed_vs_normal")})
    result = {"id": report["matrix_sha256"], "execution": report["execution"],
              "groups": groups, "published": False, "benefit_confirmed": False}
    if "acceptance" in report:
        result["acceptance"] = report["acceptance"]
    return result


@lru_cache(maxsize=4)
def _verified(folder, fingerprint):
    return project(verify(folder))


def latest(root):
    """按约定读取最近一份两级归档。缓存键包含每个文件的内容摘要。"""
    root = Path(root).resolve()
    try:
        paths = [p for p in root.glob("*/*/degradation.json") if p.resolve() == p and p.is_file()]
        if not paths:
            return None
        folder = max(paths, key=lambda p: p.stat().st_mtime_ns).parent
        fingerprint = digest([_load(folder/name) for name in
                              ("matrix.json", "frozen.json", "benefit.json", "degradation.json")])
        if "replay" in _load(folder/"degradation.json"):
            fingerprint = digest([fingerprint, replay_files(folder)])
        return _verified(folder, fingerprint)
    except (OSError, ValueError, TypeError, RuntimeError, OverflowError):
        return {"invalid": True}
