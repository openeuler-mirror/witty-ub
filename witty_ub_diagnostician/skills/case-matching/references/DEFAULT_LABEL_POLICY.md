# 默认标签策略：报告级分类器与全特征余弦 K4

普通诊断统一调用 `scripts/default_matching.py`，策略标识为
`numeric-units-classifier-cosine-fallback-v1`。无需指定模型或实验目录。

## 正常报告生成

```bash
python3 ../diagnostic-report-generation/scripts/generate_report.py \
  /path/draft.json /path/report.html --api-base "${WITTY_API_BASE:-http://127.0.0.1:9772}" --log-dir /path/raw_logs
```

新 KVCache 报告使用 `diagnostic-report-generation` 生成的异常 Trace 清单。日志特征、语义轮廓、对端活动和软件规则仅使用通断异常或时延异常 Trace 的日志。不要把未过滤的全量日志或旧语义轮廓另行补入分类。没有自动计划的离线草稿需在 `evidence_traces` 中提供异常 Trace ID。

此命令提取日志观测，使用模型声明的特征表示做报告级分类，同时计算全特征余弦 K4 并渲染报告。
在线生成默认从 API 读取已确认案例用于报告展示，K4 使用其中已验证闭环的案例。地址由 `--api-base` 或环境变量 `WITTY_API_BASE` 提供。
离线复现时，`--cases` 可指定固定候选。省略候选和地址时使用当前发布的参考库，无发布版本时使用内置资源。
`--labels-only` 导出同一路径生成的标签 JSON；`--classifier-model` 仅用于显式覆盖。

初始资源在本 skill 的 `assets/default_label_policy/`，后台重训后优先读取共享目录的已发布版本：

| 文件 | 作用 |
| --- | --- |
| `numeric_classifier.json.gz` | 内置 Logistic 权重，使用 537 份报告、`all_context_v2`、`C=0.1`，覆盖七类故障组件 |
| `cosine_bank.json.gz` | 537 份报告的全特征观测。578 条闭环案例中有 577 条具备组件标签，覆盖全部 537 个来源 |
| `manifest.json` | 文件校验、特征版本、训练来源与用途说明 |

运行时使用随部署分发的资产和 Python 标准库。内置模型 `all-context-v2-full-537-family-weighted-v1` 使用 `/root/loo/reports_1124` 和 CSV 真值做一次全量拟合。v1 的 82.50% 故障域准确率和 76.54% 故障组件准确率来自每折独立重训的 LOO。全量权重的独立测试分数留空。
普通诊断不会训练或更新权重；后台重训与诊断请求分开执行。报告中记录 `model_id` 和真实采用的路径。

## 特征和退化条件

`mined_log_features_v2.scan` 从真实 I/W/E 消息列提取角色/组件/阶段上下文。
内置模型和后台重训模型将基础观测、统一单位数值、阶段、对比、时间、上下文、模板与序列合并为 `all_context_v2`。模型输入来自报告结构化证据和日志消息列。已发布的旧版 `numeric_units` 模型仍可按其词表推理，直到新版本发布。
训练先按 MaxAbs 缩放，再对特征族使用 `all_context=0.5`、`templates=1`、`sequences=0.5`，其余族取 1。部署系数已包含缩放和族权重。

加权模型首选 Worker、次选硬件时，默认流程检查原始日志。明确的 RPC 错误（例如 `RPC peer dead` 或 `Host is down`）可以作为错误侧证据。仅出现 `TryReconnectRemoteWorker triggered` 时，同集群、同源 IP、同一 PID 的 Worker 须在 5 秒内用不同 trace 向两个不同对端发起重连。两条路径均要求首个被选中的目标 IP 在该错误发生后 0 至 5 秒内有另一条 trace 的成功 access 记录，才改判硬件。多故障报告要求错误侧的所有佐证 trace 都属于对应故障。报告保留原始模型分数和 `classifier_label`，以 `override_method=peer_activity_5s` 记录改判。`peer_activity.support` 区分 `hard_rpc` 与 `two_reconnect_targets`，后者同时记录源 PID、第二个目标和 trace，以及相对第一条重连的时间差。旧观测旁车缺少错误类型和佐证时，重新从原始日志提取即可使用当前规则。该规则用于探索性标签选择，命中仍可能来自 Worker 故障。

加权模型首选 Worker、硬件排第二或第三时，还检查两个不同目标的重试记录。同一集群、源 IP 和 PID 的 Worker 在 5 秒内用不同 trace 发起两次对端重连。每个目标的 access 日志都须在对应 trace、同一对象列表的 `DS_POSIX_REMOTE_MGET` 上先记录 `1006`，随后 5 秒内返回 `0` 且字节数大于零。源端配对与各目标的重试耗时分别按本机时间计算。满足条件时记录 `override_method=two_target_retry_recovery`，并存下两个目标、trace、对象与返回字节数。原先的对端活动规则同时命中时，优先沿用其决策记录。

上述双目标重试分支生效且全特征 K4 首选 OS 时，用同一候选库、同一故障范围和同源排除条件，只以日志模板特征（`mined2:templates:`）重新计算余弦相似度并执行相同的 K4 投票。两次均选 OS 时，最终组件改为 `OS故障`，记录 `override_method=two_target_retry_os_consensus`。模板投票选其他组件或缺少可比模板时，仍判硬件。`retrieval_decision` 记录全特征投票，`decision.template_k4` 记录实际执行的模板投票及其支持案例。

硬件排第四且得分为正、与第三名的相对差距不超过 5% 时，同样要求满足全部双目标重试条件，另须日志模板 K4 首选硬件，才记录 `two_target_retry_template_consensus`。模板证据不足或投票不符时保留原判，继续后续软件证据检查。

### 代表 Trace 的传输证据

以下规则用于采用特征族权重的模型。以同一故障引用的原始日志为依据，跨 Trace 关联要求同一集群。组件改判的文件和行号保存在 `decision.software_selection.steps`，传输类型匹配的依据保存在 `decision.transport_evidence`。

- 同一客户端在 10 秒内向不同目标 SET，两个独立 Trace 均以 1004 失败，且 `urma_post_jetty_send_wr` 返回相同非零值时，若无 Jetty 导入失败，支持 URMA 故障。无合法草稿类型时，按 `trace_evidence` 选择数据通信 API 返回值异常。
- 若目标 Worker 的同文件、同线程、同 Trace 在初始化目标索引失败后 1 秒内导入 Jetty 失败，且 5 秒内另一 Trace 向该目标 SET 时出现上述发送错误，支持 UDMA 故障。按事件时间处理日志乱序。原有发送通道大规模释放规则仍优先。
- 组件已判硬件时，客户端和 Worker 的同一请求均有一致的非零 CQE 错误，或同一客户端在 10 秒内从不同 Worker GET 收到相同发送错误，优先参考 UB 端口案例。同一 Worker 在 10 秒内同时出现 GET 和 SET 的 URMA 等待超时，还须两个独立历史来源支持同一类型。
- 同集群有对端活动证据 `hard_rpc`，且不同 Trace 在 60 秒内分别记录 brpc 112 和超时 110 或 1008 时，优先参考网卡案例。两种传输证据冲突时沿用原类型选择流程。
- `transport_case_match` 只在同组件前三个有效的独立已确认来源中检索，排除同源和被排除来源。保留合法草稿类型。候选不足时继续原有类型选择流程。传输错误提供类型推断线索，具体硬件根因仍需设备侧证据验证。

### 硬件首选结果的复核

仅复核加权模型直接选出的硬件组件。已有组件改判或传输类型证据时跳过。使用同样的候选库、故障范围和同源排除条件，对日志模板再做一次 K4 检索。模板第一名须领先第二名超过 0.05，两个候选得分均须为正。证据与候选分别记录在 `software_selection.steps`、`template_k4` 中。

- `create_then_set_timeout` 要求代表 Trace 中的客户端失败均落在同一条客户端到 Worker 的路径上。Worker 的 CREATE 成功与客户端 SET 的 URMA 等待超时须在同一集群、同一 Trace 中匹配目标地址、对象和正字节数。模型与全特征检索均首选硬件、次选容器，模板检索首选全特征第二名的同一容器案例，且模板前三名中至少两个不同来源支持容器时，改判容器。
- `remote_replica_recovery` 要求同集群同一 Worker 在 60 秒内，对两个不同 Trace 的不同对象返回远端 GET 未命中。每个对象都须在另一 Worker 读到，客户端最终收到相同的正字节数。全特征检索和模板检索均以超过 0.05 的优势首选同一个 OS 案例时，改判 OS。

两种现象都可见于硬件故障。检索结果属于组件推断依据，容器重启对象及内存压力仍需容器事件和主机监控验证。

保持 v6 同版单位规则：显式 ns/us/ms/s 等单位会转换，裸字段仅推断 us/ms 后缀；
其他未识别单位的裸值保留为 `value`，不假定为微秒。扩展单位规则须升级提取器并重建部署资源。

内置和重训模型可以拟合字典中全部 11 个组件，各模型的 `classes` 记录本次训练实际覆盖的组件。当前内置权重和参考库覆盖其中七类；Coordinator、UBSE、UBM 和业务故障需要带观测的已确认样本才能学习。命中误操作故障码时由既有业务规则单独判定。

每次同时计算 `all_context_v2` 的余弦 K4，作为历史案例参照和退化结果：
基线观测＋新增数值＋阶段/显式状态＋成功失败对比＋相对时间窗＋上下文词语、模板和组合。
Coordinator 与其他组件一起训练、召回和投票。留一评估按报告计准确率；只要查询真值含 Coordinator，就保留预测并从准确率分子、分母同时排除该查询。其他查询被预测为 Coordinator 时，组件准确率计为失误。
仅从过滤后的参考来源确定词表和 MaxAbs 缩放，不使用分类器系数；K=4、margin=0.05。
同来源、别名和完整日志内容相同的参考来源在投票前排除，身份只用于排除，不成为匹配键。

以下情况选择余弦 K4，并记录 `fallback_reason`：

- 模型需要的观测为空，或没有与模型词表匹配的观测。
- 默认分类器文件缺失、损坏或版本不兼容。

没有可比观测或参考候选时保持空标签，不把缺失解释为健康，也不按类别先验强行输出标签。
明确的误操作故障码规则仍优先。模型分数未做置信度校准，不能直接作为根因正确概率。
API 新候选若没有完整观测，按已知部分比较，不从标签或根因文字补造数值、模板或日志。

## 单故障与多故障

报告级模型结果写入顶层 `label_matching`。其 `decision` 是模型或规则的判定，
`retrieval_decision` 为余弦 K4 参照；`feature_usage`、模型 ID、观测哈希和退化原因可追溯。

- 单故障直接使用报告级预测，分类器无法判定时采用余弦 K4。
- 多故障保留报告级总体预测，主报告卡片取主故障的分类。每条故障用自身的错误码、故障模式和时延阶段等观测独立运行分类器。
  提供原始日志时，按该故障的 `evidence_traces[].trace_id` 和阶段特征 `top_traces[].trace_id` 精确匹配日志的 trace 列。
  多条故障引用同一 trace 时，各自使用对应日志行。未被引用的日志行只参与报告级预测。
  逐故障日志旁车的文件哈希和行号对应筛选后的日志，筛选条件保存在 `.mined.json` 的 `provenance.trace_filter`。
  分类器无法判定时，仅该故障采用 K4，原因写入其 `fault-<索引>.matches.json` 和 `label_matching.decision.fallback_reason`。

报告采用 `log_label.json` 中同一条记录的 `domain`、`component` 和 `type`。故障域和组件由脚本唯一确定。生成器使用该组件，并依次使用该组件下的 Agent 草稿类型、匹配案例类型和 Agent 按现场证据选取的字典兜底类型。
脚本未选出字典中的组件时，保留未定界状态并提示补采观测。
HTML 卡片展示故障域、故障组件、影响范围及置信度，故障类型保存在报告 JSON 中。
页头展示最终分类依据。
分类器与同作用域的 K4 结果不一致时记录 `disagreement=true` 并在页头提示；
不一致本身不触发模型退化。分类器分数与余弦分数使用各自的量纲。
多故障的总体预测与某条故障标签不同属于作用域差异，不能据此将所有故障改成同一类。

## 报告中的历史案例

报告生成时使用共享的 `all_context_v2` 观测空间计算已确认案例的余弦相似度，
并排除当前报告、日志来源相同和缺少实质共有观测的案例。
优先复用已发布的观测向量。旧案例可用已保存的错误码、故障模式、阶段桶统计和日志语义轮廓生成向量。
每条故障最多展示三个案例，并按字典展示案例自身的分类路径。一级标签为空或没有同类可比案例时，历史案例列表为空。

`catalog_candidates` 提供报告可引用的跨组件排序结果，`knowledge_candidates` 记录模型判定组件内的候选。
`candidates` 和 `retrieval_decision` 记录共用策略的候选与 K4 投票。这些数据写入匹配旁车 JSON。
案例的根因和处置内容用于展示，现场故障结论依据本次取证。

草稿给出脚本所选组件下的合法类型时优先采用草稿类型。使用案例标签时，生成器优先参考两个不同来源共享
`failure_mode_id` 的类型共识，其次使用排序最高且有完整字典路径的匹配案例。
采用该故障的草稿分类且有匹配案例提供类型建议时，生成器将建议写入 `faults[i].label_matching.fault_type_decision.case_suggestion`。单故障报告取 `faults[0]`。旧版扁平报告没有 `faults` 数组，使用顶层 `label_matching.fault_type_decision.case_suggestion`。

## 观测导出和调用

```bash
: "${work:?请先设置本任务的独立工作目录}"
python3 scripts/match_baseline.py --report /path/report.json \
  --log-dir /path/raw_logs --out "$work/query.json"
python3 scripts/match_baseline.py --query "$work/query.json" \
  --cases /path/cases.json --out "$work/matches.json"
```

导出 `.structured.json`、`.raw.json`、`.mined.json`，本地/HTTP 匹配自动读取旁车。
`match_cases.py` 通过同一 `default_matching.match` 作最终标签决策。
旧的 `fixed_matching.py`、[固定 K4 说明](FIXED_FEATURE_MATCHING.md)保留给历史对照，
不作为普通报告的默认决策。

## 已确认案例变更后的自动训练

后端 `latency.services.fault_classifier` 每 5 秒检查一次有效已确认案例集合。
预置报告批量导入期间继续使用当前权重。导入和旧报告替换全部收尾后，下一次检查才根据
最终案例集合决定复用内置权重或重新拟合。
安装时固定训练种子，普通升级保留现有案例和发布权重。确认新增、归档/删除、
源报告级联删除以及分类/检验状态变化均可触发更新；重启后会与持久化的已确认案例指纹核对。
案例库两版前端顶部展示待训练、训练中、完成、失败或数据不足状态。
训练期间每秒检查变更；再次变化时终止旧训练子进程，清理未发布产物，立即用最新集合重启。
高频连续操作可能连续重启，以最终稳定的数据集合为准；旧任务不能覆盖最新结果。

新安装的训练数据包含初始 537 个核验来源，以及当前符合条件的已确认来源。
首次导入完成前，若没有已发布版本，在线报告按内置案例快照分类。快照中的案例用报告内容哈希和故障 ID 标识，仅参与分类，不作为数据库案例链接展示。
导入完成后，在线案例通过报告内容哈希关联向量，展示链接使用当前数据库的案例 ID。
初始来源与案例按 `kb_id` / 来源名关联后由案例库接管：当前标签覆盖原标签，删除后不再从初始资源复活。
未被案例库接管的历史核验来源仍保留，因此案例条数不等于训练样本数，删除少量案例也未必低于训练门槛。
接管身份作为删除记录持久保存；不能只删除模型目录来实现案例删除。

进入训练的新增来源必须同时满足：

- 案例处于有效 `confirmed` 状态，且 `verification_json.closed_loop=true`，一级标签属于故障字典的 11 个组件。
- 源报告须已确认，快照哈希、故障 ID 和标签与案例一致。多故障报告中，缺少一级标签的案例单独跳过。报告里已有有效一级标签的故障须全部确认后，才以这些故障的标签共同生成一个报告级样本。
- 有可读取的真实日志，或经过哈希验证的同版数值观测旁车；内置来源也可在身份和原始观测指纹完全匹配时复用历史观测。

不从根因、结论或真实标签生成输入特征。缺少检验或观测的案例跳过并在状态中计数。
同日志内容的别名合并为一个独立来源；同一报告的多个标签共享总权重 1，不以故障条数重复放大样本。
后台按日志内容去重后，以日志内容哈希、全特征向量和组件标签集合核对随包训练语料指纹。
语料和模型配置完全匹配时复用内置权重，仍发布当前案例库的 K4 参考库。内置语料的标签基线
来自随包冻结报告，指纹绑定内置权重的哈希。在发布包的 `manifest.json` 中可通过
`classifier_origin` 和 `classifier_model_id` 查看实际采用的权重。
其余情况下，后台使用 `all_context_v2`、Logistic C=0.1、无类别重加权，从有效全量样本拟合。
已发布模型缺少当前特征族权重时，后台按当前配置发布一次新版本。之后按已确认案例及其检验记录的变化更新。
报告生成前的预测与事后确认标签仅作追溯记录；自动训练不生成新的独立测试准确率。

### 数据不足的处理

当前保护门槛：至少 20 个独立来源，且至少两类各有 5 个独立来源。满足门槛后，其他有样本的组件一同拟合；来源不足 5 个的类别可通过状态中的 `class_counts` 识别。
按去重后的来源计数，多标签来源分别计入其覆盖类别。门槛用于避免明显不适合训练的数据集，不保证准确率。
低于门槛时不拟合、不沿用包含已删除来源的旧分类器，而是原子发布仅含当前有效来源的 K4 参考库。
状态为 `insufficient_data`，显示数量与具体不足原因；主推理记录 `insufficient_training_data`，自动退化到全特征余弦 K4。
参考库也为空或没有可比观测时，保留空标签，明确的用户使用故障码规则仍保留。
补充符合条件的案例后自动重新判断门槛并训练；不足状态不会循环重试同一集合。

### 发布、失败与部署

模型与参考库写入不可变版本目录，校验通过且案例指纹仍一致后原子切换 `active.json`。
单次匹配固定同一版本的模型和参考库；版本路径用于缓存，后续匹配自动读取新版本。
普通训练异常保留上一发布版本，界面提示失败，支持操作人手动重试；同一失败集合不无限重试。
“数据不足”属于明确退化状态，与训练异常区分。训练期间生成报告仍使用上一发布版本，因此界面建议等待完成。

共享目录优先用绝对路径环境变量 `WITTY_CLASSIFIER_MODEL_DIR`，否则优先为 `${WITTY_DIR}/fault_classifier`；未设置 `WITTY_DIR` 时才兼容回落到 `WITTY_REPORT_DIR` 的同级
`fault_classifier/`（默认 `/var/witty-ub/fault_classifier`）。各部署启动器均显式导出模型目录，后端和 Agent 必须看到同一目录；
源码与 RPM 默认同为 `/var/witty-ub/fault_classifier`；RPM/容器后端独立从
`/var/witty-ub/classifier-runtime` 加载初始模型及提取代码，无需安装前端包。
Docker 的前后端角色共享持久卷 `witty-ub-classifier-models`。跨机必须挂载同一共享文件系统；
各部署路径的配置和验证见[分类器部署说明](../../../../deploy/CLASSIFIER_RUNTIME.md)。目录保存：
`training.json` 状态、`active.json` 指针、`versions/` 模型/参考库、`samples/` 观测缓存、临时 `jobs/`。
后端依赖 `scikit-learn>=1.5,<2.0`；Agent 推理仅用标准库。PostgreSQL advisory lock 保证多个后端不会重复启动训练。
`WITTY_CLASSIFIER_AUTO_TRAIN=0` 可暂停后台训练，默认启用。修改部署挂载或依赖后须重建/重启相关服务。

`GET /diag_case_library/classifier/status` 返回状态；
`POST /diag_case_library/classifier/retrain` 沿用操作人校验用于失败重试。
仓库根 `scripts/fault_label_loo/` 保留离线资源构建及评估流程；生产自动训练由后端调度，报告流程不拟合。

### Worker 与软件组件的日志复核

加权合并特征分类器完成对端活动及 OS 投票后，按以下顺序复核。每个故障只用自身 `evidence_traces` 的代表 trace 作锚点。报告级复核使用主故障的代表 trace。

1. 当前为 Worker 时，同文件、集群、主机、PID:TID、代表 trace 中，负返回值且 errno 非零的 `urma_tlv_ioctl` 之后 1 秒内出现 Jetty 导入失败，选 UDMA。
2. 同集群两个 SDK 主机在不同 trace 上对同一 Worker 地址和端口报 Create 最终 RPC deadline，间隔不超过 5 秒且至少一条为代表 trace，选 Worker。
3. 余下 Worker 的代表 trace 出现 Jetty 导入失败且无第一条的驱动配对时，试选 URMA。若同一集群、Worker、客户端操作的两条代表 trace 分别出现 Worker 导入失败并伴随 SDK 失败，以及 Worker 写完成超时并伴随 SDK 1010 终态，则撤回本次改判。后者须匹配 URMA 请求号和源、目的地址。
4. 余下 Worker 在采集范围内出现成功回退 TCP 时试选容器。若同一代表 trace、集群及对象上，一个 Worker 的 REMOTE_GET 返回 2005，另一 Worker 的 GET 与 SDK GET 均成功且非零字节数相同，则撤回本次改判。

最终选择及日志位置记在 `decision.software_selection.steps`。成功回退 TCP 是采集级间接信号。两条撤回条件仅作用于本轮对应的试选。业务误操作、分类器退化及显式融合路径沿用各自的决策。
