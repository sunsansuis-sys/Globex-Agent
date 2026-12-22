// @vitest-environment jsdom
import {act} from "react";
import {createRoot, type Root} from "react-dom/client";
import {beforeEach, afterEach, expect, it, vi} from "vitest";
import SandboxWorkspace from "../src/SandboxWorkspace";

let root: Root, el: HTMLDivElement;
const state = () => ({
  sandbox:true, fresh:true, observed:Date.now()/1000, max_age:300, revision:1, snapshot:"hash",
  differences:[], issues:[], captured_minor:0, refunded_minor:0, net_minor:0,
  stock:{"demo-cup":{price_minor:3900, stock:10}},
  approvals:[{status:"pending", id:"approval", snapshot_hash:"quote", checkout:{
    id:"cart", expires_at:new Date(Date.now()+60000).toISOString(),
    totals:[{amount:3900}],line_items:[{item:{id:"demo-cup",unit_amount:3900}}]}}],
});
const button=(name:string)=>Array.from(el.querySelectorAll("button")).find(b=>b.textContent===name)!;
beforeEach(()=>{
  (globalThis as any).IS_REACT_ACT_ENVIRONMENT=true;
  el=document.createElement("div");
  root=createRoot(el);
});
afterEach(()=>{act(()=>root.unmount());vi.unstubAllGlobals();});

it("确认前不结算，超时后仅允许核对",async()=>{
  const fetcher=vi.fn().mockResolvedValueOnce(Response.json(state())).mockRejectedValueOnce(new Error("断线"))
    .mockResolvedValueOnce(Response.json(state()));
  vi.stubGlobal("fetch",fetcher);
  await act(async()=>root.render(<SandboxWorkspace/>));
  await act(async()=>button("模拟结算").click());
  expect(fetcher).toHaveBeenCalledTimes(1);
  await act(async()=>button("确认执行").click());
  expect(button("模拟结算").disabled).toBe(true);
  expect(el.textContent).toContain("查单对账");
  await act(async()=>button("查单对账").click());
  expect(fetcher.mock.calls.map(([url,init])=>[url, init.credentials, init.body && JSON.parse(init.body)])).toEqual([
    ["/simulation","omit",undefined],
    ["/simulation","omit",{action:"decide",approved:true,approval:"approval",snapshot_hash:"quote"}],
    ["/simulation","omit",{action:"reconcile"}],
  ]);
});
it.each(["库存过期","报价过期","账实差异"])("%s 禁止结算",async kind=>{
  const data=state();
  if(kind==="库存过期") data.observed-=360;
  if(kind==="报价过期") data.approvals[0].checkout.expires_at=new Date(0).toISOString();
  vi.stubGlobal("fetch",vi.fn().mockResolvedValueOnce(Response.json({...data,issues:kind==="账实差异"?["movement"]:[]})));
  await act(async()=>root.render(<SandboxWorkspace/>));
  expect(button("模拟结算").disabled).toBe(true);
  if(kind==="账实差异") expect(el.textContent).toContain("已暂停");
});
