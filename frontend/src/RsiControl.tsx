import {preferences as gxPreferences} from "./lib/i18n";
import {useEffect,useState} from "react";
import {authToken,buyerId} from "./lib/account";
import {format,metricLabel,value,last,type Metric,type Pair,type Run} from "./lib/rsi";
import {matchingExercise} from "./RsiEvaluation";
import "./rsiControl.css";

type Candidate={id:string;version:string;content_hash:string;baseline:string;changes:string[]};
type Job=Partial<Candidate>&{id:string;kind:"distill"|"smoke"|"dev";status:string;created:number;
  message?:string;metrics?:Pair;wins?:number;losses?:number;decision?:string;archive?:string;review?:string;
  expires_at?:string;ready?:boolean;pairs?:{case:string;repeat:number;baseline:boolean;candidate:boolean}[]};
type Capability={kind:string;id:string;version:string;status:string;expires_at:string|null;exposure:number|null};
type State={jobs:Job[];candidates:Candidate[];remaining:number;paused:boolean};
type Registry={items:Capability[];canPublish:boolean};
const stages:Record<string,string>={draft:"草稿",reviewed:"已审核",published:"已发布",revoked:"已撤回",
  running:"执行中",done:"已完成",failed:"失败",accept:"预审同意",reject:"预审退回",expired:"已过期"};

export async function control<T>(path:string,body?:unknown,signal?:AbortSignal):Promise<T>{
  const url=new URL((import.meta.env.VITE_API_BASE??"").replace(/\/$/,"")+"/commerce/rsi/"+path,location.origin);
  const headers=new Headers({"X-Globex-Client":"rsi"});
  const token=authToken();
  if(token)headers.set("Authorization","Bearer "+token);
  if(body)headers.set("Content-Type","application/json");
  else url.searchParams.set("buyer_id",buyerId());
  const r=await fetch(url,{headers,signal,cache:"no-store",method:body?"POST":"GET",body:JSON.stringify(body)});
  if(r.status===401)window.dispatchEvent(new Event("globex:admin-expired"));
  if(r.status===404)throw Error("未找到管理接口，请确认后端已更新，并检查前端代理指向的服务。");
  if(r.status===403)throw Error("当前账号无权执行此操作，请核对管理权限。");
  const data=await r.json().catch(()=>null);
  if(!r.ok||!data)throw Error(typeof data?.detail==="string"?data.detail:"请求失败，请刷新后重试。");
  return data;
}

function Comparison({metrics}:{metrics:Pair}){
  return <div className="control-metrics">{(["quality","tokens","p95_ms"] as Metric[]).map(k=>{
    const max=Math.max(Number.EPSILON,...[metrics.baseline,metrics.candidate].map(s=>value(s,k)??0));
    return <div key={k}><b>{k==="quality"?"检索通过率":metricLabel[k]}</b>
      {(["baseline","candidate"] as const).map(arm=><div key={arm}>
        {arm==="baseline"?"基线":"候选"} {format(value(metrics[arm],k),k)}
        <i style={{width:100*(value(metrics[arm],k)??0)/max+"%"}}/></div>)}</div>
  })}</div>
}

export default function RsiControl({refresh,publish=false,review,open,initial="",archives,inspect,offline}:{
  archives:Run[];inspect:(id:string)=>void;offline?:(r:Run)=>void;
  refresh:number;publish?:boolean;review:boolean;open:(tab:"business"|"jobs"|"capabilities")=>void;initial?:string
}){
  const [state,set]=useState<State>(),[registry,load]=useState<Registry>();
  const [error,fail]=useState(""),[notice,inform]=useState(""),[busy,save]=useState(false);
  const [choice,select]=useState(initial),[profile,mode]=useState("smoke"),[tick,reload]=useState(0);
  useEffect(()=>{
    const c=new AbortController();
    let timer:number|undefined;
    Promise.all([control<State>("jobs",undefined,c.signal),publish?control<Registry>("capabilities",undefined,c.signal):undefined])
      .then(([s,r])=>{
        if(c.signal.aborted)return;
        if(!Array.isArray(s.jobs)||!Array.isArray(s.candidates)||(publish&&!Array.isArray(r?.items)))throw Error("评测服务版本不匹配，请检查后端。");
        set(s);load(r);fail("");
        if(s.jobs.some(j=>j.status==="running"))timer=window.setTimeout(()=>reload(n=>n+1),3000);
      }).catch(e=>{if(!c.signal.aborted){fail(e instanceof TypeError?"连接失败，请检查管理服务是否运行。":e.message);set(undefined);load(undefined)}});
    return ()=>{c.abort();clearTimeout(timer)};
  },[tick,refresh,publish]);
  const candidate=state?.candidates.find(x=>x.id===choice)??(!choice?state?.candidates[0]:undefined);
  const archived=archives.filter(r=>r.profile==="offline"&&!r.historical_source&&r.decision==="draft"&&last(r)?.candidate_sha256);
  const workload=profile==="smoke"?"4 道模型题 × 2 个版本，共 8 次场景执行":"160 道模型题 × 2 个版本 × 3 轮，共 960 次场景执行";
  const running=state?.jobs.some(j=>j.status==="running");
  async function submit(path:string,body:object,question:string){
    if(busy||!window.confirm(question))return;
    save(true);fail("");inform("");
    try{
      await control(path,body);
      inform(path==="jobs/evaluate"?"已提交配对评测，结果将自动更新。":"操作已记录。");
      reload(n=>n+1);
    }catch(e){fail(e instanceof Error?e.message:"提交失败")}
    finally{save(false)}
  }
  return <div className="rs-inner rs-control">
    <section className="rs-box">
      <div className="rs-split control-title">
        <h2>{publish?"线上能力库":"配对评测"}</h2>
        {!publish&&<button className="rs-link" onClick={()=>open("business")}>去问题池选案例 →</button>}
      </div>
      {error&&<div className="control-error" role="alert"><div><b>{state?"操作未完成":publish?"暂时无法读取能力库":"暂时无法读取评测任务"}</b>
        <p>{error}</p></div><button className="rs-link" onClick={()=>reload(n=>n+1)}>重新加载</button></div>}
      {error&&!state&&!publish&&archived.length>0&&<div className="control-archives">
        <h3>已归档草稿 · {archived.length}</h3>
        <p>以下内容来自运行总览。任务服务恢复后才能发起模型评测。</p>
        {archived.map(r=><div key={r.id} className="control-row">
          <div><b>#{r.id.slice(0,8)} · {last(r).version}</b>
            {last(r).changes.map((c,i)=><p key={i}>{c.action}</p>)}</div>
          <div className="control-actions">
            {offline&&matchingExercise(r)&&<button className="rs-link" onClick={()=>offline(r)}>离线评测</button>}
            <button className="rs-link" onClick={()=>inspect(r.id)}>查看详情</button>
          </div>
        </div>)}
      </div>}
      {notice&&<p role="status">{notice}</p>}
      {!state&&!error&&<p role="status">正在核对候选与任务记录…</p>}
      {state&&!publish&&<>
        <p>基线与候选使用相同的模型、测试任务和评分规则。完成后可逐题查看改进和退化。</p>
        <div className="control-form">
          <label>候选草稿
            <select aria-label="候选草稿" value={candidate?.id??""} onChange={e=>select(e.target.value)}>
              {!candidate&&<option value="">{state.candidates.length?"请选择可用草稿":"暂无可用草稿"}</option>}
              {state.candidates.map(x=><option key={x.id} value={x.id}>#{x.id.slice(0,8)} · {x.version}</option>)}
            </select>
          </label>
          <label>评测档位
            <select aria-label="配对评测档位" value={profile} onChange={e=>mode(e.target.value)}>
              <option value="smoke">冒烟 · 检查链路</option><option value="dev">开发 · 验证改进</option>
            </select>
          </label>
          <button className="rs-primary" disabled={!review||busy||running||!candidate||!state.remaining||state.paused}
            onClick={()=>candidate&&submit("jobs/evaluate",{id:candidate.id,content_hash:candidate.content_hash,baseline:candidate.baseline,profile},
              "确认用 "+profile+" 对比 "+candidate.version+" 和基线？"+workload+"，可能产生多次计费请求，占用一次今日任务额度。")}>发起配对评测</button>
        </div>
        {candidate&&<div className="control-change">
          <b>本次验证</b>
          {candidate.changes.map((s,i)=><p key={i}>{s}</p>)}
          <small>基线 <code>{candidate.baseline.slice(0,12)}</code> → 候选 <code>{candidate.content_hash.slice(0,12)}</code></small>
        </div>}
        <div className="control-notes">
          <div>{workload}<small>调用模型会产生费用，实际金额以网关账单为准。</small></div>
          <span>{!review?"只读账号，需预审权限。":state.paused?"调度已暂停。":running?"任务进行中，完成后自动更新。":
            !state.candidates.length?"请先在问题池勾选已诊断案例。":!state.remaining?"今日评测额度已用完":"今日剩余 "+state.remaining+" 次模型评测"}</span>
        </div>
      </>}
      {registry&&<>
        <p>仅发布人可操作。撤回后旧会话下轮回退。曝光按策略版本和内容指纹统计，未采集时显示未知。</p>
        {!registry.items.length&&<p>能力库暂无版本。</p>}
        {registry.items.map(x=><div className="control-row" key={x.kind+x.id+x.version}>
          <div><b>{x.kind} · {x.id} / {x.version}</b><p>{stages[x.status]??x.status} · 到期 {x.expires_at??"未设置"} · 曝光 {x.exposure??"未知"}</p></div>
          {registry.canPublish&&x.status==="published"&&<button disabled={busy} className="rs-link" onClick={()=>{
            const reason=window.prompt("请填写撤回原因")?.trim();
            if(reason)void submit("capabilities/revoke",{kind:x.kind,id:x.id,version:x.version,reason},"确认立即撤回 "+x.id+" / "+x.version+"？");
          }}>撤回</button>}
        </div>)}
      </>}
    </section>
    {state&&<section className="rs-box"><h2>{publish?"已预审候选":"任务与结果"}</h2>
      {!state.jobs.some(j=>!publish||j.review==="accept")&&<div className="control-empty"><b>{publish?"暂无预审同意的候选":"暂无评测任务"}</b>
        {!publish&&<p>提交后将在这里显示进度和逐题对照。开发评测通过后可以提交预审。</p>}</div>}
      {state.jobs.filter(j=>!publish||j.review==="accept").map(j=>{
        const proof={id:j.id,content_hash:j.content_hash,archive:j.archive};
        return <article key={j.id}>
          <div className="control-row"><b>{j.kind==="distill"?"问题提炼":j.kind==="dev"?"开发评测":"冒烟评测"} · {j.version??j.id.slice(0,8)}</b>
            <span className="rs-badge">{stages[j.review||j.status]??j.status}</span></div>
          <small>{new Date(j.created).toLocaleString(gxPreferences().locale,{timeZone:"Asia/Shanghai"})} · {j.id.slice(0,8)} {j.archive&&" · 归档 "+j.archive.slice(0,12)}</small>
          {j.message&&<p>{j.message}</p>}
          {j.metrics&&<><Comparison metrics={j.metrics}/><p>改对 {j.wins} 次 · 退化 {j.losses} 次</p></>}
          {j.pairs?.length?<details className="pair-list"><summary>逐题对照（{j.pairs.length} 组）</summary>
            <table><thead><tr><th>任务</th><th>轮次</th><th>基线</th><th>候选</th></tr></thead>
            <tbody>{j.pairs.map(p=><tr key={p.case+"-"+p.repeat}><td>{p.case}</td><td>{p.repeat+1}</td>
              <td>{p.baseline?"通过":"未通过"}</td><td>{p.candidate?"通过":"未通过"}</td></tr>)}</tbody></table>
          </details>:null}
          {j.kind==="distill"&&state.candidates.some(x=>x.id===j.id)&&<button className="rs-link" onClick={()=>select(j.id)}>选用此草稿</button>}
          {j.decision==="review_candidate"&&!j.review&&review&&<div className="control-actions">
            <button disabled={busy} className="rs-primary" onClick={()=>submit("jobs/review",{...proof,decision:"accept"},"确认预审同意？正式发布仍需签名验收报告。")}>同意送审</button>
            <button disabled={busy} className="rs-link" onClick={()=>submit("jobs/review",{...proof,decision:"reject"},"确认退回此候选？")}>退回</button></div>}
          {j.review==="accept"&&(publish?<div className="control-actions">
            <span>{!registry?.canPublish?"需签名发布人权限":!j.ready?"缺少有效发布依据或已发布":"有效期 "+(j.expires_at??"长期")}</span>
            <button disabled={busy||!registry?.canPublish||!j.ready} className="rs-primary"
              onClick={()=>submit("capabilities/publish",{...proof,expires_at:j.expires_at},"确认发布 "+j.version+"？将影响新会话。")}>发布上线</button>
          </div>:<button className="rs-link" onClick={()=>open("capabilities")}>查看发布条件</button>)}
        </article>
      })}
    </section>}
  </div>
}
