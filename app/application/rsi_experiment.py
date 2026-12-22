"""先冻结整条实验谱系，再逐代与同一 G0 配对。实验不写入正式能力或审核库。"""
from __future__ import annotations

import json
from html import escape
from pathlib import Path

from app.application.skill_optimizer import compare, require
from app.application.cost_attribution import experiment_costs
from app.domain.learning import canonical, digest
from app.domain.meta_optimization import content_key
from app.domain.rsi_benefit import LABELS, paired_result, signal, summarize
from app.domain.rsi_progress import ImprovementHistory
from app.domain.skill_optimization import RULES
from app.infrastructure.settings import load_settings
from app.infrastructure.trajectory_sources import digest as sha
from scripts import critic, meta_optimizer, skill_optimizer
from scripts.eval.harness.contracts import assert_output_path
from scripts.eval.skill_gate import frozen_source, verify_report
from scripts.eval.skill_suite import load_suite

MAX_GENERATIONS = len(RULES)
SCHEMA = "rsi-experiment-v1"


def _file(path):
    require(path.resolve() == path and path.is_file(), "实验文件缺失或路径越界")
    return path.read_bytes()


def _json(path):
    return json.loads(_file(path))


def _save(path, value):
    with path.open("xb") as handle:
        handle.write(canonical(value).encode())


def environment():
    config = load_settings(require_llm_key=False)
    return {"model": digest(config.llm_model), "gateway": digest(config.llm_base_url),
            "source": frozen_source()["sha256"], "suite": digest(load_suite())}


def _check_environment(meta, expected):
    require({"model": digest(meta["model"]), "gateway": meta["gateway_sha256"],
             "source": meta["source"]["sha256"], "suite": meta["dataset_sha256"]} == expected
            and digest(meta["source"]["files"]) == expected["source"], "模型、网关、源码或数据集发生变化")


def _skill(root, n):
    return root/"lineage"/f"g{n:02d}"/"round-01"/"skill"


def _generation(root, n, summary, previous):
    require(summary["decision"] == "draft" and len(summary["rounds"]) == 1
            and not summary["plan"]["with_model"] and not summary["plan"]["evaluate"]
            and not summary["plan"]["archived_critic"], "每代需有独立新增规则，且只允许离线提炼")
    folder = _skill(root, n)
    info, rows, trace = critic.load_bundle(folder.parent/"trajectory")
    require(info["source"] == "skill" and info["source_status"] == "completed"
            and info["profile"] in {"smoke","dev","diagnostic","all"} and not info["missing_runs"]
            and all(r["split"] == "dev" for r in rows), "仅接受完整的开发集 Skill 轨迹")
    base = _json(folder/"baseline.json")
    candidate = _json(folder/"candidate.json")
    if previous:
        require(digest(base) == previous[-1]["candidate"], "代际父版本不匹配")
    require(trace not in {p["trace"] for p in previous}
            and content_key(candidate) not in {p["content"] for p in previous}, "重复轨迹或重复候选")
    additions = _json(folder/"summary.json")["changes"]
    checks = [k for k,(title,_,_) in RULES.items() if any(s.startswith(f"【{title}】") for s in additions)]
    require(checks and digest(candidate) == summary["rounds"][0]["candidate_sha256"], "新增内容不符")
    return {"generation": n, "parent": digest(base), "candidate": digest(candidate), "trace": trace,
            "content": content_key(candidate), "checks": checks,
            "receipt": sha(_file(folder.parent.parent/"manifest.json"))}


async def prepare(root, traces, profile="smoke", baseline=None):
    require(profile in {"dev", "smoke"} and 2 <= len(traces) <= MAX_GENERATIONS,
            f"请按顺序指定 2 至 {MAX_GENERATIONS} 份开发轨迹和 smoke 或 dev 档位")
    root = assert_output_path(root)
    root.mkdir(parents=True, exist_ok=False)
    lineage = []
    plan = {"schema": SCHEMA, "profile": profile, "environment": environment(), "lineage": lineage}
    for n, trace in enumerate(traces, 1):
        folder = _skill(root,n)
        summary = await meta_optimizer.generate(folder.parent.parent, trajectory_dir=trace, baseline_skill=baseline)
        lineage.append(_generation(root, n, summary, lineage))
        baseline = folder/"candidate.json"
    _save(root/"experiment.json", plan)
    return _projection(_checkpoint(root, plan, [], [], write=True), ImprovementHistory())


def _render(summary):
    def row(p):
        n = p["generation"]
        interval = p["ci95_pp"]
        ci = f'{interval[0]:+.2f} 至 {interval[1]:+.2f}' if interval else "未估计"
        retain = f'{p["historical_fixes"]-p["lost_from_history"]}/{p["historical_fixes"]}' if p["historical_fixes"] else "—"
        metrics = p["metrics"]
        base, candidate = metrics["baseline"], metrics["candidate"]
        return (f'<tr><td><a href="../../measurements/g{n:02d}/evaluation/report.html">G{n}</a></td>'
                f'<td>{base["passed"]}/{base["runs"]} → {candidate["passed"]}/{candidate["runs"]}</td>'
                f'<td>{p["quality_pp"]:+.2f}</td><td>{ci}</td><td>{p["wins"]} / {p["losses"]}</td>'
                f'<td>{retain}</td><td>{p["saved_tokens"]:+,}</td><td>{p["saved_ms"]/1000:+.2f}</td></tr>')
    chain = "".join(f'<li><a href="../../lineage/g{p["generation"]:02d}/report.html">G{p["generation"]}</a>'
                    f'　{escape("、".join(RULES[k][0] for k in p["checks"]))}　'
                    f'<code>{p["parent"][:12]} → {p["candidate"][:12]}</code></li>' for p in summary["lineage"])
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>RSI 长期演进实验</title>
<style>body{{font:15px/1.8 system-ui;color:#142444;background:#f4f7fc;max-width:1100px;margin:4% auto;padding:16px}}
section{{background:white;border:1px solid #dce4f2;padding:20px;border-radius:15px;margin:12px 0;overflow:auto}}
th,td{{text-align:left;padding:10px;white-space:nowrap;border-bottom:1px solid #eee}}a,h2{{color:#2354d9}}
table{{border-collapse:collapse;width:100%}}code{{overflow-wrap:anywhere}}</style>
<h1>RSI 长期演进实验</h1><p>{summary['profile']} · 固定基线 G0　<code>{summary['baseline'][:16]}</code></p>
<section><h2>{LABELS[summary['status']]}</h2>已完成 {len(summary['points'])} / {len(summary['lineage'])} 代，
已核验检索请求 {summary['calls']} 次，双臂合计 {summary['total_tokens']:,} Token。
按末代差值估算抵消评测消耗所需检索次数为 {summary['break_even_runs'] or '未知'}。生产收益尚未确认。</section>
<section><table><tr><th>代次</th><th>通过次数</th><th>差值 pp</th><th>95% 区间 pp</th><th>改对 / 退化</th>
<th>历代修复保留</th><th>节省 Token</th><th>节省 P95 秒</th></tr>{''.join(row(p) for p in summary['points'])}</table>
<p>每代重测 G0。正的节省值表示消耗或耗时下降。按家族配对重采样，冒烟不估计区间。点击代次查看原始评测。</p></section>
<section><h2>冻结的演进顺序</h2><ol>{chain}</ol><a href="summary.json">逐代摘要</a> · <a href="../../experiment.json">实验计划</a></section></html>"""


def _checkpoint(root, plan, points, receipts, *, write, pending=False):
    summary = summarize(plan, points)
    folder = root/"checkpoints"/f"g{len(points):02d}"
    staged = folder.with_name("."+folder.name+".pending")
    require(folder.resolve() == folder and staged.resolve() == staged, "快照路径越界")
    payload = {"summary.json": canonical(summary).encode(), "report.html": _render(summary).encode()}
    manifest = {"plan": digest(plan), "measurements": receipts,
                "files": {name: sha(data) for name,data in payload.items()}}
    payload["manifest.json"] = canonical(manifest).encode()
    if write:
        require(not folder.exists(), "已有同代快照")
        staged.mkdir(parents=True, exist_ok=False)
    for name, data in payload.items():
        if write:
            with (staged/name).open("xb") as handle:
                handle.write(data)
        else:
            require(_file((staged if pending else folder)/name) == data, "实验快照与重算结果不符")
    if write:
        staged.rename(folder)
    return summary


def _measurement(root, n, plan, history, progress):
    folder = root/"measurements"/f"g{n:02d}"/"evaluation"
    require(folder.resolve() == folder, "评测目录不能是链接")
    documents = {"baseline": _json(_skill(root,1)/"baseline.json"),
                 "candidate": _json(_skill(root,n)/"candidate.json")}
    require(all(_json(folder.parent/(k+".json")) == v for k,v in documents.items()),
            "测量时的版本副本不一致")
    meta = _json(folder/"manifest.json")
    _check_environment(meta, plan["environment"])
    assessment = compare(folder, documents, plan["profile"])
    require(assessment["decision"] != "blocked", "请求账本、执行、工具或安全契约存在异常")
    rows = _json(folder/"results.json")
    previous, earlier = history
    point, wins = paired_result(rows, assessment["metrics"], plan["profile"], previous, earlier)
    progress.observe(assessment["pairs"], assessment["metrics"], point["calls"])
    point["generation"] = n
    receipt = {name: sha(_file(folder/name)) for name in (*skill_optimizer.EVAL_FILES,
               "report.html","summary.json","failures.json","validation.json","source.tar.gz")}
    return point, (wins, earlier | previous), receipt


async def _replay(root, *, recover=False, progress=None):
    progress = progress or ImprovementHistory()
    plan = _json(root/"experiment.json")
    require(plan["schema"] == SCHEMA and plan["profile"] in {"smoke", "dev"}
            and 2 <= len(plan["lineage"]) <= MAX_GENERATIONS, "实验计划格式错误")
    lineage, points, receipts, history = [], [], [], (set(), set())
    for n, item in enumerate(plan["lineage"], 1):
        folder = _skill(root,n).parent.parent
        require(folder.resolve() == folder, "谱系目录不能是链接")
        generation = _generation(root, n, await meta_optimizer.verify(folder), lineage)
        require(generation == item, "候选谱系指纹不一致")
        lineage.append(generation)
    summary = _checkpoint(root, plan, points, receipts, write=False)
    promote = None
    for n in range(1, len(lineage)+1):
        path = root/"measurements"/f"g{n:02d}"
        checkpoint = root/"checkpoints"/path.name
        staged = checkpoint.with_name("."+path.name+".pending")
        require(all(p.resolve() == p for p in (path, checkpoint, staged)), "代次目录不能是链接")
        if not path.exists():
            require(not checkpoint.exists() and not staged.exists(), "快照缺少对应测量，禁止重复评测")
            continue
        require(n == len(points)+1 and promote is None, "代次不连续")
        require(not (path/"failure.json").exists(), "测量存在失败记录")
        if staged.exists():
            require(recover and not checkpoint.exists(), "发现待核对快照，请离线执行 recover")
            promote = staged, checkpoint
        point, history, receipt = _measurement(root, n, plan, history, progress)
        points.append(point)
        receipts.append(receipt)
        summary = _checkpoint(root, plan, points, receipts, write=False, pending=bool(promote))
    if recover:
        require(promote is not None, "没有可恢复的完整待核对快照")
        staged, checkpoint = promote
        staged.rename(checkpoint)
    return plan, summary, receipts, history


async def _verified_view(root, *, recover=False):
    progress = ImprovementHistory()
    _, summary, _, _ = await _replay(root.resolve(strict=True), recover=recover, progress=progress)
    return _projection(summary, progress)


async def verify(root):
    return await _verified_view(root)


async def recover(root):
    """仅提交原本已完整写入的末代快照，不补造缺失证据，也不执行评测。"""
    return await _verified_view(root, recover=True)


def stability(points, progress=None):
    """保留逐代风险，避免后续改善或冒烟状态掩盖历史退化。"""
    return {"regressions": ([r["number"] for r in progress.rounds if r["state"] == "regression"]
                            if progress else [p["generation"] for p in points if signal(p) == "regression"]),
            "overheads": [p["generation"] for p in points if p["saved_tokens"] < 0 or p["saved_ms"] < 0],
            "latestLost": points[-1]["lost_from_history"] if points else None}


def _projection(summary, progress):
    # 附加诊断不重写原快照。最后一代仍有历史缺口时不展示可抵消成本的估计。
    view = {**summary, "outcomes": progress.summary(), "stability": stability(summary["points"], progress)}
    if progress.rounds and progress.rounds[-1]["hidden"]:
        if summary["profile"] == "dev" and len(summary["points"]) == len(summary["lineage"]):
            view["status"] = "regression"
        view["break_even_runs"] = None
    return view


async def outcomes(root):
    view = await verify(root)
    return {"id": view["id"], "profile": view["profile"], "status": view["status"],
            "stability": view["stability"], **view["outcomes"]}


async def catalog(root):
    """与元优化报告一致，支持直接归档或分组归档，不递归进入代际证据。"""
    root = Path(root).resolve()
    candidates = []
    if root.is_dir():
        for group in root.iterdir():
            if not group.is_dir() or group.resolve() != group:
                continue
            folders = (group,) if (group/"experiment.json").is_file() else group.iterdir()
            for folder in folders:
                plan = folder/"experiment.json"
                if (folder.is_dir() and folder.resolve() == folder and plan.is_file()
                        and plan.resolve() == plan):
                    candidates.append((folder.stat().st_mtime_ns, folder))
    results, skipped = [], 0
    for _, folder in sorted(candidates, reverse=True)[:8]:
        try:
            progress = ImprovementHistory()
            _, summary, receipts, _ = await _replay(folder, progress=progress)
            result = _projection(summary, progress)
            # 派生视图与原始快照分离，保留历史实验的签名和指纹。
            result["costs"] = experiment_costs(folder, result, receipts)
            result["label"] = LABELS[result["status"]]
            for entry in result["lineage"]:
                entry["titles"] = [RULES[k][0] for k in entry["checks"]]
            result["archive"] = digest([folder.relative_to(root).as_posix(), result["id"]])
            results.append(result)
        except (ValueError, KeyError, TypeError, AttributeError, IndexError, OSError, OverflowError, RecursionError):
            skipped += 1
    return {"experiments": results, "skipped": skipped, "older": max(0,len(candidates)-8)}


async def measure(root, profile, *, remaining=False, stop_on_regression=False, max_stagnant=None):
    root = root.resolve(strict=True)
    progress = ImprovementHistory()
    plan, summary, receipts, history = await _replay(root, progress=progress)
    require(profile == plan["profile"], "执行档位必须与冻结计划一致")
    points = summary["points"]
    require(len(points) < len(plan["lineage"]), "实验已经完成")
    # 同参数批处理重启仍须尊重上一代的停止点。复核后可显式单代续测。
    options = dict(stop_on_regression=stop_on_regression, max_stagnant=max_stagnant)
    for n in range(len(points)+1, len(plan["lineage"])+1):
        if progress.stop_reason(**options):
            break
        require(environment() == plan["environment"], "执行环境已变化，请创建新实验")
        work = root/"measurements"/f"g{n:02d}"
        require(work.resolve() == work, "不能使用链接目录")
        work.mkdir(parents=True, exist_ok=False)
        try:
            for arm, i in (("baseline",1),("candidate",n)):
                doc = _json(_skill(root,i)/(arm+".json"))
                expected = plan["lineage"][0]["parent"] if arm == "baseline" else plan["lineage"][n-1]["candidate"]
                require(digest(doc) == expected, "执行时文档已变更")
                _save(work/(arm+".json"),doc)
            await skill_optimizer.evaluate(work, profile)
            point, history, receipt = _measurement(root, n, plan, history, progress)
            points.append(point)
            receipts.append(receipt)
        except BaseException as exc:
            _save(work/"failure.json", {"generation": n, "error": type(exc).__name__, "published": False})
            raise
        # 已完整测量之后的快照写入故障不再伪装成评测失败。
        summary = _checkpoint(root, plan, points, receipts, write=True)
        if not remaining:
            break
    view = _projection(summary, progress)
    if summary["status"] == "partial" and (reason := progress.stop_reason(**options)):
        view["stop_reason"] = reason
    return view


async def audit(root, release):
    """签名留出核验仅由本机 CLI 发起。不会在 Web 进程读取签名密钥。"""
    progress = ImprovementHistory()
    plan, summary, _, _ = await _replay(root.resolve(strict=True), progress=progress)
    require(plan["profile"] == "dev" and len(summary["points"]) == len(plan["lineage"]),
            "只有完整 dev 实验可核验末代留出证据")
    release = release.resolve(strict=True)
    receipt = verify_report(release, plan["lineage"][-1]["candidate"], summary["baseline"])
    _check_environment(_json(release/"manifest.json"), plan["environment"])
    decision = _json(release/"summary.json")["decision"]
    metrics = {k: {"runs": m["runs"], "passed": m["passed"], "p95_ms": m["p95_ms"],
                   "tokens": m["input_tokens"] + m["output_tokens"]} for k,m in decision["arms"].items()}
    point, _ = paired_result(_json(release/"results.json"), metrics, "release")
    return {"experiment": summary["id"], "release_sha256": receipt["receipt_sha256"],
            "development_status": _projection(summary, progress)["status"],
            "history_missing": progress.rounds[-1]["missing"],
            "gate": "PASS", "holdout": point, "signal": signal(point),
            "benefit_confirmed": False, "published": False}
