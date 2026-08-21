# 审查报告 · 成片引擎重构与 P2/P3 收尾

> **日期**：2026-08-15
> **性质**：功能升级 + 工程质量债偿还（非 bug 修复）
> **前置**：`代码审查与改进规划.md`（P0→P3 全部完成）、`modification-report-round2.md`
> **结论**：成片引擎从「FFmpeg 硬切」升级为「capcut-mate 完整剪辑配方」，规划文档 P2/P3 收尾，全部代码已通过语法/import/TS/测试/端到端验证。

---

## 一、执行摘要

本轮做了三大块，核心是回答一个问题：**「AI 剪出的视频如何达到成品的 90%？」**

1. **成片引擎重构**（超出规划文档的主动升级）：引入 capcut-mate 的 `pyJianYingDraft` 库，替换手写 JSON 草稿。成片草稿现在包含转场（453 种）、滤镜（1052 种）、素材入场动画、字幕动画、特效、BGM 轨——不再是「硬切 + 烧字幕」的最小集。
2. **AI 自动产出剪辑配方**：让 AI 从爆款拆解里统计出「该用什么转场/滤镜/动画」，而非人工在模板里填。
3. **P2/P3 收尾**：单视频诊断、被反超淘汰、pytest、Alembic、日志、任务队列。

---

## 二、改动文件清单

### 新增（11 个 + 第三方库）
| 文件 | 作用 |
|---|---|
| `backend/app/services/jianying_draft/`（35 个 .py） | **第三方库** capcut-mate 的 pyJianYingDraft（MIT 许可） |
| `backend/app/services/draft_builder.py` | 成片草稿生成引擎（完整配方） |
| `backend/app/services/task_queue.py` | 后台任务队列（P3-4） |
| `backend/app/api/tasks.py` | 任务查询 API |
| `backend/app/logging_config.py` | 日志系统配置（P3-3） |
| `backend/tests/test_core.py` | 17 个 pytest 用例（P3-1） |
| `backend/pytest.ini` | pytest 配置 |
| `backend/alembic.ini` + `alembic/env.py` + `alembic/script.py.mako` | Alembic 迁移（P3-2） |
| `backend/alembic/versions/`（2 个迁移） | 初始基线 + tasks 表 |

### 修改
| 文件 | 改动 |
|---|---|
| `backend/app/models.py` | +Task 表；+VideoOut.subtitles 字段 |
| `backend/app/api/editing.py` | compose 改异步；gen_draft 传配方+字幕；删旧 capcut 引用 |
| `backend/app/api/viral.py` | breakdown_all 改异步 |
| `backend/app/api/attribution.py` | +单视频诊断调用；settle_knowledge 返回适配 |
| `backend/app/api/publish.py` | _parse_rate/_parse_bool 提取为模块级函数 |
| `backend/app/services/aggregate.py` | +配方候选 + 模板 prompt 配方规则 |
| `backend/app/services/breakdown.py` | +editing 字段（剪辑手法识别） |
| `backend/app/services/attribution.py` | +collect_video_diagnostics |
| `backend/app/services/knowledge.py` | +_expire_surpassed（被反超淘汰） |
| `backend/app/services/editing.py` | +日志埋点；compose 存 subtitles |
| `backend/app/services/ai.py` | +日志埋点（AI 调用耗时/失败） |
| `backend/app/main.py` | +setup_logging；+tasks 路由 |
| `.workbuddy/skills/video-breakdown/references/methodology.md` | +剪辑手法识别（视角E + JSON 结构） |
| `frontend/src/api.ts` | +Task 类型 + pollTask；compose/breakdown 改内部轮询 |
| `frontend/src/pages/ViralCenter.tsx` | 批量拆解进度提示 |
| `.gitignore` | +backend/logs/ |

### 删除
| 文件 | 原因 |
|---|---|
| `backend/app/services/capcut.py` | 手写 JSON 草稿，被 draft_builder.py 取代 |

---

## 三、分模块详解

### 模块 A：成片引擎重构（核心，重点审查）

**背景**：原 `capcut.py` 手写 `draft_content.json`，video material 仅 7 字段，只有视频轨+字幕轨，无转场/滤镜/动画/BGM。经剪映客户端实测，早期版本甚至报「草稿损坏」。

**改造**：
1. 从 [Hommy-master/capcut-mate](https://github.com/Hommy-master/capcut-mate)（MIT，596 commits 活跃维护）拷贝核心库 `pyJianYingDraft` 到 `app/services/jianying_draft/`。
   - **排除** `jianying_controller.py`（Windows UI 自动化导出，我们不做自动导出，且它依赖 `src.utils.logger`）
   - **修改** `__init__.py`：移除 ISWIN 导出块（jianying_controller 相关）
   - 依赖仅 `pymediainfo`（需系统 MediaInfo DLL，本机已有）

2. 新建 `draft_builder.py`，用 `ScriptFile` API 生成「成品 90% 轨道对齐草稿」：
   - 视频轨：段落 + 段间转场（`add_transition`）+ 素材入场动画（`add_animation`）+ 首段淡入/末段淡出（`add_fade`）
   - 滤镜轨：全局调色（`add_filter`，intensity 80）
   - 字幕轨：白字黑边（`TextStyle`+`TextBorder`）+ 入场动画（钩子段用强调动画）
   - 音频轨：BGM（音量 0.3 压低，时长 `min(视频总长, BGM实际时长)` 防越界）
   - 特效轨：转化段强调特效（可选）

3. `gen_draft` API 从模板 `params.form` 读配方，BGM 走 `bgm.match_bgm`。

**关键决策**（审查重点）：
| 决策 | 理由 |
|---|---|
| 只生成草稿，不自动导出 mp4 | 用户明确要求「轨道对齐草稿，人工最后微调」，砍掉 UI 自动化导出（风险大且不需要） |
| 转场加在「非末段」尾部 | 转场语义是「当前段→下一段」，末段无下一段 |
| 字幕钩子段用「冲屏位移」、其余「向上滑动」 | 钩子段强调，正文克制 |
| BGM 音量固定 0.3 | 不压人声；后续可随模板 `bgm_volume` 调整 |

**修复的上游库 bug**（⚠️ 未来升级上游库必须注意）：
1. `segment.AudioFade` 与 `audio_segment.AudioFade` 是**两个重复类**，`video_segment.add_fade` 用前者、`script_file.__contains__` 检查后者 → 报 `Invalid argument type`。修复：`video_segment.py` 改从 `audio_segment` 导入。
2. `AnimationMeta` 用 `title` 字段而非 `name`（转场/滤镜才用 `name`）→ draft_builder 用 `_meta_name()` 兼容。

---

### 模块 B：AI 自动产出剪辑配方

**背景**：模板 `params.form` 之前只有「节奏/bgm/口播展示分流」，无剪辑配方。

**改造**：
1. `breakdown.py` + skill 方法论：拆解时视觉 AI 识别剪辑手法（`editing` 字段：transitions/filter/intro_animation/subtitle_animation）。
2. `aggregate.py`：
   - `_RECIPE_CANDIDATES`：精选 40 个免费候选（转场 13/滤镜 8/入场动画 7/字幕动画 7/特效 5）
   - `_validated_candidates()`：运行时校验候选名在枚举里真实存在且免费
   - `_template_prompt`：模板 prompt 加「剪辑配方统计规则」——候选名严格约束、基于共性统计非主观、未观察到填空串

**关键决策**（审查重点）：
- **防名字漂移**：DeepSeek 不知道剪映 453 种转场的精确名，随便编名会导致 `draft_builder._resolve` 解析失败降级默认。所以用「候选清单 + 运行时校验」双重约束。

---

### 模块 C：P2 收尾

| 项 | 文件 | 内容 |
|---|---|---|
| 单视频诊断（第四维度） | `attribution.py` `collect_video_diagnostics` | 每条成片指标 vs 模板均值，verdict 高于/低于/正常 |
| 被反超淘汰 | `knowledge.py` `_expire_surpassed` | 旧「定型」知识 good 标签沦为 bad → 自动降级淘汰 |

**注意**：`settle_knowledge` 返回从 `list[Knowledge]` 改为 `{created, surpassed_ids}`，调用方 `api/attribution.py` 已同步适配。

---

### 模块 D：P3 工程债

| 项 | 方案 | 关键点 |
|---|---|---|
| P3-1 测试 | `tests/test_core.py` 17 例 | 纯函数 + SimpleNamespace mock，不依赖 DB/外部服务 |
| P3-2 Alembic | 初始基线 + tasks 表迁移 | `env.py` 用 `include_object` 过滤 embedding 列（见风险） |
| P3-3 日志 | `logging_config.py` | 控制台 + 滚动文件，埋点 AI/FFmpeg/归因门控 |
| P3-4 任务队列 | 后台线程 + Task 表 + 前端轮询 | 轻量方案，max_workers=2 |

**任务队列改造范围**：`breakdown_all`（批量拆解）和 `compose`（成片）改为异步；`upload` 打标保持同步（单条几秒可接受）。前端 `composeVideo`/`breakdownAll` 内部「提交+轮询」，页面零改动。

---

## 四、审查重点清单（请逐项确认）

| # | 审查点 | 位置 | 我的判断 |
|---|---|---|---|
| 1 | 引入第三方库 pyJianYingDraft 的合规/维护 | `app/services/jianying_draft/` | MIT 许可，但**拷贝进项目后失去上游自动同步**，需手动升级 |
| 2 | 上游库 2 处 bug 修复是否安全 | `jianying_draft/video_segment.py` | 已实测通过，但升级上游时可能被覆盖 |
| 3 | 配方候选硬编码 40 名 | `aggregate.py` `_RECIPE_CANDIDATES` | 剪映版本变化导致枚举名变化时需同步更新 |
| 4 | BGM 音量/时长处理 | `draft_builder.py` | 音量 0.3 固定，时长 min 防越界 |
| 5 | 任务队列任务不持久化 | `task_queue.py` | 进程重启任务丢失（轻量方案已知限制） |
| 6 | Alembic embedding 过滤 | `alembic/env.py` | include_object 硬编码过滤，未来 models 加 embedding 列需去掉 |
| 7 | settle_knowledge 返回改 dict | `knowledge.py` | 破坏性改动，调用方已适配，但需确认无其他调用方 |

---

## 五、已知风险与遗留

1. **第三方库维护**：pyJianYingDraft 是拷贝进来的，未来剪映版本升级导致草稿格式变化，需要手动同步上游（`git pull` 上游 + 重新拷贝 + 重新修 2 处 bug）。
2. **任务队列是轻量方案**：进程内线程池，任务不持久化（进程重启丢失）；规模化后按规划文档升级 Celery/RQ。
3. **配方候选是快照**：40 个精选名是 2026-08 剪映版本的免费枚举，剪映大版本升级可能改名，需回归验证 `_validated_candidates()`。
4. **embedding 列不在 models 管理**：pgvector 的 embedding 列是手工 SQL 建的，Alembic 用 include_object 过滤，这是「两套真相」的隐患（长期建议用 pgvector 的 SQLAlchemy 类型纳入 models）。

---

## 六、验证清单（全部通过）

| 验证项 | 结果 |
|---|---|
| 后端语法 + import | ✅ 全通过，路由 15 个 |
| 前端 TS 严格检查 | ✅ tsc 0 error |
| pytest 17 例 | ✅ 全绿 |
| compose 异步端到端 | ✅ 提交→后台转码→轮询拿到 video_out_id |
| breakdown-all 异步提交 | ✅ 返回 task_id（无待拆解时正确 400） |
| 完整配方草稿生成 | ✅ 视频/音频/特效/字幕四轨 + 转场/动画/特效元数据正确 |
| 任务列表过滤 | ✅ 修复 SQLAlchemy filter+limit 顺序 bug |
| Alembic 无漂移 | ✅ autogenerate 生成空迁移（embedding 正确过滤） |

---

## 七、建议的审查方式

1. **模块 A 是重点**：这是本轮最核心、也是唯一引入外部代码的模块。建议先看 `draft_builder.py`（约 200 行，是入口），再看 `jianying_draft/` 是否引入得当。
2. **审查点 3（配方候选）** 建议实测：跑一次聚合，看模板 `params.form` 产出的配方名是否都在候选清单内。
3. **验证清单可复现**：`cd backend && python -m pytest`、`cd frontend && npx tsc -b`。

---

*本文档覆盖本轮全部改动，供逐项审查。有任何一处判断存疑，直接指出编号，我展开说明或修正。*
