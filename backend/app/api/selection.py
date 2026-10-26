"""只读选品桥 API（契约 §2）。

三条刻意的边界
--------------
1. **来源路径不接受请求传入**。契约明确：``selection_source_path`` 是管理员本机设置，
   不能由任意 HTTP 请求提供。因此本路由不提供任何"设置来源"的入口，
   路径只来自环境变量或本机探测。
2. **``POST /sync`` 的 200 不等于源同步成功**。源访问失败时仍返回 200，
   但 ``status=FAILED`` 且带 ``error_code`` —— 因为"这次尝试已经完成，
   失败的是源"，客户端必须看 ``status`` 而不是 HTTP 码。铁律：
   "API 返回 200 不等于业务成功"。
3. **未配置来源返回 409**，不创建 run 行：那不是一次对源的尝试，
   而是配置缺失，不该污染同步历史。
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from .. import config
from ..database import SessionLocal
from ..models import (
    SelectionItem,
    SelectionSnapshot,
    SelectionSyncRun,
    SourceProductLink,
)
from ..services.selection_reader import SelectionReader, SelectionSourceError
from ..services.selection_sync import latest_success_snapshot, sync_source

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/selection", tags=["selection"])


def _iso(value) -> str | None:
    return value.isoformat(sep=" ", timespec="seconds") if value else None


def _source_path() -> tuple[str, str]:
    """返回 (路径, 来源方式)。每次调用重新读 config，便于测试注入。"""
    path = getattr(config, "SELECTION_SOURCE_PATH", "") or ""
    discovery = getattr(config, "SELECTION_SOURCE_PATH_DISCOVERY", "unset")
    if not path:
        return "", "unset"
    return path, discovery


def _source_system() -> str:
    return getattr(config, "SELECTION_SOURCE_SYSTEM", "selection-local")


def _reader(path: str) -> SelectionReader:
    return SelectionReader(path, source_system=_source_system())


def _probe(path: str) -> dict[str, Any]:
    """轻量连通性探测：只做只读打开 + 列检查，不写任何东西。"""
    if not path:
        return {
            "reachable": False,
            "code": "SOURCE_NOT_CONFIGURED",
            "message": "未配置选品源路径",
            "hint": "由管理员在本机设置环境变量 SELECTION_SOURCE_PATH 指向选品库后重试",
        }
    reader = _reader(path)
    try:
        conn = reader.open_readonly()
        try:
            SelectionReader.assert_write_refused(conn)
            columns = reader.inspect_columns(conn)
            row_counts = reader.inspect_row_counts(conn)
        finally:
            conn.close()
    except SelectionSourceError as exc:
        return {"reachable": False, "code": exc.code, "message": exc.message,
                "hint": exc.hint}
    except Exception as exc:  # noqa: BLE001
        return {"reachable": False, "code": "SOURCE_UNAVAILABLE",
                "message": repr(exc), "hint": "检查源库文件是否可读"}

    # 可达 ≠ 有数据。空 schema 库能通过列检查与拒写自证，界面会显示「已接通」，
    # 同步却产出 0 条 —— 这等于用「空」冒充「正常」。缺列时不报空：那是另一种病，
    # 已有 SCHEMA_MISMATCH 信号，两者混报会让人以为是数据问题。
    empty = not columns.missing_required and not any(row_counts.values())

    return {
        "reachable": True,
        "code": "SOURCE_EMPTY" if empty else None,
        "message": ("源库可读，但三张必需表都是 0 行：同步会产出 0 条记录"
                    if empty else None),
        "hint": ("确认 SELECTION_SOURCE_PATH 指向的是有数据的选品库，"
                 "而不是迁移后留下的空 schema 库" if empty else None),
        "write_refused": True,
        "row_counts": row_counts,
        "has_records": not empty,
        "missing_required_columns": {
            t: list(cols) for t, cols in columns.missing_required.items()
        },
        "missing_optional_columns": {
            t: list(cols) for t, cols in columns.missing_optional.items()
        },
        "missing_review_columns": list(columns.missing_review_columns),
        "source_review_complete": columns.review_integrity_ok,
        "db_identity": reader.db_identity(),
    }


def _snapshot_brief(snap: SelectionSnapshot | None) -> dict[str, Any] | None:
    if snap is None:
        return None
    return {
        "id": snap.id,
        "captured_at": _iso(snap.captured_at),
        "schema_version": snap.schema_version,
        "source_system": snap.source_system,
        "source_db_identity": snap.source_db_identity,
        "source_hash": snap.source_hash,
        "preferences_hash": snap.preferences_hash,
        "is_complete": snap.is_complete,
        "source_review_complete": snap.source_review_complete,
        "missing_fields": snap.missing_fields or [],
        "note": snap.note,
    }


def _run_brief(run: SelectionSyncRun | None) -> dict[str, Any] | None:
    if run is None:
        return None
    return {
        "id": run.id,
        "status": run.status,
        "trigger": run.trigger,
        "started_at": _iso(run.started_at),
        "finished_at": _iso(run.finished_at),
        "error_code": run.error_code,
        "error_message": run.error_message,
        "snapshot_id": run.snapshot_id,
        "records_read": run.records_read,
        "records_written": run.records_written,
        "absent_marked": run.absent_marked,
        "empty_source_warning": run.empty_source_warning,
    }


@router.get("/status")
def selection_status() -> dict[str, Any]:
    """来源连接状态、失败原因、上次成功快照。"""
    path, discovery = _source_path()
    system = _source_system()
    probe = _probe(path)

    with SessionLocal() as db:
        latest = latest_success_snapshot(db, system)
        last_run = (
            db.query(SelectionSyncRun)
            .filter(SelectionSyncRun.source_system == system)
            .order_by(SelectionSyncRun.started_at.desc(), SelectionSyncRun.id.desc())
            .first()
        )
        counts = {
            "snapshots": db.query(SelectionSnapshot).count(),
            "items": db.query(SelectionItem).count(),
            "links": db.query(SourceProductLink).count(),
            "links_present": db.query(SourceProductLink).filter(
                SourceProductLink.present.is_(True)).count(),
            "links_absent": db.query(SourceProductLink).filter(
                SourceProductLink.present.is_(False)).count(),
        }
        failed_runs = db.query(SelectionSyncRun).filter(
            SelectionSyncRun.status == "FAILED").count()
        # 最近一轮产生的快照（可能是被守卫拦下的"不完整"轮，指针不会推进）
        last_snap = (
            db.get(SelectionSnapshot, last_run.snapshot_id)
            if last_run is not None and last_run.snapshot_id else None
        )
        last_snap_brief = _snapshot_brief(last_snap)

    warnings: list[str] = []
    hints: list[str] = []
    if not probe["reachable"]:
        warnings.append(f"来源当前不可用（{probe['code']}）：{probe['message']}")
        if probe.get("hint"):
            hints.append(probe["hint"])
    elif probe.get("code") == "SOURCE_EMPTY":
        # 能读 ≠ 有数据：不报这一条，界面会显示「可用（只读）」，同步结果却是 0 条
        warnings.append(
            "源库可读但必需表都是 0 行（SOURCE_EMPTY）："
            f"{probe['message']}；各表行数 {probe.get('row_counts')}"
        )
        if probe.get("hint"):
            hints.append(probe["hint"])
    if probe.get("missing_required_columns"):
        warnings.append("源库缺少必需列，同步会以 SCHEMA_MISMATCH 失败："
                        + ", ".join(probe["missing_required_columns"]))
    if probe.get("missing_review_columns"):
        warnings.append("源库缺少审核完整性列（"
                        + ", ".join(probe["missing_review_columns"])
                        + "），审核信息不完整，生产动作必须阻止")
    if latest is not None and not latest.is_complete:
        warnings.append("最近一次成功快照被判定为不完整，其中的记录消失结论未生效")
    if last_run is not None and last_run.empty_source_warning:
        warnings.append("最近一轮同步遇到空源表，请人工确认源库是否被清空或挂载错库")
    if last_snap_brief is not None and not last_snap_brief["is_complete"]:
        warnings.append(
            "最近一轮同步被一致性守卫拦下，未标记任何记录消失："
            + (last_snap_brief.get("note") or "原因未记录")
        )

    return {
        "source_system": system,
        "configured": bool(path),
        "discovery": discovery,
        "source_path": path or None,
        "probe": probe,
        "latest_success": _snapshot_brief(latest),
        "last_run": _run_brief(last_run),
        "last_run_snapshot": last_snap_brief,
        "counts": counts,
        "failed_runs": failed_runs,
        "warnings": warnings,
        "fix_hints": hints,
    }


@router.get("/snapshots")
def list_snapshots(limit: int = Query(20, ge=1, le=200)) -> dict[str, Any]:
    with SessionLocal() as db:
        rows = (
            db.query(SelectionSnapshot)
            .order_by(SelectionSnapshot.captured_at.desc(),
                      SelectionSnapshot.id.desc())
            .limit(limit)
            .all()
        )
        return {"items": [_snapshot_brief(r) for r in rows]}


@router.get("/snapshots/{snapshot_id}/items")
def list_snapshot_items(
    snapshot_id: str,
    kind: str | None = Query(None, description="product / trend / category"),
    limit: int = Query(200, ge=1, le=2000),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    with SessionLocal() as db:
        snap = db.get(SelectionSnapshot, snapshot_id)
        if snap is None:
            raise HTTPException(status_code=404, detail="快照不存在")

        query = db.query(SelectionItem).filter(SelectionItem.snapshot_id == snapshot_id)
        if kind:
            query = query.filter(SelectionItem.source_kind == kind)
        total = query.count()
        rows = (query.order_by(SelectionItem.source_kind, SelectionItem.source_record_id)
                .offset(offset).limit(limit).all())

        return {
            "snapshot": _snapshot_brief(snap),
            "total": total,
            "items": [{
                "source_record_id": r.source_record_id,
                "source_kind": r.source_kind,
                "batch_id": r.batch_id,
                "product_name": r.product_name,
                "selection_status": r.selection_status,
                "retracted_at": _iso(r.retracted_at),
                "unknown_dimensions": r.unknown_dimensions,
                "record_hash": r.record_hash,
            } for r in rows],
        }


@router.get("/links")
def list_links(
    present: bool | None = Query(None),
    limit: int = Query(500, ge=1, le=5000),
) -> dict[str, Any]:
    with SessionLocal() as db:
        query = db.query(SourceProductLink)
        if present is not None:
            query = query.filter(SourceProductLink.present.is_(present))
        rows = query.order_by(SourceProductLink.source_record_id).limit(limit).all()
        return {"items": [{
            "source_system": r.source_system,
            "source_record_id": r.source_record_id,
            "content_product_id": r.content_product_id,
            "batch_id": r.batch_id,
            "present": r.present,
            "absent_since": _iso(r.absent_since),
            "last_snapshot_id": r.last_snapshot_id,
            "last_seen_at": _iso(r.last_seen_at),
        } for r in rows]}


@router.post("/sync")
def run_sync() -> dict[str, Any]:
    """手动触发一轮只读同步。

    注意：HTTP 200 **不代表**源同步成功。判定必须看 ``status`` 字段。
    """
    path, _ = _source_path()
    if not path:
        raise HTTPException(status_code=409, detail={
            "code": "SOURCE_NOT_CONFIGURED",
            "message": "未配置选品源路径，拒绝执行同步",
            "hint": "由管理员在本机设置 SELECTION_SOURCE_PATH；本接口不接受请求传入路径",
        })

    with SessionLocal() as db:
        outcome = sync_source(db, _reader(path), source_system=_source_system(),
                              trigger="MANUAL")
    payload = outcome.as_dict()
    payload["ok"] = outcome.status == "SUCCESS"
    payload["note"] = ("HTTP 200 只表示本次尝试已结束；成功与否请看 status 字段")
    return payload


# 说明：快照保留策略（默认 60 天）**刻意不放在本命名空间**。
# 本命名空间有一条自我声明式守卫：「唯一的写入口是 /sync，没有任何"改源"接口」。
# 保留策略虽然只删内容侧快照、完全不碰源库，但它确实是一个写端点；
# 放进来会让上面那句声明变成假的。因此它挂到 /api/v1/maintenance 下，
# 由命名本身表明"这是内容侧自家运维"，那条守卫得以原样成立。

