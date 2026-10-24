// 生效参数「人工确认」（L-03「候选不会写入生效参数」的界面落点）。
//
// 背景：`POST /api/attribution/run` 从 2026-10-22 起只产出 `param_proposals` 建议值，
// 不再改 `decision_params`。业主决策是「**必须人工确认**」—— 那么界面上必须有
// 一个"人来确认"的地方，否则合规就变成了"参数永远改不了"。
//
// 本页刻意**没有**这些东西（不是没做，是做了就等于绕过判据）：
//   · 全部应用 / 批量确认 / 一键生效
//   · 自动确认 / 定时生效
//   · 记住上次的确认人（记住 = 之后每次点一下都等于"张三确认"，等于没有确认）
//
// 三条显示纪律：
// 1. **建议值 ≠ 生效值**：建议值单独一块，`applied=false` 写在标题里。
// 2. **没痕迹就写没有**：老库的生效参数都是归因自动写的，一条 `manual_confirm` 都没有。
//    界面必须显示"没有人工确认记录"，不能替历史补一次签字。
// 3. **成功只认应答**：确认后显示的是接口返回的 `confirmed_by` / `confirmed_at` / `value`，
//    不是界面上刚填过的输入框。
//
// 两张表各带一个类名（`p9-table-params` / `p9-table-proposals`）：探针要精确数"参数行"，
// 混在一起数会把建议值表也算进去 —— 那是"数对了但数错表"的假结果。
import { useEffect, useState } from "react";
import { ApiError } from "../traceApi";
import {
  PARAM_TYPES,
  applyParam,
  lastManual,
  listParams,
  listProposals,
  runAttribution,
  type AppliedParam,
  type ParamRow,
  type RunSummary,
  type StoredProposal,
} from "../paramApi";

function fmt(v: unknown): string {
  if (v === null || v === undefined || v === "") return "—";
  return String(v);
}

function num(v: unknown): string {
  if (v === null || v === undefined) return "—";
  return Number(v).toFixed(3);
}

export default function ParamConfirm() {
  const [rows, setRows] = useState<ParamRow[] | null>(null);
  const [error, setError] = useState<ApiError | Error | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  // 表单：一次只确认一条。`operator` **不预填、不持久化**。
  const [paramType, setParamType] = useState<string>("模板分");
  const [templateId, setTemplateId] = useState("");
  const [value, setValue] = useState("");
  const [operator, setOperator] = useState("");

  const [lastApplied, setLastApplied] = useState<AppliedParam | null>(null);
  const [run, setRun] = useState<RunSummary | null>(null);
  /**
   * **已落库的**建议值。这是本批（P9 收尾之三）的核心：建议值从"只活在
   * POST /run 响应里"变成"存下来、关掉页面还能回来找"。
   * `null` = 还没读到（不是"没有建议"）。
   */
  const [proposals, setProposals] = useState<StoredProposal[] | null>(null);
  /**
   * 表单当前挂在哪条建议上。确认时带给服务端，由它校验「仍 pending 且没过期」。
   * ⚠️ 店主一旦手改了参数类型/模板 id，这个挂接就失效（见 `clearProposalLink`）——
   * 否则会把"改了值"记成"采纳了那条建议"，两件不同的事被合成一件。
   */
  const [adoptedId, setAdoptedId] = useState<string | null>(null);

  const showError = (e: unknown) => {
    setError(e instanceof ApiError ? e : e instanceof Error ? e : new Error(String(e)));
    setNote(null);
  };

  const load = async (keepNote = false) => {
    setBusy(true);
    setError(null);
    if (!keepNote) setNote(null);
    try {
      // 两个都读：生效参数 + 已落库的建议。任一失败都算失败（不让界面半真半假）。
      const [p, pv] = await Promise.all([listParams(), listProposals("pending")]);
      setRows(p);
      setProposals(pv);
    } catch (e) {
      setRows(null);
      setProposals(null);
      showError(e);
    } finally {
      setBusy(false);
    }
  };

  useEffect(() => {
    void load();
    // 只在挂载时拉一次：参数列表不依赖任何输入
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const clearProposalLink = () => setAdoptedId(null);

  const pick = (row: ParamRow) => {
    setParamType(row.param_type);
    setTemplateId(row.scope?.template_id == null ? "" : String(row.scope.template_id));
    setValue(String(row.value));
    clearProposalLink();   // 从生效参数出发 ≠ 采纳某条建议
    setNote(
      `已把「${row.param_type} / 模板 ${fmt(row.scope?.template_id)}」填进下面的表单。` +
        `改完值、写上确认人，再点确认 —— 填进表单本身不改任何东西。`,
    );
    setLastApplied(null);
  };

  const adopt = (p: StoredProposal) => {
    setParamType(p.param_type);
    setTemplateId(String(p.template_id));
    setValue(String(p.proposed_value));
    setAdoptedId(p.id);
    setNote(
      `已把建议值 ${num(p.proposed_value)} 填进表单，并挂到这条建议上。` +
        `采用建议也要再确认一次 —— 建议值本身不会生效。`,
    );
    setLastApplied(null);
  };

  const confirm = async () => {
    const tid = Number(templateId);
    const v = Number(value);
    if (!templateId.trim() || Number.isNaN(tid)) {
      showError(new Error("先填模板 id（数字）"));
      return;
    }
    if (!value.trim() || Number.isNaN(v)) {
      showError(new Error("先填一个数值作为生效值"));
      return;
    }
    if (!operator.trim()) {
      showError(new Error("必须写明确认人 —— 空白确认等于没人负责"));
      return;
    }
    setBusy(true);
    setError(null);
    setNote(null);
    try {
      const applied = await applyParam({
        param_type: paramType,
        template_id: tid,
        value: v,
        operator: operator.trim(),
        // 只在这条建议仍挂在表单上时才传。传了服务端会校验过期/状态。
        proposal_id: adoptedId,
      });
      setLastApplied(applied);
      setAdoptedId(null);
      setNote(null);
      // 确认人**不清空**是为了让店主看清刚才用了谁的名字；下次提交前必须自己看一眼。
      await load(true);
    } catch (e) {
      setLastApplied(null);
      showError(e);
    } finally {
      setBusy(false);
    }
  };

  const computeProposals = async () => {
    setBusy(true);
    setError(null);
    setNote(null);
    try {
      setRun(await runAttribution());
    } catch (e) {
      setRun(null);
      showError(e);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="page-stack">
      <div className="toolbar">
        <span className="section-title">⚖️ 生效参数人工确认</span>
        <button className="btn" onClick={() => void load()} disabled={busy}>
          {busy ? "读取中…" : "刷新参数列表"}
        </button>
        <button className="btn" onClick={() => void computeProposals()} disabled={busy}>
          算一次建议值
        </button>
      </div>

      <div className="progress-text">
        归因<b>只算建议值</b>，写生效参数必须由<b>人</b>在这里点一次确认（L-03「候选不会写入生效参数」）。
        本页<b>没有「全部应用」「批量确认」「自动确认」</b> —— 一次只能确认一条：
        批量一点就等于把人工确认变回自动化，那条禁令会被绕过。
      </div>

      {error && (
        // `err` 类是给探针定位用的：页面说明文字里也印着 `OPERATOR_NOT_HUMAN`
        // 这类码（告诉店主"写占位名会被拒"），全文查码会永远成立 —— 空断言。
        // 所以"错误码落到界面"必须只看这块。
        <div className="toast err">
          {error instanceof ApiError ? (
            <>
              <b>{error.code}</b> — {error.message}
              {error.hint ? <>（{error.hint}）</> : null}
            </>
          ) : (
            error.message
          )}
        </div>
      )}
      {note && <div className="toast">{note}</div>}

      {/* ------------------------------------------------------------ 一、现有参数 */}
      <div className="card">
        <div className="section-title">
          一、当前生效参数（共 {rows?.length ?? 0} 条）
        </div>

        {rows === null ? (
          <div className="progress-text">还没读到参数列表。</div>
        ) : rows.length === 0 ? (
          <div className="empty">
            还没有任何生效参数。这不等于「参数都对」，只等于「<b>还没人定过</b>」。
          </div>
        ) : (
          <table className="p9-table p9-table-params">
            <thead>
              <tr>
                <th>参数类型</th>
                <th>模板</th>
                <th>生效值</th>
                <th>样本</th>
                <th>锁定</th>
                <th>最近更新</th>
                <th>最近一次人工确认</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => {
                const last = lastManual(r);
                // 优先用**独立列**（P9 收尾之三加的 `confirmed_by`/`confirmed_at`）：
                // 它只存最近一次，直读不用解 JSON。列没值时才回退到痕迹列表。
                // 两者不一致说明有人绕过服务端直接写过库 —— 那就照实显示列里的值。
                const who = r.confirmed_by ?? last?.by ?? null;
                const when = r.confirmed_at ?? last?.at ?? null;
                return (
                  <tr key={r.id}>
                    <td>{r.param_type}</td>
                    <td>{fmt(r.scope?.template_id)}</td>
                    <td>{num(r.value)}</td>
                    <td>{fmt(r.sample_count)}</td>
                    <td>{r.locked_by_user ? "人工锁定" : "未锁定"}</td>
                    <td>{fmt(r.updated_at)}</td>
                    <td>
                      {who ? (
                        <>
                          {fmt(who)}
                          <div className="progress-text">{fmt(when)}</div>
                        </>
                      ) : (
                        <>
                          <b>没有人工确认记录</b>
                          <div className="progress-text">
                            历史自动值（归因直接写入的），不是人确认的
                          </div>
                        </>
                      )}
                    </td>
                    <td>
                      <button className="btn sm" onClick={() => pick(r)} disabled={busy}>
                        改这条
                      </button>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}

        <div className="progress-text">
          「没有人工确认记录」这一栏是如实显示：老库里的参数都是归因自动写进去的。
          界面不替它们补一次签字 —— 那是把历史数据说成"人确认过"。
        </div>
      </div>

      {/* ------------------------------------------------------------ 二、确认表单 */}
      <div className="card">
        <div className="section-title">二、确认一条参数（写完点确认才生效）</div>
        {adoptedId && (
          <div className="progress-text">
            这次确认<b>挂在一条建议上</b>（建议 <code>{adoptedId.slice(0, 8)}…</code>）。
            服务端会复核它是否<b>仍未确认且未过期</b>；任一条不成立就整笔拒绝。
            改参数类型或模板 id 会脱开这条挂接（见「填进表单」旁的行为）。
          </div>
        )}
        <div className="meta-grid">
          <div>参数类型</div>
          <div>
            <select
              className="p9-field"
              value={paramType}
              onChange={(e) => {
                setParamType(e.target.value);
                // 换了参数类型，原来那条建议就不适用了 —— 脱开挂接，
                // 否则会把「改了类型」记成「采纳了那条建议」。
                clearProposalLink();
              }}
            >
              {PARAM_TYPES.map((t) => (
                <option key={t} value={t}>
                  {t}
                </option>
              ))}
            </select>
          </div>

          <div>模板 id *</div>
          <div>
            <input
              className="p9-field"
              placeholder="模板 id（数字）"
              value={templateId}
              onChange={(e) => {
                setTemplateId(e.target.value);
                clearProposalLink();   // 换了模板 = 换了一条建议，脱开挂接
              }}
            />
            <div className="progress-text">
              同一 (参数类型, 模板 id) 只有一行：再确认就是<b>改这一行</b>，不会越确认越多行。
              素材分 / 全局 也用它定位行 —— 模型里三者共用 <code>scope.template_id</code>，
              这是既有形状，不是本页新增的约定。
            </div>
          </div>

          <div>生效值 *</div>
          <div>
            <input
              className="p9-field"
              placeholder="例如 0.618"
              value={value}
              onChange={(e) => setValue(e.target.value)}
            />
            <div className="progress-text">
              这是要写进库的值。<b>可以直接改</b> —— 人确认的是最终值，不是"同意系统的建议"。
            </div>
          </div>

          <div>确认人 *</div>
          <div>
            <input
              className="p9-field"
              placeholder="店主本人姓名（必填）"
              value={operator}
              onChange={(e) => setOperator(e.target.value)}
            />
            <div className="progress-text">
              写 <code>system</code> / <code>auto</code> / <code>bot</code> 这类占位名会被拒
              （<code>OPERATOR_NOT_HUMAN</code>）。确认人<b>不预填、不记住</b>：记住之后每次点一下
              都等于同一个人签的字，确认就形同虚设。
            </div>
          </div>
        </div>

        <div className="toolbar" style={{ marginTop: 12, marginBottom: 0 }}>
          <button
            className="btn primary"
            onClick={() => void confirm()}
            disabled={busy || !operator.trim() || !templateId.trim() || !value.trim()}
            title={!operator.trim() ? "必须写明确认人" : ""}
          >
            {busy ? "提交中…" : "确认这条生效值"}
          </button>
        </div>

        {lastApplied && (
          <div className="card" style={{ marginTop: 12, background: "var(--panel-2)" }}>
            <div className="section-title" style={{ marginTop: 0 }}>
              已生效（以下全部来自服务端应答）
            </div>
            <div className="meta-grid">
              <div>参数</div>
              <div>
                {lastApplied.param_type} / 模板 {fmt(lastApplied.scope?.template_id)}
              </div>
              <div>生效值</div>
              <div>
                <b>{num(lastApplied.value)}</b>
              </div>
              <div>确认人</div>
              <div>{lastApplied.confirmed_by}</div>
              <div>确认时间</div>
              <div>{lastApplied.confirmed_at}</div>
            </div>
            <div className="progress-text">
              这一条已经写进库了。别把上面这张回执当成"参数一定变好了" ——
              它只说明<b>谁在什么时候定成了这个值</b>。
            </div>
          </div>
        )}
      </div>

      {/* ------------------------------------------------------------ 三、建议值 */}
      {/* `p9-proposals-card` 是给探针的：这一页上「已生效」三个字在别的卡片里
          是**合法**的（刚确认成功那条的回执），全文查就会误判成"把建议说成已生效"。 */}
      <div className="card p9-proposals-card">
        <div className="section-title">
          三、已落库的建议值（不是生效值；关掉页面也还在）
        </div>
        <div className="progress-text">
          这些建议<b>存在库里</b>，随时可以回来看、来确认 —— 不再是"只在算完那一屏才有"。
          每条的 <code>status</code> 都是 <b>pending</b>；有效期 <b>7 天</b>，过期
          <b>只能重算</b>。到期与否是<b>算出来的</b>（不是存的状态），所以不会出现
          "时间过了但系统还说没过期"。
        </div>
        {proposals === null ? (
          <div className="empty">读不到建议值（原因见上面那条错误提示）。</div>
        ) : proposals.length === 0 ? (
          <div className="empty">
            还没有<b>待确认</b>的建议值。点上面的「算一次建议值」会跑归因并把这批建议
            <b>落库</b>。没有建议 <b>≠</b> 参数都对 —— 也可能只是还没算过。
          </div>
        ) : (
          <table className="p9-table p9-table-proposals">
            <thead>
              <tr>
                <th>模板</th>
                <th>当前生效值</th>
                <th>建议值</th>
                <th>样本</th>
                <th>到期</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {proposals.map((p) => (
                <tr key={p.id}>
                  <td>
                    {fmt(p.template_id)}
                    {p.locked ? <div className="progress-text">（人工锁定，仅供参考）</div> : null}
                  </td>
                  <td>{num(p.current_value)}</td>
                  <td>
                    <b>{num(p.proposed_value)}</b>
                  </td>
                  <td>{fmt(p.sample_count)}</td>
                  <td>{p.is_expired ? <b>已过期</b> : fmt(p.expires_at)}</td>
                  <td>
                    <button
                      className="btn sm"
                      onClick={() => adopt(p)}
                      disabled={busy || p.is_expired}
                      title={p.is_expired ? "过期只能重算，不能确认" : "只填进表单，不生效"}
                    >
                      {p.is_expired ? "已过期，需重算" : "填进表单"}
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}

        {run && run.gated && (
          <div className="progress-text">
            这次归因<b>样本不足</b>（{run.gate_note}），所以没有产出新建议。
            样本不足 <b>≠</b> 参数不用改 —— 只表示这批数据还撑不起一个建议。
          </div>
        )}

        {run && run.due_reviews.length > 0 && (
          <div className="progress-text">
            另：有 <b>{run.due_reviews.length}</b> 条知识已过复核周期（
            {run.due_reviews.map((d) => `#${d.knowledge_id} 超 ${d.days_overdue} 天`).join("、")}
            ）。到期<b>只是提醒</b>：状态没动、也没有宣称结论变假 —— 复核与否由人定。
          </div>
        )}
      </div>
    </div>
  );
}
