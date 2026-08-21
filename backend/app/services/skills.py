"""方法论 skill 运行时加载器（PRD 第 0 章核心理念：先沉淀 skill，让工具知道怎么做）。

读取 `.workbuddy/skills/<name>/SKILL.md` + `references/*.md` 作为方法论全文，
供各 AI prompt 组装时拼接。内存缓存 + 按文件 mtime 失效（改 skill 无需改代码）。

skill 缺失/解析失败时返回调用方传入的 fallback（保证不回归到硬编码）。
"""
import threading
from pathlib import Path

# 项目根/.workbuddy/skills（services -> app -> backend -> 项目根 -> .workbuddy）
_SKILLS_DIR = Path(__file__).resolve().parents[3] / ".workbuddy" / "skills"

_cache: dict[str, tuple[float, str]] = {}
_lock = threading.Lock()


def _load_uncached(name: str) -> str:
    """读取 skill 全部方法论文本（SKILL.md + references/*.md），返回空串表示缺失。"""
    skill_dir = _SKILLS_DIR / name
    if not skill_dir.is_dir():
        return ""
    files = [skill_dir / "SKILL.md"] + sorted(skill_dir.glob("references/*.md"))
    parts: list[str] = []
    for f in files:
        if f.is_file():
            try:
                parts.append(f.read_text(encoding="utf-8"))
            except Exception:
                continue
    return "\n\n".join(parts).strip()


def load_skill(name: str, fallback: str = "") -> str:
    """加载 skill 方法论全文；带 mtime 失效缓存；失败/缺失返回 fallback。"""
    if not name:
        return fallback
    try:
        skill_dir = _SKILLS_DIR / name
        if not skill_dir.is_dir():
            return fallback
        # 取最新 mtime 作为缓存键
        files = [skill_dir / "SKILL.md"] + sorted(skill_dir.glob("references/*.md"))
        latest = 0.0
        for f in files:
            if f.is_file():
                latest = max(latest, f.stat().st_mtime)
        with _lock:
            cached = _cache.get(name)
            if cached and cached[0] == latest:
                return cached[1] or fallback
        text = _load_uncached(name)
        with _lock:
            _cache[name] = (latest, text)
        return text or fallback
    except Exception:
        return fallback


def skill_exists(name: str) -> bool:
    """skill 是否存在（含 SKILL.md）。"""
    return (_SKILLS_DIR / name / "SKILL.md").is_file()
