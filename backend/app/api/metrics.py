"""指标快照导入与窗口分析 API —— 契约 §11、§8/§9；验收 **T27**、**T28**。

契约 §11 点名的两个端点在 ``/api/v1`` 下的落点：

| 契约 §11 | 本模块路径 | 行为 |
|---|---|---|
| `POST /metrics/import/preview` | `POST /api/v1/metrics/import/preview` | CSV＋mapping；**不写业务快照**，返回预览（逐行问题） |
| `POST /metrics/import/{id}/commit` | `POST /api/v1/metrics/import/{batch_id}/commit` | 全量/部分提交，**幂等**，留痕 |

外加一个**只读**的窗口聚合面 `GET /api/v1/metrics/windows`（T27「查看 24h 分组」的
可调用落点）—— 它按 §8/§9 的**去重**口径算，与旧 ``/api/publish/metrics``（按作品取原始行）
是**两条不同口径的链路**，见 DC-03 §2 第 8 行。

⚠️ 本模块只做参数校验 + 状态码映射（实施手册 §3：「不把业务计算写在路由里」）。
"""
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import MetricSnapshot, Publication
from ..services import metric_snapshot as ms

router = APIRouter(prefix="/api/v1", tags=["metrics"])

#: ``MetricError.code`` → HTTP 状态码。**未列出的码一律 400**。
_ERROR_STATUS = {
    "BATCH_NOT_FOUND": 404,
    # 批已是终态 ⇒ "现在的状态不允许这个动作"（可改）⇒ 409
    "BATCH_ALREADY_COMMITTED": 409,
}


def _fail(exc: ms.MetricError) -> HTTPException:
    return HTTPException(
        _ERROR_STATUS.get(exc.code, 400),
        detail={"code": exc.code, "message": exc.message, "hint": exc.hint})


@router.post("/metrics/import/preview")
def preview_import(
    file: UploadFile = File(...),
    mapping_version: str = Form(""),
    created_by: str = Form(""),
    db: Session = Depends(get_db),
):
    """解析 + 逐行校验，**不写业务快照**；同文件同映射重复调用返回原批（``reused``）。"""
    content = file.file.read()
    try:
        out = ms.preview_import(
            db, content=content, mapping_version=(mapping_version or "").strip(),
            filename=file.filename, created_by=(created_by or None))
    except ms.MetricError as exc:
        raise _fail(exc) from exc
    db.commit()
    return {"ok": True, "data": out}


class CommitPayload(BaseModel):
    """契约 §11 的 ``selected_rows,修订确认``。不传 ``selected_rows`` = 提交全部可导入行。"""

    selected_rows: list[int] | None = None
    confirmed: bool = False
    revision_policy: str | None = None
    partial_note: str | None = None


@router.post("/metrics/import/{batch_id}/commit")
def commit_import(batch_id: str, payload: CommitPayload, db: Session = Depends(get_db)):
    """把（选中的）行**幂等**写成快照；结果状态 COMMITTED / PARTIAL / REJECTED。"""
    try:
        out = ms.commit_batch(
            db, batch_id, selected_rows=payload.selected_rows,
            confirmed=payload.confirmed, revision_policy=payload.revision_policy,
            partial_note=payload.partial_note)
    except ms.MetricError as exc:
        raise _fail(exc) from exc
    db.commit()
    return {"ok": True, "data": out}


@router.get("/metrics/windows")
def window_analysis(window: str = "24h", publication_ids: str = "",
                    db: Session = Depends(get_db)):
    """按 §8/§9 的**去重**口径做窗口聚合（T27 的可调用落点）。

    ``publication_ids`` 逗号分隔；留空 = 全部 publication。
    """
    ids = [x.strip() for x in publication_ids.split(",") if x.strip()]
    q = db.query(MetricSnapshot)
    if ids:
        q = q.filter(MetricSnapshot.publication_id.in_(ids))
    snaps = q.all()
    pub_ids = {s.publication_id for s in snaps if s.publication_id}
    pub_at: dict[str, object] = {}
    if pub_ids:
        for p in db.query(Publication).filter(Publication.id.in_(pub_ids)).all():
            if p.published_at is not None:
                pub_at[p.id] = p.published_at
    return {"ok": True, "data": ms.aggregate_window(snaps, pub_at, window)}
