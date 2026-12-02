// P3 自动发现与候选池 API 客户端（验收 T10–T15）。
//
// 与 selectionApi 一致：本组接口**不套** {ok, data} 信封，直接返回资源本身。
//
// 三条必须由调用方兜住的语义（不是 UI 偏好）：
// 1. **HTTP 200 ≠ 自动发现可用**。判据是响应体里的 `auto_discovery_available`，
//    而且它是「真实样本 + 能力实测」的合取 —— 夹具跑通一定为 false。
// 2. **`internal_ok` 与 `auto_discovery_available` 是两件事**。前者含夹具，
//    只说明解析/分类/落库这条链路是通的；把它显示成「自动发现可用」就是顶真。
// 3. **未知不补零**：指标缺失是 `null`，不是 0。界面必须区分「0」与「没记录」。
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

// ---------------------------------------------------------------- 类型

/** 单个能力的健康条目。`is_fixture` 为真时它不能支撑「自动发现可用」。 */
export interface CapabilityHealth {
  capability: string;
  status: string;
  provider: string;
  provider_version: string | null;
  configured: boolean;
  usable: boolean;
  last_verified_at: string | null;
  verify_query: string | null;
  returned_fields: string[];
  failure_reason: string | null;
  /** 被什么挡住（如 `cors`）；T10 要求「无下载能力时显示对应限制」。 */
  blocked_by: string | null;
  is_fixture: boolean;
  note: string | null;
}

export interface RealSampleEvidence {
  rounds_with_real_samples: number;
  latest_round_id: string | null;
  latest_sample_count: number;
  has_real_samples: boolean;
  note: string;
}

export interface SourceChannelView {
  channel_id: string;
  kind: string;
  provider: string;
  display_name: string | null;
  account_id: string | null;
  url: string | null;
  /** CONFIGURED / NOT_CONFIGURED */
  config_state: string;
  has_identity: boolean;
  runnable: boolean;
  status: string | null;
  failure_reason: string | null;
  note: string | null;
}

export interface DegradeDecision {
  /** FULL / MANUAL_ONLY */
  mode: string;
  runnable_channels: string[];
  failed_channels: string[];
  reason: string | null;
  next_step: string | null;
  auto_discovery_blocked: boolean;
  research_task_kept: boolean;
}

/**
 * 来源清单。**`/channels` 与 `/health` 里的 `channels` 是同一个形状**
 * ——后端由同一条构造器产出，并由用例断言两者相等。
 *
 * 教训：这两条路径曾经字段名不同（`items` vs `channels`），前端按其中一种读
 * 就会读到 `undefined`，渲染时访问 `undefined.length` 抛错 ⇒ **整页白屏**。
 */
export interface ChannelListView {
  channels: SourceChannelView[];
  runnable: string[];
  not_configured: string[];
  halted: string[];
  decision: DegradeDecision;
}

export interface PoolStats {
  total: number;
  identifiable: number;
  quarantined: number;
  by_status: Record<string, number>;
  by_tier: Record<string, number>;
  /** 隔离原因分布：「拿不到视频 ID」与「不是视频」对应完全不同的处置动作。 */
  by_quarantine_reason: Record<string, number>;
}

export interface HealthReport {
  provider: string;
  provider_version: string;
  capabilities: Record<string, CapabilityHealth | null>;
  declared: Record<string, boolean | null>;
  usable: string[];
  unprobed: string[];
  declaration_mismatches: { capability: string; declared: boolean; measured: string }[];
  /** 至少一个能力实测可用（**含夹具**）—— 只证明内部处理正确。 */
  internal_ok: boolean;
  /** 真实样本 + 能力实测都成立；**这才是**可以宣布「自动发现可用」的依据。 */
  auto_discovery_available: boolean;
  evidence: RealSampleEvidence;
  channels: ChannelListView;
  degrade: DegradeDecision;
  research: { total: number; open: number };
  pool: PoolStats;
}

export interface CandidateMetrics {
  like_count: number | null;
  comment_count: number | null;
  collect_count: number | null;
  share_count: number | null;
  play_count: number | null;
  duration_ms: number | null;
}

export interface Coverage {
  requested: number;
  received: number;
  missing_fields: string[];
  coverage_ratio?: number | null;
}

export interface DimensionScoreView {
  score: number | null;
  max: number | null;
  reason: string | null;
  evidence: string[];
}

/** 适配分（T14）。``normalized`` 与覆盖率是**两个数**，不许互相顶替。 */
export interface AdaptationScore {
  dimensions: Record<string, DimensionScoreView>;
  normalized: number | null;
  coverage: number | null;
  known_max: number | null;
  unknown_dimensions: string[];
  tier: string;
  stage: string;
}

export interface PerformanceBand {
  band?: string | null;
  label?: string | null;
  reason?: string | null;
  [k: string]: unknown;
}

export interface Candidate {
  id: string;
  platform: string;
  platform_video_id: string | null;
  local_fingerprint: string | null;
  source_url: string | null;
  author_id: string | null;
  author_name: string | null;
  title: string | null;
  published_at: string | null;
  metrics: CandidateMetrics;
  matched_by: string[];
  coverage: Coverage | null;
  /** 字段覆盖率（本次采集拿到多少字段）—— 由 requested/received 现算。 */
  coverage_ratio: number | null;
  /** 适配覆盖率（多少评分维度有证据）—— **另一个数**。 */
  adaptation_coverage: number | null;
  unknown_dimensions: string[];
  adaptation: AdaptationScore | null;
  performance: PerformanceBand | null;
  explainability: Record<string, unknown> | null;
  why_recommended: string[];
  missing_evidence: string[];
  sample_kind: string | null;
  tier: string | null;
  status: string;
  independent_sample: boolean;
  occurrence_count: number;
  manual_added: boolean;
  manual_reason: string | null;
  quarantined: boolean;
  quarantine_reason: string | null;
  deep_dive_bucket: string | null;
  first_seen_at: string | null;
  last_seen_at: string | null;
}

export interface Occurrence {
  id: string;
  candidate_id: string;
  round_id: string | null;
  channel: string;
  query_text: string | null;
  author_ref: string | null;
  matched_by: string[];
  metrics: CandidateMetrics | null;
  raw_artifact_id: string | null;
  is_fixture: boolean;
  captured_at: string | null;
}

export interface Feedback {
  id: string;
  candidate_id: string;
  kind: string;
  person: string;
  reason: string;
  created_at: string | null;
}

export interface CandidateDetail extends Candidate {
  occurrences?: Occurrence[];
  feedback?: Feedback[];
}

export interface CandidateList {
  items: Candidate[];
  count: number;
  pool: PoolStats;
}

export interface DiscoveryRound {
  id: string;
  mode: string;
  status: string;
  provider: string | null;
  provider_version: string | null;
  /** 夹具轮次**不得**用于宣布「自动发现可用」——界面必须能一眼分开。 */
  is_fixture: boolean;
  queries: string[];
  budget: Record<string, unknown> | null;
  degrade: DegradeDecision | null;
  stop_reason: string | null;
  discovered_count: number;
  independent_sample_count: number;
  occurrence_count: number;
  quarantined_count: number;
  degrade_reason: string | null;
  research_task_id: string | null;
  job_id: string | null;
  note: string | null;
  started_at: string | null;
  finished_at: string | null;
}

export interface RoundList {
  items: DiscoveryRound[];
  count: number;
  evidence: RealSampleEvidence;
}

// ---------------------------------------------------------------- 调用

export function getDiscoveryHealth(): Promise<HealthReport> {
  return http<HealthReport>("/api/v1/discovery/health");
}

export function listDiscoveryChannels(): Promise<ChannelListView> {
  return http<ChannelListView>("/api/v1/discovery/channels");
}

export interface ChannelUpsert {
  kind?: string;
  provider?: string;
  channel_id?: string | null;
  display_name?: string | null;
  account_id?: string | null;
  url?: string | null;
  enabled?: boolean;
  note?: string | null;
}

export function upsertDiscoveryChannel(
  body: ChannelUpsert,
): Promise<{ ok: boolean; channel: SourceChannelView; decision: DegradeDecision; note: string }> {
  return http("/api/v1/discovery/channels", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export function getDiscoveryPool(): Promise<PoolStats> {
  return http<PoolStats>("/api/v1/discovery/pool");
}

export interface CandidateQuery {
  platform?: string;
  status?: string;
  tier?: string;
  author_id?: string;
  include_quarantined?: boolean;
  limit?: number;
  offset?: number;
}

export function listCandidates(q: CandidateQuery = {}): Promise<CandidateList> {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(q)) {
    if (v === undefined || v === null || v === "") continue;
    p.set(k, String(v));
  }
  const qs = p.toString();
  return http<CandidateList>(`/api/v1/discovery/candidates${qs ? `?${qs}` : ""}`);
}

export function getCandidate(id: string): Promise<CandidateDetail> {
  return http<CandidateDetail>(
    `/api/v1/discovery/candidates/${encodeURIComponent(id)}`,
  );
}

export function addCandidateFeedback(
  id: string,
  body: { kind: string; person: string; reason: string },
): Promise<{ ok: boolean; feedback: Feedback; candidate: CandidateDetail | null; status_applied: string | null; note: string }> {
  return http(`/api/v1/discovery/candidates/${encodeURIComponent(id)}/feedback`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export function listRounds(
  limit = 20,
  isFixture?: boolean,
): Promise<RoundList> {
  const p = new URLSearchParams({ limit: String(limit) });
  if (isFixture !== undefined) p.set("is_fixture", String(isFixture));
  return http<RoundList>(`/api/v1/discovery/rounds?${p.toString()}`);
}

export function getRound(id: string): Promise<DiscoveryRound> {
  return http<DiscoveryRound>(`/api/v1/discovery/rounds/${encodeURIComponent(id)}`);
}

export function startDiscoveryRound(body: {
  product_names: string[];
  max_queries: number;
  per_query_limit: number;
}): Promise<{ ok: boolean; job_id: string; status: string; note: string }> {
  return http("/api/v1/discovery/rounds", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

// ---------------------------------------------------------------- 人话对照表
//
// 新增枚举值时**必须**在这里同步补，否则界面会直接显示英文码 ——
// 那对业主等于没显示。

export const CAPABILITY_LABEL: Record<string, string> = {
  search: "关键词搜索",
  list_author: "对标账号作品列表",
  fetch_detail: "单条视频详情",
  acquire_media: "视频文件下载",
};

export const STATUS_LABEL: Record<string, string> = {
  OK: "正常",
  OK_EMPTY: "可用（本次无结果）",
  PARTIAL: "部分可用",
  AUTH_REQUIRED: "需要登录 / 人机验证",
  RATE_LIMITED: "被限流",
  NETWORK_ERROR: "网络不可达",
  UNSUPPORTED: "平台不支持",
  NOT_CONFIGURED: "未配置",
  DISABLED: "已停用",
  UNKNOWN_EMPTY: "未探测",
};

export const CONFIG_STATE_LABEL: Record<string, string> = {
  CONFIGURED: "已配置",
  NOT_CONFIGURED: "未配置（只有名称，无有效 ID/链接）",
};

export const BLOCKED_BY_LABEL: Record<string, string> = {
  cors: "浏览器跨域限制（页内取不到文件）",
  login: "需要登录",
  captcha: "需要人机验证",
  unsupported: "平台未提供该能力",
};

export const MODE_LABEL: Record<string, string> = {
  FULL: "自动来源可用",
  MANUAL_ONLY: "仅人工导入",
};

export const TIER_LABEL: Record<string, string> = {
  PRIORITY: "优先",
  EXPLORE: "探索",
  LOW: "低优先",
  INSUFFICIENT_COVERAGE: "证据不足",
};

export const CAND_STATUS_LABEL: Record<string, string> = {
  NEW: "新发现",
  DEEP_DIVE: "已选深拆",
  KEPT: "已保留",
  REJECTED: "已否掉",
  STRUCTURE_ONLY: "仅结构可用",
  SAME_PRODUCT_PENDING: "疑似同品待定",
};

export const BUCKET_LABEL: Record<string, string> = {
  PRIORITY: "优先桶",
  CONTROL: "对照桶",
  EXPLORE: "探索桶",
};

export const QUARANTINE_LABEL: Record<string, string> = {
  NO_IDENTITY: "拿不到视频 ID（无法去重）",
  NOT_A_VIDEO: "不是视频（搜索卡片等）",
  OTHER: "其他原因",
};

export const FEEDBACK_KIND_LABEL: Record<string, string> = {
  KEEP: "保留",
  IRRELEVANT: "不相关",
  NOT_FILMABLE: "不可拍",
  STRUCTURE_ONLY: "仅结构可用",
  SAME_PRODUCT_PENDING: "疑似同品待定",
};
