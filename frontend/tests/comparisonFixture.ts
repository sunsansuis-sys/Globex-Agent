import type { ProductCard } from "../src/types";

export const products: ProductCard[] = ["P1001", "P1002"].map((id, i) => ({
  product_id: id, default_sku_id: id + "-S1", title: i ? "轻量折叠水壶" : "户外随行水壶",
  price_major: 100 + i * 80, currency: "CNY", ships_to: ["CN", "US"], material_tags: [i ? "金属" : "玻璃"],
  origin_country: "CN", brand: "样例", category: "水壶", score: 1, highlights: ["可拆卸"],
  skus: [{sku_id: id + "-S1", spec: "500 ml", stock: 3, price_major: 100 + i * 80, currency: "CNY"}],
}));

export function decision() {
  return {
    status: "ok", currency: "CNY", quantity: 1, ship_to: "CN", comparable: true, reasons: [], decision_id: "example", conditions_version: "v1",
    rows: products.map((p, i) => ({
      product_id: p.product_id, sku_id: p.default_sku_id, spec: p.skus[0].spec, total_minor: i ? 18000 : 10000,
      matched: i ? ["金属"] : [], reasons: [], source: "catalog",
    })),
    delta: [{from_id: "P1001", to_id: "P1002", amount_minor: 8000, gains: ["金属"], losses: [],
      advice: "若新增匹配项值得这笔差价且能接受取舍，可选较贵款，否则选便宜款。"}],
    winner_ids: ["P1002"], expires_at: new Date(Date.now() + 5000).toISOString(),
    reason_refs: ["a","b"], offer_ids: ["a","b"], quote_versions: ["a","b"],
  };
}
