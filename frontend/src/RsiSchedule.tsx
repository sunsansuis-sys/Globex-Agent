import Icon from "./components/Icon";
import { last, profileLabel, time, type Dashboard } from "./lib/rsi";

const jobLabel: Record<string,string> = {waiting:"等待匹配",queued:"排队中",running:"执行中",
  completed:"已完成",blocked:"已阻断",failed:"执行失败"};
const errorLabel: Record<string,string> = {interrupted:"中断后未找到完整证据",execution:"实验异常",verification:"证据复核失败"};
const cycleLabel:Record<string,string>={...jobLabel,idle:"空闲",paused:"已暂停",recovered:"已核对中断任务",
  cancelled:"已取消",daily_limit:"触及每日限额",scan_error:"扫描异常"};

export default function RsiSchedule({data,pick,refresh}:{data:Dashboard;refresh:()=>void;pick:(id:string,review:boolean)=>void}) {
  const schedule = data.schedule;
  if (!schedule || "unavailable" in schedule) return <section className="rs-box schedule-empty" role="status">
    <span><Icon name="clock"/></span><h2>自动调度</h2>
    <b>{schedule?"暂时无法读取调度账本":"尚未发现调度记录"}</b>
    <p>{schedule?"请检查调度服务与账本是否可用。":"调度器首次扫描后，这里将显示执行进度、当日用量和最近任务。"}</p>
    <button className="rs-link" onClick={refresh}>刷新调度状态</button>
  </section>;
  const {scan,counts,jobs,health} = schedule;
  const runs = new Map(data.runs.map(r=>[r.id,r]));
  const pending = jobs.filter(j=>{
    const r=j.run&&runs.get(j.run);
    return r && last(r).eligible && !last(r).review && ["draft","unregistered"].includes(last(r).state||"");
  });
  const limited = scan && (scan.withModel||scan.profile!=="offline") && schedule.modelJobsToday>=scan.dailyLimit;
  return <div className="rs-schedule">
    <div className="schedule-heading"><h2>自动调度</h2><small>{scan?"上次扫描 "+time(scan.at)+" · 上海时间":"等待首次扫描"}</small></div>
    <section className="rs-stats" aria-label="调度状态">
      <div className="rs-decision"><div>调度开关</div><strong>{schedule.paused?"已暂停":"允许调度"}</strong>
        <small>{schedule.paused?"暂停领取新任务":"允许领取新任务"}</small></div>
      <div className="rs-kpi"><div>排队任务</div><strong>{counts.queued||0}</strong><small>{counts.running||0} 执行中 · {counts.waiting||0} 等待匹配</small></div>
      <div className="rs-kpi"><div>今日模型任务</div><strong>{schedule.modelJobsToday}{scan&&" / "+scan.dailyLimit}</strong>
        <small>{limited?"已到当日上限":"按上海自然日统计"}</small></div>
      <div className="rs-kpi"><div>异常任务</div><strong>{(counts.failed||0)+(counts.blocked||0)}</strong>
        <small>{counts.failed||0} 失败 · {counts.blocked||0} 阻断</small></div>
    </section>
    {health&&<section className="rs-box rs-scan" aria-label="调度稳定性">
      <div className="rs-split"><h2>调度稳定性</h2><small>最近 {health.samples} 个周期</small></div>
      <p>最近结束于 {time(health.lastAt)} · {cycleLabel[health.last]??"未知状态"}</p>
      <dl className="rs-steps">
        <div><dt>周期耗时 P95</dt><dd>{health.p95Ms} ms</dd></div>
        <div><dt>最长周期</dt><dd>{health.peakMs} ms</dd></div>
        <div><dt>扫描异常 / 取消</dt><dd>{health.scanErrors} / {health.cancelled}</dd></div>
        <div><dt>中断核对</dt><dd>{health.reconciled} 次</dd></div>
        <div><dt>触及限额</dt><dd>{health.limited} 次</dd></div>
      </dl>
      {health.scanErrors>0&&<p className="rs-badge warn">近期有扫描异常，部分任务可能延迟显示</p>}
      <p className="rs-foot">最多保留 64 次持锁周期。计时包含执行与复核，不含等待间隔。中断核对的结果见最近任务。</p>
    </section>}
    <section className="rs-box rs-scan"><h2>最近一次扫描</h2>
      {!scan&&<p>尚无扫描记录，请确认调度器已启动。</p>}
      {scan&&<>
        <p>{profileLabel[scan.profile]} · {scan.withModel?"模型反思，最多 "+scan.maxReviews+" 组":"规则反思"} · 每次最多 {scan.maxRounds} 轮
          {scan.reused!=null&&<> · 复用 {scan.reused} 份输入分类</>}</p>
        <div className="scan-counts">{[["有效输入",scan.eligible],["无失败",scan.clean],["重复",scan.duplicates],["排除",scan.excluded],["异常输入",scan.invalid]].map(([name,n])=>
          <span key={name}>{name}<b>{n}</b></span>)}</div>
      </>}
      <p className="rs-foot">调度开关仅表示是否允许领取任务。请结合扫描时间确认进程状态。暂停后当前实验会继续完成。</p>
    </section>
    <section className="rs-box schedule-list"><div className="rs-split"><h2>最近任务</h2><small>其中 {pending.length} 项待预审</small></div>
      {!jobs.length&&<div className="control-empty">暂无调度任务。完整开发评测进入收件目录并被扫描后，将显示在这里。</div>}
      {jobs.map(j=>{
        const report=j.run&&runs.get(j.run);
        return <div className="rs-job" key={j.id}>
          <div><b title={j.id}>#{j.id.slice(0,10)}</b><small>{time(j.updated)} · 尝试 {j.attempt} 次</small></div>
          <div>{profileLabel[j.profile]} · {j.withModel?"模型":"规则"}反思<small>输入 {j.source.slice(0,8)} · {j.failures} 条失败</small></div>
          <div><span className={"rs-badge "+(["failed","blocked"].includes(j.status)?"warn":"")}>{jobLabel[j.status]}</span>
            <small>{j.error?errorLabel[j.error]:j.label}</small></div>
          {report?<button className="rs-link" onClick={()=>pick(report.id,pending.includes(j))}>{pending.includes(j)?"查看待审版本":"查看报告"} →</button>
            :<small>{j.evidence==="conflict"?"任务与报告不匹配":j.evidence==="unverified"?"报告尚未通过复核":
              j.run?"报告不在复核列表":j.error?"需人工排查":"等待结果"}</small>}
        </div>;
      })}
    </section>
  </div>;
}
