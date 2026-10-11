// P7 批 2（T29/T30）：新口径指标面 —— 与旧 `/api/publish/metrics*`（legacy，读旧 metrics 表）
// 是**两条不同口径的链路**。本文件只调 `/api/v1/metrics/*`。

const BASE = ""; // vite proxy → http://127.0.0.1:8000

async function http<T>(path: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(`${BASE}${path}`, init);
  if (!resp.ok) {
    let msg = `HTTP ${resp.status}`;
    try {
      const e = await resp.json();
      const d = e?.detail;
      msg = typeof d === "string" ? d : d ? `${d.code || "ERR"}: ${d.message || ""}` : msg;
    } catch {
      /* ignore */
    }
    throw new Error(msg);
  }
  return resp.json() as Promise<T>;
}

export interface RowError {
  row: number;
  code: string;
  message: string;
}

export interface StagedRow {
  row_no: number;
  action?: "INSERT" | "SKIP" | "REVISE";
  scope?: string;
  source?: string;
  publication_id?: string | null;
  source_cutoff_at?: string;
  traffic_type?: string;
  values?: Record<string, number | null>;
  current_head?: { snapshot_id: string; revision: number; values: Record<string, unknown> };
  source_conflict?: { source: string; snapshot_id: string; values: Record<string, unknown> }[];
}

export interface ImportPreview {
  batch_id: string;
  status: string;
  reused: boolean;
  total_rows: number | null;
  importable_rows: number | null;
  error_rows: number | null;
  row_errors: RowError[];
  staged_rows: StagedRow[];
  pending_revisions: { row: number; source?: string; current_head?: unknown }[];
  conflicts: { row: number; source?: string; other_sources: string[]; status: string }[];
  confirmation_required: boolean;
  partial_note?: string | null;
}

export interface CommitResult {
  batch_id: string;
  status: string;
  inserted: number;
  skipped: number;
  revised: number;
  committed_rows: number[];
  partial_note?: string | null;
  unwritten_error_rows: number;
}

/** 上传 CSV 做**只读**预览（不写业务快照）。同文件同 mapping 重复调用返回原批。 */
export function previewMetricsImport(
  file: File,
  mappingVersion: string,
): Promise<{ ok: boolean; data: ImportPreview }> {
  const fd = new FormData();
  fd.append("file", file);
  fd.append("mapping_version", mappingVersion);
  return http("/api/v1/metrics/import/preview", { method: "POST", body: fd });
}

/** 回看某一批的预览（逐行问题 / 待确认修订 / 来源冲突）。 */
export function getMetricsBatch(batchId: string): Promise<{ ok: boolean; data: ImportPreview }> {
  return http(`/api/v1/metrics/batches/${encodeURIComponent(batchId)}`);
}

/**
 * 提交（幂等）。**未经确认不写部分正确行**：文件里有错误行、只提交一部分、或存在待确认
 * 修订时，`confirmed=false` 会被后端拒绝（409），这里原样抛给界面展示。
 */
export function commitMetricsImport(
  batchId: string,
  payload: { selected_rows?: number[]; confirmed: boolean; revision_policy?: string; partial_note?: string },
): Promise<{ ok: boolean; data: CommitResult }> {
  return http(`/api/v1/metrics/import/${encodeURIComponent(batchId)}/commit`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

// ---------------- T29 结论面 ----------------
export interface ConclusionMetric {
  metric: string;
  formula: string;
  value: number | null;
  status: string;
  reason: string | null;
  note?: string;
  numerator?: { column: string; value: number | null; state: string; missing_rows?: number };
  denominator?: { column: string; value: number | null; state: string; missing_rows?: number };
  detail?: Record<string, number>;
  original_rates?: number[];
  known_items?: Record<string, number | null>;
  missing_cost_fields?: string[];
  complete?: boolean;
}

export interface Conclusions {
  window: string;
  cohort: { n: number; plays: number; likes: number; like_play_ratio: number | null };
  traffic_groups: Record<
    string,
    { n: number; plays: number | null; likes: number | null; like_play_ratio: number | null; state: string }
  >;
  metrics: ConclusionMetric[];
  scope_isolation: {
    publication_rows: number;
    other_scope_row_count: number;
    groups: Record<string, { n: number; sources: string[]; paid_orders: number | null }>;
    allocation: { allocated_to_video: boolean; note: string };
  };
  organic_derivation: { allowed: boolean; organic_rows: number; note: string };
  excluded: Record<string, unknown>[];
  legend: Record<string, string>;
}

export function getMetricConclusions(
  window: string,
  sourcePriority = "",
): Promise<{ ok: boolean; data: Conclusions }> {
  const p = new URLSearchParams({ window });
  if (sourcePriority) p.set("source_priority", sourcePriority);
  return http(`/api/v1/metrics/conclusions?${p.toString()}`);
}
