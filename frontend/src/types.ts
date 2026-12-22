/// <reference types="vite/client" />

export type TradeEventType =
  | "agent.dispatch"
  | "tool.invoke"
  | "tool.result"
  | "token.delta"
  | "plan.update"
  | "context.compressed"
  | "model.fallback"
  | "final.result"
  | "error";

export interface TradeEvent {
  type: TradeEventType;
  payload: Record<string, any>;
  occurred_at: string;
}

export interface LandedPrice {
  ship_to: string;
  subtotal_major: number;
  freight_major: number;
  tariff_major: number;
  tariff_rate: number;
  de_minimis_applied: boolean;
  landed_total_major: number;
  currency: string;
  unavailable_reason?: string;
}

export type PriceScope = "unit" | "subtotal" | "landed";
export type QuoteBinding = {
  quote_id: string;
  currency: string;
  price_scope: PriceScope;
  price_max_major: number | null;
};
export type SkuQuote = QuoteBinding & {
  product_id: string;
  sku_id: string;
  spec: string;
  ship_to: string | null;
  quantity: number;
  unit_major: number;
  source_currency: string;
  source_unit_minor: number;
  subtotal_major: number;
  within_budget: boolean | null;
  catalog_updated_at?: string;
  freight_major?: number;
  tariff_major?: number;
  landed_total_major?: number;
  tariff_rate?: number;
  de_minimis_applied?: boolean;
};

export interface ProductCard {
  recommendation?: import("./lib/recommendation").Recommendation;
  group_label?: string;
  product_type?: string;
  known_weight_kg?: number;
  evidence?: {
    source?: "catalog_snapshot";
    stock_source?: "inventory_snapshot";
    product_id?: string;
    basis: "type" | "identifier" | "platform_offer" | "candidate";
    type_source?: "declared" | "title_or_category";
    type_match?: "explicit" | "context" | "name";
    source_language?: string;
    platform: string;
    listing: string;
    catalog_date: string | null;
    sku_id: string;
    checked: string[];
    mapping: "catalog" | "conflict" | "unknown";
    model_code: string;
    weight_conflict: boolean;
    conflict_fields?: string[];
    verified_requirements?: string[];
    item_ranking?: "local_semantic";
    catalog_profile?: "semantic" | "matched" | "ambiguous" | "insufficient";
    review?: {reference:string; fields:("model"|"weight")[]};
    variant_spec?: {source:"sku"; sku_id:string; value:string; kind:"edition"|"option"};
    spec_clues?: {value:number; unit:string; source:"title"|"highlight"}[];
    can_compare: boolean;
  };
  pricing?: SkuQuote;
  eligible_sku_ids?: string[];
  product_id: string;
  title: string;
  brand: string;
  category: string;
  origin_country: string;
  price_major: number;
  currency: string;
  highlights: string[];
  skus: {
    sku_id: string;
    spec: string;
    price_major: number;
    currency: string;
    stock: number;
  }[];
  score: number;
  landed_price?: LandedPrice;
  description?: string;
  rating_summary?: { average: number; review_count: number } | null;
  rating_is_live?: boolean;
  ships_to?: string[];
  dimensions_cm?: { length?: number; width?: number; height?: number };
  updated_at?: string;
  default_sku_id?: string;
  image_url?: string | null;
  image_kind?: "illustration" | "placeholder";
  image_alt?: string;
  source_platform?: string;
  source_price_major?: number;
  source_currency?: string;
  canonical_product_id?: string;
  material_tags?: string[];
  weight_kg?: number;
}

export interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  runId?: string;
}

export interface DiagnosticEvent {
  id: string;
  type: string;
  label: string;
  timestamp: number | null;
  detail?: string;
}

/** 服务端投影的可展示执行过程，原始工具参数不进入界面状态。 */
export interface ExecutionActivity {
  id: string;
  runId: string;
  kind: "tool" | "thinking";
  toolCallId?: string;
  toolName?: string;
  label: string;
  status: "preparing" | "running" | "waiting" | "completed" | "error" | "cancelled" | "interrupted" | "approved";
  sequence: number;
  startedAt: number | null;
  finishedAt: number | null;
  inputSummary?: string;
  resultSummary?: string;
  content?: string;
  truncated?: boolean;
  source?: string;
}

export interface SessionSummary {
  pinned?: boolean;
  id: string;
  title: string;
  updatedAt: number;
  source?: "server" | "local";
  origin?: "automation";
}

export interface ToolApproval { id: string; tool: string; label: string; arguments: string | Record<string, unknown> }

export interface ShoppingTask {
  requirements?: import("./lib/requirements").Requirements;
  directions?: {kind:string;count:number}[];
  suggestion?: string;
  tags: string[];
  stage: "running" | "review" | "empty" | "recheck" | "approval" | "clarify" | "interrupted" | "stopped";
  automatic: boolean;
  readOnly: boolean;
  reset: boolean;
}

export interface CommerceSnapshot {
  searchNotes?: import("./lib/recommendation").SearchNotes;
  shoppingTask?: ShoppingTask | null;
  openaiFallback?: boolean;
  activities?: ExecutionActivity[];
  productHistory?: {runId: string; updatedAt: number; products: ProductCard[]}[];
  shoppingForm?: unknown;
  toolApprovals?: ToolApproval[];
  skills: PublishedSkill[];
  skillsStatus: "loading" | "ready" | "error";
  skillsError: string | null;
  skillUsages: SkillUsage[];
  sessionId: string;
  messages: ChatMessage[];
  products: ProductCard[];
  events: DiagnosticEvent[];
  status: "idle" | "running" | "stopped" | "error";
  step: string;
  error: string | null;
  searchCompleted: boolean;
  history: SessionSummary[];
  confirmations: TradeConfirmation[];
  confirmationBusy: boolean;
  confirmationError: string | null;
  recoverableRunId: string | null;
  historyError: string | null;
}

export interface ShippingAddress {
  recipient_name: string;
  country: string;
  state: string;
  city: string;
  address_line: string;
  postal_code: string;
  phone: string;
}
export interface PrepareOrderInput {
  pricing?: QuoteBinding;
  items: { product_id: string; sku_id: string; quantity: number }[];
  shipping_address: ShippingAddress;
}
export interface OrderSnapshot {
  order_id: string;
  status: "CONFIRMED" | "CANCELLED";
  total_amount_minor: number;
  total_amount_major: number;
  currency: string;
  cancel_reason: string | null;
}
export interface TradeConfirmation {
  current_order_status?: "CANCELLED";
  confirmation_id: string;
  operation_id: string;
  action: "create" | "cancel";
  buyer_id: string;
  session_id: string;
  snapshot_hash: string;
  expires_at: string;
  expired: boolean;
  status: "pending" | "approved" | "rejected";
  payload: {
    pricing?: SkuQuote;
    items: {
      product_id: string;
      sku_id: string;
      title: string;
      unit_price_minor: number;
      currency: string;
      quantity: number;
    }[];
    shipping_address: ShippingAddress;
    total_amount_minor: number;
    currency: string;
    amount_scope: "merchandise_only";
    order_kind: "purchase_intent";
    order_id?: string;
    reason?: string;
    order_status?: string;
  };
  result: OrderSnapshot | null;
}

export interface PublishedSkill {
  id: string;
  version: string;
  title: string;
  description: string;
  scope: string;
  content_hash: string;
  expires_at: string | null;
}
export interface SelectedSkill {
  id: string;
  version: string;
  contentHash: string;
}
export interface SkillUsage {
  toolCallId: string;
  source?: "server_preload";
  id?: string;
  version?: string;
  title?: string;
  contentHash?: string;
  status: "reading" | "used" | "error";
}
