"""计划输入的新鲜度判定 —— T35 的 ``STALE_INPUT``。

规格原文（`04-验收用例与追踪矩阵.md` T35）：

    **操作：** 计划批准后改事实/模板/素材文件；并发提交两个重任务；
    使用含中文、空格、引号和特殊符号的合法文件路径；模拟高内存压力。
    **预期：** 输入版本/hash 改变返回 ``STALE_INPUT``，**不沿用旧批准**；……

「计划批准」落在**既有**的 ``POST /briefs/{id}/approve``（契约 §11 已列的动作）上 ——
契约里没有"批准计划"这个动作（§11 表尾还写着「不得新增隐式业务动作」），
所以本模块**不新增任何写动作**，只回答一个问题：

    **这份计划当时照着排的那些输入，现在还是不是那些输入？**

判决对象是计划**冻结下来的**上游输入（``EditPlan.source_refs["frozen"]``）
与"此刻的真相"之间的差异。共五类，每一类都能单独说清"变了什么"：

| kind | 冻结值 | 现在的真相 |
|---|---|---|
| ``TEMPLATE_VERSION`` | 模板版本 id + 所属 family | 同 family 是否有**更新的版本** |
| ``FACT_VERSION`` | 各事实版本 id + ``facts_hash`` + 批准状态 | 该规格当前**已批准**的事实版本是不是还是它 |
| ``ASSET_FILE`` | 各素材的 ``content_hash`` + 大小 | **重新读盘算**出来的 sha256 |
| ``BRIEF_VERSION`` | ``brief_key`` + 当时的版本号 | 同 ``brief_key`` 是否有更新的任务书（契约 §3「版本改变使未渲染计划待复核」） |
| ``SHOT_INPUT`` | ``input_hash`` | 重算的镜头池指纹（区间/状态/变体被改） |

⚠️ **素材文件为什么必须"重新算哈希"，不能只比库里那一列**
--------------------------------------------------------
与 T26 同一条教训：剪映/资源管理器**覆盖同名文件**时，``assets.content_hash``
那一列**不会自己变**。只比库列 ⇒ 文件已经被换掉了而系统认为"没变"。
所以判据是「**此刻磁盘上这个文件的 sha256** vs 批准时冻住的那一个」。
（代价：每次判定要读一遍计划引用的素材。计划引用的素材通常只有几个，可接受；
``verify_files=False`` 时退化为"只比库列 + 存在性"，用于列表类只读展示。）

⚠️ **三态，不是两态**
--------------------
老计划（本批之前建的）没有 ``frozen`` 快照 ⇒ ``evaluated=False``，
**如实说"没判"**，而不是报"通过"。它同样**不阻断渲染** —— 把"没法判"当成
"判失败"是另一种撒谎，而生产库 ``edit_plans`` 至今 **0 行**（无历史包袱），
新计划一律带快照 ⇒ 真实业务路径上永远是 ``evaluated=True``。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from ..models import Asset, ContentBrief, EditPlan, ProductFactVersion, TemplateVersion
from . import asset_index, planning

#: 变化类别的完整取值（顺序即报告里的展示顺序）。
CHANGE_KINDS = (
    "TEMPLATE_VERSION",
    "FACT_VERSION",
    "ASSET_FILE",
    "BRIEF_VERSION",
    "SHOT_INPUT",
)

#: 类别 → 中文说法（界面与报告直接用它，不自造第二份措辞）。
CHANGE_LABELS = {
    "TEMPLATE_VERSION": "模板有新版本",
    "FACT_VERSION": "事实版本已变",
    "ASSET_FILE": "素材文件已变",
    "BRIEF_VERSION": "任务书出了新版本",
    "SHOT_INPUT": "镜头池指纹已变",
}

#: 「重新批准计划」是契约 §12 给 ``STALE_INPUT`` 的界面动作，报告里也照抄同一句。
REMEDY = "确认事实或重新批准计划"


class StaleInput(Exception):
    """输入已变。携带**变了哪几项**，供 API/界面直接展示。

    ⚠️ 刻意不让调用方"自己造一个 code 字符串"：``STALE_INPUT`` 是契约 §12 的码，
    只有这一处判定能把它抛出来。
    """

    code = "STALE_INPUT"

    def __init__(self, changes: list[dict[str, Any]], message: str = "") -> None:
        self.changes = list(changes)
        super().__init__(message or describe_changes(changes))


def describe_changes(changes: list[dict[str, Any]]) -> str:
    """把变化列表说成一句人话（不堆 JSON）。"""
    if not changes:
        return "输入未变"
    parts = []
    for c in changes[:6]:
        label = CHANGE_LABELS.get(c.get("kind"), c.get("kind"))
        parts.append(f"{label}：{c.get('ref') or ''}（{c.get('note') or ''}）".rstrip("（）"))
    more = "" if len(changes) <= 6 else f"等 {len(changes)} 项"
    return "输入已变，不得沿用旧批准 —— " + "；".join(parts) + more


# ------------------------------------------------------------------ 冻结
def _asset_refs(db: Session, segments: Any) -> dict[str, dict[str, Any]]:
    """计划引用的素材 ⇒ ``{asset_id: {path, content_hash, size, hash_source}}``（去重、保序）。

    ⚠️ **为什么冻结时可能要去读一次盘**
    ``assets.content_hash`` 是**原片去重键**，由 ``asset_index`` 导入时写入；
    手工建的行（种子数据/测试）这一列**可能是空的**。若基线为空，
    日后判定就**没有可比的东西** —— 那个素材的"文件被换掉"会永远漏报。
    所以：库里没有 ⇒ **当场读盘算一个**当基线（``hash_source="disk"``）。
    生产路径上这一列总是有的 ⇒ 生产**不额外读盘**。
    """
    out: dict[str, dict[str, Any]] = {}
    for seg in segments or []:
        aid = seg.get("asset_id") if isinstance(seg, dict) else None
        if aid is None:
            continue
        key = str(aid)
        if key in out:
            continue
        row = db.get(Asset, int(aid)) if str(aid).lstrip("-").isdigit() else None
        if row is None:
            out[key] = {"path": None, "content_hash": None, "size": None,
                        "hash_source": None}
            continue
        baseline, source = row.content_hash, "db"
        if baseline is None and row.file_path and Path(str(row.file_path)).is_file():
            try:
                baseline = asset_index.compute_content_hash(row.file_path)
                source = "disk"
            except OSError:                      # 读不动就算了，宁可没基线也别炸
                baseline, source = None, None
        out[key] = {"path": row.file_path, "content_hash": baseline,
                    "size": int(row.file_size or 0), "hash_source": source}
    return out


def _fact_refs(db: Session, fact_version_ids: Any) -> dict[str, dict[str, Any] | None]:
    out: dict[str, dict[str, Any] | None] = {}
    for fid in fact_version_ids or []:
        row = db.get(ProductFactVersion, str(fid))
        out[str(fid)] = None if row is None else {
            "variant_id": row.variant_id,
            "version": int(row.version),
            "facts_hash": row.facts_hash,
            "approved": row.approved_at is not None,
        }
    return out


def _template_ref(db: Session, template_version_id: str | None) -> dict[str, Any] | None:
    if not template_version_id:
        return None
    row = db.get(TemplateVersion, str(template_version_id))
    return {
        "template_version_id": str(template_version_id),
        "family_id": getattr(row, "family_id", None),
        "version": getattr(row, "version", None),
    }


def freeze_inputs(db: Session, *, segments: Any, template_version_id: str | None,
                  fact_version_ids: Any, brief_key: str | None,
                  brief_version: int | None, input_hash: str | None) -> dict[str, Any]:
    """排计划时把上游输入**冻住**，写进 ``source_refs["frozen"]``。

    ⚠️ 只冻"能回头比对"的最小集合：id、版本号、内容 hash、指纹。
    **不冻正文**（正文在 ``brief.body`` 与 ``template_versions.body`` 里，各有其源）。
    """
    return {
        "template": _template_ref(db, template_version_id),
        "facts": _fact_refs(db, fact_version_ids),
        "assets": _asset_refs(db, segments),
        "brief": {"brief_key": brief_key, "brief_version": brief_version},
        "input_hash": input_hash,
    }


def digest_inputs(frozen: dict[str, Any] | None) -> str | None:
    """快照的指纹（``ensure_ascii=False`` + ``sort_keys``，与 ``compute_input_version`` 同口径）。

    只用于"两份快照是不是同一份"的自我核对，**不落库** —— 库里只留快照本体，
    免得同一个事实存两处（两处真相迟早对不上）。
    """
    if not frozen:
        return None
    blob = json.dumps(frozen, ensure_ascii=False, sort_keys=True,
                      default=str).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


# ------------------------------------------------------------------ 判定
def _chg(kind: str, ref: Any, note: str, *, frozen: Any = None,
         current: Any = None) -> dict[str, Any]:
    return {"kind": kind, "ref": ref, "note": note,
            "frozen": frozen, "current": current}


def _latest_approved_fact(db: Session, variant_id: str) -> ProductFactVersion | None:
    return (db.query(ProductFactVersion)
            .filter(ProductFactVersion.variant_id == variant_id,
                    ProductFactVersion.approved_at.is_not(None))
            .order_by(ProductFactVersion.version.desc())
            .first())


def check_plan_freshness(db: Session, plan: EditPlan, *,
                         verify_files: bool = True) -> dict[str, Any]:
    """这份计划冻结的输入，现在还是不是那些输入？**只读**，不改任何行。

    返回 ``{stale, evaluated, verify_files, changes[], checked{}}``：

    * ``evaluated=False`` —— 计划没有冻结快照（本批之前建的），**没判**；
    * ``stale=True`` —— 至少一类变了，``changes`` 逐项说明。
    """
    src = plan.source_refs or {}
    frozen = src.get("frozen") or {}
    changes: list[dict[str, Any]] = []
    checked: dict[str, bool] = {}

    if not frozen:
        # 三态：如实说"没判"，不报"通过"。
        return {"stale": False, "evaluated": False, "verify_files": bool(verify_files),
                "changes": [], "checked": {},
                "reason": "该计划没有冻结输入快照（本批之前建的），未做陈旧判定"}

    # ---- 1 模板：同 family 是否有更新的版本
    tpl = frozen.get("template") or {}
    tvid = tpl.get("template_version_id")
    if tvid:
        row = db.get(TemplateVersion, str(tvid))
        if row is None:
            changes.append(_chg("TEMPLATE_VERSION", tvid,
                                "这个模板版本已不在库中", frozen=tpl, current=None))
        else:
            fam = row.family_id
            newest = (db.query(func.max(TemplateVersion.version))
                      .filter(TemplateVersion.family_id == fam).scalar())
            if newest is not None and int(newest) > int(row.version):
                changes.append(_chg(
                    "TEMPLATE_VERSION", tvid,
                    f"同族已有更新的版本 v{int(newest)} > v{int(row.version)}",
                    frozen={"version": int(row.version)},
                    current={"version": int(newest), "newest_id": _newest_tv_id(db, fam)}))
        checked["TEMPLATE_VERSION"] = True

    # ---- 2 事实：还是不是该规格"当前已批准"的那一版
    for fid, ref in (frozen.get("facts") or {}).items():
        if ref is None:
            changes.append(_chg("FACT_VERSION", fid, "批准时这条事实版本就不存在",
                                frozen=None, current=None))
            continue
        row = db.get(ProductFactVersion, str(fid))
        if row is None:
            changes.append(_chg("FACT_VERSION", fid, "这个事实版本已不在库中",
                                frozen=ref, current=None))
            continue
        if row.approved_at is None:
            changes.append(_chg("FACT_VERSION", fid, "这一版事实已被撤批",
                                frozen=ref, current={"approved": False}))
            continue
        latest = _latest_approved_fact(db, row.variant_id)
        if latest is not None and latest.id != row.id:
            changes.append(_chg(
                "FACT_VERSION", fid,
                f"规格 {row.variant_id} 已有更新的已批准版本 v{latest.version}",
                frozen={"version": int(row.version)},
                current={"version": int(latest.version), "id": latest.id}))
    if frozen.get("facts") is not None:
        checked["FACT_VERSION"] = True

    # ---- 3 素材文件：**重新读盘算**，不只比库列（T26 同一条教训）
    # 判定口径：**只在"有基线可反驳"时才算变** —— 冻结时就拿不到任何内容 hash 的
    # 素材，报"变了"是没有依据的（那属于"文件本来就不可用"，该由渲染前的
    # ``ASSET_FILE_MISSING`` 去管，不该在这里记陈旧）。
    for key, ref in (frozen.get("assets") or {}).items():
        ref = ref or {}
        frozen_hash = ref.get("content_hash")
        row = db.get(Asset, int(key)) if str(key).lstrip("-").isdigit() else None
        path = (row.file_path if row is not None else None) or ref.get("path")
        exists = bool(path) and Path(str(path)).is_file()
        if not frozen_hash:
            continue                      # 没有基线 ⇒ 无从判"变"，如实放行（不误报）
        if not exists:
            changes.append(_chg("ASSET_FILE", key, "素材文件已不存在",
                                frozen=ref, current={"path": path}))
            continue
        # ① 库列先比（便宜）：素材被**重新导入**过 ⇒ 库列自己就换了
        if row is not None and row.content_hash and row.content_hash != frozen_hash:
            changes.append(_chg("ASSET_FILE", key,
                                "库里的 content_hash 与批准时不一致（素材被重新导入过）",
                                frozen={"content_hash": frozen_hash},
                                current={"content_hash": row.content_hash}))
            continue
        if not verify_files:
            continue                      # 只读展示模式：不读盘
        # ② 再**重新读盘算 sha256**：同名文件被覆盖时库列不会变，只有这一条能抓住
        now_hash = asset_index.compute_content_hash(path)
        if now_hash != frozen_hash:
            changes.append(_chg(
                "ASSET_FILE", key,
                "磁盘上这个文件的 sha256 与批准时不一致（同名文件被覆盖）",
                frozen={"content_hash": frozen_hash, "hash_source": ref.get("hash_source")},
                current={"content_hash": now_hash, "path": str(path)}))
    if frozen.get("assets") is not None:
        checked["ASSET_FILE"] = True

    # ---- 4 任务书：同 brief_key 是否出了新版本（契约 §3「版本改变使未渲染计划待复核」）
    b = frozen.get("brief") or {}
    key, ver = b.get("brief_key"), b.get("brief_version")
    if key and ver is not None:
        newest = (db.query(func.max(ContentBrief.version))
                  .filter(ContentBrief.brief_key == key,
                          ContentBrief.status != "SUPERSEDED").scalar())
        if newest is not None and int(newest) > int(ver):
            changes.append(_chg("BRIEF_VERSION", key,
                                f"同一份任务书已有更新的版本 v{int(newest)} > v{int(ver)}",
                                frozen={"brief_version": int(ver)},
                                current={"brief_version": int(newest)}))
        checked["BRIEF_VERSION"] = True

    # ---- 5 镜头池指纹
    if frozen.get("input_hash"):
        shots = planning.load_candidate_shots(db)
        now = planning.compute_input_version(
            shots, brief_version=f"{plan.brief_id}-v{plan.brief_version}")
        if now != frozen["input_hash"]:
            changes.append(_chg("SHOT_INPUT", plan.id,
                                "镜头池指纹已变（某条镜头的区间/状态/变体被改过）",
                                frozen=frozen["input_hash"], current=now))
        checked["SHOT_INPUT"] = True

    return {"stale": bool(changes), "evaluated": True,
            "verify_files": bool(verify_files), "changes": changes,
            "checked": checked,
            "digest": digest_inputs(frozen),
            "remedy": REMEDY if changes else None}


def _newest_tv_id(db: Session, family_id: str | None) -> str | None:
    if not family_id:
        return None
    row = (db.query(TemplateVersion)
           .filter(TemplateVersion.family_id == family_id)
           .order_by(TemplateVersion.version.desc()).first())
    return None if row is None else row.id


def require_fresh(db: Session, plan: EditPlan, *,
                  verify_files: bool = True) -> dict[str, Any]:
    """给调用方的一句话入口：陈旧就抛，否则把报告还给你。

    ⚠️ ``evaluated=False``（没有快照）**不抛** —— 见模块 docstring 的三态说明。
    """
    report = check_plan_freshness(db, plan, verify_files=verify_files)
    if report["stale"]:
        raise StaleInput(report["changes"])
    return report


__all__ = [
    "CHANGE_KINDS", "CHANGE_LABELS", "REMEDY", "StaleInput",
    "describe_changes", "freeze_inputs", "digest_inputs",
    "check_plan_freshness", "require_fresh",
]
