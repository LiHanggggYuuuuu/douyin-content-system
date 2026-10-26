// P2.1 只读选品桥 API 客户端（契约 §2）。
//
// 注意：本组接口**不套** {ok, data} 信封，直接返回资源本身（与 /health 一致；
// /api/v1/jobs 用的是信封式，属历史差异，统一应另开一次清理，不在本阶段顺手改）。
//
// 另一条必须保留的语义：POST /sync 返回 HTTP 200 **不代表**同步成功。
// 判定一律看返回体里的 status / ok 字段，不要把 200 当成功。
const BASE = ""; // vite proxy → http://127.0.0.1:8000

async function http<T>(path: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(`${BASE}${path}`, init);
  if (!resp.ok) {
    let msg = `HTTP ${resp.status}`;
    try {
      const e = await resp.json();
      const d = e?.detail;
      msg = typeof d === "string" ? d : d?.message || e.error || msg;
    } catch {
      /* ignore */
    }
    throw new Error(msg);
  }
  return resp.json() as Promise<T>;
}

export interface SelectionProbe {
  reachable: boolean;
  code: string | null;
  message: string | null;
  hint: string | null;
  write_refused?: boolean;
  /** 各必需表的行数。可达 ≠ 有数据：空 schema 库也能通过列检查。 */
  row_counts?: Record<string, number>;
  /** 必需表里有没有行。false 时 code 为 SOURCE_EMPTY。 */
  has_records?: boolean;
  missing_required_columns?: Record<string, string[]>;
  missing_optional_columns?: Record<string, string[]>;
  missing_review_columns?: string[];
  source_review_complete?: boolean;
  db_identity?: string;
}

export interface MissingField {
  table: string;
  column: string;
  severity: "optional" | "review_integrity" | string;
}

export interface SnapshotBrief {
  id: string;
  captured_at: string | null;
  schema_version: string;
  source_system: string;
  source_db_identity: string;
  source_hash: string;
  preferences_hash: string;
  is_complete: boolean;
  source_review_complete: boolean;
  missing_fields: MissingField[];
  note: string | null;
}

export interface SyncRunBrief {
  id: string;
  status: string;
  trigger: string;
  started_at: string | null;
  finished_at: string | null;
  error_code: string | null;
  error_message: string | null;
  snapshot_id: string | null;
  records_read: number;
  records_written: number;
  absent_marked: number;
  empty_source_warning: boolean;
}

export interface SelectionStatus {
  source_system: string;
  configured: boolean;
  discovery: string;
  source_path: string | null;
  probe: SelectionProbe;
  latest_success: SnapshotBrief | null;
  last_run: SyncRunBrief | null;
  // 最近一轮产生的快照（可能是被一致性守卫拦下的"不完整"轮，指针不会推进）
  last_run_snapshot: SnapshotBrief | null;
  counts: Record<string, number>;
  failed_runs: number;
  warnings: string[];
  fix_hints: string[];
}

export interface SyncOutcome {
  run_id: string;
  status: string;
  ok: boolean;
  error_code: string | null;
  error_message: string | null;
  snapshot_id: string | null;
  records_read: number;
  records_written: number;
  absent_marked: number;
  is_complete: boolean;
  empty_source_warning: boolean;
  source_review_complete: boolean;
  source_hash: string | null;
  pointer_advanced: boolean;
  note?: string;
}

export function getSelectionStatus(): Promise<SelectionStatus> {
  return http<SelectionStatus>("/api/v1/selection/status");
}

export function listSnapshots(limit = 20): Promise<{ items: SnapshotBrief[] }> {
  return http<{ items: SnapshotBrief[] }>(`/api/v1/selection/snapshots?limit=${limit}`);
}

export function syncSelection(): Promise<SyncOutcome> {
  return http<SyncOutcome>("/api/v1/selection/sync", { method: "POST" });
}

// ============ 快照保留策略（默认 60 天）============
// 挂在 /api/v1/maintenance 而不是 /selection：后者有一条"只有 /sync 一个写入口"
// 的自我声明式守卫，保留策略是写端点，放进去会让那句声明变成假的。
//
// 另一条与 /sync 相同的语义：POST 返回 200 **不代表**已经删除，
// 判据是返回体里的 dry_run 与 snapshots_pruned。
export interface RetentionDecision {
  snapshot_id: string;
  captured_at: string;
  is_complete: boolean;
  item_count: number;
  age_days: number;
  action: "KEEP" | "PRUNE";
  reason: string | null;
}

export interface RetentionOutcome {
  retention_days: number;
  cutoff: string;
  evaluated_at: string;
  dry_run: boolean;
  total_snapshots: number;
  keep_count: number;
  prune_count: number;
  items_pruned: number;
  snapshots_pruned: number;
  links_unpinned: number;
  dangling_gate_check_refs: number;
  dangling_run_refs: number;
  keep_reasons: Record<string, number>;
  decisions: RetentionDecision[];
  auto_prune_enabled?: boolean;
  ok?: boolean;
  note?: string;
}

// 保留原因的人话对照。新增原因时这里必须同步补，否则界面会显示英文码。
export const KEEP_REASON_LABEL: Record<string, string> = {
  WITHIN_RETENTION_WINDOW: "在保留窗口内",
  LATEST_SUCCESS_POINTER: "当前最新成功快照",
  REFERENCED_BY_RESEARCH_TASK: "被研究任务引用（删了任务无法复现）",
  REFERENCED_BY_ACTIVE_RUN: "有同步正在进行",
  NEWEST_SNAPSHOT: "最新一份（兜底保留）",
};

export function previewSnapshotRetention(
  retentionDays?: number,
): Promise<RetentionOutcome> {
  const q = retentionDays === undefined ? "" : `?retention_days=${retentionDays}`;
  return http<RetentionOutcome>(`/api/v1/maintenance/snapshot-retention${q}`);
}

export function pruneSnapshots(
  dryRun: boolean,
  retentionDays?: number,
): Promise<RetentionOutcome> {
  const params = new URLSearchParams({ dry_run: String(dryRun) });
  if (retentionDays !== undefined) params.set("retention_days", String(retentionDays));
  return http<RetentionOutcome>(
    `/api/v1/maintenance/snapshot-retention/prune?${params.toString()}`,
    { method: "POST" },
  );
}
