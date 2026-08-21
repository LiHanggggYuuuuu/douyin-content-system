# 代码审查报告 · 抖音内容自动化生产系统

> 审查基准：`PRD-抖音内容自动化生产系统.md` v3.0 + `REVIEW.md` 审查清单
> 审查范围：backend/ 32 个 Python 文件 + frontend/src/ 10 个源文件 + scripts/ 3 个脚本
> 审查日期：2026-08-14

---

## 一、总览

六段闭环（①素材入库 → ②爆款解析 → ③智能成片 → ④手动发布 → ⑤数据回流 → ⑥知识沉淀）**功能链路已完整打通**，前后端契约对齐良好，`copy.deepcopy` 规避 JSON 列陷阱、`CAST(:vec AS vector)` 规避 psycopg `::` 冲突、`{{}}` 转义规避 f-string 花括号冲突等已知坑**均已正确规避**。整体工程素养不错。

但审查发现 **5 个 Blocker（必须修复）**，其中 2 个是确定的运行时 bug，3 个是"防自催眠"核心机制未真正落地——而后者恰是 PRD 最高优先级的设计原则，风险最高。

---

## 二、🔴 Blocker（必须修复）

### B1. 成片引擎音频全部丢失（`services/editing.py`）
- **位置**：第 181 行 `-an` 去音频 → 第 190 行 `concat -c copy` 拼接 → 第 216 行 `-c:a aac`
- **问题**：转码时 `-an` 剥掉所有音频流，拼接后的 `joined.mp4` 无音频，最终成片**全程静音**——口播人声、BGM 全丢。第 216 行 `-c:a aac` 因输入无音频流实为无效参数。
- **影响**：成片是无声的，直接违背"智能成片"核心价值（口播+展示混合模式，人声是关键）。
- **建议**：至少保留口播段音频。方案：转码时对"钩子/口播"段不做 `-an`，或用 `-map` 保留原音频流；BGM 卡点可后续在剪映精修时补，但口播人声不应丢。

### B2. 素材预览 URL 拼错（`models.py` `Asset.to_dict`）
- **位置**：第 64 行 `d["file_url"] = f"/media/{self.filename}"`
- **问题**：上传时文件已重命名为 `{uid}{ext}`（`assets.py` 第 29-30 行），但 `self.filename` 存的是**原始上传文件名**（含中文/空格）。故 `/media/{原始文件名}` 必然 404。
- **影响**：打标工作台左栏的视频预览直接失效（缩略图 `thumb_url` 用的是 `{id}.jpg`，是对的）。
- **建议**：改为 `f"/media/{Path(self.file_path).name}"`，并对中文名做 `urllib.parse.quote`。

### B3. 防自催眠核心缺失：样本不足仍沉淀知识 + 更新决策参数（`api/attribution.py` + `services/knowledge.py`）
- **位置**：`api/attribution.py` 第 46-52 行；`services/knowledge.py` 第 32-49 行
- **问题**：`run_attribution` 中，无论 `attribution.run_attribution` 返回"样本不足"还是正常结论，都**无条件**执行 `best = max(...)` 并调用 `settle_knowledge`。而 `settle_knowledge` 对 `template_scores` 循环更新决策参数时**没有 N≥5 门控**。
- **影响**：PRD E4"置信门控 N≥5 才更新，N<5 只归档"**未落实**。用 2~3 条样本就能污染决策参数，正是 PRD 反复警告的"自催眠"风险。
- **建议**：在 `settle_knowledge` 前加门控——`min_n < 5` 时只落 analyses 归档，**不**建知识、**不**更新决策参数。

### B4. 投流样本未排除（`services/attribution.py`）
- **位置**：`collect_grouped` 第 12-43 行
- **问题**：`Metrics.is_invested` 字段已建，但归因聚合**完全没有排除投流样本**。PRD D2 明确"排除投流样本"，PRD 8 风险表"未排除投流 → 不沉淀"。
- **影响**：投流带来的高播放会直接污染赞播比结论，导致错误归因。
- **建议**：`collect_grouped` 里 `for m in ms` 加 `if m.is_invested: continue`（并计入 `excluded`）。

### B5. 数据库密码硬编码（`scripts/migrate_sqlite_to_pg.py`）
- **位置**：第 13 行 `PG_URL = "postgresql+psycopg://postgres:lhy200323@127.0.0.1:5432/dcc"`
- **问题**：数据库密码明文写在脚本里（`config.py` 注释里也出现了同一密码）。自用工具也可能被 git 提交/截图外泄。
- **建议**：改为 `os.getenv("DATABASE_URL")`，密码只留在 `backend/.env`（已 gitignore）。

---

## 三、🟡 Suggestion（应该修复）

| # | 问题 | 位置 | 说明 |
|---|---|---|---|
| S1 | **证据链断裂** | `knowledge.py` 第 23 行 | `evidence={"analysis_id": None, "n": 0}` 硬编码，知识无法追溯到证据/样本，违反 PRD"知识↔证据↔样本可追溯"。应传入真实 `analysis_id` 与 `n`。 |
| S2 | **字幕时间轴错位** | `editing.py` 第 202、213 行 | 转写的是完整素材，烧录到拼接后的 `joined`，ASS 时间戳按素材原点、且只烧第一段，可能超出段长或错位。应在段截取后基于段落内时间转写。 |
| S3 | **时间衰减未实现** | `knowledge.py` | `half_life_days=30` 字段存在，但无任何按 `created_at` 贬值的计算逻辑。PRD E4"30 天半衰期"是空壳。 |
| S4 | **向量绑定方式不一致** | `backfill_embeddings.py` 第 36 行 | `embedding = :vec` 直接绑 Python list，与 `assets.py` 的 `CAST(:vec AS vector)` 不一致，psycopg 可能按 array 类型绑定导致报错。应统一用 `CAST(:vec AS vector)`。 |
| S5 | **`n` 未定义 NameError** | `viral.py` 第 189 行 | `name=r.get("name", f"模板候选{n}")` 中的 `n` 不存在，模型未返回 name 时会 500。 |
| S6 | **全链路同步阻塞，无任务队列** | `assets.py` 第 56 行、`viral.py` 第 153 行 | 上传自动打标、批量拆解、成片合成全同步执行，长任务会阻塞/超时。PRD 6.1 的任务队列（Celery/RQ）未落地。 |
| S7 | **剪映草稿手写 JSON，偏离 capcut-mate** | `capcut.py` 全文 | PRD 明确"剪辑内核=capcut-mate"，但实际是手写 `draft_content.json`（且结构大幅简化，video material 仅 7 字段）。手写格式极脆弱，剪映能否正确识别素材/时间轴存疑，需实测验证。 |
| S8 | **字幕模型每次重新加载** | `subtitle.py` 第 16-18 行 | `transcribe` 每次调用都重新 `WhisperModel(...)`（含 CUDA 尝试失败再降级），应改为模块级单例缓存。 |
| S9 | **CSV 导入：完播率百分号 + 投流标记缺失** | `publish.py` 第 93 行 | `float("85%")` 会报错；且 CSV 导入完全不读 `is_invested` 列，投流标记无法从 CSV 进入。 |
| S10 | **AI 建议与已确认 C 标签混存** | `auto_tag.py` 第 147-148 行 | AI 建议直接写入 `tags.C`，前端（TagWorkspace）拿不到置信度/reason，也无法区分"待确认"与"已确认"。建议独立存储建议态（含置信度），确认后才进 `tags.C`。 |

---

## 四、💭 Nit（可选优化）

1. **`_confidence_calibrate` 的 `<10` 分支是死代码**（`aggregate.py`）：该函数只在 `sample_count >= 10` 时被调用，`else` 分支永不可达。
2. **`_template_score` 死代码**（`editing.py`）：定义后 `compose` 从未调用，模板分决策参数未真正参与选材。
3. **`_MAX_IMAGE_BYTES` 死代码**（`ai.py`）：定义了 3MB 上限但 `_read_compressed_image` 未做校验，注释承诺的"自动压缩到上限内"未实现。
4. **探索/利用注释与实现不符**（`editing.py` `select_material`）：注释说"随机抽一个"，实现是 `ranked[1:2]`（取次优），且每段独立 10% 探索，整体探索率偏高。
5. **状态机 `pending_manual` 未使用**（`models.py` 注释 4 态 vs 实际 3 态 `uploading→auto_tagged→ready`）。
6. **删除按钮无效**（`TagWorkspace.tsx` 第 226 行）：`window.confirm` 后空操作，注释说"由父层处理"但父层未传回调。
7. **测试残留硬编码指标按钮**（`DataCenter.tsx` 第 121-122 行）："好(1000/80)"/"差(300/10)"是造测试数据用的，应换成真实输入框。
8. **语义搜索结果结构不一致**（前端）：`semanticSearch` 返回的 items 缺 `width/height/fps/thumb_url` 等字段，卡片渲染字段缺失。
9. **`workdir` 残留不清理**（`editing.py`）：`compose` 异常后中转码的临时目录/文件不回收。
10. **ASS 字幕英文逗号风险**（`subtitle.py`）：文本未转义英文逗号 `,`，可能破坏 ASS 字段分隔。
11. **`import_url` 扩展名推断脆弱**（`viral.py`）：`Path(url).suffix` 对无扩展名 URL 兜底 `.mp4`，但 `probe_metadata` 失败时无 try/except，会 500。

---

## 五、亮点（做得好的地方）

- ✅ **已知坑全部规避**：JSON 列 `copy.deepcopy`、`CAST(:vec AS vector)`、f-string `{{}}` 转义、opencv 中文路径走 ffmpeg 抽帧——记忆里记录的坑代码里都正确处理了。
- ✅ **前后端契约对齐**：`api.ts` 与后端路由/字段几乎一一对应，TS 类型定义清晰。
- ✅ **合规红线守住**：不自动爬取（链接导入仅解析用户主动提供）、不自动发布（`mark_published` 仅人工标记）、素材不自拍搬运——三条红线代码层面均未越界。
- ✅ **标签字典与 PRD 对齐**：`seed.py` 56 值五层字典完整，幂等写入。
- ✅ **就绪门控落地**：`confirm_asset` 校验 E 层质量分级且非"不可用"才置 `ready`，剪辑只选 `ready`。

---

## 六、建议修复优先级

1. **立即**：B1（成片无声）、B2（预览 404）、B3（自催眠门控）、B4（投流排除）、B5（密码硬编码）。
2. **下一迭代**：S1/S3/S4（证据链+时间衰减+向量绑定，构成"防自催眠可追溯"闭环）、S5/S9（确定性 bug）、S2（字幕错位）。
3. **架构评估**：S6（任务队列）、S7（capcut-mate 真集成 vs 手写草稿）——这两项决定产品能否规模化，值得单独立项讨论。
