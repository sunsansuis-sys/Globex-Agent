import {scoreLabels, type Fact, type SearchNotes} from "../lib/recommendation";
import {ui} from "../lib/i18n";
import type {ProductCard} from "../types";
import "./recommendationEvidence.css";

function Facts({items}:{items:Fact[]}) {
  return <dl>{items.map((fact,i)=><div key={i}>
    <dt>{ui(fact.label)}</dt><dd>{fact.value}<code>{fact.field}</code></dd>
  </div>)}</dl>;
}

export function RecommendationEvidence({product}:{product:ProductCard}) {
  const r=product.recommendation;
  if (!r || r.offer_id!==product.pricing?.quote_id || product.default_sku_id!==product.pricing.sku_id) return null;
  const scores=r.components;
  const caveat=r.unknown[0] ?? r.tradeoffs[0];
  return <section className="gx-recommendation" aria-label="推荐依据">
    <div className="gx-why-highlights">
      {r.matched.slice(0,2).map((fact,i)=><span key={i}>{ui(fact.label)} · {fact.value}</span>)}
      {caveat && <span className="gx-why-note">{ui(caveat.label)} · {caveat.value}</span>}
    </div>
    <details>
      <summary>推荐依据 {r.total!==undefined && r.maximum && <strong>{r.total.toFixed(2)} / {Number(r.maximum.toFixed(2))}</strong>}</summary>
      {scores && <div className="gx-why-scores">
        {(Object.keys(scoreLabels) as Array<keyof typeof scores>).map(key=>{
          const s=scores[key];
          return <div key={key}>
            <span>{ui(scoreLabels[key])}</span>
            <span>{s.input===null?"未计分":s.points.toFixed(3)+" / "+Number(s.weight.toFixed(4))}</span>
            <meter value={s.points} max={s.weight} aria-label={ui(scoreLabels[key])}/>
          </div>;
        })}
        <small>分数仅用于本批候选排序</small>
      </div>}
      <b>已核对</b><Facts items={r.matched}/>
      {!!r.unknown.length && <><b>待核实</b><Facts items={r.unknown}/></>}
      {!!r.tradeoffs.length && <><b>选购提醒</b><Facts items={r.tradeoffs}/></>}
      <small>目录快照 · <time dateTime={r.observed_at}>{new Date(r.observed_at).toLocaleString()}</time></small>
      <code>{r.rank_version} · {r.offer_id.slice(0,12)}</code>
    </details>
  </section>;
}

export function PendingEvidence({notes,onReview}:{notes:SearchNotes;onReview:()=>void}) {
  return <aside className="gx-search-notes" aria-label="需补充的信息">
    {!!notes.pending.length && <details>
      <summary>待核实，未列入推荐 · {notes.pending.length}</summary>
      {notes.pending.map(p=><div key={p.id}>
        <strong>{p.title}</strong><small>{p.id} · {p.facts.map(f=>ui(f.label)).join(" / ")}</small>
      </div>)}
    </details>}
    {notes.relaxations.map((s,i)=><p key={i}>{s}</p>)}
    <button type="button" onClick={onReview}>调整选购条件</button>
  </aside>;
}
