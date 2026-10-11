import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  commitMetricsImport,
  getMetricConclusions,
  previewMetricsImport,
  type Conclusions,
  type ImportPreview,
} from "../metricsImportApi";

/**
 * P7 批 2：**指标导入（新口径）**页 —— T30 的交互面 + T29 的结论面。
 *
 * ⚠️ 与「数据回流」页的 CSV 导入**不是同一条链路**：
 *   * 本页走 `/api/v1/metrics/*`（口径化快照：窗口、修订、幂等、0/null 分开）；
 *   * 那边走 `/api/publish/metrics/import-csv`（legacy，写旧 `metrics` 表，未知会被写成 0）。
 *
 * T30 的三条交互纪律在本页的落点：
 *   1. 预览**逐行**指出问题（错误码 + 行号），且**不写任何业务快照**；
 *   2. 会覆盖既有值的行标成「待确认修订」，同刻多来源标成「来源冲突（等优先级）」；
 *   3. **未经确认不写部分正确行**：勾选确认前，「提交」是禁用/会被后端拒绝的。
 */
const WINDOWS = ["24h", "72h", "5d", "7d"];

const ACTION_LABEL: Record<string, string> = {
  INSERT: "新增",
  SKIP: "重复跳过",
  REVISE: "待确认修订",
};

function pct(v: number | null): string {
  return v === null ? "—" : `${(v * 100).toFixed(4)}%`;
}

export default function MetricsImport() {
  const [mapping, setMapping] = useState("mapping-v1");
  const [preview, setPreview] = useState<ImportPreview | null>(null);
  const [confirmed, setConfirmed] = useState(false);
  const [result, setResult] = useState<string | null>(null);
  const [toast, setToast] = useState<{ msg: string; kind: "ok" | "err" } | null>(null);
  const [busy, setBusy] = useState(false);
  const fileRef = useRef<HTMLInputElement>(null);

  const [windowKey, setWindowKey] = useState("24h");
  const [conc, setConc] = useState<Conclusions | null>(null);

  useEffect(() => {
    if (!toast) return;
    const t = setTimeout(() => setToast(null), 5000);
    return () => clearTimeout(t);
  }, [toast]);

  const loadConclusions = useCallback(async (w: string) => {
    try {
      const r = await getMetricConclusions(w);
      setConc(r.data);
    } catch (e) {
      setToast({ msg: `结论面读取失败: ${(e as Error).message}`, kind: "err" });
    }
  }, []);

  useEffect(() => {
    loadConclusions(windowKey).catch(() => {});
  }, [loadConclusions, windowKey]);

  const onPreview = async () => {
    const f = fileRef.current?.files?.[0];
    if (!f) {
      setToast({ msg: "请先选一个 CSV 文件", kind: "err" });
      return;
    }
    setBusy(true);
    setResult(null);
    setConfirmed(false);
    try {
      const r = await previewMetricsImport(f, mapping);
      setPreview(r.data);
      setToast({
        msg: r.data.reused
          ? "同文件同 mapping ⇒ 返回**原批**（批级幂等，不重算）"
          : `预览完成：可导入 ${r.data.importable_rows} 行、错误 ${r.data.error_rows} 行`,
        kind: "ok",
      });
    } catch (e) {
      setToast({ msg: `预览被拒: ${(e as Error).message}`, kind: "err" });
    } finally {
      setBusy(false);
    }
  };

  const onCommit = async () => {
    if (!preview) return;
    setBusy(true);
    try {
      const r = await commitMetricsImport(preview.batch_id, { confirmed });
      setResult(
        `状态 ${r.data.status}｜新增 ${r.data.inserted}、跳过 ${r.data.skipped}、修订 ${r.data.revised}` +
          `｜未写入的错误行 ${r.data.unwritten_error_rows}` +
          (r.data.partial_note ? `｜范围：${r.data.partial_note}` : ""),
      );
      setToast({ msg: "提交完成", kind: "ok" });
      await loadConclusions(windowKey);
    } catch (e) {
      setToast({ msg: `提交被拒: ${(e as Error).message}`, kind: "err" });
    } finally {
      setBusy(false);
    }
  };

  const needConfirm = useMemo(
    () => Boolean(preview?.confirmation_required),
    [preview],
  );

  return (
    <div className="page-stack">
      {toast && <div className={`toast ${toast.kind === "err" ? "err" : ""}`}>{toast.msg}</div>}

      {/* ---------------- T30：导入预览与修订确认 ---------------- */}
      <div className="card">
        <div className="section-title">指标导入（新口径 · 预览与修订确认）</div>
        <div style={{ fontSize: 12, color: "var(--text-dim)", marginBottom: 8 }}>
          模板列见契约 §9；<b>未知留空</b>（空 = NULL，0 才是 0）；<code>scope</code> 不给即 publication。
          非 publication 范围（product/account/store）必须显式给 <code>source</code>，用来标识店铺/账号/商品。
        </div>
        <div className="toolbar">
          <input
            data-testid="mapping-input"
            type="text"
            value={mapping}
            onChange={(e) => setMapping(e.target.value)}
            placeholder="mapping_version（口径版本，必填）"
            style={{ minWidth: 220 }}
          />
          <input data-testid="csv-file" ref={fileRef} type="file" accept=".csv,text/csv" />
          <button data-testid="preview-btn" className="btn sm" disabled={busy} onClick={onPreview}>
            ① 预览（不写库）
          </button>
          <button
            data-testid="commit-btn"
            className="btn sm"
            disabled={busy || !preview || preview.status !== "PREVIEW"}
            onClick={onCommit}
          >
            ② 提交
          </button>
        </div>

        {preview && (
          <>
            <div className="meta-grid" data-testid="preview-meta" style={{ marginTop: 10 }}>
              <div className="k">批 ID</div><div className="v">{preview.batch_id.slice(0, 8)}…</div>
              <div className="k">状态</div><div className="v" data-testid="preview-status">{preview.status}{preview.reused ? "（复用原批）" : ""}</div>
              <div className="k">总行</div><div className="v" data-testid="preview-total-rows">{preview.total_rows ?? "—"}</div>
              <div className="k">可导入</div><div className="v" data-testid="preview-importable-rows">{preview.importable_rows ?? "—"}</div>
              <div className="k">错误行</div><div className="v" data-testid="preview-error-rows">{preview.error_rows ?? 0}</div>
            </div>

            {preview.row_errors.length > 0 && (
              <div style={{ marginTop: 10 }}>
                <div className="section-title" style={{ fontSize: 13 }}>逐行问题（这些行不会写入）</div>
                <table data-testid="row-errors-table" style={{ width: "100%", borderCollapse: "collapse", fontSize: 12 }}>
                  <thead><tr><th>行号</th><th>错误码</th><th>说明</th></tr></thead>
                  <tbody>
                    {preview.row_errors.map((e) => (
                      <tr key={e.row} data-testid="row-error" data-row={e.row} data-code={e.code}>
                        <td>{e.row}</td>
                        <td><code>{e.code}</code></td>
                        <td>{e.message}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}

            {preview.staged_rows.length > 0 && (
              <div style={{ marginTop: 10 }}>
                <div className="section-title" style={{ fontSize: 13 }}>可导入行（含"提交会怎样"）</div>
                <table data-testid="staged-table" style={{ width: "100%", borderCollapse: "collapse", fontSize: 12 }}>
                  <thead><tr><th>行号</th><th>动作</th><th>范围</th><th>来源</th><th>截止时间</th><th>流量</th></tr></thead>
                  <tbody>
                    {preview.staged_rows.map((r) => (
                      <tr
                        key={r.row_no}
                        data-testid="staged-row"
                        data-row={r.row_no}
                        data-action={r.action || ""}
                        data-scope={r.scope || "publication"}
                        data-source={r.source || ""}
                      >
                        <td>{r.row_no}</td>
                        <td>{ACTION_LABEL[r.action || ""] || r.action || "—"}</td>
                        <td>{r.scope || "publication"}</td>
                        <td>{r.source || "—"}</td>
                        <td>{(r.source_cutoff_at || "").replace("T", " ").slice(0, 19)}</td>
                        <td>{r.traffic_type || "—"}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}

            {preview.pending_revisions.length > 0 && (
              <div className="hint-item" data-testid="pending-revisions" data-rows={preview.pending_revisions.map((p) => p.row).join(",")} style={{ marginTop: 10 }}>
                ⚠️ <b>待确认修订</b>：第 {preview.pending_revisions.map((p) => p.row).join("、")} 行会
                <b>覆盖既有值</b>（旧修订与原始证据都会保留）。未确认前提交会被拒绝。
              </div>
            )}
            {preview.conflicts.length > 0 && (
              <div className="hint-item" data-testid="conflicts" data-rows={preview.conflicts.map((c) => c.row).join(",")} style={{ marginTop: 6 }}>
                ⚠️ <b>来源冲突（等优先级）</b>：第 {preview.conflicts.map((c) => c.row).join("、")} 行所在
                业务位已有别的来源（{preview.conflicts.map((c) => c.other_sources.join("/")).join("；")}）。
                两条都会如实存下，<b>读取侧判「待核对」，不自动覆盖</b>。
              </div>
            )}

            <label style={{ display: "flex", gap: 8, marginTop: 12, alignItems: "center" }}>
              <input data-testid="confirm-checkbox" type="checkbox" checked={confirmed} onChange={(e) => setConfirmed(e.target.checked)} />
              <span>
                我已确认{needConfirm ? "（本批含错误行 / 待确认修订 ⇒ 必须勾选才能提交）" : "提交"}
              </span>
            </label>
            {needConfirm && !confirmed && (
              <div className="hint-item" data-testid="need-confirm-hint" style={{ marginTop: 6 }}>
                T30：<b>未经确认不写部分正确行</b> —— 勾选前提交会被后端 409 拒绝，且一行都不会写。
              </div>
            )}

            {result && (
              <div className="preview-box" data-testid="commit-result" style={{ marginTop: 10 }}>{result}</div>
            )}
          </>
        )}
      </div>

      {/* ---------------- T29：结论面 ---------------- */}
      <div className="card">
        <div className="section-title">
          结论面（T29：0 与 null、缺分母、流量口径、范围隔离）
        </div>
        <div className="toolbar">
          <select data-testid="window-select" value={windowKey} onChange={(e) => setWindowKey(e.target.value)}>
            {WINDOWS.map((w) => <option key={w} value={w}>{w} 窗口</option>)}
          </select>
          <button data-testid="refresh-btn" className="btn sm" onClick={() => loadConclusions(windowKey)}>刷新</button>
        </div>

        {conc && (
          <>
            <div className="meta-grid" data-testid="cohort-meta" style={{ marginTop: 10 }}>
              <div className="k">样本 n</div><div className="v" data-testid="cohort-n">{conc.cohort.n}</div>
              <div className="k">Σ播放</div><div className="v" data-testid="cohort-plays">{conc.cohort.plays}</div>
              <div className="k">Σ点赞</div><div className="v" data-testid="cohort-likes">{conc.cohort.likes}</div>
              <div className="k">加权赞播比</div><div className="v" data-testid="cohort-ratio">{pct(conc.cohort.like_play_ratio)}</div>
            </div>

            <div className="section-title" style={{ fontSize: 13, marginTop: 12 }}>流量口径分组</div>
            <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 12 }}>
              <thead><tr><th>traffic_type</th><th>n</th><th>播放</th><th>点赞</th><th>赞播比</th></tr></thead>
              <tbody>
                {Object.entries(conc.traffic_groups).map(([k, g]) => (
                  <tr key={k} data-testid="traffic-row" data-traffic={k} data-n={g.n}>
                    <td>{k}</td><td>{g.n}</td>
                    <td>{g.plays === null ? "未知" : g.plays}</td>
                    <td>{g.likes === null ? "未知" : g.likes}</td>
                    <td>{pct(g.like_play_ratio)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            {!conc.organic_derivation.allowed && (
              <div className="hint-item" data-testid="organic-note" data-allowed={String(conc.organic_derivation.allowed)} style={{ marginTop: 6 }}>
                organic 只来自 <code>traffic_type=organic</code> 的行（当前 {conc.organic_derivation.organic_rows} 行）；
                <b>不由 paid/mixed 反推</b>，{conc.organic_derivation.note}
              </div>
            )}

            <div className="section-title" style={{ fontSize: 13, marginTop: 12 }}>指标可计算性</div>
            <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 12 }}>
              <thead><tr><th>指标</th><th>公式</th><th>值</th><th>状态</th><th>原因</th></tr></thead>
              <tbody>
                {conc.metrics.map((m) => (
                  <tr key={m.metric} data-testid="metric-row" data-metric={m.metric} data-status={m.status} data-reason={m.reason || ""}>
                    <td>{m.metric}</td>
                    <td><code>{m.formula}</code></td>
                    <td>{m.value === null ? "—" : m.value.toFixed(6)}</td>
                    <td>{m.status}</td>
                    <td><code>{m.reason || ""}</code></td>
                  </tr>
                ))}
              </tbody>
            </table>

            <div
              className="hint-item"
              data-testid="scope-isolation"
              data-publication-rows={conc.scope_isolation.publication_rows}
              data-other-rows={conc.scope_isolation.other_scope_row_count}
              data-allocated-to-video={String(conc.scope_isolation.allocation.allocated_to_video)}
              data-store-paid-orders={String(conc.scope_isolation.groups.store?.paid_orders ?? "")}
              style={{ marginTop: 10 }}
            >
              范围隔离：publication 行 {conc.scope_isolation.publication_rows}，
              其它范围 {conc.scope_isolation.other_scope_row_count} 行
              （{Object.keys(conc.scope_isolation.groups).join("、") || "无"}）。
              <b>{conc.scope_isolation.allocation.allocated_to_video ? "已摊入视频（异常）" : "未摊入视频口径"}</b>
              {Object.entries(conc.scope_isolation.groups).map(([k, g]) => (
                <span key={k}>｜{k}：订单 {g.paid_orders === null ? "未知" : g.paid_orders}</span>
              ))}
            </div>
          </>
        )}
      </div>
    </div>
  );
}
