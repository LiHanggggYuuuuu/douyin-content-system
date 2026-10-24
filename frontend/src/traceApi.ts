// P9 三组接口的客户端：全链路追溯 / 未完成项移交件 / 行动回执。
//
// 三条显示纪律（对应铁律，不是 UI 偏好）：
// 1. **不把 HTTP 成功当业务成功**：影响参数的动作一律读返回里的 applied/created。
// 2. **「等什么」与「谁来做」分开显示**：waiting（还没发生）不得渲染成 broken（接不上）。
// 3. **不知道就不说知道**：`null` 一律显示"—"，不补 0、不猜默认值。
const BASE = ""; // vite proxy → http://127.0.0.1:8000

/** 后端统一用 `{detail:{code,message,hint}}` 表达业务失败。 */
export class ApiError extends Error {
  code: string;
  hint: string | null;
  status: number;
  constructor(status: number, code: string, message: string, hint: string | null) {
    super(message);
    this.status = status;
    this.code = code;
    this.hint = hint;
  }
}

/** 错误码 → 界面上的「该怎么办」。没有映射的码原样显示，不猜。 */
export const ERROR_HINT: Record<string, string> = {
  INVALID_FIELD: "有字段不合法，检查必填项与长度。",
  ANCHOR_KIND_UNKNOWN: "锚点类型不在封闭集合内，从下拉里选。",
  ANCHOR_NOT_FOUND: "这个锚点不存在。先确认 id 是从列表里复制的。",
  AMBIGUOUS_ANCHOR: "这个锚点对应多条内容，系统不替你挑——请改用更具体的锚点。",
  BRIEF_NOT_FOUND: "任务书不存在。",
  PLAN_NOT_FOUND: "计划不存在。",
  BRIEF_WITHOUT_PRODUCT: "这份任务书没有关联商品，链从这里断了。",
  RENDER_WITHOUT_PLAN: "这条成片没有关联计划，是真断链，不是等待。",
  CHAIN_BROKEN_AT_RENDER: "成片与计划之间接不上，先补那一环再看追溯。",
  PRODUCT_NOT_FOUND: "这个商品不存在。空列表 ≠ 还没做决定。",
  INVALID_ACTION: "行动只能是「补拍」或「继续观察」。",
  INVALID_BASIS: "依据格式是 kind:id，例如 analysis:12。",
  BASIS_REQUIRED: "至少要给一条依据——没有依据的决定等于拍脑袋。",
  BASIS_NOT_FOUND: "依据指向的行不存在，先确认那条分析/快照真的在。",
  DECIDED_BY_REQUIRED: "必须写清是谁做的决定。",
  DECIDED_BY_NOT_HUMAN: "不能写 system/auto 这类系统占位名——这条要求是店主本人确认。",
  RECEIPT_NOT_FOUND: "这条回执不存在。",
  CROSS_PRODUCT_REF: "回执与任务书不属于同一个商品，不能挂。",
  NOT_A_LATER_ROUND: "只能挂到更晚的一轮任务书；同一轮或更早一轮都不算「下一轮」。",
  // 人工确认生效参数（L-03 落地口）。界面上的「该怎么办」全靠这几条。
  OPERATOR_REQUIRED: "必须写明确认人。空白确认 = 没人负责。",
  OPERATOR_NOT_HUMAN: "不能写 system/auto 这类系统占位名 —— 这条要求是店主本人确认。",
  UNKNOWN_PARAM_TYPE: "参数类型只有「模板分」「素材分」「全局」。",
  VALUE_REQUIRED: "必须给出确认值。",
  PARAM_APPLY_REJECTED: "这次确认被服务端拒了，原因见上面的说明。",
};

/** 统一请求封装。**导出**是给 `paramApi.ts` 复用：错误码解析（`detail.code`）只有这一份，
 *  复制一份出去迟早会走偏（一处解析 `detail.code`、另一处解析 `detail.error`）。 */
export async function http<T>(path: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(`${BASE}${path}`, init);
  if (!resp.ok) {
    let code = `HTTP_${resp.status}`;
    let message = `HTTP ${resp.status}`;
    let hint: string | null = null;
    try {
      const body = await resp.json();
      const d = body?.detail;
      if (d && typeof d === "object") {
        code = d.code ?? code;
        message = d.message ?? message;
        hint = d.hint ?? null;
      } else if (typeof d === "string") {
        message = d;
      }
    } catch {
      /* 响应不是 JSON：保留 HTTP 状态码，不编造原因 */
    }
    throw new ApiError(resp.status, code, message, hint ?? ERROR_HINT[code] ?? null);
  }
  return resp.json() as Promise<T>;
}

// ------------------------------------------------------------------ 追溯
export const ANCHOR_KINDS = [
  ["product", "商品"],
  ["brief", "内容任务书"],
  ["plan", "剪辑计划"],
  ["render", "成片"],
  ["publication", "发布记录"],
  ["analysis", "归因分析"],
  ["feedback", "选品反馈包"],
  ["evidence", "内容证据"],
] as const;

export interface TraceNode {
  ref: string;
  kind: string;
  id: string | number;
  version: number | string | null;
  status: string | null;
  label: string | null;
  [k: string]: unknown;
}

export interface TraceLink {
  from: string;
  to: string;
  via: string;
  via_kind: "foreign_key" | "shared_list" | string;
}

export interface TraceIssue {
  code: string;
  detail: string;
  [k: string]: unknown;
}

export interface TraceChain {
  ok: boolean;
  schema_version: string;
  anchor: { kind: string; id: string };
  spine: {
    product_id: string;
    brief_id: string | null;
    brief_version: number | null;
    path?: string[];
  };
  nodes: TraceNode[];
  links: TraceLink[];
  versions: Record<string, unknown>;
  product_consistency: Record<string, unknown>;
  actions: Record<string, unknown>;
  broken: TraceIssue[];
  waiting: TraceIssue[];
  completeness: {
    stage: string | null;
    closed: boolean | null;
    waiting_reason: string | null;
    waiting_detail: string | null;
    note: string;
  };
  notes: TraceIssue[];
  lookups?: Record<string, unknown>;
}

export function traceChain(kind: string, id: string, checkFiles = true): Promise<TraceChain> {
  const q = checkFiles ? "" : "?check_files=false";
  return http<TraceChain>(`/api/v1/trace/${encodeURIComponent(kind)}/${encodeURIComponent(id)}${q}`);
}

// ------------------------------------------------------------------ 移交件
export interface HandoverItem {
  code: string;
  owner: "software" | "owner" | "external" | string;
  kind: "click" | "work" | "wait" | string;
  origin?: string;
  action: string;
  done_when: string;
  source: string;
  blocking?: boolean;
  affects?: string[];
  [k: string]: unknown;
}

export interface HandoverSheet {
  ok: boolean;
  schema_version?: string;
  product_id?: string;
  verdict: "SOFTWARE_BLOCKED" | "WAITING_BUSINESS" | "READY_FOR_ACCEPTANCE" | string;
  items: HandoverItem[];
  checklist_extras: HandoverItem[];
  counts: Record<string, number>;
  coverage?: Record<string, unknown>;
  not_evaluated?: unknown[];
  [k: string]: unknown;
}

export function handover(productId: string): Promise<HandoverSheet> {
  return http<HandoverSheet>(`/api/v1/handover/${encodeURIComponent(productId)}`);
}

/** 全店视图里的一条待办：单品那栏的字段 + **它属于哪个商品**。
 *  ⚠️ 同一 code 跨商品**不合并** —— 合并后点进任一条都找不到具体商品。 */
export interface StoreTodo extends HandoverItem {
  product_id: string;
  product_name: string;
}

/** 一个商品在店铺视图里的**摘要**（不含 items —— 明细只有详情端点一个来源）。 */
export interface StoreProductRow {
  product_id: string;
  name: string;
  content_count: number;
  verdict: string;
  counts: Record<string, number>;
  open_codes: string[];
  blocking_codes: string[];
}

export interface StoreHandover {
  ok: boolean;
  schema_version: string;
  products_total: number;
  products_scanned: number;
  truncated: boolean;
  limit_products: number;
  /** **恒为 null**：不给店铺级判定。理由见 `why_no_store_verdict`。 */
  store_verdict: null;
  why_no_store_verdict: string;
  verdict_counts: Record<string, number>;
  counts: Record<string, number>;
  by_owner: { software: StoreTodo[]; owner: StoreTodo[]; external: StoreTodo[] };
  /** 手册 §13 里链上无状态可查的事项。**店铺级只算一次**，不乘商品数。 */
  checklist_extras: HandoverItem[];
  products: StoreProductRow[];
  products_without_content: { product_id: string; name: string }[];
  coverage?: Record<string, unknown>;
  not_evaluated?: unknown[];
  note: string;
}

export function storeHandover(limitProducts = 200): Promise<StoreHandover> {
  return http<StoreHandover>(`/api/v1/handover?limit_products=${limitProducts}`);
}

// ------------------------------------------------------------------ 行动回执
export interface Receipt {
  id: string;
  schema_version: string;
  product_id: string;
  action: "RESHOOT" | "KEEP_OBSERVING" | string;
  decided_by: string;
  decided_at: string;
  reason: string | null;
  basis: string[];
  from_brief_id: string | null;
  /**
   * **这条取代了哪一条**（店主改主意时）。`null` = 该议题的首条决定。
   * 回执只追加：被取代的那条仍然在，链上能数出"改过几次主意"。
   */
  supersedes_id?: string | null;
  receipt_hash: string;
  cited_by?: { brief_id: string; note: string | null; via: string }[];
  cited_count?: number;
  [k: string]: unknown;
}

export interface ReceiptPanorama {
  schema_version: string;
  product_id: string;
  receipts: Receipt[];
  counts: { receipts: number; cited: number; uncited: number };
  note: string;
}

export function listReceipts(productId: string): Promise<ReceiptPanorama> {
  return http<ReceiptPanorama>(
    `/api/v1/content-actions?product_id=${encodeURIComponent(productId)}`,
  );
}

export interface NewReceipt {
  product_id: string;
  action: string;
  decided_by: string;
  reason?: string | null;
  basis: string[];
  from_brief_id?: string | null;
  /**
   * **改主意**时指向被取代的那条回执。
   *
   * ⚠️ 它**不进幂等键**：同一份决定换个取代目标仍是同一份决定
   * （否则"重复提交返回原回执"会在这条路径上失效）。
   * 服务端会校验：目标存在 / 同商品 / 未被别的回执取代过。
   */
  supersedes_id?: string | null;
  created_by?: string | null;
}

export function createReceipt(payload: NewReceipt): Promise<{
  created: boolean;
  receipt: Receipt;
}> {
  return http(`/api/v1/content-actions`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export function linkReceipt(
  receiptId: string,
  payload: { brief_id: string; note?: string | null; created_by?: string | null },
): Promise<{ created: boolean; ref: Record<string, unknown> }> {
  return http(`/api/v1/content-actions/${encodeURIComponent(receiptId)}/refs`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

/** 行动类型的人话标签。**只这两类** —— 后端枚举是封闭两元。 */
export const ACTION_LABEL: Record<string, string> = {
  RESHOOT: "补拍",
  KEEP_OBSERVING: "继续观察",
};

/** 行动做完的标志（措辞与后端 `ACTION_DONE_WHEN` 同源）。 */
export const ACTION_DONE_WHEN: Record<string, string> = {
  RESHOOT: "补拍的镜头在下一轮任务书里出现，且能指回这条回执",
  KEEP_OBSERVING: "下一轮任务书里写明「继续观察」并指回这条回执",
};
