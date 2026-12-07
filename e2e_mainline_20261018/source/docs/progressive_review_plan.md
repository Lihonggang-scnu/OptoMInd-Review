# 渐进式综述规划层

这层使用已经完成 A/B 阅读的论文卡片，交付完整写作细纲和按章整理的素材包。目标是把分类、取材、比较和章节安排尽量做在写作之前。

## 流程

1. 一级规划员阅读全量 B，提出初步主线和必要的工具需求。
2. 一级集中补充与定向精读并行执行；有结果后，根据实际所得完成一级大纲。
3. 面向共同大纲，分批阅读全部 B，逐篇提炼具体章节用途，再统筹章节范围、比较和衔接，合并二级工具需求。分批覆盖全部卡片，不以少数精读论文代替全量素材安排。
4. 二级集中补充与精读执行后，再更新共同章节安排。
5. 各章读取逐篇用途、原卡片中的研究条件说明和精读要点，形成具体细纲；完整 A/B 留在各章写作素材包，避免大上下文掩盖中间的论文。
6. 对全篇做局部完善，再把有实质贡献的补充研究安排到具体内容单元。具体用途与案例才算取材，候选名单长度不能代替细纲质量。

每一级只有一次集中补充窗口；一批可以包含多个明确缺口。工具内部继续复用已有的多通道检索、材料获取和 A/B 阅读。找到部分材料或未找到时，规划员根据当前材料调整设计，不不断重新开需求单。

定向精读默认参考额度为 40 篇，可通过 `--deep-read-limit` 调整。所有章节和两个层级共用额度。同一论文的任务尽量合并；已有解析可以作为输入复用。综述转述的原始研究保留同等使用价值，不因原研究全文未重新获取而降低权重。

## 使用

先预检，不发出模型或检索请求：

```powershell
python scripts/upgrade3/progressive_review_plan.py --preflight `
  --pool outputs/planning_support/20260923/practical_refresh/supplement_live/PLANNING_POOL.jsonl `
  --plan outputs/upgrade3/CROSSDOMAIN_REWORK/X1_microbiome_ICI/PLAN.json `
  --output-dir outputs/progressive_review_plan/20260924_microbiome/run01 `
  --topic-id microbiome_ici_review `
  --budget-ledger outputs/review_blueprint/20260922_phase1/budget.sqlite `
  --budget-limit-cny 35
```

真实运行将 `--preflight` 换成 `--run`，增加 `--key-file api_keys/qwen-api-key.txt`。`--stop-after level1` 或 `--stop-after level2` 可在阶段结束后查看内容，随后使用相同参数和 `--resume` 继续。默认章节并发 3、精读并发 3，可分别调整。

`--prior-reading` 可重复指定本题已经完成的定向精读结果。不要把其他题目的阅读材料混入本题。

当前采用 Qwen 3.5 Plus 思考模式完成全局构思、取材分配和协调，Qwen 3.7 Flash 完成阅读与按章细化；通过既有直连接口调用。`--chapter-model` 可单独调整细化模型。费用进入指定的同一份总账。上面的 35 元是本次实验既有授权总额，不代表新题目自动获得预算。

本地材料判断独立使用 Qwen 3.5 Plus，可通过 `--material-triage-model` 单独配置；不会改变 Flash 精读、检索式改写或章节模型。判断保留 8192 思考和 12000 答复额度及原有通用提示，Plus 使用原生 SSE、关闭供应商强制 JSON 模式，随后按既有 JSON 契约解析。

恢复时，已经由完成的规划阶段消费、且来源与反馈仍兼容的工具结果可作为历史材料保留。只有本地判断模型从 Flash 到 Plus 的后续配置变化可走此窄复用路径；其他输入、提示、容量或来源变化仍按正常契约验证。原阶段输入、契约、Flash 记录和失败尝试保持原样，`stage_reuse_receipts` 记录原输出与新意图的哈希及模型归属。未完成阶段使用新的 Plus 缓存身份，不把既有失败改成成功，也不自动导入独立探针回答。

本地分词器为 `data/tokenizers/qwen3_5_9b/tokenizer.json`。它估算上下文，并为托管模型差异及输出预留余量；真实 token 用量以服务返回为准。不会为了装入上下文而静默截掉论文。

## 交付

- `DETAILED_REVIEW_PLAN.md`：供人阅读的完整细纲。
- `DETAILED_REVIEW_PLAN.json`：结构化规划结果。
- `writer_packets/`：各章的细纲、对应 A/B 和详细材料。
- `stages/`：已完成规划阶段，可在继续运行时复用。
- `level1/`、`level2/`：工具调用产物。
- `CALL_COST*.json`：各次运行前后的共享费用状态。

细纲的内容单元应说明具体认识、展开顺序、案例、比较综合、必要条件和衔接。论文用途由内容决定，允许一篇用于多个章节；约 150 篇以上是材料充分时的长篇综述目标，不通过塞入无关论文凑数。

模型输入只携带一次有效提取内容及其中实际使用的参考条目，完整阅读产物仍留在本地。一次有限的补充搜索未找到某类论文，只能说明当前材料不足，不能据此断言该类研究不存在。

这是独立的升级模块入口，尚未替换旧 `run_review_harness.py` 的整条生产链。真实测试结果另见相应运行目录；离线测试不等于模型内容质量通过。

范围定稿输入中的 `new_and_upgraded_sources` 提供本轮材料更新及前两级明确精读请求所涉及来源的完整语义 A/B、已有有效精读与按身份绑定的工具材料；inventory 摘录仅用于导航。单次读取失败不清除已有材料。定稿请求沿用已有的请求内 JSON Pointer 共享机制，完整展开后与原材料逐字段一致，不截断科学内容。

若工具生产者已完成、下游定稿需要改输入后重做，可在同目录 `--run --resume` 明确指定 `--reuse-level2-producer-result MANIFEST.json`。清单 schema 为 `progressive.level2_producer_reuse.v1`，必须绑定 `topic_id`、`stage: level2_tools`、原 `input_sha256`、原 `cache_contract` 和原 `output_sha256`。仅当当前输入、模型及来源合同与原合同完全匹配时，复用现有 `_stage` 缓存并写复用 receipt；不改原 inputs/contracts。生产者的 complete 表示收集已结束，其内部 partial/failed 仍按原状态供应，不视为科学成功，也不导入被拒绝 raw。默认缓存与重试策略不变。

同一显式生产者复用途径也支持 `--reuse-chapters-producer-result MANIFEST.json`，仅绑定 `stage: chapters_tools`，schema 为 `progressive.tool_producer_reuse.v1`，其余输入摘要、完整合同和输出 SHA 检查相同。两个清单独立指定，不以消费者成功作为已审核生产者结果的复用前提，也不把内部失败改成功。旧 level2 清单 schema 继续兼容。需要更换章节模型时，通过正式 `--chapter-model` 参数及运行绑定表达；生产默认和其他模型角色保持原配置。

可显式使用 `--chapter-details-input-target-tokens 220000`，按保守输入计数将未完成章节的完整来源记录分批，再走原有章节合成。默认关闭；这是源记录批次的输入质量目标，不是模型硬容量，也不是科学质量保证。固定包络或单条完整记录超过目标时明确停止，不裁科学字段。合成仍按原 provider 硬容量预检，并在元数据记录是否超过该质量目标。每批思考与回答预算不变；成功批次和合成沿用原缓存，已完成章节先按原完整科学合同检查复用，不因新运行的分批目标重买。

分批章节细化有独立的局部职责：每批只依据本请求实际材料提出局部证据与章节任务，不为整章补造案例或数值；仅被提纲列出的编号不算已读证据。批次案例用 `source_handle` 和所供原题 `source_title` 保留身份与条件；原题只辅助核对。既有合成阶段负责整合各批为完整章并保留条件与原绑定。普通未分批提示保持原样，输入材料、模型及容量不变。
## Same-Plus unresolved merge recovery

同一 Plus 章节合并恢复只处理已保存且严格匹配的原生 `response_status:unresolved` 合并失败：章节、合并签名和成功批次合同必须一致，五个批次缓存继续复用。恢复请求保留原始失败文件、未决回答和各批完整计划；来源句柄从这些计划结构中提取，再附上原始完整来源行、候选导航和 `new_tool_materials`，不从全局材料池扩展。恢复使用相同章节模型、token 设置和硬容量检查，只建立一次持久 claim；最终结果通过现有结构与身份门后才写入合并缓存。未决或未知 finalizer 结果不覆盖旧失败，也不再次付费。明确导入但未接受的 scientific raw 仍走独立拒绝路径。

此路径由同目录 `--resume` 触发；首次遇到未决合章仍保存失败并退出，不宣称首次运行会自动闭环。一次收尾后仍未完成或费用未知时继续停止，保留原响应和占额。

后补来源进入章节路由时，优先使用有效的共享章节目录；共享目录为空而实际章节包已存在时，从章节包读取 ID、标题、职责、范围和衔接信息，材料原样保留。非空来源批次没有任何有效章节 ID 时在调用模型前明确报错，不能让模型猜目录或继续购买结构修复。

# Adaptive batch identity recovery

Adaptive chapter cases are checked against actual source, candidate and usable tool material identities; task-only paragraph references do not grant evidence identity and are not prohibited. Invalid case identities retain the original candidate and permit one durable repair with the same chapter model and token allowances. The repair rechecks findings and conditions from the supplied material; unsupplied cases may become explicit `deferred_sources`, with each interface error mapped by `repair_actions`. The merge receives the supplied-source union and pending tasks, and cannot treat unread material as completed evidence.

`--chapter-batch-candidates-from MANIFEST.json` explicitly imports already paid supervisor pairs as failed candidates, including rejected pairs. Schema `optomind.chapter_batch_candidate_recovery.v1` has `candidates` rows containing `chapter_id`, `batch_signature`, `gate_path`, `request_sha256`, `response_sha256` (file-byte SHA256). Internal pair hashes, exact original batch messages and effective model/settings must match. Original decisions remain unchanged. Unknown/failed repair claims stop without another payment; successful batch caches resume normally. This is an identity interface check, not scientific acceptance.
### 实际候选材料入口与免费重新校验（2026-10-18）

章节分批的身份校验同时读取顶层材料和 `candidate_navigation.candidate_materials` 内完整 A/B；仅有题名、ID 或任务引用的导航项不授予证据身份。旧校验误漏实际材料时，同消息、同批签名且原答哈希完整的原始回答可免费重新校验：结构和身份通过后记录 `identity_repairs/<signature>/free_revalidation.json` 并复用原答，不调用模型。旧修复请求、结果、失败和费用不改写；明确导入的未接受候选不会因这条恢复路径自动变为成功。



### 负责人实际增补材料与已付回答恢复（2026-10-18）

负责人后置校验将 `late_material_changes` 中实际携带的完整来源行，与顶层 A/B、精读、候选和工具材料一起交给原有身份及内容门。增补通知中的句柄、状态或题名本身仍不算已读材料；不会据此从全池借入未发送内容。

`--owner-candidates-from MANIFEST.json` 是显式的已付负责人候选恢复入口。`optomind.owner_candidate_recovery.v1` 的 `candidates` 项包含 `chapter_id`、`gate_path`、`request_sha256`、`response_sha256`，后两者为原 `REQUEST.json` / `RESPONSE.json` 文件字节 SHA256。程序重新核验原始消息、调用参数、模型、完整返回和内部哈希，再按当前实际材料合同分类。原生缓存重新载入造成的 JSON 对象键序或空白差异可按规范化 JSON 比较，但系统提示、JSON 外任务说明、数组顺序及所有字段值必须相同；候选导入不是质量通过。原回答、拒绝记录及费用保持不变，缺失来源或不完整计划仍保持未决，符合现有条件时只走既有一次有界合同修复。显式条目不匹配时停止，不转为购买一份新回答。正常首次运行无需此选项。

负责人请求中的 `owner_material_resolution` 在最终材料投影后重新计算，只报告实际发送的来源、候选、工具和增补入口。全池预解析记录另存为 `owner_material_resolution_preprojection.json`，不再以“负责人已读”形式发送。该运行元数据不进入科学缓存身份，已有合格章节可继续复用；正文来源身份仍以包内 `source_identity_map` 和实际 `source_materials` 为准，不能把模型附带的章节目录清单当作已读证据。


### 章内单元身份与案例阶段恢复（2026-10-18）

单元身份使用 `(chapter_id, unit_id)`；不同章节允许各自的 `U01`，同章重复仍拒绝。第一层保留完整原纲及本地 ID，并提供 `all_unit_refs`。重复本地 ID 的选择与跨章只读职责用 `unit_refs` / `related_read_only_unit_refs` 明确章节；无章限定的歧义引用不猜测。第二层可编辑 ID 仍属于当前章节，跨章只读职责以限定引用保留，不因同名误判编辑权限；合回完整细纲时使用所属章节定位。

同目录恢复时，合同及原输入完全一致的案例成功缓存继续复用；已被监督拒绝并保存为 `SupervisionError` 的案例批保持 failed/partial，不自动再次购买，也不填空冒充成功。材料、任务或参数改变后属于新请求；原响应、拒绝决定与费用记录保持原样。该隔离机制不等于程序具有自主科学审稿能力。
