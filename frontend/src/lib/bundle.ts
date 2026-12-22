type Action = "prefer"|"keep"|"exclude";
export type Candidate = { product_id:string; sku_id:string; action?:Action|"neutral" };
export type Entry = {
  item_id:string; purpose:string; quantity:number; required:boolean;
  owned:boolean; candidates:Candidate[];
};
export type Bundle = {ship_to:string; currency:string; budget_minor:number; items:Entry[]};
type Costs = {
  subtotal_minor:number|null; shipping_minor:number|null; tax_minor:number|null;
};
type Offer = Costs & {
  reasons:string[];
  item_id:string; product_id:string; sku_id:string; title:string; spec:string;
  error?:"unavailable"|"out_of_stock"|"undeliverable"|"mapping_conflict"|"";
};
export type Result = Costs & {
  status:"estimated"|"within_budget"|"over_budget"|"conflict"|"unknown";
  currency:string; total_minor:number|null; remaining_minor:number|null;
  estimated_total_minor:number|null; rows:Offer[]; offers:Offer[]; conflicts:string[];
};
export type Snapshot = {revision:number; plan:Bundle|null; result:Result|null};
export type Request = (path:string,method?:string,body?:Record<string,unknown>)=>Promise<Record<string,unknown>>;

export async function syncBundle(request:Request,task:string,update?:{revision:number;plan:Bundle}) {
  const raw = await request("/catalog/bundle?task_id="+encodeURIComponent(task),update?"PUT":"GET",update);
  const {revision,plan,result} = raw as Snapshot;
  if (!Number.isSafeInteger(revision) || revision<0 ||
    !(plan===null && result===null && revision===0 ||
      plan && result && result.currency===plan.currency && Array.isArray(plan.items) &&
      plan.items.every(i=>i && Array.isArray(i.candidates) && i.candidates.length>0) &&
      Array.isArray(result.rows) && Array.isArray(result.offers) && Array.isArray(result.conflicts)))
    throw new Error("Invalid bundle response");
  return {revision,plan,result};
}

export function sameSku(a:Pick<Candidate,"product_id"|"sku_id">,b:Pick<Candidate,"product_id"|"sku_id">) {
  return a.product_id===b.product_id && a.sku_id===b.sku_id;
}

// 保留标记只在同一分项内互斥，切换时保持候选顺序。
export function toggleAction(entry:Entry,candidate:Candidate,action:Action):Candidate[] {
  return entry.candidates.map(c=>{
    if (sameSku(c,candidate)) return {...c,action:c.action===action?"neutral":action};
    if (action==="keep" && c.action==="keep") return {...c,action:"neutral"};
    return c;
  });
}
