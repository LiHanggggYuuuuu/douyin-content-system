"""标签字典 API。"""
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import Tag

router = APIRouter(prefix="/api", tags=["tags"])

LAYER_ORDER = ["A", "B", "C", "D", "E"]


@router.get("/tags")
def list_tags(db: Session = Depends(get_db)):
    tags = db.query(Tag).filter(Tag.enabled == True).all()  # noqa: E712
    grouped: dict[str, dict[str, list]] = {L: {} for L in LAYER_ORDER}
    for t in tags:
        group = grouped[t.layer]
        group.setdefault(t.group or "其他", [])
        group[t.group or "其他"].append({"name": t.name, "type": t.type,
                                         "source": t.source})
    return {"ok": True, "data": grouped}
