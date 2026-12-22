import {useEffect,useState} from "react";
import {requestLatency,type TurnLatency,type DegradationStudy} from "./lib/rsi";
import {CanaryPanel} from "./RsiLatency";
import report from "./rsiPolicies.json";
import "./rsiRelease.css";

const kinds={catalog:"普通推荐",comparison:"商品比较",cross_border:"跨境报价"};

const actions:Record<string,string>={normal:"继续完整回答",compact:"改用简答",partial:"仅返回已有信息"};
function Preview({name}:{name:string}){
  const [work,setWork]=useState(1250);
  const [verified,setVerified]=useState(2);
  const example=report.examples.find(e=>e.work_ms===work&&e.verified===verified)!;
  const choices:Record<string,string>=example.choices;
  return <details className="rp-preview">
    <summary>试算收尾时机</summary>
    <p>假设回答预计用时 {example.answer_ms} ms，检索预计用时 {example.retrieval_ms} ms。调整条件查看规则选择，试算不计入评测。</p>
    <div className="rp-check">
      <label>剩余时间　<select value={work} onChange={e=>setWork(+e.target.value)}>
        {Array.from(new Set(report.examples.map(e=>e.work_ms))).map(ms=><option key={ms} value={ms}>{ms} ms</option>)}
      </select></label>
      <label>已核实证据　<select value={verified} onChange={e=>setVerified(+e.target.value)}>
        {Array.from(new Set(report.examples.map(e=>e.verified))).map(n=><option key={n} value={n}>{n} / {example.requested}</option>)}
      </select></label>
    </div>
    <p aria-live="polite">现行规则 · {actions[example.baseline]}　<strong>{name} · {actions[choices[name]]}</strong></p>
  </details>;
}

function ResourceGate({canOperate}:{canOperate:boolean}){
  const [attempt,check]=useState(0);
  const [status,update]=useState<{canary?:TurnLatency["canary"];error?:boolean}>();
  useEffect(()=>{
    if(!attempt)return;
    const controller=new AbortController();
    requestLatency(controller.signal).then(result=>{
      if(!controller.signal.aborted)update({canary:result.canary});
    }).catch(()=>{if(!controller.signal.aborted)update({error:true})});
    return ()=>controller.abort();
  },[attempt]);
  const refresh=()=>{update(undefined);check(n=>n+1)};
  const c=status?.canary;
  const busy=attempt>0&&!status;
  return <>
    <section className="rs-box rp-panel">
      <div className="rs-split"><h2>资源策略灰度</h2>
        <button className="rs-link" disabled={busy} onClick={refresh}>{busy?"正在检查…":"检查灰度条件"}</button></div>
      <p>只调整只读查询的并发上限，独立于上方的回答策略。检查不会改变流量。</p>
      {status&&(!c||"error" in c?<div className="rp-check" role="status">
        <b>{status.error?"读取失败，请重新检查。":!c?"当前没有配置资源灰度实验。":
          c.error==="blocked"?"发布证据或运行配置未通过校验。":"灰度服务暂不可用。"}</b>
        <button disabled>启动 5% 灰度</button>
      </div>:(!canOperate||!c.can_operate)&&<p role="status">本次仅可查看。启动灰度需要账号具备运维权限，并由服务端授权。</p>)}
    </section>
    {c&&!("error" in c)&&<div className="rs-latency"><CanaryPanel key={String(canOperate)} data={{...c,can_operate:canOperate&&c.can_operate}} refresh={refresh}/></div>}
  </>;
}

export default function RsiRelease({study,canOperate,reasons}:{
  study?:DegradationStudy;canOperate:boolean;reasons:Record<string,string>
}){
  const [kind,setKind]=useState("catalog");
  const [name,choose]=useState("平衡简答");
  const [checked,show]=useState(false);
  const rows=report.rows.filter(r=>r.kind===kind);
  const current=rows.find(r=>r.name===name)??rows[0];
  const matched=study&&!("invalid" in study)&&study.execution==="synthetic"&&study.id===report.matrix;
  return <>
    <section className="rs-box rp-panel" aria-label="回答策略对比">
      <div className="rs-split"><h2>回答策略对比</h2>
        {matched&&<select aria-label="策略适用场景" value={kind} onChange={e=>{setKind(e.target.value);show(false)}}>
          {Object.entries(kinds).map(([k,label])=><option key={k} value={k}>{label}</option>)}
        </select>}</div>
      {!matched?<p role="status">{!study?"尚无回答策略报告。":"当前报告与候选策略的合成样本不匹配，已隐藏旧对照。"}需用同一批样本重新评测后才能检查候选。</p>:<>
        <p>时间紧时，助手应继续完整回答，还是提前给出简答？以下结果均与现行规则对比，使用同一场景的 {current.count} 条模拟留出样本。</p>
        <div className="rp-options">{rows.map(r=><button key={r.name} aria-pressed={r===current}
          onClick={()=>{choose(r.name);show(false)}}>
          <b>{r.name}</b><span>{r.saved>=0?"节省 ":"增加 "}{Math.abs(r.saved)} Token</span>
          <small>少完成 {r.losses} 条回答</small></button>)}</div>
        <p><b>{current.name}　</b>{current.note} 简答阈值 {current.pressure}%，最低证据覆盖率 {current.coverage}%。</p>
        <p>完整回答 P95 缩短 {current.latency} ms，和始终完整回答相比有 {current.harm} 条样本受损。</p>
        <Preview name={current.name}/>
        <div className="rp-check">
          <button className="rs-primary" aria-expanded={checked} onClick={()=>show(!checked)}>{checked?"收起检查":"上线检查"}</button>
          <a className="rs-link" download={"shadow-review-"+kind+".json"} href={"data:application/json;charset=utf-8,"+encodeURIComponent(JSON.stringify({
            matrix:report.matrix,simulated:true,published:false,eligible:false,scope:"shadow_review_only",
            shadow:{[kind]:[current.pressure,current.coverage]},comparison:current
          },null,2))}>导出影子评审单</a>
          <small>仅供对照，未改变线上回答</small>
        </div>
        {checked&&<div role="status" className="rp-result">
          <b>{current.name} · 暂不能上线</b>
          <p>{current.blocked.length?"离线检查未通过，"+current.blocked.map(code=>reasons[code]??code).join("、")+"。":"通过本组离线对照。"}
            目前仅有合成样本，仍需真实请求回放、质量与成本验收。系统只支持对照记录，尚未接入回答策略发布流程，提升账号权限也无法直接上线。</p>
          <button disabled>上线回答策略</button>
        </div>}
      </>}
    </section>
    <ResourceGate canOperate={canOperate}/>
  </>;
}
