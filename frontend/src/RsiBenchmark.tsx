import RsiRetention from "./RsiRetention";
import {useState} from "react";
import {number, type Benchmark} from "./lib/rsi";

const partitions={unseen:"陌生任务", historical:"历史留出", dev:"开发任务"};
const labels={ndcg_at_5:"排序 NDCG@5",recall_at_5:"召回率@5",returned_precision:"返回精度",empty_accuracy:"空结果正确率"};
const pp=(n:number|null)=>n===null?"未估计":(n>0?"+":"")+number(n)+" 个百分点";
const pct=(n:number|null)=>n===null?"未知":number(n*100)+"%";

export default function RsiBenchmark({study}:{study:Benchmark}){
  const [split,select]=useState<keyof typeof partitions>("unseen");
  if("invalid" in study)return <div className="rs-box" role="alert">任务基准暂时无法展示。报告未通过当前版本或数据完整性校验，需重新评测。</div>;
  const g=study.local[split], {baseline:a,candidate:b}=g.metrics;
  const violations=(v:typeof a)=>Object.values(v.hard_constraint_violations).reduce((s,n)=>s+n,0);
  const skill=study.skill;
  return <>{study.retention && <RsiRetention study={study.retention}/>}
  <section className="rs-box rs-cost" aria-label="任务泛化验证">
    <div className="rs-split"><h2>{study.retention?"第十八阶段 · 字段加权复测":"任务泛化验证"}</h2>
      <select aria-label="基准分区" value={split} onChange={e=>select(e.target.value as keyof typeof partitions)}>
        {Object.entries(partitions).map(([k,v])=><option value={k} key={k}>{v} · {study.local[k as keyof typeof partitions].count} 题</option>)}
      </select>
    </div>
    <p className="rs-foot">离线检索 · BM25 → 开发集选出的字段加权 BM25。历史留出已用于过往评测，陌生任务为目录新题，均未用于本轮选参。</p>
    <dl className="rs-steps">
      <div><dt>任务 / 需求家族</dt><dd>{g.count} / {g.families}</dd></div>
      <div><dt>家族等权排序变化</dt><dd>{pp(g.family_delta_pp)}</dd></div>
      <div><dt>排序改善 / 下降</dt><dd>{g.wins} / {g.losses} 题</dd></div>
      <div><dt>基线能力保留</dt><dd>{g.protected?g.retained+" / "+g.protected+" 题":"无可比项"}</dd></div>
    </dl>
    <div className="rs-grid">
      <div className="rs-details">
        {(Object.keys(labels) as (keyof typeof labels)[]).map(k=>
          <div key={k}><span>{labels[k]}</span><b>{pct(a[k])} → {pct(b[k])}</b></div>)}
        <div><span>硬约束违规</span><b>{violations(a)} → {violations(b)}</b></div>
        <div><span>检索 P95</span><b>{number(a.p95_ms)} → {number(b.p95_ms)} ms</b></div>
      </div>
      <div className="rs-details">
        <h3>{partitions[split]} · {g.positive_families} 个正例家族</h3>
        <p>排序变化的 95% 重采样区间为 {g.interval_pp?g.interval_pp.map(number).join(" 至 ")+" 个百分点":"未知"}。</p>
        {split==="unseen"&&<p>直接问法 {pp(study.kinds.direct.change)}，场景问法 {pp(study.kinds.scenario.change)}。另有 {study.kinds.empty.count} 题检查预算不足时是否正确返回空结果。</p>}
        {g.lost>0&&<p className="rs-badge warn">{g.lost} 题未保留基线能力</p>}
        <p className="rs-foot">基线有命中的题，候选需保持排序和召回，且无硬约束违规。空结果单独核对。区间只用于诊断。</p>
      </div>
    </div>
    <p className="rs-foot">Skill 检索题库已隔离 {skill.partitions.dev.tasks} 道开发题、{skill.partitions.holdout.tasks} 道留出题。历史 Skill 冒烟共 {skill.rounds.length} 代，重复测量同一组 {skill.unique_cases} 个合成场景。
      {skill.rounds.map(r=>"G"+r.number+" 改对 "+r.wins+" 对、退化 "+r.losses+" 对").join("，")}。未测 Skill 留出，真实模型泛化与生产收益未知。</p>
  </section></>;
}
