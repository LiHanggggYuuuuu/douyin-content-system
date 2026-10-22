// 未完成项移交单（P9.2 / T36「列出明确未完成项，不颁发端到端通过」）。
//
// 三条显示纪律：
// 1. **两栏不能合并**：`items`（链上看得到的未完成项）与 `checklist_extras`
//    （手册 §13 里链上根本没有状态可查的事项）。混成一栏会让
//    `READY_FOR_ACCEPTANCE` 永远走不到，也会让清单看起来比实际更完整。
// 2. **verdict 里没有「通过」**：`READY_FOR_ACCEPTANCE` 的措辞是
//    「可以交给店主逐项验收」，界面上必须写着"这不是通过"。
// 3. **owner 三分要显眼**：哪些等店主、哪些等外部、哪些我们改 —— 合成一句"待办"，
//    店主就不知道哪些卡在他身上。
import { useState } from "react";
import { ApiError, handover, type HandoverItem, type HandoverSheet } from "../traceApi";

const VERDICT_LABEL: Record<string, string> = {
  SOFTWARE_BLOCKED: "软件侧有断链 —— 先由我们修",
  WAITING_BUSINESS: "等待真实业务验收",
  READY_FOR_ACCEPTANCE: "可以交给店主逐项验收（这不是通过）",
};

const VERDICT_TONE: Record<string, string> = {
  SOFTWARE_BLOCKED: "🔴",
  WAITING_BUSINESS: "⏳",
  READY_FOR_ACCEPTANCE: "🟢",
};

const OWNER_LABEL: Record<string, string> = {
  software: "我们改",
  owner: "店主做",
  external: "等外部",
};

const KIND_LABEL: Record<string, string> = {
  click: "点一下",
  work: "要干活",
  wait: "只能等",
};

function ItemTable({ rows, withChainFlag }: { rows: HandoverItem[]; withChainFlag: boolean }) {
  if (rows.length === 0) {
    return <div className="empty">这一栏是空的。</div>;
  }
  return (
    <table className="p9-table">
      <thead>
        <tr>
          <th>代码</th>
          <th>谁做</th>
          <th>多费劲</th>
          <th>做什么</th>
          <th>做完哪条会消失</th>
          <th>依据</th>
          {withChainFlag && <th>在链上？</th>}
        </tr>
      </thead>
      <tbody>
        {rows.map((r, i) => (
          <tr key={`${r.code}-${i}`}>
            <td>
              <code>{r.code}</code>
              {r.blocking ? <div className="progress-text">阻塞</div> : null}
            </td>
            <td>{OWNER_LABEL[r.owner] ?? r.owner}</td>
            <td>{KIND_LABEL[r.kind] ?? r.kind}</td>
            <td>{r.action}</td>
            <td>{r.done_when}</td>
            <td>{r.source}</td>
            {withChainFlag && <td>{r.in_chain === false ? "否（链的盲区）" : "是"}</td>}
          </tr>
        ))}
      </tbody>
    </table>
  );
}

export default function HandoverList() {
  const [productId, setProductId] = useState("");
  const [sheet, setSheet] = useState<HandoverSheet | null>(null);
  const [error, setError] = useState<ApiError | Error | null>(null);
  const [busy, setBusy] = useState(false);

  const load = async (pid: string) => {
    if (!pid.trim()) {
      setError(new Error("先填一个商品 id"));
      return;
    }
    setBusy(true);
    setError(null);
    try {
      setSheet(await handover(pid.trim()));
    } catch (e) {
      setSheet(null);
      setError(e instanceof Error ? e : new Error(String(e)));
    } finally {
      setBusy(false);
    }
  };

  const counts = sheet?.counts ?? {};

  return (
    <div>
      <div className="toolbar">
        <span className="section-title">📋 未完成项移交单</span>
        <input
          placeholder="商品 id"
          value={productId}
          onChange={(e) => setProductId(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter") void load(productId);
          }}
          style={{ minWidth: 260 }}
        />
        <button className="btn" onClick={() => void load(productId)} disabled={busy}>
          {busy ? "生成中…" : "生成移交单"}
        </button>
      </div>

      <div className="progress-text">
        这张单子回答「<b>还差什么、谁来做、做完哪一条会消失</b>」。
        链上看得到的放在第一栏；手册 §13 里链上根本没有状态可查的（备份恢复、人工复核签署、
        真实耗时基线等）放在第二栏，并标明「链的盲区」—— 只列第一栏会让清单显得比实际更完整。
      </div>

      {error && (
        <div className="toast">
          生成失败：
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

      {!sheet && !error && (
        <div className="card">
          <div className="empty">还没有生成。填商品 id 后点「生成移交单」。</div>
        </div>
      )}

      {sheet && (
        <>
          <div className="card">
            <div className="section-title">
              {VERDICT_TONE[sheet.verdict] ?? "•"} 判定：{VERDICT_LABEL[sheet.verdict] ?? sheet.verdict}
            </div>
            <div className="meta-grid">
              <div>verdict 原值</div>
              <div>
                <code>{sheet.verdict}</code>
              </div>
              <div>链上项 / 清单外项</div>
              <div>
                {sheet.items.length} / {sheet.checklist_extras.length}
              </div>
              <div>归我们</div>
              <div>{counts.software ?? 0}</div>
              <div>归店主</div>
              <div>{counts.owner ?? 0}</div>
              <div>等外部</div>
              <div>{counts.external ?? 0}</div>
            </div>
            <div className="progress-text">
              ⚠️ 本单<b>只列未完成项，不构成验收通过</b>。`verdict` 的封闭集合里没有 PASS ——
              即使显示「可以交给店主逐项验收」，也只是"可以开始验收"，不是"已经通过"。
            </div>
          </div>

          <div className="card">
            <div className="section-title">
              一、链上未完成项（{sheet.items.length}）
            </div>
            <ItemTable rows={sheet.items} withChainFlag={false} />
          </div>

          <div className="card">
            <div className="section-title">
              二、链看不见、但手册 §13 要求的事项（{sheet.checklist_extras.length}）
            </div>
            <div className="progress-text">
              这些不是数据行，追溯查不到它们 —— 所以单独一栏，不许混进第一栏。
            </div>
            <ItemTable rows={sheet.checklist_extras} withChainFlag />
          </div>

          {Array.isArray(sheet.not_evaluated) && sheet.not_evaluated.length > 0 && (
            <div className="card">
              <div className="section-title">三、明确没判的事（{sheet.not_evaluated.length}）</div>
              <div className="progress-text">
                这些既不是"通过"也不是"失败"，是<b>没有判定条件</b>。写在这里，免得被读成已经没问题。
              </div>
              <pre>{JSON.stringify(sheet.not_evaluated, null, 2)}</pre>
            </div>
          )}
        </>
      )}
    </div>
  );
}
