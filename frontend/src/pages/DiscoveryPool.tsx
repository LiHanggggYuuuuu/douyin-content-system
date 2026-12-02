// 自动发现与候选池（P3；验收 T10–T15）。
//
// 显示原则（对应铁律，不是 UI 偏好）：
// 1. **「自动发现可用」要有证据才显示**。它是「真实（非夹具）样本 + 能力实测」
//    的合取。夹具跑通只证明内部处理正确 —— 所以界面上这两件事分开写，
//    绝不合并成一句「正常」。
// 2. **没测 ≠ 坏了**。矩阵里没探测的能力显示「未探测」，不显示成失败。
// 3. **未知不补零**。指标缺失显示「未记录」，不显示 0；覆盖率算不出来显示「—」。
// 4. **一个区块取数失败不得清空其它区块**（用 allSettled 分别兜错）——
//    P2 实测过：健康检查坏掉 ⇒ 整个列表空白，反而看不出真因在哪。
import { useCallback, useEffect, useState } from "react";
import {
  BUCKET_LABEL,
  BLOCKED_BY_LABEL,
  CAND_STATUS_LABEL,
  CAPABILITY_LABEL,
  CONFIG_STATE_LABEL,
  FEEDBACK_KIND_LABEL,
  MODE_LABEL,
  QUARANTINE_LABEL,
  STATUS_LABEL,
  TIER_LABEL,
  addCandidateFeedback,
  getCandidate,
  getDiscoveryHealth,
  listCandidates,
  listRounds,
  startDiscoveryRound,
  type Candidate,
  type CandidateDetail,
  type DiscoveryRound,
  type HealthReport,
  type PoolStats,
} from "../discoveryApi";
import {
  JOB_ACTIVE_STATUSES, JOB_STATUS_LABEL, cancelJob, getJob, listJobs, type JobDetail,
} from "../jobsApi";

/** 未知一律显示「—」；0 是有意义的数字，不能让位给它。 */
function num(value: number | null | undefined): string {
  return value === null || value === undefined ? "—" : String(value);
}

function pct(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  return `${(value * 100).toFixed(0)}%`;
}

function text(value: string | null | undefined): string {
  return value && value.trim() ? value : "—";
}

function label(map: Record<string, string>, key: string | null | undefined): string {
  if (!key) return "—";
  return map[key] ?? key;
}

const DIM_LABEL: Record<string, string> = {
  category_relation: "品类相关",
  audience_style: "人群调性",
  content_form: "内容形式",
  problem_transferable: "痛点可迁移",
  resource_reproducible: "资源可复现",
};

type LoadState = "loading" | "ok" | "failed";

export default function DiscoveryPool() {
  const [health, setHealth] = useState<HealthReport | null>(null);
  const [rounds, setRounds] = useState<DiscoveryRound[]>([]);
  // 各区块独立的取数状态：某一个坏了不能把别的区块一起判成失败
  const [healthState, setHealthState] = useState<LoadState>("loading");
  const [roundsState, setRoundsState] = useState<LoadState>("loading");
  const [healthErr, setHealthErr] = useState<string | null>(null);
  const [roundsErr, setRoundsErr] = useState<string | null>(null);

  const [items, setItems] = useState<Candidate[]>([]);
  const [pool, setPool] = useState<PoolStats | null>(null);
  const [listState, setListState] = useState<LoadState>("loading");
  const [listErr, setListErr] = useState<string | null>(null);

  // 筛选条件
  const [fTier, setFTier] = useState("");
  const [fStatus, setFStatus] = useState("");
  const [fQuarantined, setFQuarantined] = useState(false);

  const [detail, setDetail] = useState<CandidateDetail | null>(null);
  const [detailErr, setDetailErr] = useState<string | null>(null);
  const [detailBusy, setDetailBusy] = useState(false);
  const [toast, setToast] = useState<{ kind: "ok" | "err"; msg: string } | null>(null);

  // 反馈表单：理由必填（D-04 没有理由的拒绝无法复盘）
  const [fbKind, setFbKind] = useState("KEEP");
  const [fbPerson, setFbPerson] = useState("");
  const [fbReason, setFbReason] = useState("");
  const [fbBusy, setFbBusy] = useState(false);
  const [querySeeds, setQuerySeeds] = useState("");
  const [maxQueries, setMaxQueries] = useState(10);
  const [perQueryLimit, setPerQueryLimit] = useState(30);
  const [discoveryJob, setDiscoveryJob] = useState<JobDetail | null>(null);
  const [discoveryJobId, setDiscoveryJobId] = useState<string | null>(null);
  const [discoveryBusy, setDiscoveryBusy] = useState(false);
  const [discoveryErr, setDiscoveryErr] = useState<string | null>(null);
  const discoveryActive = discoveryJobId !== null &&
    (!discoveryJob || JOB_ACTIVE_STATUSES.includes(discoveryJob.status));

  const loadTop = useCallback(async () => {
    // 健康报告与轮次清单**互不依赖**，必须分开兜错。
    // 合成一个 Promise.all 的话，健康检查坏了会让轮次清单也变空白，
    // 而「哪一块坏了」这个信息恰恰是排查的入口（P2 任务中心的实测教训）。
    const [h, r] = await Promise.allSettled([
      getDiscoveryHealth(),
      listRounds(20),
    ]);

    if (h.status === "fulfilled") {
      setHealth(h.value);
      setHealthState("ok");
      setHealthErr(null);
    } else {
      setHealth(null);
      setHealthState("failed");
      setHealthErr(h.reason instanceof Error ? h.reason.message : String(h.reason));
    }

    if (r.status === "fulfilled") {
      setRounds(r.value.items);
      setRoundsState("ok");
      setRoundsErr(null);
    } else {
      setRounds([]);
      setRoundsState("failed");
      setRoundsErr(r.reason instanceof Error ? r.reason.message : String(r.reason));
    }
  }, []);

  const loadList = useCallback(async () => {
    setListState("loading");
    try {
      const body = await listCandidates({
        tier: fTier || undefined,
        status: fStatus || undefined,
        include_quarantined: fQuarantined || undefined,
        limit: 100,
      });
      setItems(body.items);
      setPool(body.pool);
      setListErr(null);
      setListState("ok");
    } catch (e) {
      setItems([]);
      setPool(null);
      setListErr(e instanceof Error ? e.message : String(e));
      setListState("failed");
    }
  }, [fTier, fStatus, fQuarantined]);

  useEffect(() => {
    void loadTop();
  }, [loadTop]);

  useEffect(() => {
    void loadList();
  }, [loadList]);

  useEffect(() => {
    let disposed = false;
    void listJobs({ limit: 200 }).then((result) => {
      if (disposed) return;
      const latest = result.items.find((job) => job.type === "discovery");
      if (latest) setDiscoveryJobId((current) => current ?? latest.id);
    }).catch((e) => {
      if (!disposed) setDiscoveryErr(e instanceof Error ? e.message : String(e));
    });
    return () => { disposed = true; };
  }, []);

  useEffect(() => {
    if (!discoveryJobId) return;
    let disposed = false;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const job = await getJob(discoveryJobId);
        if (disposed) return;
        setDiscoveryJob(job);
        setDiscoveryErr(null);
        if (!JOB_ACTIVE_STATUSES.includes(job.status)) {
          void loadTop();
          void loadList();
          return;
        }
      } catch (e) {
        if (disposed) return;
        setDiscoveryErr(e instanceof Error ? e.message : String(e));
      }
      timer = setTimeout(() => void poll(), 1500);
    };
    void poll();
    return () => { disposed = true; clearTimeout(timer); };
  }, [discoveryJobId, loadTop, loadList]);

  const submitDiscovery = async () => {
    const seeds = querySeeds.split(/[,，\n]/).map((value) => value.trim()).filter(Boolean);
    if (!seeds.length) {
      setDiscoveryErr("请输入至少一个商品或品类关键词");
      return;
    }
    setDiscoveryBusy(true);
    setDiscoveryErr(null);
    try {
      const submitted = await startDiscoveryRound({
        product_names: seeds, max_queries: maxQueries, per_query_limit: perQueryLimit,
      });
      setDiscoveryJob(null);
      setDiscoveryJobId(submitted.job_id);
    } catch (e) {
      setDiscoveryErr(e instanceof Error ? e.message : String(e));
    } finally {
      setDiscoveryBusy(false);
    }
  };

  const cancelDiscovery = async () => {
    if (!discoveryJobId) return;
    setDiscoveryBusy(true);
    try {
      await cancelJob(discoveryJobId);
      setDiscoveryJob(await getJob(discoveryJobId));
      setDiscoveryErr(null);
    } catch (e) {
      setDiscoveryErr(e instanceof Error ? e.message : String(e));
    } finally {
      setDiscoveryBusy(false);
    }
  };

  const openDetail = async (id: string) => {
    setDetailBusy(true);
    setDetailErr(null);
    setFbReason("");
    try {
      setDetail(await getCandidate(id));
    } catch (e) {
      setDetail(null);
      setDetailErr(e instanceof Error ? e.message : String(e));
    } finally {
      setDetailBusy(false);
    }
  };

  const submitFeedback = async () => {
    if (!detail) return;
    if (!fbPerson.trim()) {
      setToast({ kind: "err", msg: "请填「记录人」—— 反馈必须可追责。" });
      return;
    }
    if (!fbReason.trim()) {
      setToast({ kind: "err", msg: "请填理由 —— 没有理由的反馈无法复盘。" });
      return;
    }
    setFbBusy(true);
    try {
      const out = await addCandidateFeedback(detail.id, {
        kind: fbKind,
        person: fbPerson.trim(),
        reason: fbReason.trim(),
      });
      setFbReason("");
      // 反馈是追加的：把**服务端返回的**候选视图整体换上，
      // 而不是本地拼一个 —— 本地拼必与后端的现状字段口径漂移。
      //
      // 但"整体换上"不能是"整体丢掉"：服务端若漏了某个键（实测踩过：
      // 反馈回报体漏 `occurrences` ⇒ 命中记录被显示成"没有"），
      // 用展开合并保留前一份里有、回报体里没有的字段。
      // 真正的修法在服务端（两条路径共用同一详情构造器），这里是兜底。
      if (out.candidate) {
        const incoming = out.candidate;
        setDetail((prev) =>
          prev && prev.id === incoming.id ? { ...prev, ...incoming } : incoming);
      }
      await loadList();
      setToast({
        kind: "ok",
        msg: `已记录反馈（${label(FEEDBACK_KIND_LABEL, fbKind)}）${
          out.status_applied ? `，现状 → ${label(CAND_STATUS_LABEL, out.status_applied)}` : ""
        }；评分权重未被本次反馈改动。`,
      });
    } catch (e) {
      setToast({ kind: "err", msg: `记录失败：${e instanceof Error ? e.message : String(e)}` });
    } finally {
      setFbBusy(false);
    }
  };

  const cap = health?.capabilities ?? {};
  const autoOk = health?.auto_discovery_available === true;
  const internalOk = health?.internal_ok === true;
  const evidence = health?.evidence;
  // 防御性取值：后端换字段名时应当**显示为空**，而不是让整页崩掉
  // （2026-10-01 实测：读错字段名 ⇒ undefined.length ⇒ 整页白屏，
  //   连侧栏导航都没了。错误边界能兜住，但这里也不该主动去踩。）
  const channelList = health?.channels?.channels ?? [];

  return (
    <div className="page-stack">
      <div className="toolbar">
        <strong style={{ fontSize: 16 }}>自动发现与候选池</strong>
        <button
          className="btn"
          onClick={() => {
            // 「刷新」必须刷新**整页**。原来只刷新健康与轮次，候选列表依赖
            // 筛选条件的副作用，于是刚跑完一轮发现后点「刷新」，列表还是旧的
            // （2026-10-01 点测实测：补入真实轮次后点刷新，页面仍报「真实样本轮次 0」）。
            void loadTop();
            void loadList();
          }}
          disabled={healthState === "loading" || listState === "loading"}
        >
          刷新
        </button>
        <span className="tip" style={{ fontSize: 12, color: "var(--text-dim)" }}>
          发现由任务中心执行，浏览器遇到登录或人机验证时会等待人工处理
        </span>
      </div>

      <div className="card discovery-launch">
        <style>{`
          .discovery-launch { animation: discovery-appear 180ms ease-out; }
          .discovery-launch form { display: flex; flex-wrap: wrap; gap: 12px; align-items: end; }
          .discovery-launch label { display: flex; flex-direction: column; gap: 4px; }
          .discovery-launch input { min-height: 44px; font-size: 16px; max-width: 100%; }
          .discovery-launch button { min-height: 44px; min-width: 44px; transition: transform 150ms ease, opacity 150ms ease; }
          .discovery-launch button:hover { transform: scale(1.02); }
          .discovery-launch button:active { transform: scale(.98); }
          .discovery-launch [role="status"] { animation: discovery-appear 180ms ease-out; overflow-wrap: anywhere; }
          @keyframes discovery-appear { from { opacity: 0; transform: translateY(4px); } to { opacity: 1; transform: translateY(0); } }
          @media (prefers-reduced-motion: reduce) {
            .discovery-launch, .discovery-launch [role="status"] { animation: none; }
            .discovery-launch button { transition: none; transform: none; }
            .discovery-launch button:hover, .discovery-launch button:active { transform: none; }
          }
        `}</style>
        <div className="section-title" style={{ marginTop: 0 }}>发起一轮发现</div>
        <form onSubmit={(event) => { event.preventDefault(); void submitDiscovery(); }}>
          <label style={{ flex: "1 1 260px" }}>
            商品或品类关键词
            <input required aria-label="商品或品类关键词" placeholder="多个关键词用逗号分隔" value={querySeeds}
              onChange={(event) => setQuerySeeds(event.target.value)} />
          </label>
          <label>
            本轮请求上限
            <input type="number" min={1} max={10} required value={maxQueries} style={{ width: 130 }}
              onChange={(event) => setMaxQueries(event.target.valueAsNumber)} />
          </label>
          <label>
            每查询候选上限
            <input type="number" min={1} max={30} required value={perQueryLimit} style={{ width: 130 }}
              onChange={(event) => setPerQueryLimit(event.target.valueAsNumber)} />
          </label>
          <button type="submit" className="btn primary" disabled={discoveryBusy || discoveryActive}>
            {discoveryBusy ? "提交中" : "发起发现"}
          </button>
        </form>
        <div className="row-sub">沿用已启用的搜索和对标账号来源。浏览器会保留打开状态，登录或验证完成后可从任务中心继续。</div>
        {discoveryErr && <div role="alert" style={{ color: "var(--bad)", marginTop: 8 }}>{discoveryErr}</div>}
        {discoveryJobId && (
          <div role="status" aria-live="polite" style={{ marginTop: 12 }}>
            <span className="badge">{discoveryJob ? label(JOB_STATUS_LABEL, discoveryJob.status) : "读取作业状态"}</span>
            <span className="row-sub"> 作业 {discoveryJobId}</span>
            {discoveryJob?.error_message && <div style={{ color: "var(--bad)" }}>{discoveryJob.error_message}</div>}
            {discoveryJob?.ui_action && <div className="row-sub">下一步：{discoveryJob.ui_action}</div>}
            {discoveryJob?.status === "SUCCEEDED" && <div className="row-sub">本轮已完成，候选池与历史轮次已刷新</div>}
            {discoveryJob?.available_actions.includes("cancel") && (
              <button type="button" className="btn" style={{ marginTop: 8 }} disabled={discoveryBusy}
                onClick={() => void cancelDiscovery()}>取消本轮发现</button>
            )}
            {discoveryJob?.cancel_requested && <div className="row-sub">已请求取消，当前浏览器批次结束后停止</div>}
          </div>
        )}
      </div>

      {healthState === "failed" && (
        <div className="card" style={{ borderColor: "var(--bad)" }}>
          <div style={{ color: "var(--bad)", fontWeight: 600 }}>来源状态取不到（其它区块不受影响）</div>
          <div className="row-sub">{healthErr}</div>
        </div>
      )}

      {healthState === "loading" && !health && <div className="empty">加载中…</div>}

      {health && (
        <>
          {/* -------- 结论卡：三件事分开写，不合并 -------- */}
          <div className="card">
            <div className="section-title" style={{ marginTop: 0 }}>
              自动发现是否可用（判据：真实样本 + 能力实测）
            </div>
            <div style={{ display: "flex", flexWrap: "wrap", gap: 8, alignItems: "center" }}>
              <span
                className="badge"
                style={{
                  fontSize: 13, padding: "4px 12px",
                  background: autoOk ? "#0f3d1e" : "#3a2d08",
                  color: autoOk ? "var(--good)" : "var(--warn)",
                  borderColor: autoOk ? "var(--good)" : "var(--warn)",
                }}
              >
                {autoOk ? "自动发现可用" : "尚不可宣布自动发现可用"}
              </span>
              <span className="badge">
                内部链路：{internalOk ? "有实测可用能力" : "无实测可用能力"}
                {internalOk && !autoOk && "（但缺真实样本，不能顶真）"}
              </span>
              {evidence && (
                <span className="badge">
                  真实样本轮次 {evidence.rounds_with_real_samples} 个 · 最近一轮样本{" "}
                  {evidence.latest_sample_count}
                </span>
              )}
            </div>
            <div className="row-sub" style={{ marginTop: 6 }}>{evidence?.note}</div>

            <div className="section-title">四种能力实测</div>
            <div className="meta-grid" style={{ gridTemplateColumns: "1fr", gap: 6 }}>
              {["search", "list_author", "fetch_detail", "acquire_media"].map((name) => {
                const c = cap[name];
                return (
                  <div key={name} className="row-item" style={{ marginBottom: 4 }}>
                    <div className="row-main">
                      <strong style={{ minWidth: 130 }}>{label(CAPABILITY_LABEL, name)}</strong>
                      {c ? (
                        <>
                          <span className="badge" style={{
                            color: c.usable ? "var(--good)" : "var(--text-dim)",
                            borderColor: c.usable ? "var(--good)" : "var(--border)",
                          }}>
                            {label(STATUS_LABEL, c.status)}
                          </span>
                          {c.is_fixture && (
                            <span className="badge st-pending">夹具验证（不能作为可用依据）</span>
                          )}
                          {c.blocked_by && (
                            <span className="badge st-pending">
                              受限：{label(BLOCKED_BY_LABEL, c.blocked_by)}
                            </span>
                          )}
                        </>
                      ) : (
                        <span className="badge">未探测（不是失败）</span>
                      )}
                    </div>
                    {c && (
                      <div className="row-sub">
                        最近验证：{text(c.last_verified_at)}
                        {c.verify_query ? ` · 验证查询：${c.verify_query}` : ""}
                        {c.failure_reason ? ` · 原因：${c.failure_reason}` : ""}
                        {c.returned_fields.length
                          ? ` · 返回字段：${c.returned_fields.slice(0, 6).join("、")}${
                              c.returned_fields.length > 6 ? "…" : ""
                            }`
                          : " · 返回字段：未记录"}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          </div>

          {/* -------- 来源清单 + 降级决策 -------- */}
          <div className="card">
            <div className="section-title" style={{ marginTop: 0 }}>
              来源清单（含「只有名字、未配置」的记录）
            </div>
            <div style={{ display: "flex", flexWrap: "wrap", gap: 8, alignItems: "center" }}>
              <span className="badge">{label(MODE_LABEL, health.degrade.mode)}</span>
              {health.degrade.auto_discovery_blocked && (
                <span className="badge st-pending">自动发现验收被阻塞</span>
              )}
              <span className="badge">
                可用来源 {health.degrade.runnable_channels.length} 个 · 未配置{" "}
                {health.channels.not_configured.length} 个
              </span>
              <span className="badge">
                待研究任务：{health.research.open} / {health.research.total} 条未完成
              </span>
            </div>
            {(health.degrade.reason || health.degrade.next_step) && (
              <div className="row-sub" style={{ marginTop: 6 }}>
                {health.degrade.reason ?? ""}
                {health.degrade.next_step ? ` · 下一步：${health.degrade.next_step}` : ""}
              </div>
            )}

            <div style={{ marginTop: 8 }}>
              {channelList.length === 0 ? (
                <div className="empty">还没有登记来源</div>
              ) : (
                channelList.map((c) => (
                  <div key={c.channel_id} className="row-item">
                    <div className="row-main">
                      <strong>{text(c.display_name)}</strong>
                      <span className="badge">{c.kind}</span>
                      <span className={`badge ${c.runnable ? "st-ready" : "st-pending"}`}>
                        {label(CONFIG_STATE_LABEL, c.config_state)}
                      </span>
                      {c.status && <span className="badge">{label(STATUS_LABEL, c.status)}</span>}
                    </div>
                    <div className="row-sub">
                      账号/ID：{text(c.account_id)} · 链接：{text(c.url)}
                      {c.failure_reason ? ` · 失败原因：${c.failure_reason}` : ""}
                      {c.note ? ` · 备注：${c.note}` : ""}
                    </div>
                  </div>
                ))
              )}
            </div>
          </div>

          {/* -------- 候选池 -------- */}
          <div className="card">
            <div className="section-title" style={{ marginTop: 0 }}>
              候选池
              {pool && (
                <span style={{ fontWeight: 400 }}>
                  {" "}
                  · 共 {pool.total} 条（可标识 {pool.identifiable} · 隔离 {pool.quarantined}）
                </span>
              )}
            </div>

            {pool && pool.quarantined > 0 && (
              // 只给一个「隔离 N 条」的数字是不可处置的：得知道**为什么**隔离。
              <div className="row-sub" style={{ marginBottom: 8 }}>
                隔离原因：
                {Object.entries(pool.by_quarantine_reason).map(([k, n]) => (
                  <span className="badge st-pending" key={k}>
                    {label(QUARANTINE_LABEL, k)} × {n}
                  </span>
                ))}
                <br />
                勾选下面的开关可以看到这些条目本身。
              </div>
            )}

            <div className="toolbar">
              <select value={fTier} onChange={(e) => setFTier(e.target.value)}>
                <option value="">全部档位</option>
                {Object.entries(TIER_LABEL).map(([k, v]) => (
                  <option key={k} value={k}>{v}</option>
                ))}
              </select>
              <select value={fStatus} onChange={(e) => setFStatus(e.target.value)}>
                <option value="">全部现状</option>
                {Object.entries(CAND_STATUS_LABEL).map(([k, v]) => (
                  <option key={k} value={k}>{v}</option>
                ))}
              </select>
              <label style={{ fontSize: 12, color: "var(--text-dim)" }}>
                <input
                  type="checkbox"
                  checked={fQuarantined}
                  onChange={(e) => setFQuarantined(e.target.checked)}
                />{" "}
                显示隔离条目（来源给了但没法用）
              </label>
            </div>

            {listState === "loading" && <div className="empty">加载中…</div>}
            {listState === "failed" && (
              <div className="row-item" style={{ borderColor: "var(--bad)" }}>
                <div style={{ color: "var(--bad)" }}>候选列表取不到</div>
                <div className="row-sub">{listErr}</div>
              </div>
            )}
            {listState === "ok" && items.length === 0 && (
              <div className="empty">
                这个筛选条件下没有候选。
                {pool && pool.total === 0 && (
                  <div style={{ marginTop: 6, fontSize: 12 }}>
                    池子是空的 —— 说明还没跑过发现轮次，而不是「没有可拍的品」。
                  </div>
                )}
              </div>
            )}

            {items.map((c) => (
              <div key={c.id} className="row-item">
                <div className="row-main">
                  <button
                    className="btn sm"
                    onClick={() => void openDetail(c.id)}
                    disabled={detailBusy}
                  >
                    {c.quarantined ? "（隔离）" : ""}
                    {text(c.title).slice(0, 46)}
                  </button>
                  <span className="badge">{label(TIER_LABEL, c.tier)}</span>
                  <span className="badge">{label(CAND_STATUS_LABEL, c.status)}</span>
                  {c.deep_dive_bucket && (
                    <span className="badge layer">{label(BUCKET_LABEL, c.deep_dive_bucket)}</span>
                  )}
                  {c.quarantined && (
                    <span className="badge st-pending">
                      隔离：{label(QUARANTINE_LABEL, c.quarantine_reason)}
                    </span>
                  )}
                </div>
                <div className="row-sub">
                  平台 {c.platform} · 视频 ID {text(c.platform_video_id)} · 作者{" "}
                  {text(c.author_name)}（{text(c.author_id)}）· 发布 {text(c.published_at)}
                  <br />
                  点赞 {num(c.metrics.like_count)} · 评论 {num(c.metrics.comment_count)} · 收藏{" "}
                  {num(c.metrics.collect_count)} · 命中 {c.occurrence_count} 次
                  {c.matched_by.length ? ` · 原因：${c.matched_by.join("、")}` : ""}
                </div>
              </div>
            ))}
          </div>

          {/* -------- 候选详情 -------- */}
          {(detail || detailErr) && (
            <div className="card">
              <div className="section-title" style={{ marginTop: 0 }}>
                候选详情
                <button
                  className="btn sm"
                  style={{ marginLeft: 10 }}
                  onClick={() => {
                    setDetail(null);
                    setDetailErr(null);
                  }}
                >
                  收起
                </button>
              </div>

              {detailErr && <div style={{ color: "var(--bad)" }}>{detailErr}</div>}

              {detail && (
                <>
                  <div style={{ fontSize: 15, fontWeight: 600 }}>{text(detail.title)}</div>
                  <div className="row-sub">
                    {detail.platform} / {text(detail.platform_video_id)} · 作者{" "}
                    {text(detail.author_name)} · 发布 {text(detail.published_at)}
                    {detail.source_url ? ` · ${detail.source_url}` : ""}
                  </div>

                  {/* 分数与覆盖率**分开**呈现（T14），谁也不许顶替谁 */}
                  <div className="section-title">适配分与覆盖率（两个数，分开看）</div>
                  <div className="meta-grid">
                    <div className="k">归一化适配分</div>
                    <div className="v">{num(detail.adaptation?.normalized)}</div>
                    <div className="k">字段覆盖率（本次采集拿到多少字段）</div>
                    <div className="v">{pct(detail.coverage_ratio)}</div>
                    <div className="k">适配覆盖率（多少评分维度有证据）</div>
                    <div className="v">
                      {detail.adaptation_coverage === null ||
                      detail.adaptation_coverage === undefined
                        ? "—"
                        : `${detail.adaptation_coverage}%`}
                    </div>
                    <div className="k">缺失维度</div>
                    <div className="v">
                      {detail.unknown_dimensions.length
                        ? detail.unknown_dimensions.join("、")
                        : "无"}
                    </div>
                    <div className="k">表现分档</div>
                    <div className="v">
                      {detail.performance?.band
                        ? `${detail.performance.band}${
                            detail.performance.reason ? `（${detail.performance.reason}）` : ""
                          }`
                        : "—"}
                    </div>
                    <div className="k">样本类型</div>
                    <div className="v">
                      {detail.sample_kind === "HOT_CANDIDATE"
                        ? "高互动候选"
                        : detail.sample_kind === "MANUAL_TRIAL"
                          ? "待人工试验"
                          : text(detail.sample_kind)}
                    </div>
                    {/* 指标与分数同表：未知一律「—」，绝不补 0。
                        「0 次播放」和「没记录到播放数」是两件不同的事。 */}
                    <div className="k">点赞</div>
                    <div className="v">{num(detail.metrics.like_count)}</div>
                    <div className="k">评论</div>
                    <div className="v">{num(detail.metrics.comment_count)}</div>
                    <div className="k">收藏</div>
                    <div className="v">{num(detail.metrics.collect_count)}</div>
                    <div className="k">分享</div>
                    <div className="v">{num(detail.metrics.share_count)}</div>
                    <div className="k">播放</div>
                    <div className="v">{num(detail.metrics.play_count)}</div>
                    <div className="k">时长(ms)</div>
                    <div className="v">{num(detail.metrics.duration_ms)}</div>
                  </div>
                  <div className="row-sub">
                    指标里的「—」是「未记录」，不是 0；「0 次播放」与「没记录到播放数」
                    是两件事，处置方式也不同。
                  </div>

                  {detail.adaptation && Object.keys(detail.adaptation.dimensions).length > 0 && (
                    <>
                      <div className="section-title">维度明细</div>
                      {Object.entries(detail.adaptation.dimensions).map(([k, d]) => (
                        <div key={k} className="row-item">
                          <div className="row-main">
                            <strong style={{ minWidth: 110 }}>{DIM_LABEL[k] ?? k}</strong>
                            <span className="badge">
                              {d.score === null
                                ? "未知（未按 0 计）"
                                : `${d.score} / ${num(d.max)}`}
                            </span>
                          </div>
                          <div className="row-sub">{text(d.reason)}</div>
                        </div>
                      ))}
                    </>
                  )}

                  <div className="section-title">为什么进候选</div>
                  {detail.why_recommended.length ? (
                    detail.why_recommended.map((w, i) => (
                      <div className="hint-item" key={i}>
                        <span>{w}</span>
                      </div>
                    ))
                  ) : (
                    <div className="row-sub">未记录理由（不等于「没有理由」）。</div>
                  )}

                  {detail.missing_evidence.length > 0 && (
                    <>
                      <div className="section-title">还缺哪些证据</div>
                      <div>
                        {detail.missing_evidence.map((m) => (
                          <span className="badge st-pending" key={m}>
                            {DIM_LABEL[m] ?? m}
                          </span>
                        ))}
                      </div>
                    </>
                  )}

                  <div className="section-title">命中记录（重复发现保留痕迹）</div>
                  {(detail.occurrences ?? []).map((o) => (
                    <div className="row-item" key={o.id}>
                      <div className="row-main">
                        <span className="badge">{o.channel}</span>
                        <span className="badge">{text(o.query_text)}</span>
                        {o.is_fixture && <span className="badge st-pending">夹具</span>}
                        <span style={{ fontSize: 11, color: "var(--text-dim)" }}>
                          {text(o.captured_at)}
                        </span>
                      </div>
                      <div className="row-sub">
                        匹配：{o.matched_by.length ? o.matched_by.join("、") : "—"}
                      </div>
                    </div>
                  ))}
                  {(detail.occurrences ?? []).length === 0 && (
                    <div className="row-sub">没有命中记录。</div>
                  )}

                  <div className="section-title">人工反馈（追加记录，不覆盖历史）</div>
                  {(detail.feedback ?? []).map((f) => (
                    <div className="row-item" key={f.id}>
                      <div className="row-main">
                        <span className="badge">{label(FEEDBACK_KIND_LABEL, f.kind)}</span>
                        <span style={{ fontSize: 11, color: "var(--text-dim)" }}>
                          {f.person} · {text(f.created_at)}
                        </span>
                      </div>
                      <div className="row-sub">{f.reason}</div>
                    </div>
                  ))}
                  {(detail.feedback ?? []).length === 0 && (
                    <div className="row-sub">还没有反馈。</div>
                  )}

                  <div className="batch-bar" style={{ marginTop: 10 }}>
                    <select value={fbKind} onChange={(e) => setFbKind(e.target.value)}>
                      {Object.entries(FEEDBACK_KIND_LABEL).map(([k, v]) => (
                        <option key={k} value={k}>{v}</option>
                      ))}
                    </select>
                    <input
                      placeholder="记录人（必填）"
                      value={fbPerson}
                      onChange={(e) => setFbPerson(e.target.value)}
                      style={{ width: 130 }}
                    />
                    <input
                      placeholder="理由（必填）"
                      value={fbReason}
                      onChange={(e) => setFbReason(e.target.value)}
                      style={{ width: 280 }}
                    />
                    <button className="btn primary" onClick={() => void submitFeedback()} disabled={fbBusy}>
                      记录反馈
                    </button>
                    <span className="tip">反馈只改现状，不改评分权重</span>
                  </div>
                </>
              )}
            </div>
          )}

          {/* -------- 历史轮次 -------- */}
          <div className="card">
            <div className="section-title" style={{ marginTop: 0 }}>
              历史轮次
              <span style={{ fontWeight: 400 }}> （夹具轮次不能用来宣布自动发现可用）</span>
            </div>
            {roundsState === "failed" && (
              <div style={{ color: "var(--bad)" }}>轮次取不到：{roundsErr}</div>
            )}
            {roundsState === "ok" && rounds.length === 0 && (
              <div className="empty">还没有跑过发现轮次。</div>
            )}
            {rounds.map((r) => (
              <div key={r.id} className="row-item">
                <div className="row-main">
                  <span className="badge">{label(MODE_LABEL, r.mode)}</span>
                  <span className="badge">{r.status}</span>
                  {r.is_fixture ? (
                    <span className="badge st-pending">夹具轮次</span>
                  ) : (
                    <span className="badge st-ready">真实轮次</span>
                  )}
                  {r.stop_reason && <span className="badge">收尾：{r.stop_reason}</span>}
                  <span style={{ fontSize: 11, color: "var(--text-dim)" }}>{text(r.started_at)}</span>
                </div>
                <div className="row-sub">
                  查询 {r.queries.length} 条{r.queries.length ? `（${r.queries.join("、")}）` : ""} ·
                  池内可标识 {r.independent_sample_count} 条 · 隔离 {r.quarantined_count} 条 ·
                  命中 {r.occurrence_count} 次
                  {r.degrade_reason ? ` · 降级说明：${r.degrade_reason}` : ""}
                </div>
              </div>
            ))}
          </div>
        </>
      )}

      {toast && (
        <div className={`toast ${toast.kind}`} onClick={() => setToast(null)}>
          {toast.msg}
        </div>
      )}
    </div>
  );
}
