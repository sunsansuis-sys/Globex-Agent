import type { ShoppingTask } from "../types";
import { materials, readRequirements, scopes } from "./requirements";


export const stages = {
  running: "核对中", review: "请核对候选", empty: "暂无匹配", recheck: "待重新核验",
  approval: "请核对确认记录", clarify: "待补充条件", interrupted: "核对中断", stopped: "已停止",
};
const regions: Record<string, string> = {CN: "中国", US: "美国", JP: "日本", SG: "新加坡", EU: "欧盟"};

function record(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === "object" && !Array.isArray(value);
}

export function readShoppingTask(value: unknown): ShoppingTask | null {
  if (!record(value) || !record(value.terms) || typeof value.stage !== "string"
      || !Object.prototype.hasOwnProperty.call(stages, value.stage)) return null;
  const t = value.terms;
  const tags: string[] = [];
  if (typeof t.product_type === "string" && /^[\p{L}\d]{1,24}$/u.test(t.product_type)) tags.push(t.product_type);
  const id = t.sku_id ?? t.product_id;
  if (typeof id === "string" && /^P\d{4,12}(-S\d{1,6})?$/.test(id)) tags.push(id);
  if (typeof t.ship_to === "string" && Object.prototype.hasOwnProperty.call(regions, t.ship_to)) tags.push("寄往" + regions[t.ship_to]);
  if (typeof t.quantity === "number" && Number.isInteger(t.quantity) && t.quantity > 0 && t.quantity <= 10000)
    tags.push(t.quantity + " 件");
  if (typeof t.price_max_major === "number" && Number.isFinite(t.price_max_major) && t.price_max_major >= 0
      && typeof t.target_currency === "string" && /^[A-Z]{3}$/.test(t.target_currency)
      && typeof t.price_scope === "string" && Object.prototype.hasOwnProperty.call(scopes, t.price_scope))
    tags.push(scopes[t.price_scope as keyof typeof scopes] + " ≤ " + t.price_max_major + " " + t.target_currency);
  for (const [name, label] of [["required_material_tags", "需要"], ["excluded_material_tags", "排除"]]) {
    const list = t[name];
    if (Array.isArray(list)) {
      const allowed = materials.filter(m => list.includes(m));
      if (allowed.length) tags.push(label + allowed.join("、"));
    }
  }
  const feedback=value.feedback;
  if(record(feedback)){
    const count=record(feedback.rejected)?Object.keys(feedback.rejected).length:0;
    if(count>0 && count<=100)tags.push("已排除 "+count+" 款");
    if(Array.isArray(feedback.brands) && feedback.brands.length)tags.push("换其他品牌");
    if(feedback.fixed===true)tags.push("不提高预算");
    const floor=feedback.capacityFloor;
    if(typeof floor==="number" && Number.isInteger(floor) && floor>0 && floor<1e9)
      tags.push("容量 ≥ "+(floor%1000===0?floor/1000+"L":floor+"ml"));
    const size=feedback.capacity;
    if(typeof size==="number" && Number.isInteger(size) && size>0 && size<1e9)
      tags.push("颜色可换 · 容量 "+(size%1000===0?size/1000+"L":size+"ml"));
  }
  const actions:Record<string,string>={
    cheaper:"寻找价格更低的商品",brand:"排除原品牌，查找其他品牌",batch:"排除当前整批商品",
    history:"排除本次选购中已推荐的商品",fixed:"保留预算，不再建议涨价",
    minimum:"容量不小于参照商品",capacity:"允许更换颜色，保留容量",reject:"排除指定商品和已核实的同款",
  };
  const key=value.modelSuggestion;
  const parts=typeof key==="string"?key.split("+"):[];
  const suggestion=value.stage==="clarify" && parts.length>0 && parts.length<=4 &&
    parts.every(part=>Object.prototype.hasOwnProperty.call(actions,part))
    ? parts.map(part=>actions[part]).join("，并") : undefined;
  const directions = value.stage==="clarify" && Array.isArray(value.categoryChoices)
    ? value.categoryChoices.filter(x=>x && typeof x.kind==="string" && x.kind.length<=48 &&
        Number.isInteger(x.count) && x.count>=0).slice(0,2) : undefined;
  const requirements = readRequirements(value, t);
  if (requirements?.terms.size) tags.push(requirements.terms.size);
  if (requirements?.terms.color) tags.push(requirements.terms.color);
  return { tags, suggestion, requirements, ...(directions?.length ? {directions} : {}), automatic: value.source === "automation", stage: value.stage as ShoppingTask["stage"],
    readOnly: value.readOnly === true, reset: value.reset === true };
}

