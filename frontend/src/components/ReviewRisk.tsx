import {useEffect, useState} from "react";
import type {ProductCard} from "../types";
import {preferences} from "../lib/i18n";
import type {QuoteRequest} from "../lib/skuQuote";
import "./reviewRisk.css";

const copy = {
  "zh-CN": ["模拟评价 · 有限观察", "主观体验提及数，不代表商家规格或故障概率", "尺码偏差", "面料", "掉色", "做工"],
  "zh-TW": ["模擬評價 · 有限觀察", "主觀體驗提及數，不代表商家規格或故障機率", "尺寸偏差", "布料", "褪色", "做工"],
  en: ["Simulated reviews · Limited sample", "Subjective mentions, neither specifications nor failure rates", "Fit issues", "Fabric", "Fading", "Workmanship"],
  ja: ["模擬レビュー · 少数例", "主観的な言及数です。仕様や故障率とは異なります", "サイズのずれ", "生地", "色落ち", "縫製"],
  ko: ["모의 리뷰 · 소수 사례", "주관적 언급 수이며 사양이나 고장률과 무관합니다", "크기 차이", "원단", "색 빠짐", "마감"],
  es: ["Reseñas simuladas · Muestra limitada", "Menciones subjetivas, sin indicar especificaciones ni tasas de fallo", "Talla incorrecta", "Tejido", "Decoloración", "Acabado"],
  fr: ["Avis simulés · Petit échantillon", "Mentions subjectives, sans indication de spécifications ou de taux de panne", "Écart de taille", "Tissu", "Décoloration", "Finition"],
  de: ["Simulierte Bewertungen · Kleine Stichprobe", "Subjektive Nennungen, keine Spezifikationen oder Ausfallraten", "Größenabweichung", "Stoff", "Farbverlust", "Verarbeitung"],
};
const names = ["fit", "fabric", "fading", "finish"];
type Scope = {product_id:string; product_version:string; sku_id:string};
type Summary = Scope & {
  source:string; scope:string; limited:boolean; expires_at:string; window:string[];
  evidence_refs:string[]; sample_size:number;
  topics:{topic:string; mentions:number; evidence_refs:string[]}[];
};

function valid(s:Summary, q:Scope) {
  const refs = s?.evidence_refs;
  return s?.source==="simulation" && s.scope==="sku" && s.limited===true &&
    s.product_id===q.product_id && s.sku_id===q.sku_id && s.product_version===q.product_version &&
    Date.parse(s.expires_at)>Date.now() && Array.isArray(s.window) && s.window.length===2 &&
    s.window.every(d=>typeof d==="string" && /^\d{4}-\d\d-\d\dT/.test(d)) &&
    Date.parse(s.window[0])<Date.parse(s.window[1]) && Date.parse(s.window[1])<Date.parse(s.expires_at) &&
    Array.isArray(refs) && refs.length>0 && refs.length===s.sample_size && new Set(refs).size===refs.length &&
    refs.every(r=>typeof r==="string" && /^demo-[1-9]\d{0,5}$/.test(r)) &&
    Array.isArray(s.topics) && s.topics.length>0 && new Set(s.topics.map(t=>t.topic)).size===s.topics.length &&
    s.topics.every(t=>names.includes(t.topic) && Array.isArray(t.evidence_refs) &&
      t.mentions>0 && t.mentions===t.evidence_refs.length && new Set(t.evidence_refs).size===t.mentions &&
      t.evidence_refs.every(r=>refs.includes(r)));
}

export default function ReviewRisk({product, skuId, request}: {
  product:ProductCard; skuId:string; request:QuoteRequest;
}) {
  const {product_id} = product;
  const product_version = product.title.match(/\bYF\d+$/)?.[0];
  if (!product_version || product.updated_at || product.source_platform!=="demo" ||
      product.evidence?.mapping==="conflict" || !skuId || !product.skus.some(s=>s.sku_id===skuId)) return null;
  const query = {product_id, product_version, sku_id:skuId};
  return <Observation key={JSON.stringify(query)} query={query} request={request}/>;
}

function Observation({query, request}: {query:Scope; request:QuoteRequest}) {
  const [summary, setSummary] = useState<Summary>();
  const {product_id, product_version, sku_id} = query;
  useEffect(()=>{
    let active = true;
    let timer:number|undefined;
    setSummary(undefined);
    async function load() {
      const scope = {product_id, product_version, sku_id};
      const s = (await request("/catalog/review-risk","POST",scope)).summary as Summary;
      if (!active || !valid(s, scope)) return;
      setSummary(s);
      timer = window.setTimeout(()=>setSummary(undefined), Date.parse(s.expires_at)-Date.now());
    }
    void load().catch(()=>{}); // 评价不可用时不干扰报价
    return ()=>{active=false; window.clearTimeout(timer);};
  }, [product_id, product_version, sku_id, request]);
  if (!summary) return null;
  const labels = copy[preferences().locale];
  return <details className="review-risk">
    <summary>{labels[0]}</summary>
    <small>{sku_id} · {product_version}<br/>{summary.window.map(d=>d.slice(0,10)).join(" – ")}</small>
    {summary.topics.map(t=><div key={t.topic}>
      {labels[names.indexOf(t.topic)+2]} {t.mentions}/{summary.sample_size} · <small>{t.evidence_refs.join(", ")}</small>
    </div>)}
    <small>{labels[1]}</small>
  </details>;
}
