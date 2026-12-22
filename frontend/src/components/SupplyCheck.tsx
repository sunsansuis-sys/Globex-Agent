import { useEffect, useState } from "react";
import { productText } from "../lib/i18n";
import type { ProductCard } from "../types";
import { destination, type QuoteRequest } from "../lib/skuQuote";
import { money } from "./ProductCards";
import "./supplyCheck.css";

type Conditions = {product_id:string; quantity:number; currency:string; ship_to:string};
type Offer = Conditions & {
  sku_id:string; spec:string; platform:string; merchant:string; source:"merchant"|"reference"|"simulation";
  verification:"verified"|"partial"|"expired"|"unverified";
  quoted_at:string; expires_at:string; unit_minor:number; shipping_minor:number|null;
  tax_minor:number|null; total_minor:number|null; stock:number|null; deliverable:boolean|null;
  evidence_ref:string; external_product_id:string; external_sku_id:string; known_minor:number;
};
type Props = {product:ProductCard; request:QuoteRequest; skuId:string; allowSearch?:boolean};
const validAmount = (v:unknown) => typeof v==="number" && Number.isSafeInteger(v) && v>=0;
function matches(q:Offer, c:Conditions, skuId:string, product:ProductCard) {
  if (!q || q.product_id!==c.product_id || q.quantity!==c.quantity || q.currency!==c.currency ||
      q.ship_to!==c.ship_to || (skuId && q.sku_id!==skuId) ||
      !product.skus.some(s=>s.sku_id===q.sku_id && s.spec===q.spec)) return false;
  if (!["merchant","reference","simulation"].includes(q.source) ||
      !["verified","partial","expired","unverified"].includes(q.verification) ||
      ![q.merchant,q.platform,q.evidence_ref,q.external_product_id,q.external_sku_id].every(s=>typeof s==="string" && s.length>0) ||
      !Number.isFinite(Date.parse(q.quoted_at)) || !Number.isFinite(Date.parse(q.expires_at)) ||
      !validAmount(q.unit_minor) || ![q.stock,q.shipping_minor,q.tax_minor,q.total_minor].every(x=>x===null || validAmount(x)) ||
      !(typeof q.deliverable==="boolean" || q.deliverable===null)) return false;
  if (!validAmount(q.known_minor) || q.known_minor!==q.unit_minor*q.quantity+(q.shipping_minor??0)+(q.tax_minor??0)) return false;
  return q.total_minor===null || (q.source==="merchant" && q.verification==="verified" &&
    q.deliverable===true && q.stock!==null && q.stock>=q.quantity &&
    q.shipping_minor!==null && q.tax_minor!==null && q.total_minor===q.known_minor);
}

// 条件切换时卸载旧查询，迟到的响应不能覆盖新规格。
export default function SupplyCheck({product,skuId,request,allowSearch}:Props) {
  const conditions = {product_id:product.product_id,quantity:product.pricing?.quantity??1,
    currency:product.pricing?.currency||product.currency,ship_to:destination(product)};
  if (!conditions.ship_to || !skuId) return <small>请先确认规格和配送地区</small>;
  return <Panel key={JSON.stringify([conditions,skuId])} {...{product,skuId,request,allowSearch,conditions}}/>;
}

function Panel({conditions,skuId,request,allowSearch,product}:Props & {conditions:Conditions}) {
  const [rows,setRows]=useState<Offer[]>([]);
  const [pending,setPending]=useState(false);
  const [issue,setIssue]=useState("");
  async function check(all:boolean) {
    setPending(true);
    setIssue("");
    setRows([]);
    try {
      const response=await request(all?"/catalog/supply/search":"/catalog/supply/verify","POST",
        all?conditions:{...conditions,sku_id:skuId});
      if (response.status==="disabled") return setIssue("未启用商家接口，仅提供目录估价");
      if (response.status==="unmapped") return setIssue("暂无对应的商家规格");
      if (response.status==="unsupported") return setIssue("暂不支持该地区或币种");
      const list=all?response.quotes:[response.quote];
      if (response.status!=="ok" || !Array.isArray(list) || !list.length ||
          !list.every(q=>matches(q,conditions,all?"":skuId,product))) throw new Error();
      setRows(list);
    } catch {
      setIssue("供给核验失败，请稍后重试");
    } finally { setPending(false); }
  }
  return <section className="gx-supply" aria-label="供给核验">
    <small>{conditions.ship_to} · {conditions.currency} × {conditions.quantity}</small>
    <div className="gx-supply-actions">
      <button type="button" disabled={pending} onClick={()=>void check(false)}>查商家报价</button>
      {allowSearch && product.skus.length>1 &&
        <button type="button" disabled={pending} onClick={()=>void check(true)}>查看各规格报价</button>}
    </div>
    <div role="status">
      {pending && <small>核验中</small>}
      {issue && <small>{issue}</small>}
      {rows.map((row,i)=><OfferRow key={i} row={row}/>)}
      {!!rows.length && <small>仅供参考，下单意向仍使用目录估价</small>}
    </div>
  </section>;
}

function OfferRow({row:q}:{row:Offer}) {
  const until=Date.parse(q.expires_at);
  const [now,setNow]=useState(Date.now);
  useEffect(()=>{
    if (until<=now) return;
    const timer=setTimeout(()=>setNow(Date.now()),Math.min(2147483647,until-now));
    return ()=>clearTimeout(timer);
  },[until,now]);
  const stale=q.verification==="expired" || until<=now;
  const verified=q.source==="merchant" && q.verification==="verified" && q.total_minor!==null &&
    q.stock!==null && q.deliverable!==null;
  const price=(minor:number|null)=>minor===null?"待核实":money(minor/100,q.currency);
  return <article>
    <strong>{q.source==="simulation"?"模拟报价":q.source==="reference"?"外部参考":"商家报价"} · {productText(q.spec)}</strong>
    <div>{q.platform} · {q.merchant}</div>
    <small>{q.external_product_id} / {q.external_sku_id}</small>
    <div>{stale?"报价已过期":verified?"商家已核验":"待核实"}</div>
    <div>单价 {price(q.unit_minor)} · 库存 {q.stock??"待核实"}</div>
    <div>运费 {price(q.shipping_minor)} · 税费 {price(q.tax_minor)}</div>
    {!stale && <>
      {q.total_minor===null && <div>已知金额 {price(q.known_minor)}</div>}
      <b>{q.deliverable===false?"无法配送":q.stock!==null && q.stock<q.quantity?"库存不足":
        q.deliverable===null?"配送待核实":q.total_minor===null?"到手价待核实":<>含运税到手价 {price(q.total_minor)}</>}</b>
    </>}
    <small>{new Date(q.quoted_at).toLocaleString()} · <code title={q.evidence_ref}>{q.evidence_ref.slice(0,12)}</code></small>
  </article>;
}
