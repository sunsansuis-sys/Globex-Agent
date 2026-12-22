import {useEffect,useState} from "react";
import {businessCases,reviewCase} from "./lib/rsi";
import {control} from "./RsiControl";
import AiReview from "./AiReview";
import Icon from "./components/Icon";
import "./businessCases.css";

type Diagnosis = {
  stage:string; evidence:string[]; causes:string[]; suggestions:string[];
  probes:{label:string;before:string;current:string;expected:string;passed:boolean}[];
};

function DiagnosticReport({data}:{data:Diagnosis}) {
  const successes = data.probes.filter(row=>row.passed).length;
  return <section className="bc-analysis" aria-label="自动诊断">
    <div className="bc-stage"><b>自动诊断</b><span>{data.stage}</span></div>
    <ul className="bc-observations">{data.evidence.map(text=><li key={text}>{text}</li>)}</ul>
    <div className="bc-findings">
      <div><h3>可能原因</h3><ol>{data.causes.map(text=><li key={text}>{text}</li>)}</ol></div>
      <div><h3>改进假设</h3><ol>{data.suggestions.map(text=><li key={text}>{text}</li>)}</ol></div>
    </div>
    {data.probes.length>0&&<div className="bc-checks">
      <h3>解析对照 <span data-success={successes===data.probes.length}>诊断时通过 {successes} / {data.probes.length}</span></h3>
      <div className="bc-scroll"><table aria-label="解析器合成复测">
        <thead><tr><th>合成输入</th><th>修复前参考版</th><th>诊断时版本</th><th>预期</th></tr></thead>
        <tbody>{data.probes.map(p=><tr key={p.label}><th scope="row">{p.label}</th>
          <td>{p.before}</td><td data-success={p.passed}>{p.current}</td><td>{p.expected}</td></tr>)}</tbody>
      </table></div>
      <small>用虚构商品测试解析逻辑。历史记录没有代码版本标识，参考版仅用于定位可能原因。真实选购结果仍需独立复核。</small>
    </div>}
  </section>;
}

type Item={analysis?:Diagnosis|null;id:string;title:string;vote:string;origin:string;created:number;sample:string|null;job:string;
  suggestion:string;tests:string[];revision:number;review:string;followup:boolean;proof:string|null};
type Report={enabled:boolean;canReview:boolean;stats:Record<string,number>;items:Item[]};
const stages:Record<string,string>={investigate:"排查中",fixed:"已登记修复，待复测",failed:"复测未过",passed:"人工复测通过",dismiss:"已排除"};
const choices:Record<string,string[]>={"":["investigate","dismiss"],investigate:["fixed","dismiss"],fixed:["passed","failed"],passed:["investigate"],failed:["investigate"],dismiss:["investigate"]};
const reviewActions:Record<string,[string,string]>={
  investigate:["search","开始排查"], dismiss:["close","排除问题"], fixed:["edit","登记修复"],
  passed:["check","复测通过"], failed:["close","复测未过"]
};
const votes:Record<string,string>={helpful:"有帮助",wrong:"推荐不符",repeated:"重复追问",price:"价格问题",unmet:"未解决"};

export default function BusinessCases({refresh,submitted}:{refresh:number;submitted?:(id:string)=>void}){
  const [selected,select]=useState<Record<string,number>>({});
  async function distill(){
    wait(true);fail("");
    try{
      const result=await control<{id:string}>("jobs/distill",{cases:Object.entries(selected).map(([id,revision])=>({id,revision}))});
      submitted?.(result.id);
    }catch(e){fail(e instanceof Error?e.message:"提炼失败")}
    finally{wait(false)}
  }
  const job=new URLSearchParams(location.search).get("case")||"";
  const [report,set]=useState<Report>(),[offset,page]=useState(0),[version,reload]=useState(0);
  const [error,fail]=useState(""),[saving,wait]=useState(false);
  useEffect(()=>{
    const c=new AbortController();
    fail("");
    businessCases(offset,c.signal,job).then(x=>{if(!c.signal.aborted)set(x);})
      .catch(e=>{if(!c.signal.aborted){fail(e.message);set(undefined);}});
    const timer=setTimeout(()=>reload(n=>n+1),15000);
    return ()=>{c.abort();clearTimeout(timer);};
  },[refresh,offset,version,job]);
  useEffect(()=>{
    if(report)select(prev=>Object.fromEntries(report.items.filter(x=>prev[x.id]===x.revision).map(x=>[x.id,x.revision])));
  },[report]);
  const [decision,choose]=useState<{item:Item;action:string}>();
  async function record(item:Item,action:string,file?:File){
    if(action!=="investigate"&&!file?.size){fail("请选择一份非空的复核材料。");return;}
    if(file&&file.size>20*1024*1024){fail("请选择 20 MB 以内的材料。");return;}
    wait(true);fail("");
    try{
      const bytes=file?await file.arrayBuffer():new TextEncoder().encode(JSON.stringify([item.id,item.revision,item.sample]));
      const hash=await crypto.subtle.digest("SHA-256",bytes);
      const evidence=Array.from(new Uint8Array(hash),b=>b.toString(16).padStart(2,"0")).join("");
      await reviewCase({job:item.id,revision:item.revision,action,evidence});choose(undefined);reload(n=>n+1);
    }
    catch(e){fail(e instanceof Error?e.message:"登记失败");}
    finally{wait(false);}
  }
  return <div className="rs-inner business-cases">
    {report?.canReview&&<AiReview refresh={refresh}/>}
    <h2>业务失败案例</h2>
    <p>以下统计来自本机规则和反馈，包含历史补录，独立审查结果单独展示。系统对照选购需求、工具调用和最终回答，自动生成排查建议，不自动训练或发布。每 15 秒刷新。</p>
    {error&&<p role="alert">{error}</p>}
    {!report&&!error&&<p>正在读取案例…</p>}
    {report&&<>
      {!report.enabled&&<p role="alert">当前未启用新业务采集。</p>}
      <div className="bc-totals">{Object.entries({total:"采集轮次",cases:"异常与待核对",negative:"负向反馈",helpful:"有帮助",pending:"待分析"}).map(([key,text])=>
        <div key={key}>{text}<strong>{report.stats[key]}</strong></div>)}</div>
      {job&&<p>正在查看轨迹关联的案例。<a href="/?view=rsi&tab=business">查看全部案例</a></p>}
      {!report.items.length&&<p>本页暂无案例。正常对话和仅有好评的轮次不单列。</p>}
      {submitted&&report.canReview&&<button className="rs-primary" disabled={saving||!Object.keys(selected).length} onClick={distill}>一键提炼（已选 {Object.keys(selected).length}）</button>}
      {report.items.map(x=><article key={x.id}>
        {submitted&&report.canReview&&!x.analysis&&x.job==="done"&&!["passed","dismiss"].includes(x.review)&&<label>
          <input type="checkbox" checked={selected[x.id]===x.revision} onChange={e=>{
            const next={...selected};if(e.target.checked)next[x.id]=x.revision;else delete next[x.id];select(next);
          }}/> 送入提炼</label>}
        <header><strong>{x.title}</strong><span>{stages[x.review]||(x.job==="done"?"已诊断，待复核":x.job==="failed"?"处理失败":"排队中")}</span></header>
        <small>{new Date(x.created*1000).toLocaleString()} · {x.origin==="history"?"历史补录":x.origin==="feedback"?"主动评价":"实时采集"} · {x.vote?votes[x.vote]:"无评价"} · {x.id.slice(0,12)}</small>
        {x.analysis?<DiagnosticReport data={x.analysis}/>:<p>{x.suggestion}</p>}
        <details open={!!job}><summary>复测建议与复核操作</summary>
          {x.tests.length>0&&<ul className="bc-tests">{x.tests.map(t=><li key={t}>{t}</li>)}</ul>}
          {x.proof&&<p>已登记复核记录</p>}
          {x.followup&&<p>修复登记后同一需求有正向反馈，仍需独立复测。</p>}
          {report.canReview&&x.job==="done"&&choices[x.review]&&<div className="bc-actions" role="group" aria-label="案例复核">
            {choices[x.review].map(action=>{
              const [icon,label]=reviewActions[action];
              return <button key={action} type="button" disabled={saving}
                aria-expanded={decision?.item.id===x.id&&decision.action===action}
                onClick={()=>choose({item:x,action})}><Icon name={icon}/>{label}</button>;
            })}
          </div>}
          {decision?.item.id===x.id&&<form className="case-action" onSubmit={e=>{
            e.preventDefault();
            const file=new FormData(e.currentTarget).get("file");
            void record(decision.item,decision.action,file instanceof File?file:undefined);
          }}>
            <p>确认将此案例更新为「{stages[decision.action]}」？</p>
            {decision.action==="investigate"?<p>将关联当前诊断记录，不会更改选购结果。</p>:<label>
              选择复核材料（仅在本机计算文件摘要，不上传原件）
              <input type="file" name="file" required/>
            </label>}
            <div className="bc-actions">
              <button type="submit" disabled={saving}>确认登记</button>
              <button type="button" disabled={saving} onClick={()=>choose(undefined)}>取消</button>
            </div>
          </form>}
        </details>
      </article>)}
      {offset>0&&<button onClick={()=>page(offset-50)}>上一页</button>}
      {!job&&offset+50<report.stats.cases&&<button onClick={()=>page(offset+50)}>下一页</button>}
    </>}
  </div>;
}
