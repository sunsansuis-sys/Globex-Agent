// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import SupplyCheck from "../src/components/SupplyCheck";
import type {ProductCard} from "../src/types";
import type {QuoteRequest} from "../src/lib/skuQuote";

(globalThis as any).IS_REACT_ACT_ENVIRONMENT=true;
const product={product_id:"P1234",currency:"CNY",ships_to:["CN"],skus:[
  {sku_id:"P1234-S1",spec:"M"},{sku_id:"P1234-S2",spec:"L"}]} as ProductCard;
const conditions={product_id:"P1234",ship_to:"CN",currency:"CNY",quantity:1};
const quote={...conditions,sku_id:"P1234-S1",spec:"M",platform:"Shop",merchant:"Store",source:"merchant",
  verification:"verified",stock:2,deliverable:true,unit_minor:2600,shipping_minor:100,tax_minor:50,
  total_minor:2750,known_minor:2750,external_product_id:"demo1",external_sku_id:"demo1-M",
  evidence_ref:"demo",quoted_at:new Date().toISOString(),expires_at:new Date(Date.now()+60000).toISOString()};
const host=document.createElement("div");
let root:ReturnType<typeof createRoot>;
function mount(request:QuoteRequest){
  root=createRoot(host);
  const render=(skuId:string)=>act(()=>root.render(<SupplyCheck product={product} skuId={skuId} request={request} allowSearch/>));
  render(quote.sku_id);
  return render;
}
const click=async (index=0)=>{await act(async()=>host.querySelectorAll("button")[index].click())};
afterEach(()=>{act(()=>root.unmount());vi.useRealTimers()});
it("点击后仅按当前规格查询，到期后撤销核验标记",async()=>{
  vi.useFakeTimers();
  const request=vi.fn(async()=>({status:"ok",quote:{...quote,expires_at:new Date(Date.now()+5000).toISOString()}}));
  mount(request);
  expect(request).not.toHaveBeenCalled();
  await click();
  expect(request).toHaveBeenCalledWith("/catalog/supply/verify","POST",{...conditions,sku_id:quote.sku_id});
  expect(host.textContent).toContain("商家已核验");
  expect(host.textContent).toContain("27.50");
  act(()=>vi.advanceTimersByTime(5100));
  expect(host.textContent).toContain("报价已过期");
  expect(host.textContent).not.toContain("商家已核验");
});
it.each([{quantity:2},{total_minor:100},{spec:"L"},{sku_id:"OTHER"},{currency:"USD"},{ship_to:"JP"}])("拦截错绑或错价 %j",async patch=>{
  mount(async()=>({status:"ok",quote:{...quote,...patch}}));
  await click();
  expect(host.textContent).toContain("供给核验失败");
  expect(host.textContent).not.toContain("商家已核验");
});
it("各规格模拟报价缺税时不推断到手价",async()=>{
  const request=vi.fn(async()=>({status:"ok",quotes:[{...quote,source:"simulation",tax_minor:null,total_minor:null,known_minor:2700}]}));
  mount(request); await click(1);
  expect(request).toHaveBeenCalledWith("/catalog/supply/search","POST",conditions);
  expect(host.textContent).toContain("模拟报价");
  expect(host.textContent).toContain("到手价待核实");
  expect(host.textContent).not.toContain("商家已核验");
});
it("规格切换隔离迟到的结果",async()=>{
  let resolve!:(v:Record<string,unknown>)=>void;
  const render=mount(()=>new Promise(done=>{resolve=done}));
  await click();
  render("P1234-S2");
  await act(async()=>resolve({status:"ok",quote}));
  expect(host.textContent).not.toContain("商家已核验");
});
it("关闭供给时提示仅提供目录估价",async()=>{
  mount(async()=>({status:"disabled"})); await click();
  expect(host.textContent).toContain("未启用商家接口");
});
