"""模型包入口：集中导入全部实体，供 Alembic 收集元数据与应用层使用。"""
from app.models.base import Base, TimestampMixin
from app.models.narrative import (
    Character,
    EpisodeParseRecord,
    Project,
    Prop,
    Scene,
    SceneEpisode,
    ScriptEstimate,
    ScriptVersion,
    Shot,
)
from app.models.production import (
    Asset,
    AssetRef,
    AssetReviewLog,
    Composition,
    DependencyRef,
    Export,
    Job,
    JobEvent,
    JobInputRef,
    ParseVersion,
    UploadRecord,
    Workflow,
)
from app.models.asset_plan import AssetPlan, AssetPlanDependency
from app.models.digital import DigitalAvatarProfile
from app.models.continuity import EpisodeContinuity
from app.models.regen_config import StoryboardRegenConfig
from app.models.prop_lifecycle import PropEpisodeSnapshot, PropLifecycleEvent, PropShotState
from app.models.prop_binding import CharacterPropBinding
from app.models.agent import (
    AgentConfirmation,
    AgentExecutionLog,
    AgentGoal,
    AgentMemory,
    AgentMessage,
    AgentPlan,
    AgentPlanStep,
    AgentSession,
    AgentTask,
)
from app.models.task import (
    Task,
    TaskEvent,
    TaskResult,
    TaskStage,
)
from app.models.workspace_event import WorkspaceEvent
from app.models.workspace_page_context import WORKSPACE_CONTEXT_ID, WorkspacePageContext
from app.models.search import SearchRun, SearchResult
from app.models.audio import AudioReview, AudioSegment, VoiceLibrary, VoiceProfile
from app.models.music import MusicTask
from app.models.mv import MvAsset, MvSegment, MvTask
from app.models.series import (
    Series,
    SeriesBibleVersion,
    SeriesEpisode,
    SeriesImportBatch,
    SeriesScriptDraft,
    SeriesScriptSplit,
    SeriesScriptVersion,
)
from app.models.series_asset import (
    EpisodeAssetRef,
    SeriesAsset,
    SeriesAssetProposal,
    SeriesAssetVariant,
    SeriesEntityBinding,
    SeriesEntityMergeCandidate,
)
from app.models.series_story import (
    ContinuityChangeProposal,
    ContinuitySnapshot,
    EpisodeContextManifest,
    PlotThread,
    SeriesKnowledgeProposal,
    StoryEvent,
)
from app.models.series_library import SeriesLibraryAsset

__all__ = [
    "Base",
    "TimestampMixin",
    "Character",
    "EpisodeParseRecord",
    "Project",
    "Prop",
    "Scene",
    "SceneEpisode",
    "ScriptEstimate",
    "ScriptVersion",
    "Shot",
    "Asset",
    "AssetRef",
    "AssetReviewLog",
    "Composition",
    "DependencyRef",
    "Export",
    "Job",
    "JobEvent",
    "JobInputRef",
    "ParseVersion",
    "UploadRecord",
    "Workflow",
    "EpisodeContinuity",
    "StoryboardRegenConfig",
    "AssetPlan",
    "AssetPlanDependency",
    "PropLifecycleEvent",
    "PropShotState",
    "PropEpisodeSnapshot",
    "CharacterPropBinding",
    "AgentSession",
    "AgentMessage",
    "AgentTask",
    "AgentPlanStep",
    "SearchRun",
    "SearchResult",
    "VoiceProfile",
    "VoiceLibrary",
    "AudioSegment",
    "AudioReview",
    "MusicTask",
    "MvTask",
    "MvSegment",
    "MvAsset",
    "AgentConfirmation",
    "AgentExecutionLog",
    "AgentGoal",
    "AgentMemory",
    "AgentPlan",
    "WorkspaceEvent",
    "WorkspacePageContext",
    "WORKSPACE_CONTEXT_ID",
    "Task",
    "TaskStage",
    "TaskEvent",
    "TaskResult",
    "Series",
    "SeriesEpisode",
    "SeriesBibleVersion",
    "SeriesScriptVersion",
    "SeriesScriptSplit",
    "SeriesImportBatch",
    "SeriesScriptDraft",
    "SeriesAsset",
    "SeriesAssetVariant",
    "SeriesAssetProposal",
    "SeriesEntityMergeCandidate",
    "SeriesEntityBinding",
    "EpisodeAssetRef",
    "StoryEvent",
    "ContinuitySnapshot",
    "ContinuityChangeProposal",
    "EpisodeContextManifest",
    "PlotThread",
    "SeriesKnowledgeProposal",
    "SeriesLibraryAsset",
    "DigitalAvatarProfile",
]
