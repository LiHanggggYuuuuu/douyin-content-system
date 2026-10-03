// P5.2 素材身份与镜头索引 API 客户端（契约 §11；实施手册 §9 P5.2）。
//
// ⚠️ 一条必须保留的语义：**没有"按相似度自动确认身份"的入口**。
// 主 PRD §9 明令「不靠视觉自动确认身份」；`CONFIRMED` 只由人显式给出，且必填 `confirmed_by`。
// 界面因此把"确认"做成一个需要填确认人的显式动作，而不是一个可以顺手点掉的开关。

const BASE = "";

export class AssetIndexApiError extends Error {
  code: string;
  hint: string;
  /** HTTP 状态码（0 = 没拿到应答）。乐观并发要区分 409 与别的失败，靠这个最稳。 */
  status: number;
  constructor(message: string, code = "", hint = "", status = 0) {
    super(message);
    this.code = code;
    this.hint = hint;
    this.status = status;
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
        // ⚠️ P5 端点的错误体也可能是**字符串** `"<CODE>: <message>"`（见后端
        //    `asset_shots._raise_for`：`HTTPException(status, f"{code}: {message}")`），
        //    **不是** `{"code": ...}` 字典。这里把 CODE 抽出来 —— 少了这一步，
        //    调用方拿到的 `code` 恒为空串，于是"409 乐观并发冲突"会被当成**普通失败**
        //    处理：界面不会刷新、也不会说"别人改过了"，只会显示一句通用错误。
        //    （实测踩过：批次 9 的 D10a 就因此变红 —— 那是**真缺陷**，不是注入。）
        message = detail;
        const m = /^([A-Z][A-Z0-9_]{2,}):\s*([\s\S]*)$/.exec(detail);
        if (m) { code = m[1]; message = m[2] || detail; }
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
    throw new AssetIndexApiError(message, code, hint, resp.status);
  }
  return resp.json() as Promise<T>;
}

// ------------------------------------------------------------------ 类型

/** 素材的身份状态。`UNASSIGNED` 是**派生值**（一条绑定行都没有），不落库。 */
export type IdentityState = "UNASSIGNED" | "CANDIDATE" | "CONFIRMED";

export interface AssetBinding {
  id: string;
  asset_id: number;
  variant_id: string;
  identity_status: "CANDIDATE" | "CONFIRMED";
  evidence: Record<string, unknown> | null;
  confirmed_by: string | null;
  confirmed_at: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface AssetIdentity {
  asset_id: number;
  filename: string;
  /** `self_shot` / `licensed` / `reference`；**NULL = 用途未确认**（不默认 self_shot）。 */
  rights_scope: string | null;
  shot_at: string | null;
  license_note: string | null;
  content_hash: string | null;
  identity_state: IdentityState;
  bindings: AssetBinding[];
}

/** 主 PRD §9「素材就绪门槛」五条的**逐项真假**（不是分数）。 */
export interface AssetReadinessRecord {
  ready: boolean;
  /** 键 = `file_readable` / `identity_confirmed` / `rights_confirmed` /
   *  `time_interval_present` / `quality_handled`。 */
  items: Record<string, boolean>;
  missing: string[];
  /** 与 `missing` 一一对应的人话（界面直接用，不暴露内部字段名）。 */
  missing_labels: string[];
  detail: Record<string, unknown>;
}

// ------------------------------------------------------------------ 身份

export function getAssetIdentity(assetId: number): Promise<{ ok: boolean; data: AssetIdentity }> {
  return http(`/api/v1/assets/${assetId}/identity`);
}

/** 登记身份候选（`CANDIDATE`）。
 *
 *  ⚠️ 上传时代替不了"确认"：主 PRD §9「不靠视觉自动确认身份」，同理也不靠上传动作自动确认。
 */
export function declareIdentity(
  assetId: number, variantIds: string[], evidence?: Record<string, unknown>,
): Promise<{ ok: boolean; data: AssetIdentity }> {
  return http(`/api/v1/assets/${assetId}/identity`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ variant_ids: variantIds, identity_status: "CANDIDATE", evidence }),
  });
}

/** 人工确认身份（`CONFIRMED`）。`confirmedBy` 必填 —— 无记名确认事后追不回是谁认的。 */
export function confirmIdentity(
  assetId: number, variantIds: string[], confirmedBy: string, evidence?: Record<string, unknown>,
): Promise<{ ok: boolean; data: AssetIdentity }> {
  return http(`/api/v1/assets/${assetId}/identity`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      variant_ids: variantIds, identity_status: "CONFIRMED",
      confirmed_by: confirmedBy, evidence,
    }),
  });
}

/** 解除一条身份绑定（**不是**删除素材）。 */
export function unbindIdentity(assetId: number, variantId: string): Promise<
  { ok: boolean; data: AssetIdentity & { removed: boolean } }> {
  return http(`/api/v1/assets/${assetId}/identity/${encodeURIComponent(variantId)}`, {
    method: "DELETE",
  });
}

// ------------------------------------------------------------------ 镜头层（只读展示用）

export interface AssetShot {
  id: string;
  asset_id: number;
  start_ms: number;
  end_ms: number;
  duration_ms: number;
  /** 切分当时探测到的原片时长（更新校验时会**现场重探**，不信这个存值）。 */
  source_duration_ms: number | null;
  variant_ids: string[];
  tags: string[];
  /** 质量**信号**（不是评分）。取不到时如实记"取不到"，不记 0。 */
  quality: Record<string, unknown> | null;
  /** 落在该镜头里的句边界；每条带 `clipped` 标明是否被镜头边界切断。 */
  transcript_refs: Record<string, unknown>[];
  /** `READY` / `NEEDS_REVIEW` / `EXCLUDED`。⚠️ 只有人能置 `EXCLUDED`。 */
  status: string;
  /** 这条边界是谁给的：`ffmpeg:scdet@10` / `human:<actor>`。 */
  boundary_producer: string | null;
  version: number;
  created_at: string | null;
  updated_at: string | null;
}

export function listAssetShots(assetId: number): Promise<{
  ok: boolean;
  data: {
    asset_id: number; filename: string; identity_state: IdentityState;
    shot_count: number; shots: AssetShot[];
  };
}> {
  return http(`/api/v1/assets/${assetId}/shots`);
}

/** 人工调整镜头（契约 §11 ``PATCH /shots/{id}``）。
 *
 *  契约那一行写的是「区间、variant_ids、确认状态、expected_version」，行为是
 *  「**重新验证时长与身份**」。三条必须照原样传出去、**不在这里替服务端判**：
 *
 *  - 区间合法性由**服务端现场重探原片**来判（前端自己拦下来 ⇒ "服务端真的在验"永远没被验过）；
 *  - ``expected_version`` 是乐观并发：不符要能收到 409 ``SHOT_VERSION_CONFLICT``，
 *    界面据此提示"别人改过了"而不是静默覆盖；
 *  - ``status`` 里只有 ``EXCLUDED`` 是**人的动作**（自动流程永不产出它）。
 */
export function patchShot(
  shotId: string,
  payload: {
    expected_version: number;
    start_ms?: number;
    end_ms?: number;
    variant_ids?: string[];
    status?: "READY" | "NEEDS_REVIEW" | "EXCLUDED";
    /** 改边界时记进 ``boundary_producer`` 的 ``human:<actor>`` 后缀。 */
    actor?: string;
  },
): Promise<{ ok: boolean; data: AssetShot }> {
  return http(`/api/v1/shots/${encodeURIComponent(shotId)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}
