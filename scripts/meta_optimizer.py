"""编排诊断、反思、版本提炼与开发评测。无发布、训练或写入活跃注册表入口。"""
from __future__ import annotations

import argparse
import asyncio
import json
from html import escape
from pathlib import Path

from app.application import meta_optimizer
from app.application.skill_optimizer import read, require
from app.domain import meta_optimization as policy
from app.domain.learning import canonical
from app.infrastructure.trajectory_sources import digest
from scripts.eval.harness.contracts import assert_output_path


def code_hashes():
    root = Path(__file__).resolve().parents[1]
    paths = [Path(__file__), Path(policy.__file__), Path(meta_optimizer.__file__)]
    paths += [root/name for name in (
        "scripts/trajectory.py", "scripts/critic.py", "scripts/skill_optimizer.py",
        "app/application/trajectory_analysis.py", "app/application/critic.py", "app/application/skill_optimizer.py",
        "app/domain/trajectory.py", "app/domain/critic.py", "app/domain/skill_optimization.py", "app/domain/rsi_progress.py",
        "app/infrastructure/trajectory_sources.py", "app/infrastructure/critic_reviewer.py",
        "scripts/eval/run_skill_suite.py", "scripts/eval/skill_suite.py", "scripts/eval/skill_gate.py",
        "scripts/eval/run_learning.py", "app/domain/learning.py", "app/infrastructure/capability_registry.py")]
    return {p.resolve().relative_to(root).as_posix(): digest(p.read_bytes()) for p in paths}


def files(root):
    # 只核对确定的报告文件；不复制或遍历评测临时库。
    folders = [root]
    for n in range(1, 6):
        folder = root/f"round-{n:02d}"
        if folder.exists():
            folders.extend([folder, folder/"trajectory", folder/"critic", folder/"skill", folder/"skill/evaluation"])
    hashes = {}
    for folder in folders:
        if not folder.exists():
            continue
        require(folder.resolve() == folder, "不能链接外部证据目录")
        for path in folder.iterdir():
            if path == root/"manifest.json" or not path.name.endswith((".json", ".jsonl", ".html")):
                continue
            require(path.resolve() == path and path.is_file(), "证据路径无效")
            hashes[path.relative_to(root).as_posix()] = digest(path.read_bytes())
    return hashes


def render(summary):
    reason = summary["decision"]
    title, help_text = policy.REASONS[reason]
    plan = summary["plan"]
    mode = plan["evaluate"] or "离线"
    origin = "指定基线" if plan["baseline_sha256"] else "开发参考"
    base = (summary["baseline_sha256"] or "")[:16]
    blocks = ["""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none';style-src 'unsafe-inline'">
<title>Globex · 元优化决策</title><style>
*{box-sizing:border-box}body{font:16px/1.65 system-ui;color:#152e4d;background:#f3f6fb;margin:32px auto;max-width:1000px;padding:0 18px;overflow-wrap:anywhere}
header{background:linear-gradient(118deg,#0d2545,#134571);padding:26px;border-radius:18px;color:white}
small{color:#a7e7ec;letter-spacing:.13em}h1{font-size:clamp(23px,4vw,32px);margin:6px 0}h2{font-size:19px;margin:6px 0 12px}
article,section,details{background:white;border:1px solid #dfe6ef;border-radius:16px;padding:18px;margin:14px 0}
section{display:grid;grid-template-columns:repeat(3,1fr);gap:14px}strong{display:block;font-size:21px;color:#1353a2}
b{background:#e1f1ff;border-radius:6px;padding:4px 8px}p{margin:8px 0}a{display:inline-block;color:#1353a2;margin:6px 18px 0 0}
table{width:100%;border-collapse:collapse}td,th{padding:8px;text-align:left;border-bottom:1px solid #e1e9f4}summary{cursor:pointer}
@media(max-width:620px){body{font-size:14px;padding:0 12px;margin:16px auto}article,section,header{padding:15px}section{grid-template-columns:1fr 1fr}td,th{padding:6px 3px}strong{font-size:17px}}
</style><header><small>GLOBEX　 /　 META OPTIMIZER</small>""",
              f"<h1>{title}</h1><p>{help_text}</p></header>",
              f"<section><div>迭代轮数<strong>{len(summary['rounds'])} / {plan['max_rounds']}</strong></div>"
              f"<div>新增模型复核组<strong>{summary['new_review_groups']} / {plan['max_reviews']}</strong></div>"
              f"<div>评测档位<strong>{mode}</strong></div></section>",
              f"<p>冻结基线　{origin+' · '+base if base else '未建立'}　｜　未发布，未写入学习库</p>"]
    for r in summary["rounds"]:
        link = f"round-{r['number']:02d}"
        label = "退化，分析新证据" if r["decision"] == "retry" else policy.REASONS[r["decision"]][0]
        review = ("未发起复核" if "critic_mode" not in r else "复用已保存的复核" if r["archived"]
                  else "模型复核" if r["critic_mode"] == "model" else "规则复核")
        blocks.append(f"<article><h2>第 {r['number']} 轮　<b>{label}</b></h2>"
                      f"<p>{r['runs']} 条轨迹　·　{review}　·　{r.get('proposals', 0)} 组假设</p>"
                      f"<a href='{link}/trajectory/report.html'>轨迹分析</a>")
        if "critic_mode" in r:
            blocks.append(f"<a href='{link}/critic/report.html'>反思报告</a>")
        if "assessment" in r:
            a = r["assessment"]
            blocks.append(f"<a href='{link}/skill/report.html'>版本对照</a>"
                          f"<a href='{link}/skill/candidate.json'>候选草稿</a>"
                          f"<p>候选版本　{escape(r['version'])}　·　{escape('、'.join(r['checks']))}</p>")
            if "metrics" in a:
                blocks.append("<table><thead><tr><th>版本</th><th>通过</th><th>总 token</th><th>P95 毫秒</th></tr></thead><tbody>")
                for key, name in (("baseline","基线"), ("candidate","候选")):
                    m = a["metrics"][key]
                    blocks.append(f"<tr><td>{name}</td><td>{m['passed']}/{m['runs']}</td>"
                                  f"<td>{m['tokens'] or '未知'}</td><td>{m['p95_ms'] or '未知'}</td></tr>")
                blocks.append(f"</tbody></table><p>配对改对 {a['wins']} 次，退化 {a['losses']} 次。</p>")
        blocks.append("</article>")
    blocks.append("<details><summary>如何决定是否继续</summary>只在可核实的配对退化后分析下一轮，"
                  "每轮从冻结基线生成新草稿。同内容只评一次，遇到服务故障或证据问题即停止。"
                  "仅完整开发评测可建议人工复核，正式发布仍需独立门禁。</details></html>")
    return "".join(blocks)


async def generate(output, **kwargs):
    root = assert_output_path(output)
    root.mkdir(parents=True, exist_ok=False)
    agent = None
    try:
        code = code_hashes()
        plan = meta_optimizer.prepare(root, **kwargs)
        agent = meta_optimizer.MetaOptimizer(root, plan)
        summary = await agent.run()
        (root/"summary.json").write_bytes(canonical(summary).encode())
        (root/"report.html").write_bytes(render(summary).encode())
        require(code_hashes() == code, "运行期间代码发生变化")
        receipt = {"schema_version": "meta-optimizer-v1", "diagnostic_only": True,
                   "code": code, "files": files(root)}
        (root/"manifest.json").write_bytes(canonical(receipt).encode())
        return summary
    except (Exception, asyncio.CancelledError) as exc:
        # 不复制可能含凭据、买家输入或路径的异常原文。
        error = {"stage": agent.stage if agent else "prepare", "published": False,
                 "round": len(agent.history) if agent else 0, "error": type(exc).__name__}
        (root/"failure.json").write_bytes(canonical(error).encode())
        raise


async def verify(directory):
    root = directory.resolve(strict=True)
    manifest = json.loads(read(root, "manifest.json"))
    require(manifest["schema_version"] == "meta-optimizer-v1" and manifest["diagnostic_only"] is True
            and manifest["code"] == code_hashes() and manifest["files"] == files(root), "元优化指纹不匹配")
    plan = policy.Plan(**json.loads(read(root, "plan.json")))
    rebuilt = await meta_optimizer.MetaOptimizer(root, plan, replay=True).run()
    require(canonical(rebuilt).encode() == read(root, "summary.json")
            and render(rebuilt).encode() == read(root, "report.html"), "决策无法重现")
    return rebuilt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sources = parser.add_mutually_exclusive_group(required=True)
    sources.add_argument("--manifest", type=Path, help="已有的 Harness 或 Skill 评测清单")
    sources.add_argument("--trajectory", dest="trajectory_dir", type=Path, help="已有的轨迹报告目录")
    sources.add_argument("--verify", type=Path, help="只读重建元优化决策，不请求模型")
    parser.add_argument("--critic", dest="critic_dir", type=Path, help="复用首轮绑定的完整反思报告")
    parser.add_argument("--baseline-skill", type=Path, help="显式提供受信任的只读检索 Skill")
    parser.add_argument("--output", type=Path, help="新证据目录")
    parser.add_argument("--with-model", action="store_true", help="允许新的独立模型复核")
    parser.add_argument("--evaluate", choices=("smoke","dev"), help="显式开启真实模型配对评测")
    parser.add_argument("--max-rounds", type=int, default=1, help="最多迭代 1 到 5 轮")
    parser.add_argument("--max-reviews", type=int, default=10, help="跨轮新增模型反思上限，1 到 100 组")
    args = vars(parser.parse_args(argv))
    directory = args.pop("verify")
    if directory and (args["max_rounds"] != 1 or args["max_reviews"] != 10 or
                      any(v for k,v in args.items() if not k.startswith("max_"))):
        parser.error("--verify 不能与生成参数混用")
    if not directory and not args["output"]:
        parser.error("需要新输出目录")
    try:
        summary = asyncio.run(verify(directory) if directory else generate(**args))
    except (OSError, ValueError, TypeError, KeyError, IndexError, OverflowError, AttributeError):
        parser.error("输入、指纹、参数或路径无效，请检查原始证据与输出目录")
    print(canonical({"decision": summary["decision"], "rounds": len(summary["rounds"]),
                     "selected_for_review": summary["selected_for_review"], "published": False,
                     "verified": bool(directory)}))
    return 2 if not directory and summary["decision"] in policy.BLOCKED else 0


if __name__ == "__main__":
    raise SystemExit(main())
