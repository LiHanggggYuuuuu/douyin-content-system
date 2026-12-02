# 抖音内容自动化生产系统 · 运行说明

> v0.1.1：修复发现任务接线、版本化模板到成片、素材生产检查、文件审核绑定、任务中断恢复及剪映草稿音频。软件流程已接通；真实抖音账号、云模型和剪映客户端仍需本机配置与实机验收。

当前生产路径：自动发现与候选池 → 参考视频拆解与版本化模板 → 内容任务书（选择启用/试用模板，确认事实并批准）→ 智能成片（生成剪辑计划）→ 同一计划输出 MP4 / 剪映草稿 → 成片复核。

历史成片可继续查看。未批准的任务书、不可用的模板、参考素材、未确认用途/身份或已排除镜头不能生成新成片。旧人工批准没有文件 hash 时，需要重新复核。剪映草稿不自动导出；模板没有段落骨架时会明确显示使用默认骨架。详细变更与验证边界见 [v0.1.1 发布说明](docs/releases/v0.1.1.md)。

源码包不包含本机 `.env`、数据库、媒体、模型和 FFmpeg 可执行文件。首次安装需要安装后端依赖、在前端执行 `npm ci`，并通过 `FFMPEG_BIN` / `FFPROBE_BIN` 指定本机程序；字幕与节拍依赖在 `backend/requirements-optional.txt`。

## 一、技术栈

| 层 | 选型 | 说明 |
|---|---|---|
| 后端 | Python FastAPI + SQLAlchemy | localhost:8000 |
| 前端 | React 18 + Vite 5 + TypeScript | localhost:5173 |
| 数据库 | SQLite（默认，开箱即用）| 设 `DATABASE_URL` 一键切 PostgreSQL |
| 视频解析 | FFmpeg（本机配置）| A 层元数据 / 抽帧 / 封面；源码包不含可执行文件 |
| 人脸信号 | opencv 4.10 haar | B 层人脸检测（cascade 已内置） |
| 视觉理解 | Qwen3-VL-Flash（DashScope API）| C 层镜头建议（PRD P0） |
| 文本推理 | DeepSeek（API）| 聚合统计（M1 使用） |

## 二、启动

```bash
# 方式 1：一键启动（后端 + 前端）
bash start.sh

# 方式 2：分开启动
cd backend && python run.py          # 后端 :8000
cd frontend && npm run dev           # 前端 :5173
```

浏览器打开 **http://127.0.0.1:5173**

## 三、环境配置（首次必读）

1. **数据库**：默认 SQLite（数据在 `data/dcc.db`）。使用 PostgreSQL 时，在本机 `backend/.env` 配置 `DATABASE_URL`，密码不写死在代码/文档。
2. **API Key**：需要在本机 `backend/.env` 配置（该文件不随源码发布，勿提交 git，前端不可见）
   - `QWEN_API_KEY`（DashScope，C 层视觉建议）
   - `DEEPSEEK_API_KEY`（文本推理）
   - 删除 `.env` 中 key 后重启 → 系统自动降级为启发式建议（功能不中断）
3. **语义检索**：已装 ollama + BGE-M3（1.2GB，1024 维）+ pgvector 0.8.6 源码编译安装。素材上传/打标后自动生成向量；素材库顶部"🔍 语义搜索"回车触发
4. **PG 凭据**：见 `backend/.env`（DATABASE_URL，勿外泄）
5. **pgvector 安装位置**：`C:\Program Files\PostgreSQL\17\{lib\vector.dll, share\extension\vector.*}`；扩展自动启用

## 四、M0 已交付功能（素材库全链路）

```
上传视频 → FFprobe 提取 A 层元数据（零误差）
         → B 层信号（人脸 haar / 音频能量 / 冻结帧）
         → C 层 AI 建议（Qwen3-VL 视觉理解，置信度+理由，一键采纳/驳回）
         → 打标工作台：D 层语义（男士配饰 35 值字典）/ E 层质量分级
         → 提示机制三来源（信号启发式 / 标签联动 / 知识库预留）
         → 批量打标（P0）
         → 确认 → 「已就绪」（门控：只有就绪素材可被剪辑引擎选中）
         → 多维检索（关键词 / 标签 / 状态 / 时长 / 画幅）
```

**状态机**：`上传中 → 自动打标完成(待人工) → 已就绪`

## 五、M1 爆款解析（环节②）已交付

```
抖音链接/本地文件导入 → viral_videos 表（local_path 存解析用，不进素材库）
                    ↓
       Qwen3-VL 抽帧多图 + video-breakdown 方法论 prompt
                    ↓
       viral_videos.breakdown JSON（类型/时间轴/钩子/情绪/镜头/视听/转化/核心装饰分层）
                    ↓
       DeepSeek 聚合 → PRD 门槛：
         ≥10 条 → templates 表写入（候选，置信度+样本量）
         <10 条 → 结构观察（不下库）
                    ↓
       前端：候选 → 实验 → 定型 / 淘汰 状态机
```

**链接导入说明**：agent-browser 打开分享链接 → 解析 video 元素 src → curl 下载。抖音签名短时有效，**尽力而为**；失败时本地导入兜底。

## 六、数据模型（PRD 6.2 全量建表）

`assets / tags / viral_videos / templates / video_outs / metrics / analyses / knowledges / decision_params` —— 9 张表全部建表，含 pgvector 扩展。

## 七、目录结构

```
backend/
  app/
    config.py         # 配置（.env 加载）
    database.py       # SQLAlchemy（SQLite/PG 可切）
    models.py         # PRD 6.2 全部数据模型
    seed.py           # 五层标签字典种子（35 值）
    api/              # assets + tags + viral（爆款解析）
    services/         # probe vision auto_tag ai hints retrieval embedding breakdown aggregate
  scripts/            # pgvector_setup.sql + migrate_sqlite_to_pg.py + backfill_embeddings.py
  run.py              # 启动入口
  .env                # API key + DATABASE_URL（勿提交）
frontend/
  src/pages/          # AssetLibrary(素材库) TagWorkspace(打标工作台) ViralCenter(爆款解析)
  vite.config.ts      # dev proxy → :8000
tools/
  ffmpeg/             # FFmpeg 9.0（免安装）
  cascades/           # haar 人脸模型
data/                 # 媒体文件 + viral/爆款目录 + 数据库（gitignore）
```

## 八、已知限制（诚实披露）

1. **B 层人脸**：haar 检测对侧脸/遮挡/低光漏检率高，置信度不足的标为「AI 建议」待人工确认
2. **B 层人声**：基于音频能量启发式（BGM 可能误判为有人声），75% 置信待确认
3. **C 层建议**：Qwen3-VL 抽帧判断，长镜头/运动镜头可能有偏差，人工最终裁决
4. **抖音链接解析**：agent-browser 解析 video src（签名可能过期，失败需手动下载）
5. **M2~M3**：成片（capcut-mate）/字幕节拍（faster-whisper+librosa）/数据回流为下一里程碑（模型已建表）

## 九、Vendor 库清单（拷贝进项目的第三方代码）

> ⚠️ 这些库是拷贝进项目的，**失去上游自动同步**。升级剪映大版本导致草稿格式变化时，需手动同步上游并重新打 patch。

| 目录 | 来源 | 版本 | 本地 patch |
|---|---|---|---|
| `backend/app/services/jianying_draft/` | [Hommy-master/capcut-mate](https://github.com/Hommy-master/capcut-mate) 的 `src/pyJianYingDraft`（MIT） | 2026-08 快照 | ① 删除 `jianying_controller.py`（不导出）② `__init__.py` 移除 ISWIN 导出块 ③ `video_segment.py` 的 `AudioFade` 改从 `audio_segment` 导入（修上游重复类 bug） |

**同步升级步骤**：
1. `git clone` 上游 → 对比 `src/pyJianYingDraft/` 差异
2. 重新拷贝 → 重新应用上面 3 处 patch
3. 跑 `pytest` + 生成一份剪映草稿实测（转场/滤镜/动画/BGM 四轨齐全）

