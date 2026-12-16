"""业务 ID 生成：AGENTS.md §4 前缀规则。

项目 prj_、场景 scn_、镜头 sht_、角色 chr_、道具 prp_、资产 ast_、任务 job_、工作流 wf_；
其余实体采用语义化短前缀。应用层生成，不使用数据库自增。
"""
import uuid


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def project_id() -> str:
    return new_id("prj")


def scene_id() -> str:
    return new_id("scn")


def shot_id() -> str:
    return new_id("sht")


def character_id() -> str:
    return new_id("chr")


def prop_id() -> str:
    return new_id("prp")


def asset_id() -> str:
    return new_id("ast")


def job_id() -> str:
    return new_id("job")


def workflow_id() -> str:
    return new_id("wf")


def script_version_id() -> str:
    return new_id("sv")


def script_estimate_id() -> str:
    return new_id("est")


def parse_version_id() -> str:
    return new_id("pv")


def scene_episode_id() -> str:
    return new_id("sep")
def episode_parse_record_id() -> str:
    return new_id("epr")


def asset_ref_id() -> str:
    return new_id("aref")


def dependency_ref_id() -> str:
    return new_id("dep")


def upload_record_id() -> str:
    return new_id("upl")


def composition_id() -> str:
    return new_id("cmp")


def export_id() -> str:
    return new_id("exp")

def episode_continuity_id() -> str:
    return new_id("ect")


def agent_session_id() -> str:
    return new_id("ags")


def agent_task_id() -> str:
    return new_id("agt")


def agent_plan_step_id() -> str:
    return new_id("aps")


def agent_confirmation_id() -> str:
    return new_id("agc")
def task_id() -> str:
    return new_id("tsk")
def task_stage_id() -> str:
    return new_id("tst")
def task_result_id() -> str:
    return new_id("tsr")


def agent_message_id() -> str:
    return new_id("agm")


def job_input_ref_id() -> str:
    return new_id("jir")


def asset_plan_id() -> str:
    return new_id("apn")


def asset_plan_dep_id() -> str:
    return new_id("apd")
def search_run_id() -> str:
    return new_id("srh")
def agent_memory_id() -> str:
    return new_id("amr")
def search_result_id() -> str:
    return new_id("srs")
def voice_profile_id() -> str:
    return new_id("vp")
def audio_segment_id() -> str:
    return new_id("aseg")
def audio_review_id() -> str:
    return new_id("arev")

def voice_library_id() -> str:
    return new_id("vl")


def music_task_id() -> str:
    """音乐小工具任务（独立于主业务 Job，mus_ 前缀）。"""
    return new_id("mus")


def music_session_id() -> str:
    return new_id("mss")


def machine_id() -> str:
    """机器级持久标识（音乐 / MV 历史数据分区，不做鉴权）。"""
    return new_id("mch")


def mv_task_id() -> str:
    """MV 主任务（独立于主业务 Job）。"""
    return new_id("mv")


def mv_segment_id() -> str:
    """MV 分段子任务。"""
    return new_id("mvs")


def mv_asset_id() -> str:
    """MV 内部形象参考图（角色定妆图/场景基准图/道具锚定图，独立于主资产库）。"""
    return new_id("mva")


# --- 系列化创作（Series / Episode 叙事维度）---

def series_id() -> str:
    return new_id("srs")

def series_episode_id() -> str:
    return new_id("eps")

def series_bible_version_id() -> str:
    return new_id("sbv")

def series_script_version_id() -> str:
    return new_id("ssv")

def series_script_split_id() -> str:
    """超预算单集剧本的一次自动拆分批次（原文留存 + 段号溯源）。"""
    return new_id("sps")

def series_asset_id() -> str:
    return new_id("sas")

def series_asset_variant_id() -> str:
    """系列公共资产的视觉变体（服装/年龄/形态/昼夜/天气/损坏）。"""
    return new_id("sav")

def series_asset_proposal_id() -> str:
    """系列公共资产匹配提案（六动作分类，用户确认前不建正式身份）。"""
    return new_id("sap")

def episode_asset_ref_id() -> str:
    return new_id("ear")

def story_event_id() -> str:
    return new_id("sev")

def continuity_snapshot_id() -> str:
    return new_id("csn")

def continuity_proposal_id() -> str:
    return new_id("ccp")

def episode_context_manifest_id() -> str:
    return new_id("ecm")

def plot_thread_id() -> str:
    return new_id("plt")

def knowledge_proposal_id() -> str:
    """系列知识提案（世界观 / 人物档案增量）。"""
    return new_id("skp")

def series_library_asset_id() -> str:
    """系列公共素材条目（人工收录的图片快照）。"""
    return new_id("sla")


def series_import_batch_id() -> str:
    """小说导入批次（原文存文件，库里只留元数据）。"""
    return new_id("sib")


def series_script_draft_id() -> str:
    """逐章剧本生成过程稿（每轮版本与检查报告留存）。"""
    return new_id("ssd")

def series_character_id() -> str:
    """系列人物稳定 ID：跨 Bible 版本保持不变，不得借用 Asset ID。"""
    return new_id("spc")


# --- Agent Runtime（Phase 1）---

def agent_goal_id() -> str:
    return new_id("gol")


def agent_plan_id() -> str:
    return new_id("pln")


def agent_execution_log_id() -> str:
    return new_id("ael")
