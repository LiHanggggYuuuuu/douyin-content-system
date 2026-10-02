// P2.2 商品与事实工作台（契约 §3/§4；实施手册 §6 P2.2）。
//
// 界面上刻意体现的三件事：
// 1. 新建商品时若已有同名，**明确列出**候选并说明不会自动合并；
// 2. 到货状态只能由人点选确认，界面不提供任何"按日期推断"的入口；
// 3. 四处核验的结果以 allowed 为准，被拦下时显示原因与"该怎么办"，
//    而不是把 HTTP 200 显示成成功。
import { useCallback, useEffect, useState } from "react";
import {
  ApiError,
  CHECKPOINTS,
  CHECKPOINT_LABEL,
  type Checkpoint,
  type EligibilityResult,
  type FactVersion,
  type ProductBrief,
  type SameNameProduct,
  type VariantBrief,
  checkEligibility,
  confirmArrival,
  createFacts,
  createProduct,
  createVariant,
  getProduct,
  linkSource,
  listFacts,
  listGateChecks,
  listProducts,
  setProductionState,
} from "../productsApi";

const ARRIVAL_LABEL: Record<string, string> = {
  UNKNOWN: "未知（待店主确认）",
  NOT_ARRIVED: "未到货",
  PARTIALLY_ARRIVED: "部分到货",
  ARRIVED: "已到货",
};

const FACT_SOURCE_LABEL: Record<string, string> = {
  OWNER_CONFIRMED: "店主确认",
  OWNER_MEASURED: "实测",
  SOURCE_RECORD: "源记录",
};

export default function ProductFacts() {
  const [products, setProducts] = useState<ProductBrief[]>([]);
  const [query, setQuery] = useState("");
  const [selected, setSelected] = useState<ProductBrief | null>(null);
  const [variant, setVariant] = useState<VariantBrief | null>(null);
  const [facts, setFacts] = useState<FactVersion[]>([]);
  const [gates, setGates] = useState<
    Array<{ id: string; checkpoint: string; allowed: boolean; reason_code: string | null; checked_at: string }>
  >([]);
  const [verdicts, setVerdicts] = useState<Partial<Record<Checkpoint, EligibilityResult>>>({});
  const [toast, setToast] = useState("");
  const [sameName, setSameName] = useState<SameNameProduct[]>([]);
  const [busy, setBusy] = useState(false);

  const [newName, setNewName] = useState("");
  const [variantKey, setVariantKey] = useState("");
  const [sku, setSku] = useState("");
  const [linkRecordId, setLinkRecordId] = useState("");
  const [factField, setFactField] = useState("");
  const [factValue, setFactValue] = useState("");
  const [factSource, setFactSource] = useState("OWNER_MEASURED");
  const [factEvidence, setFactEvidence] = useState("");
  const [unknownFields, setUnknownFields] = useState("");

  const fail = (err: unknown) => {
    if (err instanceof ApiError) {
      setToast(`${err.message}${err.hint ? ` —— ${err.hint}` : ""}`);
    } else {
      setToast(String(err));
    }
  };

  const loadList = useCallback(async () => {
    try {
      const data = await listProducts({ query: query || undefined });
      setProducts(data.items);
    } catch (err) {
      fail(err);
    }
  }, [query]);

  useEffect(() => {
    void loadList();
  }, [loadList]);

  const openProduct = async (productId: string) => {
    try {
      const detail = await getProduct(productId);
      setSelected(detail);
      const first = detail.variants?.[0] ?? null;
      setVariant(first);
      setVerdicts({});
    } catch (err) {
      fail(err);
    }
  };

  const loadFacts = useCallback(async (variantId: string) => {
    try {
      const data = await listFacts(variantId);
      setFacts(data.items);
      const history = await listGateChecks(variantId);
      setGates(history.items);
    } catch (err) {
      fail(err);
    }
  }, []);

  useEffect(() => {
    if (variant) void loadFacts(variant.id);
    else {
      setFacts([]);
      setGates([]);
    }
  }, [variant, loadFacts]);

  const run = async (action: () => Promise<void>) => {
    setBusy(true);
    setToast("");
    try {
      await action();
    } catch (err) {
      fail(err);
    } finally {
      setBusy(false);
    }
  };

  const refreshSelected = async (productId: string) => {
    const detail = await getProduct(productId);
    setSelected(detail);
    if (variant) {
      const updated = detail.variants?.find((v) => v.id === variant.id) ?? null;
      setVariant(updated);
      if (updated) await loadFacts(updated.id);
    }
  };

  return (
    <div className="page-stack">
      <div className="toolbar">
        <input
          placeholder="按名字搜索商品"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && void loadList()}
        />
        <button className="btn" onClick={() => void loadList()}>
          搜索
        </button>
        <span className="progress-text">共 {products.length} 个商品</span>
      </div>

      {toast && <div className="toast">{toast}</div>}

      <div className="card">
        <div className="section-title">新建商品（同名不会自动合并）</div>
        <div className="toolbar">
          <input
            placeholder="商品名称"
            value={newName}
            onChange={(e) => setNewName(e.target.value)}
          />
          <button
            className="btn"
            disabled={busy || !newName.trim()}
            onClick={() =>
              void run(async () => {
                const result = await createProduct({ name: newName.trim() });
                setSameName(result.same_name_products);
                setNewName("");
                setToast(
                  result.same_name_products.length
                    ? `已新建。注意：已有 ${result.same_name_products.length} 个同名商品，系统不会自动合并，请人工决定是否关联到同一个。`
                    : "已新建商品",
                );
                await loadList();
                await openProduct(result.product.id);
              })
            }
          >
            新建
          </button>
        </div>
        {sameName.length > 0 && (
          <div className="hint-item">
            同名既有商品（{sameName.length}）：
            {sameName.map((p) => (
              <button key={p.id} className="btn" onClick={() => void openProduct(p.id)}>
                {p.name} · {p.production_state}
              </button>
            ))}
          </div>
        )}
      </div>

      <div className="card">
        <div className="section-title">商品列表</div>
        {products.length === 0 ? (
          <div className="empty">还没有商品。先同步选品来源，再新建并显式关联。</div>
        ) : (
          products.map((p) => (
            <div key={p.id} className="row-item">
              <div className="row-main">
                <button className="btn" onClick={() => void openProduct(p.id)}>
                  {p.name}
                </button>
                <span className="badge">{p.production_state}</span>
                {p.same_name_count > 0 && (
                  <span className="badge">同名 {p.same_name_count}</span>
                )}
              </div>
              <div className="row-sub">
                {p.source_link
                  ? `来源 ${p.source_link.source_record_id} / 批次 ${
                      p.source_link.batch_id ?? "—"
                    }${p.source_link.present ? "" : "（已消失）"}`
                  : "未关联来源"}
              </div>
            </div>
          ))
        )}
      </div>

      {selected && (
        <>
          <div className="card">
            <div className="section-title">
              {selected.name} · 生产状态 {selected.production_state}
            </div>
            <div className="meta-grid">
              <div>
                <b>来源记录</b>
                <div>{selected.source_link?.source_record_id ?? "未关联"}</div>
              </div>
              <div>
                <b>批次</b>
                <div>{selected.source_link?.batch_id ?? "—"}</div>
              </div>
              <div>
                <b>同名商品</b>
                <div>{selected.same_name_count}</div>
              </div>
            </div>
            <div className="toolbar">
              <input
                placeholder="要关联的源记录 ID"
                value={linkRecordId}
                onChange={(e) => setLinkRecordId(e.target.value)}
              />
              <button
                className="btn"
                disabled={busy || !linkRecordId.trim()}
                onClick={() =>
                  void run(async () => {
                    await linkSource(selected.id, {
                      source_record_id: linkRecordId.trim(),
                    });
                    setLinkRecordId("");
                    setToast("已关联来源记录");
                    await refreshSelected(selected.id);
                  })
                }
              >
                显式关联来源
              </button>
              <select
                value={selected.production_state}
                onChange={(e) =>
                  void run(async () => {
                    await setProductionState(selected.id, e.target.value);
                    await refreshSelected(selected.id);
                  })
                }
              >
                {["DRAFT", "CANDIDATE", "RESEARCH", "PREP", "READY", "PUBLISHED", "ARCHIVED"].map(
                  (s) => (
                    <option key={s} value={s}>
                      {s}
                    </option>
                  ),
                )}
              </select>
            </div>
          </div>

          <div className="card">
            <div className="section-title">规格（款式 / SKU）</div>
            <div className="toolbar">
              <input
                placeholder="规格键，如 链长=45cm"
                value={variantKey}
                onChange={(e) => setVariantKey(e.target.value)}
              />
              <input placeholder="平台 SKU（字符串）" value={sku} onChange={(e) => setSku(e.target.value)} />
              <button
                className="btn"
                disabled={busy || !variantKey.trim()}
                onClick={() =>
                  void run(async () => {
                    await createVariant(selected.id, {
                      variant_key: variantKey.trim(),
                      merchant_sku_id: sku || undefined,
                    });
                    setVariantKey("");
                    setSku("");
                    await refreshSelected(selected.id);
                  })
                }
              >
                新增规格
              </button>
            </div>
            {(selected.variants ?? []).map((v) => (
              <div key={v.id} className="hint-item">
                <button className="btn" onClick={() => setVariant(v)}>
                  {v.variant_key}
                </button>
                <span className="badge">{ARRIVAL_LABEL[v.arrival_state] ?? v.arrival_state}</span>
                <span className="progress-text">
                  SKU {v.merchant_sku_id ?? "—"} · 事实版本 {v.latest_fact_version?.version ?? "无"}
                </span>
              </div>
            ))}
          </div>

          {variant && (
            <>
              <div className="card">
                <div className="section-title">
                  规格 {variant.variant_key} · 到货状态（只能由人确认）
                </div>
                <div className="toolbar">
                  {Object.keys(ARRIVAL_LABEL).map((state) => (
                    <button
                      key={state}
                      className="btn"
                      disabled={busy}
                      onClick={() =>
                        void run(async () => {
                          await confirmArrival(variant.id, state, "店主");
                          setToast(`到货状态已由店主确认为：${ARRIVAL_LABEL[state]}`);
                          await refreshSelected(selected.id);
                        })
                      }
                    >
                      {ARRIVAL_LABEL[state]}
                    </button>
                  ))}
                </div>
                <div className="progress-text">
                  确认人 {variant.arrival_confirmed_by ?? "—"} ·{" "}
                  {variant.arrival_confirmed_at ?? "尚未确认"}
                </div>
              </div>

              <div className="card">
                <div className="section-title">商品事实（必须带来源，参考口播不予采纳）</div>
                <div className="toolbar">
                  <input
                    placeholder="字段名，如 weight_g"
                    value={factField}
                    onChange={(e) => setFactField(e.target.value)}
                  />
                  <input
                    placeholder="取值，如 4.2"
                    value={factValue}
                    onChange={(e) => setFactValue(e.target.value)}
                  />
                  <select value={factSource} onChange={(e) => setFactSource(e.target.value)}>
                    {Object.entries(FACT_SOURCE_LABEL).map(([k, label]) => (
                      <option key={k} value={k}>
                        {label}
                      </option>
                    ))}
                  </select>
                  <input
                    placeholder="证据（可空），如 SCALE-20260917"
                    value={factEvidence}
                    onChange={(e) => setFactEvidence(e.target.value)}
                  />
                </div>
                <div className="toolbar">
                  <input
                    placeholder="仍待确认的字段，逗号分隔"
                    value={unknownFields}
                    onChange={(e) => setUnknownFields(e.target.value)}
                  />
                  <button
                    className="btn"
                    disabled={busy || !factField.trim()}
                    onClick={() =>
                      void run(async () => {
                        await createFacts(variant.id, {
                          facts: {
                            [factField.trim()]: {
                              value: factValue,
                              source: factSource,
                              evidence: factEvidence ? [factEvidence] : undefined,
                            },
                          },
                          unknowns: unknownFields
                            .split(/[,，]/)
                            .map((s) => s.trim())
                            .filter(Boolean),
                          approve: true,
                          approved_by: "店主",
                        });
                        setFactField("");
                        setFactValue("");
                        setFactEvidence("");
                        setUnknownFields("");
                        setToast("已新增事实版本（不可变，修订会产生新版本）");
                        await refreshSelected(selected.id);
                      })
                    }
                  >
                    新增事实版本
                  </button>
                </div>
                {facts.length === 0 ? (
                  <div className="empty">尚无事实记录。缺失的事实请列入"待确认"，不要填猜测值。</div>
                ) : (
                  facts.map((f) => (
                    <div key={f.id} className="hint-item">
                      <b>v{f.version}</b>
                      <span className="progress-text">
                        {Object.entries(f.facts).map(([k, entry]) => (
                          <span key={k}>
                            {k}={String(entry.value)}（{FACT_SOURCE_LABEL[entry.source] ?? entry.source}
                            {entry.evidence?.length ? `，证据 ${entry.evidence.join("/")}` : "，无证据"}）
                          </span>
                        ))}
                      </span>
                      {f.unknowns.length > 0 && (
                        <span className="badge">待确认：{f.unknowns.join("、")}</span>
                      )}
                    </div>
                  ))
                )}
              </div>

              <div className="card">
                <div className="section-title">四处生产核验（判定看"是否放行"）</div>
                <div className="toolbar">
                  {CHECKPOINTS.map((cp) => (
                    <button
                      key={cp}
                      className="btn"
                      disabled={busy}
                      onClick={() =>
                        void run(async () => {
                          const result = await checkEligibility({
                            product_id: selected.id,
                            variant_id: variant.id,
                            checkpoint: cp,
                          });
                          setVerdicts((prev) => ({ ...prev, [cp]: result }));
                          await loadFacts(variant.id);
                        })
                      }
                    >
                      核验：{CHECKPOINT_LABEL[cp]}
                    </button>
                  ))}
                </div>
                {CHECKPOINTS.map((cp) => {
                  const v = verdicts[cp];
                  if (!v) return null;
                  return (
                    <div key={cp} className="hint-item">
                      <span className={`badge ${v.allowed ? "st-ready" : "st-upload"}`}>
                        {CHECKPOINT_LABEL[cp]}：{v.allowed ? "放行" : "阻止"}
                      </span>
                      <div>{v.message}</div>
                      {v.reason_code && (
                        <div className="progress-text">原因码 {v.reason_code}</div>
                      )}
                      {v.ui_action && <div className="progress-text">该怎么办：{v.ui_action}</div>}
                      {v.warnings.map((w, i) => (
                        <div key={i} className="progress-text">
                          注意：{w}
                        </div>
                      ))}
                      {v.live && (
                        <div className="progress-text">
                          实时源状态 {v.live.selection_status ?? "—"} · 撤回时间{" "}
                          {v.live.retracted_at ?? "无"} · 维度缺失{" "}
                          {v.live.unknown_dimensions ? "是" : "否"}
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>

              <div className="card">
                <div className="section-title">核验留痕（最近 {gates.length} 条）</div>
                {gates.length === 0 ? (
                  <div className="empty">还没有核验记录。</div>
                ) : (
                  gates.map((g) => (
                    <div key={g.id} className="hint-item">
                      <span className={`badge ${g.allowed ? "st-ready" : "st-upload"}`}>
                        {g.allowed ? "放行" : "阻止"}
                      </span>
                      <span>
                        {CHECKPOINT_LABEL[g.checkpoint as Checkpoint] ?? g.checkpoint}
                        {g.reason_code ? ` · ${g.reason_code}` : ""}
                      </span>
                      <span className="progress-text">{g.checked_at}</span>
                    </div>
                  ))
                )}
              </div>
            </>
          )}
        </>
      )}
    </div>
  );
}
