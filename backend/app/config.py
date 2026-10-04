"""全局配置。PRD 6.1/6.2.1 相关环境变量集中在此。"""
import os
from pathlib import Path

from dotenv import load_dotenv

from .services import runtime_env

BASE_DIR = Path(__file__).resolve().parent.parent   # backend/
PROJECT_DIR = BASE_DIR.parent                       # 项目根

# 加载 backend/.env（API key 等敏感配置，勿提交 git）
load_dotenv(BASE_DIR / ".env")

_TRUTHY = ("1", "true", "yes", "on")


def env_flag(name: str, default: bool = False) -> bool:
    """把环境变量解析成布尔开关。

    抽成函数而非内联表达式，是为了让"开关语义"可被单元测试直接钉住 ——
    否则只能通过重新导入模块来间接验证，且测试结果会随本机 ``backend/.env``
    漂移。空串按 ``default`` 处理（``FOO=`` 等价于未设置）。
    """
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return bool(default)
    return raw.strip().lower() in _TRUTHY


# 数据目录
DATA_DIR = Path(os.getenv("DCC_DATA_DIR", PROJECT_DIR / "data"))
MEDIA_DIR = DATA_DIR / "media"        # 原片（素材库）
PROXY_DIR = DATA_DIR / "proxy"        # 代理流（暂存）
THUMB_DIR = DATA_DIR / "thumbs"       # 封面缩略图
VIRAL_DIR = DATA_DIR / "viral"        # 爆款视频（解析用，不进入素材库）
DB_PATH = DATA_DIR / "dcc.db"

# 升级前备份目录（P1：受控迁移每次变更前生成一致副本）
BACKUP_DIR = Path(os.getenv("DCC_BACKUP_DIR", BASE_DIR / "backups"))

for d in (MEDIA_DIR, PROXY_DIR, THUMB_DIR, VIRAL_DIR, DATA_DIR):
    d.mkdir(parents=True, exist_ok=True)

# 数据库：默认 SQLite（零依赖开箱即用）；设 DATABASE_URL 可切 PostgreSQL
# 例: postgresql+psycopg://user:pass@localhost:5432/dcc
DATABASE_URL = os.getenv(
    "DATABASE_URL",
    f"sqlite:///{DB_PATH.as_posix()}",
)

# 媒体目录对外映射（FastAPI StaticFiles 挂载根）
MEDIA_ROOT = DATA_DIR.as_posix()

# FFmpeg / FFprobe 路径：优先 tools/ffmpeg（项目自带），其次系统 PATH
_FFMPEG_DIR = PROJECT_DIR / "tools" / "ffmpeg"
FFMPEG_BIN = os.getenv("FFMPEG_BIN", "")
FFPROBE_BIN = os.getenv("FFPROBE_BIN", "")
if not FFMPEG_BIN:
    cands = [_FFMPEG_DIR / "ffmpeg.exe", _FFMPEG_DIR / "bin" / "ffmpeg.exe", "ffmpeg"]
    FFMPEG_BIN = next((str(c) for c in cands if Path(c).exists() or c == "ffmpeg"), "ffmpeg")
if not FFPROBE_BIN:
    cands = [_FFMPEG_DIR / "ffprobe.exe", _FFMPEG_DIR / "bin" / "ffprobe.exe", "ffprobe"]
    FFPROBE_BIN = next((str(c) for c in cands if Path(c).exists() or c == "ffprobe"), "ffprobe")

# 本地 ollama 语义向量（PRD 6.2.1 BGE-M3，P0 接入；缺失则自动降级关键词检索）
OLLAMA_BASE = os.getenv("OLLAMA_BASE", "http://127.0.0.1:11434")
OLLAMA_EMBED_MODEL = os.getenv("OLLAMA_EMBED_MODEL", "bge-m3")

# 云端 API（PRD 6.2.1，key 仅存本地环境变量，前端不可见）
QWEN_API_KEY = os.getenv("QWEN_API_KEY", "")
QWEN_BASE_URL = os.getenv("QWEN_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")
QWEN_VIDEO_MODEL = os.getenv("QWEN_VIDEO_MODEL", "qwen3-vl-flash")
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
DEEPSEEK_BASE_URL = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1")
DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-chat")

# CORS：本地前端 dev server
ALLOWED_ORIGINS = os.getenv("ALLOWED_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173").split(",")

# 浏览器自动化（抖音链接解析；agent-browser 已全局安装）
# ENV-01 修复：旧实现把绝对路径写死为 .../node/versions/22.22.2/，
# 而机器上的实际目录是 22.22.2-3，导致功能静默失效且无任何提示。
# 改为探测式：显式环境变量 → 托管目录下版本最高者 → 系统 PATH。
_node_path = runtime_env.discover_node_bin()
_agent_browser_path = runtime_env.discover_agent_browser_js()

NODE_BIN = str(_node_path) if _node_path else ""
AGENT_BROWSER_JS = str(_agent_browser_path) if _agent_browser_path else ""

# 抖音下载工具（jiji262/douyin-downloader，REST 模式）——链接导入 fallback
# 独立服务跑在 8001；下载目录与 tools/douyin-downloader/config.yml 的 path 保持一致
DOUYIN_DL_URL = os.getenv("DOUYIN_DL_URL", "http://127.0.0.1:8001")
VIRAL_DL_DIR = DATA_DIR / "viral_dl"
VIRAL_DL_DIR.mkdir(parents=True, exist_ok=True)

# 上传限制
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "2048"))


# ============ P6 渲染与草稿（主 PRD §10 C-02；T23）============
def _parse_box(raw: str | None, default: tuple[float, float, float, float]
               ) -> tuple[float, float, float, float]:
    """解析 ``x0,y0,x1,y1`` 归一化框；不合法一律**回落默认**。

    ⚠️ 只有"四值都能解析、都落在 0–1、且 x1>x0、y1>y0"时才认账。
    一个写错的安全区若被静默接受，会让"字幕不越界"这条判据在**错误的框**上恒真
    —— 那是把缺陷写进规格。回落默认后由渲染证据去暴露"用的是默认而非你配的值"。
    """
    if not raw or not str(raw).strip():
        return default
    try:
        parts = [float(v) for v in str(raw).replace(" ", "").split(",")]
    except (TypeError, ValueError):
        return default
    if len(parts) != 4:
        return default
    x0, y0, x1, y1 = parts
    if not (0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0):
        return default
    return (x0, y0, x1, y1)


#: 字幕安全区（归一化 ``x0,y0,x1,y1``）。
#:
#: 主 PRD §10 C-02 原文：「9:16首版建议区域 x=8%–85%、y=55%–78%，**这是内部预设**，
#: 不是平台保证。用户可用实际发布预览调整安全区。」
#: ⇒ 它是**可配置的内部默认**，**不是**平台官方规范 —— 所以可被 env 覆盖，
#:    且任何报告里都必须照这个身份描述它（不许写成"抖音官方安全区"）。
#: env ``DCC_SUBTITLE_SAFE_AREA``（形如 ``0.08,0.55,0.85,0.78``）。
SUBTITLE_SAFE_AREA: tuple[float, float, float, float] = _parse_box(
    os.getenv("DCC_SUBTITLE_SAFE_AREA"), (0.08, 0.55, 0.85, 0.78))

#: 剪映草稿根目录。空串 = **未配置**（回落 ``draft_builder._draft_root`` 的探测候选）。
#: 存在的理由：①测试/演练必须能把它指向临时目录，否则"生成草稿"会污染真实剪映工程；
#: ②本机未装剪映时两个默认探测根都不存在 ⇒ 没有这层覆盖就永远写不出草稿。
#: env ``DCC_JIANYING_DRAFT_ROOT``。
JIANYING_DRAFT_ROOT = os.getenv("DCC_JIANYING_DRAFT_ROOT", "").strip()

# ============ P2 只读选品源（契约 §2）============
# 安全约束：来源路径是**管理员本机设置**，不得由任意 HTTP 请求提供。
# 因此这里只从环境变量或本机探测取值，API 层不接受请求体传入路径。
# 探测顺序：显式环境变量 → 同级选品工程默认位置 → 未配置（UI 显示"未配置"+修复提示）。
_SELECTION_CANDIDATES = (
    Path(r"D:\WorkBuddy\电商自动化应用开发\data\selection.db"),
)

SELECTION_SOURCE_PATH = os.getenv("SELECTION_SOURCE_PATH", "").strip()
SELECTION_SOURCE_PATH_DISCOVERY = "env"
if not SELECTION_SOURCE_PATH:
    for _cand in _SELECTION_CANDIDATES:
        if _cand.exists():
            SELECTION_SOURCE_PATH = str(_cand)
            SELECTION_SOURCE_PATH_DISCOVERY = "probe"
            break

SELECTION_SOURCE_SYSTEM = os.getenv("SELECTION_SOURCE_SYSTEM", "selection-local")

# 快照保留策略（业主 2026-09-17 指定：60 天）。
# 原始请求仍可覆盖（便于演练/测试），但系统默认值以这里为准。
# 自动清理**默认开启**（业主 2026-09-17 决定：60 天窗口，系统已进入常态投产，
# 不需要人工记得来点一下）。三重保险使"开着"不等于"危险"：
#   1) 保护集：最新成功指针 / 研究任务引用 / 运行中轮次 的快照永不删；
#   2) 兜底：无论窗口怎么配，**至少保留一份**；
#   3) 时序：只在整轮成功同步**已提交之后**执行，失败只记错误、不回滚同步。
# 如需临时关闭（演练/排查）：设 SELECTION_SNAPSHOT_AUTO_PRUNE=0 即可。
try:
    SELECTION_SNAPSHOT_RETENTION_DAYS = int(
        os.getenv("SELECTION_SNAPSHOT_RETENTION_DAYS", "60") or 60
    )
except ValueError:
    SELECTION_SNAPSHOT_RETENTION_DAYS = 60

SELECTION_SNAPSHOT_AUTO_PRUNE = env_flag("SELECTION_SNAPSHOT_AUTO_PRUNE", True)

