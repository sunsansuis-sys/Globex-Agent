import {createContext,useContext,useEffect,useRef,useState,type ReactNode} from "react";
import {createPortal} from "react-dom";
import {currencies,destinations,productText,usePreferences} from "../lib/i18n";
import {bundleLabels,bundleReasons} from "../lib/bundleLabels";
import {toggleAction,sameSku,syncBundle,type Bundle,type Entry,type Request,type Result,type Snapshot} from "../lib/bundle";
import type {ProductCard} from "../types";
import "./bundle.css";

const AddContext=createContext<((product:ProductCard)=>void)|null>(null);

export function BundleAdd({product}:{product:ProductCard}){
  const add=useContext(AddContext);
  const t=bundleLabels(usePreferences().locale);
  return add && product.skus.length>0 ? <button className="bundle-button" onClick={()=>add(product)}>＋ {t("add")}</button> : null;
}

export function BundleWorkspace({request,task,children}:{request:Request;task:string;children:ReactNode}){
  const t=bundleLabels(usePreferences().locale);
  const [snapshot,setSnapshot]=useState<Snapshot|null>(null);
  const [editor,setEditor]=useState<ProductCard|null|false>(false);
  const [failure,setFailure]=useState<"changed"|"failed"|null>(null);
  const [pending,setPending]=useState(false);
  const sequence=useRef(0);
  async function sync(plan?:Bundle){
    const id=++sequence.current;
    setPending(true);
    try {
      const next=await syncBundle(request,task,plan && snapshot?{revision:snapshot.revision,plan}:undefined);
      if (sequence.current!==id) return;
      setSnapshot(next);
      setFailure(null);
      setEditor(current=>current===false?false:null);
    } catch(error){
      if (sequence.current!==id) return;
      const status=(error as {status?:number})?.status;
      if (status===404 || status===403 || status===401) {
        setSnapshot(null);
        setEditor(false);
        setFailure(null);
      } else setFailure(old=>status===409 || old==="changed"?"changed":"failed");
    } finally { if(sequence.current===id)setPending(false); }
  }
  useEffect(()=>{
    if(task)void sync();
    return ()=>{++sequence.current;};
  },[request,task]);
  return <AddContext.Provider value={snapshot?setEditor:null}>
    {snapshot && !!snapshot.plan?.items.length && <button className="bundle-button" onClick={()=>setEditor(null)}>
      {t("plan")} · {snapshot.plan.items.length} / 5
    </button>}
    {!snapshot && failure && <button className="bundle-button" disabled={pending} onClick={()=>sync()}>{t("plan")} · {t(failure)}</button>}
    {children}
    {snapshot && editor!==false && createPortal(
      <Editor key={snapshot.revision} snapshot={snapshot} product={editor} pending={pending} failure={failure}
        onClose={()=>setEditor(false)} onSync={sync}/>,document.body)}
  </AddContext.Provider>;
}

function Editor({snapshot,product,pending,failure,onClose,onSync}:{
  snapshot:Snapshot;product:ProductCard|null;pending:boolean;failure:"failed"|"changed"|null;
  onClose:()=>void;onSync:(plan?:Bundle)=>void;
}){
  const {locale,shipTo}=usePreferences();
  const t=bundleLabels(locale);
  const dialog=useRef<HTMLDialogElement>(null);
  useEffect(()=>{
    const el=dialog.current!;
    el.showModal();
    return ()=>el.close();
  },[]);
  const [draft,setDraft]=useState<Bundle>(()=>snapshot.plan??{
    ship_to:product?.pricing?.ship_to||shipTo||"CN",currency:product?.currency||"CNY",budget_minor:0,items:[]
  });
  const [budget,setBudget]=useState(snapshot.plan?String(snapshot.plan.budget_minor/100):"");
  const skus=product?.skus.filter(s=>!product.eligible_sku_ids || product.eligible_sku_ids.includes(s.sku_id))??[];
  const [sku,setSku]=useState(skus.find(s=>s.sku_id===product?.default_sku_id)?.sku_id??skus[0]?.sku_id??"");
  const [target,setTarget]=useState("");
  const [added,setAdded]=useState(false);
  const adding=product && !added;
  const candidate={product_id:product?.product_id??"",sku_id:sku};
  const entry=draft.items.find(i=>i.item_id===target);
  const canAdd=sku && (entry?entry.candidates.length<5 && !entry.candidates.some(c=>sameSku(c,candidate)):draft.items.length<5);
  const result=draft===snapshot.plan && budget===String(draft.budget_minor/100)?snapshot.result:null;
  function patch(item:Entry,values:Partial<Entry>){
    setDraft({...draft,items:draft.items.map(i=>i===item?{...i,...values}:i)});
  }
  function insert(){
    if (!canAdd || !product) return;
    if(entry)patch(entry,{candidates:[...entry.candidates,candidate]});
    else setDraft({...draft,items:[...draft.items,{
      item_id:crypto.randomUUID(),purpose:(product.category||product.title).slice(0,64),
      quantity:Math.min(10000,Math.max(1,product.pricing?.quantity??1)),required:true,owned:false,candidates:[candidate]
    }]});
    setAdded(true);
  }
  const format=new Intl.NumberFormat(locale,{style:"currency",currency:draft.currency,maximumFractionDigits:2});
  const amount=(value:number|null)=>value==null?t("unknown"):format.format(value/100);
  return <dialog className="bundle-editor" ref={dialog} aria-label={t("plan")} onCancel={e=>{e.preventDefault();if(!pending)onClose();}}>
    <header><strong>{t("plan")} · {draft.items.length} / 5</strong>
      <button disabled={pending} onClick={onClose}>{t("close")}</button></header>
    <p>{t("note")}</p>
    <p>{t("hint")}</p>
    <form onSubmit={e=>{
      e.preventDefault();
      if(!pending && !adding && failure!=="changed")onSync({...draft,budget_minor:Math.round(Number(budget)*100)});
    }}>
      <fieldset disabled={pending}>
        {adding && <section>
          <strong>{productText(product.title)}</strong>
          <select aria-label="SKU" value={sku} onChange={e=>setSku(e.target.value)}>
            {skus.map(s=><option key={s.sku_id} value={s.sku_id}>{productText(s.spec)} · {s.sku_id}</option>)}
          </select>
          <select aria-label={t("alternate")} value={target} onChange={e=>setTarget(e.target.value)}>
            <option value="">{t("newItem")} · {draft.items.length}/5</option>
            {draft.items.map((i,n)=><option key={i.item_id} value={i.item_id}>{n+1}. {i.purpose} · {i.candidates.length}/5</option>)}
          </select>
          <button type="button" disabled={!canAdd} onClick={insert}>{!canAdd?t("unavailable"):target?t("alternate"):t("newItem")}</button>
        </section>}
        <div className="bundle-line">
          <label>{t("budget")} <input type="number" min="0" max="1000000000" step=".01" required value={budget} onChange={e=>setBudget(e.target.value)}/></label>
          <select aria-label="ISO 4217" value={draft.currency} onChange={e=>{setDraft({...draft,currency:e.target.value});setBudget("");}}>
            {currencies.map(c=><option key={c}>{c}</option>)}
          </select>
          <label>{t("region")} <select value={draft.ship_to} onChange={e=>setDraft({...draft,ship_to:e.target.value})}>
            {[...new Set([...Object.keys(destinations),draft.ship_to])].filter(Boolean).map(d=><option key={d}>{d}</option>)}
          </select></label>
        </div>
        {draft.items.map((item,index)=>{
          const row=result?.rows.find(r=>r.item_id===item.item_id);
          return <section key={item.item_id}>
            <div className="bundle-line">
              <label>{index+1}. {t("purpose")} <input required pattern=".*\S.*" maxLength={64} value={item.purpose} onChange={e=>patch(item,{purpose:e.target.value})}/></label>
              <label>{t("quantity")} <input required type="number" min={1} max={10000} value={item.quantity||""} onChange={e=>patch(item,{quantity:Number(e.target.value)})}/></label>
              {(["required","owned"] as const).map(key=><label key={key}><input type="checkbox" checked={item[key]} onChange={()=>patch(item,{[key]:!item[key]})}/> {t(key)}</label>)}
              <button type="button" disabled={item.candidates.some(c=>c.action==="keep")} onClick={()=>{setTarget("");setDraft({...draft,items:draft.items.filter(i=>i!==item)});}}>{t("remove")}</button>
            </div>
            {result?.conflicts.includes(item.item_id) && <p role="alert">{t("conflict")}</p>}
            {item.candidates.map(c=>{
              const offer=snapshot.result?.offers.find(o=>o.item_id===item.item_id && sameSku(c,o));
              const active=row && sameSku(row,c);
              const reasons=result && bundleReasons(locale,[...(offer?.reasons??[]),...(active?row.reasons??[]:[])],item.purpose);
              return <div key={JSON.stringify([c.product_id,c.sku_id])} className="bundle-option">
                <strong>{active && "✓ "+t("selected")+" · "}{productText(offer?.title || (product?.product_id===c.product_id?product.title:c.product_id))} {productText(offer?.spec)} · {c.sku_id}</strong>
                {result && offer?.error && <p role="alert">{t(offer.error)}</p>}
                {reasons && <p className="bundle-reasons">{t(active?"why":"basis")} · {reasons}</p>}
                {active && <p>{t("subtotal")} {amount(row.subtotal_minor)} · {t("freight")} {amount(row.shipping_minor)} · {t("tax")} {amount(row.tax_minor)}</p>}
                <div className="bundle-line">
                  {(["prefer","keep","exclude"] as const).map(action=>
                    <button key={action} type="button" aria-pressed={c.action===action}
                      onClick={()=>patch(item,{candidates:toggleAction(item,c,action)})}>
                      {c.action===action?"✓ ":""}{t(action)}
                    </button>)}
                  {item.candidates.length>1 && <button type="button" disabled={c.action==="keep"}
                    onClick={()=>patch(item,{candidates:item.candidates.filter(a=>a!==c)})}>{t("remove")}</button>}
                </div>
              </div>;
            })}
          </section>;
        })}
        {result && <Summary result={result} amount={amount}/>}
        <footer>
          {failure && <p role="alert">{t(failure)}</p>}
          {failure==="changed" ? <button type="button" onClick={()=>onSync()}>{t("reload")}</button> :
            <button type="submit" disabled={!!adding}>{!result && t("draft")+" · "}{t("save")}</button>}
        </footer>
      </fieldset>
    </form>
  </dialog>;
}

function Summary({result:r,amount}:{result:Result;amount:(value:number|null)=>string}){
  const t=bundleLabels(usePreferences().locale);
  return <section role="status">
    <strong>{t(r.status)}</strong>
    <p>{t("subtotal")} {amount(r.subtotal_minor)} · {t("freight")} {amount(r.shipping_minor)} · {t("tax")} {amount(r.tax_minor)}</p>
    <strong>{t("total")} {amount(r.total_minor??r.estimated_total_minor)} · {t("remaining")} {amount(r.remaining_minor)}</strong>
  </section>;
}
