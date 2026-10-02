// 参考视频拆解与模板（P4；关卡原文："人能点开模板里的每个关键判断，
// 看到对应视频与时间片，**且知道哪些是观察、哪些是推断、哪些是未决**"）。
//
// 显示原则（对应铁律，不是 UI 偏好）：
// 1. **三分类必须分开显示**。观察（听到/看到的，带证据来源）、
//    推断（规则给的角色、参考视频的主张）、未决（看不了/没看清）
//    各自成块、各自上色。混在一句话里，人就分不出"这是看到的还是猜的"。
// 2. **未知不补零**。`null` 显示「—」；`NO_SPEECH` / `UNAVAILABLE` 按原值显示，
//    绝不在界面上翻成「失败」—— 它们本来就是**成功**或**没做**。
// 3. **空证据的段要标 hypothesis**。它不计共性，界面上必须看得出来。
// 4. **观察版不能装成能用的模板**。`required` 为空时明确写「本版没有必做项」，
//    而不是留一块空白让人以为"这里没数据"。
//
// ⚠️ JSX 里**不解析 markdown**：文案中的 `**加粗**` 会被原样显示成星号。
//    本文件已在 6 处踩到（界面上真的出现了 `**`），一律改用 `<strong>`。
//    这不是排版洁癖 —— 业主看到的"界面"就是这些字符。
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  EVIDENCE_LABEL,
  LEVEL_LABEL,
  ROLE_LABEL,
  STATUS_LABEL,
  TRANSCRIPT_LABEL,
  UNRESOLVED_LABEL,
  VISION_LABEL,
  acquireReference,
  createReference,
  createTemplateFamily,
  extractTemplate,
  frameUrl,
  getBreakdown,
  getTemplateVersion,
  listBreakdowns,
  listReferences,
  listTemplateFamilies,
  mediaUrl,
  startBreakdown,
  transitionTemplate,
  type BreakdownListItem,
  type BreakdownView,
  type Reference,
  type TemplateFamily,
  type TemplateVersionDetail,
} from "../multimodalApi";
// 作业状态文案与作业中心**共用一份**（单一来源在 jobsApi.ts）。
// 拆解页从这里 import，而不是自己写一套"成功/失败"的中文。
import { JOB_STATUS_LABEL, getJob } from "../jobsApi";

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

function ms(value: number | null | undefined): string {
  if (value === null || value === undefined) return "—";
  const s = value / 1000;
  const m = Math.floor(s / 60);
  const rest = (s - m * 60).toFixed(1).padStart(4, "0");
  return `${m}:${rest}`;
}

function shortId(id: string | null | undefined): string {
  return id ? id.slice(0, 8) : "—";
}

const LEVEL_CLASS: Record<string, string> = {
  STRONG: "st-ready",
  WEAK: "st-pending",
  INSUFFICIENT: "st-upload",
};

export default function MultimodalBreakdown() {
  const [references, setReferences] = useState<Reference[]>([]);
  const [refId, setRefId] = useState<string>("");
  const [versions, setVersions] = useState<BreakdownListItem[]>([]);
  const [bdId, setBdId] = useState<string>("");
  const [view, setView] = useState<BreakdownView | null>(null);
  const [segIdx, setSegIdx] = useState<number>(-1);
  const [frame, setFrame] = useState<{ url: string; caption: string } | null>(null);
  const [busy, setBusy] = useState<string>("");
  const [msg, setMsg] = useState<string>("");
  const [err, setErr] = useState<string>("");

  // 模板侧
  const [families, setFamilies] = useState<TemplateFamily[]>([]);
  const [famId, setFamId] = useState<string>("");
  const [detail, setDetail] = useState<TemplateVersionDetail | null>(null);
  const [reason, setReason] = useState("");
  const [person, setPerson] = useState("");
  // ⚠️ 建族与登记参考视频是两件事，**不能共用一个状态对象**：
  // 曾经共用的结果是"标题"输入框绑在 `category` 上、占位符与字段名对不上。
  const [newFam, setNewFam] = useState({ name: "", category: "配饰", mechanism: "佩戴体验", presentation: "口播+特写" });
  const [newRef, setNewRef] = useState({ platform_video_id: "", title: "", author_id: "" });

  const videoRef = useRef<HTMLVideoElement | null>(null);

  const loadReferences = useCallback(async () => {
    try {
      const r = await listReferences();
      setReferences(r.items);
      if (!refId && r.items.length > 0) setRefId(r.items[0].id);
    } catch (e) {
      setErr((e as Error).message);
    }
  }, [refId]);

  const loadFamilies = useCallback(async () => {
    try {
      const r = await listTemplateFamilies();
      setFamilies(r.items);
      if (!famId && r.items.length > 0) setFamId(r.items[0].id);
    } catch (e) {
      setErr((e as Error).message);
    }
  }, [famId]);

  useEffect(() => {
    void loadReferences();
    void loadFamilies();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (!refId) return;
    void listBreakdowns(refId).then((r) => {
      setVersions(r.items);
      setBdId(r.items.length > 0 ? r.items[0].id : "");
    }).catch((e: Error) => setErr(e.message));
  }, [refId]);

  useEffect(() => {
    if (!bdId) {
      setView(null);
      return;
    }
    void getBreakdown(bdId).then((v) => {
      setView(v);
      setSegIdx(v.segments.length > 0 ? 0 : -1);
    }).catch((e: Error) => setErr(e.message));
  }, [bdId]);

  useEffect(() => {
    if (!famId) {
      setDetail(null);
      return;
    }
    const fam = families.find((f) => f.id === famId);
    const vid = fam?.latest?.id;
    if (!vid) {
      setDetail(null);
      return;
    }
    void getTemplateVersion(vid).then(setDetail).catch((e: Error) => setErr(e.message));
  }, [famId, families]);

  const current = references.find((r) => r.id === refId) ?? null;
  const seg = view && segIdx >= 0 ? view.segments[segIdx] : null;

  const jumpTo = (msValue: number) => {
    const v = videoRef.current;
    if (!v) return;
    v.currentTime = Math.max(0, msValue / 1000 + 0.05); // 稍微越过分界，避免落在空档
    void v.play().catch(() => undefined);
  };

  const doAcquire = async () => {
    if (!refId) return;
    setBusy("acquire");
    setErr("");
    try {
      const r = await acquireReference(refId);
      setMsg(`导入结果：${r.state} —— ${r.note}`);
      await loadReferences();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy("");
    }
  };

  const doBreakdown = async () => {
    if (!refId) return;
    setBusy("breakdown");
    setErr("");
    setMsg("");
    try {
      const r = await startBreakdown(refId, { input_version: 1 });
      if (r.reused && r.breakdown_id) {
        setMsg(`命中已有拆解（同一输入）⇒ 直接复用 v${r.version}`);
        setBdId(r.breakdown_id);
      } else if (r.job_id) {
        setMsg(`拆解已提交到作业中心（作业 ${shortId(r.job_id)}），正在轮询…`);
        await pollJob(r.job_id);
      }
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy("");
    }
  };

  /** 轮询**持久作业**（不是旧的进程内任务队列）。
   *
   * 为什么值得改这一次：旧的任务队列是进程内线程池，后端一重启，
   * 那条"执行中"的行就永远停在"执行中" —— 界面上看不出来，人只能干等。
   * 换成作业中心之后，同一个动作在后端重启后会**自己接着跑完**，
   * 而且失败/待人工/等待重试这些状态在界面上是**分开**的（不再混成一句"失败"）。
   */
  const pollJob = async (jobId: string) => {
    const terminalFailure = ["FAILED", "CANCELLED", "PARTIAL"];
    for (let i = 0; i < 300; i += 1) {
      await new Promise((res) => setTimeout(res, 1500));
      const job = await getJob(jobId);
      const label = JOB_STATUS_LABEL[job.status] ?? job.status;

      if (job.status === "SUCCEEDED") {
        const result = (job.summary?.result ?? null) as {
          breakdown_id?: string;
          segments?: number;
          evidence?: number;
        } | null;
        const bid = result?.breakdown_id;
        setMsg(
          `拆解完成${bid ? `（${shortId(bid)}` +
            (result?.segments != null ? ` · ${result.segments} 段 / ${result.evidence} 证据` : "") +
            "）" : ""}`,
        );
        const list = await listBreakdowns(refId);
        setVersions(list.items);
        if (bid) setBdId(bid);
        return;
      }
      if (terminalFailure.includes(job.status)) {
        // 错误码与"该做什么"来自服务端的分类表，界面不自己编文案
        setErr(`拆解${label}：${job.error_message ?? "未知原因"}` +
          (job.ui_action ? `（${job.ui_action}）` : ""));
        return;
      }
      if (job.status === "WAITING_INPUT") {
        // 待人工 ≠ 失败：它是**停在等一个人**。两者混成一句会让业主以为要重提。
        setErr(`拆解停在「${label}」：${job.error_message ?? "需要人工处理"}` +
          (job.ui_action ? `（${job.ui_action}）` : "") +
          " —— 处理后可到「作业中心」放回队列，不用重新提交");
        return;
      }
      setMsg(`拆解中（${label}）${job.active_stage ? ` · 阶段：${job.active_stage}` : ""}`);
    }
    setErr("轮询超时：作业仍在跑。可到「作业中心」查看 —— 后端重启后它会自己继续");
  };

  const doExtract = async () => {
    if (!famId || !bdId) return;
    setBusy("extract");
    setErr("");
    try {
      const r = await extractTemplate(famId, { sample_ids: [bdId] });
      setMsg(`${r.is_observation ? "样本门槛未过 ⇒ 出的观察版" : "门槛已过 ⇒ 候选版"}：v${r.version.version}`);
      await loadFamilies();
      const d = await getTemplateVersion(r.version.id);
      setDetail(d);
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy("");
    }
  };

  const doCreateFamily = async () => {
    setErr("");
    setBusy("family");
    try {
      const r = await createTemplateFamily({
        category: newFam.category,
        mechanism: newFam.mechanism,
        presentation: newFam.presentation,
        name: newFam.name || null,
      });
      setMsg(r.created ? `已新建族：${r.family.name}` : `复用已有族：${r.family.name}`);
      await loadFamilies();
      setFamId(r.family.id);
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy("");
    }
  };

  const doTransition = async (target: string) => {
    if (!detail) return;
    setBusy("transition");
    setErr("");
    try {
      const r = await transitionTemplate(detail.version.id, {
        target_state: target,
        reason,
        person: person || null,
        expected_version: detail.version.version,
      });
      setMsg(`已迁移：${r.from_status} → ${r.to_status}`);
      setReason("");
      const d = await getTemplateVersion(detail.version.id);
      setDetail(d);
      await loadFamilies();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy("");
    }
  };

  const evidenceById = useMemo(() => {
    const m = new Map<string, BreakdownView["evidence"][number]>();
    for (const e of view?.evidence ?? []) m.set(e.id, e);
    return m;
  }, [view]);

  return (
    <div className="page-stack">
      <div className="toolbar">
        <strong>参考视频拆解</strong>
        <select value={refId} onChange={(e) => setRefId(e.target.value)}>
          <option value="">（选择参考视频）</option>
          {references.map((r) => (
            <option key={r.id} value={r.id}>
              {r.title ?? r.platform_video_id} · {r.author_id ?? "无作者"}
              {r.is_synthetic ? " · 合成夹具" : ""}
              {r.media_available ? "" : " · 媒体未就位"}
            </option>
          ))}
        </select>
        <button className="btn" disabled={!refId || busy === "acquire"} onClick={doAcquire}>
          导入媒体
        </button>
        <button className="btn" disabled={!refId || busy === "breakdown"} onClick={doBreakdown}>
          开始拆解
        </button>
        <select value={bdId} onChange={(e) => setBdId(e.target.value)}>
          <option value="">（选择拆解版本）</option>
          {versions.map((v) => (
            <option key={v.id} value={v.id}>
              v{v.version} · {v.segments}段 / {v.evidence}证据 · {v.status}
              {v.revision_of ? " · 修订版" : ""}
            </option>
          ))}
        </select>
      </div>

      {msg && <div className="toast">{msg}</div>}
      {err && <div className="toast" style={{ borderColor: "#c0392b", color: "#c0392b" }}>{err}</div>}

      {!view && (
        <div className="empty">
          还没有可显示的拆解：先「导入媒体」再「开始拆解」。
          <br />
          <span style={{ opacity: 0.7 }}>
            「导入媒体」会在服务端的受管导入目录里按平台视频号找文件 ——
            界面上不传路径，找不到时状态是 <code>UNAVAILABLE</code>（不是失败）。
          </span>
        </div>
      )}

      {view && (
        <>
          <div className="card">
            <div className="section-title">
              拆解 v{view.breakdown.version} · {shortId(view.breakdown.id)}
              <span style={{ float: "right", fontWeight: 400, opacity: 0.8 }}>
                同视频共 {num(view.sibling_versions)} 个版本
              </span>
            </div>
            <div className="meta-grid">
              <span>媒体时长：{ms(view.breakdown.duration_ms)}</span>
              <span>转写：{label(TRANSCRIPT_LABEL, view.breakdown.transcript_status)}</span>
              <span>画面观测：{label(VISION_LABEL, view.breakdown.vision_status)}</span>
              <span>结构段：{view.counts.segments}</span>
              <span>证据：{view.counts.evidence}</span>
              <span>未决：{view.counts.unresolved}</span>
              <span>仅假设（不计共性）：{view.counts.hypotheses}</span>
              <span>输入版本：v{view.breakdown.input_version}</span>
            </div>
            <div style={{ opacity: 0.75, fontSize: 12, marginTop: 6 }}>
              版本不可变：人工改一处口播 ⇒ 抬 input_version 重新拆解产生新版本，旧版按 id 继续可看。
              {view.breakdown.revision_reason ? ` 本版原因：${view.breakdown.revision_reason}` : ""}
            </div>
          </div>

          <div className="grid" style={{ gridTemplateColumns: "minmax(280px, 1fr) minmax(260px, 1fr)" }}>
            <div className="card">
              <div className="section-title">视频（点右侧段落可跳转）</div>
              <video
                ref={videoRef}
                src={mediaUrl(view.breakdown.reference_id)}
                controls
                style={{ width: "100%", maxHeight: 380, background: "#000" }}
              />
              {frame && (
                <div style={{ marginTop: 8 }}>
                  <div className="section-title" style={{ fontSize: 13 }}>
                    {frame.caption}
                    <button className="btn" style={{ float: "right" }} onClick={() => setFrame(null)}>
                      关闭
                    </button>
                  </div>
                  <img src={frame.url} alt={frame.caption} style={{ width: "100%" }} />
                </div>
              )}
            </div>

            <div className="card">
              <div className="section-title">结构时间轴（{view.segments.length} 段）</div>
              <div style={{ maxHeight: 420, overflow: "auto" }}>
                {view.segments.map((s, i) => (
                  <div
                    key={s.segment_id}
                    className="row-item"
                    onClick={() => {
                      setSegIdx(i);
                      jumpTo(s.start_ms);
                    }}
                    style={{
                      cursor: "pointer",
                      borderLeft: `4px solid ${
                        s.is_hypothesis ? "#7f8c8d" : s.unresolved.issues.length > 0 ? "#e67e22" : "#2ecc71"
                      }`,
                      background: i === segIdx ? "rgba(52,152,219,0.12)" : undefined,
                    }}
                  >
                    <div>
                      <strong>{ms(s.start_ms)} – {ms(s.end_ms)}</strong>{" "}
                      <span className="badge">{label(ROLE_LABEL, s.inference.role)}</span>
                      {s.is_hypothesis && <span className="badge">仅假设</span>}
                      {s.unresolved.issues.length > 0 && (
                        <span className="badge">{s.unresolved.issues.length} 项未决</span>
                      )}
                    </div>
                    <div style={{ fontSize: 12, opacity: 0.85 }}>
                      {(s.observation.spoken_text || s.observation.onscreen_text || "（无文本）").slice(0, 60)}
                    </div>
                  </div>
                ))}
              </div>
            </div>
          </div>

          {seg && (
            <div className="grid" style={{ gridTemplateColumns: "repeat(3, minmax(220px, 1fr))" }}>
              <div className="card">
                <div className="section-title">观察（听到/看到的）</div>
                <div style={{ fontSize: 13, lineHeight: 1.7 }}>
                  <div>
                    <span className="badge">口播{sourcesMark(seg.observation.sources.spoken_text)}</span>{" "}
                    {text(seg.observation.spoken_text)}
                  </div>
                  <div>
                    <span className="badge">屏上文字{sourcesMark(seg.observation.sources.onscreen_text)}</span>{" "}
                    {text(seg.observation.onscreen_text)}
                  </div>
                  <div>
                    <span className="badge">画面{sourcesMark(seg.observation.sources.visual_description)}</span>{" "}
                    {text(seg.observation.visual_description)}
                  </div>
                </div>
                <div style={{ fontSize: 12, opacity: 0.7, marginTop: 6 }}>
                  「缺证据」表示该字段没有对应种类的证据支撑，不是"内容为空"。
                </div>
              </div>

              <div className="card">
                <div className="section-title">推断（规则给的，不是看到的）</div>
                <div style={{ fontSize: 13, lineHeight: 1.7 }}>
                  <div>
                    结构角色：<strong>{label(ROLE_LABEL, seg.inference.role)}</strong>{" "}
                    <span className="badge">依据：{text(seg.inference.role_basis)}</span>
                  </div>
                  <div>
                    卖点（<strong>参考视频的主张</strong>，非本店事实）：
                    {seg.inference.claimed_benefits.length > 0
                      ? seg.inference.claimed_benefits.join("、")
                      : "—"}
                  </div>
                </div>
                <div style={{ fontSize: 12, opacity: 0.7, marginTop: 6 }}>
                  角色由规则推导（role_basis 为规则名），不是"模型看清了"。
                </div>
              </div>

              <div className="card">
                <div className="section-title">未决（看不了 / 没看清）</div>
                {seg.unresolved.issues.length === 0 && seg.unresolved.uncertainties.length === 0 ? (
                  <div className="empty">本段无未决事项</div>
                ) : (
                  <div style={{ fontSize: 13, lineHeight: 1.7 }}>
                    {seg.unresolved.issues.map((it, k) => (
                      <div key={k}>
                        <span className="badge">{label(UNRESOLVED_LABEL, it.kind)}</span> {it.detail}
                      </div>
                    ))}
                    {seg.unresolved.uncertainties.map((u, k) => (
                      <div key={`u${k}`} style={{ opacity: 0.85 }}>· {u}</div>
                    ))}
                  </div>
                )}
              </div>
            </div>
          )}

          {seg && (
            <div className="card">
              <div className="section-title">
                本段证据（{seg.evidence_ids.length} 条）—— 每个判断都能点回它的依据
              </div>
              {seg.evidence_ids.length === 0 ? (
                <div className="empty">
                  本段<strong>没有任何证据</strong> ⇒ 只能作假设，不计入共性统计
                </div>
              ) : (
                <div>
                  {seg.evidence_ids.map((eid) => {
                    const e = evidenceById.get(eid);
                    if (!e) return <div key={eid} className="row-item">证据 {shortId(eid)}（未在本次返回中）</div>;
                    return (
                      <div key={eid} className="row-item">
                        <div>
                          <span className="badge">{label(EVIDENCE_LABEL, e.kind)}</span>{" "}
                          {ms(e.start_ms)} – {ms(e.end_ms)}{" "}
                          <span style={{ opacity: 0.7, fontSize: 12 }}>
                            产出者：{text(e.producer_version)}
                          </span>
                          {e.artifact_kind === "IMAGE" && (
                            <button
                              className="btn"
                              style={{ float: "right" }}
                              onClick={() =>
                                setFrame({
                                  url: frameUrl(view.breakdown.reference_id, e.id),
                                  caption: `${label(EVIDENCE_LABEL, e.kind)} @ ${ms(e.start_ms)}`,
                                })
                              }
                            >
                              看这一帧
                            </button>
                          )}
                          {e.artifact_kind === "MEDIA" && (
                            <button
                              className="btn"
                              style={{ float: "right" }}
                              onClick={() => jumpTo(e.start_ms)}
                            >
                              跳到该处
                            </button>
                          )}
                        </div>
                        <div style={{ fontSize: 13 }}>{text(e.text)}</div>
                        {e.note && <div style={{ fontSize: 12, opacity: 0.7 }}>note: {e.note}</div>}
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          )}

          {view.unresolved.length > 0 && (
            <div className="card">
              <div className="section-title">整段拆解的未决事项（不挂在具体某一段上的）</div>
              {view.unresolved.map((u, i) => (
                <div key={i} className="row-item">
                  <span className="badge">{label(UNRESOLVED_LABEL, u.kind)}</span> {u.detail}
                </div>
              ))}
            </div>
          )}
        </>
      )}

      {/* ------------------------------------------------------------ 模板 */}
      <div className="card">
        <div className="section-title">模板（按内容键分组；名字可改，不是唯一键）</div>
        <div className="toolbar">
          <select value={famId} onChange={(e) => setFamId(e.target.value)}>
            <option value="">（选择模板族）</option>
            {families.map((f) => (
              <option key={f.id} value={f.id}>
                {f.name} · {f.group_key.category}/{f.group_key.mechanism}/{f.group_key.presentation}
                {" · "}
                {f.version_count} 个版本
              </option>
            ))}
          </select>
          <button className="btn" disabled={!famId || !bdId || busy === "extract"} onClick={doExtract}>
            用当前拆解抽一次模板
          </button>
        </div>
        {/* 建族入口：extract 要求族已存在，没有这条路，全新库上永远出不了第一版模板 */}
        <div className="toolbar" style={{ marginTop: 6 }}>
          <input
            placeholder="分类（如 配饰）"
            value={newFam.category}
            onChange={(e) => setNewFam({ ...newFam, category: e.target.value })}
          />
          <input
            placeholder="机制（如 佩戴体验）"
            value={newFam.mechanism}
            onChange={(e) => setNewFam({ ...newFam, mechanism: e.target.value })}
          />
          <input
            placeholder="呈现（如 口播+特写）"
            value={newFam.presentation}
            onChange={(e) => setNewFam({ ...newFam, presentation: e.target.value })}
          />
          <input
            placeholder="族名（可留空，按内容键拼）"
            value={newFam.name}
            onChange={(e) => setNewFam({ ...newFam, name: e.target.value })}
          />
          <button
            className="btn"
            disabled={!newFam.category || !newFam.mechanism || !newFam.presentation || busy === "family"}
            onClick={doCreateFamily}
          >
            取用/新建族
          </button>
        </div>
        <div style={{ fontSize: 12, opacity: 0.75 }}>
          幂等键是<strong>内容键</strong>（分类/机制/呈现）不是名字：同键改名是同一个族，
          名字不同但键不同就是两个族。
        </div>

        {!detail && <div className="empty">这个族还没有版本（或用当前拆解抽一次看看门槛会怎么判）。</div>}

        {detail && (
          <>
            <div className="meta-grid">
              <span>版本：v{detail.version.version}</span>
              <span>状态：{label(STATUS_LABEL, detail.version.status)}</span>
              <span>样本：{detail.version.sample_ids.length} 条</span>
              <span>独立视频：{num((detail.version.evidence_summary?.unique_videos as number) ?? null)}</span>
              <span>作者：{num((detail.version.evidence_summary?.authors as number) ?? null)}</span>
              <span>单作者占比：{pct((detail.version.evidence_summary?.max_author_share as number) ?? null)}</span>
              <span>规则版本：{text(detail.version.rule_version)}</span>
              <span>阈值：{num(detail.thresholds.min_unique_videos)} 条 / {num(detail.thresholds.min_authors)} 作者 / 单作者 ≤{pct(detail.thresholds.max_author_share)}</span>
            </div>

            <table style={{ width: "100%", fontSize: 13, marginTop: 8, borderCollapse: "collapse" }}>
              <thead>
                <tr style={{ textAlign: "left", opacity: 0.75 }}>
                  <th>特征</th>
                  <th>总数</th>
                  <th>可观察</th>
                  <th>支持</th>
                  <th>支持率</th>
                  <th>覆盖率</th>
                  <th>档位</th>
                </tr>
              </thead>
              <tbody>
                {detail.feature_support.map((f) => (
                  <tr key={f.feature}>
                    <td>{f.feature}</td>
                    <td>{f.total}</td>
                    <td>{f.observable}</td>
                    <td>{f.support}</td>
                    <td>{pct(f.support_rate)}</td>
                    <td>{pct(f.coverage)}</td>
                    <td>
                      <span className={`badge ${LEVEL_CLASS[f.level] ?? ""}`}>{label(LEVEL_LABEL, f.level)}</span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            <div style={{ fontSize: 12, opacity: 0.75, marginTop: 6 }}>
              支持率的分母是<strong>可观察条数</strong>，不是样本总数：看不清的样本不拖低支持率，
              而是压低覆盖率 —— 看不清 ≠ 没做。
            </div>

            <div className="grid" style={{ gridTemplateColumns: "1fr 1fr", marginTop: 10 }}>
              <div>
                <div className="section-title" style={{ fontSize: 13 }}>必做项（required）</div>
                {detail.required.length === 0 ? (
                  <div className="empty">
                    本版<strong>没有必做项</strong>：样本门槛未过时，即使某个特征本身够强，
                    也只作为观察项（否则"只能观察"就成了一句空话）。
                  </div>
                ) : (
                  detail.required.map((r) => (
                    <div key={r.feature} className="row-item">
                      <strong>{r.feature}</strong> — 支持率 {pct(r.support_rate)} / 覆盖 {pct(r.coverage)}
                    </div>
                  ))
                )}
              </div>
              <div>
                <div className="section-title" style={{ fontSize: 13 }}>观察项（不强制）</div>
                {(detail.observable_only ?? []).map((r) => (
                  <div key={r.feature} className="row-item">
                    <strong>{r.feature}</strong>{" "}
                    <span className="badge">{label(LEVEL_LABEL, r.level)}</span>
                    <div style={{ fontSize: 12, opacity: 0.8 }}>{r.reason}</div>
                  </div>
                ))}
              </div>
            </div>

            {detail.version.limitations.length > 0 && (
              <div style={{ marginTop: 10 }}>
                <div className="section-title" style={{ fontSize: 13 }}>限制与提示</div>
                {detail.version.limitations.map((l, i) => (
                  <div key={i} className="row-item" style={{ fontSize: 13 }}>· {l}</div>
                ))}
              </div>
            )}

            <div className="grid" style={{ gridTemplateColumns: "1fr 1fr", marginTop: 10 }}>
              <div>
                <div className="section-title" style={{ fontSize: 13 }}>版本历史（只增不改）</div>
                {(families.find((f) => f.id === famId)?.versions ?? []).map((v) => (
                  <div key={v.id} className="row-item">
                    v{v.version} · {label(STATUS_LABEL, v.status)} · {v.samples} 条样本 · {text(v.created_at)}
                  </div>
                ))}
              </div>
              <div>
                <div className="section-title" style={{ fontSize: 13 }}>状态迁移（人工动作必须留名与理由）</div>
                {detail.transitions.length === 0 ? (
                  <div className="empty">还没有迁移记录</div>
                ) : (
                  detail.transitions.map((t) => (
                    <div key={t.id} className="row-item">
                      {label(STATUS_LABEL, t.from_status)} → {label(STATUS_LABEL, t.to_status)}
                      {" · "}{t.person ?? "（未署名）"}{" · "}{t.reason}
                    </div>
                  ))
                )}
                <div className="toolbar" style={{ marginTop: 6 }}>
                  <input
                    placeholder="理由（必填）"
                    value={reason}
                    onChange={(e) => setReason(e.target.value)}
                  />
                  <input
                    placeholder="发起人"
                    value={person}
                    onChange={(e) => setPerson(e.target.value)}
                  />
                </div>
                <div className="toolbar">
                  {detail.allowed_targets.map((t) => (
                    <button
                      key={t}
                      className="btn"
                      disabled={busy === "transition" || !reason}
                      onClick={() => doTransition(t)}
                    >
                      迁到 {label(STATUS_LABEL, t)}
                    </button>
                  ))}
                  {detail.allowed_targets.length === 0 && <span className="empty">已停用（终态）</span>}
                </div>
                <div style={{ fontSize: 12, opacity: 0.75 }}>
                  「启用中 / 候选」要求门槛已过 —— 门槛没过时这一跳会被服务端拒绝，
                  这不是界面禁用，是<strong>谁都不能</strong>绕过的闸门。
                </div>
              </div>
            </div>
          </>
        )}
      </div>

      <div className="card">
        <div className="section-title">新建参考视频（登记元数据；媒体随后导入）</div>
        <div className="toolbar">
          <input
            placeholder="平台视频号（如 SYN-D1）"
            value={newRef.platform_video_id}
            onChange={(e) => setNewRef({ ...newRef, platform_video_id: e.target.value })}
          />
          <input
            placeholder="标题"
            value={newRef.title}
            onChange={(e) => setNewRef({ ...newRef, title: e.target.value })}
          />
          <input
            placeholder="作者（决定作者多样性门槛）"
            value={newRef.author_id}
            onChange={(e) => setNewRef({ ...newRef, author_id: e.target.value })}
          />
          <button
            className="btn"
            disabled={!newRef.platform_video_id}
            onClick={async () => {
              setErr("");
              try {
                const r = await createReference({
                  platform_video_id: newRef.platform_video_id,
                  title: newRef.title || null,
                  author_id: newRef.author_id || null,
                  is_synthetic: true,
                });
                setMsg(`已登记：${r.reference.id.slice(0, 8)} —— ${r.note}`);
                await loadReferences();
              } catch (e) {
                setErr((e as Error).message);
              }
            }}
          >
            登记
          </button>
        </div>
        <div style={{ fontSize: 12, opacity: 0.75 }}>
          登记只写元数据（标题/作者/时间）。媒体要放到服务端的受管导入目录后调用「导入媒体」——
          界面上<strong>不传路径</strong>，这是契约要求（无任意本机路径）。
        </div>
      </div>
    </div>
  );
}

/** 观察字段是否有对应种类的证据支撑（没有就标出来，而不是显示成空）。 */
function sourcesMark(has: boolean): string {
  return has ? "" : "·缺证据";
}
