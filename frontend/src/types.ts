/** 主 PRD §9「素材就绪门槛」五条的**逐项真假**（不是分数）。
 *
 *  ⚠️ 区分两件事：`ready=false` 是"**判过了**，还缺项"；而 `items` 里**没有这一项**
 *  才是"**没判过**"。界面不许把"没判"显示成"不通过"（三态纪律）。
 */
export interface AssetReadiness {
  ready: boolean;
  items: Record<string, boolean>;
  missing: string[];
  /** 与 `missing` 一一对应的人话。 */
  missing_labels: string[];
  detail: Record<string, unknown>;
}

export interface Asset {
  id: number;
  filename: string;
  duration: number;
  width: number;
  height: number;
  fps: number;
  bitrate_kbps: number;
  file_size: number;
  aspect_ratio: string;
  has_audio: boolean;
  status: "uploading" | "auto_tagged" | "ready";
  tags: Record<string, string[]>;
  starred: boolean;
  folder_id: number | null;
  upload_time: string | null;
  file_url?: string | null;
  thumb_url?: string | null;
  // ---- P5 批次 2 起入库时记录的身份与来源事实（旧行可能为 null）----
  /** `self_shot` / `licensed` / `reference`；**null = 用途未确认**。 */
  rights_scope?: string | null;
  shot_at?: string | null;
  license_note?: string | null;
  content_hash?: string | null;
  /** 派生值：`UNASSIGNED` / `CANDIDATE` / `CONFIRMED`。 */
  identity_state?: "UNASSIGNED" | "CANDIDATE" | "CONFIRMED";
  // ---- P5 批次 6 起，列表每条带就绪明细 ----
  readiness?: AssetReadiness;
  production_ready?: boolean;
}

export interface SemanticItem extends Asset {
  score: number;
}

export interface TagDef {
  name: string;
  type: string;
  source: string;
}

export interface TagDict {
  A: Record<string, TagDef[]>;
  B: Record<string, TagDef[]>;
  C: Record<string, TagDef[]>;
  D: Record<string, TagDef[]>;
  E: Record<string, TagDef[]>;
}

export interface Suggestion {
  layer: string;
  name: string;
  confidence: number;
  source: string;
  reason: string;
}

export interface Hint {
  layer: string;
  tag: string;
  reason: string;
  strength: "强" | "中" | "弱";
}

export interface ListResult {
  items: Asset[];
  total: number;
  page: number;
  page_size: number;
}

export interface UploadResult {
  asset: Asset;
  auto_tag: {
    meta: Record<string, unknown>;
    a_tags: string[];
    b_tags: string[];
    ai_suggest: Suggestion[];
  };
  /** P5 批次 2 起：同内容**精确去重**（T21「相同 hash 不重复占用」）。 */
  deduplicated?: boolean;
  deduplicated_against_hash?: string | null;
  /** 本次登记的身份**候选**（不是确认）。 */
  bindings?: {
    id: string; variant_id: string; identity_status: "CANDIDATE" | "CONFIRMED";
    confirmed_by: string | null;
  }[];
  identity_state?: "UNASSIGNED" | "CANDIDATE" | "CONFIRMED";
  /** P5 批次 3 起：入库即建镜头索引。 */
  shots?: { shot_count?: number; note?: string } | null;
}

export const STATUS_META: Record<string, { label: string; cls: string }> = {
  uploading: { label: "上传中", cls: "st-upload" },
  auto_tagged: { label: "待人工打标", cls: "st-pending" },
  ready: { label: "已就绪", cls: "st-ready" },
};
