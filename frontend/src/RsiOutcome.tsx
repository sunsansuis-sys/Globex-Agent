import {number, type Outcome} from "./lib/rsi";

const states = {discovery:"发现新增修复",regression:"存在退化或遗忘",overhead:"资源开销上升",
  restored:"历史能力恢复",efficiency:"资源效率改善",stagnant:"未发现新增收益"};

export default function RsiOutcome({row:r, title}:{row:Outcome; title:string}) {
  const risk = r.state==="regression" || r.state==="overhead";
  return <section className="rs-box rs-scan" aria-label="改进与保留">
    <div className="rs-split">
      <h2>{title} · 改进与保留</h2>
      <span className={"rs-badge"+(risk?" warn":"")}>{states[r.state]}</span>
    </div>
    <dl className="rs-steps">
      <div><dt>{r.number===1?"较本次基线":"较上一候选"}通过率</dt><dd>{number(r.change_pp)} 个百分点</dd></div>
      <div><dt>首次修复</dt><dd>{r.new} 对 · {r.new_cases} 个新场景</dd></div>
      <div><dt>重复改对 / 已知通过</dt><dd>{r.repeated} / {r.known} 对</dd></div>
      <div><dt>历史通过保留</dt><dd>{r.protected?r.retained+" / "+r.protected+" 对":"暂无历史"}</dd></div>
      <div><dt>恢复 / 仍缺失</dt><dd>{r.restored} / {r.missing} 对</dd></div>
      <div><dt>每对新增修复成本</dt><dd>{r.tokens_per_new===null?"不估算":number(r.tokens_per_new)+" Token"}</dd></div>
    </dl>
    {r.hidden>0&&<p className="rs-badge warn">有 {r.hidden} 对历史通过项本次两组均失败，请核查基线波动与能力丢失。</p>}
    <p>累计首次修复 {r.discovered} 对，当前仍通过 {r.active} 对。连续无进展 {r.stagnant} 轮。</p>
    <p className="rs-foot">本次双臂评测 {number(r.calls)} 次请求，共 {number(r.tokens)} Token。按场景和重复号配对，恢复可能与重复改对重合。存在退化或没有新增时不估算单位成本。生产收益未知。</p>
  </section>;
}
