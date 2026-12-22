import type {ProductCard} from "../types";

export type Fact = {field:string; label:string; value:string};
export const scoreLabels = {relevance:"检索相关性", preference:"偏好匹配", price:"价格优势"};
type Part = {input:number|null; points:number; weight:number};
export type Recommendation = {
  eligibility:"eligible";
  task_revision:number|null; offer_id:string; observed_at:string; rank_version:string;
  matched:Fact[]; tradeoffs:Fact[]; unknown:Fact[];
  components?:Record<keyof typeof scoreLabels,Part>; total?:number; maximum?:number;
};
export type SearchNotes = {
  pending:{id:string; title:string; facts:Fact[]}[];
  relaxations:string[];
};
const record = (x:unknown):x is Record<string,unknown> => !!x && typeof x==="object" && !Array.isArray(x);
const text = (x:unknown):x is string => typeof x==="string" && x.trim().length>0 && x.length<=512;
const finite = (x:unknown):x is number => typeof x==="number" && Number.isFinite(x);
const fields = new Set(["pricing.spec","pricing.price_scope","pricing.unit_major","pricing.subtotal_major",
  "pricing.landed_total_major","pricing.freight_major","pricing.tariff_major","ships_to","category","product_type",
  "material_tags","known_weight_kg","evidence.verified_requirements","evidence.basis"]);

function facts(raw:unknown, sku?:string):Fact[] {
  if (!Array.isArray(raw)) return [];
  return raw.slice(0,18).flatMap(v=>record(v) && text(v.field) && text(v.label) && text(v.value) &&
    (fields.has(v.field) || (sku && v.field==="skus["+sku+"].stock"))
    ? [{field:v.field,label:v.label,value:v.value}] : []);
}

// 解释只绑定这一次报价，不将检索分当成购买概率。分项缺失时仍可查看已核实的字段。
export function readRecommendation(raw:unknown, card:ProductCard):Recommendation|undefined {
  const q=card.pricing;
  if (!q || !record(raw) || raw.eligibility!=="eligible" || raw.offer_id!==q.quote_id ||
      !text(raw.rank_version) || !text(raw.observed_at) || !Number.isFinite(Date.parse(raw.observed_at)) ||
      !(raw.task_revision===null || (finite(raw.task_revision) && Number.isSafeInteger(raw.task_revision) && raw.task_revision>=1))) return;
  const matched=facts(raw.matched,q.sku_id);
  if (!matched.length || matched.some(f=>{
    if (f.field==="pricing.spec") return f.value!==q.spec;
    if (f.field==="ships_to") return f.value!==q.ship_to;
    if (f.field.endsWith(".stock")) return f.value!==String(card.skus.find(s=>s.sku_id===q.sku_id)?.stock);
    if (f.field==="material_tags") return f.value!==card.material_tags?.join("、");
    if (f.field==="category") return f.value!==card.category;
    if (f.field==="product_type") return f.value!==card.product_type;
    if (f.field==="evidence.verified_requirements") return f.value!==card.evidence?.verified_requirements?.join("、");
    if (f.field==="known_weight_kg") return !card.known_weight_kg || Number(f.value.replace(/ kg$/,""))!==card.known_weight_kg;
    const key=f.field.slice(8);
    if (key==="unit_major" || key==="subtotal_major" || key==="landed_total_major") {
      const amount=q[key];
      return !finite(amount) || f.value!==amount.toFixed(2)+" "+q.currency;
    }
    return true;
  })) return;
  const result:Recommendation={eligibility:"eligible",task_revision:raw.task_revision,offer_id:q.quote_id,
    observed_at:raw.observed_at,rank_version:raw.rank_version,matched,
    tradeoffs:facts(raw.tradeoffs,q.sku_id),unknown:facts(raw.unknown,q.sku_id)};
  if (!record(raw.components) || !finite(raw.total) || raw.total<0 || raw.total>10) return result;
  let sum=0, max=0;
  for (const key of Object.keys(scoreLabels)) {
    const part=raw.components[key];
    if (!record(part) || !finite(part.weight) || part.weight<=0 || !finite(part.points) ||
        // 服务端按六位小数取整，动态权重保留全精度。
        part.points<0 || part.points>part.weight+0.0000005 || !(part.input===null || finite(part.input))) return result;
    if (key==="price" ? part.weight>1 : part.weight!==(key==="relevance"?7:2)) return result;
    sum+=part.points;
    max+=part.weight;
  }
  if (Math.abs(sum-raw.total)<0.00001) {
    result.total=raw.total;
    result.maximum=max;
    result.components=raw.components as Recommendation["components"];
  }
  return result;
}

export function readSearchNotes(state:Record<string,unknown>):SearchNotes|undefined {
  const pending=Array.isArray(state.pending)?state.pending.slice(0,12).flatMap(p=>{
    if (!record(p) || !text(p.product_id) || !text(p.title) || !record(p.recommendation) ||
        p.recommendation.eligibility!=="pending") return [];
    const unknown=facts(p.recommendation.unknown);
    return unknown.length?[{id:p.product_id,title:p.title,facts:unknown}]:[];
  }):[];
  const relaxations=Array.isArray(state.relaxations)?state.relaxations.filter(text).slice(0,3):[];
  return pending.length || relaxations.length ? {pending,relaxations} : undefined;
}
