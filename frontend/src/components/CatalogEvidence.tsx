import { useEffect, useState } from "react";
import type { ProductCard, SkuQuote } from "../types";
import { readProducts } from "../lib/commerceClient";
import type { QuoteRequest } from "../lib/skuQuote";
import "./catalogEvidence.css";

export function sourceLabel(p: ProductCard) {
  const e = p.evidence;
  return e ? [e.platform, e.listing, e.catalog_date || "日期未知"].filter(Boolean).join(" · ") : "来源待核实";
}

const conflictLabels = new Map(Object.entries({
  brand:"品牌",category:"类目",model_code:"型号",model_spec:"规格",material_tags:"材质",
  weight:"重量",dimensions:"尺寸",origin:"产地",product_type:"商品类型",listing:"平台商品编号",
}));

const languages: Record<string, string> = {
  zh: "中文", en: "英语", fr: "法语", es: "西班牙语", de: "德语", ja: "日语",
  nl: "荷兰语", pl: "波兰语", it: "意大利语", sv: "瑞典语", pt: "葡萄牙语",
};

export function typeLabel(p: ProductCard) {
  const e = p.evidence;
  if (!e?.type_source || !p.product_type) return "类型待核实";
  const language = e.source_language && languages[e.source_language];
  return [p.product_type, e.type_source === "declared" ? "目录标注" : "根据标题或类目推断",
          language].filter(Boolean).join(" · ");
}

export function weightLabel(p: ProductCard) {
  if (p.evidence?.weight_conflict) return "资料冲突，待核实";
  return p.known_weight_kg ? p.known_weight_kg + " kg" : "未提供";
}

export function sizeLabel(p: ProductCard) {
  const d = p.dimensions_cm;
  return d?.length && d.width && d.height ? [d.length, d.width, d.height].join(" × ") + " cm" : "未提供";
}

export function comparableOffers(data: Record<string, unknown>, p: ProductCard, quote: SkuQuote) {
  const rows = readProducts(data.hits);
  if (!p.evidence?.can_compare || !p.canonical_product_id || data.comparison_status !== "comparable" ||
      data.anchor_product_id !== p.product_id || rows.length < 2 || rows[0].product_id !== p.product_id ||
      rows[0].pricing?.quote_id !== quote.quote_id ||
      new Set(rows.map(row => row.source_platform)).size !== rows.length ||
      !rows.every(row => {
        const q = row.pricing;
        return row.evidence?.can_compare && row.evidence.basis === "platform_offer" &&
          row.evidence.model_code === p.evidence?.model_code && row.canonical_product_id === p.canonical_product_id &&
          q && q.quantity === quote.quantity && q.currency === quote.currency && q.ship_to === quote.ship_to &&
          q.price_scope === quote.price_scope && q.price_max_major === quote.price_max_major;
      })) return [];
  return rows;
}

const checks: Record<string, string> = {
  stock: "库存", ships_to: "配送范围", price_scope: "预算", known_weight_kg: "重量",
  product_type: "类型", material_tags: "材质", spec: "规格", category: "分类",
};

export function CatalogEvidence({ product: p, skuId, request, quote, onOffers }: {
  product: ProductCard; skuId: string; request: QuoteRequest; quote?: SkuQuote;
  onOffers?: (rows: ProductCard[]) => void;
}) {
  const [loading, setLoading] = useState(false);
  const [message, setMessage] = useState("");
  const e = p.evidence;
  const current = e && skuId === e.sku_id;
  // 关闭详情或切换规格后，旧请求不能打开旧的比较表。
  const [guard] = useState(() => ({ active: true }));
  useEffect(() => {
    guard.active = true;
    return () => { guard.active = false; };
  }, [guard]);
  async function compare() {
    if (!quote || !onOffers || loading) return;
    setLoading(true);
    setMessage("");
    try {
      const result = await request("/catalog/offers", "POST", {
        product_id: p.product_id, quantity: quote.quantity, ship_to: quote.ship_to,
        target_currency: quote.currency, price_scope: quote.price_scope, price_max_major: quote.price_max_major,
      });
      if (!guard.active) return;
      const offers = comparableOffers(result, p, quote);
      if (offers.length) onOffers(offers);
      else setMessage("当前可核实的同款报价不足，或原报价已变化。请重新检索后再比较。");
    } catch {
      if (guard.active) setMessage("暂时无法核实各平台报价，请稍后重试。");
    } finally {
      if (guard.active) setLoading(false);
    }
  }

  return <section className="catalog-evidence" aria-label="选品依据">
    <strong>{e?.type_match === "context" ? "按用途找到的候选，请确认类型" :
      e?.type_match === "name" ? "商品名称与查询类型相符" :
      e?.type_match === "explicit" ? "符合指定的商品类型" :
      e?.basis === "identifier" ? "按编号查得" : "候选商品 · 请核对需求"}</strong>
    <div>{typeLabel(p)}</div>
    {current && !!e?.verified_requirements?.length && <div>已核对功能与参数 · {e.verified_requirements.join("、")}</div>}
    {e?.item_ranking === "local_semantic"
      ? <div>本地语义模型按用途和商品描述排序，具体功能与规格仍需核对。</div>
      : e?.catalog_profile === "semantic" && <div>本地语义模型按用途推荐了这个品类，请核对具体功能和规格。</div>}
    {e?.catalog_profile === "matched" && <div>用途与同类商品描述相近，请核对这款商品的具体功能。</div>}
    {e?.catalog_profile === "ambiguous" && <div>可能涉及多种商品，请补充想买的品类。</div>}
    {e?.catalog_profile === "insufficient" && <div>用途依据不足，请补充品名或关键规格。</div>}
    {current && <div>检索时已核对{e.checked.map(k => checks[k]).filter(Boolean).join("、")} · {e.sku_id}</div>}
    <div>材质 {p.material_tags?.join(" / ") || "未提供"} · 重量 {weightLabel(p)}</div>
    {e?.review && <div>已复核 · {e.review.fields.map(f =>
      f === "model" ? "型号 " + e.model_code?.toUpperCase() : "重量").join("、")} · 凭证 {e.review.reference}</div>}
    {current && e.variant_spec && <div>SKU {e.variant_spec.kind === "edition" ? "版本" : "规格"} · {e.variant_spec.value}（当前选项，{e.review?.fields.includes("model") ? "完整规格待核实" : "商品型号待核实"}）</div>}
    {!!e?.spec_clues?.length && <div>待核实的规格线索 · {e.spec_clues.map(c =>
      c.value+c.unit+"（"+(c.source==="title"?"标题":"商品亮点")+"）").join("、")}，不能据此认定同款。</div>}
    {e?.mapping==="conflict" && !!e.conflict_fields?.length &&
      <div>同款记录存在差异，已解除关联 · {e.conflict_fields.map(k=>conflictLabels.get(k) || "映射信息").join("、")}</div>}
    <div>长宽高 {sizeLabel(p)} · 保修与送达日期待核实</div>
    <div>目录快照 · {sourceLabel(p)}</div>
    {e?.can_compare && onOffers ? current ?
      <button type="button" disabled={loading || !quote?.ship_to} onClick={compare}>
        {loading ? "正在核对报价…" : "跨平台比较同款"}</button>
      : <div>切换规格后需重新检索，再按该规格核对同款。</div>
      : <div>{e?.mapping === "conflict" ? "同款资料冲突" : "同款依据不足"}，暂不跨平台比价。</div>}
    {message && <div role="status">{message}</div>}
  </section>;
}
