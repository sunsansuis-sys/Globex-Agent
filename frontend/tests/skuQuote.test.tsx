// @vitest-environment jsdom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { useSkuQuote, type QuoteRequest } from "../src/lib/skuQuote";
import ProductDetail from "../src/components/ProductDetail";
import type { ProductCard } from "../src/types";

const product: ProductCard = {
  product_id: "P1033", title: "测试商品", brand: "", category: "家居生活",
  origin_country: "CN", highlights: [], score: 1, currency: "CNY", price_major: 69,
  skus: [{ sku_id: "P1033-S1", spec: "标准", currency: "CNY", price_major: 69, stock: 10 }],
};
function reply(country: string, freight: number) {
  return { pricing: {
    product_id: "P1033", sku_id: "P1033-S1", spec: "标准", quote_id: "b".repeat(64),
    currency: "CNY", source_currency: "CNY", source_unit_minor: 6900,
    price_scope: "landed", price_max_major: 100, quantity: 1, ship_to: country,
    unit_major: 69, subtotal_major: 69, freight_major: freight, tariff_major: 0,
    landed_total_major: 69 + freight, within_budget: 69 + freight <= 100,
  } };
}

function Preview({ request, country }: { request: QuoteRequest; country: string }) {
  const { quote, blocked, issue } = useSkuQuote(request, product, "P1033-S1", 1, country,
    "CNY", "landed", 100);
  return <button disabled={blocked}>{quote?.landed_total_major}{issue}</button>;
}

it("地址变化立即撤销旧价，较晚返回的旧地区报价不能解锁超预算操作", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.useFakeTimers();
  const host = document.createElement("div");
  const root = createRoot(host);
  const pending: Array<(response: ReturnType<typeof reply>) => void> = [];
  const request: QuoteRequest = () => new Promise(resolve => pending.push(resolve));
  const show = async (country: string) => {
    await act(async () => root.render(<Preview request={request} country={country}/>));
    await act(async () => { await vi.advanceTimersByTimeAsync(150); });
  };
  try {
    await show("CN");
    await act(async () => pending[0](reply("CN", 25)));
    const button = host.querySelector("button")!;
    expect(button.disabled).toBe(false);
    expect(button.textContent).toBe("94");
    await show("SG");
    expect(button.disabled).toBe(true);
    expect(button.textContent).toBe("");
    await show("US");
    await act(async () => pending[2](reply("US", 65)));
    expect(button.disabled).toBe(true);
    expect(button.textContent).toContain("134");
    await act(async () => pending[1](reply("SG", 10)));
    expect(button.disabled).toBe(true);
    expect(button.textContent).toContain("超过所选预算");
    await show("CN");
    await act(async () => pending[3](reply("US", 65)));
    expect(button.disabled).toBe(true);
    expect(button.textContent).toContain("重新核价");
  } finally {
    await act(async () => root.unmount());
    vi.useRealTimers();
    vi.unstubAllGlobals();
  }
});

it("核验按钮带上选中的规格、数量和详情页估算地区，不触发下单", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const host = document.createElement("div");
  const root = createRoot(host);
  const ask = vi.fn(), prepare = vi.fn();
  const card = {...product, ships_to:["CN"], skus:[...product.skus,
    {...product.skus[0], sku_id:"P1033-S2", spec:"蓝色"}]};
  try {
    await act(async () => root.render(<ProductDetail product={card} busy={false}
      request={async () => reply("CN", 25)} onAsk={ask} onClose={vi.fn()}
      onCompare={vi.fn()} onPrepare={prepare}/>));
    const choices = host.querySelectorAll<HTMLInputElement>(".sku-picker input");
    await act(async () => choices[1].click());
    await act(async () => host.querySelector<HTMLButtonElement>(".detail-verify")!.click());
    expect(ask).toHaveBeenCalledWith("请进一步核对「测试商品」（product_id=P1033，sku_id=P1033-S2，规格=蓝色）的当前库存与到手价。按1件、配送至CN估算。");
    expect(prepare).not.toHaveBeenCalled();
  } finally {
    await act(async () => root.unmount());
    vi.unstubAllGlobals();
  }
});
