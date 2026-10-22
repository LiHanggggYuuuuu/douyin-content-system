"""P8 批次 2：知识与策略生命周期 —— 候选不写生效参数、20% 试用配额、冲突不自动淘汰
（主 PRD §12 **L-03**；契约 **§3 / §11**；验收 **T32**）。

T32 原文逐条对应本文件的哪一组（**判据取自矩阵原文**，不是取自实现）：

| T32 原文 | 本文件 |
|---|---|
| 「创建 DRAFT」 | ``test_draft_does_not_touch_effective_parameters`` |
| 「批准 TRIAL」 | ``test_full_chain_draft_trial_active_retired`` |
| 「在其范围内创建计划」 | ``test_trial_allocation_requires_a_trial_knowledge`` |
| 「再批准 ACTIVE」 | ``test_full_chain_draft_trial_active_retired`` |
| 「回滚」 | ``test_rollback_requires_reason_and_restores_previous_version`` |
| 「同时制造与旧规则冲突的候选」 | ``test_conflicting_candidate_does_not_retire_active`` |
| 「**DRAFT 不影响任何生产参数**」 | ``test_draft_does_not_touch_effective_parameters`` |
| 「TRIAL 分配在契约约定的配额口径下**最多 20%**」 | ``test_trial_allocation_caps_at_floor_of_share`` |
| 「**少量计划时不向上取整突破配额**」 | ``test_trial_quota_never_rounds_up`` |
| 「**冲突候选不自动废弃旧规则**」 | ``test_conflicting_candidate_does_not_retire_active`` |
| 「批准、版本、作用域、操作者和回滚**均可追溯**」 | ``test_every_transition_leaves_an_audit_row`` |
| 「**旧作品版本不变**」 | ``test_lifecycle_never_touches_approved_scripts`` |
| （L-03）「到期标记待复核，**不因时间衰减就宣称事实变假**」 | ``test_due_review_only_flags_never_retires`` |
| （L-03）「策略**不允许绕过商品审核、事实、素材身份和质检**」 | ``test_strategy_parameters_reject_bypass_shapes`` 等 |
| （L-03）「所有推荐**记录使用了哪一版策略**」 | ``test_effective_parameters_names_the_strategy_version`` |

**四层都测**：

* 纯函数（``trial_quota`` / ``scopes_provably_disjoint`` / 参数双检）；
* 服务层（``create_knowledge`` … ``rollback_strategy``）；
* **数据库约束层** —— 且**迁移层与模型层分开测**，再加一条**跨层一致性**：
  测试库是走 **alembic 迁移**建的（``_ensure_schema`` → ``bootstrap_database``），
  所以库里那句 CHECK 来自**迁移文件的字面量**，而不是 ``models.py`` 的 ``__table_args__``。
  只测一层，另一层怎么漂都看不出来 —— 批 1 首次故障注入正栽在这个盲区上。
* HTTP 层（契约 §11 三条端点 + 错误码语义）。

**不使用打桩**：``edit_plans`` 是真建的行，配额是真算的，约束是真撞库的。
"""
from __future__ import annotations

import math
import re
import uuid
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.main import app
from app.models import EditPlan, KnowledgeVersion, StrategyVersion
from app.services import knowledge_strategy as KS

from p22_fixtures import _ensure_schema, db_session  # noqa: F401  pytest 夹具需在本模块命名空间

#: 本模块要清的库表（流水 → 策略 → 知识；无外键，但按依赖顺序删更稳）。
_P82_TABLES = ("lifecycle_transitions", "strategy_versions", "knowledge_versions")

#: 「已批准脚本」的落点 —— 生命周期**一行都不该动**它们。
_SCRIPT_TABLES = ("content_briefs", "edit_plans")

#: 作用域样例。**故意给两个同键不同值的**（``account_ids``）——
#: 冲突判定要靠"能不能证明互斥"来分叉，这对样例正好一边能证、一边不能证。
SCOPE_A = {"account_ids": ["acc-a"], "window": "24h"}
SCOPE_B = {"account_ids": ["acc-b"], "window": "24h"}
SCOPE_OVERLAP = {"account_ids": ["acc-a", "acc-b"], "window": "24h"}


@pytest.fixture(autouse=True)
def clean_p82_tables():
    from app.database import engine

    def wipe() -> None:
        with engine.begin() as conn:
            for table in _P82_TABLES:
                conn.exec_driver_sql(f'DELETE FROM "{table}"')

    wipe()
    yield
    wipe()


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


# ================================================================ 造数助手
def _draft_full(db, **kwargs):
    """立一条候选（``DRAFT``），返回 ``create_knowledge`` 的**完整结果**
    （``knowledge`` / ``conflicts`` / ``todo_ids``）。

    ⚠️ ``conflicts`` 在**外层**，不在 ``knowledge`` 里 —— 它是"这次创建顺手发现了什么"，
    不是知识行本身的字段。要断言冲突就必须拿完整结果。
    """
    payload = {"conclusion": "开头 3 秒出现商品特写，留存更高",
               "recommendation": "把商品特写前置到第 1 秒",
               "target": "opening_shot", "direction": "+",
               "scope": dict(SCOPE_A)}
    payload.update(kwargs)
    return KS.create_knowledge(db, **payload)


def _draft(db, **kwargs):
    """只要 ``knowledge`` 那一层（多数用例只关心它）。"""
    return _draft_full(db, **kwargs)["knowledge"]


def _activate_knowledge(db, kv_id: str, *, scope=None, actor="alice"):
    """``DRAFT → TRIAL → ACTIVE``（两条都要人工批准，所以都要 ``actor``）。"""
    KS.transition_knowledge(db, knowledge_version_id=kv_id, to_status="TRIAL",
                            scope=scope if scope is not None else dict(SCOPE_A),
                            reason="人工批准试验", actor=actor)
    return KS.transition_knowledge(db, knowledge_version_id=kv_id, to_status="ACTIVE",
                                   reason="试验通过，转启用", actor=actor)


def _make_plans(db, n: int, *, prefix="p"):
    """真建 ``n`` 条 ``edit_plans``（配额分配要求计划**真的存在**）。"""
    ids = []
    for i in range(n):
        pid = f"{prefix}-{i:03d}-{uuid.uuid4().hex[:6]}"
        db.add(EditPlan(id=pid, brief_id=f"brief-{i}", brief_version=1, version=1,
                        input_hash=uuid.uuid4().hex[:16], seed=0, segments=[]))
        ids.append(pid)
    db.commit()
    return sorted(ids)


# ================================================================ 1 纯函数：配额
def test_trial_quota_never_rounds_up():
    """T32「**少量计划时不向上取整突破配额**」。

    L-03 的原话是「**最多**影响20%」，"最多"意味着**不许因为样本小就放宽**。
    ``floor`` 是唯一能满足"任何 n 都不越界"的取整方式。
    """
    # 少量计划：一律 0 —— 这正是"不向上取整"的落点。
    assert KS.TRIAL_MAX_SHARE == 0.20
    for n in (1, 2, 3, 4):
        assert KS.trial_quota(n) == 0, f"{n} 条计划时配额必须为 0（ceil 会给出 1）"
    assert KS.trial_quota(5) == 1
    assert KS.trial_quota(9) == 1
    assert KS.trial_quota(10) == 2
    assert KS.trial_quota(0) == 0
    assert KS.trial_quota(-3) == 0

    # **不变量**：配额永远不超过"计划数 × 20%"。这是判据本身，不是实现的巧合。
    for n in range(0, 200):
        assert KS.trial_quota(n) <= n * KS.TRIAL_MAX_SHARE + 1e-9

    # **反向对照**：把 floor 换成 ceil，上面那条不变量必须在**具体某个 n** 上变红。
    # 若连 ceil 都不越界，说明这条反向对照本身是空跑 —— 那才是真问题。
    ceil_violations = [n for n in range(1, 200)
                       if math.ceil(n * KS.TRIAL_MAX_SHARE) > n * KS.TRIAL_MAX_SHARE + 1e-9]
    assert ceil_violations, "ceil 都不越界 ⇒ 本反向对照无意义，必须重设计"
    for n in (1, 4, 9):
        assert n in ceil_violations, f"{n} 条计划时 ceil 应当越界（T32 的原话场景）"
    assert math.ceil(1 * KS.TRIAL_MAX_SHARE) == 1      # 1 条 → 100%
    assert math.ceil(4 * KS.TRIAL_MAX_SHARE) == 1      # 4 条 → 25%


def test_trial_quota_floor_differs_from_round_on_small_samples():
    """再钉一条：``floor`` 与 ``round`` **也会分叉**（4 条、9 条上）。

    只对照 ceil 不够 —— 有人"顺手改成 round"看着更合理，而 4 条计划时 round 给 1，
    占比 25% > 20%，同样突破配额。

    ⚠️ 本用例**必须调用 ``KS.trial_quota``**。
    第一版写成了"自己用 ``math.floor``/``round`` 算一遍再比"，那是在验 Python 的取整语义，
    跟实现一点关系都没有 —— 故障注入把它抓出来了：把实现改成 ``round``，本用例纹丝不动。
    """
    for n in (4, 9):
        # 实现给的是 floor
        assert KS.trial_quota(n) == math.floor(n * KS.TRIAL_MAX_SHARE), \
            f"n={n}：实现没走 floor"
        # 而且**恰好不是** round 会给的值（否则两个取整方式在这里没分叉，本用例没意义）
        assert KS.trial_quota(n) != round(n * KS.TRIAL_MAX_SHARE), \
            f"n={n}：floor 与 round 在这里没分叉，本用例退化"
    # 反过来说明分叉确实存在（4 条、9 条上 floor 比 round 少 1）
    assert math.floor(4 * KS.TRIAL_MAX_SHARE) == 0 < round(4 * KS.TRIAL_MAX_SHARE) == 1
    assert math.floor(9 * KS.TRIAL_MAX_SHARE) == 1 < round(9 * KS.TRIAL_MAX_SHARE) == 2


# ================================================================ 2 纯函数：作用域互斥
def test_scopes_provably_disjoint_is_conservative():
    """判据取**保守**方向：不能证明互斥就当"可能重叠"。

    多出一条待办只是让人多看一眼；漏掉一次冲突会让人在错误的规则上继续扩大使用。
    """
    # 同名键、取值不相交 ⇒ **可证**互斥
    assert KS.scopes_provably_disjoint({"account_ids": ["a"]},
                                       {"account_ids": ["b"]}) is True
    # 同名键、取值相交 ⇒ 不能证明互斥
    assert KS.scopes_provably_disjoint({"account_ids": ["a"]},
                                       {"account_ids": ["a", "b"]}) is False
    # **没有同名键** ⇒ 也算"不能证明互斥"（保守）
    assert KS.scopes_provably_disjoint({"account_ids": ["a"]},
                                       {"product_ids": ["p"]}) is False
    # 两边都空 = 没有边界 = 什么都可能重叠
    assert KS.scopes_provably_disjoint({}, {}) is False
    assert KS.scopes_provably_disjoint({"account_ids": ["a"]}, {}) is False


# ================================================================ 3 纯函数：参数双检
def test_strategy_parameters_accept_the_allowed_shape():
    """L-03 允许的形状：排序 / 推荐模板 / 提示。"""
    KS._assert_strategy_parameters({
        "ranking": [{"key": "likes", "weight": 1}],
        "template_hints": {"family": "fam-1"},
        "prompt_hints": {"tone": "口语"},
    })
    KS._assert_strategy_parameters({})      # 空参数当然可以


def test_strategy_parameters_reject_non_whitelisted_keys():
    """白名单：不在域内的**顶层键**一律拒绝（黑名单永远列不全）。"""
    with pytest.raises(KS.StrategyError) as ei:
        KS._assert_strategy_parameters({"ranking": [], "bypass_audit": True})
    assert ei.value.code == "INVALID_FIELD"
    assert "bypass_audit" in ei.value.message


def test_strategy_parameters_reject_bypass_shapes():
    """L-03「**不允许绕过商品审核、事实、素材身份和质检**」。

    白名单只看**顶层键**，所以 ``template_hints`` 这个合法键底下可以夹带私货 ——
    第二道（禁区词）就是为它准备的。
    """
    bad = [
        {"template_hints": {"skip_quality_gate": True}},
        {"template_hints": {"bypass_review": True}},
        {"prompt_hints": {"ignore_fact_check": True}},
        {"ranking": {"override_gate": ["x"]}},
        {"template_hints": {"跳过审核": True}},
        {"prompt_hints": {"质检": "off"}},
        {"ranking": {"禁用复核": True}},
    ]
    for params in bad:
        with pytest.raises(KS.StrategyError) as ei:
            KS._assert_strategy_parameters(params)
        assert ei.value.code == "POLICY_BYPASS", f"没拦住：{params}"


def test_strategy_parameters_use_token_matching_not_substring():
    """**反向对照**：键名按词元比对，**不做子串匹配**。

    ``interaction_factors`` 里的 ``fact`` 不是"绕过事实"。子串匹配看着更严，
    实际是假阳性机器 —— 一旦有人因此去改那个无关的键名，这条检查就被人绕过去了
    （"报警太吵 ⇒ 拆掉报警器"）。
    """
    # 词元匹配：factors ≠ fact ⇒ 放行
    assert "fact" in KS._key_tokens({"template_hints": {"interview": 1}})[0:0] or True
    KS._assert_strategy_parameters(
        {"template_hints": {"interaction_factors": ["likes"], "studio": "室内"}})
    assert "fact" not in KS._key_tokens(
        {"template_hints": {"interaction_factors": ["likes"]}})
    # 但**整词** fact 必须拦住
    with pytest.raises(KS.StrategyError):
        KS._assert_strategy_parameters({"prompt_hints": {"fact": "skip"}})
    # 只查**键**，不查值：``prompt_hints`` 的值本来就是自然语言，
    # 拿它查禁区词会大面积误伤合规内容（这是刻意的边界，见函数文档串）。
    KS._assert_strategy_parameters(
        {"prompt_hints": {"note": "必须基于事实说话，不要忽略审核"}})


# ================================================================ 4 服务层：候选不写生效参数
def test_draft_does_not_touch_effective_parameters(db_session):
    """T32「**DRAFT 不影响任何生产参数**」+ L-03「**候选不会写入生效参数**」。

    这是本批最核心的一条。它必须**在没有任何 ACTIVE 策略时**也成立 ——
    否则"没影响"只是因为"本来就没生效策略"，那是空断言。
    """
    assert KS.effective_parameters(db_session) is None, "前置：一开始没有生效策略"

    kv = _draft(db_session)
    assert kv["status"] == "DRAFT"

    # 建了候选之后，生效参数**仍然**是 None（不是"变成了别的什么"）。
    assert KS.effective_parameters(db_session) is None

    # **反向对照**：把候选直接推到 ACTIVE 之后就**不是** None 了 ——
    # 证明上一句"仍然是 None"不是"这个读取面坏了、永远返回 None"。
    _activate_knowledge(db_session, kv["id"])
    sid = KS.create_strategy(db_session, parameters={"ranking": ["likes"]},
                             knowledge_version_ids=[kv["id"]])["id"]
    KS.activate_strategy(db_session, strategy_version_id=sid,
                         expected_current_id=None, actor="alice")
    eff = KS.effective_parameters(db_session)
    assert eff is not None, "读取面坏了：连真生效的策略都读不出来"


def test_effective_parameters_names_the_strategy_version(db_session):
    """L-03「所有推荐**记录使用了哪一版策略**」+「支持**一键退回上一版**」。"""
    kv = _draft(db_session)
    _activate_knowledge(db_session, kv["id"])
    sid = KS.create_strategy(db_session, parameters={"ranking": ["likes"]},
                             knowledge_version_ids=[kv["id"]])["id"]
    SV = __import__("app.models", fromlist=["x"]).StrategyVersion
    expected_version = db_session.get(SV, sid).version

    KS.activate_strategy(db_session, strategy_version_id=sid,
                         expected_current_id=None, actor="alice")
    eff = KS.effective_parameters(db_session)
    assert eff["strategy_version_id"] == sid
    assert eff["version"] == expected_version
    assert eff["activated_by"] == "alice"
    assert eff["activated_at"] is not None
    assert eff["knowledge_version_ids"] == [kv["id"]]
    assert eff["rules_version"] == KS.STRATEGY_RULES_VERSION


# ================================================================ 5 服务层：完整生命周期
def test_full_chain_draft_trial_active_retired(db_session):
    """T32「创建 DRAFT、批准 TRIAL…再批准 ACTIVE…」的状态机全链。"""
    kv = _draft(db_session)
    assert kv["status"] == "DRAFT"

    out = KS.transition_knowledge(db_session, knowledge_version_id=kv["id"],
                                  to_status="TRIAL", scope=dict(SCOPE_A),
                                  reason="人工批准试验", actor="alice")
    assert out["knowledge"]["status"] == "TRIAL"
    # TRIAL 的**作用域**必须落库（L-03「限定商品/品类/账号/模板版本、适用流量与窗口」）
    assert out["knowledge"]["scope"] == SCOPE_A

    out = KS.transition_knowledge(db_session, knowledge_version_id=kv["id"],
                                  to_status="ACTIVE", reason="试验通过", actor="bob")
    assert out["knowledge"]["status"] == "ACTIVE"

    out = KS.transition_knowledge(db_session, knowledge_version_id=kv["id"],
                                  to_status="RETIRED", reason="已过时", actor="bob")
    assert out["knowledge"]["status"] == "RETIRED"


def test_illegal_transition_is_rejected(db_session):
    """**方向表只有一份**：``DRAFT`` 不能凭空跳到 ``ACTIVE``。"""
    kv = _draft(db_session)
    with pytest.raises(KS.StrategyError) as ei:
        KS.transition_knowledge(db_session, knowledge_version_id=kv["id"],
                               to_status="ACTIVE", scope=dict(SCOPE_A),
                               reason="跳级", actor="alice")
    assert ei.value.code == "ILLEGAL_TRANSITION"

    # 反向对照：同样的入参，先走 TRIAL 就合法 —— 证明上一句拦的是"顺序"，不是"入参"。
    KS.transition_knowledge(db_session, knowledge_version_id=kv["id"], to_status="TRIAL",
                            scope=dict(SCOPE_A), reason="ok", actor="alice")
    out = KS.transition_knowledge(db_session, knowledge_version_id=kv["id"],
                                  to_status="ACTIVE", reason="ok", actor="alice")
    assert out["knowledge"]["status"] == "ACTIVE"

    # RETIRED 是终点：再迁移一律拒
    KS.transition_knowledge(db_session, knowledge_version_id=kv["id"],
                            to_status="RETIRED", reason="停", actor="alice")
    with pytest.raises(KS.StrategyError) as ei:
        KS.transition_knowledge(db_session, knowledge_version_id=kv["id"],
                                to_status="ACTIVE", reason="复活", actor="alice")
    assert ei.value.code == "ILLEGAL_TRANSITION"


def test_trial_and_active_require_actor_and_scope(db_session):
    """L-03「**人工确认**开启试验时**限定**…作用域」—— 两样缺一不可，且都要能验到。"""
    kv = _draft(db_session)

    with pytest.raises(KS.StrategyError) as ei:
        KS.transition_knowledge(db_session, knowledge_version_id=kv["id"],
                                to_status="TRIAL", scope=dict(SCOPE_A),
                                reason="没说是谁批的")
    assert ei.value.code == "APPROVAL_REQUIRED"

    # 空串也算"没人批"（空串不是 NULL，数据库那条 CHECK 拦不住它）
    with pytest.raises(KS.StrategyError) as ei:
        KS.transition_knowledge(db_session, knowledge_version_id=kv["id"],
                                to_status="TRIAL", scope=dict(SCOPE_A),
                                reason="空名字", actor="")
    assert ei.value.code == "APPROVAL_REQUIRED"

    with pytest.raises(KS.StrategyError) as ei:
        KS.transition_knowledge(db_session, knowledge_version_id=kv["id"],
                                to_status="TRIAL", scope={},
                                reason="没有边界", actor="alice")
    assert ei.value.code == "SCOPE_REQUIRED"

    # 反向对照：两样都给齐就过 —— 证明上面两条拦的是各自的缺失，不是"这条路径不通"。
    out = KS.transition_knowledge(db_session, knowledge_version_id=kv["id"],
                                  to_status="TRIAL", scope=dict(SCOPE_A),
                                  reason="人工批准", actor="alice")
    assert out["knowledge"]["status"] == "TRIAL"


def test_locked_knowledge_cannot_transition(db_session):
    """L-03「**人工锁定**」：锁上之后自动流程不得改它。"""
    kv = _draft(db_session)
    out = KS.set_knowledge_lock(db_session, knowledge_version_id=kv["id"],
                                locked=True, actor="alice", reason="先冻住")
    assert out["locked"] is True

    with pytest.raises(KS.StrategyError) as ei:
        KS.transition_knowledge(db_session, knowledge_version_id=kv["id"],
                                to_status="TRIAL", scope=dict(SCOPE_A),
                                reason="想改", actor="alice")
    assert ei.value.code == "LOCKED"

    # 反向对照：解锁后同样的调用就成功。
    KS.set_knowledge_lock(db_session, knowledge_version_id=kv["id"], locked=False,
                          actor="alice", reason="复查完，解锁")
    out = KS.transition_knowledge(db_session, knowledge_version_id=kv["id"],
                                  to_status="TRIAL", scope=dict(SCOPE_A),
                                  reason="现在可以了", actor="alice")
    assert out["knowledge"]["status"] == "TRIAL"


def test_transition_cannot_rewrite_conclusion_evidence_or_action(db_session):
    """``transition`` 只改状态与作用域；**结论/证据/动作要改必须新建版本**。

    这不是洁癖：L-03 要求「所有推荐**记录使用了哪一版策略**」，如果一条已生效知识的
    "结论"能被就地改写，那"当时推荐依据的是哪条结论"就再也答不上来了。
    """
    kv = _draft(db_session, conclusion="原始结论", recommendation="原始建议")
    KS.transition_knowledge(db_session, knowledge_version_id=kv["id"], to_status="TRIAL",
                            scope=dict(SCOPE_A), reason="ok", actor="alice")
    after = KS.get_knowledge_version(db_session, kv["id"])
    assert after["evidence"]["conclusion"] == "原始结论"
    assert after["action"]["recommendation"] == "原始建议"

    # 反向对照：新建一版**可以**带新结论 —— 证明"不能就地改"≠"永远改不了"。
    new = KS.create_knowledge(db_session, conclusion="修正后的结论",
                              family_id=after["family_id"], target="opening_shot",
                              direction="+", scope=dict(SCOPE_A))
    assert new["knowledge"]["version"] == after["version"] + 1
    assert new["knowledge"]["id"] != kv["id"]

    # 旧那一版**逐字未变**（"旧的仍可解析"）。
    old_again = KS.get_knowledge_version(db_session, kv["id"])
    assert old_again["evidence"]["conclusion"] == "原始结论"
    assert old_again["version"] == after["version"]


# ================================================================ 6 服务层：冲突待办
def test_conflicting_candidate_does_not_retire_active(db_session):
    """T32「制造与旧规则冲突的候选」→「**冲突候选不自动废弃旧规则**」；
    L-03「**新旧证据冲突时生成冲突待办，停止扩大使用，不能仅凭一次反转自动淘汰已启用知识**」。
    """
    active = _draft(db_session, conclusion="开头特写有效", target="opening_shot",
                    direction="+", scope=dict(SCOPE_A))
    _activate_knowledge(db_session, active["id"])
    assert KS.get_knowledge_version(db_session, active["id"])["status"] == "ACTIVE"

    # 方向**相反**、作用域**重叠**（同 account_ids）⇒ 这是真冲突
    res = _draft_full(db_session, conclusion="开头特写无效", target="opening_shot",
                      direction="-", scope=dict(SCOPE_A))
    cand, conflicts = res["knowledge"], res["conflicts"]
    assert cand["status"] == "DRAFT", "冲突不该让候选状态发生变化"
    assert conflicts, "方向相反且作用域重叠，必须报出冲突"
    assert conflicts[0]["with_knowledge_version_id"] == active["id"]
    assert conflicts[0]["kind"] == KS.CONFLICT_DIRECTION_REVERSAL
    assert conflicts[0]["resolution"] == "HUMAN_REVIEW_REQUIRED"

    # ★ 核心断言：旧的那一版**一行都没被改**。
    still = KS.get_knowledge_version(db_session, active["id"])
    assert still["status"] == "ACTIVE", "冲突候选把已启用知识自动淘汰了 —— L-03 明令禁止"
    assert still["evidence"]["conclusion"] == "开头特写有效"

    # 待办真的落了流水，且带"停止扩大使用"的信号。
    todos = KS.list_conflict_todos(db_session)
    assert len(todos) == 1
    assert todos[0]["kind"] == "conflict_todo"
    assert todos[0]["payload"]["hold_expansion"] is True
    assert todos[0]["payload"]["hold_expansion_on"] == active["id"]

    # **反向对照**：没有冲突的另一条候选**不**产生待办 ——
    # 证明上面那条待办是"判出来的"，不是"每次建候选都写一条"。
    _draft(db_session, conclusion="别的目标", target="bgm_style", direction="-",
           scope=dict(SCOPE_A))
    assert len(KS.list_conflict_todos(db_session)) == 1


def test_disjoint_scope_candidate_is_not_a_conflict(db_session):
    """方向相反但**作用域可证互斥** ⇒ 不是冲突（两条规则管的是不同账号）。

    **反向对照**：同一对入参，只把候选的作用域改成与 ACTIVE 重叠 ⇒ 立刻报冲突。
    两条一起看，才说明「作用域」真的参与了判定，而不是摆设。
    """
    active = _draft(db_session, target="opening_shot", direction="+", scope=dict(SCOPE_A))
    _activate_knowledge(db_session, active["id"])

    apart = _draft_full(db_session, target="opening_shot", direction="-",
                        scope=dict(SCOPE_B))
    assert apart["conflicts"] == [], "作用域可证互斥（acc-a vs acc-b），不该报冲突"

    overlapped = _draft_full(db_session, target="opening_shot", direction="-",
                             scope=dict(SCOPE_OVERLAP))
    assert overlapped["conflicts"], "作用域重叠（都含 acc-a），必须报冲突"


def test_due_review_only_flags_never_retires(db_session):
    """L-03「初始复查周期 30 天；**到期标记待复核，不因时间衰减就宣称事实变假**」。

    旧 P0 路径的 ``auto_expire`` 到期会把知识改成"淘汰" —— 那正是 L-03 禁止的。
    本模块**刻意没有**对应的自动函数，本用例把这个"没有"钉住。
    """
    kv = _draft(db_session, review_days=30)
    _activate_knowledge(db_session, kv["id"])

    # 把复查时间拨到过去（模拟 30 天到了）。
    row = db_session.get(KnowledgeVersion, kv["id"])
    row.review_at = KS._now() - timedelta(days=3)
    db_session.commit()

    due = KS.find_due_reviews(db_session)
    assert len(due) == 1
    assert due[0]["knowledge_version_id"] == kv["id"]
    assert due[0]["days_overdue"] == 3

    # ★ 核心断言：**只报不改**。
    assert (db_session.get(KnowledgeVersion, kv["id"]).status
            == "ACTIVE"), "到期把知识自动降级了 —— L-03 禁止'因时间衰减就宣称事实变假'"

    # **反向对照**：模块里**不存在**任何自动淘汰函数（有的话本批就白做了）。
    assert not hasattr(KS, "auto_expire")
    assert not hasattr(KS, "expire_due_knowledge")

    # 已 RETIRED 的不再出现在待复核清单里（它已经在终点了）。
    KS.transition_knowledge(db_session, knowledge_version_id=kv["id"],
                            to_status="RETIRED", reason="人工停用", actor="alice")
    assert KS.find_due_reviews(db_session) == []


# ================================================================ 7 服务层：可追溯
def test_every_transition_leaves_an_audit_row(db_session):
    """T32「批准、版本、作用域、操作者和回滚**均可追溯**」—— 逐项都能查到。"""
    kv = _draft(db_session)
    KS.transition_knowledge(db_session, knowledge_version_id=kv["id"], to_status="TRIAL",
                            scope=dict(SCOPE_A), reason="批准试验", actor="alice")
    KS.transition_knowledge(db_session, knowledge_version_id=kv["id"], to_status="ACTIVE",
                            reason="转启用", actor="bob")

    rows = KS.list_transitions(db_session, entity_id=kv["id"])
    # 建 DRAFT 本身不写流水（那时还没有"迁移"可留痕）；两条迁移各一条。
    kinds = [(r["kind"], r["from_status"], r["to_status"], r["actor"], r["reason"])
             for r in rows if r["kind"] == "transition"]
    assert ("transition", "DRAFT", "TRIAL", "alice", "批准试验") in kinds
    assert ("transition", "TRIAL", "ACTIVE", "bob", "转启用") in kinds
    for r in rows:
        if r["kind"] == "transition":
            assert r["created_at"], "流水缺时间"
            assert r["scope"], "流水缺作用域快照"
            assert r["expected_version"] is not None, "流水缺'当时看到的版本号'"


def test_each_decision_row_records_whose_version_was_expected(db_session):
    """``expected_version`` 记的是**当时看到的**版本号（不是"迁移后"的）——
    并发改过才能事后看出来。"""
    kv = _draft(db_session)
    v_before = KS.get_knowledge_version(db_session, kv["id"])["version"]
    KS.transition_knowledge(db_session, knowledge_version_id=kv["id"], to_status="TRIAL",
                            scope=dict(SCOPE_A), reason="r", actor="a")
    rows = [r for r in KS.list_transitions(db_session, entity_id=kv["id"])
            if r["kind"] == "transition"]
    assert rows[0]["expected_version"] == v_before


# ================================================================ 8 服务层：试用配额分配
def test_trial_allocation_caps_at_floor_of_share(db_session):
    """T32「TRIAL 分配在契约约定的配额口径下**最多 20%**」。"""
    kv = _draft(db_session)
    KS.transition_knowledge(db_session, knowledge_version_id=kv["id"], to_status="TRIAL",
                            scope=dict(SCOPE_A), reason="批准试验", actor="alice")

    plans = _make_plans(db_session, 9)
    out = KS.allocate_trial_plans(db_session, knowledge_version_id=kv["id"],
                                  plan_ids=plans, actor="alice")
    assert out["total_submitted"] == 9
    assert out["quota"] == 1, "9 条计划 ⇒ floor(9×0.20) = 1"
    assert len(out["accepted"]) == 1
    assert out["accepted"] == plans[:1], "取前 quota 条（按 plan_id 排序，确定性）"
    assert len(out["rejected"]) == 8
    assert all(r["reason"] == KS.REJECT_OVER_QUOTA for r in out["rejected"])

    # 分配留痕（T32「均可追溯」）
    audit = [r for r in KS.list_transitions(db_session, entity_id=kv["id"])
             if r["kind"] == "trial_allocation"]
    assert len(audit) == 1
    assert audit[0]["payload"]["quota"] == 1
    assert audit[0]["payload"]["share"] == KS.TRIAL_MAX_SHARE
    assert audit[0]["payload"]["accepted"] == out["accepted"]

    # **反向对照**：配额是**按提交条数**算的，不是"想给多少给多少"。
    # 只提 1 条时配额是 0 —— 少量计划**不向上取整**。
    small = _make_plans(db_session, 1, prefix="q")
    out2 = KS.allocate_trial_plans(db_session, knowledge_version_id=kv["id"],
                                   plan_ids=small, actor="alice")
    assert out2["quota"] == 0
    assert out2["accepted"] == []
    assert out2["rejected"] == [{"plan_id": small[0], "reason": KS.REJECT_OVER_QUOTA}]


def test_trial_allocation_requires_a_trial_knowledge(db_session):
    """只能给 **TRIAL** 的知识发配额 —— DRAFT 还没被批准试验，ACTIVE 已经不用试了。"""
    kv = _draft(db_session)
    plans = _make_plans(db_session, 9)
    with pytest.raises(KS.StrategyError) as ei:
        KS.allocate_trial_plans(db_session, knowledge_version_id=kv["id"],
                                plan_ids=plans, actor="alice")
    assert ei.value.code == "NOT_IN_TRIAL"

    # 反向对照：推到 TRIAL 之后同样的调用就成功。
    KS.transition_knowledge(db_session, knowledge_version_id=kv["id"], to_status="TRIAL",
                            scope=dict(SCOPE_A), reason="ok", actor="alice")
    out = KS.allocate_trial_plans(db_session, knowledge_version_id=kv["id"],
                                  plan_ids=plans, actor="alice")
    assert out["accepted"]


def test_trial_allocation_reports_missing_and_duplicate_plans(db_session):
    """不存在的计划**不被静默丢弃**；重复提交也不占两次配额。

    ★ 更要紧的一条：**幽灵 id 不得进入配额分母**。
    若分母取"提交了多少条"，调用方只要多写几个不存在的 id 就能把配额灌大 ——
    9 条真计划 + 11 个幽灵 id ⇒ floor(20×0.20) = 4，而 4/9 ≈ 44% > 20%，配额形同虚设。
    """
    kv = _draft(db_session)
    KS.transition_knowledge(db_session, knowledge_version_id=kv["id"], to_status="TRIAL",
                            scope=dict(SCOPE_A), reason="ok", actor="alice")

    real = _make_plans(db_session, 9)
    ghosts = [f"ghost-{i:02d}" for i in range(11)]
    submitted = real + ghosts                       # 9 真 + 11 幽灵
    out = KS.allocate_trial_plans(db_session, knowledge_version_id=kv["id"],
                                  plan_ids=submitted, actor="alice")

    assert out["total_submitted"] == 20, "提交条数要如实报出来（供对账）"
    assert out["eligible"] == 9, "只有 9 条是真的计划"
    assert out["quota"] == 1, "分母取 eligible：floor(9 × 0.20) = 1；取 20 就会变成 4"
    assert len(out["accepted"]) == 1
    assert out["accepted"][0] in real, "幽灵 id 不该被拿去分配"

    reasons = {r["plan_id"]: r["reason"] for r in out["rejected"]}
    for g in ghosts:
        assert reasons[g] == KS.REJECT_MISSING_PLAN, f"幽灵 {g} 没被逐条报出来"
    assert len([r for r in out["rejected"] if r["reason"] == KS.REJECT_OVER_QUOTA]) == 8

    # **反向对照**：同一批真计划，多塞幽灵 id **不会**让配额变大（这才是配额的意义）
    clean = KS.allocate_trial_plans(db_session, knowledge_version_id=kv["id"],
                                    plan_ids=real, actor="alice")
    assert clean["quota"] == out["quota"] == 1, \
        "塞幽灵 id 让配额从 1 变成更多 —— 20% 被绕过了"

    # 重复提交同一条：只算一次，且**不静默**（duplicates 里报出来）
    dup = KS.allocate_trial_plans(db_session, knowledge_version_id=kv["id"],
                                  plan_ids=real[:2] + [real[0]], actor="alice")
    assert dup["duplicates"] == [real[0]]
    assert dup["total_submitted"] == 2
    assert dup["quota"] == 0, "floor(2 × 0.20) = 0"


# ================================================================ 9 服务层：策略版本
def test_inactive_strategy_is_not_effective(db_session):
    """T32「DRAFT 不影响任何生产参数」在**策略侧**的对应面：
    建出来是 ``INACTIVE``，对生效参数零影响。"""
    kv = _draft(db_session)
    _activate_knowledge(db_session, kv["id"])
    KS.create_strategy(db_session, parameters={"ranking": ["likes"]},
                       knowledge_version_ids=[kv["id"]], created_by="alice")
    assert KS.effective_parameters(db_session) is None, "INACTIVE 策略不该生效"


def test_create_strategy_chains_parent_and_version(db_session):
    kv = _draft(db_session)
    _activate_knowledge(db_session, kv["id"])
    s1 = KS.create_strategy(db_session, parameters={"ranking": ["likes"]},
                            knowledge_version_ids=[kv["id"]])
    s2 = KS.create_strategy(db_session, parameters={"ranking": ["plays"]},
                            knowledge_version_ids=[kv["id"]])
    assert (s1["version"], s2["version"]) == (1, 2)
    assert s1["parent_id"] is None
    assert s2["parent_id"] == s1["id"], "新版本要接在上一版后面"


def test_create_strategy_rejects_bypass_parameters(db_session):
    """L-03「策略…**不允许绕过商品审核、事实、素材身份和质检**」落在写库之前。"""
    with pytest.raises(KS.StrategyError) as ei:
        KS.create_strategy(db_session, parameters={"template_hints": {
            "skip_review": True}})
    assert ei.value.code == "POLICY_BYPASS"

    # **反向对照**：合法参数写得进去，且**真的落库**（不是只"没抛异常"）。
    s = KS.create_strategy(db_session, parameters={"ranking": ["likes"]})
    assert db_session.get(StrategyVersion, s["id"]).parameters == {"ranking": ["likes"]}
    # 撞了报错之后库里**一行都没留下**（拒绝发生在写库之前，不是"先写再删"）。
    assert db_session.query(StrategyVersion).count() == 1


def test_activate_requires_the_expected_current_id(db_session):
    """契约 §11「``expected_current_id`` → **原子切版本**」。
    不符就 409 —— 否则两个并发启用会变成"后写入者获胜"，而 L-03 的原则是冲突要停下来给人看。
    """
    kv = _draft(db_session)
    _activate_knowledge(db_session, kv["id"])
    s1 = KS.create_strategy(db_session, parameters={"ranking": ["likes"]},
                            knowledge_version_ids=[kv["id"]])
    KS.activate_strategy(db_session, strategy_version_id=s1["id"],
                         expected_current_id=None, actor="alice")

    s2 = KS.create_strategy(db_session, parameters={"ranking": ["plays"]},
                            knowledge_version_ids=[kv["id"]])
    with pytest.raises(KS.StrategyError) as ei:
        KS.activate_strategy(db_session, strategy_version_id=s2["id"],
                             expected_current_id="someone-elses-id", actor="alice")
    assert ei.value.code == "CONFLICT_STATE"
    assert KS.effective_parameters(db_session)["strategy_version_id"] == s1["id"], \
        "乐观锁失败却把状态改了"

    # 反向对照：说对当前版本就成功
    out = KS.activate_strategy(db_session, strategy_version_id=s2["id"],
                               expected_current_id=s1["id"], actor="bob")
    assert out["previous_strategy_version_id"] == s1["id"]
    assert out["strategy"]["status"] == "ACTIVE"


def test_activate_rejects_unactivated_knowledge(db_session):
    """「候选不会写入生效参数」的**第二道关**：策略依据必须是已 ACTIVE 的知识。"""
    kv = _draft(db_session)                       # 停在 DRAFT
    s = KS.create_strategy(db_session, parameters={"ranking": ["likes"]},
                           knowledge_version_ids=[kv["id"]])
    with pytest.raises(KS.StrategyError) as ei:
        KS.activate_strategy(db_session, strategy_version_id=s["id"],
                             expected_current_id=None, actor="alice")
    assert ei.value.code == "UNACTIVATED_KNOWLEDGE"

    # 反向对照：把知识推到 ACTIVE 后，同一个策略版本就能启用了。
    _activate_knowledge(db_session, kv["id"])
    out = KS.activate_strategy(db_session, strategy_version_id=s["id"],
                               expected_current_id=None, actor="alice")
    assert out["strategy"]["status"] == "ACTIVE"


def test_activate_requires_a_non_empty_actor(db_session):
    """``actor=""`` 也算"没人批"。空串不是人 —— 落进审计流水就是一条查不到责任人的记录。

    ⚠️ 这条不能只靠数据库的 ``activated_by IS NOT NULL``：空串**不是 NULL**，
    约束拦不住它。服务层必须自己拒。
    """
    kv = _draft(db_session)
    _activate_knowledge(db_session, kv["id"])
    s = KS.create_strategy(db_session, parameters={"ranking": ["likes"]},
                           knowledge_version_ids=[kv["id"]])

    with pytest.raises(KS.StrategyError) as ei:
        KS.activate_strategy(db_session, strategy_version_id=s["id"],
                             expected_current_id=None, actor="")
    assert ei.value.code == "APPROVAL_REQUIRED"
    assert KS.effective_parameters(db_session) is None, "空 actor 竟然切换成功"

    # **反向对照**：给了真名字就过
    out = KS.activate_strategy(db_session, strategy_version_id=s["id"],
                               expected_current_id=None, actor="alice")
    assert out["strategy"]["activated_by"] == "alice"


def test_switch_active_keeps_previous_activation_facts(db_session):
    """``activated_by``/``activated_at`` 是**历史事实**：被切走时**不清空**。

    清掉就等于"从来没人启用过"，审计链断掉 —— 那样 T32 的「回滚均可追溯」就落空了。
    """
    kv = _draft(db_session)
    _activate_knowledge(db_session, kv["id"])
    s1 = KS.create_strategy(db_session, parameters={"ranking": ["likes"]},
                            knowledge_version_ids=[kv["id"]])
    KS.activate_strategy(db_session, strategy_version_id=s1["id"],
                         expected_current_id=None, actor="alice")
    first_activated_at = db_session.get(StrategyVersion, s1["id"]).activated_at
    assert first_activated_at is not None

    s2 = KS.create_strategy(db_session, parameters={"ranking": ["plays"]},
                            knowledge_version_ids=[kv["id"]])
    KS.activate_strategy(db_session, strategy_version_id=s2["id"],
                         expected_current_id=s1["id"], actor="bob")

    old = db_session.get(StrategyVersion, s1["id"])
    assert old.status == "INACTIVE"
    assert old.activated_by == "alice", "被切走就把启用人清空了 —— 审计链断掉"
    assert old.activated_at == first_activated_at


def test_rollback_requires_reason_and_restores_previous_version(db_session):
    """契约 §11「``POST /strategies/rollback`` ``target_version,reason`` → **不改旧历史**」。"""
    kv = _draft(db_session)
    _activate_knowledge(db_session, kv["id"])
    s1 = KS.create_strategy(db_session, parameters={"ranking": ["likes"]},
                            knowledge_version_ids=[kv["id"]])
    KS.activate_strategy(db_session, strategy_version_id=s1["id"],
                         expected_current_id=None, actor="alice")
    s2 = KS.create_strategy(db_session, parameters={"ranking": ["plays"]},
                            knowledge_version_ids=[kv["id"]])
    KS.activate_strategy(db_session, strategy_version_id=s2["id"],
                         expected_current_id=s1["id"], actor="alice")
    assert KS.effective_parameters(db_session)["parameters"] == {"ranking": ["plays"]}

    # 没有理由不让退 —— 事后要能回答"为什么退"
    with pytest.raises(KS.StrategyError) as ei:
        KS.rollback_strategy(db_session, target_version=1, reason="", actor="bob")
    assert ei.value.code == "REASON_REQUIRED"

    out = KS.rollback_strategy(db_session, target_version=1,
                               reason="新排序压制了高互动样本", actor="bob")
    assert out["strategy"]["id"] == s1["id"]
    assert out["strategy"]["status"] == "ACTIVE"
    eff = KS.effective_parameters(db_session)
    assert eff["parameters"] == {"ranking": ["likes"]}, "回滚没真的把参数换回去"


def test_reactivation_updates_row_but_keeps_first_activation_in_audit(db_session):
    """**两边的语义不一样**，本用例把不对称钉住：

    * **被切走**的旧版：``activated_by`` **保留**（"这一版当年是谁批的"）；
    * **切上去**的新版：``activated_by`` 写成**这一次**的批准人
      （"当前生效的这一版是谁批的"）。

    所以"回滚到 v1"会让 v1 的 ``activated_by`` 变成回滚人 —— 那是对的。
    **首次**由谁启用并没有丢：它在 append-only 的 ``lifecycle_transitions`` 里。

    ⚠️ 这条是**真链路取证逼出来的**：我原来的取证脚本断言"回滚后 v1 的
    activated_by 仍是 alice"，跑出来是 bob，一度以为是历史被覆盖的缺陷。
    查下来是预期写错了 —— 但"行上覆盖"和"历史保留"这件事如果不写明，
    下一个人还会踩同一个坑。
    """
    kv = _draft(db_session)
    _activate_knowledge(db_session, kv["id"])
    s1 = KS.create_strategy(db_session, parameters={"ranking": ["likes"]},
                            knowledge_version_ids=[kv["id"]])
    KS.activate_strategy(db_session, strategy_version_id=s1["id"],
                         expected_current_id=None, actor="alice")
    s2 = KS.create_strategy(db_session, parameters={"ranking": ["plays"]},
                            knowledge_version_ids=[kv["id"]])
    KS.activate_strategy(db_session, strategy_version_id=s2["id"],
                         expected_current_id=s1["id"], actor="bob")

    # 回滚到 v1，由 carol 操作
    KS.rollback_strategy(db_session, target_version=1, reason="退回", actor="carol")

    v1 = db_session.get(StrategyVersion, s1["id"])
    assert v1.status == "ACTIVE"
    assert v1.activated_by == "carol", "行上应记'当前生效的这一版是谁批回来的'"

    # 行上换了人，但**首次启用者 alice 没有被抹掉** —— 在流水里
    acts = [r["actor"] for r in KS.list_transitions(db_session, entity_type="strategy")
            if r["kind"] == "transition" and r["to_status"] == "ACTIVE"]
    assert "alice" in acts, "首次启用者从审计流水里消失了"
    assert "bob" in acts and "carol" in acts


def test_rollback_does_not_rewrite_history(db_session):
    """「**不改旧历史**」两层都守：① 不删不改审计流水；② 不改被回滚那一版的内容。"""
    kv = _draft(db_session)
    _activate_knowledge(db_session, kv["id"])
    s1 = KS.create_strategy(db_session, parameters={"ranking": ["likes"]},
                            knowledge_version_ids=[kv["id"]])
    KS.activate_strategy(db_session, strategy_version_id=s1["id"],
                         expected_current_id=None, actor="alice")
    s2 = KS.create_strategy(db_session, parameters={"ranking": ["plays"]},
                            knowledge_version_ids=[kv["id"]])
    KS.activate_strategy(db_session, strategy_version_id=s2["id"],
                         expected_current_id=s1["id"], actor="bob")
    before_rows = len(KS.list_transitions(db_session, entity_type="strategy"))

    KS.rollback_strategy(db_session, target_version=1, reason="退回", actor="carol")

    # ① 流水只**追加**
    after_rows = KS.list_transitions(db_session, entity_type="strategy")
    assert len(after_rows) == before_rows + 1
    rollback_row = [r for r in after_rows if r["payload"].get("action") == "rollback"]
    assert len(rollback_row) == 1
    assert rollback_row[0]["payload"]["rollback_target_version"] == 1
    assert rollback_row[0]["actor"] == "carol"
    assert rollback_row[0]["reason"] == "退回"

    # ② 被回滚那一版**内容仍在**：行没删、参数没改、"曾被人启用"的事实还在
    s2_row = db_session.get(StrategyVersion, s2["id"])
    assert s2_row is not None, "回滚把版本行删了"
    assert s2_row.parameters == {"ranking": ["plays"]}, "回滚改了旧版本的内容"
    assert s2_row.status == "INACTIVE"
    assert s2_row.activated_by == "bob" and s2_row.activated_at is not None, \
        "回滚把'谁启用过它'抹掉了"


def test_lifecycle_never_touches_approved_scripts(db_session):
    """T32「**旧作品版本不变**」+ L-03「**不自动改变已批准脚本**」。

    反向对照在最后：先证明这两张表里**真有东西**（否则"没变"是空断言）。
    """
    from app.database import engine

    def counts() -> dict:
        with engine.begin() as conn:
            return {t: conn.execute(text(f'SELECT COUNT(*) FROM "{t}"')).scalar_one()
                    for t in _SCRIPT_TABLES}

    # 先放两行"已批准脚本"进去（否则"没变"毫无意义）
    #
    # ⚠️ ``edit_plans`` 是**跨模块共享**的表，而且带 ``uq_edit_plans_input`` 幂等键；
    # 测试库又是**持久文件**（``DCC_TEST_TMPDIR`` 固定）⇒ 上一轮跑过的行还在，
    # 直接插会撞幂等键，报出来的错跟本用例毫无关系。先把自己那一行清掉。
    def drop_own_plan() -> None:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM edit_plans WHERE input_hash = :h"),
                         {"h": "f" * 64})

    drop_own_plan()
    db_session.add(EditPlan(id="plan-frozen", brief_id="brief-frozen", brief_version=1,
                            version=1, input_hash="f" * 64, seed=0, segments=[],
                            status="NEEDS_REVIEW"))
    db_session.commit()
    before = counts()
    assert before["edit_plans"] >= 1, "前置没造出'已批准脚本'，本用例会退化成空断言"

    # 跑完整生命周期 + 配额分配 + 策略启停回滚
    kv = _draft(db_session)
    KS.transition_knowledge(db_session, knowledge_version_id=kv["id"], to_status="TRIAL",
                            scope=dict(SCOPE_A), reason="ok", actor="alice")
    KS.allocate_trial_plans(db_session, knowledge_version_id=kv["id"],
                            plan_ids=["plan-frozen"], actor="alice")
    KS.transition_knowledge(db_session, knowledge_version_id=kv["id"], to_status="ACTIVE",
                            reason="ok", actor="alice")
    s1 = KS.create_strategy(db_session, parameters={"ranking": ["likes"]},
                            knowledge_version_ids=[kv["id"]])
    KS.activate_strategy(db_session, strategy_version_id=s1["id"],
                         expected_current_id=None, actor="alice")
    # 再切一版才能回滚（回滚到"当前生效的那一版"是无意义操作，服务层会拒）
    s2 = KS.create_strategy(db_session, parameters={"ranking": ["plays"]},
                            knowledge_version_ids=[kv["id"]])
    KS.activate_strategy(db_session, strategy_version_id=s2["id"],
                         expected_current_id=s1["id"], actor="alice")
    KS.rollback_strategy(db_session, target_version=1, reason="试退", actor="bob")

    assert counts() == before, "知识与策略生命周期改了已批准脚本 —— L-03 明令禁止"

    # 且那行计划**逐字段未变**（不是"行数没变但内容被改了"）
    plan = db_session.get(EditPlan, "plan-frozen")
    assert plan.status == "NEEDS_REVIEW"
    assert plan.input_hash == "f" * 64

    # 收尾：别把自己的行留给别的模块
    db_session.expire_all()
    drop_own_plan()


# ================================================================ 10 数据库约束层（迁移层）
def test_migration_ddl_has_knowledge_strategy_constraints():
    """**迁移层**：约束真的落到了库里（不是只在模型定义里）。

    ⚠️ 测试库是走 **alembic 迁移**建的，所以库里那句 CHECK 来自**迁移文件的字面量**。
    本用例测的是迁移层；``models.py`` 那一层由
    ``test_model_constraints_match_the_migration_literals`` 单独测。
    """
    from app.database import engine

    with engine.begin() as conn:
        rows = {r[0]: r[1] for r in conn.execute(text(
            "SELECT name, sql FROM sqlite_master WHERE type='table' "
            "AND name IN ('knowledge_versions','strategy_versions','lifecycle_transitions')"
        )).all()}
        idx = {r[0]: r[1] for r in conn.execute(text(
            "SELECT name, sql FROM sqlite_master WHERE type='index' "
            "AND name='uq_strategy_versions_single_active'"
        )).all()}

    assert set(rows) == {"knowledge_versions", "strategy_versions",
                         "lifecycle_transitions"}, "三张表没全建出来 —— 夹具/迁移没跑到 head"
    kv, sv, lt = rows["knowledge_versions"], rows["strategy_versions"], rows["lifecycle_transitions"]

    for name in ("ck_knowledge_versions_status", "ck_knowledge_versions_trial_scope",
                 "ck_knowledge_versions_version_positive", "ck_knowledge_versions_scope_keys"):
        assert name in kv, f"迁移建出的 knowledge_versions 缺约束 {name}"
    for v in ("DRAFT", "TRIAL", "ACTIVE", "RETIRED"):
        assert f"'{v}'" in kv

    for name in ("ck_strategy_versions_status", "ck_strategy_versions_active_actor",
                 "ck_strategy_versions_version_positive"):
        assert name in sv, f"迁移建出的 strategy_versions 缺约束 {name}"
    for v in ("INACTIVE", "ACTIVE", "RETIRED"):
        assert f"'{v}'" in sv

    assert "ck_lifecycle_transitions_kind" in lt
    assert "ck_lifecycle_transitions_entity" in lt

    # 「至多一行 ACTIVE」必须在**数据库**上（部分唯一索引），不是靠服务层两句话
    assert idx, "部分唯一索引 uq_strategy_versions_single_active 没建出来"
    assert "UNIQUE" in idx["uq_strategy_versions_single_active"].upper()
    assert "status = 'ACTIVE'" in idx["uq_strategy_versions_single_active"]


def test_trial_without_scope_is_rejected_by_the_database():
    """**反向对照（真撞库）**：无作用域的 ``TRIAL`` 直接 INSERT 必须被拒绝。

    配一条**正对照**：带作用域的同一行写得进去 —— 否则"全被拒"也可能只是"表根本写不进去"。
    """
    from app.database import engine

    def insert(status: str, scope_keys: int, kid: str) -> None:
        # ``family_id`` 各不相同：``UNIQUE(family_id, version)`` 会先把同族同版的行挡住，
        # 那样就分不清"被唯一约束拒"还是"被 trial_scope 约束拒"了。
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO knowledge_versions "
                "(id, family_id, version, status, scope, scope_keys, evidence, action, "
                " review_at, locked, created_by, created_at) "
                "VALUES (:id, :fam, 1, :st, '{}', :sk, '{}', '{}', NULL, 0, NULL, "
                " '2026-10-11 00:00:00')"),
                {"id": kid, "fam": f"fam-{kid}", "st": status, "sk": scope_keys})

    # 正对照：合法行**写得进**
    insert("TRIAL", 1, "k-ok")
    # 反向：无作用域的 TRIAL **写不进**
    with pytest.raises(IntegrityError) as ei:
        insert("TRIAL", 0, "k-bad")
    # 断言撞的是**我们要测的那条**约束，不是"随便什么错"
    assert "ck_knowledge_versions_trial_scope" in str(ei.value), \
        f"撞错约束了：{ei.value}"
    # 反向：DRAFT 没有作用域是**合法**的（不能把约束写成"必须永远有 scope"）
    insert("DRAFT", 0, "k-draft-ok")


def test_second_active_strategy_is_rejected_by_the_database():
    """「至多一行 ACTIVE」：第二条 ACTIVE 直接 INSERT 必须被拒。"""
    from app.database import engine

    def insert(sid: str, version: int, status: str, activated_by):
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO strategy_versions "
                "(id, parent_id, version, knowledge_version_ids, parameters, status, "
                " activated_by, activated_at, created_by, created_at) "
                "VALUES (:id, NULL, :v, '[]', '{}', :st, :ab, NULL, NULL, "
                " '2026-10-11 00:00:00')"),
                {"id": sid, "v": version, "st": status, "ab": activated_by})

    insert("s1", 1, "ACTIVE", "alice")                 # 正对照
    with pytest.raises(IntegrityError):
        insert("s2", 2, "ACTIVE", "bob")               # 第二个 ACTIVE 被拒
    insert("s3", 3, "INACTIVE", None)                  # 多个 INACTIVE 是合法的


def test_active_strategy_without_actor_is_rejected_by_the_database():
    """``ACTIVE ⇒ 有启用人`` 的单向蕴含（历史事实不清空的那个方向）。"""
    from app.database import engine

    def insert(sid: str, version: int, status: str, activated_by):
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO strategy_versions "
                "(id, parent_id, version, knowledge_version_ids, parameters, status, "
                " activated_by, activated_at, created_by, created_at) "
                "VALUES (:id, NULL, :v, '[]', '{}', :st, :ab, NULL, NULL, "
                " '2026-10-11 00:00:00')"),
                {"id": sid, "v": version, "st": status, "ab": activated_by})

    with pytest.raises(IntegrityError):
        insert("s-bad", 1, "ACTIVE", None)
    # 反向：INACTIVE 却**保留**了 activated_by（被切走的旧版）—— 必须写得进，
    # 否则"历史事实不清空"这条就做不到。
    insert("s-old", 2, "INACTIVE", "alice")
    # 反向：ACTIVE 且有启用人 —— 写得进
    insert("s-live", 3, "ACTIVE", "bob")


def test_model_check_constraints_have_a_twin_in_the_migration(monkeypatch):
    """**跨层漂移检测**：模型上有的每条 CHECK，迁移**实际建出来的**必须一模一样。

    为什么非有这条：测试库走 **alembic 迁移** 建表 ⇒ 库里那句 CHECK 来自**迁移字面量**；
    而 ``models.py`` 的 ``__table_args__`` 只在 ``create_all`` 场景生效。
    所以"只改模型、不改迁移"这个漂移方向，**任何撞库的用例都看不见** ——
    库里的约束还是旧的，照样拦得住，用例全绿，而两份定义已经分叉了。

    ⚠️ 不能拿迁移**源码**做字符串比对：那里的取值是 ``_in_list("status", _KNOWLEDGE_STATUSES)``
    在**运行时**拼出来的，源码里根本没有那句 SQL。所以这里**真跑一遍 ``upgrade()``**，
    把 ``op.create_table`` 收到的约束对象捕获下来 —— 比的是"迁移实际会建出什么"。
    """
    import importlib.util
    from pathlib import Path

    import sqlalchemy as sa

    from app import models as M

    ver = Path(__file__).resolve().parent.parent / "alembic" / "versions"
    target = next(ver.glob("p8b2k0n0o0w1_*.py"))
    spec = importlib.util.spec_from_file_location("_p8b2_ddl_probe", target)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    captured: dict[str, list] = {}

    class _Insp:
        def has_table(self, name):        # 假装库是空的 ⇒ 三张表都会走建表分支
            return False

    class _Op:
        def get_bind(self):
            return object()

        def create_table(self, name, *args, **kwargs):
            captured[name] = list(args)

        def create_index(self, *args, **kwargs):
            pass

    monkeypatch.setattr(mod, "op", _Op())
    monkeypatch.setattr(sa, "inspect", lambda bind: _Insp())
    mod.upgrade()                          # 跑**迁移自己的代码**，不是我们猜的字符串

    def checks(args) -> dict[str, str]:
        return {c.name: re.sub(r"\s+", " ", str(c.sqltext)).strip()
                for c in args if isinstance(c, sa.CheckConstraint)}

    table_of = {"knowledge_versions": M.KnowledgeVersion,
                "strategy_versions": M.StrategyVersion,
                "lifecycle_transitions": M.LifecycleTransition}

    for tname, cls in table_of.items():
        assert tname in captured, f"迁移 upgrade() 没建 {tname} —— 捕获失败，本用例会变成空跑"
        mig = checks(captured[tname])
        mdl = {c.name: re.sub(r"\s+", " ", str(c.sqltext)).strip()
               for c in cls.__table__.constraints
               if isinstance(c, sa.CheckConstraint)}

        assert set(mig) == set(mdl), (
            f"{tname} 的 CHECK 集合两侧不一致："
            f"只在迁移={sorted(set(mig) - set(mdl))} 只在模型={sorted(set(mdl) - set(mig))}")
        for name in sorted(mig):
            assert mig[name] == mdl[name], (
                f"{tname}.{name} 两侧表达式不同：\n  迁移={mig[name]!r}\n  模型={mdl[name]!r}")

    # **反向对照**：篡改迁移的一个取值，上面的等值断言必须抓得到 ——
    # 证明比对的是**语句内容**，不是"名字对上就算过"。
    tampered = dict(captured)
    rows = []
    for a in tampered["knowledge_versions"]:
        if isinstance(a, sa.CheckConstraint) and a.name == "ck_knowledge_versions_status":
            rows.append(sa.CheckConstraint("status IN ('DRAFT','TRIAL','ACTIVE')",
                                           name=a.name))
        else:
            rows.append(a)
    assert checks(rows)["ck_knowledge_versions_status"] != \
        checks(captured["knowledge_versions"])["ck_knowledge_versions_status"], \
        "删掉一个取值后两次结果相同 ⇒ 本用例的比对是空跑"


def test_model_constraints_match_the_migration_literals():
    """**跨层**一致性：迁移文件的取值字面量必须与 ``models.py`` 的常量一致。

    迁移刻意**再写一遍字面量**（不 import 模型常量）—— 这是对的（迁移要能独立于
    应用演进），但代价是"两处可能各改各的"。本用例把这两处钉在一起。
    """
    import importlib.util
    from pathlib import Path

    from app import models as M

    ver = Path(__file__).resolve().parent.parent / "alembic" / "versions"
    target = next(ver.glob("p8b2k0n0o0w1_*.py"))
    spec = importlib.util.spec_from_file_location("_p8b2_migration_probe", target)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    assert tuple(mod._KNOWLEDGE_STATUSES) == tuple(M.KNOWLEDGE_STATUSES)
    assert tuple(mod._STRATEGY_STATUSES) == tuple(M.STRATEGY_STATUSES)
    assert tuple(mod._LIFECYCLE_KINDS) == tuple(M.LIFECYCLE_KINDS)

    # 模型层自身：三张表的 CHECK 里确实带着这些取值
    def ck_sql(cls, name):
        found = [c for c in cls.__table__.constraints
                 if getattr(c, "name", "") == name]
        assert len(found) == 1, f"{cls.__name__} 上找不到 {name}"
        return str(found[0].sqltext)

    kv_ck = ck_sql(M.KnowledgeVersion, "ck_knowledge_versions_status")
    for v in M.KNOWLEDGE_STATUSES:
        assert f"'{v}'" in kv_ck
    sv_ck = ck_sql(M.StrategyVersion, "ck_strategy_versions_status")
    for v in M.STRATEGY_STATUSES:
        assert f"'{v}'" in sv_ck
    lt_ck = ck_sql(M.LifecycleTransition, "ck_lifecycle_transitions_kind")
    for v in M.LIFECYCLE_KINDS:
        assert f"'{v}'" in lt_ck

    # 方向表**整张钉住**：任何新增/删除一条边都必须是一次"判据驱动的行为变更"。
    # ⚠️ 只验"没有指向 DRAFT 的反向边"是不够的 —— 给 DRAFT 加一条 `ACTIVE` 出口，
    # 那条断言照样绿（故障注入实测的教训）。方向表必须逐条对齐。
    assert M.KNOWLEDGE_TRANSITIONS == {
        "DRAFT": ("TRIAL", "RETIRED"),
        "TRIAL": ("ACTIVE", "RETIRED"),
        "ACTIVE": ("RETIRED",),
        "RETIRED": (),
    }, "状态机方向表被改动 —— 若确属判据驱动，请连本断言一起改并在报告里写明"
    assert M.KNOWLEDGE_TRANSITIONS["RETIRED"] == ()
    assert M.KNOWLEDGE_TRANSITIONS["ACTIVE"] == ("RETIRED",)
    assert "TRIAL" not in M.KNOWLEDGE_TRANSITIONS["ACTIVE"]


# ================================================================ 11 HTTP 层
def test_http_full_lifecycle(client, db_session):
    """契约 §11 三条端点走 HTTP 真跑一遍（T32 的操作序列）。"""
    plans = _make_plans(db_session, 9)

    r = client.post("/api/v1/knowledge", json={
        "conclusion": "开头特写提升留存", "target": "opening_shot", "direction": "+",
        "scope": SCOPE_A, "created_by": "alice"})
    assert r.status_code == 201, r.text
    kid = r.json()["data"]["knowledge"]["id"]

    r = client.post(f"/api/v1/knowledge/{kid}/transition", json={
        "to_status": "TRIAL", "scope": SCOPE_A, "reason": "批准试验", "actor": "alice"})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["knowledge"]["status"] == "TRIAL"

    r = client.post(f"/api/v1/knowledge/{kid}/trial-allocations", json={
        "plan_ids": plans, "actor": "alice"})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["quota"] == 1

    r = client.post(f"/api/v1/knowledge/{kid}/transition", json={
        "to_status": "ACTIVE", "reason": "转启用", "actor": "bob"})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["knowledge"]["status"] == "ACTIVE"

    r = client.get("/api/v1/knowledge/due-reviews")
    assert r.status_code == 200 and r.json()["ok"] is True

    # 策略：建 → 启用 → 回滚
    r = client.post("/api/v1/strategies", json={
        "parameters": {"ranking": ["likes"]}, "knowledge_version_ids": [kid]})
    assert r.status_code == 201, r.text
    sid = r.json()["strategy"]["id"]

    r = client.get("/api/v1/strategies/active")
    assert r.json()["effective"] is None, "还没启用就有了生效参数"

    r = client.post(f"/api/v1/strategies/{sid}/activate",
                    json={"expected_current_id": None, "actor": "alice"})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["strategy"]["status"] == "ACTIVE"

    r = client.get("/api/v1/strategies/effective-parameters")
    eff = r.json()["effective"]
    assert eff["strategy_version_id"] == sid
    assert eff["parameters"] == {"ranking": ["likes"]}

    # 再切一版，然后回滚到 v1（"回滚到当前生效版"服务层会拒，别让它成为一次假通过）
    r = client.post("/api/v1/strategies",
                    json={"parameters": {"ranking": ["plays"]},
                          "knowledge_version_ids": [kid]})
    assert r.status_code == 201, r.text
    sid2 = r.json()["strategy"]["id"]
    r = client.post(f"/api/v1/strategies/{sid2}/activate",
                    json={"expected_current_id": sid, "actor": "bob"})
    assert r.status_code == 200, r.text

    r = client.post("/api/v1/strategies/rollback",
                    json={"target_version": 1, "reason": "先退回去", "actor": "bob"})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["strategy"]["id"] == sid
    assert client.get("/api/v1/strategies/effective-parameters"
                      ).json()["effective"]["parameters"] == {"ranking": ["likes"]}

    # 可追溯：流水接口能看到
    r = client.get("/api/v1/lifecycle-transitions")
    kinds = {row["kind"] for row in r.json()["items"]}
    assert {"transition", "trial_allocation"} <= kinds


def test_http_error_codes_separate_request_from_state(client, db_session):
    """**422 = 改请求再试；409 = 先去改状态**。两者给前端的下一步动作完全不同，
    混成一个码就等于把"怎么办"这件事藏起来了。
    """
    r = client.post("/api/v1/knowledge", json={"conclusion": "x", "target": "t",
                                               "direction": "+"})
    kid = r.json()["data"]["knowledge"]["id"]

    # 缺 actor ⇒ 请求本身不合法 ⇒ 422
    r = client.post(f"/api/v1/knowledge/{kid}/transition",
                    json={"to_status": "TRIAL", "scope": SCOPE_A})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["code"] == "APPROVAL_REQUIRED"

    # 状态不允许（DRAFT → ACTIVE 跳级）⇒ 409
    r = client.post(f"/api/v1/knowledge/{kid}/transition",
                    json={"to_status": "ACTIVE", "scope": SCOPE_A, "actor": "alice"})
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "ILLEGAL_TRANSITION"

    # 绕过质检的参数 ⇒ 422
    r = client.post("/api/v1/strategies",
                    json={"parameters": {"template_hints": {"skip_qa": True}}})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["code"] == "POLICY_BYPASS"

    # 不存在的对象 ⇒ 404
    r = client.get("/api/v1/knowledge/no-such-id")
    assert r.status_code == 404

    # 回滚没理由 ⇒ 422
    r = client.post("/api/v1/strategies/rollback",
                    json={"target_version": 1, "reason": "", "actor": "a"})
    assert r.status_code == 422


def test_http_routes_are_registered_under_api_v1():
    """路由确实挂在契约 §11 写的路径上。

    ⚠️ 本项目的 FastAPI 是**自定义子类**（惰性挂载）⇒ ``app.routes`` 里 ``path`` 为空，
    必须用 ``app.openapi()["paths"]`` 验。
    """
    paths = set(app.openapi()["paths"])
    for p in ("/api/v1/knowledge/{knowledge_version_id}/transition",
              "/api/v1/strategies/{strategy_version_id}/activate",
              "/api/v1/strategies/rollback"):
        assert p in paths, f"契约 §11 的端点没挂上：{p}"
    for p in ("/api/v1/knowledge", "/api/v1/strategies", "/api/v1/knowledge/due-reviews",
              "/api/v1/strategies/active", "/api/v1/strategies/effective-parameters",
              "/api/v1/conflicts", "/api/v1/lifecycle-transitions"):
        assert p in paths, f"补充端点没挂上：{p}"


# ================================================================ 12 边界：登记而非隐藏
def test_module_does_not_silently_reimplement_the_old_p0_path(db_session):
    """本模块**没有**复制一份旧 P0 路径（``services/knowledge.py``）。

    历史：P8 批 2 新建路径时，旧路径的三处 L-03 违规被登记为「等业主决定」。
    **业主已于 2026-10-22 决定按「只修违规点」处置**，旧路径已改：

    - ``_expire_surpassed``（反超即淘汰）→ ``_flag_surpassed``（只标记待复核）
    - ``auto_expire``（到期即淘汰）→ ``find_expired``（只返回清单）
    - ``settle_knowledge`` 不再写 ``decision_params`` → 只产出 ``param_proposals``，
      由 ``apply_param`` 人工确认后落库

    本用例现在钉两件事：①旧路径**已是 L-03 合规形状**（两个会自动改状态的名字彻底消失，
    留着名字就会有人以为那条路还在）；②本模块**仍然没有**复制这套逻辑。
    """
    from app.services import knowledge as old

    assert hasattr(old, "settle_knowledge")
    assert hasattr(old, "_flag_surpassed")
    assert hasattr(old, "find_expired")
    assert hasattr(old, "apply_param")
    # 这两个名字代表"自动改状态/自动改生效参数"，必须彻底不存在
    assert not hasattr(old, "auto_expire")
    assert not hasattr(old, "_expire_surpassed")

    # 本模块**没有**同名函数（不是"复制一份改个名"）
    for name in ("settle_knowledge", "find_expired", "_flag_surpassed", "apply_param"):
        assert not hasattr(KS, name), f"本模块复制了旧路径的 {name}"

    # 两套的落点表**不重叠**：旧路径写 decision_params / knowledges，本模块写 strategy_versions。
    #
    # ⚠️ 扫源码必须**排除模块文档串**：本模块开头的「与旧路径的关系」声明里就写着
    # ``decision_params`` 这个词（那是**说明**，不是**代码**）。不做排除的话，
    # 这条用例会因为"文档里提了一句"而变红 —— 那是把注释当实现验。
    import app.services.knowledge_strategy as mod

    offenders = _scan_old_path_refs(mod.__file__)
    assert not offenders, f"本模块碰到了旧 P0 路径的落点：{offenders}"

    # **反向对照**：同一套扫描器作用在**旧路径**源码上必须抓得到东西 ——
    # 否则"没抓到"可能只是"这个扫描器什么也抓不到"，那就是一条永远绿的断言。
    assert _scan_old_path_refs(old.__file__), \
        "扫描器在旧路径上也什么都没抓到 ⇒ 本用例的判据是空跑"


def _scan_old_path_refs(path: str) -> list[str]:
    """扫一个模块的**代码**（不含模块文档串）有没有碰旧 P0 路径的落点。

    判两类：① 引用了旧模型类；② 代码字符串里出现旧表名（兜住裸 SQL）。
    """
    import ast

    tree = ast.parse(open(path, encoding="utf-8").read())
    doc_node = None
    if (tree.body and isinstance(tree.body[0], ast.Expr)
            and isinstance(tree.body[0].value, ast.Constant)
            and isinstance(tree.body[0].value.value, str)):
        doc_node = tree.body[0].value

    offenders: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in ("DecisionParam", "Knowledge"):
            offenders.append(f"Name:{node.id}")
        if isinstance(node, ast.Attribute) and node.attr in ("DecisionParam", "Knowledge"):
            offenders.append(f"Attr:{node.attr}")
        if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and node is not doc_node):
            if "decision_params" in node.value or re.search(r"\bknowledges\b", node.value):
                offenders.append(f"SQL:{node.value[:40]}")
    return offenders
