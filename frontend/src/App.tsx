import { useState } from "react";
import AssetLibrary from "./pages/AssetLibrary";
import DataCenter from "./pages/DataCenter";
import EditingCenter from "./pages/EditingCenter";
import TagWorkspace from "./pages/TagWorkspace";
import ViralCenter from "./pages/ViralCenter";

export default function App() {
  const [page, setPage] = useState<"library" | "workspace" | "viral" | "editing" | "data">("library");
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
          className={`nav-item ${page === "data" ? "active" : ""}`}
          onClick={() => setPage("data")}
        >
          📊 数据回流
        </button>
      </aside>
      <main className="main">
        {page === "library" ? (
          <AssetLibrary onOpenWorkspace={openWorkspace} />
        ) : page === "workspace" ? (
          <TagWorkspace
            assetId={activeAssetId!}
            onBack={() => setPage("library")}
          />
        ) : page === "viral" ? (
          <ViralCenter />
        ) : page === "editing" ? (
          <EditingCenter />
        ) : (
          <DataCenter />
        )}
      </main>
    </div>
  );
}
