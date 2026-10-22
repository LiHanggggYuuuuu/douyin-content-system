"""L-03 合规回归：旧 P0 路径的三处"自动改状态 / 自动改生效参数"已按业主决定修正。

**业主决策（2026-10-22）**：三处与 L-03 冲突的旧逻辑按「**只修违规点**」处置；
生效参数（模板分）改为「**必须人工确认**」。

三处与 L-03 原文的对应：

| L-03 原文 | 改造前 | 改造后 | 本文件 |
|---|---|---|---|
| 「**不能仅凭一次反转自动淘汰已启用知识**」 | `_expire_surpassed` 改 `status="淘汰"` | `_flag_surpassed` 只写 `evidence.review_needed` | 1、2 |
| 「**候选不会写入生效参数**」 | `settle_knowledge` 无条件改 `DecisionParam.value` | 只产出 `param_proposals`；`apply_param` 人工确认才写 | 3、5、6 |
| 「到期标记待复核，**不因时间衰减就宣称事实变假**」 | `auto_expire` 改 `status="淘汰"` | `find_expired` 只返回清单 | 4 |

**为什么这个文件必须存在**：这三处原本**零用例覆盖**（P8 批 2 登记为「等业主决定」时
已经核实过）。没有用例，改回去也不会有任何测试变红 —— 那就等于没有约束。

**反向对照**：本文件的断言都配了故障注入（`p9/scripts/l03_inject_probe.py`），
把行为改回"自动改状态/自动改参数"时，指定的那条必须红。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models import DecisionParam, Knowledge
from app.services import knowledge as K

from p22_fixtures import _ensure_schema, db_session  # noqa: F401  pytest 夹具需在本模块命名空间

#: 本模块造数用到的表（按依赖顺序；无外键但保持一致习惯）。
_L03_TABLES = ("decision_params", "knowledges")


def _uniq(prefix: str) -> str:
    """唯一标签名 —— `db_session` 不自动清表，避免跨用例同名干扰。"""
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _make_material_tags(*ratios: float, n: int = 10) -> dict[str, dict]:
    """按给定赞播比造 material_tags；标签名唯一，避免踩到别的用例留下的行。"""
    return {_uniq("tag"): {"n": n, "avg_like_play_ratio": r} for r in ratios}


def _settle(db, *, material_tags, template_scores=None, gate: int = 1):
    return K.settle_knowledge(
        db,
        conclusion="（L-03 回归造数）",
        caveats=[],
        confidence="中",
        best_template_id=None,          # 不产生「模板偏好」知识，聚焦素材偏好
        template_names={},
        template_scores=template_scores or {},
        analysis_id=None,
        n=40,
        material_tags=material_tags,
        gate=gate,
    )


# ================================================================ 1 反超只标记不淘汰
def test_surpassed_knowledge_is_flagged_but_not_retired(db_session):
    """旧「定型」知识被新数据反超时，`status` **一个字符都不能变**，只留复核标记。

    L-03：「不能仅凭一次反转自动淘汰已启用知识」。改造前这里会 `status="淘汰"` ——
    一次归因就能把一条已启用的结论废掉。
    """
    tags = _make_material_tags(0.50, 0.40, 0.30, 0.10)
    ranked = sorted(tags.items(), key=lambda kv: kv[1]["avg_like_play_ratio"], reverse=True)
    worst = ranked[-1][0]                      # 必然落进 bad_tags（倒数三名排除前三名）

    old = Knowledge(
        kind="素材偏好",
        scope={"dimension": "素材标签", "good": [worst], "bad": []},
        evidence={"analysis_id": None, "n": 40, "confidence": "中"},
        finding="旧结论原文：这个标签表现好",
        status="定型",
        half_life_days=30,
    )
    db_session.add(old)
    db_session.commit()
    db_session.refresh(old)

    result = _settle(db_session, material_tags=tags)
    db_session.refresh(old)

    assert old.id in result["surpassed_ids"], "该条知识应被识别为『被反超』"
    assert old.status == "定型", (
        f"反超不得改状态（L-03）；实际变成 {old.status!r} —— "
        "这正是改造前 _expire_surpassed 干的事"
    )
    assert (old.evidence or {}).get("review_needed") is True, "必须留下待复核标记，否则人看不到"
    assert "review_flagged_at" in (old.evidence or {}), "标记要有时间，否则无法排序复核"
    assert "review_reason" in (old.evidence or {})


# ================================================================ 2 finding 不许被改写
def test_surpassed_flag_does_not_rewrite_the_conclusion_text(db_session):
    """`finding` 是**结论正文**。往里追加「被反超淘汰」等于宣称结论变了 —— L-03 禁止。

    改造前会 append 一句「（被反超淘汰：…表现反转）」，那条知识的正文就永久变了。
    """
    tags = _make_material_tags(0.50, 0.40, 0.30, 0.10)
    ranked = sorted(tags.items(), key=lambda kv: kv[1]["avg_like_play_ratio"], reverse=True)
    worst = ranked[-1][0]
    original = "旧结论原文：这个标签表现好"

    old = Knowledge(
        kind="素材偏好",
        scope={"dimension": "素材标签", "good": [worst], "bad": []},
        evidence={"analysis_id": None, "n": 40, "confidence": "中"},
        finding=original,
        status="定型",
    )
    db_session.add(old)
    db_session.commit()
    db_session.refresh(old)

    _settle(db_session, material_tags=tags)
    db_session.refresh(old)

    assert old.finding == original, (
        f"结论正文被改写了：{old.finding!r} —— 标记应当只进 evidence，不进正文"
    )


# ================================================================ 3 归因不写生效参数
def test_settling_knowledge_never_writes_effective_parameters(db_session):
    """归因计算只产出**建议值**，`decision_params` 一行都不许动。

    L-03：「候选不会写入生效参数」。改造前这段是**无条件**平滑更新，与是否创建候选
    知识无关 —— 等于"候选确认"这道闸门对生效参数根本不存在。
    """
    tid = 900_000 + abs(hash(_uniq("tpl"))) % 90_000
    before = db_session.query(DecisionParam).count()
    existing = (
        db_session.query(DecisionParam)
        .filter(DecisionParam.param_type == "模板分")
        .all()
    )
    snapshot = {p.id: p.value for p in existing}

    result = _settle(db_session, material_tags=_make_material_tags(0.5, 0.4),
                     template_scores={tid: 0.77})

    assert db_session.query(DecisionParam).count() == before, (
        "归因不得新增生效参数行"
    )
    after = {p.id: p.value for p in db_session.query(DecisionParam).all()}
    assert after == snapshot, (
        f"归因改动了已有生效参数：{ {k: (snapshot.get(k), after.get(k)) for k in after if snapshot.get(k) != after.get(k)} }"
    )

    proposals = result["param_proposals"]
    assert proposals, "必须把建议值带出来，否则人工确认时没有依据"
    mine = [p for p in proposals if p["scope"]["template_id"] == tid]
    assert mine, "本模板的建议值必须在清单里"
    assert mine[0]["applied"] is False, "建议值不得自我宣称已生效"
    assert mine[0]["proposed_value"] is not None


# ================================================================ 4 到期只报不改
def test_expired_knowledge_is_listed_but_status_is_untouched(db_session):
    """超过半衰期只进清单，状态仍是「候选」。

    L-03：「到期标记待复核，不因时间衰减就宣称事实变假」。改造前 `auto_expire` 直接把
    它改成「淘汰」—— 时间到了就宣布结论作废。
    """
    k = Knowledge(
        kind="全局策略",
        scope={"dimension": "发布时段", "good": "20:00", "bad": ""},
        evidence={},
        finding="到期造数",
        status="候选",
        half_life_days=30,
        created_at=_now_naive() - timedelta(days=40),
    )
    db_session.add(k)
    db_session.commit()
    db_session.refresh(k)

    due = K.find_expired(db_session)
    db_session.refresh(k)

    assert any(d["knowledge_id"] == k.id for d in due), "过期知识必须进到期清单"
    row = next(d for d in due if d["knowledge_id"] == k.id)
    assert row["days_overdue"] >= 1
    assert "不改状态" in row["note"], "清单要明写它不改状态，否则人以为已经淘汰了"
    assert k.status == "候选", f"到期不得改状态（L-03）；实际 {k.status!r}"


def test_not_yet_due_knowledge_is_not_listed(db_session):
    """反向对照：没过期的知识**不**进清单 —— 否则"清单里有它"不构成信息。"""
    k = Knowledge(kind="全局策略", scope={}, evidence={}, finding="未到期造数",
                  status="候选", half_life_days=30, created_at=_now_naive() - timedelta(days=3))
    db_session.add(k)
    db_session.commit()
    db_session.refresh(k)

    due = K.find_expired(db_session)
    assert not any(d["knowledge_id"] == k.id for d in due)


# ================================================================ 5 人工确认必须是人
@pytest.mark.parametrize("operator", ["", "   ", "system", "AUTO", " bot ", "scheduler",
                                      "api", "platform", "anonymous", "unknown"])
def test_apply_param_rejects_blank_or_system_operators(db_session, operator):
    """「人工确认」的"人"必须在库外被证明 —— 系统占位名一律拒。

    参数化覆盖大小写与空白变体：`"AUTO"`、`" bot "` 绕过 `==` 判断是最常见的漏。
    """
    with pytest.raises(ValueError):
        K.apply_param(db_session, param_type="模板分", template_id=1, value=0.5,
                      operator=operator)


def test_apply_param_rejects_unknown_param_type(db_session):
    with pytest.raises(ValueError):
        K.apply_param(db_session, param_type="心情分", template_id=1, value=0.5,
                      operator="张三")


# ================================================================ 6 确认后写入并留痕
def test_apply_param_writes_the_value_and_leaves_a_trace(db_session):
    """人工确认后才写真值，且留下"谁在什么时候确认了什么"。"""
    tid = 910_000 + abs(hash(_uniq("tpl"))) % 80_000
    out = K.apply_param(db_session, param_type="模板分", template_id=tid,
                        value=0.618, operator="张三", analysis_id=None)

    assert out["value"] == 0.618
    assert out["confirmed_by"] == "张三"
    assert out["confirmed_at"], "确认必须有时间"

    dp = db_session.get(DecisionParam, out["id"])
    db_session.refresh(dp)
    assert dp.value == 0.618
    traces = [x for x in (dp.last_evidence_ids or []) if x.get("kind") == "manual_confirm"]
    assert traces, "确认痕迹必须落库，否则无法追溯是谁改的"
    assert traces[-1]["by"] == "张三"
    assert traces[-1]["value"] == 0.618


def test_apply_param_is_idempotent_per_template_not_accumulating_rows(db_session):
    """同一模板反复确认只更新同一行，不按次新增。"""
    tid = 920_000 + abs(hash(_uniq("tpl"))) % 70_000
    first = K.apply_param(db_session, param_type="模板分", template_id=tid,
                          value=0.4, operator="张三")
    second = K.apply_param(db_session, param_type="模板分", template_id=tid,
                           value=0.7, operator="李四")
    assert first["id"] == second["id"], "同一 (param_type, template_id) 只能有一行"
    dp = db_session.get(DecisionParam, second["id"])
    db_session.refresh(dp)
    assert dp.value == 0.7
    traces = [x for x in (dp.last_evidence_ids or []) if x.get("kind") == "manual_confirm"]
    assert len(traces) >= 2, "两次确认都要留痕（不是覆盖掉上一次）"


# ================================================================ 7 HTTP 与接线
def test_apply_endpoint_rejects_system_operator_with_422(db_session):
    with TestClient(app) as c:
        r = c.post("/api/attribution/params/apply", json={
            "param_type": "模板分", "template_id": 1, "value": 0.5, "operator": "system",
        })
    assert r.status_code == 422, r.text


def test_apply_rejection_carries_a_code_the_ui_can_show(db_session):
    """被拒时必须是 `{code,message,hint}`，不能只丢一句中文。

    界面上的「该怎么办」靠 `code` 查表；只有中文串的话，UI 只能原样贴出来，
    出错原因和下一步就都靠人猜（P9 其余接口早已是这个形状）。
    """
    with TestClient(app) as c:
        r = c.post("/api/attribution/params/apply", json={
            "param_type": "模板分", "template_id": 1, "value": 0.5, "operator": "AUTO",
        })
        detail = r.json()["detail"]
    assert r.status_code == 422
    assert detail["code"] == "OPERATOR_NOT_HUMAN", detail
    assert detail["message"] and detail["hint"], detail


def test_list_params_shows_whether_a_human_ever_confirmed(db_session):
    """列表必须带出确认痕迹 —— 否则界面无法区分"人工确认过"与"历史自动值"。

    ⚠️ 这条不是锦上添花：老库里的生效参数**都是自动写进去的**，
    界面上如果不看痕迹就显示"已确认"，等于替历史编了一次人工签字。
    """
    tid = 930_000 + abs(hash(_uniq("tpl"))) % 60_000
    out = K.apply_param(db_session, param_type="模板分", template_id=tid,
                        value=0.55, operator="王五")

    rows = [p for p in K.list_params(db_session) if p["id"] == out["id"]]
    assert rows, "刚确认的参数必须出现在列表里"
    traces = [x for x in rows[0]["last_evidence_ids"] if x.get("kind") == "manual_confirm"]
    assert traces and traces[-1]["by"] == "王五", rows[0]["last_evidence_ids"]
    assert traces[-1]["at"], "痕迹必须带时间"

    # 反向对照：没有确认过的参数（直接建行）痕迹里不能凭空出现 manual_confirm
    raw = DecisionParam(param_type="模板分", scope={"template_id": tid + 1}, value=0.2)
    db_session.add(raw)
    db_session.commit()
    db_session.refresh(raw)
    row2 = [p for p in K.list_params(db_session) if p["id"] == raw.id][0]
    assert [x for x in row2["last_evidence_ids"] if x.get("kind") == "manual_confirm"] == []


def test_apply_endpoint_is_explicit_and_mounted(db_session):
    """端点必须存在、且**只有 POST**（确认是显式动作，不能靠 GET 顺手改）。"""
    paths = app.openapi()["paths"]
    p = "/api/attribution/params/apply"
    assert p in paths, "人工确认端点没挂上 —— 那样参数就永远改不了"
    assert set(paths[p]) == {"post"}, f"确认动作只能是 POST，实际 {sorted(paths[p])}"


def test_run_response_carries_proposals_and_due_reviews(db_session):
    """归因接口的响应必须带出「建议值」与「到期清单」——
    没有它们，前端无从展示，人工确认就变成盲签。"""
    with TestClient(app) as c:
        r = c.post("/api/attribution/run")
    assert r.status_code in (200, 400), r.text          # 400 = 没有已发布成片，属正常
    if r.status_code == 200:
        data = r.json()["data"]
        assert "param_proposals" in data
        assert "due_reviews" in data
        for prop in data["param_proposals"]:
            assert prop["applied"] is False, "归因算出的建议值不得自称已生效"


# ================================================================ 8 旧名字彻底消失
def test_the_two_automatic_names_are_gone():
    """`auto_expire` / `_expire_surpassed` 必须**不存在**。

    留着名字（哪怕语义已改）会让后来的人以为"这里还有自动淘汰"，
    也会让 `hasattr` 类守卫用例继续骗自己。
    """
    assert not hasattr(K, "auto_expire"), "auto_expire 应已改名 find_expired"
    assert not hasattr(K, "_expire_surpassed"), "_expire_surpassed 应已改名 _flag_surpassed"
