# 交付总览 · 抖音内容自动化生产系统

**交付日期**：2026-08-08　　**状态**：✅ **PRD 六段闭环全部打通**（M0~M3）+ 三增强 + 剪映已装

## 今日交付

### 深夜增强包（用户要求全做）
- ✅ **剪映专业版 11.1.0.14287 安装**（官网引导器 → 用户目录 AppData/Local/JianyingPro/Apps/）
- ✅ **知识驱动选材**：素材偏好知识 + 模板分接入成片选材（+2 加权）+ 探索/利用 10%——闭环真正生效
- ✅ **节拍卡点转场**：素材 BPM 检测 → 段时长量化到节拍周期倍数（beat_sync 开关）
- ✅ **capcut-mate 剪映草稿**：draft_content.json 生成器（video/text 轨道 + 1080x1920 画布）→ 剪映一键导入微调；成片历史「✂️ 剪映草稿」按钮

### M0 素材库 MVP（环节①）
- 后端 FastAPI + SQLAlchemy 完整数据模型（PRD 6.2 9 张表全建）
- A 层 FFprobe / B 层 haarcascade 人脸 / C 层 Qwen3-VL-Flash 视觉建议
- D/E 层人工打标 + 联动提示 + 批量打标 P0
- 状态机：`上传中 → 自动打标完成(待人工) → 已就绪`（门控：仅就绪可被剪辑选中）
- 多维检索（关键词/标签/状态/时长/画幅）+ 5 条提示联动规则

### PG 接入（用户 13:00 提供凭据）
- 创建 `dcc` 库（PG 17.10，UTF8）
- 8 素材 + 56 标签数据零丢失迁移
- `psycopg[binary]` + SQLAlchemy `postgresql+psycopg://`

### 向量检索全链路
- **VS 2022 Build Tools 装机**（winget）→ MSVC 14.44 + Windows SDK 10.0.26100
- **pgvector 0.8.6 源码编译**（手动设 INCLUDE/LIB/PATH 绕开 vcvars64）
- **手动 install**：vector.dll + control + sql → PG 17 安装目录
- **BGE-M3 已装**（ollama pull bge-m3，1024 维）
- **端到端验证**：q="细节特写工艺做工" → #8(有工艺做工) 第一相似度 0.473

### M1 爆款解析全链路（环节②核心闭环）
- **导入双通道**：本地文件批量 + 抖音链接（agent-browser 解析 video src → 下载，仅内部解析用）
- **AI 拆解**：Qwen3-VL 抽帧多图 + video-breakdown 方法论 prompt → 动态 JSON（类型/时间轴/钩子/情绪/镜头/视听/转化/核心vs装饰分层）
- **DeepSeek 聚合**：**PRD 门槛（≥10 模板候选 / <10 观察模式）** + 样本量校准置信度
- **模板候选状态机**：候选 → 实验 → 定型 / 淘汰
- **前端**：爆款解析页（双 tab：爆款库 + 模板候选）+ 拆解详情抽屉
- **端到端验证**：5 条测试视频 → 拆解 → 聚合（5<10）→ 观察模式（识别"彩色条纹+数字倒计时"共性） ✓

### M2 智能成片 MVP（环节③）
- **字幕服务**：faster-whisper（RTX 5060 GPU，whisper-small）转写 → ASS 字幕烧录
- **节拍服务**：librosa beat_track → {bpm, beats}（BGM 卡点）
- **成片引擎**：模板 structure → 时间轴分配 → 段类型偏好选材（钩子段优先人货同框/口播）→ FFmpeg 统一转码 → 硬切拼接 → 字幕烧录 → mp4 + video_outs 落库
- **前端**：智能成片页（模板选择 + 生成 + 预览 + 历史）
- **端到端验证**：12s/1080x1920/30fps 成片产出 ✓，浏览器点击生成真实合成 ✓
- **剪映未安装** → 成片走 FFmpeg 直出（capcut-mate 剪映草稿需先装剪映，后续可选）

### M3 数据回流 · 归因 · 知识沉淀（环节④⑤⑥）
- **发布记录**：成片标记已发布（平台/链接手动录入，**不自动发布**——合规）
- **数据回流**：metrics 单条录入 + CSV 批量导入（播放/点赞/评论/分享/收藏/涨粉/完播率）
- **归因分析**：按模板分组 → DeepSeek 对比 → analyses 落库；**置信门控（每组 ≥5 条）**，相关性非因果标注
- **知识沉淀**：结论 → knowledges 表（默认候选，人工定型才参与决策）+ decision_params（模板分，人工可锁定）
- **前端**：数据回流中心（三 tab）+ 导航「📊 数据回流」
- **端到端验证**：2 成片发布 + 对比指标 → DeepSeek 识别模板1最佳（赞播比4.94%）→ 知识+决策参数落库 ✓

### 前端
- React + Vite + TS，暗色主题，TS 严格检查通过
- **五个页面**：素材库（语义搜索）/ 爆款解析（双 tab）/ 智能成片 / 数据回流（三 tab）/ 打标工作台

## 六段闭环（PRD 全打通）
```
①素材入库(M0) → ②爆款解析(M1) → ③智能成片(M2) → ④手动发布 → ⑤数据回流 → ⑥知识沉淀 → 反馈回③
```

## 启动

```bash
bash start.sh   # 后端(:8000) + 前端(:5173)
浏览器打开 http://127.0.0.1:5173
```

## 端到端验证

| 测试项 | 结果 |
|---|---|
| 后端 `/api/health` | 200 |
| 上传 8 素材（testsrc 测试画面） | A/B/C 自动写入 PG |
| Qwen3-VL 视觉建议 | 识别"空镜"置信 1.0 |
| DeepSeek 文本推理 | key 验证可用 |
| 打标 PATCH D/E | 写入生效（修复 SQLAlchemy JSON 同引用陷阱） |
| 检索 5 项 | 标签/关键词/时长/画幅/状态分布全过 |
| PG dcc 库就绪 | 8 素材 + 56 标签 + 8 向量 |
| pgvector 0.8.6 | 扩展 ✓ HNSW 索引 ✓ |
| 语义检索 | 三组查询排序合理 |
| **爆款导入 + 拆解 + 聚合** | **5 条全拆解 + 聚合走观察模式正确** |
| **成片引擎** | **模板→选材→FFmpeg 合成 12s/1080x1920/30fps ✓** |
| **faster-whisper 字幕** | **GPU 加载成功，whisper-small 就绪 ✓** |
| **librosa 节拍** | **numba/numpy 修复后 OK ✓** |
| 前端 UI | 无 pageerror |
| TS 严格 | tsc -b 通过 |

## 截图
- `data/ui_library.png` / `data/ui_workspace.png`：M0
- `data/ui_library_v2.png`：含语义搜索
- `data/ui_viral.png`：爆款解析页（双 tab + 列表 + 拆解详情）
- `data/ui_editing.png`：智能成片页（模板 + 生成 + 预览 + 历史）

## 关键产出文件

```
backend/.env                            # DATABASE_URL + API keys（gitignore）
backend/app/services/embedding.py       # BGE-M3 嵌入
backend/app/services/breakdown.py       # 爆款拆解（Qwen3-VL + video-breakdown 方法论）
backend/app/services/aggregate.py       # 聚合（DeepSeek + PRD 门槛）
backend/app/api/assets.py               # 含 semantic-search / reembed 路由
backend/app/api/viral.py                # 环节②爆款 API（导入/拆解/聚合/模板）
backend/scripts/pgvector_setup.sql      # 扩展 + 列 + 索引（幂等）
backend/scripts/backfill_embeddings.py  # 历史素材向量回填
backend/scripts/migrate_sqlite_to_pg.py # 一次性迁移
frontend/src/pages/ViralCenter.tsx      # 爆款解析页（双 tab）
start.sh                                # 一键启动
README.md                               # 运行说明
```

## 关键坑（已记录到 .workbuddy/memory/MEMORY.md）
1. **SQLAlchemy JSON 列**：原地修改同引用 + 赋值，UPDATE 被跳过。修复：`copy.deepcopy` 后再赋
2. **opencv 5.0**：移除 CascadeClassifier → 必须锁 4.10.0.84
3. **opencv 中文路径**：cascade 复制到 `tempfile.gettempdir()`
4. **PG `group` 保留字**：迁移 INSERT 列名加引号
5. **SQLite→PG bool**：已知列需 `bool(v)` 转换
6. **psql UTF-8 中文注释**：建议纯 ASCII 或 `PGCLIENTENCODING=UTF8`
7. **psycopg `:name::type`**：`::` 与 `:` 冲突 → 用 `CAST(:name AS type)`
8. **f-string 中文花括号占位**：`{下一条观察建议}` 被 format 当占位符 → 转义或去掉
9. **torch CUDA DLL WinError 127**：pip torch cu128 的 c10_cuda.dll 加载失败 → 换 torch CPU 版（faster-whisper 推理走 ctranslate2 GPU，不受影响）
10. **torch 2.13 要 numpy≥2.5 vs numba ≤2.4**：`pip install --no-deps numpy==2.4.4` 强制
11. **pip safe-delete 沙箱回收站不可用**：升级/降级包时目录损坏 → rm -rf 损坏目录后重装

## 下一里程碑（M3）
- **视频发布 + 数据回流** → 归因（analyses 表）→ 知识库沉淀（knowledges 表）
- **节拍卡点转场**（BGM 节拍对齐素材切换）
- **capcut-mate 剪映草稿**（需先安装剪映）

数据模型（video_outs / metrics / analyses / knowledges / decision_params）已建表，PG 内直接可用。