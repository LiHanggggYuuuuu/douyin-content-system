import { useCallback, useEffect, useRef, useState } from "react";
import {
  batchTag, createFolder, deleteFolder, getTagDict, listAssets,
  listFolders, semanticSearch, setAssetFolder, uploadAsset,
} from "../api";
import type { FolderItem } from "../api";
import type { Asset, SemanticItem, TagDict } from "../types";
import { STATUS_META } from "../types";
import {
  confirmIdentity, declareIdentity, getAssetIdentity, unbindIdentity,
} from "../assetIndexApi";
import type { AssetIdentity } from "../assetIndexApi";
import { listProducts, listVariants } from "../productsApi";
import type { ProductBrief, VariantBrief } from "../productsApi";

interface Props {
  onOpenWorkspace: (id: number) => void;
}

// 实施手册 §9 P5.2 第 1 条要记录的来源权利类型。**不预选** —— 空 = 用途未确认。
const RIGHTS_OPTIONS: { value: string; label: string }[] = [
  { value: "", label: "用途未确认（留空，不替你声明权利）" },
  { value: "self_shot", label: "self_shot 店主实拍" },
  { value: "licensed", label: "licensed 已授权" },
  { value: "reference", label: "reference 参考（永不进生产素材）" },
];

const IDENTITY_LABEL: Record<string, string> = {
  UNASSIGNED: "身份未指派",
  CANDIDATE: "身份仅候选",
  CONFIRMED: "身份已确认",
};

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

  // P5 批次 6：§9 就绪门槛三维筛选。**默认全不过滤 —— 浏览要能看到全部**，
  // 否则"我看不见的"会被当成"它不存在"（人才需要看到未确认的才好去确认/排除）。
  const [fRights, setFRights] = useState("");
  const [fIdentity, setFIdentity] = useState("");
  const [fReady, setFReady] = useState<"" | "ready" | "not_ready">("");

  // P5.2 第 1 条：入库时登记身份候选与来源事实
  const [showMeta, setShowMeta] = useState(true);
  const [upRights, setUpRights] = useState("");
  const [upShotAt, setUpShotAt] = useState("");
  const [upLicense, setUpLicense] = useState("");
  const [upProductId, setUpProductId] = useState("");
  const [upVariants, setUpVariants] = useState<VariantBrief[]>([]);
  const [upVariantIds, setUpVariantIds] = useState<string[]>([]);
  const [products, setProducts] = useState<ProductBrief[]>([]);

  // P5.2 第 2 条：人工确认商品身份
  const [idPanel, setIdPanel] = useState<number | null>(null);
  const [idData, setIdData] = useState<AssetIdentity | null>(null);
  const [idProductId, setIdProductId] = useState("");
  const [idVariants, setIdVariants] = useState<VariantBrief[]>([]);
  const [idVariantIds, setIdVariantIds] = useState<string[]>([]);
  const [idConfirmBy, setIdConfirmBy] = useState("");
  const [idBusy, setIdBusy] = useState(false);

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
          rights_scope: fRights || undefined,
          identity_state: fIdentity || undefined,
          production_ready: fReady === "" ? undefined : fReady === "ready",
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
  }, [keyword, status, tag, aspect, page, semanticMode, semanticQ, folderFilter,
      dateFrom, dateTo, fRights, fIdentity, fReady]);

  useEffect(() => { load(); }, [load]);

  useEffect(() => {
    getTagDict().then((r) => setTagDict(r.data)).catch(() => {});
  }, []);

  useEffect(() => {
    if (!toast) return;
    const t = setTimeout(() => setToast(null), 3500);
    return () => clearTimeout(t);
  }, [toast]);

  // 商品下拉（入库登记 + 身份确认共用一份缓存）
  const ensureProducts = useCallback(async () => {
    if (products.length > 0) return products;
    const r = await listProducts({ limit: 200 });
    setProducts(r.items);
    return r.items;
  }, [products]);

  // ⚠️ **必须在挂载时就拉商品**。原来 `products` 只在 `openIdPanel` 里加载，
  //    于是"全新打开素材库、还没点过任何『身份…』"时，入库登记卡里的
  //    『归属商品』下拉是**空的** —— 想在上传时就登记身份候选？选不到商品。
  //    （UI 真实点击探针实测踩到：`selectOption` 报 "did not find some options"。）
  useEffect(() => { void ensureProducts().catch(() => {}); }, [ensureProducts]);

  useEffect(() => {
    if (!upProductId) { setUpVariants([]); return; }
    listVariants(upProductId).then((r) => setUpVariants(r.items)).catch(() => setUpVariants([]));
  }, [upProductId]);

  useEffect(() => {
    if (!idProductId) { setIdVariants([]); return; }
    listVariants(idProductId).then((r) => setIdVariants(r.items)).catch(() => setIdVariants([]));
  }, [idProductId]);

  const onUpload = async (files: FileList | null) => {
    if (!files || files.length === 0) return;
    setUploading(true);
    let dedup = 0;
    try {
      for (const f of Array.from(files)) {
        const r = await uploadAsset(f, {
          rights_scope: upRights || undefined,
          // `<input type="date">` 给的是 YYYY-MM-DD；后端按"当天"解析。
          shot_at: upShotAt || undefined,
          license_note: upLicense.trim() || undefined,
          variant_ids: upVariantIds,
        });
        if (r.data.deduplicated) dedup += 1;
      }
      setToast({
        msg: `已上传 ${files.length} 个素材${dedup ? `（其中 ${dedup} 个与已有素材同内容 ⇒ 复用原片、不重复占用）` : ""}` +
          `；身份只登记为候选，需人工确认后才可能进生产候选`,
        kind: "ok",
      });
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

  const openIdPanel = async (assetId: number) => {
    if (idPanel === assetId) { setIdPanel(null); return; }
    setIdPanel(assetId);
    setIdData(null);
    setIdVariantIds([]);
    setIdConfirmBy("");
    try {
      await ensureProducts();
      const r = await getAssetIdentity(assetId);
      setIdData(r.data);
      setIdVariantIds(r.data.bindings.map((b) => b.variant_id));
    } catch (e) {
      setToast({ msg: `读身份失败: ${(e as Error).message}`, kind: "err" });
    }
  };

  const submitIdentity = async (status: "CANDIDATE" | "CONFIRMED") => {
    if (idPanel === null) return;
    if (idVariantIds.length === 0) {
      setToast({ msg: "先选至少一个规格", kind: "err" });
      return;
    }
    if (status === "CONFIRMED" && !idConfirmBy.trim()) {
      setToast({ msg: "确认身份必须填「谁确认的」—— 无记名确认事后追不回是谁认的", kind: "err" });
      return;
    }
    setIdBusy(true);
    try {
      const r = status === "CONFIRMED"
        ? await confirmIdentity(idPanel, idVariantIds, idConfirmBy.trim())
        : await declareIdentity(idPanel, idVariantIds);
      setIdData(r.data);
      setToast({
        msg: status === "CONFIRMED"
          ? "已确认商品身份（该素材才可能进生产候选）"
          : "已登记为身份候选（**还没确认**，仍不能进生产候选）",
        kind: "ok",
      });
      load();
    } catch (e) {
      const err = e as Error & { code?: string; hint?: string };
      setToast({ msg: `没生效: ${err.message}${err.hint ? `（${err.hint}）` : ""}`, kind: "err" });
    } finally {
      setIdBusy(false);
    }
  };

  const unbind = async (assetId: number, variantId: string) => {
    setIdBusy(true);
    try {
      const r = await unbindIdentity(assetId, variantId);
      setIdData(r.data);
      setIdVariantIds(r.data.bindings.map((b) => b.variant_id));
      setToast({ msg: "已解除这条身份绑定（素材本身没删）", kind: "ok" });
      load();
    } catch (e) {
      setToast({ msg: `解除失败: ${(e as Error).message}`, kind: "err" });
    } finally {
      setIdBusy(false);
    }
  };

  const allTags = tagDict
    ? [
        ...Object.values(tagDict.C).flat().map((t) => t.name),
        ...Object.values(tagDict.D).flat().map((t) => t.name),
      ]
    : [];

  const readinessBadge = (a: Asset) => {
    const r = a.readiness;
    if (!r) {
      // ⚠️ 三态：**没有这个字段** = 这次没算（例如走了语义搜索那条路），
      //    不是"算了但通过"。如实标"未判"，不冒充通过。
      return <span className="badge" style={{ borderColor: "var(--text-dim)", color: "var(--text-dim)" }}>就绪未判</span>;
    }
    if (r.ready) {
      return <span className="badge" style={{ borderColor: "var(--good)", color: "var(--good)" }}>就绪</span>;
    }
    return (
      <span className="badge" style={{ borderColor: "var(--warn)", color: "var(--warn)" }}
        title={(r.missing_labels || []).join("；")}>
        缺 {r.missing?.length ?? 0} 项
      </span>
    );
  };

  return (
    <div>
      {toast && <div className={`toast ${toast.kind}`}>{toast.msg}</div>}

      <h2 style={{ marginBottom: 14 }}>素材库</h2>

      {/* P5.2 第 1 条：入库即登记来源权利/拍摄时间/授权信息/身份候选 */}
      <div className="card" style={{ padding: 12, marginBottom: 14 }}>
        <div className="batch-bar" style={{ margin: 0 }}>
          <span className="tip">入库登记（随上传一并记录）：</span>
          <button className="btn sm" onClick={() => setShowMeta((v) => !v)}>
            {showMeta ? "收起" : "展开"}
          </button>
          <span className="tip">
            留空 ≠ 默认；「允许用途」留空就是**未确认**，该素材按 §9 不会就绪
          </span>
        </div>
        {showMeta && (
          <div className="toolbar" style={{ marginTop: 10, marginBottom: 0 }}>
            <select value={upRights} onChange={(e) => setUpRights(e.target.value)} style={{ minWidth: 260 }}>
              {RIGHTS_OPTIONS.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
            </select>
            <input type="date" value={upShotAt} onChange={(e) => setUpShotAt(e.target.value)}
              title="拍摄时间" style={{ width: 140 }} />
            <input type="text" placeholder="授权信息（来源/授权范围，可空）"
              value={upLicense} onChange={(e) => setUpLicense(e.target.value)} style={{ width: 240 }} />
            <select value={upProductId} onChange={(e) => {
              setUpProductId(e.target.value); setUpVariantIds([]);
            }} style={{ minWidth: 180 }}>
              <option value="">（可选）归属商品…</option>
              {products.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
            </select>
            {upVariants.length > 0 && (
              <select value="" onChange={(e) => {
                const v = e.target.value;
                if (v && !upVariantIds.includes(v)) setUpVariantIds([...upVariantIds, v]);
              }}>
                <option value="">＋ 加规格候选…</option>
                {upVariants.filter((v) => !upVariantIds.includes(v.id)).map((v) => (
                  <option key={v.id} value={v.id}>{v.variant_key}</option>
                ))}
              </select>
            )}
            {upVariantIds.length > 0 && (
              <span className="tip">
                身份候选：
                {upVariantIds.map((id) => {
                  const v = upVariants.find((x) => x.id === id);
                  return (
                    <span key={id} className="badge layer" style={{ marginLeft: 4, cursor: "pointer" }}
                      onClick={() => setUpVariantIds(upVariantIds.filter((x) => x !== id))}>
                      {v?.variant_key || id.slice(0, 8)} ✕
                    </span>
                  );
                })}
              </span>
            )}
          </div>
        )}
      </div>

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

      {/* P5 批次 6：§9 就绪门槛三维筛选 */}
      <div className="batch-bar">
        <span className="tip">就绪门槛（§9）：</span>
        <select value={fRights} onChange={(e) => { setFRights(e.target.value); setPage(1); }}>
          <option value="">全部来源</option>
          <option value="self_shot">店主实拍</option>
          <option value="licensed">已授权</option>
          <option value="reference">参考片（永不进生产）</option>
        </select>
        <select value={fIdentity} onChange={(e) => { setFIdentity(e.target.value); setPage(1); }}>
          <option value="">全部身份状态</option>
          <option value="UNASSIGNED">未指派</option>
          <option value="CANDIDATE">仅候选</option>
          <option value="CONFIRMED">已确认</option>
        </select>
        <select value={fReady} onChange={(e) => { setFReady(e.target.value as "" | "ready" | "not_ready"); setPage(1); }}>
          <option value="">就绪与否都看（默认）</option>
          <option value="ready">只看生产候选</option>
          <option value="not_ready">只看未就绪（该处理哪些）</option>
        </select>
        <span className="tip">默认不过滤 —— 「看不见的」不该被当成「不存在」</span>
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
            <div key={a.id} className="asset-card">
              <div className="thumb" onClick={() => onOpenWorkspace(a.id)} style={{ cursor: "pointer" }}>
                {a.thumb_url ? <img src={a.thumb_url} alt="" loading="lazy" /> : null}
                <span className="status" style={{ background: STATUS_META[a.status].cls === "st-ready" ? "#1a7f37" : "#6e40c9" }}>
                  {STATUS_META[a.status].label}
                </span>
                <span className="dur">{Math.round(a.duration)}s</span>
              </div>
              <div className="info">
                <div className="name" title={a.filename}>{a.filename}</div>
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

                {/* P5 批次 2/6：来源权利 + 身份状态 + §9 就绪明细 */}
                <div style={{ marginTop: 6, display: "flex", gap: 4, flexWrap: "wrap" }}>
                  <span className="badge" style={{
                    borderColor: a.rights_scope === "reference" ? "var(--bad)"
                      : a.rights_scope ? "var(--good)" : "var(--warn)",
                    color: a.rights_scope === "reference" ? "var(--bad)"
                      : a.rights_scope ? "var(--good)" : "var(--warn)",
                  }}>
                    {a.rights_scope === "self_shot" ? "店主实拍"
                      : a.rights_scope === "licensed" ? "已授权"
                      : a.rights_scope === "reference" ? "参考片"
                      : "用途未确认"}
                  </span>
                  <span className="badge" style={{
                    borderColor: a.identity_state === "CONFIRMED" ? "var(--good)" : "var(--text-dim)",
                    color: a.identity_state === "CONFIRMED" ? "var(--good)" : "var(--text-dim)",
                  }}>
                    {IDENTITY_LABEL[a.identity_state || "UNASSIGNED"] || a.identity_state}
                  </span>
                  {readinessBadge(a)}
                </div>
                {a.readiness && !a.readiness.ready && (a.readiness.missing_labels || []).length > 0 && (
                  <div style={{ marginTop: 4, fontSize: 11, color: "var(--text-dim)" }}>
                    缺：{(a.readiness.missing_labels || []).join("、")}
                  </div>
                )}

                <div style={{ display: "flex", gap: 4, marginTop: 6 }}>
                  <button className="btn sm" onClick={() => onOpenWorkspace(a.id)}>打标</button>
                  {/* P5.2 第 2 条：人工确认商品身份（不提供"按相似度自动确认"的入口） */}
                  <button className="btn sm" onClick={() => openIdPanel(a.id)}>
                    {idPanel === a.id ? "收起身份" : "身份…"}
                  </button>
                </div>

                {idPanel === a.id && (
                  <div className="card" style={{ padding: 8, marginTop: 6 }}>
                    <div style={{ fontSize: 11, color: "var(--text-dim)" }}>
                      已绑定 {idData ? idData.bindings.length : "…"} 条
                    </div>
                    {idData && idData.bindings.length > 0 && (
                      <div style={{ marginTop: 4 }}>
                        {idData.bindings.map((b) => (
                          <div key={b.id} style={{ fontSize: 11, display: "flex", gap: 6, alignItems: "center", marginBottom: 3 }}>
                            <span className="badge" style={{ borderColor: b.identity_status === "CONFIRMED" ? "var(--good)" : "var(--warn)" }}>
                              {b.identity_status === "CONFIRMED" ? "已确认" : "仅候选"}
                            </span>
                            <span title={b.variant_id}>{b.variant_id.slice(0, 8)}</span>
                            {b.confirmed_by && <span style={{ color: "var(--text-dim)" }}>· {b.confirmed_by}</span>}
                            <button className="btn sm" style={{ marginLeft: "auto" }}
                              disabled={idBusy} onClick={() => unbind(a.id, b.variant_id)}>解除</button>
                          </div>
                        ))}
                      </div>
                    )}
                    <select value={idProductId} onChange={(e) => {
                      setIdProductId(e.target.value); setIdVariantIds([]);
                    }} style={{ width: "100%", marginTop: 6, fontSize: 11 }}>
                      <option value="">选商品…</option>
                      {products.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
                    </select>
                    {idVariants.length > 0 && (
                      <div style={{ marginTop: 4 }}>
                        {idVariants.map((v) => (
                          <label key={v.id} style={{ display: "block", fontSize: 11 }}>
                            <input type="checkbox" checked={idVariantIds.includes(v.id)}
                              onChange={(e) => setIdVariantIds(e.target.checked
                                ? [...idVariantIds, v.id]
                                : idVariantIds.filter((x) => x !== v.id))} />{" "}
                            {v.variant_key}
                            {v.arrival_state === "ARRIVED" ? "（已到货）" : "（未到货）"}
                          </label>
                        ))}
                      </div>
                    )}
                    <input type="text" placeholder="确认人（确认时必填）" value={idConfirmBy}
                      onChange={(e) => setIdConfirmBy(e.target.value)}
                      style={{ width: "100%", marginTop: 6, fontSize: 11 }} />
                    <div style={{ display: "flex", gap: 4, marginTop: 6 }}>
                      <button className="btn sm" disabled={idBusy} onClick={() => submitIdentity("CANDIDATE")}>
                        仅登记候选
                      </button>
                      <button className="btn sm primary" disabled={idBusy} onClick={() => submitIdentity("CONFIRMED")}>
                        确认身份
                      </button>
                    </div>
                    <div style={{ fontSize: 10, color: "var(--text-dim)", marginTop: 4 }}>
                      候选 ≠ 确认：未确认身份的素材不得进生产候选（T21）。
                    </div>
                  </div>
                )}

                {/* G-12 素材移入文件夹 */}
                <select
                  value={a.folder_id ?? ""}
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
