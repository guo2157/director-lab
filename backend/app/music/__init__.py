"""音乐模块（V1）：独立任务队列 + 单曲生成。

入口与边界见 docs/music/音乐模块开发确认文档.md：
- 不接入资产库/审核/版本化；
- 不注册 workflow 表，工作流由本模块内置的 API-format JSON 生成；
- 任务由 worker 主循环空闲时认领，共用现有 ComfyUI 实例池。
"""
