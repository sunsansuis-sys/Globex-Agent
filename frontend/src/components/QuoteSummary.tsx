import type { SkuQuote } from "../types";
import { scopeNames } from "../lib/skuQuote";
import { money } from "./ProductCards";
import "./quoteSummary.css";

export function QuoteSummary({ quote: q, issue }: { quote?: SkuQuote; issue?: string }) {
  return <div className="sku-quote" aria-live="polite">
    {q ? <>
      <span>{q.sku_id} · {q.quantity} 件 · 配送至 {q.ship_to} · {q.currency}</span>
      <div>商品单价 <b>{money(q.unit_major, q.currency)}</b></div>
      <div>商品合计 <b>{money(q.subtotal_major, q.currency)}</b></div>
      {q.landed_total_major !== undefined && q.freight_major !== undefined && q.tariff_major !== undefined
        ? <><span>运费 {money(q.freight_major, q.currency)} · 关税 {money(q.tariff_major, q.currency)}</span>
          <div>估算到手总价 <strong>{money(q.landed_total_major, q.currency)}</strong></div></>
        : <span>缺少运税规则，到手总价未知</span>}
      {q.price_max_major !== null && <span>{scopeNames[q.price_scope]}上限 {money(q.price_max_major, q.currency)}</span>}
      <small>{q.catalog_updated_at && <>目录更新 {q.catalog_updated_at} · </>}目录估算 · 非实付金额{q.currency !== q.source_currency && " · 商品合计按原币合计换算"}</small>
    </> : !issue && <span>正在核对当前规格和运税…</span>}
    {issue && <p role="alert">{issue}</p>}
  </div>;
}
