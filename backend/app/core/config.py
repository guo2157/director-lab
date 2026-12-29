"""全局配置：所有 TBD 项与外部依赖地址均在此集中管理，禁止在业务代码中写死。

配置优先级：环境变量 > .env 文件 > 默认值。
对应文档：DEVELOPMENT.md、DECISIONS.md 第 3 节（TBD 回填前以默认值 + 可配置形式存在）。
"""
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # env_file：支持从 backend/.env 加载配置（优先级：环境变量 > .env > 默认值）
    # 2026-10-28 修复：此前未配置 env_file，写入 .env 的配置静默失效
    model_config = SettingsConfigDict(env_prefix="DLAB_", env_file=".env", extra="ignore")

    # --- 基础 ---
    app_name: str = "director-lab"
    debug: bool = False

    # --- 存储 ---
    data_dir: Path = Path("./data")
    database_url: str = "sqlite:///./data/director_lab.db"

    # --- Agent Runtime 调试接口（Phase A A2） ---
    # /api/agent/loop/run 仅作调试用途，默认关闭；关闭时返回 404。
    # 唯一用户入口仍是 /api/agent/{session_id}/chat（Phase B 接入 Runtime）。
    agent_loop_debug_enabled: bool = False

    # --- Agent Runtime 主链路接入（Phase B B6） ---
    # 关闭时 /chat 行为与接入前逐字节一致（有回归测试保证）。
    # 默认关闭：先在本机示例项目验收，再按 B11 的策略在 .env.example 中改为 true。
    agent_runtime_chat_enabled: bool = False
    # Worker 中的 agent-resume 线程（B5）。默认开启；chat 开关关闭时它遇不到任何待恢复步骤。
    agent_resume_enabled: bool = True
    # 单次 tick 最多推进的步骤数（B1）
    agent_max_steps_per_tick: int = 10
    # 单次 tick 的墙钟上限（秒，B1）
    agent_tick_timeout_seconds: float = 60.0
    # 单次 /chat 请求的总时间预算（秒，FX3）。必须小于前端超时（前端固定取
    # 该值 + 30）：超出预算时后端主动收尾并返回 504 chat_budget_exceeded，
    # 而不是让前端在服务端仍在跑的时候判定失败并重试（会重复执行同一申请）。
    agent_chat_total_budget_seconds: float = 150.0
    # 挂起事项（视频工作流 / 音乐阶段）的有效期（小时，RS1）。超过后视为过期，
    # 下一条消息按新请求处理并在回复里说明；确认卡沿用 review_confirmation 的 24h。
    agent_pending_ttl_hours: float = 24.0
    # RS1 挂起事项统一仲裁开关：控制过期、非答复放行、通用取消等新行为。
    # 关闭时退回旧路径（视频工作流 / 音乐阶段的旧处理逻辑）。
    agent_pending_unified: bool = True
    # RS3b/RS4 对话 v2 流水线开关（RS6 起默认开启）：开启后 /chat 走
    # 接收→理解→仲裁→分发→执行→提交 六步；RS6 第二步已删除旧实现 chat_v1()，
    # /chat 统一走 v2（本开关保留作审计/兼容记录，不再有 v1 回退分支）。
    agent_chat_pipeline_v2: bool = True
    # 模板计划单批最多步骤数（B7）
    agent_max_batch_steps: int = 30
    # --- 人工审核（Phase D） ---
    # 新建正式项目的审核开关默认值；存量项目 settings 中无 review_policy 键时视为关闭。
    review_policy_new_project_default: bool = True
    # 同一实体最多自动重做的驳回轮数（Phase D D6）
    review_max_rounds: int = 3
    # 连续集世界观 / 人物：提取完成后自动确认并入正式 Bible，不再等待人工审核。
    # 关闭时退回逐条审核（提案停在 proposed，由用户在剧集工作台确认）。
    series_knowledge_auto_confirm: bool = True
    # 连续集剧情分析：分析完成后自动确认写入正式剧情（事件 / 剧情线 / 快照），
    # 不再等待人工审核。关闭时停在 analysis_review，由用户确认后入账。
    series_narrative_auto_confirm: bool = True
    # 目标级预算默认上限（Phase C C7）：生成任务数 / LLM 调用数 / 墙钟秒数 / 执行步骤数
    agent_goal_max_jobs: int = 200
    agent_goal_max_llm_calls: int = 50
    agent_goal_max_wall_seconds: int = 86400
    agent_goal_max_steps: int = 500

    # --- Mock 渲染（D-11：开启后跳过 ComfyUI 交互，生成占位产物，用于无 ComfyUI 环境的演示与端到端测试） ---
    render_mock: bool = False
    # --- ComfyUI 集成（远端渲染底座） ---
    comfyui_base_url: str = ""
    # 多实例配置（JSON 数组：[{base_url, weight, enabled}]），为空时回退单实例 comfyui_base_url
    comfyui_instances_json: str = ""
    comfyui_timeout_seconds: float = 30.0
    comfyui_poll_interval_seconds: float = 2.0
    comfyui_job_timeout_seconds: float = 600.0  # TBD 关联：超时分类 comfy_timeout
    # 实例连通性探测：远端代理链路（如 AutoDL 端口转发）单次往返实测 4~7s，
    # 原先写死的 2s 探测会把健康实例误判为 comfy_unreachable，故改为可配置。
    comfyui_probe_timeout_seconds: float = 2.0
    # 一次 acquire 的故障转移总预算（秒），远端链路需同步调大
    comfyui_failover_budget_seconds: float = 8.0

    # --- 语言模型（剧本评估与解析，OpenAI 兼容接口，独立于 ComfyUI） ---
    llm_provider: str = ""  # deepseek/openai/qwen/ollama/custom
    llm_base_url: str = ""
    llm_api_key: str = ""  # 凭据只走环境变量 DLAB_LLM_API_KEY，禁止写入代码与日志
    llm_model: str = ""
    # 图像级质检（vision 评图）专用模型。文本模型的默认值（deepseek-v4.x）不接受
    # image_url 内容，实测网关直接 400/502「上游未接受本次请求」，而异常被吞掉后
    # 所有分镜图质检都静默降级为 passed（镜 9 期望 2 人只画出 1 人仍判通过）。
    # glm-5.3-flash 实测可读图（同一张 79KB payload 正常返回）。留空时 _call_vision_qc
    # 会回落到 glm-5.3-flash。
    vision_model: str = ""
    # 多 LLM 实例配置（JSON 数组：[{id, name, provider, base_url, api_key, model, enabled}]），
    # 为空时回退单实例 llm_* 字段；同一时刻仅一个 enabled，后端实时调用启用中的模型
    llm_instances_json: str = ""
    llm_timeout_seconds: float = 600.0
    # 单次生成的最大 token 数（含推理模型的思考 token）。不显式设置时部分供应商默认
    # 仅 4096，长剧本解析会先耗尽预算再输出 shot，表现为「JSON 合法但镜头为空」。
    llm_max_tokens: int = 32768
    # 推理模型（deepseek-v4.x 等）默认带思考链，思考 token 与正文共享 max_tokens 预算。
    # 剧本解析这类纯结构化 JSON 任务里，思考会把预算吃光，表现为「JSON 在字符串中途
    # 被截断」（Expecting ',' delimiter / 非合法 JSON），重试多少次都一样。
    # 剧本解析必须保留推理能力，默认启用 Thinking；仅显式设为 True 时才会发送
    # thinking.type=disabled。供应商不认该字段时客户端自动降级重试。
    llm_disable_thinking: bool = False
    # 流式接收空闲超时（httpx read timeout 语义）：远端连续该时长不吐数据即抛 llm_timeout，
    # 避免 LLM 流式中途停摆时任务线程永久阻塞，把串行队列堵死
    # 流式空闲超时：两段数据之间超过该时长即判定流已死。
    # 曾设为 900s（15 分钟），实测网关偶发「连接不断但不发数据」，
    # 线程会一直阻塞在 socket read 上；worker 线程池 max_workers=1，
    # 一个卡死任务会堵死整个队列（后续所有任务停在 queued 不动）。
    # 正常推理模型两个 chunk 间隔是秒级，120s 足够宽松。
    llm_stream_idle_timeout_seconds: float = 120.0
    llm_max_retries: int = 2

    # --- 任务调度（D-18 修订 D-03：并发 = 可用 ComfyUI 实例数，单实例串行排队，多实例负载均衡并行） ---
    render_concurrency: int = 1
    # LLM 任务独立并发度（0 = 不解耦，与渲染任务共用同一并发度）。
    # 单集的制作解析 / 剧情分析 / 知识提取互不依赖，且都是 LLM 调用、不占 GPU；
    # 沿用「ComfyUI 实例数」做并发度时，单实例环境会把它们串行排队，
    # 单集分析耗时 = 三阶段之和（实测 155s）；设为 3 后三路并行，约等于最慢
    # 的一路（实测 ~80s）。上线前请确认网关允许 3 路并发；置 0 可退回串行。
    llm_job_concurrency: int = 3
    # 单次 LLM 调用最大解析集数（默认 1：每集独立 LLM 调用，从根本上消除 token 溢出）
    max_episodes_per_batch: int = 1
    # 单集解析扩展输出预算（首次截断后放大至此值）
    llm_parse_max_tokens: int = 65536
    # 超长解析硬上限（受模型/供应商上下文限制约束，不可无限放大）
    llm_parse_hard_max_tokens: int = 131072
    # 单集解析默认并发数
    llm_parse_concurrency: int = 3
    # 单段输出正文预算（字符）。部分 OpenAI 兼容网关存在 completion 硬上限
    # （实测某端点 completion_tokens 恒为 16000 且 finish_reason 谎报 stop），
    # 单次输出超长 JSON 必然在中途被截断，放大 max_tokens 无效。超过该预算时
    # 按场次/段落边界把正文切成多段分别解析，再合并为一份结果。
    # 0 或负数表示关闭输出侧分段（回到「整批一次调用」的旧行为）。
    llm_parse_segment_chars: int = 6000
    # 单个解析任务最大自动重试次数
    llm_parse_retry_limit: int = 2
    # --- 输入预算预检（阶段 2）---
    # 模型上下文窗口（token）。0 表示未知，跳过预检。默认值仅占位，
    # 必须按实际使用的模型改；填错会误拦或漏拦。
    llm_context_window_tokens: int = 128000
    # 输入最多占窗口的比例，剩余留给输出与思考
    llm_input_budget_ratio: float = 0.6
    # token 保守估算系数：CJK 字符 / 其他字符（可校准，见 token_estimate.calibrate_hint）
    llm_cjk_token_factor: float = 1.2
    llm_other_token_factor: float = 0.3
    # --- 镜头数对账（阶段 4）---
    # 实际解析镜头数 / 大纲预估镜头数 低于该比例时记 shot_count_low 警告（不阻断任务）。
    # 0 或负数表示关闭对账。
    parse_shot_ratio_warn: float = 0.5
    # script-agent 首批自动+后续半自动：true 时首次调用仅解析首批（≤max_episodes_per_batch），
    # result.has_more 提示前端『继续分析』；false 时单次调用解析全部批次范围
    agent_first_batch_auto: bool = True
    # 剧本评估软闸口开关（默认关闭）。
    # 实测数据：单集解析任务里评估阶段固定耗时 84s，且每次都因「评估报告缺少必需字段」
    # 失败（agent.eval_skipped），零产出却占整个任务 32% 的时间。解析页的职责是拆解
    # 剧本供下游制作，不是剧本评审工具；评估报告也没有任何下游消费方。
    # 需要评审能力时把它改成 True（或由设置页开启），评估仍按软闸口语义失败不阻断。
    script_evaluation_enabled: bool = False
    # worker 收到停止信号后等待在途任务退出的上限（秒）。
    # 必须小于 systemd 的 TimeoutStopSec，否则进程会被 SIGKILL ——
    # 强杀会让 running 任务在下次启动被无脑重跑，等于白烧一遍 token。
    worker_shutdown_grace_seconds: float = 20.0
    worker_poll_interval_seconds: float = 2.0
    # 调度进程是否随 API 进程自动启动（默认开启）。
    # 启动 uvicorn 即自动消费任务，无需再手动起 `python -m app.worker.scheduler`。
    # 需要把调度拆成独立服务（如 systemd 多实例部署）时设为 false。
    # 无论开关如何，跨进程文件锁保证同一数据目录下只有一个消费者。
    worker_embedded: bool = True
    # 心跳过期阈值：超过该时长未更新即认为 worker 未在消费任务。
    # 必须明显大于 poll 间隔（默认 2s），避免正常轮询间隙被误判。
    worker_heartbeat_stale_seconds: float = 120.0
    # 运行期自愈阈值：LLM 类任务处于 running 且长时间无事件、且本进程无执行线程时回收
    # 运行期自愈阈值：running 且 started_at 早于该时长、且本进程无执行线程的
    # LLM 任务按重试上限重新入队。需明显小于 llm_stream_idle_timeout 之外的总耗时，
    # 否则队列会被一个卡死任务堵住十几分钟（实测发生过：任务停在 queued 不动）。
    llm_job_stall_seconds: float = 240.0
    job_max_attempts: int = 3  # §5.7 重试上限（自动+手动累计），范围 1-10

    # --- 一致性双阈值（T-04：实测后校准，当前为推荐默认值） ---
    consistency_pass_threshold: float = 0.85
    consistency_review_threshold: float = 0.70

    # --- H3 生成参数约束（T-01/T-02：实测前采用文档推荐范围） ---
    h3_duration_min_seconds: int = 4
    h3_duration_max_seconds: int = 15
    h3_default_resolution: str = "768P"

    # --- 分镜聚合改造（P1 数据层 + P2 解析，方案 §3.4/§5）---
    # 聚合功能总开关：False 时完全回到旧提示词与旧 lint，新列均可空不影响旧数据
    shot_aggregation_enabled: bool = False
    # 推荐目标时长区间 [min, max]（秒），P0 实测标定前为默认配置
    shot_target_duration_min: int = 6
    shot_target_duration_max: int = 12
    # 单镜说话人：默认 2 / 硬上限 3（受 3 条参考音频限制）
    shot_max_speakers: int = 2
    shot_hard_max_speakers: int = 3
    # 台词字数/秒系数（待 P0 实测标定，参考项目默认 5.5）
    chars_per_second: float = 5.5
    # 单镜最大角色数
    shot_max_characters: int = 3
    # 镜内道具易手次数上限
    shot_max_prop_transfers: int = 2

    # --- 分镜图生成改造（Phase 3：compiler 读契约）---
    # 开关：True 时 compile_storyboard_image 读取 shot_plan 契约的
    # 站位/姿态/朝向/视线/构图/首帧状态；False 或无契约时保持旧口径（行为不变）
    shot_plan_compile: bool = False

    # --- Stable Audio（T-06：单次上限经验值约 47 秒） ---
    stable_audio_max_seconds: float = 47.0

    # --- 媒体对话总开关（MC9：音乐 / MV 对话化）---
    # 关闭时 music / mv 对话处理器不注册，领域路由命中直接回复提示语；
    # 独立于下面的 music_tool_enabled / mv_tool_enabled——那两个管的是
    # /api/music 与 /api/mv 的 HTTP 入口，本开关只管「对话里能不能用」。
    # 建议值：默认关闭，等 MC8 真机验收通过后再打开。
    agent_media_chat_enabled: bool = False
    # --- 数字人口播 / 数字人唱歌 对话开关（独立于 agent_media_chat_enabled）---
    # 各自独立：打开口播不会连带打开 music/mv，也不会连带打开唱歌。
    # 关闭时领域命中直接回复提示语（Handler 内置兜底），独立页面与 /api/mv 不受影响。
    # 2026-12 用户决定：对生产默认开启。
    agent_talking_chat_enabled: bool = True
    agent_singing_chat_enabled: bool = True
    # --- 音乐小工具（V1：MiniMax Music 3 单曲生成）---
    # 独立于主业务队列；默认开启，关闭时 /api/music 返回 403。
    music_tool_enabled: bool = True
    # ComfyUI 模型文件名（与 docs/model/autodl_comfyui_qwen21_h3_setup.py 的 music3 组一致）
    music_unet_name: str = "minimax_music3_dit_int8_convrot.safetensors"
    music_text_encoder_name: str = "minimax_music3_text_encoder_pruned_int8_convrot.safetensors"
    music_vae_name: str = "minimax_music3_dav.safetensors"
    music_default_duration_seconds: int = 60
    # 官方节点 max_duration 上限约 300 秒
    music_max_duration_seconds: int = 300
    # 单曲生成总超时（秒）：T4 上 210 秒歌曲实测 30 分钟仍未完成，留足余量
    music_timeout_seconds: float = 5400.0
    music_history_limit: int = 20

    # --- MV 视频小工具（V1：音频 + 主题 → Ref2VA 分段 → 拼接）---
    # 与 music_tool_enabled 完全独立；关闭时 /api/mv 返回 403。
    mv_tool_enabled: bool = True
    # MV 产物远大于 mp3，历史上限单独定为 10 条
    mv_history_limit: int = 10
    # 最大分段数（N = ceil(音频总时长 / 切片目标时长)），超过 422 mv_audio_too_long
    # 20 段 × 15 秒 = 5 分钟；单段耗时/显存仍受 §11 实测评级约束
    mv_max_segments: int = 20
    # 全局同时运行的 MV 分段数；同一 MV 内始终串行
    mv_max_concurrent_segments: int = 1
    # 关键帧串行生成（不与视频段并行）
    mv_keyframe_concurrency: int = 1
    # 单段失败重试上限，超过后需用户再次确认
    mv_segment_max_attempts: int = 2
    # 「重新生成全部关键帧」上限，超过后需用户再次确认（与单段重试对称）
    mv_keyframe_max_attempts: int = 2
    mv_digital_max_bytes: int = 200 * 1024 * 1024
    mv_digital_max_seconds: float = 1200.0
    mv_digital_max_segments: int = 60
    # 单段视频生成超时（秒）；默认值待真实 GPU 实测后回填
    mv_segment_timeout_seconds: float = 3600.0
    # 单张关键帧生成超时（秒）；图片生成远快于视频段
    mv_keyframe_timeout_seconds: float = 900.0
    # 创建任务与每次分段提交前的磁盘余量门禁
    mv_min_free_bytes: int = 5 * 1024**3
    # 上传音频大小上限（默认 100MB）
    mv_audio_max_bytes: int = 100 * 1024**2
    # 上传音频时长上限（秒）；且必须 ≤ mv_max_segments × 切片目标时长
    # 300 秒 = 5 分钟（与 20 段上限联动）
    mv_audio_max_seconds: float = 300.0
    # 唱歌视频（task_type=sing）开关：
    # - 音频参考语义（reference / fully_copy / partially_copy / weak_reference）；
    # - 自适应切点（纯 DSP，默认关闭；开启后无可靠候选自动回退固定切点）。
    mv_sing_audio_role: str = "fully_copy"
    mv_sing_adaptive_segments: bool = False

    # --- TTS 情感映射（T-05：推荐值，未经真实联调验证，见 DECISIONS.md） ---
    tts_emotion_map_json: str = (
        '{"neutral": "", "happy": "Happy", "sad": "Sad", "angry": "Angry", "surprised": "Surprised"}'
    )

    # --- 字幕烧录（PRD M7：burn 模式由 libass 渲染，需要中文字体） ---
    # 留空则自动挑选系统可用的中文字体（fc-list :lang=zh）；显式配置优先
    subtitle_font: str = ""

    # --- 在线更新（Windows 免安装版；更新源与公钥必须由部署/发布环境配置） ---
    # 更新清单 URL（例如 https://downloads.example.com/director-lab/latest.json）。
    # 默认留空：未确定公开更新源前，检查更新会明确返回 update_source_not_configured，
    # 禁止把私有 GitHub Release URL 当作匿名公开下载源写死。
    update_manifest_url: str = ""
    # 内置的 Ed25519 清单验签公钥（base64/hex 原始 32 字节或 PEM）；私钥绝不入库/进客户端
    update_public_key: str = ""
    # 内置的更新源自定义 CA 证书（PEM）。用于 IP 直连 HTTPS（自签证书、无域名/无备案场景）：
    # 非空时只信任该 CA 签发的证书，不再信任系统 CA；留空时走系统默认 CA 校验。
    update_ca_certificate: str = ""
    # 额外信任的下载域名（逗号分隔）；清单所在域名默认自动信任
    update_trusted_hosts: str = ""
    update_check_timeout_seconds: float = 15.0
    update_download_timeout_seconds: float = 30.0
    update_max_download_bytes: int = 1_000_000_000
    update_max_manifest_bytes: int = 2 * 1024 * 1024

    # --- 媒体存储 ---
    media_dir: Path = Path("./data/media")
    workflow_dir: Path = Path(__file__).resolve().parents[2] / "data" / "workflows"
    # 启动自检时是否自动把 workflow_dir 下的内置工作流幂等落库；
    # 新机器空库 / 桌面版首次启动依赖它，测试环境可通过 DLAB_WORKFLOW_AUTO_SEED=false 关闭
    workflow_auto_seed: bool = True


_settings_cache: Settings | None = None
_runtime_settings_mtime: float | None = None


def stored_path(value: str | Path) -> Path:
    """把数据库/配置里的存储路径转成本机可用的 Path。

    Windows 下写入的 file_path 会带反斜杠（data\\media\\xxx.png），
    在 Linux 部署时 Path 不把反斜杠当分隔符，会导致图片/视频 404。
    统一替换为正斜杠（Windows 同样接受正斜杠）。
    """
    return Path(str(value).replace("\\", "/"))


def get_settings() -> Settings:
    """获取全局配置（进程内缓存）。

    P1-3 修复（FINAL_CODE_AUDIT_REPORT.md）：设置页保存的配置写入
    data/runtime_settings.json 后，独立 worker 进程需在运行时感知变更。
    以文件 mtime 失效缓存：文件更新后下一次调用返回新配置，无需重启进程。
    """
    global _settings_cache, _runtime_settings_mtime
    p = _runtime_settings_path()
    mtime = None
    try:
        mtime = p.stat().st_mtime
    except OSError:
        mtime = None
    if _settings_cache is not None and mtime == _runtime_settings_mtime:
        return _settings_cache
    s = Settings()
    load_runtime_settings(s)
    _settings_cache = s
    _runtime_settings_mtime = mtime
    return s


def clear_settings_cache() -> None:
    """强制清空配置缓存（测试与显式刷新场景使用，等价原 lru_cache 的 cache_clear）。"""
    global _settings_cache, _runtime_settings_mtime
    _settings_cache = None
    _runtime_settings_mtime = None


# --- 运行时配置持久化（设置页管理，JSON 文件存储；语言模型与 ComfyUI 配置不再从 .env/环境变量读取） ---
# 持久化字段：设置页保存的配置项，重启后保留
_PERSISTED_FIELDS = [
    # render_mock：无 ComfyUI 环境下用占位产物跑通端到端流程的演示开关。
    # 2026-12-15 加入：原先只能靠 DLAB_RENDER_MOCK 环境变量在启动时定，隧道失效后
    # 想临时切到 mock 跑完剩余任务必须重启 backend（会中断在途任务）。放进持久化
    # 字段后，改 runtime_settings.json 即按 mtime 失效缓存生效，无需重启。
    "render_mock",
    "comfyui_base_url", "comfyui_instances_json",
    "comfyui_timeout_seconds", "comfyui_job_timeout_seconds",
    "comfyui_probe_timeout_seconds", "comfyui_failover_budget_seconds",
    "llm_provider", "llm_base_url", "llm_api_key", "llm_model", "vision_model", "llm_instances_json", "llm_timeout_seconds",
    "llm_max_tokens", "llm_disable_thinking",
    "llm_stream_idle_timeout_seconds",
    "llm_parse_max_tokens", "llm_parse_hard_max_tokens",
    "llm_parse_retry_limit", "llm_parse_concurrency", "llm_parse_segment_chars",
    "llm_context_window_tokens", "llm_input_budget_ratio",
    "llm_cjk_token_factor", "llm_other_token_factor",
    "parse_shot_ratio_warn",
    "agent_first_batch_auto", "max_episodes_per_batch",
    "script_evaluation_enabled",
    "worker_shutdown_grace_seconds",
    "job_max_attempts", "consistency_pass_threshold", "consistency_review_threshold",
    "agent_media_chat_enabled",
    "agent_talking_chat_enabled",
    "agent_singing_chat_enabled",
    "update_manifest_url", "update_public_key", "update_ca_certificate", "update_trusted_hosts",
    "update_check_timeout_seconds", "update_download_timeout_seconds",
    "update_max_download_bytes",
    "music_tool_enabled",
    "mv_tool_enabled",
    "mv_segment_max_attempts",
    "mv_keyframe_max_attempts",
    "mv_sing_audio_role",
    "mv_sing_adaptive_segments",
]


def _runtime_settings_path() -> Path:
    return Path("./data/runtime_settings.json")


def load_runtime_settings(s: Settings) -> None:
    """启动时从 JSON 文件加载设置页管理的配置（覆盖环境变量/.env 值，实现配置以设置页为准）。"""
    import json
    p = _runtime_settings_path()
    if not p.exists():
        return
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return
    for key in _PERSISTED_FIELDS:
        if key in data and data[key] is not None:
            try:
                setattr(s, key, data[key])
            except Exception:
                continue


def save_runtime_settings(s: Settings) -> None:
    """将设置页管理的配置写入 JSON 文件（原子写，避免写坏旧文件）。"""
    import json
    import os
    import tempfile
    p = _runtime_settings_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    data = {key: getattr(s, key) for key in _PERSISTED_FIELDS}
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, p)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
