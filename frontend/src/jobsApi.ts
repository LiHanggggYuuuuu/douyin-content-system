// 作业中心与健康检查的 API 客户端（P1.3，契约 §11）。
// 独立成文件而不追加到 api.ts：这两块接口属于新链路（/api/v1），
// 与旧的 /api 调用面分开更利于后续把旧接口逐步下线。
const BASE = ""; // vite proxy → http://127.0.0.1:8000

// 读响应体一律「先取文本、再解析」，而不是直接 resp.json()：
// 这样"拿到的是 HTML 而不是 JSON"能被认出来并转成一条可读的错误，
// 而不是把 JSON.parse 的原始报错（Unexpected token '<'…）直接甩给用户。
// 这不是多余的防御——dev 下 Vite 会把**未被代理**的路径回退成 index.html，
// 且状态码仍是 200，只看 resp.ok 拦不住（本文件 getHealth 就踩过一次）。
async function readJson<T>(resp: Response, path: string): Promise<T> {
  const text = await resp.text();
  try {
    return JSON.parse(text) as T;
  } catch {
    const ctype = resp.headers.get("content-type") ?? "未知类型";
    throw new Error(
      `接口 ${path} 未返回 JSON（HTTP ${resp.status}，${ctype}）——` +
        "通常是该路径没有被 Vite 代理、或后端并不存在该路由",
    );
  }
}

async function http<T>(path: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(`${BASE}${path}`, init);
  if (!resp.ok) {
    let msg = `HTTP ${resp.status}`;
    try {
      const e = JSON.parse(await resp.text());
      msg = e.detail || e.error || msg;
    } catch {
      /* 错误体不是 JSON：保留 HTTP 状态码即可 */
    }
    throw new Error(msg);
  }
  return readJson<T>(resp, path);
}

// ---------------------------------------------------------------- 健康
export interface HealthCheckItem {
  name: string;
  ok: boolean;
  required: boolean;
  detail: string;
  fix_hint: string;
}

export interface HealthReport {
  ok: boolean;
  service: string;
  status: "up" | "degraded" | "down";
  liveness: { alive: boolean };
  readiness: { ready: boolean };
  checks: HealthCheckItem[];
  degraded: string[];
  failed: string[];
}

export function getHealth(): Promise<HealthReport> {
  // 路径是 /health 而不是 /api/health：后端把 /health 作为权威入口，
  // 返回含 checks / degraded / failed 的完整报告；/api/health 只是旧兼容入口，
  // 只回 {ok, service, status} —— 用它会让页面在降级时拿不到 checks（横幅反而崩）。
  // 因此**必须**由 vite.config.ts 的 proxy 覆盖 /health，否则 dev 下该请求
  // 会被回退成 index.html（HTTP 200 + text/html），JSON.parse 一段 HTML 报错。
  return http<HealthReport>("/health");
}

// ---------------------------------------------------------------- 作业
export interface JobSummary {
  id: string;
  type: string;
  status: string;
  attempt: number;
  active_stage: string | null;
  input_hash: string;
  cancel_requested: boolean;
  last_heartbeat_at: string | null;
  lease_expires_at: string | null;
  next_run_at: string | null;
  created_at: string | null;
  updated_at: string | null;
  error_code: string | null;
  error_message: string | null;
  ui_action: string | null;
  /** 作业自述（产出结论）。旧作业为 null —— 界面对 null 要显示"—"而不是空。 */
  summary: Record<string, unknown> | null;
}

export interface JobArtifactItem {
  path_relative_to_data_root: string;
  sha256: string;
  size: number;
  media_type: string;
  commit_state: string;
}

export interface JobStageItem {
  stage_name: string;
  input_hash: string;
  status: string;
  attempt: number;
  started_at: string | null;
  finished_at: string | null;
  error: string | null;
  artifacts: JobArtifactItem[];
}

export interface JobDetail extends JobSummary {
  stages: JobStageItem[];
  available_actions: string[];
  progress: { kind: string; reason?: string };
}

// ⚠️ 作业状态文案**只在这里定义一次**。
// 页面里再抄一份，改文案时必然漂移 —— 而且症状最难查：两处都"看着对"，
// 只是同一状态在两张页面上叫两个名字。作业中心与拆解页都从这里 import。
export const JOB_STATUS_LABEL: Record<string, string> = {
  QUEUED: "排队中",
  RUNNING: "执行中",
  SUCCEEDED: "成功",
  PARTIAL: "部分完成",
  FAILED: "失败",
  WAITING_INPUT: "待人工处理",
  RETRY_WAIT: "等待重试",
  CANCEL_REQUESTED: "正在取消",
  CANCELLED: "已取消",
  INTERRUPTED: "已中断",
};

/** 还在推进中（页面据此决定要不要继续轮询 / 显示"进行中"角标）。 */
export const JOB_ACTIVE_STATUSES = [
  "QUEUED",
  "RUNNING",
  "RETRY_WAIT",
  "CANCEL_REQUESTED",
  "INTERRUPTED",
];

export interface JobListResult {
  items: JobSummary[];
  counts: Record<string, number>;
  limit: number;
  offset: number;
}

export function listJobs(
  params: Record<string, string | number | undefined> = {},
): Promise<JobListResult> {
  const qs = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== "") qs.set(k, String(v));
  }
  return http<{ ok: boolean; data: JobListResult }>(
    `/api/v1/jobs?${qs.toString()}`,
  ).then((r) => r.data);
}

export function getJob(jobId: string): Promise<JobDetail> {
  return http<{ ok: boolean; data: JobDetail }>(`/api/v1/jobs/${jobId}`).then((r) => r.data);
}

interface ActionPayload {
  id: string;
  status: string;
}

export function cancelJob(jobId: string): Promise<ActionPayload> {
  return http<{ ok: boolean; data: ActionPayload }>(
    `/api/v1/jobs/${jobId}/cancel`,
    { method: "POST" },
  ).then((r) => r.data);
}

export function retryJob(jobId: string): Promise<ActionPayload> {
  return http<{ ok: boolean; data: ActionPayload }>(
    `/api/v1/jobs/${jobId}/retry`,
    { method: "POST" },
  ).then((r) => r.data);
}

export function reopenJob(jobId: string): Promise<ActionPayload> {
  return http<{ ok: boolean; data: ActionPayload }>(
    `/api/v1/jobs/${jobId}/reopen`,
    { method: "POST" },
  ).then((r) => r.data);
}
