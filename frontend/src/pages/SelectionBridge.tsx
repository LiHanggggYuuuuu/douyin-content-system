// 选品桥工作台（P2.1）：来源连接状态、失败原因、上次成功快照、手动同步。
//
// 三条显示原则（对应铁律，不是 UI 偏好）：
// 1. **不把 HTTP 成功当业务成功**：同步结果一律读 status/ok，FAILED 显示真实错误码。
// 2. **不把"无数据"显示成"没有需求"**：源不可用时显示"不可用 + 修复动作"，
//    绝不显示空列表让人误以为查过了。
// 3. **不知道就不说知道**：进度、缺失维度一律标"未知/未记录"，不补 0，不猜。
import { useCallback, useEffect, useState } from "react";
import {
  KEEP_REASON_LABEL,
  getSelectionStatus,
  listSnapshots,
  previewSnapshotRetention,
  pruneSnapshots,
  syncSelection,
  type RetentionOutcome,
  type SelectionStatus,
  type SnapshotBrief,
  type SyncOutcome,
} from "../selectionApi";

function fmt(value: string | null | undefined): string {
  return value ? value : "—";
}

export default function SelectionBridge() {
  const [status, setStatus] = useState<SelectionStatus | null>(null);
  const [snapshots, setSnapshots] = useState<SnapshotBrief[]>([]);
  const [lastOutcome, setLastOutcome] = useState<SyncOutcome | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // 保留策略：预览结果、操作中标记、二次确认、结果提示
  const [retention, setRetention] = useState<RetentionOutcome | null>(null);
  const [retentionBusy, setRetentionBusy] = useState(false);
  const [confirmPrune, setConfirmPrune] = useState(false);
  const [retentionNote, setRetentionNote] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    try {
      setError(null);
      const [s, list] = await Promise.all([getSelectionStatus(), listSnapshots(10)]);
      setStatus(s);
      setSnapshots(list.items);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const doSync = async () => {
    setBusy(true);
    try {
      setError(null);
      const outcome = await syncSelection();
      setLastOutcome(outcome);
      await refresh();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const previewRetention = async () => {
    setRetentionBusy(true);
    setConfirmPrune(false);
    try {
      setRetentionNote(null);
      setRetention(await previewSnapshotRetention());
    } catch (e) {
      setRetentionNote(`预览失败：${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setRetentionBusy(false);
    }
  };

  // 破坏性动作要两次点击：第一次变成"确认删除？"，第二次才真的删。
  const runPrune = async () => {
    if (!confirmPrune) {
      setConfirmPrune(true);
      setRetentionNote("确认后会真的删除上面标为「待删除」的快照，请再点一次。");
      return;
    }
    setRetentionBusy(true);
    setConfirmPrune(false);
    try {
      const outcome = await pruneSnapshots(false);
      const done =
        `已删除 ${outcome.snapshots_pruned} 份快照 / ${outcome.items_pruned} 条条目，` +
        `置空映射指针 ${outcome.links_unpinned} 个。`;
      setRetentionNote(done);
      await refresh();
      // 删除后必须**重新预览**：prune 的返回值描述的是执行**之前**的计划，
      // 把它当"当前状态"渲染，卡片会继续显示「可清理 N 份 / … 待删除」——
      // 而那 N 份刚刚被删掉，与上面那条回执直接矛盾
      // （2026-09-28 点测截屏实测，见 P2 报告 §22）。
      try {
        setRetention(await previewSnapshotRetention());
      } catch (e) {
        // 重新预览失败 **不能** 报成"清理失败"：删除已经成功，失败的只是刷新。
        // 破坏性动作的回报必须把「做成了什么」和「没做成什么」分开。
        setRetentionNote(
          `${done}（重新预览失败：${e instanceof Error ? e.message : String(e)}；` +
            `下方数字仍是删除前的计划，请手动点「预览」刷新）`,
        );
      }
    } catch (e) {
      setRetentionNote(`清理失败：${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setRetentionBusy(false);
    }
  };

  const probe = status?.probe;
  const reachable = probe?.reachable === true;
  // 可达 ≠ 有数据：空 schema 库能通过列检查与拒写自证。
  // 只判 reachable 会让界面显示「可用（只读）」，同步却是 0 条。
  const sourceEmpty = reachable && probe?.code === "SOURCE_EMPTY";
  const rowCounts = probe?.row_counts;
  const rowCountsText = rowCounts
    ? Object.entries(rowCounts)
        .map(([t, n]) => `${t}=${n}`)
        .join(" / ")
    : "—";

  return (
    <div>
      <div className="toolbar">
        <span className="section-title">🔗 选品桥（只读同步）</span>
        <button className="btn" onClick={() => void refresh()} disabled={busy}>
          刷新
        </button>
        <button
          className="btn"
          onClick={() => void doSync()}
          disabled={busy || !status?.configured}
          title={status?.configured ? "" : "未配置来源路径，无法同步"}
        >
          {busy ? "同步中…" : "手动同步"}
        </button>
      </div>

      {error && <div className="toast">请求失败：{error}</div>}

      <div className="card">
        <div className="section-title">来源状态</div>
        <div className="meta-grid">
          <div>来源系统</div>
          <div>{fmt(status?.source_system)}</div>
          <div>已配置</div>
          <div>{status ? (status.configured ? "是" : "否") : "—"}</div>
          <div>来源路径</div>
          <div>{status?.configured ? fmt(status?.source_path) : "未配置"}</div>
          <div>连接状态</div>
          <div>
            {status === null
              ? "—"
              : reachable
                ? sourceEmpty
                  ? "可用但源库为空（SOURCE_EMPTY）"
                  : "可用（只读）"
                : `不可用（${fmt(probe?.code)}）`}
          </div>
          <div>源库行数</div>
          <div>{rowCountsText}</div>
          <div>拒写自证</div>
          <div>
            {probe?.write_refused === true
              ? "通过（写入被引擎拒绝）"
              : reachable
                ? "—"
                : "未执行"}
          </div>
          <div>源库身份</div>
          <div>{fmt(probe?.db_identity)}</div>
          <div>审核信息完整</div>
          <div>
            {probe?.source_review_complete === true
              ? "完整"
              : probe?.source_review_complete === false
                ? "不完整（生产动作应被阻止）"
                : "—"}
          </div>
        </div>
      </div>

      {status && (status.warnings.length > 0 || status.fix_hints.length > 0) && (
        <div className="card">
          <div className="section-title">需要处理</div>
          {status.warnings.map((w, i) => (
            <div key={`w${i}`}>⚠️ {w}</div>
          ))}
          {status.fix_hints.map((h, i) => (
            <div key={`h${i}`} className="progress-text">
              修复建议：{h}
            </div>
          ))}
        </div>
      )}

      <div className="card">
        <div className="section-title">上次成功快照</div>
        {status?.latest_success ? (
          <div className="meta-grid">
            <div>快照 ID</div>
            <div>{status.latest_success.id}</div>
            <div>采集时间</div>
            <div>{fmt(status.latest_success.captured_at)}</div>
            <div>内容哈希</div>
            <div>{status.latest_success.source_hash}</div>
            <div>配置哈希</div>
            <div>{status.latest_success.preferences_hash || "—"}</div>
            <div>完整</div>
            <div>
              {status.latest_success.is_complete
                ? "是"
                : "否（记录消失结论未生效）"}
            </div>
            <div>审核信息完整</div>
            <div>{status.latest_success.source_review_complete ? "是" : "否"}</div>
            <div>缺哪些证据</div>
            <div>
              {status.latest_success.missing_fields.length === 0
                ? "无缺失记录"
                : status.latest_success.missing_fields
                    .map((f) => `${f.table}.${f.column}(${f.severity})`)
                    .join("、")}
            </div>
            {status.latest_success.note && (
              <>
                <div>备注</div>
                <div>{status.latest_success.note}</div>
              </>
            )}
          </div>
        ) : (
          <div className="empty">
            尚无成功快照。若来源显示「不可用」，这里是「没有读到」，而不是「没有商品」。
          </div>
        )}
      </div>

      <div className="card">
        <div className="section-title">最近一次同步尝试</div>
        {status?.last_run ? (
          <>
            <div className="meta-grid">
              <div>状态</div>
              <div>{status.last_run.status}</div>
              <div>触发方式</div>
              <div>{status.last_run.trigger}</div>
              <div>开始</div>
              <div>{fmt(status.last_run.started_at)}</div>
              <div>结束</div>
              <div>{fmt(status.last_run.finished_at)}</div>
              <div>错误码</div>
              <div>{fmt(status.last_run.error_code)}</div>
              <div>错误原因</div>
              <div>{fmt(status.last_run.error_message)}</div>
              <div>读到 / 写入</div>
              <div>
                {status.last_run.records_read} / {status.last_run.records_written}
              </div>
              <div>标记消失</div>
              <div>{status.last_run.absent_marked}</div>
              <div>空源警告</div>
              <div>{status.last_run.empty_source_warning ? "有" : "无"}</div>
            </div>
          </>
        ) : (
          <div className="empty">还没有同步记录。</div>
        )}
        {lastOutcome && (
          <div className="progress-text">
            本次手动同步：{lastOutcome.ok ? "成功" : `未成功（${lastOutcome.error_code}）`}
            {lastOutcome.error_message ? ` — ${lastOutcome.error_message}` : ""}
            （HTTP 200 只表示尝试已结束，成功与否看这里）
          </div>
        )}
      </div>

      <div className="card">
        <div className="section-title">
          快照历史（当前统计：快照 {status?.counts.snapshots ?? 0}、条目{" "}
          {status?.counts.items ?? 0}、映射 {status?.counts.links ?? 0}，
          其中在架 {status?.counts.links_present ?? 0} / 消失{" "}
          {status?.counts.links_absent ?? 0}，失败轮 {status?.failed_runs ?? 0}）
        </div>
        {snapshots.length === 0 ? (
          <div className="empty">暂无快照。</div>
        ) : (
          <table>
            <thead>
              <tr>
                <th>采集时间</th>
                <th>内容哈希</th>
                <th>完整</th>
                <th>审核完整</th>
                <th>缺列数</th>
                <th>备注</th>
              </tr>
            </thead>
            <tbody>
              {snapshots.map((s) => (
                <tr key={s.id}>
                  <td>{fmt(s.captured_at)}</td>
                  <td>{s.source_hash.slice(0, 12)}…</td>
                  <td>{s.is_complete ? "是" : "否"}</td>
                  <td>{s.source_review_complete ? "是" : "否"}</td>
                  <td>{s.missing_fields.length}</td>
                  <td>{s.note ?? "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>

      <div className="card">
        <div className="toolbar">
          <span className="section-title">🧹 快照保留策略（默认 60 天）</span>
          <button
            className="btn"
            onClick={() => void previewRetention()}
            disabled={busy || retentionBusy}
          >
            预览
          </button>
          <button
            className="btn"
            onClick={() => void runPrune()}
            disabled={
              busy ||
              retentionBusy ||
              !retention ||
              retention.prune_count === 0
            }
            title="只会删除预览里标为「待删除」的超期快照"
          >
            {confirmPrune ? "确认删除？再点一次" : "执行清理"}
          </button>
        </div>

        <div className="progress-text">
          快照是**不可变**的，每同步一轮就整份留档 —— 会随同步次数线性增长。
          保留策略保留 60 天，并且永不删除「最新成功快照」「被研究任务引用的快照」
          与「运行中轮次的快照」，任何情况下也至少留一份。
          自动清理已开启（随每轮成功同步执行）；下面的「执行清理」按钮用于手动补跑。
        </div>

        {!retention ? (
          <div className="empty">点「预览」看看会删哪些、为什么留。</div>
        ) : (
          <>
            <div className="meta-grid">
              <div>保留窗口</div>
              <div>{retention.retention_days} 天</div>
              <div>窗口起点</div>
              <div>{fmt(retention.cutoff)}</div>
              <div>快照总数</div>
              <div>{retention.total_snapshots}</div>
              <div>将保留</div>
              <div>{retention.keep_count}</div>
              <div>可清理</div>
              <div>
                {retention.prune_count} 份 / {retention.items_pruned} 条条目
              </div>
              <div>自动清理</div>
              <div>
                {retention.auto_prune_enabled ? "已开启" : "未开启（手动触发）"}
              </div>
            </div>

            <table>
              <thead>
                <tr>
                  <th>采集时间</th>
                  <th>已存在</th>
                  <th>条目</th>
                  <th>处置</th>
                  <th>为什么</th>
                </tr>
              </thead>
              <tbody>
                {retention.decisions.map((d) => (
                  <tr key={d.snapshot_id}>
                    <td>{fmt(d.captured_at)}</td>
                    <td>{d.age_days} 天</td>
                    <td>{d.item_count}</td>
                    <td>{d.action === "PRUNE" ? "待删除" : "保留"}</td>
                    <td>{d.reason ? KEEP_REASON_LABEL[d.reason] ?? d.reason : "超出保留窗口"}</td>
                  </tr>
                ))}
              </tbody>
            </table>

            {retention.prune_count > 0 && (
              <div className="progress-text">
                删除会一并移除这些快照的条目，并把指向它们的映射指针置空；
                被研究任务引用的快照不删。审计留痕不受影响。
              </div>
            )}
          </>
        )}

        {retentionNote && <div className="toast">{retentionNote}</div>}
      </div>
    </div>
  );
}
