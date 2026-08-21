import { useCallback, useEffect, useState } from "react";
import { composeVideo, genDraft, listTemplates, listVideoOuts } from "../api";
import type { DegradeReport, TemplateItem, VideoOut } from "../api";

export default function EditingCenter() {
  const [templates, setTemplates] = useState<TemplateItem[]>([]);
  const [selected, setSelected] = useState<number | null>(null);
  const [outs, setOuts] = useState<VideoOut[]>([]);
  const [busy, setBusy] = useState(false);
  const [toast, setToast] = useState<{ msg: string; kind: "ok" | "err" } | null>(null);
  const [result, setResult] = useState<{ path: string; duration: number; segments: { segment: string; duration: number }[]; degrade_report?: DegradeReport | null } | null>(null);
  const [addSubtitle, setAddSubtitle] = useState(true);
  const [beatSync, setBeatSync] = useState(true);
  const [reportFor, setReportFor] = useState<{ id: number; report: DegradeReport | null } | null>(null);

  const load = useCallback(async () => {
    const [t, o] = await Promise.all([listTemplates(), listVideoOuts()]);
    // G-10：实验/定型模板可直接成片（PRD E5 低置信参与）
    const usable = t.data.items.filter((x) => x.status === "定型" || x.status === "实验");
    setTemplates(usable);
    setOuts(o.data.items);
    if (usable.length > 0 && selected === null) {
      setSelected(usable[0].id);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => { load().catch(() => {}); }, [load]);
  useEffect(() => {
    if (!toast) return;
    const t = setTimeout(() => setToast(null), 4000);
    return () => clearTimeout(t);
  }, [toast]);

  const onCompose = async () => {
    if (!selected) { setToast({ msg: "请先选择模板", kind: "err" }); return; }
    setBusy(true);
    try {
      const r = await composeVideo(selected, addSubtitle, beatSync);
      setResult({ path: r.data.path, duration: r.data.duration, segments: r.data.segments, degrade_report: r.data.degrade_report ?? null });
      const miss = r.data.degrade_report?.missing_segments?.length ?? 0;
      setToast({ msg: `成片完成：${r.data.duration}s，共 ${r.data.segments.length} 段` + (miss ? `（缺 ${miss} 段，见报告）` : ""), kind: miss ? "err" : "ok" });
      await load();
    } catch (e) {
      setToast({ msg: `成片失败: ${(e as Error).message}`, kind: "err" });
    } finally {
      setBusy(false);
    }
  };

  const onDraft = async (id: number) => {
    setBusy(true);
    try {
      const r = await genDraft(id);
      setToast({ msg: `剪映草稿已生成：${r.data.draft_dir}`, kind: "ok" });
    } catch (e) {
      setToast({ msg: `草稿生成失败: ${(e as Error).message}`, kind: "err" });
    } finally {
      setBusy(false);
    }
  };

  const fileName = (p: string | null) => (p ? p.split(/[\\/]/).pop() : "");

  const RenderReport = ({ report }: { report: DegradeReport | null }) => {
    if (!report) return <div className="empty">该成片无降级报告</div>;
    const miss = report.missing_segments || [];
    const deg = report.degraded || [];
    const sug = report.suggestions || [];
    return (
      <div style={{ fontSize: 13 }}>
        <div style={{ marginBottom: 8 }}>
          用了 <b>{report.used_segments}</b> / {report.total_segments} 段
          {miss.length > 0 && <span style={{ color: "var(--bad)" }}> · 缺 {miss.length} 段</span>}
          {deg.length > 0 && <span style={{ color: "var(--text-dim)" }}> · {deg.length} 段被压缩</span>}
        </div>
        {miss.map((m, i) => (
          <div key={`m${i}`} className="hint-item">
            <span className="str" style={{ color: "var(--bad)" }}>缺</span>
            <b>{m.segment}</b>
            <span style={{ color: "var(--text-dim)" }}>{m.reason}</span>
          </div>
        ))}
        {deg.map((d, i) => (
          <div key={`d${i}`} className="hint-item">
            <span className="str">压缩</span>
            <b>{d.segment}</b>
            <span style={{ color: "var(--text-dim)" }}>{d.reason}</span>
          </div>
        ))}
        {sug.length > 0 && (
          <div className="progress-text" style={{ marginTop: 8 }}>💡 {sug.join("；")}</div>
        )}
      </div>
    );
  };

  return (
    <div>
      {toast && <div className={`toast ${toast.kind}`}>{toast.msg}</div>}
      <h2 style={{ marginBottom: 14 }}>智能成片（环节③）</h2>

      {/* 成片控制 */}
      <div className="card" style={{ marginBottom: 16 }}>
        <div className="section-title" style={{ marginTop: 0 }}>按模板生成成片</div>
        <div className="toolbar">
          <select value={selected ?? ""} onChange={(e) => setSelected(Number(e.target.value))}
            style={{ padding: "7px 10px", borderRadius: 8, border: "1px solid var(--border)", background: "var(--panel)", color: "var(--text)" }}>
            {templates.length === 0 && <option value="">暂无可用模板（需聚合生成并定型/实验）</option>}
            {templates.map((t) => (
              <option key={t.id} value={t.id}>
                {t.name}（{t.status} · 置信 {(t.confidence * 100).toFixed(0)}% · {t.sample_count} 样本）
              </option>
            ))}
          </select>
          <label style={{ display: "flex", alignItems: "center", gap: 6, fontSize: 13, color: "var(--text-dim)" }}>
            <input type="checkbox" checked={addSubtitle} onChange={(e) => setAddSubtitle(e.target.checked)} />
            口播字幕
          </label>
          <label style={{ display: "flex", alignItems: "center", gap: 6, fontSize: 13, color: "var(--text-dim)" }}>
            <input type="checkbox" checked={beatSync} onChange={(e) => setBeatSync(e.target.checked)} />
            节拍卡点
          </label>
          <button className="btn primary" onClick={onCompose} disabled={busy || selected === null}>
            {busy ? "🎬 合成中（转码/拼接/字幕）…" : "🎬 生成成片"}
          </button>
          <span className="progress-text">
            知识加权选材：素材偏好 + 模板分（数据回流经验）· E层质量加权 · 10% 探索
          </span>
        </div>
      </div>

      {/* 成片预览 */}
      {result && (
        <div className="card" style={{ marginBottom: 16 }}>
          <div className="section-title" style={{ marginTop: 0 }}>最新成片（{result.duration}s）</div>
          <div style={{ display: "grid", gridTemplateColumns: "300px 1fr", gap: 16 }}>
            <video src={`/outs/${fileName(result.path)}`} controls style={{ width: "100%", borderRadius: 8, background: "#000" }} />
            <div>
              {result.segments.map((s, i) => (
                <div key={i} className="hint-item">
                  <span className="str">{s.duration}s</span>
                  <b>{s.segment}</b>
                  <span style={{ color: "var(--text-dim)" }}>段 {i + 1}</span>
                </div>
              ))}
              {result.degrade_report && (result.degrade_report.missing_segments?.length > 0 || result.degrade_report.degraded?.length > 0) && (
                <div style={{ marginTop: 10, padding: 10, background: "var(--panel-2)", borderRadius: 8, border: "1px solid var(--border)" }}>
                  <div className="section-title" style={{ marginTop: 0, fontSize: 12 }}>成片报告（PRD C3）</div>
                  <RenderReport report={result.degrade_report} />
                </div>
              )}
              <div className="progress-text" style={{ marginTop: 10 }}>
                💡 可到剪映/本地播放器打开微调；后续 M2 支持发布回流
              </div>
            </div>
          </div>
        </div>
      )}

      {/* 成片历史 */}
      <div className="section-title">成片历史</div>
      {outs.length === 0 ? (
        <div className="empty">暂无成片记录</div>
      ) : (
        <div className="card" style={{ padding: 0, overflow: "hidden" }}>
          <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 13 }}>
            <thead>
              <tr style={{ background: "var(--panel-2)", color: "var(--text-dim)" }}>
                <th style={{ padding: 8, textAlign: "left" }}>#</th>
                <th style={{ padding: 8, textAlign: "left" }}>成片</th>
                <th style={{ padding: 8 }}>状态</th>
                <th style={{ padding: 8 }}>素材数</th>
                <th style={{ padding: 8 }}>时间</th>
                <th style={{ padding: 8 }}>操作</th>
              </tr>
            </thead>
            <tbody>
              {outs.map((o) => (
                <tr key={o.id} style={{ borderTop: "1px solid var(--border)" }}>
                  <td style={{ padding: 8 }}>{o.id}</td>
                  <td style={{ padding: 8 }}>{fileName(o.file_path) || "-"}</td>
                  <td style={{ padding: 8 }}>
                    <span className={`badge ${o.status === "待微调" ? "st-pending" : ""}`}>{o.status}</span>
                  </td>
                  <td style={{ padding: 8, textAlign: "center" }}>{o.asset_ids?.length ?? 0}</td>
                  <td style={{ padding: 8 }}>{o.created_at}</td>
                  <td style={{ padding: 8, textAlign: "center" }}>
                    {o.file_path && (
                      <button className="btn sm" onClick={() => setResult({
                        path: o.file_path!, duration: 0,
                        // R6-2：segments 为空时才退化到「素材N」占位（?? 链空数组为 truthy 会吞 fallback）
                        segments: (o.segments?.length
                          ? o.segments.map((s) => ({ segment: s.segment, duration: s.duration }))
                          : (o.asset_ids?.map((_, i) => ({ segment: `素材${i + 1}`, duration: 0 })) ?? [])),
                        degrade_report: o.degrade_report ?? null,
                      })}>预览</button>
                    )}{" "}
                    <button className="btn sm" onClick={() => setReportFor({ id: o.id, report: o.degrade_report ?? null })}>
                      📋 报告
                    </button>{" "}
                    <button className="btn sm" disabled={busy} onClick={() => onDraft(o.id)}>
                      ✂️ 剪映草稿
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {/* 降级报告弹层 */}
      {reportFor && (
        <div style={{ position: "fixed", inset: 0, background: "rgba(0,0,0,0.55)", display: "flex", alignItems: "center", justifyContent: "center", zIndex: 99 }} onClick={() => setReportFor(null)}>
          <div className="card" style={{ width: 480, maxWidth: "92vw" }} onClick={(e) => e.stopPropagation()}>
            <div className="section-title" style={{ marginTop: 0 }}>成片 #{reportFor.id} 报告</div>
            <RenderReport report={reportFor.report} />
            <div style={{ marginTop: 14, textAlign: "right" }}>
              <button className="btn sm" onClick={() => setReportFor(null)}>关闭</button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
