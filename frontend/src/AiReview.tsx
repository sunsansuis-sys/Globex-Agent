import {preferences} from "./lib/i18n";
import {useEffect,useRef,useState} from "react";
import Icon from "./components/Icon";
import {control} from "./RsiControl";
import "./aiReview.css";

type Finding={title:string;observation:string;hypothesis:string;improvement:string;retest:string;
  sources:string[];model:string;usage:{total_tokens?:number}};
type Entry={id:string;created:number;state:string;reason?:string;result:Finding|null};
type Report={model:string;remaining:number;expires:number|null;latest:boolean;items:Entry[]};
const labels:Record<string,string>={issue:"待核实",clear:"未发现异常",uncertain:"证据不足",
  running:"审查中",skipped:"已跳过",invalid:"结果校验失败",unavailable:"网关请求失败",interrupted:"审查中断"};
const notes:Record<string,string>={skipped:"本轮包含敏感内容、审批流程或证据不适用，未发送。",
  running:"正在独立核对本轮选购记录。",invalid:"未取得可核验的结论，不能据此判断选购是否正确。",
  unavailable:"未取得审查结果，不自动重试。",interrupted:"中断前可能已调用模型，不自动重试。"};
const time=(seconds:number)=>new Date(seconds*1000).toLocaleString(preferences().locale,{hour12:false});

export default function AiReview({refresh}:{refresh:number}){
  const [data,set]=useState<Report>(),[error,fail]=useState(""),[busy,wait]=useState(false);
  const [count,select]=useState(1),[plan,confirm]=useState<"next"|"latest">();
  const version=useRef(0);
  const running=data?.items?.some(x=>x.state==="running");
  const active=!!data?.remaining||running;
  useEffect(()=>{
    const controller=new AbortController();
    async function load(){
      const id=++version.current;
      try{
        const response=await control<Report>("ai-review",undefined,controller.signal);
        if(!Array.isArray(response.items))throw Error("暂时无法读取审查记录。");
        if(!controller.signal.aborted&&id===version.current){set(response);fail("");}
      }catch(e){if(!controller.signal.aborted&&id===version.current)fail(e instanceof Error?e.message:"读取失败");}
    }
    if(busy||plan)return;
    void load();
    const timer=setInterval(load,active?5000:30000);
    return ()=>{controller.abort();clearInterval(timer);};
  },[refresh,busy,active,plan]);
  async function submit(mode:"latest"|"next"|"stop"){
    if(busy)return;
    version.current++;
    wait(true);fail("");
    try{
      set(await control<Report>("ai-review",{mode,count:mode==="next"?count:1,...(preferences().locale==="zh-CN"?{}:{locale:preferences().locale})}));
      confirm(undefined);
    }catch(e){fail(e instanceof Error?e.message:"操作失败");}
    finally{wait(false);}
  }
  return <section className="ai-review" aria-label="独立 AI 审查">
    <header><h3><Icon name="spark"/>独立 AI 审查</h3>
      {data&&<span data-active={!!active}>{data.remaining?(data.latest?"最近一轮待审":"还可审查 "+data.remaining+" 轮"):running?"正在审查":data.model?"未开启自动审查":"暂不可用"}</span>}
    </header>
    <p>独立核对本账号的选购需求、工具名称、商品卡与回答。即使没有点踩、规则没有报警，也会检查。结论仅供复核。</p>
    {error&&<p role="alert">{error}</p>}
    {data&&!data.model&&<p>请检查选购轨迹采集和 OpenAI 备用网关配置。</p>}
    {!!data?.remaining&&<div className="ai-controls">
      <span>有效至 {time(data.expires!)}，停止后已发出的请求仍会完成。</span>
      <button disabled={busy} onClick={()=>void submit("stop")}>停止审查</button>
    </div>}
    {data?.model&&!active&&!plan&&<div className="ai-controls">
      <select aria-label="自动审查轮数" value={count} onChange={e=>select(Number(e.target.value))}>
        {[1,5,10].map(n=><option value={n} key={n}>接下来 {n} 轮</option>)}
      </select>
      <button className="rs-primary" disabled={busy} onClick={()=>confirm("next")}>开启自动审查</button>
      <button disabled={busy} onClick={()=>confirm("latest")}>审查最近一轮</button>
    </div>}
    {plan&&!active&&<div className="ai-consent">
      <p>审查报告将使用当前界面语言，历史报告保持原文。</p>
      <strong>{plan==="next"?"1 小时内审查新开始的 "+count+" 轮选购":"仅审查最近已完成的一轮选购"}</strong>
      <p>同意将本账号这些轮次的需求与回答正文、工具名称和商品卡发送给 OpenAI（{data?.model}）。可能产生费用，每轮最多调用一次。检测到敏感内容会跳过并占用轮次，过滤可能遗漏，请勿提交隐私信息。</p>
      <div className="ai-controls"><button disabled={busy} className="rs-primary" onClick={()=>void submit(plan)}>同意并启动</button>
        <button disabled={busy} onClick={()=>confirm(undefined)}>取消</button></div>
    </div>}
    {!!data?.items.length&&<div className="ai-log">
      <h4>最近审查 · {data.items.length} 轮，其中 {data.items.filter(x=>x.state==="issue").length} 轮待核实</h4>
      {data.items.map(({id,created,state,reason,result})=><details key={id}>
        <summary><b data-state={state}>{labels[state]}</b>{result?.title||"选购记录"}<time>{time(created)}</time></summary>
        <small>选购轨迹 #{id}{result&&" · "+result.model+" · "+(result.usage.total_tokens??"未知")+" tokens"}</small>
        {result?<><p>{result.observation}</p>
          {!!result.sources.length&&<small>已核对引文出处 · {result.sources.join("、")}</small>}
          {state==="issue"&&<dl>{[["原因假设",result.hypothesis],["改进建议",result.improvement],["复测方法",result.retest]].map(([k,v])=>
            <div key={k}><dt>{k}</dt><dd>{v}</dd></div>)}</dl>}</>:<p>{reason&&reason+"。"}{notes[state]}</p>}
      </details>)}
    </div>}
  </section>;
}
