import {useState} from "react";
import {number, type Attribution, type CostGroup} from "./lib/rsi";

const signed=(v:number)=>(v>0?"+":"")+number(v);
const seconds=(v:number|null)=>v==null?"未知":number(v/1000)+" s";
const names:Record<string,string>={learning_search_eval:"检索评测",failure_critic:"Critic 反思"};
const fields:Record<string,string>={normalized_query:"检索词",category:"品类",product_type:"商品类型",
  preferred_product_type:"偏好类型",prefer_lightweight:"轻量偏好",top_k:"返回数量",price_max_major:"预算上限",
  ship_to:"目的地",target_currency:"币种",other:"其他字段"};

function Breakdown({groups}:{groups:CostGroup[]}) {
  const [index,select]=useState(0);
  const g=groups[index]??groups[0];
  const max=Math.max(1,...groups.map(x=>Math.abs(x.delta.tokens)));
  const changes=Object.entries(g.candidate.changes).sort((a,b)=>b[1]-a[1]);
  return <div className="rs-cost-body">
    <div className="rs-cost-groups"><h3>各场景 Token 增量</h3>
      {groups.map((row,i)=><button key={row.group} aria-pressed={i===index} onClick={()=>select(i)}>
        <span>{row.name}</span>
        <i><i className={row.delta.tokens<0?"saving":""} style={{width:Math.abs(row.delta.tokens)/max*100+"%"}}/></i>
        <b>{signed(row.delta.tokens)}</b>
      </button>)}
      <p className="rs-foot">按候选减基线排序。点选场景核对额外请求与检索参数变化。</p>
    </div>
    <div className="rs-cost-focus">
      <h3>{g.name} · {g.pairs} 组配对</h3>
      <dl>{[["首次输入",g.delta.first_input],["后续输入",g.delta.later_input],["输出",g.delta.output]].map(([key,n])=>
        <div key={key}><dt>{key}</dt><dd>{signed(Number(n))}</dd></div>)}</dl>
      <p>模型请求 {g.baseline.calls} → {g.candidate.calls} 次　商品检索 {g.baseline.searches} → {g.candidate.searches} 次</p>
      <p>同参重复 {g.baseline.repeated} → {g.candidate.repeated} 次　变参检索 {g.baseline.revised} → {g.candidate.revised} 次</p>
      {changes.length>0&&<p className="rs-foot">候选变更字段　{changes.map(([k,n])=>(fields[k]??k)+" × "+n).join("、")}</p>}
      <p className="rs-foot">本组差值最大的配对　{g.largest.case} · 第 {g.largest.repeat+1} 次 · {signed(g.largest.delta_tokens)} Token</p>
    </div>
  </div>;
}

function TailDetail({data}:{data:Attribution}) {
  if(!data.p95)return null;
  return <>
    <div className="rs-cost-body">
      {(["baseline","candidate"] as const).map(arm=>{
        const p=data.p95![arm];
        return <div key={arm} className="rs-cost-focus">
          <h3>{arm==="baseline"?"基线":"候选"} · {seconds(p.elapsed_ms)}</h3>
          <p className="rs-foot">{p.case} · 第 {p.repeat+1} 次</p>
          <dl><div><dt>模型累计</dt><dd>{seconds(p.model_ms)}</dd></div>
            <div><dt>未拆分耗时</dt><dd>{seconds(p.residual_ms)}</dd></div>
            <div><dt>检索次数</dt><dd>{p.searches}</dd></div></dl>
        </div>;
      })}
    </div>
    <p className="rs-foot">{data.same_p95_pair?"两侧 P95 对应同一配对。":"两侧 P95 来自不同配对，请分别解读。"}
      未拆分耗时为端到端耗时减去模型累计耗时，包含工具和其他流程。缺失或相减为负时显示未知。</p>
  </>;
}

export default function RsiCost({data,title}:{data:Attribution;title:string}) {
  const pages=data.groups?.length?["场景","P95 耗时","智能体"]:["智能体"];
  const [tab,choose]=useState(pages[0]);
  const d=data.totals?.delta;
  return <section className="rs-box rs-cost" aria-label="执行成本归因">
    <div className="rs-split">
      <h2>执行成本归因 <small>{title}</small></h2>
      <div className="rs-cost-tabs">{pages.map(k=>
        <button aria-pressed={tab===k} key={k} onClick={()=>choose(k)}>{k}</button>)}</div>
    </div>
    {tab==="场景"&&data.groups&&d&&<>
      <div className="rs-cost-equation">
        <span>总变化 <b>{signed(d.tokens)} Token</b></span>
        <span>共同请求序号 <b>{signed(d.aligned_tokens)}</b></span>
        <span>单边追加请求 <b>{signed(d.extra_request_tokens)}</b></span>
      </div>
      <Breakdown groups={data.groups}/>
      <p className="rs-foot">同一次运行内比较完整检索参数。相同参数再次出现计为重复，首次出现的新参数组合从第二次检索起计为变参。请求按序号对齐，不代表语义相同。</p>
    </>}
    {tab==="P95 耗时"&&<TailDetail data={data}/>}
    {tab==="智能体"&&<>
      {Object.entries(data.agents).map(([name,a])=><div className="rs-job" key={name}>
        <div><b>{names[name]??name}</b><small>{a.archived?"复用历史记录":name==="learning_search_eval"?"基线与候选合计":"本轮复核"}</small></div>
        <div>{a.tokens==null?"未知":number(a.tokens)} Token<small>输入 {a.input??"未知"} · 输出 {a.output??"未知"}</small></div>
        <span>{a.calls??"未知"} 次请求</span><span>{seconds(a.model_ms)}</span>
      </div>)}
      <p className="rs-foot">只统计账本可识别的智能体。模型耗时按请求累加，复用存档不算本轮新增用量。</p>
    </>}
  </section>;
}
