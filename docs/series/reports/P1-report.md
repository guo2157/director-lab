# P1 阶段报告（数据与状态）

- 改动
  - 迁移 `t1a2b3c4d5e4`：series / bible / episode / script 字段、两张新表、job 可空、回填与 downgrade
  - Bible v2 读写、`bible_ready()`、旧数据兼容、锁定字段合并
  - `style_config` 唯一来源，旧字段服务层派生；画幅锁定
  - `next-action` 与 `episodes/by-number`
- 门禁
  - 临时库 `upgrade → downgrade → upgrade` 通过
  - `test_series_redesign.py` 覆盖 `next_action` 每一行与画幅/集号门禁
- 真实库
  - 未执行迁移，命令见实施报告
