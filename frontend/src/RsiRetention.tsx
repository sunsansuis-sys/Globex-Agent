import {useState} from "react";
import {number, type RetentionStudy} from "./lib/rsi";

const partitions = {
  blind:"第二批中文留出", reviewed:"首批中文回归", regression:"第十八阶段回归", historical:"历史回归", original:"原开发题复测", transfer:"英文对照"
};
const decision = {
  blocked:"存在退化，保留基线", baseline:"开发无合格候选，保留基线",
  offline_signal:"观察到离线改善", inconclusive:"新题收益证据不足"
};
const reasons: Record<string,string> = {
  regression:"排序或保留下降", recall:"召回下降", precision:"精度下降", empty:"空结果出错",
  constraint:"违反硬约束", insufficient_gain:"收益不足"
};
const pp = (v:number|null)=>v===null?"未知":(v>0?"+":"")+number(v)+" 个百分点";
const pct = (v:number|null)=>v===null?"未知":number(100*v)+"%";
const explain = (items:string[])=>items.map(v=>reasons[v]??v).join("、");

export default function RsiRetention({study}:{study:RetentionStudy}){
  const [split,setSplit] = useState<keyof typeof partitions>("blind");
  const g=study.groups[split], prior=study.diagnostics[split], scene=study.scenarios[split];
  const {baseline:a,candidate:b}=g.metrics;
  const failed=Object.keys(partitions).filter(k=>study.groups[k as keyof typeof partitions].blocked.length);
  return <section className="rs-box rs-cost" aria-label="泛化与历史保护">
    <div className="rs-split">
      <h2>泛化与历史保护</h2>
      <select aria-label="保护分区" value={split} onChange={e=>setSplit(e.target.value as keyof typeof partitions)}>
        {Object.entries(partitions).map(([k,v])=><option value={k} key={k}>{v} · {study.groups[k as keyof typeof partitions].count} 题</option>)}
      </select>
    </div>
    <p>BM25 → {study.selected}　<strong>{decision[study.decision]}</strong></p>
    {failed.length>0&&<p className="rs-badge warn">未通过分区　{failed.map(k=>partitions[k as keyof typeof partitions]).join("、")}</p>}
    <dl className="rs-steps">
      <div><dt>家族等权 NDCG@5 变化</dt><dd>{pp(g.family_delta_pp)}</dd></div>
      <div><dt>排序改善 / 下降</dt><dd>{g.wins} / {g.losses} 题</dd></div>
      <div><dt>补回原漏召</dt><dd>{g.recovered} 题</dd></div>
      <div><dt>基线能力保留</dt><dd>{g.protected?g.retained+" / "+g.protected+" 题":"无可比项"}</dd></div>
    </dl>
    <div className="rs-grid">
      <div className="rs-details">
        <h3>{partitions[split]} · {g.families} 个家族</h3>
        <div><span>召回率@5</span><b>{pct(a.recall_at_5)} → {pct(b.recall_at_5)}</b></div>
        <div><span>返回精度</span><b>{pct(a.returned_precision)} → {pct(b.returned_precision)}</b></div>
        {b.empty_accuracy!==null&&<div><span>空结果正确率</span><b>{pct(a.empty_accuracy)} → {pct(b.empty_accuracy)}</b></div>}
        <div><span>检索 P95</span><b>{number(a.p95_ms)} → {number(b.p95_ms)} ms</b></div>
        <div><span>补词 / 追加检索</span><b>{g.expanded} / {g.retries} 题</b></div>
        {g.blocked.length>0&&<p>拦截原因　{explain(g.blocked)}</p>}
      </div>
      <div className="rs-details">
        <h3>逐题复核</h3>
        {scene&&<p>{scene.count} 道场景题，排序变化 {pp(scene.family_delta_pp)}，改善 {scene.wins} 题、下降 {scene.losses} 题。</p>}
        {prior&&<p>旧字段方案退步的 {prior.previous_losses} 题中恢复 {prior.restored} 题。与旧方案直接比较，有 {prior.vs_field_lost} 题未保留。</p>}
        <p>本分区有 {g.improved_families} 个家族出现改善。排序变化的 95% 家族重采样区间为 {g.interval_pp?g.interval_pp.map(number).join(" 至 ")+" 个百分点":"未知"}。</p>
        <p className="rs-foot">中文新留出使用合成商品与问法，未经独立人工复核。英文对照使用原目录。线上收益未知，未发布。</p>
      </div>
    </div>
    <details><summary>查看开发集选优依据</summary>
      <p>只用开发题选优。逐题检查排序、召回、精度、空结果和硬约束，至少两个家族改善，且家族平均收益为正。留出题只能否决。</p>
      {Object.entries(study.development).map(([k,v])=><p key={k}>{k} · {pp(v.family_delta_pp)} · {explain(v.blocked)||(k===study.selected?"已选":"合格")}</p>)}
    </details>
  </section>;
}
