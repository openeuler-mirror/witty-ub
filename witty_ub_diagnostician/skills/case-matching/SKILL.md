---
name: case-matching
description: >
  历史案例特征匹配与检索 Skill。从现场证据提取分布特征（错误码分布、超时时延段、
  故障模式、时间形态、影响范围、机理关键词），调用
  POST /diag_case_library/search 从**已人工确认**的超节点诊断案例库宽召回候选，
  再做候选检索；用报告级分类器选择标签，退化为全特征余弦 K4；按 applicability 判定可迁移性，
  采纳后回写命中。身份特征（IP/Pod/主机/集群名）不参与匹配。
  当需要判断"这个现象以前是否发生过"、"有没有可复用的处置经验"、"这个根因是否有先例"时使用。
license: MIT
compatibility: >
  Bundled classifier inference and cosine matching require Python 3 standard library only.
  HTTP API access to FastAPI backend on port 9772 is used for explicit case-library lookup.
metadata:
  author: witty-ub-diagnostician
  version: "3.3"
  keywords: [案例匹配, 历史案例, 分布特征, 软匹配, 经验复用, 知识库匹配, L1L2L5, diag_case_library, diagnosis_case, 反证检查]
allowed-tools: >
  Bash(curl:*) Bash(cd:*) Bash(python3:*)
  experience-skill
---

# 案例特征匹配

用本次 KVCache / BRPC 观测或已有诊断结论检索历史案例。案例只提供待验证的根因和处置假设。现场诊断用 `latency-analysis` / `failure-code-analysis` / `brpc-diagnosis`，写报告及沉淀案例用 `diagnostic-report-generation`。[案例字段契约](references/CASE_FEATURE_CONTRACT.md)

## 默认标签与已有报告

`match_cases.py`、`match_baseline.py` 和新报告生成器共用 `scripts/default_matching.py`。一次匹配固定同一发布版本，优先使用分类器（内置和后台重训均用按特征族加权的 `all_context_v2`），全特征余弦 K4 同时提供案例参照与退化路径。单故障取报告级预测，多故障保留总体预测并按各自观测分类，仅无法判定的故障退化并记录原因。退化到 K4 后仍无可比案例时保留空标签，误操作规则优先。

- 推理只需标准库，默认资源随 skill 发布。内置权重来自 537 份报告；已确认案例增删触发后台重训、原子发布，训练中再次变更会按最新数据重启。数据不足停用分类器，用当前参考库的 K4，库页可查训练状态。诊断时不训练或调参。
- 模型首选 Worker 时检查同集群对端活动或双目标各自重试成功；仅双目标重试成功且全特征和日志模板 K4 均选 OS 时改判 OS。按驱动调用、双客户端超时、Jetty 导入和 TCP 回退记录复核软件组件，逐故障记录采用或撤回的证据。输入、故障索引与复核规则见[默认策略](references/DEFAULT_LABEL_POLICY.md)。
- 已有报告在本 skill 的 `scripts/` 目录用 `python3 match_baseline.py --report report.json --log-dir /path/raw_logs --out baseline.json` 一次导出基线及同名 `.structured.json/.raw.json/.mined.json`；匹配时自动读取旁车。查询不读报告答案、GT 或身份名字，历史观测未知时留缺。新报告由 `diagnostic-report-generation/scripts/generate_report.py` 调同一策略。
- 仅需解释旧候选打分时查[软匹配权重、share 与历史实验](references/FEATURE_SPEC.md)、[旧底座](references/BASELINE_MATCHING.md)或[组合评分](references/COMBINATION_MATCHING.md)。报告文字不参与默认决策。用真实标签研究日志模式见[监督特征挖掘](references/SUPERVISED_FEATURE_MINING.md)：候选提取器不读 GT，标签仅用于离线关联和训练；仓库根 `scripts/fault_label_loo/` 的 LOO 成绩来自逐折拟合。

## 1. 提取现场特征

手动查询前按[查询 API 速查](references/QUERY_API.md)构造对应端点的请求，从指定响应字段取数。按[六层特征与 JSON 骨架](references/FEATURE_SPEC.md)保存 `operation`、时间窗和至少一类分布特征（错误码、故障模式、超时时延段、机理关键词等）。GET/SET 各自取证，保留独立视图与分母，报告层再决策。沿用已取得的 `kb_id/log_id` 和时间范围；IP、Pod、主机、集群名字只标来源。

- KVCache 按操作取 `POST /stats/stages`、`/stats/error_codes`、`/stats/pods`、`/stats/links`、`/stats/heatmap`、`/trace/list` 和 `/log_failure_event_result/list_trace_events` 的适用观测。BRPC 先取 `GET /brpc-diagnosis/batch/{batch_id}/summary` 定位组件、Pod、时间窗与模式。`GET /failure_mode/{id}`、`GET /failure_mode/status_code/{code}` 只补充知识解释。
- 只填实际观测的码、模式和归因桶，`share` 取真实统计占比，`log_keywords` 取本次日志原文短语。建议内联 `log_semantic_profile`（可复用报告 `basic_info` 同名字段）及 `kb_id` 或 `log_id/kb_name`。缺轮廓时脚本可按资产调 `POST /log_failure_event_result/log_semantic_profile`，缺来源则停用该通道；候选优先用案例自带轮廓，静态轮廓仅兜底旧数据。旧评分将 E/W 语义码与常量的轮廓余弦按 0.5 加权；报告确认建案时自动持久化轮廓。
- **未见码**先运行 `python3 scripts/suggest_similar_codes.py --features <特征文件>`，查故障现象、原因与已知码候选（人工映射表优先，其次同码段家族、同知识库故障域）。结合库内案例数和标签选定，难以区分时取同码段中案例最多、现象最接近者。用同脚本 `--pick "1004,1009" --apply --features <特征文件>` 写入 `relaxed_status_codes`。相近码只以 share=0.5 参与软打分，真实码为 1.0；相近码不触发误操作规则，不写报告故障码清单。

## 2. 先查现象目录，再做结构化检索

从操作对象、错误码、阻塞阶段和时延形态提炼现象，先调 `POST /phenomenon/search`，如 `{"query":"GET 对象不存在时阻塞在订阅超时，返回 K_NOT_FOUND","top_k":5}`。可按 `log_type/operation/fault_type` 过滤。目录卡只作线索，必须按指针取详情，顺序为 `get_case → get_legacy_case → get_fault → get_report`；`get_fault` 为空（合成键）才取整报告并裁剪。报告级操作命中（`operation_scope=report`）须回取确认故障归属。

`verified` 可参考已验证方案，`confirmed_unverified` 为待验证处方、上限 `adjust`；`report_only/suspected` 只作诊断线索，`legacy_unverified` 只作非结构化历史线索。指针 404、已归档或绑定过期时跳过或回取仍有效的关联报告，不引用失效方案。RAG 返回 `503 retryable=true` 时回退结构化检索；无命中只记“现象通道未召回”。

```bash
cd witty_ub_diagnostician/skills/case-matching/scripts
python3 match_cases.py /tmp/case_match/features.json --top 5 --json /tmp/case_match/result.json
```

| 来源 | 召回与引用规则 |
|---|---|
| `library`（默认） | `POST /diag_case_library/search` 宽召回 `status=confirmed` 案例，客户端做分布特征软匹配。可限定 `fault_type/kb_id`，省略库限定可跨库。默认操作软计分，仅显式 `--operation-filter` 才服务端过滤。`MIXED` 或未标操作的案例可出现在两边，须回取确认归属。保留 Coordinator、UBSE、UBM；默认 K4 在字典 11 个组件中选有可比观测的候选。 |
| `legacy`（仅 library 确实无结果时考虑） | 同一命令加 `--source legacy`，调用 `POST /diagnosis_case/search`。必须传有效 `kb_id`，范围为本库及全局案例，无服务端操作过滤。只有现象、根因、建议三段，只作线索，引用时标“来源=diagnosis_case（未经人工确认）”。 |

library 可按 `first_level_label/second_level_label` 或 `unclassified_only=true` 过滤。引用前可用 `GET /diag_case_library/{case_id}` 查 `source_report.classification_status` 和 `source_report.status`（valid/stale/deleted/unavailable/independent），回源核对证据、分步处置、验证和不适用场景。

**误操作硬召回优先**。原始 `status_codes` 命中 `1/3/9/12/17/28/2000/2001/2004/2006/3000/3001/3002/3004/3006/3007/3009`（不含 0/2/8/36，0 为成功）时，脚本锁定 `first_level_label=业务故障`、`second_level_label=误操作故障-KVCache使用问题`，记录 `misoperation_codes/fault_label_override`。该类无案例则返回空候选，禁止跨类回退。

`total=0` 仅说明库内无同类先例。候选非空但软打分为 0 时，说明召回范围内有案例、分布特征无命中。没有任何分布特征时软打分全为 0，只能按 confidence/hit_count 排序。均不能据此判断系统健康。

## 3. 逐候选判定与回写

每条候选分别注明 L1/L2/L5 命中或不命中、具体特征、share 与权重。分数仅作排序。按[权重表](references/FEATURE_SPEC.md)解释旧软评分：故障模式 4.0、错误码 3.0×F1、归因桶 2.0×share、操作/关键词/时间形态各 1.0、规模 0.5、源目链路对 0，域先验 0.2×得票占比（码 0.25、模式 0.1）。

| 判定 | 命中依据 | 不命中的含义 |
|---|---|---|
| L1 故障语义 | 至少一个错误码或故障模式 ID 相同 | 故障语义不同，方案基本不可迁移 |
| L2 故障域 | 至少一个归因桶或域相同，父子桶可算相关；另看操作域（MIXED 半权）、时间形态及影响规模 | 仅现象相近 |
| L5 机理 | 日志原文短语或证据锚点同源 | 不能借用其排除项 |

对拟采纳项写一条“若不成立，现场会观察到什么”，优先用案例 `counter_evidence_json` 并回现场核对。尚未核对写“待验证假设”。查 `verification_json.closed_loop`，为 false 或缺失时标“未闭环，方案未经验证”，最高为 `adjust`。给每条候选四选一并写理由：

| applicability | 条件与输出 |
|---|---|
| `direct` | 已闭环，L1 和 L2 均命中，版本/配置/规模可比且时间线形态一致；注明沿用的证据。L5 是加分项。 |
| `adjust` | L1 或 L2 命中但环境不同，或处方尚未闭环；逐项说明可现场验证的调整点。 |
| `reference` | 仅 L2 同域或仅关键词相近，只给排查方向。 |
| `not_recommended` | L1 未命中且 L2 不同域，说明否定理由。 |

输出候选表，每行至少含 `case_id | title | fault_type | confidence | score_norm | 覆盖 | 命中级别 | applicability | 待验证点`。表后逐条说明三级判定与反证检查。分别写明知识库解释、历史案例及其来源通道、本次现场证据；只有现场核对后才可写入结论。同时跑 `experience-skill` 查流程与参考资料，两条通道的结论在报告中合并呈现。

被采纳或部分采纳的案例，按结果的 `source/source_confirmed` 回写：library 用 `python3 match_cases.py --hit <case_id>`，legacy 加 `--source legacy`。分别对应 `POST /diag_case_library/{case_id}/hit` 与 `POST /diagnosis_case/{case_id}/hit`；未采纳不回写。
