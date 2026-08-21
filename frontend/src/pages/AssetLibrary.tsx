import { useCallback, useEffect, useRef, useState } from "react";
import {
  batchTag, createFolder, deleteFolder, getTagDict, listAssets,
  listFolders, semanticSearch, setAssetFolder, uploadAsset,
} from "../api";
import type { FolderItem } from "../api";
import type { Asset, SemanticItem, TagDict } from "../types";
import { STATUS_META } from "../types";

interface Props {
  onOpenWorkspace: (id: number) => void;
}

export default function AssetLibrary({ onOpenWorkspace }: Props) {
  const [items, setItems] = useState<Asset[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [loading, setLoading] = useState(false);
  const [toast, setToast] = useState<{ msg: string; kind: "ok" | "err" } | null>(null);

  const [keyword, setKeyword] = useState("");
  const [status, setStatus] = useState("");
  const [tag, setTag] = useState("");
  const [aspect, setAspect] = useState("");
  const [tagDict, setTagDict] = useState<TagDict | null>(null);
  const [semanticQ, setSemanticQ] = useState("");   // 语义搜索词
  const [semanticMode, setSemanticMode] = useState(false);

  // G-12 文件夹 + G-9 时间筛选
  const [folders, setFolders] = useState<FolderItem[]>([]);
  const [folderFilter, setFolderFilter] = useState<number | "">("");
  const [dateFrom, setDateFrom] = useState("");
  const [dateTo, setDateTo] = useState("");
  const [newFolderName, setNewFolderName] = useState("");

  const [uploading, setUploading] = useState(false);
  const fileRef = useRef<HTMLInputElement>(null);

  const pageSize = 24;

  const loadFolders = useCallback(async () => {
    try {
      const r = await listFolders();
      setFolders(r.data.items);
    } catch { /* 忽略 */ }
  }, []);

  useEffect(() => { loadFolders(); }, [loadFolders]);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      if (semanticMode && semanticQ.trim()) {
        const res = await semanticSearch(semanticQ, 24, status);
        setItems(res.data.items);
        setTotal(res.data.items.length);
      } else {
        const res = await listAssets({
          keyword, status, tags: tag, aspect,
          folder_id: folderFilter === "" ? undefined : folderFilter,
          min_upload_time: dateFrom || undefined,
          max_upload_time: dateTo || undefined,
          page, page_size: pageSize,
        });
        setItems(res.items);
        setTotal(res.total);
      }
    } catch (e) {
      setToast({ msg: `加载失败: ${(e as Error).message}`, kind: "err" });
      if (semanticMode) setSemanticMode(false);
    } finally {
      setLoading(false);
    }
  }, [keyword, status, tag, aspect, page, semanticMode, semanticQ, folderFilter, dateFrom, dateTo]);

  useEffect(() => { load(); }, [load]);

  useEffect(() => {
    getTagDict().then((r) => setTagDict(r.data)).catch(() => {});
  }, []);

  useEffect(() => {
    if (!toast) return;
    const t = setTimeout(() => setToast(null), 3000);
    return () => clearTimeout(t);
  }, [toast]);

  const onUpload = async (files: FileList | null) => {
    if (!files || files.length === 0) return;
    setUploading(true);
    try {
      for (const f of Array.from(files)) {
        await uploadAsset(f);
      }
      setToast({ msg: `已上传 ${files.length} 个素材，等待人工打标`, kind: "ok" });
      setPage(1);
      load();
    } catch (e) {
      setToast({ msg: `上传失败: ${(e as Error).message}`, kind: "err" });
    } finally {
      setUploading(false);
      if (fileRef.current) fileRef.current.value = "";
    }
  };

  const onBatchTag = async (layer: string) => {
    const ids = items.filter((a) => a.status === "auto_tagged").map((a) => a.id);
    if (ids.length === 0) {
      setToast({ msg: "当前页没有待打标素材", kind: "err" });
      return;
    }
    try {
      const res = await batchTag({ asset_ids: ids, layer, tags: [layer === "D" ? "口播讲解" : "A级"] });
      setToast({ msg: `批量打标完成：${res.data.updated} 条`, kind: "ok" });
      load();
    } catch (e) {
      setToast({ msg: `批量打标失败: ${(e as Error).message}`, kind: "err" });
    }
  };

  const allTags = tagDict
    ? [
        ...Object.values(tagDict.C).flat().map((t) => t.name),
        ...Object.values(tagDict.D).flat().map((t) => t.name),
      ]
    : [];

  return (
    <div>
      {toast && <div className={`toast ${toast.kind}`}>{toast.msg}</div>}

      <h2 style={{ marginBottom: 14 }}>素材库</h2>

      <div className="toolbar">
        <input type="text" placeholder="关键词搜索（文件名）" value={keyword}
          onChange={(e) => { setKeyword(e.target.value); setSemanticMode(false); setPage(1); }} />
        <input type="text" placeholder="🔍 语义搜索（自然语言描述，回车）"
          value={semanticQ}
          onChange={(e) => setSemanticQ(e.target.value)}
          onKeyDown={(e) => { if (e.key === "Enter") { setSemanticMode(true); setPage(1); } }}
          style={{ width: 240, borderColor: semanticMode ? "var(--accent)" : undefined }} />
        {semanticMode && (
          <button className="btn sm" onClick={() => { setSemanticMode(false); setSemanticQ(""); }}>
            ✕ 退出语义模式
          </button>
        )}
        <select value={status} onChange={(e) => { setStatus(e.target.value); setPage(1); }}>
          <option value="">全部状态</option>
          <option value="auto_tagged">待人工打标</option>
          <option value="ready">已就绪</option>
        </select>
        <select value={tag} onChange={(e) => { setTag(e.target.value); setPage(1); }}>
          <option value="">全部标签</option>
          {allTags.map((t) => <option key={t} value={t}>{t}</option>)}
        </select>
        <select value={aspect} onChange={(e) => { setAspect(e.target.value); setPage(1); }}>
          <option value="">全部画幅</option>
          <option value="9:16">竖屏 9:16</option>
          <option value="16:9">横屏 16:9</option>
          <option value="1:1">方形 1:1</option>
        </select>
        {/* G-12 文件夹筛选 */}
        <select value={folderFilter} onChange={(e) => { setFolderFilter(e.target.value === "" ? "" : Number(e.target.value)); setPage(1); }}>
          <option value="">全部文件夹</option>
          {folders.map((f) => (
            <option key={f.id} value={f.id}>{f.name}（{f.asset_count}）</option>
          ))}
        </select>
        {/* G-9 上传时间筛选 */}
        <input type="date" value={dateFrom} onChange={(e) => { setDateFrom(e.target.value); setPage(1); }} title="上传时间起" style={{ width: 130 }} />
        <input type="date" value={dateTo} onChange={(e) => { setDateTo(e.target.value); setPage(1); }} title="上传时间止" style={{ width: 130 }} />
        <button className="btn primary" onClick={() => fileRef.current?.click()}
          disabled={uploading}>
          {uploading ? "上传中…" : "⬆ 上传素材"}
        </button>
        <input ref={fileRef} type="file" accept="video/*" multiple hidden
          onChange={(e) => onUpload(e.target.files)} />
        <span className="progress-text">共 {total} 条 · 第 {page} 页</span>
      </div>

      {/* G-12 文件夹管理 */}
      <div className="batch-bar">
        <span className="tip">文件夹：</span>
        <input type="text" placeholder="新文件夹名" value={newFolderName}
          onChange={(e) => setNewFolderName(e.target.value)} style={{ width: 140 }} />
        <button className="btn sm" disabled={!newFolderName.trim()} onClick={async () => {
          try {
            await createFolder(newFolderName.trim());
            setNewFolderName("");
            await loadFolders();
            setToast({ msg: "文件夹已创建", kind: "ok" });
          } catch (e) { setToast({ msg: `创建失败: ${(e as Error).message}`, kind: "err" }); }
        }}>＋ 新建</button>
        {folderFilter !== "" && (
          <button className="btn sm" onClick={async () => {
            try {
              await deleteFolder(folderFilter as number);
              setFolderFilter("");
              await loadFolders();
              setPage(1);
              setToast({ msg: "文件夹已删除（素材保留）", kind: "ok" });
            } catch (e) { setToast({ msg: `删除失败: ${(e as Error).message}`, kind: "err" }); }
          }}>🗑 删除当前文件夹</button>
        )}
        <span className="tip">提示：卡片下方可把素材移入文件夹</span>
      </div>

      <div className="batch-bar">
        <span className="tip">快捷批量（本页待打标素材）：</span>
        <button className="btn sm" onClick={() => onBatchTag("D")}>D层套用「口播讲解」</button>
        <button className="btn sm" onClick={() => onBatchTag("E")}>E层套用「A级」</button>
        <span className="tip">（需进入工作台精确打标）</span>
      </div>

      {loading ? (
        <div className="empty">加载中…</div>
      ) : items.length === 0 ? (
        <div className="empty">暂无素材，点击右上角上传</div>
      ) : (
        <div className="grid">
          {items.map((a) => (
            <div key={a.id} className="asset-card" onClick={() => onOpenWorkspace(a.id)}>
              <div className="thumb">
                {a.thumb_url ? <img src={a.thumb_url} alt="" loading="lazy" /> : null}
                <span className="status" style={{ background: STATUS_META[a.status].cls === "st-ready" ? "#1a7f37" : "#6e40c9" }}>
                  {STATUS_META[a.status].label}
                </span>
                <span className="dur">{Math.round(a.duration)}s</span>
              </div>
              <div className="info">
                <div className="name">{a.filename}</div>
                <div className="meta">
                  {a.aspect_ratio || "?"} · {a.width}×{a.height} · {a.fps}fps
                  {(a as SemanticItem).score !== undefined && (
                    <span style={{ color: "var(--accent)", marginLeft: 6 }}>
                      相似度 {(a as SemanticItem).score.toFixed(2)}
                    </span>
                  )}
                </div>
                <div style={{ marginTop: 5 }}>
                  {a.tags.C?.slice(0, 3).map((t) => <span key={t} className="badge layer">{t}</span>)}
                  {a.tags.D?.slice(0, 2).map((t) => <span key={t} className="badge">{t}</span>)}
                  {a.tags.E?.slice(0, 1).map((t) => <span key={t} className="badge" style={{ borderColor: "#3fb950", color: "#3fb950" }}>{t}</span>)}
                </div>
                {/* G-12 素材移入文件夹 */}
                <select
                  value={a.folder_id ?? ""}
                  onClick={(e) => e.stopPropagation()}
                  onChange={async (e) => {
                    const fid = e.target.value === "" ? null : Number(e.target.value);
                    try {
                      await setAssetFolder(a.id, fid);
                      await loadFolders();
                      if (folderFilter !== "" && fid !== folderFilter) load();
                      else if (folderFilter === "" && fid !== null) load();
                    } catch (err) {
                      setToast({ msg: `移入失败: ${(err as Error).message}`, kind: "err" });
                    }
                  }}
                  style={{ width: "100%", marginTop: 6, fontSize: 11, padding: "3px 4px", borderRadius: 6, border: "1px solid var(--border)", background: "var(--panel)", color: "var(--text)" }}
                >
                  <option value="">未分类</option>
                  {folders.map((f) => (
                    <option key={f.id} value={f.id}>{f.name}</option>
                  ))}
                </select>
              </div>
            </div>
          ))}
        </div>
      )}

      {total > pageSize && (
        <div style={{ display: "flex", justifyContent: "center", gap: 8, marginTop: 18 }}>
          <button className="btn sm" disabled={page <= 1} onClick={() => setPage(page - 1)}>上一页</button>
          <button className="btn sm" disabled={page * pageSize >= total} onClick={() => setPage(page + 1)}>下一页</button>
        </div>
      )}
    </div>
  );
}
