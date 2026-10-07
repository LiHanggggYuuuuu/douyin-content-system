// P6 批次 5 / T25「人工内容审核」界面。
//
// 这一段补的是**审核无处可做**的缺口：`POST /renders/{id}/review` 早就存在，
// 但前端此前没有任何 renders 客户端（EditingCenter 只做成片生成与剪映草稿），
// 主 PRD §10 C-03「初期每条必审」在界面上无法执行。
//
// 界面要守的四条（对应后端语义）：
//
// 1. **机械与人工分开显示**（T24 原文「机械通过独立于人工内容审核」）。
//    `quality_report === null` ⇒ 显示「未检测（这条路还没跑过）」，绝不显示「通过」。
// 2. **未判 ≠ 通过**。`NOT_EVALUATED` 单独列出并标黄，不许并进"通过"里数。
// 3. **退回必须指向具体镜头/事实**。判为不通过的项，界面强制要一条指向
//    （镜头 / 素材 / 事实版本 至少一个）；没填就提交，后端会 400，界面照实显示。
// 4. **复核清单从后端读**（`review_items` / `review_labels` / `review_sources`），
//    本文件不写死一份 —— 否则后端加项，界面悄悄少一项。
import { useCallback, useEffect, useMemo, useState } from "react";
import { listVideoOuts } from "../api";
import type { VideoOut } from "../api";
import {
  CHECK_LABELS,
  CHECK_STATUS_COLOR,
  CHECK_STATUS_LABEL,
  DECISION_LABEL,
  getRenderQuality,
  mediaSummary,
  runRenderQuality,
  submitRenderReview,
} from "../rendersApi";
import type {
  CheckStatus,
  QualityPayload,
  RejectionIn,
  RejectionScope,
  ReviewSubmitResult,
} from "../rendersApi";

type PointerKind = "shot" | "asset" | "fact";

const POINTER_KIND_LABEL: Record<PointerKind, string> = {
  shot: "镜头",
  asset: "素材",
  fact: "事实版本",
};

const fileName = (p: string | null) => (p ? p.split(/[\\/]/).pop() : "");

function StatusBadge({ status }: { status: CheckStatus }) {
  return (
    <span className="badge" style={{ color: CHECK_STATUS_COLOR[status], borderColor: CHECK_STATUS_COLOR[status] }}>
      {CHECK_STATUS_LABEL[status]}
    </span>
  );
}

export default function RenderReview() {
  const [outs, setOuts] = useState<VideoOut[]>([]);
  const [activeId, setActiveId] = useState<number | null>(null);
  const [payload, setPayload] = useState<QualityPayload | null>(null);
  const [busy, setBusy] = useState(false);
  const [toast, setToast] = useState<{ msg: string; kind: "ok" | "err" } | null>(null);

  // 复核表单
  const [checks, setChecks] = useState<Record<string, boolean>>({});
  const [pointers, setPointers] = useState<Record<string, { kind: PointerKind; id: string; note: string }>>({});
  const [decision, setDecision] = useState<"APPROVED" | "NEEDS_FIX" | "REJECTED">("NEEDS_FIX");
  const [reason, setReason] = useState("");
  const [reviewer, setReviewer] = useState("");
  const [result, setResult] = useState<ReviewSubmitResult | null>(null);

  const loadOuts = useCallback(async () => {
    const o = await listVideoOuts();
    setOuts(o.data.items);
    return o.data.items;
  }, []);

  useEffect(() => {
    loadOuts().catch(() => {});
  }, [loadOuts]);

  useEffect(() => {
    if (!toast) return;
    const t = setTimeout(() => setToast(null), 6000);
    return () => clearTimeout(t);
  }, [toast]);

  const loadQuality = useCallback(async (id: number) => {
    setBusy(true);
    setResult(null);
    try {
      const r = await getRenderQuality(id);
      setPayload(r.data);
      // 打开时把"上一次已落盘的复核"回填，便于在旧结论上继续改
      const prev = r.data.review_report;
      setChecks(prev?.checks ?? {});
      setDecision((prev?.decision as "APPROVED" | "NEEDS_FIX" | "REJECTED") ?? "NEEDS_FIX");
      setReason(prev?.reason ?? "");
      setReviewer(prev?.reviewer ?? "");
      const back: Record<string, { kind: PointerKind; id: string; note: string }> = {};
      for (const rj of prev?.rejections ?? []) {
        const kind: PointerKind = rj.shot_id ? "shot" : rj.asset_id != null ? "asset" : "fact";
        const id = rj.shot_id ?? (rj.asset_id != null ? String(rj.asset_id) : (rj.fact_version_id ?? ""));
        back[rj.item] = { kind, id, note: rj.note };
      }
      setPointers(back);
    } catch (e) {
      setToast({ msg: `读取质检失败：${(e as Error).message}`, kind: "err" });
      setPayload(null);
    } finally {
      setBusy(false);
    }
  }, []);

  useEffect(() => {
    if (activeId !== null) loadQuality(activeId).catch(() => {});
  }, [activeId, loadQuality]);

  const onRunQuality = async () => {
    if (activeId === null) return;
    setBusy(true);
    try {
      const r = await runRenderQuality(activeId);
      setPayload(r.data);
      setToast({ msg: "机械必检已重跑（只回写这条成片的报告字段）", kind: "ok" });
    } catch (e) {
      setToast({ msg: `机械必检失败：${(e as Error).message}`, kind: "err" });
    } finally {
      setBusy(false);
    }
  };

  const items = payload?.review_items ?? [];
  const labels = payload?.review_labels ?? {};
  const sources = payload?.review_sources ?? {};
  const failedItems = useMemo(() => items.filter((k) => checks[k] === false), [items, checks]);
  const reviewedCount = items.filter((k) => k in checks).length;

  const pointerOptions = (kind: PointerKind): string[] => {
    const sc = payload?.plan_scope;
    if (!sc) return [];
    if (kind === "shot") return sc.shot_ids;
    if (kind === "asset") return sc.asset_ids.map(String);
    return sc.fact_version_ids;
  };

  const onSubmit = async () => {
    if (activeId === null || !payload) return;
    const rejections: RejectionIn[] = [];
    for (const k of failedItems) {
      const p = pointers[k];
      if (!p || !p.id.trim()) continue; // 缺指向就照原样提交，让后端如实拒收
      const entry: RejectionIn = { item: k, note: p.note };
      if (p.kind === "shot") entry.shot_id = p.id.trim();
      else if (p.kind === "asset") entry.asset_id = Number(p.id.trim().replace(/[^0-9]/g, ""));
      else entry.fact_version_id = p.id.trim();
      rejections.push(entry);
    }
    setBusy(true);
    try {
      const r = await submitRenderReview(activeId, {
        checks, decision, reason, reviewer, rejections,
      });
      setResult(r.data);
      setPayload(r.data);
      setToast({
        msg: r.data.verdict.publishable
          ? "复核已落库：三层都通过 ⇒ 可发布"
          : `复核已落库：${DECISION_LABEL[r.data.review_report?.decision ?? ""] ?? r.data.review_report?.decision}`,
        kind: r.data.verdict.publishable ? "ok" : "err",
      });
    } catch (e) {
      setToast({ msg: `复核被拒收：${(e as Error).message}`, kind: "err" });
    } finally {
      setBusy(false);
    }
  };

  const q = payload?.quality_report ?? null;
  const tech = q?.technical ?? null;
  const biz = q?.business ?? null;
  const rejectScope: RejectionScope | undefined = result?.rejection_scope;

  return (
    <div>
      {toast && <div className={`toast ${toast.kind}`}>{toast.msg}</div>}
      <h2 style={{ marginBottom: 14 }}>成片复核（主 PRD §10 C-03 · T25）</h2>

      {/* 选片 */}
      <div className="card" style={{ marginBottom: 16 }}>
        <div className="section-title" style={{ marginTop: 0 }}>选择成片</div>
        <div className="toolbar">
          <select
            value={activeId ?? ""}
            data-testid="choose-out"
            onChange={(e) => setActiveId(e.target.value ? Number(e.target.value) : null)}
            style={{ padding: "7px 10px", borderRadius: 8, border: "1px solid var(--border)", background: "var(--panel)", color: "var(--text)" }}
          >
            <option value="">请选择一条成片…</option>
            {outs.map((o) => (
              <option key={o.id} value={o.id}>
                #{o.id} · {fileName(o.file_path) || "无文件"} · {o.status}
              </option>
            ))}
          </select>
          <button className="btn" disabled={activeId === null || busy} onClick={loadQuality.bind(null, activeId!)}>
            🔄 重新读取
          </button>
          <button className="btn" disabled={activeId === null || busy} onClick={onRunQuality}>
            ⚙️ 重跑机械必检
          </button>
          <span className="progress-text">
            机械必检与人工复核是两个字段；「未检测」不等于「通过」
          </span>
        </div>
      </div>

      {activeId !== null && payload && (
        <>
          {/* 成片本身 */}
          <div className="card" style={{ marginBottom: 16 }}>
            <div className="section-title" style={{ marginTop: 0 }}>
              成片 #{payload.video_out_id}
              <span style={{ marginLeft: 10, fontWeight: 400, fontSize: 12, color: "var(--text-dim)" }}>
                计划 {payload.plan_id ? payload.plan_id : "（未关联计划）"}
              </span>
            </div>
            <div style={{ display: "grid", gridTemplateColumns: "300px 1fr", gap: 16 }}>
              {payload.file_path ? (
                <video src={`/outs/${fileName(payload.file_path)}`} controls
                  style={{ width: "100%", borderRadius: 8, background: "#000" }} />
              ) : (
                <div className="empty">这条成片没有文件路径</div>
              )}
              <div>
                <div style={{ fontSize: 13, color: "var(--text-dim)" }}>{payload.file_path || "—"}</div>
                {payload.plan_scope ? (
                  <div data-testid="plan-scope" style={{ marginTop: 8, fontSize: 12, color: "var(--text-dim)" }}>
                    计划的输入范围：镜头 <b>{payload.plan_scope.shot_ids.length}</b> 个 ·
                    素材 <b>{payload.plan_scope.asset_ids.length}</b> 个 ·
                    事实版本 <b>{payload.plan_scope.fact_version_ids.length}</b> 条
                    <div className="progress-text">退回指向必须落在这个范围内，否则后端拒收</div>
                  </div>
                ) : (
                  <div data-testid="no-plan-scope" style={{ marginTop: 8, fontSize: 12, color: "var(--warn)" }}>
                    ⚠️ 这条成片未关联计划 ⇒ 「计划内指向校验」**不会执行**（后端如实回报「未做」，而不是「通过」）
                  </div>
                )}
              </div>
            </div>
          </div>

          {/* 机械必检（第一层） */}
          <div className="card" style={{ marginBottom: 16 }}>
            <div className="section-title" style={{ marginTop: 0 }}>
              机械必检报告（T24）
              <span className="badge" data-testid="quality-status" style={{ marginLeft: 10 }}>
                {q === null ? "未检测" : q.status ?? "—"}
              </span>
              {q?.code && <span className="badge st-pending" style={{ marginLeft: 6 }}>{q.code}</span>}
            </div>
            {q === null ? (
              <div className="empty" data-testid="no-quality-report">
                未检测 —— 这条路还没跑过（不是「通过」）
              </div>
            ) : (
              <>
                {q.not_applicable && (
                  <div className="progress-text" style={{ color: "var(--warn)" }}>
                    不适用：{q.not_applicable}
                  </div>
                )}
                {q.qa_error && (
                  <div className="progress-text" style={{ color: "var(--bad)" }}>
                    机械必检未能执行：{q.qa_error}
                  </div>
                )}
                {(tech || biz) && (
                  <>
                    <div style={{ fontSize: 13, marginBottom: 6 }}>
                      媒体指纹：{mediaSummary(tech?.media)}
                      {tech?.file_hash && (
                        <span style={{ color: "var(--text-dim)" }}> · hash {tech.file_hash.slice(0, 12)}…</span>
                      )}
                    </div>
                    {tech && (
                      <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 13 }}>
                        <tbody>
                          {Object.keys(tech.items).map((k) => {
                            const it = tech.items[k];
                            return (
                              <tr key={k} data-testid="tech-row" data-check={k}
                                data-status={it.status}
                                style={{ borderTop: "1px solid var(--border)" }}>
                                <td style={{ padding: 6, width: 170 }}>{CHECK_LABELS[k] ?? k}</td>
                                <td style={{ padding: 6, width: 74 }}><StatusBadge status={it.status} /></td>
                                <td style={{ padding: 6, color: "var(--text-dim)" }}>
                                  {it.detail}
                                  {it.status !== "OK" && (it.measured != null || it.expected != null) && (
                                    <span> · 实测 {JSON.stringify(it.measured)} / 期望 {JSON.stringify(it.expected)}</span>
                                  )}
                                </td>
                              </tr>
                            );
                          })}
                        </tbody>
                      </table>
                    )}
                    {biz && (
                      <div style={{ marginTop: 8 }}>
                        <div className="section-title" style={{ marginTop: 0, fontSize: 12 }}>业务必检</div>
                        {Object.keys(biz.items).map((k) => (
                          <div key={k} className="hint-item">
                            <StatusBadge status={biz.items[k].status} />
                            <b>{CHECK_LABELS[k] ?? k}</b>
                            <span style={{ color: "var(--text-dim)" }}>{biz.items[k].detail}</span>
                          </div>
                        ))}
                      </div>
                    )}
                  </>
                )}
                {!!q.blocking_reasons?.length && (
                  <div style={{ marginTop: 8 }}>
                    {q.blocking_reasons.map((r, i) => (
                      <div key={i} className="progress-text" style={{ color: "var(--warn)" }}>· {r}</div>
                    ))}
                  </div>
                )}
              </>
            )}
          </div>

          {/* 人工复核（第二层） */}
          <div className="card" style={{ marginBottom: 16 }}>
            <div className="section-title" style={{ marginTop: 0 }}>
              人工复核（已勾 {reviewedCount}/{items.length} 项）
              {payload.review_report && (
                <span className="badge" style={{ marginLeft: 10 }}>
                  上次：{DECISION_LABEL[payload.review_report.decision] ?? payload.review_report.decision}
                  · {payload.review_report.reviewer}
                </span>
              )}
            </div>

            <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 6 }}>
              {items.map((k) => {
                const cur = checks[k];
                const failed = cur === false;
                return (
                  <div key={k} data-testid="review-item" data-item={k} data-marked={cur === undefined ? "none" : String(cur)}
                    style={{ padding: 6, borderRadius: 8, border: "1px solid var(--border)", background: failed ? "var(--panel-2)" : "transparent" }}>
                    <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                      <span style={{ fontSize: 13, minWidth: 130 }}>{labels[k] ?? k}</span>
                      <span style={{ fontSize: 11, color: "var(--text-dim)" }}>{sources[k] ?? "—"}</span>
                      <button
                        className="btn sm"
                        data-testid="pass-btn"
                        style={cur === true ? { borderColor: "var(--good)", color: "var(--good)" } : undefined}
                        onClick={() => setChecks({ ...checks, [k]: true })}
                      >✓ 通过</button>
                      <button
                        className="btn sm"
                        data-testid="fail-btn"
                        style={failed ? { borderColor: "var(--bad)", color: "var(--bad)" } : undefined}
                        onClick={() => setChecks({ ...checks, [k]: false })}
                      >✗ 不通过</button>
                      {k in checks && (
                        <button className="btn sm" data-testid="clear-btn" onClick={() => {
                          const next = { ...checks }; delete next[k];
                          setChecks(next);
                        }}>清除</button>
                      )}
                    </div>

                    {/* 不通过的项 ⇒ 必须给一条指向具体镜头/事实 */}
                    {failed && (
                      <div style={{ marginTop: 6, display: "flex", gap: 6, alignItems: "center", flexWrap: "wrap" }}>
                        <span style={{ fontSize: 12, color: "var(--bad)" }}>退回指向</span>
                        <select
                          value={pointers[k]?.kind ?? "shot"}
                          data-testid="pointer-kind"
                          onChange={(e) => setPointers({
                            ...pointers,
                            [k]: { kind: e.target.value as PointerKind, id: pointers[k]?.id ?? "", note: pointers[k]?.note ?? "" },
                          })}
                          style={{ padding: "3px 6px", borderRadius: 6, border: "1px solid var(--border)", background: "var(--panel)", color: "var(--text)", fontSize: 12 }}
                        >
                          {(Object.keys(POINTER_KIND_LABEL) as PointerKind[]).map((pd) => (
                            <option key={pd} value={pd}>{POINTER_KIND_LABEL[pd]}</option>
                          ))}
                        </select>
                        <input
                          list={`ptr-${k}`}
                          data-testid="pointer-id"
                          placeholder={pointers[k]?.kind === "fact" ? "事实版本 id" : pointers[k]?.kind === "asset" ? "素材 id" : "镜头 id"}
                          value={pointers[k]?.id ?? ""}
                          onChange={(e) => setPointers({
                            ...pointers,
                            [k]: { kind: pointers[k]?.kind ?? "shot", id: e.target.value, note: pointers[k]?.note ?? "" },
                          })}
                          style={{ padding: "3px 6px", borderRadius: 6, border: "1px solid var(--border)", background: "var(--panel)", color: "var(--text)", fontSize: 12, width: 150 }}
                        />
                        <datalist id={`ptr-${k}`}>
                          {pointerOptions(pointers[k]?.kind ?? "shot").map((v) => <option key={v} value={v} />)}
                        </datalist>
                        <input
                          placeholder="说明（第几段、什么现象）"
                          data-testid="pointer-note"
                          value={pointers[k]?.note ?? ""}
                          onChange={(e) => setPointers({
                            ...pointers,
                            [k]: { kind: pointers[k]?.kind ?? "shot", id: pointers[k]?.id ?? "", note: e.target.value },
                          })}
                          style={{ padding: "3px 6px", borderRadius: 6, border: "1px solid var(--border)", background: "var(--panel)", color: "var(--text)", fontSize: 12, flex: 1, minWidth: 160 }}
                        />
                        {!(pointers[k]?.id ?? "").trim() && (
                          <span style={{ fontSize: 11, color: "var(--bad)" }}>缺指向 ⇒ 提交会被拒收</span>
                        )}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>

            <div style={{ marginTop: 12, display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap" }}>
              <select
                value={decision}
                data-testid="decision"
                onChange={(e) => setDecision(e.target.value as typeof decision)}
                style={{ padding: "7px 10px", borderRadius: 8, border: "1px solid var(--border)", background: "var(--panel)", color: "var(--text)" }}
              >
                <option value="APPROVED">批准</option>
                <option value="NEEDS_FIX">待修（退回）</option>
                <option value="REJECTED">拒绝</option>
              </select>
              <input
                placeholder="复核人（必填）"
                data-testid="reviewer"
                value={reviewer}
                onChange={(e) => setReviewer(e.target.value)}
                style={{ padding: "7px 10px", borderRadius: 8, border: "1px solid var(--border)", background: "var(--panel)", color: "var(--text)", width: 160 }}
              />
            </div>
            <textarea
              placeholder="原因（退回/拒绝必填；批准可空）"
              data-testid="reason"
              value={reason}
              onChange={(e) => setReason(e.target.value)}
              rows={2}
              style={{ marginTop: 8, width: "100%", padding: 8, borderRadius: 8, border: "1px solid var(--border)", background: "var(--panel)", color: "var(--text)", resize: "vertical" }}
            />
            {decision !== "APPROVED" && failedItems.some((k) => !(pointers[k]?.id ?? "").trim()) && (
              <div className="progress-text" style={{ color: "var(--bad)" }}>
                还有 {failedItems.filter((k) => !(pointers[k]?.id ?? "").trim()).length} 个未通过项没有指向具体镜头/事实 —— 提交会被后端拒收（T25 原文）
              </div>
            )}
            <div style={{ marginTop: 10, textAlign: "right" }}>
              <button className="btn primary" data-testid="submit-review"
                disabled={busy || !reviewer.trim()} onClick={onSubmit}>
                {busy ? "提交中…" : "✍️ 提交复核签署"}
              </button>
            </div>
          </div>

          {/* 结论 */}
          {result && (
            <div className="card" style={{ marginBottom: 16 }}>
              <div className="section-title" style={{ marginTop: 0 }}>
                判定
                <span className={`badge ${result.verdict.publishable ? "" : "st-pending"}`}
                  data-testid="verdict-publishable" style={{ marginLeft: 10 }}>
                  {result.verdict.publishable ? "可发布" : "不可发布"}
                </span>
                <span className="badge" data-testid="verdict-status" style={{ marginLeft: 6 }}>{result.verdict.status}</span>
              </div>
              <div style={{ fontSize: 13 }} data-testid="blocking-reasons">
                {result.verdict.blocking_reasons.length === 0
                  ? "无阻断项"
                  : result.verdict.blocking_reasons.map((r, i) => (
                    <div key={i} className="progress-text">· {r}</div>
                  ))}
              </div>
              {!!result.verdict.rejections?.length && (
                <div style={{ marginTop: 10 }} data-testid="verdict-rejections">
                  <div className="section-title" style={{ marginTop: 0, fontSize: 12 }}>退回指向</div>
                  {result.verdict.rejections.map((rj, i) => (
                    <div key={i} className="hint-item">
                      <span className="str" style={{ color: "var(--bad)" }}>{rj.label ?? rj.item}</span>
                      <b>{(rj.targets ?? []).join(" / ") || "（无落点）"}</b>
                      <span style={{ color: "var(--text-dim)" }}>{rj.note}</span>
                    </div>
                  ))}
                </div>
              )}
              {rejectScope && (
                <div className="progress-text" data-testid="rejection-scope" style={{ marginTop: 10 }}>
                  {rejectScope.checked
                    ? `已按计划 ${rejectScope.plan_id} 校验退回指向落在计划输入内`
                    : `未做计划内指向校验：${rejectScope.reason ?? ""}`}
                </div>
              )}
            </div>
          )}
        </>
      )}

      {activeId === null && <div className="empty">先在上方选一条成片</div>}
    </div>
  );
}
