import {preferences as gxPreferences} from "./lib/i18n";
import {useEffect,useState} from "react";
import {requestTraces} from "./lib/rsi";

type Step={kind:string;seq:number;agent?:string;tool?:string;status?:string;elapsed_ms?:number};
type Trace={id:string;session:string;status:string;count:number;elapsed:number;created:number;partial:boolean;
  reason:string;case:string|null;steps:Step[]};
const filter:Record<string,string>={all:"全部状态",running:"进行中",completed:"已完成",error:"执行失败",interrupted:"已中断",stopped:"已停止"};
const label:Record<string,string>={...filter,terminal:"结束选购",dispatch:"分派任务",tool:"处理请求",
  search_agent:"商品检索",trade_agent:"订单服务",product_search_tool:"搜索商品",category_insight_tool:"分析品类",
  web_search_tool:"查询外部信息",task_dispatch:"分配任务",remember_preference_tool:"保存偏好",
  forget_preference_tool:"移除偏好",update_preference_tool:"更新偏好",create_order_tool:"创建订单",
  query_order_tool:"查询订单",cancel_order_tool:"取消订单",load_agent_skill_tool:"读取选购方案",
  lookup_strategy_memory_tool:"查询历史经验",conversation_fact_lookup:"核对对话条件",
  "model.fallback":"切换应答服务","context.compressed":"整理长对话","cache.hit":"复用已有结果",
  waiting:"等待确认",preparing:"准备中",approved:"已确认",cancelled:"已取消",unknown:"状态待核实"};
function elapsed(ms:number){return ms<1000?ms+" 毫秒":(ms/1000).toFixed(1)+" 秒";}
export default function ShoppingTraces({refresh}:{refresh:number}){
  const [status,filterBy]=useState("all"),[offset,page]=useState(0);
  const [data,set]=useState<{items:Trace[];total:number}>(),[error,fail]=useState(false);
  useEffect(()=>{
    const c=new AbortController();
    let timer:number;
    async function fetchPage(){
      try{
        const result=await requestTraces(offset,status,c.signal);
        if(!c.signal.aborted){set(result);fail(false);}
      }catch{if(!c.signal.aborted){set(undefined);fail(true);}}
      finally{if(!c.signal.aborted)timer=window.setTimeout(fetchPage,10000);}
    }
    void fetchPage();
    return ()=>{c.abort();clearTimeout(timer);};
  },[refresh,offset,status]);
  function move(to:number){page(to);set(undefined);fail(false);}
  return <section className="rs-inner shopping-traces">
    <div className="trace-title"><div><h2>选购轨迹</h2>
      <p>按轮次展示最近的选购过程，每 10 秒更新。仅显示操作摘要，不展示对话原文。</p></div>
      <select aria-label="筛选选购状态" value={status} onChange={e=>{move(0);filterBy(e.target.value);}}>
        {Object.entries(filter).map(([k,v])=><option key={k} value={k}>{v}</option>)}
      </select></div>
    {error?<p role="alert">暂时无法读取轨迹，请稍后刷新。</p>:!data?<p role="status">正在读取选购记录…</p>:<>
    <p>共 {data.total} 轮 · 按开始时间倒序</p>
    {!data.items.length&&<div className="rs-box rs-empty">暂无符合条件的选购记录</div>}
    {data.items.map(row=><details className="trace-item" key={row.id}>
      <summary><span data-state={row.status}>{label[row.status]}</span>
        <strong>{new Date(row.created*1000).toLocaleString(gxPreferences().locale,{hour12:false})}</strong>
        <span>会话 {row.session}</span><span>{row.status==="running"?"正在处理":elapsed(row.elapsed)}</span>
        <span>{row.reason||row.count+" 个事件"}</span></summary>
      <ol><li>收到选购请求</li>{row.steps.map(s=><li key={s.seq}>
        {label[s.tool||s.agent||""]||label[s.kind]||"处理选购"}
        {s.status&&" · "+(label[s.status]||"待核对")}{s.elapsed_ms!=null&&" · "+elapsed(s.elapsed_ms)}
      </li>)}</ol>
      {row.partial&&<p>仅展示可核对的部分步骤。</p>}
      {row.case&&<a href={"/?view=rsi&tab=business&case="+encodeURIComponent(row.case)}>查看关联案例 →</a>}
    </details>)}
    {offset>0&&<button className="rs-link" onClick={()=>move(offset-20)}>上一页</button>}
    {offset+20<data.total&&<button className="rs-link" onClick={()=>move(offset+20)}>下一页</button>}
    </>}
  </section>;
}
