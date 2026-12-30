# 报告专项规则

### 字段口径对齐（渲染器契约字段）

**新报告必须直接使用渲染契约字段名产出数据**，不允许沿用历史旧字段结构；旧结构只是
渲染器 `normalize_compat` 兼容转换的兜底输入（针对存量报告自动映射，不改变 Agent 生成口径）：

**置信度统一口径**：报告内所有名为 `confidence` 或 `confidence_on_reference` 的字段，
数据层一律使用 **0~1 的 JSON number**，最多保留两位小数（例如 `0.9`），禁止新产出
`high`、`高`、`90`、`"90%"`、`"高90%"` 等字符串或百分制数值。HTML 展示层统一转为
百分比（`0.9` 显示为 `90%`）。渲染器仅为存量报告兼容 `high/medium/low`、
`高/中/低`、百分制数字及带百分号写法并归一化；纯定性存量值固定映射为
`high/高=0.90`、`medium/中=0.60`、`low/低=0.30`，无法识别的文本会被校验拒绝。

| 板块 | 渲染契约字段（必须产出） | 旧结构（仅兜底，禁止新报告使用） |
|------|------------------------|----------------------------------|
| 根因分析 | `root_cause.reasoning_chain[]{step_label,title,description,evidence}`、`root_cause.confirmed_root_cause`、`root_cause.supporting_knowledge` | `root_cause{primary, hypotheses[]{cause,evidence}, reasoning}` |
| 故障传播链 | `propagation.chain[]{label,detail}`、`propagation.impact_scope[]` | `propagation.chain[]{step,component,action,result}`、`propagation.conclusion` |
| 解决方案 | `solution.short_term[]`、`solution.long_term[]`、`solution.verification[]`（每项为渲染文本） | `solution.steps[]{step,action,expected,risk}`、`solution.conclusion` |
| 知识库匹配 | `knowledge_matches[]{id,rank,stars,match_logic,symptom,root_cause,solution}` | `knowledge_matches[]{title,summary,confidence}` |
| 时延阶段 | `latency.stages[]{name,p50,p90,p99,baseline,ratio,share,status,detail}` | `latency.stages[]{p50,p90,max,share_pct}`（p99 自动从 max/p90 兜底） |
| 结论 | `conclusion{domain,component,type,affected_scope_pct,affected_scope_desc,confidence,key_findings}` | 历史报告兼容空分类，缺失的置信度和范围说明可从旧字段 `faults[].confidence`、`faults[].affected_scope` 迁移 |

> 关键纪律：`root_cause` 提供对象时 `reasoning_chain[]{step_label,title,...}` 或
> `confirmed_root_cause` 至少一项有效；`propagation` 提供对象时 `chain[]` 每节点至少
> 有 `label`；`solution` 提供对象时 `short_term/long_term/verification` 至少一项非空；
> `knowledge_matches[]` 每项至少含 `id` 与 `match_logic/symptom/root_cause` 之一。
> 生成新报告时，`key_findings`、`impact_scope`、措施、验证方法和 `fault_ids` 即使只有一条也用文本数组。
> `excluded`、`confirmed`、`simplified` 和 `need_independent_fix` 使用 JSON 布尔值。排除依据写在 `evidence`。
>
> 旧版数据经 `normalize_compat` 处理后，校验、渲染和 HTML 自检共用 `report_view.py` 的展示规则。
> 展示转换不写回侧车。整段方案保留原文，未标明期限时不推断短期或长期。
> 无法确定结构的推理链、传播节点和错误关联按 JSON 路径报错。内置模板在正式发布前自动自检。

> 自动附加字段：`render_report.py` 在渲染/落盘前会调用
> `POST /log_failure_event_result/log_semantic_profile`（需 `WITTY_API_BASE` + `kb_id`/`kb_name`）
> 把「日志语义错误码轮廓」写入 `basic_info.log_semantic_profile`。该字段随文档持久化，报告确认
> 建案时自动进入案例库，并在案例检索的「日志语义码次级通道」中作为排序信号使用；Agent 无需手工填写。

### 历史报告宽松导入

新报告照常执行严格校验。旧报告以 `--allow-incomplete` 导入时，渲染器保留原有质量提示，
在展示副本中兼容旧版字段。带统计口径的百分比同时显示数值和原文；仅有分数、次数或
“无法计算”等说明时仅展示原文，不据此绘制占比。时间热点说明按时间显示，旧工作流的
`action` / `name`、`detail` 分别补充缺失的标题和结果。展示内容不会写回报告 JSON。

### 多故障分诊（先分诊，再分配诊断深度）

宏观概览后必须先区分"多异常现象"与"多独立故障"，按三信号判定：

| 信号 | 归并为同一故障 | 拆为独立故障 |
|------|--------------|-------------|
| 时间窗 | 同一尖峰窗，或 A 稳定领先 B 1~3 分钟（级联时序） | 时间窗互不重叠 |
| 故障域和故障组件 | 域相同或存在上下游调用关系 | 域不同且无调用关系 |
| 影响面 | 故障 pod/host 集合为包含关系 | 影响集合互不相交 |

- 同一根因引起的多个异常 → **归并为一个故障**，多表现用传播链 `branches` 展示，不拆开
- A 导致 B（三信号满足级联）→ A `role: primary`、B `role: secondary`，关系
  `type: causes`；次生故障若已能被上游解释则置 `simplified: true`（只渲染结论，
  必要时加方案）并填 `upstream` / `need_independent_fix`
- 两个根因互不依赖 → 各自 `role: independent`，关系 `type: independent`
- 只是多个尚未确认的候选原因 → 属同一故障下的候选假设，在根因推理链中用排除步骤
  体现，**禁止认定为多个故障**；必须单列时 `status: suspected`
- 同根因用 `common_cause`；仅时间上先后但因果未证实必须用 `correlated`
  （模板以虚线+琥珀色表达，与 causes 的红色实线严格区分），
  **禁止把相关性写成因果性**

多故障必填 `incident_summary`（一句话说清"识别了几个故障、谁是主故障、什么关系"，
不要把根因堆在一句话里）与 `fault_relations[]`（`from`/`to`/`type`/`confidence`/`evidence`）。
跨故障措施须在 `action_plan[]` 中**合并、去重、排序**：一条措施解决多个故障时只写
一条、用 `fault_ids` 关联多个编号。

### 故障档案与折叠纪律

`faults[]` 每项独立携带结论/错误码时间分布/时延阶段/根因/传播链/知识库/方案/源码。多故障时档案
**默认全部收起**，收起态卡片头必须给出一行一句话结论
（复用 `conclusion.one_line_conclusion`，使不展开也能看出发生了什么）；单故障默认展开，
此时不重复展示该行。故障清单、关系图、处置计划、统计阶段表中的编号链接会自动展开
并定位；打印/导出 PDF 时自动全部展开。

### GET 与 SET 是两套独立口径

`statistics` 用 **`stage_breakdowns`** 数组承载（GET 一套、SET 一套，各调一次
`/stats/stages`，`operation` 分别传 GET/SET）并列呈现；只有一种操作时也可用单对象
`stage_breakdown`（同时存在时以 `stage_breakdowns` 为准）。**禁止把两种操作的阶段
混进同一套 `share_bar` 百分比**；也禁止为 SET 编造 `create_latency` /
`publish_latency` / `urma_processing_us` 分段（解析路径不产出）。

### 通断故障分布（faults[].error）

`error` / `mixed` 类故障有时间聚合证据时，填 `faults[].error`：错误码构成、
随时间的分布及结论；「扁平单故障同样支持顶层 `error`」仅为渲染器对存量扁平结构的兼容
能力，**新报告不适用**（新报告必须产出 `faults[]`，见「报告契约」）。不关联时延阶段。
从本次已保存的 `/log_failure_event_result/list_time_aggregated_failure_events`
分页请求/响应，**必须用** `scripts/error_features.py` 离线提取；不得让模型手工拼装该块。
字段查 `--spec error`，
输入示例、来源和缺失纪律见 [references/ERROR_FEATURES.md](ERROR_FEATURES.md)。

- 每条故障限定自己的时间/故障域/错误码范围，GET/SET 各一套；无可靠数据则省略并说明限制。
- 计数为**逐码命中次数**，同一 trace 可命中多码，不称为去重失败请求数或业务失败率。
- 分页不全不补零，未知窗/不完整窗分别显示 `—` / 已取得计数下界，比例留空。
- 长时段合并相邻原始桶求和，保留展示粒度和真实查询；不把合并后的峰值说成原始秒级峰值。

### 时延段特征（有上游响应才填）

`faults[].latency.stages[].features` 可携带归因桶的分布、计数、Client 对照、
长尾程度、基线比较、分窗走势及代表 trace 拓扑/错误码。保留现有 `p99` 等展示字段；
新特征契约、逐字段来源/作用和提取方法见 [references/LATENCY_FEATURES.md](LATENCY_FEATURES.md)。

- 必须用 `scripts/latency_features.py` 从本次已保存的请求/响应提取，按桶 key 取结果；
  不得让模型手工计算或拼装 `features`；
  它不联网，不自动把桶匹配成物理阶段，也不替 Agent 决定 `status`。
- `/stats/stages` 是互斥归因桶，只有证据耗时 P50/P90/max，**不能补出 P99**；
  请求计数占比不等于耗时占比，`fail_cnt` 是异常标记数，不等于请求失败数/超时数。
- 对照/分窗须有各自 `/stats/stages` 响应；拓扑/错误码须来自同桶 Top trace 的
  `/trace/list` 响应。没取到就省略对应可选块，不填 0 或推测值。
- 所有比例只描述参与分类的样本；保留 `sample_cnt`、`truncated`、口径注记和请求范围。
  Top trace 补查覆盖率不代表全量数据覆盖率，不从 Top 样本推断总体节点集中度。

### 页头平均时延 / P99.99 时延口径

报告若展示“平均时延”或“P99.99 时延”指标卡，数值必须来自本次已保存的两次
`POST /log_parse_result/metrics/latency` 响应：请求除 `sample_mode` 分别为 `avg`、
`p9999` 外完全相同，并显式使用 `bucket_seconds=3600`、相同 `kb_id`、`log_id`、
`operation`、`start_time`、`end_time`。两次响应都只能有一个 `metrics[]` 点；把该点
`total_latency` 原始数值逐字保存到 `source.observed_total_latency_ms`，卡片 `value`
由渲染器按前端 tooltip 的相同规则生成（ms/us/ns、固定 3 位）；`sub` 注明
“1小时桶 / operation / log_id”。禁止让模型
自行计算、对多个桶二次聚合、跨日志文件合并，或从 `/stats/stages` 的 P90/max 推导。
响应不是单桶时省略这两张全局卡片，或收窄故障时间窗后重新取证。此规则保证报告值与
前端关键时延趋势选择 1 小时时的单点 AVG/P9999 完全同源。
卡片必须保留 `source.endpoint`、完整 `source.request`、
`source.response_path="result.metrics[0].total_latency"`、`source.returned_points=1` 和
`source.observed_total_latency_ms`；渲染前校验器会拒绝缺少原始值、同源证据或两个
请求范围不一致的报告，并覆盖模型手写的卡片值，从而保证与前端显示一致。

### 知识库匹配纪律

- `generate_report.py` 按每条故障故障归类召回同类已确认案例，用同版观测向量的余弦相似度排序，最多展示 3 条。无同类可比观测时该故障无历史案例。
- 历史案例由生成器写入 `knowledge_matches`，包含来源 `diag_case_library`、故障分类路径和相似度，适用性默认为 `reference`。草稿中的历史案例引用由本轮排序结果替换。
- 原稿可补充故障模式、错误码或经验知识条目。填写实际 ID，并用 `source` 标明 `failure_mode_knowledge`、`status_code_knowledge`、`experience-skill` 或 `rag`。保留现场证据和适用性说明。
- 已确认案例可作为待验证假设，结论需有本次现场证据支撑。用于探索的相近码或旧表案例可作为排查线索，报告仍记录现场真实错误码。

## 证据锚点纪律（faults[].evidence_traces[]）

每条故障可附 **0~5 条代表 trace 锚点**，让读者拿着 trace ID 回到现场复现结论
（`GET /trace/{id}` 或 `POST /trace/list`）。字段契约见
`references/REPORT_BLOCKS.md`「evidence_traces 块」。

取数（**均属本流程已调用的接口，不新增调用**）：

| `kind` | 来源 | 取值 |
|--------|------|------|
| `latency` | `POST /stats/stages` 响应 | 该故障**归因桶**的 `top_traces[]` 前 1~3 条 |
| `error` | `POST /log_failure_event_result/list_trace_events` | 按该故障 `status_code` + `pod`/`host` + 故障时间窗过滤后的返回行 |

纪律：

1. **禁止编造**：`trace_id` 必须逐字来自本次工具响应；不得凭印象、不得复用历史报告或
   知识库案例里的 ID，不得改写长度或大小写。
   现场响应提供 `failure_mode_id` 时，按原值写入所属故障的锚点，供故障类型匹配使用。
2. **`why` 必须可复核**：写明桶 key（如 `GET·URMA超时`）或完整过滤条件
   （status_code + pod + 时间窗）。`latency` 类必须点明"证据耗时 Top"口径——
   `top_traces` 是"桶内**证据耗时** Top"，代表该阶段耗时最极端的请求，
   **不等于故障最严重或最具普遍性**，不点明口径会被误读为严重度排序。
3. **只从归因桶取**：不跨桶凑数，跨桶 trace 属其它故障的证据，列错会把读者引向错误结论。
4. **允许 0 条**：取不到就省略该键或置 `[]`，**不得为填满而降低选择标准**。
   键缺省 / `null` / `[]` 三者行为一致，模板整块不渲染（不出标题、不出占位符）。
5. **上限 5 条**：超过 5 条对读者无增量，只稀释报告密度。
6. **不写数据保留期声明**：报告不加"锚点有效性以底层数据保留期为限"一类注记。
7. **数组内不重复**：同一 trace 同时命中时延与通断时只列一条，另一侧信息并入 `why`。

若报告之后要沉淀案例，0 条 trace 不等于没有证据：`error_features.py` /
`latency_features.py` 输出中保留的 `source.endpoint + request` 会被服务端转换为可复现的
API 证据锚点。既无代表 trace、又无上述真实请求来源时，案例预览会明确列出
`evidence_json` 缺失，Agent 不得补造。

## 案例沉淀（报告确认后，三步链路）

报告渲染完成后，若用户认可报告，可把它沉淀为**可检索的历史案例**。契约与字段映射见
`references/REPORT_SCHEMA.md` §3（**不是**旧的 `DiagnosisCaseModel` 桥接口径）：

1. 把报告路径与一句话摘要交给用户，等用户明确点头；
2. 用户点头后先确认**整份报告**：`GET /diagnostic_report/{report_id}` 取
   `report.current_sidecar_hash`，再 `POST /diagnostic_report/{report_id}/confirm`
   （`expected_sidecar_hash` = 页面所见哈希，`reviewed_by` = 用户标识）。侧车已变化时返回
   409，必须刷新后重新确认——**未确认的报告不能派生案例**；
3. 逐故障沉淀：`GET /diagnostic_report/{report_id}/faults/{fault_id}/case_preview` 预览
   服务端映射（缺字段在 `missing_fields` 中列出），再
   `POST /diagnostic_report/{report_id}/faults/{fault_id}/case` 建草稿 → 
   `POST /diag_case_library/{case_id}/confirm`（`confirmed_by` = 用户标识）——通过确认闸门
   后案例才进入可检索集合。两级分类与故障指纹由服务端从已确认报告复制，客户端不得自填；
4. 处置执行 + 复测后：`PATCH /diag_case_library/{case_id}` **只补** `verification_json`
   （`closed_loop` / `observed_result` / `verified_by`）；`closed_loop=true` 必须同时给
   `method` / `observed_result` / `verified_by`，`verified_at` 由服务端补；请求带
   `expected_revision`（页面所见的案例版本），版本冲突返回 409 后刷新重试。

确认闸门（`confirm` 的硬条件，缺一即被拒）：`draft` 态、`evidence_json` ≥1 条带 `kind`
的可复现锚点、`remediation_json` ≥1 步、**至少一个可匹配信号**（`status_codes` /
`failure_mode_ids` / `latency_components` / `log_keywords` / `hosts` / `pods` / IP /
`cluster_name`，`operation` 不计入）、`confirmed_by` 非空。**闸门不要求验证闭环**。
报告派生案例在确认时还会复核源报告仍处于已确认状态、故障指纹与分类快照未变化。

纪律：

- **`verification_json` 报告阶段必须留空。** 处置尚未执行，`observed_result` 只允许在
  执行 + 复测后经 `PATCH` 回填；臆造验证记录比没有验证更坏。
- **只写本次报告里真有的事实**：`log_keywords` 用现场日志原文短语，IP / Pod / 错误码
  必须来自现场观测，`version_json` 无可靠来源就不填。
- 报告阶段确认的案例 `closed_loop` 为假，检索侧按「待验证处方」处理，
  `applicability` 上限 `adjust`——不要把它当成已验证的黄金案例。
- `archived` 案例不可再改；`confirmed` 案例只开放 `verification_json`，内容物已冻结。
