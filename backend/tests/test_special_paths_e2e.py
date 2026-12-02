"""P6 批次 8（T35）：**特殊路径的端到端证明** —— 参数数组，不进 shell 拼接。

T35 规格原文（第三句）：

    操作：……**使用含中文、空格、引号和特殊符号的合法文件路径**；……
    预期：……**路径通过参数数组正确处理，不进入 shell 拼接执行**；……

``test_render_plan.py`` 的 E 节已经钉住了"数组长什么样"（``argv`` 是 ``list[str]``、
``ass=`` 带单引号并转义盘符冒号）。本文件补的是**两件它证明不了的事**：

1. **真的能把这种路径渲染出来** —— dry_run 只证明"命令拼对了"，不证明 ffmpeg 认得。
   这里跑**真 ffmpeg**，素材在 `素材 目录/` 下，文件名含中文、空格、单引号、``#``、
   ``&``、``(`` ``)``、``%``，输出目录也叫 `输出 目录`。
2. **"不进入 shell 拼接"不是修辞** —— 用**反向对照**证明：把同一份 argv 用空格拼成
   一个字符串交给 shell 执行，**必须失败**（铁律 68）。否则"用了数组"就只是一句自述。

⚠️ **一处如实说明（不掩饰覆盖边界）**
T35 原文说"引号"。本文件覆盖的是**单引号 ``'``** —— 因为它在本机（Windows）是
**合法文件名字符**，能真的建出来。**双引号 ``"`` 在 Windows 文件系统里是非法字符**
（连同 ``< > : / \\ | ? *``），**不可能出现在真实路径里**；它在命令里的风险由
``_escape_filter_path`` 的转义用例覆盖（见 ``test_render_plan.py`` E 节）。
本机是 Windows ⇒ 这条边界如实写在这里，不假装测过。
"""
from __future__ import annotations

import subprocess
import uuid
from pathlib import Path

import pytest

from app import config
from app.models import Asset, AssetShot, EditPlan, VideoOut

from app.services import content_brief as cb
from app.services import edit_plan, product_catalog as catalog
from app.services import render_plan

from p22_fixtures import _ensure_schema, db_session  # noqa: F401  pytest 夹具需在本模块命名空间

_TABLES = ("video_outs", "edit_plans",
           "content_brief_shot_states", "content_briefs",
           "asset_shots", "asset_products", "assets",
           "product_fact_versions", "product_variants", "content_products",
           "template_versions", "template_families")

#: 素材目录名：中文 + 空格。
ASSET_DIRNAME = "素材 目录"
#: 输出目录名：中文 + 空格（**渲染产物自己也要走一条特殊路径**）。
OUT_DIRNAME = "输出 目录"
#: 文件名：中文 + 空格 + 单引号 + 特殊符号。全部是**合法**的 Windows 文件名字符。
#: （``"`` ``<`` ``>`` ``:`` ``/`` ``\\`` ``|`` ``?`` ``*`` 是非法字符，建不出来。）
NASTY_NAMES = ("开场 '镜头' &A-01#(测试)%.mp4", "细节 特写 [B]_v2+ok.mp4")

_FULL_FACTS = {
    "material": {"value": "925银", "source": "OWNER_CONFIRMED"},
    "length": {"value": "45cm", "source": "OWNER_MEASURED"},
    "color": {"value": "银色", "source": "OWNER_CONFIRMED"},
}
FAST_RENDER = {"width": 180, "height": 320, "fps": 30, "codec": "h264",
               "pixel_format": "yuv420p"}


# ------------------------------------------------------------------ 夹具
@pytest.fixture
def db(db_session):
    return db_session


@pytest.fixture(autouse=True)
def clean_tables():
    from app.database import engine

    def wipe() -> None:
        with engine.begin() as conn:
            for t in _TABLES:
                conn.exec_driver_sql(f'DELETE FROM "{t}"')

    wipe()
    yield
    wipe()


# ------------------------------------------------------------------ 造数据
def _make_real_video(path: Path, *, seconds: float = 5.0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [config.FFMPEG_BIN, "-y",
           "-f", "lavfi", "-i", f"testsrc=size=180x320:rate=30:duration={seconds}",
           "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=44100:duration={seconds}",
           "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-shortest", str(path)]
    r = subprocess.run(cmd, capture_output=True, timeout=180,
                       encoding="utf-8", errors="ignore")
    assert r.returncode == 0, (r.stderr or "")[-400:]
    assert path.is_file()


def _seed(db):
    product, _ = catalog.create_product(db, name="示例项链")
    variant = catalog.create_variant(db, product=product, variant_key="45cm")
    catalog.create_fact_version(db, variant=variant, facts=_FULL_FACTS,
                                approve=True, approved_by="店主")
    catalog.confirm_arrival(db, variant, arrival_state="ARRIVED", confirmed_by="店主")
    db.commit()
    return product, variant


def _plan_on_nasty_paths(db, tmp_path, *, names=NASTY_NAMES) -> tuple[EditPlan, list[Path]]:
    """在含中文/空格/特殊符号的路径上建素材 → 建镜头 → 排计划。返回 (计划, 素材路径)。"""
    from app.services import asset_index

    _, variant = _seed(db)
    out_dir = tmp_path / ASSET_DIRNAME
    paths: list[Path] = []
    for name in names:
        p = out_dir / name
        _make_real_video(p, seconds=9.0)
        paths.append(p)
        a = Asset(filename=name, file_path=str(p), status="ready",
                  rights_scope="self_shot", has_audio=True, duration=9.0)
        db.add(a)
        db.commit()
        asset_index.confirm_binding(db, asset=a, variant_id=variant.id,
                                    confirmed_by="店主")
        # 段落 0..8000ms：与 ``tests/test_edit_plans.py`` 里"该有的都有"的镜头同规格
        # （时长短了会过不了必拍段的时长下界 ⇒ 计划变 NEEDS_INPUT，本用例就失去意义）
        db.add(AssetShot(id=str(uuid.uuid4()), asset_id=a.id, start_ms=0,
                         end_ms=8000, source_duration_ms=9000,
                         variant_ids=[variant.id], tags=[], quality=None,
                         transcript_refs=[{"text": "这条项链是 925 银的",
                                           "start_ms": 0, "end_ms": 2000}],
                         status="READY", version=1))
        db.commit()

    brief = cb.generate_brief(db, variants=[variant.id])["brief"]
    cb.approve_brief(db, brief=brief, approved_by="special-path-reviewer")
    db.commit()
    plan, _ = edit_plan.create_plan(db, brief=brief,
                                    render=dict(FAST_RENDER))
    return plan, paths


# ============================================================ A. 名词先落到盘上
def test_the_nasty_paths_really_exist_on_disk(tmp_path):
    """前提自证：这些"特殊路径"**在本机真的建得出来**（否则整份用例是空跑）。"""
    from app.services import asset_index as ai

    p = tmp_path / ASSET_DIRNAME / NASTY_NAMES[0]
    _make_real_video(p, seconds=1.0)
    assert p.is_file()
    assert " " in str(p) and "'" in str(p) and "&" in str(p) and "%" in str(p)
    assert any("\u4e00" <= ch <= "\u9fff" for ch in str(p)), "路径里要有中文"
    assert ai.compute_content_hash(p)  # 可被本工程的内容 hash 通道读到


# ============================================================ B. 真渲染
def test_render_succeeds_when_every_path_is_special(db, tmp_path):
    """**真 ffmpeg 跑完**：素材路径与输出路径都含中文/空格/特殊符号 ⇒ 成片真的落地。

    这是 T35 第三句的核心判据：不是"命令拼得像"，而是"这条命令**跑得通**"。
    """
    plan, asset_paths = _plan_on_nasty_paths(db, tmp_path)
    assert plan.status == "NEEDS_REVIEW", "计划要真能渲染，本用例才有意义"

    out_dir = tmp_path / OUT_DIRNAME
    r = render_plan.render(db, plan, mode="ffmpeg", out_dir=out_dir,
                           add_subtitle=True, beat_sync=False)

    assert r["ok"] is True
    assert r["path"] and Path(r["path"]).is_file()
    assert Path(r["path"]).stat().st_size > 0
    assert Path(r["path"]).parent == out_dir, "产物必须落在那个带空格的输出目录里"
    assert all(rc["returncode"] == 0 for rc in r["render_command"]["returncodes"])
    # 三条独立来源：库里那一行、产物目录、字幕步真的引用了 .ass
    vo = db.get(VideoOut, r["video_out_id"])
    assert vo is not None and vo.plan_id == plan.id and vo.file_path == r["path"]
    assert vo.asset_ids and all(db.get(Asset, a) is not None for a in vo.asset_ids)
    names = [s["step"] for s in r["render_command"]["steps"]]
    assert "subtitles" in names
    assert all(Path(p).is_file() for p in asset_paths)


def test_the_real_call_is_an_argv_list_without_shell(db, tmp_path, monkeypatch):
    """**接线类**判据（铁律 17）：真渲染时那次 ``subprocess.run`` 收的是**列表**、
    ``shell`` 为假，且每个特殊路径**整条**是一个 argv 元素（没被空格切开）。

    读的是**运行时实际传进 ``subprocess.run`` 的东西**，不是源码里的字面 ——
    "代码里写的是数组"和"跑起来传的是数组"是两件事。
    """
    calls: list[tuple[list, bool]] = []
    real_run = subprocess.run

    def spy(argv, *a, **kw):
        calls.append((list(argv) if isinstance(argv, (list, tuple)) else argv,
                      bool(kw.get("shell"))))
        return real_run(argv, *a, **kw)

    monkeypatch.setattr(render_plan.subprocess, "run", spy)

    plan, asset_paths = _plan_on_nasty_paths(db, tmp_path)
    r = render_plan.render(db, plan, mode="ffmpeg",
                           out_dir=tmp_path / OUT_DIRNAME,
                           add_subtitle=True, beat_sync=False)
    assert r["ok"] is True
    assert calls, "一次真渲染不可能没调过 subprocess.run"

    ffmpeg_calls = [(argv, sh) for argv, sh in calls
                    if isinstance(argv, list) and argv and argv[0] == config.FFMPEG_BIN]
    assert len(ffmpeg_calls) >= 3, "归一/拼接/字幕/收口至少几步"
    joined_argv = [" ".join(map(str, argv)) for argv, _ in ffmpeg_calls]
    for argv, shell in calls:
        assert isinstance(argv, list), "参数必须是数组，不能被拼成字符串"
        assert shell is False, "不许走 shell"

    # 每条素材路径**原样**作为**一个**元素出现过（没被空格拆碎）
    for p in asset_paths:
        hit = [j for j in joined_argv if str(p) in j]
        assert hit, f"素材路径没原样进过任何命令：{p}"
        # 反查：它所在那个 argv 里，"整条路径"确实是一个独立元素
        assert any(str(p) in map(str, argv) for argv, _ in ffmpeg_calls), \
            f"路径被拆开了（不是单个 argv 元素）：{p}"


def test_the_ass_filter_references_the_special_path_with_escaping(db, tmp_path):
    """字幕那一步把**带空格的目录**塞进了 filtergraph ⇒ 必须带引号并转义盘符冒号。"""
    plan, _ = _plan_on_nasty_paths(db, tmp_path)
    # ⚠️ 必须把 workdir 也指到带空格的目录：dry_run 默认的 `_dryrun` 目录**没有空格**，
    #    那样这条用例会在"路径里其实没空格"的前提下恒真（空断言）。
    workdir = tmp_path / OUT_DIRNAME / "dry 运行"
    res = render_plan.render(db, plan, mode="ffmpeg", dry_run=True, workdir=workdir,
                             add_subtitle=True, beat_sync=False)["resolved"]
    step = next(s for s in res["ffmpeg_steps"] if s["step"] == "subtitles")
    vf = step["argv"][step["argv"].index("-vf") + 1]
    assert vf.startswith("ass='") and vf.endswith("'")
    assert "\\:" in vf
    assert " " in vf, "本用例的前提就是这个路径里有空格"


# ============================================================ C. 反向对照
def test_shell_concatenation_would_break_the_same_command(tmp_path):
    """**反向对照**（铁律 68）：把 argv 用空格拼成字符串交给 shell ⇒ **必须失败**。

    没有这条，"路径通过参数数组正确处理，不进入 shell 拼接执行"就只是一句自我声明 ——
    它证明不了"参数数组"这四个字**承担了**什么。这里用一个**便宜的命令**
    （只把素材转 1 秒）来演示：同样的路径、同样的可执行文件，仅仅因为交给 shell 拼接，
    命令就被 ``&`` 撕开、被 ``%`` 吃掉。
    """
    p = tmp_path / ASSET_DIRNAME / NASTY_NAMES[0]
    _make_real_video(p, seconds=3.0)
    out_ok = tmp_path / "ok.mp4"
    out_bad = tmp_path / "bad.mp4"

    argv = [config.FFMPEG_BIN, "-y", "-v", "error", "-i", str(p),
            "-t", "1", str(out_ok)]
    good = subprocess.run(argv, capture_output=True, timeout=120,
                          encoding="utf-8", errors="ignore")
    assert good.returncode == 0, (good.stderr or "")[-400:]
    assert out_ok.is_file(), "数组形式必须成功 —— 这是本对照的基线"

    naive = " ".join(argv[:6] + [str(out_bad)])
    bad = subprocess.run(naive, shell=True, capture_output=True, timeout=120,
                         encoding="utf-8", errors="ignore")
    assert bad.returncode != 0 or not out_bad.is_file(), (
        "拼接形式**居然**成功了 —— 那么本机 shell 对这类路径并不敏感，"
        "这份样例不足以证明'必须用参数数组'，需要换成更硬的样例再断言。\n"
        f"naive={naive!r}\nrc={bad.returncode}\nstderr={(bad.stderr or '')[-300:]}")
