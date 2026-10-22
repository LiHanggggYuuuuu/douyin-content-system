// 全链路追溯（P9.1 / T36）—— 从任一结果出发，只读重建它的全部输入版本。
//
// 三条显示纪律：
// 1. **broken 与 waiting 分两个区块**：「接不上」和「还没发生」是两件事，
//    混在一起会让人去修一个不存在的问题。
// 2. **closed=true 不等于通过**：它只到「记录层面」，界面上必须把这句写出来。
// 3. **null 显示「—」**，不补 0、不猜。缺失的指标不是 0 播放。
import { useState } from "react";
import {
  ANCHOR_KINDS,
  ApiError,
  traceChain,
  type TraceChain as TraceChainData,
  type TraceIssue,
  type TraceLink,
  type TraceNode,
} from "../traceApi";

function fmt(v: unknown): string {
  if (v === null || v === undefined || v === "") return "—";
  if (typeof v === "boolean") return v ? "是" : "否";
  return String(v);
}

function IssueList({ rows, tone }: { rows: TraceIssue[]; tone: "broken" | "waiting" }) {
  if (rows.length === 0) {
    return (
      <div className="empty">
        {tone === "broken" ? "没有断链。" : "没有等待项。"}
      </div>
    );
  }
  return (
    <table className="p9-table">
      <thead>
        <tr>
          <th>代码</th>
          <th>说明</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((r, i) => (
          <tr key={`${r.code}-${i}`}>
            <td>
              <code>{r.code}</code>
            </td>
            <td>{r.detail}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function NodeTable({ nodes }: { nodes: TraceNode[] }) {
  if (nodes.length === 0) return <div className="empty">这条链没有任何节点。</div>;
  return (
    <table className="p9-table">
      <thead>
        <tr>
          <th>阶段</th>
          <th>id</th>
          <th>版本</th>
          <th>状态</th>
          <th>标签</th>
          <th>引用</th>
        </tr>
      </thead>
      <tbody>
        {nodes.map((n) => (
          <tr key={n.ref}>
            <td>{n.kind}</td>
            <td>{fmt(n.id)}</td>
            <td>{fmt(n.version)}</td>
            <td>{fmt(n.status)}</td>
            <td>{fmt(n.label)}</td>
            <td>
              <code>{n.ref}</code>
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function LinkTable({ links }: { links: TraceLink[] }) {
  if (links.length === 0) return <div className="empty">没有边。</div>;
  const shared = links.filter((l) => l.via_kind === "shared_list").length;
  return (
    <>
      <div className="progress-text">
        共 {links.length} 条边，其中 <b>{shared}</b> 条是「集合相交」（<code>shared_list</code>）——
        这类边的精度<b>低于外键</b>，别当成精确指向。
      </div>
      <table className="p9-table">
        <thead>
          <tr>
            <th>从</th>
            <th>到</th>
            <th>via（真实列名）</th>
            <th>精度</th>
          </tr>
        </thead>
        <tbody>
          {links.map((l, i) => (
            <tr key={`${l.from}-${l.to}-${i}`}>
              <td>
                <code>{l.from}</code>
              </td>
              <td>
                <code>{l.to}</code>
              </td>
              <td>
                <code>{l.via}</code>
              </td>
              <td>{l.via_kind === "shared_list" ? "集合相交（较低）" : "外键"}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </>
  );
}

export default function TraceChain() {
  const [kind, setKind] = useState<string>("product");
  const [id, setId] = useState("");
  const [data, setData] = useState<TraceChainData | null>(null);
  const [error, setError] = useState<ApiError | Error | null>(null);
  const [busy, setBusy] = useState(false);
  const [checkFiles, setCheckFiles] = useState(true);

  const run = async () => {
    if (!id.trim()) {
      setError(new Error("先填一个锚点 id"));
      return;
    }
    setBusy(true);
    setError(null);
    try {
      setData(await traceChain(kind, id.trim(), checkFiles));
    } catch (e) {
      setData(null);
      setError(e instanceof Error ? e : new Error(String(e)));
    } finally {
      setBusy(false);
    }
  };

  const lookups = (data?.lookups ?? {}) as Record<string, unknown>;
  const claim = lookups.claim_basis as { claims?: unknown[]; note?: string } | undefined;
  const shots = lookups.shot_origins as
    | { shots?: unknown[]; unresolved?: number; note?: string }
    | undefined;
  const metrics = lookups.conclusion_metrics as
    | { metrics?: unknown[]; note?: string }
    | undefined;

  return (
    <div>
      <div className="toolbar">
        <span className="section-title">🧭 全链路追溯（只读）</span>
        <select value={kind} onChange={(e) => setKind(e.target.value)}>
          {ANCHOR_KINDS.map(([v, label]) => (
            <option key={v} value={v}>
              {label}（{v}）
            </option>
          ))}
        </select>
        <input
          placeholder="锚点 id"
          value={id}
          onChange={(e) => setId(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter") void run();
          }}
          style={{ minWidth: 220 }}
        />
        <label style={{ display: "flex", alignItems: "center", gap: 4 }}>
          <input
            type="checkbox"
            checked={checkFiles}
            onChange={(e) => setCheckFiles(e.target.checked)}
          />
          检查原片文件是否存在
        </label>
        <button className="btn" onClick={() => void run()} disabled={busy}>
          {busy ? "查询中…" : "追溯"}
        </button>
      </div>

      <div className="progress-text">
        追溯只回答「<b>当时那一版用了什么</b>」。它没有任何写操作——要改状态请走各业务端点，
        改完再回来查。锚点支持：商品 / 任务书 / 计划 / 成片 / 发布 / 分析 / 反馈包 / 内容证据。
      </div>

      {error && (
        <div className="toast">
          查询失败：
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

      {!data && !error && (
        <div className="card">
          <div className="empty">
            还没有查询。选一个锚点类型、填 id，然后点「追溯」。
            不知道该填什么就先在「商品与事实」里挑一个商品 id。
          </div>
        </div>
      )}

      {data && (
        <>
          <div className="card">
            <div className="section-title">主干</div>
            <div className="meta-grid">
              <div>schema</div>
              <div>
                <code>{data.schema_version}</code>
              </div>
              <div>锚点</div>
              <div>
                <code>
                  {data.anchor.kind}:{data.anchor.id}
                </code>
              </div>
              <div>商品</div>
              <div>{fmt(data.spine.product_id)}</div>
              <div>任务书</div>
              <div>
                {fmt(data.spine.brief_id)}（v{fmt(data.spine.brief_version)}）
              </div>
              <div>阶段</div>
              <div>{fmt(data.completeness.stage)}</div>
              <div>记录层面已齐</div>
              <div>{fmt(data.completeness.closed)}</div>
              <div>当前等待</div>
              <div>{fmt(data.completeness.waiting_reason)}</div>
            </div>
            <div className="progress-text">
              ⚠️ 「记录层面已齐 = 是」<b>不代表经营效果已验证，也不代表端到端通过</b>。
              按主 PRD §15，只有真实发布 + 成熟窗口回流才算业务闭环。
            </div>
            {data.completeness.waiting_detail && (
              <div className="progress-text">
                等待原因：{data.completeness.waiting_detail}
              </div>
            )}
          </div>

          <div className="card">
            <div className="section-title">
              🔴 断链 broken（{data.broken.length}）—— 数据接不上，要先去修
            </div>
            <IssueList rows={data.broken} tone="broken" />
          </div>

          <div className="card">
            <div className="section-title">
              ⏳ 等待 waiting（{data.waiting.length}）—— 还没发生，不是失败
            </div>
            <IssueList rows={data.waiting} tone="waiting" />
          </div>

          <div className="card">
            <div className="section-title">节点（{data.nodes.length}）</div>
            <NodeTable nodes={data.nodes} />
          </div>

          <div className="card">
            <div className="section-title">跳转依据（{data.links.length}）</div>
            <LinkTable links={data.links} />
          </div>

          <div className="card">
            <div className="section-title">三段可查（T36「店主能找出」）</div>
            {!data.lookups ? (
              <div className="empty">这条链没有可查的三段。</div>
            ) : (
              <>
                <div className="section-title">口播依据</div>
                {claim?.claims && claim.claims.length > 0 ? (
                  <pre>{JSON.stringify(claim.claims, null, 2)}</pre>
                ) : (
                  <div className="empty">{claim?.note ?? "没有口播依据可查。"}</div>
                )}

                <div className="section-title">镜头原片</div>
                {shots?.shots && shots.shots.length > 0 ? (
                  <>
                    <pre>{JSON.stringify(shots.shots, null, 2)}</pre>
                    {typeof shots.unresolved === "number" && shots.unresolved > 0 && (
                      <div className="toast">
                        有 {shots.unresolved} 个片段找不到对应镜头 —— 这是<b>缺失</b>，不是「没有原片」。
                      </div>
                    )}
                  </>
                ) : (
                  <div className="empty">{shots?.note ?? "没有镜头原片可查。"}</div>
                )}

                <div className="section-title">结论指标</div>
                {metrics?.metrics && metrics.metrics.length > 0 ? (
                  <pre>{JSON.stringify(metrics.metrics, null, 2)}</pre>
                ) : (
                  <div className="empty">{metrics?.note ?? "没有结论指标可查。"}</div>
                )}
                <div className="progress-text">
                  指标里的 <code>null</code> 表示「这一项没采到」，<b>不是 0</b>。
                </div>
              </>
            )}
          </div>

          {data.notes.length > 0 && (
            <div className="card">
              <div className="section-title">需要注意但不构成断链（{data.notes.length}）</div>
              <table className="p9-table">
                <thead>
                  <tr>
                    <th>代码</th>
                    <th>说明</th>
                  </tr>
                </thead>
                <tbody>
                  {data.notes.map((n, i) => (
                    <tr key={`${n.code}-${i}`}>
                      <td>
                        <code>{n.code}</code>
                      </td>
                      <td>
                        {n.detail}
                        {n.impact ? <div className="progress-text">{String(n.impact)}</div> : null}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </>
      )}
    </div>
  );
}
