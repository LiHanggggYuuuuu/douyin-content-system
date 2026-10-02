"""P4 批次 3 单测：模板族 / 版本的**落库语义**。

本文件只验"写库这一层"，不重跑媒体链路 —— 样本是手工构造的，
这样"模板算得对不对"（`test_multimodal_template.py`）与"存得对不对"不会互相掩盖。

四条硬约束逐条钉死（都来自契约 §3/§6 与手册 §8 P4.2）：

1. **族按内容键幂等，名字不是键**：同一个 `(category, mechanism, presentation)`
   改个名字不得长出第二个族；
2. **同 `(family_id, sample_hash)` 幂等**：同一份样本集再算一次不产生 v2；
3. **版本只增不改**：换了样本集产生新版本，旧版原封不动；
4. **`status` 由门槛判定写入，调用方不得自选** —— 这条用一个"谎报 status 的对象"
   来证明：只要实现真从门槛取，它就骗不过去。
"""
from __future__ import annotations

import pytest

from app.services.multimodal import contracts as C, store, template as T

from p22_fixtures import _ensure_schema, db_session  # noqa: F401

#: 先删子表再删父表（SQLite 默认不强制 FK，但顺序保持可读）
P4_TABLES = ("template_versions", "template_families",
             "evidence_items", "breakdown_versions", "reference_videos")

GROUP = dict(category="配饰", mechanism="佩戴体验", presentation="口播+特写")


@pytest.fixture(autouse=True)
def clean_p4_tables():
    from app.database import engine

    def wipe() -> None:
        with engine.begin() as conn:
            for t in P4_TABLES:
                conn.exec_driver_sql(f'DELETE FROM "{t}"')

    wipe()
    yield
    wipe()


# ------------------------------------------------------------------ 样本构造

def _artifact(tmp_path) -> str:
    p = tmp_path / "art.bin"
    if not p.exists():
        p.write_bytes(b"artifact")
    return str(p)


def _sample(sid: str, author: str, tmp_path) -> T.TemplateSample:
    art = _artifact(tmp_path)
    vis = C.Evidence(kind="VISUAL", start_ms=0, end_ms=1000, artifact_id=art,
                     text="银色金属项链特写", producer_version="test",
                     evidence_id=f"{sid}-vis")
    txt = C.Evidence(kind="ONSCREEN_TEXT", start_ms=0, end_ms=1000, artifact_id=art,
                     text="同款链接在评论区 / 视频由AI生成", producer_version="test",
                     evidence_id=f"{sid}-txt")
    spk = C.Evidence(kind="SPOKEN", start_ms=0, end_ms=1000, artifact_id=art,
                     text="链身是 925 纯银", producer_version="test",
                     evidence_id=f"{sid}-spk")
    seg = C.Segment(segment_id=f"{sid}-seg-01", start_ms=0, end_ms=1000,
                    spoken_text=spk.text, onscreen_text=txt.text,
                    visual_description=vis.text, role="HOOK",
                    evidence_ids=(vis.evidence_id, txt.evidence_id, spk.evidence_id))
    return T.TemplateSample(sample_id=sid, author_id=author, breakdown_id=f"bd-{sid}",
                            segments=(seg,), evidence=(vis, txt, spk))


#: T17 规格分布：4 / 3 / 3
TEN_AUTHORS = {"v01": "a", "v02": "a", "v03": "a", "v04": "a",
               "v05": "b", "v06": "b", "v07": "b",
               "v08": "c", "v09": "c", "v10": "c"}


def _draft(tmp_path, sids=("A1",), authors: dict | None = None) -> T.TemplateDraft:
    authors = authors or {}
    samples = [_sample(sid, authors.get(sid, "authorA"), tmp_path) for sid in sids]
    return T.build_draft(group=T.group_key(**GROUP), samples=samples)


def _family(db, name="配饰·佩戴体验·口播+特写"):
    row, created = store.ensure_template_family(
        db, name=name, category=GROUP["category"], mechanism=GROUP["mechanism"],
        presentation=GROUP["presentation"], note="P4 批次 3")
    return row, created


def _count_families(db) -> int:
    from app.models import TemplateFamily
    from sqlalchemy import select
    return len(db.execute(select(TemplateFamily)).scalars().all())


def _count_versions(db) -> int:
    from app.models import TemplateVersion
    from sqlalchemy import select
    return len(db.execute(select(TemplateVersion)).scalars().all())


# ------------------------------------------------------------------ 族

def test_family_is_idempotent_by_content_key_not_name(db_session):
    """同内容键、**不同名字** ⇒ 还是同一个族（手册 §8："模板名不是唯一键"）。"""
    r1, c1 = _family(db_session, name="名字甲")
    r2, c2 = _family(db_session, name="名字乙")
    assert c1 is True and c2 is False
    assert r1.id == r2.id
    assert r2.name == "名字甲", "已存在的族不得被后来的名字改写"
    assert _count_families(db_session) == 1


def test_rename_does_not_create_a_second_family(db_session):
    """改名只有一个落点：族自己那一行。**不产生新族**。"""
    row, _ = _family(db_session)
    store.rename_template_family(db_session, row.id, "配饰·佩戴体验（改）")
    again, created = _family(db_session, name="另一个名字")
    assert created is False and again.id == row.id
    db_session.refresh(again)
    assert again.name == "配饰·佩戴体验（改）"
    assert _count_families(db_session) == 1


# ------------------------------------------------------------------ 版本

def test_same_sample_hash_does_not_create_a_second_version(db_session, tmp_path):
    """同一份样本集再算一次 ⇒ 幂等，不产生 v2（同输入不该长出第二个版本）。"""
    fam, _ = _family(db_session)
    d = _draft(tmp_path, sids=("v01", "v02"))
    row1, created1 = store.save_template_version(db_session, d, family_id=fam.id)
    row2, created2 = store.save_template_version(db_session, d, family_id=fam.id)
    assert created1 is True and created2 is False
    assert row1.id == row2.id and row2.version == 1
    assert _count_versions(db_session) == 1


def test_new_sample_set_creates_next_version_and_keeps_the_old(db_session, tmp_path):
    """T17："改模板产生新版本" —— 换样本集 ⇒ v2；**v1 原封不动**。"""
    fam, _ = _family(db_session)
    d1 = _draft(tmp_path, sids=("v01", "v02"))
    row1, _ = store.save_template_version(db_session, d1, family_id=fam.id)

    d2 = _draft(tmp_path, sids=("v01", "v02", "v03"))
    row2, created = store.save_template_version(db_session, d2, family_id=fam.id)

    assert created is True and row2.version == 2
    assert row2.sample_ids == ["v01", "v02", "v03"]
    db_session.refresh(row1)
    assert row1.version == 1
    assert row1.sample_ids == ["v01", "v02"], "旧版样本集必须留着（旧作品还引用它）"
    assert _count_versions(db_session) == 2


def test_sample_ids_distinguish_versions_not_segment_content(db_session, tmp_path):
    """版本的身份看 `sample_hash`（样本集），不是"这次算出来的特征多不多"。

    同样的两条样本、同样的内容 ⇒ 同 hash ⇒ 不新增版本；
    这就是"重复构建是正常现象、不是新版本"的落库侧证据。
    """
    fam, _ = _family(db_session)
    d1 = _draft(tmp_path, sids=("v01", "v02"))
    d2 = _draft(tmp_path, sids=("v02", "v01"))          # 顺序不同，集合相同
    assert d1.sample_hash == d2.sample_hash
    row1, _ = store.save_template_version(db_session, d1, family_id=fam.id)
    row2, created = store.save_template_version(db_session, d2, family_id=fam.id)
    assert created is False and row2.id == row1.id
    assert _count_versions(db_session) == 1


# ------------------------------------------------------------------ status 来源

class _LyingDraft:
    """一个**谎报 status** 的草案：其他字段都转发给真草案，唯独 `status` 说 CANDIDATE。"""

    def __init__(self, truth: T.TemplateDraft, lie: str = "CANDIDATE"):
        self._truth = truth
        self._lie = lie

    status = property(lambda self: self._lie)          # noqa: A003 —— 故意覆写

    def __getattr__(self, name):
        return getattr(self._truth, name)


def test_status_is_taken_from_the_gate_not_from_the_caller(db_session, tmp_path, caplog):
    """⚠️ 判别力用例：`status` 属性谎报 `CANDIDATE`，落库必须仍是门槛判定的 `OBSERVATION`。

    这条要是写反（实现改成读 `draft.status`），"调用方不得自选 status"
    就只剩注释里的一句话了 —— 一个 duck-typed 对象就能把样本不足的模板标成候选。
    """
    fam, _ = _family(db_session)
    truth = _draft(tmp_path, sids=("v01",))            # 1 条样本 ⇒ 三条门槛全不过
    assert truth.status == "OBSERVATION"

    liar = _LyingDraft(truth, lie="CANDIDATE")
    assert liar.status == "CANDIDATE"                  # 谎话确实生效了…

    row, _ = store.save_template_version(db_session, liar, family_id=fam.id)
    assert row.status == "OBSERVATION", "落库 status 必须来自门槛判定，不是调用方自报"


def test_gate_failure_is_persisted_together_with_its_reasons(db_session, tmp_path):
    """观察版落库时，**没过的原因**要一起存下来（否则只看 status 不知道该补什么）。"""
    fam, _ = _family(db_session)
    d = _draft(tmp_path, sids=("v01",))
    row, _ = store.save_template_version(db_session, d, family_id=fam.id)
    assert row.status == "OBSERVATION"
    assert len(row.limitations) >= 3
    assert row.evidence_summary["unique_videos"] == 1
    assert row.evidence_summary["diversity"]["authors"] == 1
    assert not row.body["required"], "观察版不得带 required 硬要求"


def test_candidate_requires_all_three_gates(db_session, tmp_path):
    """三条门槛全过才允许 CANDIDATE（10 条 / 3 作者 / 单作者 ≤40%）。"""
    fam, _ = _family(db_session)
    d = _draft(tmp_path, sids=tuple(TEN_AUTHORS), authors=TEN_AUTHORS)
    assert d.status == "CANDIDATE"
    row, _ = store.save_template_version(db_session, d, family_id=fam.id)
    assert row.status == "CANDIDATE"
    assert row.evidence_summary["unique_videos"] == 10
    assert row.evidence_summary["diversity"]["distribution"] == {"a": 4, "b": 3, "c": 3}
