import { useEffect, useRef, useState } from "react";
import type { ProductCard } from "../types";
import { currencies, destinations, productText, ui } from "../lib/i18n";
import type { Requirements } from "../lib/requirements";
import { destination, scopeNames, type QuoteRequest } from "../lib/skuQuote";
import { money } from "./ProductCards";

type Row = { product_id: string; sku_id: string; spec: string; matched: string[]; reasons: string[];
  source: string; total_minor: number | null };
type Delta = { from_id: string; to_id: string; amount_minor: number; gains: string[]; losses: string[]; advice: string };
type Result = { status: string; comparable: boolean; rows: Row[]; delta: Delta[]; reasons: string[];
  winner_ids: string[]; reason_refs: string[]; quote_versions: string[]; offer_ids: string[];
  expires_at: string | null; conditions_version: string; decision_id: string };

function skuId(p: ProductCard) {
  return p.default_sku_id || p.pricing?.sku_id || "";
}
function strings(value: unknown): value is string[] {
  return Array.isArray(value) && value.every(s => typeof s === "string");
}

// 服务端给出差价及取舍，前端仅校验绑定和整数分的一致性。
function valid(result: unknown, products: ProductCard[]): result is Result {
  const r = result as Result;
  if (!r || r.status !== "ok" || typeof r.comparable !== "boolean" || !Array.isArray(r.rows)
    || r.rows.length !== products.length || !strings(r.reasons) || !strings(r.winner_ids)
    || !Array.isArray(r.delta) || !r.rows.every((row, i) => row && row.product_id === products[i].product_id
      && row.sku_id === skuId(products[i]) && strings(row.matched) && strings(row.reasons)
      && typeof row.spec === "string" && (row.total_minor === null ||
        (Number.isSafeInteger(row.total_minor) && row.total_minor >= 0)))
    || ![r.offer_ids, r.quote_versions, r.reason_refs].every(list => strings(list) && list.length === products.length)
    || typeof r.decision_id !== "string" || typeof r.conditions_version !== "string") return false;
  if (!r.comparable) return !!r.reasons.length && !r.winner_ids.length && !r.delta.length;
  const totals = new Map(r.rows.map(row => [row.product_id, row.total_minor]));
  const pairs = new Set<string>();
  return !!r.expires_at && Number.isFinite(Date.parse(r.expires_at)) && !r.reasons.length
    && [r.decision_id, r.conditions_version, ...r.offer_ids, ...r.quote_versions, ...r.reason_refs].every(Boolean)
    && r.rows.every((row, i) => row.total_minor !== null && !row.reasons.length
      && ["merchant", "catalog"].includes(row.source)
      && products[i].skus.some(s => s.sku_id === row.sku_id && s.spec === row.spec))
    && r.winner_ids.length > 0 && r.winner_ids.every(id => totals.has(id))
    && new Set(r.winner_ids).size === r.winner_ids.length
    && r.delta.length === products.length * (products.length - 1) / 2 && r.delta.every(d => {
      const from = totals.get(d.from_id), to = totals.get(d.to_id);
      const pair = [d.from_id, d.to_id].sort().join("/");
      if (from == null || to == null || d.from_id === d.to_id || pairs.has(pair)) return false;
      pairs.add(pair);
      return d.amount_minor === to - from && d.amount_minor >= 0 && strings(d.gains)
        && strings(d.losses) && typeof d.advice === "string";
    });
}

function Outcome({result, currency}: {result: Result; currency: string}) {
  const until = result.expires_at ? Date.parse(result.expires_at) : 0;
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    if (!result.comparable || until <= now) return;
    const refresh = () => setNow(Date.now());
    const timer = setTimeout(refresh, Math.min(2147483647, until - now));
    document.addEventListener("visibilitychange", refresh);
    return () => { clearTimeout(timer); document.removeEventListener("visibilitychange", refresh); };
  }, [until, now, result]);
  if (result.comparable && until <= now) return <b>报价已过期</b>;
  const letter = (id: string) => "ABC"[result.rows.findIndex(row => row.product_id === id)];
  const price = (amount: number) => money(amount / 100, currency);
  return <div className="comparison-result">
    <b>{result.comparable
      ? <>{result.winner_ids.length > 1 ? "并列" : "建议选择"} · {result.winner_ids.map(letter).join(" / ")}</>
      : <>暂不可比 · {result.reasons.map(ui).join(" / ")}</>}</b>
    {result.rows.some(r => r.source === "catalog") && <small>目录估价，非实时报价，不保证可购买。</small>}
    {result.rows.map(row => <div key={row.product_id}>
      <b>{letter(row.product_id)}</b> · {productText(row.spec)} · {row.source === "merchant" ? "商家报价" : row.source === "catalog" ? "目录估价" : "待核实"}
      {row.reasons.length ? <> · {row.reasons.map(ui).join(" / ")}</> : row.total_minor !== null &&
        result.comparable && <> · {price(row.total_minor)}</>}
      {!!row.matched.length && <> · 匹配项 {row.matched.map(productText).join(" / ")}</>}
    </div>)}
    {result.comparable && result.delta.map(d => <p key={d.from_id + d.to_id}>
      <b>{letter(d.from_id)} → {letter(d.to_id)} · 多付 {price(d.amount_minor)}</b>
      {!!d.gains.length && <> · 新增满足 {d.gains.map(productText).join(" / ")}</>}
      {!!d.losses.length && <> · 不再满足 {d.losses.map(productText).join(" / ")}</>}
      <br/>{ui(d.advice)}
    </p>)}
    <details><summary>比较依据</summary>
      <small>{result.decision_id} · {result.conditions_version}</small>
      {result.rows.map((row, i) => <small key={row.product_id}>
        {letter(row.product_id)} · {row.sku_id} · {result.offer_ids[i]} · {result.quote_versions[i]} · {result.reason_refs[i]}
      </small>)}
    </details>
  </div>;
}

type Props = {products: ProductCard[]; sameModel: boolean; request: QuoteRequest; requirements?: Requirements};
export default function ComparisonDecision({products, sameModel, request, requirements}: Props) {
  const first = products[0], terms = requirements?.terms;
  const budget = terms ? terms.price_max_major : first.pricing?.price_max_major;
  const scope = (terms ? terms.price_scope : first.pricing?.price_scope) ?? "unit";
  const [currency, setCurrency] = useState(terms?.target_currency || first.currency);
  const [country, setCountry] = useState(terms?.ship_to || destination(first));
  const [quantity, setQuantity] = useState(String(terms?.quantity ?? first.pricing?.quantity ?? 1));
  const [priority, setPriority] = useState("price");
  const [preferences, setPreferences] = useState<string[]>([]);
  const options = Array.from(new Set(products.flatMap(p => [
    p.brand, p.origin_country, ...(p.material_tags || []), p.evidence?.model_code,
    p.skus.find(s => s.sku_id === skuId(p))?.spec,
  ]).filter((v): v is string => !!v && v.length <= 64)));
  const [state, setState] = useState<"pending" | "error" | "disabled" | Result>();
  const revision = useRef(0);
  function invalidate() {
    revision.current++;
    setState(undefined);
  }
  async function compare() {
    const attempt = ++revision.current;
    setState("pending");
    try {
      const response = await request("/catalog/compare", "POST", {
        items: products.map(p => ({product_id: p.product_id, sku_id: skuId(p)})),
        same_model: sameModel, currency, quantity: Number(quantity), ship_to: country,
        preferences, priority, size: terms?.size, color: terms?.color,
        required_material_tags: terms?.required_material_tags, excluded_material_tags: terms?.excluded_material_tags,
        budget_minor: budget == null ? undefined : Math.round(budget * 100), price_scope: scope,
        conditions_version: requirements ? requirements.taskId + ":" + requirements.revision : "",
      });
      if (attempt === revision.current) setState(response.status === "disabled" ? "disabled" :
        response.currency === currency && response.ship_to === country && response.quantity === Number(quantity)
        && valid(response, products) ? response : "error");
    } catch {
      if (attempt === revision.current) setState("error");
    }
  }
  const ready = country && products.every(skuId) && Number.isInteger(+quantity) && +quantity > 0 && +quantity <= 10000;
  return <section className="comparison-decision" aria-label="统一条件重查">
    <div className="comparison-controls" onChangeCapture={invalidate}>
      <label>配送地区<select value={country} onChange={e => setCountry(e.target.value)}>
        {Object.entries(destinations).map(([id, name]) => <option key={id} value={id}>{ui(name)}</option>)}
      </select></label>
      <label>币种<select value={currency} disabled={budget != null} onChange={e => setCurrency(e.target.value)}>
        {currencies.map(code => <option key={code}>{code}</option>)}
      </select></label>
      <label>购买数量<input type="number" min="1" max="10000" value={quantity}
        onChange={e => setQuantity(e.target.value)}/></label>
      <label>优先考虑<select value={priority} onChange={e => setPriority(e.target.value)}>
        <option value="price">价格优先</option><option value="match">匹配优先</option>
      </select></label>
      <button type="button" disabled={!ready || state === "pending"} onClick={compare}>统一条件重查</button>
    </div>
    {budget != null && <small>预算上限 · {scopeNames[scope]} · {money(budget, currency)}</small>}
    {!products.every(skuId) && <small>请先确认规格和配送地区</small>}
    {!!options.length && <div className="comparison-prefs">匹配项
      {options.map(value => {
        const index = preferences.indexOf(value);
        return <button key={value} type="button" aria-pressed={index >= 0} disabled={index < 0 && preferences.length >= 10}
          onClick={() => {
            invalidate();
            setPreferences(index >= 0 ? preferences.filter(p => p !== value) : [...preferences, value]);
          }}>{index >= 0 && (index + 1) + " · "}{productText(value)}</button>;
      })}
    </div>}
    <div role="status">
      {state === "disabled" ? "未启用统一重查，仅显示目录快照。" :
        state === "pending" ? "核验中" : state === "error" ? "比较失败，请稍后重试" :
        state && <Outcome result={state} currency={currency}/>}
    </div>
  </section>;
}
