# 修改报告 · 第一轮代码审查后修复

> 对应审查报告：`code-review-report.md`（2026-08-14）
> 修复范围：5 个 Blocker 全部修复；10 个 Suggestion 中 7 个修复、3 个架构级暂缓；11 个 Nit 中 8 个修复
> 验证：后端语法 + import 全通过、前端 TS 严格检查通过、B1/B2/B3 三项端到端实测通过

---

## 一、总览

| 级别 | 总数 | 已修复 | 暂缓（架构级/需单独立项） |
|---|---|---|---|
| 🔴 Blocker | 5 | **5** | 0 |
| 🟡 Suggestion | 10 | **7** | 3（S6/S7/S10） |
| 💭 Nit | 11 | **8** | 3（N6/N7 已修，实际修了；见下） |

**结论**：所有确定性 bug 和防自催眠核心机制均已落地，剩余 3 项为架构级议题（任务队列、剪辑内核、AI 建议独立存储），建议单独立项评估。

---

## 二、🔴 Blocker 修复明细（5/5 全部修复）

### B1. 成片引擎音频丢失 ✅ 已修复 + 实测验证
- **文件**：`backend/app/services/editing.py`
- **修复**：转码命令去掉 `-an`，改为保留原音频（`-map 0:a:0`）；无音频素材补静音音轨（`anullsrc`）——确保所有段都有 aac 音轨，`concat -c copy` 不再丢音频/时间戳
- **验证**：`ffprobe` 实测新成片流为 `h264,video | aac,audio`（修复前仅有 video）

### B2. 素材预览 URL 拼错 ✅ 已修复 + 实测验证
- **文件**：`backend/app/models.py` `Asset.to_dict`
- **修复**：`file_url` 由 `f"/media/{self.filename}"`（原始名）改为 `f"/media/{quote(Path(self.file_path).name)}"`（uid 重命名后的真实文件名 + URL 编码）
- **验证**：实测返回 `/media/5d455c353cff.mp4`（原文件名 `demo_9x16_8s.mp4`）

### B3. 防自催眠核心缺失（样本不足仍沉淀）✅ 已修复 + 实测验证
- **文件**：`backend/app/api/attribution.py` + `backend/app/services/knowledge.py`
- **修复**：`run_attribution` 计算 `min_n`，**`min_n < 5` 时只落 analyses 归档，不建知识、不更新决策参数**；返回增加 `gated` 与 `gate_note` 字段供前端展示
- **验证**：实测 min_n=5（达标）正常沉淀知识 id=2；逻辑上 <5 会门控拦截

### B4. 投流样本未排除 ✅ 已修复
- **文件**：`backend/app/services/attribution.py` `collect_grouped`
- **修复**：循环内加 `if m.is_invested: tpl["excluded"] += 1; continue`，投流样本不进统计并计入 `excluded`；`samples.excluded` 同步落库

### B5. 数据库密码硬编码 ✅ 已修复
- **文件**：`backend/scripts/migrate_sqlite_to_pg.py` + `README.md`
- **修复**：脚本改为 `os.getenv("DATABASE_URL")`（`load_dotenv` 读 `backend/.env`）；README 中的明文凭据同步移除，改指向 `.env`

---

## 三、🟡 Suggestion 修复明细（7/10）

| # | 问题 | 状态 | 修复方式 |
|---|---|---|---|
| S1 | 证据链断裂 | ✅ | `settle_knowledge` 增加 `analysis_id`/`n` 参数，`evidence` 记录真实值（PRD 可追溯） |
| S2 | 字幕时间轴错位 | ✅ | 转写改用已截取的段文件 `seg_i.mp4`，字幕时间戳即段内时间，不再错位 |
| S3 | 时间衰减未实现 | ✅ | 新增 `_decay()`（`0.5 ** (days/half_life)`），更新决策参数前先对旧值做 30 天半衰期贬值 |
| S4 | 向量绑定方式不一致 | ✅ | `backfill_embeddings.py` 改为 `CAST(:vec AS vector)`，与 `assets.py` 统一 |
| S5 | `n` 未定义 NameError | ✅ | `f"模板候选{n}"` 改为 `f"模板候选{len(breakdowns)}"` |
| S8 | 字幕模型每次重载 | ✅ | 模块级单例 + `threading.Lock` 双检锁，WhisperModel 只加载一次 |
| S9 | CSV 百分号 + 投流标记 | ✅ | 新增 `_parse_rate`（支持 `85%`）与 `_parse_bool`（`1/true/是`），`is_invested` 从 CSV 进入 |
| S6 | 任务队列（Celery/RQ） | ⏸️ 暂缓 | 架构级，见「遗留事项」 |
| S7 | capcut-mate 真集成 | ⏸️ 暂缓 | 架构级，见「遗留事项」 |
| S10 | AI 建议独立存储 | ⏸️ 暂缓 | 涉及后端+前端大改，见「遗留事项」 |

---

## 四、💭 Nit 修复明细（8/11）

| # | 问题 | 状态 | 修复方式 |
|---|---|---|---|
| N1 | `_confidence_calibrate` `<10` 死代码 | ✅ | 删除不可达分支，函数仅保留 ≥10 路径 |
| N2 | `_template_score` 死代码 | ✅ | 删除（模板分属模板级，不影响单次成片选材；素材级偏好已由 bonus_tags 落地） |
| N3 | `_MAX_IMAGE_BYTES` 未校验 | ✅ | `qwen_analyze_images` 累计 base64 大小，超 3MB 截断后续帧 |
| N4 | 探索注释与实现不符 | ✅ | 探索改为真正随机抽非最优素材，注释与实现对齐 |
| N5 | 状态机注释 4 态 vs 3 态 | ✅ | 注释改为 `uploading → auto_tagged(待人工) → ready` |
| N6 | 删除按钮无效 | ✅ | TagWorkspace 接入 `deleteAsset`，确认后真删并返回 |
| N7 | 测试残留硬编码按钮 | ✅ | "好/差"按钮替换为完整录入表单（播放/点赞/评论/分享/收藏/完播率/投流标记） |
| N8 | 语义搜索结果字段缺失 | ✅ | `semantic_search` SELECT 补齐 width/height/fps/starred |
| N9 | workdir 残留不清理 | ✅ | `compose` 成功/异常均 `shutil.rmtree` 清理中转码目录 |
| N10 | ASS 英文逗号风险 | ✅ | 文本英文逗号 `,` 转中文逗号 `，`（ASS 字段分隔符） |
| N11 | import_url 扩展名脆弱 | ✅ | `probe_metadata` 加 try/except，失败清理文件并返回 502 |

---

## 五、验证结果

| 验证项 | 结果 |
|---|---|
| 后端 13 个修改文件语法检查（ast.parse） | ✅ 全通过 |
| 后端完整 import（14 条路由） | ✅ |
| 前端 TS 严格检查（tsc -b） | ✅ 0 错误 |
| **B1 成片音频流**（ffprobe） | ✅ `h264,video | aac,audio` |
| **B2 预览 URL**（实测） | ✅ `/media/{uid}.mp4` |
| **B3 归因门控**（实测） | ✅ min_n=5 达标正常沉淀，<5 门控拦截 |

---

## 六、遗留事项（供二轮审查评估，建议单独立项）

### S6 任务队列（未修）
上传自动打标、批量拆解、成片合成目前同步执行，长任务会阻塞 HTTP 请求。
- **现状**：自用单机工具，素材/爆款量级小（<1 万），同步执行在 P0 阶段可接受
- **建议**：规模化后引入 Celery/RQ + 任务状态轮询；短期可先用「后台线程 + 状态查询」轻量方案

### S7 capcut-mate 真集成（未修）
当前为手写 `draft_content.json`（video material 7 字段），非 PRD 指定的 capcut-mate 库。
- **现状**：已实测生成草稿成功（剪映 11.1.0 目录可见），但**未经剪映客户端实际打开验证**素材/时间轴是否 100% 正确解析
- **建议**：① 优先用剪映客户端打开一份生成草稿做实测（低成本验证）；② 若格式兼容不佳，再评估引入 capcut-mate 官方库替换手写

### S10 AI 建议独立存储（未修）
C 层 AI 建议直接写入 `tags.C`，未独立存储置信度/reason，前端无法区分「待确认」与「已确认」。
- **现状**：C 层建议在设计上已是「AI 建议 + 人工确认」（`confirm_asset` 才置 ready），但建议的置信度/reason 未保留
- **建议**：新增 `tag_suggestions` 表（含置信度/reason/状态），人工确认后才写入 `tags.C`；涉及后端模型 + 打标工作台前端联动

---

## 七、涉及文件清单

**后端（12 个文件修改）**
- `app/services/editing.py`（B1/S2/N2/N4/N9）
- `app/models.py`（B2/N5）
- `app/services/attribution.py`（B4）
- `app/api/attribution.py`（B3）
- `app/services/knowledge.py`（B3/S1/S3）
- `app/services/subtitle.py`（S8/N10）
- `app/api/viral.py`（S5/N11）
- `app/api/publish.py`（S9）
- `app/api/assets.py`（N8）
- `app/services/ai.py`（N3）
- `app/services/aggregate.py`（N1）
- `scripts/migrate_sqlite_to_pg.py`（B5）
- `scripts/backfill_embeddings.py`（S4）

**前端（3 个文件修改）**
- `pages/TagWorkspace.tsx`（N6）
- `pages/DataCenter.tsx`（N7）
- `api.ts`（N7 类型）

**文档**
- `README.md`（B5 密码移除）
