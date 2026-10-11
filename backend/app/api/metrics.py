"""指标快照导入、窗口分析与**结论面** API —— 契约 §11、§8/§9；验收 **T27–T30**。

契约 §11 点名的两个端点在 ``/api/v1`` 下的落点：

| 契约 §11 | 本模块路径 | 行为 |
|---|---|---|
| `POST /metrics/import/preview` | `POST /api/v1/metrics/import/preview` | CSV＋mapping；**不写业务快照**，返回预览（逐行问题 + 待确认修订 + 来源冲突） |
| `POST /metrics/import/{id}/commit` | `POST /api/v1/metrics/import/{batch_id}/commit` | 全量/部分提交，**需显式确认**，**幂等**，留痕 |

另有三个**只读**面：

* ``GET /api/v1/metrics/windows`` —— T27「查看 24h 分组」的可调用落点（去重口径）；
* ``GET /api/v1/metrics/conclusions`` —— **T29 结论面**：口径 + 流量分组 + 每条指标的
  可计算性（0/null 分开、缺分母不计算、店铺订单不分摊）；
* ``GET /api/v1/metrics/batches/{id}`` —— **T30 交互面**：回看某批的预览、待确认修订与冲突。

⚠️ 本模块只做参数校验 + 状态码映射（实施手册 §3：「不把业务计算写在路由里」）。
"""
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import MetricImportBatch, MetricSnapshot, Publication
from ..services import metric_conclusion as mc
from ..services import metric_snapshot as ms

router = APIRouter(prefix="/api/v1", tags=["metrics"])

#: ``MetricError.code`` → HTTP 状态码。**未列出的码一律 400**。
_ERROR_STATUS = {
    "BATCH_NOT_FOUND": 404,
    # 批已是终态 ⇒ "现在的状态不允许这个动作"（可改）⇒ 409
    "BATCH_ALREADY_COMMITTED": 409,
    # T30：缺确认 ⇒ 需用户先做动作（带 confirmed），不是参数写错 ⇒ 409
    "UNCONFIRMED_PARTIAL": 409,
    "UNCONFIRMED_REVISION": 409,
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
    """契约 §11 的 ``selected_rows,修订确认``。不传 ``selected_rows`` = 提交全部可导入行。

    ⚠️ **T30**：``confirmed`` 不是摆设 —— 文件里有错误行、只提交一部分、或存在
    待确认修订时，``confirmed=False`` 会被**拒**（``UNCONFIRMED_*``），
    一行都不写。这是"未经确认不写部分正确行"的落点。
    """

    selected_rows: list[int] | None = None
    confirmed: bool = False
    revision_policy: str | None = None
    partial_note: str | None = None


@router.post("/metrics/import/{batch_id}/commit")
def commit_import(batch_id: str, payload: CommitPayload, db: Session = Depends(get_db)):
    """把（选中的）行**幂等**写成快照；结果状态 COMMITTED / PARTIAL / REJECTED。

    未确认就提交"部分正确行 / 待确认修订" ⇒ ``409 UNCONFIRMED_*``（不静默写入）。
    """
    try:
        out = ms.commit_batch(
            db, batch_id, selected_rows=payload.selected_rows,
            confirmed=payload.confirmed, revision_policy=payload.revision_policy,
            partial_note=payload.partial_note)
    except ms.MetricError as exc:
        raise _fail(exc) from exc
    db.commit()
    return {"ok": True, "data": out}


@router.get("/metrics/batches/{batch_id}")
def get_batch(batch_id: str, db: Session = Depends(get_db)):
    """T30 交互面：回看某批的预览（逐行问题、待确认修订、来源冲突、是否需要确认）。"""
    batch = db.get(MetricImportBatch, batch_id)
    if batch is None:
        raise HTTPException(404, detail={"code": ms.BATCH_NOT_FOUND,
                                         "message": f"导入批不存在：{batch_id}",
                                         "hint": ""})
    return {"ok": True, "data": ms._batch_view(batch, reused=False)}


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


@router.get("/metrics/conclusions")
def metric_conclusions(window: str = "24h", publication_ids: str = "",
                       source_priority: str = "", db: Session = Depends(get_db)):
    """**T29 结论面**：口径 + 流量分组 + 每条指标"能不能算、为什么不能算"。

    ``publication_ids`` / ``source_priority`` 逗号分隔；留空 = 全部 / 未配置。
    """
    ids = [x.strip() for x in publication_ids.split(",") if x.strip()]
    prio = [x.strip() for x in source_priority.split(",") if x.strip()]
    try:
        out = mc.conclusions(db, window=window, publication_ids=ids or None,
                             source_priority=prio or None)
    except ms.MetricError as exc:
        raise _fail(exc) from exc
    return {"ok": True, "data": out}
