"""测试会话隔离守卫（实施手册 §14）。

硬性要求：
- 每次测试会话必须使用临时 ``DCC_DATA_DIR`` 与临时 ``DATABASE_URL``；
- 不允许把测试指向生产数据库或生产数据目录；
- 解析结果落在生产路径上时直接失败，而不是"尽量避开"。

本模块在 collect 之前导入并设置环境变量，保证 ``app.config`` 首次 import 时
读到的就是临时路径。
"""
import os
import tempfile
from pathlib import Path

import pytest

# 生产数据目录（唯一权威副本）
PROD_DATA_DIR = Path("D:/WorkBuddy/抖音视频内容产出/data").resolve()
PROD_DB = PROD_DATA_DIR / "dcc.db"

# 生产选品源（只读对象，但测试仍不得指向它：避免"读到真实数据"造成假通过）
PROD_SELECTION_ROOT = Path("D:/WorkBuddy/电商自动化应用开发/data").resolve()


def _bootstrap_temp_env() -> Path:
    """未提供外部临时环境时，自动建立一个临时会话目录。"""
    tmp = Path(os.environ["DCC_TEST_TMPDIR"]) if os.environ.get("DCC_TEST_TMPDIR") \
        else Path(tempfile.mkdtemp(prefix="dcc-test-"))
    tmp.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("DCC_DATA_DIR", str(tmp / "data"))
    os.environ.setdefault("DATABASE_URL", f"sqlite:///{(tmp / 'test.db').as_posix()}")
    # P2：把选品源指向临时位置。若留空，config 会探测到真实选品库，
    # 让 API 用例读到生产数据 —— 那属于"假通过"，必须避免。
    os.environ.setdefault("SELECTION_SOURCE_PATH", str(tmp / "selection-source" / "selection.db"))
    # P2.4：固定自动清理开关，使测试结果**不随本机 backend/.env 漂移**。
    # conftest 早于 app.config 首次 import 执行，而 load_dotenv 默认不覆盖已存在的
    # 环境变量，因此这里设下的值一定生效。默认值取"与出厂默认一致"（开启），
    # 这样测试跑的就是投产配置；需要关闭的用例用 monkeypatch 显式关。
    os.environ.setdefault("SELECTION_SNAPSHOT_AUTO_PRUNE", "1")
    # P4 批次 5：作业执行循环（JobWorker）默认**在测试里关闭**。
    # 理由不是"省事"，是**确定性**：循环是后台线程，会去认领并执行用例刚建的作业，
    # 于是 `assert status == QUEUED` 这类断言会随机红。默认关掉；
    # "循环真的会把作业跑完 / 重启后会接着跑"由 `test_job_loop_e2e.py`
    # **显式打开循环**单独验（它自己 monkeypatch 这个开关）。
    # 注意这里是 setdefault，且该开关在 lifespan 里用 `config.env_flag` **运行时**求值
    # —— 所以用例可以用 monkeypatch 覆盖它；若在 import 期求值就做不到了。
    os.environ.setdefault("DCC_JOB_WORKER", "0")
    # 扫描间隔压到 1s，让打开循环的用例不必 sleep 15s 等下一轮扫描。
    os.environ.setdefault("DCC_JOB_SCAN_SECONDS", "1")
    return tmp


TEST_TMP = _bootstrap_temp_env()


def _resolve_env_paths() -> tuple[Path, Path | None]:
    data_dir = Path(os.environ["DCC_DATA_DIR"]).resolve()
    url = os.environ.get("DATABASE_URL", "")
    db_path = None
    if url.startswith("sqlite:///"):
        db_path = Path(url[len("sqlite:///"):]).resolve()
    return data_dir, db_path


def _is_production(path: Path) -> bool:
    return path == PROD_DATA_DIR or PROD_DATA_DIR in path.parents or path == PROD_DB


@pytest.fixture(scope="session", autouse=True)
def guard_production_paths():
    """T02：拒绝生产库配置。命中即中止整个测试会话。"""
    data_dir, db_path = _resolve_env_paths()
    offenders = [str(p) for p in (data_dir, db_path) if p is not None and _is_production(p)]

    selection = os.environ.get("SELECTION_SOURCE_PATH", "")
    if selection:
        sel = Path(selection).resolve()
        if sel == PROD_SELECTION_ROOT or PROD_SELECTION_ROOT in sel.parents:
            offenders.append(str(sel) + "  （生产选品源）")

    if offenders:
        pytest.exit(
            "测试指向生产路径，已中止：\n  " + "\n  ".join(offenders)
            + "\n请设置临时 DCC_DATA_DIR、DATABASE_URL 与 SELECTION_SOURCE_PATH。",
            returncode=2,
        )
    return TEST_TMP


@pytest.fixture
def sqlite_url(tmp_path) -> str:
    """每个用例独立的 SQLite 库地址。"""
    return f"sqlite:///{(tmp_path / 'case.db').as_posix()}"


@pytest.fixture
def backup_dir(tmp_path) -> Path:
    d = tmp_path / "backups"
    d.mkdir(parents=True, exist_ok=True)
    return d
