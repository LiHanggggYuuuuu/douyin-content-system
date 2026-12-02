// P5.1 内容任务书界面（实施手册 §9 P5.1 / §P5.2 第 4 条；验收 T20）。
//
// T20 原文：「每条包含目的、构图、动作、口播/声音、时长、光线/收音、必要证据，
// 且知道哪些镜头不可缺。生成三个开头候选，可独立修改。**若店主需要猜
// "该拍什么才能证明卖点"，该条不通过。**」
//
// 所以这一页的组织方式不是"把 JSON 铺开"，而是**逐条回答店主会问的三个问题**：
//   ① 这条片子讲什么、给谁看（主张 / 人群 / 三个开头）
//   ② 每个镜头拍什么才算数（目的/构图/动作/口播/时长/光线/收音/**必须展示**）
//   ③ 现在拍到哪一步了（已拍 / 待补拍 + 补拍原因）
//
// ⚠️ **本页提供"编辑开头候选"**（2026-10-04 起）。T20 逐字要求「生成三个开头候选，
// **可独立修改**」；在此之前契约 §11 没有这个写动作，本页只能写一段"去改输入再生成"的说明。
// 现在契约已升 **v1.1** 并新增 `PATCH /briefs/{id}/openings/{key}`（决策见
// `docs/implementation-reports/design-changes/DC-02-opening-edit.md`），本页因此给出**真入口**。
//
// ⚠️ 三条必须照实现的语义说清（不是我的发挥）：
//   ① 改开头**产出新版本 v+1**（同一个业务键），旧版置「已被新版本取代」但**仍能打开**；
//   ② **不原地改正文** —— 正文指纹 `body_hash` 参与输入幂等，原地改会破坏它；
//   ③ 新文案要过**禁词闸**：事实支撑不了的断言会被拒（T18：店主手写也不能凭空造商品事实）。

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  approveBrief, BRIEF_STATUS_LABEL, createBrief, editOpening, formatDurationRange,
  getBrief, listBriefs, setShotProgress, SHOOT_COLOR, SHOOT_LABEL,
} from "../briefsApi";
import type { BriefOpening, BriefShot, BriefView, ContentBrief, ShootState } from "../briefsApi";
import { listProducts, listVariants } from "../productsApi";
import type { ProductBrief, VariantBrief } from "../productsApi";
import { listTemplateFamilies } from "../multimodalApi";
import type { TemplateFamily } from "../multimodalApi";

const STATUS_ORDER: string[] = ["PREP", "DRAFT", "READY", "APPROVED", "SUPERSEDED"];

function statusChip(status: string) {
  const bg =
    status === "APPROVED" ? "#0f3d1e" :
    status === "READY" ? "#123a2f" :
    status === "PREP" ? "#3a2d08" : "#30363d";
  const fg =
    status === "APPROVED" ? "var(--good)" :
    status === "READY" ? "var(--accent)" :
    status === "PREP" ? "var(--warn)" : "var(--text-dim)";
  return (
    <span className="badge" style={{ background: bg, color: fg, borderColor: fg }}>
      {BRIEF_STATUS_LABEL[status] || status}
    </span>
  );
}

function ShotRow({
  shot, busy, onSetState, highlight,
}: {
  shot: BriefShot;
  busy: boolean;
  highlight: boolean;
  onSetState: (shot: BriefShot, state: ShootState) => void;
}) {
  return (
    <div
      className="card"
      id={`brief-shot-${shot.seq}`}
      style={{
        padding: 12, marginBottom: 10,
        borderColor: highlight ? "var(--accent)" : undefined,
        boxShadow: highlight ? "0 0 0 1px var(--accent)" : undefined,
      }}
    >
      <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
        <b>镜 {shot.seq}</b>
        <span className="badge">{shot.segment}</span>
        {shot.required
          ? <span className="badge" style={{ borderColor: "var(--bad)", color: "var(--bad)" }}>必拍</span>
          : <span className="badge" style={{ borderColor: "var(--text-dim)", color: "var(--text-dim)" }}>可替换</span>}
        {shot.pending_confirmation && (
          <span className="badge" style={{ borderColor: "var(--warn)", color: "var(--warn)" }}>待确认（实物体验）</span>
        )}
        <span style={{ marginLeft: "auto", fontSize: 12, color: SHOOT_COLOR[shot.shoot_state] }}>
          {SHOOT_LABEL[shot.shoot_state]}
          {shot.shoot_updated_by ? ` · ${shot.shoot_updated_by}` : ""}
        </span>
      </div>

      <div className="meta-grid" style={{ marginTop: 8 }}>
        <span className="k">拍它干什么</span><span className="v" style={{ textAlign: "left" }}>{shot.purpose}</span>
        <span className="k">构图</span><span className="v" style={{ textAlign: "left" }}>{shot.composition}</span>
        <span className="k">动作</span><span className="v" style={{ textAlign: "left" }}>{shot.action}</span>
        <span className="k">口播 / 声音</span><span className="v" style={{ textAlign: "left" }}>{shot.audio}</span>
        <span className="k">时长</span><span className="v" style={{ textAlign: "left" }}>{formatDurationRange(shot.duration_range_ms)}</span>
        <span className="k">光线</span><span className="v" style={{ textAlign: "left" }}>{shot.lighting}</span>
        <span className="k">收音</span><span className="v" style={{ textAlign: "left" }}>{shot.audio_capture}</span>
      </div>

      <div style={{ marginTop: 8, fontSize: 12 }}>
        <div style={{ color: "var(--text-dim)" }}>必须展示（拍到了才算数）：</div>
        <div>{shot.must_show.length ? shot.must_show.join(" · ") : "—"}</div>
      </div>
      {shot.spoken_hint && (
        <div style={{ marginTop: 6, fontSize: 12 }}>
          <span style={{ color: "var(--text-dim)" }}>这一镜要说的话：</span>「{shot.spoken_hint}」
        </div>
      )}
      {shot.alternatives.length > 0 && (
        <div style={{ marginTop: 6, fontSize: 12, color: "var(--text-dim)" }}>
          拍不了时的替代：{shot.alternatives.join(" / ")}
        </div>
      )}
      {shot.reshoot_reason && (
        <div style={{ marginTop: 6, fontSize: 12, color: "var(--warn)" }}>
          补拍原因：{shot.reshoot_reason}
        </div>
      )}

      <div style={{ display: "flex", gap: 6, marginTop: 10, flexWrap: "wrap" }}>
        <button className="btn sm" disabled={busy || shot.shoot_state === "SHOT"}
          onClick={() => onSetState(shot, "SHOT")}>✔ 已拍</button>
        <button className="btn sm" disabled={busy || shot.shoot_state === "NEEDS_RESHOOT"}
          onClick={() => onSetState(shot, "NEEDS_RESHOOT")}>✎ 待补拍</button>
        <button className="btn sm" disabled={busy || shot.shoot_state === "NOT_STARTED"}
          onClick={() => onSetState(shot, "NOT_STARTED")}>↺ 取消</button>
      </div>
    </div>
  );
}

export default function ContentBriefs() {
  const [items, setItems] = useState<ContentBrief[]>([]);
  const [statusFilter, setStatusFilter] = useState("");
  const [active, setActive] = useState<BriefView | null>(null);
  const [claimAudit, setClaimAudit] = useState<string[]>([]);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [toast, setToast] = useState<{ msg: string; kind: "ok" | "err" } | null>(null);
  // 勾选/批准都要记名（后端 SHOOT_ACTOR_REQUIRED / APPROVER_REQUIRED）。
  // 界面把"操作人"做成一个必填框，而不是替我编一个名字。
  const [actor, setActor] = useState("");
  const [focusSeq, setFocusSeq] = useState<number | null>(null);
  // 开头候选编辑：editingKey = 正在编辑哪一个（null = 都没在编辑）
  const [editingKey, setEditingKey] = useState<string | null>(null);
  const [editText, setEditText] = useState("");

  // 新建表单
  const [showCreate, setShowCreate] = useState(false);
  const [products, setProducts] = useState<ProductBrief[]>([]);
  const [variants, setVariants] = useState<VariantBrief[]>([]);
  const [productId, setProductId] = useState("");
  const [variantId, setVariantId] = useState("");
  const [objective, setObjective] = useState("");
  const [templateFamilies, setTemplateFamilies] = useState<TemplateFamily[]>([]);
  const [templateVersion, setTemplateVersion] = useState("");
  const [templatesLoaded, setTemplatesLoaded] = useState(false);

  const detailRef = useRef<HTMLDivElement>(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const r = await listBriefs(statusFilter);
      const rows = r.data.items;
      rows.sort((a, b) => {
        const s = STATUS_ORDER.indexOf(a.status) - STATUS_ORDER.indexOf(b.status);
        if (s !== 0) return s;
        return (b.updated_at || "").localeCompare(a.updated_at || "");
      });
      setItems(rows);
    } catch (e) {
      setToast({ msg: `加载任务书失败: ${(e as Error).message}`, kind: "err" });
    } finally {
      setLoading(false);
    }
  }, [statusFilter]);

  useEffect(() => { load(); }, [load]);

  useEffect(() => {
    if (!toast) return;
    const t = setTimeout(() => setToast(null), 4000);
    return () => clearTimeout(t);
  }, [toast]);

  // 商品/规格下拉（新建用）。只在第一次打开表单时拉一次。
  useEffect(() => {
    if (!showCreate || products.length > 0) return;
    listProducts({ limit: 200 })
      .then((r) => setProducts(r.items))
      .catch(() => setProducts([]));
  }, [showCreate, products.length]);

  useEffect(() => {
    if (!showCreate) return;
    let active = true;
    setTemplatesLoaded(false);
    listTemplateFamilies().then(r => {
      if (active) { setTemplateFamilies(r.items); setTemplatesLoaded(true); }
    }).catch(e => {
      if (active) setToast({ msg: `模板加载失败: ${(e as Error).message}`, kind: "err" });
    });
    return () => { active = false; };
  }, [showCreate]);

  useEffect(() => {
    if (!productId) { setVariants([]); setVariantId(""); return; }
    listVariants(productId)
      .then((r) => { setVariants(r.items); setVariantId(r.items[0]?.id || ""); })
      .catch(() => { setVariants([]); setVariantId(""); });
  }, [productId]);

  const open = useCallback(async (id: string, seq: number | null = null) => {
    setBusy(true);
    try {
      const r = await getBrief(id);
      setActive(r.data.brief);
      setClaimAudit(r.data.claim_audit || []);
      setFocusSeq(seq);
      // 换了一份任务书 ⇒ 退出编辑态，免得改着 v1 的候选却存到 v2 上
      setEditingKey(null);
      setEditText("");
      setTimeout(() => detailRef.current?.scrollIntoView({ behavior: "smooth", block: "start" }), 0);
    } catch (e) {
      setToast({ msg: `打开任务书失败: ${(e as Error).message}`, kind: "err" });
    } finally {
      setBusy(false);
    }
  }, []);

  const onSetState = async (shot: BriefShot, state: ShootState) => {
    if (!active) return;
    if (!actor.trim()) {
      setToast({ msg: "先填「操作人」再勾选 —— 无记名勾选事后追不回当时是谁说拍好了", kind: "err" });
      return;
    }
    let reason: string | null = null;
    if (state === "NEEDS_RESHOOT") {
      // eslint-disable-next-line no-alert
      reason = window.prompt(`镜 ${shot.seq} 为什么要补拍？（会记进任务书进度）`, shot.reshoot_reason || "");
      if (reason === null) return; // 用户取消 ⇒ 什么都不改
      if (!reason.trim()) {
        setToast({ msg: "待补拍必须写补拍原因（P5.2 第 4 条）", kind: "err" });
        return;
      }
    }
    setBusy(true);
    try {
      await setShotProgress(active.id, shot.seq, {
        shoot_state: state,
        updated_by: actor.trim(),
        reshoot_reason: state === "NEEDS_RESHOOT" ? reason : (state === "NOT_STARTED" ? null : shot.reshoot_reason),
        // 乐观锁：拿这一镜当前的 shoot_version。0 = "我认为还没记过"。
        expected_version: shot.shoot_version,
      });
      await open(active.id, shot.seq);
      await load();
    } catch (e) {
      const err = e as Error & { code?: string; hint?: string };
      setToast({
        msg: `进度没保存: ${err.message}${err.hint ? `（${err.hint}）` : ""}`,
        kind: "err",
      });
      // 版本冲突 ⇒ 立刻重读，让界面回到真相
      if (err.code === "SHOT_STATE_VERSION_CONFLICT") await open(active.id, shot.seq);
    } finally {
      setBusy(false);
    }
  };

  const onCreate = async () => {
    if (templateVersion && !templateFamilies.some(f => f.versions.some(v =>
      v.id === templateVersion && ["ACTIVE", "TRIAL"].includes(v.status)))) {
      setToast({ msg: "所选模板已不可用，请重新选择", kind: "err" });
      return;
    }
    if (!variantId) {
      setToast({ msg: "先选商品与规格 —— 任务书是围着某个规格的事实生成的", kind: "err" });
      return;
    }
    setBusy(true);
    try {
      const r = await createBrief({
        variants: [variantId],
        template_version: templateVersion ? templateVersion : null,
        objective: objective.trim() || null,
        created_by: actor.trim() || null,
      });
      setToast({
        msg: r.data.reused
          ? "输入没变 ⇒ 复用同一份任务书（不产生新版本）"
          : `已生成任务书 v${r.data.brief.version}`,
        kind: "ok",
      });
      setShowCreate(false);
      await load();
      await open(r.data.brief.id);
    } catch (e) {
      const err = e as Error & { code?: string; hint?: string };
      setToast({ msg: `生成失败: ${err.message}${err.hint ? `（${err.hint}）` : ""}`, kind: "err" });
    } finally {
      setBusy(false);
    }
  };

  const onApprove = async () => {
    if (!active) return;
    if (!actor.trim()) {
      setToast({ msg: "批准要记名（B-01：脚本审核需标已批准版本）", kind: "err" });
      return;
    }
    setBusy(true);
    try {
      await approveBrief(active.id, { approved_by: actor.trim(), expected_version: active.version });
      setToast({ msg: "已批准", kind: "ok" });
      await load();
      await open(active.id);
    } catch (e) {
      const err = e as Error & { code?: string; hint?: string };
      setToast({ msg: `批准失败: ${err.message}${err.hint ? `（${err.hint}）` : ""}`, kind: "err" });
    } finally {
      setBusy(false);
    }
  };

  /** 把某个开头候选的当前文案存成**新版本**（T20「可独立修改」）。 */
  const onSaveOpening = async (op: BriefOpening) => {
    if (!active) return;
    if (!actor.trim()) {
      setToast({ msg: "改开头要记名 —— 无记名改文案后无法追问当时是谁改的", kind: "err" });
      return;
    }
    const text = editText.trim();
    if (!text) {
      setToast({ msg: "开头文案不能为空（T20 要的是三个候选可修改，不是可删除）", kind: "err" });
      return;
    }
    setBusy(true);
    try {
      const r = await editOpening(active.id, op.id, {
        text, updated_by: actor.trim(), expected_version: active.version,
      });
      setToast({
        msg: r.data.reused
          ? "文案没变 ⇒ 复用当前版本（不产生新版本）"
          : `已保存：v${r.data.previous_version} → v${r.data.brief.version}（旧版仍可打开）`,
        kind: "ok",
      });
      setEditingKey(null);
      setEditText("");
      await load();
      await open(r.data.brief.id);
    } catch (e) {
      const err = e as Error & { code?: string; hint?: string };
      setToast({ msg: `没保存: ${err.message}${err.hint ? `（${err.hint}）` : ""}`, kind: "err" });
      // 版本冲突 / 已被取代 ⇒ 立刻重读，让界面回到真相（别让用户在旧版上继续改）
      if (err.code === "BRIEF_VERSION_CONFLICT" || err.code === "BRIEF_SUPERSEDED") {
        await open(active.id);
      }
    } finally {
      setBusy(false);
    }
  };

  const body = active?.body || null;
  const shots = active?.shot_list || [];
  const openings = body?.openings || [];
  const spoken = body?.spoken_lines || [];
  const gaps = active?.fact_gaps || body?.fact_gaps || [];
  // 这一版里被改过的候选（溯源随正文走，界面据此标「本版改动」）
  const editedKeys = useMemo(
    () => new Set((body?.opening_edits || []).map((e) => e.opening_key)),
    [body],
  );
  const reshootList = useMemo(
    () => shots.filter((s) => s.shoot_state === "NEEDS_RESHOOT"),
    [shots],
  );
  const shotCounts = useMemo(() => {
    const total = shots.length;
    const shot = shots.filter((s) => s.shoot_state === "SHOT").length;
    const need = shots.filter((s) => s.shoot_state === "NEEDS_RESHOOT").length;
    const requiredMissing = shots.filter((s) => s.required && s.shoot_state !== "SHOT").length;
    return { total, shot, need, requiredMissing };
  }, [shots]);

  return (
    <div className="page-stack">
      {toast && <div className={`toast ${toast.kind}`}>{toast.msg}</div>}

      <h2>内容任务书</h2>
      <div style={{ fontSize: 12, color: "var(--text-dim)", marginTop: -8 }}>
        目标是「店主只看这一份就能把片子拍出来」。每镜都自带**为什么拍**与**拍什么才算数**，
        拍不了时另给替代方案；哪些镜不可缺直接标在条目上。
      </div>

      <div className="toolbar">
        <input type="text" placeholder="操作人（勾选/批准必填）" value={actor}
          onChange={(e) => setActor(e.target.value)} style={{ width: 180 }} />
        <select value={statusFilter} onChange={(e) => setStatusFilter(e.target.value)}>
          <option value="">全部状态</option>
          {STATUS_ORDER.map((s) => <option key={s} value={s}>{BRIEF_STATUS_LABEL[s]}</option>)}
        </select>
        <button className="btn" onClick={() => load()} disabled={loading}>
          {loading ? "加载中…" : "↻ 刷新"}
        </button>
        <button className="btn primary" onClick={() => setShowCreate((v) => !v)}>
          {showCreate ? "收起" : "＋ 新建任务书"}
        </button>
        <span className="progress-text">共 {items.length} 份</span>
      </div>

      {showCreate && (
        <div className="card" style={{ padding: 14 }}>
          <div className="section-title" style={{ marginTop: 0 }}>按规格生成（同输入不会产生新版本）</div>
          <div className="toolbar" style={{ marginBottom: 8 }}>
            <select value={productId} onChange={(e) => setProductId(e.target.value)} style={{ minWidth: 220 }}>
              <option value="">选商品…</option>
              {products.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
            </select>
            <select value={variantId} onChange={(e) => setVariantId(e.target.value)} style={{ minWidth: 200 }}>
              <option value="">选规格…</option>
              {variants.map((v) => (
                <option key={v.id} value={v.id}>
                  {v.variant_key}（{v.arrival_state === "ARRIVED" ? "已到货" : "未到货"}）
                </option>
              ))}
            </select>
            <input type="text" placeholder="目标人群/情境（可空，会写进正文）" value={objective}
              onChange={(e) => setObjective(e.target.value)} style={{ width: 280 }} />
            <select aria-label="模板版本" value={templateVersion} onChange={e => setTemplateVersion(e.target.value)}
              disabled={!templatesLoaded || busy} style={{ minHeight: 44, fontSize: 16, maxWidth: "100%" }}>
              <option value="">不使用模板，采用默认骨架</option>
              {templateFamilies.flatMap(f => f.versions.filter(v => ["ACTIVE", "TRIAL"].includes(v.status)).map(v =>
                <option key={v.id} value={v.id}>{f.name} · v{v.version} · {v.status}</option>))}
            </select>
            <button className="btn primary" onClick={onCreate} disabled={busy || !variantId}>生成</button>
          </div>
          {products.length === 0 && (
            <div style={{ fontSize: 12, color: "var(--text-dim)" }}>
              还没有商品可选 —— 先在「商品与事实」里建商品与规格。
            </div>
          )}
        </div>
      )}

      {items.length === 0 && !loading ? (
        <div className="empty">还没有任务书。点「＋ 新建任务书」按规格生成一份。</div>
      ) : (
        <div className="card" style={{ padding: 6 }}>
          {items.map((b) => (
            <div key={b.id} className="row-item" style={{ cursor: "pointer" }}
              onClick={() => open(b.id)}>
              <div className="row-main">
                {statusChip(b.status)}
                <span style={{ fontSize: 12 }}>
                  {(b.body?.products || []).map((p) => `${p.product_name} / ${p.variant_key}`).join("、") || "（无商品信息）"}
                </span>
                <span className="badge">v{b.version}</span>
                {active?.id === b.id && <span className="badge layer">当前打开</span>}
              </div>
              <div className="row-sub" style={{ fontSize: 11, color: "var(--text-dim)" }}>
                {b.brief_key?.slice(0, 12)} · 更新于 {b.updated_at || "—"}
                {b.fact_gaps.length > 0 && ` · 缺 ${b.fact_gaps.length} 项事实`}
              </div>
            </div>
          ))}
        </div>
      )}

      {active && (
        <div ref={detailRef} className="page-stack">
          <div className="card" style={{ padding: 14 }}>
            <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
              <h3 style={{ margin: 0 }}>任务书详情</h3>
              {statusChip(active.status)}
              <span className="badge">v{active.version}</span>
              <span className="badge" style={{ borderColor: "var(--text-dim)", color: "var(--text-dim)" }}>
                {active.producer === "deterministic" ? "确定性生成（不调模型）" : active.producer}
              </span>
              <span style={{ marginLeft: "auto", fontSize: 12, color: "var(--text-dim)" }}>
                {active.approved_by ? `批准人 ${active.approved_by} · ${active.approved_at}` : "尚未批准"}
              </span>
            </div>

            {/* 一到货就变：到货是商品/规格属性，这里只读派生值 */}
            <div style={{ marginTop: 10, display: "flex", gap: 8, flexWrap: "wrap" }}>
              {(body?.products || []).map((p) => (
                <span key={p.variant_id} className="badge"
                  style={{ borderColor: p.arrival_state === "ARRIVED" ? "var(--good)" : "var(--warn)" }}>
                  {p.role === "primary" ? "主" : "辅"} {p.product_name} / {p.variant_key} ·{" "}
                  {p.arrival_state === "ARRIVED" ? "已到货" : "未到货"}
                </span>
              ))}
            </div>

            {claimAudit.length > 0 && (
              <div style={{ marginTop: 10, color: "var(--bad)", fontSize: 12 }}>
                ⚠️ 禁词闸未通过：正文出现事实支撑不了的断言（{claimAudit.join("、")}）——
                改事实或改口播后重新生成，别直接发。
              </div>
            )}

            {gaps.length > 0 && (
              <div style={{ marginTop: 10, fontSize: 12 }}>
                <div style={{ color: "var(--warn)" }}>
                  缺证据，要求补录（**不生成断言**）：
                </div>
                <ul style={{ margin: "4px 0 0 18px", color: "var(--text)" }}>
                  {gaps.map((g, i) => (
                    <li key={`${g.variant_id}-${g.field}-${i}`}>
                      <b>{g.field}</b> —— {g.reason}；{g.need}
                    </li>
                  ))}
                </ul>
              </div>
            )}

            <div className="section-title">目标人群 / 情境</div>
            <div style={{ fontSize: 13 }}>
              {body?.audience?.who || "—"}
              <div style={{ color: "var(--text-dim)", fontSize: 12, marginTop: 2 }}>
                {body?.audience?.situation || "—"}
              </div>
            </div>

            <div className="section-title">主要卖点（全片只讲这一个）</div>
            <div style={{ fontSize: 13 }}>{body?.main_claim?.text || "—"}
              {(body?.main_claim?.fact_refs || []).length > 0 && (
                <span style={{ color: "var(--text-dim)", fontSize: 12 }}>
                  {" "}（依据事实字段：{body?.main_claim?.fact_refs?.join("、")}）
                </span>
              )}
            </div>
            {!body?.main_claim?.text?.includes("待补录") && (body?.main_claim?.fact_refs || []).length === 0 && (
              <div style={{ fontSize: 12, color: "var(--warn)", marginTop: 4 }}>
                这条主张没有关联任何事实字段 —— 先去「商品与事实」补事实版本。
              </div>
            )}

            <div className="section-title">三个开头候选（共用同一主张，可独立修改）</div>
            {/* T20 原文要求「生成三个开头候选，**可独立修改**」——现在这里是**真入口**。
                契约 §11 已在 v1.1 补上 `PATCH /briefs/{id}/openings/{key}`（决策见 DC-02）。

                ⚠️ 版本语义必须写准（第一版这里写错过一次，实测才发现）：
                业务键 = 商品 / 规格 / 目标情境 / 模板版本，**不含**事实版本。
                所以"改开头 / 改事实"都是**同一个业务键** +1（旧版被取代）；
                改目标情境是**另一个业务键**，会得到新的一份 v1，旧的那份**不会**被取代。 */}
            <div style={{ fontSize: 12, color: "var(--text-dim)", marginTop: -4, marginBottom: 8 }}>
              改其中某一个 ⇒ 产出**新版本 v+1**（同一个业务键），旧版标成「已被新版本取代」但**仍能打开**。
              改的是"怎么说"，不是"说什么"：主张（claim_ref）不动，文案里出现**事实支撑不了的断言会被拒**。
              另：改**目标情境 / 商品 / 规格 / 模板**属于另一个业务键 ⇒ 得到新的一份 v1，旧版不会被取代。
            </div>
            {openings.length === 0 ? (
              <div className="empty" style={{ padding: 12 }}>这份任务书没有开头候选</div>
            ) : openings.map((op) => {
              const editing = editingKey === op.id;
              const wasEdited = editedKeys.has(op.id);
              return (
                <div key={op.id} className="card" style={{ padding: 10, marginBottom: 8 }}>
                  <div style={{ fontSize: 12, color: "var(--text-dim)" }}>
                    {op.id} · {op.mechanism} —— {op.how}
                    {wasEdited && (
                      <span className="badge" style={{ marginLeft: 6, borderColor: "var(--accent)", color: "var(--accent)" }}>
                        本版改动
                      </span>
                    )}
                  </div>
                  {editing ? (
                    <>
                      <textarea
                        value={editText}
                        onChange={(e) => setEditText(e.target.value)}
                        rows={3}
                        style={{ width: "100%", marginTop: 6, fontFamily: "inherit", fontSize: 13 }}
                      />
                      <div style={{ display: "flex", gap: 6, marginTop: 6 }}>
                        <button className="btn sm primary" disabled={busy}
                          onClick={() => onSaveOpening(op)}>保存为新版本</button>
                        <button className="btn sm" disabled={busy}
                          onClick={() => { setEditingKey(null); setEditText(""); }}>取消</button>
                      </div>
                    </>
                  ) : (
                    <>
                      <div style={{ marginTop: 4 }}>「{op.text || "—"}」</div>
                      <div style={{ marginTop: 4, fontSize: 11, color: "var(--text-dim)" }}>
                        引用主张 {op.claim_ref || "—"}：{op.claim_text || "—"}
                      </div>
                      <div style={{ display: "flex", gap: 6, marginTop: 6 }}>
                        <button className="btn sm"
                          onClick={() => { setEditingKey(op.id); setEditText(op.text || ""); }}>
                          ✎ 修改这个候选
                        </button>
                        <button className="btn sm"
                          onClick={() => {
                            navigator.clipboard?.writeText(op.text || "");
                            setToast({ msg: `已复制 ${op.id} 的开头文案`, kind: "ok" });
                          }}>复制这段</button>
                      </div>
                    </>
                  )}
                </div>
              );
            })}

            {spoken.length > 0 && (
              <>
                <div className="section-title">口播句（每句都能追到事实字段）</div>
                {spoken.map((line, i) => (
                  <div key={i} style={{ fontSize: 12, marginBottom: 4 }}>
                    <span className="badge">{line.segment}</span>「{line.text}」
                    <span style={{ color: "var(--text-dim)" }}>
                      {" "}依据：{line.fact_refs.length ? line.fact_refs.join("、") : "（行动引导，不引用商品事实）"}
                      {line.pending_confirmation ? " · 待确认" : ""}
                    </span>
                  </div>
                ))}
              </>
            )}
          </div>

          <div className="card" style={{ padding: 14 }}>
            <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
              <h3 style={{ margin: 0 }}>镜头清单</h3>
              <span className="badge">共 {shotCounts.total} 镜</span>
              <span className="badge" style={{ borderColor: "var(--good)", color: "var(--good)" }}>
                已拍 {shotCounts.shot}
              </span>
              <span className="badge" style={{ borderColor: "var(--warn)", color: "var(--warn)" }}>
                待补拍 {shotCounts.need}
              </span>
              {shotCounts.requiredMissing > 0 && (
                <span className="badge" style={{ borderColor: "var(--bad)", color: "var(--bad)" }}>
                  必拍还差 {shotCounts.requiredMissing} 镜
                </span>
              )}
            </div>

            {reshootList.length > 0 && (
              <div className="batch-bar" style={{ marginTop: 10 }}>
                <span className="tip">待补拍（点一下跳到那条）：</span>
                {reshootList.map((s) => (
                  <button key={s.seq} className="btn sm" onClick={() => {
                    setFocusSeq(s.seq);
                    document.getElementById(`brief-shot-${s.seq}`)
                      ?.scrollIntoView({ behavior: "smooth", block: "center" });
                  }}>
                    镜 {s.seq} {s.segment}
                  </button>
                ))}
              </div>
            )}

            <div style={{ marginTop: 10 }}>
              {shots.length === 0
                ? <div className="empty" style={{ padding: 12 }}>这份任务书没有镜头清单</div>
                : shots.map((s) => (
                  <ShotRow key={s.seq} shot={s} busy={busy} highlight={focusSeq === s.seq}
                    onSetState={onSetState} />
                ))}
            </div>
          </div>

          <div className="card" style={{ padding: 14 }}>
            <h3 style={{ marginTop: 0 }}>批准</h3>
            <div style={{ fontSize: 12, color: "var(--text-dim)" }}>
              契约 §11：**未确认事实拒绝**。有事实缺口或禁词问题时，批准会被拒 ——
              先补录事实、重新生成，再来批准。
            </div>
            <div style={{ marginTop: 10, display: "flex", gap: 8, alignItems: "center" }}>
              <button className="btn primary" onClick={onApprove}
                disabled={busy || active.status === "APPROVED"}>
                {active.status === "APPROVED" ? "已批准" : "批准这份任务书"}
              </button>
              {active.status === "SUPERSEDED" && (
                <span style={{ fontSize: 12, color: "var(--warn)" }}>
                  这份已被新版本取代，批准会被拒（BRIEF_SUPERSEDED）。
                </span>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
