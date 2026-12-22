import { expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { CatalogEvidence, comparableOffers, sourceLabel, typeLabel, weightLabel } from "../src/components/CatalogEvidence";
import { readProducts } from "../src/lib/commerceClient";

function item(id: string, platform: string) {
  const sku = id + "-S1";
  return {
    product_id: id, title: "示例", origin_country: "CN", brand: "样例", category: "旅行装备",
    price_major: 60, currency: "CNY", score: 1, highlights: [], source_platform: platform,
    canonical_product_id: "catalog-1", default_sku_id: sku, updated_at: "2026-09-01", known_weight_kg: .25,
    skus: [{ sku_id: sku, stock: 3, spec: "灰色", currency: "CNY", price_major: 60 }],
    evidence: { source: "catalog_snapshot", stock_source: "inventory_snapshot", sku_id: sku,
      product_id: id, platform, listing: platform + "-123", catalog_date: "2026-09-01", model_code: "AB-1",
      weight_conflict: false, can_compare: true, basis: "platform_offer", mapping: "catalog", checked: ["stock"] },
    pricing: { product_id: id, sku_id: sku, spec: "灰色", currency: "CNY", source_currency: "CNY",
      source_unit_minor: 6000, price_scope: "unit", price_max_major: null, ship_to: "CN", within_budget: null,
      quantity: 1, quote_id: "a".repeat(64), subtotal_major: 60, unit_major: 60 },
  };
}

it("切换规格后不沿用原规格的核验结果",()=>{
  const raw=item("P3001","etsy");
  const [product]=readProducts([{...raw,evidence:{...raw.evidence,verified_requirements:["接口数=3"]}}]);
  const render=(skuId:string)=>renderToStaticMarkup(<CatalogEvidence product={product} skuId={skuId}
    request={async()=>({})}/>);
  expect(render(raw.default_sku_id)).toContain("接口数=3");
  expect(render("P3001-S2")).not.toContain("接口数=3");
});

it("保留归属一致的目录依据，缺失和冲突不能补成可信重量", () => {
  const a = item("P3001", "ebay");
  const [p] = readProducts([a]);
  expect(sourceLabel(p)).toContain("ebay-123");
  expect(weightLabel(p)).toBe("0.25 kg");
  for (const change of [{ sku_id: "P3001-S2" }, { platform: "other" }, { product_id: "P3002" }, { catalog_date: "stale" }]) {
    expect(readProducts([{ ...a, evidence: { ...a.evidence, ...change } }])[0].evidence).toBeUndefined();
  }
  const [conflict] = readProducts([{ ...a, evidence: { ...a.evidence, mapping: "conflict", weight_conflict: true } }]);
  expect(conflict.evidence?.can_compare).toBe(false);
  const view = renderToStaticMarkup(<CatalogEvidence product={conflict} skuId="P3001-S2" request={async () => ({})}/>);
  expect(view).toContain("同款资料冲突");
  expect(view).toContain("保修与送达日期待核实");
  expect(view).not.toContain("检索时已核对");
  expect(view).not.toContain("0.25 kg");
});

it("用途线索与目录声明分开展示，错绑来源不能升级为类型事实", () => {
  const a = item("P5100", "etsy");
  const raw = { ...a, product_type: "笔记本支架", source_language: "it",
    evidence: { ...a.evidence, basis: "type", type_match: "context", type_source: "title_or_category",
      source_language: "it" } };
  const [p] = readProducts([raw]);
  expect(typeLabel(p)).toBe("笔记本支架 · 根据标题或类目推断 · 意大利语");
  const view = renderToStaticMarkup(<CatalogEvidence product={p} skuId="P5100-S1" request={async () => ({})}/>);
  expect(view).toContain("按用途找到的候选");
  expect(view).not.toContain("符合指定的商品类型");
  const [unknown] = readProducts([{ ...raw, evidence: { ...raw.evidence, type_source: "description" } }]);
  expect(typeLabel(unknown)).toBe("类型待核实");
  const [invalid] = readProducts([{ ...raw, evidence: { ...raw.evidence, type_match: "explicit", source_language: "en" } }]);
  expect(invalid.evidence?.type_match).toBeUndefined();
  expect(invalid.evidence?.source_language).toBeUndefined();
});

it("跨平台比较核对同款、平台唯一性、原报价与同一配送条件", () => {
  const a = item("P3001", "ebay"), b = item("P3002", "etsy");
  const [p] = readProducts([a]);
  const read = (other: typeof b) => comparableOffers({
    anchor_product_id: a.product_id, comparison_status: "comparable", hits: [a, other],
  }, p, p.pricing!);
  expect(read(b)).toHaveLength(2);
  expect(read(a)).toEqual([]);
  expect(read({ ...b, canonical_product_id: "different" })).toEqual([]);
  expect(read({ ...b, pricing: { ...b.pricing, ship_to: "US" } })).toEqual([]);
  a.pricing = { ...a.pricing, quote_id: "b".repeat(64) };
  expect(read(b)).toEqual([]);
});


it("只显示可回查的数值线索与已知冲突字段，不启用比价",()=>{
  const raw=item("P3001","etsy");
  const [p]=readProducts([{...raw,evidence:{...raw.evidence,mapping:"conflict",
    conflict_fields:["brand","product_type","untrusted"],spec_clues:[
      {value:35,unit:"L",source:"title"},{value:-2,unit:"W",source:"title"},
      {value:5,unit:"W",source:"guess"}]}}]);
  const html=renderToStaticMarkup(<CatalogEvidence product={p} skuId={raw.default_sku_id}
    request={async()=>({})} onOffers={()=>{}}/>);
  expect(html).toContain("35L（标题）");
  expect(html).toContain("品牌、商品类型");
  expect(html).not.toContain("untrusted");
  expect(html).not.toContain("5W");
  expect(html).not.toContain("跨平台比较同款");
});


it("销售规格必须与当前SKU及目录原文一致",()=>{
  const raw = item("P3001","etsy");
  const render = (value:string, skuId:string) => {
    const [p] = readProducts([{...raw,evidence:{...raw.evidence,variant_spec:{
      source:"sku",sku_id:raw.default_sku_id,value,kind:"option"}}}]);
    return renderToStaticMarkup(<CatalogEvidence product={p} skuId={skuId}
      request={async()=>({})} onOffers={()=>{}}/>);
  };
  expect(render("灰色",raw.default_sku_id)).toContain("SKU 规格 · 灰色");
  expect(render("灰色",raw.default_sku_id)).not.toContain("跨平台比较同款");
  expect(render("绿色",raw.default_sku_id)).not.toContain("SKU 规格");
  expect(render("灰色","P3001-S2")).not.toContain("SKU 规格");
});


it("商品复核只展示有对应证据的字段和受限凭证编号",()=>{
  const raw = item("P3001","etsy");
  const render = (reference:string, weight_conflict=false) => {
    const [p] = readProducts([{...raw,evidence:{...raw.evidence,weight_conflict,
      review:{reference,fields:["weight","model"]}}}]);
    return renderToStaticMarkup(<CatalogEvidence product={p} skuId={raw.default_sku_id}
      request={async()=>({})}/>);
  };
  expect(render("TEST-123")).toContain("已复核 · 重量、型号 AB-1 · 凭证 TEST-123");
  expect(render("TEST-123",true)).not.toContain("已复核");
  expect(render("https://invalid.test")).not.toContain("已复核");
});


it("目录用途相似度只作候选提示，歧义时引导补充品类", () => {
  const raw = item("P3001", "etsy");
  const render = (profile:string, basis="candidate", item_ranking?:string) => {
    const [product] = readProducts([{...raw,evidence:{...raw.evidence,basis,catalog_profile:profile,item_ranking}}]);
    return renderToStaticMarkup(<CatalogEvidence product={product} skuId={raw.default_sku_id}
      request={async()=>({})}/>);
  };
  expect(render("semantic","candidate","local_semantic")).toContain("按用途和商品描述排序");
  expect(render("semantic","identifier","local_semantic")).not.toContain("商品描述排序");
  expect(render("semantic","candidate","other")).not.toContain("商品描述排序");
  expect(render("semantic")).toContain("本地语义模型按用途推荐");
  expect(render("semantic","identifier")).not.toContain("本地语义模型");
  expect(render("matched")).toContain("用途与同类商品描述相近");
  expect(render("ambiguous")).toContain("请补充想买的品类");
  expect(render("insufficient")).toContain("用途依据不足");
  expect(render("matched","identifier")).not.toContain("用途与同类商品描述相近");
  expect(render("unsafe")).not.toContain("unsafe");
});
