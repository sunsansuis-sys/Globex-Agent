import { useEffect, useRef, useState } from "react";
import { readProducts } from "../lib/commerceClient";
import { observe, type Observation } from "../lib/visualSearch";
import type { ProductCard } from "../types";
import { useMediaManifest } from "./CatalogMedia";
import { ProductImage, money } from "./ProductCards";
import Modal from "./Modal";
import Icon from "./Icon";
import "./visualSearch.css";

type Props = {
  sessionId?: string;
  request: (path:string, method?:string, body?:Record<string,unknown>)=>Promise<Record<string,unknown>>;
  onClose: ()=>void;
  onDetail: (product:ProductCard)=>void;
};
const fields = {
  query: ["品名或型号",".vf-query input"],
  spec: ["规格","input[data-spec]"],
  budget: ["预算","input[type=number]"],
  destination: ["配送地区","select"],
} as const;
type Proposal = {
  skip_token?:string; choice:string; change:"budget"|"spec"; amount:number; increase?:number;
  title?:string; proposed_spec?:string; retained:string[];
};
function readProposals(raw:unknown):Proposal[] {
  if(!Array.isArray(raw))return [];
  return raw.filter(p=>p && typeof p.choice==="string" && /^[a-f0-9]{64}$/.test(p.choice)
    && Number.isFinite(p.amount) && p.amount>=0 && p.currency==="CNY"
    && Array.isArray(p.retained) && p.retained.every((v:unknown)=>typeof v==="string")
    && ((p.change==="budget" && Number.isFinite(p.increase) && p.increase>0)
      || (p.change==="spec" && typeof p.title==="string" && typeof p.proposed_spec==="string"))).slice(0,2);
}
type Feedback = {skipped:string[]; fixed_budget:boolean};
const initialFeedback:Feedback={skipped:[],fixed_budget:false};
function token(value:unknown):value is string {
  return typeof value==="string" && /^[a-f0-9]{64}$/.test(value);
}
type Direction = {kind:string; count:number};
type Result = {directions?:Direction[]; tokens?:Record<string,string>; items:ProductCard[]; note:string; guidance?:string; field?:keyof typeof fields; proposals?:Proposal[]};
export default function VisualSearch({request,onClose,onDetail,sessionId}:Props) {
  const media=useMediaManifest();
  const form=useRef<HTMLFormElement>(null);
  const [query,setQuery]=useState(""), [country,setCountry]=useState("");
  const [feedback,setFeedback]=useState<Feedback>(initialFeedback);
  const [flexible,setFlexible]=useState(false);
  const [price,setPrice]=useState(""), [spec,setSpec]=useState("");
  const [image,setImage]=useState<Observation>(), [url,setUrl]=useState("");
  const [hint,setHint]=useState(""), [error,setError]=useState("");
  const [result,setResult]=useState<Result>(), [busy,setBusy]=useState("");
  const seq=useRef(0), picker=useRef<HTMLInputElement>(null);
  useEffect(()=>()=>{seq.current++},[]);
  useEffect(()=>()=>{if(url) URL.revokeObjectURL(url)},[url]);

  function clear() {
    setFeedback(initialFeedback);
    seq.current++; setImage(undefined);setHint("");setUrl("");setBusy("");
    setResult(undefined);setError("");
    if(picker.current) picker.current.value="";
  }
  async function select(file:File) {
    clear();
    const current=seq.current;
    setBusy("正在本机比对示意图…");
    try {
      const value=await observe(file,media);
      if(current!==seq.current)return;
      setImage(value);setUrl(URL.createObjectURL(file));
      if(!value.asset) setHint("没有足够相似的参考图，请补充关键词，改用文字检索。");
    } catch(e) {
      if(current!==seq.current)return;
      const message=e instanceof Error && /^(图片|本地|当前|请选择|没有)/.test(e.message) ? e.message : "无法读取此图";
      setHint(message+"。仍可使用文字检索。");
    } finally {if(current===seq.current)setBusy("")}
  }
  function skip(value:string){
    if(!token(value)||feedback.skipped.length>=20||feedback.skipped.includes(value))return;
    void search(undefined,{...feedback,skipped:[...feedback.skipped,value]});
  }
  async function search(offer?:Proposal,next=feedback,direction?:string) {
    if(busy || (!image?.asset && !query.trim()))return;
    setFeedback(next);
    const current=++seq.current;
    setBusy("正在核对目录和可售规格…");setResult(undefined);setError("");
    try {
      const response=await request("/catalog/visual-search","POST",{
        ...(sessionId?{session_id:sessionId}:{}),
        query:query.trim(),asset:direction?undefined:image?.asset,media_version:direction?undefined:image?.version,
        sku_spec:spec.trim()||undefined,ship_to:country||undefined,
        ...(direction?{category_choice:direction}:{}),
        ...(!direction && !image?.asset && flexible && spec.trim()?{flexible_spec:true}:{}),
        ...(!image?.asset?{feedback:next}:{}),
        ...(offer?{choice:offer.choice}:{}),
        price_scope:country?"landed":sessionId?undefined:"unit",price_max_major:price ? Number(price) : undefined,
      });
      if(current!==seq.current)return;
      const items=readProducts(response.hits);
      const tokens:Record<string,string>={};
      const raw=response.skip_tokens;
      if(raw && typeof raw==="object"){
        for(const [id,key] of Object.entries(raw))if(token(key))tokens[id]=key;
      }
      if(offer && response.reason==="negotiated"){
        if(items.length!==1 || readProposals([response.accepted])[0]?.choice!==offer.choice)
          throw new Error("方案核对失败，请重新检索。");
        if(offer.change==="budget")setPrice(String(offer.amount));
        else {setSpec(offer.proposed_spec!);setFlexible(false)}
        setResult({items,tokens,note:"已按所选方案重新核价，仅更新本次检索，尚未下单。"});
        return;
      }
      const note=response.mode==="need_text" ? "没有可用的参考商品，请补充文字或换图。"
        :response.mode==="text" ? (response.reason==="text_priority" ? "图片与文字条件不符或图内无合适选项，已优先采用文字中的编号、品类或排除条件。明确品牌和型号仍须匹配。" :
          image?.asset ? "图库已变化或无可用映射，本次仅按文字检索。" : "本次仅按文字检索。")
        :response.reason==="dedicated" ? "匹配到该商品的专属示意图。实际型号和规格仍需核对。"
        : "相似品类 · "+response.visual_type+"。多款商品共用此图，请通过详情核对型号及同款报价。";
      const recovery=response.recovery;
      if(recovery && typeof recovery==="object" && "message" in recovery && typeof recovery.message==="string"){
        const key="field" in recovery ? recovery.field : undefined;
        const field=typeof key==="string" && Object.prototype.hasOwnProperty.call(fields,key)
          ? key as keyof typeof fields : undefined;
        const directions:Direction[]="categories" in recovery && Array.isArray(recovery.categories)
          ? recovery.categories.filter(x=>x && typeof x.kind==="string" && Number.isInteger(x.count) && x.count>=0).slice(0,2):[];
        setResult({items,tokens,note,directions,guidance:recovery.message,field,
          proposals:items.length?[]:readProposals(response.proposals)});
      }else setResult({items,tokens,note});
    } catch(e) {
      if(current===seq.current)setError(e instanceof Error?e.message:"检索暂时不可用");
    } finally {if(current===seq.current)setBusy("")}
  }
  return <Modal title="以图找款" onClose={onClose}>
    <div className="visual-find">
      <h2>以图找款</h2>
      {sessionId && <p>沿用本轮预算与排除条件。如需改变条件，请返回聊天或新建任务。</p>}
      <p>图片只在浏览器内分析。目录使用示意图，外观相似不能证明同款。</p>
      <form ref={form} onSubmit={e=>{e.preventDefault();void search()}} onChange={()=>{setResult(undefined);setError("")}}>
        <div className="vf-input">
          <input type="file" className="sr-only" aria-label="选择本地图片" ref={picker} accept="image/jpeg,image/png"
            disabled={!!busy} onChange={e=>{const file=e.target.files?.[0];if(file)void select(file)}}/>
          <button className="vf-upload" type="button" disabled={!!busy} onClick={()=>picker.current?.click()}>
            {url?<img src={url} alt="所选图片预览"/>:<Icon name="plus"/>}
            <span>{url?"更换图片":"选择图片"}</span>
          </button>
          <div>
            <b>{image ? "画面主色 · "+image.color+"　轮廓 · "+image.shape : "可选 JPG 或 PNG，最大 6 MB"}</b>
            <p>{image ? "画面特征仅供参考，不代替商品规格。" : "建议使用背景简单的单件商品图，也可以只输入文字。"}</p>
            {(image || hint) && <button className="vf-remove" type="button" onClick={clear}>移除图片</button>}
          </div>
        </div>
        {hint && <p role="status" className="vf-hint">{hint}</p>}
        <fieldset disabled={!!busy}>
          <label className="vf-query">品名、品牌或型号<input maxLength={180} placeholder="例如 旅行背包、ML-01-3" value={query} onChange={e=>setQuery(e.target.value)}/></label>
          <label>规格文字<input data-spec="" maxLength={80} placeholder="可选，如 Black" value={spec} onChange={e=>{setSpec(e.target.value);setFlexible(false)}}/></label>
          <label>配送地区<select value={country} onChange={e=>{setCountry(e.target.value)}}>
            <option value="" disabled={!!price && !!country}>不限地区</option><option value="CN">中国</option><option value="US">美国</option>
            <option value="JP">日本</option><option value="SG">新加坡</option><option value="EU">欧盟</option>
          </select></label>
          <label>{country?"到手价":"单价"}上限（元）<input type="number" min="0" max="100000000" step=".01" placeholder="不限" value={price} onChange={e=>setPrice(e.target.value)}/></label>
          {price && country && <small>更换地区将按原上限重新核算到手价。清空上限后可取消地区。</small>}
          {!image?.asset && spec.trim() && <label className="vf-flex">
            <input type="checkbox" checked={flexible} onChange={e=>setFlexible(e.target.checked)}/>
            规格可协商，缺少匹配时可建议其他规格
          </label>}
          <button className="vf-submit" disabled={!image?.asset&&!query.trim()} type="submit"><Icon name="search"/>{image?.asset?(query.trim()?"图文联合检索":"查找相似款"):"文字检索"}</button>
        </fieldset>
      </form>
      {(feedback.skipped.length>0 || feedback.fixed_budget) && <div className="vf-hint">
        本次文字选购已排除 {feedback.skipped.length} 款{feedback.fixed_budget?"，不建议提高预算":""}。修改条件后仍保留，关闭窗口后清除。
        <button className="vf-remove" type="button" disabled={!!busy}
          onClick={()=>{setFeedback(initialFeedback);setResult(undefined);setError("")}}>清除本轮反馈</button>
      </div>}
      <div aria-live="polite">
        {busy && <p>{busy}</p>}{error && <p role="alert">{error}</p>}
        {result && <><p className="vf-note">{result.note}</p>
          {result.guidance ? <div className="vf-hint">{result.guidance}
            {result.field && <button type="button" className="vf-remove" onClick={()=>{
              if(result.field) form.current?.querySelector<HTMLElement>(fields[result.field][1])?.focus();
            }}>核对{fields[result.field][0]}</button>}
          </div> : !result.items.length && <p>未找到符合条件的商品。请检查型号、规格、配送范围和预算。</p>}
          {!!result.directions?.length && <section className="vf-options">
            <strong>请选择要找的品类，保留原预算与配送条件</strong>
            {result.directions.map(d=><button className="vf-submit" type="button" key={d.kind}
              disabled={!!busy || !d.count} onClick={()=>void search(undefined,feedback,d.kind)}>
              {d.kind} · 初筛 {d.count} 款
            </button>)}
          </section>}
          {!!result.proposals?.length && <section className="vf-options">
            <strong>可选方案 · 仅用于重新检索</strong>
            {result.proposals.map(p=><div key={p.choice}>
              {p.change==="spec"?<>
                <b>{p.title}</b>
                <p>规格由「{spec}」改为「{p.proposed_spec}」，保留原预算。</p>
              </>:<p>保留其他条件，预算由 {price} 元增加 {p.increase} 元。</p>}
              <p>{country?"一件到手估算":"商品单价"} {money(p.amount,"CNY")}
                {p.retained.length>0 && " · 保留 "+p.retained.join("、")}</p>
              <button type="button" className="vf-submit" onClick={()=>void search(p)}>
                {p.change==="spec"?"选择此规格并核价":"同意调整预算并核价"}
              </button>
              {p.change==="budget" ? <button type="button" className="vf-remove"
                onClick={()=>void search(undefined,{...feedback,fixed_budget:true})}>不提高预算</button>
                : token(p.skip_token) && feedback.skipped.length<20 && <button type="button" className="vf-remove"
                  onClick={()=>skip(p.skip_token!)}>排除这款，换一款</button>}
            </div>)}
            <button type="button" className="vf-remove" onClick={()=>setResult({...result,proposals:[]})}>保留原条件</button>
          </section>}
          {result.items.map(item=><div key={item.product_id}><button className="vf-match" onClick={()=>onDetail(item)}>
            <span className="vf-photo"><ProductImage product={item}/></span>
            <span><b>{item.title}</b><small>{item.brand} · {item.evidence?.model_code && item.evidence.model_code+" · "}{item.product_id} · {item.skus.find(s=>s.sku_id===item.default_sku_id)?.spec} · 图片仅示意</small></span>
            <span className="vf-cost">{country ? (item.pricing?.landed_total_major!=null ? money(item.pricing.landed_total_major,item.currency) : "待核价") : money(item.price_major,item.currency)}
              <small>{country?"一件到手估算":"商品单价"}</small></span>
          </button>
          {token(result.tokens?.[item.product_id]) && feedback.skipped.length<20 && <button type="button" className="vf-remove"
            onClick={()=>skip(result.tokens![item.product_id])}>排除这款，换一款</button>}</div>)}</>}
      </div>
    </div>
  </Modal>;
}
