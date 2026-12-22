import {preferences as gxPreferences} from "../lib/i18n";
import {usePreferences} from "../lib/i18n";
import { memo, useState } from "react";
import type { ProductCard } from "../types";
import Icon from "./Icon";
import { useProductMedia, ProductImageCaption, type MediaProduct } from "./CatalogMedia";
import "./compactProductCards.css";
import {RecommendationEvidence} from "./RecommendationEvidence";
import { BundleAdd } from "./BundleWorkspace";
export function money(value: number, currency: string) {
  if (!Number.isFinite(value)) return "待确认";
  try {
    return new Intl.NumberFormat(gxPreferences().locale, {
      style: "currency",
      currency,
      maximumFractionDigits: 2,
    }).format(value);
  } catch {
    return `${value} ${currency}`;
  }
}
export function ProductImage({
  product,
  className = "",
}: {
  product: MediaProduct;
  className?: string;
}) {
  const media = useProductMedia(product);
  const [failedUrl, setFailedUrl] = useState<string | null>(null);
  // 服务端注册表按精确 ID 补图，不从标题猜测；URL 更新后允许新图片重试。
  if (!media.url || failedUrl === media.url)
    return (
      <div className={`image-placeholder ${className}`}>
        <Icon name="bag" />
        <span>{product.category || "好物详情"}</span>
        <small>暂未提供商品图片</small>
      </div>
    );
  if (media.cell !== undefined) return <svg className={`catalog-media-image ${className}`} viewBox="0 0 1 1" role="img" aria-label={media.alt}>
    <image href={media.url} x={-(media.cell % 4)} y={-Math.floor(media.cell / 4)} width="4" height="4" onError={() => setFailedUrl(media.url)} />
  </svg>;
  return (
    <img
      className={className}
      src={media.url}
      alt={media.alt}
      loading="lazy"
      onError={() => setFailedUrl(media.url)}
    />
  );
}
interface ProductCardsProps {
  products: ProductCard[];
  favoriteIds: Set<string>;
  comparedIds: Set<string>;
  onFavorite: (product: ProductCard) => void;
  onCompare: (product: ProductCard) => void;
  onDetail: (product: ProductCard) => void;
}
function ProductCards({
  products,
  favoriteIds,
  comparedIds,
  onFavorite,
  onCompare,
  onDetail,
}: ProductCardsProps) {
  usePreferences();
  return (
    <div className="product-grid compact-product-grid">
      {products.map((product, index) => {
        const saved = favoriteIds.has(product.product_id),
          selected = comparedIds.has(product.product_id),
          rating = product.rating_summary;
        const primary = product.skus.find(
            (sku) => sku.sku_id === product.default_sku_id,
          ),
          landed = product.landed_price;
        return (
          <article
            className={`product-card ${selected ? "selected" : ""}`}
            key={product.product_id}
            style={{ animationDelay: `${Math.min(index, 5) * 55}ms` }}
          >
            <div className="product-visual">
              <button
                className="image-open"
                onClick={() => onDetail(product)}
                aria-label={`查看 ${product.title} 详情`}
              >
                <ProductImage product={product} />
              </button>
              <span className="product-badge">{product.group_label || product.category}</span>
              <button
                className={`heart ${saved ? "saved" : ""}`}
                onClick={() => onFavorite(product)}
                aria-label={`${saved ? "取消收藏" : "收藏"} ${product.title}`}
                aria-pressed={saved}
              >
                <Icon name="heart" />
              </button>
              <span className="visual-caption">
                <ProductImageCaption product={product} />
              </span>
            </div>
            <div className="product-body">
              <div className="product-topline">
                <span>{product.brand || "精选商品"}</span>
                {rating && (
                  <span className="rating">
                    <i>★</i> {rating.average.toFixed(1)}{" "}
                    <span>({rating.review_count}{product.rating_is_live ? "" : " · 样例"})</span>
                  </span>
                )}
              </div>
              <button
                className="product-title"
                onClick={() => onDetail(product)}
              >
                {product.title}
              </button>
              <div className="product-subtitle">
                {product.evidence?.platform && <>{product.evidence.platform} · </>}
                {primary?.spec || product.highlights[0] || "查看商品详细信息"}
                {product.evidence?.mapping === "conflict" && " · 同款待核实"}
              </div>
              <div className="product-price-row">
                <div className="price">
                  {money(product.price_major, product.currency)}
                </div>
                <span className="price-kind">商品单价</span>
              </div>
              {product.pricing && product.pricing.quantity > 1 && (
                <div className="card-landed">
                  {product.pricing.quantity} 件商品合计 {money(product.pricing.subtotal_major, product.currency)}
                </div>
              )}
              {landed &&
              !landed.unavailable_reason &&
              Number.isFinite(landed.landed_total_major) ? (
                <div className="card-landed">
                  估算到手价 {money(landed.landed_total_major, landed.currency)}
                  <span>配送至 {landed.ship_to} · {product.pricing?.quantity ?? 1} 件</span>
                </div>
              ) : (
                <div className="card-landed pending">
                  到手价待目的地与规格确认
                </div>
              )}
              <RecommendationEvidence product={product}/>
              <BundleAdd product={product}/>
              <div className="product-footer">
                <label className="compare-check">
                  <input
                    type="checkbox"
                    checked={selected}
                    onChange={() => onCompare(product)}
                    aria-label={`将 ${product.title} 加入比较`}
                  />
                  加入比较
                </label>
                <button
                  className="detail-button"
                  onClick={() => onDetail(product)}
                >
                  看看细节
                  <Icon name="arrow" />
                </button>
              </div>
            </div>
          </article>
        );
      })}
    </div>
  );
}

// 商品引用与交互回调不变时，不随助手逐字输出重绘商品区域。
export default memo(ProductCards);
