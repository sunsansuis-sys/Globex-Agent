import { useEffect, useState } from "react";
import type { LandedPrice, PriceScope, ProductCard, SkuQuote } from "../types";

export const scopeNames = { unit: "商品单价", subtotal: "商品合计", landed: "含运税到手价" };
export type QuoteRequest = (path: string, method: string, body: Record<string, unknown>) => Promise<Record<string, unknown>>;
const amount = (n: unknown): n is number => typeof n === "number" && n >= 0 &&
  Number.isSafeInteger(Math.round(n * 100)) && Math.round(n * 100) / 100 === n;

export function validQuote(value: unknown): value is SkuQuote {
  if (!value || typeof value !== "object") return false;
  const q = value as SkuQuote;
  if (typeof q.quote_id !== "string" || !/^[a-f0-9]{64}$/.test(q.quote_id)
    || typeof q.product_id !== "string" || typeof q.sku_id !== "string" || typeof q.spec !== "string"
    || !/^[A-Z]{3}$/.test(q.currency) || !/^[A-Z]{3}$/.test(q.source_currency)
    || !Number.isSafeInteger(q.source_unit_minor) || q.source_unit_minor < 0
    || !Number.isInteger(q.quantity) || q.quantity < 1 || q.quantity > 10000
    || !amount(q.unit_major) || !amount(q.subtotal_major)
    || !["unit", "subtotal", "landed"].includes(q.price_scope)
    || (q.price_max_major !== null && !amount(q.price_max_major))
    || (q.ship_to !== null && !/^[A-Z]{2}$/.test(q.ship_to))) return false;
  // 同币种按分核对，跨币种合计由原币合计一次换汇，不按显示单价相乘。
  if (q.currency === q.source_currency &&
      (q.unit_major !== q.source_unit_minor / 100 ||
       q.subtotal_major !== q.source_unit_minor * q.quantity / 100)) return false;
  if (q.landed_total_major !== undefined &&
      (!q.ship_to || !amount(q.landed_total_major) || !amount(q.freight_major) || !amount(q.tariff_major)
        || Math.round(q.landed_total_major * 100) !== Math.round(q.subtotal_major * 100)
          + Math.round(q.freight_major * 100) + Math.round(q.tariff_major * 100))) return false;
  const basis = { unit: q.unit_major, subtotal: q.subtotal_major, landed: q.landed_total_major }[q.price_scope];
  return q.within_budget === (q.price_max_major === null || basis === undefined ? null : basis <= q.price_max_major);
}

export function landedFrom(q?: SkuQuote): LandedPrice | undefined {
  if (!q?.ship_to || q.landed_total_major === undefined || q.freight_major === undefined ||
      q.tariff_major === undefined || q.tariff_rate === undefined || q.de_minimis_applied === undefined) return;
  return { ship_to: q.ship_to, subtotal_major: q.subtotal_major, currency: q.currency,
    freight_major: q.freight_major, tariff_major: q.tariff_major, tariff_rate: q.tariff_rate,
    de_minimis_applied: q.de_minimis_applied, landed_total_major: q.landed_total_major };
}

export function destination(product: ProductCard) {
  return product.pricing?.ship_to || product.landed_price?.ship_to ||
    (product.ships_to?.includes("CN") ? "CN" : product.ships_to?.[0] || "");
}

export function useSkuQuote(request: QuoteRequest | undefined, product: ProductCard, skuId: string,
    quantity: number, country: string, currency = product.currency,
    scope: PriceScope = product.pricing?.price_scope ?? "unit", limit = product.pricing?.price_max_major ?? null) {
  const sku = product.skus.find(s => s.sku_id === skuId);
  const key = JSON.stringify({ product_id: product.product_id, sku_id: skuId, quantity,
    ship_to: country, target_currency: currency, price_scope: scope, price_max_major: limit });
  const [result, setResult] = useState<{ key: string; quote?: SkuQuote; error?: string }>();
  const ready = !!sku && !!country && Number.isInteger(quantity) && quantity > 0 && quantity <= 10000
    && (limit === null || amount(limit));
  useEffect(() => {
    setResult(undefined);
    if (!ready || !request) return;
    let active = true;
    const timer = setTimeout(async () => {
      try {
        const input = JSON.parse(key);
        const { pricing: q } = await request("/confirmations/quote", "POST", input);
        if (!validQuote(q) || q.sku_id !== input.sku_id || q.product_id !== input.product_id ||
          q.quantity !== input.quantity || q.ship_to !== input.ship_to || q.currency !== input.target_currency ||
          q.price_scope !== input.price_scope || q.price_max_major !== input.price_max_major ||
          q.spec !== sku?.spec || q.source_currency !== sku.currency ||
          q.source_unit_minor !== Math.round(sku.price_major * 100))
          throw new Error("商品规格或价格已变化，请刷新商品后重新核价。");
        if (active) setResult({ key, quote: q });
      } catch (error) {
        if (active) setResult({ key, error: error instanceof Error ? error.message : "核价暂不可用" });
      }
    }, 120);
    return () => { active = false; clearTimeout(timer); };
  }, [key, ready, request, sku]);
  const current = ready && result?.key === key ? result : undefined;
  const q = current?.quote;
  const issue = current?.error || (q && limit !== null && !q.within_budget
    ? q.within_budget === false ? "超过所选预算，请调整规格、数量或地区。" : "无法核验含运税预算。"
    : undefined);
  return { quote: q, issue, blocked: !q || !!issue };
}
