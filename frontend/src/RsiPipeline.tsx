import { useEffect, useState } from "react";
import { adviceLabels, driftNames, phases, stageLabel } from "./RsiLatency";
import { countFailures, profileLabel, requestExperiments, requestLatency, time,
  type Dashboard, type Experiments, type Round, type Run, type TurnLatency } from "./lib/rsi";

type Props = {
  data:Dashboard|null; run?:Run; error:string;
  pick:(id:string)=>void; go:(tab:"schedule"|"evolution"|"latency",archive?:string)=>void;
  inspect:(tab:"diagnosis"|"versions",index:number)=>void; reviewStatus:(round:Round)=>string;
};

// 资源指标需要独立签名权限，任一端点失败都不阻塞其他分支。
function useReport<T,>(read:(signal:AbortSignal)=>Promise<T>) {
  const [state,set]=useState<{report?:T;error?:string}>({});
  useEffect(()=>{
    const c=new AbortController();
    read(c.signal).then(report=>{if(!c.signal.aborted)set({report})})
      .catch(e=>{if(!c.signal.aborted)set({error:e instanceof Error?e.message:"暂不可用"})});
    return ()=>c.abort();
  },[read]);
  return state;
}

function ResourceSteps({report}:{report:TurnLatency}) {
  const memory=report.resource_lifecycle?.memory;
  const study=memory?.learning, cycle=memory?.retraining, drift=report.policy_drift;
  const canary=report.canary;
  const stage=canary&&!("error" in canary)?canary:null;
  return <dl className="rs-steps">
    <div><dt>资源学习</dt><dd>{!study?"未载入影子报告":"error" in study?"影子报告校验失败":
      study.execution==="synthetic"?"合成演练":"受控回放"}</dd></div>
    <div><dt>漂移监控</dt><dd>{drift?driftNames[drift.status]:"未收到指标"}</dd></div>
    <div><dt>再训练</dt><dd>{cycle?phases[cycle.phase]+" · "+cycle.runs+" 次":"未配置"}</dd></div>
    <div><dt>灰度与回滚</dt><dd>{stage?stageLabel[stage.phase]+" · v"+stage.revision+" · "+stage.bps/100+"%":
      canary?"灰度不可用":"未配置"}</dd></div>
    <div><dt>A/B 统计建议</dt><dd>{stage?.failed?"实例异常，已停分配":
      stage?.inference?adviceLabels[stage.inference.decision]:"暂无建议"}</dd></div>
  </dl>;
}

function Lineage({run,report,go}:Pick<Props,"run"|"go">&{report:Experiments}) {
  const matches=report.experiments.flatMap(e=>e.lineage.flatMap(g=>{
    const round=run?.rounds.find(r=>g.trace&&r.trajectory_sha256===g.trace);
    if(!round)return [];
    const exact=g.candidate===round.candidate_sha256&&run?.baseline===g.parent;
    return [<div className="rs-split" key={e.archive+":"+g.generation}>
      <span>第 {round.number} 轮 → G{g.generation}　{exact?"轨迹、基线与候选一致":"仅确认轨迹同源"} · {e.label}</span>
      <button className="rs-link" onClick={()=>go("evolution",e.archive)}>查看实验 #{e.archive.slice(0,8)} →</button>
    </div>];
  }));
  return <>{matches.length?matches:<p>{run?"当前复核范围内未找到同源轨迹":"尚未选定运行"}</p>}
    <p className="rs-foot">已复核 {report.experiments.length} 份实验 · 隔离 {report.skipped} 份 · 较早归档 {report.older} 份。实验独立建档，预审不触发发布。</p></>;
}

export default function RsiPipeline({data,run,error,pick,go,inspect,reviewStatus}:Props) {
  const trials=useReport(requestExperiments), resources=useReport(requestLatency);
  const schedule=data?.schedule;
  const jobs=schedule&&!("unavailable" in schedule)?schedule.jobs:[];
  const linked=jobs.find(j=>j.evidence==="linked"&&j.run===run?.id);
  const broken=jobs.filter(j=>j.evidence==="unverified"||j.evidence==="conflict").length;
  return <div className="rs-pipeline">
    <section className="rs-box">
      <div className="rs-split"><h2>调度与候选</h2><button className="rs-link" onClick={()=>go("schedule")}>核对任务 →</button></div>
      {error?<p role="alert">{error}</p>:!data?<p>正在核对运行证据…</p>:<>
        {data.runs.length>0&&<div className="rs-toolbar">
          <select aria-label="链路运行" value={run?.id??""} onChange={e=>pick(e.target.value)}>
            {!run&&<option disabled value="">请选择运行</option>}
            {data.runs.map(r=><option key={r.id} value={r.id}>#{r.id.slice(0,8)}　{profileLabel[r.profile]}　{time(r.time)}</option>)}
          </select>
          <span>{linked?"已绑定任务 #"+linked.id.slice(0,10):"最近任务中无已核对关联"}</span>
        </div>}
        {schedule&&"unavailable" in schedule&&<p role="alert">调度账本暂不可用</p>}
        {broken>0&&<p className="rs-badge warn">最近任务中有 {broken} 项证据未复核或不匹配</p>}
        {!run?<p>暂无可展示的运行，请核对选择和归档。</p>:<>
          {run.rounds.map((r,i)=><div key={r.number} className="rs-chain-round">
            <strong>第 {r.number} 轮</strong>
            <dl className="rs-steps">
              <div><dt>{r.source?.toUpperCase()} 轨迹 · {r.runs} 条</dt><dd title={r.trajectory_sha256}>{r.trajectory_sha256?.slice(0,12)??"缺少指纹"}</dd></div>
              <div><dt>Critic 反思</dt><dd><button className="rs-link" onClick={()=>inspect("diagnosis",i)}>
                {r.critic_mode?countFailures(r)+" 条失败 · "+(r.proposals??0)+" 项假设":"未生成反思"} →</button></dd></div>
              <div><dt>Skill 候选</dt><dd title={r.candidate_sha256??undefined}>{r.candidate_sha256?.slice(0,12)??"未产出"}</dd></div>
              <div><dt>元优化</dt><dd>{i===run.rounds.length-1?run.label:"进入下一轮"}</dd></div>
              <div><dt>版本与预审</dt><dd><button className="rs-link" onClick={()=>inspect("versions",i)}>{reviewStatus(r)} →</button></dd></div>
            </dl>
          </div>)}
          <p>{run.advice}</p>
        </>}
        <p className="rs-foot">仅展示通过复核的运行。较早归档 {data.older} 份。</p>
      </>}
    </section>
    <section className="rs-box">
      <div className="rs-split"><h2>长期实验谱系</h2><button className="rs-link" onClick={()=>go("evolution")}>全部实验 →</button></div>
      {trials.report?<Lineage run={run} report={trials.report} go={go}/>:<p>{trials.error??"正在复核实验…"}</p>}
    </section>
    <section className="rs-box">
      <div className="rs-split"><h2>资源策略与灰度</h2><button className="rs-link" onClick={()=>go("latency")}>查看运维详情 →</button></div>
      {resources.report?<ResourceSteps report={resources.report}/>:<p>{resources.error??"正在读取签名指标…"}</p>}
      <p className="rs-foot">独立运维链路。影子学习结果不会自动进入灰度，统计建议不执行扩流。</p>
    </section>
  </div>;
}
