"""只读选品源读取器（契约 §2 所有权与同步）。

授权边界
--------
内容应用对选品库**只有读权**。本模块把这条边界做成机制而不是约定：

1. ``mode=ro`` + ``PRAGMA query_only=ON`` —— 双层拒写。即使调用方写错 SQL，
   SQLite 也会在引擎层拒绝。
2. **禁止 ``immutable=1``** —— 它会让 SQLite 跳过变更检测，对活库读到撕裂数据。
   契约明确列为禁止项。
3. **绝不在源目录创建文件**。SQLite 在只读模式下若缺 ``-shm`` 会尝试创建，
   因此这里在打开前先自行判定 WAL 可用性，把"需要补文件"的情形直接降级为
   ``SOURCE_BUSY``，交由选品拥有者导出一致快照。
4. 源配置 ``config.py`` **只按文本解析字面量**（``ast.literal_eval``），
   不 import、不 exec、不 eval。解析白名单外的名字一律忽略，白名单内的非字面量
   值直接报错，绝不猜测。

错误码（契约词汇）
------------------
``SOURCE_NOT_CONFIGURED`` / ``SOURCE_UNAVAILABLE`` / ``SOURCE_BUSY`` /
``SCHEMA_MISMATCH`` / ``UNSUPPORTED_STATUS`` / ``CONFIG_PARSE_FAILED``
"""
from __future__ import annotations

import ast
import hashlib
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

SOURCE_SYSTEM = "selection-local"
SCHEMA_VERSION = "1.0"

# 契约：支持的源状态限定原五态。出现其它取值 → 整轮导入失败，提示升级适配器，
# **不能默认"通过"**（默认通过会把未知状态当成已批准）。
ALLOWED_STATUSES = frozenset({
    "PENDING",
    "CROSS_PLATFORM_APPROVED",
    "REJECTED",
    "FULLY_APPROVED",
    "DOUYIN_REJECTED",
})

# 契约：必需列缺失 → SCHEMA_MISMATCH
REQUIRED_COLUMNS: dict[str, tuple[str, ...]] = {
    "products": ("id", "product_name", "status"),
    "trends": ("id", "keyword"),
    "categories": ("id", "category_name"),
}

# 契约：optional 列缺失 → null + missing_fields
OPTIONAL_COLUMNS: dict[str, tuple[str, ...]] = {
    "products": (
        "batch_id", "category_id", "source_platform", "price", "sales_volume",
        "image_url", "product_url", "sourcing_cost", "total_score",
        "recommendation", "reasoning", "confidence_level", "uncertainty",
        "missing_dims", "douyin_verified", "style_tag", "created_at",
        "cross_platform_reviewed_at", "douyin_reviewed_at",
        "retracted_at", "retraction_reason",
    ),
    "trends": (
        "heat_score", "trend_direction", "source_platforms", "douyin_verified",
        "content_examples", "batch_id", "captured_at",
    ),
    "categories": (
        "opportunity_score", "supply_count", "demand_growth", "content_potential",
        "data_source", "douyin_competition", "best_pricing_band_min",
        "best_pricing_band_max", "estimated_cost", "expected_margin", "batch_id",
        "analyzed_at",
    ),
}

# 契约：审核完整性列。缺任一列 → ``source_review_complete=False``，生产门控必须阻断。
REVIEW_INTEGRITY_COLUMNS: tuple[str, ...] = ("retracted_at", "retraction_reason", "missing_dims")

# 业务配置白名单：只取这些名字，且必须是字面量。
CONFIG_WHITELIST: frozenset[str] = frozenset({
    "OWNER_PREFERENCES",
    "SEED_KEYWORDS",
    "CATEGORY_DIRECTIONS",
    "COMPETITOR_SHOPS",
    "PLATFORM_FEE_RATE",
    "SHIPPING_COST",
    "MARGIN_DEADLINE",
    "MARGIN_TARGET",
    "SCORECARD_MIN_SCORE",
    "TREND_MIN_HEAT",
    "OPPORTUNITY_MIN_SCORE",
    "CONTENT_POTENTIAL_DEFAULT",
})

FIRST_ROUND_TABLES: tuple[str, ...] = ("products", "trends", "categories")


class SelectionSourceError(Exception):
    """带契约错误码的源访问失败。"""

    def __init__(self, code: str, message: str, hint: str = "") -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.hint = hint


@dataclass(frozen=True)
class ColumnReport:
    """列存在性结论。``missing_fields`` 直接进快照，供 UI 显示"缺哪些证据"。"""

    present: dict[str, frozenset[str]] = field(default_factory=dict)
    missing_required: dict[str, tuple[str, ...]] = field(default_factory=dict)
    missing_optional: dict[str, tuple[str, ...]] = field(default_factory=dict)
    review_integrity_ok: bool = True
    missing_review_columns: tuple[str, ...] = ()

    @property
    def missing_fields(self) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        for table, cols in sorted(self.missing_optional.items()):
            for col in cols:
                out.append({"table": table, "column": col, "severity": "optional"})
        for col in self.missing_review_columns:
            out.append({"table": "products", "column": col, "severity": "review_integrity"})
        return out


@dataclass(frozen=True)
class SourceRecord:
    source_record_id: str
    source_kind: str
    batch_id: str | None
    product_name: str | None
    selection_status: str | None
    retracted_at: datetime | None
    unknown_dimensions: bool
    raw: dict

    def normalized(self) -> dict:
        """归一化后参与哈希：只含语义字段，排除读取时的易变上下文。"""
        return {
            "source_record_id": self.source_record_id,
            "source_kind": self.source_kind,
            "batch_id": self.batch_id,
            "product_name": self.product_name,
            "selection_status": self.selection_status,
            "retracted_at": self.retracted_at.isoformat() if self.retracted_at else None,
            "unknown_dimensions": self.unknown_dimensions,
            "raw": self.raw,
        }


@dataclass(frozen=True)
class SourceSnapshot:
    source_system: str
    source_db_identity: str
    captured_at: datetime
    columns: ColumnReport
    products: tuple[SourceRecord, ...]
    trends: tuple[SourceRecord, ...]
    categories: tuple[SourceRecord, ...]
    preferences: dict
    preferences_hash: str
    source_review_complete: bool
    source_hash: str
    empty_tables: tuple[str, ...]

    @property
    def records(self) -> tuple[SourceRecord, ...]:
        return self.products + self.trends + self.categories


@dataclass(frozen=True)
class LiveProductState:
    """单条源记录的**实时**状态，供四处生产核验使用。

    契约要求"实时源核验失败→WAITING_INPUT，不能依据 TTL 内缓存继续"，
    所以这里每次调用都真的去读源库，不复用快照。
    """

    source_record_id: str
    exists: bool
    captured_at: datetime
    batch_id: str | None = None
    product_name: str | None = None
    selection_status: str | None = None
    retracted_at: datetime | None = None
    unknown_dimensions: bool = False
    # 源库是否具备审核完整性列（缺 retracted_at 时为 False → 必须阻止生产）
    review_integrity_ok: bool = True
    db_identity: str = ""


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def compute_source_hash(records: tuple[SourceRecord, ...]) -> str:
    """对归一化记录做稳定哈希：顺序无关，内容变更必然变哈希。"""
    payload = "\n".join(
        f"{r.source_kind}:{r.source_record_id}:{_sha256_text(repr(sorted(r.normalized().items(), key=lambda kv: kv[0])))}"
        for r in sorted(records, key=lambda r: (r.source_kind, r.source_record_id))
    )
    return _sha256_text(payload)


def parse_whitelisted_config(text: str) -> dict:
    """从源 ``config.py`` 文本中提取白名单字面量配置。

    只做 AST 解析与 ``literal_eval``，**不执行任何源代码**。
    """
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        raise SelectionSourceError(
            "CONFIG_PARSE_FAILED", f"源配置文件语法错误：{exc}",
            "请选品工程确认 config.py 可被 ast.parse 解析",
        ) from exc

    out: dict = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Name) or target.id not in CONFIG_WHITELIST:
            continue
        try:
            out[target.id] = ast.literal_eval(node.value)
        except (ValueError, SyntaxError) as exc:
            raise SelectionSourceError(
                "CONFIG_PARSE_FAILED",
                f"白名单配置 {target.id} 不是字面量，拒绝猜测其取值",
                "请选品工程把该配置改为字面量，或在白名单外另行提供",
            ) from exc
    return out


def _missing_dims_is_unknown(raw) -> bool:
    """``missing_dims`` 三态判定。

    * ``None`` / 空串 / ``"null"`` → 源从未记录 → **unknown=True**（契约要求）
    * ``"[]"`` → 明确记录"无未验证维度" → unknown=False
    * ``'["视觉"]'`` → 明确记录有未验证维度 → unknown=False（我们知道是哪些）
    * 无法解析的 JSON → 视为未记录 → unknown=True（宁可标未知，不可标无缺失）
    """
    import json

    if raw is None:
        return True
    text = str(raw).strip()
    if text == "" or text.lower() == "null":
        return True
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        return True
    return parsed is None


def _parse_dt(value) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value
    text = str(value).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S.%f",
                "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


class SelectionReader:
    """只读打开选品 SQLite 库并产出一致快照。"""

    def __init__(
        self,
        source_db_path: str | os.PathLike,
        *,
        source_system: str = SOURCE_SYSTEM,
        config_path: str | os.PathLike | None = None,
        lock_timeout: float = 2.0,
    ) -> None:
        self.path = Path(source_db_path)
        self.source_system = source_system
        self.config_path = Path(config_path) if config_path else self.path.parent.parent / "config.py"
        self.lock_timeout = lock_timeout

    # ---------------------------------------------------------------- 打开

    def _wal_precheck(self) -> None:
        """WAL 可用性预判。**不补文件**是硬约束：只判、不建。"""
        wal = Path(str(self.path) + "-wal")
        shm = Path(str(self.path) + "-shm")
        if wal.exists() and not shm.exists():
            raise SelectionSourceError(
                "SOURCE_BUSY",
                "源库处于 WAL 模式但缺少 -shm 文件；只读打开会要求在源目录补文件，已拒绝",
                "由选品拥有者 checkpoint 或导出一致快照后再同步；内容侧不在源目录创建任何文件",
            )

    def open_readonly(self) -> sqlite3.Connection:
        if not self.path.exists():
            raise SelectionSourceError(
                "SOURCE_NOT_CONFIGURED" if not self.path.is_absolute() else "SOURCE_UNAVAILABLE",
                f"源库不存在：{self.path}",
                "请管理员在本机设置 selection_source_path 指向选品库实际位置",
            )
        self._wal_precheck()
        # mode=ro：引擎层拒写。绝不使用 immutable=1（活库会读到撕裂数据）。
        uri = f"file:{self.path.as_posix()}?mode=ro"
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=self.lock_timeout)
        except sqlite3.OperationalError as exc:
            text = str(exc).lower()
            if "locked" in text or "busy" in text:
                raise SelectionSourceError(
                    "SOURCE_BUSY", f"源库被占用：{exc}",
                    "选品工程正在写入，稍后重试；不要关闭源库 WAL",
                ) from exc
            raise SelectionSourceError(
                "SOURCE_UNAVAILABLE", f"无法只读打开源库：{exc}",
                "检查文件权限与路径是否正确",
            ) from exc

        try:
            # 第二层拒写：即使有人后来改成读写连接，本会话也不允许写。
            conn.execute("PRAGMA query_only = ON")
            conn.row_factory = sqlite3.Row
            conn.execute("SELECT name FROM sqlite_master LIMIT 1")
        except sqlite3.OperationalError as exc:
            conn.close()
            text = str(exc).lower()
            code = "SOURCE_BUSY" if ("locked" in text or "busy" in text) else "SOURCE_UNAVAILABLE"
            raise SelectionSourceError(code, f"源库不可读：{exc}") from exc
        return conn

    @staticmethod
    def assert_write_refused(conn: sqlite3.Connection) -> None:
        """自证拒写：任何写入尝试都必须失败。测试与体检都用它举证。"""
        try:
            conn.execute("CREATE TABLE IF NOT EXISTS __probe_should_fail (x int)")
        except sqlite3.OperationalError as exc:
            if "readonly" in str(exc).lower() or "query_only" in str(exc).lower() or \
               "attempt to write" in str(exc).lower():
                return
            raise
        raise SelectionSourceError(
            "SOURCE_UNAVAILABLE", "源库居然接受了写入，拒写机制失效",
            "立即停止同步并检查连接参数",
        )

    # ---------------------------------------------------------------- 读取

    def _table_columns(self, conn: sqlite3.Connection, table: str) -> frozenset[str]:
        rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
        return frozenset(r["name"] for r in rows)

    def _tables(self, conn: sqlite3.Connection) -> set[str]:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        return {r["name"] for r in rows}

    def inspect_columns(self, conn: sqlite3.Connection) -> ColumnReport:
        present: dict[str, frozenset[str]] = {}
        missing_required: dict[str, tuple[str, ...]] = {}
        missing_optional: dict[str, tuple[str, ...]] = {}
        existing = self._tables(conn)

        for table, required in REQUIRED_COLUMNS.items():
            if table not in existing:
                missing_required[table] = required
                present[table] = frozenset()
                continue
            cols = self._table_columns(conn, table)
            present[table] = cols
            miss_req = tuple(c for c in required if c not in cols)
            if miss_req:
                missing_required[table] = miss_req
            miss_opt = tuple(c for c in OPTIONAL_COLUMNS.get(table, ()) if c not in cols)
            if miss_opt:
                missing_optional[table] = miss_opt

        product_cols = present.get("products", frozenset())
        missing_review = tuple(c for c in REVIEW_INTEGRITY_COLUMNS if c not in product_cols)

        return ColumnReport(
            present=present,
            missing_required=missing_required,
            missing_optional=missing_optional,
            review_integrity_ok=not missing_review,
            missing_review_columns=missing_review,
        )

    def inspect_row_counts(self, conn: sqlite3.Connection) -> dict[str, int]:
        """各必需表的行数（只读 COUNT(*)）。

        存在的理由：``inspect_columns`` 只回答「表与列在不在」，回答不了「里面有没有行」。
        一个空 schema 库能通过列检查、通过拒写自证，看起来完全正常，同步却产出 0 条。
        探针必须能区分「可达且有内容」与「可达但是空库」——否则界面报「已接通」而
        同步结果是空的，读起来像「源库没东西」而不是「指错了库」。
        """
        existing = self._tables(conn)
        counts: dict[str, int] = {}
        for table in REQUIRED_COLUMNS:       # 表名来自模块常量，非外部输入
            if table not in existing:
                counts[table] = 0
                continue
            row = conn.execute(f'SELECT COUNT(*) AS n FROM "{table}"').fetchone()
            counts[table] = int(row["n"] or 0)
        return counts

    def _row_to_record(self, row: sqlite3.Row, kind: str) -> SourceRecord:
        keys = set(row.keys())
        if kind == "products":
            missing_dims_raw = row["missing_dims"] if "missing_dims" in keys else None
            # 契约：旧 missing_dims=NULL 转 unknown_dimensions=true。
            # 注意区分三态：NULL=未记录（unknown）、"[]"=明确记录无缺失（known）、
            # ["视觉"]=明确记录有哪些未验证维度（known）。**不能**把 NULL 当成"无缺失"。
            unknown = _missing_dims_is_unknown(missing_dims_raw)
            return SourceRecord(
                source_record_id=str(row["id"]),
                source_kind="product",
                batch_id=row["batch_id"] if "batch_id" in keys else None,
                product_name=row["product_name"],
                selection_status=str(row["status"]) if row["status"] is not None else None,
                retracted_at=_parse_dt(row["retracted_at"]) if "retracted_at" in keys else None,
                unknown_dimensions=unknown,
                raw={k: row[k] for k in row.keys()},
            )
        name_col = "keyword" if kind == "trends" else "category_name"
        return SourceRecord(
            source_record_id=str(row["id"]),
            source_kind="trend" if kind == "trends" else "category",
            batch_id=row["batch_id"] if "batch_id" in keys else None,
            product_name=str(row[name_col]) if row[name_col] is not None else None,
            selection_status=None,
            retracted_at=None,
            unknown_dimensions=False,
            raw={k: row[k] for k in row.keys()},
        )

    def read(self, *, captured_at: datetime | None = None) -> SourceSnapshot:
        """产出一次一致快照。任何校验失败都抛 ``SelectionSourceError``。"""
        conn = self.open_readonly()
        try:
            # 单事务读：保证 products/trends/categories 来自同一时点。
            conn.execute("BEGIN")
            columns = self.inspect_columns(conn)

            if columns.missing_required:
                detail = ", ".join(
                    f"{t}({', '.join(cols)})" for t, cols in sorted(columns.missing_required.items())
                )
                raise SelectionSourceError(
                    "SCHEMA_MISMATCH",
                    f"源库缺少必需列：{detail}",
                    "请选品工程补齐必需列，或升级内容侧适配器后重试",
                )

            records: dict[str, list[SourceRecord]] = {}
            empty_tables: list[str] = []
            for table in FIRST_ROUND_TABLES:
                rows = conn.execute(f'SELECT * FROM "{table}"').fetchall()
                if not rows:
                    empty_tables.append(table)
                records[table] = [self._row_to_record(r, table) for r in rows]
            conn.execute("COMMIT")
        except sqlite3.OperationalError as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.OperationalError:
                pass
            text = str(exc).lower()
            code = "SOURCE_BUSY" if ("locked" in text or "busy" in text) else "SOURCE_UNAVAILABLE"
            raise SelectionSourceError(code, f"读取源库失败：{exc}") from exc
        finally:
            conn.close()

        # 状态白名单校验（契约：未知新状态 → 整轮失败，不得默认通过）
        for rec in records["products"]:
            if rec.selection_status is not None and rec.selection_status not in ALLOWED_STATUSES:
                raise SelectionSourceError(
                    "UNSUPPORTED_STATUS",
                    f"源记录 {rec.source_record_id} 状态 {rec.selection_status!r} 不在已知五态内",
                    "请升级内容侧适配器以识别新状态；在升级前本轮数据不得按已批准处理",
                )

        preferences, preferences_hash = self.read_preferences()
        source_review_complete = columns.review_integrity_ok

        all_records = tuple(records["products"] + records["trends"] + records["categories"])
        return SourceSnapshot(
            source_system=self.source_system,
            source_db_identity=self.db_identity(),
            captured_at=captured_at or datetime.now(timezone.utc).replace(tzinfo=None),
            columns=columns,
            products=tuple(records["products"]),
            trends=tuple(records["trends"]),
            categories=tuple(records["categories"]),
            preferences=preferences,
            preferences_hash=preferences_hash,
            source_review_complete=source_review_complete,
            source_hash=compute_source_hash(all_records),
            empty_tables=tuple(empty_tables),
        )

    # ------------------------------------------------------------ 配置与身份

    def read_product_state(self, record_id: str) -> LiveProductState:
        """实时读取**单条**源商品状态（四处生产核验专用）。

        与 ``read()`` 的差别：只读一条，不整库加载；但同样遵守
        ``mode=ro`` + ``query_only`` + 单事务，并且**不读取任何缓存**。
        源库不可达时抛 ``SelectionSourceError``，调用方必须转为
        ``WAITING_INPUT(SOURCE_UNAVAILABLE)``，不得回退到快照。
        """
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        conn = self.open_readonly()
        try:
            conn.execute("BEGIN")
            columns = self.inspect_columns(conn)
            if columns.missing_required:
                detail = ", ".join(
                    f"{t}({', '.join(cols)})"
                    for t, cols in sorted(columns.missing_required.items())
                )
                raise SelectionSourceError(
                    "SCHEMA_MISMATCH", f"源库缺少必需列：{detail}",
                    "请选品工程补齐必需列，或升级内容侧适配器后重试",
                )
            row = conn.execute(
                'SELECT * FROM "products" WHERE "id" = ?', (record_id,)
            ).fetchone()
            conn.execute("COMMIT")
        except sqlite3.OperationalError as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.OperationalError:
                pass
            text = str(exc).lower()
            code = ("SOURCE_BUSY" if ("locked" in text or "busy" in text)
                    else "SOURCE_UNAVAILABLE")
            raise SelectionSourceError(code, f"实时读取源库失败：{exc}") from exc
        finally:
            conn.close()

        identity = self.db_identity()
        if row is None:
            return LiveProductState(
                source_record_id=record_id, exists=False, captured_at=now,
                review_integrity_ok=columns.review_integrity_ok,
                db_identity=identity,
            )

        rec = self._row_to_record(row, "products")
        if rec.selection_status is not None and rec.selection_status not in ALLOWED_STATUSES:
            raise SelectionSourceError(
                "UNSUPPORTED_STATUS",
                f"源记录 {record_id} 状态 {rec.selection_status!r} 不在已知五态内",
                "请升级内容侧适配器以识别新状态；升级前不得按已批准处理",
            )
        return LiveProductState(
            source_record_id=record_id,
            exists=True,
            captured_at=now,
            batch_id=rec.batch_id,
            product_name=rec.product_name,
            selection_status=rec.selection_status,
            retracted_at=rec.retracted_at,
            unknown_dimensions=rec.unknown_dimensions,
            review_integrity_ok=columns.review_integrity_ok,
            db_identity=identity,
        )

    def read_preferences(self) -> tuple[dict, str]:
        """读取业务白名单配置。文件缺失不算致命（记空 + 空哈希）。"""
        if not self.config_path.exists():
            return {}, _sha256_text("")
        text = self.config_path.read_text(encoding="utf-8", errors="replace")
        prefs = parse_whitelisted_config(text)
        stable = repr(sorted(prefs.items(), key=lambda kv: kv[0]))
        return prefs, _sha256_text(stable)

    def db_identity(self) -> str:
        """源库身份：路径 + 大小 + 内容哈希。用于识别"换了一个库"。"""
        if not self.path.exists():
            return ""
        stat = self.path.stat()
        digest = self._file_sha256(self.path)
        return f"{self.path.name}:{stat.st_size}:{digest[:16]}"

    @staticmethod
    def _file_sha256(path: Path) -> str:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()


def default_source_path() -> Path | None:
    """管理员本机配置的来源路径。**不得**由任意 HTTP 请求提供（契约 §2）。"""
    explicit = os.getenv("SELECTION_SOURCE_PATH", "").strip()
    if explicit:
        return Path(explicit)
    return None


__all__ = [
    "ALLOWED_STATUSES",
    "CONFIG_WHITELIST",
    "ColumnReport",
    "FIRST_ROUND_TABLES",
    "LiveProductState",
    "OPTIONAL_COLUMNS",
    "REQUIRED_COLUMNS",
    "REVIEW_INTEGRITY_COLUMNS",
    "SCHEMA_VERSION",
    "SOURCE_SYSTEM",
    "SelectionReader",
    "SelectionSourceError",
    "SourceRecord",
    "SourceSnapshot",
    "compute_source_hash",
    "default_source_path",
    "parse_whitelisted_config",
]
