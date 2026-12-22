import { useState } from "react";
import type { Tab } from "./RsiCenter";
import data from "./rsiExamples.json";
import "./rsiWalkthrough.css";

type Example = typeof data.cases[number];
type Go = (tab:Tab)=>void;
const stages: [Tab,string][] = [
  ["traces","选购轨迹"],["business","业务反馈"],["diagnosis","失败诊断"],
  ["schedule","自动调度"],["versions","提炼 Skill"],["examples","检索复测"],
];

function download(name:string, doc:unknown) {
  const url=URL.createObjectURL(new Blob([JSON.stringify(doc,null,2)],{type:"application/json"}));
  const link=document.createElement("a");
  link.href=url;
  link.download="demo-"+name+".json";
  link.click();
  setTimeout(()=>URL.revokeObjectURL(url),1000);
}

function Evidence({c}:{c:Example}) {
  return <details><summary>核对本次演示的证据编号</summary>
    {Object.entries({"业务案例":c.fault.case,"对照来源":c.source,"轨迹摘要":c.trace,
      "调度任务":c.job,"改进运行":c.run,"草稿指纹":c.skillHash}).map(([key,value])=>
      <p key={key}>{key}　<code>{value}</code></p>)}
  </details>;
}

function Results({c}:{c:Example}) {
  return <div className="rw-cols">{[c.before,c.after,c.reverseResult].map((r,i)=>
    <section key={i}><b>{["故障回放","按规则修正","反向检查"][i]} · {r.calls.length?r.products.length+" 件":"未查询"}</b>
      {r.products.map(p=><p key={p.product_id}>{p.title}<br/><small>{p.product_id} · {p.pricing.spec} · 寄往 {p.pricing.ship_to}</small>
        <br/>单价 {p.price_major} {p.currency} · 运费 {p.pricing.freight_major} {p.currency}</p>)}
      {!r.products.length&&<p>{r.calls.length?"没有符合条件的商品":"没有新的商品证据"}</p>}
      <details><summary>检索条件与库存</summary><pre>{JSON.stringify({请求:r.calls,结果:r.products.map(p=>({
        商品:p.product_id,可选规格:p.eligible_sku_ids,库存:p.skus.map(s=>[s.spec,s.stock])}))},null,2)}</pre></details>
    </section>)}</div>;
}

function Chapter({tab,c,go}:{tab:Tab,c:Example,go:Go}) {
  const notes=[
    "记录两次需求，核对第二次变化。",c.signal+"。标记问题并安排复查。",
    c.problem+"。比对正确请求与故障请求。","开发样本关联 1 个任务，重复扫描未新增任务。",
    c.rule+"。生成 1 份草稿，未进入发布流程。",c.boundary,
  ];
  const delta=c.id==="stock"?"未查询 → 重新查库存":String(c.old)+" → "+String(c.new);
  switch(tab){
    case "pipeline":return <>
      <h3>沿着这次选购核对六个环节</h3>
      <div className="rw-cols">{stages.map(([key,title],i)=>
        <button key={key} onClick={()=>go(key)}><b>0{i+1}　{title} ↗</b><p>{notes[i]}</p></button>)}</div>
      <p>业务反馈用于定位问题。这里另行构造一对开发样本，再由调度器生成草稿。诊断记录本身不能直接发布。</p>
    </>;
    case "traces":return <>
      <h3>请求完成，买家就一定满意吗？</h3>
      {[c.fault,c.follow].map((t,i)=><section key={t.id}><b>{i?"修正后":"故障回放"} · {t.count} 个事件</b>
        <p>{i?c.answer:c.risk}</p><small>轨迹 {t.id}　·　检索 {[c.before,c.after][i].calls.length} 次　·　流程{t.status==="completed"?"已完成":"待核对"}</small></section>)}
      <p>两条合成轨迹属于同一会话。流程完成只表示收到了结束事件，还要核对商品事实。</p>
    </>;
    case "business":return <>
      <h3>{c.signal}</h3><p>模拟反馈进入案例库后，依次执行调查、标记修复、复查通过。</p>
      <section><b>复查依据 · {c.matched?"已关联后续轨迹":"缺少后续轨迹"}</b><p>{delta}</p><p>{c.counter}</p><p>{c.boundary}</p></section>
      <p>本例由脚本模拟人工复核，没有改动实际业务工单。</p>
    </>;
    case "diagnosis":return <>
      <h3>{c.problem} · {delta}</h3><p>{c.risk}</p>
      <section><b>从 {c.change.pairs} 对开发样本提取「{c.rule}」</b><p>{c.change.action}</p><p>{c.change.exception}</p></section>
      <p>对照组按最新要求查询，故障组故意保留错误。只改变这个条件，检查它是否能解释偏差。</p>
    </>;
    case "versions":return <>
      <h3>{c.rule} · 只读草稿</h3><pre>{c.skill.body}</pre>
      <p>已验证隔离、只读、缺少工具时拒绝、撤销版本后拒绝、恢复原版。单个开发样本不足以放行。</p>
      <button onClick={()=>download(c.id,c.skill)}>下载此版 Skill 草稿</button>
    </>;
    case "schedule":return <>
      <h3>这条失败会重复触发吗？</h3>
      <p>扫描到「{c.title}」的开发对照，核对来源和指纹，完成一次调度，生成「{c.rule}」草稿。</p>
      <section>五份输入对应五个任务。再次扫描时没有新任务，再次合并同一条规则也没有产生新版本。</section>
      <p>任务已关联运行记录，可在下方对照编号。演示不启动后台定时任务。</p>
    </>;
    case "evolution":return <>
      <h3>加入新规则时，前面的规则还在吗？</h3>
      {data.generations.map((g,i)=><p key={g.sha}><b>第 {i+1} 版　+ {data.cases[i].rule}</b>　复查通过 {g.checks.length} / {i+1}　·　{data.cases.slice(0,i+1).map(x=>x.title).join("、")}</p>)}
      <p>共 15 次累积复查，复用的是这 5 个已知场景。尚未检验陌生任务或长期线上效果。</p>
      <details><summary>查看合并版 Skill</summary><pre>{data.combined.body}</pre></details>
      <button onClick={()=>download("combined",data.combined)}>下载五项合并草稿</button>
    </>;
    case "history":return <>
      <h3>从故障找到对应的复测版本</h3>
      {data.cases.map(x=><section key={x.id}><b>{x.title} · {x.rule}</b><p>故障 {x.fault.id} → 草稿 {x.version} → 复测 {x.follow.id}</p></section>)}
    </>;
    case "latency":return <>
      <h3>本地检索花了多久？</h3>
      <div className="rw-cols">{[c.before,c.after,c.reverseResult].map((r,i)=><section key={i}>
        <small>{["故障回放","修正复测","反向检查"][i]}</small><p><b>{r.ms===null?"未调用":r.ms+" ms"}</b></p></section>)}</div>
      <p>这里只计一次本地目录检索。跳过核实时没有耗时样本。未包含模型、联网或排队，无法据此判断线上速度。</p>
    </>;
    case "examples":return <><h3>逐件核对 · {delta}</h3><p>{c.counter}</p><Results c={c}/></>;
    case "overview":return <>
      <h3>5 个问题　/　5 份单项草稿　/　0 次发布</h3>
      {data.cases.map(x=><p key={x.id}><b>{x.title}　</b>{x.answer}</p>)}
    </>;
  }
}

export default function Walkthrough({tab,go,canPractice}:{tab:Tab,go:Go,canPractice?:boolean}){
  const ab=tab==="statistics";
  const param=ab?"experiment":"example";
  const [query,setQuery]=useState(()=>new URLSearchParams(location.search));
  const c=data.cases.find(x=>(ab?x.ab:x.id)===query.get(param))??data.cases[0];
  const result=c.abResult;
  function select(id:string){
    const url=new URL(location.href);
    url.searchParams.set(param,id);
    history.replaceState(null,"",url);
    setQuery(url.searchParams);
  }
  const next=stages[stages.findIndex(([key])=>key===tab)+1]??["evolution","长期演进"];
  return <main className="rw">
    <div className="rw-top"><b>案例演示　/　{ab?"独立统计实验":"选购复盘"}</b>
      {canPractice&&<a className="rw-action" href={"/?view=rsi&practice=1&example="+(ab?"budget":c.id)}>{ab?"动手跑选购案例":"亲自运行这个案例"} →</a>}
      <span>只读 · 未调用模型 · 未发布</span></div>
    <p>{ab?"五组独立合成流量，使用实际决策规则。与购物案例及 Skill 收益无关。":"买家对话与反馈为模拟数据。按已标注条件实跑本地检索、诊断和调度，复测由脚本按草稿规则修正参数。"}</p>
    <div className="rw-pick">{data.cases.map((x,i)=>
      <button key={x.id} aria-pressed={x===c} onClick={()=>select(ab?x.ab:x.id)}>
        <small>0{i+1}　{ab?x.abResult.action:x.rule}</small><strong>{ab?x.abResult.label:x.title}</strong></button>)}</div>
    {ab?<article>
      <h2>A/B 测试怎么看？</h2>
      <p>把买家随机分成两组，A 组使用原方案，B 组使用新方案。两组都看同一个指标，例如首次在规定时间内完成任务的比例。先核对分流和数据质量，再看差异是否可靠。</p>
      <p>本组计划给 B 组 5% 的流量，{result.count} 条里预计约 {Math.round(result.count*.05)} 条，实际有 {result.used.B} 条（{(result.used.B/result.count*100).toFixed(1)}%）。</p>
      <h3>{result.label} · {result.action}</h3><p>{result.why}</p>
      <section>输入 {result.count} 条　·　A 组 {result.used.A}　·　B 组 {result.used.B}
        <p>{result.difference===null?"当前没有可报告的检验差值":"决策时 B 相对 A 的差值 "+(result.difference*100).toFixed(2)+" 个百分点"}</p>
        <small>组别数量为可用记录总数。序贯检验可能提前停止。这里只展示建议，不会改变流量。</small></section>
    </article>:<article>
      <h2>{c.lesson}</h2><p>买家　{c.lines[0]}</p><p>补充　{c.lines[1]}</p>
      <aside><b>复测结果　</b>{c.answer}</aside>
      <Chapter tab={tab} c={c} go={go}/>
      <Evidence c={c}/>
    </article>}
    <div className="rw-foot">
      {tab!=="pipeline"&&<button onClick={()=>go("pipeline")}>← 全链路核对</button>}
      {tab!=="evolution"&&tab!=="statistics"&&<button onClick={()=>go(next[0])}>下一步 · {next[1]} →</button>}
      {tab!=="versions"&&tab!=="statistics"&&<button onClick={()=>go("versions")}>查看单项 Skill</button>}
      {tab!=="statistics"&&<button onClick={()=>go("statistics")}>独立 A/B 示例</button>}
    </div>
  </main>;
}
