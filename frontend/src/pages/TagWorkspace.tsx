import { useCallback, useEffect, useState } from "react";
import { applySuggestion, batchTag, confirmAsset, deleteAsset, getAsset, getHints, getTagDict, patchTags } from "../api";
import type { Asset, Hint, TagDict } from "../types";
import { STATUS_META } from "../types";

interface Props {
  assetId: number;
  onBack: () => void;
}

export default function TagWorkspace({ assetId, onBack }: Props) {
  const [asset, setAsset] = useState<Asset | null>(null);
  const [tagDict, setTagDict] = useState<TagDict | null>(null);
  const [hints, setHints] = useState<Hint[]>([]);
  const [toast, setToast] = useState<{ msg: string; kind: "ok" | "err" } | null>(null);
  const [busy, setBusy] = useState(false);
  const [batchIds, setBatchIds] = useState<number[]>([]);

  const onDelete = async () => {
    if (!window.confirm("确认删除该素材？此操作不可逆")) return;
    setBusy(true);
    try {
      await deleteAsset(assetId);
      onBack();
    } catch (e) {
      setToast({ msg: `删除失败: ${(e as Error).message}`, kind: "err" });
    } finally {
      setBusy(false);
    }
  };

  const refresh = useCallback(async () => {
    const [a, h] = await Promise.all([getAsset(assetId), getHints(assetId)]);
    setAsset(a.data);
    setHints(h.data);
  }, [assetId]);

  useEffect(() => { refresh().catch(() => {}); }, [refresh]);

  useEffect(() => {
    getTagDict().then((r) => setTagDict(r.data)).catch(() => {});
  }, []);

  useEffect(() => {
    if (!toast) return;
    const t = setTimeout(() => setToast(null), 3000);
    return () => clearTimeout(t);
  }, [toast]);

  const notify = (msg: string, kind: "ok" | "err" = "ok") => setToast({ msg, kind });

  if (!asset) return <div className="empty">加载中…</div>;

  const tags = asset.tags || {};
  const toggleTag = async (layer: string, name: string) => {
    const cur = tags[layer] || [];
    const next = cur.includes(name) ? cur.filter((t) => t !== name) : [...cur, name];
    setBusy(true);
    try {
      const r = await patchTags(asset.id, { layer, tags: next, replace: true });
      setAsset(r.data);
      const h = await getHints(asset.id);
      setHints(h.data);
    } catch (e) {
      notify(`打标失败: ${(e as Error).message}`, "err");
    } finally {
      setBusy(false);
    }
  };

  const onRejectSuggestion = async (name: string) => {
    setBusy(true);
    try {
      const r = await applySuggestion(asset.id, { include: [], exclude: [name] });
      setAsset(r.data);
      notify(`已驳回建议「${name}」`);
    } catch (e) {
      notify(`操作失败: ${(e as Error).message}`, "err");
    } finally {
      setBusy(false);
    }
  };

  const onAcceptHint = async (h: Hint) => {
    setBusy(true);
    try {
      const cur = tags[h.layer] || [];
      if (!cur.includes(h.tag)) {
        const r = await patchTags(asset.id, { layer: h.layer, tags: [...cur, h.tag], replace: true });
        setAsset(r.data);
      }
      const nh = await getHints(asset.id);
      setHints(nh.data);
      notify(`已添加「${h.tag}」`);
    } catch (e) {
      notify(`操作失败: ${(e as Error).message}`, "err");
    } finally {
      setBusy(false);
    }
  };

  const onConfirm = async () => {
    setBusy(true);
    try {
      const r = await confirmAsset(asset.id);
      setAsset(r.data);
      notify("✅ 素材已就绪，可被剪辑引擎选中");
    } catch (e) {
      notify((e as Error).message, "err");
    } finally {
      setBusy(false);
    }
  };

  const onBatchApply = async (layer: string, tagName: string) => {
    if (batchIds.length === 0) { notify("请先勾选要批量打标的素材", "err"); return; }
    setBusy(true);
    try {
      const r = await batchTag({ asset_ids: batchIds, layer, tags: [tagName] });
      notify(`批量打标完成：${r.data.updated} 条`);
      setBatchIds([]);
    } catch (e) {
      notify(`批量打标失败: ${(e as Error).message}`, "err");
    } finally {
      setBusy(false);
    }
  };

  const cLayer = tags.C || [];
  const eLayer = tags.E || [];
  const quality = eLayer.find((t) => t.endsWith("级"));
  const usable = eLayer.includes("可用");

  return (
    <div>
      {toast && <div className={`toast ${toast.kind}`}>{toast.msg}</div>}

      <div style={{ display: "flex", alignItems: "center", gap: 10, marginBottom: 14 }}>
        <button className="btn sm" onClick={onBack}>← 返回素材库</button>
        <h2 style={{ fontSize: 17 }}>打标工作台</h2>
        <span className={`badge ${STATUS_META[asset.status].cls}`}>{STATUS_META[asset.status].label}</span>
        {asset.filename}
      </div>

      <div className="workspace">
        {/* ---------------- 左栏：预览 + A/B ---------------- */}
        <div className="card">
          {asset.file_url && (
            <div className="preview-box">
              <video src={asset.file_url} controls muted />
            </div>
          )}
          <div className="meta-grid">
            <span className="k">时长</span><span className="v">{asset.duration.toFixed(1)}s</span>
            <span className="k">分辨率</span><span className="v">{asset.width}×{asset.height}</span>
            <span className="k">画幅</span><span className="v">{asset.aspect_ratio || "-"}</span>
            <span className="k">帧率</span><span className="v">{asset.fps}fps</span>
            <span className="k">码率</span><span className="v">{asset.bitrate_kbps}kbps</span>
            <span className="k">音频</span><span className="v">{asset.has_audio ? "有" : "无"}</span>
          </div>

          <div className="section-title">A 层元数据（自动，只读）</div>
          <div>{(tags.A || []).map((t) => <span key={t} className="badge layer">{t}</span>)}</div>

          <div className="section-title">B 层信号（自动）</div>
          <div>{(tags.B || []).map((t) => <span key={t} className="badge layer">{t}</span>)}</div>

          <div className="section-title">提示机制（点击一键添加）</div>
          {hints.length === 0 ? (
            <div className="empty" style={{ padding: 14 }}>暂无提示</div>
          ) : (
            hints.map((h, i) => (
              <div key={i} className="hint-item">
                <span className="str">{h.strength}</span>
                <span>{h.tag}</span>
                <span style={{ color: "var(--text-dim)", fontSize: 11 }}>{h.reason}</span>
                <button className="btn sm add" onClick={() => onAcceptHint(h)}>＋</button>
              </div>
            ))
          )}
        </div>

        {/* ---------------- 右栏：C/D/E + 确认 ---------------- */}
        <div className="card">
          <div className="section-title" style={{ marginTop: 0 }}>C 层镜头 · AI 建议（采纳即保留，驳回即移除）</div>
          {cLayer.length === 0 ? (
            <div className="empty" style={{ padding: 14 }}>暂无 AI 建议</div>
          ) : (
            cLayer.map((name) => (
              <div key={name} className="suggest-item">
                <div className="head">
                  <span className="tag-name">{name}</span>
                  <span className="conf">C 层</span>
                  <button className="btn sm" style={{ marginLeft: "auto" }} onClick={() => onRejectSuggestion(name)}>✕ 驳回</button>
                </div>
              </div>
            ))
          )}

          <div className="section-title">D 层语义 · 人工确认</div>
          {tagDict && Object.entries(tagDict.D).map(([group, defs]) => (
            <div key={group} className="tag-group">
              <div className="g-title">{group}</div>
              {defs.map((d) => {
                const on = (tags.D || []).includes(d.name);
                return (
                  <span key={d.name} className={`badge clickable ${on ? "checked" : ""}`}
                    onClick={() => toggleTag("D", d.name)}>
                    {d.name}
                  </span>
                );
              })}
            </div>
          ))}

          <div className="section-title">E 层主观 · 质量分级（就绪必填）</div>
          {tagDict && (() => {
            const defs = tagDict.E["质量分级"] || [];
            return defs.map((d) => (
              <span key={d.name}
                className={`badge clickable ${quality === d.name ? "checked" : ""}`}
                onClick={() => toggleTag("E", d.name)}>
                {d.name}
              </span>
            ));
          })()}
          <div className="tag-group">
            <div className="g-title">可用性</div>
            {tagDict && (tagDict.E["可用性"] || []).map((d) => (
              <span key={d.name}
                className={`badge clickable ${usable && d.name === "可用" ? "checked" : ""}`}
                onClick={() => toggleTag("E", d.name)}>
                {d.name}
              </span>
            ))}
          </div>

          <div className="footer-bar">
            <button className="btn" onClick={onDelete} disabled={busy}>
              删除
            </button>
            <button className="btn primary" onClick={onConfirm} disabled={busy || asset.status === "ready"}>
              {asset.status === "ready" ? "✓ 已就绪" : "确认打标完成 → 就绪"}
            </button>
          </div>
        </div>
      </div>

      {/* ---------------- 批量打标 ---------------- */}
      <div className="card" style={{ marginTop: 16 }}>
        <div className="section-title" style={{ marginTop: 0 }}>批量打标（P0）</div>
        <div className="batch-bar" style={{ marginBottom: 0 }}>
          <span className="tip">当前素材 ID: {asset.id}，先勾选素材 ID（逗号分隔）：</span>
          <input type="text" placeholder="如 6,7,8" value={batchIds.join(",")}
            onChange={(e) => setBatchIds(e.target.value.split(",").map((s) => parseInt(s.trim())).filter((n) => !isNaN(n)))} />
          <button className="btn sm" onClick={() => onBatchApply("D", "口播讲解")}>批量打D层：口播讲解</button>
          <button className="btn sm" onClick={() => onBatchApply("D", "搭配展示")}>批量打D层：搭配展示</button>
          <button className="btn sm" onClick={() => onBatchApply("E", "A级")}>批量打E层：A级</button>
        </div>
      </div>
    </div>
  );
}
