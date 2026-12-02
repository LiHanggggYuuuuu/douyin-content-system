"""FastAPI 应用入口。启动: python run.py（受控迁移 + 种子 + uvicorn）。"""
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from . import bootstrap, config
from .logging_config import setup_logging
from .api import (analyses as analyses_api,
                  asset_identity as asset_identity_api,
                  asset_shots as asset_shots_api,
                  assets as assets_api, attribution as attribution_api,
                  content_briefs as content_briefs_api,
                  discovery as discovery_api,
                  edit_plans as edit_plans_api, editing as editing_api,
                  health as health_api,
                  jobs as jobs_api,
                  knowledge_strategy as knowledge_strategy_api,
                  maintenance as maintenance_api,
                  metrics as metrics_api,
                  multimodal as multimodal_api,
                  products as products_api,
                  publish as publish_api, renders as renders_api,
                  selection as selection_api,
                  selection_feedback as selection_feedback_api,
                  content_evidence as content_evidence_api,
                  content_actions as content_actions_api,
                  handover as handover_api,
                  tags as tags_api, tasks as tasks_api,
                  trace as trace_api, viral as viral_api)
from .database import SessionLocal, engine

setup_logging()  # 日志系统（P3-3）：控制台 + backend/logs/app.log
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # P1：schema 权威是 Alembic，启动只走受控迁移入口。
    # 迁移失败必须让启动失败，不能在结构不明的库上继续服务。
    bootstrap.bootstrap_database(session_factory=SessionLocal)
    from .services import task_queue
    task_queue.recover_interrupted()

    # P1.3 作业执行循环 —— P4 批次 5 补上**接线**（底座早就在了，缺的是这三件事：
    # 注册 handler / 起循环 / 有生产者；理由见 services/job_handlers.py 的模块注释）。
    #
    # 顺序：先把上次进程遗留的中断作业恢复掉，再开始接受新流量。
    # 不能颠倒 —— 恢复出来的作业会与正常请求争抢同一份资源。
    from .services import job_runtime
    from .services.job_handlers import build_handlers
    from .services.job_worker import JobWorker
    from .services.resource_limiter import ResourceLimiter

    handlers = build_handlers()
    store = job_runtime.get_store()
    worker = JobWorker(store, handlers, limiter=ResourceLimiter())
    app.state.job_store = store
    app.state.job_worker = worker

    outcome = worker.recover_on_startup()
    app.state.job_outcome = outcome
    logger.info("启动恢复完成 | %s", outcome)

    # 开关在**这里**求值（不是 import 期）：这样测试能 monkeypatch 它，
    # 而生产不设环境变量时默认开启。默认必须是"开" ——
    # 一个"默认不跑"的执行循环比没有更糟：它会让 `/api/v1/jobs` 一直空着，
    # 而业主看到的是"页面正常、任务就是不完成"。
    enabled = config.env_flag("DCC_JOB_WORKER", True)
    if enabled:
        worker.start()
        logger.info("作业执行循环已启动 | handlers=%s scan=%ss lease=%ss",
                    sorted(handlers), store.scan_seconds, store.lease_seconds)
    else:
        logger.warning("作业执行循环**未启动**（DCC_JOB_WORKER=0）："
                       "作业只会停在 QUEUED，健康检查会把这一项标红")
    job_runtime.register(worker, types=list(handlers), enabled_by_config=enabled)
    # T35：把资源闸门也挂到进程注册表上，好让 `/health` 能回答
    # "为什么我的重任务一直排队"（内存暂停 / 槽位已满 / 正常在跑）。
    job_runtime.attach_limiter(worker.limiter)
    try:
        yield
    finally:
        worker.stop()
        job_runtime.attach_limiter(None)
        job_runtime.unregister()


app = FastAPI(title="抖音内容自动化生产系统", version="0.1.1", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=config.ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(assets_api.router)
app.include_router(tags_api.router)
app.include_router(viral_api.router)
app.include_router(editing_api.router)
app.include_router(publish_api.router)
app.include_router(attribution_api.router)
app.include_router(tasks_api.router)
# P1.3 新增：作业中心与健康分项（/health 由 health_api 提供，含旧 /api/health 兼容）
app.include_router(jobs_api.router)
app.include_router(health_api.router)
# P2 新增：只读选品桥（来源路径仅来自管理员本机配置，接口不接受路径入参）
app.include_router(selection_api.router)
app.include_router(products_api.router)
app.include_router(maintenance_api.router)
# P3 新增：自动发现与候选池。**本命名空间不发起发现**（那由任务驱动）：
# 只读候选池 / 写人工反馈 / 维护来源清单。
app.include_router(discovery_api.router)
# P4 新增：参考视频拆解与模板。媒体只按 id 出（**路径不进 URL**）；
# 拆解异步走**持久作业中心**（P4 批次 5 从此前的 task_queue 迁来：
# 那个是进程内线程池，进程重启后遗留的"执行中"行不会自己继续）；
# 模板状态迁移有门槛与人工权限闸门。
app.include_router(multimodal_api.router)
# P5 新增：素材身份与来源（契约 §3 / 主 PRD §9）。**入库即记身份候选**，
# 但确认是**单独的人工动作**（不靠上传动作、更不靠视觉相似度自动确认）。
app.include_router(asset_identity_api.router)
# P5 新增：镜头层（契约 §3 ``asset_shots`` / §11 ``PATCH /shots/{id}``）。
# 入库时自动切镜头、探测质量信号、把口播句边界归到镜头；**边界不是真值**，
# 人可以改（改完 version+1，重跑自动切分不会冲掉人工边界）。
app.include_router(asset_shots_api.router)
# P5 新增：内容任务书与拍摄清单（契约 §3 ``content_briefs`` / §11 ``POST /briefs``）。
# 生成是**确定性**的（同输入同产物、可复算），口播句只能由已确认事实拼出；
# 缺证据只要求补录、不生成断言；批准走 §11 的"未确认事实拒绝"。
app.include_router(content_briefs_api.router)
# P6 新增：成片质量门控（主 PRD §10 C-03 / 契约 §3 ``render_versions``、§11）。
# 机械必检与人工复核**分字段存**；``publishable`` 只是算出来的结论，
# **不改** ``video_outs.status``（原文：异常导致 QUALITY_FAILED，不自动标记可发布）。
app.include_router(renders_api.router)
# P6 新增：统一剪辑计划（契约 §3 ``edit_plans`` / §7 ``EditPlan`` / §11）。
# 把 T22 的选材结果落成**一份**计划，供 FFmpeg 直出与剪映草稿共用（时间/字幕/裁剪/BGM 同源）。
# ⚠️ 本入口**只排计划、不渲染**：缺必需段返回可审阅缺口（``NEEDS_INPUT``），
# 不碰 ``video_outs``（渲染是后续批次、``POST /edit-plans/{id}/render``）。
app.include_router(edit_plans_api.router)
# P7 新增：指标快照导入与窗口分析（契约 §3 ``metric_snapshots`` / ``metric_import_batches``、
# §8 窗口口径、§9 CSV 合同、§11 import/preview+commit）。**与旧 ``/api/publish/metrics``
# 是两条不同口径的链路**：旧接口按作品取原始行，本模块按 ``source_cutoff_at`` 分窗、
# 按 publication 去重、以 Σlikes/Σplays 加权；旧表旧链路**零改动**（DC-03 §8）。
app.include_router(metrics_api.router)
# P8 新增：分析运行（契约 §11 ``POST /analyses`` → 返回 job；§3 ``analysis_runs``；
# PRD §12 L-01/L-02）。**程序算数、模型只解释**：数字来自 ``analysis_run`` 的确定性统计，
# 模型的文本要过"数值一致性审计"与"越权表述护栏"两道检查。
app.include_router(analyses_api.router)
# P8 新增：知识与策略生命周期（契约 §11 ``/knowledge/{id}/transition``、
# ``/strategies/{id}/activate``、``/strategies/rollback``；§3 ``knowledge_versions`` /
# ``strategy_versions``；PRD §12 L-03）。**候选不写生效参数**：生效参数只来自唯一的
# ACTIVE 策略版本（``effective_parameters``），DRAFT/TRIAL 结构上进不来。
app.include_router(knowledge_strategy_api.router)

# P8 新增：选品反馈包与幂等回执（契约 §11 ``/selection-feedback/export``；§13 协议；
# §3 ``selection_feedback``；验收 T33）。内容侧**只导出证据、只接收回执** ——
# 对 ``selection.db`` 一次也不写（应用发生在选品侧，走 ``db.dao`` 既有业务函数）。
app.include_router(selection_feedback_api.router)

# P8.4 新增：本店内容证据（主 PRD §12 L-04 第二段；验收 T34）。**并列、不覆盖** ——
# 这张表没有 ``video_count`` / ``content_score`` 列；搜索命中只进 ``search_hits``
# 且永远 ``reference_only=true``。改分仍走 P8.3 的反馈包 + 店主回执。
app.include_router(content_evidence_api.router)

# P9.1 新增：全链路追溯（主 PRD §17 全链路完成定义末句「沿任一结果追溯全部输入版本」；
# 验收 T36）。**只有 GET**，整条链只读重建 —— 追溯一旦能写，它就不再是证据。
# 断链进 ``broken`` 不补；"未到货/未发布/窗口未成熟"进 ``waiting``，不是失败（手册 §13）。
app.include_router(trace_api.router)

# P9.2 新增：未完成项移交件（T36 预期「列出明确未完成项，不颁发端到端通过」）。
# **只有 GET**，内部只调追溯。verdict 的封闭集合里**没有 PASS** ——
# 清单空了也只到 READY_FOR_ACCEPTANCE（可交业主逐项验收），不等于通过。
app.include_router(handover_api.router)

# P9.3 新增：内容侧行动回执 + 被下一轮引用（T36 第三段）。
# 三条端点：登记回执（必须写清店主本人）、挂到下一轮任务书、按商品查全景。
# ⚠️ 没有"应用/生效/改分"端点 —— T36「不要求激活策略或改评分」，
#    所以不存在一个能"一键闭环"的动作，也就没有地方可以假装闭环。
app.include_router(content_actions_api.router)

# 媒体文件静态访问（仅本机）
config.MEDIA_DIR.mkdir(parents=True, exist_ok=True)
config.THUMB_DIR.mkdir(parents=True, exist_ok=True)
(config.DATA_DIR / "outs").mkdir(parents=True, exist_ok=True)
app.mount("/media", StaticFiles(directory=config.MEDIA_DIR), name="media")
app.mount("/thumbs", StaticFiles(directory=config.THUMB_DIR), name="thumbs")
app.mount("/outs", StaticFiles(directory=config.DATA_DIR / "outs"), name="outs")
