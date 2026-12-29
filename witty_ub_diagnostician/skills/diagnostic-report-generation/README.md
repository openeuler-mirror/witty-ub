# diagnostic-report-generation

诊断报告**标准化生成与案例沉淀** Skill。Agent 只准备一份数据 JSON，由
`scripts/render_report.py` 用统一契约独立校验，并可渲染成 HTML 报告（6～7 个带编号的
顶层章节、9 类内容板块）；
报告经用户确认后可沉淀为**超节点诊断案例库**里可被检索的案例。

## 报告章节结构

多故障报告有 7 个连续编号的顶层章节：
`01 日志基本信息 → 02 事件诊断摘要 → 03 故障清单与关系(仅多故障) →
04 综合处置计划 → 05 统计分析 → 06 故障档案 → 07 诊断工作追踪`（单故障省略故障清单与关系，编号为 `01→06`）。
各板块字段清单与撰写原则见 `references/REPORT_BLOCKS.md`。
故障档案支持同级的 `faults[].error`（错误码构成与时间分布）和
`faults[].latency`（时延阶段定位）；通断数据提取与口径见
[ERROR_FEATURES.md](references/ERROR_FEATURES.md)，字段速查用 `--spec error`。

## 使用流程

1. KVCache 运行 `scripts/prepare_report.py <kb_id>`，使用首行返回的独立工作目录（仅续跑时追加该目录作为参数），按终端证据摘要分诊，保留完整快照供下钻。BRPC 用 `mktemp -d` 为每个任务分配目录，沿用批次诊断流程。
2. 用 `render_report.py --spec observations,explanation,top,incident_summary,root_cause,propagation,solution,statistics` 一次取字段。使用相邻 experience-skill 的 `search.sh --query "<现场症状>"` 获取经验文档路径。
3. 为各故障写观测、归因桶和 trace 引用。运行 `generate_report.py draft.json labelled.json --observations observations.json --labels-only --api-base <后端地址>`，有原始日志时传 `--log-dir`。已有完整草稿时省略 `--observations`。
4. 定界后按故障 ID 写一次 explanation.json。用 `render_report.py labelled.json --explanation explanation.json --validate-only` 校验，同一输入以 `--check-sections` 渲染 HTML 和完整 JSON 侧车。
5. 把报告路径与摘要交给用户；用户确认「报告 OK」后先确认整份报告
   （`POST /diagnostic_report/{report_id}/confirm`，带页面所见的 `expected_sidecar_hash`），
   再从目标故障生成案例草稿
   （`POST /diagnostic_report/{report_id}/faults/{fault_id}/case`）→
   `POST /diag_case_library/{case_id}/confirm`（走确认闸门，通过后才可被检索召回）
6. 处置执行 + 复测后：`PATCH /diag_case_library/{case_id}` 只补 `verification_json`
   （`closed_loop` / `observed_result` / `verified_by`，带 `expected_revision`）；
   **报告阶段严禁臆造验证结果**

详细流程见 [SKILL.md](SKILL.md)，案例字段契约见
[references/REPORT_SCHEMA.md](references/REPORT_SCHEMA.md) §3，
检索侧口径见 `../case-matching/SKILL.md`。
