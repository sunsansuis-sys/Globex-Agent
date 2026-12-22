import {preferences as gxPreferences} from "./lib/i18n";
import {useEffect, useState} from "react";
import {requestLatency, type TurnLatency, type ParallelLoad, type ReadControl, type LoopStats, type LoopTurn, type GcPressure, type ResourceLifecycle} from "./lib/rsi";
import "./rsiLatency.css";
import {rollbackShadow,type MemoryPressure,type ResourceContext,type ScheduleMetrics,type PolicyDrift,type PolicyRetraining} from "./lib/rsi";
import {changeCanary,type CanaryAction,type CanaryReport,type CanaryInference} from "./lib/rsi";

const labels:Record<string,string> = {
  session_wait:"会话排队",session_load:"会话加载",trade_state:"交易状态读取",preparation:"输入准备",
  preferences_read:"读取偏好",revision_read:"读取上次版本",catalog_read:"商品目录",embedding:"生成查询向量",
  lexical:"关键词召回",vector:"向量召回",cache:"缓存访问",agent:"智能体处理",dispatch:"任务派发",
  gateway_queue:"网关排队",connect:"建立连接",model_response:"模型响应",model_wait:"流式等待",
  ttft:"等待首字",generation:"生成正文",search:"商品检索",tool:"工具执行",retry:"重试等待",
  postprocess:"输出检查",persistence:"持久化",other:"未采集",unresolved:"归属不明",
  preferences:"偏好核对",catalog:"检索准备",hybrid:"混合召回",serial:"串行",existing:"原有并发",
  parallel:"新增并行",success:"成功",cancelled:"已取消",degraded:"降级",error:"失败",timeout:"超时",
  admitted:"允许并行",capacity:"额度已满",work_budget:"工作时间不足",turn_pressure:"在途回合过多",memory_pressure:"内存压力限制",canary_cap:"灰度组并行限制",
  queue_pressure:"排队积压",gateway_health:"网关异常",queue_delay:"排队过久",cooldown:"收缩冷却期",
  slow_read:"读取过慢",increase:"增加额度",ok:"已完成",
  preference_file:"偏好文件读取",bm25:"BM25 排序",keyword:"关键词排序",loop_lag:"循环延迟",
  worker_queue:"隔离任务排队",task_delay:"分支启动等待",gc_overlap:"同期完整 GC",
  unsampled:"无到期采样",incomplete:"采样不完整",
};
const label=(key:string)=>labels[key]??"未知阶段";
const ms=(n?:number|null)=>n==null?"—":n.toLocaleString()+" ms";
const color=(key:string)=> {
  if(["other","unresolved"].includes(key))return "#abb7ca";
  if(["catalog_read","lexical","vector","embedding","search","tool"].includes(key))return "#0b9686";
  if(["model_response","generation","ttft","agent","model_wait"].includes(key))return "#365de2";
  if(["gateway_queue","retry","connect","session_wait"].includes(key))return "#d77824";
  return "#8162c6";
};

const profiles={current:"现有控制器",compact:"繁忙限额",rebound:"快速恢复",balanced:"限额与快速恢复"};

function PolicyLearning({load}:{load:ParallelLoad}){
  const report=load.learning;
  if(!report||!load.profile)return null;
  const suggested=report.groups.filter(g=>g.replay_limit!==null).length;
  return <section className="rs-box rl-learning">
    <div className="rs-split"><h2>延迟与负载联合分析</h2><b className="rl-ready">{profiles[load.profile]}</b></div>
    <small>当前进程的滚动样本按首次决策时的在途数和读取路径分组。峰值为决策时观察到的并行组占用。</small>
    <div className="rl-policy-note">
      <strong>{suggested?`建议回放 ${suggested} 类负载`:"暂未找到可回放的额度调整"}</strong>
      <small>每档至少 20 个回合，以样本最多的额度为对照。观察建议仅供配对回放，未自动应用。</small>
    </div>
    {report.groups.map((group,i)=><details key={i} open={i===0||group.replay_limit!==null}>
      <summary>{group.turns} 个在途 · {group.count} 个回合　{group.replay_limit!==null?`建议回放额度 ${group.replay_limit} 组`:"保留现状"}</summary>
      <small>{group.path.map(label).join(" → ")}</small>
      <div className="rl-table"><table>
        <thead><tr><th>起始额度</th><th>回合</th><th>有效 P95</th><th>占用峰值</th><th>遇到冷却</th><th>异常或不完整</th></tr></thead>
        <tbody>{group.observations.map((v,j)=><tr key={v.limit} className={group.replay_limit===v.limit?"rl-suggested":""}>
          <th>{v.limit} 组{j===0?" · 对照":""}</th><td>{v.count}</td><td>{ms(v.p95_ms)}</td>
          <td>{v.peak} 组</td><td>{v.cooldown}</td><td>{v.unsafe}</td>
        </tr>)}</tbody>
      </table></div>
    </details>)}
    <small>已排除 {report.ignored} 个仅观察回合，另有 {report.omitted} 类负载未展示。真实收益待独立验收。</small>
  </section>;
}

function ParallelStatus({load}:{load:ParallelLoad}){
  const total=Object.values(load.decisions).reduce((sum,n)=>sum+n,0);
  const granted=load.decisions.admitted??0;
  const shadow=Object.values(load.shadow).reduce((sum,n)=>sum+n,0);
  const state=load.cooldown_ms>0?"冷却中":load.active>=load.limit?"额度已满":load.rebounding?"逐步恢复":"可用";
  return <section className="rs-box rl-load">
    <div className="rs-split"><h2>自适应并行度</h2><small>当前进程 · 刷新时快照</small></div>
    <div className="rl-load-grid">
      <div>
        <div className="rs-split"><strong>{load.active} / {load.limit} 组</strong>
          <b className={state==="可用"?"rl-ready":"rl-hold"}>{shadow>0 && total===0?"仅观察":state}</b></div>
        <div className="rl-meter" aria-label="并行组占用量">
          <div style={{width:load.limit/load.ceiling*100+"%"}}/>
          <i style={{width:Math.min(100,load.active/load.ceiling*100)+"%"}}/>
        </div>
        <small>占用 / 当前额度　配置上限 {load.ceiling} 组　历史峰值 {load.peak} 组</small>
      </div>
      <div className="rl-readings">
        <span>在途回合<b>{load.turns}</b></span>
        <span>会话 / 网关等待<b>{load.waiting.session_wait} / {load.waiting.gateway_queue}</b></span>
        <span>并行 / 顺序回退<b>{granted} / {total-granted}</b></span>
        <span>剩余冷却<b>{ms(load.cooldown_ms)}</b></span>
      </div>
    </div>
    <small>最近收缩原因　{load.last_cut?label(load.last_cut):"暂无"}　·　观察建议 {shadow} 次，不计入实际执行。收缩时允许已启动的读取完成。</small>
    <details><summary>查看准入原因和读取耗时</summary>
      {([["实际决策",load.decisions],["观察建议",load.shadow],["额度调整",load.adjustments],["并行结果",load.outcomes]] as const).map(([title,values])=>
        <div key={title} className="rl-line"><b>{title}</b><span>{Object.entries(values).map(([k,n])=>label(k)+" "+n).join("　")||"暂无"}</span></div>)}
      <div className="rl-line"><b>并行组 P95</b><span>{Object.entries(load.p95_ms).map(([key,n])=>label(key)+" "+ms(n)).join("　")}</span></div>
      <small>决策和调整次数自进程启动累计。P95 使用最近 60 秒内最多 32 个有效样本，不足 4 个显示为 —。</small>
    </details>
  </section>;
}

function Decisions({control}:{control:ReadControl}){
  if(!control.decisions.length)return null;
  return <details className="rl-decisions">
    <summary>本回合并行决策 · {control.decisions.length} 次</summary>
    {control.decisions.map((d,i)=><div key={i} className="rl-line">
      <b>{label(d.group)} · {d.observe?"建议":""}{d.reason==="admitted"?"并行":"顺序读取"}</b>
      <span>{label(d.reason)}</span>
      <small>占用 {d.active}/{d.limit} 组　回合 {d.turns}　等待 {d.waiting}　可用 {ms(d.available_ms)} / 需 {ms(d.required_ms)}</small>
    </div>)}
    {control.dropped>0&&<small>另有 {control.dropped} 次决策未保留明细。</small>}
  </details>;
}

function LoopSummary({stats}:{stats:LoopStats}){
  const affected=Object.entries(stats.affected_ms).sort((a,b)=>b[1]-a[1]);
  return <section className="rs-box rl-loop">
    <div className="rs-split"><h2>事件循环与长尾</h2>
      <b className={stats.all.stalled?"rl-hold":"rl-ready"}>{stats.all.stalled} / {stats.all.count} 回合受影响</b>
    </div>
    <small>每 {stats.interval_ms} ms 采样，回调晚到至少 {stats.warn_ms} ms 记为延迟。高负载指进入时同一循环有至少 4 个受监测回合。</small>
    <div className="rl-table"><table><thead><tr><th>样本</th><th>成功 / 总数</th><th>成功回合 P95</th><th>循环延迟 P95</th><th>受影响</th></tr></thead>
      <tbody>{[stats.all,stats.busy].map((v,i)=><tr key={i}><th>{i?"高负载":"全部"}</th><td>{v.success} / {v.count}</td>
        <td>{ms(v.p95_ms)}</td><td>{ms(v.lag_p95_ms)}</td><td>{v.stalled}</td></tr>)}</tbody></table></div>
    <div className="rl-readings">
      <span>分支启动 P95<b>{ms(stats.dispatch_p95_ms)}</b></span>
      <span>隔离排队 P95<b>{ms(stats.queue_p95_ms)}</b></span>
      <span>隔离任务<b>{stats.offloaded} 次</b></span>
      <span>同期完整 GC<b>{stats.gc_overlap} 回合</b></span>
    </div>
    {affected.length>0&&<details><summary>受延迟影响的阶段</summary>
      {affected.map(([name,value])=><div key={name} className="rl-line"><b>{label(name)}</b>
        <meter min={0} max={affected[0][1]} value={value} aria-label={label(name)}/><span>{ms(value)}</span></div>)}
      <small>同一延迟可影响多个回合。阶段重叠和同期垃圾回收仅供定位，不能单独证明阻塞源。</small>
    </details>}
    <small>按每回合最大值计算 P95。无到期采样 {stats.unsampled} 个回合，丢失 {stats.dropped} 个采样。每个循环最多提交 {stats.slots} 个隔离任务。</small>
  </section>;
}

function LoopDetail({info}:{info:LoopTurn}){
  const describe=(values:Record<string,number>)=>Object.entries(values).map(([k,v])=>label(k)+" "+ms(v)).join("　");
  return <div className="rl-loop-detail">
    <div className="rs-split"><b>本回合 · {info.mode==="observe"?"仅观测":"只读隔离"}</b>
      <span>进入时 {info.concurrent} 个回合　最大循环延迟 {ms(info.lag_max_ms)}</span></div>
    <strong>{info.signals.map(label).join(" · ")||"未见超阈值信号"}</strong>
    <small>分支启动 {ms(info.dispatch_max_ms)}　隔离排队 {ms(info.queued?info.queue_max_ms:null)}　线程工作 {ms(info.offloaded?info.work_max_ms:null)}</small>
    {Object.keys(info.inline_max_ms).length>0&&<small>同步执行峰值　{describe(info.inline_max_ms)}</small>}
    {info.gc_overlap_ms>0&&<small>完整 GC 与循环延迟重叠 {ms(info.gc_overlap_ms)}</small>}
    {info.stalls>0&&<small>重叠阶段　{describe(info.affected_ms)||"暂无可归属阶段"}　已包含在回合耗时中。</small>}
  </div>;
}

const pause=(us:number|null)=>us==null?"—":us>=1000?ms(us/1000):us+" μs";

function GcSummary({stats}:{stats:GcPressure}){
  const total=stats.generations.reduce((sum,g)=>sum+g.pause_us,0);
  return <section className="rs-box rl-gc">
    <div className="rs-split"><h2>GC 压力与内存分配</h2>
      <b className="rs-badge">进程内观测 · 最近 {stats.window} 次回收</b></div>
    <div className="rl-readings">
      <span>累计停顿<b>{stats.window?pause(total):"—"}</b></span>
      <span>压缩时间线<b>{stats.compact_turns} / {stats.turns} 回合</b></span>
      <span>有完整 GC · 成功 P95<b>{ms(stats.with_full.p95_ms)}</b>{stats.with_full.count} 个样本</span>
      <span>无完整 GC · 成功 P95<b>{ms(stats.without_full.p95_ms)}</b>{stats.without_full.count} 个样本</span>
    </div>
    {total>0&&<div className="rl-gc-strip" aria-label="各代停顿时间占比">{stats.generations.map(g=>
      <i key={g.generation} style={{width:g.pause_us/total*100+"%"}} title={`第 ${g.generation} 代 · ${pause(g.pause_us)}`}/>
    )}</div>}
    <div className="rl-table"><table>
      <thead><tr><th>代际</th><th>回收次数</th><th>停顿合计</th><th>停顿 P95</th><th>最长停顿</th><th>回收对象</th><th>无法回收</th></tr></thead>
      <tbody>{stats.generations.map(g=><tr key={g.generation}>
        <th><i/>第 {g.generation} 代</th><td>{g.count}</td><td>{g.count?pause(g.pause_us):"—"}</td>
        <td>{pause(g.p95_us)}</td><td>{pause(g.max_us)}</td><td>{g.collected}</td><td>{g.uncollectable}</td>
      </tr>)}</tbody>
    </table></div>
    <small>自动回收{stats.enabled?"已开启":"已关闭"}　阈值 {stats.thresholds.join(" / ")}　已移出窗口 {stats.evicted} 次回收　不完整回合 {stats.incomplete} 个</small>
    <small>仅统计监测期间的事件。同一次回收可覆盖多个并发回合。两组延迟用于排查，不能直接推断回收造成的耗时。</small>
  </section>;
}

const resourceContexts:Record<ResourceContext,string>={
  normal_low:"正常 · 低负载",normal_busy:"正常 · 繁忙",guarded_low:"收缩 · 低负载",guarded_busy:"收缩 · 繁忙",
};
const schedules={current:"沿用原策略",cache:"收紧缓存",parallel:"收紧并行",joint:"同时收紧"};
const blocks:Record<string,string>={
  safety:"安全校验失败",incomplete:"任务未完整成功",quality_loss:"回答质量下降",quality_unknown:"缺少质量评分",
  usage_unknown:"Token 账本不完整",memory:"内存峰值增加",tokens:"Token 增加",unstable:"收益不足或不稳定",
  insufficient:"独立批次不足",batch_tail:"单批 P95 超限",tail:"整体 P95 超限",throughput:"有效吞吐下降",
};
const reasons=(codes:string[])=>codes.map(code=>blocks[code]??"未通过检查").join("、");
const score=(v:number|null)=>v==null?"—":v.toFixed(3);
function ScheduleRow({title,data}:{title:string;data:ScheduleMetrics}){
  return <tr><th>{title}</th><td>{ms(data.p95_ms)}</td><td>{(data.peak_bytes/1048576).toFixed(1)} MiB</td>
    <td>{data.goodput.toFixed(2)}</td><td>{data.tokens?.toLocaleString()??"—"}</td>
    <td>{data.quality?.toFixed(1)??"—"}</td><td>{data.verified} / {data.count}</td></tr>;
}

function ResourceLearning({memory}:{memory:MemoryPressure}){
  const report=memory.learning;
  const advice=memory.history[memory.history.length-1]?.advice;
  const [selected,select]=useState<ResourceContext>(advice?.context??"normal_low");
  if(!report)return null;
  const title="多目标资源调度与策略学习";
  if("error" in report){
    const cause={fingerprint:"文件指纹不匹配",invalid:"配对账本无效",unavailable:"证据文件不可用",mismatch:"模型、网关或调度配置不一致"};
    return <section className="rs-box rl-study"><h2>{title}</h2><p role="status">{cause[report.error]}，沿用原策略。</p></section>;
  }
  const group=report.groups[selected], trial=group.holdout, weights=report.weights;
  const note={protected:"紧急或缺测，保留原有保护",invalid:"账本不可用",unmanaged:"并行未联动",
    baseline:"本组没有通过复核的候选",candidate:"仅供复核，未改变当前额度"};
  return <section className="rs-box rl-study">
    <div className="rs-split"><h2>{title}</h2><b className="rs-badge">{report.execution==="synthetic"?"合成实验":"受控回放"} · 未发布</b></div>
    <div className="rl-study-live">
      <div><small>当前采样建议{advice?.context&&"　"+resourceContexts[advice.context]}</small>
        <strong>{advice?schedules[advice.profile]:"等待采样"}</strong></div>
      {advice&&<div><b>空闲上限 {advice.limits.max_idle}　过期 {advice.limits.idle_seconds} 秒　并行上限 {advice.limits.groups??"未联动"}</b>
        <small>{note[advice.reason]}</small></div>}
    </div>
    <div className="rl-study-tabs" role="group" aria-label="查看不同负载的学习结果">
      {(Object.keys(resourceContexts) as ResourceContext[]).map(k=>
        <button key={k} type="button" aria-pressed={selected===k} onClick={()=>select(k)}>{resourceContexts[k]}</button>)}
    </div>
    <div className="rl-readings">
      <span>训练选择<b>{schedules[group.choice]}</b></span>
      <span>留出胜出 / 批次<b>{trial?trial.wins+" / "+trial.batches:"—"}</b></span>
      <span>留出联合成本<b>{trial?score(trial.score):"—"}</b></span>
      <span>分组建议<b>{schedules[group.recommendation]}</b></span>
    </div>
    {trial?.base&&trial.candidate&&<div className="rl-table"><table>
      <thead><tr><th>独立留出</th><th>成功 P95</th><th>RSS 峰值</th><th>有效回合 / 秒</th><th>总 Token</th><th>平均质量</th><th>完整安全 / 总数</th></tr></thead>
      <tbody><ScheduleRow title="原策略" data={trial.base}/><ScheduleRow title="冻结候选" data={trial.candidate}/></tbody>
    </table></div>}
    {!trial?<p>训练阶段没有合格候选，保留原策略。</p>:trial.blocked.length>0&&<p className="rl-hold">未通过留出复核 · {reasons(trial.blocked)}</p>}
    <details><summary>比较训练候选与拦截原因</summary>
      {group.trials.map(t=><div key={t.profile} className="rl-line"><b>{schedules[t.profile]}</b>
        <span>成本 {score(t.score)}　{t.wins} / {t.batches} 批胜出</span>
        <span>{reasons(t.blocked)||(group.frontier.includes(t.profile)?"入围":"其他方案更优")}</span></div>)}
      <small>联合成本以原策略 1.000 为基准，越低越好。权重为 P95 {weights.p95_ms*100}%、内存 {weights.peak_bytes*100}%、
        吞吐 {weights.goodput*100}%、Token {weights.tokens*100}%、质量 {weights.quality*100}%。安全和逐项质量检查必须通过。</small>
    </details>
    <small>切换分组只查看历史对照。建议不会自动发布，真实收益待验收。</small>
  </section>;
}

function MemoryPanel({stats}:{stats:MemoryPressure}){
  const {policy,history,errors}=stats;
  const row=history[history.length-1];
  const observe=policy.mode==="observe";
  const levels={normal:"正常",guarded:"收缩",critical:"紧急"};
  const signals={gc_pause:"GC 长停顿",slow_p95:"成功回合 P95 偏高",load:"并发或排队压力"};
  const actions={hold:"保持当前档位",tighten:"持续高压，降低一档",emergency:"达到紧急阈值",recover:"压力缓解，恢复一档",unavailable:"采样缺失"};
  const stamp=(t:number)=>new Date(t*1000).toLocaleTimeString(gxPreferences().locale,{hour12:false});
  const groups=(n:number|null)=>n==null?"未联动":n===0?"暂停新增并行":n+" 组";
  const title=<div className="rs-split"><h2>内存压力与资源调度</h2>
    <b className="rs-badge">{observe?"仅给出建议":"自动调节"} · 每 {policy.interval_seconds} 秒采样</b></div>;
  if(!row)return <section className="rs-box">{title}<small>等待首次内存采样</small></section>;
  const max=Math.max(100,...history.map(item=>item.percent??0));
  const cap=row.proposed;
  const note=row.missing>0?(row.missing>=3?"连续缺失，回到基础配置":"采样缺失，暂时保留上次决策"):actions[row.action];
  return <section className="rs-box rl-memory">
    {title}
    <div className="rl-readings">
      <span>当前进程 RSS<b>{row.rss_bytes==null?"—":(row.rss_bytes/1048576).toFixed(1)+" MiB"}</b>预算 {policy.rss_budget_mb} MiB</span>
      <span>预算占用<b>{row.percent==null?"—":row.percent+"%"}</b>在途 {row.busy} 回合</span>
      <span>成功回合 P95<b>{ms(row.p95_ms)}</b>近 60 秒 · {row.success_count} 个样本</span>
      <span>区间最长 GC 停顿<b>{pause(row.gc_peak_us)}</b>阈值 {policy.gc_pause_ms} ms</span>
    </div>
    <div className="rl-axis"><b>RSS 占预算比例 · {history.length} 次采样</b><span>恢复 {policy.recovery_percent}%　高压 {policy.high_percent}%　紧急 {policy.critical_percent}%</span></div>
    <div className="rl-memory-chart" role="img" aria-label="内存占用与调度档位趋势">
      {[policy.high_percent,policy.critical_percent].map(v=><span key={v} style={{bottom:v/max*100+"%"}}/>)}
      {history.map((r,i)=><i key={i} className={r.percent==null?"unknown":r.level}
        style={{height:r.percent==null?"100%":r.percent/max*100+"%"}}
        title={stamp(r.sampled_at)+" · "+(r.percent==null?"采样缺失":r.percent+"% · "+levels[r.level])}/>)}
    </div>
    <div className="rl-axis"><span>{stamp(history[0].sampled_at)}</span><span>{stamp(row.sampled_at)}</span></div>
    <div className={"rl-resource-signals"+(row.missing||row.level!=="normal"?" warning":"")}>
      <strong>{row.missing?"状态未知":levels[row.level]}</strong><span>{note}</span>
      {row.signals.map(s=><b key={s}>{signals[s]}</b>)}
    </div>
    <div className="rl-table"><table><thead><tr><th>调度范围</th><th>空闲缓存上限</th><th>过期时间</th><th>扫描间隔</th><th>额外并行上限</th></tr></thead>
      <tbody><tr><th>{observe?"建议值":"当前上限"}</th><td>{cap.max_idle}</td><td>{cap.idle_seconds} 秒</td><td>{cap.interval_seconds} 秒</td><td>{groups(cap.groups)}</td></tr>
      {observe&&<tr><th>原配置</th><td>{row.applied.max_idle}</td><td>{row.applied.idle_seconds} 秒</td><td>{row.applied.interval_seconds} 秒</td><td>{groups(row.applied.groups)}</td></tr>}
      </tbody></table></div>
    <small>{observe?"仅观测，未调整资源上限。":"只处理已保存的空闲会话，在途读取继续完成。"}实际并行额度还受原有准入策略限制。累计采样异常 {errors} 次。</small>
  </section>;
}

function ResourceSummary({stats}:{stats:ResourceLifecycle}){
  const {policy,history,totals}=stats;
  const memory=stats.memory?.history;
  const activeLimits=memory?.[memory.length-1]?.applied??policy;
  const latest=history[history.length-1];
  const mode=policy.mode==="observe"?"仅观测":"自动回收";
  const header=<div className="rs-split"><h2>内存生命周期与资源泄漏检测</h2>
    <b className="rs-badge">当前进程 · {mode}</b></div>;
  const errors=totals.close_errors+totals.sweep_errors;
  if(!latest)return <section className="rs-box">{header}
    <small>{errors?"采样异常，请查看服务日志":"等待首次资源采样"}</small></section>;
  const warnings=[
    [latest.long_busy,"长时间未提交"],[latest.unpaired,"Agent 与写入凭据不匹配"],
    [latest.retained,"移出缓存后仍被引用"],[latest.stalled_queues,"订阅队列未消费"],
    [latest.long_tasks,"广播任务未结束"],
  ] as const;
  const active=warnings.filter(([count])=>count>0);
  const peak=Math.max(...history.map(row=>row.agents));
  const time=(stamp:number)=>new Date(stamp*1000).toLocaleTimeString(gxPreferences().locale,{hour12:false});
  return <section className="rs-box rl-resources">
    {header}
    <div className="rl-readings">
      <span>缓存 Agent<b>{latest.agents}</b>未提交 {latest.busy}</span>
      <span>已保存 / 空闲上限<b>{latest.idle} / {activeLimits.max_idle}</b>过期时间 {activeLimits.idle_seconds} 秒</span>
      <span>本批候选 · 最多 64<b>{latest.candidates}</b>回收前统计</span>
      <span>累计移出缓存<b>{totals.ttl+totals.capacity}</b>过期 {totals.ttl}　容量 {totals.capacity}</span>
    </div>
    <div className="rl-axis"><b>缓存 Agent · 最近 {history.length} 次采样</b><span>峰值 {peak}</span></div>
    <div className="rl-resource-bars" role="img" aria-label={"缓存 Agent 数量趋势，当前 "+latest.agents}>
      {history.map((row,i)=><i key={i} style={{height:row.agents/Math.max(1,peak)*100+"%"}}
        title={time(row.sampled_at)+" · "+row.agents+" 个 Agent"}/>)}
    </div>
    <div className="rl-axis"><span>{time(history[0].sampled_at)}</span><span>{time(latest.sampled_at)}</span></div>
    <div className={"rl-resource-signals"+(active.length?" warning":"")}>
      <strong>{active.length?"疑似滞留，建议排查":"当前采样未见异常滞留"}</strong>
      {active.map(([count,name])=><span key={name}>{name} <b>{count}</b></span>)}
    </div>
    <small>滞留阈值 {policy.stale_seconds} 秒。长请求或延迟回收也会触发提示。系统不会强制中断请求或订阅。</small>
    <div className="rl-table"><table>
      <thead><tr>{["写入凭据","会话锁","偏好标记","事件订阅","排队事件","在途广播"].map(h=><th key={h}>{h}</th>)}</tr></thead>
      <tbody><tr>{[latest.claims,latest.locks,latest.preferences,latest.subscriptions,latest.queued,latest.pending]
        .map((n,i)=><td key={i}>{n}</td>)}</tr></tbody>
    </table></div>
    <small className={errors+latest.broadcast_errors?"rl-hold":""}>累计异常　客户端关闭 {totals.close_errors}　资源扫描 {totals.sweep_errors}　广播任务 {latest.broadcast_errors}</small>
  </section>;
}

export const driftNames:Record<string,string>={
  baseline:"建立基线",collecting:"采集对照窗口",stable:"可比指标稳定",insufficient:"同组样本不足",
  watch:"首次超限",alert:"已确认",recovering:"恢复观察",unknown:"缺少数据",stale:"观测已过期",
  mix:"流量构成差异",p95_ms:"成功回合 P95",mean_tokens:"平均 Token",error_rate:"错误率",
  degraded_rate:"降级率",serial_rate:"串行回退率",limited_rate:"内存限流率",
};
const cohorts:Record<string,string>={...profiles,lookup:"单品查询",catalog:"商品推荐",comparison:"商品对比",
  cross_border:"跨境询价",multi_task:"多任务",general:"通用",protected:"受保护",busy:"繁忙",
  low:"低负载",none:"未分策略",all:"全部回合"};
const groupName=(group:string)=>group.split("/").map(k=>cohorts[k]??"未分组").join(" · ");
const driftValue=(metric:string,n:number|null)=>n==null?"未知":metric==="p95_ms"?ms(Math.round(n*10)/10)
  :metric==="mean_tokens"?n.toFixed(1):(n*100).toFixed(1)+"%";

function DriftPanel({data}:{data:PolicyDrift}){
  const {status,latest,baseline,active,counts,history}=data;
  const stale=status==="stale";
  const rows=[...active,...(stale?[]:latest?.signals.filter(s=>s.state==="watch")??[])];
  const groups=Object.entries(latest?.groups??{}).sort((a,b)=>b[1].count-a[1].count);
  return <section className="rs-box rl-resources rl-drift" aria-label="策略漂移">
    <div className="rs-split"><h2>策略漂移</h2><strong data-state={status}>{driftNames[status]}</strong></div>
    <div className="rl-readings">
      <span>{baseline?"下一窗口":"基线采样"}<b>{data.pending} / {data.window}</b></span>
      <span>同组覆盖<b>{latest&&!stale?driftValue("mix",latest.matched/data.window):"—"}</b></span>
      <span>流量构成差异<b>{latest&&!stale?driftValue("mix",latest.mix):"—"}</b></span>
      <span>未解除告警<b>{active.length}</b></span>
    </div>
    {!baseline&&<small>首个成功率达到 80% 的完整窗口将作为本进程基线。已跳过 {counts.rejected_baselines??0} 个窗口。</small>}
    {stale&&<small className="rl-hold">已超过 {data.max_age_seconds} 秒没有完整窗口。历史告警保留，等待新数据复核。</small>}
    {latest&&!stale&&latest.matched<data.window&&<small className="rl-hold">有 {data.window-latest.matched} 个回合缺少足量同组对照，仅参与流量构成分析。</small>}
    {history.length>0&&<>
      <small>最近 {history.length} 个窗口的流量构成差异，虚线为 25% 提醒线</small>
      <div className="rl-drift-bars" role="img" aria-label={history.map(h=>"窗口 "+h.window+" 差异 "+driftValue("mix",h.mix)).join("，")}>
        {history.map(h=><i key={h.window} style={{height:Math.max(3,h.mix*100)+"%"}} data-shift={h.mix>=.25}
          title={"窗口 "+h.window+" · "+driftValue("mix",h.mix)+" · 未解除 "+h.alerts+" 项"}/>)}
      </div>
    </>}
    {rows.length>0&&<div className="rl-table"><table>
      <thead><tr><th>可比组</th><th>指标</th><th>基线</th><th>本窗</th><th>触发值</th><th>状态</th></tr></thead>
      <tbody>{rows.map(r=><tr key={r.group+"/"+r.metric}><td>{groupName(r.group)}</td><td>{driftNames[r.metric]}</td>
        {[r.before,r.after,r.threshold].map((n,i)=><td key={i}>{driftValue(r.metric,n)}</td>)}
        <td data-state={r.state}>{driftNames[r.state]}</td></tr>)}</tbody>
    </table></div>}
    {latest&&!stale&&<details><summary>核对最近完整窗口的分组数据</summary>
      <div className="rl-table"><table><thead><tr><th>任务 · 负载 · 策略</th><th>基线 / 本窗</th><th>成功 P95</th>
        <th>平均 Token</th><th>错误率</th><th>降级率</th><th>串行回退</th><th>内存限流</th></tr></thead>
        <tbody>{groups.map(([key,g])=><tr key={key}><td>{groupName(key)}</td><td>{baseline?.groups[key]?.count??0} / {g.count}</td>
          {(["p95_ms","mean_tokens","error_rate","degraded_rate","serial_rate","limited_rate"] as const).map(metric=>
            <td key={metric}>{driftValue(metric,g[metric])}</td>)}</tr>)}</tbody>
      </table></div>
      <small>两窗同组各至少 {data.minimum} 个回合。成功样本少于 8 个时不计算 P95 和平均 Token。用量或执行决策不完整时，相应指标显示未知。</small>
    </details>}
    <small>本进程累计比较 {counts.windows??0} 窗，确认 {counts.alarms??0} 项，恢复 {counts.recoveries??0} 项，过期 {counts.expired??0} 个回合。</small>
    <small>同组同指标连续两窗超限或恢复才改变告警。流量变化单独提示，需复核原因。此处只观测，不切换策略。</small>
  </section>;
}

export const phases={armed:"等待漂移",training:"正在训练",waiting:"等待指标恢复",shadow:"影子观察",blocked:"已拦截",rolled_back:"已回滚"};
const retrainReasons:Record<string,string>={...blocks,
  regression:"再次出现同组退化",coverage:"触发组样本或指标缺失",pressure:"内存紧急或采样缺失",
  manual:"运维手动撤回",shutdown:"服务停止",stale:"观测过期",timeout:"超过四个比较窗口",
  mismatch:"执行来源或运行配置不匹配",fingerprint:"账本指纹不匹配",unavailable:"账本不可用",
  invalid:"训练或证据校验失败",no_candidate:"部分分组缺少合格候选",overlap:"训练证据与历史重复",
  previous:"未通过上一版建议的对照",exhausted:"待用账本已耗尽",claimed:"账本已由其他进程领取",
};
const describeReasons=(codes:string[])=>codes.map(k=>retrainReasons[k]??"未通过检查").join("、");

function RetrainPanel({data,refresh}:{data:PolicyRetraining;refresh:()=>void}){
  const [confirm,ask]=useState(false);
  const [busy,pending]=useState(false);
  const [message,fail]=useState("");
  const baseline=data.baseline?.slice(0,10)??"原控制器";
  const active=data.phase==="shadow";
  const submit=async()=>{
    if(busy||!data.ticket)return;
    pending(true);
    try{
      await rollbackShadow(data.ticket);
      refresh();
    }catch(e){
      fail(e instanceof Error?e.message:"提交未确认，请刷新后核对。");
      pending(false);
      ask(false);
    }
  };
  const recent=data.events.slice(-5);
  return <section className="rs-box rl-resources rl-retrain" aria-label="策略再学习与回滚">
    <div className="rs-split"><h2>策略再学习与安全回滚</h2>
      <span className={"rs-badge"+(["blocked","rolled_back"].includes(data.phase)?" warn":"")}>{phases[data.phase]}</span></div>
    <div className="rl-readings">
      <span>再学习次数<b>{data.runs}</b></span><span>已回滚<b>{data.rollbacks}</b></span>
      <span>回滚参照<b title={data.baseline??""}>{baseline}</b></span>
      <span>最近候选<b title={data.study??""}>{data.study?.slice(0,10)??"—"}</b></span>
    </div>
    {recent.length>0&&<ol aria-label="最近五次状态变化">{recent.map((event,i)=>
      <li key={i} data-phase={event.phase}>
        <b>{phases[event.phase]}</b><span>第 {event.run} 次 · {new Date(event.at*1000).toLocaleTimeString(gxPreferences().locale,{hour12:false,timeZone:"Asia/Shanghai"})}</span>
      </li>)}</ol>}
    {data.signals.length>0&&<small>最近触发项　{data.signals.map(s=>groupName(s.group)+" / "+driftNames[s.metric]).join("，")}</small>}
    {data.reasons.length>0&&<div className="rl-resource-signals warning">{describeReasons(data.reasons)}</div>}
    <small>{data.execution==="synthetic"?"合成演练 · ":""}仅替换本进程的影子建议。线上额度仍由原控制器管理，未发布。</small>
    {data.events.length>0&&<details><summary>查看版本与事件记录</summary>
      <small>最近冻结选择　{data.frozen??"暂无"}</small>
      <div className="rl-table"><table><thead><tr><th>轮次</th><th>状态</th><th>账本指纹</th><th>原因</th></tr></thead>
        <tbody>{data.events.slice().reverse().map((e,i)=><tr key={i}><td>{e.run}</td><td>{phases[e.phase]}</td>
          <td title={e.study??""}>{e.study?.slice(0,12)??"—"}</td><td>{describeReasons(e.reasons)||"—"}</td></tr>)}</tbody>
      </table></div></details>}
    {active&&data.ticket&&!message&&<div className="rl-revert">
      {confirm?<><span>撤回本版影子建议，恢复到 {baseline}？</span>
        <button disabled={busy} onClick={()=>ask(false)}>取消</button>
        <button disabled={busy} onClick={submit}>{busy?"正在撤回…":"确认回滚"}</button></>
        :<button onClick={()=>ask(true)}>撤回影子建议</button>}
    </div>}
    {message&&<p role="alert">{message}</p>}
  </section>;
}

const canarySteps=[500,1000,2500,5000];
export const stageLabel={draft:"等待启动",running:"分流中",paused:"暂停分流",rolled_back:"已回滚"};
const commands={start:"启动 5% 灰度",advance:"扩大流量",pause:"暂停分流",resume:"恢复分流",rollback:"回滚至对照组"};
const canaryNotes:Record<string,string>={...commands,created:"已登记",pressure:"内存压力或采样缺失",expired:"超过阶段时限",
  candidate_error:"候选组请求失败",usage_unknown:"Token 用量不完整",settlement_failed:"结算失败",imbalance:"买家分流比例异常",
  pending:"仍有请求未结算",unknown:"成功样本或用量不足",no_effect:"尚无候选限流记录",insufficient:"每组需至少 20 位有效买家",
  safety:"输出安全审核告警",cancelled:"取消率升高",p95_ms:"成功 P95 上升",error_rate:"错误率升高",degraded_rate:"降级率升高",
  mean_tokens:"平均 Token 增加",limit:"达到阶段回合上限",drift:"策略漂移或观测过期",
  direction_conflict:"原始差值与调整后方向不一致，保持现状并人工复核",
  futile:"剩余回合不足以满足最低人数，建议停止采样",budget_exceeded:"回放超过预定预算，停止推断",
  invalid_group:"同一买家出现跨组记录",resolution:"置换精度不足，不能判定显著性",
  interim_skipped:"期中单组人数不足，等待终检",continue_sampling:"期中未越界，继续收集终检样本",collecting:"首曝样本尚未收齐",unreachable:"本版无法满足最低样本要求",untreated:"首曝样本中未触发候选限流",
  inconclusive:"未检出显著差异，仍可能存在小幅改善",better:"按时成功率显著提高，需人工复核",
  below_target:"差异不显著，近似区间上限低于目标增幅",uncertain:"精确检验显著，但差值区间仍覆盖零",
  marginal:"差异显著，实际增幅未达到扩流建议门槛",
  worse:"按时成功率显著下降",ceiling:"按时成功率显著提高，已达灰度上限"};
const canaryText=(code:string)=>canaryNotes[code]??"需复核";
const asPercent=(n:number|null)=>n===null?"未知":(n*100).toFixed(1)+"%";

export const adviceLabels={observe:"继续观察",hold:"保持现状",advance:"建议扩流",rollback:"建议回滚"};
const points=(n:number)=>(n>0?"+":"")+(100*n).toFixed(2);
const pp=(n:number)=>Number((n*100).toFixed(2))+" 个百分点";

function BudgetWhatIf({goal,budget}:{goal:number;budget:number}){
  const [rate,setRate]=useState(50);
  const turns=Math.ceil(goal/(.95*(rate/100)));
  return <details className="rl-budget">
    <summary>试算不同重复率下的采样回合</summary>
    <label>假设新买家占比 {rate}%
      <input type="range" aria-label="试算新买家占比" min={5} max={100} step={5}
        value={rate} onChange={event=>setRate(Number(event.target.value))}/>
    </label>
    <output>约需 {turns} 回合，{turns>budget?`超过预算 ${turns-budget} 回合`:"未超过预算"}。</output>
    <small>按假设到达率的 95% 估算，仅供本地试算，不改变检验或分流。</small>
  </details>;
}

function InferencePanel({analysis}:{analysis:CanaryInference}){
  const {plan,used,result,decision,reasons,remaining,turns_left}=analysis;
  const weighted=plan.method==="fisher_weighted";
  const cluster=plan.method==="buyer_permutation";
  const study=cluster||plan.method==="fisher_balanced";
  const adaptive=study||weighted;
  const proposal=plan.balanced_plan;
  const preview=plan.fixed_preview;
  const small=plan.small_traffic;
  const mean=plan.metric==="buyer_mean";
  const sequential=adaptive||plan.method==="fisher_sequential";
  const supported=sequential||plan.method==="fisher_equal_tail";
  const stopped=sequential&&analysis.history?.length===1&&result?.significant;
  const ready=adaptive?plan.refit_unique!=null:plan.pilot_unique!=null;
  const confidence=100*(1-(result?.alpha??plan.alpha));
  const confidenceText=confidence>=99.9995?">99.999":confidence.toFixed(3);
  const target=plan.targets?.find(t=>t.effect===plan.target);
  return <div className={"rl-inference "+decision} role="group" aria-label={mean?"买家平均按时成功率分析":"首曝按时成功率分析"}>
    <div className="rs-split"><strong>{adviceLabels[decision]}</strong><span>{study?"离线新设计":"自动分析"} · 仅供人工决策</span></div>
    <small>{reasons.map(r=>cluster&&r==="interim_skipped"?"期中未执行，等待终检":cluster&&r==="collecting"?"买家样本尚未收齐":cluster&&r==="untreated"?"样本中未触发候选限流":cluster&&r==="uncertain"?"调整后的区间或原始方向尚不支持扩流":canaryText(r)).join(" · ")}</small>
    <div className="rl-samples">{(["A","B"] as const).map(arm=><div key={arm}>
      <div className="rs-split"><span>{arm} 组{cluster?"独立":"首曝"}买家</span><b>{used[arm]}{adaptive?" 人（预计 ":" / "}{plan.required[arm]}{adaptive?" 人）":""}</b></div>
      <progress aria-label={arm+(cluster?" 组独立买家":" 组首曝买家")} value={Math.min(used[arm],plan.required[arm])} max={plan.required[arm]}/>
    </div>)}</div>
    {adaptive&&!result&&analysis.buyers_left!==undefined&&analysis.deadline_left!==undefined&&
      <small>{analysis.deadline_left===0||analysis.buyers_left===0?"已到终检节点。":
        small?`再分配 ${analysis.deadline_left} 回合到达终检。`:
        `距终检还差 ${analysis.buyers_left} 位不同买家，或再分配 ${analysis.deadline_left} 回合，以先到者为准。`}分组人数仅为预测。</small>}
    {remaining&&turns_left!==undefined&&!stopped&&<small>距离{sequential?(ready?"终检":"预计终检"):"固定样本"}还差 A 组 {remaining.A} 人、B 组 {remaining.B} 人。本版剩余 {turns_left} 回合额度。</small>}
    {sequential&&plan.looks&&<div className="rl-looks" role="group" aria-label="序贯检验进度">
      <div className="rs-split"><b>两次序贯检验</b><span>本档第 {plan.attempt} 次运行</span></div>
      {small?<small>按固定回合查看，只用历史到达率预测人数，不延长终检期限。</small>:adaptive?<small>{ready?`前 ${plan.refit_turns} 回合有 ${plan.refit_unique} 位不同买家，触发条件已冻结。`:
        plan.pilot_unique!=null?`前 ${plan.pilot_turns} 回合有 ${plan.pilot_unique} 位不同买家，将在第 ${plan.refit_turns} 回合复估。`:
        `第 ${plan.pilot_turns} 回合初估，第 ${plan.refit_turns} 回合复估。${cluster?"每位买家等权。":"只统计每位买家的首次曝光。"}`}</small>:
      <small>{ready?`前 ${plan.pilot_turns} 回合有 ${plan.pilot_unique} 位买家，样本计划已冻结。`:
        `前 ${plan.pilot_turns} 回合收齐后，按去重率调整一次样本计划。`}</small>}
      {plan.looks.map((look,index)=>{
        const point=analysis.history?.[index];
        const label=point?.resolution?"置换精度不足，已跳过":point?.skipped?"人数不足，已跳过":point?(point.significant?"达到边界":"未达边界"):stopped?"已停止":ready?"未检验":"暂定";
        return <div className="rl-checkpoint" key={index}>
          <b>{index?"终检":"期中"}</b>
          {adaptive?<span>{!small&&<>{look.buyers} 人或 </>}{look.turns} 回合
            {point?.required&&<>　实测 A {point.required.A} / B {point.required.B}</>}
            <small>改善 α {look.gain_alpha?.toPrecision(3)}　退化 α {look.loss_alpha?.toPrecision(3)}　合计 {look.alpha.toPrecision(3)}</small></span>:
            <span>A {look.required.A} / B {look.required.B}　α {look.alpha.toPrecision(3)}</span>}
          <span>{point?.p_value!==undefined&&<>{weighted?"加权 ":""}p {point.p_value<=1e-300?"≤ 1e−300":point.p_value.toPrecision(4)}　</>}{label}</span>
        </div>;
      })}
      {stopped&&<small>期中已达到边界，统计结论锁定。后续仍监测安全风险，不自动改变流量。</small>}
    </div>}
    {result?<div className="rl-estimate">
      <strong>{cluster&&plan.cuped&&result.coefficient!==0?"CUPED 调整后 ":""}B − A　{points(result.difference)} 个百分点</strong>
      {cluster&&<small>买家等权 · 每人最多 {plan.repeat_cap} 次 · 纳入 {result.exposures} 次曝光 · 实验前记录覆盖 {result.covered} 人</small>}
      {small&&cluster&&plan.cuped&&result.coefficient!=null&&<small>
        {result.coefficient===0?"历史标记信号不足，本次未调整。":`盲态估计系数 ${result.coefficient.toFixed(3)}，缺少标记的买家保留原值。`}
      </small>}
      <small>{mean?"未调整买家平均":cluster?"未调整首曝":""}按时成功率　A {asPercent(result.A)}　B {asPercent(result.B)}　·　{result.significant?"差异显著":"差异不显著"}</small>
      <small>{confidenceText}% {supported?"近似":""}置信区间 [{points(result.low)}, {points(result.high)}] 个百分点
       　·　{supported&&result.p_value!==undefined?<span>{cluster?"买家置换 "+result.permutations+" 次 · ":weighted?"Fisher 加权":"Fisher "}双侧 p 值 {result.p_value<=1e-300?"≤ 1e−300":result.p_value.toPrecision(4)}</span>:
          <>双侧 p 值上界 {result.p_upper.toPrecision(3)}</>}</small>
    </div>:<small>本次未出具显著性结论。</small>}
    {preview&&<section className="rl-power rl-fixed" aria-label="固定预算小流量规划">
      <div className="rs-split"><b>{small?"小流量优先 · 离线回放":"新实验试算 · 小流量优先"}</b>
        <span>上限 {preview.turns.toLocaleString("en-US")} 回合</span></div>
      <div className="rl-fixed-numbers">
        <div>预计不同买家 <b>A {preview.A} / B {preview.B}</b></div>
        <div>双向合计 α <b>{preview.alpha.toPrecision(3)}</b></div>
        <div>首曝最小可检测差异 <b>{preview.mde==null?"人数不足":pp(preview.mde)}</b></div>
      </div>
      <small>按 {asPercent(plan.power)} 目标功效估算，{preview.fits?"预计可覆盖":"预计难以覆盖"} ±{pp(preview.target)}。
        改善和退化等分预算，小流量档优先会降低均分档的检出率。</small>
      {!small&&<small>仅供新实验预先选择，不改变本次检验。</small>}
    </section>}
    {proposal&&!small&&<section className="rl-power" aria-label="双向样本预算">
      <div className="rs-split"><b>{study?"离线双向设计":"新实验预算预估"} · ±5 个百分点</b>
        <span>{proposal.fits?"预算内可规划":"预算不足"}</span></div>
      <small>按新买家占比 {asPercent(proposal.rate)} 估算，目标 {proposal.buyers} 位不同买家，
        {proposal.estimated_turns==null?"近窗无新增买家，无法估算回合数":`预计需要 ${proposal.estimated_turns} 回合`}。预算 {proposal.budget} 回合。</small>
      <small>改善与退化等分显著性预算。{study?"按首次曝光的二项模型规划，实际功效需复核。":"只用于新实验规划，当前样本上限与决策规则保持不变。"}</small>
      <BudgetWhatIf goal={proposal.buyers} budget={proposal.budget}/>
    </section>}
    {supported&&target&&<div className="rl-power">
      <div className="rs-split"><b>{cluster?"首曝参考 · ":""}预计最小可检测差异　{pp(plan.mde)}</b><span>目标功效 {asPercent(plan.power)}</span></div>
      <small>检出 {pp(target.effect)}的提升预计需要 {target.required.A+target.required.B} 位买家，
        {cluster?"买家置换检验的功效需单独模拟。":target.fits?"本版计划可覆盖。":"超出本版计划。未检出差异不能证明没有收益。"}</small>
      <details><summary>查看不同增幅所需的买家数</summary>
        <div className="rl-table"><table aria-label="样本量规划"><thead><tr><th>目标增幅</th><th>A 组</th><th>B 组</th><th>本版样本</th></tr></thead>
          <tbody>{plan.targets?.map(t=><tr key={t.effect}><th>{pp(t.effect)}</th><td>{t.required.A}</td><td>{t.required.B}</td>
            <td>{t.fits?"可覆盖":"不足"}</td></tr>)}</tbody></table></div>
        {plan.unique_fraction!==undefined&&<small>按独立买家占回合数的 {asPercent(plan.unique_fraction)} 预留重复和分流波动空间。样本数采用带连续性校正的正态近似，实际功效取决于基准成功率。</small>}
      </details>
    </div>}
    <details><summary>检验设计与适用范围</summary>
      <small>{small?"期中和终检均按固定回合截取，":adaptive?"按总买家数或回合数先到的节点截取，按实际分组人数检验，":"每组按分配顺序截取固定人数，"}{mean?"每位买家最多取前三次曝光。":"每位买家只看首次曝光。"}仅成功且耗时低于 {plan.slow_ms} ms 计为按时成功，取消、错误、降级均计为未达标。</small>
      {cluster?<small>按整名买家置换分组，双侧检验含并列。区间按买家间方差近似。
        {plan.cuped?small?"按合并样本估计实验前标记的系数，不使用分组信息。":"实验前按时成功标记使用固定系数 0.5，缺失时不调整。":"未使用实验前协变量。"}调整后显著改善还需原始差值为正、区间下限大于零且增幅至少 2 个百分点才考虑扩流。</small>:
      supported?<small>使用{weighted?"加权":"等尾"}双侧 Fisher 精确检验判断显著性，Newcombe 近似区间展示差值。显著下降建议回滚。
        {plan.min_gain!==undefined&&<>显著提高且区间下限大于零、实测增幅至少 {pp(plan.min_gain)}，才考虑建议扩流。</>}</small>:
        <small>按独立买家假设使用 Hoeffding 界。目标检出差异 {pp(plan.mde)}，设计功效 {asPercent(plan.power)}。</small>}
      {weighted&&<small>预先分配改善与退化方向的误报预算，加权 p 值与当次合计 α 比较。提高改善方向的灵敏度可能降低退化检出率，安全熔断独立生效。期中越界后不再终检。</small>}
      {sequential&&!adaptive&&<small>按先导回合的去重率规划，取值限于 50% 至 90%。每次只检验预定的首曝样本，首次达到边界即停止检验。p 值和区间按当次 α 解读，样本量按终检规划。高重复率可能降低功效。</small>}
      <small>{plan.max_age_s==null?"离线预算":`每版最多 ${plan.max_age_s/3600} 小时或`} {plan.max_turns} 回合。实验总显著性水平 {asPercent(plan.family_alpha)}，本版 α 为 {plan.alpha.toPrecision(4)}。刷新复用同一批样本。其他指标仅用于风险监控。</small>
    </details>
  </div>;
}

export function CanaryPanel({data,refresh}:{data:CanaryReport;refresh:()=>void}){
  const [action,choose]=useState<CanaryAction|null>(null);
  const [busy,setBusy]=useState(false);
  const [message,notify]=useState("");
  const {phase,stats,revision,target}=data;
  const next=canarySteps.find(n=>n>data.bps);
  const issues=[...stats.trips,...stats.blocked];
  const current=phase==="running";
  const allowed:CanaryAction[]=phase==="draft"?["start"]:phase==="paused"?["resume","rollback"]:
    current?(next?["advance","pause","rollback"]:["pause","rollback"]):[];
  const labelFor=(key:CanaryAction)=>key==="advance"&&next?"扩大至 "+next/100+"%":
    key==="resume"?"恢复至 "+target/100+"%":commands[key];
  const submit=async()=>{
    if(!action||busy)return;
    setBusy(true);
    try{
      await changeCanary(data,action);
      refresh();
    }catch(e){
      notify(e instanceof Error?e.message:"操作未确认，请刷新核对。");
      choose(null);
      setBusy(false);
    }
  };
  return <section className="rs-box rl-canary" aria-label="策略灰度与在线 A/B 实验">
    <div className="rs-split"><h2>策略灰度与在线 A/B 实验</h2>
      <span className={"rs-badge"+(current?"":" warn")}>{stageLabel[phase]}</span></div>
    <small>{data.experiment}　·　版本 {revision}　·　{resourceContexts[data.context]}　·　仅收紧只读并行额度</small>
    <ol className="rl-ramp" aria-label="灰度阶段">{canarySteps.map(n=>
      <li key={n} className={current&&n===target?"now":n<target?"past":""}
        aria-current={current&&n===target?"step":undefined}>{n/100}%</li>)}</ol>
    <div className="rl-readings">
      <span>当前候选流量<b>{data.bps/100}%</b></span>
      <span>实际买家占比<b>{asPercent(stats.actual)}</b></span>
      <span>有效买家 A / B<b>{stats.A.valid_buyers} / {stats.B.valid_buyers}</b></span>
      <span>候选限流回合<b>{stats.B.limited}</b></span>
    </div>
    {stats.actual!==null&&<div className="rl-split-bar" role="img" aria-label={"实验组买家占比 "+asPercent(stats.actual)}>
      <i style={{width:100*stats.actual+"%"}}/></div>}
    {!current&&phase!=="draft"&&<small>已停止新分流。下方为版本 {data.measured_revision} 的统计，当时目标为 {target/100}%。</small>}
    <div className="rl-table"><table><thead><tr><th>分组</th><th>成功 / 有效回合</th><th>成功 P95</th><th>平均 Token</th>
      <th>错误率</th><th>降级率</th><th>取消</th><th>待结算</th></tr></thead>
      <tbody>{([stats.A,stats.B]).map((g,i)=><tr key={i}><th>{i?"B 实验组":"A 对照组"}</th>
        <td>{g.success} / {g.completed}</td><td>{ms(g.p95_ms==null?null:Math.round(g.p95_ms))}</td>
        <td>{g.mean_tokens?.toFixed(1)??"未知"}</td><td>{asPercent(g.error_rate)}</td><td>{asPercent(g.degraded_rate)}</td>
        <td>{g.cancelled}</td><td>{g.pending}</td></tr>)}</tbody></table></div>
    {data.failed&&<p role="alert">本实例灰度存储异常，已停止分配。请排查后再操作。</p>}
    <div className={"rl-resource-signals"+(data.failed||phase==="rolled_back"||(current&&issues.length)?" warning":"")}>
      {current?(issues.length?issues.map(canaryText).join(" · "):next?"当前未触发扩流风险门禁":"已达灰度上限，保留对照组"):canaryText(data.reason)}
    </div>
    {!data.failed&&data.inference&&<InferencePanel analysis={data.inference}/>}
    <small>按买家固定分桶，每次扩流或恢复独立计量。统计用于风险控制，不能单独证明收益。</small>
    <details><summary>查看版本与操作记录</summary>
      <small>策略与证据指纹　{data.contract}</small>
      {data.events.map(e=><small key={e.revision}>v{e.revision}　{new Date(e.changed*1000).toLocaleString(gxPreferences().locale,{timeZone:"Asia/Shanghai"})}　{canaryText(e.reason)}　{e.phase==="running"?e.bps/100:0}%</small>)}
    </details>
    {message&&<p role="alert">{message}</p>}
    <div className="rl-actions">
      {!action&&<button onClick={refresh}>刷新实验</button>}
      {!action&&!message&&data.can_operate&&allowed.map(key=><button key={key} data-action={key}
        disabled={(key==="advance"&&issues.length>0)||(key==="resume"&&(stats.trips.length>0||stats.blocked.includes("pending")))||
          (data.failed&&key!=="pause"&&key!=="rollback")} onClick={()=>choose(key)}>{labelFor(key)}</button>)}
      {action&&<><span>对 {data.experiment} 的版本 {revision} 执行「{labelFor(action)}」？{action==="rollback"?"当前实验将结束。":""}</span>
        {action==="advance"&&data.inference&&data.inference.decision!=="advance"&&
          <span role="alert">当前分析为「{adviceLabels[data.inference.decision]}」，扩流将结束本版观察。</span>}
        <button disabled={busy} onClick={()=>choose(null)}>取消</button>
        <button disabled={busy} data-action="confirm" onClick={submit}>{busy?"提交中…":"确认操作"}</button></>}
    </div>
  </section>;
}

const channelLabels = {web:"网页选购",queue:"队列任务",automation:"买家自动化"};
const deliveryReasons:Record<string,string> = {
  network:"网络", model:"模型响应", retrieval:"商品检索", capacity:"上下文容量", timeout:"超时",
  interrupted:"中断", cancelled:"取消", version:"版本", execution:"执行", partial:"部分完成",
  preflight:"启动检查", overlap:"任务重叠",
};
export function DeliveryPanel({data}:{data:NonNullable<TurnLatency["delivery"]>}){
  if ("error" in data) return <section className="rs-box"><h2>执行与恢复</h2><p role="alert">共享运行日志暂不可用，当前统计未知。</p></section>;
  return <section className="rs-box">
    <h2>执行与恢复</h2>
    <p>共享日志最近 {data.capacity.toLocaleString()} 条记录。各项耗时显示 P95，空白指标显示为「—」。</p>
    <div className="rl-table"><table><thead><tr>
      <th>入口</th><th>执行中</th><th>成功 / 已结束</th><th>等待确认</th><th>启动等待</th>
      <th>首个结果</th><th>全部耗时</th><th>成功耗时</th><th>失败耗时</th><th>恢复读取</th><th>重投任务</th>
    </tr></thead><tbody>
    {(Object.keys(channelLabels) as (keyof typeof channelLabels)[]).map(key=>{
      const c=data.channels[key];
      return <tr key={key}><td>{channelLabels[key]}</td><td>{c.active}</td><td>{c.success.count} / {c.all.count}</td>
        <td>{c.outcomes.waiting??0}</td><td>{ms(c.all.wait_p95_ms)}</td><td>{ms(c.all.first_p95_ms)}</td>
        <td>{ms(c.all.p95_ms)}</td><td>{ms(c.success.p95_ms)}</td><td>{ms(c.failed.p95_ms)}</td>
        <td>{c.reconnects} 次 · {ms(c.resume_p95_ms)}</td><td>{c.redelivered}</td></tr>;
    })}</tbody></table></div>
    <small>首个结果包括目录结果、确认卡、表单或最终回答。恢复读取按每个运行最后一次日志请求计时。等待人工处理单独标记。</small>
    {Object.entries(data.channels).map(([key,c])=>Object.keys(c.faults).length>0 &&
      <p key={key}>{channelLabels[key as keyof typeof channelLabels]}　{Object.entries(c.faults).map(([k,n])=>(deliveryReasons[k]??"其他")+" "+n).join(" · ")}</p>)}
    <details><summary>最近执行的关联摘要</summary>
      {data.recent.map(r=><p key={r.ref}><code>{r.ref}</code> · {channelLabels[r.channel as keyof typeof channelLabels]} · {r.outcome} · 第 {r.attempt} 次 · 恢复 {r.reconnects} 次</p>)}
    </details>
  </section>;
}

export default function RsiLatency(){
  const [report,setReport]=useState<TurnLatency|null>(null);
  const [revision,reload]=useState(0);
  const [index,select]=useState(0);
  const [error,fail]=useState("");
  useEffect(()=>{
    const controller=new AbortController();
    requestLatency(controller.signal).then(result=>{
      if(!controller.signal.aborted)setReport(result);
    }).catch(e=>{if(!controller.signal.aborted)fail(e instanceof Error?e.message:"读取延迟指标失败");});
    return ()=>controller.abort();
  },[revision]);
  if(error)return <div className="rs-box rs-empty" role="alert">{error}</div>;
  if(!report)return <div className="rs-box rs-empty" role="status">正在读取业务回合耗时…</div>;
  const cp=report.critical_path;
  const turn=cp.traces[index];
  const load=report.parallel_load && <><ParallelStatus load={report.parallel_load}/><PolicyLearning load={report.parallel_load}/></>;
  const gc=report.gc_pressure&&<GcSummary stats={report.gc_pressure}/>;
  const resources=<>
    {report.delivery&&<DeliveryPanel data={report.delivery}/>}
    {report.canary&&("error" in report.canary?<section className="rs-box"><h2>策略灰度与在线 A/B 实验</h2>
      <p role="alert">{report.canary.error==="blocked"?"发布证据或运行配置未通过，沿用原控制器。":"灰度存储不可用，当前实验状态未知。"}</p></section>:
      <CanaryPanel data={report.canary} refresh={()=>{setReport(null);select(0);reload(n=>n+1);}}/>)}
    {report.policy_drift&&<DriftPanel data={report.policy_drift}/>}
    {report.resource_lifecycle?.memory?.retraining&&<RetrainPanel data={report.resource_lifecycle.memory.retraining}
      refresh={()=>{setReport(null);select(0);reload(n=>n+1);}}/>}
    {report.resource_lifecycle&&<>
    {report.resource_lifecycle.memory&&<MemoryPanel stats={report.resource_lifecycle.memory}/>}
    {report.resource_lifecycle.memory?.learning&&<ResourceLearning memory={report.resource_lifecycle.memory}/>}
    <ResourceSummary stats={report.resource_lifecycle}/>
    </>}
  </>;
  if(!turn)return <div className="rs-latency">{resources}{gc}{load}<div className="rs-box rs-empty">当前进程暂无回合耗时。请在服务端开启时间预算观测，完成导购请求后刷新。</div></div>;
  const stages=Object.entries(turn.stage_ms).sort((a,b)=>b[1]-a[1]);
  return <div className="rs-latency">
    <div className="rl-stats">
      {[["成功回合 P95",ms(report.success.p95_ms)],["全部回合 P95",ms(report.all.p95_ms)],
        ["慢回合 / 观测总数",report.slow_count+" / "+cp.count],["路径不完整",cp.incomplete]].map(([name,value])=>
          <div className="rs-box" key={name}><small>{name}</small><strong>{value}</strong></div>)}
    </div>
    {resources}
    {gc}
    {report.loop_health&&<LoopSummary stats={report.loop_health}/>}
    <section className="rs-box">
      <div className="rs-split"><h2>业务回合关键路径</h2>
        <select aria-label="选择业务回合" value={index} onChange={e=>select(Number(e.target.value))}>
          {cp.traces.map((t,i)=><option key={i} value={i}>#{i+1}　{label(t.status)} · {ms(t.elapsed_ms)}</option>)}
        </select>
      </div>
      <small>当前进程耗时最长的 {cp.traces.length} 个回合，从会话排队到持久化结束，不含客户端网络时间。</small>
      {turn.loop_health&&<LoopDetail info={turn.loop_health}/>}
      {turn.gc_pressure&&<p className="rl-gc-turn">回合内 GC {turn.gc_pressure.events} 次　保留区间内完整 GC {turn.gc_pressure.full} 次　
        停顿合计 {pause(turn.gc_pressure.pause_us)}　最长 {turn.gc_pressure.events?pause(turn.gc_pressure.max_us):"—"}
        {turn.gc_pressure.dropped>0&&`　缺失 ${turn.gc_pressure.dropped} 次明细，停顿统计不完整`}</p>}
      <div className="rl-heading"><b>{turn.bottleneck?"耗时最多 · "+label(turn.bottleneck):"瓶颈暂不可判定"}</b>
        <span>{turn.incomplete?"路径不完整 · ":""}已归因 {ms(turn.covered_ms)} / {ms(turn.elapsed_ms)}</span></div>
      <div className="rl-strip" aria-label="各阶段时间分布">{turn.segments.map((s,i)=>
        <span key={i} style={{flexGrow:s.end_ms-s.start_ms,background:color(s.stage)}}
          title={label(s.stage)+"　"+s.start_ms+"–"+s.end_ms+" ms"}/>)}</div>
      <div className="rl-axis"><span>0 ms</span><span>{ms(turn.elapsed_ms)}</span></div>
      <div className="rl-legend">{stages.map(([stage,total])=>
        <span key={stage}><i style={{background:color(stage)}}/>{label(stage)} <b>{ms(total)}</b></span>)}</div>
      <details><summary>按时间查看各阶段</summary>
        {turn.segments.map((s,i)=><div className="rl-line" key={i}><span>{label(s.stage)}</span>
          <small>{s.start_ms} – {s.end_ms} ms</small><b>{ms(s.end_ms-s.start_ms)}</b></div>)}
      </details>
    </section>
    {load}
    <section className="rs-box">
      <div className="rs-split"><h2>分支与汇合</h2><span className="rs-badge">{turn.parallel_applied?"已启用新增并行":"原执行方式"}</span></div>
      <small>同组时间条使用相同刻度。余量指该分支结束后距最晚完成分支的时间，重叠时长不能直接计作收益。</small>
      {turn.parallel_control&&<Decisions control={turn.parallel_control}/>}
      {!turn.joins.length && <p>该回合没有可分析的读取组合。</p>}
      {turn.joins.map((g,i)=>{
        const start=Math.min(...g.branches.map(b=>b.start_ms));
        const length=Math.max(1,Math.max(...g.branches.map(b=>b.end_ms))-start);
        return <div key={i} className="rl-join">
          <div className="rs-split"><b>{label(g.name)} · {label(g.mode)}</b>
            <span>{!g.ok?"分支异常 · ":g.tied?"同时完成 · ":g.last?label(g.last)+" 最后完成 · ":""}重叠 {ms(g.overlap_ms)}</span></div>
          {g.branches.map(b=><div className="rl-branch" key={b.stage}>
            <span>{label(b.stage)}</span>
            <div><i style={{background:color(b.stage),marginLeft:(b.start_ms-start)*100/length+"%",width:(b.end_ms-b.start_ms)*100/length+"%"}}/></div>
            <b>{ms(b.end_ms-b.start_ms)}</b>
            <small>{b.outcome!=="ok"?label(b.outcome):b.slack_ms==null?"顺序执行":"余量 "+ms(b.slack_ms)}</small>
          </div>)}
        </div>;
      })}
    </section>
    <section className="rs-box">
      <h2>成功回合分组</h2>
      {(["baseline","parallel"] as const).map(mode=>
        <div className="rl-line" key={mode}><span>{mode==="baseline"?"原执行方式":"新增并行"}</span>
          <small>{cp.success[mode]?.count??0} 个回合</small><b>P95　{ms(cp.success[mode]?.p95_ms)}</b></div>)}
      <small>两组任务分布可能不同。验证优化收益需使用同一批请求进行配对回放。</small>
    </section>
  </div>;
}

