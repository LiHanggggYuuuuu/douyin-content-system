"""P4 批次 4 单测：API 形状与闸门（契约 §11）。

只测**接口层**的行为：媒体只按 id 出、异步拆解命中缓存复用、
门槛没过的版本能不能被"启用"、状态迁移要不要人和理由。

**刻意不在这里跑媒体链路**（ffprobe/Whisper/VLM）—— 那是批次 2b 与 `p4_5` 脚本的活。
真跑链路会让"接口闸门对不对"和"模型今天稳不稳"混在一起。
需要拆解行的地方直接落库造行；"有没有真提交一次跑"改看**作业表**
（P4 批次 5 之前这里断言的是 `task_queue.submit` 的 monkeypatch 调用，
拆解迁到持久作业中心后那个提交点已不存在）。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import models
from app.database import engine
from app.main import app
from app.services import job_runtime
from app.services.multimodal import contracts as C, source, store, timeline

from p22_fixtures import _ensure_schema, db_session  # noqa: F401

# 拆解迁到持久作业中心之后，用例的"有没有真提交一次跑"是靠**数作业行**答的，
# 所以作业三张表也必须每个用例清干净 —— 否则上一个用例留下的作业会让
# "命中缓存时不得产生作业"这条断言变成假红（数到了别人的作业）。
P4_TABLES = ("job_artifacts", "job_stages", "jobs",
             "template_transitions", "template_versions", "template_families",
             "evidence_items", "breakdown_versions", "reference_videos", "tasks")


@pytest.fixture(autouse=True)
def clean_tables(tmp_path):
    def wipe() -> None:
        with engine.begin() as conn:
            for t in P4_TABLES:
                conn.exec_driver_sql(f'DELETE FROM "{t}"')

    wipe()
    # 受管导入目录也清干净，免得上个用例投放的文件影响"未就位"的断言
    import shutil
    for p in source.import_dir().glob("*"):
        shutil.rmtree(p) if p.is_dir() else p.unlink()
    yield
    wipe()


@pytest.fixture
def client():
    # 不进入 with ⇒ 不跑 lifespan（schema 由 fixture 建好，避免重复迁移开销）
    return TestClient(app)


def _media_file(tmp_path, name="SYN-X1.mp4") -> str:
    """一个"存在但 ffprobe 读不了"的文件 —— 正好用来验"探测失败不编 0"。"""
    p = tmp_path / name
    p.write_bytes(b"\x00\x00\x00\x18ftypmp42not-a-real-video")
    return str(p)


def _seed_reference(db, *, vid="SYN-X1", author="auth-A", media=None,
                    is_synthetic=True, sha="abc") -> models.ReferenceVideo:
    return store.ensure_reference(
        db, platform="douyin", platform_video_id=vid, title=f"夹具 {vid}",
        author_id=author, media_path=media, media_sha256=sha,
        is_synthetic=is_synthetic)


def _seed_breakdown(db, ref, tmp_path, *, input_version=1, spoken="链身是 925 纯银",
                    with_evidence=True, vision=True):
    art = tmp_path / "art.bin"
    if not art.exists():
        art.write_bytes(b"artifact")
    ev = []
    if with_evidence:
        ev = [
            C.Evidence(kind="SPOKEN", start_ms=500, end_ms=2500, artifact_id=str(art),
                       text=spoken, producer_version="faster-whisper:small/cpu",
                       evidence_id=f"ev-{ref.id[:6]}-spk"),
            C.Evidence(kind="VISUAL", start_ms=0, end_ms=3000, artifact_id=str(art),
                       text="银色金属项链特写", producer_version="qwen3-vl-flash",
                       evidence_id=f"ev-{ref.id[:6]}-vis"),
            C.Evidence(kind="ONSCREEN_TEXT", start_ms=0, end_ms=3000, artifact_id=str(art),
                       text="同款链接在评论区 / 视频由AI生成", producer_version="qwen3-vl-flash",
                       evidence_id=f"ev-{ref.id[:6]}-txt"),
        ]
    seg = C.Segment(
        segment_id="seg-01", start_ms=0, end_ms=3000, spoken_text=spoken,
        onscreen_text="同款链接在评论区 / 视频由AI生成",
        visual_description="银色金属项链特写", role="HOOK",
        claimed_benefits=C.claimed_benefits(spoken),
        evidence_ids=tuple(e.evidence_id for e in ev))
    bd = timeline.Breakdown(
        reference_id=ref.id, duration_ms=3000, status="DONE",
        transcript_status="OK", transcript_error=None,
        vision_status="OK" if vision else "FAILED",
        vision_error=None if vision else "注入：观测器报错",
        segments=(seg,), unresolved=(), evidence=tuple(ev),
        producer_versions={"input_version": input_version, "role_basis": "rule"},
        input_hash=timeline.input_hash_for(media_sha256=ref.media_sha256 or "abc",
                                          input_version=input_version, with_vision=vision),
        model_version="qwen3-vl-flash", prompt_version="p4-vision-v1")
    if ev:
        store.save_evidence(db, ref.id, bd.evidence)
    row, _ = store.save_breakdown(db, bd)
    return row


# ================================================================== 参考视频 / acquire

def test_create_reference_is_idempotent_by_platform_video_id(client, db_session):
    body = {"platform": "douyin", "platform_video_id": "SYN-X1", "author_id": "a",
            "is_synthetic": True}
    r1 = client.post("/api/v1/references", json=body)
    r2 = client.post("/api/v1/references", json=body)
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json()["reference"]["id"] == r2.json()["reference"]["id"]
    assert r1.json()["reference"]["rights_scope"] == "reference"


def test_acquire_unavailable_keeps_metadata(client, db_session):
    """契约 §11："获取失败**可保留元数据**" —— 没导入文件时，已知事实必须留着。"""
    with db_session as db:
        ref = _seed_reference(db, vid="SYN-NOFILE")
        db.commit()
        ref_id = ref.id
    r = client.post(f"/api/v1/references/{ref_id}/acquire", json={})
    assert r.status_code == 200
    data = r.json()
    assert data["state"] == "UNAVAILABLE"      # **不是 FAILED**
    assert data["media_path"] is None
    assert data["reference"]["title"] == "夹具 SYN-NOFILE"
    assert data["reference"]["author_id"] == "auth-A"


def test_acquire_places_media_and_computes_fingerprint(client, db_session, tmp_path):
    with db_session as db:
        ref = _seed_reference(db, vid="SYN-X1")
        db.commit()
        ref_id = ref.id
    source.place_media("SYN-X1", _media_file(tmp_path))
    data = client.post(f"/api/v1/references/{ref_id}/acquire", json={}).json()
    assert data["state"] == "ACQUIRED"
    assert len(data["media_sha256"]) == 64
    # ⚠️ ffprobe 读不了这个假文件 ⇒ duration 必须是 None（未知记 null，不记 0）
    assert data["duration_ms"] is None
    assert data["probe_ok"] is False

    again = client.post(f"/api/v1/references/{ref_id}/acquire", json={}).json()
    assert again["state"] == "ALREADY_AVAILABLE"


def test_list_references_shows_media_availability(client, db_session):
    with db_session as db:
        _seed_reference(db, vid="SYN-HAVE", media="C:/not/here.mp4")
        _seed_reference(db, vid="SYN-ANON", author="b", is_synthetic=False)
        db.commit()
    items = client.get("/api/v1/references").json()["items"]
    by_vid = {i["platform_video_id"]: i for i in items}
    assert by_vid["SYN-HAVE"]["media_available"] is False   # 路径存在但文件不在
    assert by_vid["SYN-ANON"]["is_synthetic"] is False


# ================================================================== 拆解（异步）

def test_breakdown_requires_media(client, db_session):
    with db_session as db:
        ref = _seed_reference(db, vid="SYN-NOMEDIA")
        db.commit()
        ref_id = ref.id
    r = client.post(f"/api/v1/references/{ref_id}/breakdown", json={})
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "MEDIA_NOT_AVAILABLE"


def _place_and_acquire(client, tmp_path, vid) -> None:
    """把媒体投进受管导入目录**并调用 acquire**（后者才会把 media_path 填上）。

    ⚠️ 这一步不能省：接口刻意**不**在 media_path 为空时自动去导入目录里找。
    否则"媒体是否已就位"这个可查询状态就没意义了 —— 界面再也显示不出
    "还没导入"，而这正是 `POST /acquire` 存在的理由。
    """
    source.place_media(vid, _media_file(tmp_path, f"{vid}.mp4"))
    with db_session_acquire() as db:
        ref = _ref_by_vid(db, vid)
        client.post(f"/api/v1/references/{ref.id}/acquire", json={})


def db_session_acquire():
    from app.database import SessionLocal
    return SessionLocal()


def _ref_by_vid(db, vid):
    from sqlalchemy import select
    return db.execute(select(models.ReferenceVideo).where(
        models.ReferenceVideo.platform_video_id == vid)).scalar_one()


def _breakdown_jobs() -> list:
    """作业表里的拆解作业（新→旧）。

    旧版用例靠 monkeypatch `task_queue.submit` 来数"提交了几次"；
    拆解迁到持久作业中心后，那个提交点已不存在 —— 于是"有没有真提交一次跑"
    改由**作业表**回答。这比数 monkeypatch 调用更强：它数的是持久化的事实，
    monkeypatch 一旦没命中（例如函数被改名）就永远数到 0 而用例照样绿。
    """
    return [j for j in job_runtime.get_store().list_jobs(limit=200)
            if j.type == "breakdown"]


def test_breakdown_reuses_existing_version_by_input_hash(client, db_session, tmp_path):
    """契约 §11：**命中 hash 缓存可复用** —— 复用就不该再占一次跑。

    ⚠️ 准备顺序有讲究：`acquire` 会**重算 media_sha256**，
    所以必须"先就位、再按真实指纹造拆解行"，否则两边的 hash 天然对不上
    （这个顺序本身也说明：指纹是 acquire 那一刻确定的，不是登记时猜的）。
    """
    with db_session as db:
        ref = _seed_reference(db, vid="SYN-X1")
        db.commit()
        ref_id = ref.id
    _place_and_acquire(client, tmp_path, "SYN-X1")
    with db_session as db:
        ref = db.get(models.ReferenceVideo, ref_id)
        assert ref.media_sha256, "acquire 之后必须已经有真实指纹"
        _seed_breakdown(db, ref, tmp_path, input_version=1)
        db.commit()

    r = client.post(f"/api/v1/references/{ref_id}/breakdown", json={"input_version": 1})
    assert r.status_code == 200
    data = r.json()
    assert data["reused"] is True and data["job_id"] is None
    assert data["breakdown_id"]
    assert _breakdown_jobs() == [], "命中缓存时不得再产生一条拆解作业"


def test_breakdown_submits_job_when_not_cached(client, db_session, tmp_path):
    with db_session as db:
        ref = _seed_reference(db, vid="SYN-X1")
        db.commit()
        ref_id = ref.id
    _place_and_acquire(client, tmp_path, "SYN-X1")

    data = client.post(f"/api/v1/references/{ref_id}/breakdown",
                       json={"input_version": 3}).json()
    assert data["reused"] is False
    assert isinstance(data["job_id"], str) and data["job_id"], "未命中缓存必须产出作业号"
    # 返回里带着作业号就得能**直接拿它去查**，否则前端只能猜（这正是旧 task_id 的问题）
    assert data["job_status"] == "QUEUED"
    assert data["poll"] == f"/api/v1/jobs/{data['job_id']}"

    jobs = _breakdown_jobs()
    assert len(jobs) == 1
    view = jobs[0]
    assert view.id == data["job_id"]
    assert view.status == "QUEUED", "循环关着（conftest 默认）⇒ 作业只能停在待办"
    # payload 只放"做什么"：路径与指纹由 handler 从库现取，所以这里**不该**有路径
    assert view.input_payload["reference_id"] == ref_id
    assert view.input_payload["input_version"] == 3
    assert view.input_payload["with_vision"] is True
    assert "media_path" not in view.input_payload

    # 幂等键 = 输入指纹 ⇒ 同一份输入再提交一次复用**同一条**作业，
    # 而不是又排一次队（否则每点一次按钮就多跑一次 45s 的活）
    again = client.post(f"/api/v1/references/{ref_id}/breakdown",
                        json={"input_version": 3}).json()
    assert again["job_id"] == data["job_id"]
    assert len(_breakdown_jobs()) == 1


def test_two_references_with_identical_media_do_not_share_a_job(client, db_session,
                                                               tmp_path):
    """⚠️ **两条参考视频的媒体字节相同时，作业不得互相串**（迁移后实测到的真缺陷）。

    幂等键曾经只用 `input_hash`（= `sha256 + input_version + with_vision`），
    而 `jobs` 上有 `UNIQUE(type, idempotency_key)`。于是：
    给 B 提交拆解 ⇒ `create()` 撞键 ⇒ **返回了 A 那条已成功的作业** ⇒
    接口回 `reused: false` + 一个 job_id，调用方轮询后读到的却是 **A 的 `breakdown_id`**。
    等于把 A 的证据挂到 B 上，而界面上一切正常（这正是它危险的地方）。

    这不是臆想的场景：同一条片子登记两次、或把文件重新导入一份，`media_sha256`
    就会完全相同 —— `acquire` 按**内容**算指纹，两条 ref 本来就是同一个字节流。
    """
    with db_session as db:
        ref_a = _seed_reference(db, vid="SYN-DUP-A", author="auth-A")
        ref_b = _seed_reference(db, vid="SYN-DUP-B", author="auth-B")
        db.commit()
        id_a, id_b = ref_a.id, ref_b.id
    # 同一个文件投入受管目录、分别 acquire ⇒ 两条 ref 拿到**同一个 sha256**
    blob = _media_file(tmp_path, "same.mp4")
    source.place_media("SYN-DUP-A", blob)
    client.post(f"/api/v1/references/{id_a}/acquire", json={})
    source.place_media("SYN-DUP-B", blob)
    client.post(f"/api/v1/references/{id_b}/acquire", json={})
    with db_session as db:
        sha_a = db.get(models.ReferenceVideo, id_a).media_sha256
        sha_b = db.get(models.ReferenceVideo, id_b).media_sha256
    assert sha_a and sha_a == sha_b, "前置：两条 ref 的媒体指纹必须真的相同"

    first = client.post(f"/api/v1/references/{id_a}/breakdown",
                        json={"input_version": 1}).json()
    second = client.post(f"/api/v1/references/{id_b}/breakdown",
                         json={"input_version": 1}).json()

    assert first["job_id"] != second["job_id"], "同内容不同 ref ⇒ 必须是两条作业"
    assert second.get("job_reused") is False, "B 的这条是新建的，不是复用 A 的"
    # 作业 payload 必须指向各自的 ref —— 串了就说明键还是不够
    by_id = {j.id: j for j in _breakdown_jobs()}
    assert by_id[first["job_id"]].input_payload["reference_id"] == id_a
    assert by_id[second["job_id"]].input_payload["reference_id"] == id_b
    # 同一条 ref 再提交一次 ⇒ 这时才该复用（幂等仍然成立）
    again = client.post(f"/api/v1/references/{id_b}/breakdown",
                        json={"input_version": 1}).json()
    assert again["job_id"] == second["job_id"] and again["job_reused"] is True
    assert len(_breakdown_jobs()) == 2


def test_breakdown_force_bypasses_version_cache(client, db_session, tmp_path):
    """`force` 的第一层作用：**即使已有同指纹版本也照样重拆**。

    ⚠️ 准备顺序：必须 acquire 之后再造行，否则这条"已存在版本"根本对不上指纹，
    用例会因为"缓存本来没命中"而绿 —— 那不是在测 force。
    """
    with db_session as db:
        ref = _seed_reference(db, vid="SYN-X1")
        db.commit()
        ref_id = ref.id
    _place_and_acquire(client, tmp_path, "SYN-X1")
    with db_session as db:
        ref = db.get(models.ReferenceVideo, ref_id)
        _seed_breakdown(db, ref, tmp_path, input_version=1)
        db.commit()

    # 对照：同样的请求、不加 force ⇒ 命中缓存且**不建作业**（证明缓存真的命中了）
    control = client.post(f"/api/v1/references/{ref_id}/breakdown",
                          json={"input_version": 1}).json()
    assert control["reused"] is True and control["job_id"] is None
    assert _breakdown_jobs() == []

    forced = client.post(f"/api/v1/references/{ref_id}/breakdown",
                         json={"input_version": 1, "force": True}).json()
    assert forced["reused"] is False
    assert isinstance(forced["job_id"], str) and forced["job_id"]
    # 同一份输入指纹 ⇒ 必须换不了 hash；变了就说明 force 动了不该动的东西
    assert forced["input_hash"] == control["input_hash"]
    assert [j.id for j in _breakdown_jobs()] == [forced["job_id"]]


def test_breakdown_force_changes_idempotency_key(client, db_session, tmp_path):
    """`force` 的第二层作用：**换掉幂等键**。

    这一层单独测，因为它和上一层会互相掩盖：上一层的对照走的是"版本缓存短路"，
    压根没建过作业，所以"force 不换键"这个故障在那边**红不出来**。
    要让它红得出来，必须让表里**先有一条同键作业**——否则不管换不换键都会新建。

    不换键的后果不是报错，是**静默**：返回 200 还带个作业号，只不过作业号是旧的，
    界面上那个「重新拆一次」按钮变成一个什么都不做的空操作。
    """
    with db_session as db:
        ref = _seed_reference(db, vid="SYN-X1")
        db.commit()
        ref_id = ref.id
    _place_and_acquire(client, tmp_path, "SYN-X1")

    first = client.post(f"/api/v1/references/{ref_id}/breakdown",
                        json={"input_version": 1}).json()
    assert first["reused"] is False and first["job_id"]
    j1 = first["job_id"]

    # 幂等：同输入再提交一次复用同一条作业（不是又排一次队）
    same = client.post(f"/api/v1/references/{ref_id}/breakdown",
                       json={"input_version": 1}).json()
    assert same["reused"] is False and same["job_id"] == j1
    assert len(_breakdown_jobs()) == 1

    forced = client.post(f"/api/v1/references/{ref_id}/breakdown",
                         json={"input_version": 1, "force": True}).json()
    assert forced["reused"] is False
    assert forced["job_id"] != j1, "force 必须换幂等键，否则会被静默去重回旧作业"
    assert sorted(j.id for j in _breakdown_jobs()) == sorted([j1, forced["job_id"]])


def test_force_idempotency_key_fits_the_jobs_column(client, db_session, tmp_path):
    """`force` 换出来的幂等键必须**放得进 `jobs.idempotency_key`**。

    ⚠️ 这条是 2026-10-03 在**真 PG** 上撞出来的：`force=true` 提交拆解返回 **500**，
    堆栈是 `StringDataRightTruncation ... 值太长了(128)` —— 键实际 144 字符：

        f"{reference_id}:{expected}:force:{uuid4()}" = 36 + 1 + 64 + 7 + 36

    **旧用例为什么红不出来**：隔离测试跑 SQLite，而 SQLite **不校验 VARCHAR 长度**，
    144 字符照样写进去 ⇒ 全套用例绿、线上必炸。这是"测试环境比生产宽松"的老坑。

    所以这里**不写死 128**，而是从模型的列定义取真值（写死的数字一定会烂、烂了没信号）。
    另配一条**反向对照**：证明不收缩的原始键确实超宽，否则这条用例是空断言。
    """
    from uuid import uuid4

    from sqlalchemy import select

    col = models.Job.__table__.c.idempotency_key
    limit = col.type.length
    assert isinstance(limit, int) and limit > 0, "列宽必须是具体数字，否则这条用例没有约束力"

    with db_session as db:
        ref = _seed_reference(db, vid="SYN-KEY-LEN")
        db.commit()
        ref_id = ref.id
    _place_and_acquire(client, tmp_path, "SYN-KEY-LEN")

    # 反向对照：按旧写法拼出来的原始键**确实**超宽 —— 否则下面断言的都是小事
    raw = f"{ref_id}:{'a' * 64}:force:{uuid4()}"
    assert len(raw) > limit, (
        f"原始键只有 {len(raw)} 字符、没超过列宽 {limit} ⇒ 这条用例证明不了任何事")

    resp = client.post(f"/api/v1/references/{ref_id}/breakdown",
                       json={"input_version": 1, "force": True})
    assert resp.status_code == 200, f"force 提交不该 5xx：{resp.status_code} {resp.text}"

    from app.database import SessionLocal
    with SessionLocal() as s:
        keys = s.execute(select(models.Job.idempotency_key)).scalars().all()
    assert keys, "force 提交必须真的建了一条作业（否则下面在空集上断言）"
    for k in keys:
        assert len(k) <= limit, f"幂等键 {len(k)} 字符 > 列宽 {limit}：真库上这一条会 500"

    # force 两次必须得到**不同**作业：收窄键不能把两次重拆并成一次
    second = client.post(f"/api/v1/references/{ref_id}/breakdown",
                         json={"input_version": 1, "force": True}).json()
    assert second["job_id"] != resp.json()["job_id"], "两次 force 被并成了同一条作业"


# ================================================================== 时间轴视图

def test_breakdown_view_separates_observation_inference_and_unresolved(
        client, db_session, tmp_path):
    """关卡原文：界面要能告诉人"哪些是观察、哪些是推断、哪些是未决"。"""
    with db_session as db:
        ref = _seed_reference(db, vid="SYN-X1")
        db.commit()
        row = _seed_breakdown(db, ref, tmp_path)
        db.commit()
        bid = row.id
    view = client.get(f"/api/v1/breakdowns/{bid}").json()
    seg = view["segments"][0]

    # 观察：看到/听到的，并标明每项来自哪类证据
    assert seg["observation"]["spoken_text"].startswith("链身是 925")
    assert seg["observation"]["sources"]["spoken_text"] is True
    assert seg["observation"]["sources"]["visual_description"] is True
    # 推断：角色必须带 role_basis，否则界面会把"规则给的"读成"看清了"
    assert seg["inference"]["role"] == "HOOK"
    assert seg["inference"]["role_basis"] == "rule"
    assert seg["inference"]["claims_scope"] == "reference_only"
    assert "925纯银" in seg["inference"]["claimed_benefits"]
    # 未决：结构在，没东西时是空
    assert "uncertainties" in seg["unresolved"]
    assert view["counts"]["segments"] == 1
    assert view["counts"]["by_kind"]["SPOKEN"] == 1
    assert view["breakdown"]["transcript_succeeded"] is True
    assert view["breakdown"]["vision_usable"] is True


def test_breakdown_view_marks_hypothesis(client, db_session, tmp_path):
    """空证据的条目只能是 hypothesis，**不计共性** —— 界面必须能标出来。"""
    with db_session as db:
        ref = _seed_reference(db, vid="SYN-X1")
        db.commit()
        row = _seed_breakdown(db, ref, tmp_path, with_evidence=False)
        db.commit()
        bid = row.id
    view = client.get(f"/api/v1/breakdowns/{bid}").json()
    assert view["segments"][0]["is_hypothesis"] is True
    assert view["counts"]["hypotheses"] == 1
    assert view["counts"]["evidence"] == 0


def test_breakdown_view_reports_failed_vision_as_not_usable(client, db_session, tmp_path):
    """`vision_status=FAILED` ⇒ `vision_usable=False`（"没看到"≠"画面里没有"）。"""
    with db_session as db:
        ref = _seed_reference(db, vid="SYN-X1")
        db.commit()
        row = _seed_breakdown(db, ref, tmp_path, vision=False)
        db.commit()
        bid = row.id
    view = client.get(f"/api/v1/breakdowns/{bid}").json()
    assert view["breakdown"]["vision_usable"] is False
    assert view["breakdown"]["vision_status"] == "FAILED"


def test_breakdown_404(client):
    r = client.get("/api/v1/breakdowns/does-not-exist")
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "BREAKDOWN_NOT_FOUND"


# ================================================================== 媒体（只按 id）

def test_media_endpoint_404_before_acquire(client, db_session):
    with db_session as db:
        ref = _seed_reference(db, vid="SYN-X1")
        db.commit()
        ref_id = ref.id
    r = client.get(f"/api/v1/references/{ref_id}/media")
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "MEDIA_NOT_AVAILABLE"


def test_media_endpoint_serves_placed_file(client, db_session, tmp_path):
    with db_session as db:
        ref = _seed_reference(db, vid="SYN-X1")
        db.commit()
        ref_id = ref.id
    source.place_media("SYN-X1", _media_file(tmp_path))
    client.post(f"/api/v1/references/{ref_id}/acquire", json={})
    r = client.get(f"/api/v1/references/{ref_id}/media")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("video/mp4")


def test_frame_endpoint_rejects_evidence_of_another_reference(client, db_session, tmp_path):
    """⚠️ 越权闸门：改一个 id 不得读到**别的**参考视频的画面。"""
    img = tmp_path / "frame.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    with db_session as db:
        a = _seed_reference(db, vid="SYN-A")
        b = _seed_reference(db, vid="SYN-B")
        db.commit()
        from app.services.multimodal import contracts as _C
        db.add(models.EvidenceItem(
            id="ev-cross", reference_id=b.id, kind="VISUAL", start_ms=0, end_ms=1,
            artifact_id=str(img), text="x", producer_version="t", review_state="AUTO"))
        db.commit()
        a_id = a.id
    r = client.get(f"/api/v1/references/{a_id}/frames/ev-cross")
    assert r.status_code == 404, "属于另一条参考视频的证据不得被读到"
    assert r.json()["detail"]["code"] == "EVIDENCE_NOT_FOUND"


def test_frame_endpoint_rejects_non_image_artifact(client, db_session, tmp_path):
    """帧端点只提供取样帧 —— 不许借它把媒体本体换个路由读出来。"""
    media = tmp_path / "m.mp4"
    media.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    with db_session as db:
        ref = _seed_reference(db, vid="SYN-A")
        db.commit()
        db.add(models.EvidenceItem(
            id="ev-media", reference_id=ref.id, kind="VISUAL", start_ms=0, end_ms=1,
            artifact_id=str(media), text="x", producer_version="t", review_state="AUTO"))
        db.commit()
        ref_id = ref.id
    r = client.get(f"/api/v1/references/{ref_id}/frames/ev-media")
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "NOT_AN_IMAGE"


# ================================================================== 模板族（内容键幂等）
#
# 为什么这几条是必需的：`extract` 要求族已存在，若"建族"只能靠直连 store，
# 那么全新库上**界面上永远出不了第一版模板** —— 关卡那句
# "人能点开模板里的每个关键判断"就无从达成。所以建族必须是一条能被 HTTP 打到、
# 且**幂等键 = 内容键**的路。


def test_family_create_is_idempotent_by_content_key(client):
    body = {"category": "配饰", "mechanism": "佩戴体验", "presentation": "口播+特写"}
    r1 = client.post("/api/v1/template-families", json=body)
    r2 = client.post("/api/v1/template-families", json=body)
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json()["created"] is True
    assert r2.json()["created"] is False, "同内容键再建一次不许长出新族"
    assert r1.json()["family"]["id"] == r2.json()["family"]["id"]


def test_family_same_name_different_key_makes_two_families(client):
    """T17："模板名不是唯一键" —— 名字一样但内容键不同，就是两个族。"""
    a = client.post("/api/v1/template-families", json={
        "category": "配饰", "mechanism": "佩戴体验", "presentation": "口播+特写",
        "name": "同一个名字"}).json()
    b = client.post("/api/v1/template-families", json={
        "category": "食品", "mechanism": "口感描述", "presentation": "口播+特写",
        "name": "同一个名字"}).json()
    assert a["family"]["id"] != b["family"]["id"]
    assert client.get("/api/v1/template-families").json()["count"] == 2


def test_family_rename_does_not_create_new_family(client):
    """改名只动标签：族数不变、内容键不变（改名的正确出口是 PATCH，不是再建一个）。"""
    fam = client.post("/api/v1/template-families", json={
        "category": "配饰", "mechanism": "佩戴体验", "presentation": "口播+特写"}).json()["family"]
    r = client.patch(f"/api/v1/template-families/{fam['id']}", json={"name": "改过的名字"})
    assert r.status_code == 200
    assert r.json()["family"]["name"] == "改过的名字"
    listed = client.get("/api/v1/template-families").json()
    assert listed["count"] == 1, "改名不得产生新族"
    assert listed["items"][0]["group_key"] == {
        "category": "配饰", "mechanism": "佩戴体验", "presentation": "口播+特写"}


def test_family_rename_404_for_unknown(client):
    r = client.patch("/api/v1/template-families/nope", json={"name": "x"})
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "FAMILY_NOT_FOUND"


def test_family_name_defaults_to_content_key(client):
    fam = client.post("/api/v1/template-families", json={
        "category": "配饰", "mechanism": "佩戴体验", "presentation": "口播+特写"}).json()["family"]
    assert fam["name"] == "配饰·佩戴体验·口播+特写"


# ================================================================== 模板抽取

def _family(db, name="配饰·佩戴体验·口播+特写", category="配饰",
            mechanism="佩戴体验", presentation="口播+特写"):
    row, _ = store.ensure_template_family(
        db, name=name, category=category, mechanism=mechanism,
        presentation=presentation, note=None)
    return row


def _ten_samples(db, tmp_path):
    """T17 规格形状：10 条独立视频 / 作者 4-3-3。"""
    authors = ["a"] * 4 + ["b"] * 3 + ["c"] * 3
    ids = []
    for i in range(10):
        ref = _seed_reference(db, vid=f"SYN-S{i + 1:02d}", author=authors[i],
                              is_synthetic=True)
        db.flush()
        row = _seed_breakdown(db, ref, tmp_path)
        ids.append(row.id)
    return ids


def test_extract_returns_observation_when_gate_not_met(client, db_session, tmp_path):
    with db_session as db:
        fam = _family(db)
        ref = _seed_reference(db, vid="SYN-X1")
        db.flush()
        bid = _seed_breakdown(db, ref, tmp_path).id
        db.commit()
        fam_id = fam.id
    data = client.post(f"/api/v1/template-groups/{fam_id}/extract",
                       json={"sample_ids": [bid]}).json()
    assert data["version"]["status"] == "OBSERVATION"
    assert data["is_observation"] is True
    assert data["version"]["body"]["required"] == []
    assert len(data["version"]["limitations"]) >= 3
    assert data["draft"]["strong_features"]          # 特征本身可能达标
    assert data["draft"]["required_features"] == []  # 但这一版不敢当硬要求


def test_extract_creates_candidate_when_all_gates_met(client, db_session, tmp_path):
    with db_session as db:
        fam = _family(db)
        ids = _ten_samples(db, tmp_path)
        db.commit()
        fam_id = fam.id
    data = client.post(f"/api/v1/template-groups/{fam_id}/extract",
                       json={"sample_ids": ids}).json()
    assert data["version"]["status"] == "CANDIDATE"
    assert data["version"]["evidence_summary"]["unique_videos"] == 10
    assert data["version"]["evidence_summary"]["diversity"]["distribution"] == {
        "a": 4, "b": 3, "c": 3}
    assert data["version"]["body"]["required"], "门槛过了才允许有 required"


def test_extract_rejects_two_versions_of_the_same_reference(client, db_session, tmp_path):
    """⚠️ 同一条视频的两个版本不得算两条样本 —— 否则 unique_videos 虚高、门槛被放过。"""
    with db_session as db:
        fam = _family(db)
        ref = _seed_reference(db, vid="SYN-X1")
        db.flush()
        v1 = _seed_breakdown(db, ref, tmp_path, input_version=1)
        v2 = _seed_breakdown(db, ref, tmp_path, input_version=2)
        db.commit()
        fam_id, ids = fam.id, [v1.id, v2.id]
    r = client.post(f"/api/v1/template-groups/{fam_id}/extract", json={"sample_ids": ids})
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "BAD_SAMPLES"


def test_extract_rejects_duplicate_ids(client, db_session, tmp_path):
    with db_session as db:
        fam = _family(db)
        ref = _seed_reference(db, vid="SYN-X1")
        db.flush()
        bid = _seed_breakdown(db, ref, tmp_path).id
        db.commit()
        fam_id = fam.id
    r = client.post(f"/api/v1/template-groups/{fam_id}/extract",
                    json={"sample_ids": [bid, bid]})
    assert r.status_code == 422


def test_extract_rejects_empty_sample_list(client, db_session):
    with db_session as db:
        fam = _family(db)
        db.commit()
        fam_id = fam.id
    r = client.post(f"/api/v1/template-groups/{fam_id}/extract", json={"sample_ids": []})
    assert r.status_code == 422, "空样本集必须被参数校验挡下（没有样本就没有分母）"


def test_extract_404_for_unknown_family(client):
    r = client.post("/api/v1/template-groups/nope/extract", json={"sample_ids": ["x"]})
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "FAMILY_NOT_FOUND"


# ================================================================== 状态迁移闸门

def _observation_version(client, db_session, tmp_path):
    with db_session as db:
        fam = _family(db)
        ref = _seed_reference(db, vid="SYN-X1")
        db.flush()
        bid = _seed_breakdown(db, ref, tmp_path).id
        db.commit()
        fam_id = fam.id
    data = client.post(f"/api/v1/template-groups/{fam_id}/extract",
                       json={"sample_ids": [bid]}).json()
    return data["version"]["id"], data["version"]["version"]


def test_transition_requires_reason(client, db_session, tmp_path):
    vid, _ = _observation_version(client, db_session, tmp_path)
    r = client.post(f"/api/v1/template-versions/{vid}/transition",
                    json={"target_state": "TRIAL", "reason": "   ", "person": "owner"})
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "REASON_REQUIRED"


def test_transition_requires_person_for_trial(client, db_session, tmp_path):
    """`TRIAL` 是"我要用它"的决定 —— 自动化不得替人写（P4.2 原文）。"""
    vid, _ = _observation_version(client, db_session, tmp_path)
    r = client.post(f"/api/v1/template-versions/{vid}/transition",
                    json={"target_state": "TRIAL", "reason": "业主试用"})
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "PERSON_REQUIRED"


def test_transition_cannot_skip_states(client, db_session, tmp_path):
    """状态机本身的闸门：`OBSERVATION` **不能直接跳到** `ACTIVE`（连门都进不去）。

    这与下面的门槛闸门是**两道独立的门** —— 跳级由状态机挡，
    "够不够格"由门槛挡。少一道，观察版就有一条捷径能变成"正在用"。
    """
    vid, _ = _observation_version(client, db_session, tmp_path)
    r = client.post(f"/api/v1/template-versions/{vid}/transition",
                    json={"target_state": "ACTIVE", "reason": "先上", "person": "owner"})
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "ILLEGAL_TRANSITION"


def test_transition_blocks_active_when_gate_unmet(client, db_session, tmp_path):
    """⚠️ 核心闸门：**人工试用之后想启用**，样本不够时仍被拦住。

    试用的路走得通（`OBSERVATION → TRIAL`），但 `TRIAL → ACTIVE`
    要求门槛已过。这是"观察版能不能变成正在用的模板"的最后一道闸门 ——
    少了它，任何人补一句"我要启用"就能把 1 条样本的模板推上线。
    """
    vid, ver = _observation_version(client, db_session, tmp_path)
    r1 = client.post(f"/api/v1/template-versions/{vid}/transition",
                     json={"target_state": "TRIAL", "reason": "业主试用",
                           "person": "owner", "expected_version": ver})
    assert r1.status_code == 200, r1.text

    r = client.post(f"/api/v1/template-versions/{vid}/transition",
                    json={"target_state": "ACTIVE", "reason": "先上", "person": "owner"})
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "GATE_NOT_MET"
    # 被拒之后状态必须**没有**变（不能留下一半的迁移）
    assert client.get(f"/api/v1/template-versions/{vid}").json()["version"]["status"] == "TRIAL"


def test_transition_allows_observation_to_trial_and_keeps_history(
        client, db_session, tmp_path):
    vid, ver = _observation_version(client, db_session, tmp_path)
    r = client.post(f"/api/v1/template-versions/{vid}/transition",
                    json={"target_state": "TRIAL", "reason": "业主本机试用 3 条",
                          "person": "owner", "expected_version": ver})
    assert r.status_code == 200
    body = r.json()
    assert body["to_status"] == "TRIAL" and body["version"]["status"] == "TRIAL"
    assert body["transition"]["reason"] == "业主本机试用 3 条"

    detail = client.get(f"/api/v1/template-versions/{vid}").json()
    assert [t["to_status"] for t in detail["transitions"]] == ["TRIAL"]
    assert detail["allowed_targets"] == ["ACTIVE", "CANDIDATE", "RETIRED"]


def test_transition_rejects_version_conflict(client, db_session, tmp_path):
    """乐观锁：界面看到的是旧版本号 ⇒ 409，不替人改掉别人刚动过的那一版。"""
    vid, ver = _observation_version(client, db_session, tmp_path)
    r = client.post(f"/api/v1/template-versions/{vid}/transition",
                    json={"target_state": "TRIAL", "reason": "并发", "person": "owner",
                          "expected_version": ver + 5})
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "VERSION_CONFLICT"


def test_transition_rejects_illegal_target(client, db_session, tmp_path):
    vid, _ = _observation_version(client, db_session, tmp_path)
    r = client.post(f"/api/v1/template-versions/{vid}/transition",
                    json={"target_state": "ACTIVE_FOREVER", "reason": "x", "person": "o"})
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "UNKNOWN_STATE"


def test_retired_is_terminal(client, db_session, tmp_path):
    vid, ver = _observation_version(client, db_session, tmp_path)
    client.post(f"/api/v1/template-versions/{vid}/transition",
                json={"target_state": "RETIRED", "reason": "不再用", "person": "owner"})
    r = client.post(f"/api/v1/template-versions/{vid}/transition",
                    json={"target_state": "TRIAL", "reason": "又想要", "person": "owner"})
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "ILLEGAL_TRANSITION"


# ================================================================== 族与版本只读

def test_template_families_listing_shows_latest_and_versions(client, db_session, tmp_path):
    with db_session as db:
        fam = _family(db)
        db.commit()
        fam_id = fam.id
    for vid in ("SYN-X1", "SYN-X2"):
        with db_session as db:
            ref = _seed_reference(db, vid=vid)
            db.flush()
            bid = _seed_breakdown(db, ref, tmp_path).id
            db.commit()
        client.post(f"/api/v1/template-groups/{fam_id}/extract", json={"sample_ids": [bid]})
    items = client.get("/api/v1/template-families").json()["items"]
    assert len(items) == 1
    assert items[0]["version_count"] == 2
    assert items[0]["latest"]["version"] == 2
    assert items[0]["group_key"]["category"] == "配饰"


def test_template_version_detail_exposes_observable_only_and_policies(
        client, db_session, tmp_path):
    vid, _ = _observation_version(client, db_session, tmp_path)
    d = client.get(f"/api/v1/template-versions/{vid}").json()
    assert d["required"] == []
    assert d["observable_only"], "观察项的降级原因必须能看到"
    assert "非硬切" in d["limits"]["duration_policy"]
    assert "水印" in d["limits"]["watermark_policy"]
    assert d["thresholds"]["min_unique_videos"] == 10
