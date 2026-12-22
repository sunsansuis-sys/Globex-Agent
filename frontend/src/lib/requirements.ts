import { currencies, destinations } from "./i18n";

export const scopes = {unit: "单价", subtotal: "商品合计", landed: "含运税到手价"};
export const materials = ["合成聚合物", "天然纤维", "金属", "陶瓷", "玻璃"];
export const sizes = ["XXS", "XS", "S", "M", "L", "XL", "XXL"];
export const colors = ["灰色", "黑色", "白色", "蓝色", "红色"];
export const sources = {current:"本轮指定", history:"历史条件", default:"默认设置", automation:"周期任务", preference:"长期偏好"};
export const labels = {
  product_type:"品类", ship_to:"配送地区", quantity:"购买数量", price_max_major:"预算上限",
  price_scope:"预算口径", target_currency:"币种", size:"尺码", color:"颜色",
  required_material_tags:"需要材质", excluded_material_tags:"排除材质", preference_material:"材质禁用",
};
export const materialFields = ["required_material_tags", "excluded_material_tags"] as const;
type Terms = {
  quantity?: number; price_max_major?: number; price_scope?: keyof typeof scopes;
  target_currency?: string; size?: string; color?: string; ship_to?: string;
  required_material_tags?: string[]; excluded_material_tags?: string[];
};
type Changes = {[K in keyof Terms]?: Terms[K] | null};
type Version = {taskId: string; revision: number};
export type Requirements = Version & {
  terms: Terms;
  canUndo: boolean;
  preview: boolean;
  constraints: {key: keyof typeof labels; source: keyof typeof sources; required: boolean; confirmed: boolean}[];
};
export type RequirementEdit = Version & (
  {action:"set"; changes:Changes} | {action:"undo"|"skip"|"preview"|"check"}
);

function record(v: unknown): v is Record<string, unknown> {
  return !!v && typeof v === "object" && !Array.isArray(v);
}

export function readRequirements(value: Record<string,unknown>, raw: Record<string,unknown>): Requirements | undefined {
  const {taskId, revision, constraints} = value;
  if (typeof taskId !== "string" || !/^[a-f0-9]{32}$/.test(taskId) ||
    typeof revision !== "number" || !Number.isSafeInteger(revision) || revision < 1 || !record(constraints)) return;
  const terms: Terms = {};
  if (typeof raw.quantity === "number" && Number.isInteger(raw.quantity) && raw.quantity >= 1 && raw.quantity <= 10000)
    terms.quantity = raw.quantity;
  if (typeof raw.price_max_major === "number" && raw.price_max_major >= 0 && raw.price_max_major <= 1e9)
    terms.price_max_major = raw.price_max_major;
  if (typeof raw.price_scope === "string" && Object.prototype.hasOwnProperty.call(scopes, raw.price_scope))
    terms.price_scope = raw.price_scope as keyof typeof scopes;
  for (const [key, choices] of [["ship_to", Object.keys(destinations)], ["target_currency", currencies],
    ["size", sizes], ["color", colors]] as const) {
    const v = raw[key];
    if (typeof v === "string" && v && choices.includes(v)) terms[key] = v;
  }
  for (const key of materialFields) {
    const v = raw[key];
    if (Array.isArray(v)) terms[key] = materials.filter(m => v.includes(m));
  }
  const metadata: Requirements["constraints"] = [];
  for (const key of Object.keys(labels) as (keyof typeof labels)[]) {
    const c = constraints[key];
    if (record(c) && typeof c.source === "string" && Object.prototype.hasOwnProperty.call(sources, c.source)
      && typeof c.required === "boolean" && typeof c.confirmed === "boolean") {
      metadata.push({key, source:c.source as keyof typeof sources, required:c.required, confirmed:c.confirmed});
    }
  }
  return {taskId, revision, terms, constraints:metadata, canUndo:value.canUndo === true, preview:value.preview === true};
}

// 比较控件的初值和提交值，避免把未触碰的默认选项升级为本轮硬条件。
export function changesFromForm(data: FormData, terms: Terms, currency: string): Changes | string {
  const changes: Changes = {};
  const text = (key: keyof Terms) => String(data.get(key) ?? "");
  for (const key of ["ship_to", "size", "color"] as const) {
    if (text(key) !== (terms[key] ?? "")) changes[key] = text(key) || null;
  }
  const quantity = text("quantity") ? Number(text("quantity")) : null;
  if (quantity !== (terms.quantity ?? null)) changes.quantity = quantity;
  for (const key of materialFields) {
    const next = data.getAll(key).map(String);
    if (next.join() !== (terms[key] ?? []).join()) changes[key] = next.length ? next : null;
  }
  const amount = text("price_max_major") ? Number(text("price_max_major")) : null;
  const scope = text("price_scope") as keyof typeof scopes;
  const unit = text("target_currency");
  if (amount !== (terms.price_max_major ?? null) || scope !== (terms.price_scope ?? "unit") ||
      unit !== (terms.target_currency ?? currency)) {
    if (amount === null && terms.price_max_major === undefined) return "请填写预算上限。";
    changes.price_max_major = amount;
    if (amount !== null) {
      changes.price_scope = scope;
      changes.target_currency = unit;
    }
  }
  return Object.keys(changes).length ? changes : "请先修改条件。";
}

export function editMessage(edit: RequirementEdit): string {
  if (edit.action !== "set") return {undo:"撤销并重新核验", skip:"跳过追问", preview:"先看候选", check:"重新核验"}[edit.action];
  return Object.entries(edit.changes).map(([key, v]) => {
    const label = labels[key as keyof Terms];
    const value = key === "price_scope" ? scopes[v as keyof typeof scopes] : Array.isArray(v) ? v.join("、") : v;
    return value == null ? "移除" + label : label + " " + value;
  }).join("，");
}
