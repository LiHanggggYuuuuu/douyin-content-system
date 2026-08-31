"""全局配置。PRD 6.1/6.2.1 相关环境变量集中在此。"""
import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent   # backend/
PROJECT_DIR = BASE_DIR.parent                       # 项目根

# 加载 backend/.env（API key 等敏感配置，勿提交 git）
load_dotenv(BASE_DIR / ".env")

# 数据目录
DATA_DIR = Path(os.getenv("DCC_DATA_DIR", PROJECT_DIR / "data"))
MEDIA_DIR = DATA_DIR / "media"        # 原片（素材库）
PROXY_DIR = DATA_DIR / "proxy"        # 代理流（暂存）
THUMB_DIR = DATA_DIR / "thumbs"       # 封面缩略图
VIRAL_DIR = DATA_DIR / "viral"        # 爆款视频（解析用，不进入素材库）
DB_PATH = DATA_DIR / "dcc.db"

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
NODE_BIN = os.getenv("NODE_BIN", "C:/Users/Administrator/.workbuddy/binaries/node/versions/22.22.2/node.exe")
AGENT_BROWSER_JS = os.getenv(
    "AGENT_BROWSER_JS",
    "C:/Users/Administrator/.workbuddy/binaries/node/versions/22.22.2/node_modules/"
    "agent-browser/bin/agent-browser.js",
)

# 抖音下载工具（jiji262/douyin-downloader，REST 模式）——链接导入 fallback
# 独立服务跑在 8001；下载目录与 tools/douyin-downloader/config.yml 的 path 保持一致
DOUYIN_DL_URL = os.getenv("DOUYIN_DL_URL", "http://127.0.0.1:8001")
VIRAL_DL_DIR = DATA_DIR / "viral_dl"
VIRAL_DL_DIR.mkdir(parents=True, exist_ok=True)

# 上传限制
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "2048"))
