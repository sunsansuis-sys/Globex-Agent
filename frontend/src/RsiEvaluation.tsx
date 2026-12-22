import {useEffect,useRef,useState} from "react";
import fixtures from "./rsiDraftFixtures.json";
import {replay} from "./lib/rsiDraftReplay";
import {Comparison} from "./RsiDraftPair";
import type {DraftPairReport, Run} from "./lib/rsi";
import "./rsiEvaluation.css";

const exercises=fixtures.map(({report,tasks})=>({
  report,tasks,scenarios:[...new Set(tasks.map(t=>t.title))],
  title:tasks[0].key==="missing_search"?"库存查询":"预算上限",
  question:tasks[0].key==="missing_search"?"该查库存时会补查吗？已有有效结果时会重复查吗？":
    "买家修改预算后，还会列出超出新上限的商品吗？",
}));
type Exercise=typeof exercises[number];

// 只有归档和两份文档完全匹配，才能从历史行直接发起这一组练习。
export function matchingExercise(run:Run){
  const last=run.rounds[run.rounds.length-1];
  return run.profile==="offline"&&run.decision==="draft"&&last?.decision==="draft"
    ?exercises.find(({report:r})=>r.run===run.id&&r.number===last.number&&r.baseline===run.baseline
      &&r.candidate===last.candidate_sha256):undefined;
}

export function useEvaluation(){
  const [reports,save]=useState<Record<string,DraftPairReport>>({});
  const [selected,select]=useState("");
  const [error,fail]=useState("");
  function start(exercise:Exercise,scenario=""){
    const {run,number,baseline,candidate}=exercise.report;
    try{
      const result=replay({run,number,baseline,candidate},scenario);
      if(!result)throw new Error();
      save(previous=>({...previous,[run]:result}));
      select(run);
      fail("");
    }catch{
      select("");
      fail("任务与快照不匹配，未生成新结果。请重新加载页面。");
    }
  }
  return {reports,selected,select,error,start};
}

type Evaluation=ReturnType<typeof useEvaluation>;
function TaskCard({exercise,lab,allowed}:{exercise:Exercise;lab:Evaluation;allowed:boolean}){
  const {title,question,report,scenarios,tasks}=exercise;
  const [scenario,choose]=useState("");
  const count=tasks.filter(t=>!scenario||t.title===scenario).length;
  const previous=lab.reports[report.run];
  return <section className={"rs-box ev-task"+(lab.selected===report.run?" ev-active":"")}>
    <div className="rs-split"><h2>{title}</h2><small>#{report.run.slice(0,8)}</small></div>
    <p>{question}</p>
    <div className="ev-actions">
      <select aria-label={title+"测试范围"} value={scenario} onChange={e=>choose(e.target.value)}>
        <option value="">全部场景</option>
        {scenarios.map(s=><option key={s}>{s}</option>)}
      </select>
      {allowed&&<button className="rs-primary" onClick={()=>lab.start(exercise,scenario)}
        aria-label={title+" · 开始离线评测"}>开始离线评测 · {count} 题</button>}
    </div>
    <small>候选版本　{report.versions.candidate.slice(0,12)}</small>
    {previous&&allowed&&<button className="rs-link" onClick={()=>lab.select(report.run)}>
      查看上次结果 · {previous.scenario} · {previous.rows.length} 题</button>}
  </section>;
}

export default function RsiEvaluation({lab,allowed,openDiagnosis}:{
  lab:Evaluation;allowed:boolean;openDiagnosis?:(id:string)=>void;
}){
  const report=allowed?lab.reports[lab.selected]:undefined;
  const exercise=exercises.find(e=>e.report.run===lab.selected);
  const output=useRef<HTMLElement>(null);
  useEffect(()=>{
    if(report&&output.current&&output.current.getBoundingClientRect().top>window.innerHeight*0.7)
      output.current.scrollIntoView?.({block:"start"});
  },[report]);
  return <main className="rs-inner ev-page">
    <section className="rs-box ev-intro">
      <h2>这条改进规则能纠正哪些错误？</h2>
      <p>RSI 帮你从失败记录中找出问题，生成规则草稿，再对照旧版检查改动。先选一组任务，运行后展开任意一题，查看两版做了什么。</p>
      <p>下方是两份固定草稿的离线模拟。每个场景都测试正常输入、故意出错和条件变更。两版从相同动作开始，只有明确增补的条款会纠正动作。</p>
      <small>真实模型评测未启用。离线结果不改变预审和发布状态。</small>
      {!allowed&&<p role="status">当前账号只读，发起评测需要预审权限。</p>}
    </section>
    <div className="ev-tasks">{exercises.map(item=>
      <TaskCard key={item.report.run} exercise={item} lab={lab} allowed={allowed}/>)}</div>
    {lab.error&&<p role="alert">{lab.error}</p>}
    {report&&exercise&&<section ref={output} className="rs-box rs-draft-pair" aria-label="离线评测结果">
      <div className="rs-split"><h2>{exercise.title} · {report.scenario}</h2>
        {openDiagnosis&&<button className="rs-link" onClick={()=>openDiagnosis(report.run)}>查看原始失败诊断</button>}</div>
      <p>先看「正常输入」是否退化，再检查故意出错时哪条规则起了作用。旧版保留注入的错误，分差不能证明模型实际变好了。</p>
      <Comparison key={report.run+report.scenario} report={report}/>
    </section>}
  </main>;
}
