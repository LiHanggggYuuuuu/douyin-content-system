# 代码审查清单 · 抖音内容自动化生产系统

> 项目根目录：`C:\Users\Administrator\WorkBuddy\抖音视频内容产出`
> 技术栈：后端 FastAPI + SQLAlchemy（PostgreSQL 17 + pgvector），前端 React 18 + Vite 5 + TypeScript，本地模型（ollama BGE-M3 / faster-whisper / Qwen3-VL / DeepSeek API）
> 状态：六段闭环（素材→爆款解析→智能成片→发布→数据回流→知识沉淀）全部打通

---

## 一、项目顶层结构

| 路径 | 说明 |
|---|---|
| `PRD-抖音内容自动化生产系统.md` | 产品需求文档 v3.0（六段闭环，审查基准） |
| `README.md` | 运行说明 + 环境配置 + 已交付功能 |
| `overview.md` | 交付总览（各里程碑状态 + 验证结果 + 踩坑记录） |
| `start.sh` | 一键启动（后端 :8000 + 前端 :5173） |
| `backend/` | 后端（FastAPI） |
| `frontend/` | 前端（React + Vite + TS） |
| `data/` | 运行时数据（媒体/成片/向量库，gitignore） |
| `tools/` | FFmpeg 静态构建 + haar 级联模型 |

---

## 二、后端（backend/）

### 应用入口与配置
| 文件 | 用途 | 审查重点 |
|---|---|---|
| `backend/run.py` | 启动入口（建表 + 种子 + uvicorn） | 启动流程 |
| `backend/app/main.py` | FastAPI 应用（路由注册 + 静态挂载 + CORS） | 路由挂载是否完整 |
| `backend/app/config.py` | 全局配置（路径/DB/API key/模型） | 敏感信息是否泄露 |
| `backend/app/database.py` | SQLAlchemy engine + Session | PG/SQLite 切换 |
| `backend/app/models.py` | 9 张表数据模型（PRD 6.2） | 字段与 PRD 对齐 |
| `backend/app/seed.py` | 五层标签字典种子（56 值） | 标签字典 |

### API 路由层（app/api/，按六段闭环分模块）
| 文件 | 对应环节 | 说明 |
|---|---|---|
| `app/api/assets.py` | ①素材入库 | 上传/检索/打标/语义搜索/reembed |
| `app/api/tags.py` | ① | 标签字典 |
| `app/api/viral.py` | ②爆款解析 | 导入(本地+抖音链接)/拆解/聚合/模板候选状态机 |
| `app/api/editing.py` | ③智能成片 | compose/outs/analyze-beat/transcribe/draft(剪映草稿) |
| `app/api/publish.py` | ④⑤ | 发布标记/指标录入/CSV导入 |
| `app/api/attribution.py` | ⑥ | 归因/知识/决策参数 |

### 服务层（app/services/，核心业务逻辑，审查重点）
| 文件 | 用途 | 关键逻辑 |
|---|---|---|
| `services/probe.py` | FFprobe 元数据 + 抽帧 | A 层自动打标 |
| `services/vision.py` | Qwen3-VL 视觉（C 层建议） | 抽帧多图理解 |
| `services/auto_tag.py` | A/B 层自动打标 | 时长/画幅/人脸/音频/冻结帧 |
| `services/hints.py` | 打标联动提示（5 条规则） | 提示机制 |
| `services/retrieval.py` | 素材多维检索 | 关键词/标签/状态/时长/画幅 |
| `services/embedding.py` | BGE-M3 语义向量 | ollama 嵌入 + 标签拼接 |
| `services/ai.py` | 双 API 封装（DeepSeek/Qwen） | prompt 与 JSON 解析 |
| `services/breakdown.py` | 爆款拆解（video-breakdown 方法论） | 动态 JSON 输出 |
| `services/aggregate.py` | DeepSeek 聚合 → 模板候选 | **PRD 门槛 ≥10 条** |
| `services/editing.py` | 成片引擎（FFmpeg 合成） | 时间轴/选材/转码/字幕/节拍 |
| `services/subtitle.py` | faster-whisper 字幕 | GPU 转写 + ASS 生成 |
| `services/beat.py` | librosa 节拍 | BPM 检测 |
| `services/attribution.py` | 归因分析 | 置信门控 N≥5 |
| `services/knowledge.py` | 知识沉淀 + 决策参数 | 平滑更新/锁定/时间衰减 |
| `services/capcut.py` | 剪映草稿生成 | draft_content.json |

### 脚本（backend/scripts/）
| 文件 | 用途 |
|---|---|
| `scripts/pgvector_setup.sql` | pgvector 扩展 + embedding 列 + HNSW 索引 |
| `scripts/migrate_sqlite_to_pg.py` | SQLite → PG 一次性迁移 |
| `scripts/backfill_embeddings.py` | 历史素材向量回填 |

---

## 三、前端（frontend/src/）

| 文件 | 用途 |
|---|---|
| `src/App.tsx` | 根组件 + 五页面导航 |
| `src/api.ts` | API 客户端（全部后端接口封装） |
| `src/types.ts` | TypeScript 类型定义 |
| `src/main.tsx` | 入口 |
| `src/styles.css` | 暗色主题样式 |
| `src/pages/AssetLibrary.tsx` | 素材库（网格/筛选/上传/批量打标/语义搜索） |
| `src/pages/TagWorkspace.tsx` | 打标工作台（C/D/E 层打标 + 提示） |
| `src/pages/ViralCenter.tsx` | 爆款解析（双 tab：爆款库 + 模板候选） |
| `src/pages/EditingCenter.tsx` | 智能成片（模板选择/生成/预览/剪映草稿） |
| `src/pages/DataCenter.tsx` | 数据回流（三 tab：发布数据/归因/知识库） |

---

## 四、审查重点提示（供审查专家参考）

1. **合规红线**：不自动爬取竞品、不自动发布、不批量搬运 —— 见 `app/api/viral.py`（抖音链接导入）、`app/api/publish.py`（发布仅人工标记）
2. **防自催眠机制**（PRD 核心原则）：置信门控（归因 N≥5、模板 ≥10）、相关性非因果标注、知识默认候选需人工定型、决策参数可锁定 —— 见 `services/aggregate.py`、`services/attribution.py`、`services/knowledge.py`
3. **已知踩坑记录**（完整 11 条）：见 `overview.md` 末尾「关键坑」章节 —— 审查时可重点验证是否规避
4. **敏感信息**：`backend/.env` 含 API key（已 gitignore，勿外泄）
5. **数据模型与 PRD 对齐**：`app/models.py` 9 张表 vs PRD 6.2 章节

---

## 五、快速上手

```bash
cd "C:\Users\Administrator\WorkBuddy\抖音视频内容产出"
bash start.sh          # 后端 :8000 + 前端 :5173
# 浏览器打开 http://127.0.0.1:5173
```

PG 数据（审查验证用）：8 素材 / 5 爆款 / 1 模板 / 3 成片 / 10 指标 / 1 归因 / 1 知识 / 1 决策参数
