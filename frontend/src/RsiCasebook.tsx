import {preferences as gxPreferences} from "./lib/i18n";
import {useState} from "react";
import type {Tab} from "./RsiCenter";
import book from "./rsiCasebook.json";
import "./rsiCasebook.css";

const cases=book.cases;
type Item=typeof cases[number];
type Result=Item["before"|"after"|"reverse"];
const chapters:Partial<Record<Tab,string>>={
  overview:"选购改进结果",diagnosis:"失败原因与正确对照",versions:"候选版本与送审条件",
  schedule:"离线调度记录",pipeline:"从失败到复测",evolution:"改进后，旧能力还在吗？",history:"案例运行记录"
};
const checks=cases.reduce((sum,c)=>sum+c.checks.length,0);
const versions=cases.filter(c=>c.added).length;
const fmt=(v:number,c:string)=>v.toLocaleString(gxPreferences().locale,{maximumFractionDigits:2})+" "+c;

function resultText(r:Result){
  if(!r.calls)return "未查询，不能判断库存";
  if(!r.items.length)return "没有符合条件的商品";
  const p=r.items[0];
  if(r.items.length>1)return r.items.length+" 款符合当次检索条件";
  return p.spec+" · "+fmt(p.subtotal,p.currency)+" · 寄往 "+p.destination;
}

function Quote({r,title}:{r:Result;title:string}){
  return <div><small>{title}</small><strong>{resultText(r)}</strong>
    {r.items.map(x=><p key={x.id}>{x.title}<br/>
      {x.quantity} 件合计 {fmt(x.subtotal,x.currency)}　运费 {fmt(x.freight,x.currency)}
      <br/>{x.stock.map(s=>s.spec+" 库存 "+s.count).join("　")}</p>)}
    {r.ms!=null&&<small>本地查询 {r.ms} ms</small>}
  </div>;
}

function lesson(c:Item){
  const before=c.before.items[0], after=c.after.items[0];
  if(!c.before.calls)return "重新查询后有 "+c.after.items.length+" 款可选，查库存不代表承诺送达。";
  if(!after)return "商品合计 "+fmt(before.subtotal,before.currency)+"，超出新预算，保持原数量并返回空结果。";
  if(c.before.items.length>1){
    const out=c.before.items.filter(p=>!c.after.items.some(x=>x.id===p.id));
    return "候选从 "+c.before.items.length+" 款变为 "+c.after.items.length+" 款。剔除"+
      out.map(p=>p.quantity+" 件合计 "+fmt(p.subtotal,p.currency)+" 的 "+p.id).join("、")+"。";
  }
  if(before.destination!==after.destination)return "配送地 "+before.destination+" → "+after.destination+
    "，运费从 "+fmt(before.freight,before.currency)+" 变为 "+fmt(after.freight,after.currency)+"。";
  if(before.id!==after.id)return "重新限定商品，"+before.title+" → "+after.title+"。";
  return (before.spec!==after.spec?before.spec+" → "+after.spec+"，":"")+
    (before.price===after.price&&before.currency===after.currency?"价格相同，仍要核对规格。":
      "单价从 "+fmt(before.price,before.currency)+" 变为 "+fmt(after.price,after.currency)+"。");
}

export default function Casebook({tab,canPractice,go}:{tab:Tab;canPractice:boolean;go:(t:Tab)=>void}){
  const [key,select]=useState(()=>new URLSearchParams(location.search).get("sample"));
  const item=cases.find(c=>c.id===key)??cases[0];
  const pos=cases.indexOf(item);
  const earlier=cases.slice(0,pos).find(c=>c.rule===item.rule);
  function choose(id:string){
    select(id);
    const url=new URL(location.href);
    url.searchParams.set("sample",id);
    history.replaceState(null,"",url);
  }
  const long=tab==="evolution";
  const jobs=tab==="schedule"||tab==="history";
  const subtitle=(c:Item,i:number)=>{
    if(long)return "第 "+(i+1)+" 轮 · "+(c.added?"新增":"复用")+c.rule;
    if(jobs)return "已完成 · #"+(tab==="schedule"?c.job:c.run).slice(0,8);
    if(tab==="versions")return "草稿 · "+c.version.slice(4,12);
    return c.rule+" · "+(tab==="diagnosis"?"1 组对照":"复测通过");
  };
  return <div className="rs-inner rc-shelf">
    <section className="rs-box rc-panel" aria-label="案例复盘">
      <div className="rc-top">
        <h2>{chapters[tab]}</h2>
        <a href="/?view=rsi&tab=history">查看系统归档报告 →</a>
      </div>
      <div className="rc-sections">{(Object.keys(chapters) as Tab[]).map(t=>
        <button key={t} aria-pressed={t===tab} onClick={()=>go(t)}>{chapters[t]}</button>)}</div>
        {long?<><p>每轮加入一个新需求，再把之前的需求全部重查。看哪些旧规则仍然有效，哪些问题需要新增规则。这是本地模拟复查，实际收益请在长期演进中核对。</p>
          <div className="rc-summary"><b>{cases.length} 轮选购回放</b><b>{versions} 次新增规则</b><b>{cases.length-versions} 次复用旧规则</b><b>{checks} 次累积检查通过</b></div>
        </>:<p>模拟买家需求，使用本地商品库实际运行检索、诊断和调度。案例与系统归档分开统计，不影响线上业务。</p>}
        <div className="rc-list">{cases.map((c,i)=><button key={c.id} aria-pressed={c===item} onClick={()=>choose(c.id)}>
          <strong>{c.title}</strong><small>{subtitle(c,i)}</small>
        </button>)}</div>
        <div className="rc-detail" key={item.id}>
          <b>{item.title}　·　{item.rule}</b>
          <p>最初需求　{item.lines[0]}<br/>买家补充　{item.lines[1]}</p>
          {long&&<>
            <div className="rc-progress" aria-label="本轮复查结果">
              {cases.map((c,i)=><button key={c.id} onClick={()=>choose(c.id)} title={c.title} aria-label={c.title}
                className={i===pos?"current":item.checks.includes(c.id)?"retained":""}>{i+1}</button>)}
            </div>
            <p>第 {pos+1} 轮　{item.added?"新增「"+item.rule+"」检查":"沿用第 "+((earlier?cases.indexOf(earlier):0)+1)+" 轮的「"+item.rule+"」检查，无需创建重复版本"}。
              {pos>0?"此前 "+pos+" 个场景全部通过。":"本轮建立首个对照。"}蓝色是当前案例，绿色是本轮复查通过的旧案例，灰色尚未加入。</p>
            <small>合并版本 {item.combined} · 固定样本的规则复查，未验证陌生任务或线上收益。</small>
          </>}
          {jobs&&<p>第 {item.attempt} 次执行完成　·　{new Date(item.time).toLocaleString(gxPreferences().locale,{timeZone:"Asia/Shanghai"})} 上海时间<br/>
            调度任务 #{item.job.slice(0,10)} → 运行 #{item.run.slice(0,10)} → 草稿 {item.version}。重复扫描未新增任务。</p>}
          {tab==="pipeline"&&<div className="rc-flow">
            <button onClick={()=>go("diagnosis")}>01　定位失败<br/>{item.signal}</button>
            <button onClick={()=>go("schedule")}>02　核对调度<br/>任务已关联</button>
            <button onClick={()=>go("versions")}>03　提炼草稿<br/>{item.rule}</button>
            <button onClick={()=>go("evolution")}>04　复查旧能力<br/>{item.checks.length} 个场景通过</button>
          </div>}
          {tab==="diagnosis"&&<p><b>{item.problem}</b>　{item.signal}。{item.risk}</p>}
          {tab==="versions"&&<>
            <p>单项草稿 {item.version}　·　未正式送审</p>
            <p>通过了本地正反两次复测，还缺完整开发评测和独立验证。管理员可进入实训练习预审，决定只在实训中生效。</p>
            <details><summary>查看本次 Skill 原文</summary><pre>{item.body}</pre></details>
          </>}
          <p><b>修正结果　</b>{lesson(item)}</p>
          <p><b>规则　</b>{item.action}</p>
          <details open={tab==="diagnosis"}><summary>故障、修正与反向检查　·　{item.counter}</summary>
            <div className="rc-quotes"><Quote title="故障请求" r={item.before}/><Quote title="修正复测" r={item.after}/><Quote title="反向检查" r={item.reverse}/></div>
          </details>
          <details><summary>核对本次离线运行的关联记录</summary>
            <p>故障轨迹 {item.fault}　·　复测轨迹 {item.follow}</p>
            <p>任务 {item.job}<br/>运行 {item.run}<br/>配对证据 {item.trace}<br/>草稿指纹 {item.candidate}</p>
          </details>
        </div>
        <div className="rc-actions">
          {canPractice&&<a href={"/?view=rsi&practice=1&example="+item.id}>亲自运行「{item.title}」 →</a>}
          {tab!=="pipeline"&&<button onClick={()=>go("pipeline")}>核对全链路</button>}
          {tab!=="versions"&&<button onClick={()=>go("versions")}>查看草稿</button>}
          <button onClick={()=>choose(cases[(pos+1)%cases.length].id)}>下个案例 →</button>
        </div>
    </section>
  </div>;
}
