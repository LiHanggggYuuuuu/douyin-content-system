// P5.1 / P5.2 内容任务书 API 客户端。
//
// 落点：契约 §11 `POST /briefs` / `POST /briefs/{version}/approve`；
//       实施手册 §9 P5.1（拍摄前设计）与 P5.2 第 4 条（"UI 提供补拍原因和
//       一键回到对应任务书条目"）；验收 T20。
//
// ⚠️ 三条必须保留的语义（照抄后端 docstring，不是我的发挥）：
//
// 1. **生成是同步的、不是作业**。`POST /briefs` 直接回完整任务书 —— 生成不调模型、
//    不读媒体，毫秒级。所以这里**没有** pollTask；套一层"提交作业 → 轮询"只会把
//    T20 的"打开就能看"变成"等一个作业"。
// 2. **`claim_audit` 非空 = 正文里有事实支撑不了的断言**（禁词闸），必须显示出来，
//    不能当成"内部字段"吞掉。空数组才是通过。
// 3. **"到货"不在这里改**。到货是商品/规格属性，走 `POST /api/v1/variants/{id}/arrival`
//    （见 productsApi.confirmArrival）。任务书里只**读**派生的 `arrival_state`。

const BASE = ""; // vite proxy → http://127.0.0.1:8000

export class BriefApiError extends Error {
  code: string;
  hint: string;
  constructor(message: string, code = "", hint = "") {
    super(message);
    this.code = code;
    this.hint = hint;
  }
}

async function http<T>(path: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(`${BASE}${path}`, init);
  if (!resp.ok) {
    let message = `HTTP ${resp.status}`;
    let code = "";
    let hint = "";
    try {
      const body = await resp.json();
      const detail = body?.detail;
      if (typeof detail === "string") {
        message = detail;
      } else if (detail) {
        message = detail.message || message;
        code = detail.code || "";
        hint = detail.hint || "";
      } else if (body?.error) {
        message = body.error;
      }
    } catch {
      /* ignore */
    }
    throw new BriefApiError(message, code, hint);
  }
  return resp.json() as Promise<T>;
}

const jsonBody = (method: string, body: unknown): RequestInit => ({
  method,
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body),
});

// ------------------------------------------------------------------ 类型

/** 实施手册 P5.1 第 4 条的三个勾选态。初值 `NOT_STARTED` = 还没拍。 */
export type ShootState = "NOT_STARTED" | "SHOT" | "NEEDS_RESHOOT";

/** 任务书状态：未到货 ⇒ PREP；有事实缺口 ⇒ DRAFT；齐备 ⇒ READY；批准 ⇒ APPROVED。 */
export type BriefStatus = "PREP" | "DRAFT" | "READY" | "APPROVED" | "SUPERSEDED";

/** 镜头条目（`body.shot_list[]` + 合并上来的进度字段）。
 *
 *  前 17 个字段是**正文原文**（T20 的"目的/构图/动作/口播/时长/光线/收音/必要证据"
 *  逐条对应）；`arrival_state` 与 `shoot_*` 是 `merge_shot_progress` 合上来的
 *  **现场值**，不属于正文，因此**不参与** `body_hash`。
 */
export interface BriefShot {
  seq: number;
  segment: string;
  segment_content: string;
  role: string;
  variant_id: string;
  product_role: string;
  purpose: string;
  composition: string;
  action: string;
  audio: string;
  spoken_hint: string;
  /** `[min, max]`（毫秒）。后端由段落权重算出，界面只展示。 */
  duration_range_ms: number[] | null;
  pending_confirmation?: boolean;
  lighting: string;
  audio_capture: string;
  must_show: string[];
  evidence_for: string[];
  /** T20「知道哪些镜头不可缺」：钩子/卖点/证据段为 true。 */
  required: boolean;
  alternatives: string[];
  // ---- 以下为合并进来的现场状态（不在正文里）----
  shoot_state: ShootState;
  reshoot_reason: string | null;
  shoot_updated_by: string | null;
  shoot_updated_at: string | null;
  /** 0 = "还没被记过进度"。用于乐观锁 `expected_version`。 */
  shoot_version: number;
  arrival_state: string | null;
}

export interface BriefOpening {
  id: string;
  mechanism: string;
  how: string;
  text?: string;
  claim_ref?: string;
  claim_text?: string;
  independent?: boolean;
}

export interface BriefSpokenLine {
  segment: string;
  role: string;
  text: string;
  kind?: string;
  fact_refs: string[];
  variant_id: string;
  pending_confirmation?: boolean;
}

/** 缺证据时**要求补录**、而不是生成断言（P5.1 第 2 条）。 */
export interface FactGap {
  variant_id: string;
  field: string;
  roles: string[];
  reason: string;
  need: string;
}

export interface BriefBody {
  schema_version?: string;
  segments_source?: string;
  audience?: { who?: string; situation?: string };
  main_claim?: { id?: string; text?: string; fact_refs?: string[]; variant_id?: string };
  openings?: BriefOpening[];
  spoken_lines?: BriefSpokenLine[];
  shot_list?: BriefShot[];
  cta?: { text?: string; kind?: string };
  products?: {
    variant_id: string; product_id: string; product_name: string;
    variant_key: string; role: string; arrival_state: string | null;
    display_set: string[];
  }[];
  fact_sources?: {
    variant_id: string; fact_version_id: string | null; fact_version: number | null;
    fields: string[]; approved: boolean; arrival_state: string | null;
  }[];
  fact_gaps?: FactGap[];
  unknowns?: string[];
  alternatives?: string[];
  /** 开头候选的编辑溯源（**只在真的有编辑时存在**；纯生成的任务书没有这个键）。 */
  opening_edits?: {
    opening_key: string; edited_by: string; source_version: number;
    previous_text: string; new_text: string;
  }[];
  review?: {
    facts_passed?: boolean; pending_facts?: string[];
    shootable?: boolean; approved?: boolean;
  };
}

export interface ContentBrief {
  id: string;
  product_ids: string[];
  variant_ids: string[];
  fact_version_ids: string[];
  template_version_id: string | null;
  objective: string | null;
  status: BriefStatus;
  version: number;
  brief_key: string;
  /** ⚠️ **正文原文**，不带进度。`_sha256(body) == body_hash` 靠它保持。 */
  body: BriefBody | null;
  body_hash: string;
  unknown_facts: string[];
  fact_gaps: FactGap[];
  producer: string;
  created_by: string | null;
  approved_at: string | null;
  approved_by: string | null;
  created_at: string | null;
  updated_at: string | null;
}

/** `GET /briefs/{id}` 的返回：任务书 + 两块**给界面用**的东西。 */
export interface BriefView extends ContentBrief {
  /** 逐条的进度行（**没有行 = 还没勾过**）。 */
  shot_progress: {
    id: string; brief_id: string; seq: number; shoot_state: ShootState;
    reshoot_reason: string | null; updated_by: string; version: number;
    created_at: string | null; updated_at: string | null;
  }[];
  /** **合并后**的镜头清单（正文 + 进度 + 派生的 `arrival_state`）。 */
  shot_list: BriefShot[];
}

// ------------------------------------------------------------------ 接口

export function listBriefs(status = "", limit = 50): Promise<{
  ok: boolean; data: { count: number; items: ContentBrief[] };
}> {
  const qs = new URLSearchParams();
  if (status) qs.set("status", status);
  qs.set("limit", String(limit));
  return http(`/api/v1/briefs?${qs.toString()}`);
}

export function getBrief(briefId: string): Promise<{
  ok: boolean; data: { brief: BriefView; claim_audit: string[] };
}> {
  return http(`/api/v1/briefs/${encodeURIComponent(briefId)}`);
}

export function createBrief(payload: {
  variants: (string | { variant_id: string; role?: string })[];
  objective?: string | null;
  template_version?: string | null;
  created_by?: string | null;
}): Promise<{
  ok: boolean;
  data: {
    brief: ContentBrief; reused: boolean;
    previous_version: number | null; claim_audit: string[];
  };
}> {
  return http("/api/v1/briefs", jsonBody("POST", payload));
}

/** 记录某一镜的拍摄进度（P5.1 第 4 条勾选 + P5.2 第 4 条补拍原因）。
 *
 *  ⚠️ `seq` 就是 `body.shot_list[].seq` —— P5.2 第 4 条要的"一键回到对应任务书条目"靠它定位。
 *  `expected_version` 传该镜当前的 `shoot_version`（0 = 我认为还没记过），冲突时后端回 409。
 */
export function setShotProgress(
  briefId: string, seq: number,
  payload: { shoot_state: ShootState; updated_by: string; reshoot_reason?: string | null; expected_version?: number | null },
): Promise<{ ok: boolean; data: { progress: Record<string, unknown>; shot: BriefShot | undefined } }> {
  return http(`/api/v1/briefs/${encodeURIComponent(briefId)}/shots/${seq}`,
    jsonBody("PATCH", payload));
}

/** 批准任务书。契约 §11：**未确认事实拒绝**（后端回 `BRIEF_UNCONFIRMED_FACTS`）。 */
export function approveBrief(
  briefId: string,
  payload: { approved_by: string; expected_version?: number | null },
): Promise<{ ok: boolean; data: ContentBrief }> {
  return http(`/api/v1/briefs/${encodeURIComponent(briefId)}/approve`,
    jsonBody("POST", payload));
}

/** 改**某一个**开头候选的文案（T20「三个开头候选，可独立修改」）。
 *
 *  ⚠️ 契约 §11 **v1.1 新增行**（决策见 `docs/implementation-reports/design-changes/DC-02-opening-edit.md`）。
 *  语义：**产出任务书新版本**（同业务键 `version+1`），旧版本置 `SUPERSEDED` 但**仍可解析**；
 *  **不原地改正文** —— 否则 `body_hash` 参与的输入幂等会被破坏。
 *
 *  - `key` 就是 `body.openings[].id`（`open-1` / `open-2` / `open-3`）；
 *  - `expected_version` 传当前 `version`，冲突后端回 409（`BRIEF_VERSION_CONFLICT`）；
 *  - 后端还会过**禁词闸**：文案里出现事实支撑不了的断言 ⇒ `OPENING_CLAIM_UNSUPPORTED`；
 *  - `claim_ref` / `claim_text` 不由本接口改动（B-01：不得为变体虚构不同商品优点）。
 */
export function editOpening(
  briefId: string, key: string,
  payload: { text: string; updated_by: string; expected_version?: number | null },
): Promise<{
  ok: boolean;
  data: {
    brief: ContentBrief; reused: boolean; previous_version: number | null;
    opening: BriefOpening | null;
    edit: {
      opening_key: string; edited_by: string; source_version: number;
      previous_text: string; new_text: string;
    } | null;
    claim_audit: string[];
  };
}> {
  return http(`/api/v1/briefs/${encodeURIComponent(briefId)}/openings/${encodeURIComponent(key)}`,
    jsonBody("PATCH", payload));
}

// ------------------------------------------------------------------ 展示辅助

export const SHOOT_LABEL: Record<ShootState, string> = {
  NOT_STARTED: "还没拍",
  SHOT: "已拍",
  NEEDS_RESHOOT: "待补拍",
};

export const SHOOT_COLOR: Record<ShootState, string> = {
  NOT_STARTED: "var(--text-dim)",
  SHOT: "var(--good)",
  NEEDS_RESHOOT: "var(--warn)",
};

export const BRIEF_STATUS_LABEL: Record<string, string> = {
  PREP: "准备版（未到货）",
  DRAFT: "草稿（有事实缺口）",
  READY: "可拍（事实齐备）",
  APPROVED: "已批准",
  SUPERSEDED: "已被新版本取代",
};

/** `duration_range_ms` 是毫秒数组；只展示、不参与判定。取不到就说取不到。 */
export function formatDurationRange(range: number[] | null | undefined): string {
  if (!Array.isArray(range) || range.length < 2) return "—";
  const [lo, hi] = range;
  if (typeof lo !== "number" || typeof hi !== "number") return "—";
  const toS = (ms: number) => (ms / 1000).toFixed(1);
  return `${toS(lo)}–${toS(hi)}s`;
}
