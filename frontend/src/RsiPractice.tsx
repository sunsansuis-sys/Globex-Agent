import {useEffect,useRef,useState} from "react";
import {authToken,logout} from "./lib/account";
import data from "./rsiExamples.json";
import book from "./rsiCasebook.json";
const scenarios=[...data.cases,...book.cases];
import "./rsiWalkthrough.css";
import "./rsiPractice.css";

type List = {calls:number;ms:number|null;items:{id:string;title:string;price:number;currency:string;
  spec:string;destination:string;freight:number;quantity?:number;subtotal?:number;stock:{spec:string;count:number}[]}[]};
const steps=["失败轨迹","原因诊断","提炼 Skill","复测","预审"];
const phases=["ready","trace","diagnose","draft","retest","review"] as const;
const decisions={approve:"预审通过",return_coverage:"退回 · 需要更多场景",return_quality:"退回 · 规则需改进"};
type Progress={
  revision:number;stage:typeof phases[number];run?:string;updated?:string;attempts:number;
  trace?:{id:string;reason:string;count:number};before?:List;
  diagnosis?:{risk:string;rule:string;old:string|boolean|number;latest:string|boolean|number;control:List};
  skill?:{version:string;body:string};candidate?:string;boundary?:string;
  test?:{passed:boolean;main:boolean;reverse:boolean;result:List;boundary:List;lifecycle:Record<string,boolean>};
  review?:{action:keyof typeof decisions;proof:string};
};
const value=(v:string|number|boolean)=>typeof v==="boolean"?(v?"重新查询":"跳过查询"):v;

function Products({result}:{result:List}){
  if(!result.calls)return <p>没有查询商品，无法确认当前价格或库存。</p>;
  return <details open><summary>查到 {result.items.length} 件 · 本地查询 {result.ms} ms</summary>
    {result.items.map(x=><div className="rp-item" key={x.id}>
      <div>{x.title}<small>{x.id}　·　{x.spec}　·　寄往 {x.destination}　·　运费 {x.freight} {x.currency}</small>
      {x.quantity&&x.quantity>1&&<small>{x.quantity} 件商品合计 {x.subtotal} {x.currency}，运费另算</small>}
      <small>库存　{x.stock.map(s=>s.spec+" "+s.count+" 件").join(" / ")}</small></div>
      <strong>单价 {x.price} {x.currency}</strong>
    </div>)}</details>;
}

function Session({id}:{id:string}){
  const [row,show]=useState<Progress>();
  const [busy,wait]=useState(true);
  const [error,fail]=useState("");
  const [choice,pick]=useState<keyof typeof decisions|"">("");
  const [confirm,restart]=useState(false);
  const current=useRef<AbortController>();
  async function request(action?:string){
    if(action&&current.current)return;
    const ctrl=new AbortController();
    current.current=ctrl;
    wait(true);fail("");
    try{
      const res=await fetch((import.meta.env.VITE_API_BASE??"").replace(/\/$/,"")+"/commerce/rsi/practice/"+id,{
        headers:{Authorization:"Bearer "+authToken(),"Content-Type":"application/json"},
        signal:ctrl.signal,cache:"no-store",method:action?"POST":"GET",
        body:action?JSON.stringify({revision:row?.revision,action,candidate:row?.candidate}):undefined
      });
      if(res.status===401)window.dispatchEvent(new Event("globex:admin-expired"));
      const body=await res.json().catch(()=>null);
      if(!res.ok||!body?.simulated||body.published!==false||!phases.includes(body.stage)){
        fail(typeof body?.detail==="string"?body.detail:"暂时无法取得实训进度，请重新加载。");
      }else if(!ctrl.signal.aborted){
        show(body);pick("");restart(false);
      }
    }catch{
      if(!ctrl.signal.aborted)fail("连接中断，请重新加载确认这一步是否已完成。");
    }finally{
      if(current.current===ctrl){current.current=undefined;wait(false);}
    }
  }
  useEffect(()=>{
    void request();
    return ()=>{current.current?.abort();current.current=undefined;};
  },[id]);
  const n=row?phases.indexOf(row.stage):0;
  const test=row?.test;
  const c=scenarios.find(x=>x.id===id)!;
  const titles=["重现失败轨迹","运行原因诊断","提炼 Skill 草稿","按新规则复测","提交预审决定"];
  const submit=()=>request(["start","diagnose","draft","retest",choice][n]);
  return <>
    <ol className="rp-steps">{steps.map((name,i)=>
      <li key={name} className={n>i?"done":""} aria-current={n===i?"step":undefined}>{n>i?"✓":i+1}　{name}</li>)}</ol>
    <article aria-busy={busy}>
      <h2>{c.title}</h2>
      <p>买家　{c.lines[0]}</p><p>补充　{c.lines[1]}</p>
      {row?.stage==="ready"&&<aside>先按旧条件检索，观察哪条要求被遗漏。每一步点击后才会运行。</aside>}
      {row?.trace&&row.before&&<details key={"trace"+n} open={n===1}>
        <summary>01　{row.trace.reason} · {row.trace.count} 个事件</summary>
        <p>模拟轨迹 {row.trace.id}　·　故障请求</p><Products result={row.before}/>
      </details>}
      {row?.diagnosis&&<details key={"diagnose"+n} open={n===2}>
        <summary>02　{row.diagnosis.rule} · {value(row.diagnosis.old)} → {value(row.diagnosis.latest)}</summary>
        <p>{row.diagnosis.risk}</p><p>正确对照只更新这一项条件。对比两次请求，检查返回商品是否满足最新要求。</p>
        <Products result={row.diagnosis.control}/>
      </details>}
      {row?.skill&&<details key={"draft"+n} open={n===3||n===4}><summary>03　只读 Skill · {row.skill.version}</summary>
        <pre>{row.skill.body}</pre>
        <button onClick={()=>{
          const link=document.createElement("a");
          link.download=id+"-"+row.skill!.version+".json";
          link.href=URL.createObjectURL(new Blob([JSON.stringify(row.skill,null,2)],{type:"application/json"}));
          link.click();setTimeout(()=>URL.revokeObjectURL(link.href),1000);
        }}>下载本次草稿</button>
      </details>}
      {n===3&&<p>复测会核对草稿中的规则，按标注的新条件重新检索。也可以故意沿用旧条件，观察预审拦截。<br/>反向检查　{row?.boundary}</p>}
      {test&&<details key={row.revision} open>
        <summary>04　第 {row.attempts} 次复测 · {test.passed?"通过":"未通过，暂不能预审"}</summary>
        <p>最新要求 · {test.main?"通过":"不符合正确对照，请核对上方诊断并按新规则复测。"}</p>
        <Products result={test.result}/>
        <p>反向检查 · {test.reverse?"通过":"未通过"}　{row.boundary}</p><Products result={test.boundary}/>
        <p>隔离、只读、缺少工具拦截、撤回及恢复原版　{Object.values(test.lifecycle).filter(Boolean).length} / 5</p>
      </details>}
      {n===4&&<fieldset><legend>05　核对结果后选择预审意见</legend>
        {(Object.keys(decisions) as (keyof typeof decisions)[]).map(k=>
          <label key={k}><input type="radio" name="review" checked={choice===k} onChange={()=>pick(k)}/>{decisions[k]}</label>)}
      </fieldset>}
      {row?.review&&<aside role="status"><b>05　{decisions[row.review.action]}</b>
        <p>本次实训已保存。正式预审、买家方案和流量均未改变。</p>复测证据　{row.review.proof.slice(0,16)}</aside>}
      {error&&<p role="alert">{error}</p>}
      {busy?<p role="status">{row?"正在执行，请稍候…":"正在读取实训进度…"}</p>:
        error?<button onClick={()=>request()}>重新加载进度</button>:
        <div className="rw-foot">
          {n<5&&<button className="rp-main" disabled={n===4&&!choice} onClick={submit}>{titles[n]}</button>}
          {n===3&&<button onClick={()=>request("repeat_fault")}>故意沿用旧条件复测</button>}
          {n>0&&!confirm&&<button onClick={()=>restart(true)}>重新开始</button>}
          {confirm&&<><button onClick={()=>request("start")}>确认新开一轮</button><button onClick={()=>restart(false)}>取消</button></>}
        </div>}
      {row?.updated&&<small>实训编号 {row.run?.slice(0,10)}　·　上次保存 {new Date(row.updated).toLocaleString()}　·　刷新可继续</small>}
    </article>
  </>;
}

export default function RsiPractice({allowed}:{allowed:boolean}){
  const [id,select]=useState(()=>scenarios.find(x=>x.id===new URLSearchParams(location.search).get("example"))?.id??"budget");
  return <div className="rs-page"><main className="rw rp">
    <div className="rw-top"><a href="/?view=rsi">← 管理中心</a>
      <a href={book.cases.some(c=>c.id===id)?"/?view=rsi&library=1&tab=pipeline&sample="+id:"/?view=rsi&demo=1&tab=pipeline&example="+id}>查看案例讲解</a>
      <a href="/?view=rsi&demo=1&tab=statistics">了解 A/B 测试</a>
      <button onClick={logout}>退出登录</button></div>
    <h1>选购改进实训</h1>
    {!allowed?<p role="alert">需要管理员预审权限才能操作。你仍可查看案例讲解。</p>:<>
      <p>模拟对话 · 实际运行本地检索与规则诊断 · 不调用模型。实训预审仅保存在本账号下，不会发布或改变真实流量。</p>
      <div className="rw-pick">{scenarios.map((c,i)=><button key={c.id} aria-pressed={id===c.id} onClick={()=>{
        const url=new URL(location.href);url.searchParams.set("example",c.id);
        history.replaceState(null,"",url);select(c.id);
      }}><small>{String(i+1).padStart(2,"0")}　{c.rule}</small><strong>{c.title}</strong></button>)}</div>
      <Session key={id} id={id}/>
    </>}
  </main></div>;
}
