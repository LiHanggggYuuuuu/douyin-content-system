// 生效参数「人工确认」的客户端（L-03 落地口）。
//
// 为什么单独一页：`POST /api/attribution/run` 从 2026-10-22 起**只算建议值**，
// 不再改 `decision_params`（L-03「候选不会写入生效参数」）。没有这个页面，
// 合规就变成了"参数永远改不了"—— 那是把一个禁令做成了功能缺失。
//
// 三条显示纪律：
// 1. **建议值不是生效值**：`param_proposals[].applied` 恒为 false，界面不得显示成"已生效"。
// 2. **必须区分「有确认痕迹」与「历史自动值」**：老库的生效参数都是归因自动写的，
//    一条 `manual_confirm` 痕迹都没有。界面不能替它们显示"已确认"。
// 3. **没有批量、没有自动**：一次只确认一条；`operator` 必须人手填，不预填、不记住。
//
// ⚠️ 为什么用 `traceApi.ts` 的 `http` 而不是 `api.ts` 的那一个：
// `api.ts` 的 `http` 只抛 `new Error(e.detail || ...)` —— **丢掉 `detail.code`**，
// 界面就只能显示一句中文，查不了"该怎么办"表，`OPERATOR_NOT_HUMAN` 也落不到屏幕上。
// `traceApi.ts` 的 `http` 把 `{code,message,hint}` 三件都带出来，是 P9 的既定错误形状。
import { http } from "./traceApi";

/** 一条确认痕迹。`kind === "manual_confirm"` 才是**人**签的。 */
export interface ParamTrace {
  kind?: string;
  by?: string;
  at?: string;
  value?: number;
  analysis_id?: number | null;
  [k: string]: unknown;
}

export interface ParamRow {
  id: number;
  param_type: string;
  scope: { template_id?: number; [k: string]: unknown };
  value: number;
  sample_count: number;
  confidence: string | null;
  locked_by_user: boolean;
  updated_at: string | null;
  /** 接口原样带出（服务端 `list_params`）。空数组 = 一次人工确认都没有。 */
  last_evidence_ids: ParamTrace[];
  /**
   * **最近一次**人工确认（P9 收尾之三新增的独立列）。
   *
   * ⚠️ 存量行这两个是 `null` —— 它们从来没人确认过。界面必须显示「无记录」，
   * 不能因为 `value` 有数字就当成"已确认"（那是替历史补签字）。
   */
  confirmed_by: string | null;
  confirmed_at: string | null;
}

export interface AppliedParam {
  id: number;
  param_type: string;
  scope: { template_id?: number; [k: string]: unknown };
  value: number;
  confirmed_by: string;
  confirmed_at: string;
  /** 采纳的是哪条建议；没传就是 null。界面据此把那条建议标成「已采纳」。 */
  proposal_id: string | null;
}

/**
 * **落库的**建议值（`GET /api/attribution/proposals`）。
 *
 * 与 `ParamProposal`（`POST /run` 响应里的那个）是同一件事的两个时刻：
 * 跑完归因拿到的是"刚算出来的"，这里读到的是"存下来的"。
 * 后者才能跨会话 —— 这正是本批要解决的问题。
 */
export interface StoredProposal {
  id: string;
  param_type: string;
  template_id: number;
  current_value: number | null;
  proposed_value: number;
  sample_count: number;
  locked: boolean;
  source_analysis_id: number | null;
  status: "pending" | "confirmed" | "superseded";
  /**
   * **派生字段**，不是状态。`status` 仍是 `pending`，只是到期了。
   * 过期只能重算 —— 确认过期建议等于用两周前的业务数据替今天签字。
   */
  is_expired: boolean;
  expires_at: string | null;
  note: string | null;
  superseded_by_id: string | null;
  confirmed_by: string | null;
  confirmed_at: string | null;
  confirmed_param_id: number | null;
  created_at: string | null;
}

/** 归因算出的**建议值**。`applied` 在类型层就写死 `false` —— 它不可能是 true。 */
export interface ParamProposal {
  param_type: string;
  scope: { template_id?: number; [k: string]: unknown };
  current_value: number | null;
  decayed_value?: number;
  proposed_value: number;
  sample_count: number;
  locked: boolean;
  applied: false;
  note: string;
}

export interface DueReview {
  knowledge_id: number;
  kind: string;
  status: string;
  days_since_created?: number;
  half_life_days?: number;
  days_overdue: number;
  note?: string;
}

export interface RunSummary {
  analysis_id: number;
  gated: boolean;
  gate_note: string;
  param_proposals: ParamProposal[];
  due_reviews: DueReview[];
  knowledge_created: number[];
  knowledge_flagged_for_review: number[];
}

export async function listParams(): Promise<ParamRow[]> {
  const r = await http<{ ok: boolean; data: { items: ParamRow[] } }>(
    "/api/attribution/params",
  );
  return r.data.items;
}

/**
 * 读**已落库的**建议值。
 *
 * `status` 传空串 = 不过滤（审计要看全部）。默认只取 `pending`。
 * ⚠️ 过期的不隐藏：接口照样返回，只把 `is_expired` 标出来 —— 隐藏会让人以为
 * "没有建议"，而事实是"有建议但太旧"，这两件事该做的动作完全不同。
 */
export async function listProposals(status = "pending"): Promise<StoredProposal[]> {
  const r = await http<{ ok: boolean; data: { items: StoredProposal[] } }>(
    `/api/attribution/proposals?status=${encodeURIComponent(status)}`,
  );
  return r.data.items;
}

export function applyParam(payload: {
  param_type: string;
  template_id: number;
  value: number;
  operator: string;
  /** 采纳哪条建议。传了就由服务端校验「仍 pending 且没过期」。 */
  proposal_id?: string | null;
}): Promise<AppliedParam> {
  return http<{ ok: boolean; data: AppliedParam }>("/api/attribution/params/apply", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  }).then((r) => r.data);
}

/**
 * 跑一次归因，只为拿建议值。
 *
 * ⚠️ 这**不是只读接口**：它会归档一条 `analyses`、可能沉淀候选知识。界面上必须写明，
 * 不能让店主以为"看一眼建议"没有代价。
 */
export function runAttribution(): Promise<RunSummary> {
  return http<{ ok: boolean; data: RunSummary }>("/api/attribution/run", {
    method: "POST",
  }).then((r) => r.data);
}

/** 从痕迹里挑出**人工**确认的那几条。系统自动写的 evidence 不算。 */
export function manualTraces(row: ParamRow): ParamTrace[] {
  return (row.last_evidence_ids ?? []).filter((t) => t?.kind === "manual_confirm");
}

/** 最近一次人工确认（没有就返回 null —— 调用方必须区分，不能补一个默认值）。 */
export function lastManual(row: ParamRow): ParamTrace | null {
  const list = manualTraces(row);
  return list.length ? list[list.length - 1] : null;
}

export const PARAM_TYPES = ["模板分", "素材分", "全局"] as const;
