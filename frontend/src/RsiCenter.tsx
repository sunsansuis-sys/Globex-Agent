import LanguageMenu from "./LanguageMenu";
import { lazy, Suspense, useEffect, useState, type ReactNode } from "react";
const Casebook=lazy(()=>import("./RsiCasebook"));
const Practice=lazy(()=>import("./RsiPractice"));
const Walkthrough=lazy(()=>import("./RsiWalkthrough"));
import Icon from "./components/Icon";
import RsiControl from "./RsiControl";
const Retrieval=lazy(()=>import("./RetrievalEvaluationPage"));
import BusinessCases from "./BusinessCases";
import RsiSchedule from "./RsiSchedule";
import RsiEvolution from "./RsiEvolution";
import RsiOutcome from "./RsiOutcome";
import RsiLatency from "./RsiLatency";
import RsiCost from "./RsiCost";
import RsiDraftPair from "./RsiDraftPair";
import RsiEvaluation,{matchingExercise,useEvaluation} from "./RsiEvaluation";
import RsiPipeline from "./RsiPipeline";
import { change, countFailures, format, last, metricLabel, profileLabel, requestRsi, routeLabel,
  stateLabel, time, value, type Dashboard, type Metric, type Round, type Run } from "./lib/rsi";
import "./rsiCenter.css";
import ShoppingTraces from "./ShoppingTraces";
import {logout,type Permissions} from "./AdminGate";

const tabs = {overview:"运行总览",diagnosis:"失败诊断",versions:"版本与预审",schedule:"自动调度",evolution:"长期演进",history:"运行历史",latency:"延迟分析",pipeline:"全链路核对",business:"业务失败案例",traces:"选购轨迹",examples:"检索复测",statistics:"A/B 决策",evaluation:"草稿评测",jobs:"配对评测",capabilities:"能力版本",health:"检索评测"};
export type Tab = keyof typeof tabs;
const workspaces: [string,Tab[]][]=[
  ["线上轨迹与问题池",["business","traces"]],
  ["候选提炼与评测",["jobs","overview","diagnosis","schedule","history","pipeline"]],
  ["线上能力库与发布",["capabilities","versions"]],
  ["演进趋势与系统健康",["evolution","latency","health"]]
];
const symbols: Record<string,ReactNode> = {
  jobs:<path d="M5 4v16M19 4v16M9 8h7l-3-3m2 11H8l3 3"/>,
  capabilities:<path d="M4 4h16v16H4zM4 10h16M10 10v10"/>,
  health:<path d="M2 12h5l3-8 4 16 3-8h5"/>,
  evaluation:<><rect x="3" y="3" width="18" height="18" rx="4"/><path d="M8 12l3 3 5-6"/></>,
  examples:<path d="m16 16 5 5 M18 10a8 8 0 1 1-16 0 8 8 0 1 1 16 0"/>,
  statistics:<path d="M4 20V9m7 11V4m7 16v-6"/>,
  traces:<path d="M3 12h5l3-8 4 16 3-8h3"/>,
  business:<path d="M4 4h16v13H8l-4 4V4Zm8 3v4m0 2v1"/>,
  pipeline:<><rect x="3" y="3" width="6" height="6" rx="2"/><rect x="15" y="15" width="6" height="6" rx="2"/><path d="M9 6h6a3 3 0 0 1 0 6H9a3 3 0 0 0 0 6h6"/></>,
  latency:<><path d="M3 4v16h18M6 8h4m1 4h7m-7 4h3m2 0h4"/></>,
  evolution:<><path d="M3 3v18h18M6 15l5-6 4 3 6-8m-6 0h6v6"/></>,
  schedule:<><rect x="3" y="5" width="18" height="16" rx="3"/><path d="M3 10h18M8 3v4m8-4v4m-8 8 3 3 5-5"/></>,
  overview:<><rect x="3" y="3" width="7" height="7" rx="1.6"/><rect x="14" y="3" width="7" height="7" rx="1.6"/><rect x="3" y="14" width="7" height="7" rx="1.6"/><rect x="14" y="14" width="7" height="7" rx="1.6"/></>,
  diagnosis:<><path d="M2 12h5l3-8 4 16 3-8h5"/></>,
  versions:<><path d="M6 15V7m1 9c9 0 11-2 11-8"/><circle cx="6" cy="5" r="2.6"/><circle cx="6" cy="19" r="2.6"/><circle cx="18" cy="5" r="2.6"/></>,
  history:<><path d="M3 10a9 9 0 1 1 2 8M3 4v6h6m3-3v6l3 2"/></>,
  refresh:<><path d="M3 10a9 9 0 0 1 16-4l2 3m0-6v6h-6m6 5a9 9 0 0 1-16 4l-2-3m0 6v-6h6"/></>,
  download:<path d="M12 3v12m-5-5 5 5 5-5M4 16v4h16v-4"/>,
  shield:<path d="m12 2 8 3v7q0 6-8 10-8-4-8-10V5Zm-4 10 3 3 5-6"/>,
  next:<path d="m9 6 6 6-6 6"/>,
  down:<path d="m6 9 6 6 6-6"/>,
  quality:<><circle cx="12" cy="12" r="9"/><path d="m8 12 3 3 5-6"/></>,
  tokens:<><ellipse cx="12" cy="6" rx="8" ry="3"/><path d="M4 6v12c0 4 16 4 16 0V6M4 12c0 4 16 4 16 0"/></>,
  p95_ms:<><circle cx="12" cy="14" r="8"/><path d="M9 2h6m-3 4V2m0 12 4-4m2-2 2-2"/></>,
};
function Glyph({name}:{name:string}) {
  return symbols[name] ? <svg viewBox="0 0 24 24" aria-hidden="true">{symbols[name]}</svg> : <Icon name={name}/>;
}
function badgeColor(decision:string) {
  if (["operations","blocked","safety","evidence","unresolved","round_limit","critic_error","environment_changed","history_gap"].includes(decision)) return "warn";
  return decision==="review_candidate"?"good":decision==="no_evidence"?"muted":"";
}
function Status({run}:{run:Run}) {
  if(run.historical_source)return <span className="rs-badge muted">历史代码版本</span>;
  return <span className={"rs-badge "+badgeColor(run.decision)}>{run.decision==="draft"?"待模型评测":run.label}</span>;
}
function reviewStatus(round:Round) {
  if (round.review) return round.review.decision==="accept"?"已同意送审":"已退回修改";
  if (!round.eligible) return "未达到送审条件";
  return ["unregistered","draft"].includes(round.state||"") ? "待预审" : stateLabel[round.state!]||"状态未知";
}
function Summary({run,round}:{run:Run;round:Round}) {
  const metrics = round.metrics;
  return <section className="rs-stats" aria-label="运行关键指标">
    <div className="rs-decision">
      <svg viewBox="0 0 245 130" preserveAspectRatio="none" aria-hidden="true">
        {Array.from({length:23},(_,i)=><path key={i} d={"M-10 "+(108+i*2)+" C90 "+(62+i*5)+" 116 "+(182-i*1.8)+" 196 "+(75-i)+" Q224 "+(39-i*2)+" 260 "+(55-i*2)}/>)}
      </svg>
      <div>本次决策</div><strong>{run.decision==="draft"?"待模型评测":run.label}</strong><small>{run.decision==="smoke_only"?"仅验证链路，保留基线":run.decision==="review_candidate"?reviewStatus(last(run)):"未自动发布"}</small>
    </div>
    {metrics ? (["quality","tokens","p95_ms"] as Metric[]).map(k=>{
      const d=change(metrics,k);
      return <div className="rs-kpi" key={k}><div><Glyph name={k}/>{k==="quality"?"检索通过率":metricLabel[k]}</div>
        <strong>{format(value(metrics.candidate,k),k)}</strong>
        <small>基线 {format(value(metrics.baseline,k),k)}<span className={d.tone}>{d.text}</span></small>
      </div>;
    }) : ([["输入轨迹",round.runs,"含隔离记录"],["失败记录",countFailures(round),"按主因计数"],["改进假设",round.proposals,"待独立验证"]] as const).map(([label,n,hint])=>
      <div className="rs-kpi" key={label}><div>{label}</div><strong>{n??"—"}</strong><small>{hint}</small></div>)}
  </section>;
}

function Performance({run,round}:{run:Run;round:Round}) {
  const [metric,setMetric]=useState<Metric>("tokens");
  const [trend,setTrend]=useState(false);
  const [active,setActive]=useState<number|null>(null);
  const points = trend ? run.rounds.flatMap(r=>r.metrics?[{...r.metrics,label:"第 "+r.number+" 轮"}]:[]) : round.points;
  const max = Math.max(1,...points.flatMap(p=>[value(p.baseline,metric)??0,value(p.candidate,metric)??0]));
  const step = metric==="tokens"? Math.pow(10,Math.max(0,Math.floor(Math.log10(max))-1))*5 : 1;
  const top = metric==="quality"?100:Math.ceil(max/4/step)*4*step;
  return <section className="rs-box rs-performance">
    <div className="rs-split"><div className="rs-buttons">
      <button className={!trend?"on":""} onClick={()=>{setTrend(false);setActive(null)}}>场景对比</button>
      <button className={trend?"on":""} onClick={()=>{setTrend(true);setActive(null)}}>轮次趋势</button></div>
      <select aria-label="比较指标" value={metric} onChange={e=>setMetric(e.target.value as Metric)}>
        {(Object.keys(metricLabel) as Metric[]).map(k=><option key={k} value={k}>{metricLabel[k]}</option>)}
      </select>
    </div>
    {points.length>0 ? <>
      <div className="rs-legend"><span>基线版本</span><span>候选版本</span></div>
      <div className="rs-chart">
        {[4,3,2,1,0].map(i=><div key={i} style={{bottom:i*25+"%"}} className="rs-axis"><span>{format(top*i/4,metric)}</span></div>)}
        {points.map((p,i)=>{
          const a=value(p.baseline,metric), b=value(p.candidate,metric);
          return <button key={p.label} onMouseEnter={()=>setActive(i)} onMouseLeave={()=>setActive(null)}
            onClick={()=>setActive(i)} onFocus={()=>setActive(i)} onBlur={()=>setActive(null)}
            aria-label={p.label+"，基线 "+format(a,metric)+"，候选 "+format(b,metric)} className="rs-group">
            <i style={{height:(a??0)/top*100+"%"}}/><i style={{height:(b??0)/top*100+"%"}}/>
            <span>{p.label}</span>
            {active===i&&<small className="rs-tip">{p.label}<br/>基线　{format(a,metric)}<br/>候选　{format(b,metric)}</small>}
          </button>
        })}
      </div>
      <div className="rs-foot">{!trend&&round.metrics&&<>候选通过 {round.metrics.candidate.passed} / {round.metrics.candidate.runs} 次检索。 </>}
        {trend&&points.length===1?"只有一轮有效数据，尚不能判断趋势。":metric==="tokens"?"统计检索评测的输入与输出，不含 Critic 请求。":metric==="quality"?"只统计实际检索断言，不代表交易或回答质量。":"按实际运行统计，冒烟小样本仅供参考。"}</div>
    </> : <div className="rs-empty"><Glyph name="compare"/><b>暂无可比指标</b><p>{run.advice}</p></div>}
  </section>;
}

function Flow({run,round,go}:{run:Run;round:Round;go:(tab:Tab)=>void}) {
  const rows: [string,string,string,Tab][]=[
    ["layers","轨迹分析",round.runs+" 条记录 · "+(round.routes?.excluded??0)+" 条隔离","diagnosis"],
    ["bulb","Critic 反思",round.critic_mode?(round.archived?"复用存档":round.critic_mode==="model"?"模型复核":"规则复核")+" · "+round.proposals+" 组假设":"未执行","diagnosis"],
    ["leaf","Skill 提炼",round.version?round.changes.length+" 条增补 · "+(stateLabel[round.state!]||"草稿"):"未生成候选","versions"],
    ["compare","模型配对评测",round.results?round.results.wins+" 次改对 · "+round.results.losses+" 次退化":round.decision==="blocked"?"评测阻断":"未执行","history"],
    ["shield","人工预审",reviewStatus(round),"versions"]
  ];
  return <section className="rs-box rs-flow"><div className="rs-split"><h2>优化流程</h2><small>第 {round.number} / {run.maxRounds} 轮</small></div>
    {rows.map(([icon,title,detail,tab],i)=><button key={title} onClick={()=>go(tab)}
      className={(i===4&&!round.eligible)||(i===2&&!round.version)||(i===3&&!round.metrics)?"dim":""}>
      <span><Glyph name={icon}/></span><div><b>{title}</b><small>{detail}</small></div><Glyph name="next"/></button>)}
  </section>;
}

function Diagnosis({round}:{round:Round}){
  const [category,select]=useState("");
  const records = round.failures.filter(r=>!category||r.category===category);
  return <div className="rs-diagnosis">
    <section className="rs-box"><h2>失败主因</h2>
      {!round.problems.length&&<p>没有需要归因的失败记录。</p>}
      {round.problems.map(p=><button key={p.code} className={category===p.code?"on":""}
        aria-pressed={category===p.code} onClick={()=>select(category===p.code?"":p.code)}>
        <div className="rs-split"><b>{p.name}</b><b>{p.count} 次</b></div>
        <i><span style={{width:p.count/countFailures(round)*100+"%"}}/></i>
        <small>{p.advice}</small></button>)}
    </section>
    <section className="rs-box"><div className="rs-split"><h2>配对记录</h2>
      <button className="rs-link" onClick={()=>select("")}>全部主因</button></div>
      <p>隔离记录不参与分析。{round.failures.length<countFailures(round)?"仅展示前 200 条明细。":""}</p>
      {!records.length&&<p>暂无匹配记录。</p>}
      {records.map(r=><div className="rs-record" key={r.row}>
        <b>#{r.row} {r.control?" ↔ #"+r.control:""}</b>
        <div><b>{round.problems.find(p=>p.code===r.category)?.name}</b><small>{r.codes.join(" · ")}</small></div>
        <span className="rs-badge">{routeLabel[r.route]||"诊断"}</span></div>)}
    </section>
  </div>;
}

function Versions({run,round,canReview,reload}:{run:Run;round:Round;canReview:boolean;reload:()=>void}) {
  const [reason,choose]=useState(""), [pending,setPending]=useState(false), [error,fail]=useState("");
  const enabled = round.eligible && canReview && ["unregistered","draft"].includes(round.state||"") && !round.review;
  async function submit(){
    if(!enabled||!reason||pending||!round.candidate_sha256)return;
    setPending(true);fail("");
    try {await requestRsi(undefined,{run:run.id,candidate:round.candidate_sha256,reason});reload()}
    catch(e){fail(e instanceof Error?e.message:"提交失败");setPending(false)}
  }
  return <div className="rs-versions">
    <section className="rs-box"><h2>版本变化</h2>
      {run.rounds.map(item=><div className="rs-record" key={item.number}><b>第 {item.number} 轮</b>
        <div>{item.version??"未生成草稿"}<small>{item.checks?.join(" · ")}</small></div>
        {item.state&&<span className="rs-badge">{stateLabel[item.state]}</span>}</div>)}
      <h2>第 {round.number} 轮增补</h2>
      {!round.changes.length&&<p>这一轮没有新增步骤。</p>}
      {round.changes.map(c=><div className="rs-add" key={c.title}><b>＋ {c.title}</b>　{c.pairs} 组证据<p>{c.action}</p><small>例外处理　{c.exception}</small></div>)}
      <details><summary>核对版本指纹</summary>
        <p>{run.provided?"指定基线":"开发参考版"}　{run.baseline??"未建立"}</p>
        <p>本轮候选　{round.candidate_sha256??"未创建"}</p></details>
    </section>
    <section className="rs-box"><h2>人工预审</h2>
      {round.review?<><span className="rs-badge">{round.review.decision==="accept"?"同意送审":"退回修改"}</span>
        <p>{round.review.reason} · {time(Date.parse(round.review.at))}</p></>
      :enabled?<><p>确认已核对候选版本、开发配对及例外条件。提交后本次记录不可覆盖。</p>
        <select aria-label="预审意见" value={reason} onChange={e=>choose(e.target.value)} disabled={pending}>
          <option value="">选择预审意见</option><option value="verified">同意送审 · 证据与改动一致</option>
          <option value="coverage">退回 · 需要补充场景</option><option value="quality">退回 · 存在质量问题</option>
          <option value="cost">退回 · 需复查消耗与延迟</option><option value="safety">退回 · 存在安全疑虑</option>
        </select>
        <button className="rs-primary" disabled={pending||!reason} onClick={submit}>{pending?"提交中…":"提交预审意见"}</button>
        {error&&<p role="alert">{error}</p>}</>
      :<p>{!round.eligible?"本轮未达到送审条件。只有完整开发评测选出的候选可以提交预审。":!canReview?"当前账号只有查看权限。":"当前版本状态不允许重复预审。"}</p>}
      <p className="rs-foot">预审只记录对本次候选的意见。能力发布仍需正式审核和签名留出报告。</p>
    </section>
  </div>;
}

function History({runs,pick,compact=false,evaluate,completed,pair}:{runs:Run[];pick:(id:string)=>void;compact?:boolean;
  pair?:(run:Run)=>void;evaluate?:(run:Run)=>void;completed:ReturnType<typeof useEvaluation>["reports"]}){
  const [filter,setFilter]=useState("");
  const filtered=runs.filter(r=>!filter||r.profile===filter);
  return <section className="rs-box rs-history"><div className="rs-split"><h2>{compact?"最近运行":"系统归档报告"} <small>{filtered.length}</small></h2>
    <select aria-label="筛选档位" value={filter} onChange={e=>setFilter(e.target.value)}>
      <option value="">全部档位</option>{Object.entries(profileLabel).map(([k,v])=><option value={k} key={k}>{v}</option>)}</select></div>
    <div className="ev-row ev-titles"><div className="rs-line rs-th"><span>运行编号</span><span>归档时间 · 上海</span><span>档位</span><span>轮数</span><span>候选版本</span><span>归档决策</span></div><small>操作</small></div>
    {(compact?filtered.slice(0,5):filtered).map(r=><div className="ev-row" key={r.id}><button className="rs-line" onClick={()=>pick(r.id)}>
      <b>#{r.id.slice(0,8)}</b><span>{time(r.time)}</span><span>{profileLabel[r.profile]}</span>
      <span>{r.rounds.length} 轮</span><span>{last(r).version?.slice(0,12)??"—"}</span>
      <div><Status run={r}/>{completed[r.id]&&<small>本页已测 {completed[r.id].rows.length} 题</small>}</div><Glyph name="next"/></button>
      <div className="history-actions">{pair&&r.profile==="offline"&&!r.historical_source&&r.decision==="draft"&&last(r).candidate_sha256&&
        <button className="rs-link history-pair" aria-label={"#"+r.id.slice(0,8)+" 配对评测"} onClick={()=>pair(r)}>配对评测</button>}
      {evaluate&&!r.historical_source&&matchingExercise(r)?<button className="rs-primary" aria-label={"#"+r.id.slice(0,8)+" 离线评测"}
        onClick={()=>evaluate(r)}>{completed[r.id]?"重新评测":"离线评测"}</button>
        :<button className="rs-link" onClick={()=>pick(r.id)}>查看详情</button>}</div></div>)}
    {!filtered.length&&<p>暂无该档位的运行。</p>}
  </section>;
}

function exportSummary(run:Run) {
  const file = new Blob([JSON.stringify(run,null,2)], {type:"application/json"});
  const url=URL.createObjectURL(file);
  const a=document.createElement("a");
  a.href=url;a.download="rsi-"+run.id.slice(0,12)+".json";a.click();
  setTimeout(()=>URL.revokeObjectURL(url),1000);
}

export default function RsiCenter({roles}:{roles?:Permissions}){
  const lab=useEvaluation();
  const practice=new URLSearchParams(location.search).get("practice")==="1";
  const demo=new URLSearchParams(location.search).get("demo")==="1";
  const [library,setLibrary]=useState(()=>!!roles&&!demo&&new URLSearchParams(location.search).get("library")==="1");
  const [data,setData]=useState<Dashboard|null>(null);
  const [error,fail]=useState(""),[refresh,reload]=useState(0),[busy,setBusy]=useState(true);
  const [id,select]=useState(()=>new URLSearchParams(window.location.search).get("run")||"");
  const [index,setIndex]=useState(-1),[tab,setTab]=useState<Tab>(()=>{
    const key=new URLSearchParams(location.search).get("tab");
    if(library&&!["overview","diagnosis","versions","schedule","evolution","pipeline","history"].includes(key??""))return "pipeline";
    if(key && Object.prototype.hasOwnProperty.call(tabs,key) && (demo?key!=="evaluation":!["examples","statistics"].includes(key)))return key as Tab;
    return demo?"pipeline":roles&&!id?"jobs":"overview";
  });
  const [initial,setInitial]=useState("");
  const [archive,setArchive]=useState("");
  const runs=data?.runs??[];
  const run=id ? runs.find(r=>r.id===id) : runs.find(r=>last(r).metrics)??runs[0];
  const round=run&&(run.rounds[index]??last(run));
  const refreshNow=()=>reload(n=>n+1);
  function go(t:Tab, experiment="", chapter=false){
    setLibrary(chapter);
    setArchive(experiment);
    setTab(t);window.scrollTo(0,0);
    const url=new URL(window.location.href);
    url.searchParams.set("tab",t);
    url.searchParams.delete("case");
    if(!chapter){url.searchParams.delete("library");url.searchParams.delete("sample");}
    window.history.replaceState(null,"",url);
  }
  function pick(key:string, target:Tab="overview"){
    setIndex(-1);select(key);go(target);
    const url=new URL(window.location.href);url.searchParams.set("run",key);window.history.replaceState(null,"",url);
  }
  useEffect(()=>{
    const title=document.title;document.title="RSI 管理中心 · Globex";
    return ()=>{document.title=title};
  },[]);
  useEffect(()=>{
    if(demo||practice||library)return;
    const controller=new AbortController();
    setBusy(true);fail("");
    requestRsi(controller.signal).then(x=>{
      if(!controller.signal.aborted)setData(x);
    }).catch(e=>{if(!controller.signal.aborted){fail(e instanceof Error?e.message:"读取失败");setData(null)}})
      .finally(()=>{if(!controller.signal.aborted)setBusy(false)});
    return ()=>controller.abort();
  },[refresh,library]);
  if(practice)return <Suspense fallback={<p role="status">正在进入实训…</p>}><Practice allowed={roles?.canReview===true}/></Suspense>;
  const keys=(Object.keys(tabs) as Tab[]).filter(k=>!["jobs","capabilities","health"].includes(k)).filter(k=>demo?k!=="evaluation":!(k==="examples"||k==="statistics"));
  const canReview=roles?.canReview??data?.canReview;
  const historyActions={pair:roles&&canReview&&data?.canReview&&!busy?(r:Run)=>{setInitial(r.id+"-"+last(r).number);go("jobs")}:undefined,completed:lab.reports,evaluate:canReview&&data?.canReview&&!busy?(r:Run)=>{
    const exercise=matchingExercise(r);
    if(exercise){lab.start(exercise);pick(r.id,"evaluation");}
  }:undefined};
  const canPair=roles&&canReview&&data?.canReview&&!busy&&run&&!run.historical_source&&run.profile==="offline"
    &&round?.decision==="draft"&&round.candidate_sha256;
  const openPair=()=>{if(canPair&&run&&round){setInitial(run.id+"-"+round.number);go("jobs")}};
  const nav=(k:Tab)=><button key={k} aria-current={!library&&tab===k?"page":undefined} onClick={()=>go(k)}>
        <Glyph name={k}/>{tabs[k]}{k==="diagnosis"&&round&&countFailures(round)>0&&<span>{countFailures(round)}</span>}</button>;
  return <div className="rs-page">
    <aside className="rs-nav">
      <a href="/?view=shop" className="rs-brand"><img src="/assets/globex.svg" alt=""/>Globex</a>
      <nav aria-label="RSI 导航">{roles&&!demo?<>
        {workspaces.map(([label,items])=><button key={label} aria-current={!library&&items.includes(tab)?"page":undefined}
          onClick={()=>go(items[0])}><Glyph name={items[items.length-1]}/>{label}</button>)}
        <details open={library||tab==="evaluation"}><summary>实训与案例沙盘</summary>
          {roles.canReview&&<a className="rs-back" href="/?view=rsi&practice=1">动手实训</a>}
          <a className="rs-back" href="/?view=rsi&library=1&tab=pipeline">案例复盘</a>
          <button onClick={()=>go("evaluation")}>固定快照草稿练习</button>
          <a className="rs-back" href="/?view=rsi&demo=1&tab=statistics">A/B 教学</a>
        </details>
      </>:roles?<>{!demo&&nav("evaluation")}{roles.canReview&&<a className="rs-back" href="/?view=rsi&practice=1"><Glyph name="pipeline"/>动手实训</a>}<a className="rs-back" aria-current={library?"page":undefined} href="/?view=rsi&library=1&tab=pipeline"><Glyph name="layers"/>案例复盘</a><small>选购运营</small>{nav("traces")}{nav("business")}
        {demo&&nav("examples")}
        <small>实验与改进</small>{keys.filter(k=>!["evaluation","traces","business","examples"].includes(k)).map(nav)}</>:keys.map(nav)}</nav>
      <div className="rs-integrity"><Glyph name="shield"/><b>实验报告</b>
        {library?<p>案例单独统计</p>:demo?<p>模拟数据 · 只读教学</p>:data?<p>{runs.length} 份可查看</p>:<p>{busy?"正在复核":"暂不可用"}</p>}</div>
      <a className="rs-back" href="/?view=shop"><Glyph name="arrow"/>返回选购工作台</a>
    </aside>
    <div className="rs-content">
      <header className="rs-head">
        <div><a href="/?view=shop" aria-label="返回选购工作台"><img src="/assets/globex.svg" alt=""/></a>
          <h1>RSI 管理中心</h1><span className="rs-divider">/</span><span>{library?"案例复盘":tabs[tab]}</span></div>
        <div><LanguageMenu/><a className="rs-demo-toggle" href={demo?"/?view=rsi":"/?view=rsi&demo=1&tab=pipeline"}>{demo?"返回实际数据":"案例演示"}</a>
          <span className="rs-access">{demo?"只读演示":canReview?"预审权限":"只读模式"}</span>
          {roles&&<button className="rs-link" onClick={logout}>退出登录</button>}
          {!demo&&!library&&<button className="rs-refresh" aria-label="刷新运行数据" disabled={busy} onClick={refreshNow}><Glyph name="refresh"/></button>}
          {run&&!"jobs capabilities health".split(" ").includes(tab)&&tab!=="evaluation"&&tab!=="traces"&&tab!=="business"&&tab!=="schedule"&&tab!=="evolution"&&tab!=="latency"&&<button className="rs-primary" onClick={()=>exportSummary(run)}><Glyph name="download"/>导出摘要</button>}</div>
      </header>
      {roles&&!demo&&!library&&tab!=="evaluation"&&<div className="control-tabs" role="navigation" aria-label="工作台页面">
        {workspaces.find(([,items])=>items.includes(tab))?.[1].map(nav)}
      </div>}
      {library&&roles?
        <Suspense fallback={<p role="status">正在读取离线案例…</p>}>
          <Casebook tab={tab} go={t=>go(t,"",true)} canPractice={roles.canReview}/>
        </Suspense>
      :demo?<Suspense fallback={<p role="status">正在打开案例…</p>}><Walkthrough tab={tab} go={go} canPractice={roles?.canReview}/></Suspense>
      :tab==="health"?<Suspense fallback={<p>正在读取检索评测…</p>}><Retrieval embedded/></Suspense>
      :tab==="jobs"||tab==="capabilities"?<RsiControl key={tab} refresh={refresh} publish={tab==="capabilities"}
        review={!!canReview} open={go} initial={initial} archives={runs} inspect={key=>pick(key)} offline={historyActions.evaluate}/>
      :tab==="evaluation"?<RsiEvaluation lab={lab} allowed={!!canReview}
        openDiagnosis={runs.some(r=>r.id===lab.selected&&matchingExercise(r))?key=>pick(key,"diagnosis"):undefined}/>
      :tab==="traces"?<ShoppingTraces refresh={refresh}/>:tab==="business"?<BusinessCases refresh={refresh} submitted={job=>{setInitial(job);go("jobs")}}/>
      :tab==="evolution"?<div className="rs-inner"><RsiEvolution refresh={refresh} archive={archive} canOperate={!!roles?.canOperate}/></div>
      :tab==="latency"?<div className="rs-inner"><RsiLatency key={refresh}/></div>
      :tab==="pipeline"?<div className="rs-inner" aria-busy={busy}><RsiPipeline key={refresh} data={busy?null:data}
        error={error} run={busy?undefined:run} pick={key=>pick(key,"pipeline")} go={go} reviewStatus={reviewStatus}
        inspect={(target,i)=>{setIndex(i);go(target)}}/></div>
      :error?<div className="rs-empty rs-box" role="alert">{error}<button className="rs-link" onClick={refreshNow}>重新加载</button></div>
      :data&&tab==="schedule"?<div className="rs-inner" aria-busy={busy}><RsiSchedule data={data} refresh={refreshNow}
        pick={(key,review)=>pick(key,review?"versions":"overview")}/></div>
      :!run&&id&&!busy?<div className="rs-empty rs-box" role="alert">指定运行不存在或未通过复核。
        <a className="rs-link" href="/?view=rsi">返回运行总览</a></div>
      :!run||!round?<div className="rs-empty rs-box" role="status"><Glyph name="layers"/>
        {busy?"正在核对运行证据…":"暂无通过复核的运行"}
        {!busy&&<p>{data?.skipped?data.skipped+" 份旧版或异常报告未通过复核。":"尚无可展示的归档。"}最近的购物对话请前往 <button className="rs-link" onClick={()=>go("traces")}>选购轨迹</button>。</p>}</div>
      :<div className="rs-inner" aria-busy={busy}>
        {tab!=="history"&&<div className="rs-toolbar run-toolbar">
          <div><label>当前运行</label>
            <select aria-label="选择运行" value={run.id} onChange={e=>pick(e.target.value)}>
              {runs.map(r=><option value={r.id} key={r.id}>#{r.id.slice(0,8)}　{profileLabel[r.profile]}</option>)}
            </select>
            {run.rounds.length>1&&<select aria-label="选择轮次" value={round.number-1} onChange={e=>setIndex(+e.target.value)}>
              {run.rounds.map(r=><option value={r.number-1} key={r.number}>第 {r.number} 轮</option>)}</select>}
          </div>
          {run.historical_source&&<span className="rs-badge">历史代码版本 · 只读，需重新提炼</span>}
          <span><Glyph name="clock"/>{time(run.time)} 归档 · 上海时间</span>
          {canPair&&["overview","diagnosis","versions"].includes(tab)&&
            <button className="rs-primary" onClick={openPair}><Glyph name="jobs"/>发起配对评测</button>}
        </div>}
        {tab==="overview"&&<>
          <Summary run={run} round={round}/>
          <div className="rs-grid"><Performance key={run.id+round.number} run={run} round={round}/><Flow run={run} round={round} go={t=>t==="history"&&canPair?openPair():go(t)}/></div>
          {round.outcome&&<RsiOutcome row={round.outcome} title={"第 "+round.number+" 轮"}/>}
          {round.cost&&<RsiCost key={run.id+round.number} data={round.cost} title={"第 "+round.number+" 轮"}/>}
          <History runs={runs} pick={pick} compact {...historyActions}/>
        </>}
        {tab==="diagnosis"&&roles&&<p>待验证假设是从失败记录推断的可能原因。用相同测试任务比较两个版本，检查改对和退化次数。服务排查请先核对运行错误，没有可提炼的配对时需补充案例。</p>}
        {tab==="diagnosis"&&<Diagnosis key={run.id+round.number} round={round}/>}
        {tab==="versions"&&<Versions key={run.id+round.number+refresh} run={run} round={round} canReview={!!data?.canReview&&!busy} reload={refreshNow}/>}
        {!run.historical_source&&["overview","diagnosis","versions"].includes(tab)&&<RsiDraftPair key={run.id+round.number+":"+refresh}
          run={run} round={round} allowed={!!data?.canReview} busy={busy}/>}
        {tab==="history"&&<History runs={runs} pick={pick} {...historyActions}/>}
        <footer>已复核 {runs.length} 份运行　·　{data?.skipped??0} 份旧版或异常报告未展示{data?.older?"　·　另有 "+data.older+" 份较早归档":""}</footer>
      </div>}
    </div>
  </div>;
}
