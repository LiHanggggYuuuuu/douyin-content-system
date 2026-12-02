import type { Asset, Hint, ListResult, SemanticItem, TagDict, UploadResult } from "./types";

const BASE = ""; // vite proxy → http://127.0.0.1:8000

async function http<T>(path: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(`${BASE}${path}`, init);
  if (!resp.ok) {
    let msg = `HTTP ${resp.status}`;
    try {
      const e = await resp.json();
      msg = e.detail || e.error || msg;
    } catch {
      /* ignore */
    }
    throw new Error(msg);
  }
  return resp.json() as Promise<T>;
}

export function listAssets(params: Record<string, string | number | boolean | undefined>): Promise<ListResult> {
  const qs = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== "") qs.set(k, String(v));
  }
  return http<{ ok: boolean; data: ListResult }>(`/api/assets?${qs.toString()}`).then((r) => r.data);
}

// ---------------- 文件夹（G-12，PRD A1） ----------------
export interface FolderItem {
  id: number;
  name: string;
  asset_count: number;
  created_at: string | null;
}

export function listFolders(): Promise<{ ok: boolean; data: { items: FolderItem[] } }> {
  return http("/api/folders");
}

export function createFolder(name: string): Promise<{ ok: boolean; data: { id: number; name: string } }> {
  return http("/api/folders", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name }),
  });
}

export function deleteFolder(id: number): Promise<{ ok: boolean; data: { id: number } }> {
  return http(`/api/folders/${id}`, { method: "DELETE" });
}

export function setAssetFolder(assetId: number, folderId: number | null): Promise<{ ok: boolean; data: { id: number; folder_id: number | null } }> {
  return http(`/api/assets/${assetId}/folder`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ folder_id: folderId }),
  });
}

export function getAsset(id: number): Promise<{ ok: boolean; data: Asset }> {
  return http(`/api/assets/${id}`);
}

/** 入库时一并登记的身份与来源事实（实施手册 §9 P5.2 第 1 条）。
 *
 *  ⚠️ `rights_scope` **留空即 NULL（用途未确认）**，界面**不预选** `self_shot` ——
 *  替业主声明权利不是实现者能做的事。同一条理由，`variant_ids` 只是**候选**，
 *  不是"确认"（确认走 assetIndexApi.confirmIdentity）。
 */
export interface UploadMeta {
  rights_scope?: string;
  shot_at?: string;
  license_note?: string;
  variant_ids?: string[];
}

export function uploadAsset(file: File, meta: UploadMeta = {}): Promise<{ ok: boolean; data: UploadResult }> {
  const fd = new FormData();
  fd.append("file", file);
  if (meta.rights_scope) fd.append("rights_scope", meta.rights_scope);
  if (meta.shot_at) fd.append("shot_at", meta.shot_at);
  if (meta.license_note) fd.append("license_note", meta.license_note);
  for (const v of meta.variant_ids || []) fd.append("variant_ids", v);
  return http("/api/assets/upload", { method: "POST", body: fd });
}

export function patchTags(
  id: number,
  payload: { layer: string; tags: string[]; replace?: boolean },
): Promise<{ ok: boolean; data: Asset }> {
  return http(`/api/assets/${id}/tags`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export function applySuggestion(
  id: number,
  payload: { include: string[]; exclude: string[] },
): Promise<{ ok: boolean; data: Asset }> {
  return http(`/api/assets/${id}/apply-suggestion`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export function confirmAsset(id: number, tags?: Record<string, string[]>): Promise<{ ok: boolean; data: Asset }> {
  return http(`/api/assets/${id}/confirm`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ tags: tags || null }),
  });
}

export function getHints(id: number): Promise<{ ok: boolean; data: Hint[] }> {
  return http(`/api/workspace/${id}/hints`);
}

export function batchTag(payload: {
  asset_ids: number[];
  layer: string;
  tags: string[];
  replace?: boolean;
}): Promise<{ ok: boolean; data: { updated: number } }> {
  return http("/api/workspace/batch-tag", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export function getTagDict(): Promise<{ ok: boolean; data: TagDict }> {
  return http("/api/tags");
}

export function semanticSearch(
  q: string,
  k = 24,
  status = "",
): Promise<{ ok: boolean; data: { items: SemanticItem[]; query: string } }> {
  const qs = new URLSearchParams({ q, k: String(k), status });
  return http(`/api/assets/semantic-search?${qs.toString()}`);
}

export function deleteAsset(id: number): Promise<{ ok: boolean }> {
  return http(`/api/assets/${id}`, { method: "DELETE" });
}

// ---------------- 环节②爆款解析 ----------------
export interface ViralVideo {
  id: number;
  title: string;
  author: string;
  source_url: string;
  duration: number;
  parse_status: "待拆解" | "已拆解" | "拆解失败";
  breakdown: Record<string, unknown> | null;
  likes: number | null;
  comments: number | null;
  shares: number | null;
  created_at: string | null;
}

export interface TemplateItem {
  id: number;
  name: string;
  category: string;
  source_viral_ids: number[];
  structure: { start: string; segment: string; content: string }[] | null;
  target_duration: number;
  aspect_ratio: string;
  subtitle_style: Record<string, unknown> | null;
  params: Record<string, unknown> | null;
  status: "候选" | "实验" | "定型" | "淘汰";
  confidence: number;
  sample_count: number;
  created_at: string | null;
}

export function importViralFiles(files: File[]): Promise<{ ok: boolean; data: { created: ViralVideo[] } }> {
  const fd = new FormData();
  files.forEach((f) => fd.append("files", f));
  return http("/api/viral/import", { method: "POST", body: fd });
}

export function importViralUrl(url: string): Promise<{ ok: boolean; data: ViralVideo }> {
  return http("/api/viral/import-url", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ url }),
  });
}

export function listViral(parseStatus = ""): Promise<{ ok: boolean; data: { items: ViralVideo[]; total: number } }> {
  const qs = parseStatus ? `?parse_status=${encodeURIComponent(parseStatus)}` : "";
  return http(`/api/viral${qs}`);
}

export function runViralBreakdown(id: number): Promise<{ ok: boolean; data: ViralVideo }> {
  return http(`/api/viral/${id}/breakdown`, { method: "POST" });
}

// ---------------- 后台任务（P3-4：提交 + 轮询） ----------------
export interface Task {
  id: number;
  task_type: string;
  status: string; // 排队/执行中/成功/失败
  progress: number;
  message: string;
  result: Record<string, unknown> | null;
  error: string;
}

export function getTask(id: number): Promise<{ ok: boolean; data: Task }> {
  return http(`/api/tasks/${id}`);
}

// 失败任务重试（G-4）：返回新任务 id
export function retryTask(id: number): Promise<{ ok: boolean; data: { retried_from: number; task_id: number } }> {
  return http(`/api/tasks/${id}/retry`, { method: "POST" });
}

export function listTasks(taskType = ""): Promise<{ ok: boolean; data: { items: Task[] } }> {
  const qs = taskType ? `?task_type=${encodeURIComponent(taskType)}` : "";
  return http(`/api/tasks${qs}`);
}

async function pollTask(taskId: number, onProgress?: (t: Task) => void, intervalMs = 2000): Promise<Task> {
  while (true) {
    const { data } = await getTask(taskId);
    onProgress?.(data);
    if (data.status === "成功" || data.status === "失败") return data;
    await new Promise((r) => setTimeout(r, intervalMs));
  }
}

export async function breakdownAll(onProgress?: (t: Task) => void): Promise<{ ok: boolean; data: { success: number; failed: unknown[] } }> {
  const submitted = await http<{ ok: boolean; data: { task_id: number } }>("/api/viral/breakdown-all", { method: "POST" });
  const task = await pollTask(submitted.data.task_id, onProgress);
  if (task.status === "失败") throw new Error(task.error || "批量拆解失败");
  return { ok: true, data: (task.result || {}) as unknown as { success: number; failed: unknown[] } };
}

export function aggregateViral(): Promise<{
  ok: boolean;
  data: { mode: string; sample_count: number; result: Record<string, unknown> };
}> {
  return http("/api/viral/aggregate", { method: "POST" });
}

export function listTemplates(status = ""): Promise<{ ok: boolean; data: { items: TemplateItem[]; total: number } }> {
  const qs = status ? `?status=${encodeURIComponent(status)}` : "";
  return http(`/api/viral/templates${qs}`);
}

export function setTemplateStatus(id: number, status: string): Promise<{ ok: boolean; data: { id: number; status: string } }> {
  return http(`/api/viral/templates/${id}/status`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ status }),
  });
}

// 模板人工编辑（G-6：校准结构/参数/名称）
export function editTemplate(
  id: number,
  payload: Partial<{ name: string; category: string; structure: unknown[]; target_duration: number; aspect_ratio: string; subtitle_style: Record<string, unknown>; params: Record<string, unknown> }>,
): Promise<{ ok: boolean; data: { id: number; name: string; status: string } }> {
  return http(`/api/viral/templates/${id}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

// ---------------- 环节③智能成片 ----------------
export interface DegradeReport {
  total_segments: number;
  used_segments: number;
  missing_segments: { segment: string; duration: number; reason: string }[];
  degraded: { segment: string; reason: string }[];
  suggestions: string[];
}

export interface VideoOut {
  id: number;
  template_id: number | null;
  plan_id: string | null;
  draft_path: string | null;
  asset_ids: number[];
  file_path: string | null;
  status: string;
  metrics: Record<string, unknown> | null;
  degrade_report: DegradeReport | null;
  segments: { segment: string; asset_id: number; duration: number; content?: string }[] | null;
  created_at: string | null;
}

export interface ComposeResult {
  ok: boolean;
  video_out_id: number | null;
  path: string;
  duration: number;
  segments: { segment: string; asset_id: number; duration: number; content: string }[];
  degrade_report?: DegradeReport;
  error?: string;
}

export async function composeVideo(templateId: number, addSubtitle = true, beatSync = true, onProgress?: (t: Task) => void): Promise<{ ok: boolean; data: ComposeResult }> {
  const submitted = await http<{ ok: boolean; data: { task_id: number } }>("/api/editing/compose", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ template_id: templateId, add_subtitle: addSubtitle, beat_sync: beatSync }),
  });
  const task = await pollTask(submitted.data.task_id, onProgress);
  if (task.status === "失败") throw new Error(task.error || "成片失败");
  return { ok: true, data: (task.result || {}) as unknown as ComposeResult };
}

export function genDraft(videoOutId: number): Promise<{ ok: boolean; data: { ok: boolean; draft_dir: string; segments: number; subtitles: number } }> {
  return http(`/api/editing/${videoOutId}/draft`, { method: "POST" });
}

export function listVideoOuts(): Promise<{ ok: boolean; data: { items: VideoOut[] } }> {
  return http("/api/editing/outs");
}

export function analyzeBeat(assetId: number): Promise<{
  ok: boolean;
  data: { bpm: number; beats: number[]; ok: boolean; n_beats: number; reason?: string };
}> {
  return http(`/api/editing/analyze-beat?asset_id=${assetId}`, { method: "POST" });
}

export function transcribeAsset(assetId: number): Promise<{
  ok: boolean;
  data: { asset_id: number; segments: { start: number; end: number; text: string }[]; count: number };
}> {
  return http(`/api/editing/transcribe?asset_id=${assetId}`, { method: "POST" });
}

// ---------------- 环节④⑤⑥数据回流 + 归因 + 知识 ----------------
// P6.7（T26）：发布不再是"给成片打个状态"。"平台视频ID/链接、账号、发布时间…形成
// Publication"，且「同文件多次发布是不同 Publication」⇒ 账号与平台视频ID 是**必填**，
// 后端缺一即 400 INVALID_FIELD；返回值里带 ``publication_id``（两次发布各一条）。
export interface PublicationRow {
  publication_id: string;
  render_id: number;
  file_hash: string;
  platform: string;
  account_id: string;
  platform_video_id: string;
  url: string | null;
  title: string | null;
  published_at: string | null;
  product_mapping: Record<string, unknown> | null;
  price_context: Record<string, unknown> | null;
  traffic_type: string;
  status: string;
  created_by: string | null;
}

export function markPublished(
  videoOutId: number,
  platform: string,
  title: string,
  link: string,
  accountId: string,
  platformVideoId: string,
): Promise<{
  ok: boolean;
  data: {
    id: number; status: string; platform: string; title: string; link: string;
    publication_id: string; reused: boolean; file_hash: string;
  };
}> {
  return http(`/api/publish/${videoOutId}/mark-published`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      platform, title, link,
      account_id: accountId,
      platform_video_id: platformVideoId,
    }),
  });
}

export function listPublications(videoOutId?: number): Promise<{
  ok: boolean; data: { items: PublicationRow[]; count: number };
}> {
  const q = videoOutId ? `?video_out_id=${videoOutId}` : "";
  return http(`/api/publish/publications${q}`);
}

export interface MetricRow {
  id: number;
  video_out_id: number;
  publication_id: string | null;
  play: number; like: number; comment: number; share: number;
  favorite: number; follow_gain: number;
  completion_rate: number | null; source: string; fetch_time: string | null;
  is_invested: boolean;
}

export function addMetrics(videoOutId: number, payload: Record<string, number | string | boolean | null>): Promise<{ ok: boolean; data: MetricRow }> {
  return http(`/api/publish/${videoOutId}/metrics`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export function importMetricsCsv(file: File): Promise<{ ok: boolean; data: { imported: number; errors: string[] } }> {
  const fd = new FormData();
  fd.append("file", file);
  return http("/api/publish/metrics/import-csv", { method: "POST", body: fd });
}

export function listMetrics(videoOutId = 0, publicationId = ""): Promise<{ ok: boolean; data: { items: MetricRow[] } }> {
  const p = new URLSearchParams();
  if (videoOutId) p.set("video_out_id", String(videoOutId));
  if (publicationId) p.set("publication_id", publicationId);
  const q = p.toString();
  return http(`/api/publish/metrics${q ? `?${q}` : ""}`);
}

export interface AnalysisItem {
  id: number;
  scope: Record<string, unknown>;
  samples: Record<string, unknown>;
  metric_values: Record<string, unknown>;
  conclusion: string;
  caveats: string[];
  confidence: string;
  created_at: string | null;
}

export function runAttribution(): Promise<{ ok: boolean; data: Record<string, unknown> }> {
  return http("/api/attribution/run", { method: "POST" });
}

// 北极星辅助指标（G-3，PRD 2.2）
export interface OverviewStats {
  material_reuse_rate: number | null;
  reused_materials: number;
  used_materials: number;
  total_materials: number;
  template_usage_rate: number;
  template_outs: number;
  total_outs: number;
  median_play_template: number | null;
  median_play_non_template: number | null;
  note: string;
}

export function getOverviewStats(): Promise<{ ok: boolean; data: OverviewStats }> {
  return http("/api/attribution/overview");
}

export function listAnalyses(): Promise<{ ok: boolean; data: { items: AnalysisItem[] } }> {
  return http("/api/attribution/analyses");
}

export interface KnowledgeItem {
  id: number;
  kind: string;
  scope: Record<string, unknown>;
  evidence: Record<string, unknown>;
  finding: string;
  action_advice: string;
  status: string;
  half_life_days: number;
  locked_by_user: boolean;
  created_at: string | null;
}

export function listKnowledge(kind = ""): Promise<{ ok: boolean; data: { items: KnowledgeItem[] } }> {
  const qs = kind ? `?kind=${encodeURIComponent(kind)}` : "";
  return http(`/api/attribution/knowledge${qs}`);
}

export function setKnowledgeStatus(id: number, status: string, locked?: boolean): Promise<{ ok: boolean; data: { id: number; status: string; locked: boolean } }> {
  return http(`/api/attribution/knowledge/${id}/status`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ status, locked: locked ?? null }),
  });
}

export interface DecisionParamItem {
  id: number;
  param_type: string;
  scope: Record<string, unknown>;
  value: number;
  sample_count: number;
  confidence: string;
  locked_by_user: boolean;
  updated_at: string | null;
}

export function listDecisionParams(): Promise<{ ok: boolean; data: { items: DecisionParamItem[] } }> {
  return http("/api/attribution/params");
}
