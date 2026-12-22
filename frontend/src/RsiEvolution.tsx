import {useEffect, useState} from "react";
import RsiRelease from "./RsiRelease";
import RsiCost from "./RsiCost";
import RsiOutcome from "./RsiOutcome";
import RsiBenchmark from "./RsiBenchmark";
import {change, format, metricLabel, number, profileLabel, requestExperiments, value,
  type Experiment, type Experiments, type Metric, type DegradationStudy} from "./lib/rsi";

function Comparison({points,costs,outcomes}:Pick<Experiment,"points"|"costs"|"outcomes">) {
  const [metric,setMetric]=useState<Metric>("tokens");
  const [index,select]=useState(points.length-1);
  const selected=points[index]??points[points.length-1];
  const max=Math.max(1,...points.flatMap(p=>[value(p.metrics.baseline,metric)??0,value(p.metrics.candidate,metric)??0]));
  const step=metric==="tokens"?Math.pow(10,Math.max(0,Math.floor(Math.log10(max))-1))*5:1;
  const top=metric==="quality"?100:Math.ceil(max/4/step)*4*step;
  const cost=costs?.find(c=>c.number===selected.generation);
  const outcome=outcomes?.rounds.find(r=>r.number===selected.generation);
  return <><div className="rs-grid">
    <section className="rs-box">
      <div className="rs-split"><h2>逐代对照</h2>
        <select aria-label="演进指标" value={metric} onChange={e=>setMetric(e.target.value as Metric)}>
          {Object.entries(metricLabel).map(([k,v])=><option key={k} value={k}>{v}</option>)}
        </select>
      </div>
      <div className="rs-legend"><span>固定基线 G0</span><span>累积候选</span></div>
      <div className="rs-chart">
        {[4,3,2,1,0].map(i=><div key={i} style={{bottom:i*25+"%"}} className="rs-axis"><span>{format(top*i/4,metric)}</span></div>)}
        {points.map((p,i)=>{
          const a=value(p.metrics.baseline,metric), b=value(p.metrics.candidate,metric);
          return <button key={p.generation} className="rs-group" aria-pressed={i===index}
            aria-label={"G"+p.generation+"，基线 "+format(a,metric)+"，候选 "+format(b,metric)} onClick={()=>select(i)}>
            <i style={{height:(a??0)/top*100+"%"}}/><i style={{height:(b??0)/top*100+"%"}}/>
            <span>G{p.generation}</span></button>;
        })}
      </div>
      <p className="rs-foot">点击代次查看配对明细。每代都重测 G0，差值相对该次基线计算。</p>
    </section>
    <section className="rs-box rs-details">
      <h2>G{selected.generation} 配对明细</h2>
      <div><span>检索通过</span><b>{selected.metrics.baseline.passed}/{selected.metrics.baseline.runs} → {selected.metrics.candidate.passed}/{selected.metrics.candidate.runs}</b></div>
      <div><span>改对 / 退化</span><b>{selected.wins} / {selected.losses}</b></div>
      <div><span>历代修复保留</span><b>{selected.historical_fixes?
        (selected.historical_fixes-selected.lost_from_history)+" / "+selected.historical_fixes:"无历史修复"}</b></div>
      <div><span>通过率差值</span><b>{number(selected.quality_pp)} 个百分点</b></div>
      <div><span>家族配对 95% 区间</span><b>{selected.ci95_pp?selected.ci95_pp.map(v=>number(v)).join(" 至 ")+" pp":"未估计"}</b></div>
      <div><span>节省 Token</span><b>{number(selected.saved_tokens)}</b></div>
      <div><span>P95 {selected.saved_ms<0?"增加":"缩短"}</span><b>{number(Math.abs(selected.saved_ms))} ms</b></div>
      <p className="rs-foot">节省 Token 为负表示用量增加。区间单位为百分点。</p>
    </section>
  </div>
    {outcome&&<RsiOutcome row={outcome} title={"G"+selected.generation}/>}
    {cost&&<RsiCost key={cost.number} data={cost} title={"G"+selected.generation}/>}
  </>;
}

function Detail({experiment:e}:{experiment:Experiment}) {
  const final=e.points[e.points.length-1];
  return <>
    <section className="rs-stats">
      <div className="rs-decision"><div>测量进度</div><strong>{e.points.length} / {e.lineage.length} 代</strong><small>{e.label}</small></div>
      {(["quality","tokens","p95_ms"] as Metric[]).map(k=>{
        const diff=final&&change(final.metrics,k);
        return <div key={k} className="rs-kpi"><div>{final?"G"+final.generation+" · ":"候选 "}{metricLabel[k]}</div>
          <strong>{final?format(value(final.metrics.candidate,k),k):"—"}</strong>
          <small>{final?<>G0 {format(value(final.metrics.baseline,k),k)}<span className={diff.tone}>{diff.text}</span></>:"等待配对评测"}</small>
        </div>;
      })}
    </section>
    {!final&&<p className="rs-foot">已准备 {e.lineage.length} 代候选，尚未完成模型配对测量。下方列出版本变化，质量收益与实际用量仍未知。</p>}
    {e.stability&&final&&<section className="rs-box rs-scan" aria-label="跨代稳定性">
      <h2>跨代稳定性</h2>
      <p>最近一代未保留的历史修复　{e.stability.latestLost??"未知"}</p>
      <div>{e.stability.regressions.map(g=><span key={g} className="rs-badge warn">G{g} 退化或遗忘</span>)}
        {e.stability.overheads.map(g=><span key={g} className="rs-badge warn">G{g} 用量或耗时上升</span>)}
        {!e.stability.regressions.length&&!e.stability.overheads.length&&<span>已测代次未观察到退化或额外开销</span>}
      </div>
      <p className="rs-foot">按每代配对记录核对，末代改善不会清除早期风险。冒烟数据仅供诊断。</p>
    </section>}
    {final&&<Comparison key={e.archive+e.points.length} points={e.points} costs={e.costs} outcomes={e.outcomes}/>}
    <section className="rs-box rs-lineage">
      <div className="rs-split"><h2>版本演进</h2><small>固定基线 #{e.baseline.slice(0,10)}</small></div>
      {e.lineage.map((item,i)=><div className="rs-job" key={item.generation}>
        <div><b>G{item.generation} · {item.titles.join("、")}</b><small>{item.parent.slice(0,8)} → {item.candidate.slice(0,8)}</small></div>
        <span>{e.points[i]?number(e.points[i].calls)+" 次请求":"未测量"}</span>
        <span>{e.points[i]?number(e.points[i].metrics.baseline.tokens!+e.points[i].metrics.candidate.tokens!)+" Token":"—"}</span>
        <span className="rs-badge">{e.points[i]?"已复核":"已冻结"}</span>
      </div>)}
      <p>已核验双臂共 {number(e.calls)} 次检索模型请求，合计 {number(e.total_tokens)} Token。</p>
      {final&&e.outcomes&&<p>实验累计修复 {e.outcomes.discovered_cases} 个不同场景。
        {e.outcomes.tokens_per_active===null?"暂无保留修复可分摊成本。":
          "按末代仍通过的 "+e.outcomes.active+" 对修复分摊，每对 "+number(e.outcomes.tokens_per_active)+" Token。"}</p>}
      <p className="rs-foot">{e.profile==="smoke"?"冒烟仅验证链路，不估计收益区间。":
        e.break_even_runs?("按末代平均节省量估算，约需 "+number(e.break_even_runs)+" 次同类检索才能抵消实验 Token。"):"暂无法估算抵消实验用量所需的检索次数。"}
        实验候选均未自动发布，生产收益未知。</p>
    </section>
  </>;
}

const reasons:Record<string,string> = {
  missing_split:"缺少留出样本",no_train_candidate:"没有合格候选",few_families:"家族不足",
  few_changed_families:"决策变化样本不足",unknown_usage:"消耗未知",quality_loss:"质量下降",
  safety_or_facts:"安全或事实校验失败",new_error:"新增错误",completion_loss:"完整回答减少",
  premature_degradation:"过早收尾",no_gain:"未见净收益",no_complete_latency:"缺少完整回答耗时",
  regression_tokens:"Token 增加",regression_cost_microusd:"成本上升",
  regression_p95_ms:"P95 上升",regression_complete_p95_ms:"完整回答 P95 上升",
  offline_only:"离线模拟，真实收益待验收",family_count:"独立品类不足",insufficient_gain:"节省幅度或统计证据不足",
  invalid_arm:"分支校验失败",incomplete_control:"正常回答不完整",
};

function Degradation({study}:{study:DegradationStudy}) {
  if ("invalid" in study) return <div className="rs-box" role="alert">这组实验暂时无法展示，请稍后查看。</div>;
  const labels = {catalog:"普通推荐", comparison:"商品比较", cross_border:"跨境报价"};
  const replay=study.acceptance;
  return <section className="rs-box">
    <div className="rs-split"><h2>降级策略 · 留出验证</h2>
      <span>{study.execution==="synthetic"?"合成实验":"受控回放"} · 未发布</span></div>
    <p className="rs-foot">{study.execution==="synthetic"?"合成实验使用模拟请求。":"受控回放使用固定的对照请求。"}“未发布”表示这份实验没有改变线上策略，与账号的预审权限无关。</p>
    <p className="rs-foot">先看完整回答是否减少、多少样本受损，再看是否节省用量和时间。只节省 Token 不能证明推荐质量提升。</p>
    <p className="rs-foot">对照现行策略，按场景家族隔离训练和验证。正值表示节省，负值表示增加。影子对照仅记录策略差异。</p>
    {replay && <p className="rs-foot">回答阶段受控回放 · {replay.pairs} 组配对 · {replay.live
      ? (replay.passed ? "阶段验收通过" : "阶段验收未通过") : "离线模拟，真实收益待验收"}。
      按品类等权计算 Token 节省率，区间来自 2,000 次重采样。结果不代表整轮导购收益。</p>}
    <div className="rs-grid">{study.groups.map(g=>{
      const stats=replay?.groups[g.kind];
      const blocked=stats ? stats.blocked.filter(code=>code!=="offline_only") : g.blocked;
      return <div key={g.kind} className="rs-details">
      <h3>{labels[g.kind]}</h3>
      <div><span>候选阈值 / 最低证据覆盖率</span><b>{g.rule ? g.rule.join("% / ")+"%" : "保留原策略"}</b></div>
      <div><span>决策变化家族 / 全部</span><b>{g.changed} / {g.families}</b></div>
      <div><span>节省 Token</span><b>{g.saved?.tokens ?? "未知"}</b></div>
      <div><span>完整回答 P95 缩短</span><b>{g.saved?.complete_p95_ms == null ? "未知" : g.saved.complete_p95_ms+" ms"}</b></div>
      <div><span>丢失完整回答</span><b>{g.losses ?? "未知"}</b></div>
      <div><span>相对正常回答的受损样本</span><b>{g.harm ?? "未知"}</b></div>
      {stats && <>
        <div><span>Token 节省率</span><b>{stats.token_pct==null ? "未知" : stats.token_pct+"%"}</b></div>
        <div><span>95% 区间</span><b>{stats.ci95 ? stats.ci95.join("% ~ ")+"%" : "未知"}</b></div>
        <div><span>单侧检验 p 值</span><b>{stats.p?.toPrecision(3) ?? "未知"}</b></div>
      </>}
      <p className="rs-foot">{blocked.length?"已拦截 · "+blocked.map(reason=>reasons[reason]??"其他约束").join("、")
        :stats && !replay?.live ? "仅供离线诊断" : "仅可做影子对照"}</p>
    </div>})}</div>
  </section>;
}

export default function RsiEvolution({refresh,archive="",canOperate=false}:{refresh:number;archive?:string;canOperate?:boolean}) {
  const [data,setData]=useState<Experiments|null>(null);
  const [error,setError]=useState(""),[key,choose]=useState(archive);
  useEffect(()=>{
    const controller=new AbortController();
    setError("");setData(null);
    requestExperiments(controller.signal).then(result=>{
      if(!controller.signal.aborted)setData(result);
    }).catch(e=>{if(!controller.signal.aborted)setError(e instanceof Error?e.message:"实验读取失败")});
    return ()=>controller.abort();
  },[refresh]);
  if(error)return <div role="alert" className="rs-empty rs-box">{error}</div>;
  if(!data)return <div className="rs-empty rs-box" role="status">正在复核实验计划和逐代证据…</div>;
  const e=key?data.experiments.find(item=>item.archive===key):data.experiments[0];
  if(key&&!e)return <div className="rs-empty rs-box" role="alert">关联实验已移出复核列表。
    <button className="rs-link" onClick={()=>choose("")}>查看其他实验</button></div>;
  return <div className="rs-evolution">
    <div className="rs-split"><h2>实验归档与成本分析</h2>
      <a className="rs-link" href="/?view=rsi&tab=history">系统归档报告 →</a></div>
    <div className="rs-foot">这里跟踪多轮改进是否保留旧能力，以及耗时和用量的变化。单次分析请查看运行历史。
      {data.skipped>0&&<> 有 {data.skipped} 份实验未通过版本或完整性复核，已保留原件并排除在统计之外。</>}</div>
    {e?<>
    <div className="rs-toolbar"><div><label>当前实验</label>
      <select aria-label="切换长期实验" value={e.archive} onChange={evt=>choose(evt.target.value)}>
        {data.experiments.map(item=><option key={item.archive} value={item.archive}>#{item.archive.slice(0,8)}　{profileLabel[item.profile]}</option>)}
      </select>
      <a className="rs-link" download={"experiment-"+e.archive.slice(0,12)+".json"}
        href={"data:application/json;charset=utf-8,"+encodeURIComponent(JSON.stringify(e,null,2))}>导出实验归档</a></div>
      <span>计划指纹　{e.id.slice(0,12)}</span></div>
    <Detail experiment={e}/>
    </>:<div className="rs-box" role="status">暂无通过复核的长期实验计划。单次报告和案例复盘不会自动生成长期实验。</div>}
    <RsiRelease key={refresh} study={data.degradation} canOperate={canOperate} reasons={reasons}/>
    {data.degradation&&<details className="rc-study"><summary>查看降级策略的原始对照报告</summary><Degradation study={data.degradation}/></details>}
    {data.benchmark&&<RsiBenchmark study={data.benchmark}/>} 
    <footer>已复核 {data.experiments.length} 份实验 · 隔离 {data.skipped} 份 · 较早归档 {data.older} 份</footer>
  </div>;
}
