// P2.2 商品与事实 API 客户端。
//
// 一条必须保留的语义：POST /eligibility/check 返回 HTTP 200 **不代表**放行。
// 判定一律看返回体里的 allowed（与 /selection/sync 的 status 同理）。
const BASE = ""; // vite proxy → http://127.0.0.1:8000

export class ApiError extends Error {
  code: string;
  hint: string;
  constructor(message: string, code = "", hint = "") {
    super(message);
    this.code = code;
    this.hint = hint;
  }
}

async function http<T>(path: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(`${BASE}${path}`, {
    headers: { "Content-Type": "application/json" },
    ...init,
  });
  if (!resp.ok) {
    let message = `HTTP ${resp.status}`;
    let code = "";
    let hint = "";
    try {
      const body = await resp.json();
      const detail = body?.detail;
      if (typeof detail === "string") {
        message = detail;
      } else if (detail) {
        message = detail.message || message;
        code = detail.code || "";
        hint = detail.hint || "";
      } else if (body?.error) {
        message = body.error;
      }
    } catch {
      /* ignore */
    }
    throw new ApiError(message, code, hint);
  }
  return resp.json() as Promise<T>;
}

const json = (body: unknown): RequestInit => ({
  method: "POST",
  body: JSON.stringify(body),
});

// ------------------------------------------------------------------ 类型

export interface SourceLinkBrief {
  id: string;
  source_system: string;
  source_record_id: string;
  batch_id: string | null;
  present: boolean;
  absent_since: string | null;
  last_seen_at: string | null;
}

export interface FactVersionBrief {
  id: string;
  version: number;
  unknowns: string[];
  approved_at: string | null;
  approved_by: string | null;
  fields: string[];
}

export interface VariantBrief {
  id: string;
  product_id: string;
  variant_key: string;
  attributes: Record<string, unknown>;
  merchant_product_id: string | null;
  merchant_sku_id: string | null;
  physical_batch: string | null;
  arrival_state: string;
  arrival_confirmed_by: string | null;
  arrival_confirmed_at: string | null;
  latest_fact_version: FactVersionBrief | null;
}

export interface ProductBrief {
  id: string;
  name: string;
  category: string | null;
  production_state: string;
  version: number;
  note: string | null;
  created_at: string;
  updated_at: string;
  source_link: SourceLinkBrief | null;
  same_name_count: number;
  variants?: VariantBrief[];
  source_links?: SourceLinkBrief[];
}

export interface SameNameProduct {
  id: string;
  name: string;
  production_state: string;
  created_at: string;
}

export interface EligibilityLive {
  source_record_id: string;
  exists: boolean;
  selection_status: string | null;
  retracted_at: string | null;
  unknown_dimensions: boolean;
  review_integrity_ok: boolean;
  db_identity: string;
}

export interface EligibilityResult {
  allowed: boolean;
  ok: boolean;
  checkpoint: string;
  reason_code: string | null;
  message: string;
  ui_action: string | null;
  source_reachable: boolean;
  waiting_input: boolean;
  warnings: string[];
  detail: Record<string, unknown>;
  live: EligibilityLive | null;
  note?: string;
}

export interface FactVersion extends FactVersionBrief {
  variant_id: string;
  facts: Record<string, { value: unknown; source: string; evidence?: string[] }>;
  facts_hash: string;
  created_at: string;
}

export interface ResearchTaskBrief {
  id: string;
  purpose: string;
  target_ids: string[];
  selection_snapshot_id: string | null;
  preferences_version: string | null;
  status: string;
  note: string | null;
  created_at: string;
  input_diff?: {
    snapshot_changed: boolean;
    preferences_changed: boolean;
  };
}

// ------------------------------------------------------------------ 商品

export function listProducts(params: { query?: string; limit?: number } = {}) {
  const qs = new URLSearchParams();
  if (params.query) qs.set("query", params.query);
  qs.set("limit", String(params.limit ?? 100));
  return http<{ items: ProductBrief[] }>(`/api/v1/products?${qs}`);
}

export function getProduct(productId: string) {
  return http<ProductBrief>(`/api/v1/products/${productId}`);
}

export function createProduct(body: { name: string; category?: string; note?: string }) {
  return http<{
    product: ProductBrief;
    same_name_products: SameNameProduct[];
    merge_note: string | null;
  }>("/api/v1/products", json(body));
}

export function setProductionState(productId: string, state: string) {
  return http<{ product: ProductBrief }>(
    `/api/v1/products/${productId}/state`,
    json({ state }),
  );
}

export function linkSource(
  productId: string,
  body: { source_record_id: string; make_primary?: boolean; reassign?: boolean },
) {
  return http<{ product: ProductBrief; link: SourceLinkBrief }>(
    `/api/v1/products/${productId}/link-source`,
    json(body),
  );
}

export function listLinkCandidates(productId: string, limit = 50) {
  return http<{ items: Array<{ source_record_id: string; batch_id: string | null; present: boolean }>; note: string }>(
    `/api/v1/products/${productId}/link-candidates?limit=${limit}`,
  );
}

// ------------------------------------------------------------------ 规格

export function createVariant(
  productId: string,
  body: {
    variant_key: string;
    attributes?: Record<string, unknown>;
    merchant_product_id?: string;
    merchant_sku_id?: string;
    physical_batch?: string;
  },
) {
  return http<{ variant: VariantBrief }>(
    `/api/v1/products/${productId}/variants`,
    json(body),
  );
}

export function listVariants(productId: string) {
  return http<{ items: VariantBrief[] }>(`/api/v1/products/${productId}/variants`);
}

export function confirmArrival(variantId: string, state: string, confirmedBy: string) {
  return http<{ variant: VariantBrief }>(
    `/api/v1/variants/${variantId}/arrival`,
    json({ arrival_state: state, confirmed_by: confirmedBy }),
  );
}

// ------------------------------------------------------------------ 事实

export function listFacts(variantId: string) {
  return http<{ items: FactVersion[] }>(`/api/v1/variants/${variantId}/facts`);
}

export function createFacts(
  variantId: string,
  body: {
    facts: Record<string, { value: unknown; source: string; evidence?: string[] }>;
    unknowns?: string[];
    approve?: boolean;
    approved_by?: string;
  },
) {
  return http<{ fact_version: FactVersion }>(
    `/api/v1/variants/${variantId}/facts`,
    json(body),
  );
}

// ------------------------------------------------------------------ 核验

export const CHECKPOINTS = ["SUBMIT", "START", "FINAL_CONFIRM", "PUBLISH"] as const;
export type Checkpoint = (typeof CHECKPOINTS)[number];

export const CHECKPOINT_LABEL: Record<Checkpoint, string> = {
  SUBMIT: "提交",
  START: "开始运行",
  FINAL_CONFIRM: "最终确认",
  PUBLISH: "发布登记",
};

export function checkEligibility(body: {
  product_id: string;
  checkpoint: Checkpoint;
  variant_id?: string;
  required_fact_fields?: string[];
}) {
  return http<EligibilityResult>("/api/v1/eligibility/check", json(body));
}

export function listGateChecks(targetId: string, limit = 50) {
  return http<{
    items: Array<{
      id: string;
      checkpoint: string;
      target_kind: string;
      target_id: string;
      allowed: boolean;
      reason_code: string | null;
      source_reachable: boolean;
      checked_at: string;
      detail: Record<string, unknown>;
    }>;
  }>(`/api/v1/production-gate-checks?target_id=${targetId}&limit=${limit}`);
}

// ------------------------------------------------------------------ 研究任务

export function createResearchTask(body: {
  purpose: string;
  product_ids: string[];
  note?: string;
}) {
  return http<{ task: ResearchTaskBrief; note: string }>(
    "/api/v1/research-tasks",
    json(body),
  );
}

export function listResearchTasks(limit = 50) {
  return http<{ items: ResearchTaskBrief[] }>(`/api/v1/research-tasks?limit=${limit}`);
}
