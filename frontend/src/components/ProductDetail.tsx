import {preferences} from "../lib/i18n";
import SupplyCheck from "./SupplyCheck";
import ReviewRisk from "./ReviewRisk";
import {RecommendationEvidence} from "./RecommendationEvidence";
import { useState } from "react";
import type { ProductCard } from "../types";
import Icon from "./Icon";
import { ProductImageCaption } from "./CatalogMedia";
import Modal from "./Modal";
import { money, ProductImage } from "./ProductCards";
import { destination, landedFrom, useSkuQuote, type QuoteRequest } from "../lib/skuQuote";
import { QuoteSummary } from "./QuoteSummary";
import { CatalogEvidence } from "./CatalogEvidence";
import "./productDetail.css";

export default function ProductDetail({
  product,
  request,
  busy,
  onClose,
  onCompare,
  onOffers,
  onAsk,
  onPrepare,
}: {
  product: ProductCard;
  request: QuoteRequest;
  busy: boolean;
  onClose: () => void;
  onCompare: (product: ProductCard) => void;
  onOffers?: (rows: ProductCard[]) => void;
  onAsk: (query: string) => void;
  onPrepare: (product: ProductCard, skuId: string) => void;
}) {
  const [skuId, setSkuId] = useState(
    product.default_sku_id || product.skus[0]?.sku_id || "",
  );
  const sku = product.skus.find((item) => item.sku_id === skuId);
  const country = destination(product);
  const { quote, issue, blocked } = useSkuQuote(
    request, product, skuId, product.pricing?.quantity ?? 1, country,
  );
  const selected = quote && sku ? {
    ...product, evidence: product.evidence?.sku_id === skuId ? product.evidence : undefined,
    default_sku_id: skuId, price_major: quote.unit_major,
    currency: quote.currency, pricing: quote, landed_price: landedFrom(quote),
    source_price_major: sku.price_major, source_currency: sku.currency,
  } : undefined;
  return (
    <Modal title={`${product.title} 商品详情`} drawer onClose={onClose}>
      <section className="product-detail" aria-label="商品信息与规格">
        <div className="detail-heading">商品详情</div>
        {preferences().locale!=="zh-CN"&&<details className="gx-original"><summary>商品原文</summary>
          <div>{[product.title,sku?.spec,product.description].filter(Boolean).join(" · ")}</div>
        </details>}
        <div className="detail-summary">
          <figure className="detail-image">
            <div className="detail-thumbnail">
              <ProductImage product={product} />
            </div>
            <figcaption>
              <ProductImageCaption product={product} />
            </figcaption>
          </figure>
          <div className="detail-summary-copy">
            <div className="detail-brand">{product.brand || product.category}</div>
            <h2>{product.title}</h2>
            <div className="detail-price-row">
              <strong className="detail-price">
                {money(
                  quote?.unit_major ?? sku?.price_major ?? product.price_major,
                  quote?.currency ?? sku?.currency ?? product.currency,
                )}
              </strong>
              <span className="detail-price-kind">{quote ? "当前规格单价" : "目录单价 · 待核验"}</span>
            </div>
          </div>
        </div>
        <p className="detail-description">
          {product.description || product.highlights.join("；")}
        </p>
        {product.skus.length > 0 && (
          <fieldset className="sku-picker">
            <legend>选择规格</legend>
            {product.skus.map((item) => (
              <label
                key={item.sku_id}
                className={skuId === item.sku_id ? "chosen" : ""}
              >
                <input
                  type="radio"
                  name="product-sku"
                  value={item.sku_id}
                  checked={skuId === item.sku_id}
                  onChange={() => setSkuId(item.sku_id)}
                />
                <span>{item.spec}</span>
                <small>
                  {item.stock > 0 ? `目录库存 ${item.stock}` : "目录暂无库存"}
                </small>
              </label>
            ))}
          </fieldset>
        )}
        <CatalogEvidence key={skuId} product={product} skuId={skuId}
          request={request} quote={blocked ? undefined : quote} onOffers={onOffers} />
        {!blocked && skuId===product.default_sku_id && quote?.quote_id===product.pricing?.quote_id &&
          <RecommendationEvidence product={product}/>}
        <dl className="detail-specs">
          <div>
            <dt>商品编号</dt>
            <dd>{product.product_id}</dd>
          </div>
          {sku && (
            <div>
              <dt>规格编号</dt>
              <dd>{sku.sku_id}</dd>
            </div>
          )}
          <div>
            <dt>商品分类</dt>
            <dd>{product.category}</dd>
          </div>
          <div>
            <dt>原产地</dt>
            <dd>{product.origin_country || "未提供"}</dd>
          </div>
          {(product.ships_to?.length ?? 0) > 0 && (
            <div>
              <dt>配送地区</dt>
              <dd>{product.ships_to?.join(" / ")}</dd>
            </div>
          )}
          {product.rating_summary && (
            <div>
              <dt>{product.rating_is_live ? "商品评分" : "评分样例"}</dt>
              <dd>
                ★ {product.rating_summary.average} ·{" "}
                {product.rating_summary.review_count} 条
              </dd>
            </div>
          )}
        </dl>
        {!product.pricing?.ship_to && !product.landed_price?.ship_to && country &&
          <small>暂按 {country} 估算，填写收货信息时可更换地区。</small>}
        <QuoteSummary quote={quote} issue={country ? issue : "配送范围待核验"} />
        {sku && <SupplyCheck product={product} skuId={skuId} request={request} allowSearch />}
        {sku && <ReviewRisk product={product} skuId={skuId} request={request}/>}
        <p className="detail-note">
          价格、库存为目录查询结果，购买前需要再次核对。图片与评分如标注为示意或样例，不代表实时平台信息。
        </p>
        <div className="detail-actions">
          <button
            className="detail-verify"
            disabled={busy}
            onClick={() => {
              onAsk(
                `请进一步核对「${product.title}」（product_id=${product.product_id}${sku ? `，sku_id=${sku.sku_id}，规格=${sku.spec}` : ""}）的当前库存与到手价。` +
                  (country ? `按${product.pricing?.quantity ?? 1}件、配送至${country}估算。` : ""),
              );
              onClose();
            }}
          >
            <Icon name="chat" />
            {busy ? "正在处理中" : "核验库存与报价"}
          </button>
          <button
            className="detail-prepare"
            disabled={busy || blocked || !selected}
            onClick={() => selected && onPrepare(selected, skuId)}
          >
            准备下单意向
          </button>
          <button
            className="detail-compare"
            aria-label="用当前规格比较"
            disabled={blocked || !selected}
            onClick={() => selected && onCompare(selected)}
          >
            <Icon name="compare" />
            比较
          </button>
        </div>
      </section>
    </Modal>
  );
}
