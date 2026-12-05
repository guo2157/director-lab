"""视频生成工作流状态机测试：剧本确认循环与项目查重分支。

覆盖两处缺陷的回归：
1. 确认循环中带故事名的驳回消息（如『小马过河的剧本不可以』）必须进入
   revise_script 重写分支，不能被项目查重模板（project_exists）劫持；
2. detect_script_confirmation 必须把『不可以/不行』判为 revise，
   『可以/可以了』判为 ok，避免驳回被兜底追问吞掉。
"""
import pytest

from app.core.database import make_engine
from app.models import Base
from app.models.agent import AgentSession


@pytest.fixture()
def db(tmp_path, monkeypatch):
    db_file = tmp_path / "test.db"
    engine = make_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(engine)
    import app.core.database as db_mod
    from sqlalchemy.orm import sessionmaker

    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(db_mod, "engine", engine)
    monkeypatch.setattr(db_mod, "SessionLocal", factory)
    session = factory()
    try:
        yield session
    finally:
        session.close()


def _make_session(db, stage: str, project_id: str | None = None, **extra) -> AgentSession:
    from app.services import video_workflow as vw

    state = {"stage": stage, "revision_count": 0}
    state.update(extra)
    s = AgentSession(id=f"ags_test_{stage}_{len(state)}", title="工作流测试", status="active")
    s.project_id = project_id
    s.workflow_state = state
    db.add(s)
    db.commit()
    return s


# --- 缺陷 2：确认语义识别 ---

@pytest.mark.parametrize(
    "text,expected",
    [
        ("不可以", "revise"),
        ("不行", "revise"),
        ("这个剧本不可以，重新写", "revise"),
        ("不行，小马应该先问妈妈", "revise"),
        ("太长了吧，精简一下", "revise"),
        ("可以", "ok"),
        ("可以了，保存吧", "ok"),
        ("没问题", "ok"),
    ],
)
def test_detect_script_confirmation(text: str, expected: str):
    from app.services.video_workflow import detect_script_confirmation

    assert detect_script_confirmation(text) == expected


# --- 缺陷 3：故事名提取不应把分集编号当故事名 ---

@pytest.mark.parametrize(
    "text,expected",
    [
        ("生成第一集剧本", None),
        ("生成第2集视频", None),
        ("制作第三期的剧本", None),
        # 镜头级生成请求不是故事名
        ("生成第1镜的视频", None),
        ("生成第2镜视频", None),
        # 镜头级生成请求：『第二个分镜图』不是故事名
        ("生成第二个分镜图视频", None),
        ("生成一个小马过河的视频", "小马过河"),
        ("帮我做龟兔赛跑的剧本", "龟兔赛跑"),
    ],
)
def test_extract_story_name(text: str, expected: str | None):
    from app.services.video_workflow import extract_story_name

    assert extract_story_name(text) == expected


# --- 缺陷 1：确认循环不被查重短路 ---

def test_rejection_with_story_name_revises_instead_of_dedup(db, monkeypatch):
    """script_draft 阶段含故事名的驳回消息应重写剧本，而非返回项目已存在。"""
    from app.api.v1.agent import _handle_video_workflow
    from app.services import video_workflow as vw
    from app.services.pipeline_tools import tool_create_project

    created = tool_create_project(
        db,
        name="小马过河",
        aspect_ratio="16:9",
        creation_type="novel",
        description="剧本风格：童话寓言",
    )
    pid = created["project_id"]

    s = _make_session(
        db,
        vw.STAGE_SCRIPT_DRAFT,
        project_id=pid,
        project_name="小马过河",
        style="童话寓言",
        orientation="16:9",
        script_draft="旧剧本草稿",
    )

    monkeypatch.setattr(vw, "revise_script", lambda *a, **k: "修改后的新剧本")

    reply, payload = _handle_video_workflow(db, s, "小马过河的剧本不可以，改成小马先问妈妈")

    assert payload is not None
    assert payload["workflow"] == "script_revised", payload
    assert "修改后的新剧本" in reply
    db.refresh(s)
    assert s.workflow_state["revision_count"] == 1
    assert s.workflow_state["stage"] == vw.STAGE_SCRIPT_DRAFT


# --- ASK_SOURCE：直接粘贴剧本不应重复询问来源 ---

@pytest.mark.parametrize(
    "text,expected",
    [
        # 场次标题结构
        ("第一场 森林 白天\n小白兔：妈妈，我饿了。\n兔妈妈：我们回家吃饭吧。", True),
        # 多行对白结构
        ("小白兔：妈妈，我饿了。\n兔妈妈：我们回家吃饭吧。", True),
        # 长文本（无结构线索）按剧本处理
        ("从前有一只小兔子，它每天都要去森林里采蘑菇。" * 10, True),
        # 提问/请求不是剧本
        ("请帮我搜索网页资料，生成一个小马过河的剧本，风格要童话，画幅竖屏。", False),
        ("1", False),
        ("你好", False),
    ],
)
def test_looks_like_script(text: str, expected: bool):
    from app.services.video_workflow import looks_like_script

    assert looks_like_script(text) is expected


def test_strip_source_choice_prefix_only_removes_leading_choice():
    from app.services.video_workflow import strip_source_choice_prefix

    assert strip_source_choice_prefix("1. 第一场 森林 白天").strip() == "第一场 森林 白天"
    assert strip_source_choice_prefix("选1\n第一场 森林 白天").strip() == "第一场 森林 白天"
    # 正文开头的年份不能被当成选项序号
    assert strip_source_choice_prefix("1980年，森林里住着一只兔子。").startswith("1980年")


def test_ask_source_treats_pasted_script_as_user_input(db):
    """在询问剧本来源阶段直接粘贴剧本：应进入剧本确认，而不是重复问来源。"""
    from app.api.v1.agent import _handle_video_workflow
    from app.services import video_workflow as vw
    from app.services.pipeline_tools import tool_create_project

    created = tool_create_project(
        db,
        name="守株待兔",
        aspect_ratio="9:16",
        creation_type="novel",
        description="剧本风格：童话寓言",
    )
    s = _make_session(
        db,
        vw.STAGE_ASK_SOURCE,
        project_id=created["project_id"],
        project_name="守株待兔",
        style="童话寓言",
        orientation="9:16",
    )
    script = (
        "第一场 农田 白天\n"
        "农夫：今年的收成真好。\n"
        "农夫：要是每天都有兔子撞到树桩上就好了。\n"
        "（旁白：农夫放下锄头，坐在树下等兔子。）"
    )

    reply, payload = _handle_video_workflow(db, s, script)

    assert payload and payload["workflow"] == "script_draft", payload
    assert "剧本已收到" in reply
    assert "请选择剧本来源" not in reply
    db.refresh(s)
    assert s.workflow_state["stage"] == vw.STAGE_SCRIPT_DRAFT
    assert s.workflow_state["script_draft"] == script


def test_ask_source_strips_leading_choice_before_script(db):
    """用户先写『1』再贴剧本：去掉序号后按剧本正文保存。"""
    from app.api.v1.agent import _handle_video_workflow
    from app.services import video_workflow as vw
    from app.services.pipeline_tools import tool_create_project

    created = tool_create_project(
        db, name="龟兔赛跑", aspect_ratio="16:9",
        creation_type="novel", description="剧本风格：童话寓言",
    )
    s = _make_session(
        db, vw.STAGE_ASK_SOURCE, project_id=created["project_id"],
        project_name="龟兔赛跑", style="童话寓言", orientation="16:9",
    )
    script = "第一场 赛道 白天\n乌龟：我们比赛吧。\n兔子：你肯定跑不过我。"

    _, payload = _handle_video_workflow(db, s, "1\n" + script)

    assert payload and payload["workflow"] == "script_draft", payload
    db.refresh(s)
    assert s.workflow_state["script_draft"] == script


# --- idle/ask_style：直接贴完整剧本应按「用户提供剧本」处理 ---

_SCRIPT_WITH_HEADING = """# 30s海滩情侣短视频剧本｜9:16竖屏
风格：阳光清新、松弛氛围感，无台词，配轻快BGM+海浪声

| 时长 | 镜头 | 画面内容 | 音效 |
| ---- | ---- | ---- | ---- |
| 0-5s | 全景慢推 | 阳光沙滩，碧海蓝天，亚洲帅哥美女并肩往前走，赤脚踩进浅浪，裙摆随海风飘 | 海浪声、轻快BGM起 |
| 5-12s | 中景 | 女生侧身笑着看向海面，男生拿出手机，弯腰帮女生拍照，女生抬手撩头发微笑 | 轻微快门咔嚓声 |
| 12-19s | 近景+跟拍 | 两人互相交换手机，女生踮脚给男生拍，男生对着镜头比简单手势，海水轻轻漫过脚踝 | 海浪声持续 |
| 19-25s | 双人特写 | 两人靠在一起，面向镜头，一起比手势合影，海风拂过头发，笑容自然治愈 | BGM渐暖 |
| 25-30s | 远景定格 | 并肩看向大海，背影同框，画面慢慢柔化收尾 | BGM轻收 |"""


def test_strip_script_lead_in_and_extract_title():
    from app.services import video_workflow as vw

    body = vw.strip_script_lead_in("生成视频：对应剧本是：" + _SCRIPT_WITH_HEADING)
    assert body.startswith("# 30s海滩情侣短视频剧本")
    assert vw.extract_script_title(body) == "30s海滩情侣"


def test_detect_style_prefers_explicit_style_line():
    from app.services import video_workflow as vw

    # 正文里含『治愈』不应盖过显式声明的『阳光清新』
    assert vw.detect_style(_SCRIPT_WITH_HEADING) == "阳光清新"
    assert vw.detect_orientation(_SCRIPT_WITH_HEADING) == "9:16"


def test_idle_pasted_script_creates_project_and_opens_review(db):
    """idle 阶段直接贴剧本：按剧本风格/画幅建项目并进入确认，不再追问偏好。"""
    from app.api.v1.agent import _handle_video_workflow
    from app.services import video_workflow as vw
    from app.models import Project

    s = _make_session(db, vw.STAGE_IDLE)
    reply, payload = _handle_video_workflow(
        db, s, "生成视频：对应剧本是：" + _SCRIPT_WITH_HEADING
    )

    assert payload and payload["workflow"] == "script_draft", payload
    assert "请先告诉我您的偏好" not in reply
    assert "已识别为您提供的完整剧本" in reply
    db.refresh(s)
    assert s.workflow_state["stage"] == vw.STAGE_SCRIPT_DRAFT
    assert s.workflow_state["script_draft"].startswith("# 30s海滩情侣短视频剧本")
    assert s.workflow_state["orientation"] == "9:16"
    assert s.workflow_state["style"] == "阳光清新"
    project = db.get(Project, payload["project_id"])
    assert project is not None
    assert project.name == "30s海滩情侣"
    assert project.aspect_ratio == "9:16"


def test_idle_stage_still_dedups_existing_project(db):
    """idle 阶段收到含故事名的生成请求，项目已存在时仍返回查重关联结果。"""
    from app.api.v1.agent import _handle_video_workflow
    from app.services import video_workflow as vw
    from app.services.pipeline_tools import tool_create_project

    created = tool_create_project(
        db,
        name="龟兔赛跑",
        aspect_ratio="16:9",
        creation_type="novel",
        description="剧本风格：童话寓言",
    )
    pid = created["project_id"]

    s = _make_session(db, vw.STAGE_IDLE)

    reply, payload = _handle_video_workflow(db, s, "生成一个龟兔赛跑的视频")

    assert payload["workflow"] == "project_exists", payload
    assert payload["project_id"] == pid
    db.refresh(s)
    assert s.project_id == pid
