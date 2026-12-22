// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import ProductComparison, {selectionKey} from "../src/components/ProductComparison";
import { products, decision } from "./comparisonFixture";
import type { QuoteRequest } from "../src/lib/skuQuote";
import { applyPreferences, languages, productText, ui, type Locale } from "../src/lib/i18n";

(globalThis as any).IS_REACT_ACT_ENVIRONMENT = true;
const host = document.createElement("div");
let root: ReturnType<typeof createRoot>;
function mount(request: QuoteRequest, onKeep = vi.fn()) {
  root = createRoot(host);
  const render = (kept = "") => act(() => root.render(<ProductComparison products={products}
    request={request} onClose={() => {}} kept={kept} onKeep={onKeep}/>));
  render();
  return render;
}
async function click(name: string) {
  const button = [...host.querySelectorAll("button")].find(b => b.textContent === name)!;
  await act(async () => button.click());
}
function change(i: number, value: string) {
  const select = host.querySelectorAll("select")[i];
  act(() => {
    select.value = value;
    select.dispatchEvent(new Event("change", {bubbles: true}));
  });
}
afterEach(() => { act(() => root.unmount()); vi.useRealTimers(); });

it.each(Object.keys(languages) as Locale[])("%s 比较地区和尺码按语言展示，提交原始规格和地区代码", async locale => {
  const spec = "连帽卫衣 灰色 M码";
  const cards = products.map(p => ({...p, skus: p.skus.map(s => ({...s, spec}))}));
  const result = decision();
  const request = vi.fn(async () => ({...result, rows:result.rows.map(row => ({...row, spec}))}));
  root = createRoot(host);
  try {
    await applyPreferences({locale, currency:"CNY", shipTo:"CN"});
    act(() => root.render(<ProductComparison products={cards} request={request} onClose={() => {}}/>));
    expect(host.querySelector('option[value="CN"]')?.textContent).toBe(ui("中国"));
    await click(productText(spec));
    await click(ui("统一条件重查"));
    expect(request).toHaveBeenCalledWith("/catalog/compare","POST",expect.objectContaining({
      ship_to:"CN", preferences:[spec],
    }));
    expect(host.querySelector(".comparison-result")?.textContent).toContain(productText(spec));
    expect(host.querySelector("tbody")?.textContent).toContain(productText(spec));
  } finally {
    await applyPreferences({locale:"zh-CN", currency:"CNY", shipTo:""});
  }
});

it("按选择顺序同条件重报，修改地区立即撤下，再次查询到期撤下", async () => {
  vi.useFakeTimers();
  const request = vi.fn(async () => decision());
  mount(request);
  await click("金属");
  change(2, "match");
  await click("统一条件重查");
  expect(request).toHaveBeenCalledWith("/catalog/compare", "POST", expect.objectContaining({
    priority:"match", preferences:["金属"], currency:"CNY", ship_to:"CN", quantity:1,
    items: products.map(p => ({product_id:p.product_id, sku_id:p.default_sku_id})),
  }));
  expect(host.textContent).toContain("建议选择 · B");
  expect(host.textContent).toContain("新增满足 金属");
  expect(host.textContent).toContain("80.00");
  change(0, "US");
  expect(host.textContent).not.toContain("建议选择");
  request.mockResolvedValueOnce({...decision(), ship_to:"US"});
  await click("统一条件重查");
  act(() => vi.advanceTimersByTime(5100));
  expect(host.textContent).toContain("报价已过期");
  expect(host.textContent).not.toContain("建议选择");
});
it("只看差异，返回后按商品和规格保留", async () => {
  const keep = vi.fn();
  const render = mount(async () => decision(), keep);
  act(() => host.querySelector<HTMLInputElement>('[type=checkbox]')!.click());
  expect(host.textContent).not.toContain("商品特点");
  expect(host.textContent).toContain("材质");
  await click("保留这款");
  expect(keep).toHaveBeenCalledWith(products[0]);
  act(() => root.render(null));
  render(selectionKey(products[0]));
  expect(host.querySelector(".comparison-keep")?.getAttribute("aria-pressed")).toBe("true");
});
it("改地区后忽略迟到的旧结论", async () => {
  let resolve!: (value: ReturnType<typeof decision>) => void;
  mount(() => new Promise(done => {resolve = done;}));
  await click("统一条件重查");
  change(0, "US");
  await act(async () => resolve(decision()));
  expect(host.textContent).not.toContain("建议选择");
});
it("预算绑定原币及口径，按当前条件版本重报", async () => {
  const request = vi.fn(async () => decision());
  root = createRoot(host);
  act(() => root.render(<ProductComparison products={products} request={request} onClose={() => {}}
    requirements={{taskId:"t", revision:3, canUndo:true, preview:false, constraints:[],
      terms:{target_currency:"USD", price_max_major:129.99, price_scope:"landed", size:"M",
        excluded_material_tags:["玻璃"]}}}/>));
  expect(host.querySelectorAll("select")[1].disabled).toBe(true);
  await click("统一条件重查");
  expect(request).toHaveBeenCalledWith("/catalog/compare","POST",expect.objectContaining({
    currency:"USD", budget_minor:12999, price_scope:"landed", size:"M",
    excluded_material_tags:["玻璃"], conditions_version:"t:3",
  }));
  expect(host.textContent).toContain("比较失败");
});
it("无预算可改变币种，未启用接口保留旧表", async () => {
  const request = vi.fn(async () => ({status:"disabled"}));
  mount(request);
  change(1,"USD");
  await click("统一条件重查");
  expect(request).toHaveBeenCalledWith("/catalog/compare","POST",expect.objectContaining({currency:"USD"}));
  expect(host.textContent).toContain("未启用统一重查");
  expect(host.textContent).toContain("商品单价");
});
it("缺失运税时展示原因，不比较总价", async () => {
  const data = decision();
  mount(async () => ({...data, comparable:false, winner_ids:[], delta:[], reasons:["运费或税费待核实"]}));
  await click("统一条件重查");
  expect(host.textContent).toContain("暂不可比 · 运费或税费待核实");
  expect(host.textContent).not.toContain("建议选择");
});
it("并列时展示所有并列项", async () => {
  const data = decision();
  data.rows[1].total_minor = 10000;
  data.rows[1].matched = [];
  data.delta[0] = {...data.delta[0], amount_minor:0, gains:[], advice:"总价相同，可按偏好选择。"};
  mount(async () => ({...data, winner_ids:["P1001", "P1002"]}));
  await click("统一条件重查");
  expect(host.textContent).toContain("并列 · A / B");
});
it.each([{currency:"USD"}, {quantity:2}, {ship_to:"JP"}, {comparable:false}, {expires_at:null}, {reason_refs:[]}, {winner_ids:["other"]},
  {rows:decision().rows.reverse()}, {delta:[{...decision().delta[0], amount_minor:1}]}])("拒绝错绑或矛盾的比较结论 %#", async patch => {
  mount(async () => ({...decision(), ...patch}));
  await click("统一条件重查");
  expect(host.textContent).toContain("比较失败");
  expect(host.textContent).not.toContain("建议选择");
});
