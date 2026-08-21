import { useCallback, useEffect, useRef, useState } from "react";
import {
  aggregateViral, breakdownAll, editTemplate, importViralFiles, importViralUrl,
  listTemplates, listViral, runViralBreakdown, setTemplateStatus,
} from "../api";
import type { TemplateItem, ViralVideo } from "../api";

export default function ViralCenter() {
  const [tab, setTab] = useState<"viral" | "templates">("viral");
  return (
    <div>
      <h2 style={{ marginBottom: 14 }}>爆款解析（环节②）</h2>
      <div style={{ display: "flex", gap: 8, marginBottom: 14 }}>
        <button className={`btn ${tab === "viral" ? "primary" : ""}`} onClick={() => setTab("viral")}>📈 爆款库</button>
        <button className={`btn ${tab === "templates" ? "primary" : ""}`} onClick={() => setTab("templates")}>🧬 模板候选</button>
      </div>
      {tab === "viral" ? <ViralList /> : <TemplateList />}
    </div>
  );
}

/* ---------------- 爆款库 ---------------- */
function ViralList() {
  const [items, setItems] = useState<ViralVideo[]>([]);
  const [toast, setToast] = useState<{ msg: string; kind: "ok" | "err" } | null>(null);
  const [busy, setBusy] = useState(false);
  const [detail, setDetail] = useState<ViralVideo | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);
  const [url, setUrl] = useState("");

  const load = useCallback(async () => {
    const r = await listViral();
    setItems(r.data.items);
  }, []);

  useEffect(() => { load().catch(() => {}); }, [load]);
  useEffect(() => {
    if (!toast) return;
    const t = setTimeout(() => setToast(null), 3500);
    return () => clearTimeout(t);
  }, [toast]);

  const notify = (msg: string, kind: "ok" | "err" = "ok") => setToast({ msg, kind });

  const onUpload = async (files: FileList | null) => {
    if (!files || files.length === 0) return;
    setBusy(true);
    try {
      const r = await importViralFiles(Array.from(files));
      notify(`导入 ${r.data.created.length} 条爆款`);
      await load();
    } catch (e) {
      notify(`导入失败: ${(e as Error).message}`, "err");
    } finally {
      setBusy(false);
      if (fileRef.current) fileRef.current.value = "";
    }
  };

  const onImportUrl = async () => {
    if (!url.trim()) return;
    setBusy(true);
    try {
      const r = await importViralUrl(url.trim());
      notify(`链接导入成功：${r.data.title}（${r.data.duration.toFixed(1)}s）`);
      setUrl("");
      await load();
    } catch (e) {
      notify(`链接导入失败: ${(e as Error).message}`, "err");
    } finally {
      setBusy(false);
    }
  };

  const onBreakdown = async (id: number) => {
    setBusy(true);
    try {
      const r = await runViralBreakdown(id);
      setDetail(r.data);
      await load();
      notify("拆解完成");
    } catch (e) {
      notify(`拆解失败: ${(e as Error).message}`, "err");
    } finally {
      setBusy(false);
    }
  };

  const onBreakdownAll = async () => {
    setBusy(true);
    try {
      const r = await breakdownAll((t) => {
        notify(`批量拆解中 ${t.message}（${t.progress}%）`);
      });
      notify(`批量拆解：成功 ${r.data.success} 条`);
      await load();
    } catch (e) {
      notify(`批量拆解失败: ${(e as Error).message}`, "err");
    } finally {
      setBusy(false);
    }
  };

  const onAggregate = async () => {
    setBusy(true);
    try {
      const r = await aggregateViral();
      const res = r.data.result as Record<string, unknown>;
      notify(
        `${r.data.mode === "template" ? "生成模板候选" : "结构观察"}：样本 ${r.data.sample_count} 条` +
        (res.note ? ` — ${String(res.note).slice(0, 60)}` : ""),
      );
    } catch (e) {
      notify(`聚合失败: ${(e as Error).message}`, "err");
    } finally {
      setBusy(false);
    }
  };

  const statusBadge = (s: string) => (
    <span className={`badge ${s === "已拆解" ? "checked" : s === "拆解失败" ? "rejected" : ""}`}>{s}</span>
  );

  return (
    <div>
      {toast && <div className={`toast ${toast.kind}`}>{toast.msg}</div>}

      <div className="toolbar">
        <button className="btn primary" onClick={() => fileRef.current?.click()} disabled={busy}>
          ⬆ 导入爆款视频
        </button>
        <input ref={fileRef} type="file" accept="video/*" multiple hidden onChange={(e) => onUpload(e.target.files)} />
        <input type="text" placeholder="粘贴抖音分享链接（可选）" value={url}
          onChange={(e) => setUrl(e.target.value)} style={{ width: 300 }} />
        <button className="btn" onClick={onImportUrl} disabled={busy || !url.trim()}>链接导入</button>
        <button className="btn" onClick={onBreakdownAll} disabled={busy}>⚡ 批量拆解待拆解</button>
        <button className="btn" onClick={onAggregate} disabled={busy}>🧬 聚合生成模板</button>
        <span className="progress-text">共 {items.length} 条</span>
      </div>

      <div className="card" style={{ padding: 0, overflow: "hidden" }}>
        <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 13 }}>
          <thead>
            <tr style={{ background: "var(--panel-2)", color: "var(--text-dim)" }}>
              <th style={{ padding: 8, textAlign: "left" }}>#</th>
              <th style={{ padding: 8, textAlign: "left" }}>标题/来源</th>
              <th style={{ padding: 8 }}>时长</th>
              <th style={{ padding: 8 }}>状态</th>
              <th style={{ padding: 8 }}>互动(赞/评/转)</th>
              <th style={{ padding: 8 }}>操作</th>
            </tr>
          </thead>
          <tbody>
            {items.map((v) => (
              <tr key={v.id} style={{ borderTop: "1px solid var(--border)" }}>
                <td style={{ padding: 8 }}>{v.id}</td>
                <td style={{ padding: 8 }}>
                  <div>{v.title}</div>
                  <div style={{ fontSize: 11, color: "var(--text-dim)", maxWidth: 380, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                    {v.source_url}
                  </div>
                </td>
                <td style={{ padding: 8, textAlign: "center" }}>{v.duration.toFixed(1)}s</td>
                <td style={{ padding: 8, textAlign: "center" }}>{statusBadge(v.parse_status)}</td>
                <td style={{ padding: 8, textAlign: "center" }}>
                  {v.likes === null && v.comments === null && v.shares === null
                    ? <span style={{ color: "var(--text-dim)" }}>未采集</span>
                    : `${v.likes ?? "-"} / ${v.comments ?? "-"} / ${v.shares ?? "-"}`}
                </td>
                <td style={{ padding: 8, textAlign: "center" }}>
                  <button className="btn sm" disabled={busy || v.parse_status === "已拆解"}
                    onClick={() => onBreakdown(v.id)}>
                    拆解
                  </button>
                  {" "}
                  <button className="btn sm" onClick={() => setDetail(v)}>查看</button>
                </td>
              </tr>
            ))}
            {items.length === 0 && (
              <tr><td colSpan={6} className="empty" style={{ padding: 30 }}>暂无爆款，先导入（本地文件或抖音链接）</td></tr>
            )}
          </tbody>
        </table>
      </div>

      {/* 拆解详情抽屉 */}
      {detail && (
        <div className="card" style={{ marginTop: 16, position: "relative" }}>
          <button className="btn sm" style={{ position: "absolute", right: 12, top: 12 }} onClick={() => setDetail(null)}>✕ 关闭</button>
          <h3 style={{ marginBottom: 10 }}>拆解详情 · {detail.title}</h3>
          {detail.breakdown ? (
            <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 14 }}>
              <div>
                <div className="section-title">类型</div>
                <div className="suggest-item">
                  <b>{String(detail.breakdown.video_type ?? "-")}</b>
                  <div style={{ color: "var(--text-dim)", fontSize: 12, marginTop: 4 }}>
                    {String(detail.breakdown.type_reason ?? "")}
                  </div>
                </div>
                <div className="section-title">钩子</div>
                <div className="suggest-item">
                  {String((detail.breakdown.hook as { type?: string } | undefined)?.type ?? "")} ·{" "}
                  {String((detail.breakdown.hook as { text?: string } | undefined)?.text ?? "")}
                  <div style={{ color: "var(--text-dim)", fontSize: 12, marginTop: 4 }}>
                    时长：{String((detail.breakdown.hook as { duration?: string } | undefined)?.duration ?? "")}
                  </div>
                </div>
                <div className="section-title">核心要素（必须复刻）</div>
                {(detail.breakdown.core_elements as string[] | undefined)?.map((c, i) => (
                  <span key={i} className="badge" style={{ borderColor: "var(--good)", color: "var(--good)" }}>{c}</span>
                ))}
                <div className="section-title">装饰要素（可替换）</div>
                {(detail.breakdown.decorative_elements as string[] | undefined)?.map((c, i) => (
                  <span key={i} className="badge">{c}</span>
                ))}
              </div>
              <div>
                <div className="section-title">时间轴</div>
                {(detail.breakdown.timeline as { start: string; segment: string; content: string }[] | undefined)?.map((t, i) => (
                  <div key={i} className="hint-item">
                    <span className="str">{t.start}</span>
                    <b>{t.segment}</b>
                    <span style={{ color: "var(--text-dim)" }}>{t.content}</span>
                  </div>
                ))}
                <div className="section-title">可复制总结</div>
                <div className="suggest-item">{String(detail.breakdown.replicable_summary ?? "")}</div>
              </div>
            </div>
          ) : (
            <div className="empty" style={{ padding: 24 }}>尚未拆解 {detail.parse_status === "拆解失败" && "（上次拆解失败）"}</div>
          )}
        </div>
      )}
    </div>
  );
}

/* ---------------- 模板候选 ---------------- */
function TemplateList() {
  const [items, setItems] = useState<TemplateItem[]>([]);
  const [toast, setToast] = useState<{ msg: string; kind: "ok" | "err" } | null>(null);
  const [busy, setBusy] = useState(false);
  const [detail, setDetail] = useState<TemplateItem | null>(null);
  // G-6：模板人工编辑（校准而非发明）
  const [editFor, setEditFor] = useState<TemplateItem | null>(null);
  const [editForm, setEditForm] = useState({ name: "", target_duration: "", structure: "", params: "" });

  const load = useCallback(async () => {
    const r = await listTemplates();
    setItems(r.data.items);
  }, []);

  useEffect(() => { load().catch(() => {}); }, [load]);
  useEffect(() => {
    if (!toast) return;
    const t = setTimeout(() => setToast(null), 3500);
    return () => clearTimeout(t);
  }, [toast]);

  const onStatus = async (t: TemplateItem, status: string) => {
    setBusy(true);
    try {
      await setTemplateStatus(t.id, status);
      await load();
      setToast({ msg: `模板「${t.name}」→ ${status}`, kind: "ok" });
    } catch (e) {
      setToast({ msg: `操作失败: ${(e as Error).message}`, kind: "err" });
    } finally {
      setBusy(false);
    }
  };

  const openEdit = (t: TemplateItem) => {
    setEditFor(t);
    setEditForm({
      name: t.name,
      target_duration: String(t.target_duration || ""),
      structure: JSON.stringify(t.structure ?? [], null, 1),
      params: JSON.stringify(t.params ?? {}, null, 1),
    });
  };

  const saveEdit = async () => {
    if (!editFor) return;
    setBusy(true);
    try {
      const payload: Record<string, unknown> = { name: editForm.name.trim() };
      const dur = Number(editForm.target_duration);
      if (!Number.isNaN(dur) && dur > 0) payload.target_duration = dur;
      try {
        payload.structure = JSON.parse(editForm.structure || "[]");
      } catch {
        throw new Error("结构 JSON 格式错误");
      }
      try {
        payload.params = JSON.parse(editForm.params || "{}");
      } catch {
        throw new Error("参数 JSON 格式错误");
      }
      await editTemplate(editFor.id, payload);
      setEditFor(null);
      await load();
      setToast({ msg: `模板「${editForm.name}」已更新`, kind: "ok" });
    } catch (e) {
      setToast({ msg: `保存失败: ${(e as Error).message}`, kind: "err" });
    } finally {
      setBusy(false);
    }
  };

  const statusCls = (s: string) => ({
    候选: "", 实验: "st-pending", 定型: "st-ready", 淘汰: "rejected",
  }[s] || "");

  return (
    <div>
      {toast && <div className={`toast ${toast.kind}`}>{toast.msg}</div>}
      {items.length === 0 ? (
        <div className="empty">暂无模板候选。先在【爆款库】导入 ≥10 条爆款并拆解，再点击「聚合生成模板」</div>
      ) : (
        items.map((t) => (
          <div key={t.id} className="card" style={{ marginBottom: 12 }}>
            <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
              <b>{t.name}</b>
              <span className="badge">{t.category || "男士配饰"}</span>
              <span className={`badge ${statusCls(t.status)}`}>{t.status}</span>
              <span className="badge" style={{ borderColor: "var(--accent)", color: "var(--accent)" }}>
                置信度 {(t.confidence * 100).toFixed(0)}%
              </span>
              <span className="badge">样本 {t.sample_count} 条</span>
              <span className="badge">{t.aspect_ratio} · {t.target_duration}s</span>
              <div style={{ marginLeft: "auto", display: "flex", gap: 6 }}>
                <button className="btn sm" onClick={() => setDetail(t)}>详情</button>
                <button className="btn sm" onClick={() => openEdit(t)} disabled={busy}>✏️ 编辑</button>
                <button className="btn sm" onClick={() => onStatus(t, "实验")} disabled={busy}>▶ 进入实验</button>
                <button className="btn sm" onClick={() => onStatus(t, "定型")} disabled={busy}>✅ 定型</button>
                <button className="btn sm" onClick={() => onStatus(t, "淘汰")} disabled={busy}>🗑 淘汰</button>
              </div>
            </div>
            {detail?.id === t.id && (
              <div style={{ marginTop: 12, borderTop: "1px solid var(--border)", paddingTop: 10 }}>
                <div className="section-title">结构骨架（段落时间轴）</div>
                {(t.structure || []).map((s, i) => (
                  <div key={i} className="hint-item">
                    <span className="str">{s.start}</span>
                    <b>{s.segment}</b>
                    <span style={{ color: "var(--text-dim)" }}>{s.content}</span>
                  </div>
                ))}
                {t.params && (
                  <>
                    <div className="section-title">形式参数</div>
                    <pre style={{ fontSize: 12, color: "var(--text-dim)", whiteSpace: "pre-wrap", background: "var(--panel-2)", padding: 10, borderRadius: 8 }}>
                      {JSON.stringify(t.params, null, 2)}
                    </pre>
                  </>
                )}
              </div>
            )}
          </div>
        ))
      )}

      {/* G-6 模板编辑弹层 */}
      {editFor && (
        <div style={{ position: "fixed", inset: 0, background: "rgba(0,0,0,0.55)", display: "flex", alignItems: "center", justifyContent: "center", zIndex: 99 }} onClick={() => setEditFor(null)}>
          <div className="card" style={{ width: 560, maxWidth: "94vw" }} onClick={(e) => e.stopPropagation()}>
            <div className="section-title" style={{ marginTop: 0 }}>编辑模板 #{editFor.id}（人工校准）</div>
            <div style={{ display: "grid", gap: 10 }}>
              <label style={{ fontSize: 12, color: "var(--text-dim)" }}>
                名称
                <input type="text" value={editForm.name} onChange={(e) => setEditForm({ ...editForm, name: e.target.value })}
                  style={{ width: "100%", marginTop: 4 }} />
              </label>
              <label style={{ fontSize: 12, color: "var(--text-dim)" }}>
                目标时长（秒）
                <input type="number" value={editForm.target_duration} onChange={(e) => setEditForm({ ...editForm, target_duration: e.target.value })}
                  style={{ width: 120, marginTop: 4 }} />
              </label>
              <label style={{ fontSize: 12, color: "var(--text-dim)" }}>
                结构骨架 JSON（[{`{"start":"0-3s","segment":"钩子","content":"..."}`}, ...]）
                <textarea rows={6} value={editForm.structure} onChange={(e) => setEditForm({ ...editForm, structure: e.target.value })}
                  style={{ width: "100%", marginTop: 4, fontFamily: "monospace", fontSize: 12 }} />
              </label>
              <label style={{ fontSize: 12, color: "var(--text-dim)" }}>
                形式参数 JSON（form/字幕/节奏等）
                <textarea rows={4} value={editForm.params} onChange={(e) => setEditForm({ ...editForm, params: e.target.value })}
                  style={{ width: "100%", marginTop: 4, fontFamily: "monospace", fontSize: 12 }} />
              </label>
            </div>
            <div style={{ marginTop: 14, display: "flex", justifyContent: "flex-end", gap: 8 }}>
              <button className="btn sm" onClick={() => setEditFor(null)}>取消</button>
              <button className="btn primary sm" onClick={saveEdit} disabled={busy}>保存</button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
