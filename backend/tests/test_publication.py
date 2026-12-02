"""P6 批次 7：二次编辑与发布绑定（**T26**）。主 PRD §10 C-03 / 契约 §3、§11。

规格原文（04-验收用例与追踪矩阵.md T26）：

    **操作：** 在剪映修改已批准成片并重新导出；尝试沿用旧 QA 和哈希发布；
    将同一输出发布到两个账号。
    **预期：** 新文件重新入库与审核；发布绑定最终 hash。两次发布拥有独立
    publication_id，指标不混在作品 ID 上。

主 PRD §10 C-03 原文：

    「剪映精修后须把最终文件**重新导入为新版本并重新质检**，**发布记录指向最终文件
      hash**；**不能用精修前的时间轴假装实际发布版本**。平台视频ID/链接、账号、
      发布时间、挂载商品和实际售价形成 **Publication**；**同文件多次发布是不同
      Publication**。」

本文件要证明五件事
------------------

1. **重新入库是"新版本"**：精修后文件变了就**新建一条成片**，且新版两份报告**留空**
   （⇒ 必须重跑，不许沿用旧 QA）；同 hash 不算新版本。
2. **发布绑定"最终 hash"**：`publications.file_hash` 等于**发布当时**文件的 sha256。
3. **「尝试沿用旧 QA 和哈希发布」必须被拒**（负例）：文件被换成内容不同的同名文件
   （剪映重导覆盖同一路径 ⇒ 路径不变、内容变了）⇒ 409 ``STALE_RENDER``；
   **反向对照**：把文件换回原内容 ⇒ 同一次调用又能成功。
4. **两次发布是两条**：同一文件发到两个账号 ⇒ 两个独立 ``publication_id``、各自指标。
5. **指标不混在作品 ID 上**：指标能按 ``publication_id`` 分开取；且不许把指标挂到
   别的作品的发布上。
"""
from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models import Metrics, Publication, VideoOut
from app.services import publication as pub
from app.services import quality_gate as qg

from p22_fixtures import (  # noqa: F401  pytest 夹具需在本模块命名空间
    _ensure_schema,
    db_session,
)

_ALL_TRUE = {k: True for k in qg.REVIEW_ITEMS}
_WIPE = ("publications", "metrics", "video_outs", "asset_products", "assets")


@pytest.fixture(autouse=True)
def clean_pub_tables():
    """清空本批用到的表（子表在前：publications/metrics 都指向 video_outs）。"""
    from app.database import engine

    def wipe() -> None:
        with engine.begin() as conn:
            for table in _WIPE:
                conn.exec_driver_sql(f'DELETE FROM "{table}"')

    wipe()
    yield
    wipe()


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


# ------------------------------------------------------------------ 构造
def _file(tmp_path: Path, name: str, payload: bytes) -> str:
    p = tmp_path / name
    p.write_bytes(payload)
    return str(p)


def _reports(path: str, *, tech_failed=(), biz_failed=(), unjudged=(),
             with_business: bool = True) -> dict:
    """一份"机械/业务两份报告"的落盘形状。

    ``file_hash`` 用**产品同一个函数**算（``qg.file_hash_of``），不是手写的假值 ——
    否则"发布绑定 hash"这条就等于拿假输入自证。
    """
    technical = {"failed": list(tech_failed), "not_evaluated": list(unjudged),
                 "checks": {}, "file_hash": qg.file_hash_of(path)}
    business = ({"failed": list(biz_failed), "not_evaluated": [], "detail": {}}
                if with_business else None)
    return {"technical": technical, "business": business}


def _review(decision: str = "APPROVED", **kw) -> dict:
    checks = dict(kw.pop("checks", _ALL_TRUE))
    return qg.build_review(checks=checks, decision=decision, reason=kw.pop("reason", "看过了"),
                           reviewer=kw.pop("reviewer", "张三"),
                           file_hash=kw.pop("file_hash", None),
                           rejections=kw.pop("rejections", [])).as_dict()


def _render(db, path: str, *, quality=None, review=None, plan_id=None) -> VideoOut:
    vo = VideoOut(asset_ids=[], file_path=path, status="已发布",
                  binding_state="BOUND", plan_id=plan_id,
                  quality_report=quality, review_report=review)
    db.add(vo)
    db.commit()
    db.refresh(vo)
    return vo


def _publishable(db, tmp_path, name="out.mp4", payload=b"v1") -> VideoOut:
    """一条"审核齐全、文件与报告一致"的可发布成片。"""
    path = _file(tmp_path, name, payload)
    vo = _render(db, path, quality=_reports(path), review=_review(file_hash=qg.file_hash_of(path)))
    return vo


# ================================================================== A 表结构
def test_publications_table_matches_contract_columns(db_session):
    """契约 §3 ``publications`` 的字段一个不少（``id`` 即 ``publication_id``）。"""
    from sqlalchemy import inspect

    cols = {c["name"] for c in inspect(db_session.get_bind()).get_columns("publications")}
    assert {"id", "render_id", "file_hash", "platform", "account_id",
            "platform_video_id", "url", "published_at", "product_mapping",
            "price_context", "traffic_type"} <= cols


def test_publications_constraints_are_in_the_database(db_session):
    """三个 CHECK + 契约明写的唯一键必须**落在库里**，不只写在服务层 ``if`` 里。"""
    from sqlalchemy import inspect

    insp = inspect(db_session.get_bind())
    checks = {c["name"] for c in insp.get_check_constraints("publications")}
    uniques = {u["name"] for u in insp.get_unique_constraints("publications")}
    assert {"ck_publications_status", "ck_publications_traffic_type",
            "ck_publications_file_hash_len"} <= checks
    assert "uq_publications_platform_account_video" in uniques


def test_metrics_publication_id_is_nullable_and_unbackfilled():
    """``metrics.publication_id`` 可空 —— 旧指标当时只有作品 id 这个归属，留 NULL 是事实。"""
    assert Metrics.__table__.c.publication_id.nullable is True


# ================================================================== B 重新入库
def test_reingest_creates_a_new_version_with_reports_cleared(db_session, tmp_path):
    """★ T26 上半句：精修后新文件 ⇒ **重新导入为新版本并重新质检**。"""
    old = _publishable(db_session, tmp_path, "out.mp4", b"rendered-by-us")
    new_path = _file(tmp_path, "out_edited.mp4", b"edited-in-capcut")

    out = pub.ingest_final_render(db_session, old, new_path=new_path, created_by="张三")

    assert out["created"] is True
    new = out["video_out"]
    assert new.id != old.id, "必须是**新版本**，不是原地改"
    assert new.file_path == new_path
    assert out["file_hash"] == qg.file_hash_of(new_path)
    # ★ 关键：新版两份报告必须为空 ⇒ 强制重跑，不许沿用旧 QA
    assert new.quality_report is None, "沿用旧机械报告 = 用精修前的时间轴假装实际发布版本"
    assert new.review_report is None, "沿用旧复核 = 复核白做"
    # 旧版仍在（留证：发布过的是哪一版）
    assert db_session.get(VideoOut, old.id) is not None


def test_reingest_does_not_copy_the_render_command(db_session, tmp_path):
    """新版**不复制** ``render_command``：精修文件不是本工程 FFmpeg 渲的，复制过去就是伪造。"""
    old = _publishable(db_session, tmp_path)
    old.render_command = {"plan_hash": "p", "steps": [{"step": "normalize_0"}]}
    db_session.commit()
    new_path = _file(tmp_path, "edited.mp4", b"edited")
    new = pub.ingest_final_render(db_session, old, new_path=new_path)["video_out"]
    assert new.render_command is None
    assert old.render_command is not None, "旧版那一列应原样保留"


def test_reingest_same_content_is_not_a_new_version(db_session, tmp_path):
    """新文件与旧版**内容相同**（hash 一致）⇒ 不是新版本，不新增行（幂等）。"""
    old = _publishable(db_session, tmp_path, "out.mp4", b"same-bytes")
    again = _file(tmp_path, "out_copy.mp4", b"same-bytes")
    out = pub.ingest_final_render(db_session, old, new_path=again)
    assert out["created"] is False and out["video_out"].id == old.id
    assert db_session.query(VideoOut).count() == 1


def test_reingest_carries_the_plan_id_so_rejection_scope_still_works(db_session, tmp_path):
    """新版带上 ``plan_id``：计划是"照着哪份计划排的"这一事实，精修不改变它。"""
    old = _publishable(db_session, tmp_path)
    old.plan_id = "plan-abc"
    db_session.commit()
    new = pub.ingest_final_render(
        db_session, old, new_path=_file(tmp_path, "e.mp4", b"e"))["video_out"]
    assert new.plan_id == "plan-abc"


def test_ingest_rejects_an_unreadable_file(db_session, tmp_path):
    old = _publishable(db_session, tmp_path)
    with pytest.raises(pub.PublicationError) as ei:
        pub.ingest_final_render(db_session, old, new_path=str(tmp_path / "nope.mp4"))
    assert ei.value.code == pub.FILE_MISSING


def test_reingest_detects_an_in_place_edit_by_the_recorded_hash(db_session, tmp_path):
    """★ 剪映重导**覆盖同一路径**时，旧版成片的那条 ``file_path`` 已被新内容顶掉。

    此时若拿"旧版路径上此刻的字节"当旧 hash，等于**把文件和自己比**，结论永远是
    "内容相同 ⇒ 不是新版本" ⇒ 操作员的这次精修**永远登记不进来**（T26 场景直接废掉）。
    判据必须取**旧版记录的**内容 hash —— 落盘报告里那一格。
    """
    old = _publishable(db_session, tmp_path, "out.mp4", b"v1-reviewed")
    recorded = qg.file_hash_of(old.file_path)

    # 原地精修：同一个路径，内容换成剪映导出的新版本
    Path(old.file_path).write_bytes(b"v2-edited-in-capcut")
    new_hash = qg.file_hash_of(old.file_path)
    assert new_hash != recorded

    out = pub.ingest_final_render(db_session, old, new_path=old.file_path)

    assert out["created"] is True, "同名同路径的原地精修必须被认成**新版本**"
    assert out["previous_hash"] == recorded, "旧版 hash 要取记录的那一份，不是现在的字节"
    assert out["previous_hash_source"] == "recorded_report"
    assert out["file_hash"] == new_hash
    assert out["video_out"].id != old.id
    assert out["video_out"].quality_report is None, "新版本要重跑质检"

    # ★ 反向对照：把文件换回**记录里那一份**内容 ⇒ 同一次调用又判"不是新版本"。
    #   这一步证明上面的 created=True 是**内容变化**引起的，而不是"这条入口只会新建"。
    Path(old.file_path).write_bytes(b"v1-reviewed")
    out2 = pub.ingest_final_render(db_session, old, new_path=old.file_path)
    assert out2["created"] is False
    assert out2["previous_hash"] == recorded
    assert out2["previous_hash_source"] == "recorded_report"


def test_reingest_reports_what_it_compared_against(db_session, tmp_path):
    """「比的是什么」要能读出来 —— 四种依据各自出现在该出现的地方，且优先级如下：

    ① 旧版**有**落盘报告 ⇒ 永远以报告里记录的那一份为准（``recorded_report``）；
    ② 旧版**没有**报告、新旧**不是**同一个文件 ⇒ 只能现读旧文件（``old_file``）；
    ③ 旧版**没有**报告、新旧**就是**同一个文件 ⇒ **承认无从比对**（``same_path_without_record``）；
    ④ 旧版**连文件路径都没有** ⇒ ``no_previous_file``。

    ⚠️ ②之所以排在①后面，是因为剪映重导会覆盖同一路径；只要有记录，记录永远更可信。
    """
    # ① 有报告（无论同路径与否）⇒ 一律取记录
    with_report = _publishable(db_session, tmp_path, "a.mp4", b"v1")
    recorded_a = qg.file_hash_of(with_report.file_path)
    o1 = pub.ingest_final_render(db_session, with_report,
                                 new_path=_file(tmp_path, "a_edited.mp4", b"v2"))
    assert o1["previous_hash_source"] == "recorded_report"
    assert o1["previous_hash"] == recorded_a

    Path(with_report.file_path).write_bytes(b"v1-in-place")     # 同路径、内容变
    now_on_disk = qg.file_hash_of(with_report.file_path)
    o1b = pub.ingest_final_render(db_session, with_report,
                                  new_path=with_report.file_path)
    assert o1b["previous_hash_source"] == "recorded_report"
    assert o1b["previous_hash"] == recorded_a, "同路径时必须取**记录**，不是现在的字节"
    assert o1b["previous_hash"] != now_on_disk, "……并且能与现场字节区分开"

    # ② 没有报告 + 不同文件 ⇒ 现读旧文件
    bare_path = _file(tmp_path, "bare.mp4", b"bare-v1")
    bare = _render(db_session, bare_path, quality=_no_hash_reports(), review=_review())
    o2 = pub.ingest_final_render(db_session, bare,
                                 new_path=_file(tmp_path, "bare2.mp4", b"bare-v2"))
    assert o2["previous_hash_source"] == "old_file"
    assert o2["previous_hash"] == qg.file_hash_of(bare_path)

    # ③ 没有报告 + 同一个文件 ⇒ 无从比对，previous_hash 为 None（不编"内容相同"）
    bare2_path = _file(tmp_path, "bare3.mp4", b"same-path-v1")
    bare2 = _render(db_session, bare2_path, quality=_no_hash_reports(), review=_review())
    Path(bare2_path).write_bytes(b"same-path-v2")
    o3 = pub.ingest_final_render(db_session, bare2, new_path=bare2_path)
    assert o3["created"] is True, "无从比对 ⇒ 按新版本入库，绝不静默当作'不是新版本'"
    assert o3["previous_hash_source"] == "same_path_without_record"
    assert o3["previous_hash"] is None

    # ④ 连文件路径都没有
    nofile = _render(db_session, "", quality=_no_hash_reports(), review=_review())
    o4 = pub.ingest_final_render(db_session, nofile,
                                 new_path=_file(tmp_path, "x.mp4", b"x"))
    assert o4["previous_hash_source"] == "no_previous_file"
    assert o4["previous_hash"] is None

    # 幂等命中时，note 里点名了比对依据（不让人以为"比过了"是含糊的）
    same = _publishable(db_session, tmp_path, "s.mp4", b"same-bytes")
    copy = _file(tmp_path, "s_copy.mp4", b"same-bytes")
    o5 = pub.ingest_final_render(db_session, same, new_path=copy)
    assert o5["created"] is False and o5["previous_hash_source"] == "recorded_report"
    assert "旧版落盘报告里记录的文件 hash" in o5["note"]


def _no_hash_reports() -> dict:
    """一份**没有** ``file_hash`` 的报告壳（旧到没有这一格的记录）。"""
    return {"technical": {"failed": [], "not_evaluated": [], "checks": {},
                          "file_hash": None},
            "business": {"failed": [], "not_evaluated": [], "detail": {}}}


# ================================================================== C 发布绑定 hash
def test_publish_binds_the_final_file_hash(db_session, tmp_path):
    vo = _publishable(db_session, tmp_path)
    out = pub.create_publication(db_session, vo, platform="抖音", account_id="acc-1",
                                 platform_video_id="7123", url="https://x/7123")
    pub_row = out["publication"]
    assert out["reused"] is False
    assert pub_row.file_hash == qg.file_hash_of(vo.file_path), "发布记录要指向**最终文件 hash**"
    assert pub_row.render_id == vo.id
    assert len(pub_row.id) == 36, "publication_id"


def test_publish_refuses_when_the_file_was_replaced_under_the_same_path(db_session, tmp_path):
    """★ T26 负例原形：「**尝试沿用旧 QA 和哈希发布**」。

    剪映重导通常**覆盖同一路径** ⇒ "路径没变"根本不构成证据，必须比 hash。
    """
    vo = _publishable(db_session, tmp_path, "out.mp4", b"v1-reviewed")
    # 精修后覆盖同一路径，内容变了
    Path(vo.file_path).write_bytes(b"v2-rendered-by-capcut")

    with pytest.raises(pub.PublicationError) as ei:
        pub.create_publication(db_session, vo, platform="抖音", account_id="acc-1",
                               platform_video_id="7123")
    assert ei.value.code == pub.STALE_RENDER
    assert "沿用旧 QA 和哈希发布" in ei.value.message
    assert db_session.query(Publication).count() == 0, "被拒就不该留下发布记录"

    # ★ 反向对照：把文件换回被审核的那一份内容 ⇒ 同一次调用又能成功。
    #    这一步证明上面的失败不是"任何情况都失败"，而是确实由 hash 不符引起。
    Path(vo.file_path).write_bytes(b"v1-reviewed")
    ok = pub.create_publication(db_session, vo, platform="抖音", account_id="acc-1",
                                platform_video_id="7123")
    assert ok["reused"] is False
    assert ok["publication"].file_hash == qg.file_hash_of(vo.file_path)


def test_publish_refuses_when_there_is_no_quality_report(db_session, tmp_path):
    path = _file(tmp_path, "o.mp4", b"x")
    vo = _render(db_session, path, quality=None, review=_review())
    with pytest.raises(pub.PublicationError) as ei:
        pub.create_publication(db_session, vo, platform="抖音", account_id="a",
                               platform_video_id="1")
    assert ei.value.code in (pub.STALE_RENDER, pub.PUBLISH_UNAPPROVED)


def test_publish_refuses_without_human_review(db_session, tmp_path):
    path = _file(tmp_path, "o.mp4", b"x")
    vo = _render(db_session, path, quality=_reports(path), review=None)
    with pytest.raises(pub.PublicationError) as ei:
        pub.create_publication(db_session, vo, platform="抖音", account_id="a",
                               platform_video_id="1")
    assert ei.value.code == pub.PUBLISH_UNAPPROVED
    assert "尚未人工复核" in ei.value.message


def test_publish_refuses_when_review_was_needs_fix(db_session, tmp_path):
    path = _file(tmp_path, "o.mp4", b"x")
    review = _review("NEEDS_FIX", checks={**_ALL_TRUE, qg.REVIEW_COLOR_TRUE: False},
                     reason="颜色失真", rejections=[{"item": qg.REVIEW_COLOR_TRUE,
                                                    "shot_id": "s1"}])
    vo = _render(db_session, path, quality=_reports(path), review=review)
    with pytest.raises(pub.PublicationError) as ei:
        pub.create_publication(db_session, vo, platform="抖音", account_id="a",
                               platform_video_id="1")
    assert ei.value.code == pub.PUBLISH_UNAPPROVED


def test_publish_refuses_when_technical_check_failed(db_session, tmp_path):
    path = _file(tmp_path, "o.mp4", b"x")
    vo = _render(db_session, path,
                 quality=_reports(path, tech_failed=(qg.TECHNICAL_CHECKS[0],)),
                 review=_review())
    with pytest.raises(pub.PublicationError) as ei:
        pub.create_publication(db_session, vo, platform="抖音", account_id="a",
                               platform_video_id="1")
    assert ei.value.code == pub.PUBLISH_UNAPPROVED


def test_publish_requires_platform_account_and_video_id(db_session, tmp_path):
    vo = _publishable(db_session, tmp_path)
    for missing in ({"platform": ""}, {"account_id": ""}, {"platform_video_id": ""}):
        kw = {"platform": "抖音", "account_id": "a", "platform_video_id": "1", **missing}
        with pytest.raises(pub.PublicationError) as ei:
            pub.create_publication(db_session, vo, **kw)
        assert ei.value.code == pub.INVALID_FIELD


# ================================================================== D 两次发布 / 指标
def test_same_file_published_to_two_accounts_is_two_publications(db_session, tmp_path):
    """★ T26 预期后半句：「两次发布拥有**独立 publication_id**」。

    ⚠️ 唯一键是契约 §3 明写的 ``(platform, account_id, platform_video_id)``，
    **不是**按文件去重 —— 原文「**同文件多次发布是不同 Publication**」。
    """
    vo = _publishable(db_session, tmp_path)
    a = pub.create_publication(db_session, vo, platform="抖音", account_id="acc-A",
                               platform_video_id="v-100")
    b = pub.create_publication(db_session, vo, platform="抖音", account_id="acc-B",
                               platform_video_id="v-200")
    assert a["publication"].id != b["publication"].id
    assert a["publication"].file_hash == b["publication"].file_hash, "同一个文件"
    assert a["publication"].account_id != b["publication"].account_id
    assert db_session.query(Publication).count() == 2


def test_metrics_do_not_mix_across_two_publications(db_session, tmp_path):
    """★ T26 预期：「指标**不混在作品 ID 上**」—— 两次发布的指标各自可算。"""
    vo = _publishable(db_session, tmp_path)
    a = pub.create_publication(db_session, vo, platform="抖音", account_id="acc-A",
                               platform_video_id="v-100")["publication"]
    b = pub.create_publication(db_session, vo, platform="抖音", account_id="acc-B",
                               platform_video_id="v-200")["publication"]
    db_session.add_all([
        Metrics(video_out_id=vo.id, publication_id=a.id, play=1000, like=50),
        Metrics(video_out_id=vo.id, publication_id=b.id, play=500, like=20),
    ])
    db_session.commit()

    def play_of(pid):
        rows = db_session.query(Metrics).filter(Metrics.publication_id == pid).all()
        return sum(r.play for r in rows)

    assert play_of(a.id) == 1000 and play_of(b.id) == 500
    assert pub.metrics_count_of(db_session, a.id) == 1
    assert pub.metrics_count_of(db_session, b.id) == 1


def test_repeat_submit_of_the_same_platform_video_is_idempotent(db_session, tmp_path):
    """契约 §11「幂等」：同一 (平台,账号,视频ID) 重复提交 ⇒ 返回原记录，不新增。"""
    vo = _publishable(db_session, tmp_path)
    first = pub.create_publication(db_session, vo, platform="抖音", account_id="a",
                                   platform_video_id="1")
    second = pub.create_publication(db_session, vo, platform="抖音", account_id="a",
                                    platform_video_id="1")
    assert second["reused"] is True
    assert second["publication"].id == first["publication"].id
    assert db_session.query(Publication).count() == 1


def test_platform_video_id_cannot_be_rebound_to_another_render(db_session, tmp_path):
    v1 = _publishable(db_session, tmp_path, "a.mp4", b"a")
    v2 = _publishable(db_session, tmp_path, "b.mp4", b"b")
    pub.create_publication(db_session, v1, platform="抖音", account_id="a",
                           platform_video_id="9")
    with pytest.raises(pub.PublicationError) as ei:
        pub.create_publication(db_session, v2, platform="抖音", account_id="a",
                               platform_video_id="9")
    assert ei.value.code == pub.PLATFORM_VIDEO_TAKEN


def test_metrics_cannot_be_attached_to_another_renders_publication(db_session, tmp_path):
    """H2：指标只能挂到**自己这条作品**的发布上，否则一次错配污染两条数据。"""
    v1 = _publishable(db_session, tmp_path, "a.mp4", b"a")
    v2 = _publishable(db_session, tmp_path, "b.mp4", b"b")
    p1 = pub.create_publication(db_session, v1, platform="抖音", account_id="a",
                                platform_video_id="1")["publication"]
    with pytest.raises(pub.PublicationError) as ei:
        pub.assert_publication_belongs(db_session, p1.id, v2.id)
    assert ei.value.code == pub.INVALID_FIELD
    # 正常方向仍然通过
    assert pub.assert_publication_belongs(db_session, p1.id, v1.id).id == p1.id


def test_unknown_publication_id_is_rejected(db_session, tmp_path):
    vo = _publishable(db_session, tmp_path)
    with pytest.raises(pub.PublicationError) as ei:
        pub.assert_publication_belongs(db_session, str(uuid.uuid4()), vo.id)
    assert ei.value.code == pub.INVALID_FIELD


def test_publications_listed_per_render(db_session, tmp_path):
    v1 = _publishable(db_session, tmp_path, "a.mp4", b"a")
    v2 = _publishable(db_session, tmp_path, "b.mp4", b"b")
    pub.create_publication(db_session, v1, platform="抖音", account_id="a",
                           platform_video_id="1")
    pub.create_publication(db_session, v1, platform="抖音", account_id="b",
                           platform_video_id="2")
    pub.create_publication(db_session, v2, platform="抖音", account_id="a",
                           platform_video_id="3")
    assert len(pub.list_publications(db_session, v1.id)) == 2
    assert len(pub.list_publications(db_session, v2.id)) == 1
    assert len(pub.list_publications(db_session)) == 3


# ================================================================== E API 层
def test_api_create_publication_returns_a_publication_id(db_session, tmp_path, client):
    vo = _publishable(db_session, tmp_path)
    r = client.post("/api/publish/publications", json={
        "final_render_id": vo.id, "platform": "抖音", "account_id": "acc-1",
        "platform_video_id": "7123", "link": "https://x/7123", "title": "银色项链"})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["publication_id"] and data["reused"] is False
    assert data["file_hash"] == qg.file_hash_of(vo.file_path)
    assert data["metrics_count"] == 0


def test_api_create_publication_409_when_the_render_is_stale(db_session, tmp_path, client):
    """★ 负例走 API：换过文件的成片 ⇒ 409 ``STALE_RENDER``（沿用旧 QA 和哈希发布被拒）。"""
    vo = _publishable(db_session, tmp_path, "out.mp4", b"v1")
    Path(vo.file_path).write_bytes(b"v2-edited")
    r = client.post("/api/publish/publications", json={
        "final_render_id": vo.id, "platform": "抖音", "account_id": "acc-1",
        "platform_video_id": "7123"})
    assert r.status_code == 409, r.text
    assert "STALE_RENDER" in r.text


def test_api_create_publication_409_when_not_reviewed(db_session, tmp_path, client):
    path = _file(tmp_path, "o.mp4", b"x")
    vo = _render(db_session, path, quality=_reports(path), review=None)
    r = client.post("/api/publish/publications", json={
        "final_render_id": vo.id, "platform": "抖音", "account_id": "a",
        "platform_video_id": "1"})
    assert r.status_code == 409 and "PUBLISH_UNAPPROVED" in r.text


def test_api_create_publication_400_when_video_id_missing(db_session, tmp_path, client):
    vo = _publishable(db_session, tmp_path)
    r = client.post("/api/publish/publications", json={
        "final_render_id": vo.id, "platform": "抖音", "account_id": "a"})
    assert r.status_code == 400 and "INVALID_FIELD" in r.text


def test_api_reingest_returns_a_new_version_with_cleared_reports(db_session, tmp_path, client):
    vo = _publishable(db_session, tmp_path, "out.mp4", b"v1")
    edited = _file(tmp_path, "edited.mp4", b"v2-edited")
    r = client.post(f"/api/publish/{vo.id}/reingest", json={"new_path": edited})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["created"] is True and data["video_out_id"] != vo.id
    assert data["quality_report"] is None and data["review_report"] is None


def test_api_mark_published_requires_the_platform_video_id(db_session, tmp_path, client):
    """旧入口也被同一套守卫接管 —— 不给自己留"沿用旧 QA 和哈希发布"的后门。"""
    vo = _publishable(db_session, tmp_path)
    r = client.post(f"/api/publish/{vo.id}/mark-published",
                    json={"platform": "抖音", "title": "t", "link": "l"})
    assert r.status_code == 400 and "INVALID_FIELD" in r.text

    ok = client.post(f"/api/publish/{vo.id}/mark-published", json={
        "platform": "抖音", "account_id": "acc-1", "platform_video_id": "88",
        "title": "t", "link": "l"})
    assert ok.status_code == 200, ok.text
    assert ok.json()["data"]["publication_id"]
    assert db_session.get(VideoOut, vo.id).status == "已发布"


def test_api_mark_published_409_on_a_stale_render(db_session, tmp_path, client):
    vo = _publishable(db_session, tmp_path, "out.mp4", b"v1")
    Path(vo.file_path).write_bytes(b"v2")
    r = client.post(f"/api/publish/{vo.id}/mark-published", json={
        "platform": "抖音", "account_id": "acc-1", "platform_video_id": "88"})
    assert r.status_code == 409 and "STALE_RENDER" in r.text


def test_api_two_accounts_two_publications_and_separate_metrics(db_session, tmp_path, client):
    """端到端：同一输出发两个账号 ⇒ 两个 publication_id；指标按发布各算。"""
    vo = _publishable(db_session, tmp_path)
    ids = []
    for acc, vid in (("acc-A", "v-100"), ("acc-B", "v-200")):
        r = client.post("/api/publish/publications", json={
            "final_render_id": vo.id, "platform": "抖音", "account_id": acc,
            "platform_video_id": vid})
        assert r.status_code == 200, r.text
        ids.append(r.json()["data"]["publication_id"])
    assert ids[0] != ids[1]

    for pid, play in zip(ids, (1000, 500)):
        r = client.post(f"/api/publish/{vo.id}/metrics",
                        json={"play": play, "like": 1, "publication_id": pid})
        assert r.status_code == 200, r.text

    listed = client.get("/api/publish/publications", params={"video_out_id": vo.id})
    assert len(listed.json()["data"]["items"]) == 2
    a = client.get("/api/publish/metrics", params={"publication_id": ids[0]}).json()
    b = client.get("/api/publish/metrics", params={"publication_id": ids[1]}).json()
    assert [m["play"] for m in a["data"]["items"]] == [1000]
    assert [m["play"] for m in b["data"]["items"]] == [500]


def test_api_metrics_reject_a_publication_of_another_render(db_session, tmp_path, client):
    v1 = _publishable(db_session, tmp_path, "a.mp4", b"a")
    v2 = _publishable(db_session, tmp_path, "b.mp4", b"b")
    p1 = pub.create_publication(db_session, v1, platform="抖音", account_id="a",
                                platform_video_id="1")["publication"]
    r = client.post(f"/api/publish/{v2.id}/metrics",
                    json={"play": 1, "publication_id": p1.id})
    assert r.status_code == 400 and "INVALID_FIELD" in r.text


# ================================================================== F 陈旧输入（跨 T35 判据面）
def test_reingest_then_publish_requires_a_fresh_review(db_session, tmp_path):
    """★ 把 T26 与 T35 缝在一起的那条缝：

    精修 → 重新入库（新版本）→ **未重审就想发布** ⇒ 被拒。
    这正是 C-03 原句「**不能用精修前的时间轴假装实际发布版本**」的可执行形态。
    """
    old = _publishable(db_session, tmp_path, "out.mp4", b"v1-reviewed")
    new = pub.ingest_final_render(
        db_session, old, new_path=_file(tmp_path, "edited.mp4", b"v2-edited"))["video_out"]

    with pytest.raises(pub.PublicationError) as ei:
        pub.create_publication(db_session, new, platform="抖音", account_id="a",
                               platform_video_id="v-1")
    assert ei.value.code == pub.PUBLISH_UNAPPROVED

    # 重审之后才能发 —— 且绑定的是**新文件**的 hash
    new.quality_report = _reports(new.file_path)
    new.review_report = _review(file_hash=qg.file_hash_of(new.file_path))
    db_session.commit()
    ok = pub.create_publication(db_session, new, platform="抖音", account_id="a",
                                platform_video_id="v-1")
    assert ok["publication"].file_hash == qg.file_hash_of(new.file_path)
    assert ok["publication"].file_hash != qg.file_hash_of(old.file_path)
