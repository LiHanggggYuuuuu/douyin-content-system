// P6 批次 5 / T25 成片人工内容审核 API 客户端。
//
// 落点：契约 §11 `POST /renders/{id}/review`（同族的只读 `GET /renders/{id}/quality`
//       与重跑 `POST /renders/{id}/quality`）；主 PRD §10 C-03 人工复核；
//       验收矩阵 §6 T25「人工内容审核」。
//
// ⚠️ 四条必须保留的语义（照抄后端 docstring，不是前端发挥）：
//
// 1. **机械通过独立于人工内容审核**（T24 原文）。`quality_report`（机械）与
//    `review_report`（人工）是两个字段。`quality_report === null` 的意思是
//    **这条路还没跑过**，绝不是"跑过了没问题" —— 界面必须把 null 显示成
//    "未检测"，不许显示成"通过"。
// 2. **退回必须指向具体镜头/事实**（T25 原文「关键项任何一项失败都退回具体
//    镜头/事实」）。非批准决定下，每个判为失败的复核项都要带至少一条结构化
//    指向（shot_id / asset_id / fact_version_id 至少一个），否则后端 400。
// 3. `publishable` 是**算出来的结论**，不是被写回去的状态位。它要求三层
//    （机械 + 业务 + 人工）**都通过且都判过**；任何一项没判，就不许可发布。
// 4. **复核清单不从本文件写死** —— 项 id / 中文标签 / 来源都从
//    `GET /renders/{id}/quality` 的 `review_items` / `review_labels` /
//    `review_sources` 读。两处各写一份清单，迟早对不上。

const BASE = ""; // vite proxy → http://127.0.0.1:8000

export class RenderApiError extends Error {
  status: number;
  constructor(message: string, status = 0) {
    super(message);
    this.status = status;
  }
}

async function http<T>(path: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(`${BASE}${path}`, init);
  if (!resp.ok) {
    let message = `HTTP ${resp.status}`;
    try {
      const body = await resp.json();
      const detail = body?.detail;
      if (typeof detail === "string") message = detail;
      else if (detail) message = detail.message || message;
      else if (body?.error) message = body.error;
    } catch {
      /* ignore */
    }
    throw new RenderApiError(message, resp.status);
  }
  return resp.json() as Promise<T>;
}

const jsonBody = (method: string, body: unknown): RequestInit => ({
  method,
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body),
});

// ------------------------------------------------------------------ 类型

/** 单项判据的三态。**三态不可塌陷成两态** —— `NOT_EVALUATED` 是"没判"，不是"通过"。 */
export type CheckStatus = "OK" | "FAILED" | "NOT_EVALUATED";

export interface CheckItem {
  status: CheckStatus;
  detail: string;
  measured: unknown;
  expected: unknown;
}

export interface ReportBase {
  items: Record<string, CheckItem>;
  failed: string[];
  not_evaluated: string[];
  ok: boolean;
  fully_evaluated: boolean;
}

export interface TechnicalReport extends ReportBase {
  media: Record<string, unknown>;
  file_hash: string | null;
}

export interface BusinessReport extends ReportBase {
  detail: Record<string, unknown>;
}

/** 一条退回指向（必须落在镜头 / 素材 / 事实版本三者之一上）。 */
export interface Rejection {
  item: string;
  shot_id: string | null;
  asset_id: number | null;
  fact_version_id: string | null;
  note: string;
  /** 后端给的项中文名（回显用，不必前端查表）。 */
  label?: string;
  /** 落点摘要，如 `["shot:shot-3"]`。 */
  targets?: string[];
}

export interface ReviewReport {
  decision: "APPROVED" | "NEEDS_FIX" | "REJECTED";
  checks: Record<string, boolean>;
  reason: string;
  reviewer: string;
  unreviewed: string[];
  approved: boolean;
  failed_items?: string[];
  rejections?: Rejection[];
  labels?: Record<string, string>;
  sources?: Record<string, string>;
}

/** 落盘的机械报告（库里那份 JSON）。字段是三态判据的汇总。 */
export interface StoredQualityReport {
  status?: string;
  code?: string | null;
  publishable?: boolean;
  blocking_reasons?: string[];
  technical?: TechnicalReport | null;
  business?: BusinessReport | null;
  review?: ReviewReport | null;
  /** 草稿模式：没有成片文件，无从机械必检（不是"通过"）。 */
  not_applicable?: string;
  qa_error?: string;
  sources?: Record<string, string>;
}

export interface PlanScope {
  plan_id: string;
  shot_ids: string[];
  asset_ids: number[];
  fact_version_ids: string[];
}

export interface QualityPayload {
  video_out_id: number;
  file_path: string | null;
  status: string;
  plan_id: string | null;
  quality_report: StoredQualityReport | null;
  review_report: ReviewReport | null;
  /** 复核清单（唯一来源）—— C-03 八项 + T25 补充四项。 */
  review_items: string[];
  review_labels: Record<string, string>;
  review_sources: Record<string, string>;
  /** 该成片所依据计划允许的退回指向范围；`null` = 没有关联计划。 */
  plan_scope: PlanScope | null;
}

export interface RejectionIn {
  item: string;
  shot_id?: string | null;
  asset_id?: number | null;
  fact_version_id?: string | null;
  note?: string;
}

export interface ReviewSubmitIn {
  checks: Record<string, boolean>;
  decision: "APPROVED" | "NEEDS_FIX" | "REJECTED";
  reason?: string;
  reviewer: string;
  rejections?: RejectionIn[];
}

export interface RejectionScope {
  /** 到底做没做"计划内指向校验" —— `false` 不是"校验通过"，是"没做"。 */
  checked: boolean;
  reason?: string;
  plan_id?: string | null;
  checked_against?: {
    shot_ids: string[];
    asset_ids: number[];
    fact_version_ids: string[];
  };
}

export interface ReviewSubmitResult extends QualityPayload {
  verdict: {
    status: string;
    code: string | null;
    publishable: boolean;
    blocking_reasons: string[];
    review: ReviewReport | null;
    failed_items?: string[];
    rejections?: Rejection[];
  };
  rejection_scope: RejectionScope;
}

// ------------------------------------------------------------------ 接口

export function getRenderQuality(videoOutId: number): Promise<{ ok: boolean; data: QualityPayload }> {
  return http(`/api/v1/renders/${videoOutId}/quality`);
}

/** 重跑机械必检（**只回写这条成片自己的报告字段**，不改 status、不发布）。 */
export function runRenderQuality(
  videoOutId: number,
  payload: {
    plan?: Record<string, unknown> | null;
    output_sections?: string[] | null;
    asset_ids?: number[] | null;
    fact_version_ids?: string[] | null;
    safe_area?: number[] | null;
  } = {},
): Promise<{ ok: boolean; data: QualityPayload }> {
  return http(`/api/v1/renders/${videoOutId}/quality`, jsonBody("POST", payload));
}

export function submitRenderReview(
  videoOutId: number,
  payload: ReviewSubmitIn,
): Promise<{ ok: boolean; data: ReviewSubmitResult }> {
  return http(`/api/v1/renders/${videoOutId}/review`, jsonBody("POST", payload));
}

// ------------------------------------------------------------------ 展示辅助

export const CHECK_STATUS_LABEL: Record<CheckStatus, string> = {
  OK: "通过",
  FAILED: "未通过",
  NOT_EVALUATED: "未判",
};

export const CHECK_STATUS_COLOR: Record<CheckStatus, string> = {
  OK: "var(--good)",
  FAILED: "var(--bad)",
  NOT_EVALUATED: "var(--warn)",
};

export const DECISION_LABEL: Record<string, string> = {
  APPROVED: "批准",
  NEEDS_FIX: "待修",
  REJECTED: "拒绝",
};

/** 机械报告里 11 条判据的中文名（与后端 `CHECK_LABELS` 同名；缺了就说缺了）。 */
export const CHECK_LABELS: Record<string, string> = {
  decode_ok: "可完整解码",
  video_stream_present: "存在视频流",
  audio_stream_present: "存在音轨",
  resolution_matches: "分辨率符合",
  fps_matches: "帧率符合",
  codec_matches: "编码符合",
  pixel_format_matches: "像素格式符合",
  faststart: "流式头（faststart）",
  duration_matches_plan: "时长与计划相符",
  subtitles_within_safe_area: "字幕不越界",
  required_sections_present: "无必需段丢失",
  asset_identity_no_conflict: "素材身份/用途满足生产条件",
  fact_versions_current: "引用事实版本仍有效",
};

/** 把后端返回的媒体指纹压成一行（取不到就说取不到）。 */
export function mediaSummary(media: Record<string, unknown> | null | undefined): string {
  if (!media) return "—";
  const w = media.width, h = media.height, fps = media.fps;
  const vc = media.video_codec, ac = media.audio_codec, pf = media.pixel_format;
  const dur = typeof media.duration_ms === "number" ? (media.duration_ms / 1000).toFixed(2) + "s" : "—";
  if (media.error) return `探测失败：${String(media.error)}`;
  return `${w ?? "?"}×${h ?? "?"} · ${fps ?? "?"}fps · ${vc ?? "?"}/${pf ?? "?"} · ${ac ?? "无音轨"} · ${dur}`;
}
