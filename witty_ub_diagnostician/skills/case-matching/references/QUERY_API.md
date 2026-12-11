# 报告取证与案例检索 API 速查

已有同范围响应时直接取字段；固定取证与案例检索脚本已构造下列请求，手动补查时只看对应行。GET 的筛选条件放 URL query，POST 用 `Content-Type: application/json` 发送对象。表中样例的 `KB`、`LOG`、`TRACE`、错误码等替换成现场值。响应列从成功响应的 `result` 开始读。仅在部署版本或所需字段有差异时，读取该后端 `GET /openapi.json`，按路径、方法及其 `$ref` 核对后再发业务请求。

## 资产与取证

已知 ID 直接用。只知道库名时按名称查库，从选中项取文件、任务或批次 ID。分页用整数 `page_num`（从 1 开始）、`page_cnt`；仅支持分页的接口传这两个字段。时间传现场本地时间字符串 `YYYY-MM-DD HH:MM:SS`，保留原查询范围。GET/SET 分别取数。

| 方法和路径 | 请求示例及可选条件 | 取用字段 |
|---|---|---|
| POST `/log_kb/list` | `{"name":"库名","page_num":1,"page_cnt":20}` | `kbs[].id/name`、`total` |
| GET `/log_kb/{kb_id}` | 库 ID 在路径中 | `kb.id/name` |
| POST `/log_file/list/{kb_id}` | `{"page_num":1,"page_cnt":100}`，库 ID 在路径中 | `log_files[].id/name/log_type/overall_status`、可用的 `task.id`、`total` |
| GET `/task/{task_id}` | 文件记录中的任务 ID | `task.status/task_type` |
| GET `/log_parse_result/options` | 必传 query `kb_id` | `clusters[]`、`hosts[]` |
| POST `/stats/stages` | `{"kb_id":"KB","operation":"GET"}`；可加 `log_id/start_time/end_time`、`sample_cap`（50～5000） | `sample_cnt/truncated`、`items[].key/trace_cnt/fail_cnt/top_traces` |
| POST `/stats/error_codes`、`/stats/pods`、`/stats/links` | `{"kb_id":"KB","operation":"GET","top_n":5}`；可加 `log_id/start_time/end_time`，`top_n` 为 1～100 | 均取 `total/items[]`；错误码取 `status_code/trace_cnt/event_cnt`，Pod 取 `pod_ip/host/fault_trace_cnt`，链路取 `src_ip/dst_ip/fault_trace_cnt` |
| POST `/stats/heatmap` | `{"kb_id":"KB"}`；按范围加 `operation/log_id/start_time/end_time`，`window_size` 可选 `1m`、`10m`、`1h` | `window_size`、`items[].window_start/fault_trace_cnt` |
| POST `/trace/list` | `{"kb_id":"KB","operation":"GET","status_codes":["1004"],"include":["failure_codes","topology"],"page_cnt":5}`；可加 `log_id/start_time/end_time/trace_ids`。排序用 `sort_by`（total_latency、failure_cnt、timestamp）和 `sort_order`（desc、asc） | `total/items[].trace_id`；按 include 取 `failure_codes[]`、`pod_ips/host/src_ip/dst_ip` |
| GET `/trace/{trace_id}` | 用桶的 `top_traces[].trace_id` 或清单的 `items[].trace_id`；可加 query `kb_id/log_id` | `trace_id/total_latency_ms/failure_codes/pod_ips/host` |
| POST `/log_failure_event_result/list_trace_events` | `{"kb_id":"KB","operation":"GET","status_codes":["1004"],"page_num":1,"page_cnt":5}`；可加 `log_id/start_time/end_time`，排序方向用布尔值 `sort_desc` | `total/trace_failure_event_results[]`；每项的 `trace_id` 是字符串，`status_code`、`failure_mode` 是字符串数组 |
| POST `/log_failure_event_result/list_log_events` | `{"kb_id":"KB","trace_ids":["TRACE"]}`；可加 `log_id`。在上一步选好代表 trace 后批查，此处无分页、操作或时间窗字段 | `log_failure_event_results[].trace_id/timestamp/raw_text/message` |
| POST `/log_failure_event_result/list_time_aggregated_failure_events` | `{"kb_id":"KB","operation":"GET","interval":"minute","sort_by":"timestamp","sort_desc":false,"page_num":1,"page_cnt":100}`；可加 `start_time/end_time`。无 `log_id` 筛选，多文件库限定单文件时跳过 | `total/err_codes`、`events[].start_time/end_time/status_code_cnt` |
| POST `/log_failure_event_result/metrics/err_code` | `{"kb_id":"KB","operation":"GET","err_codes":["1004"]}`；按需加 `start_time/end_time`，此处筛选键为 `err_codes` | `total/metrics/time_range` |
| POST `/log_parse_result/metrics/latency` | 报告卡片用 `{"kb_id":"KB","log_id":"LOG","operation":"GET","start_time":"2026-05-11 00:00:00","end_time":"2026-05-11 01:00:00","bucket_seconds":3600,"sample_mode":"avg"}`；第二份仅改为 `p9999` | 两份各有一个 `metrics[]` 点时取 `metrics[0].total_latency` |
| POST `/stats/report_trace_counts` | 全库 `{"kb_id":"KB"}`；限定上传加非空数组 `source_log_ids:["LOG"]`，可加 `operation/start_time/end_time`。历史精确文件名 `log_file` 与 ID 列表互斥 | `scope`、`total_trace_cnt/fault_trace_cnt/latency_anomaly_trace_cnt/overlap_trace_cnt` |

## 知识解释、BRPC 与报告回取

| 方法和路径 | 请求 | 取用字段 |
|---|---|---|
| GET `/failure_mode/{failure_mode_id}` | 已观测的模式 ID 去重后逐个查；1～64 位，以字母或数字开头，仅含 ASCII 字母、数字、下划线 | `failure_mode.id/name/failure_domain/symptom/root_cause/solution` |
| GET `/failure_mode/status_code/{status_code}` | 单个现场码；路径接受 1～64 位 ASCII 字母、数字、下划线、连字符，首位须为字母或数字。格式不符保留原码并注明知识缺口 | `status_code_info.status_code/symptom/root_cause`；404 表示知识库无此码 |
| GET `/brpc-diagnosis/task/{task_id}/batch` | 只有任务 ID 时用于取得批次 | `batch_id` |
| GET `/brpc-diagnosis/batch/{batch_id}/summary`、`/brpc-diagnosis/knowledge/{kb_id}/summary` | 按所需范围选路径；可选 query `start_time/end_time`（UTC+8，精确到秒）、`component`（ubsocket、umq、urma）、`top_n`（1～50） | `hit_count/time_range/components/top_pods/top_failure_modes/peak_window` |
| POST `/diagnostic_report/list` | `{"kb_id":"KB","page_num":1,"page_cnt":100}`，每页 1～100 | `items[].report_id/review_status/case_count`、`total` |
| GET `/diagnostic_report/{report_id}`、`/diagnostic_report/{report_id}/faults/{source_fault_id}` | 优先沿现象卡的 `get_fault/get_report` 相对路径回取；手动构造时用列表返回的 report_id、报告中对应的故障 ID | 全报告取 `report/data`，单故障取 `fault/classification/case_refs` |
| GET `/diagnostic_report/{report_id}/faults/{source_fault_id}/case_preview` | 用户要求沉淀案例时，按相应故障预览 | `draft/ready/missing_fields/expected_sidecar_hash/source_fault_hash` |

## 案例检索

| 方法和路径 | 请求示例及可选条件 | 取用字段 |
|---|---|---|
| POST `/phenomenon/search` | `{"query":"GET 返回 K_NOT_FOUND","top_k":5}`。query 为 1～2000 字符，top_k 为 1～20；可加 `min_score`（0～1）、`include_unverified`（布尔）、`log_type`（KVCache、UBSocket）、`operation`（GET、SET）、`fault_type`（latency、connectivity、mixed、unknown） | `returned_count/matches[]`；读 `verification/operation_scope/get_case/get_legacy_case/get_fault/get_report` |
| POST `/diag_case_library/search` | 常规宽召回 `{"page_num":1,"page_cnt":100}`；默认 `scope="library"` 取已验证的正式案例，按需加 `kb_id/fault_type/min_confidence`（置信度为 0～1 数值）。显式操作过滤才传 `operation`（GET、SET、MIXED、N/A）。二级标签须连同一级标签传入。报告跨库引用用 `{"scope":"all","include_status":["confirmed"],"page_num":1,"page_cnt":100}` | `total/matches[].case`，取 `id/first_level_label/second_level_label/verification_json` 等案例字段 |
| POST `/diagnosis_case/search` | `{"kb_id":"KB","page_num":1,"page_cnt":100}`，可加 `fault_type/min_confidence`；无 `operation/scope/include_status` 和两级标签过滤。此通道仅作未确认线索 | `total/matches[].case` |
| GET `/diag_case_library/{case_id}`、`/diagnosis_case/{case_id}` | 用相应通道的 `case.id` 或现象卡的详情指针 | 两者均取 `case`；已确认案例库另取 `source_report.status`、`source_report.classification_status` |
| POST `/log_failure_event_result/log_semantic_profile`、`/mami_fault_event/query` | 用已有资产标识构造请求，例如 `{"log_id":"LOG"}`，也支持 `kb_name/kb_id` | 分别取 `profile`、`found/covered/hardware_hit/signals` |

`match_cases.py` 的特征文件是脚本输入。手调 HTTP 时只提交对应接口的请求字段；时间窗、share、日志关键词等观测沿原有匹配流程使用。合法的空结果、未知码或缺失字段沿用各通道原有的取证和回退规则。
