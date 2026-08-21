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
}

export const STATUS_META: Record<string, { label: string; cls: string }> = {
  uploading: { label: "上传中", cls: "st-upload" },
  auto_tagged: { label: "待人工打标", cls: "st-pending" },
  ready: { label: "已就绪", cls: "st-ready" },
};
