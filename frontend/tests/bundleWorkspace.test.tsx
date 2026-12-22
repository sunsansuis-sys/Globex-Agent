// @vitest-environment jsdom
import {act} from "react";
import {createRoot} from "react-dom/client";
import {afterEach,beforeEach,expect,it,vi} from "vitest";
import {BundleAdd,BundleWorkspace} from "../src/components/BundleWorkspace";
import {type Bundle,type Request} from "../src/lib/bundle";
import type {ProductCard} from "../src/types";
import {bundleLabels,bundleReasons} from "../src/lib/bundleLabels";
import {languages,type Locale} from "../src/lib/i18n";

let root:ReturnType<typeof createRoot>;
beforeEach(()=>{
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT",true);
  HTMLDialogElement.prototype.showModal=function(){this.open=true;};
  HTMLDialogElement.prototype.close=function(){this.open=false;};
  root=createRoot(document.body.appendChild(document.createElement("main")));
});
afterEach(()=>{
  act(()=>root.unmount());
  document.body.replaceChildren();
  vi.unstubAllGlobals();
});
const product={product_id:"P1010",title:"外套",category:"外套",default_sku_id:"M",
  currency:"CNY",skus:[{sku_id:"M",spec:"黑"},{sku_id:"L",spec:"蓝"}]} as ProductCard;
const item={item_id:"coat",purpose:"外套",quantity:1,required:true,owned:false,
  candidates:[{product_id:"P1020",sku_id:"S",action:"keep" as const}]};
const plan:Bundle={budget_minor:80000,currency:"CNY",ship_to:"CN",items:[item]};
function snapshot(p:Bundle,revision:number){
  const offers=p.items.flatMap(i=>i.candidates.map(c=>({...c,item_id:i.item_id,title:"外套",spec:c.sku_id,
    reasons:["favorite","unknown_code"],subtotal_minor:18000,shipping_minor:500,tax_minor:50})));
  const selected=offers.find(o=>o.action==="keep")??offers.find(o=>o.action!=="exclude");
  const rows=selected?[{...selected,reasons:["favorite","selected"]}]:[];
  return {revision,plan:p,result:{offers,conflicts:selected?[]:["coat"],rows,currency:p.currency,
    status:"estimated",subtotal_minor:18000,shipping_minor:null,tax_minor:null,estimated_total_minor:18550,remaining_minor:null}};
}
async function mount(request:Request,task="a/b"){
  await act(async()=>root.render(<BundleWorkspace key={task} task={task} request={request}>
    <BundleAdd product={product}/>
  </BundleWorkspace>));
}
const button=(label:string)=>Array.from(document.querySelectorAll("button")).find(b=>b.textContent?.includes(label))!;
async function click(label:string){
  await act(async()=>button(label).click());
}
it("关闭开关隐藏入口，切换会话不复用旧清单",async()=>{
  const request=vi.fn().mockResolvedValueOnce(snapshot(plan,1)).mockRejectedValueOnce({status:404});
  await mount(request);
  expect(request.mock.calls[0][0]).toBe("/catalog/bundle?task_id=a%2Fb");
  await click("组合清单");
  expect(document.body.textContent).toContain("余额 待确认");
  await mount(request,"next");
  expect(document.querySelector("dialog,button")).toBeNull();
});
it("添加备选后直接切换必须保留，保存后恢复，顺序不变",async()=>{
  let data=snapshot(plan,1);
  const request=vi.fn(async(_path:string,method?:string,body?:Record<string,unknown>)=>{
    if(method==="PUT")data=snapshot(body!.plan as Bundle,2);
    return data;
  });
  await mount(request);
  await click("加入组合");
  act(()=>{
    const select=document.querySelector<HTMLSelectElement>('select[aria-label="作为备选"]')!;
    select.value="coat";
    select.dispatchEvent(new Event("change",{bubbles:true}));
  });
  await click("作为备选");
  const keep=Array.from(document.querySelectorAll("button")).filter(b=>b.textContent?.includes("必须保留"));
  expect(keep.map(b=>b.getAttribute("aria-pressed"))).toEqual(["true","false"]);
  await act(async()=>keep[1].click());
  expect(keep.map(b=>b.getAttribute("aria-pressed"))).toEqual(["false","true"]);
  await click("保存并重算");
  expect(request.mock.calls[1][2]).toMatchObject({revision:1,plan:{items:[{candidates:[{sku_id:"S",action:"neutral"},{sku_id:"M",action:"keep"}]}]}});
  await click("关闭");
  await mount(request,"next");
  await mount(request);
  await click("组合清单");
  expect(document.body.textContent).toContain("✓ 已选 · 外套 M");
  expect(document.body.textContent).toContain("候选依据 · 你收藏过这件商品");
});
it("原因合并去重，草稿隐藏过期解释，排除后可撤销并重算",async()=>{
  const request=vi.fn(async(_path:string,method?:string,body?:Record<string,unknown>)=>
    method==="PUT"?snapshot(body!.plan as Bundle,Number(body!.revision)+1):snapshot(plan,1));
  await mount(request);
  await click("组合清单");
  expect(document.querySelector(".bundle-reasons")?.textContent).toBe("推荐理由 · 你收藏过这件商品 · 综合组合条件后选中");
  expect(document.querySelectorAll('input[type="number"]')).toHaveLength(2);
  await click("优先考虑");
  expect(button("优先考虑").getAttribute("aria-pressed")).toBe("true");
  expect(document.querySelector(".bundle-reasons")).toBeNull();
  await click("不再考虑");
  await click("保存并重算");
  expect(request.mock.calls[1][2]).toEqual({revision:1,plan:{...plan,items:[{...item,candidates:[{product_id:"P1020",sku_id:"S",action:"exclude"}]}]}});
  expect(document.body.textContent).toContain("组合冲突");
  await click("不再考虑");
  await click("保存并重算");
  expect(request.mock.calls[2][2]).toMatchObject({revision:2,plan:{items:[{candidates:[{action:"neutral"}]}]}});
  expect(document.body.textContent).not.toContain("组合冲突");
  expect(document.body.textContent).toContain("✓ 已选");
});
it("同品类新增独立分项，冲突不会自动覆盖",async()=>{
  const request=vi.fn().mockResolvedValueOnce(snapshot(plan,1)).mockRejectedValueOnce({status:409}).mockResolvedValueOnce(snapshot(plan,3));
  await mount(request);
  await click("加入组合");
  await click("新增分项");
  await click("保存并重算");
  const items=request.mock.calls[1][2].plan.items;
  expect(items[1].item_id).not.toBe(items[0].item_id);
  expect(document.body.textContent).toContain("版本冲突");
  expect(button("保存并重算")).toBeUndefined();
  await click("重新载入并放弃草稿");
  expect(request.mock.calls[2][1]).toBe("GET");
  expect(document.body.textContent).not.toContain("版本冲突");
});
it("八种语言均有组合提示",()=>{
  for(const locale of Object.keys(languages) as Locale[]){
    expect(bundleReasons(locale,["match","match"],"沙漠黄").split("沙漠黄")).toHaveLength(2);
    for(const key of ["note","hint","why","basis","prefer","keep","exclude","conflict"] as const)
      expect(bundleLabels(locale)(key)).toBeTruthy();
    for(const code of ["prefer","keep","exclude","favorite","similar","match","lower_cost","fallback","selected"])
      expect(bundleReasons(locale,[code])).toBeTruthy();
  }
});
