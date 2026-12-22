import { useState } from "react";
import { productText } from "../lib/i18n";
import type { ProductCard } from "../types";
import SupplyCheck from "./SupplyCheck";
import ReviewRisk from "./ReviewRisk";
import type { QuoteRequest } from "../lib/skuQuote";
import Modal from "./Modal";
import { sizeLabel, sourceLabel, typeLabel, weightLabel } from "./CatalogEvidence";
import { scopeNames } from "../lib/skuQuote";
import { money, ProductImage } from "./ProductCards";
import ComparisonDecision from "./ComparisonDecision";
import type { Requirements } from "../lib/requirements";
import "./comparison.css";

export function selectionKey(product: ProductCard) {
  return JSON.stringify([product.product_id, product.default_sku_id || product.pricing?.sku_id]);
}

// 对比展示值，避免后台标识不同让相同价格、材质等重复出现。
const fields: [string, (p: ProductCard) => string][] = [
  ["报价规格", p => [productText(p.skus.find(s => s.sku_id === (p.default_sku_id || p.pricing?.sku_id))?.spec) ||
    "目录默认规格", p.default_sku_id || p.pricing?.sku_id || p.product_id].join(" · ")],
  ["同款依据", p => p.evidence?.can_compare
    ? [p.brand, p.evidence.model_code.toUpperCase(), p.canonical_product_id].join(" · ")
    : p.evidence?.mapping === "conflict" ? "映射冲突" : "依据不足"],
  ["材质", p => p.material_tags?.join(" / ") || "未提供"],
  ["重量 / 长宽高", p => weightLabel(p) + " / " + sizeLabel(p)],
  ["商品单价", p => money(p.price_major, p.currency)],
  ["商品合计", p => p.pricing ? p.pricing.quantity + " 件 · " + money(p.pricing.subtotal_major, p.currency) : "待核价"],
  ["估算到手总价", p => p.landed_price && !p.landed_price.unavailable_reason
    ? p.landed_price.ship_to + " · " + money(p.landed_price.landed_total_major, p.currency) : "待核价"],
  ["预算上限", p => p.pricing && p.pricing.price_max_major !== null
    ? scopeNames[p.pricing.price_scope] + " · " + money(p.pricing.price_max_major, p.currency) : "未设上限"],
  ["运费 / 税费", p => p.landed_price && !p.landed_price.unavailable_reason
    ? [money(p.landed_price.freight_major, p.currency), money(p.landed_price.tariff_major, p.currency)].join(" / ")
    : "待核价"],
  ["配送地区", p => p.ships_to?.join(" / ") || "未提供"],
  ["平台与目录日期", sourceLabel],
  ["保修 / 送达日期", () => "待商家核实"],
  ["类型与依据", typeLabel],
  ["分类", p => p.category],
  ["商品特点", p => p.highlights.slice(0, 3).join("；") || "目录未提供"],
  ["可选规格", p => p.skus.map(s => productText(s.spec)).join(" / ") || "目录未提供"],
  ["评分样例", p => p.rating_summary
    ? `★ ${p.rating_summary.average}（${p.rating_summary.review_count} 条）` : "未提供"],
];

type Props = {
  products: ProductCard[];
  sameModel?: boolean;
  request?: QuoteRequest;
  requirements?: Requirements;
  blocked?: boolean;
  kept?: string;
  onKeep?: (product: ProductCard | null) => void;
  onClose: () => void;
};

export default function ProductComparison({products, sameModel, request, onClose, requirements, blocked, kept, onKeep}: Props) {
  const [differences, setDifferences] = useState(false);
  return (
    <Modal title="商品比较" onClose={onClose}>
      <h2>{sameModel ? "同款跨平台比较" : "商品比较"}</h2>
      <p className="modal-intro">{sameModel
        ? "按目录映射和型号核对，每个平台展示一条可售报价。颜色等规格可能不同，未核实全网最低价。"
        : "按所选商品分别核对，加入比较不代表同款。"}</p>
      {new Set(products.map(p => JSON.stringify([p.currency, p.pricing?.quantity ?? 1,
        p.pricing?.ship_to ?? p.landed_price?.ship_to]))).size > 1 && (
        <p className="drawer-note" role="status">报价的币种、件数或地区不同，请统一条件后再比较总价。</p>
      )}
      {request && (blocked ? <p role="status">请在下方补充或修改条件。</p> :
        <ComparisonDecision key={JSON.stringify([products, requirements, sameModel])}
          products={products} request={request} requirements={requirements} sameModel={!!sameModel}/>)}
      <div className="comparison-caption">
        <strong>目录快照</strong>
        <label><input type="checkbox" checked={differences}
          onChange={event => setDifferences(event.target.checked)}/>只看差异</label>
      </div>
      <div className="comparison-scroll">
        <table className="compare-table gx-comparison" data-count={products.length}>
          <thead>
            <tr>
              <th scope="col">目录商品</th>
              {products.map((product, index) => {
                const selected = selectionKey(product) === kept;
                return <th key={product.product_id} scope="col">
                  {sameModel ? <span className="offer-platform">{product.source_platform}</span>
                    : <ProductImage product={product} />}
                  <strong>{"ABC"[index]} · {product.title}</strong>
                  {request && <ReviewRisk product={product} request={request}
                    skuId={product.default_sku_id || product.pricing?.sku_id || ""}/>}
                  {onKeep && <button type="button" className="comparison-keep" aria-pressed={selected}
                    onClick={() => onKeep(selected ? null : product)}>{selected ? "已保留" : "保留这款"}</button>}
                </th>;
              })}
            </tr>
          </thead>
          <tbody>
            {fields.map(([label, display]) => {
              if (label === "预算上限" && !products.some(p => p.pricing?.price_max_major != null)) return null;
              const values = products.map(display);
              if (differences && new Set(values).size < 2) return null;
              return <tr key={label}>
                <th scope="row">{label}</th>
                {values.map((value, i) => <td key={products[i].product_id}>
                  {label === "商品单价" ? <span className="compare-price">{value}</span> : value}
                </td>)}
              </tr>;
            })}
            {request && <tr>
              <th scope="row">供给核验</th>
              {products.map(p => <td key={p.product_id}>
                <SupplyCheck product={p} skuId={p.default_sku_id || p.pricing?.sku_id || ""} request={request}/>
              </td>)}
            </tr>}
          </tbody>
        </table>
      </div>
      <p className="drawer-note comparison-note">
        商品信息来自各列目录快照，运税按报价规格和目的地估算。下单前请重新核价。
      </p>
    </Modal>
  );
}
