// P4 参考视频拆解与模板的 API 客户端。
//
// 三条与显示原则对应的约定：
// 1. **未知就是未知**。`null` 一律渲染成「—」，不补 0（`num`/`pct` 在页面里统一处理）。
// 2. **`UNAVAILABLE` 不是失败**。acquire 的三态、`NO_SPEECH`、`vision_status` 都要按
//    原值展示 —— 界面替它"翻译"成「失败」是最容易犯的错。
// 3. 媒体**只按 id 取**：URL 里没有路径，服务端按 id 查库解析。

const BASE = ""; // vite proxy → http://127.0.0.1:8000

async function http<T>(path: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(`${BASE}${path}`, init);
  if (!resp.ok) {
    let msg = `HTTP ${resp.status}`;
    let code = "";
    try {
      const e = await resp.json();
      const d = e?.detail;
      if (d && typeof d === "object") {
        msg = d.message || msg;
        code = d.code || "";
      } else {
        msg = (typeof d === "string" && d) || e.error || msg;
      }
    } catch {
      /* ignore */
    }
    const err = new Error(msg) as Error & { code?: string; status?: number };
    err.code = code;
    err.status = resp.status;
    throw err;
  }
  return resp.json() as Promise<T>;
}

function post<T>(path: string, body?: unknown): Promise<T> {
  return http<T>(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body ?? {}),
  });
}

function patch<T>(path: string, body?: unknown): Promise<T> {
  return http<T>(path, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body ?? {}),
  });
}

// ---------------------------------------------------------------- 类型

export interface Reference {
  id: string;
  platform: string;
  platform_video_id: string;
  title: string | null;
  author_id: string | null;
  published_at: string | null;
  media_path: string | null;
  media_sha256: string | null;
  duration_ms: number | null;
  rights_scope: string;
  is_synthetic: boolean;
  note: string | null;
  created_at: string | null;
  media_available?: boolean;
  breakdown_versions?: number;
}

export interface AcquireResult {
  ok: boolean;
  state: "ALREADY_AVAILABLE" | "ACQUIRED" | "UNAVAILABLE";
  media_path: string | null;
  media_sha256: string | null;
  duration_ms: number | null;
  probe_ok?: boolean;
  note: string;
  import_dir: string;
  reference: Reference;
}

export interface StartBreakdownResult {
  ok: boolean;
  reused: boolean;
  /** `reused` 说的是**版本缓存**；这个说的是**作业**有没有复用旧的那条。 */
  job_reused?: boolean;
  /** 未复用时有值：持久作业中心的作业号。**轮询它**，不要再去问 /api/tasks。 */
  job_id: string | null;
  job_status?: string | null;
  breakdown_id?: string;
  version?: number;
  input_hash: string;
  poll?: string;
  note: string;
}

export interface SegmentView {
  segment_id: string;
  start_ms: number;
  end_ms: number;
  duration_ms: number;
  observation: {
    spoken_text: string;
    onscreen_text: string;
    visual_description: string;
    sources: { spoken_text: boolean; onscreen_text: boolean; visual_description: boolean };
  };
  inference: {
    role: string;
    role_basis: string | null;
    claimed_benefits: string[];
    claims_scope: string;
  };
  unresolved: {
    uncertainties: string[];
    issues: { kind: string; segment_id: string | null; detail: string }[];
  };
  is_hypothesis: boolean;
  evidence_ids: string[];
}

export interface EvidenceView {
  id: string;
  kind: string;
  start_ms: number;
  end_ms: number;
  text: string | null;
  producer_version: string | null;
  note: string | null;
  artifact_kind: "IMAGE" | "MEDIA";
  artifact_url: string;
}

export interface BreakdownView {
  breakdown: {
    id: string;
    reference_id: string;
    version: number;
    input_version: number;
    input_hash: string;
    status: string;
    duration_ms: number | null;
    transcript_status: string;
    transcript_error: string | null;
    vision_status: string;
    vision_error: string | null;
    transcript_succeeded: boolean;
    vision_usable: boolean;
    model_version: string | null;
    prompt_version: string | null;
    producer_versions: Record<string, unknown>;
    revision_of: string | null;
    revision_reason: string | null;
    created_at: string | null;
  };
  reference: Reference | null;
  segments: SegmentView[];
  unresolved: { kind: string; segment_id: string | null; detail: string }[];
  evidence: EvidenceView[];
  counts: {
    segments: number;
    hypotheses: number;
    evidence: number;
    unresolved: number;
    by_kind: Record<string, number>;
  };
  sibling_versions?: number;
}

export interface FeatureStat {
  feature: string;
  total: number;
  observable: number;
  support: number;
  support_rate: number;
  coverage: number;
  level: "STRONG" | "WEAK" | "INSUFFICIENT";
}

export interface TemplateBody {
  required?: { feature: string; support_rate: number; coverage: number; required: boolean }[];
  observable_only?: {
    feature: string;
    level: string;
    support_rate: number;
    coverage: number;
    required: boolean;
    reason: string;
  }[];
  duration_range_ms?: [number, number] | null;
  duration_policy?: string;
  claims_policy?: string;
  watermark_policy?: string;
  thresholds?: Record<string, number>;
}

export interface TemplateVersion {
  id: string;
  family_id: string;
  version: number;
  group_key: Record<string, string>;
  sample_ids: string[];
  breakdown_ids: string[];
  sample_hash: string;
  rule_version: string | null;
  evidence_summary: Record<string, unknown> | null;
  feature_support: FeatureStat[];
  limitations: string[];
  body: TemplateBody | null;
  status: string;
  created_at: string | null;
}

export interface TemplateFamily {
  id: string;
  name: string;
  category: string;
  mechanism: string;
  presentation: string;
  group_key: Record<string, string>;
  note: string | null;
  version_count: number;
  versions: { id: string; version: number; status: string; samples: number; created_at: string | null }[];
  latest: {
    id: string;
    version: number;
    status: string;
    unique_videos: number | null;
    authors: number | null;
    max_author_share: number | null;
    required: (string | null)[];
  } | null;
}

export interface TemplateVersionDetail {
  version: TemplateVersion;
  family: TemplateFamily | null;
  feature_support: FeatureStat[];
  required: { feature: string; support_rate: number; coverage: number }[];
  observable_only: TemplateBody["observable_only"];
  limits: {
    duration_range_ms: [number, number] | null;
    duration_policy: string | null;
    claims_policy: string | null;
    watermark_policy: string | null;
  };
  thresholds: Record<string, number>;
  transitions: {
    id: string;
    from_status: string;
    to_status: string;
    person: string | null;
    reason: string;
    expected_version: number | null;
    created_at: string | null;
  }[];
  allowed_targets: string[];
  note: string;
}

export interface ExtractResult {
  ok: boolean;
  created: boolean;
  family: TemplateFamily;
  version: TemplateVersion;
  draft: {
    status: string;
    strong_features: string[];
    required_features: string[];
    diversity: { authors: number; max_author_share: number; distribution: Record<string, number> };
    limitations: string[];
  };
  is_observation: boolean;
  note: string;
}

// ---------------------------------------------------------------- 调用

export function listReferences(): Promise<{ items: Reference[]; count: number }> {
  return http("/api/v1/references");
}

export function createReference(body: {
  platform_video_id: string;
  title?: string | null;
  author_id?: string | null;
  is_synthetic?: boolean;
  note?: string | null;
}): Promise<{ ok: boolean; reference: Reference; note: string }> {
  return post("/api/v1/references", body);
}

export function acquireReference(referenceId: string, force = false): Promise<AcquireResult> {
  return post(`/api/v1/references/${referenceId}/acquire`, { force });
}

export function startBreakdown(
  referenceId: string,
  body: { input_version?: number; force?: boolean; spoken_overrides?: Record<number, string>; with_vision?: boolean } = {},
): Promise<StartBreakdownResult> {
  return post(`/api/v1/references/${referenceId}/breakdown`, body);
}

// ⚠️ 列表项类型**只在这里定义一次**。页面里再手抄一份内联类型，改契约时必然漂移
// （真实发生过：加了 `revision_of` 后页面那份没跟着改，`tsc` 才拦下来）。
// 页面一律 `import type { BreakdownListItem }`，不要再抄。
export interface BreakdownListItem {
  id: string;
  reference_id: string;
  version: number;
  input_version: number;
  status: string;
  segments: number;
  evidence: number;
  transcript_status: string;
  vision_status: string;
  revision_of: string | null;
  created_at: string | null;
}

export function listBreakdowns(referenceId?: string): Promise<{
  items: BreakdownListItem[];
  count: number;
}> {
  const qs = referenceId ? `?reference_id=${encodeURIComponent(referenceId)}` : "";
  return http(`/api/v1/breakdowns${qs}`);
}

export function getBreakdown(breakdownId: string): Promise<BreakdownView> {
  return http(`/api/v1/breakdowns/${breakdownId}`);
}

export function listTemplateFamilies(): Promise<{
  items: TemplateFamily[];
  count: number;
  thresholds: Record<string, number>;
  note: string;
}> {
  return http("/api/v1/template-families");
}

export function getTemplateVersion(versionId: string): Promise<TemplateVersionDetail> {
  return http(`/api/v1/template-versions/${versionId}`);
}

/** 取用/新建模板族。**幂等键是内容键**（分类/机制/呈现），不是名字。 */
export function createTemplateFamily(body: {
  category: string;
  mechanism: string;
  presentation: string;
  name?: string | null;
  note?: string | null;
}): Promise<{ ok: boolean; created: boolean; family: TemplateFamily; group_key: Record<string, string>; note: string }> {
  return post("/api/v1/template-families", body);
}

/** 改族名。**不产生新族、不动已有版本**。 */
export function renameTemplateFamily(familyId: string, name: string): Promise<{ ok: boolean; family: TemplateFamily; note: string }> {
  return patch(`/api/v1/template-families/${familyId}`, { name });
}

export function extractTemplate(
  familyId: string,
  body: { sample_ids: string[]; name?: string | null; duration_range_ms?: [number, number] | null },
): Promise<ExtractResult> {
  return post(`/api/v1/template-groups/${familyId}/extract`, body);
}

export function transitionTemplate(
  versionId: string,
  body: { target_state: string; reason: string; person?: string | null; expected_version?: number | null },
): Promise<{ ok: boolean; from_status: string; to_status: string; note: string }> {
  return post(`/api/v1/template-versions/${versionId}/transition`, body);
}

// `getTask`（旧的 /api/tasks 轮询）已删除：拆解迁到持久作业中心后由
// `jobsApi.getJob` 轮询。留着它只会让下一个人以为"还能走老路"。

// ---------------------------------------------------------------- 媒体 URL

/** 参考视频本体。**URL 里只有 id**，文件路径由服务端解析。 */
export function mediaUrl(referenceId: string): string {
  return `/api/v1/references/${referenceId}/media`;
}

/** 某条证据的取样帧（服务端会校验该证据属于这条参考视频）。 */
export function frameUrl(referenceId: string, evidenceId: string): string {
  return `/api/v1/references/${referenceId}/frames/${evidenceId}`;
}

// ---------------------------------------------------------------- 标签

export const ROLE_LABEL: Record<string, string> = {
  HOOK: "开场钩子",
  LEAD_IN: "铺垫",
  PRODUCT_DISPLAY: "商品展示",
  WEAR: "佩戴展示",
  DETAIL: "细节特写",
  MATERIAL: "材质",
  CTA: "转化引导",
  CLOSING: "结尾",
  UNKNOWN: "（规则未判定）",
};

export const EVIDENCE_LABEL: Record<string, string> = {
  SPOKEN: "口播",
  ONSCREEN_TEXT: "屏上文字",
  VISUAL: "画面",
  PRODUCT: "商品出现",
  TRANSITION: "转场",
  SCENE: "镜头边界",
  METADATA: "媒体元数据",
};

export const LEVEL_LABEL: Record<string, string> = {
  STRONG: "强特征",
  WEAK: "弱特征",
  INSUFFICIENT: "可观察 0 条·不作判断",
};

export const STATUS_LABEL: Record<string, string> = {
  OBSERVATION: "观察版",
  TRIAL: "人工试用",
  CANDIDATE: "候选（门槛已过）",
  ACTIVE: "启用中",
  RETIRED: "已停用",
};

export const UNRESOLVED_LABEL: Record<string, string> = {
  OCCLUDED: "细节区被遮挡",
  VISION_UNAVAILABLE: "未取得画面观测",
  VISION_SCHEMA: "观测结构不合法（已拒收）",
  MATERIAL_CONFLICT: "口播与画面材质不一致",
  TRANSITION_TYPE_UNCONFIRMED: "转场类型未确认",
  CLAIMS_ARE_REFERENCE_ONLY: "卖点仅为参考视频主张",
  NO_SPEECH: "无人声（成功）",
  NO_AUDIO_TRACK: "无音轨（成功）",
  TRANSCRIPT_FAILED: "转写失败",
};

export const TRANSCRIPT_LABEL: Record<string, string> = {
  OK: "转写成功",
  NO_SPEECH: "无人声（成功）",
  NO_AUDIO_TRACK: "无音轨（成功）",
  FAILED: "转写失败",
  SKIPPED: "未尝试",
};

export const VISION_LABEL: Record<string, string> = {
  OK: "观测完成",
  PARTIAL: "部分取得观测",
  UNAVAILABLE: "观测器不可用（未做）",
  FAILED: "观测失败",
  SKIPPED: "未尝试",
};
