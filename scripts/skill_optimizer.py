"""离线提炼只读检索 Skill，按需执行开发集配对评测。不会写入正式注册表。"""
from __future__ import annotations

import argparse
import asyncio
import json
from html import escape
from pathlib import Path

from app.application import skill_optimizer as optimizer
from app.domain import skill_optimization as rules
from app.domain.learning import canonical, digest
from app.infrastructure.capability_registry import validate
from app.infrastructure.trajectory_sources import digest as file_digest
from scripts.eval.harness.contracts import assert_output_path
from scripts.eval.skill_suite import DEFAULT_SUITE

LABELS = {
    "draft": "草稿待复核", "no_change": "没有新增规则", "no_evidence": "没有可用的检索证据",
    "blocked": "评测未完成或证据不足", "regression": "出现退化，保留基线",
    "smoke_only": "仅完成冒烟，不能选优", "review_candidate": "候选可提交人工复核",
    "inconclusive": "尚未证明改进，保留基线", "not_run": "未执行模型评测",
}
EVAL_FILES = ("manifest.json", "results.json", "attempts.jsonl", "suite.json", "skill-documents.json")


def render(summary, documents):
    assessment = summary["assessment"]
    blocks = ["""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none';style-src 'unsafe-inline'">
<title>Globex · Skill 提炼与优化</title><style>
*{box-sizing:border-box}body{background:#f3f6fb;color:#193450;font:16px/1.75 system-ui;margin:32px auto;padding:0 16px;max-width:980px;overflow-wrap:anywhere}
header,article,details{border-radius:16px;background:white;border:1px solid #dbe4ee;padding:20px;margin:12px 0}
header{background:#102b50;color:white}h1,h2,p{margin:6px 0}h2{font-size:19px;margin-top:22px}
small{font-size:14px}span{display:inline-block;padding:3px 10px;background:#dff3ef;color:#155945;border-radius:7px}
section{display:grid;grid-template-columns:1fr 1fr;gap:12px}section article{margin:0}
strong{font-size:22px;color:#1358a2}summary{cursor:pointer}pre{white-space:pre-wrap;font:inherit}
a{color:#1256a4}@media(max-width:670px){section{grid-template-columns:1fr}body{font-size:15px}}
</style><header>GLOBEX　/　SKILL OPTIMIZER<h1>商品检索方案优化</h1>""",
              f"{LABELS[summary['status']]}　·　{LABELS[assessment['decision']]}</header>",
              "<p>仅用于开发评测。未写入学习库或正式注册表，发布仍需独立留出评测与人工审核。</p>"]
    if not documents:
        return "".join(blocks) + "<article>本轮没有创建新版本。请检查反思证据范围或已有规则。</article></html>"
    origin = "现有基线" if summary["baseline_origin"] == "provided" else "生成的开发参考"
    blocks.append("<h2>版本对照</h2><section>")
    for key, title in (("baseline", origin), ("candidate", "待验证候选")):
        doc = documents[key]
        metrics = assessment.get("metrics", {}).get(key)
        blocks.append(f"<article><span>{title}</span><p>{escape(doc['title'])}</p><small>{escape(doc['version'])}</small>")
        if metrics:
            blocks.append(f"<p><strong>{metrics['passed']} / {metrics['runs']}</strong> 检索断言通过</p>"
                          f"实际 token 合计　{metrics['tokens'] or '未知'}<br>耗时 P95　"
                          f"{str(metrics['p95_ms'])+' ms' if metrics['p95_ms'] else '未知'}")
        blocks.append(f"<details><summary>查看正文</summary><pre>{escape(doc['body'])}</pre></details></article>")
    blocks.append("</section>")
    if assessment.get("metrics"):
        blocks.append(f"<p>逐次配对中，候选改对 {assessment['wins']} 次，退化 {assessment['losses']} 次。"
                      "重复运行按次数展示。<a href='evaluation/report.html'>打开原始评测</a></p>")
    if assessment.get("problems"):
        blocks.append("<p>待排查　" + escape("、".join(assessment["problems"])) + "</p>")
    blocks.append("<h2>新增步骤与例外</h2>")
    for change in summary["changes"]:
        blocks.append("<article>"+escape(change).replace("\n", "<br>")+"</article>")
    blocks.append("<h2>配对证据</h2><article>")
    for code, sources in sorted(summary["matches"].items()):
        pairs = "、".join(f"#{a} ↔ #{b}" for s in sources for a, b in s["pairs"])
        blocks.append(f"<p>{escape(code)}　{pairs}</p>")
    blocks.append("</article><p>隔离库已验证只读加载、缺少依赖时拒绝、撤回候选后恢复基线。</p></html>")
    return "".join(blocks)


def code_hashes():
    root = Path(__file__).resolve().parents[1]
    paths = [Path(__file__), Path(optimizer.__file__), Path(rules.__file__)]
    return {p.resolve().relative_to(root).as_posix(): file_digest(p.read_bytes()) for p in paths}


async def evaluate(output, profile):
    from scripts.eval.run_skill_suite import run
    await run(argparse.Namespace(suite=DEFAULT_SUITE, mode="model", profile=profile,
                                 output=output/"evaluation", require_release=False,
                                 baseline_skill=output/"baseline.json", candidate_skill=output/"candidate.json"))


def evaluation_hashes(folder):
    return {name: file_digest(optimizer.read(folder, name)) for name in EVAL_FILES if (folder/name).exists()}


async def generate(*, critic, trajectory, output, baseline_skill=None, evaluate_profile=None):
    output = assert_output_path(output)
    if evaluate_profile not in (None, "smoke", "dev"):
        raise ValueError("仅支持开发评测")
    baseline = None if baseline_skill is None else json.loads(baseline_skill.read_bytes())
    summary, documents = await optimizer.distill(critic, trajectory, baseline)
    if documents:
        summary["lifecycle"] = optimizer.check_lifecycle(documents)
    output.mkdir(parents=True, exist_ok=False)
    files = {name+".json": canonical(doc) for name, doc in documents.items()}
    for name, data in files.items():
        (output/name).write_bytes(data.encode())
    summary["assessment"] = {"decision": "not_run"}
    if evaluate_profile and documents:
        try:
            await evaluate(output, evaluate_profile)
            summary["assessment"] = optimizer.compare(output/"evaluation", documents, evaluate_profile)
        except Exception as error:
            # 保留已经冻结的文档、部分评测和失败类型。异常原文可能包含网关信息。
            summary["assessment"] = {"profile": evaluate_profile, "decision": "blocked",
                                     "problems": [type(error).__name__]}
    files["summary.json"] = canonical(summary)
    files["report.html"] = render(summary, documents)
    for name in ("summary.json", "report.html"):
        (output/name).write_bytes(files[name].encode())
    receipt = {"schema_version": summary["schema_version"], "diagnostic_only": True,
               "code": code_hashes(), "evaluation": evaluation_hashes(output/"evaluation"),
               "outputs": {name: file_digest(data.encode()) for name, data in files.items()}}
    (output/"manifest.json").write_bytes(canonical(receipt).encode())
    verify(output)
    return summary


def verify(folder):
    """复核可复现的本地产物，不签发正式报告。"""
    read, require = optimizer.read, optimizer.require
    manifest = json.loads(read(folder, "manifest.json"))
    summary = json.loads(read(folder, "summary.json"))
    require(manifest["schema_version"] == summary["schema_version"] == "skill-optimization-v1"
            and manifest["diagnostic_only"] is summary["diagnostic_only"] is True
            and summary["published"] is False and manifest["code"] == code_hashes(), "格式或代码指纹不匹配")
    docs = {}
    if summary["status"] == "draft":
        docs = {k: validate(json.loads(read(folder, k+".json"))) for k in ("baseline", "candidate")}
        ordered = {k: summary["matches"][k] for k in rules.RULES if k in summary["matches"]}
        rebuilt, changes = rules.build_documents(ordered, summary["critic_sha256"],
                                                docs["baseline"] if summary["baseline_origin"] == "provided" else None)
        require(rebuilt == docs and changes == summary["changes"], "规则或候选文档无法复现")
    require({k: digest(v) for k, v in docs.items()} == summary["documents"], "草稿版本不匹配")
    names = ["summary.json", "report.html"] + [k+".json" for k in docs]
    require(manifest["outputs"] == {k: file_digest(read(folder, k)) for k in names}, "输出指纹不匹配")
    evidence = folder/"evaluation"
    require(evidence.resolve().parent == folder.resolve() and manifest["evaluation"] == evaluation_hashes(evidence),
            "评测文件已更改")
    assessment = summary["assessment"]
    if assessment["decision"] not in {"blocked", "not_run"}:
        require(optimizer.compare(evidence, docs, assessment["profile"]) == assessment, "复核结果不一致")
    require(render(summary, docs).encode() == read(folder, "report.html"), "报告与汇总不一致")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--critic", type=Path, help="完整的 critic-v1 报告目录")
    parser.add_argument("--trajectory", type=Path, help="与复核结果绑定的 trajectory-v1 目录")
    parser.add_argument("--baseline-skill", type=Path, help="可选的受信任商品检索 Skill 文档")
    parser.add_argument("--output", type=Path, help="必须使用新目录")
    parser.add_argument("--evaluate", dest="evaluate_profile", choices=("smoke", "dev"),
                        help="显式运行真实模型开发评测，默认不请求模型")
    parser.add_argument("--verify", type=Path, help="只读复核已经生成的优化目录")
    args = vars(parser.parse_args())
    folder = args.pop("verify")
    if folder and any(args.values()):
        parser.error("--verify 仅用于独立复核")
    if not folder and not all(args[k] for k in ("critic", "trajectory", "output")):
        parser.error("需指定 --critic、--trajectory 和 --output")
    try:
        result = verify(folder) if folder else asyncio.run(generate(**args))
    except (OSError, TypeError, KeyError, ValueError, AttributeError, OverflowError, IndexError):
        parser.error("证据不完整、版本不兼容或路径无效，请检查输入与输出目录")
    print(canonical({"status": result["status"], "assessment": result["assessment"]["decision"],
                     "changes": len(result["changes"]), "published": False}))
    return 2 if (result["assessment"]["decision"] in {"blocked", "regression"}
                 or args["evaluate_profile"] and result["assessment"]["decision"] == "not_run") else 0


if __name__ == "__main__":
    raise SystemExit(main())
