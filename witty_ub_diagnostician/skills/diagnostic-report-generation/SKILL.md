---
name: diagnostic-report-generation
description: >
  把已完成的诊断结论生成通过统一契约校验的数据 JSON，并可渲染成标准化 HTML
  诊断报告（7 个带编号的顶层章节）。报告由 scripts/render_report.py 校验并调用
  Jinja2 模板生成：Agent 只负责按契约准备一个数据 JSON，不手写 HTML、不内联渲染模板。
  当诊断完成后需要在对话中给出定界结论和候选根因，或输出结构化报告、沉淀案例时使用本 Skill。
  平台里「定界报告」「定界文档」指的就是本 Skill 产出的诊断报告。
license: MIT
metadata:
  author: witty-ub-diagnostician
  version: "2.8"
  keywords: [诊断报告, 定界报告, 定界文档, report, HTML报告, 推理链, 故障传播, 源码分析, 统计分析, 知识库匹配, 工作追踪, brpc, ubsocket, umq, urma]
allowed-tools: >
  Bash(curl:*) Bash(cd:*) Bash(python3:*)
  experience-skill
---

# 诊断报告生成 (Diagnostic Report Generation)

新诊断报告通过 `scripts/generate_report.py` 写出选定的完整故障分类，再调用渲染器。
Agent 准备观测与诊断数据，按现场证据在分类字典中选择草稿类型。生成器优先采用
[数值分类器与余弦 K4](../case-matching/references/DEFAULT_LABEL_POLICY.md)选出的有效组件，
在该组件下依次使用适用的草稿类型、匹配历史案例的类型及 Agent 补填的字典兜底类型。
报告级及逐故障策略、模型 ID、观测哈希、退化原因写入 `label_matching`。
单故障采用报告级预测。多故障保留总体预测，每条故障用自身结构化观测和引用的 trace 日志运行分类器，仅在该故障无法分类时采用余弦 K4。
`--log-dir` 提供现场原始日志。在线生成时，案例来源统一使用 `--api-base`，省略 `--cases`。生成器跨库读取已确认案例供报告引用，K4 使用其中已验证闭环的案例。
省略地址时生成器读取 `WITTY_API_BASE`。离线复现可以用 `--cases` 指定固定候选，未配置地址和候选时使用发布或内置参考库。
分类字段不进入查询特征。生成器按每条故障记录最终分类的来源。

已有报告用于匹配时，按[观测导出](references/EVIDENCE_EXPORT.md)生成基线、
`.structured.json`、`.raw.json`，不重生成报告、不改 GT。
`render_report.py --spec/--validate-only`继续用于格式查询和校验；直接重渲染历史报告仅改变展示，
不能当作已运行新标签诊断。默认模型、参考库、配置和推理代码均在 skills 下，推理只依赖标准库；渲染另需 Jinja2。
运行不读取实验目录或 GT，也不训练模型。部署全量权重与 LOO 逐折权重分开，离线训练与评估工具不随 skill 打包。

把诊断结论渲染为**独立 HTML 报告**（7 个带编号的顶层章节，内含 9 类内容板块）。
零 JS 依赖，CSS 绘制图表、内联 SVG 绘制断轴锯齿，可直接在浏览器打开或打印。

术语区分：**顶层章节**是渲染出的 7 个带编号章节；**内容板块**（日志基本信息、
分析结论、解决方案、根因分析、故障传播链、统计分析、知识库匹配、诊断工作追踪、
源码分析）是数据结构维度，其中多数渲染在单条故障档案内部，两套编号不同。

## 对话中的定界结论

用户询问“定界结论是什么”“可能是什么原因”等诊断结论时，直接在对话中按以下顺序回答。涉及多个故障时先列主故障，再按故障分别给出标签和原因。

1. **三级故障标签**。首行按 `故障域 → 故障组件 → 故障类型` 展示。已有与本次诊断范围及证据一致的标准报告 JSON 时，逐字取对应 `faults[].conclusion` 的 `domain`、`component`、`type`。尚无完整标签时，用本次观测按下文生成流程运行 `generate_report.py --labels-only`，从成功输出的 JSON 取值即可。只问结论时无需渲染 HTML。若采用兜底分类，在标签旁注明“待核实”。
2. **可能原因**。针对同一故障比较不同的致因机制，尽量给出 2～3 个有现场证据支持、置信度高的候选，按本次诊断置信度从高到低排列。每项写明原因、置信度（百分比）、支持该判断的日志或指标，以及可验证或排除它的检查。历史案例的置信度只适用于该案例。现场证据只支持一项时就列一项，说明还缺哪项观测才能区分其他解释；均无充分依据时明确写“暂无高置信度原因”，给出下一步取证方向。

## 前置条件

本 Skill **不负责诊断**。使用前必须已从 `latency-analysis` / `failure-code-analysis` /
`brpc-diagnosis` Skill 或直接 HTTP API 调用拿到诊断结论与证据。
运行环境须能访问 FastAPI 后端（默认 9772 端口）以取证，并提供 python3 + jinja2
用于报告渲染（部署镜像已内置 python3-jinja2）。

## 生成流程（4 步）

**步骤 1 收集数据**：数据来源速查表见 `references/REPORT_BLOCKS.md`
（组件定位、统计分布、故障模式、知识库、代表 trace、历史案例）。

KVCache 报告在 `basic_info.trace_scope` 记录用户要求的范围。单次上传填
`{"source_log_ids":["本次上传的日志ID"]}`；全知识库填 `{}`。用户明确限定操作或时间窗时再加
`operation`（GET/SET）、`start_time`、`end_time`（左闭右开）。故障高峰时段属于诊断证据。
生成器在定界完成后调用 `POST /stats/report_trace_counts`，按 Trace ID 去重，
把全报告的故障事件数、时延异常数及交集写入侧车，供摘要和各故障档案共用。
自由文本只描述故障本身的证据；全局计数和占比由模板展示。离线生成可通过
`--trace-stats <同范围接口响应.json>` 复用统计，缺少统计时页面显示未取得。BRPC 沿用批次摘要。

**步骤 2 写数据 JSON**：把本次报告的**全部模板变量**写进一个 JSON 文件
（如 `/tmp/report_data.json`）。字段清单用脚本查，**不要整体读模板**
（`templates/report.html` 约 98 KB）或预读整份 references：

```bash
cd witty_ub_diagnostician/skills/diagnostic-report-generation/scripts
python3 render_report.py --spec top          # 顶层契约、枚举与单故障兼容规则
python3 render_report.py --spec statistics   # 单板块字段清单（可换任意板块名）
```

字段含义、示例与各板块撰写原则按需查 `references/REPORT_BLOCKS.md` 对应小节。
每次生成报告前读取 [references/log_label.json](references/log_label.json)，
按下文「故障分类」规则准备观测与可确认的分类。

**步骤 3 校验 JSON（强制）**：写完 JSON 后必须先运行独立校验；即使用户明确要求
不生成 HTML，也不能跳过：

```bash
cd witty_ub_diagnostician/skills/diagnostic-report-generation/scripts
python3 generate_report.py /tmp/report_data.json /tmp/report_labelled.json --labels-only \
  --api-base "${WITTY_API_BASE:-http://127.0.0.1:9772}" --log-dir /path/raw_logs
python3 render_report.py /tmp/report_labelled.json --validate-only
```

该模式把观测旁车写到标签 JSON 旁的 `/tmp/report_labelled.matching/`（`report.json`、
`report.structured.json`、`report.raw.json`、`report.mined.json` 等）；步骤 4 正式渲染时
会把这些旁车复制到报告目录，使它们与 `.html` / `.json` 同目录。

如果生成器提示具体故障缺少完整分类，读取提示中的中间 JSON，结合该故障的根因、日志、
错误码和匹配记录，从 `references/log_label.json` 选出最贴近现场证据的一条。中间 JSON 的
`conclusion.component` 有值时，必须在该组件下补选类型。组件为空时，从字典选一条完整路径。
在原稿对应 `faults[]` 项添加 `classification_fallback`（与 `conclusion` 同级），填写该条记录的
`domain`、`component`、`type`，并用 `reason` 简述选择依据。然后重跑上述分类和校验命令。
兜底分类作为待核实判断记录。保留原有诊断证据、故障状态和置信度。只交付分类和校验都成功的产物。

该模式与正式渲染调用同一个校验函数，但**不加载 Jinja2/模板、不写 HTML 或报告侧车、
不写报告目录、不清理报告目录**；观测旁车只写到标签 JSON 旁的 `.matching`，报告目录里的
副本由步骤 4 落盘。退出码 `0` 才表示 JSON 满足当前渲染契约；退出码 `2` 时按错误修正
JSON 并重跑。用户只要 JSON 或明确说“不渲染 HTML”时，到此交付已应用固定标签的 report_labelled.json。

**步骤 4 渲染（需要 HTML 时）**：宽泛的“生成诊断报告”默认继续生成 HTML；只有用户
明确只要 JSON / 不渲染时才跳过：

```bash
cd witty_ub_diagnostician/skills/diagnostic-report-generation/scripts
python3 render_report.py /tmp/report_labelled.json
# 默认输出 $WITTY_REPORT_DIR/<kb_id>/report_<kb_id>_<时间戳>.html（容器内
# WITTY_REPORT_DIR=/var/witty-ub/reports，由 witty-ub-reports 卷持久化），
# 同目录写同名侧车 .json（原样报告数据，前端「诊断报告」列表靠它取标题/故障数）；
# 并把标签 JSON 旁的观测旁车复制到同目录 report_<kb_id>_<时间戳>.matching/（含
# report.json / .structured.json / .raw.json / .mined.json），供自动训练与重渲染复用。
# 不要传 out 参数把报告挪到 /tmp 或仓库目录；本地调试可用 --kb-id 指定目录名。
# 渲染成功后会清理同知识库目录下的未确认旧报告（report_<kb_id>_*.html、报告侧车
# .json 及观测旁车 .matching/），
# 该知识库通常只保留最新一份；已确认的报告、已绑定确认案例的报告不清理（其原文
# 是案例回指的证据），取不到确认状态时也不清理。
```

正式渲染会再次使用与步骤 3、导入链路相同的报告契约校验（必需顶层键、字段枚举、
嵌套的错误分布/时延特征、根因/传播/知识匹配字段、`share_bar` 百分比合计、
GET/SET 混桶），成功后**只回显 ≤15 行摘要**（输出路径/侧车/章节/故障/统计/提示）。
渲染退出码：`0` 成功 / `2` 数据或渲染错误（按提示改 JSON 后重跑）/ `3` 模板缺失 /
`4` 缺 jinja2 / `5` 写盘失败（目录不可写）。**校验失败时修正 JSON 后重跑，
不要改用别的方式手写 HTML。**

**渲染后自检（强制）**：渲染成功后抽查输出 HTML，确认 JSON 中实际提供的适用区块
已出现；没有现场证据而按纪律省略的区块不要求补造：

```bash
grep -c -e 'lat-name' -e 'chain-step-title' -e 'pnode-label' -e 'kb-match-id' \
  "${报告输出路径}"
# 对 JSON 中已提供的 latency/root_cause/propagation/knowledge_matches，
# 对应计数应 >0；否则按 `python3 render_report.py --spec <板块名>` 修正后重新渲染
```

**不得交付“JSON 有数据、HTML 却为空”的区块。没有可靠数据时按契约省略，不得为满足
固定计数而编造时延阶段、传播链或知识匹配。**

## 报告契约（硬约束）

顶层变量：`report` / `basic_info` / `incident_summary` / `faults[]` /
`fault_relations[]` / `action_plan[]` / `statistics` / `workflow`。

章节顺序固定，编号连续：
`01 日志基本信息 → 02 事件诊断摘要 → 03 故障清单与关系(仅多故障) →
04 综合处置计划(有则显示) → 05 统计分析 → 06 故障档案 → 07 诊断工作追踪`
（单故障为 `01→05`）。**统计分析放在故障档案之前**：先给事件级横向定位，
再逐个档案纵向深挖。

**单故障兼容（仅存量/历史报告）**：渲染器仍可接收旧的扁平变量（`conclusion` / `error` / `latency` /
`solution` / `root_cause` / `propagation` / `knowledge_matches` / `source_code`）并自动包装成
F01 档案，但**新生成的报告一律禁止使用扁平结构**：单故障也必须显式写出 `faults[0]`
（至少含 `id` / `role` / `status` / `severity` / `title` / `conclusion`）。扁平结构没有稳定
故障 ID，后端「确认报告 → 生成案例」链路无法定位故障，报告确认后无法入案例库；只有
`faults[].id` 为稳定 ID（非 `auto:`）的故障才能从报告派生案例。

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
| 结论 | `conclusion{domain,component,type,affected_scope_pct,affected_scope_desc,confidence,key_findings}` | 历史报告兼容空分类 |

> 关键纪律：`root_cause` 提供对象时 `reasoning_chain[]{step_label,title,...}` 或
> `confirmed_root_cause` 至少一项有效；`propagation` 提供对象时 `chain[]` 每节点至少
> 有 `label`；`solution` 提供对象时 `short_term/long_term/verification` 至少一项非空；
> `knowledge_matches[]` 每项至少含 `id` 与 `match_logic/symptom/root_cause` 之一。
> 校验与渲染前都会执行 `normalize_compat` 就地转换，保证两者对同一份数据口径一致。

> 自动附加字段：`render_report.py` 在渲染/落盘前会调用
> `POST /log_failure_event_result/log_semantic_profile`（需 `WITTY_API_BASE` + `kb_id`/`kb_name`）
> 把「日志语义错误码轮廓」写入 `basic_info.log_semantic_profile`。该字段随文档持久化，报告确认
> 建案时自动进入案例库，并在案例检索的「日志语义码次级通道」中作为排序信号使用；Agent 无需手工填写。

### 故障分类

`faults[].conclusion` 的 `domain`（故障域）、`component`（故障组件）、
`type`（故障类型）分别取自只读参考 [log_label.json](references/log_label.json)
同一条记录。最终报告的三个字段都必须是非空字符串。草稿中证据不足的层级可暂填 `null`。
例如 Worker 进程退出的路径为 `软件` → `Worker故障` →
`Worker故障-进程退出`。单故障 KVCache 报告卡片显示全报告异常 Trace 占比；每项故障可用
`affected_scope_pct`、`affected_scope_desc` 描述其自身影响范围。多故障事件使用 `incident_summary.overall_impact`。事件摘要的分类取自 `primary_fault_id`
指定的主故障，综合置信度仍使用 `incident_summary.confidence`。

- **误操作故障规则优先**。故障证据中的 `evidence_traces[].status_code` 或
  `error.code_distribution.items[].code` 命中 `1、3、9、12、17、28、2000、2001、2004、2006、3000、3001、3002、3004、3006、3007、3009`
  任一码时，生成 `用户` → `业务故障` → `误操作故障-KVCache使用问题`，历史案例也按此类召回。
- **脚本优先定组件**。脚本选出的组件能映射到字典时，故障域取该组件所属的域。
  Agent 草稿中属于该组件的 `type` 优先采用。
- **其次使用历史案例**。草稿缺少同组件的有效类型时，使用该组件下已确认的匹配案例类型。
  优先采用共享 `failure_mode_id` 的独立来源共识，其次采用排序最高且有完整合法标签的同组件案例。
- **最后按字典兜底**。草稿和案例都缺少同组件的合适类型时，Agent 结合现场证据从该组件下
  补选类型，在原稿对应故障的 `classification_fallback` 中填写完整路径。生成器校验后才输出最终报告。
  脚本未选出可映射的组件时，依次采用有效的完整草稿、匹配案例的完整路径及 Agent 补选的完整字典路径。
  `label_matching.fault_type_decision` 记录所采用的分类路径及来源。
- HTML 卡片展示故障域、故障组件、影响范围和置信度。故障类型保存在报告 JSON 中。
- 多故障逐条分类。主故障的分类用于报告摘要，个别故障的置信度来自其自身诊断。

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
输入示例、来源和缺失纪律见 [references/ERROR_FEATURES.md](references/ERROR_FEATURES.md)。

- 每条故障限定自己的时间/故障域/错误码范围，GET/SET 各一套；无可靠数据则省略并说明限制。
- 计数为**逐码命中次数**，同一 trace 可命中多码，不称为去重失败请求数或业务失败率。
- 分页不全不补零，未知窗/不完整窗分别显示 `—` / 已取得计数下界，比例留空。
- 长时段合并相邻原始桶求和，保留展示粒度和真实查询；不把合并后的峰值说成原始秒级峰值。

### 时延段特征（有上游响应才填）

`faults[].latency.stages[].features` 可携带归因桶的分布、计数、Client 对照、
长尾程度、基线比较、分窗走势及代表 trace 拓扑/错误码。保留现有 `p99` 等展示字段；
新特征契约、逐字段来源/作用和提取方法见 [references/LATENCY_FEATURES.md](references/LATENCY_FEATURES.md)。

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

## BRPC 诊断报告差异

`fault_type=brpc` 时：`basic_info` 来自 `brpc_diag_batch`；
`conclusion.fault_function` 来自 `brpc_diag_node`，其余观测作为故障分类证据；
`statistics` 改用 `GET /brpc-diagnosis/batch/{batch_id}/summary`
（components → top_pods / top_failure_modes → peak_window；kb 全域用
`GET /brpc-diagnosis/knowledge/{kb_id}/summary`）；`top_hosts` 无对应，可省略。

## 典型使用场景

| 用户请求 | 前置条件 |
|---------|---------|
| "把刚才的诊断写成报告" / "生成一份诊断报告" | 本会话已运行诊断 Skill；未诊断则先回诊断 Skill |
| "为当前资产库生成诊断报告" | 自动完成当前资产库的诊断取证、JSON 校验和 HTML 渲染；用户无需指定 JSON 字段或模板 |
| "生成定界报告" / "出一份定界报告" | 同上一行：定界报告即本 Skill 产出的诊断报告，一句话即走完整链路，不反问字段或模板 |
| "生成报告 JSON，不渲染 HTML" | 写 JSON 后仍须执行 `--validate-only`；通过后交付 JSON，不生成 HTML/侧车 |
| "把这个案例沉淀到经验库" | 先生成完整报告并取得用户确认，再按上文「案例沉淀」三步链路写入案例库 |
