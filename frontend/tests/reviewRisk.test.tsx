// @vitest-environment jsdom
import {act} from "react";
import {createRoot} from "react-dom/client";
import {afterEach, expect, it, vi} from "vitest";
import ReviewRisk from "../src/components/ReviewRisk";
import {products} from "./comparisonFixture";

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;
const product = {...products[0], title:"模拟 YF110", source_platform:"demo", skus:products.map(p=>p.skus[0])};
const host = document.createElement("div");
let root: ReturnType<typeof createRoot>;
afterEach(()=>{act(()=>root.unmount()); vi.useRealTimers();});

function setup() {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-12-20T00:00:00Z"));
  root = createRoot(host);
  const summary = {
    source:"simulation", scope:"sku", limited:true, product_id:product.product_id,
    product_version:"YF110", sku_id:product.skus[0].sku_id, sample_size:2,
    evidence_refs:["demo-1","demo-2"], topics:[{topic:"fit",mentions:1,evidence_refs:["demo-1"]}],
    window:["2026-09-21T00:00:00Z","2026-12-20T00:00:00Z"], expires_at:"2026-12-20T00:00:01Z",
  };
  const request = vi.fn(async()=>({summary}));
  const render = (i=0)=>act(async()=>root.render(<ReviewRisk product={product}
    skuId={product.skus[i].sku_id} request={request}/>));
  return {summary, render, request};
}

it("仅展示模拟主题与证据，到期自动撤下", async()=>{
  const {render}=setup();
  await render();
  expect(host.textContent).toContain("尺码偏差 1/2");
  expect(host.textContent).toContain("demo-1");
  act(()=>vi.advanceTimersByTime(1001));
  expect(host.textContent).toBe("");
});

it("切换规格不复用旧结果", async()=>{
  const {render}=setup();
  await render();
  await render(1);
  expect(host.textContent).toBe("");
});

it("缺失引用、错绑版本和服务异常均隐藏", async()=>{
  const {render, summary, request}=setup();
  summary.topics[0].evidence_refs=["demo-9"];
  await render();
  expect(host.textContent).toBe("");
  summary.topics[0].evidence_refs=["demo-1"];
  summary.product_version="old";
  summary.sku_id=product.skus[1].sku_id;
  await render(1);
  expect(host.textContent).toBe("");
  request.mockRejectedValueOnce(new Error());
  await render();
  expect(host.textContent).toBe("");
});
