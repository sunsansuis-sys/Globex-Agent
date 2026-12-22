"""从已核验的 RSI 实验或元优化运行生成离线成本归因报告。"""
from __future__ import annotations

import argparse
import asyncio
from html import escape
from pathlib import Path

from app.application import cost_attribution as costs
from app.domain.learning import canonical
from app.infrastructure.trajectory_sources import digest
from scripts.eval.harness.contracts import assert_output_path


def _value(v):
    if v is None:
        return "未知"
    return f"{v:,}" if type(v) in (int,float) else escape(str(v))


def _table(headers, rows):
    head = "".join(f"<th>{h}</th>" for h in headers)
    body = "".join("<tr>"+"".join(f"<td>{_value(v)}</td>" for v in row)+"</tr>" for row in rows)
    return f"<div><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>"


def _transition(p, key):
    return f'{p["baseline"][key]} → {p["candidate"][key]}'


def render(data):
    html = ['''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none';style-src 'unsafe-inline'">
<title>RSI 执行成本归因</title><style>
body{font:15px/1.7 system-ui;background:#f4f7fc;color:#182946;margin:32px auto;max-width:1150px;padding:0 15px}
section{background:white;border:1px solid #dce4f2;border-radius:16px;padding:20px;margin:16px 0}
div{overflow:auto}table{border-collapse:collapse;width:100%;font-size:14px;white-space:nowrap}
th,td{text-align:right;border-bottom:1px solid #e5ecf7;padding:9px}td:first-child,th:first-child{text-align:left}
h2,a,summary{color:#244dc8}summary{cursor:pointer}p{color:#546987}h3{margin-bottom:5px}
</style><h1>RSI 执行成本归因</h1>''']
    html.append(f'<p>归档 {data["identity"][:16]} · {escape(data["profile"])} · '
                '<a href="summary.json">下载明细</a></p>'
                '<p>增量为候选减基线。正值表示额外消耗，耗时单位为毫秒。配对观测无法单独证明某条规则造成变化。</p>')
    for part in data["sections"]:
        title = ("G" if data["source"]=="experiment" else "轮次 ") + str(part["number"])
        html.append(f'<section><h2>{title} · 智能体</h2>')
        html.append(_table(["智能体","范围","模型请求","输入","输出","总 Token","模型耗时合计"],
            [(name,"历史存档" if a.get("archived") else "配对双臂" if name=="learning_search_eval" else "本轮复核",
              a["calls"],a["input"],a["output"],a["tokens"],a["model_ms"]) for name,a in part["agents"].items()]))
        if "totals" not in part:
            html.append("<p>没有可核验的配对消耗。</p></section>")
            continue
        total = part["totals"]
        html.append(f'<p>基线 {part["baseline"][:12]} → 候选 {part["candidate"][:12]} · {total["pairs"]} 组检索配对</p>')
        html.append(_table(["场景","Token 增量","首次输入","后续输入","输出","模型请求","商品检索","同参重复","变参检索"],
            [(g.get("name","全部"),g["delta"]["tokens"],g["delta"]["first_input"],g["delta"]["later_input"],
              g["delta"]["output"],_transition(g,"calls"),_transition(g,"searches"),_transition(g,"repeated"),
              _transition(g,"revised")) for g in [total,*part["groups"]]]))
        d = total["delta"]
        html.append(f'<p>按请求序号拆分同一笔 Token 增量，双方共有序号相差 {d["aligned_tokens"]:+,}，'
                    f'单边追加请求相差 {d["extra_request_tokens"]:+,}。序号不代表语义相同。'
                    '同参重复仅比较单次运行内完整参数，变参检索需要另行检查。</p><h3>P95 所在样本</h3>')
        html.append(_table(["版本","场景编号","重复号","端到端","模型合计","未拆分耗时","检索次数"],
            [(label,t["case"],t["repeat"],t["elapsed_ms"],t["model_ms"],t["residual_ms"],t["searches"])
             for label,t in zip(("基线","候选"),(part["p95"][a] for a in costs.ARMS))]))
        html.append("<p>"+("两侧来自同一配对。" if part["same_p95_pair"] else "两侧分位点对应不同样本，请分开解读。")+
                    "未拆分耗时为端到端减去模型累计耗时，包含工具及其他流程开销。缺失或重叠时显示未知。</p>")
        html.append("<details><summary>逐次配对明细</summary>"+_table(
            ["场景编号","重复号","Token 增量","耗时差","请求次数","检索次数","同参重复"],
            [(r["case"],r["repeat"],r["delta_tokens"],r["delta_ms"],_transition(r,"calls"),
              _transition(r,"searches"),_transition(r,"repeated"))
             for r in sorted(part["records"],key=lambda row:-row["delta_tokens"])])+"</details></section>")
    return "".join(html)+"</html>"


async def build(source, target, *, verify=False):
    result = await costs.report(source)
    files = {"summary.json":canonical(result).encode(),"report.html":render(result).encode()}
    manifest = {"schema":"rsi-cost-v1","source":result["identity"],"code":{
        "command":digest(Path(__file__).read_bytes()), "analysis":digest(Path(costs.__file__).read_bytes())
    }, "files":{name:digest(raw) for name,raw in files.items()}}
    files["manifest.json"] = canonical(manifest).encode()
    if verify:
        target = target.resolve(strict=True)
        for name, raw in files.items():
            if (target/name).resolve() != target/name or (target/name).read_bytes() != raw:
                raise ValueError("归因报告与重算结果不一致")
    else:
        target = assert_output_path(target)
        if target.is_relative_to(source.resolve()):
            raise ValueError("请在原始证据目录外保存归因报告")
        target.mkdir(parents=True,exist_ok=False)
        for name, raw in files.items():
            with (target/name).open("xb") as handle:
                handle.write(raw)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="重放并分析长期实验或元优化运行，离线只读")
    parser.add_argument("source", type=Path)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--output", type=Path, help="归因输出新目录")
    modes.add_argument("--verify", type=Path, help="与已有归因报告逐字节比对")
    args = parser.parse_args(argv)
    try:
        result = asyncio.run(build(args.source, args.output or args.verify, verify=bool(args.verify)))
    except (ValueError, OSError, KeyError, IndexError, TypeError, AttributeError, OverflowError) as exc:
        print(canonical({"status":"blocked","error":type(exc).__name__,
                         "hint":"请检查来源、测量是否完整及输出目录，保留旧证据"}))
        return 1
    print(canonical({"status":"verified" if args.verify else "created","source":result["identity"],
                     "sections":len(result["sections"])}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
