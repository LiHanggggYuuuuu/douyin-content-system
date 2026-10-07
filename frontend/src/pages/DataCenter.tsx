import { useCallback, useEffect, useRef, useState } from "react";
import {
  addMetrics, getOverviewStats, importMetricsCsv, listAnalyses, listDecisionParams,
  listKnowledge, listMetrics, listPublications, listVideoOuts, markPublished,
  runAttribution, setKnowledgeStatus,
} from "../api";
import type { AnalysisItem, KnowledgeItem, OverviewStats, PublicationRow } from "../api";

export default function DataCenter() {
  const [tab, setTab] = useState<"publish" | "analyze" | "knowledge">("publish");
  const [overview, setOverview] = useState<OverviewStats | null>(null);

  const loadOverview = useCallback(async () => {
    try {
      const r = await getOverviewStats();
      setOverview(r.data);
    } catch { /* 无数据时忽略 */ }
  }, []);

  useEffect(() => { loadOverview(); }, [loadOverview]);

  return (
    <div>
      <h2 style={{ marginBottom: 14 }}>数据回流 · 归因 · 知识（环节④⑤⑥）</h2>

      {/* G-3：北极星辅助指标（PRD 2.2） */}
      <OverviewBar stats={overview} />

      <div style={{ display: "flex", gap: 8, marginBottom: 14 }}>
        <button className={`btn ${tab === "publish" ? "primary" : ""}`} onClick={() => setTab("publish")}>📤 发布与数据</button>
        <button className={`btn ${tab === "analyze" ? "primary" : ""}`} onClick={() => setTab("analyze")}>🔬 归因分析</button>
        <button className={`btn ${tab === "knowledge" ? "primary" : ""}`} onClick={() => setTab("knowledge")}>🧠 知识库与决策参数</button>
      </div>
      {tab === "publish" ? <PublishTab /> : tab === "analyze" ? <AnalyzeTab onRefresh={loadOverview} /> : <KnowledgeTab />}
    </div>
  );
}

/* ---------------- G-3：北极星辅助指标条（PRD 2.2） ---------------- */
function OverviewBar({ stats }: { stats: OverviewStats | null }) {
  if (!stats) return null;
  const pct = (v: number | null) => (v === null ? "-" : `${(v * 100).toFixed(1)}%`);
  const tplMed = stats.median_play_template, nonMed = stats.median_play_non_template;
  const cmp = tplMed !== null && nonMed !== null
    ? (tplMed >= nonMed
        ? `模板中位播放 ${tplMed.toLocaleString()} vs 非模板 ${nonMed.toLocaleString()}（模板更优）`
        : `模板中位播放 ${tplMed.toLocaleString()} vs 非模板 ${nonMed.toLocaleString()}（非模板更优，建议检查模板选材）`)
    : "";
  return (
    <div className="card" style={{ marginBottom: 14 }}>
      <div className="section-title" style={{ marginTop: 0 }}>北极星辅助指标（PRD 2.2）</div>
      <div style={{ display: "flex", gap: 24, flexWrap: "wrap" }}>
        <div>
          <div style={{ fontSize: 22, fontWeight: 700, color: "var(--accent)" }}>{pct(stats.material_reuse_rate)}</div>
          <div style={{ fontSize: 12, color: "var(--text-dim)" }}>素材复用率（{stats.reused_materials}/{stats.used_materials} 素材被 ≥2 条成片使用）</div>
        </div>
        <div>
          <div style={{ fontSize: 22, fontWeight: 700, color: "var(--accent)" }}>{pct(stats.template_usage_rate)}</div>
          <div style={{ fontSize: 12, color: "var(--text-dim)" }}>模板使用率（{stats.template_outs}/{stats.total_outs} 成片）</div>
        </div>
        <div>
          <div style={{ fontSize: 22, fontWeight: 700, color: "var(--accent)" }}>
            {tplMed !== null ? tplMed.toLocaleString() : "-"}
          </div>
          <div style={{ fontSize: 12, color: "var(--text-dim)" }}>模板成片播放中位数{tplMed !== null && nonMed !== null ? ` vs 非模板 ${nonMed.toLocaleString()}` : ""}</div>
        </div>
      </div>
      {cmp && <div style={{ fontSize: 12, color: "var(--text-dim)", marginTop: 6 }}>{cmp}</div>}
    </div>
  );
}

/* ---------------- 发布与数据 ---------------- */
function PublishTab() {
  const [outs, setOuts] = useState<{ id: number; status: string; file_path: string | null; created_at: string | null }[]>([]);
  const [metrics, setMetrics] = useState<{ id: number; video_out_id: number; publication_id: string | null; play: number; like: number; comment: number; share: number; favorite: number; completion_rate: number | null; source: string; is_invested: boolean }[]>([]);
  const [pubs, setPubs] = useState<PublicationRow[]>([]);
  const [toast, setToast] = useState<{ msg: string; kind: "ok" | "err" } | null>(null);
  const [busy, setBusy] = useState(false);
  const [pubPlatform, setPubPlatform] = useState("抖音");
  const [pubTitle, setPubTitle] = useState("");
  const [pubLink, setPubLink] = useState("");
  // P6.7（T26）：账号 + 平台视频ID 是发布三元组的一部分，缺一后端直接 400。
  const [pubAccount, setPubAccount] = useState("");
  const [pubVideoId, setPubVideoId] = useState("");
  const csvRef = useRef<HTMLInputElement>(null);
  const [form, setForm] = useState({
    video_out_id: 0, play: "", like: "", comment: "", share: "",
    favorite: "", completion_rate: "", is_invested: false, publication_id: "",
  });

  const load = useCallback(async () => {
    const [o, m, p] = await Promise.all([listVideoOuts(), listMetrics(), listPublications()]);
    setOuts(o.data.items);
    setMetrics(m.data.items);
    setPubs(p.data.items);
  }, []);

  useEffect(() => { load().catch(() => {}); }, [load]);
  useEffect(() => {
    if (!toast) return;
    const t = setTimeout(() => setToast(null), 3500);
    return () => clearTimeout(t);
  }, [toast]);

  const onPublish = async (id: number) => {
    if (!pubAccount.trim() || !pubVideoId.trim()) {
      setToast({ msg: "账号与平台视频ID 必填 —— 发布记录要靠它们才能与平台数据对上", kind: "err" });
      return;
    }
    setBusy(true);
    try {
      const r = await markPublished(id, pubPlatform, pubTitle, pubLink, pubAccount.trim(), pubVideoId.trim());
      setToast({
        msg: `成片 #${id} 已登记发布（${pubPlatform}/${pubAccount}）publication_id=${r.data.publication_id.slice(0, 8)}…`,
        kind: "ok",
      });
      setPubVideoId("");
      await load();
    } catch (e) {
      setToast({ msg: `发布被拒: ${(e as Error).message}`, kind: "err" });
    } finally {
      setBusy(false);
    }
  };

  const onAddMetric = async () => {
    if (!form.video_out_id) {
      setToast({ msg: "请选择成片", kind: "err" });
      return;
    }
    setBusy(true);
    try {
      await addMetrics(form.video_out_id, {
        play: Number(form.play) || 0,
        like: Number(form.like) || 0,
        comment: Number(form.comment) || 0,
        share: Number(form.share) || 0,
        favorite: Number(form.favorite) || 0,
        completion_rate: form.completion_rate === "" ? null : Number(form.completion_rate),
        is_invested: form.is_invested,
        // T26：「指标不混在作品 ID 上」—— 指标要落到**哪一次发布**上。
        publication_id: form.publication_id || null,
      });
      setToast({ msg: `已录入 #${form.video_out_id} 指标`, kind: "ok" });
      setForm({ ...form, play: "", like: "", comment: "", share: "", favorite: "", completion_rate: "" });      await load();
    } catch (e) {
      setToast({ msg: `录入失败: ${(e as Error).message}`, kind: "err" });
    } finally {
      setBusy(false);
    }
  };

  const onCsv = async (files: FileList | null) => {
    if (!files || files.length === 0) return;
    setBusy(true);
    try {
      const r = await importMetricsCsv(files[0]);
      setToast({ msg: `CSV 导入 ${r.data.imported} 条` + (r.data.errors.length ? `，${r.data.errors.length} 条错误` : ""), kind: "ok" });
      await load();
    } catch (e) {
      setToast({ msg: `CSV 导入失败: ${(e as Error).message}`, kind: "err" });
    } finally {
      setBusy(false);
      if (csvRef.current) csvRef.current.value = "";
    }
  };

  const fileName = (p: string | null) => (p ? p.split(/[\\/]/).pop() : "");

  return (
    <div>
      {toast && <div className={`toast ${toast.kind}`}>{toast.msg}</div>}

      <div className="card" style={{ marginBottom: 14 }}>
        <div className="section-title" style={{ marginTop: 0 }}>成片发布记录（手动录入，系统不自动发布）</div>
        <div className="toolbar" style={{ marginBottom: 8, flexWrap: "wrap" }}>
          <input type="text" value={pubPlatform} onChange={(e) => setPubPlatform(e.target.value)} style={{ width: 100 }} />
          <input type="text" placeholder="账号（必填）" value={pubAccount} onChange={(e) => setPubAccount(e.target.value)} style={{ width: 130 }} />
          <input type="text" placeholder="平台视频ID（必填）" value={pubVideoId} onChange={(e) => setPubVideoId(e.target.value)} style={{ width: 150 }} />
          <input type="text" placeholder="发布标题（用于 CSV 标题匹配，可选）" value={pubTitle} onChange={(e) => setPubTitle(e.target.value)} style={{ width: 220 }} />
          <input type="text" placeholder="发布链接（可选）" value={pubLink} onChange={(e) => setPubLink(e.target.value)} style={{ width: 200 }} />
          <button className="btn sm" onClick={() => importMetricsCsvCsv()}>CSV 导入指标</button>
          <input ref={csvRef} type="file" accept=".csv" hidden onChange={(e) => onCsv(e.target.files)} />
        </div>
        <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 13 }}>
          <thead>
            <tr style={{ background: "var(--panel-2)", color: "var(--text-dim)" }}>
              <th style={{ padding: 8, textAlign: "left" }}>#</th>
              <th style={{ padding: 8, textAlign: "left" }}>成片</th>
              <th style={{ padding: 8 }}>状态</th>
              <th style={{ padding: 8 }}>录入</th>
              <th style={{ padding: 8 }}>发布</th>
            </tr>
          </thead>
          <tbody>
            {outs.map((o) => (
              <tr key={o.id} style={{ borderTop: "1px solid var(--border)" }}>
                <td style={{ padding: 8 }}>{o.id}</td>
                <td style={{ padding: 8 }}>{fileName(o.file_path) || "-"}</td>
                <td style={{ padding: 8, textAlign: "center" }}>
                  <span className={`badge ${o.status === "已发布" ? "st-ready" : "st-pending"}`}>{o.status}</span>
                </td>
                <td style={{ padding: 8, textAlign: "center" }}>
                  <button className="btn sm" disabled={busy} onClick={() => setForm({ ...form, video_out_id: o.id })}>录入</button>
                </td>
                <td style={{ padding: 8, textAlign: "center" }}>
                  {o.status !== "已发布" && (
                    <button className="btn sm" disabled={busy} onClick={() => onPublish(o.id)}>标记已发布</button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <div className="card" style={{ marginBottom: 14 }}>
        <div className="section-title" style={{ marginTop: 0 }}>
          发布记录 Publications（同文件多次发布 = 多条，各自 publication_id）
        </div>
        <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 12 }}>
          <thead>
            <tr style={{ background: "var(--panel-2)", color: "var(--text-dim)" }}>
              <th style={{ padding: 6, textAlign: "left" }}>publication_id</th>
              <th style={{ padding: 6 }}>成片</th>
              <th style={{ padding: 6 }}>平台</th>
              <th style={{ padding: 6 }}>账号</th>
              <th style={{ padding: 6 }}>平台视频ID</th>
              <th style={{ padding: 6 }}>绑定文件 hash</th>
              <th style={{ padding: 6 }}>状态</th>
            </tr>
          </thead>
          <tbody>
            {pubs.slice(0, 20).map((p) => (
              <tr key={p.publication_id} style={{ borderTop: "1px solid var(--border)" }}>
                <td style={{ padding: 6, fontFamily: "monospace" }}>{p.publication_id.slice(0, 8)}…</td>
                <td style={{ padding: 6, textAlign: "center" }}>#{p.render_id}</td>
                <td style={{ padding: 6, textAlign: "center" }}>{p.platform}</td>
                <td style={{ padding: 6, textAlign: "center" }}>{p.account_id}</td>
                <td style={{ padding: 6, textAlign: "center" }}>{p.platform_video_id}</td>
                <td style={{ padding: 6, textAlign: "center", fontFamily: "monospace" }}>
                  {p.file_hash ? `${p.file_hash.slice(0, 8)}…` : "-"}
                </td>
                <td style={{ padding: 6, textAlign: "center" }}>{p.status}</td>
              </tr>
            ))}
            {pubs.length === 0 && (
              <tr><td colSpan={7} style={{ padding: 10, color: "var(--text-dim)" }}>
                还没有发布记录 —— 先在上表填「账号 + 平台视频ID」再点「标记已发布」。
              </td></tr>
            )}
          </tbody>
        </table>
      </div>

      <div className="card" style={{ marginBottom: 14 }}>
        <div className="section-title" style={{ marginTop: 0 }}>录入指标（先在上表点「录入」选中成片）</div>
        <div className="toolbar" style={{ flexWrap: "wrap" }}>
          <input type="number" placeholder="播放" value={form.play} onChange={(e) => setForm({ ...form, play: e.target.value })} style={{ width: 90 }} />
          <input type="number" placeholder="点赞" value={form.like} onChange={(e) => setForm({ ...form, like: e.target.value })} style={{ width: 90 }} />
          <input type="number" placeholder="评论" value={form.comment} onChange={(e) => setForm({ ...form, comment: e.target.value })} style={{ width: 90 }} />
          <input type="number" placeholder="分享" value={form.share} onChange={(e) => setForm({ ...form, share: e.target.value })} style={{ width: 90 }} />
          <input type="number" placeholder="收藏" value={form.favorite} onChange={(e) => setForm({ ...form, favorite: e.target.value })} style={{ width: 90 }} />
          <input type="number" step="0.01" placeholder="完播率(0-1)" value={form.completion_rate} onChange={(e) => setForm({ ...form, completion_rate: e.target.value })} style={{ width: 110 }} />
          <label style={{ display: "flex", alignItems: "center", gap: 4, fontSize: 12, color: "var(--text-dim)" }}>
            <input type="checkbox" checked={form.is_invested} onChange={(e) => setForm({ ...form, is_invested: e.target.checked })} />
            投流
          </label>
          <select
            value={form.publication_id}
            onChange={(e) => setForm({ ...form, publication_id: e.target.value })}
            style={{ width: 220, fontSize: 12 }}
            title="这条指标属于哪一次发布（T26：指标不混在作品 ID 上）"
          >
            <option value="">（不指定发布 ⇒ 归作品层面）</option>
            {pubs.filter((p) => p.render_id === form.video_out_id).map((p) => (
              <option key={p.publication_id} value={p.publication_id}>
                {p.publication_id.slice(0, 8)}… {p.account_id}/{p.platform_video_id}
              </option>
            ))}
          </select>
          <button className="btn primary sm" onClick={onAddMetric} disabled={busy || form.video_out_id === 0}>
            保存指标（#{form.video_out_id || "-"}）
          </button>
        </div>
      </div>

      <div className="card" style={{ padding: 0, overflow: "hidden" }}>
        <div className="section-title" style={{ margin: "12px 16px 0" }}>指标明细（metrics 表）</div>
        <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 12 }}>
          <thead>
            <tr style={{ background: "var(--panel-2)", color: "var(--text-dim)" }}>
              <th style={{ padding: 6, textAlign: "left" }}>成片</th>
              <th style={{ padding: 6 }}>发布</th>
              <th style={{ padding: 6 }}>播放</th><th style={{ padding: 6 }}>点赞</th>
              <th style={{ padding: 6 }}>评论</th><th style={{ padding: 6 }}>分享</th>
              <th style={{ padding: 6 }}>收藏</th><th style={{ padding: 6 }}>完播率</th>
              <th style={{ padding: 6 }}>投流</th>
              <th style={{ padding: 6 }}>来源</th>
            </tr>
          </thead>
          <tbody>
            {metrics.slice(0, 20).map((m) => (
              <tr key={m.id} style={{ borderTop: "1px solid var(--border)" }}>
                <td style={{ padding: 6 }}>#{m.video_out_id}</td>
                <td style={{ padding: 6, textAlign: "center", fontFamily: "monospace" }}>
                  {m.publication_id ? `${m.publication_id.slice(0, 8)}…` : "-"}
                </td>
                <td style={{ padding: 6, textAlign: "center" }}>{m.play}</td>
                <td style={{ padding: 6, textAlign: "center" }}>{m.like}</td>
                <td style={{ padding: 6, textAlign: "center" }}>{m.comment}</td>
                <td style={{ padding: 6, textAlign: "center" }}>{m.share}</td>
                <td style={{ padding: 6, textAlign: "center" }}>{m.favorite}</td>
                <td style={{ padding: 6, textAlign: "center" }}>{m.completion_rate ?? "-"}</td>
                <td style={{ padding: 6, textAlign: "center" }}>{m.is_invested ? "是" : "-"}</td>
                <td style={{ padding: 6, textAlign: "center" }}>{m.source}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );

  function importMetricsCsvCsv() { csvRef.current?.click(); }
}

/* ---------------- 归因分析（G-2：四维看板） ---------------- */
interface GroupRow {
  template_id: number;
  n: number;
  excluded: number;
  avg_play: number;
  avg_like: number;
  avg_comment: number;
  avg_share: number;
  like_play_ratio: number;
}
interface MaterialStat { n: number; avg_like_play_ratio: number }
interface TimeStat { bucket: string; n: number; avg_like_play_ratio: number }
interface DiagRow {
  video_out_id: number; template_id: number | null; n: number;
  avg_play: number; like_play_ratio: number; template_avg_ratio: number | null;
  completion_rate: number | null; verdict: string;
}

function AnalyzeTab({ onRefresh }: { onRefresh?: () => void }) {
  const [analyses, setAnalyses] = useState<AnalysisItem[]>([]);
  const [toast, setToast] = useState<{ msg: string; kind: "ok" | "err" } | null>(null);
  const [busy, setBusy] = useState(false);
  const [view, setView] = useState<{
    groups: GroupRow[]; material_tags: Record<string, MaterialStat>;
    time_stats: TimeStat[]; diagnostics: DiagRow[];
    template_scores: Record<string, number>; template_names: Record<string, string>;
    gate_note: string; gated: boolean;
  } | null>(null);

  const load = useCallback(async () => {
    const r = await listAnalyses();
    setAnalyses(r.data.items);
  }, []);

  useEffect(() => { load().catch(() => {}); }, [load]);
  useEffect(() => {
    if (!toast) return;
    const t = setTimeout(() => setToast(null), 4000);
    return () => clearTimeout(t);
  }, [toast]);

  const onRun = async () => {
    setBusy(true);
    try {
      const r = await runAttribution();
      const d = r.data as {
        conclusion: string; confidence: string; knowledge_created: number[];
        groups: GroupRow[]; material_tags: Record<string, MaterialStat>;
        time_stats: TimeStat[]; diagnostics: DiagRow[];
        template_scores: Record<string, number>;
        template_names: Record<string, string>;
        gated: boolean; gate_note: string;
      };
      setView({
        groups: d.groups || [], material_tags: d.material_tags || {},
        time_stats: d.time_stats || [], diagnostics: d.diagnostics || [],
        template_scores: d.template_scores || {},
        template_names: d.template_names || {},
        gate_note: d.gate_note || "",
        gated: !!d.gated,
      });
      setToast({ msg: `归因完成（置信 ${d.confidence}），知识条目 ${d.knowledge_created?.length ?? 0} 条`, kind: "ok" });
      await load();
      onRefresh?.();
    } catch (e) {
      setToast({ msg: `归因失败: ${(e as Error).message}`, kind: "err" });
    } finally {
      setBusy(false);
    }
  };

  const materialSorted = Object.entries(view?.material_tags || {})
    .sort((a, b) => b[1].avg_like_play_ratio - a[1].avg_like_play_ratio);

  return (
    <div>
      {toast && <div className={`toast ${toast.kind}`}>{toast.msg}</div>}
      <div className="card" style={{ marginBottom: 14 }}>
        <div className="section-title" style={{ marginTop: 0 }}>触发归因分析</div>
        <p style={{ fontSize: 12, color: "var(--text-dim)", marginBottom: 10 }}>
          对已发布成片的指标做模板对比（DeepSeek），结论沉淀为知识 + 更新模板决策参数。
          防自催眠：每组样本 ≥5 条才出高置信结论；相关性非因果。
        </p>
        <button className="btn primary" onClick={onRun} disabled={busy}>
          {busy ? "🔬 分析中…" : "🔬 运行归因分析"}
        </button>
        {view?.gated && view.gate_note && (
          <div className="progress-text" style={{ marginTop: 8 }}>⚠️ {view.gate_note}</div>
        )}
      </div>

      {/* G-2 四维看板 */}
      {view && (
        <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12, marginBottom: 14 }}>
          {/* 维度1：模板对比 */}
          <div className="card">
            <div className="section-title" style={{ marginTop: 0 }}>① 模板对比（{view.groups.length} 组）</div>
            {view.groups.length === 0 ? <div className="empty">暂无分组数据</div> : (
              <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 12 }}>
                <thead>
                  <tr style={{ color: "var(--text-dim)", textAlign: "left" }}>
                    <th style={{ padding: 4 }}>模板</th><th style={{ padding: 4 }}>N</th>
                    <th style={{ padding: 4 }}>赞播比</th><th style={{ padding: 4 }}>均播放</th>
                  </tr>
                </thead>
                <tbody>
                  {view.groups.map((g) => (
                    <tr key={g.template_id} style={{ borderTop: "1px solid var(--border)" }}>
                      <td style={{ padding: 4 }}>{view.template_names[String(g.template_id)] ?? `模板#${g.template_id}`}</td>
                      <td style={{ padding: 4 }}>{g.n}{g.excluded ? `（剔${g.excluded}投流）` : ""}</td>
                      <td style={{ padding: 4 }}>{(g.like_play_ratio * 100).toFixed(2)}%</td>
                      <td style={{ padding: 4 }}>{g.avg_play.toLocaleString()}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>

          {/* 维度2：素材标签排序 */}
          <div className="card">
            <div className="section-title" style={{ marginTop: 0 }}>② 素材标签表现（按赞播比）</div>
            {materialSorted.length === 0 ? <div className="empty">暂无素材标签数据</div> : (
              materialSorted.map(([tag, s]) => (
                <div key={tag} className="hint-item">
                  <span className="str">{(s.avg_like_play_ratio * 100).toFixed(2)}%</span>
                  <b>{tag}</b>
                  <span style={{ color: "var(--text-dim)" }}>N={s.n}</span>
                </div>
              ))
            )}
          </div>

          {/* 维度3：发布时段 */}
          <div className="card">
            <div className="section-title" style={{ marginTop: 0 }}>③ 发布时段（N≥20 才沉淀）</div>
            {view.time_stats.length === 0 ? <div className="empty">暂无时段数据（需已发布成片且指标含播放）</div> : (
              view.time_stats.map((t) => (
                <div key={t.bucket} className="hint-item">
                  <span className="str">{(t.avg_like_play_ratio * 100).toFixed(2)}%</span>
                  <b>{t.bucket}</b>
                  <span style={{ color: "var(--text-dim)" }}>N={t.n}</span>
                </div>
              ))
            )}
          </div>

          {/* 维度4：单视频诊断 */}
          <div className="card">
            <div className="section-title" style={{ marginTop: 0 }}>④ 单视频诊断</div>
            {view.diagnostics.length === 0 ? <div className="empty">暂无单视频诊断</div> : (
              <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 12 }}>
                <thead>
                  <tr style={{ color: "var(--text-dim)", textAlign: "left" }}>
                    <th style={{ padding: 4 }}>成片</th><th style={{ padding: 4 }}>赞播比</th>
                    <th style={{ padding: 4 }}>完播</th><th style={{ padding: 4 }}>判定</th>
                  </tr>
                </thead>
                <tbody>
                  {view.diagnostics.map((d) => (
                    <tr key={d.video_out_id} style={{ borderTop: "1px solid var(--border)" }}>
                      <td style={{ padding: 4 }}>#{d.video_out_id}</td>
                      <td style={{ padding: 4 }}>{(d.like_play_ratio * 100).toFixed(2)}%</td>
                      <td style={{ padding: 4 }}>{d.completion_rate !== null ? `${(d.completion_rate * 100).toFixed(1)}%` : "-"}</td>
                      <td style={{ padding: 4 }}>{d.verdict}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        </div>
      )}

      {analyses.length === 0 ? (
        <div className="empty">暂无归因记录</div>
      ) : (
        analyses.map((a) => (
          <div key={a.id} className="card" style={{ marginBottom: 10 }}>
            <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
              <b>归因 #{a.id}</b>
              <span className={`badge ${a.confidence === "高" ? "st-ready" : a.confidence === "中" ? "st-pending" : ""}`}>
                置信 {a.confidence}
              </span>
              <span className="badge">{a.created_at}</span>
            </div>
            <div style={{ marginTop: 8, fontSize: 13 }}>{a.conclusion}</div>
            {(a.caveats || []).map((c, i) => (
              <div key={i} style={{ fontSize: 12, color: "var(--text-dim)", marginTop: 3 }}>⚠️ {c}</div>
            ))}
          </div>
        ))
      )}
    </div>
  );
}

/* ---------------- 知识库与决策参数 ---------------- */
function KnowledgeTab() {
  const [items, setItems] = useState<KnowledgeItem[]>([]);
  const [params, setParams] = useState<{ id: number; param_type: string; scope: Record<string, unknown>; value: number; sample_count: number; locked_by_user: boolean }[]>([]);
  const [toast, setToast] = useState<{ msg: string; kind: "ok" | "err" } | null>(null);

  const load = useCallback(async () => {
    const [k, p] = await Promise.all([listKnowledge(), listDecisionParams()]);
    setItems(k.data.items);
    setParams(p.data.items);
  }, []);

  useEffect(() => { load().catch(() => {}); }, [load]);
  useEffect(() => {
    if (!toast) return;
    const t = setTimeout(() => setToast(null), 3500);
    return () => clearTimeout(t);
  }, [toast]);

  const onStatus = async (id: number, status: string, locked?: boolean) => {
    try {
      await setKnowledgeStatus(id, status, locked);
      setToast({ msg: `知识 #${id} → ${status}${locked !== undefined ? (locked ? "（已锁定）" : "（已解锁）") : ""}`, kind: "ok" });
      await load();
    } catch (e) {
      setToast({ msg: `操作失败: ${(e as Error).message}`, kind: "err" });
    }
  };

  const statusCls = (s: string) => ({ 候选: "", 实验: "st-pending", 定型: "st-ready", 淘汰: "rejected" }[s] || "");

  return (
    <div>
      {toast && <div className={`toast ${toast.kind}`}>{toast.msg}</div>}

      <div className="section-title">知识条目（候选不参与决策，人工确认后定型）</div>
      {items.length === 0 ? (
        <div className="empty">暂无知识，先运行归因分析</div>
      ) : (
        items.map((k) => (
          <div key={k.id} className="card" style={{ marginBottom: 10 }}>
            <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
              <b>{k.kind}</b>
              <span className="badge">{(k.scope as Record<string, string>).good || "-"}</span>
              <span className={`badge ${statusCls(k.status)}`}>{k.status}</span>
              {k.locked_by_user && <span className="badge" style={{ borderColor: "var(--bad)", color: "var(--bad)" }}>🔒 已锁定</span>}
              <div style={{ marginLeft: "auto", display: "flex", gap: 6 }}>
                <button className="btn sm" onClick={() => onStatus(k.id, "定型")}>✅ 定型</button>
                <button className="btn sm" onClick={() => onStatus(k.id, "淘汰")}>🗑 淘汰</button>
                <button className="btn sm" onClick={() => onStatus(k.id, k.status, !k.locked_by_user)}>
                  {k.locked_by_user ? "解锁" : "锁定"}
                </button>
              </div>
            </div>
            <div style={{ marginTop: 8, fontSize: 13 }}>{k.finding}</div>
            <div style={{ fontSize: 12, color: "var(--accent)", marginTop: 4 }}>💡 {k.action_advice}</div>
          </div>
        ))
      )}

      <div className="section-title">决策参数（反馈到成片选材）</div>
      {params.length === 0 ? (
        <div className="empty">暂无决策参数</div>
      ) : (
        params.map((p) => (
          <div key={p.id} className="hint-item">
            <span className="str">{p.param_type}</span>
            <span>{JSON.stringify(p.scope)}</span>
            <span style={{ color: "var(--accent)" }}>= {p.value}</span>
            <span style={{ color: "var(--text-dim)", fontSize: 11 }}>样本 {p.sample_count}{p.locked_by_user ? " · 🔒" : ""}</span>
          </div>
        ))
      )}
    </div>
  );
}
