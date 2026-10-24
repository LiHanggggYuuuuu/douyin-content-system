// 店主行动回执（P9.3 / T36 第三段；手册 §13 第 7 条）。
//
// 判据原文：「至少一个经店主确认的适当行动形成回执，并被下一轮研究/拍摄任务引用；
// 可以是补拍或继续观察，**不要求激活策略或改评分**。」
//
// 因此本页刻意**没有**这些按钮：应用 / 生效 / 改评分 / 一键闭环。
// 不是没做，是判据说"不要求"——做出来就等于提供了一条绕过的路。
//
// 三条显示纪律：
// 1. **"经店主确认"是硬门**：`decided_by` 写系统占位名会被 422 拒（库层还有 CHECK）。
//    界面上要把这句写在输入框旁边，不能等提交失败才让人知道。
// 2. **"被下一轮引用"才叫完成**：登记了但没被引用，状态是「还差一步」，
//    不能显示成"已闭环"。
// 3. **回执只追加**：改主意是再签一条，不是编辑旧的 —— 界面上不给"编辑"。
import { useState } from "react";
import {
  ACTION_DONE_WHEN,
  ACTION_LABEL,
  ApiError,
  createReceipt,
  linkReceipt,
  listReceipts,
  type Receipt,
  type ReceiptPanorama,
} from "../traceApi";

function fmt(v: unknown): string {
  if (v === null || v === undefined || v === "") return "—";
  return String(v);
}

export default function ActionReceipts() {
  const [productId, setProductId] = useState("");
  const [pano, setPano] = useState<ReceiptPanorama | null>(null);
  const [error, setError] = useState<ApiError | Error | null>(null);
  const [note, setNote] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  // 登记表单
  const [action, setAction] = useState("KEEP_OBSERVING");
  const [decidedBy, setDecidedBy] = useState("");
  const [reason, setReason] = useState("");
  const [basisText, setBasisText] = useState("");
  const [fromBriefId, setFromBriefId] = useState("");
  /**
   * **改主意**时填被取代的那条回执 id。
   *
   * ⚠️ 这里刻意**不做"改主意"按钮**：回执只追加，改主意永远是"再登记一条新的"。
   * 有按钮就会有人以为能原地改 —— 那就把审计链改成了可变记录。
   */
  const [supersedesId, setSupersedesId] = useState("");

  // 挂引用：选中的回执 + 目标任务书
  const [linkingId, setLinkingId] = useState<string | null>(null);
  const [linkBriefId, setLinkBriefId] = useState("");
  const [linkNote, setLinkNote] = useState("");

  const showError = (e: unknown) => {
    if (e instanceof ApiError) {
      setError(e);
      setNote(null);
    } else {
      setError(e instanceof Error ? e : new Error(String(e)));
      setNote(null);
    }
  };

  const load = async (pid: string) => {
    if (!pid.trim()) {
      showError(new Error("先填一个商品 id"));
      return;
    }
    setBusy(true);
    setError(null);
    try {
      setPano(await listReceipts(pid.trim()));
    } catch (e) {
      setPano(null);
      showError(e);
    } finally {
      setBusy(false);
    }
  };

  const submitReceipt = async () => {
    const basis = basisText
      .split("\n")
      .map((s) => s.trim())
      .filter(Boolean);
    if (!basis.length) {
      showError(new Error("至少要写一条依据，例如 analysis:12"));
      return;
    }
    setBusy(true);
    setError(null);
    setNote(null);
    try {
      const out = await createReceipt({
        product_id: productId.trim(),
        action,
        decided_by: decidedBy.trim(),
        reason: reason.trim() || null,
        basis,
        from_brief_id: fromBriefId.trim() || null,
        supersedes_id: supersedesId.trim() || null,
      });
      setNote(
        out.created
          ? `已登记回执 ${out.receipt.id}。下一步：把它挂到「更晚」的一轮任务书上。`
          : `同一份决定已存在（回执 ${out.receipt.id}），没有重复登记。`,
      );
      setBasisText("");
      setReason("");
      setSupersedesId("");
      await load(productId);
    } catch (e) {
      showError(e);
    } finally {
      setBusy(false);
    }
  };

  const submitLink = async (receipt: Receipt) => {
    if (!linkBriefId.trim()) {
      showError(new Error("填要挂到哪一份任务书（必须是更晚的一轮）"));
      return;
    }
    setBusy(true);
    setError(null);
    setNote(null);
    try {
      const out = await linkReceipt(receipt.id, {
        brief_id: linkBriefId.trim(),
        note: linkNote.trim() || null,
      });
      setNote(
        out.created
          ? `已把回执挂到任务书 ${linkBriefId.trim()}。这就是判据里的「被下一轮引用」。`
          : "这一对引用已存在，没有重复挂。",
      );
      setLinkingId(null);
      setLinkBriefId("");
      setLinkNote("");
      await load(productId);
    } catch (e) {
      showError(e);
    } finally {
      setBusy(false);
    }
  };

  const counts = pano?.counts;

  return (
    <div>
      <div className="toolbar">
        <span className="section-title">🧾 店主行动回执</span>
        <input
          placeholder="商品 id"
          value={productId}
          onChange={(e) => setProductId(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter") void load(productId);
          }}
          style={{ minWidth: 240 }}
        />
        <button className="btn" onClick={() => void load(productId)} disabled={busy}>
          {busy ? "读取中…" : "查这个商品的回执"}
        </button>
      </div>

      <div className="progress-text">
        判据要求的是「<b>经店主确认</b>的适当行动形成回执，并<b>被下一轮任务引用</b>」。
        所以本页只有两件事可做：登记一个决定、把它挂到更晚的一轮。
        <b>没有「应用」「生效」「改评分」按钮</b> —— 判据明写「不要求激活策略或改评分」。
      </div>

      {error && (
        <div className="toast">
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

      <div className="card">
        <div className="section-title">一、登记一条新回执</div>
        <div className="meta-grid">
          <div>行动</div>
          <div>
            <select value={action} onChange={(e) => setAction(e.target.value)}>
              <option value="KEEP_OBSERVING">继续观察</option>
              <option value="RESHOOT">补拍</option>
            </select>
            <div className="progress-text">
              做完的标志：{ACTION_DONE_WHEN[action]}
            </div>
          </div>

          <div>谁决定的 *</div>
          <div>
            <input
              placeholder="店主本人姓名"
              value={decidedBy}
              onChange={(e) => setDecidedBy(e.target.value)}
              style={{ minWidth: 220 }}
            />
            <div className="progress-text">
              必须写<b>店主本人</b>。写 <code>system</code> / <code>auto</code> /{" "}
              <code>bot</code> 这类占位名会被拒（接口拒一次，数据库还有 CHECK 再拒一次）。
            </div>
          </div>

          <div>理由</div>
          <div>
            <textarea
              rows={2}
              value={reason}
              onChange={(e) => setReason(e.target.value)}
              placeholder="为什么做这个决定（可空）"
              style={{ width: "100%" }}
            />
          </div>

          <div>依据 *</div>
          <div>
            <textarea
              rows={3}
              value={basisText}
              onChange={(e) => setBasisText(e.target.value)}
              placeholder={"每行一条，格式 kind:id\n例：analysis:12\n    snapshot:35"}
              style={{ width: "100%" }}
            />
            <div className="progress-text">
              依据必须指向<b>真实存在的行</b>。没有依据的"适当行动"就是拍脑袋 ——
              服务端会拒（<code>BASIS_REQUIRED</code> / <code>BASIS_NOT_FOUND</code>）。
            </div>
          </div>

          <div>在哪一轮之后</div>
          <div>
            <input
              placeholder="任务书 id（可空）"
              value={fromBriefId}
              onChange={(e) => setFromBriefId(e.target.value)}
              style={{ minWidth: 220 }}
            />
            <div className="progress-text">
              用来判断"下一轮"是否真的更晚。留空则按时间先后判定。
            </div>
          </div>

          <div>取代哪一条（改主意才填）</div>
          <div>
            <input
              className="p9-field"
              placeholder="被取代的回执 id（可空）"
              value={supersedesId}
              onChange={(e) => setSupersedesId(e.target.value)}
              style={{ minWidth: 300 }}
            />
            <div className="progress-text">
              改主意<b>不是原地改</b>：旧的那条永远留着，新的一条指回它 ——
              这样"改过几次主意"是能数出来的。服务端会拒三种情况：
              目标不存在（<code>SUPERSEDE_TARGET_NOT_FOUND</code>）、
              跨商品（<code>CROSS_PRODUCT_REF</code>）、
              目标已被别的回执取代过（<code>ALREADY_SUPERSEDED</code>）。
            </div>
          </div>
        </div>

        <div className="toolbar">
          <button
            className="btn"
            onClick={() => void submitReceipt()}
            disabled={busy || !productId.trim() || !decidedBy.trim()}
            title={!decidedBy.trim() ? "必须写清是谁决定的" : ""}
          >
            {busy ? "提交中…" : "登记回执"}
          </button>
        </div>
      </div>

      {pano && (
        <div className="card">
          <div className="section-title">
            二、这个商品的回执（共 {counts?.receipts ?? 0} 条：已被引用{" "}
            {counts?.cited ?? 0}，还未被引用 {counts?.uncited ?? 0}）
          </div>
          {pano.note && <div className="progress-text">{pano.note}</div>}

          {pano.receipts.length === 0 ? (
            <div className="empty">
              还没有任何行动回执。这不是「不需要行动」，而是「<b>店主还没做过决定</b>」。
            </div>
          ) : (
            <table className="p9-table">
              <thead>
                <tr>
                  <th>行动</th>
                  <th>谁决定</th>
                  <th>时间</th>
                  <th>理由</th>
                  <th>依据</th>
                  <th>取代关系</th>
                  <th>被哪几轮引用</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {pano.receipts.map((r) => {
                  const cited = r.cited_by ?? [];
                  return (
                    <tr key={r.id}>
                      <td>{ACTION_LABEL[r.action] ?? r.action}</td>
                      <td>{fmt(r.decided_by)}</td>
                      <td>{fmt(r.decided_at)}</td>
                      <td>{fmt(r.reason)}</td>
                      <td>
                        {(r.basis ?? []).map((b) => (
                          <div key={b}>
                            <code>{b}</code>
                          </div>
                        ))}
                      </td>
                      <td>
                        {r.supersedes_id ? (
                          <>
                            取代 <code>{r.supersedes_id.slice(0, 8)}…</code>
                          </>
                        ) : (
                          <span>—（首条）</span>
                        )}
                      </td>
                      <td>
                        {cited.length === 0 ? (
                          <span>还没被引用 —— 差这一步</span>
                        ) : (
                          cited.map((c) => (
                            <div key={c.brief_id}>
                              <code>{c.brief_id}</code>
                              {c.note ? `（${c.note}）` : ""}
                            </div>
                          ))
                        )}
                      </td>
                      <td>
                        {linkingId === r.id ? (
                          <>
                            <input
                              placeholder="下一轮任务书 id"
                              value={linkBriefId}
                              onChange={(e) => setLinkBriefId(e.target.value)}
                              style={{ minWidth: 180 }}
                            />
                            <input
                              placeholder="备注（可空）"
                              value={linkNote}
                              onChange={(e) => setLinkNote(e.target.value)}
                              style={{ minWidth: 140, marginTop: 4 }}
                            />
                            <div style={{ marginTop: 4 }}>
                              <button
                                className="btn"
                                onClick={() => void submitLink(r)}
                                disabled={busy}
                              >
                                确认挂接
                              </button>
                              <button
                                className="btn"
                                onClick={() => {
                                  setLinkingId(null);
                                  setLinkBriefId("");
                                  setLinkNote("");
                                }}
                              >
                                取消
                              </button>
                            </div>
                          </>
                        ) : (
                          <button
                            className="btn"
                            onClick={() => {
                              setLinkingId(r.id);
                              setLinkBriefId("");
                              setLinkNote("");
                            }}
                            disabled={busy}
                          >
                            挂到下一轮
                          </button>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}

          <div className="progress-text">
            「被引用」只说明下一轮任务书<b>指回了</b>这条回执，不说明这一轮做得更好 ——
            经营效果要比下一轮的真实指标。想让"继续观察"生效，就在下一轮任务书里写明并挂回这条回执。
          </div>
        </div>
      )}

      {!pano && !error && (
        <div className="card">
          <div className="empty">
            填商品 id 后点「查这个商品的回执」，就能看到已有的回执与各自被哪几轮引用。
          </div>
        </div>
      )}
    </div>
  );
}
