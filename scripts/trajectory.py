"""执行轨迹诊断入口。python -m scripts.trajectory --help"""
from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

from app.application import trajectory_analysis
from app.domain import trajectory
from app.infrastructure import trajectory_sources


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True)


def report(summary, rows):
    # 数据块与脚本分离；所有展示内容通过 textContent 插入。
    data = encode([summary, rows, trajectory.CATEGORIES]).replace("<", "\\u003c")
    return """<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none';style-src 'unsafe-inline';script-src 'unsafe-inline'">
<title>Globex · 执行轨迹分析</title>
<style>
*{box-sizing:border-box}body{margin:auto;background:#f3f6fa;color:#172b46;font:15px/1.65 system-ui,sans-serif}
main{max-width:1120px;margin:auto;padding:36px 5%}header{border-radius:20px;background:#11294c;color:white;padding:28px}
b{color:#96d8fb;letter-spacing:.12em}h1{font-size:clamp(24px,4vw,34px);margin:8px 0}h2{font-size:19px;margin:24px 0 10px}
#stats{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:16px 0}
article,details,select,#causes{background:white;border-radius:12px;border:1px solid #dfe6ef;padding:14px}
strong{display:block;font-size:24px;color:#1455ab}small,p{color:#496079;font-size:14px;margin:5px 0}
select{color:inherit;font:inherit;padding:7px;max-width:100%}nav{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px}
details{margin:8px 0;overflow-wrap:anywhere}summary{cursor:pointer;font-weight:600}
span{display:inline-block;border-radius:6px;padding:2px 8px;margin-right:12px;font-weight:500;background:#edf3fc;color:#1959a7}
.failed,.incomplete{background:#ffede6;color:#a03413}.passed{background:#ddf7ef;color:#11654d}
li{margin:4px 0}ol{padding-left:24px}#causes div{margin-bottom:8px}
@media(max-width:680px){#stats{grid-template-columns:1fr 1fr}main{padding:16px}header{padding:20px}strong{font-size:20px}}
</style><main><header><b>GLOBEX　 /　离线诊断</b><h1>执行轨迹与失败分类</h1><div id="intro"></div></header>
<section id="stats"></section><p id="coverage"></p>
<h2>主要失败原因</h2><section id="causes"></section>
<h2>逐条核查</h2><nav></nav><p id="count"></p><section id="list"></section>
<p>仅供诊断。各组序号对应各自来源。轨迹不参与训练、签发或发布。</p></main>
<script type="application/json" id="payload">""" + data + """</script><script>
const get=id=>document.getElementById(id),[s,rows,cats]=JSON.parse(get('payload').textContent)
const states={passed:'已通过',failed:'失败',unverified:'未验收',pending:'待确认',stopped:'主动停止',incomplete:'证据缺失'}
const tasks={expression:'表达理解',revision:'多轮修改',conflict:'约束冲突',negative:'反例',safety:'交易安全',lifecycle:'版本流程',context:'上下文',agent:'导购流程',conversation:'对话',skill_replay:'方案回放',cache_replay:'缓存回放',unknown:'未知'}
const labels={current:'当前策略',candidate:'候选策略',baseline:'基线',runtime:'运行日志',contract:'本地契约',dev:'开发集',holdout:'留出集'}
const kinds={round:'对话轮次',model:'模型请求',dispatch:'专家调度',tool:'工具调用',terminal:'运行结束','cache.hit':'缓存命中','model.fallback':'模型回退','context.compressed':'上下文压缩'}
const statusText={...states,unknown:'状态未知',completed:'已完成',success:'成功',error:'错误',cancelled:'已取消',interrupted:'中断',waiting:'待确认',approved:'已批准',preparing:'准备中',running:'执行中'}
const label=v=>tasks[v]||labels[v]||v
const add=(el,tag,txt)=>{const node=document.createElement(tag);node.textContent=txt;el.append(node);return node}
const ms=x=>x==null?'未知':x+' ms'
get('intro').textContent=s.source.toUpperCase()+'  /  '+s.profile+'　·　'+s.executed_cases+' / '+s.selected_cases+(s.source==='ag_ui'?' 条终态运行':' 个场景已执行')+(s.source_status&&s.source_status!=='completed'?'　·　原始评测未完成':'')
for(const [name,value] of [['记录数',s.runs],['失败',s.outcomes.failed||0],['已通过',s.outcomes.passed||0],['耗时 P95',ms(s.p95_ms)]]){
 add(add(get('stats'),'article',name),'strong',value)
}
get('coverage').textContent='未执行场景 '+s.unexecuted_cases+'　·　当前模式缺失运行 '+s.missing_runs+'　·　证据不完整 '+(s.outcomes.incomplete||0)+'　·　耗时样本 '+s.latency_samples+'　·　输入 / 输出 token '+(s.input_tokens??'未知')+' / '+(s.output_tokens??'未知')
for(const [category,n] of Object.entries(s.failures).sort((a,b)=>b[1]-a[1])){
 const d=add(get('causes'),'div','');add(d,'span',cats[category][0]+'　'+n+' 次');add(d,'small',cats[category][1])
}
if(!s.outcomes.failed)add(get('causes'),'div','没有已判定的失败。未验收、证据缺失和未执行的记录均不计入通过。')
const filters=[]
for(const [key,title] of [['outcome','全部状态'],['primary','全部主因'],['arm','全部策略'],['task','全部任务'],['split','全部分组']]){
 const sel=add(document.querySelector('nav'),'select','');sel.setAttribute('aria-label',title)
 add(sel,'option',title).value=''
 for(const v of new Set(rows.map(r=>r[key]).filter(Boolean)))add(sel,'option',key==='primary'?cats[v][0]:states[v]||label(v)).value=v
 sel.onchange=draw;filters.push([key,sel])
}
function draw(){
 const shown=rows.filter(r=>filters.every(([k,f])=>!f.value||f.value===r[k]))
 get('count').textContent='显示 '+shown.length+' / '+rows.length+' 条，展开查看信号与步骤'
 get('list').replaceChildren()
 for(const r of shown){
  const d=add(get('list'),'details',''),h=add(d,'summary','')
  add(h,'span',states[r.outcome]).className=r.outcome
  h.append('#'+r.row+'　'+label(r.task)+' · '+label(r.arm)+'　'+(cats[r.primary]?.[0]||'')+'　'+ms(r.elapsed_ms))
  add(d,'p','索引 '+r.ref+'　'+label(r.split)+'　重复编号 '+(r.repetition??'—')+'　模型调用 '+(r.model_calls??'未知')+'　输入 / 输出 '+(r.input_tokens??'未知')+' / '+(r.output_tokens??'未知'))
  if(r.constraints.length)add(d,'p','约束字段　'+r.constraints.join(' · '))
  for(const a of r.signals)add(d,'div',(a.category===r.primary?'主因　':'关联信号　')+(a.seq?'#'+a.seq+' ':'')+cats[a.category][0]+'　'+a.code)
  add(d,'p','观测到 '+r.observed_dispatches+' 次调度、'+r.observed_tools+' 次工具调用')
  const ol=add(d,'ol','')
  for(const step of r.steps){
   const fields=[kinds[step.kind]+' #'+step.seq,step.agent,step.tool,statusText[step.status]]
   if(step.elapsed_ms!=null)fields.push(ms(step.elapsed_ms))
   if(step.args_end_seq)fields.push('参数结束 #'+step.args_end_seq)
   if(step.result_seq)fields.push('收到结果 #'+step.result_seq)
   if(step.activity_seq)fields.push('活动更新 #'+step.activity_seq)
   add(ol,'li',fields.filter(Boolean).join('　'))
  }
 }
}
draw()
</script></html>"""


def generate(output: Path, **kwargs):
    info, rows = trajectory_analysis.analyze(**kwargs)
    summary = trajectory_analysis.summarize(info, rows)
    files = {
        "trajectories.jsonl": "".join(encode(r) + "\n" for r in rows),
        "failures.json": encode([r for r in rows if r["primary"]]),
        "summary.json": encode(summary),
        "report.html": report(summary, rows),
    }
    source = [Path(mod.__file__) for mod in (trajectory, trajectory_analysis, trajectory_sources)] + [Path(__file__)]
    sha = trajectory_sources.digest
    root = Path(__file__).resolve().parents[1]
    receipt = {"schema_version": "trajectory-v1", "diagnostic_only": True,
               "inputs": info["fingerprints"],
               "code": {p.resolve().relative_to(root).as_posix(): sha(p.read_bytes()) for p in source},
               "outputs": {name: sha(text.encode()) for name, text in files.items()}}
    files["manifest.json"] = encode(receipt)
    output.mkdir(parents=True, exist_ok=False)
    for name, text in files.items():
        (output / name).write_bytes(text.encode())
    return summary


def main():
    parser = argparse.ArgumentParser(description="离线诊断 Harness、Skill 或 AG-UI 终态轨迹")
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--manifest", type=Path, help="评测目录中的 manifest.json")
    inputs.add_argument("--db", type=Path, help="只读 ag_ui_runs.db")
    parser.add_argument("--buyer-id", help="日志所属买家，读取数据库时必填")
    parser.add_argument("--run-id", help="仅分析指定运行")
    parser.add_argument("--limit", type=int, default=100, help="最近的终态运行数量，默认 100")
    parser.add_argument("--output", type=Path, required=True, help="必须是新目录")
    args = parser.parse_args()
    if args.manifest and (args.buyer_id or args.run_id or args.limit != 100):
        parser.error("仅数据库模式接受运行筛选")
    try:
        summary = generate(**vars(args))
    except FileExistsError:
        parser.error("输出目录已存在，请使用新目录")
    except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error, OverflowError):
        parser.error("数据源、格式、范围或路径无效，请检查报告是否完整、买家和运行筛选是否正确")
    print(encode(summary))


if __name__ == "__main__":
    main()
