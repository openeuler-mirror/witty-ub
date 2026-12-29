---
name: diagnostic-report-generation
description: >
  为当前资产库生成诊断报告（定界报告、定界文档）：补齐取证、逐故障分类、生成结构化 JSON，
  通过契约校验后渲染标准 HTML。也适用于仅输出定界结论与候选根因、仅交付 JSON 或按要求沉淀案例。
license: MIT
metadata:
  author: witty-ub-diagnostician
  version: "2.9"
  keywords: [诊断报告, 定界报告, 定界文档, report, HTML报告, 推理链, 故障传播, 源码分析, 统计分析, 知识库匹配, 工作追踪, brpc, ubsocket, umq, urma]
allowed-tools: >
  Bash(curl:*) Bash(cd:*) Bash(python3:*)
  experience-skill
---

# 诊断报告生成

「定界报告」「定界文档」均指本报告。输入为 `latency-analysis`、`failure-code-analysis`、`brpc-diagnosis` 或 HTTP API 取得的诊断结论和证据。为当前资产库生成报告时，自动补齐诊断取证、校验及 HTML 渲染，无需用户指定字段或模板。在线取证需 FastAPI（默认 9772），分类只需 Python 3 标准库，HTML 渲染另需 Jinja2。

## 生成报告的必走顺序

普通“生成诊断报告”必须按下列顺序执行。已有同范围、同证据的合格中间产物时，从第一个缺失环节继续。只问定界、只要 JSON、直接重渲染分别走下文对应入口。

同一步中，文件路径和字段已知、读取之间没有依赖时，必须合并为一次本地工具调用，只返回所需字段。例如，一次读取 GET/SET 快照中的阶段耗时、客户端耗时和样本数，按操作分别输出；读取 `labelled.json` 时一次提取各故障的 ID、标签、类型来源及报告范围计数。只有前一结果决定下一读取目标时才拆开调用。

1. **取证。** KVCache 先运行 `prepare_report.py`，直接使用其知识库核验结果和证据摘要。BRPC 使用下文的批次与节点结果。每次补查前必须能指出缺哪项证据、它会改变哪项判断或补齐哪个必填字段。先按摘要路径取已有快照，仅在对应范围无可用结果时请求接口。遇到空输出必须核对实际键路径，区分字段缺失与合法空集；禁止轮流猜字段或原样重发已成功的查询。
2. **核对观测。** KVCache 使用脚本生成的 `trace-plan.json`，无需手写观测。在同一工作目录运行下文的 `--auto-observations --labels-only`。缺少分组时核对异常和采集缺口，不虚构故障。已有人工观测、历史完整草稿和 BRPC 保留原入口。
3. **分类后写解释。** 取得各故障的脚本标签后，以 `labelled.json` 的故障 ID、标签来源、证据引用和已知缺口为依据，只取本轮要写的字段。按需一次查询所需解释板块的 `--spec`，直接按 ID 写解释。禁止为撰写摘要重新倾倒完整日志、分类字典或已有草稿。
4. **校验、渲染、交付。** 按下文运行独立校验和 HTML 章节自检。只修复报错涉及的输入，再从受影响的环节继续。自检成功且产物路径已返回，立即交付；禁止为核对同一结果重新分类、重新渲染或逐项搜索模板。

## 对话中的定界结论

1. 首行给出 **故障域 → 故障组件 → 故障类型**。多故障先列主故障，再逐条给标签和原因。已有同范围、同证据且能追溯到脚本决策的标准报告 JSON 时，逐字取对应 `faults[].conclusion` 的 `domain/component/type`。否则按下文运行 `--labels-only`，取成功输出。字典兜底须标“待核实”。脚本未定界时写“脚本未定界”并指出需补采的观测。只问结论无需渲染。
2. 在选定域和组件内，按本次置信度降序给出 2～3 个高置信度候选原因，每项附百分比、现场日志或指标及可验证或排除的检查。跨组件日志仅解释上下游影响，历史案例置信度仅属于该案例。只支持一项就列一项并说明区分其他解释所缺的观测；均不足时写“暂无高置信度原因”并给出取证方向。
3. 报告与对话中，`confirmed` 和置信度必须对应一句具体、有现场证据的判断。分类前填写的状态和分数只适用于当时记录的观测。引用案例匹配或分类器给出的根因时，必须标明来源；缺少本次现场验证时明确写“根因待核实”。例如可写“已确认 URMA 写超时；脚本依据案例定界为 ub端口故障-down，缺少现场端口状态”。禁止把观测的分数或案例的分数附到硬件根因上充当确认概率。

## 准备草稿与证据

复用同范围证据；手动补查前按[查询 API 速查](../case-matching/references/QUERY_API.md)取必填参数、可用筛选与响应字段。KVCache 固定取证在独立工作目录执行一次，核验知识库、日志列表，按 GET/SET 分取归因桶、错误码、Pod、链路和适用的错误分布，收集时间热点；命中错误码时附代表 trace 与关联日志。

```bash
scripts="${OPENCODE_CONFIG_DIR:-witty_ub_diagnostician}/skills/diagnostic-report-generation/scripts"
python3 "$scripts/prepare_report.py" "$kb_id"
```

新任务省略工作目录，脚本会创建独立临时目录。将输出首行「工作目录」后的绝对路径赋给 `work`，每次新开 Shell 都显式设置本任务的 `work`，不要按时间查找其他任务的目录。仅本任务续跑时在 `"$kb_id"` 后追加 `"$work"`。BRPC、已有草稿等跳过取证的任务先执行 `work=$(mktemp -d) || exit 1`，所有中间产物均放在本任务目录。

- 按用户范围传 `--log-id`、`--operation GET|SET`、`--start-time`、`--end-time`。可选接口失败见 `collection-status.json`；同目录重试只补缺失响应，保留已编辑的 `draft.json`。新调查另建目录。
- `basic_info.trace_scope` 记录用户要求的范围：单次上传填 `{"source_log_ids":["本次上传的日志ID"]}`，全库填 `{}`。仅用户限定时加 `operation`、`start_time`、`end_time`（左闭右开）。故障高峰时段另作证据。
- 有准确起止时间时按页提取错误分布；全库一页收全非空桶时按实际边界取有界快照。有界、同操作、可限定单文件时也取 AVG/P99.99，两份均为单桶才写卡片。GET/SET 保留独立范围和分母。仅用 `error_features.py` / `latency_features.py` 提取同范围快照，固定取证已完成的直接复用。多故障按范围取 `error-features-GET.json` 等，需按码拆分时可给 `error-series-GET.json` 中的 series 加 codes 再运行提取器。“待判定”结合 trace 确认。
- 自动分组先区分日志来源、集群和异常表现，同组事件间隔超过 180 秒另起一组。GET/SET 的统计仍分别提取。按直接传输异常、一般请求错误、对象未命中、连接重建、独立时延桶排序。仅有建链错误 1009 时与一般请求错误同级。同级先比较去重 Trace 数，再按时间及固定键排序。F01 为主故障，其余分组单独列出，不据此推断因果。按实际证据补充关系及处置建议。分组可能是同一根因的多个表现。
- KVCache 分类只读取通断异常与时延异常 Trace 的并集。取证脚本按日志来源在 `trace-plan.json` 的 `anomaly_traces` 保存去重 ID，通断取完整非零错误事件，时延取 `/log_parse_result/list` 中 `is_anomalous=true` 的全部分页。阶段 Top 和每组最多 5 条展示样本不能替代这份清单。旧计划缺清单时在同范围重新运行 `prepare_report.py`。
- 资产日志与显式 `--log-dir` 都先筛选异常 Trace，再做分类特征提取、相似度匹配、节点通信和软件规则复核。多故障在筛选后按组切分。核对 `label_matching.log_source.trace_filter` 中的 `requested` 和 `matched`，未覆盖的 Trace 需说明缺口。报告统计、分母和异常率仍用原始取证范围。[多故障分诊与计数](references/REPORT_DETAILS.md)
- `fault_type=brpc` 时，`basic_info` 取自 `brpc_diag_batch`，`conclusion.fault_function` 取自 `brpc_diag_node`，其余观测用于分类。`statistics` 取 `GET /brpc-diagnosis/batch/{batch_id}/summary`（components → top_pods / top_failure_modes → peak_window），全库用 `GET /brpc-diagnosis/knowledge/{kb_id}/summary`，可省略 `top_hosts`。

取证脚本在终端返回 `evidence-summary.json` 的内容。按 GET/SET 读取归因样本分母及异常标记数、错误码、热点、代表 trace 完整 ID、日志摘录与原始快照相对路径。写结论前必须核对两项口径：

- **耗时量的是什么。** 归因桶代表 trace 的 `evidence_ms` 取该桶定义的证据耗时，`client_ms` 取客户端总耗时。比较阈值或写最大值时必须使用同一指标、同一范围。
- **证据覆盖多少请求。** `attribution_sample` 仅覆盖该操作的归因样本。使用“全部”“均为”必须有同范围全量聚合或逐条核对支持该属性；抽查只能陈述抽查条数及其结果。KVCache 全范围去重计数读取分类后 `labelled.json` 的 `basic_info.trace_counts`，缺失时按“未取得”展示。

使用同一套入口检索经验并按输出的「文档」路径取所需段落：

```bash
sh "$scripts/../../experience-skill/search.sh" --query "<现场错误或症状>" --top-k 3
```

若用户指定人工观测文件，使用 `--observations 文件路径` 代替 `--auto-observations`，字段见 `render_report.py --spec observations`。保留用户给定的主次、Trace 和阶段引用。

## 故障分类

草稿 `conclusion.domain/component` 留空，`type` 按证据从[只读分类字典](references/log_label.json)选取，证据不足可为 `null`。有与当前证据相符的脚本标签直接复用。否则在撰写解释前运行：

```bash
python3 "$scripts/generate_report.py" "$work/draft.json" "$work/labelled.json" --auto-observations --labels-only \
  --api-base "${WITTY_API_BASE:-http://127.0.0.1:9772}"
```

标签输出和同名 `.matching/` 已存在时拒绝覆盖。需要重新分类时在本任务目录指定新文件名，后续校验、渲染使用新路径。已有完整草稿时省略 `--auto-observations`。仅在脚本明确提示类型缺失时，才可在 trace-plan.json 对应故障补写 classification_fallback，不改动其他字段。

分类命令在标准错误输出一行“分类耗时”，列出实际执行的阶段；多故障的同一阶段累计计时。排查慢分类直接使用本次输出。

在线 KVCache 默认自动定位，受管上传归档复用后端解压、拆分后的日志。同机读取共享的预处理目录，跨机按资产绑定获取处理后的日志，外部目录需两端同路径只读共享。显式 `--log-dir` 用于离线回放或提供已解压的现场原始日志。工作目录保存 API 快照。在线用 `--api-base`（省略时读 `WITTY_API_BASE`），省略 `--cases`；跨库读取已确认案例供逐故障引用，K4 只用其中已验证闭环的案例。离线可用 `--cases` 固定候选，无地址和候选时用已发布或内置参考库。运行资源随 skills 提供，推理不读 GT 或实验目录，不训练，部署权重与 LOO 逐折权重分开。

1. **误操作优先**。故障 `evidence_traces[].status_code` 或 `error.code_distribution.items[].code` 命中 `1/9/12/17/28/2000/2001/2004/2006/3000/3001/3002/3004/3006/3007/3009` 时，定为 `用户 → 业务故障 → 误操作故障-KVCache使用问题`，仅召回该类历史案例。
2. **域与组件由脚本确定**。单故障用报告级预测；多故障保留总体预测，再用每条故障的结构化观测与引用的 trace 日志分类，仅该故障无法分类时退化为余弦 K4。域取所选组件所属域，分类字段不进入查询特征。[默认分类策略](../case-matching/references/DEFAULT_LABEL_POLICY.md)
3. **同组件内选类型**。优先采用有效的草稿类型。缺失时按代表 Trace 的 URMA 发送错误、传输证据匹配的同组件案例、概念相似度、共享 `failure_mode_id` 的独立来源共识、排序最高且标签合法的同组件案例依次选择。具体条件见 [默认标签策略](../case-matching/references/DEFAULT_LABEL_POLICY.md)。脚本已选组件但提示缺类型时，才在观测文件（完整草稿模式为原稿）对应故障的 `classification_fallback` 补字典内的 `type` 与现场依据 `reason`，交生成器校验。未选出可映射组件时保留未定界，取得新现场观测后再运行。禁止为改变定界而重跑或并列其他域与组件。
4. **解释定界**。最终三级标签须为字典同一条记录的非空字符串。顶层和逐故障 `label_matching` 留存策略、模型 ID、观测哈希与退化原因，逐故障 `fault_type_decision` 记录类型来源。读取分类命令输出的各故障标签，按 ID 在 `explanation.json` 一次写入摘要、根因、传播、证据缺口与建议；引用案例时按需读取对应故障的 knowledge_matches。渲染器将解释与 labelled.json 合并。报告正文、摘要与对话逐字沿用脚本定界。

## 报告契约与交付

- 诊断工作追踪的四项汇总必填。`workflow.session_id` 和 `workflow.duration` 必须是非空文本，`workflow.total_steps` 和 `workflow.api_calls` 必须是非负整数，允许实际计数为 0。KVCache 固定取证会自动填写，出报告时更新总耗时。手写草稿和 BRPC 报告在草稿中填写这四项，`explanation.json` 不接收 `workflow`。
- 顶层用 `report/basic_info/incident_summary/faults[]/fault_relations[]/action_plan[]/statistics/workflow`，经验检索放 `experience_refs[]`（字段见 `--spec experience_refs`）。新报告即使单故障也显式写 `faults[0]`，至少含 `id/role/status/severity/title/conclusion`，用非 `auto:` 的稳定 ID 供确认后派生案例。渲染器只为历史扁平报告自动包装 F01。置信度为 0～1 的 JSON 数值，最多两位小数。
- 每条故障的 `conclusion.one_line_conclusion` 必填。多故障另填 `incident_summary.one_line_conclusion`，单故障省略该字段时复用故障结论。摘要和结论须为非空文本，禁止用 `null`、空白或字符串 `"null"`、`"None"` 占位。
- 事件摘要分类取自 `primary_fault_id`，综合置信度用 `incident_summary.confidence`；每条故障仅在解释阶段填写 `faults[].conclusion` 下的 `confidence`、`affected_scope_pct`（百分数，不带 %）和 `affected_scope_desc`。故障清单和档案共用这组字段，不在故障顶层重复填写。HTML 卡片显示域、组件、影响范围和置信度，类型保存在 JSON。页头和事件摘要的影响范围显示主故障 `affected_scope_pct`，有 `basic_info.trace_counts` 字段时统一显示全报告异常 Trace 占比，未取得时显示“—”。多故障的 `incident_summary.overall_impact` 仅作摘要卡片下方的说明，各故障档案仍显示各自的占比。
- KVCache 定界后由生成器调用 `POST /stats/report_trace_counts`，按 Trace ID 去重，故障事件、时延异常及交集写入侧车供摘要和故障档案共用。自由文本只描述本故障证据，全局计数与占比由模板展示。离线可用 `--trace-stats` 指定同范围接口响应，缺失时页面标未取得；BRPC 用批次摘要。
- 综合处置计划的每条 `action_plan[].action` 都要写明具体操作，用 `fault_ids` 关联故障。没有有效计划时，渲染器会汇总各故障的短期和长期措施。仍无措施时显示“当前无建议的处置措施”。
- HTML 章节按日志基本信息、事件诊断摘要、故障清单与关系（仅多故障）、综合处置计划、统计分析、故障档案、诊断工作追踪连续编号，多故障 7 节，单故障 6 节。九类内容板块还包括档案中的分析结论、解决方案、根因分析、故障传播链、知识库匹配及源码分析。Jinja2 模板生成独立可打印 HTML，CSS 绘制图表，内联 SVG 绘制断轴锯齿，无 JS 依赖。

解释写完必须独立校验，退出码 0 才交付。明确只要 JSON 时，直接在 labelled.json 补齐正文，运行 `python3 "$scripts/render_report.py" "$work/labelled.json" --validate-only` 后交付 JSON。普通“生成诊断报告”默认在同一轮完成校验、渲染和逐故障 HTML 节点自检：

```bash
python3 "$scripts/render_report.py" "$work/labelled.json" --explanation "$work/explanation.json" --validate-only && \
  python3 "$scripts/render_report.py" "$work/labelled.json" --explanation "$work/explanation.json" --check-sections
```

完整草稿已补写正文时，两条命令省略 `--explanation`。正式渲染再次使用与导入相同的契约，检查顶层字段、枚举、嵌套证据、根因/传播/知识匹配、`share_bar` 合计与 GET/SET 混桶。成功回显 ≤15 行摘要。退出码 2 按提示修 JSON 后重跑，3 检查模板，4 检查 Jinja2，5 检查写权限和输出路径冲突；不手写 HTML。

正式报告省略输出路径，默认写入 `$WITTY_REPORT_DIR/<kb_id>/report_<kb_id>_<时间戳>.html`，容器默认根目录为持久卷上的 `/var/witty-ub/reports`；本地调试可用 `--kb-id`。同目录的同名 JSON 供前端读取，`labelled.matching/` 中的 `report{,.structured,.raw,.mined}.json` 等观测旁车复制至报告的同名 `.matching/`。同库同秒发布时自动追加序号，按渲染器返回的实际路径交付。生成报告不会删除历史报告或旁车。显式指定的输出路径或同名旁车已存在时拒绝覆盖。

已有报告用于匹配，按[观测导出](references/EVIDENCE_EXPORT.md)生成基线及旁车，不重生成报告、不改 GT。直接重渲染只更新展示。用户要求沉淀案例时，先生成完整报告并取得用户确认，再逐故障预览、确认案例；处置和复测后才填写 `verification_json`。[案例沉淀](references/REPORT_DETAILS.md#案例沉淀报告确认后三步链路)
