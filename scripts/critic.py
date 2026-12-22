"""从 trajectory-v1 离线报告生成可追溯、待人工验证的反思建议。"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
from collections import Counter
from html import escape
from pathlib import Path

from app.application import critic
from app.application.trajectory_analysis import summarize
from app.domain import trajectory
from app.domain import critic as rules
from app.domain.learning import canonical
from app.infrastructure import critic_reviewer
from app.infrastructure.trajectory_sources import digest


def _require(valid):
    if not valid:
        raise ValueError("轨迹清单、指纹或行结构不一致")


def load_bundle(directory):
    def read(name):
        path = directory / name
        _require(path.resolve().parent == directory.resolve())
        return path.read_bytes()

    receipt = read("manifest.json")
    manifest = json.loads(receipt)
    _require(manifest["schema_version"] == "trajectory-v1" and manifest["diagnostic_only"] is True)
    files = {}
    for name in ("summary.json", "trajectories.jsonl", "failures.json", "report.html"):
        files[name] = read(name)
        _require(digest(files[name]) == manifest["outputs"][name])
    summary = json.loads(files["summary.json"])
    rows = [json.loads(line) for line in files["trajectories.jsonl"].splitlines()]
    _require(rows and summary["fingerprints"] == manifest["inputs"] and summary["source"] in {"harness","skill","ag_ui"})
    _require(summary["schema_version"] == "trajectory-v1" and summary["diagnostic_only"] is True)
    seen = set()
    for i, r in enumerate(rows, 1):
        _require(type(r["row"]) is int and r["row"] == i and r["diagnostic_only"] is True)
        _require(r["arm"] in critic.ARMS and r["task"] in critic.TASKS and re.fullmatch("[a-f0-9]{16}", r["ref"]))
        _require(r["split"] in {"dev","holdout","unknown","runtime"})
        _require(r["outcome"] in {"passed","failed","incomplete","unverified","pending","stopped"})
        _require(r["repetition"] is None or type(r["repetition"]) is int and r["repetition"] >= 0)
        key = (r["ref"], r["arm"], r["repetition"])
        _require(key not in seen)
        seen.add(key)
        _require(isinstance(r["steps"], list) and all(isinstance(s, dict) and "kind" in s for s in r["steps"]))
        _require(isinstance(r["constraints"], list) and set(r["constraints"]) <= trajectory.CONSTRAINTS)
        _require(isinstance(r["signals"], list))
        for signal in r["signals"]:
            _require(signal["category"] in trajectory.CATEGORIES and isinstance(signal["code"], str))
            _require(signal["seq"] is None or type(signal["seq"]) is int)
        if r["outcome"] in {"failed", "incomplete"}:
            _require(r["signals"] and r["primary"] == r["signals"][0]["category"])
            _require((r["primary"] == "evidence_gap") == (r["outcome"] == "incomplete"))
        else:
            _require(r["primary"] is None)
    _require(json.loads(files["failures.json"]) == [r for r in rows if r["primary"]])
    _require(summarize(summary, rows) == summary and summary["missing_runs"] >= 0)
    return summary, rows, digest(receipt)


def render(result):
    s = result["summary"]
    mode = "模型复核" if s["mode"] == "model" else "规则分析"
    status = "部分复核未完成" if s["incomplete"] else "已完成分流"
    blocks = ["""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none';style-src 'unsafe-inline'">
<title>Globex · 失败反思</title><style>
body{margin:36px auto;padding:0 18px;max-width:940px;color:#183553;background:#f3f6fb;font:16px/1.7 system-ui;overflow-wrap:anywhere}
header,section,details{border-radius:16px;padding:20px;margin:12px 0;background:white;border:1px solid #dfe6ef}
header{background:#11294c;color:white}h1{margin:6px 0}h2{font-size:20px;margin:24px 0 8px}
b{color:#126451}small{font-size:14px}span{display:inline-block;padding:4px 10px;margin:3px;background:#e0f0ff;color:#12538a;border-radius:6px}
summary{cursor:pointer}p{margin:7px 0}li{padding:3px 0}a{color:#1455ab}</style><header>GLOBEX　 /　CRITIC AGENT
<h1>失败反思与复测建议</h1>""",
              f"{mode}　·　{status}　·　{s['rows']} 条轨迹　·　{s['review_calls']} 组模型复核尝试</header>"]
    blocks.extend(f"<span>{rules.ROUTES[key]}　{count}</span>" for key, count in s["routes"].items())
    blocks.append("<p>只读诊断。配对差异用于提出假设，所有建议均需独立复测与人工审核。</p>")
    blocks.append("<h2>排查顺序</h2>")
    if not s["categories"]:
        blocks.append("<p>未发现可展示的失败。隔离记录不参与归因。</p>")
    for key, count in Counter(s["categories"]).most_common():
        title, action = trajectory.CATEGORIES[key]
        blocks.append(f"<section><b>{title}　{count} 次</b><p>{action}</p></section>")
    blocks.append(f"<h2>待验证的改进假设　{s['proposals']}</h2>")
    if not result["proposals"]:
        blocks.append("<p>没有生成改进假设。可展开下方记录查看分流结果。</p>")
    for plan in result["proposals"]:
        pairs = "、".join(f"#{a} ↔ #{b}" for a, b in plan["pairs"])
        steps = "".join(f"<li>{escape(step)}</li>" for step in plan["inspect"])
        observed = "".join(
            f"<li>#{entry['row']}　{('候选失败' if entry['outcome']=='failed' else '对照通过')}　"
            + escape("、".join(f"{key} × {n}" for field in ("agents", "tools")
                              for key, n in entry[field].items()) or "未观测到调用") + "</li>"
            for pair in plan["observations"] for entry in pair)
        blocks.append(f"""<section><b>{trajectory.CATEGORIES[plan['category']][0]} · {plan['distinct_cases']} 个场景</b>
<p>{escape(plan['hypothesis'])}</p><small>断言　{escape(' · '.join(plan['checks']))}<br>候选 ↔ 对照　{pairs}</small>
<details><summary>查看配对调用记录</summary><ul>{observed}</ul></details>
<ol>{steps}</ol><p><b>正向复测　</b>{escape(plan['tests']['positive'])}</p>
<p><b>反例复测　</b>{escape(plan['tests']['negative'])}</p></section>""")
    blocks.append("<h2>原始轨迹行号</h2>")
    for route, count in s["routes"].items():
        blocks.append(f"<details><summary>{rules.ROUTES[route]} · {count} 条</summary>")
        for row in result["reviews"]:
            if row["route"] == route:
                codes = " · ".join(escape(a["code"]) for a in row["signals"])
                blocks.append(f"<p>#{row['row']}　{codes}</p>")
        blocks.append("</details>")
    return "".join(blocks) + "</html>"


async def generate(directory, output, *, reviewer=None, max_reviews=10):
    summary, rows, source = load_bundle(directory)
    agent = critic.CriticAgent(reviewer, max_reviews=max_reviews)
    output.mkdir(parents=True, exist_ok=False)
    result = await agent.review(summary, rows)
    files = {k + ".json": canonical(result[k]) for k in ("summary", "reviews", "proposals")}
    files["attempts.jsonl"] = "".join(canonical(a) + "\n" for a in result["attempts"])
    files["report.html"] = render(result)
    root = Path(__file__).resolve().parents[1]
    code = [Path(m.__file__) for m in (critic, rules, critic_reviewer, trajectory)] + [Path(__file__)]
    receipt = {"schema_version": "critic-v1", "diagnostic_only": True,
               "trajectory_manifest_sha256": source,
               "code": {p.resolve().relative_to(root).as_posix(): digest(p.read_bytes()) for p in code},
               "outputs": {name: digest(data.encode()) for name, data in files.items()}}
    files["manifest.json"] = canonical(receipt)
    for name, data in files.items():
        (output / name).write_bytes(data.encode())
    return result["summary"]


async def run(args):
    reviewer = critic_reviewer.AgentScopeReviewer() if args.with_model else None
    try:
        summary = await generate(args.trajectory, args.output, reviewer=reviewer, max_reviews=args.max_reviews)
        print(canonical(summary))
        return 2 if summary["incomplete"] else 0
    finally:
        if reviewer:
            await reviewer.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trajectory", type=Path, required=True, help="trajectory-v1 报告目录")
    parser.add_argument("--output", type=Path, required=True, help="新的反思报告目录")
    parser.add_argument("--with-model", action="store_true", help="用已配置模型独立复核符合条件的配对")
    parser.add_argument("--max-reviews", type=int, default=10, help="模型复核组数上限，默认 10，最多 100")
    try:
        return asyncio.run(run(parser.parse_args()))
    except FileExistsError:
        parser.error("输出目录已存在，请改用新目录")
    except (OSError, TypeError, KeyError, ValueError, AttributeError, OverflowError):
        parser.error("轨迹包、输入指纹、路径或参数无效")


if __name__ == "__main__":
    raise SystemExit(main())
