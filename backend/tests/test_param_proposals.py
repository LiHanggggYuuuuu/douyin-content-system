"""P9 收尾之三：建议值落库 + 三条加固（第 25 支迁移）。

**为什么这个文件必须存在**：本批改的四件事，三件是"给旧表加一列 + 服务层多写一列"。
那种改动**改回去不会有任何测试变红** —— 除非有人专门钉住它。设计上最容易退化的
不是"写得对不对"，而是"半年后有人顺手把 supersede 逻辑删了，因为它看起来多余"。

四件事与其对应小节：

| 改什么 | 不做的后果 | 本文件 |
|---|---|---|
| ``param_proposals`` 落库 | 建议值只在 `POST /run` 的响应里活一屏，刷新即失 | 1、2、3 |
| 同键只留一条 pending | 同一个模板堆出 N 条"待确认"，界面里选哪条都像是随机的 | 2 |
| 过期由 ``expires_at`` 派生 | 要写 cron 去扫；漏扫一次就永远 pending | 4、5 |
| ``supersedes_id`` | 改主意后两条并存，谁生效只能靠 ``decided_at`` 猜 | 6 |
| 值域校验 | 收得下 -1 和 42，屏幕上看不出这是错的 | 7 |
| ``confirmed_by`` / ``confirmed_at`` | 审计要解 ``last_evidence_ids`` 的 JSON | 8 |

**反向对照**：本文件的断言都配了故障注入（`p9/scripts/p9b5_inject_probe.py`），
把行为改回"不落库 / 不 supersede / 不判过期 / 不校验值域"时，指定的那条必须红。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models import (PARAM_VALUE_RANGES, PROPOSAL_TTL_DAYS, AnalysisRun,
                        ContentActionReceipt, ContentProduct, DecisionParam,
                        ParamProposal)
from app.services import content_actions as CA
from app.services import knowledge as K

from p22_fixtures import _ensure_schema, db_session  # noqa: F401  pytest 夹具需在本模块命名空间


def _now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _tid() -> int:
    """唯一模板 id —— ``db_session`` 不自动清表，避免跨用例同名干扰。"""
    return uuid.uuid4().int % 9_000_000 + 1000


def _settle(db, *, scores: dict[int, float], analysis_id: int | None = None):
    return K.settle_knowledge(
        db, "（P9 收尾之三造数）", [], "中",
        best_template_id=None, template_names={}, template_scores=scores,
        analysis_id=analysis_id, n=40, material_tags={}, gate=5,
        time_stats=[], time_gate=20,
    )


def _product(db, prefix: str = "p") -> ContentProduct:
    pid = str(uuid.uuid4())
    p = ContentProduct(id=pid, name=f"{prefix}-{pid[:8]}")
    db.add(p)
    db.commit()
    return p


def _analysis(db) -> AnalysisRun:
    """一条真实存在的 ``analysis_runs`` 行 —— 回执依据必须指向真行，不能编 id。"""
    a = AnalysisRun(
        id=str(uuid.uuid4()), dataset_hash="0" * 64,
        snapshot_ids=[], dataset=[], window={}, cohort_rule={},
        stats={}, exclusions=[], verdict="NOT_EVALUATED",
        model_status="NOT_EVALUATED", analysis_version="probe/1",
    )
    db.add(a)
    db.commit()
    return a


# ================================================================ 1. 落库
def test_settle_persists_proposals_as_pending(db_session):
    """建议值必须**落库** —— 这是「关掉页面还能回来找」的全部前提。"""
    tid = _tid()
    before = db_session.query(ParamProposal).count()

    out = _settle(db_session, scores={tid: 0.62})

    assert len(out["param_proposals"]) == 1
    after = db_session.query(ParamProposal).count()
    assert after == before + 1, "settle_knowledge 算出了建议值却没落库"

    row = db_session.query(ParamProposal).filter(
        ParamProposal.template_id == tid).one()
    assert row.status == "pending", "落库的建议值状态必须是 pending（不是生效值）"
    assert row.proposed_value == pytest.approx(0.62)
    # 返回值里带上 proposal_id —— 界面"确认这条"要用它
    assert out["param_proposals"][0]["proposal_id"] == row.id
    assert out["param_proposals"][0]["expires_at"] == row.expires_at.isoformat(timespec="seconds")


def test_persisting_proposal_does_not_touch_decision_params(db_session):
    """**落库 ≠ 生效**。L-03 的反向对照：算完建议值后生效参数一行不能动。"""
    tid = _tid()
    _settle(db_session, scores={tid: 0.7})
    hit = [d for d in db_session.query(DecisionParam).all()
           if (d.scope or {}).get("template_id") == tid]
    assert hit == [], "settle_knowledge 落了建议值，却顺手写了生效参数（L-03 违规）"


# ================================================================ 2. supersede
def test_new_proposal_supersedes_old_pending_and_points_back(db_session):
    """同键再来一轮 ⇒ 旧 pending 标 ``superseded`` 并**指回新行**，且只剩一条 pending。"""
    tid = _tid()
    _settle(db_session, scores={tid: 0.40})
    first = db_session.query(ParamProposal).filter(
        ParamProposal.template_id == tid).one()
    first_id = first.id

    _settle(db_session, scores={tid: 0.55})
    rows = (db_session.query(ParamProposal)
            .filter(ParamProposal.template_id == tid)
            .order_by(ParamProposal.created_at).all())

    assert len(rows) == 2, "旧建议被物理删了 —— 审计链断了"
    pending = [r for r in rows if r.status == "pending"]
    assert len(pending) == 1, f"同键有 {len(pending)} 条 pending"
    assert pending[0].proposed_value == pytest.approx(0.55)

    old = db_session.get(ParamProposal, first_id)
    assert old.status == "superseded"
    assert old.superseded_by_id == pending[0].id, "旧建议没有指回新行，链是断的"
    assert old.proposed_value == pytest.approx(0.40), "旧建议的值被改成新值了 —— 那是覆盖不是追加"


def test_one_pending_per_key_is_enforced_by_the_database(db_session):
    """部分唯一索引**真的在库上**：绕过服务层直插第二条 pending 必须被拒。

    这条是"约束存在"的证据。没有它，"同键只留一条"就只是服务层的一句承诺，
    任何直接写库的脚本都能破。
    """
    from sqlalchemy.exc import IntegrityError

    tid = _tid()
    _settle(db_session, scores={tid: 0.5})
    dup = ParamProposal(
        id=str(uuid.uuid4()), param_type="模板分", template_id=tid,
        current_value=None, proposed_value=0.9, sample_count=1, locked=False,
        status="pending", ttl_days=PROPOSAL_TTL_DAYS,
        expires_at=_now_naive() + timedelta(days=7),
    )
    db_session.add(dup)
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


# ================================================================ 3. 过期派生
def test_expiry_is_derived_not_stored(db_session):
    """过期**不写状态**：过了 ``expires_at`` 仍应是 ``pending`` + ``is_expired=True``。

    写成 ``status='expired'`` 就需要一个定时任务去扫；漏扫一次，界面就会说
    "这条建议还能确认"，而它其实已经三周了。
    """
    tid = _tid()
    _settle(db_session, scores={tid: 0.5})
    row = db_session.query(ParamProposal).filter(
        ParamProposal.template_id == tid).one()

    # 不靠"等 7 天"：直接把到期时刻挪到过去。
    row.expires_at = _now_naive() - timedelta(days=1)
    db_session.commit()

    assert row.status == "pending", "过期不该改 status"
    assert row.to_dict()["is_expired"] is True
    # 已确认/已取代的行不谈过期
    row.status = "confirmed"
    assert row.to_dict()["is_expired"] is False


def test_expired_proposal_cannot_be_confirmed(db_session):
    """过期只能重算。允许确认 = 允许用两周前的业务数据替今天的决定签字。"""
    tid = _tid()
    _settle(db_session, scores={tid: 0.5})
    row = db_session.query(ParamProposal).filter(
        ParamProposal.template_id == tid).one()
    row.expires_at = _now_naive() - timedelta(days=1)
    db_session.commit()

    with pytest.raises(K.ParamError) as ei:
        K.apply_param(db_session, param_type="模板分", template_id=tid,
                      value=0.5, operator="张三", proposal_id=row.id)
    assert ei.value.code == "PROPOSAL_EXPIRED"
    # 被拒之后生效参数不能有这一行
    assert [d for d in db_session.query(DecisionParam).all()
            if (d.scope or {}).get("template_id") == tid] == []


# ================================================================ 4. 确认建议
def test_confirming_a_proposal_writes_param_and_closes_the_proposal(db_session):
    tid = _tid()
    _settle(db_session, scores={tid: 0.66})
    row = db_session.query(ParamProposal).filter(
        ParamProposal.template_id == tid).one()

    out = K.apply_param(db_session, param_type="模板分", template_id=tid,
                        value=0.66, operator="店主-李", proposal_id=row.id)

    assert out["proposal_id"] == row.id
    db_session.refresh(row)
    assert row.status == "confirmed"
    assert row.confirmed_by == "店主-李"
    assert row.confirmed_param_id == out["id"], "没记下采纳后写成了哪一行参数"
    dp = db_session.get(DecisionParam, out["id"])
    assert dp.value == pytest.approx(0.66)
    # ⚠️ 这两条是注入 `confirm_skips_confirmed_by` 逼出来的：只断言 proposal 上的
    #    confirmed_by 时，把 `dp.confirmed_by` 那两行删掉**不会红** —— 断言盲区。
    #    新增列的意义就在这儿（审计不用解 JSON），不钉住它就等于没加。
    assert dp.confirmed_by == "店主-李", "DecisionParam.confirmed_by 没落库"
    assert dp.confirmed_at is not None, "DecisionParam.confirmed_at 没落库"


def test_confirming_twice_is_rejected_not_silently_ignored(db_session):
    """同一条建议确认第二次 ⇒ 明确拒绝。静默成功会让店主以为改了两次。"""
    tid = _tid()
    _settle(db_session, scores={tid: 0.5})
    row = db_session.query(ParamProposal).filter(
        ParamProposal.template_id == tid).one()
    K.apply_param(db_session, param_type="模板分", template_id=tid,
                  value=0.5, operator="张三", proposal_id=row.id)

    with pytest.raises(K.ParamError) as ei:
        K.apply_param(db_session, param_type="模板分", template_id=tid,
                      value=0.5, operator="张三", proposal_id=row.id)
    assert ei.value.code == "PROPOSAL_NOT_PENDING"


def test_unknown_proposal_is_404_not_422(db_session):
    with pytest.raises(K.ParamError) as ei:
        K.apply_param(db_session, param_type="模板分", template_id=_tid(),
                      value=0.5, operator="张三",
                      proposal_id=str(uuid.uuid4()))
    assert ei.value.code == "PROPOSAL_NOT_FOUND"


# ================================================================ 5. 值域
@pytest.mark.parametrize("param_type,value,ok", [
    ("模板分", 0.0, True),
    ("模板分", 1.0, True),
    ("模板分", -0.01, False),
    ("模板分", 1.01, False),
    ("素材分", -3, False),
    ("全局", 42, False),
])
def test_value_range_is_enforced(param_type, value, ok, db_session):
    """只拦**明显非法**（负数、分数超过 1）。业务合理性不在这里判。"""
    tid = _tid()
    if ok:
        K.apply_param(db_session, param_type=param_type, template_id=tid,
                      value=value, operator="张三")
    else:
        with pytest.raises(K.ParamError) as ei:
            K.apply_param(db_session, param_type=param_type, template_id=tid,
                          value=value, operator="张三")
        assert ei.value.code == "VALUE_OUT_OF_RANGE"


def test_every_declared_param_type_has_a_declared_range():
    """值域表与类型清单必须同源 —— 加一个类型忘了加范围，会把所有值放过。"""
    from app.models import PARAM_VALUE_RANGES as R
    assert set(R) == {"模板分", "素材分", "全局"}
    for lo, hi in R.values():
        assert lo < hi


# ================================================================ 6. 取代链
def _receipt(db, product_id: str, *, action: str = "RESHOOT",
             reason: str | None = None, supersedes_id: str | None = None,
             analysis: AnalysisRun | None = None):
    """``analysis`` 可传入以复用同一条依据 —— 幂等测试必须让它**两次相同**，
    否则"同一份决定"根本不成立（依据是哈希的一部分）。"""
    a = analysis or _analysis(db)
    return CA.create_receipt(
        db, product_id=product_id, action=action, decided_by="店主-李",
        reason=reason, basis=[f"analysis:{a.id}"],
        supersedes_id=supersedes_id)


def test_supersede_chain_links_receipts_and_keeps_both(db_session):
    p = _product(db_session)
    first, created1 = _receipt(db_session, p.id, reason="第一次决定")
    assert created1

    second, created2 = _receipt(db_session, p.id, action="KEEP_OBSERVING",
                                reason="改主意了", supersedes_id=first.id)
    assert created2
    assert second.supersedes_id == first.id
    # 两条都在 —— 回执只追加，不覆盖
    assert db_session.query(ContentActionReceipt).filter(
        ContentActionReceipt.product_id == p.id).count() == 2


def test_supersede_target_must_exist(db_session):
    p = _product(db_session)
    with pytest.raises(CA.ActionError) as ei:
        _receipt(db_session, p.id, supersedes_id=str(uuid.uuid4()))
    assert ei.value.code == "SUPERSEDE_TARGET_NOT_FOUND"


def test_supersede_cannot_cross_products(db_session):
    p1, p2 = _product(db_session, "a"), _product(db_session, "b")
    first, _ = _receipt(db_session, p1.id, reason="商品 A 的决定")
    with pytest.raises(CA.ActionError) as ei:
        _receipt(db_session, p2.id, reason="想取代别的商品", supersedes_id=first.id)
    assert ei.value.code == "CROSS_PRODUCT_REF"


def test_already_superseded_target_is_rejected(db_session):
    """同一个旧决定被两条"最新"指过 ⇒ 取消取代关系本身。必须拒。"""
    p = _product(db_session)
    a, _ = _receipt(db_session, p.id, reason="A")
    b, _ = _receipt(db_session, p.id, action="KEEP_OBSERVING", reason="B", supersedes_id=a.id)

    with pytest.raises(CA.ActionError) as ei:
        _receipt(db_session, p.id, reason="C 想同时取代 A", supersedes_id=a.id)
    assert ei.value.code == "ALREADY_SUPERSEDED"


def test_supersedes_id_does_not_enter_the_idempotency_hash(db_session):
    """同一份决定 + 不同取代目标 ⇒ 仍是**同一份决定**（返回原回执，不刷第二行）。

    如果 ``supersedes_id`` 进哈希，同一份决定会因为"这次想取代谁"变成两条 ——
    「重复提交返回原回执」就在这条路径上失效了。
    """
    p = _product(db_session)
    an = _analysis(db_session)          # 同一个依据 ⇒ "同一份决定"才成立
    a, _ = _receipt(db_session, p.id, reason="A", analysis=an)
    b, _ = _receipt(db_session, p.id, action="KEEP_OBSERVING", reason="B",
                    supersedes_id=a.id, analysis=an)

    same, created = _receipt(db_session, p.id, action="KEEP_OBSERVING",
                             reason="B", supersedes_id=b.id, analysis=an)
    assert created is False
    assert same.id == b.id
    assert same.receipt_hash == b.receipt_hash


# ================================================================ 7. 结构保证
def test_proposal_table_cannot_express_being_applied():
    """「建议不是生效值」靠**表达不出来**保证：表里没有 applied / status=生效 这类列。

    与 P8 ``content_evidence`` 故意不带 ``video_count`` 同一条思路 ——
    不违反的最可靠方式是没有那个字段可填。
    """
    cols = {c.name for c in ParamProposal.__table__.columns}
    for forbidden in ("applied", "is_effective", "score_delta", "effective_value"):
        assert forbidden not in cols, (
            f"param_proposals 出现了 {forbidden} —— 它不该能表达「已生效」")
    # status 的封闭集合里也没有"已生效"
    from app.models import PROPOSAL_STATUSES
    assert set(PROPOSAL_STATUSES) == {"pending", "confirmed", "superseded"}
    assert "expired" not in PROPOSAL_STATUSES, "过期是派生的，不该是状态（见 test_expiry_is_derived_not_stored）"


def test_confirmed_columns_are_nullable_without_defaults():
    """存量参数**从来没人确认过**，给默认值等于替历史补签字。"""
    for name in ("confirmed_by", "confirmed_at"):
        col = DecisionParam.__table__.columns[name]
        assert col.nullable is True, f"{name} 必须可空"
        assert col.default is None, f"{name} 不能有默认值（会替历史补签字）"


def test_list_proposals_does_not_hide_expired(db_session):
    """过期建议照样列出，只标 ``is_expired`` —— 隐藏会让人以为"没有建议"。"""
    tid = _tid()
    _settle(db_session, scores={tid: 0.5})
    row = db_session.query(ParamProposal).filter(
        ParamProposal.template_id == tid).one()
    row.expires_at = _now_naive() - timedelta(days=3)
    db_session.commit()

    items = K.list_proposals(db_session, status="pending",
                             limit=200)
    hit = [i for i in items if i["id"] == row.id]
    assert hit, "过期建议被隐藏了 —— 店主会以为没有建议"
    assert hit[0]["is_expired"] is True
