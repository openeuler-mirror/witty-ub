---
name: brpc-diagnosis
description: >
  通过 HTTP API 进行 BRPC 组件故障诊断。
  引导用户按六阶段流程调用 HTTP API:批次定位 → 调查入口选择 → 
  深度下钻 → 证据分层解释 → 反证检查 → 根因综合。当用户提出
  "BRPC 故障"、"组件异常"、"ubsocket/umq/urma 问题"、"线程异常"、
  "Pod BRPC 报错"等问题时,优先使用本 Skill。
license: HUAWEI
compatibility: >
  Requires HTTP API access to FastAPI backend on port 9772 via bash curl.
  BRPC diagnosis uses batch_id as the primary key, not kb_id. All BRPC
  queries are GET with UTC+8 time strings as query parameters.
metadata:
  author: witty-ub-diagnostician
  version: "1.2"
  keywords: [BRPC, 组件故障, ubsocket, umq, urma, 线程异常, Pod故障, batch_id]
allowed-tools: >
  Bash(curl:*) Bash(cd:*)
  experience-skill
---

# BRPC 组件故障诊断 (BRPC Component Diagnosis)

引导 Agent 按**六阶段流程**顺序调用 HTTP API 的 BRPC 诊断接口,
从批次定位到根因综合,避免在海量数据中盲目查询。

**强制要求**:凡引用了 `experience-skill` 知识库(SKILL 或 WIKI)的内容,
**必须**按本文末尾的引用标注规则逐条记录;不得把经验库的内容冒充现场证据。

---

## 阶段 0:经验库预检索(诊断前)

**在调用任何 BRPC 诊断 API 之前**,先用 `experience-skill` 基于用户提供的
初始关键词检索本地经验(先验假设,不能替代现场证据):

```bash
cd "${OPENCODE_CONFIG_DIR:-witty_ub_diagnostician}/skills/experience-skill/scripts"
# 关键词随用户问题替换(如 ubsocket、umq、urma、线程异常)
uv run experience-skill search-experiences \
    --query "BRPC 故障诊断 ubsocket" --type SKILL --top-k 5
```

**对每条命中结果**,按文末附录 A 记录,填入 `used_in_stage = "stage_0_pre_search"`。

---

## 阶段一:定位并核验 BRPC 批次

| 步骤 | 查询接口 | 关键参数 | 目的 |
|------|---------|---------|------|
| 1.1 | `GET /brpc-diagnosis/task/{task_id}/batch` | task_id | 用户给 task_id 时,获取 batch_id |
| 1.2 | `GET /brpc-diagnosis/batch/{batch_id}` | batch_id | 核验批次元数据:schema、覆盖时间、hit_count |

**关键检查**:
- 记录批次的 `start_time`、`end_time` 和 `hit_count`
- 后续未指定时间时,以批次覆盖时间作为调查边界
- `hit_count=0` 时说明批次没有导入命中,不继续虚构异常

---

## 阶段 1.5:全局一页纸(summary 先行)

阶段一核验批次后、进入阶段二下钻前,先调 summary 一次拿到全局画像:

```
GET /brpc-diagnosis/batch/{batch_id}/summary
start_time:  <可空,缺省=批次全域>
end_time:    <可空,缺省=批次全域>
component:   <可空,ubsocket/umq/urma,聚焦单组件>
top_n:       10            (默认;上限 50)
```

kb 级(跨批次全域)用 `GET /brpc-diagnosis/knowledge/{kb_id}/summary`,参数相同。

**返回六块**:`hit_count` / `time_range`(实际查询范围) / `components[]`(组件命中分布,含 `pct`) / `top_pods[]` / `top_failure_modes[]` / `peak_window`(峰值单窗:最高命中 10s/1m/1h 窗口,自动选窗)。

**诊断要点**:
- 一页纸先回答四个问题:**哪个组件主导**(`components` 的 `pct`)、**哪些 Pod**(`top_pods`)、**什么时间窗**(`peak_window`)、**什么故障模式**(`top_failure_modes`)
- `peak_window` 的 `[start_time, end_time)` 直接作为阶段二各接口的时间参数,替代人工猜窗口
- `top_pods` 的 `pod_ip` 直接作为 pod-events 的 `pod_ip` 过滤参数
- `top_failure_modes` 的 `failure_mode_id` 是后续 failure graph 下钻的锚点
- `hit_count=0` 或某组件占比异常低时,如实记录,不虚构
- 需要看时间序列形状(趋势/尖峰轮廓)时才进阶段二的 interface-timeline,summary 只给峰值单窗不给序列

---

## 阶段二:选择调查入口

根据问题类型选择合适的入口:

| 问题类型 | 入口接口 | 后续串联 |
|---------|-------------|---------|
| 全局趋势未知 | `GET /brpc-diagnosis/batch/{batch_id}/summary`(1.5 一页纸先行)→ 需要趋势形状时 `GET /brpc-diagnosis/batch/{batch_id}/interface-timeline` | 一页纸定位组件/窗口,再缩小时间段 |
| Pod 故障 | `GET /brpc-diagnosis/batch/{batch_id}/pod-events` | 定位时间窗口和 Pod → `.../pod-events/{event_id}` |
| 瞬时线程故障 | `GET /brpc-diagnosis/batch/{batch_id}/thread-events` | 定位窗口和线程 → `.../thread-events/{event_id}` |
| 持续异常线程 | `GET /brpc-diagnosis/batch/{batch_id}/abnormal-threads` | 按命中数排行 → `.../abnormal-threads/{thread_key}` |
| 已知 (pod_ip, thread_id) | `GET /brpc-diagnosis/batch/{batch_id}/hits` | 直接获取命中日志 |

各入口的完整参数表、返回字段与 `window_size` 取值见
`references/TOOL_REFERENCE.md`。使用要点:

- **2.1 interface-timeline**(全局趋势):瞬时尖峰 `window_size` 用 `10s`,
  长时用 `10m`/`1h`;识别命中突增窗口、对比不同组件命中模式、
  与用户报告的故障时间对齐
- **2.2 pod-events**(Pod 聚合,仅 `1s/1m/1h`):记录 `event_id` 与
  `window_start/end_time`、`pod_ip`,供详情接口原样回传
- **2.3 thread-events**(线程聚合,仅 `1s/1m/1h`):记录 `event_id`/`thread_id`
- **2.4 abnormal-threads**(异常线程排行):按 `total_interface_hit_count`
  降序;关注 `first_hit_time`~`last_hit_time` 持续时间;选 Top 3-5 候选
  进阶段三

---

## 阶段三:深度下钻

| 接口 | 关键参数 | 返回重点 |
|------|---------|---------|
| `GET .../pod-events/{event_id}` | `event_id` + window/pod_ip 原样回传 | `interface_hits`、`failure_modes`、`failure_graph`、`hits` 原始日志 |
| `GET .../thread-events/{event_id}` | `event_id` + window/pod_ip/thread_id 原样回传 | 同上,线程粒度 |
| `GET .../abnormal-threads/{thread_key}` | `thread_key` + pod_ip/thread_id 回传;`window_size` 10s/1m/10m/1h | 线程级接口时间趋势、故障模式详情、故障关系图、分页命中日志 |
| `GET .../hits` | `pod_ip`(字符串)+ `thread_id`(整数)**必填** | 原始命中日志 |

完整参数表见 `references/TOOL_REFERENCE.md`。**标识回传纪律**:从列表进入
详情时,列表返回的 `event_id` / `thread_key` 以及 `window_start_time` /
`window_end_time` / `pod_ip` / `thread_id` 必须原样传给详情接口,
缺失或改动能导致详情查询失败。

---

## 阶段四:证据分层解释

BRPC 详情响应中的证据分层:

| 字段 | 含义 | 使用注意 |
|------|------|---------|
| `interface_hits` / `interface_timeline` | 故障模式映射到接口后的命中统计 | 用于定位异常接口 |
| `failure_modes` | 当前范围内实际命中的故障模式及次数 | 用于根因分析 |
| `failure_graph.nodes[].directly_hit` | `=true` 表示节点被现场日志直接命中 | 其余节点和边是上下文,不是直接证据 |
| `hits[].message` | 原始现场证据(日志消息) | 时间、Pod、组件、源码位置、线程、trace |

**强制规则**:
- 不得把图中的上下文节点描述成已经直接命中的根因
- 只有 `directly_hit=true` 的节点才能作为直接证据

---

## 阶段五:反证检查与根因综合

### 5.1 反证检查(强制)

对每个候选根因:
- 检查同一时间段其他 Pod/线程是否也命中
- 对比接口趋势与命中日志的时间一致性
- 核对故障模式说明与现场证据

### 5.2 根因综合输出

按[对话中的定界结论](../diagnostic-report-generation/SKILL.md#对话中的定界结论)逐字引用脚本确定的故障域与组件，只在该定界下解释可能原因。脚本未定界时只说明已知观测和证据缺口。每条候选根因必须具备:
1. **现场证据**(≥1 条来自 hits / pod-events / thread-events 的事实数据)
2. **故障模式匹配**(failure_modes 中的命中记录)
3. **反证检查**(尝试证伪未果的验证步骤)
4. **知识来源**(failure_mode_id、或"现场证据推断")

---

## 阶段六:经验库二次检索(诊断后)

**在形成候选根因之后**,用阶段二~五发现的更精确关键词再次检索:

```bash
cd "${OPENCODE_CONFIG_DIR:-witty_ub_diagnostician}/skills/experience-skill/scripts"
uv run experience-skill search-experiences \
    --query "ubsocket 连接超时 failure_mode" --type SKILL --top-k 5
```

**关键规则**:
1. 若二次检索命中的经验被采用,必须标注 `used_in_stage = "stage_6_post_search"`
2. 若命中但未采用,也要记录 `considered_not_adopted` + 原因
3. 不得将经验库的结论直接当作现场证据

---

## 跨系统关联(仅在用户明确要求时)

只有用户明确要求关联 KVCache 与 BRPC 时才执行跨系统对照:
- 分别陈述两套 API 的数据范围和事实
- 只能用共同的时间、Pod、IP 或 trace 等现场字段建立候选关联
- 不得仅凭时间接近断言 BRPC 是 KVCache 时延或通断故障的原因

---

## BRPC API 输入规则

- 所有 BRPC 查询接口都是 `GET`;时间参数必须使用 UTC+8 字符串
  `YYYY-MM-DD HH:MM:SS`,作为 query 参数传入(用 `curl --get --data-urlencode`)。
- `summary` 两个变体(`batch/{batch_id}/summary`、`knowledge/{kb_id}/summary`)的
  `start_time`/`end_time` **可选**,缺省为 batch/kb 全域,`time_range` 回显实际
  查询范围;`top_n` 默认 10、上限 50。其余接口时间参数必填。
- `component` 只能是 `ubsocket`、`umq`、`urma`;仅 `interface-timeline` 和
  `summary` 支持 `component` 过滤,其余接口**没有**该参数,不得臆造。
- `summary` 的 `peak_window.window_size` 由服务端按跨度自动选窗
  (≤10min→10s、≤2h→1m、否则 1h),不接受 `window_size` 参数;其余接口
  `window_size` 取值按接口区分(`interface-timeline`、`abnormal-threads/{thread_key}`
  为 10s/1m/10m/1h;`pod-events`、`thread-events` 为 1s/1m/1h)。
- `event_id` 与 `thread_key` 是 64 位小写十六进制字符串;详情查询必须把列表
  返回的标识与窗口字段原样回传(见阶段三标识回传纪律)。
- `hits` 的 `pod_ip`(字符串)与 `thread_id`(整数)都是必填。
- `sort_order` 只能是 `asc` 或 `desc`;`page_num` ≥ 1,`page_cnt` 1~1000
  (诊断期建议 ≤ 100)。完整参数枚举见 `references/TOOL_REFERENCE.md`。

## BRPC 标准流程补充

1. **批次定位**:用户给 `task_id` 时先 `GET /brpc-diagnosis/task/{task_id}/batch`
   拿到 `batch_id`;用户直接给 `batch_id` 时先 `GET /brpc-diagnosis/batch/{batch_id}`
   核验元数据。`hit_count=0` 时如实报告"批次无命中",停止虚构异常。
2. **入口选择**:全局画像未知 → `summary` 一页纸先定组件/Pod/时间窗/故障模式
   (`peak_window` 时间窗直接作为后续接口时间参数),需要趋势形状时
   `interface-timeline`;已知是某个 Pod 的问题 →
   `pod-events` → `pod-events/{event_id}`;是瞬时线程问题 → `thread-events` →
   `thread-events/{event_id}`;需要找持续异常线程 → `abnormal-threads` →
   `abnormal-threads/{thread_key}`;已知 `(pod_ip, thread_id)` → `hits` 直查。
3. **标识回传**:从列表进入详情时,把列表返回的 `event_id` / `thread_key` 以及
   `window_start_time` / `window_end_time` / `pod_ip` / `thread_id` 原样回传,
   它们是完整分组键的一部分,缺失或改动能导致详情查询失败。
4. **证据分层**:只有 `failure_graph.nodes[].directly_hit=true` 的节点是现场直接
   命中;其余节点与边是上下文。`failure_modes` 是故障模式命中统计,
   `hits[].message` 是第一手原始证据。
5. **反证与候选排序**:每个候选根因都要有现场证据 + 反证检查;证据不足时给出
   候选排序,不下确定性结论。

---

## 典型入口场景速查

| 用户问题 | 第一步 | 后续串联 |
|---------|--------|---------|
| "BRPC 诊断 task_id=xxx" | `GET /brpc-diagnosis/task/{task_id}/batch` | 获取 batch_id → 阶段二选择入口 |
| "batch_id=xxx 有什么异常" | `GET /brpc-diagnosis/batch/{batch_id}/summary` | 一页纸定组件/窗口 → 阶段二对应入口下钻 |
| "pod-xxx BRPC 报错" | `GET /brpc-diagnosis/batch/{batch_id}/pod-events?pod_ip=...` | 定位窗口 → `.../pod-events/{event_id}` |
| "thread-xxx 异常" | `GET /brpc-diagnosis/batch/{batch_id}/thread-events` | 定位窗口 → `.../thread-events/{event_id}` |
| "哪些线程持续异常" | `GET /brpc-diagnosis/batch/{batch_id}/abnormal-threads` | 排行 → `.../abnormal-threads/{thread_key}` |

---

## 附录 A:experience-skill 引用标注(强制)

凡引用 `experience-skill`(SKILL/WIKI)的内容,都必须按统一 JSON 模板逐条记录
(含 `conflict_with_curated_knowledge` / `conflict_detail` 字段);记录将被
`diagnostic-report-generation` 使用报告顶层 `experience_refs[]` 保存这些记录，在诊断工作追踪中展示。

**完整 JSON 模板、字段说明与铁律见
`experience-skill/references/CITATION_TEMPLATE.md`**。铁律要点:用了必记且
可追溯;经验 ≠ 证据,未经现场事实验证只能是 suggestion;检索命中但未采用
也要记录 `considered_not_adopted` + 原因。

本 Skill 的 `used_in_stage` 枚举:`stage_0_pre_search` / `stage_6_post_search`。
