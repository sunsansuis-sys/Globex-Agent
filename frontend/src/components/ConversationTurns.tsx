import { useEffect, useState } from "react";
import type { ChatMessage, ExecutionActivity } from "../types";
import ExecutionTrace from "./ExecutionTrace";
import Icon from "./Icon";
import Markdown from "./Markdown";
import { displayShoppingMessage } from "./ShoppingForm";
import "./conversationDensity.css";

type Requester = (path:string,method?:string,body?:Record<string,unknown>)=>Promise<Record<string,unknown>>;
const reasons:Record<string,string>={helpful:"有帮助",wrong:"推荐不符",repeated:"重复追问",price:"价格问题",unmet:"未解决"};

function TurnFeedback({run,request,initial}:{run:string;request:Requester;initial:string}){
  const [vote,setVote]=useState(initial),[open,setOpen]=useState(false);
  const [pending,wait]=useState(false),[error,fail]=useState("");
  async function save(value:string){
    wait(true);fail("");
    try{
      const result=await request("/rsi/feedback","POST",{run,vote:value});
      if(result.vote!==value)throw new Error();
      setVote(value);setOpen(false);
    }catch{fail("反馈未提交，请刷新后重试。");}finally{wait(false);}
  }
  return <div className="turn-feedback" role="group" aria-label="评价本轮选购">
    <button disabled={pending} aria-pressed={vote==="helpful"} onClick={()=>save(vote==="helpful"?"":"helpful")}>👍 有帮助</button>
    <button disabled={pending} aria-expanded={open} aria-pressed={!!vote&&vote!=="helpful"} onClick={()=>setOpen(!open)}>👎 {vote&&vote!=="helpful"?reasons[vote]:"没帮到我"}</button>
    {vote&&<button disabled={pending} onClick={()=>save("")}>撤回反馈</button>}
    {open&&<div>哪里需要改进？{Object.entries(reasons).slice(1).map(([key,title])=>
      <button key={key} disabled={pending} onClick={()=>save(key)}>{title}</button>)}</div>}
    <span role="status">{error||(pending?"提交中…":vote?"已记录":"")}</span>
  </div>;
}

export default function ConversationTurns({ messages, activities=[], activeRunId, running, sessionId, request }: {
  activities?:ExecutionActivity[];
  sessionId?:string; request?:Requester;
  messages: ChatMessage[]; activeRunId?: string; running: boolean;
}) {
  const [feedback,setFeedback]=useState<{id:string;votes:Record<string,string>}>();
  useEffect(()=>{
    let current=true;
    if(request&&sessionId) void request("/rsi/feedback?session_id="+encodeURIComponent(sessionId)).then(data=>{
      if(current&&data.enabled===true&&data.votes)setFeedback({id:sessionId,votes:data.votes as Record<string,string>});
    }).catch(()=>{if(current)setFeedback(undefined);});
    return ()=>{current=false;};
  },[sessionId,request]);
  // 过程组件以轮次为身份。最终快照替换流式消息 ID 时，用户展开的步骤仍保留。
  const turns = new Map<string, { runId?: string; messages: ChatMessage[] }>();
  for (const message of messages) {
    const key = message.runId ? `run:${message.runId}` : `message:${message.id}`;
    if (!turns.has(key)) turns.set(key, { runId: message.runId, messages: [] });
    turns.get(key)!.messages.push(message);
  }
  return <section className="conversation" aria-label="选购对话">
    {[...turns].map(([key, turn]) => {
      const assistants = turn.messages.filter(message => message.role === "assistant");
      const live = running && turn.runId === activeRunId;
      const hasReply = assistants.some(message => message.content.trim().length > 0);
      const hasTrace = !!turn.runId && activities.some(step => step.runId === turn.runId);
      return <div className="conversation-turn" key={key}>
        {turn.messages.filter(message => message.role === "user").map(message =>
          <div className="query-row" key={message.id}><div className="query-bubble">{displayShoppingMessage(message)}</div><span className="query-avatar">你</span></div>)}
        {(live || hasTrace || hasReply) && <div className="assistant-row">
          <div className="assistant-mark"><Icon name="globe" /></div>
          <div className="assistant-response">
            <div className="assistant-label">Globex <span>选购助手</span></div>
            {turn.runId && hasTrace &&
              <ExecutionTrace compact initiallyCollapsed runId={turn.runId} running={live} activities={activities}/>}
            {assistants.map((message, index) => <div className={`assistant-text ${live && index === assistants.length - 1 ? "typing" : ""}`} key={message.id}>
              <Markdown content={message.content} streaming={live && index === assistants.length - 1} />
            </div>)}
            {!live && hasReply && turn.runId && request && feedback && feedback.id === sessionId &&
              <TurnFeedback key={turn.runId} run={turn.runId} request={request} initial={feedback.votes[turn.runId]||""}/>}
          </div>
        </div>}
      </div>;
    })}
  </section>;
}
