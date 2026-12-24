# 唱歌视频（task_type=sing）真实样片验收记录

> 对应执行计划：《唱歌视频功能重构与优化执行计划》§9 / §11.3。
> 状态：**进行中** —— 2026-12-24 已在云端 ComfyUI（Tesla T4 16GB）跑出第 1 条真实 fast 样片（见 §8）；
> quality 对照已提交但因 CloudStudio 工作空间停止被中断，待重新打开实例后补跑。
> Mock / 节点映射测试只证明调用链与状态机正确，**不能**替代口型同步质量结论。

## 1. 验收环境（执行时填写）

| 字段 | 值 |
| --- | --- |
| 日期 / 执行人 | 待填 |
| ComfyUI 实例（base_url） | 待填 |
| GPU 型号 / 显存 | 待填 |
| 后端 commit | 待填 |
| 运行开关 | `mv_sing_quality_mode`（fast / quality）· `mv_sing_audio_role` · `mv_sing_adaptive_segments` |

## 2. 样片矩阵

每个样片都要跑两种工作流配置（同输入、同分段、同母版、尽量同 seed）：

- **fast**：默认模板 `wf_video_h3_ref2va_quality_10s.json`（8 步 Turbo LoRA）
- **quality**：`sing_h3_ref2va_quality_10s.json`（非 Turbo，20 步，SelfLift transition_step=15）

| 样片 | 音乐类型 | 参考图 | 重点检查 | fast 结果 | quality 结果 |
| --- | --- | --- | --- | --- | --- |
| A | 慢速抒情 / 长音多 | 1 张融合画面 | 长音口型、换气、闭嘴停顿、柔和表情 | 待生成 | 待生成 |
| B | 中速流行 / 节拍明显 | 1 张融合画面 | 嘴部开合、节拍感、头肩动作 | 待生成 | 待生成 |
| C | 快速摇滚 / 高能副歌 | 1 张融合画面 | 快速音节、强拍、动作幅度与画面稳定 | 待生成 | 待生成 |
| D | 任选（建议中速） | 2 张（scene + portrait） | 双图融合母版、跨段身份/服装一致 | 待生成 | 待生成 |

## 3. 人工评分（1–5 分，逐样片、逐配置填写）

| 维度 | 说明 |
| --- | --- |
| 嘴型相关性 | 唱歌时口型是否合理开合，停顿时是否自然收口 |
| 视觉节奏感 | 嘴部 / 头肩动作是否与实际演唱节奏、能量大致一致 |
| 身份一致性 | 脸型、五官、发型、年龄观感是否漂移 |
| 服装一致性 | 服装、配饰、妆容是否改变 |
| 场景与镜头稳定 | 背景、光线、构图是否突变 |
| 自然程度 | 是否出现机械咀嚼、持续大张嘴、嘴部扭曲、脸部抖动 |
| 音轨准确性 | 成片是否播放原始完整歌曲、有无音画整体偏移 |

每段至少抽查前 / 中 / 后 3 个位置；重点盯停顿、长音、快速歌词、强拍位置。不得只看第一帧或单个演示片段下结论。

## 4. 技术记录（逐样片留存）

- 原始音频：文件路径、sha256、时长 ms
- 参考图：文件路径、sha256（1 张或 scene/portrait 2 张）、角色清单（`reference_roles`）
- 分段计划（创建日志 `MV 唱歌切片 ...`）：
  - 每段 `seq / start_ms / end_ms / target_frames / pad_ms`
  - 切点来源 `boundary_source`、`boundary_confidence`、`boundary_shift_ms`、原始 `original_start_ms`
- 关键帧：文件哈希（sing 单图为上传原图，双图为融合母版）
- 工作流：模板文件名、`model`、`lora`、`steps`、`transition_step`（日志 `MV 唱歌分段工作流 ...`）
- 生成参数：分辨率（16:9 1920×1088 / 9:16 1088×1920 / 1:1 1344×1344）、fps=24、seed
- 每段实际上传的音频切片文件名（应为 `slice_{seq:03d}.wav`）
- 每段耗时、峰值显存、失败信息
- 人工评分与可复现问题（时间点 + 现象）

## 5. 步骤（恢复 ComfyUI 后执行）

1. 设置 `mv_sing_quality_mode=fast`，用样片 A/B/C/D 各提交一条；wait 到 `awaiting_keyframe_confirmation`，**先核对关键帧再看视频**，点击确认后等待分段生成与成片。
2. 切换 `mv_sing_quality_mode=quality` 重跑同输入对照组（可对同一音频/参考图用不同 theme 避免指纹复用，或清理后重建）。
3. 如需验证自适应切点：打开 `mv_sing_adaptive_segments=true`，从创建日志核对 `boundary_source` 分布（`silence_valley`/`energy_valley`/`beat_candidate`/`fixed_fallback`）与切点是否落在换气/停顿处；对比同曲关闭开关的固定切点版本。
4. 可选：对比 `mv_sing_audio_role` 的 `reference` vs `fully_copy`（成片音轨始终是原曲，这里只比较画面口型跟随表现）。
5. 结论写入本文件 §6，并回填 `docs/DECISIONS.md`（SV-03 默认模式是否调整由真实样片决定）。

## 6. A/B 结论

| 项目 | fast（8 步 Turbo） | quality（20 步非 Turbo） |
| --- | --- | --- |
| 平均人工分（7 项） | 待填 | 待填 |
| 单段耗时 / 峰值显存 | 待填 | 待填 |
| 失败率 | 待填 | 待填 |
| 生产默认建议 | 待填 | 待填 |

## 7. 对外文案约束

对外描述使用「基于 MiniMax H3 原生音频参考生成唱歌画面，实际同步效果受音频、参考图、提示词和生成参数影响」；在真实样片经人工评估确认前，不宣称「逐字/音素级精准口型同步」。

## 8. 首条真实样片记录（2026-12-24，云端 T4，fast 单段）

### 8.1 环境与差异
- ComfyUI：CloudStudio 实例 `19eadedf…--8188.ap-shanghai2.cloudstudio.club`，ComfyUI 0.43.0，Tesla T4 16GB（无 bf16），RAM 32GB。
- 实例缺 `SelfLiftH3Sampler` 与 `h3_upscaler_lms_v0.1` 模型 → 三份仓库 H3 模板均不能直接跑；本次用**标准节点等价单次采样**（`RandomNoise + BasicGuider(cfg=1) + SamplerCustomAdvanced` 接 `LTXVSeparateAVLatent`），模型/LoRA/文本编码器/音频参考/解码全部沿用模板，未改权重、未引入其它模型。
- 相关提交：`1002d53`（唱歌质量模板云端等价版 + 按实例能力选模板）、并行会话 `de3634b`（默认模板云端版）。
- 分辨率 544×960（9:16 半分辨率）而非产品 1088×1920：T4 上 8 步单段 ~50 分钟（约 6.8 分钟/步，32B 文本编码器+UNET 反复换入换出），产品分辨率在 T4 不可行。

- **提示词画幅缺陷（已修）**：pilot 生成时 `build_singing_prompt()` 未接收 `aspect_ratio`，任务行写死「16:9 横向」而画布是 9:16；已给 `singing_prompt_fields/build_singing_prompt` 增加 `aspect_ratio`（16:9→横向 / 9:16→竖屏 / 1:1→方形 / 其它→画幅）并由 `_generate_segment` 透传 `task.aspect_ratio`，测试 `test_task_orientation_follows_aspect_ratio` 锁定。已把 `wf_pilot_quality.json` 的 prompt 同步为「9:16 竖屏」；pilot fast 样片仍是旧文案输入，严格同 prompt A/B 时需用修正版重跑 fast。

### 8.2 输入与参数
| 字段 | 值 |
| --- | --- |
| 任务 | sing（通过标准采样等价工作流直接提交，不写生产库） |
| 音乐 | `mus_ed86dacb6bee` 前 5.167s → `song_pilot.wav`（sha256 `c284e55a…488`），对应 1 段 124 帧 |
| 参考图 | 角色「苏婉」`ast_c9aaa514ea74_v1.png`（sha256 `c4b82344…b3d1`），1 张直达母版；描述：高马尾、黑色古风铠甲、浅灰摄影棚背景、单人正面全身 |
| 风格/情绪/动作 | pop / gentle / subtle；歌词上下文「雨落在屋檐的声音」；`audio_role=reference` |
| 提示词 | `singing.build_singing_prompt()` 生成（`<Picture 1>`=上采样参考图，`<Audio 1>`=本段音频），末尾 `<lang>Chinese</lang>` |
| 模板 | fast：`minimax_h3_ref2va_pruned_int8_convrot.safetensors` + `minimax_h3_ref2v_turbo_8step_v1.0_768p_comfyui_bf16.safetensors`，`KSamplerSelect(euler)`，`BasicScheduler(simple, steps=8)`，`CFGGuider(cfg=1)`，`RandomNoise(seed=20261224)`；无 SelfLift 二采/放大 |
| 输出 | 544×960、24fps、124 帧、5.167s，H.264 + H3 自带 AAC 音轨（产品链路会剥离段内音轨再 mux 原曲） |
| 耗时 | 约 50 分钟（提交→下载 18:27；含模型初始化 7:24，后续约 6.8 分钟/步） |
| 产物 | `docs/samples/sing-video/20261224/clip_pilot_fast.mp4`（sha256 `8128c7fb…16f7`）、`contact_fast.jpg`（5 帧拼图）、`wf_pilot_fast.json`、`ref_suwan.jpg`、`SHA256SUMS` |

### 8.3 客观指标（ffprobe + 纯 Python 逐帧统计）
| 指标 | 值 | 解读 |
| --- | --- | --- |
| 帧数 / 时长 / fps | 124 / 5.167s / 24 | 与 5s 档合法帧数一致 |
| 平均帧间差（136×240 灰度） | 3.78 / 255（min 1.1, max 8.7） | 运动连续，无剧烈跳变 |
| 背景角区时间标准差 | 0.87 | 背景基本静止 |
| 面部/嘴部区域时间标准差 | 49.32 | 面部区域持续动作（口型+表情+头部微动） |
| 清晰度（拉普拉斯均值）首/中/尾 | 17.12 / 17.66 / 17.44 | 无逐帧崩坏/模糊衰减 |
| 平均亮度 首→尾 | 106.6 → 107.8 | 光照稳定 |
| 嘴部暗像素占比 vs 原歌曲 RMS 包络 | Pearson **r=0.43**（n=124，lag 0 最佳，±6 帧窗口） | 粗糙正相关：嘴部开口随音频响度变化（嘴部 ROI 140,345–220,390 由视觉模型标注；非音素级对齐） |

### 8.4 视觉核对（glm-5.3-flash 直接经 Hermes 网关看 5 帧拼图，非人工评分）
1. **身份一致性**：参考图是「高马尾、黑色古风铠甲、浅灰棚拍背景、单人正面」；成片首帧同为高马尾黑甲女性、单人 → 发型/服装/场景与参考一致，未换人未换装。
2. **构图/镜头**：胸前以上中近景稳定，机位仅自然小幅晃动；背景维持浅灰白无细节。
3. **脸部与嘴部**：五官清晰无畸变；**模型自行加入手持麦克风**（提示词未要求，且提示词写了避免手/麦克风遮嘴），麦克风贴下缘但未遮住嘴唇；手部形态自然。
4. **嘴部变化**：5 帧依次 张开露齿 → 半开 → 略闭 → 微张 → 再张开，存在随时间开合变化；定性更像「持麦轻唱/讲话」。
5. **不足/未验证**：无逐字/音素级对齐验证，不能声称精准口型同步；单帧与定性判断不能替代人工逐段评分；544×960 分辨率低于产品规格；提示词未阻止模型加麦克风（可在提示词/负面约束里补「不出现麦克风、双手不遮挡嘴部」）。
### 8.5 未完成
- **quality（20 步、无 Turbo LoRA）同输入对照未跑完**：18:31 左右 CloudStudio 返回 403 `error 12809 工作空间已停止`（数据保留，需用户在 CloudStudio 重新打开工作空间）；已提交的 quality prompt `64c94664…` 与另一起云端 H3 任务随之中断。实例重新打开后需以同一 `song_pilot.wav` / `ref_suwan.png` / seed / prompt 重新提交并下载。
  - 重提所需的工作流已固化：`docs/samples/sing-video/20261224/wf_pilot_quality.json`（与 fast 同输入：同 `song_pilot.wav`、同 `ref_suwan.png`、seed 20261224、544×960×124 帧、同提示词；仅 steps 20 / 无 Turbo LoRA / 标准采样），只需重新上传两张媒体文件并替换 `LoadImage`/`LoadAudio` 文件名后 `POST /prompt`；已固化一键脚本：`cd backend && .venv/bin/python ../scripts/sing_quality_resume.py --wait 0`（先跑 `--dry-run` 校验工作流；实例停止时返回 rc=2）。
- 按 T4 速度估算 quality 同分辨率约需 2 小时以上；若需更快对照，可双方同降到 384×672 另做一组配对。
  - 低分辨率快速配对已备好：`wf_pair_fast_384x672.json`（8 步 + Turbo LoRA）与 `wf_pair_quality_384x672.json`（20 步无 LoRA），均为已修正的「9:16 竖屏」提示词、384×672、124 帧、seed 20261224；脚本可指定 `--wf` 重提：
    `cd backend && .venv/bin/python ../scripts/sing_quality_resume.py --wf ../docs/samples/sing-video/20261224/wf_pair_quality_384x672.json --out .../clip_pair_quality_384x672.mp4`
