# 数字人口播 · 真实 ComfyUI 端到端验证记录

- 日期：2026-12-24
- ComfyUI：`https://19eadedf31ad4bc2b80aba2e0b31951f--8188.ap-shanghai2.cloudstudio.club/`（ComfyUI 0.43.0）
- 硬件：Tesla T4 16GB VRAM / 32GB RAM（非 4090，结果不可直接外推）
- 验证脚本：`/home/ubuntu/.hermes/cache/scratch/e2e_comfy.py`（只读调用 backend 模块，不写生产库）
- 产出目录：`/home/ubuntu/.hermes/cache/scratch/e2e/`

## 1. TTS（Qwen3 CustomVoice，wf_tts_qwen3_custom_voice.json）

| 项 | 实测 |
| --- | --- |
| 文案 | 「今天我们来认识原子的基本结构。原子由原子核和核外电子组成，原子核很小，却几乎集中了原子的全部质量。」 |
| 音色 / 参数 | speaker=Vivian，language=Chinese，instruct=语气自然，seed=12345 |
| 耗时 | **48.5 s** |
| 产物 | mp3 293,950 B → 转 wav 48k 双声道 2,795,598 B |
| 音频时长 | **14,560 ms** |

结论：TTS 工作流在本云端实例可直接跑通，输出时长与文案量级合理。

## 2. 数字人母版（Qwen-Image 多参考图，9:16）

| 项 | 实测 |
| --- | --- |
| 输入 | 合成人物图（768×768）+ 合成场景图（1280×720），aspect_ratio=9:16 |
| 工作流 | `build_digital_master_workflow` → wf_image_ref_qwen21_multi.json |
| 耗时 | **251.2 s** |
| 输出尺寸 | **1024×1792**（与 `digital_master_size("9:16")` 一致，P0-1 修复得到真实验证） |
| 产物 | master_9x16.png 1,516,766 B |

三种画幅真机补齐（同一云端实例，T4）：

| aspect_ratio | 期望尺寸 | 实测尺寸 | 耗时 | 产物 |
| --- | --- | --- | --- | --- |
| 9:16 | 1024×1792 | 1024×1792 ✅ | 251.2 s | master_9x16.png 1,516,766 B |
| 16:9 | 1792×1024 | 1792×1024 ✅ | 281.0 s | master_16x9.png |
| 1:1 | 1344×1344 | 1344×1344 ✅ | 281.2 s | master_1x1.png |

输入素材为程序合成的简化人像（768×768 色块）与场景图（1280×720），因此这组数据只证明
**工作流兼容性、画幅正确性与耗时量级**，不代表真实照片的成片质量（§14.4 的「3 种人物图」
与 4090 基准仍未做）。

## 3. H3 视频段（wf_video_h3_ref2va_quality_10s.json）——**被云端实例阻塞**

实测提交返回：

```
HTTP 400 {"error":{"type":"missing_node_type",
"message":"Node '二采高清采样(SelfLift), $seed.seed' not found. The custom node may not be installed.",
"details":"Node ID '#11'","extra_info":{"node_id":"11","class_type":"SelfLiftH3Sampler"}}}
```

排查结论（对 `/object_info` 全量核对）：

- 模型文件齐全：`minimax_h3_ref2va_pruned_int8_convrot.safetensors`、
  `minimax_h3_ref2v_turbo_8step_v1.0_768p_comfyui_bf16.safetensors`、
  `qwen3vl_32b_minimax_h3_int8_convrot.safetensors`、`minimax_h3_video_vae_int8_convrot.safetensors`、
  `minimax_h3_audio_vae_fp32.safetensors` 均在。
- 基础节点齐全：`MiniMaxH3ReferenceToVideo`、`MiniMaxH3SigmaShift`、`MiniMaxH3LatentUpscaleWithModel`、
  `LTXVSeparateAVLatent`、`VAEDecodeAudio`、`CreateVideo`、`SaveVideo` 等。
- **缺失自定义节点 `SelfLiftH3Sampler`**（`/object_info` 中无任何 `SelfLift` / `H3Sampler` 节点）。
  当前仓库 3 个 H3 模板（`wf_video_h3_ref2va_quality_10s.json`、`_5s.json`、`sing_h3_ref2va_quality_10s.json`）
  的第 11 号节点都是该节点（二采高清采样：低分采样 → latent 放大 → 二次采样）。

因此 H3 出片（含口型驱动、四种画幅/多人物图的显存与耗时基准）本轮**未执行、不声称通过**。

### 需要的下一步（二选一，需用户决定）

1. 在云端 ComfyUI 安装提供 `SelfLiftH3Sampler` 的自定义节点包，然后用现有模板直接跑；
2. 由本仓库提供一个「标准节点等价版」H3 模板（`SamplerCustomAdvanced` + `MiniMaxH3LatentUpscaleWithModel`
   两段式替代 SelfLift），先在 T4 上验证画质/时长，再决定是否作为云端降级模板。

## 2026-12-24 后续：云端实例已不可用

- 用标准节点替代模板 `wf_video_h3_ref2va_cloud_10s.json` 提交 9:16 / 121 帧 H3 任务
  （prompt `a2d43a87-42e3-4543-8d3b-ab8bf59d1ca4`）后，队列被另一会话任务
  `fd8da043-6153-4a41-a78b-a39ba0455404` 占用 >1 小时，本任务一直 `queue_pending`，
  客户端等待超时，未产出视频。
- 随后云实例全部接口返回 HTTP 403（Cloud Studio 工作区停止/过期），`/system_stats` 与
  `/queue` 均不可访问，H3 真实出片验证在当前地址上无法继续。
- 结论：H3 视频段（含云端替代模板）尚未在真实 ComfyUI 上跑通，需要新的实例地址后再验。
