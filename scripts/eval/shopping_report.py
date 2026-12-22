"""将两次冻结的离线结果合并为本地可筛选报告。"""
import argparse
import hashlib
import html
import json
from pathlib import Path
from scripts.eval.shopping_holdout import fixtures, summary


def label(row):
    if row["wrong"]:
        return "混入错类" if row["expected"] in row["kinds"] else "错类" if row["expected"] else "目录外误推"
    if row["missed"]:
        return "选类后成功" if row.get("next", {}).get("passed") else "未召回"
    return "同类" if row["expected"] else "停推"


def render(folder):
    a, b = [json.loads((folder / f"{k}.json").read_bytes()) for k in ("default", "semantic")]
    if a["source"] != b["source"] or a["hashes"] != b["hashes"]:
        raise ValueError("评测版本不一致")
    for path, digest in a["hashes"].items():
        if hashlib.sha256(Path(path).read_bytes()).hexdigest() != digest:
            raise ValueError(path)
    left, right = a["default"], b["semantic"]
    out = ["""<!doctype html><html lang=zh><meta charset=utf-8><title>G14 购物场景回放</title>
<style>body{font:15px system-ui;margin:4%;color:#163043}table{width:100%;border-collapse:collapse}
td,th{padding:9px;text-align:left;border-bottom:1px solid #dae5ec;max-width:28em}
th{background:#163043;color:white;position:sticky;top:0}tr:nth-child(even){background:#f3f7fa}
input{padding:9px;width:50%}b{color:#b43b19}</style><h1>G14 · 陌生购物需求</h1>
<p>50 个任务族 × 5 种语言。通过要求有货目标仅返回同类，目录外目标不推荐。选类后成功仍计首轮失败。</p>"""]
    for title, data in (("默认", left), ("本地 BGE", right)):
        s = summary(data["rows"])
        if s != data["total"]:
            raise ValueError(title)
        print(title, s)
        out.append(f"<p>{title}　首轮 {s['passed']}/{s['n']}　错误推荐 {s['wrong']}　正例无结果 {s['missed']}　五语全过 {s['complete_families']}/50</p>")
    out.append("""<input id=q placeholder="筛选语言、品类、错类、未召回或选类后成功"> <span id=n></span>
<table><thead><tr><th>任务</th><th>需求</th><th>目标</th><th>默认</th><th>本地 BGE</th><th>BGE 返回品类</th><th>规则 / 语义 / 决策</th></tr></thead><tbody>""")
    for (i, lang, target, query), x, y in zip(fixtures(), left["rows"], right["rows"], strict=True):
        if any((r["family"], r["lang"], r["expected"]) != (i, lang, target) for r in (x, y)):
            raise ValueError("任务错位")
        d = y["diagnostics"]
        cells = [f"{i}-{lang}", query, target or "目录外", label(x), label(y),
                 "、".join(dict.fromkeys(y["kinds"])) or "—",
                 " / ".join(d.get(k) or "—" for k in ("rule_kind","semantic_kind","decision"))]
        out.append("<tr>" + "".join(f"<td>{html.escape(c)}</td>" for c in cells) + "</tr>")
    out.append("""</tbody></table><script>
const q=document.querySelector('#q'),rows=[...document.querySelectorAll('tbody tr')];
q.oninput=()=>{let count=0;for(const row of rows){
row.hidden=!row.textContent.toLowerCase().includes(q.value.trim().toLowerCase());
if(!row.hidden) count++}document.querySelector('#n').textContent=count+' 条'};q.oninput()
</script></html>""")
    with (folder / "report.html").open("x", encoding="utf8") as f:
        f.write("\n".join(out))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    render(parser.parse_args().folder)
