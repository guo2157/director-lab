## 当前进度

- 当前阶段：P7 已完成（P0–P7 全部完成）
- 下一项任务：无（待用户复核 AG-122 ~ AG-130 自主决定，及 ComfyUI 恢复后执行真实出图/出片）
- 最新提交：P7 提交（见 git log）
- 最新测试结果：全量后端测试 **2564 passed / 47 skipped / 0 failed**（P0 基线 2492/47）；前端 build 与对比度通过；隔离验收见 `docs/series-novel/acceptance.md`（真实 LLM 调用正式验收 15 次）

---

# director-lab 连续集重构执行计划：小说导入 → 切章 → 实体表 → 生成剧本 → 分析 → 按实体出图

> 交给编码 agent（Codex）直接执行。基线提交 `686bacb`，仓库 /home/ubuntu/director-lab 。
> 本文件就是唯一的任务说明：产品决策已全部定稿（第 3 节），agent 不需要、也不应该再回头问产品问题。

## 1. 执行规则（先读，全程遵守）

1. **工作位置**：直接在现有目标仓库目录里工作，不另建 worktree 或克隆。
2. **提交方式**：每完成一个任务就提交到本地 `main`，提交信息用 `feat(series-novel): ...` / `fix(series-novel): ...` / `test(series-novel): ...` / `docs(series-novel): ...`。**不推送到任何远端，不开 PR**（PR 由用户自己开）。
3. **连续执行**：P0 → P7 按顺序一口气做完，阶段之间不停下来等确认。
4. **自己解决问题**：测试失败、提示词与代码不符、迁移冲突、本文件与源码事实不一致等，都由 agent 自行判断处理，并把决定写进 `docs/DECISIONS.md`，每条标注 **「Agent 自主决定，待用户复核」**，写清：背景、选项、选择、理由、影响文件。
5. **只在以下 4 种情况硬停**，停下后写明情况等用户处理：
   - 操作可能损坏**真实数据库里的业务数据**（迁移只能在测试库 / 新建的隔离库上验证）；
   - 需要**重启或停止正在运行的服务**；
   - 需要**推送**到远端；
   - 需要**修改服务器配置**。
6. **真实 LLM 调用**：只在 P7 验收时使用，在**新建的隔离验收系列**上进行，不碰任何已有系列和项目；总调用数 ≤ 200。如果 ComfyUI 不可用，出图、出片步骤标为「待恢复 ComfyUI 后执行」，不要尝试安装或恢复 ComfyUI。
7. **不编造**：不虚构不存在的函数、接口、测试结果或提交号。本文件里标了「待核实」的地方，先 grep 或读代码确认，再动手。
8. **敏感信息**：任何密码、密钥、服务器登录信息都不写进文件、提交、日志或报告。
9. **每阶段结束出阶段报告**（写进进度文件并在会话里输出），格式固定：
   - 本阶段提交列表（短哈希 + 一句话）；
   - 门禁测试结果，与基线对比（passed / failed / skipped 数）；
   - 与本计划的偏差和未决问题（指向 `docs/DECISIONS.md` 条目）；
   - 是否触碰真实数据库（必须为「否」）；
   - 工作区是否干净（`git status --porcelain` 为空）。

## 2. 断点续跑与交接

agent 随时可能因会话中断、上下文压缩而换人接手，所以仓库里必须维护两个文件，并在**每个任务的同一个提交里**更新：

- `docs/series-novel/implementation-plan.md`：本计划的副本 + 顶部「当前进度」区块：当前阶段、下一项任务、最新提交、最新测试结果。
- `docs/series-novel/HANDOFF.md`：给下一个 agent 的交接说明：先读哪些文件、工作约定（第 1 节）、已做的自主决定索引、环境注意事项、如何从中断处恢复。**不写任何密码、密钥或登录信息。**

接手时：先读这两个文件和 `docs/DECISIONS.md`，再跑 `git log --oneline -20` 和 `git status`，从「下一项任务」继续。如果发现有未提交的半成品改动，先审查完整性，能用就补完提交，不能用就记录后回退。

## 3. 背景、目标与已定决策

**背景**：当前连续集在 `a98764a` 回到了「每集走单集流程 + 公共素材库图片快照」的形态 ，用户只能一集一集手动提交剧本，长篇小说无法批量转成剧集，跨集人物一致性只靠同名匹配。

**目标**：在现有连续集之上加一层「前置层」，不推翻系列层和单集流程：

```
① 输入：导入小说（txt/md/docx）或逐集手写（章节标题 + 内容）
② 切章（纯代码）：默认一章一集，可预览、合并、拆分
③ 逐章预提取（LLM，每次只装一章）→ 合并为系列实体表（文字层）
④ 生成剧本（一个按钮，可批量）：章节改写 → 单集 normalize → 代码检查 → 不通过回灌，最多 2 轮
⑤ 确认保存（可一键确认所有通过的集）
⑥ 分析（可批量并发，复用单集解析）→ 与实体表匹配绑定
⑦ 按实体出图（排队，每个实体/变体只出一次）→ 审核通过进入公共库 → 各集引用快照
⑧ 分镜、视频、配音、成片：完全走单集现有页面和流程
```

**已定决策（不得改动；实现细节可自主决定并记录）**

| 编号 | 决策 |
|---|---|
| 范围 | 在 `686bacb` 现有连续集上加前置层；单集流程、`series_library_assets` 公共素材库保留 |
| 输入 | 导入与手写两种入口，可在同一系列混用；**新章节只能追加到末尾**；每章记录来源（import / manual） |
| 分集 | 默认一章一集，可手动合并、拆分 |
| Q6 | 手写内容可以是正文或大纲，自动识别；大纲先扩写成正文 |
| Q14 | 实体表冷启动：逐章提取实体 + 别名 + 外形描述 + 本章摘要（每次 LLM 调用只装一章，可并发）；标准名或别名完全相同 → 代码自动合并；名字相近 → 交 LLM 判断或列为候选让用户确认；用户确认整表一次 |
| Q2 | 标准名 + 别名两头约束：生成剧本时注入本章相关实体的标准名与外形，要求统一用标准名；分析时按标准名 + 别名匹配 |
| Q18 | 剧本里人名一律写标准名、**不加括号**；造型写在每场开头单独一行，如 `造型：林动=受伤，苏婉=常服`，由代码映射到变体 |
| Q19 | 系列实体表**复用 `series_assets`**，迁移把 `asset_id` 改为可空；变体用 `series_asset_variants`；每集引用版本用 `episode_asset_refs` |
| Q4 | 新造型作为该实体的变体入库，主形象不变 |
| Q1 | 文字实体先进实体表；资产图**审核通过后**才挂到实体上、进入公共库 |
| Q3 | 各集引用 = 复制快照；公共库有新版本时提示，可单集或批量同步 |
| Q10/Q12 | 章节内容必须先生成剧本才能分析；界面一个「生成剧本」按钮，后台：章节改写 → 单集 `normalize_script` → 代码检查 → 不通过把问题清单回灌再 normalize |
| Q13 | 最多回灌 2 轮（最多检查 3 次）；通过 → 待确认；不通过 → 校验失败并列出剩余问题。每轮版本与问题清单都留存 |
| Q11/Q17 | **分析前关口只用代码检查**：① 人物与台词守恒（现有 `verify_normalize_output`）② 剧本格式 ③ 人名都在实体表（不在则列为新实体候选）④ 预估时长与镜头数不超目标值。`script-evaluate` 的可制作性评估只展示、不拦截。手改的剧本只重新检查；上传的剧本先检查，不通过才进优化循环 |
| Q15/Q16 | 每章上下文按预算组装；预算按模型上下文窗口自动计算 |
| Q9 | 系列级目标值：默认每集约 120 秒、20–30 个镜头，可在系列设置里改；超出时建议拆成两集，用户确认后才拆 |
| Q8 | 只有改**章节原文**或**实体标准名 / 外形描述**才让相关后续集「已过期」；只改某集剧本不影响后续；已分析的集只提示，未分析的由用户勾选后重新生成 |
| 批量 | 生成剧本、检查、确认、分析、出图、同步快照都可批量；文本任务并发，出图出片排队；失败的集跳过、给失败清单、可只重跑失败集；整批或单集可取消 |

## 4. 源码现状（已核实）与必须先核实的事项

**已核实的事实**（基于 `686bacb`，动手前仍需快速复核行号）：

1. **括号会被当成别名**：解析器做名称归一化时去掉括号内容 [[2](https://github.com/guo2157/director-lab/blob/686bacb/backend/app/services/script_parse.py)]，入库时括号内容拆成别名 [[3](https://github.com/guo2157/director-lab/blob/686bacb/backend/app/services/character_alias.py)]，解析提示词也禁止名字带括号 [[2](https://github.com/guo2157/director-lab/blob/686bacb/backend/app/services/script_parse.py)]。这是 Q18 改用「造型行」的原因。
2. **实体按项目存储**：角色、道具、场景都挂在单个项目（即单集）下，唯一键是「项目 + 名称」，跨集身份只能靠系列层表来建立。
3. **`series_assets` 已有身份字段但 `asset_id` 必填**：它是「系列公共资产身份：跨集稳定身份 + 默认视觉版本指针」[[4](https://github.com/guo2157/director-lab/blob/686bacb/backend/app/models/series_asset.py)]，`asset_id` 外键为 `nullable=False` [[4](https://github.com/guo2157/director-lab/blob/686bacb/backend/app/models/series_asset.py)]，存不了「只有文字、还没出图」的实体。变体表 [[4](https://github.com/guo2157/director-lab/blob/686bacb/backend/app/models/series_asset.py)] 和每集引用表 [[4](https://github.com/guo2157/director-lab/blob/686bacb/backend/app/models/series_asset.py)] 都可复用。注意 `EpisodeAssetRef.asset_id` 也不可空。
4. **单集「校验优化」是一个接口**：`script-normalize` 只调一次 LLM 出优化稿，不落库 [[5](https://github.com/guo2157/director-lab/blob/686bacb/backend/app/api/v1/script.py)]；代码检查部分是纯函数 `verify_normalize_output` [[6](https://github.com/guo2157/director-lab/blob/686bacb/backend/app/services/script_writing.py)]。单集**没有**「优化 → 检查 → 再优化」循环，需新写。`normalize_script` 在结果为空时抛 `LLMError('llm_invalid_output')`，循环里要捕获并计入轮次。两个接口单次输入上限都是 50000 字符。
5. **H3 可拍性约束在解析环节**：解析提示词要求单镜 3–10 秒 [[2](https://github.com/guo2157/director-lab/blob/686bacb/backend/app/services/script_parse.py)]，并要求换装受伤写进镜头状态而不拆角色 [[2](https://github.com/guo2157/director-lab/blob/686bacb/backend/app/services/script_parse.py)]。单集项目默认每集 90 秒 [[2](https://github.com/guo2157/director-lab/blob/686bacb/backend/app/services/script_parse.py)]，与系列默认 120 秒不同：**系列建集时必须把系列目标值写入该集项目的 `settings.episode_duration_target`**。
6. **预算按 token 估算**：预算 = 上下文窗口 × 输入占比 [[7](https://github.com/guo2157/director-lab/blob/686bacb/backend/app/integrations/token_estimate.py)]，窗口是全局配置，默认 128000 [[8](https://github.com/guo2157/director-lab/blob/686bacb/backend/app/core/config.py)]；模型能力模块能读到每个模型的输入上限 [[9](https://github.com/guo2157/director-lab/blob/686bacb/backend/app/integrations/model_capability.py)]。超长拆分已有字符预算换算 [[10](https://github.com/guo2157/director-lab/blob/686bacb/backend/app/services/series/script_submission_service.py)]。
7. **并发配置**：文本任务并发 3 [[8](https://github.com/guo2157/director-lab/blob/686bacb/backend/app/core/config.py)]，渲染并发 1 [[8](https://github.com/guo2157/director-lab/blob/686bacb/backend/app/core/config.py)]——正好是「文本并发、出图排队」。
8. **公共库会被自动覆盖（必须改）**：出图任务成功后自动同步公共库 [[11](https://github.com/guo2157/director-lab/blob/686bacb/backend/app/worker/executor.py#L2758)]，而同步逻辑遇到同名就覆盖 [[12](https://github.com/guo2157/director-lab/blob/686bacb/backend/app/services/series/library_service.py)]。这与 Q1、Q4 冲突。
9. **同名引入不认别名（必须改）**：`import_matches_for_project` 只按「类型 + 规范化名称」精确匹配 [[12](https://github.com/guo2157/director-lab/blob/686bacb/backend/app/services/series/library_service.py)]。
10. **切分器只认行首标记**：[[13](https://github.com/guo2157/director-lab/blob/686bacb/backend/app/services/script_chunker.py)]，现有正则只识别「第X集 / 场次N」，没有「第X章」。
11. **测试基线**：最近记录为 2402 passed [[1](https://github.com/guo2157/director-lab/commits/main)]。

**P0 必须先核实**（结果写进 `docs/DECISIONS.md`）：

- `alembic heads` 的实际输出（预期最新系列迁移为 `z1a2b3c4d5f0_series_library_assets`，以实际为准）。
- 全局 grep 所有读 `SeriesAsset.asset_id` / `series_asset.asset_id` 的位置，以及所有 `join(Asset, ...)` 涉及 `series_assets` 的查询，列出 `asset_id` 改可空后会出错的点。
- `executor.py` 中 `sync_project_assets` 的调用位置与上下文是否仍在约第 2758 行。
- 现有系列测试文件清单（预期包括 `test_series_v3_e2e.py`、`test_series_library_flow.py`、`test_series_v5_asset_library.py`、`test_series_asset_name_matching.py`、`test_series_extreme_episode_flow.py`、`test_series_parse_status.py`）和前端 `scripts/verify-series-v3.mjs`、`backend/scripts/selftest_series_3ep.mjs`。
- **造型行与对白正则冲突**：`script_writing._DIALOGUE_RE` 匹配「≤10 字名字 + 冒号 + 内容」，`造型：林动=受伤` 会被当成角色「造型」的台词，进而让守恒检查要求优化稿保留角色「造型」。必须确认并在 P4 把 `造型`（以及 `场次`、`旁白` 等保留前缀，按实际情况）排除出人物与对白抽取，同时让解析器把造型行映射为镜头 `costume` / `injury` 状态而不是对白。

## 5. 数据模型与迁移（P1）

**`SeriesEpisode` 新增字段**（全部可空或带默认值；章节直接挂在集上，**不建章节表**）：

| 字段 | 类型 / 默认 | 用途 |
|---|---|---|
| `chapter_title` | String(200) | 章节标题 |
| `chapter_text` | Text | 章节原文（导入时一字不改） |
| `chapter_hash` | String(64) | 原文哈希，复用 `content_hash` |
| `chapter_summary` | Text | 本章摘要（不复用 `synopsis`） |
| `source_kind` | String(16)，默认 `legacy_script` | import / manual / legacy_script |
| `content_kind` | String(16) | novel / outline / script |
| `generation_status` | String(24)，默认 `not_started` | not_started / generating / checking / passed / failed / confirmed / skipped |
| `generation_round` | Integer，默认 0 | 已执行的检查次数，上限 3 |
| `generation_report` | JSON | 最后一次代码检查报告（见 6.4） |
| `is_stale` / `stale_reason` | Boolean 默认 false / String(200) | 过期标记与原因 |
| `import_batch_id` | String(32) | 导入批次 |

**新表 `series_import_batches`**：id、series_id、filename、raw_text_path（原文存文件，不入库大字段）、encoding、split_rule、chapter_count、status、created_at。

**新表 `series_script_drafts`**（每轮版本留存，Q13）：id、episode_id、round（0 = 改写稿，1–3 = 第 k 次检查对应的稿）、kind（adapt / normalize / manual / upload）、content、content_hash、check_report（JSON）、created_at。确认保存时最终稿仍通过现有 `submit_user_script` 写 `SeriesScriptVersion` + 项目 `ScriptVersion`。

**`series_assets` 改造**：
- `asset_id` 改为可空（`batch_alter_table`，兼容 SQLite 测试库）；
- 新增部分唯一索引 `(series_id, asset_type, canonical_name) WHERE asset_id IS NULL`（SQLite 不支持时改为应用层幂等检查并记录）；
- 新增 `appearance`（Text，外形描述）、`entity_status`（draft / confirmed / merged / archived）、`source_chapters`（JSON，出现章节号）、`approved_asset_version`（Integer，审核通过的版本）。
- 文字阶段**不写** `EpisodeAssetRef`（其 `asset_id` 不可空），出图审核通过后再写。

**`series` 新增**：`target_episode_seconds`（默认 120）、`target_shots_min`（20）、`target_shots_max`（30）、`gen_concurrency`（默认取 `llm_job_concurrency`）。

**回填**：已有剧集 `source_kind=legacy_script`、`generation_status=confirmed`（豁免分析关口）；已有 `series_library_assets` 条目视为已审核。迁移必须 upgrade / downgrade 双向可跑。

## 6. 后端设计（P2–P5）

### 6.1 导入与切章 `services/series/chapter_import_service.py`（新增）

- **解码顺序**：BOM（utf-8-sig / utf-16）→ 严格 utf-8 → gb18030 → big5 → charset-normalizer 兜底（若依赖不存在则不引入新依赖，到 big5 失败即报错）。可借鉴 noveltoc 的做法 [[14](https://pypi.org/project/noveltoc/)]。
- **清洗**：统一换行、去 `\u3000` / `\xa0` 缩进、合并多余空行，清洗日志可审计（返回给预览）。
- **docx**：按段落样式名以 Heading / 标题 开头切；**md**：按行首 `#`。docx 依赖先确认 `python-docx` 是否已在依赖中，没有则在 `DECISIONS.md` 记录并只支持 txt / md。
- **章节正则**（`re.M`，只认行首，标题 ≤ 30 字）：

```python
NUM = r'[0-9０-９零〇一二两三四五六七八九十百千万]+'
PATTERNS = [
  rf'^\s*第{NUM}[卷部]\s*.{{0,30}}$',          # 卷：作为层级，不单独成集
  rf'^\s*第{NUM}[章回节集话幕]\s*.{{0,30}}$',
  rf'^\s*【第{NUM}[卷章]】.{{0,30}}$',
  r'^\s*(序章|序言|楔子|引子|前言|尾声|终章|后记|番外[^\n]{0,20})\s*$',
  r'^\s*(Chapter|CHAPTER)\s+\d+\b.{0,40}$',
  rf'^\s*第{NUM}\s*$',                          # 丢了「章」字，低置信度
]
```

- **防误判**：只匹配行首（反例是只判断一行里有没有「第」和「章」的写法 [[15](https://cloud.tencent.com/developer/article/1623438)]）；以句号结尾的候选剔除；章号转整数后检查单调、重复、跳变；相邻标题间距 < 300 字降低置信度并提示合并；开头连续大量标题视为目录页整体丢弃。中文数字转换复用并扩展 `script_chunker.cn_to_int`，支持逐位读法和全角数字。
- **兜底**：无标题时先试顶格短行，仍没有则按预算用 `split_text_by_blocks` 切分。
- **单章超长**：本章原文超过生成预算时，复用 `plan_split` / `_chars_budget`（改为公开函数）给出「建议拆成 N 集」，用户确认后才拆。
- **函数**：`decode_upload(bytes, filename)`、`split_chapters(text, rule) -> preview`（只读，带置信度与警告）、`import_chapters(db, series, preview_edits, batch)`（按预览结果建集，集号从 `next_episode_number` 往后追加，绝不插入中间）、`create_manual_chapter(db, series, title, text)`。
- **内容类型识别** `classify_content(text)`：场次标记 ≥ 3 或「名：台词」行占比 > 30% → script；列表或短句占比 > 40% 且对话很少 → outline；否则 novel；落在灰区时取前 3000 字交 LLM 判别（规则阈值为工程推断，作为常量可调，写进测试）。

### 6.2 逐章实体提取与合并 `services/series/entity_extraction_service.py`（新增）

- `extract_chapter_entities(episode)`：每次 LLM 调用只装一章，`chat_json` 返回 `{characters, scenes, props, costumes, summary}`；每个实体带 `name, aliases, appearance, evidence`。外形描述的写法借鉴 manjuyitiaolong：按年龄性别、脸型五官、发型发色、服饰、配饰、体型、气质的顺序，60–120 字 [[16](https://github.com/hubeiwuyanzhu/manjuyitiaolong/blob/main/references/02-image-desc-spec.md)]；服饰作为变体层，基础外貌保持稳定。摘要格式用「日/夜，内/外，场景全名，谁对谁做了什么」[[17](https://github.com/hubeiwuyanzhu/manjuyitiaolong/blob/main/references/01-scene-prompt-spec.md)]。
- `merge_series_entities(db, series)`：
  1. 归一化（全半角、空白、称谓后缀）；
  2. 标准名或别名完全相等 → 代码合并（复用 `build_alias_record`）；
  3. 候选对生成：同类型 + 编辑距离 ≤ 1 / 包含关系 / 共享姓氏；
  4. 候选对交 LLM 判别 same / different / unsure（只给这一对的描述与共现章节）；
  5. same 和 unsure 都进「待确认合并」清单，**不自动合并**——错误合并会把无关实体混在一起并向下游扩散 [[18](https://arxiv.org/html/2610.05573)]；
  6. 结果 upsert 到 `series_assets`（`asset_id=None`，`entity_status=draft`），保留来源章节；任何合并可撤销。
- 用户确认整表后 `entity_status=confirmed`，并生成**全书梗概**（对各章摘要做 map-reduce：先分别摘要，再对摘要做总摘要 [[19](https://cloud.google.com/blog/products/ai-machine-learning/long-document-summarization-with-workflows-and-gemini-models?e=0)]），有长度上限。

### 6.3 上下文预算 `services/series/context_budget.py`（新增）

- `effective_input_budget(settings, model)`：模型声明了 `max_input_tokens` 时取 `min(声明值, llm_context_window_tokens)`，否则取全局窗口；再乘 `llm_input_budget_ratio`；扣除系统提示词与输出预留。探测失败回落配置值。
- `assemble_chapter_context(db, episode) -> (prompt_parts, budget_report)`，固定放入：本章原文、本章出现的实体（按标准名 + 别名在原文中命中，屏蔽引号内台词）、最近 3 章摘要、全书梗概、系列目标值、H3 约束摘要。
- **超预算裁剪顺序**（先砍的在前）：更远的章节摘要 → 实体的非外形描述 → 低频实体只留名字 → 最近章节摘要压缩为一句 → 全书梗概压缩。**本章原文与 H3 约束永不裁剪**；本章原文本身超预算则走 6.1 的拆章建议。`budget_report` 写进生成报告供前端展示。

### 6.4 生成剧本循环与代码检查（P4）

**`services/series/script_checks.py`（新增）**，返回统一结构，只有 `error` 级会阻断和回灌：

```json
{"passed": false, "round": 2,
 "issues": [{"id":"E3","rule":"unknown_entity","severity":"error","scene":"场次2",
             "evidence":"出现「阿明」","expected":"使用标准名「李明」","fix_hint":"替换为标准名"}],
 "warnings": [], "stats": {"est_seconds": 131, "est_shots": 24}, "evaluate_ref": null}
```

四项检查：
1. `check_conservation`：直接取 `verify_normalize_output` 的 `checks.blocked` 与缺失项（对生成稿，守恒基准是**改写稿**而非小说原文）；
2. `check_format`：每集「第X集」、场次行「场次N 时间·地点」（复用 `SECTION_LINE_RE`）、对白「人物名：台词」、每场开头造型行格式；
3. `check_entities`：说话人和造型行人名匹配实体表标准名；用了别名报 error（要求替换为标准名）；表里没有的报 warning 并写入新实体候选（不阻断：规范化循环无法新增实体，路人/群演/声音按本集局部角色处理）；
4. `check_budget`：按对白字数与镜头粗估时长与镜头数，超出系列目标上限报 warning 并给出拆集建议（不阻断：守恒检查要求保留全部对白，回灌无法靠压缩对白消除超预算，拆集由用户在切章层确认）。

另有 `parse_costume_lines(text) -> [(scene, name, variant)]`：正则 `^造型[：:](.+)$`，按「，」拆、再按「=」拆，映射到 `series_asset_variants`；变体不存在时生成变体候选。

manjuyitiaolong 的几条规则可直接做成 warning 级检查：有引号才算台词、非台词行不出现说话类动词 [[17](https://github.com/hubeiwuyanzhu/manjuyitiaolong/blob/main/references/01-scene-prompt-spec.md)]；去标点后查台词重复，少于 3 字的不判 [[17](https://github.com/hubeiwuyanzhu/manjuyitiaolong/blob/main/references/01-scene-prompt-spec.md)]。注意 director-lab 的剧本格式仍是「人物名：台词」，**不要**改成对标方的「用时 画面【说话人】」格式，否则现有解析器与守恒检查都会失效。

**`services/series/script_generation_service.py`（新增）** `generate_episode_script(db, episode_id, *, mode)`：

1. mode=generate：`assemble_chapter_context` → 若 `content_kind=outline` 先扩写（扩写约束借鉴对标方：每章 1500–2500 字、必须有对话、写场景、人名全书统一、一章一个完整小事件 [[20](https://github.com/hubeiwuyanzhu/manjuyitiaolong/blob/main/SKILL.md)]）→ 章节改写：在 `script_writing.write_script` 增加 `adapt` 模式与新提示词 `script_adapt_system`（用 `_register_default` 注册，可在 UI 编辑），要求：只用注入的标准名、每场开头写造型行、按目标时长与镜头数控制、心理描写外化为可拍动作、单镜一个动作焦点；
2. `normalize_script(draft, settings)`（捕获 `LLMError` 计入轮次）→ `run_code_checks` → 存一条 `series_script_drafts`；
3. 不通过且轮次 < 3：只把 `error` 级问题清单 + 标准名表回灌，要求「只改列出的问题」；**回灌前比较内容哈希，没有变化直接判失败，不空转** [[21](https://github.com/hubeiwuyanzhu/manjuyitiaolong/blob/main/references/api-reference.md)]；
4. 通过 → `generation_status=passed`（待确认）；3 次仍不通过 → `failed`，保留最后一稿与剩余问题。
5. 理由：没有外部反馈时 LLM 很难自我修正 [[22](https://arxiv.org/html/2310.01798)]，多改一轮也可能把对的改坏 [[23](https://arxiv.org/pdf/2609.35832v1.pdf)]，所以由代码检查判卷、最多 2 轮。

mode=check（手改稿）：只跑 `run_code_checks`，不调用 LLM；mode=upload（上传的剧本）：先检查，不通过再进入第 2 步循环。

**确认保存**：`confirm_episode_script` 调用现有 `submit_user_script` 落版本，`generation_status=confirmed`。

**分析关口**：在 `POST /episodes/{id}/analysis` 的服务入口加前置判断：`generation_status != confirmed` 拒绝（错误码 `series_script_not_checked`）；`legacy_script` 集豁免。`script-evaluate` 结果只存进报告的 `evaluate_ref` 展示。

### 6.5 批量调度（P5）

- 复用现有 `Job`，新增 job 类型：`series_extract_entities`、`series_generate_scripts`、`series_check_scripts`、`series_batch_analysis`、`series_render_entities`、`series_sync_refs`；父 job 的 payload 记 `episode_ids` / `series_asset_ids`，每集一条子进度（pending / running / succeeded / failed / cancelled / skipped）。
- 文本类用信号量控制并发，上限 `min(series.gen_concurrency, llm_job_concurrency)`；429 / 5xx 指数退避，最多重试 3 次。出图出片进入现有渲染队列（`render_concurrency=1`），对标方的经验是出图和出片会互相抢锁 [[20](https://github.com/hubeiwuyanzhu/manjuyitiaolong/blob/main/SKILL.md)]。
- 单集失败不影响其他集；结束后汇总失败清单；「只重跑失败」= 把 failed 子项重新入队；取消 = 设置标志位，子项在步骤之间检查，**只清队列、不重启服务**。
- 批量分析只接受 `generation_status=confirmed` 的集，其余直接 skipped 并给出原因。

### 6.6 分析后衔接、按实体出图与公共库（P5）

- **绑定钩子** `bind_series_entities(db, project_id)`（放在 `library_service.py`）：解析确认后、`import_matches_for_project` 之前调用；把本集项目的角色、场景、道具按「标准名 + 别名」与 `series_assets` 匹配并记录绑定；匹配不上的进实体表待确认；已有审核通过图片的实体打 `skip_generation`，本集不再出图。
- **`import_matches_for_project` 补别名**：候选名集合 = `{name} ∪ split_entity_alias(name)[1] ∪ series_assets.aliases`。
- **按实体出图**：`series_render_entities` 以 `series_assets` / `series_asset_variants` 为单位出图，每个实体或变体只出一次，结果作为该实体的候选版本，等待审核。
- **审核通过才入库**：新增 `POST /series/{sid}/asset-library/{aid}/approve`，写 `approved_asset_version`、更新公共库、再给引用它的各集写 `EpisodeAssetRef`（复制快照）。
- **去掉自动覆盖**：`executor.py` 中出图成功后对 `sync_project_assets` 的调用改为只登记候选、不写公共库；`sync_project_assets` 加参数 `approved_only=True`，遇到同名**不覆盖**，改为新版本或新变体。
- **有新版本提示**：各集的快照版本 < 实体 `approved_asset_version` 时标记「有新版本」；`series_sync_refs` 支持批量同步。

### 6.7 过期传播

`mark_downstream_stale(db, series_id, reason, *, from_episode=None, entity_id=None)`：
- `chapter_hash` 变化 → 本集剧本过期；由于后续章节注入了它的摘要，`episode_number` 更大且尚未分析的集也标过期；
- 实体 `canonical_name` 或 `appearance` 变化 → 引用该实体的集标过期；
- 只改某集剧本 → 不传播；
- 已分析的集只设提示，不改任何数据；未分析的集由用户勾选后批量重新生成。

## 7. 接口清单（`api/v1/series_v3.py`）

| 方法 | 路径 | 入参 | 返回 |
|---|---|---|---|
| POST | `/series/{sid}/chapters/preview` | file 或 text，split_rule | 切章预览（标题、字数、置信度、警告、清洗日志） |
| POST | `/series/{sid}/chapters/import` | batch 预览 + 用户的合并/拆分/改标题编辑 | `{batch_id, episodes}`（追加到末尾） |
| POST | `/series/{sid}/chapters` | 手写：title、text | episode（含 content_kind） |
| PATCH | `/episodes/{eid}/chapter` | 修改原文或标题 | episode + `stale_affected` |
| POST | `/series/{sid}/entities/extract` | episode_ids? | job_id |
| GET | `/series/{sid}/entities` | type?、status? | 实体表 + 待确认合并组 |
| POST | `/series/{sid}/entities/merge-decisions` | `[{pair, decision}]` | 更新后的实体表 |
| POST | `/series/{sid}/entities/confirm` | — | 确认整表 + 触发全书梗概 |
| PATCH | `/series/{sid}/settings/targets` | 时长、镜头数、并发 | series |
| POST | `/series/{sid}/scripts/generate` | episode_ids | job_id |
| POST | `/series/{sid}/scripts/check` | episode_ids（手改或上传稿） | job_id |
| PUT | `/episodes/{eid}/script-draft` | 手改内容 | draft（自动只检查） |
| GET | `/episodes/{eid}/generation` | — | 状态、轮次、各轮稿与报告、预算报告 |
| POST | `/series/{sid}/scripts/confirm` | episode_ids | 逐集结果 `{updated, skipped}` |
| POST | `/series/{sid}/analysis/batch` | episode_ids | job_id |
| POST | `/series/{sid}/assets/render` | series_asset_ids / variant_ids | job_id（排队） |
| POST | `/series/{sid}/asset-library/{aid}/approve` | version | 实体 + 受影响的集 |
| POST | `/series/{sid}/episodes/sync-refs` | episode_ids | job_id |
| GET | `/series/{sid}/jobs/{job_id}` | — | 批量进度、失败清单 |
| POST | `/series/{sid}/jobs/{job_id}/retry-failed` · `/cancel` | episode_ids? | job |

**保留 / 调整**：`scripts/precheck`、`scripts/split-submit` 保留作为「导入成品剧本」路径（导入后同样走检查）；`library/*` 保留只读，写操作逐步迁到 `asset-library`；`episodes/{id}/assets/sync` 改为只同步已审核资产；`script-normalize` 不变。批量写入返回 `updated / skipped`，部分成功时语义清晰（对标方 coherent 接口的做法）。

## 8. 前端设计（P6）

**规范**：严格遵守 `DESIGN.md` 与 `global.css`：只用现有令牌、不加新色值，背景层级只有四档 [[24](https://github.com/guo2157/director-lab/blob/686bacb/DESIGN.md)]，不在 `.vue` 里写颜色字面量 [[24](https://github.com/guo2157/director-lab/blob/686bacb/DESIGN.md)]；断点只用 1100 / 768 / 480；状态用「颜色 + 形状 + 文字」三重编码；每屏一个主按钮；风险操作走 `ConfirmDialog`；图标用 ionicons5。

**复用组件**：`SeriesShell.vue`（顶栏，标签页改为「制作 / 角色设定 / 公共资产」）、`ProjectProgressRail.vue` 的竖列模式 [[25](https://github.com/guo2157/director-lab/blob/686bacb/frontend/src/components/ProjectProgressRail.vue)]、`StageCard.vue` 的「执行进度只读 + 批量操作可写」双卡 [[26](https://github.com/guo2157/director-lab/blob/686bacb/frontend/src/components/ui/StageCard.vue)]、`StatusTag`、`EmptyState`、`ConfirmDialog`、`AssetBatchToolbar`、`ScriptCompareModal`。

**新增**：`SeriesProgressRail.vue`（步骤：01 导入 / 02 切章 / 03 实体表 / 04 剧本 / 05 分析 / 06 资产 / 单集制作，每步后显示计数，锁定步骤用真 disabled 并在 aria-label 写原因），视图 `SeriesImportView`、`SeriesChaptersView`、`SeriesEntitiesView`、`SeriesScriptsView`、`SeriesAnalysisView`、`SeriesEntityAssetsView`，组件 `BatchJobPanel.vue`、`EpisodeDetailDrawer.vue`；路由 `/series/:id/import|chapters|entities|scripts|analysis|assets`；`api/seriesV3.ts` 与 `types/seriesV3.ts` 增加对应函数和 `ChapterPreview`、`GenerationReport`、`BatchJob` 类型。

**布局**：左侧系列流程栏 + 中间集列表（多选、筛选「未生成 / 失败 / 过期」）+ 右侧详情（「原文 / 剧本 / 检查」三个页签，剧本页签可切换「改写稿 / 第 1 轮 / 第 2 轮」并对比，检查页签列问题清单、预算报告、可制作性参考分）。顶部两张 StageCard：执行进度（已通过 x/y、生成中、失败、过期、取消批量）和批量操作（全选、按状态选、主按钮「生成剧本（n）」，全部通过后变为「确认全部（n）」）。

| 步骤 | 主区 | 主按钮 | 门禁 |
|---|---|---|---|
| 01 导入 | 拖拽上传 txt/md/docx，或「手写一集」表单；下方导入批次列表 | 上传小说 | 无 |
| 02 切章 | 左章节列表（标题、字数、置信度、超长警告），右原文预览高亮切点；合并下一章、光标处拆分、改标题、删除；已确认章节锁定 | 确认切章（N 章） | ≥ 1 章 |
| 03 实体表 | 角色 / 场景 / 道具分组表：标准名、别名、外形、出现章节、造型变体；「待确认合并 N 组」两两对照选「合并 / 不是同一个」；提取进度 | 确认实体表 | 合并候选处理完 |
| 04 剧本 | 集列表 + 详情；行状态：待生成 / 改写中 / 优化第 k 轮 / 校验失败 / 待确认 / 已确认 / 已过期 | 生成剧本（n）/ 确认全部（n） | 实体表已确认 |
| 05 分析 | 只能勾选已确认的集，其余置灰并说明原因；结果显示「复用 5 · 新实体 1 · 新造型 1」，新实体回流实体表 | 分析（n） | 剧本已确认 |
| 06 资产 | 按实体排列：主形象 + 变体、「用于第 1、3、5 集」、出图队列位置、审核；旧快照的集显示「有新版本」 | 出图（n）/ 同步（n） | 实体已确认 |
| 单集制作 | 每集「进入项目工作台」，单集页顶部加「返回系列」 | — | 本集资产齐全 |

**状态颜色**：待生成 `--text-tertiary`；生成中、分析中 `--brand-primary` 加呼吸；校验失败 `--danger-text`；待确认、资产待审核 `--state-warning`；已确认、已完成 `--state-success`；已过期 `--muted-soft`；已取消 `--text-secondary`。

**响应式**：≥ 1101 三栏；≤ 1100 流程栏变顶部横向步骤条、详情改右侧抽屉；≤ 768 单栏、批量操作条吸底、详情全屏抽屉；≤ 480 行压缩为两行、点击区域 ≥ 28px。批量进度直接在页面内显示，不另建任务中心。

## 9. 分阶段任务与验收

| 阶段 | 内容 | 必须新增的测试 | 验收条件 |
|---|---|---|---|
| **P0 基线与核实** | 跑全量测试记录基线；完成第 4 节「必须先核实」全部项；建立 `implementation-plan.md`、`HANDOFF.md` | — | 基线数字与核实结果写入 `DECISIONS.md`；不改业务代码 |
| **P1 模型与迁移** | 第 5 节全部字段、新表、`asset_id` 可空、回填；修复 grep 出的 `asset_id` 为空时会出错的点 | 迁移 upgrade/downgrade；`asset_id` 为 NULL 的行能正常序列化和列出 | 全量测试不低于基线；旧系列回归结果不变 |
| **P2 导入、切章、手写** | 6.1 全部；内容类型识别；系列目标值写入新建项目 settings | `test_series_chapter_import.py`（含第 10 节边界用例） | 30 章样例小说生成 30 集且原文一字不改；手写章节可保存；只能追加末尾 |
| **P3 实体表** | 6.2 全部；全书梗概 | `test_series_entity_merge.py`（精确合并、候选对不自动合并、撤销、`asset_id=None` upsert 幂等） | 样例小说无同一人物重复记录；「李明 / 小明」进候选而不是被合并 |
| **P4 生成剧本与分析关口** | 6.3、6.4 全部；造型行排除出对白抽取并映射到变体；`write_script` 增加 adapt 模式 | `test_series_script_checks.py`、`test_series_generation_loop.py`（mock LLM：第 2 轮通过；3 次都失败标 failed；内容哈希未变直接失败）、`test_series_context_budget.py`（裁剪顺序、原文不裁） | 未确认的集无法分析；手改只检查不调 LLM；每轮稿和报告可查；`造型：林动=受伤` 不产生角色「造型」 |
| **P5 批量、出图、公共库、过期** | 6.5、6.6、6.7 全部 | `test_series_batch_jobs.py`（并发上限、失败跳过、只重跑失败、取消）、`test_series_library_approval.py`（同名不覆盖转版本/变体、审核后才入库、别名引入）、`test_series_stale.py` | 文本并发不超上限、出图串行；出图成功不再直接改公共库；改原文或实体外形才过期 |
| **P6 前端** | 第 8 节全部 | `verify-series-v3.mjs` 增加新路由冒烟；类型检查与 lint 通过；对比度检查脚本通过 | 三档断点截图无溢出；锁定步骤有原因提示；页面无颜色字面量 |
| **P7 端到端验收与文档** | 新建隔离验收系列：导入 3–5 章样例 → 实体表 → 批量生成剧本 → 确认 → 批量分析 → 出图（ComfyUI 不可用则标待执行）；更新 `docs/series/16-novel-prelayer-*.md` 与 README 能力表 | 扩展 `selftest_series_3ep.mjs` 覆盖新流程 | 全量测试 ≥ 基线；真实 LLM 调用 ≤ 200；端到端报告写入 `docs/series-novel/acceptance.md` |

## 10. 测试与验收要点

**全局门禁**：每阶段结束全量后端测试不低于 P0 基线（参考值 2402 passed），新增测试全部通过，前端类型检查通过，工作区干净。

**切章边界用例**（直接写成 `test_series_chapter_import.py` 的参数化用例）：
- 正文里出现「他翻到第三章」不切分；
- 「第一百零二章」→ 102、「第四八二章」→ 482、「第１２章」→ 12；
- 开头 50 行连续标题的目录页不产生 50 个空章；
- 「楔子」「番外一 xxx」「尾声」各自成章；
- 「第一卷 第一章」同一行：卷作层级，章作一集；
- 只有「第286」（丢了「章」字）识别为低置信度；
- 超过 30 字的「标题行」按正文处理；
- 相邻标题间距 < 300 字提示合并；
- GBK、UTF-16 LE BOM、utf-8-sig 文件解码结果一致；`\u3000` 缩进与 `\r\n` 换行正确清洗；
- 无任何标题的 50 万字文本按预算切分，每块都不超预算；
- 「Chapter 12」英文标题；
- 已有 10 集时再导入，只能从第 11 集往后追加；
- 单章正文超预算触发拆集建议而不是静默截断。

**生成循环用例**：别名「阿明」被要求替换为标准名「李明」；表外人名进入新实体候选；时长超目标给拆集建议；`script-evaluate` 低分不阻断分析。

## 11. 附录：可借鉴清单与依据

manjuyitiaolong 只开源了制片助理技能和规范文档，软件本体闭源；它的流程是导入整本 txt、按「第N章」切章、按章直接做分镜，没有剧本层 [[27](https://github.com/hubeiwuyanzhu/manjuyitiaolong/blob/main/README.md)]。它的人物模型只有一人一描述一立绘，没有标准名、别名和造型变体 [[21](https://github.com/hubeiwuyanzhu/manjuyitiaolong/blob/main/references/api-reference.md)]，这正是 director-lab 实体表要补的空白。下表只列本计划采纳的部分：

| 借鉴点 | 来源 | 落到本计划哪一步 |
|---|---|---|
| 原文导入一字不改，改写结果另存 | [[20](https://github.com/hubeiwuyanzhu/manjuyitiaolong/blob/main/SKILL.md)] | 6.1 导入、`series_script_drafts` |
| 大纲扩写的硬约束（字数、对话、场景、人名统一、一章一事件） | SKILL.md | 6.4 大纲扩写 |
| 先校验后写库，错误与警告分级 | [[21](https://github.com/hubeiwuyanzhu/manjuyitiaolong/blob/main/references/api-reference.md)] | 6.4 检查报告只回灌 error |
| 内容哈希未变拒绝重跑 | api-reference.md | 6.4 回灌前哈希比对 |
| 连续多轮不过就停手交人 | [[20](https://github.com/hubeiwuyanzhu/manjuyitiaolong/blob/main/SKILL.md)] | Q13 最多 2 轮回灌 |
| 时长由代码累加，不让 LLM 填 | [[21](https://github.com/hubeiwuyanzhu/manjuyitiaolong/blob/main/references/api-reference.md)] | 6.4 `check_budget` |
| 名字出现在正文或摘要即入参考池，引号内不算 | [[17](https://github.com/hubeiwuyanzhu/manjuyitiaolong/blob/main/references/01-scene-prompt-spec.md)] | 6.3 只注入本章相关实体（升级为标准名 + 别名匹配） |
| 已出图不覆盖 | [[16](https://github.com/hubeiwuyanzhu/manjuyitiaolong/blob/main/references/02-image-desc-spec.md)] | 6.6 改为版本化，同名不覆盖 |
| GPU 生成串行、停止只清队列不重启 | [[20](https://github.com/hubeiwuyanzhu/manjuyitiaolong/blob/main/SKILL.md)] | 6.5 批量调度与取消 |
| 先做 1 镜验证再批量 | [[27](https://github.com/hubeiwuyanzhu/manjuyitiaolong/blob/main/README.md)] | P7 先跑 1 集再跑整批 |

MiniMax H3 剧本要点（写进 `script_adapt_system` 提示词，作为可编辑默认值）：单段最长 15 秒、2K、原生声音 [[28](https://fuser.studio/articles/minimax-h3-prompt-guide)]；每镜写清谁在画面里、物理动作、一个运镜及速度、光线、声音 [[28](https://fuser.studio/articles/minimax-h3-prompt-guide)]；人物发型服饰配饰要逐项写明以保持一致 [[28](https://fuser.studio/articles/minimax-h3-prompt-guide)]。director-lab 解析环节的单镜 3–10 秒约束比 H3 上限更严，以解析环节为准。



