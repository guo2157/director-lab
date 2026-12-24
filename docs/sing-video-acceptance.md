# 唱歌视频（task_type=sing）真实样片验收记录

> 对应执行计划：《唱歌视频功能重构与优化执行计划》§9 / §11.3。
> 状态：**待真实环境验收**（本机无 GPU、ComfyUI 当前不可用；未执行任何真实生成）。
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
