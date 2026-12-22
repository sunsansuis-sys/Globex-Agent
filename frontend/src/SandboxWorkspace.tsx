import {preferences as gxPreferences} from "./lib/i18n";
import { useCallback, useEffect, useRef, useState } from "react";
import "./sandbox.css";

type Offer = { price_minor: number; stock: number };
type Event = { version: number; at: number; action: string; amount_minor: number; stock: Record<string, number> };
type Sale = { id: string; version: number; state: string; actions: string[]; history: Event[]; refunded_minor: number };
type Card = {
  buyer_order?: string | null; buyer_reversed?: boolean;
  id: string; snapshot_hash: string; status: string; sale?: Sale;
  checkout: { id: string; expires_at: string; totals: {amount: number}[]; line_items: {item: {id: string; unit_amount: number}}[] };
};
type Overview = {
  sandbox: true; fresh: boolean; snapshot: string; observed: number | null; max_age: number; revision: number;
  stock: Record<string, Offer>; differences: {sku: string; before: Offer | null; after: Offer | null}[];
  issues: string[]; approvals: Card[]; captured_minor: number; refunded_minor: number; net_minor: number;
};
type Command = {action: string; [key: string]: unknown};
const labels: Record<string, string> = {
  pending: "等待确认", stale: "报价已失效", executing: "处理中", uncertain: "结果待核", rejected: "已拒绝",
  completed: "已结算", paid: "待发货", shipped: "运输中", delivered: "已签收", returning: "退货途中",
  received: "退货已入库", refunded: "已全额退款", cancelled: "已取消并退款",
  settle: "模拟结算", ship: "模拟发货", deliver: "模拟签收", return: "申请退货",
  receive: "确认退货入库", refund: "全额退款", cancel: "取消并全额退款",
};
const errors: Record<string, string> = {
  uncertain:"结算结果待查", approval:"审批与商家回执不符", unmatched:"存在未匹配的商家订单",
  missing_receipt:"商家订单与结算回执数量不符", sequence:"事件次序异常", order_state:"履约或退款状态不符",
  movement:"模拟资金或库存流水不符", orphan_event:"存在无订单流水", inventory:"账面与商家库存不符",
  receipt:"订单与报价不符", amount:"订单金额不符", revision:"库存版本异常",
};
const names: Record<string, string> = {"demo-backpack-black":"黑色双肩包", "demo-cup":"随行杯"};
const yuan = (value: number) => (value < 0 ? "−¥" : "¥") + (Math.abs(value)/100).toFixed(2);
const time = (seconds: number) => new Date(seconds*1000).toLocaleTimeString(gxPreferences().locale, {hour12:false});
const describe = (offer: Offer | null) => offer ? yuan(offer.price_minor) + " · " + offer.stock + " 件" : "未收录";

export async function requestSimulation(command?: Command): Promise<Overview> {
  const res = await fetch("/simulation", {
    method: command ? "POST" : "GET", credentials:"omit", redirect:"error",
    headers: {"X-Globex-Sandbox":"local", "Content-Type":"application/json"},
    body: command ? JSON.stringify(command) : undefined,
  });
  const data = await res.json();
  if (!res.ok || data.sandbox !== true) throw new Error(typeof data.detail === "string" ? data.detail : "未连接本机工作台");
  return data;
}

export default function SandboxWorkspace() {
  const [data, setData] = useState<Overview>();
  const [selection, setSelection] = useState<string[]>([]);
  const [confirm, setConfirm] = useState<{id:string; title:string; command:Command}>();
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  const [blocked, setBlocked] = useState(false);
  const [now, setNow] = useState(Date.now());
  const active = useRef(false);
  const run = useCallback(async (command?: Command) => {
    if (active.current) return;
    active.current = true;
    setBusy(true); setConfirm(undefined); setMessage("");
    try {
      const result = await requestSimulation(command);
      setData(result); setNow(Date.now());
      setBlocked(false);
      if (command) setSelection([]);
    } catch (error) {
      setBlocked(true);
      setMessage((error instanceof Error && !(error instanceof SyntaxError) ? error.message : "连接失败") + "。请先查单对账，避免重复提交。");
    } finally {
      setBusy(false); active.current = false;
    }
  }, []);
  useEffect(() => {
    void run();
    const interval = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(interval);
  }, [run]);
  const fresh = !!data?.fresh && data.observed !== null && now < (data.observed + data.max_age)*1000;
  const locked = busy || blocked || !!data?.issues.length;
  return <main className="sim-desk">
    <header><div><small>GLOBEX　/　离线演练</small><h1>商家与订单沙箱</h1>
      <p>仅使用合成库存和模拟资金。不会扣款、寄送商品或修改买家订单。</p></div>
      <button disabled={busy} onClick={() => void run({action:"reconcile"})}>{busy ? "读取中…" : "查单对账"}</button>
    </header>
    {message && <p className="sim-warn" role="alert">{message}</p>}
    {!data && !busy && <p>请通过本机 ACP 沙箱的 workspace 命令启动此页面。</p>}
    {data && <>
      <section className="sim-totals" aria-label="模拟账本">
        <div><small>对账结果</small><strong>{blocked ? "需重新核对" : data.issues.length ? "已暂停" : "账实一致"}</strong></div>
        {([["累计结算",data.captured_minor],["累计退回",data.refunded_minor],["净结算",data.net_minor]] as const)
          .map(([title, value]) => <div key={title}><small>{title} · CNY</small><strong>{blocked || data.issues.length ? "—" : yuan(value)}</strong></div>)}
      </section>
      {data.issues.length > 0 && <p className="sim-warn" role="alert">已停止结算和履约。{data.issues.map(i=>errors[i] || i).join("，")}。请先核对记录。</p>}
      <div className="sim-grid">
        <section className="sim-panel">
          <div className="sim-between"><h2>商家供给</h2><span>版本 {data.revision}</span></div>
          <p>{fresh && data.observed ? "已同步 " + time(data.observed) + " · " + data.max_age/60 + " 分钟内有效" :
            data.observed === null ? "未同步，请先核对商家库存" : "镜像已变化或过期，请重新同步"}</p>
          {data.differences.length>0 && <details open><summary>本地与商家差异 · {data.differences.length} 项</summary>
            {data.differences.map(d=><div key={d.sku}>{names[d.sku] || d.sku}　{describe(d.before)} → {describe(d.after)}</div>)}</details>}
          <div className="sim-actions"><button disabled={locked} onClick={()=>void run({action:"sync", snapshot:data.snapshot})}>同步库存</button>
            <button className="sim-quiet" disabled={busy || data.observed===null} onClick={()=>void run({action:"withdraw"})}>撤回镜像</button></div>
          <h3>选择商品</h3>
          {Object.entries(data.stock).map(([sku, offer])=><label key={sku}>
            <input type="checkbox" checked={selection.includes(sku)} disabled={locked||!fresh||!offer.stock}
              onChange={e=>setSelection(e.target.checked?[...selection,sku]:selection.filter(x=>x!==sku))}/>
            <span>{names[sku] || sku}<small>{sku}</small></span><b>{yuan(offer.price_minor)}<small>余 {offer.stock} 件</small></b></label>)}
          <p>每个规格限一件，仅计商品金额。报价不锁库存。</p>
          <button className="sim-wide" disabled={locked || !fresh || !selection.length}
            onClick={()=>void run({action:"quote", items:selection, key:crypto.randomUUID(), snapshot:data.snapshot})}>生成沙箱报价</button>
        </section>
        <section className="sim-orders">
          <div className="sim-between"><h2>报价与订单</h2><span>{data.approvals.length} 条记录</span></div>
          {!data.approvals.length && <div className="sim-empty">暂无记录。同步库存并选择商品后，在这里核对报价和跟踪履约。</div>}
          {data.approvals.map(card=>{
            const sale = card.sale, receipt = card.checkout;
            const amount = yuan(receipt.totals[0].amount);
            const expired = Date.parse(receipt.expires_at) <= now;
            const status = card.status === "pending" && expired ? "stale" : sale?.state || card.status;
            const deciding = confirm?.id === card.id;
            return <article key={card.id} className="sim-panel">
              <div className="sim-between"><b>{labels[status]}</b><strong>{amount}</strong></div>
              {receipt.line_items.map(({item})=><div className="sim-between" key={item.id}><span>{names[item.id] || item.id} × 1</span>{yuan(item.unit_amount)}</div>)}
              {card.status === "pending" && <p>报价有效至 {new Date(receipt.expires_at).toLocaleString(gxPreferences().locale)}{expired ? "，请重新报价" : ""}</p>}
              {sale && <ol>{sale.history.map(event=><li key={event.version}>
                <span>{time(event.at)}　{labels[event.action]}</span>
                <b>{event.amount_minor ? yuan(event.amount_minor) : ""}{Object.keys(event.stock).length ? (event.amount_minor ? " · " : "") + "库存 " + (Object.values(event.stock)[0] > 0 ? "+" : "") + Object.values(event.stock).reduce((a,b)=>a+b,0) : ""}</b>
              </li>)}</ol>}
              {card.buyer_order !== undefined && <p>买家意向 {card.buyer_order || "待核，请重试原确认"}
                {card.buyer_reversed ? " · 已回补" : " · 独立模拟库存"}</p>}
              <details><summary>关联编号</summary>结账 {receipt.id}<br/>审批 {card.id}{sale && <><br/>商家订单 {sale.id} · 版本 {sale.version}</>}</details>
              {deciding && confirm ? <div className="sim-check">
                <b>{confirm.title}？</b>
                <p>本次仅更新本机沙箱记录。</p>
                <div className="sim-actions"><button disabled={locked || (confirm.command.approved === true && (!fresh || expired))}
                  onClick={()=>void run(confirm.command)}>确认执行</button>
                <button className="sim-quiet" onClick={()=>setConfirm(undefined)}>返回</button></div>
              </div> : <div className="sim-actions">
                {card.buyer_order && !card.buyer_reversed && ["rejected","stale","refunded","cancelled"].includes(sale?.state || card.status) &&
                  <button disabled={locked} onClick={()=>setConfirm({id:card.id,title:"回补模拟买家库存",
                    command:{action:"buyer_reverse",approval:card.id,snapshot_hash:card.snapshot_hash}})}>回补买家库存</button>}
                {card.status==="pending" && <>
                  {!card.buyer_order && <button disabled={locked || (card.buyer_order !== null && (!fresh || expired))}
                    onClick={()=>setConfirm({id:card.id,title:"确认模拟买家意向 "+amount,
                      command:{action:"buyer_confirm",approval:card.id,snapshot_hash:card.snapshot_hash}})}>确认买家意向</button>}
                  <button disabled={locked || !fresh || expired}
                    onClick={()=>setConfirm({id:card.id,title:"确认模拟结算 "+amount,command:{action:"decide",approval:card.id,snapshot_hash:card.snapshot_hash,approved:true}})}>模拟结算</button>
                  <button className="sim-quiet" disabled={busy || blocked}
                    onClick={()=>void run({action:"decide",approval:card.id,snapshot_hash:card.snapshot_hash,approved:false})}>拒绝报价</button>
                </>}
                {sale?.actions.map(action=><button key={action} className={action==="cancel"?"sim-quiet":""} disabled={locked}
                  onClick={()=>setConfirm({id:card.id,title:labels[action]+(["cancel","refund"].includes(action)?" "+amount:""),
                    command:{action,event:crypto.randomUUID(),order:sale.id,approval:card.id,version:sale.version}})}>{labels[action]}</button>)}
              </div>}
            </article>;
          })}
        </section>
      </div>
    </>}
  </main>;
}
