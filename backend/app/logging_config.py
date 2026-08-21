"""日志系统（P3-3）：统一 logger 配置 + 关键路径埋点。

结构化排查：AI 调用耗时/失败、FFmpeg 命令、归因门控触发、异常 traceback。
日志落 backend/logs/app.log（gitignored），API 返回的 error 字符串保持不变。
"""
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
_DATEFMT = "%Y-%m-%d %H:%M:%S"

_configured = False


def setup_logging(log_dir: str | Path | None = None, level: int = logging.INFO) -> None:
    """配置根 logger：控制台 + 滚动文件。幂等，重复调用不重复加 handler。"""
    global _configured
    if _configured:
        return

    root = logging.getLogger()
    root.setLevel(level)

    # 控制台
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(logging.Formatter(_FORMAT, _DATEFMT))
    root.addHandler(console)

    # 文件（滚动，5MB × 3）
    if log_dir is None:
        log_dir = Path(__file__).resolve().parents[1] / "logs"  # backend/logs
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    file_handler = RotatingFileHandler(
        log_dir / "app.log", maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    file_handler.setFormatter(logging.Formatter(_FORMAT, _DATEFMT))
    root.addHandler(file_handler)

    # 降低第三方库噪音
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("openai").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)

    _configured = True
