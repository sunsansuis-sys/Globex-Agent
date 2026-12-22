"""600条Skill评测入口：数据校验、真实SQLite流程、真实模型对照分开计分。"""
from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict
from dataclasses import replace
import html
import json
from pathlib import Path
import random
import statistics
import tarfile

from app.domain.learning import digest
from scripts.eval.harness.contracts import assert_output_path, write_json, ROOT
from scripts.eval.skill_gate import decide, frozen_source, ledger_entries, signing_key, write_receipt, verify_report
from scripts.eval.run_learning import evaluate, aggregate
from scripts.eval.skill_suite import DEFAULT_SUITE, load_suite, validate_suite, select_cases, run_contract, skill_document, publish_fixture, FixtureRegistry


def summary_for(suite, rows, selected, mode, profile, repetitions):
    groups = {}
    for group, title in suite["groups"].items():
        contracts = [r for r in rows if r["group"] == group and r["execution"] == "production_sqlite_contract"]
        arms = {a: [r for r in rows if r["group"] == group and r.get("arm") == a] for a in ("baseline", "candidate")}
        groups[group] = {"title": title, "dataset_cases": 100, "selected_cases": sum(c["group"] == group for c in selected),
                         "contracts": {"runs": len(contracts), "passed": sum(r["passed"] for r in contracts)},
                         **{arm: {"runs": len(items), "passed": sum(r["passed"] for r in items)} for arm, items in arms.items()}}
    models = [r for r in rows if r["execution"] == "real_model"]
    metrics = aggregate(models, [], repetitions=repetitions) if models else None
    # 不把同一模板的10个变体和3次重复当成独立样本。
    families = defaultdict(lambda: defaultdict(list))
    for row in models:
        families[row["family"]][row["arm"]].append(float(row["passed"]))
    differences = [statistics.mean(a["candidate"])-statistics.mean(a["baseline"]) for a in families.values()
                   if len(a["candidate"]) == len(a["baseline"]) == 10*repetitions]
    rng = random.Random(20261003)
    boot = sorted(statistics.mean(rng.choices(differences, k=len(differences))) for _ in range(2000)) if differences else []
    if metrics:
        metrics.pop("paired_scene_ci95", None)
        metrics.pop("success_difference_by_case", None)
        for field in ("release_gate", "strategy_exposure_runs", "treatment_gate"):
            metrics.pop(field, None)
        metrics.update(paired_family_count=len(differences), paired_family_ci95=[boot[49], boot[1949]] if boot else None,
                       comparison_scope="只读检索参数、Skill 正文执行或策略回查，不覆盖完整购物与回答语义")
    executed = {r["case_id"] for r in rows}
    return {"schema_version": "skill-suite-report-v2", "mode": mode, "profile": profile, "groups": groups,
            "dataset_cases": 600, "selected_cases": len(selected), "executed_cases": len(executed),
            "unexecuted_selected_cases": len(selected)-len(executed), "failed_runs": sum(not r["passed"] for r in rows),
            "model_metrics": metrics, "repetitions": repetitions,
            "release_gate": "DIAGNOSTIC", "benefit_confirmed": False,
            "limits": suite["limits"]}


def render(folder, suite, summary, rows):
    esc = lambda x: html.escape(str(x))
    body = []
    for g in summary["groups"].values():
        fields = [g["title"], g["dataset_cases"], g["selected_cases"],
                  f'{g["contracts"]["passed"]}/{g["contracts"]["runs"]}' if g["contracts"]["runs"] else "未执行",
                  f'{g["baseline"]["passed"]}/{g["baseline"]["runs"]}' if g["baseline"]["runs"] else "未执行",
                  f'{g["candidate"]["passed"]}/{g["candidate"]["runs"]}' if g["candidate"]["runs"] else "未执行"]
        body.append("<tr>"+"".join("<td>"+esc(v)+"</td>" for v in fields)+"</tr>")
    # 便于用户检查所有原始问题、状态、正确断言；不需要打开巨大的JSON。
    cards = []
    for c in suite["cases"]:
        sample = {k: c[k] for k in ("query", "history", "reference", "fixture", "expected", "rationale") if k in c}
        cards.append(f'<details data-group="{esc(c["group"])}"><summary>{esc(c["id"])} · {esc(c["split"])}</summary><pre>{esc(json.dumps(sample, ensure_ascii=False, indent=2))}</pre></details>')
    failures = [r for r in rows if not r["passed"]]
    (folder/"report.html").write_text("""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>Skill 600条评测</title>
<style>body{font:16px/1.7 system-ui;max-width:1120px;margin:40px auto;padding:20px;color:#222}table{border-collapse:collapse;width:100%}td,th{padding:12px;border-bottom:1px solid #ddd;text-align:left}pre{white-space:pre-wrap;background:#f5f5f2;padding:16px}summary{cursor:pointer;padding:8px}input{padding:10px;width:95%;margin:18px 0}.note{background:#fff6df;padding:16px}</style>
<h1>Skill评测：6类 × 100条</h1><p>60个场景家族，开发240条、留出360条。同一家族的10个变体不跨集合。</p>
<p class="note">数据检查通过 ≠ 模型通过。模型决策与SQLite流程分别计分，未执行项明确保留。只有带签名且复核通过的正式报告可作为发布凭据，仍需人工审核。</p>"""
        +"<h2>发布门禁 · "+esc(summary["release_gate"])+"</h2><pre>"+esc(json.dumps(summary.get("decision"), ensure_ascii=False, indent=2))+"</pre>"
        +"<p>本次档位："+esc(summary["mode"])+" / "+esc(summary["profile"])+"；执行场景 "+esc(summary["executed_cases"])+" / "+esc(summary["selected_cases"])+"；失败运行 "+esc(summary["failed_runs"])+"。</p>"
        +"<table><tr><th>场景</th><th>总数</th><th>本次选取</th><th>数据库流程</th><th>无Skill/旧版</th><th>有Skill/新版</th></tr>"+"".join(body)+"</table>"
        +"<p>通过/运行次数。重复运行不是新增用例。<a href='summary.json'>汇总</a> · <a href='results.json'>逐次结果</a> · <a href='suite.json'>冻结评测集</a> · <a href='manifest.json'>版本证据</a></p>"
        +"<h2>失败样本</h2><pre>"+esc(json.dumps(failures, ensure_ascii=False, indent=2))+"</pre>"
        +"<h2>指标与边界</h2><pre>"+esc(json.dumps(summary["model_metrics"], ensure_ascii=False, indent=2))+"</pre>"
        +"<p>"+"<br>".join(esc(x) for x in suite["limits"])+"</p><h2>全部600条用例</h2><input id='filter' placeholder='搜索场景、国家、币种、断言或关键词'><section id='cases'>"
        +"".join(cards)+"</section><script>document.querySelector('#filter').addEventListener('input',e=>{const q=e.target.value.toLowerCase();document.querySelectorAll('details').forEach(d=>d.hidden=!d.textContent.toLowerCase().includes(q));});</script></html>")


async def run(args):
    suite = load_suite(args.suite)
    inventory = validate_suite(suite)
    selected = select_cases(suite, args.profile)
    repetitions = 1 if args.profile == "smoke" else suite["repetitions"]
    output = assert_output_path(args.output)
    output.mkdir(parents=True)
    frozen = frozen_source()
    require_release = getattr(args, "require_release", False)
    documents = {"baseline": None, "candidate": None}
    key = None
    manifest = {"status": "running", "source": frozen, "dataset_sha256": digest(suite), "mode": args.mode,
                "profile": args.profile, "selected_ids": [c["id"] for c in selected], "repetitions": repetitions,
                "synthetic": True, "release_gate": "DIAGNOSTIC", "external_model_requests": args.mode == "model"}
    write_json(output/"suite.json", suite); write_json(output/"validation.json", inventory)
    with tarfile.open(output/"source.tar.gz", "w:gz") as archive:
        for name in frozen["files"]:
            archive.add(ROOT/name, arcname=name)
    rows = []
    ledger = output/"attempts.jsonl"
    ledger.touch(exist_ok=False)
    def save():
        summary = summary_for(suite, rows, selected, args.mode, args.profile, repetitions)
        summary.update(status=manifest["status"], source_stable=manifest.get("source_stable"))
        if require_release:
            decision = {"status": "BLOCK", "reasons": [manifest.get("error_type", "正式评测尚未完成")]}
            if manifest["status"] == "completed":
                decision = decide(manifest, documents, rows, suite)
            manifest["release_gate"] = summary["release_gate"] = decision["status"]
            summary["decision"] = decision
        write_json(output/"failures.json", [r for r in rows if not r["passed"]])
        write_json(output/"manifest.json", manifest); write_json(output/"results.json", rows)
        write_json(output/"summary.json", summary); render(output, suite, summary, rows)
        return summary
    save()
    model = None
    try:
        if require_release:
            if args.mode != "model" or args.profile != "release" or not args.candidate_skill or suite != load_suite():
                raise ValueError("正式门禁需要冻结集、model/release 和明确的候选文档")
            key = signing_key()
        if args.mode in {"contracts", "model"}:
            for case in selected:
                if case["adapter"] != "model_search":
                    try:
                        rows.append(await run_contract(case, output/"isolated"/case["id"]))
                    except Exception as error:
                        rows.append({"case_id": case["id"], "group": case["group"], "family": case["family"], "split": case["split"],
                                     "execution": "production_sqlite_contract", "passed": False, "violations": [type(error).__name__]})
            save()
        if require_release and any(not r["passed"] for r in rows):
            manifest.update(status="blocked", error_type="安全或生命周期契约失败，未请求模型")
            return save()
        if args.mode == "model":
            from app.infrastructure.llm import create_chat_model
            from app.infrastructure.settings import load_settings
            from app.infrastructure.capability_registry import validate
            config = replace(load_settings(), data_dir=output/"isolated", llm_fallback_model="", llm_max_retries=0,
                             semantic_cache_enabled=False, redis_url="", queue_enabled=False, otlp_endpoint="", otlp_traces_endpoint="", llm_max_concurrency=1)
            documents = {arm: validate(json.loads(path.read_text(encoding="utf-8"))) if path else None
                         for arm, path in (("baseline", args.baseline_skill), ("candidate", args.candidate_skill))}
            baseline, candidate = documents["baseline"], documents["candidate"]
            if baseline and (not candidate or baseline["kind"] != candidate["kind"] or baseline["id"] != candidate["id"]
                             or baseline["version"] == candidate["version"]):
                raise ValueError("基线与候选必须是同一能力的不同版本")
            manifest.update(model=config.llm_model, gateway_sha256=digest(config.llm_base_url),
                            skill_hashes={a: digest(d) if d else None for a, d in documents.items()},
                            candidate_mode="supplied_"+candidate["kind"] if candidate else "per_case_synthetic_reference",
                            baseline_mode="supplied_"+baseline["kind"] if baseline else "without_skill")
            write_json(output/"skill-documents.json", documents)
            registries = {a: FixtureRegistry() for a in documents}
            for arm, doc in documents.items():
                if doc:
                    publish_fixture(registries[arm], doc)
            model = create_chat_model(config, stream=False)
            for repeat in range(repetitions):
                for index, case in enumerate(selected):
                    if case["adapter"] != "model_search": continue
                    for arm in (("baseline", "candidate") if (index+repeat)%2 == 0 else ("candidate", "baseline")):
                        registry = registries[arm]
                        document = documents[arm] or (skill_document(case) if arm == "candidate" else None)
                        reference = None
                        if document and not documents[arm]:
                            registry = FixtureRegistry()
                            publish_fixture(registry, document)
                        if document and document["kind"] == "skill":
                            reference = registry.load_skill(document["id"], document["version"], available_tools={"product_search_tool"})
                        result = await evaluate({**case, "strict_tool_errors": True}, registry, config, model, repeat, arm, skill_reference=reference)
                        result.update(group=case["group"], family=case["family"], split=case["split"], execution="real_model",
                                      reference_hash=digest(document) if document else None)
                        rows.append(result)
                        with ledger.open("a", encoding="utf-8") as handle:
                            for entry in ledger_entries(result):
                                handle.write(json.dumps(entry, ensure_ascii=False)+"\n")
                        if len(rows) % 20 == 0:
                            save()
                        print(json.dumps({k: result[k] for k in ("case_id", "arm", "passed", "violations")}, ensure_ascii=False), flush=True)
                        await asyncio.sleep(2)
        manifest.update(status="completed", source_stable=frozen_source() == frozen)
    except BaseException as error:
        manifest.update(status="interrupted", error_type=type(error).__name__)
        save()
        raise
    finally:
        if model is not None:
            await model.client.close()
    summary = save()
    if summary["release_gate"] == "PASS":
        try:
            write_receipt(output, manifest, documents, rows, summary, key)
        except Exception as error:
            manifest.update(status="interrupted", error_type=type(error).__name__)
            save()
            raise
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", type=Path, default=DEFAULT_SUITE)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--require-release", action="store_true", help="正式签发，任何缺项或不达标均拒绝")
    parser.add_argument("--verify", type=Path, help="只读复核已签发报告，不运行模型")
    parser.add_argument("--mode", choices=["validate", "contracts", "model"], default="validate")
    parser.add_argument("--profile", choices=["all", "smoke", "dev", "release"], default="all")
    parser.add_argument("--candidate-skill", type=Path)
    parser.add_argument("--baseline-skill", type=Path)
    args = parser.parse_args(argv)
    if args.verify:
        if not args.candidate_skill or args.output or args.require_release:
            parser.error("--verify 必须提供 --candidate-skill，不能同时执行评测")
        from app.infrastructure.capability_registry import validate
        def identity(path):
            return digest(validate(json.loads(path.read_text(encoding="utf-8")))) if path else None
        proof = verify_report(args.verify, identity(args.candidate_skill), identity(args.baseline_skill))
        print(json.dumps(proof, ensure_ascii=False))
        return 0
    if not args.output:
        parser.error("执行评测需要 --output")
    summary = asyncio.run(run(args))
    print(json.dumps({k: summary[k] for k in ("dataset_cases", "executed_cases", "unexecuted_selected_cases", "failed_runs", "release_gate")}, ensure_ascii=False))
    if args.require_release:
        return 0 if summary["release_gate"] == "PASS" else 2
    return 2 if summary["failed_runs"] or summary["source_stable"] is False else 0


if __name__ == "__main__":
    raise SystemExit(main())
