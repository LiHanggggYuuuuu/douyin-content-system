// 任务中心（P1.4，契约 §11）。
//
// 设计取舍：
// * 进度只显示"当前阶段 + 最后心跳"，**不编造成百分比** —— 后端明确返回
//   progress.kind = "unknown"，界面照实呈现，不给用户假进度。
// * 失败原因与下一步动作直接取自后端错误分类表（ui_action），
//   避免前端另写一套文案导致两边不一致。
// * 依赖降级（degraded）在页面顶部显性提示修复路径，不再静默失效。
import { useCallback, useEffect, useState } from "react";
import {
  JOB_ACTIVE_STATUSES as ACTIVE_STATUSES,
  JOB_STATUS_LABEL as STATUS_LABEL,
  cancelJob,
  getHealth,
  getJob,
  listJobs,
  reopenJob,
  retryJob,
  type HealthReport,
  type JobDetail,
  type JobSummary,
} from "../jobsApi";

// STATUS_LABEL / ACTIVE_STATUSES 已抽到 jobsApi.ts 做**单一来源** ——
// 原来的本地副本与拆解页要各自写一份，改文案时必然漂移。

function statusClass(status: string): string {
  if (status === "SUCCEEDED") return "badge st-ready";
  if (status === "FAILED" || status === "CANCELLED") return "badge st-pending";
  if (status === "WAITING_INPUT") return "badge st-upload";
  return "badge";
}

export default function JobCenter() {
  const [jobs, setJobs] = useState<JobSummary[]>([]);
  const [counts, setCounts] = useState<Record<string, number>>({});
  const [detail, setDetail] = useState<JobDetail | null>(null);
  const [health, setHealth] = useState<HealthReport | null>(null);
  const [healthError, setHealthError] = useState("");
  const [status, setStatus] = useState<string>("");
  const [busy, setBusy] = useState(false);
  const [toast, setToast] = useState("");

  // 任务列表与健康检查**分别兜错**。
  // 原来用 Promise.all：两者互不依赖，却让任一方失败把另一方已取到的数据一起丢掉。
  // 实际表现就是——/api/v1/jobs 明明返回 200，页面却只剩「暂无任务」，
  // 真正的原因（健康检查没走通代理）反而看不出来。
  // 依赖降级只该影响顶部提示，不该抹掉列表。
  const refresh = useCallback(async () => {
    const [listRes, healthRes] = await Promise.allSettled([
      listJobs({ status, limit: 50 }),
      getHealth(),
    ]);

    if (listRes.status === "fulfilled") {
      setJobs(listRes.value.items);
      setCounts(listRes.value.counts);
    } else {
      setToast(`任务加载失败：${(listRes.reason as Error).message}`);
    }

    if (healthRes.status === "fulfilled") {
      setHealth(healthRes.value);
      setHealthError("");
    } else {
      setHealth(null);
      setHealthError((healthRes.reason as Error).message);
    }
  }, [status]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  // 有活跃作业时才轮询，避免空转请求
  useEffect(() => {
    const hasActive = jobs.some((j) => ACTIVE_STATUSES.includes(j.status));
    if (!hasActive) return;
    const timer = window.setInterval(() => {
      refresh().catch(() => undefined);
    }, 3000);
    return () => window.clearInterval(timer);
  }, [jobs, refresh]);

  const openDetail = async (jobId: string) => {
    try {
      setDetail(await getJob(jobId));
    } catch (e) {
      setToast(`详情加载失败：${(e as Error).message}`);
    }
  };

  const act = async (jobId: string, action: "cancel" | "retry" | "reopen") => {
    setBusy(true);
    try {
      if (action === "cancel") await cancelJob(jobId);
      if (action === "retry") await retryJob(jobId);
      if (action === "reopen") await reopenJob(jobId);
      await refresh();
      if (detail && detail.id === jobId) await openDetail(jobId);
      setToast("操作已提交");
    } catch (e) {
      setToast(`操作失败：${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  const activeCount = jobs.filter((j) => ACTIVE_STATUSES.includes(j.status)).length;

  return (
    <div>
      <div className="toolbar">
        <span className="section-title">任务中心</span>
        <select value={status} onChange={(e) => setStatus(e.target.value)}>
          <option value="">全部状态</option>
          {Object.keys(STATUS_LABEL).map((s) => (
            <option key={s} value={s}>
              {STATUS_LABEL[s]}
            </option>
          ))}
        </select>
        <button className="btn" onClick={() => refresh()} disabled={busy}>
          刷新
        </button>
        <span className="progress-text">
          活跃 {activeCount} 项 / 共 {jobs.length} 项
        </span>
      </div>

      {healthError && (
        <div className="card" style={{ marginBottom: 12 }}>
          <div className="section-title">服务状态无法确认</div>
          <div style={{ fontSize: 13, marginTop: 6 }}>
            任务列表不受影响，可正常查看与操作；仅"服务状态"这一项暂时无从判断。
            <div style={{ opacity: 0.75, marginTop: 4 }}>原因：{healthError}</div>
          </div>
        </div>
      )}

      {health && health.status !== "up" && (
        <div className="card" style={{ marginBottom: 12 }}>
          <div className="section-title">
            {health.status === "down" ? "服务不可用" : "功能降级"}
          </div>
          {health.checks
            .filter((c) => !c.ok)
            .map((c) => (
              <div key={c.name} style={{ fontSize: 13, marginTop: 6 }}>
                <strong>{c.name}</strong>
                {c.required ? "（必需）" : "（可选）"}：{c.detail}
                {c.fix_hint && <div style={{ opacity: 0.75 }}>→ {c.fix_hint}</div>}
              </div>
            ))}
        </div>
      )}

      {Object.keys(counts).length > 0 && (
        <div className="card" style={{ marginBottom: 12 }}>
          {Object.entries(counts).map(([k, v]) => (
            <span key={k} style={{ marginRight: 16, fontSize: 13 }}>
              {STATUS_LABEL[k] ?? k}：{v}
            </span>
          ))}
        </div>
      )}

      {jobs.length === 0 ? (
        <div className="empty">暂无任务</div>
      ) : (
        <div className="card">
          {jobs.map((job) => (
            <div
              key={job.id}
              style={{
                display: "flex",
                alignItems: "center",
                gap: 12,
                padding: "8px 0",
                borderBottom: "1px solid rgba(0,0,0,0.06)",
              }}
            >
              <span className={statusClass(job.status)}>{STATUS_LABEL[job.status] ?? job.status}</span>
              <span style={{ minWidth: 90, fontSize: 13 }}>{job.type}</span>
              <span style={{ flex: 1, fontSize: 12, opacity: 0.75 }}>
                阶段 {job.active_stage ?? "—"} ｜ 尝试 {job.attempt}
                {job.last_heartbeat_at && ` ｜ 心跳 ${job.last_heartbeat_at}`}
                {job.next_run_at && ` ｜ 重试于 ${job.next_run_at}`}
              </span>
              <button className="btn" onClick={() => openDetail(job.id)} disabled={busy}>
                详情
              </button>
              {ACTIVE_STATUSES.includes(job.status) && (
                <button className="btn" onClick={() => act(job.id, "cancel")} disabled={busy}>
                  取消
                </button>
              )}
              {job.status === "FAILED" && (
                <button className="btn" onClick={() => act(job.id, "retry")} disabled={busy}>
                  重试
                </button>
              )}
              {job.status === "WAITING_INPUT" && (
                <button className="btn" onClick={() => act(job.id, "reopen")} disabled={busy}>
                  已处理，重新排队
                </button>
              )}
            </div>
          ))}
        </div>
      )}

      {detail && (
        <div className="card" style={{ marginTop: 12 }}>
          <div className="toolbar">
            <span className="section-title">任务 {detail.id.slice(0, 8)}</span>
            <button className="btn" onClick={() => setDetail(null)} disabled={busy}>
              关闭
            </button>
          </div>

          <div className="meta-grid">
            <div>类型：{detail.type}</div>
            <div>状态：{STATUS_LABEL[detail.status] ?? detail.status}</div>
            <div>尝试次数：{detail.attempt}</div>
            <div>当前阶段：{detail.active_stage ?? "—"}</div>
            <div>输入指纹：{detail.input_hash.slice(0, 12)}</div>
            <div>最后心跳：{detail.last_heartbeat_at ?? "—"}</div>
          </div>

          <div style={{ fontSize: 12, opacity: 0.7, marginTop: 8 }}>
            进度：{detail.progress.kind === "unknown" ? `未知（${detail.progress.reason ?? "无可靠来源"}）` : detail.progress.kind}
          </div>

          {detail.error_code && (
            <div style={{ marginTop: 8, fontSize: 13 }}>
              <strong>失败原因</strong>：{detail.error_code} —— {detail.error_message ?? ""}
              {detail.ui_action && <div style={{ opacity: 0.8 }}>建议动作：{detail.ui_action}</div>}
            </div>
          )}

          <div className="section-title" style={{ marginTop: 12 }}>
            阶段
          </div>
          {detail.stages.length === 0 ? (
            <div className="empty">尚无已提交阶段</div>
          ) : (
            detail.stages.map((s) => (
              <div key={`${s.stage_name}-${s.input_hash}`} style={{ padding: "6px 0", fontSize: 13 }}>
                <strong>{s.stage_name}</strong> ｜ {s.status} ｜ 尝试 {s.attempt}
                {s.error && <span style={{ opacity: 0.8 }}> ｜ {s.error}</span>}
                {s.artifacts.map((a) => (
                  <div key={a.path_relative_to_data_root} style={{ fontSize: 12, opacity: 0.75 }}>
                    产物 {a.path_relative_to_data_root} ｜ {a.commit_state} ｜ {a.size} 字节 ｜
                    sha256 {a.sha256.slice(0, 10)}
                  </div>
                ))}
              </div>
            ))
          )}
        </div>
      )}

      {toast && (
        <div className="toast" onClick={() => setToast("")}>
          {toast}
        </div>
      )}
    </div>
  );
}
