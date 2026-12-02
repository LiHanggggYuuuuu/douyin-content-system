import { useState } from "react";
import ActionReceipts from "./pages/ActionReceipts";
import AssetLibrary from "./pages/AssetLibrary";
import ContentBriefs from "./pages/ContentBriefs";
import DataCenter from "./pages/DataCenter";
import DiscoveryPool from "./pages/DiscoveryPool";
import EditingCenter from "./pages/EditingCenter";
import ErrorBoundary from "./ErrorBoundary";
import HandoverList from "./pages/HandoverList";
import StoreTodos from "./pages/StoreTodos";
import JobCenter from "./pages/JobCenter";
import MetricsImport from "./pages/MetricsImport";
import MultimodalBreakdown from "./pages/MultimodalBreakdown";
import ParamConfirm from "./pages/ParamConfirm";
import ProductFacts from "./pages/ProductFacts";
import RenderReview from "./pages/RenderReview";
import SelectionBridge from "./pages/SelectionBridge";
import TagWorkspace from "./pages/TagWorkspace";
import TraceChain from "./pages/TraceChain";
import ViralCenter from "./pages/ViralCenter";

type Page =
  | "library"
  | "briefs"
  | "workspace"
  | "viral"
  | "editing"
  | "review"
  | "data"
  | "jobs"
  | "selection"
  | "products"
  | "discovery"
  | "multimodal"
  | "metrics"
  | "trace"
  | "handover"
  | "store"
  | "receipts"
  | "params";

//: 页面名（出错提示里显示，便于一眼定位是哪张页面崩的）
const PAGE_NAME: Record<Page, string> = {
  library: "素材库",
  briefs: "内容任务书",
  workspace: "打标工作台",
  viral: "爆款解析",
  editing: "智能成片",
  review: "成片复核",
  data: "数据回流",
  jobs: "任务中心",
  selection: "选品桥",
  products: "商品与事实",
  discovery: "自动发现与候选池",
  multimodal: "参考视频拆解",
  metrics: "指标导入与结论",
  trace: "全链路追溯",
  handover: "未完成项移交单",
  store: "全店待办",
  receipts: "店主行动回执",
  params: "生效参数人工确认",
};

export default function App() {
  const [page, setPage] = useState<Page>("library");
  const [activeAssetId, setActiveAssetId] = useState<number | null>(null);

  const openWorkspace = (id: number) => {
    setActiveAssetId(id);
    setPage("workspace");
  };

  return (
    <div className="app">
      <aside className="sidebar">
        <div className="logo">🎬 内容生产系统</div>
        <button
          className={`nav-item ${page === "library" ? "active" : ""}`}
          onClick={() => setPage("library")}
        >
          📚 素材库
        </button>
        <button
          className={`nav-item ${page === "briefs" ? "active" : ""}`}
          onClick={() => setPage("briefs")}
        >
          📝 内容任务书
        </button>
        <button
          className={`nav-item ${page === "workspace" ? "active" : ""}`}
          onClick={() => setPage("workspace")}
          disabled={activeAssetId === null}
        >
          🏷️ 打标工作台
          {activeAssetId === null && "（先选素材）"}
        </button>
        <button
          className={`nav-item ${page === "viral" ? "active" : ""}`}
          onClick={() => setPage("viral")}
        >
          📈 爆款解析
        </button>
        <button
          className={`nav-item ${page === "editing" ? "active" : ""}`}
          onClick={() => setPage("editing")}
        >
          🎬 智能成片
        </button>
        <button
          className={`nav-item ${page === "review" ? "active" : ""}`}
          onClick={() => setPage("review")}
        >
          ✅ 成片复核
        </button>
        <button
          className={`nav-item ${page === "data" ? "active" : ""}`}
          onClick={() => setPage("data")}
        >
          📊 数据回流
        </button>
        <button
          className={`nav-item ${page === "jobs" ? "active" : ""}`}
          onClick={() => setPage("jobs")}
        >
          ⚙️ 任务中心
        </button>
        <button
          className={`nav-item ${page === "selection" ? "active" : ""}`}
          onClick={() => setPage("selection")}
        >
          🔗 选品桥
        </button>
        <button
          className={`nav-item ${page === "products" ? "active" : ""}`}
          onClick={() => setPage("products")}
        >
          📦 商品与事实
        </button>
        <button
          className={`nav-item ${page === "discovery" ? "active" : ""}`}
          onClick={() => setPage("discovery")}
        >
          🔍 自动发现
        </button>
        <button
          className={`nav-item ${page === "multimodal" ? "active" : ""}`}
          onClick={() => setPage("multimodal")}
        >
          🎞️ 参考视频拆解
        </button>
        <button
          className={`nav-item ${page === "metrics" ? "active" : ""}`}
          onClick={() => setPage("metrics")}
        >
          📥 指标导入与结论
        </button>
        {/* P9 三块：以前只有 HTTP 接口，店主用不了。这三页是它们的落地口。 */}
        <button
          className={`nav-item ${page === "trace" ? "active" : ""}`}
          onClick={() => setPage("trace")}
        >
          🧭 全链路追溯
        </button>
        <button
          className={`nav-item ${page === "handover" ? "active" : ""}`}
          onClick={() => setPage("handover")}
        >
          📋 未完成项移交单
        </button>
        <button
          className={`nav-item ${page === "store" ? "active" : ""}`}
          onClick={() => setPage("store")}
        >
          🗂️ 全店待办
        </button>
        <button
          className={`nav-item ${page === "receipts" ? "active" : ""}`}
          onClick={() => setPage("receipts")}
        >
          🧾 店主行动回执
        </button>
        {/* L-03 落地口：归因只算建议值，生效参数必须人来确认。
            没有这一页，「必须人工确认」这条决策在界面上就没有落点（店主点不了）。 */}
        <button
          className={`nav-item ${page === "params" ? "active" : ""}`}
          onClick={() => setPage("params")}
        >
          ⚖️ 参数人工确认
        </button>
      </aside>
      <main className="main">
        {/* 页面级错误边界：某页渲染抛错时显示可读提示，而不是整页白屏。
            key=page 让切换页面时自动复位错误状态。 */}
        <ErrorBoundary key={page} name={PAGE_NAME[page]}>
          {page === "library" ? (
            <AssetLibrary onOpenWorkspace={openWorkspace} />
          ) : page === "briefs" ? (
            <ContentBriefs />
          ) : page === "workspace" ? (
            <TagWorkspace
              assetId={activeAssetId!}
              onBack={() => setPage("library")}
            />
          ) : page === "viral" ? (
            <ViralCenter />
          ) : page === "editing" ? (
            <EditingCenter onOpenBriefs={() => setPage("briefs")} />
          ) : page === "review" ? (
            <RenderReview />
          ) : page === "jobs" ? (
            <JobCenter />
          ) : page === "selection" ? (
            <SelectionBridge />
          ) : page === "products" ? (
            <ProductFacts />
          ) : page === "discovery" ? (
            <DiscoveryPool />
          ) : page === "multimodal" ? (
            <MultimodalBreakdown />
          ) : page === "metrics" ? (
            <MetricsImport />
          ) : page === "data" ? (
            <DataCenter />
          ) : page === "trace" ? (
            <TraceChain />
          ) : page === "handover" ? (
            <HandoverList />
          ) : page === "store" ? (
            <StoreTodos />
          ) : page === "receipts" ? (
            <ActionReceipts />
          ) : (
            <ParamConfirm />
          )}
        </ErrorBoundary>
      </main>
    </div>
  );
}
