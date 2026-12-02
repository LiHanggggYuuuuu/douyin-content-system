import { useCallback, useEffect, useState } from "react";
import { listVideoOuts } from "../api";
import type { VideoOut } from "../api";
import { listBriefs } from "../briefsApi";
import type { ContentBrief } from "../briefsApi";
import { listTemplateFamilies } from "../multimodalApi";
import type { TemplateFamily } from "../multimodalApi";
import { createEditPlan, getEditPlan, listEditPlans, renderEditPlan } from "../editPlansApi";
import type { PlanResult, PlanSummary } from "../editPlansApi";
import "./EditingCenter.css";

export default function EditingCenter({ onOpenBriefs }: { onOpenBriefs: () => void }) {
  const [briefs, setBriefs] = useState<ContentBrief[]>([]);
  const [families, setFamilies] = useState<TemplateFamily[]>([]);
  const [plans, setPlans] = useState<PlanSummary[]>([]);
  const [outs, setOuts] = useState<VideoOut[]>([]);
  const [selected, setSelected] = useState("");
  const [seed, setSeed] = useState("0");
  const [plan, setPlan] = useState<PlanResult | null>(null);
  const [preview, setPreview] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [message, setMessage] = useState<{ text: string; error: boolean } | null>(null);
  const [addSubtitle, setAddSubtitle] = useState(true);
  const [beatSync, setBeatSync] = useState(true);
  const load = useCallback(async () => {
    const [b, f, p, o] = await Promise.all([
      listBriefs("APPROVED", 200), listTemplateFamilies(), listEditPlans(), listVideoOuts(),
    ]);
    const approved = b.data.items.filter(item => item.status === "APPROVED");
    setBriefs(approved); setFamilies(f.items); setPlans(p.items); setOuts(o.data.items);
    setSelected(current => approved.some(item => item.id === current) ? current : approved.length ? approved[0].id : "");
  }, []);
  useEffect(() => {
    load().catch(e => setMessage({ text: `加载失败：${(e as Error).message}`, error: true }))
      .finally(() => setLoading(false));
  }, [load]);
  const brief = briefs.find(item => item.id === selected);
  const templateVersions = families.flatMap(f => f.versions.map(v => ({ ...v, name: f.name })));
  const version = templateVersions.find(v => v.id === brief?.template_version_id);
  const templateUsable = !brief?.template_version_id || (version !== undefined && ["ACTIVE", "TRIAL"].includes(version.status));
  const planBrief = plan ? briefs.find(b => b.id === plan.brief_id && b.version === plan.brief_version) : undefined;
  const planTemplate = plan ? templateVersions.find(v => v.id === plan.document.template_version_id) : undefined;
  const planApproved = plan !== null && planBrief !== undefined
    && planBrief.template_version_id === plan.document.template_version_id
    && (!planBrief.template_version_id || (planTemplate !== undefined && ["ACTIVE", "TRIAL"].includes(planTemplate.status)));
  const canRender = planApproved && plan !== null && plan.status === "NEEDS_REVIEW" && plan.missing_sections.length === 0;
  const clearPlan = () => { setPlan(null); setPreview(null); setMessage(null); };
  const onPlan = async () => {
    if (!brief) return;
    const value = Number(seed);
    if (!seed.trim() || !Number.isSafeInteger(value)) {
      setMessage({ text: "选材种子必须是整数", error: true }); return;
    }
    clearPlan(); setBusy(true);
    try {
      const result = await createEditPlan(brief.id, brief.version, value);
      setPlan(result);
      setMessage({ text: result.missing_sections.length ? "必需镜头不足，请补齐后重排计划" : "剪辑计划已生成，请核对后生成", error: result.missing_sections.length > 0 });
      await load();
    } catch (e) { setMessage({ text: (e as Error).message, error: true }); }
    finally { setBusy(false); }
  };
  const onRender = async (mode: "ffmpeg" | "draft") => {
    if (!plan || !canRender) return;
    setBusy(true); setMessage(null);
    try {
      const result = await renderEditPlan(plan.plan_id, mode, addSubtitle, beatSync);
      if (mode === "ffmpeg") {
        if (!result.path) throw new Error("成片结果缺少文件路径");
        setPreview(result.path);
        setMessage({ text: "成片已生成，请到成片复核页检查", error: false });
      } else {
        if (!result.draft?.draft_dir) throw new Error("草稿结果缺少目录");
        setMessage({ text: `剪映草稿已生成：${result.draft.draft_dir}`, error: false });
      }
      await load();
    } catch (e) { setMessage({ text: (e as Error).message, error: true }); }
    finally { setBusy(false); }
  };
  const openPlan = async (id: string) => {
    setBusy(true); setMessage(null); setPreview(null);
    try {
      const result = await getEditPlan(id);
      setPlan(result);
      setSelected(briefs.some(b => b.id === result.brief_id) ? result.brief_id : "");
    }
    catch (e) { setPlan(null); setMessage({ text: (e as Error).message, error: true }); }
    finally { setBusy(false); }
  };
  const fileName = (path: string) => path.split(/[\\/]/).pop();
  return <div className="editing-center">
    <h2>智能成片</h2>
    <p className="progress-text">按已批准的任务书匹配素材，MP4 与剪映草稿使用同一份剪辑计划</p>
    {message && <div className={`card editing-message ${message.error ? "editing-error" : ""}`} role={message.error ? "alert" : "status"}>{message.text}</div>}
    <div className="card editing-controls">
      <label>内容任务书
        <select aria-label="内容任务书" value={selected} disabled={busy || loading} onChange={e => { setSelected(e.target.value); clearPlan(); }}>
          <option value="">{briefs.length === 0 ? "暂无已批准任务书" : "请选择已批准任务书"}</option>
          {briefs.map(b => <option key={b.id} value={b.id}>
            {b.body?.products?.map(p => `${p.product_name} ${p.variant_key}`).join("、")} · v{b.version}
          </option>)}
        </select>
      </label>
      <button className="btn" onClick={onOpenBriefs} disabled={busy}>选择模板并准备任务书</button>
      <div className="progress-text">{brief?.template_version_id
        ? version ? `${version.name} · v${version.version} · ${version.status}` : "该任务书的模板版本不可用"
        : "未关联模板，使用默认段落骨架"}</div>
      {brief?.body?.segments_source === "default" && brief.template_version_id && <div className="editing-error">此模板未提供段落结构，任务书使用默认骨架</div>}
      {!templateUsable && <div role="alert" className="editing-error">模板需处于启用或试用状态，请在参考视频拆解页确认后重试</div>}
      <label>选材种子
        <input aria-label="选材种子" type="number" step="1" value={seed} disabled={busy} onChange={e => { setSeed(e.target.value); clearPlan(); }} />
      </label>
      <button className="btn primary" onClick={onPlan} disabled={busy || !brief || !templateUsable}>生成剪辑计划</button>
      <div className="editing-options">
        <label><input type="checkbox" checked={addSubtitle} onChange={e => setAddSubtitle(e.target.checked)} disabled={busy} />口播字幕</label>
        <label><input type="checkbox" checked={beatSync} onChange={e => setBeatSync(e.target.checked)} disabled={busy} />BGM 节拍卡点</label>
      </div>
    </div>
    {plan && <div className="card editing-plan">
      <h3>当前剪辑计划</h3>
      <p>计划 {plan.plan_id} · 任务书 v{plan.brief_version} · {(plan.total_duration_ms / 1000).toFixed(1)} 秒</p>
      {!planApproved && <div role="alert" className="editing-error">此历史计划没有可用的已批准任务书或模板，请重新准备任务书后生成计划</div>}
      {plan.missing_sections.map(gap => <div key={gap.section_id} role="alert" className="editing-error">
        {gap.label ? gap.label : gap.section_id}{gap.reason ? `：${gap.reason}` : "：没有符合要求的素材镜头"}
      </div>)}
      {plan.document.segments.map(segment => <div className="hint-item" key={segment.section_id}>
        <b>{segment.section_id}</b> · 素材 {segment.asset_id} · {((segment.source_out_ms - segment.source_in_ms) / 1000).toFixed(1)} 秒 · {segment.audio_mode === "mute" ? "静音" : "保留原声"}
      </div>)}
      <div className="editing-options">
        <button className="btn primary" disabled={busy || !canRender} onClick={() => onRender("ffmpeg")}>生成成片</button>
        <button className="btn" disabled={busy || !canRender} onClick={() => onRender("draft")}>生成剪映草稿</button>
        {busy && <span role="status">处理中，请稍候</span>}
      </div>
    </div>}
    {preview && <div className="card editing-preview"><h3>成片预览</h3>
      <video src={`/outs/${encodeURIComponent(fileName(preview)!)}`} controls />
    </div>}
    <h3>计划历史</h3>
    {plans.length === 0 ? <p className="empty">暂无剪辑计划</p> : <div className="card">{plans.map(p => <div className="hint-item" key={p.id}>
      <span>任务书 v{p.brief_version} · 计划 v{p.version} · {p.status}</span>
      <button className="btn" disabled={busy} onClick={() => openPlan(p.id)}>打开计划</button>
    </div>)}</div>}
    <h3>成片历史</h3>
    {outs.length === 0 ? <p className="empty">暂无成片记录</p> : <div className="card">{outs.map(out => <div className="hint-item" key={out.id}>
      <span>成片 {out.id} · {out.status}{out.draft_path ? " · 剪映草稿" : ""}</span>
      {out.file_path && <button className="btn" disabled={busy} onClick={() => setPreview(out.file_path)}>预览</button>}
      {out.plan_id ? <button className="btn" disabled={busy} onClick={() => openPlan(out.plan_id!)}>打开原计划</button>
        : <span className="progress-text">历史记录未关联计划</span>}
    </div>)}</div>}
  </div>;
}
