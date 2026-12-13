# 真实 LLM 端到端验收（系列重构）

- 执行时间：2026-12-13 22:16:33
- 验收系列：srs_c93468fbcff3
- 隔离方式：临时 SQLite 库（不触碰真实业务库）
- LLM 调用次数：4（预算 50）
- 总耗时：159.5 秒

## 步骤

| 步骤 | 结果 | 说明 | 耗时(s) |
| --- | --- | --- | --- |
| 创建验收系列 | 通过 | srs_c93468fbcff3 | - |
| 孵化轮次 | 通过 | HTTP 200 | 15.2 |
| 保存设定草稿 | 通过 | HTTP 200 | - |
| 确认设定 | 通过 | HTTP 200 | - |
| 创作第 1 集（受理） | 通过 | HTTP 202 | - |
| 执行第 1 集生成任务 | 通过 | {"ok": true, "script_version_id": "ssv_68825326179e"} | 62.5 |
| 第 1 集剧本产出 | 通过 | 正文 530 字，事件 5 条，题材偏移=False | - |
| 确认第 1 集 | 通过 | HTTP 200 | - |
| 导演总结（第 1 集） | 通过 | 方向 3 个 | 11.2 |
| 续写第 2 集（受理） | 通过 | HTTP 202 | - |
| 执行第 2 集生成任务 | 通过 | {"ok": true, "script_version_id": "ssv_d5b13bf9e603"} | - |
| 第 2 集剧本产出 | 通过 | 正文 652 字，事件 5 条 | - |
| 确认第 2 集 | 通过 | HTTP 200 | - |
| 结果核对 | 通过 | {"state_version": 3, "ep1_status": "confirmed", "ep2_status": "confirmed", "ep1_project": true, "ep2_project": true, "snapshot_versions": [2, 1], "snapshot_episodes": ["eps_d98ae598f0b6", "eps_003a3ccf5ee5"], "script_versions": 2, "next_action": "continue_next", "next_label": "续写第 3 集", "project_script_chars": 530} | - |

## LLM 调用

| # | 耗时(s) | 结果 | 提示词前缀 | 备注 |
| --- | --- | --- | --- | --- |
| 1 | 15.1 | 成功 | 你是短剧系列的策划编辑，帮助用户把一句话创意孵化… | 1115 chars |
| 2 | 62.3 | 成功 | 你是短剧编剧，负责创作系列的第 1 集开篇剧本。… | 2961 chars |
| 3 | 11.2 | 成功 | 你是短剧导演，负责在剧本确认后做本集复盘，并给出… | 1551 chars |
| 4 | 67.6 | 成功 | 你是短剧编剧，负责为系列创作新一集剧本。
必须遵… | 3151 chars |

## 结果核对

```json
{
  "state_version": 3,
  "ep1_status": "confirmed",
  "ep2_status": "confirmed",
  "ep1_project": true,
  "ep2_project": true,
  "snapshot_versions": [
    2,
    1
  ],
  "snapshot_episodes": [
    "eps_d98ae598f0b6",
    "eps_003a3ccf5ee5"
  ],
  "script_versions": 2,
  "next_action": "continue_next",
  "next_label": "续写第 3 集",
  "project_script_chars": 530
}
```

## 未覆盖

- 图片 / 视频生成：ComfyUI 当前已移除，按要求不恢复，相关步骤标记为「待恢复 ComfyUI 后执行」。
