// 全店待办（P9 b6）——「店主今天一共要做什么」。
//
// 这张表存在的唯一意义是回答「**还差什么、谁来做**」，所以四条显示纪律：
//
// 1. **三栏不许合并**（我们改 / 店主做 / 等外部）。合成一句"待办"，店主就不知道
//    哪些卡在他身上；而且"等外部"那栏不是任何人能推动的，混进去只会制造焦虑。
// 2. **清单外事项单独一栏、只算一次**。手册 §13 里链上根本查不到的那几条
//    （备份恢复手册、耗时基线…）是**店铺级**的，不是每个商品各一份。
//    混进上面三栏，`READY_FOR_ACCEPTANCE` 会永远走不到。
// 3. **没有整店判定**。`store_verdict` 后端恒为 `null`：把一个商品的进度
//    说成全店的进度，是最容易犯的错。界面必须把这句话写出来，而不是留一片空白。
// 4. **空表 ≠ 通过**。没有商品时这张表也是空的 —— 但清单外事项仍然非空，
//    所以"什么都没了"这个读法是错的。
import { useCallback, useEffect, useState } from "react";
import {
  ApiError,
  storeHandover,
  type HandoverItem,
  type StoreHandover,
  type StoreTodo,
} from "../traceApi";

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

const VERDICT_LABEL: Record<string, string> = {
  SOFTWARE_BLOCKED: "软件侧有断链",
  WAITING_BUSINESS: "等待真实业务验收",
  READY_FOR_ACCEPTANCE: "可以逐项验收（不是通过）",
};

const VERDICT_TONE: Record<string, string> = {
  SOFTWARE_BLOCKED: "🔴",
  WAITING_BUSINESS: "⏳",
  READY_FOR_ACCEPTANCE: "🟢",
};

/** 三栏的渲染顺序与后端 `OWNERS` 一致（`software` → `owner` → `external`）。 */
const BUCKETS: { key: "software" | "owner" | "external"; cls: string; hint: string }[] = [
  {
    key: "software",
    cls: "p9-table-store-software",
    hint: "这些在我们这边，不用等业务事件 —— 修完再重看这张表。",
  },
  {
    key: "owner",
    cls: "p9-table-store-owner",
    hint: "这些只有店主能做。别的栏再空，这一栏不空就说明还差业务动作。",
  },
  {
    key: "external",
    cls: "p9-table-store-external",
    hint: "这些谁也推不动，只能等（平台窗口、外部来源可用性）。",
  },
];

function TodoTable({ rows, cls }: { rows: StoreTodo[]; cls: string }) {
  if (rows.length === 0) {
    return <div className="empty">这一栏是空的。</div>;
  }
  return (
    <table className={`p9-table ${cls}`}>
      <thead>
        <tr>
          <th>商品</th>
          <th>代码</th>
          <th>多费劲</th>
          <th>做什么</th>
          <th>做完哪条会消失</th>
          <th>依据</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((r) => (
          <tr key={`${r.product_id}-${r.code}`}>
            <td>
              {r.product_name || <span className="muted">（无名）</span>}
              <div className="progress-text">
                <code>{r.product_id.slice(0, 8)}…</code>
              </div>
            </td>
            <td>
              <code>{r.code}</code>
              {r.blocking ? <div className="progress-text">阻塞</div> : null}
            </td>
            <td>{KIND_LABEL[r.kind] ?? r.kind}</td>
            <td>{r.action}</td>
            <td>{r.done_when}</td>
            <td>{r.source}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function ExtrasTable({ rows }: { rows: HandoverItem[] }) {
  if (rows.length === 0) {
    return <div className="empty">这一栏是空的。</div>;
  }
  return (
    <table className="p9-table p9-table-store-extras">
      <thead>
        <tr>
          <th>代码</th>
          <th>谁做</th>
          <th>做什么</th>
          <th>做完哪条会消失</th>
          <th>依据</th>
          <th>在链上？</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((r, i) => (
          <tr key={`${r.code}-${i}`}>
            <td>
              <code>{r.code}</code>
            </td>
            <td>{OWNER_LABEL[r.owner] ?? r.owner}</td>
            <td>{r.action}</td>
            <td>{r.done_when}</td>
            <td>{r.source}</td>
            <td>{r.in_chain === false ? "否（链的盲区）" : "是"}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

export default function StoreTodos() {
  const [data, setData] = useState<StoreHandover | null>(null);
  const [error, setError] = useState<ApiError | Error | null>(null);
  const [busy, setBusy] = useState(false);

  // 全店视图不需要输入：进页面就该看到"今天要做什么"
  const load = useCallback(async () => {
    setBusy(true);
    setError(null);
    try {
      setData(await storeHandover());
    } catch (e) {
      setData(null);
      setError(e instanceof Error ? e : new Error(String(e)));
    } finally {
      setBusy(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const counts = data?.counts ?? {};
  const scanned = data?.products_scanned ?? 0;

  return (
    <div>
      <div className="toolbar">
        <span className="section-title">🗂️ 全店待办</span>
        <button className="btn" onClick={() => void load()} disabled={busy}>
          {busy ? "汇总中…" : "重新汇总"}
        </button>
        <span className="progress-text">
          扫了 {scanned} / {data?.products_total ?? 0} 个商品
        </span>
      </div>

      <div className="progress-text">
        这张表回答「<b>全店还差什么、各归谁做</b>」。它<b>不给整店判定</b>，
        也不提供"全部完成"之类的按钮 —— 单个商品做到哪一步，去「未完成项移交单」按商品 id 查。
      </div>

      {error && (
        <div className="toast">
          汇总失败：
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

      {!data && !error && <div className="card"><div className="empty">正在汇总…</div></div>}

      {data && (
        <>
          {data.truncated && (
            <div className="toast p9-store-truncated">
              ⚠️ 只扫了前 {data.products_scanned} 个商品（共 {data.products_total} 个）。
              后面的商品<b>没有出现在这张表里</b> —— 这不等于它们没有待办。
            </div>
          )}

          <div className="card p9-store-card">
            <div className="section-title">一、总览</div>
            <div className="meta-grid p9-store-counts">
              <div>归我们</div>
              <div>{counts.software ?? 0}</div>
              <div>归店主</div>
              <div>{counts.owner ?? 0}</div>
              <div>等外部</div>
              <div>{counts.external ?? 0}</div>
              <div>其中真断链（阻塞）</div>
              <div>{counts.blocking_items ?? 0}</div>
              <div>链上项小计</div>
              <div>{counts.chain_items ?? 0}</div>
              <div>清单外事项（店铺级，只算一次）</div>
              <div>{counts.checklist_items ?? 0}</div>
              <div>合计</div>
              <div>{counts.total ?? 0}</div>
            </div>
            {/* ⚠️ 这一块**必须显式处理 `store_verdict`**，不能装作没这个字段。
                装作没有，探针就无法证明"页面没有替后端补一个整店判定" ——
                注入一份带 verdict 的响应也不会让任何断言变红（等于没约束）。
                后端恒返回 null，所以正常路径永远走上面那支。 */}
            {data.store_verdict === null ? (
              <div className="progress-text p9-store-no-verdict">
                <b>整店判定：没有这一项。</b>
                {data.why_no_store_verdict}
              </div>
            ) : (
              <div className="progress-text toast p9-store-unexpected-verdict">
                整店判定：<code>{String(data.store_verdict)}</code>
                —— ⚠️ 后端本不该给这个字段（它的封闭集合里没有整店档位），
                看到它请当作缺陷上报，<b>不要</b>当成验收结论。
              </div>
            )}
            <div className="progress-text">
              判定分布（各商品各自的，不是整店的）：
              {Object.keys(data.verdict_counts).length === 0 ? (
                <span className="muted">—（一个商品都没扫到）</span>
              ) : (
                Object.entries(data.verdict_counts).map(([k, v]) => (
                  <span key={k}>
                    {" "}
                    {VERDICT_TONE[k] ?? "•"} {VERDICT_LABEL[k] ?? k} {v}
                  </span>
                ))
              )}
            </div>
            <div className="progress-text">{data.note}</div>
          </div>

          {BUCKETS.map((b) => (
            <div className="card" key={b.key}>
              <div className="section-title">
                二·{OWNER_LABEL[b.key]}（{data.by_owner[b.key].length}）
              </div>
              <div className="progress-text">{b.hint}</div>
              <TodoTable rows={data.by_owner[b.key]} cls={b.cls} />
            </div>
          ))}

          <div className="card">
            <div className="section-title">
              三、链上看不见、但手册 §13 要求的事项（{data.checklist_extras.length}，店铺级只算一次）
            </div>
            <div className="progress-text">
              这些不是数据行，追溯查不到 —— 所以单独一栏。<b>它们不随商品数变多</b>：
              备份恢复手册只有一份，不是每个商品一份。
            </div>
            <ExtrasTable rows={data.checklist_extras} />
          </div>

          <div className="card">
            <div className="section-title">四、各商品摘要（{data.products.length}）</div>
            <div className="progress-text">
              这里<b>只有判定和待办代码，没有条目明细</b> —— 明细只留在移交单页，避免两处说法不一致。
            </div>
            {data.products.length === 0 ? (
              <div className="empty">还没有商品。</div>
            ) : (
              <table className="p9-table p9-table-store-products">
                <thead>
                  <tr>
                    <th>商品</th>
                    <th>内容数</th>
                    <th>判定</th>
                    <th>还差哪几类</th>
                    <th>断链</th>
                  </tr>
                </thead>
                <tbody>
                  {data.products.map((p) => (
                    <tr key={p.product_id}>
                      <td>
                        {p.name}
                        <div className="progress-text">
                          <code>{p.product_id}</code>
                        </div>
                      </td>
                      <td>{p.content_count}</td>
                      <td>
                        {VERDICT_TONE[p.verdict] ?? "•"} {VERDICT_LABEL[p.verdict] ?? p.verdict}
                      </td>
                      <td>
                        {p.open_codes.length === 0 ? (
                          <span className="muted">—（链上没有未完成项）</span>
                        ) : (
                          p.open_codes.join("、")
                        )}
                      </td>
                      <td>{p.blocking_codes.length === 0 ? "—" : p.blocking_codes.join("、")}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
            {data.products_without_content.length > 0 && (
              <div className="progress-text">
                其中 {data.products_without_content.length} 个商品<b>还没有任何内容</b>：
                {data.products_without_content.map((p) => p.name).join("、")}
                —— 它们的待办是「还没有任务书」，不是「没事」。
              </div>
            )}
          </div>

          {Array.isArray(data.not_evaluated) && data.not_evaluated.length > 0 && (
            <div className="card">
              <div className="section-title">五、明确没判的事（{data.not_evaluated.length}）</div>
              <div className="progress-text">
                这些既不是"通过"也不是"失败"，是<b>没有判定条件</b>。
              </div>
              <pre>{JSON.stringify(data.not_evaluated, null, 2)}</pre>
            </div>
          )}
        </>
      )}
    </div>
  );
}
