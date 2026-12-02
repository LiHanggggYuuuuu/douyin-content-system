export interface PlanSegment {
  section_id: string; asset_id: number; source_in_ms: number; source_out_ms: number; audio_mode: string;
}
export interface PlanDocument { template_version_id: string | null; segments: PlanSegment[]; }
export interface PlanGap { section_id: string; label?: string; reason?: string; }
export interface PlanResult {
  plan_id: string; brief_id: string; status: string; version: number; brief_version: number;
  segment_count: number; total_duration_ms: number; missing_sections: PlanGap[]; document: PlanDocument;
}
export interface PlanSummary {
  id: string; brief_id: string; brief_version: number; version: number; status: string; total_duration_ms: number;
}
export class EditPlanApiError extends Error {
  constructor(message: string, public code?: string) { super(message); }
}
async function request<T>(path: string, body?: unknown): Promise<T> {
  const response = await fetch(path, body === undefined ? undefined : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const result = await response.json();
  if (!response.ok) {
    const detail = result.detail;
    const message = typeof detail === "string" ? detail : detail?.message;
    throw new EditPlanApiError(message
      ? `${message}${detail?.hint ? `（${detail.hint}）` : ""}` : `请求失败 HTTP ${response.status}`,
      typeof detail === "object" ? detail.code : undefined);
  }
  return result.data;
}
export async function createEditPlan(briefId: string, briefVersion: number, seed: number): Promise<PlanResult> {
  const plan = await request<PlanResult>("/api/v1/edit-plans", { brief_id: briefId, brief_version: briefVersion, seed });
  return { ...plan, brief_id: briefId };
}
export function listEditPlans(): Promise<{ items: PlanSummary[]; count: number }> {
  return request("/api/v1/edit-plans");
}
export async function getEditPlan(id: string): Promise<PlanResult> {
  const data = await request<{ plan: PlanSummary & { segments: PlanSegment[] }; document: PlanDocument; missing_sections: PlanGap[] }>(
    `/api/v1/edit-plans/${encodeURIComponent(id)}`);
  return { ...data.plan, plan_id: data.plan.id, document: data.document,
    segment_count: data.plan.segments.length, missing_sections: data.missing_sections };
}
export interface PlanRenderResult {
  ok: boolean; mode: "ffmpeg" | "draft"; plan_id: string; video_out_id: number;
  path?: string; duration?: number; draft?: { ok: boolean; draft_dir?: string; error?: string };
}
export async function renderEditPlan(id: string, mode: "ffmpeg" | "draft", addSubtitle: boolean, beatSync: boolean): Promise<PlanRenderResult> {
  const result = await request<PlanRenderResult>(`/api/v1/edit-plans/${encodeURIComponent(id)}/render`,
    { mode, add_subtitle: addSubtitle, beat_sync: beatSync });
  if (!result.ok) throw new Error(result.draft?.error ? result.draft.error : "生成失败，请检查任务状态");
  return result;
}
