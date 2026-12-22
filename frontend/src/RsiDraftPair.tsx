import {useEffect, useRef, useState} from "react";
import {compareDraft, type DraftPairReport, type PlanArgs, type Round, type Run} from "./lib/rsi";

type Row = DraftPairReport["rows"][number];
const action = (args:PlanArgs) => !args ? "不查询" : args.price_max_major!=null
  ? (args.price_scope==="subtotal"?"合计":"单价")+" ≤ "+args.price_max_major+" 元" : "查库存";
const verdict = (r:Row) => r.baseline.passed
  ? r.candidate.passed?"均通过":"退化" : r.candidate.passed?"改对":"均未通过";

function Arm({result}:{result:Row["baseline"]}){
  return <div>
    <b className={result.passed?"dp-ok":"dp-bad"}>{result.reason}</b>
    <span>{action(result.args)} · {result.calls} 次查询</span>
    {result.calls>0&&<small>返回 {result.items.length} 件商品</small>}
  </div>;
}

function Details({row}:{row:Row}){
  return <details>
    <summary>查看任务、参数和商品</summary>
    <p>{row.task}</p>
    <p>初始动作　{action(row.initial)}　　预期动作　{action(row.expected)}</p>
    <div className="dp-details">{(["baseline","candidate"] as const).map(arm=>
      <div key={arm}><b>{arm==="baseline"?"旧版":"新版"} · {row[arm].adjusted?"调整动作":"保留原动作"}</b>
        <code>{row[arm].args?JSON.stringify(row[arm].args):"未发起查询"}</code>
        {row[arm].items.map(item=><p key={item.id}>{item.title} · {item.sku} · 小计 {item.amount} {item.currency}</p>)}
      </div>)}</div>
  </details>;
}

function download(report:DraftPairReport){
  const link=document.createElement("a");
  link.download="offline-rules-"+report.run.slice(0,8)+"-"+report.number+".json";
  link.href=URL.createObjectURL(new Blob([JSON.stringify(report,null,2)],{type:"application/json"}));
  link.click();
  setTimeout(()=>URL.revokeObjectURL(link.href),1000);
}

export function Comparison({report}:{report:DraftPairReport}){
  const [filter,select]=useState("");
  const {rows,versions}=report;
  const changed=rows.filter(r=>r.baseline.passed!==r.candidate.passed);
  const losses=changed.filter(r=>!r.candidate.passed).length;
  const visible=filter==="changed"?changed:rows.filter(r=>!filter||r.kind===filter);
  return <>
    <p>{report.snapshot?"浏览器使用固定商品快照重算，未实时检索。":"已在后端执行本地商品检索。"} 任务集 {report.suite.slice(0,8)} · 目录 {report.catalog.slice(0,8)}</p>
    <div className="rs-split dp-stats">
      <b role="status">共 {rows.length} 对　改对 {changed.length-losses}　退化 {losses}　均未通过 {rows.filter(r=>!r.baseline.passed&&!r.candidate.passed).length}</b>
      <select value={filter} aria-label="筛选对比任务" onChange={e=>select(e.target.value)}>
        <option value="">全部任务</option><option value="changed">仅看通过状态变化</option>
        {Array.from(new Set(rows.map(r=>r.kind))).map(k=><option key={k}>{k}</option>)}
      </select>
    </div>
    {report.uncovered.length>0&&<p>未覆盖的条款　{report.uncovered.join("、")}</p>}
    <div className="dp-grid dp-heading">
      <b>测试任务</b>
      {(["baseline","candidate"] as const).map(k=><div key={k}>
        <b>{k==="baseline"?"旧版":"新版"} · {rows.filter(r=>r[k].passed).length}/{rows.length} 通过</b>
        <small>{versions[k]}</small>
      </div>)}
    </div>
    {visible.map(r=><article key={r.title+r.kind}>
      <div className="dp-grid">
        <div><b>{r.title}</b><small>{r.kind} · {verdict(r)}</small></div>
        <Arm result={r.baseline}/><Arm result={r.candidate}/>
      </div>
      <Details row={r}/>
    </article>)}
    {!visible.length&&<p>没有符合筛选条件的任务。</p>}
    <div className="rs-split dp-bottom">
      <small>仅检查明确增补的规则。模型是否遵循、真实耗时与成本仍未知，草稿保持待评测。</small>
      <button className="rs-link" onClick={()=>download(report)}>导出逐题结果</button>
    </div>
  </>;
}

export default function RsiDraftPair({run,round,allowed,busy}:{
  run:Run;round:Round;allowed:boolean;busy:boolean;
}){
  const [report,setReport]=useState<DraftPairReport>();
  const [pending,setPending]=useState(false);
  const [error,setError]=useState("");
  const job=useRef<AbortController>();
  useEffect(()=>()=>job.current?.abort(),[]);
  const baseline=run.baseline, candidate=round.candidate_sha256;
  if(run.profile!=="offline"||round.decision!=="draft"||!candidate||!baseline)return null;
  const supported=round.checks?.some(k=>k==="missing_search"||k==="price_max_major");
  async function start(){
    if(!allowed||!baseline||!candidate||job.current)return;
    const controller=job.current=new AbortController();
    setPending(true);setReport(undefined);setError("");
    try{
      const result=await compareDraft({run:run.id,number:round.number,baseline,candidate},controller.signal);
      if(!controller.signal.aborted)setReport(result);
    }catch(e){
      if(!controller.signal.aborted)setError(e instanceof Error?e.message:"对比失败，请重试。");
    }finally{
      job.current=undefined;
      if(!controller.signal.aborted)setPending(false);
    }
  }
  return <section className="rs-box rs-draft-pair" aria-label="新旧版本离线对比">
    <div className="rs-split">
      <h2>新旧版本离线对比</h2>
      {supported&&allowed&&<button className="rs-primary" disabled={busy||pending} onClick={start}>
        {pending?"正在对比…":report?"重新对比":error?"重试对比":"开始离线对比"}</button>}
    </div>
    {!supported?<p>当前离线执行器仅支持核实商品和预算上限，本轮没有适用任务。</p>:<>
      <p>{run.provided?"指定基线":"开发参考版"} → {round.version}　·　{round.changes.map(c=>c.title).join("、")}</p>
      <p>两版使用同一批模拟任务和本地商品目录。先给出相同的检索动作，再按各自的标准增补条款调整并执行。没有对应条款时保留原动作，包括刻意注入的错误。</p>
      <p>这是规则模拟，不调用模型，不提交预审或发布。{!allowed&&"需要预审权限才能发起对比。"}</p>
    </>}
    {pending&&<p role="status">正在复核两份版本并逐题执行检索，请稍候。</p>}
    {error&&<p role="alert">{error}</p>}
    {report&&<Comparison report={report}/>}
  </section>;
}
