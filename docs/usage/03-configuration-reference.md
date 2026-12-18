# 配置参考手册

本文档汇总 witty-ub 系统的所有配置项，包括环境变量、端口映射、数据卷、Nginx 配置、OpenCode 配置和 deploy.conf 配置。

> **PG 密码**：`deploy.conf` 中 `PG_PASSWORD` 仅为 `<CHANGE_ME>` 占位符，实际口令存放在独立密钥文件：源码 host 部署为 `deploy/pg.passwd`（0400），容器化 PG 为 `/etc/witty-ub/pg.passwd`（0440，容器内 postgres 需组可读），RPM 包部署为 `/etc/witty-ub/pg.passwd`（0600）。口令不写入运行时 TOML，由启动器/容器入口在启动后端时读入进程环境；Docker 使用 `/run/secrets/pg_password` 只读挂载。

---

## 环境变量

### 定界报告路径导入

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `WITTY_REPORT_IMPORT_ROOTS` | 空（关闭路径读取） | 后端允许读取的绝对导入目录，多个目录以系统路径分隔符分开；Linux 使用冒号。不能设置为文件系统根目录。 |

定界文档页面的“服务器路径”只支持手动输入 JSON/ZIP 文件路径，不提供目录浏览。它不是浏览器电脑的路径：使用远程后端时输入服务器路径，Docker 部署输入只读挂载后的容器内路径。浏览器电脑上的文件继续使用“文件上传”。

原生部署通过后端进程环境或其服务环境配置注入允许目录。Docker 脚本读取同名配置项并传给 backend/all 角色；另外通过 `WITTY_EXTRA_MOUNTS` 把选定宿主目录只读挂载到容器，允许目录必须使用挂载目标路径。配置允许目录不等于自动挂载，也不授予额外文件权限。未配置或配置错误时路径导入明确拒绝，上传方式仍可使用。

部署示例使用调用者注入的路径，不将宿主路径误当容器路径：

```bash
# 三个变量由部署者指定；挂载源需为后端能够读取的专用报告目录。
WITTY_EXTRA_MOUNTS="${REPORT_IMPORT_HOST_DIR}:${REPORT_IMPORT_CONTAINER_DIR}:ro"
WITTY_REPORT_IMPORT_ROOTS="${REPORT_IMPORT_CONTAINER_DIR}"
```

不要把整个文件系统或无关的配置、密钥目录加入允许范围。允许范围内仍拒绝相对路径、父目录跳转、符号链接、设备和管道，读取时采用有大小上限的临时快照，检查内容后才进入报告导入流程。目录必须已存在；测试完成后撤销允许目录配置并重新启动后端即可关闭路径读取，不会删除已导入文档或案例。

### witty-ub 容器环境变量

| 变量名 | 默认值 | 说明 |
| -------- | -------- | ------ |
| `PYTHONPATH` | `/var/witty-ub` | Python 模块搜索路径 |
| `LOG_LEVEL` | `info` | 日志级别（debug/info/warning/error） |
| `PG_HOST` | `postgres` | PostgreSQL 主机地址 |
| `PG_PORT` | `5432` | PostgreSQL 端口 |
| `PG_DATABASE` | `witty-ub` | PostgreSQL 数据库名 |
| `PG_USER` | `witty-ub` | PostgreSQL 用户名 |
| `PG_PASSWORD` | （进程启动时注入） | PostgreSQL 密码；容器入口从 `/run/secrets/pg_password` 读取，不写入容器配置 |
| `WITTY_SSL_VERIFY` | `true` | 是否校验 OpenCode/LLM 出网 HTTPS 证书；`false` 时容器入口导出 `NODE_TLS_REJECT_UNAUTHORIZED=0` 关闭校验，仅用于内网自签证书/代理拦截且无法导入 CA 的场景 |
| `TZ` | `Asia/Shanghai` | 容器时区（由 `deploy.conf` 的 `WITTY_TZ` 注入）。日志事件时间保持无偏移的墙钟格式；资产库与日志文件的创建、更新时间保留偏移，由前端转换为浏览器本地时间。源码/RPM 后端启动不自动注入此默认值；PG 容器另需 `PGTZ` |

### 前后端分离部署环境变量

> 分离部署（`WITTY_ROLE=backend/frontend`，后端节点与前端节点可不在同一台机器）详见 [架构概览](../deployment/01-overview.md)

| 变量名 | 默认值 | 说明 |
| -------- | -------- | ------ |
| `WITTY_ROLE` | `all` | 容器/部署角色：`all` 单机全量 / `backend` 仅后端 / `frontend` 仅前端 |
| `WITTY_BACKEND_URL` | `http://127.0.0.1:9772` | Nginx API 反代上游（前端节点指向后端节点地址） |
| `WITTY_API_BASE` | 跟随 `WITTY_BACKEND_URL` | Agent Bash 执行时展开的后端 API 基址（提示词保持原文） |
| `WITTY_NO_PROXY` | `127.0.0.1` | Agent curl `--noproxy` 参数 |
| `WITTY_AGENT_URL` | `http://127.0.0.1:4096` | Nginx `/agent-api/` 反代上游 |
| `WITTY_CORS_ORIGINS` | 空 | FastAPI 允许的跨域前端源，多个源用逗号分隔；经 Nginx 同源反代时无需设置 |
| `OPENCODE_HOST` | `127.0.0.1` | OpenCode 监听地址（OpenCode 留在后端节点时改 `0.0.0.0`） |
| `WITTY_REPORT_DIR` | `/var/witty-ub/reports` | 诊断报告落盘根目录（`witty-ub-reports` 卷）；未设置时报告读写两端均回落 `/tmp/reports`（本地调试） |

仅当前端浏览器直接访问后端 `9772` 端口时需要设置 `WITTY_CORS_ORIGINS`。源必须包含协议、主机和端口，可在前端页面的浏览器控制台执行 `window.location.origin` 获取，例如：

```bash
export WITTY_CORS_ORIGINS="https://witty.example.com,http://192.168.1.10:5173"
```

### 前端运行时配置（config.json）

前端构建产物目录下的 `config.json` 支持不改构建切换后端（优先级低于 `VITE_*` 构建期环境变量）：

```json
{
  "apiBase": "",
  "agentApiBase": "/agent-api"
}
```

- `apiBase`（默认 `""`）：后端 API 基址；留空 = 同源（经 Nginx 反代），设为 `http://<后端>:9772` 则浏览器直连
- `agentApiBase`（默认 `/agent-api`）：OpenCode Agent API 基址

### RAG embedding 环境变量

RAG Core 通过 OpenAI 兼容的 `/v1/embeddings` 服务生成向量。容器部署由 `deploy/deploy.conf` 注入，源码/宿主机脚本部署读取环境变量或 `.deploy-run/rag.local.env`。

| 变量名 | 默认值 | 说明 |
| -------- | -------- | ------ |
| `RAG_EMBEDDING_ENDPOINT` | `https://api.siliconflow.cn/v1/embeddings` | 完整的 `/v1/embeddings` 地址 |
| `RAG_EMBEDDING_MODEL_NAME` | `BAAI/bge-m3` | 端点上的模型名 |
| `RAG_EMBEDDING_MODEL_PROVIDER` | `openai` | 模型提供商标识 |
| `RAG_EMBEDDING_DIMENSION` | `1024` | 向量维度上限，须不小于模型实际维度；改变维度必须重建索引 |
| `RAG_EMBEDDING_API_KEY` | 空 | 端点鉴权 Key；留空按无鉴权服务连接 |
| `RAG_MODEL_API_KEY_SECRET_FILE` | `/etc/witty-ub/rag-secrets/model-api-key` | Key 持久化文件，权限 `0600`；源码部署默认落在 `.deploy-run/rag-secrets/` |
| `RAG_EMBEDDING_STATE_FILE` | Key 同目录的 `embedding.conf` | 端点、模型名、供应商与维度的落盘文件（`0600`），重跑时复用 |
| `RAG_RERANK_ENABLED` | `0` | 是否启用 rerank；开启时还需配置 `RAG_RERANK_MODEL_NAME` 与 `RAG_RERANK_ENDPOINT` |

部署时传入的 `RAG_EMBEDDING_*` 与 `RAG_EMBEDDING_API_KEY` 都会落盘，后续部署无需再次传入。取值优先级为：显式传入 > 已落盘 > 内置默认。只换 Key 而端点仍为内置默认值时，会退回公网服务，需一并传端点。更换 embedding 模型或维度后必须重建索引。

### 现象索引环境变量

后端通过 RAG Core REST 维护现象专用知识库，与 Agent 的通用 RAG MCP 通道相互独立。容器部署由 `deploy/deploy.conf` 同名配置项注入；源码/RPM 部署在启动后端前导出同名变量。

| 变量名 | 默认值 | 说明 |
| -------- | -------- | ------ |
| `RAG_CORE_URL` | 按部署推导 | RAG Core REST 基址；部署脚本按网络模式与 RAG 容器名推导，跨机部署显式配置 |
| `RAG_ACCESS_KEY_FILE` | 复用 `RAG_ACCESS_KEY_SECRET_FILE` | RAG 访问密钥文件路径；容器部署以只读方式挂载，不新增第二份密钥 |
| `RAG_PHENOMENON_KB_ID` | 空 | 现象专用知识库 ID；由 `phenomenon_cli --init-kb` 创建后回填，未填时索引不启动 |
| `PHENOMENON_INDEX_ENABLED` | 留空 = `auto` | 索引扫描与发布 worker 开关；检测到 RAG 即启用，`false` 关闭 |
| `PHENOMENON_SEARCH_ENABLED` | 留空 = `auto` | `/phenomenon/search` 开关；默认跟随索引开关，关闭时返回 `503` |
| `RAG_MIN_SCORE` | `0.1` | 归一化召回分数阈值，按样本集校准 |
| `RAG_TOP_K` | `5` | 默认召回条数 |
| `RAG_INDEX_INTERVAL` | `120` | 报告目录扫描与索引重试周期，单位秒 |

初始化与自检：

```bash
python -m latency.access.phenomenon_cli --init-kb   # 创建或校验专用知识库，输出 RAG_PHENOMENON_KB_ID
python -m latency.access.phenomenon_cli --self-check # 上传→解析→检索→删除闭环自检
```

### 报告审核环境变量

| 变量名 | 默认值 | 说明 |
| -------- | -------- | ------ |
| `WITTY_REQUIRE_TRUSTED_OPERATOR` | `false` | 设为 `true` 时，报告确认、报告建案、案例确认与验证回填（含撤回、清空）只接受认证网关注入的 `X-Witty-Operator`，忽略请求体中的操作人；缺少请求头返回 `400`。未接入认证网关时保持 `false` |

容器部署在 `deploy/deploy.conf` 设置同名配置项后重新部署；源码/RPM 部署在启动后端前导出同名变量，systemd 托管时通过单元覆盖写入 `Environment=`。

### PostgreSQL 容器环境变量

| 变量名 | 默认值 | 说明 |
| -------- | -------- | ------ |
| `POSTGRESQL_USER` | `witty-ub` | 数据库用户 |
| `POSTGRESQL_PASSWORD` | （见密钥文件） | 数据库密码；由部署脚本从 `pg.passwd` 密钥文件读取后注入 PG 容器 |
| `POSTGRESQL_DATABASE` | `witty-ub` | 数据库名称 |

---

## 端口映射

### 前后端分离部署（默认形态）

| 节点 | 服务 | 端口 | 说明 |
| ---- | ---- | ---- | ---- |
| 后端节点 | Latency Plugin API | 9772 | 后端 API 服务（FastAPI，仅对前端节点开放） |
| 后端节点 | PostgreSQL | 5432 | 数据库服务（仅本机/后端内部；Docker 可映射为宿主机 15432） |
| 前端节点 | Web UI (Nginx) | 8080 / 32413 | Web 界面和 API/Agent 反代 |
| 前端节点 | OpenCode Server | 4096 | AI 诊断服务（仅本机，经 `/agent-api/` 反代） |

### 单机部署端口（前后端同机）

| 服务 | 容器内端口 | 宿主机端口 | 说明 |
| ------ | ----------- | ----------- | ------ |
| Web UI (Nginx) | 8080 | 32412 | Web 界面和 API/Agent 代理（对外唯一入口） |
| Latency Plugin API | 9772 | 不发布 | 仅容器内，经 Nginx 按路径前缀（`/health_check`、`/log_file` 等）反代 |
| OpenCode Server | 4096 | 不发布 | 仅容器内，经 Nginx `/agent-api/` 反代 |
| PostgreSQL | 5432 | 15432 | 数据库服务（`PG_PORT`） |

> 需要从宿主机直接访问 API/OpenCode 时（排查用），可 `docker exec -it witty-ub curl --noproxy 127.0.0.1 http://127.0.0.1:9772/health_check`，或自行在 `docker run`/compose 中追加 `-p`。

RPM 单机部署：Nginx 8080、FastAPI 9772、OpenCode 4096、PostgreSQL 5432。

---

## 数据卷

### 容器数据卷配置

| 卷名 | 类型 | 容器路径 | 用途 |
| ------ | ------ | --------- | ------ |
| `witty-ub-data` | 命名卷 | `/var/witty-ub/data` | 故障模式数据、KVCache、拓扑数据 |
| `witty-ub-logs` | 命名卷 | `/var/log/witty-ub` | 应用日志 |
| `witty-ub-uploads` | 命名卷 | `/var/witty-ub/latency/file/file_upload` | 上传的日志文件 |
| `witty-ub-report-logs` | 命名卷 | `/var/witty-ub/report-logs` | 后端解压、拆分后的 KVCache 上传日志，同机前端只读挂载 |
| `witty-ub-results` | 命名卷 | `/var/witty-ub/latency/file/file_parse_result` | 解析结果 |
| `witty-ub-experience-data` | 命名卷 | `…/skills/experience-skill/data` | Agent 经验库 `experience.db` |
| `witty-ub-opencode-data` | 命名卷 | `/root/.local/share/opencode` | OpenCode 会话历史、登录凭据、会话与知识库关联（`opencode.db`） |
| `witty-ub-reports` | 命名卷 | `/var/witty-ub/reports` | 诊断报告（HTML + 侧车 JSON），前端「诊断报告」列表读取 |
| `~/.config/opencode` | bind mount | `/root/.config/opencode` | OpenCode 配置目录 |
| `pg15-data` | 命名卷 | `/var/lib/pgsql/data` | PostgreSQL 数据目录 |

### 目录结构

```text
/var/witty-ub/
├── data/                    # 数据目录
│   ├── failure_mode_tree.json
│   ├── kvcache/
│   ├── ubsocket/
│   ├── umq/
│   ├── urma/
│   └── view-vis/
├── latency/                 # Latency Plugin 代码
├── web/                     # Web 前端文件
├── config/                  # 配置文件
├── deploy/                  # deploy_opencode.sh
└── witty_ub_diagnostician/  # Agent bundle

/var/log/witty-ub/
├── latency_server.log       # FastAPI 后端日志
└── opencode_server.log      # OpenCode 日志

/var/log/witty-ub-web/
├── access.log
└── error.log
```

---

## Nginx 配置

### 配置文件位置

- **容器部署**：`/etc/witty-ub/web/nginx.conf`
- **RPM 部署**：`/etc/witty-ub/web/nginx.conf`

### 模板与渲染

- 模板：`packaging/nginx/witty-ub-web.conf.template`
- 占位符：`${WITTY_BACKEND_URL}`、`${WITTY_AGENT_URL}`
- 渲染：容器 entrypoint（`envsubst`）、RPM `manager.sh`（`sed`）、源码 `deploy/host/run_frontend_nginx.sh`（`envsubst`，缺失时 `sed` 兜底；
  `deploy/host/deploy.sh --role frontend` 也调用它）
- 源码部署的路径改写：`run_frontend_nginx.sh` 会把模板里的 `pid` / `error_log` / `access_log` / `root`
  改写为 `<仓库>/.deploy-run/nginx.pid`、`<仓库>/.deploy-logs/web-*.log`、`/var/witty-ub/web`，
  因为这些路径在原模板里是 RPM（systemd `RuntimeDirectory=`/`LogsDirectory=`）与容器（镜像预建目录）的约定

> 反代路径前缀、上传缓冲与 `/agent-api/` 转发规则以模板为准；改后端地址用
> `WITTY_BACKEND_URL`（容器/源码）或 `witty-ub manager config --backend <url>`（RPM）。

### 日志配置

| 配置项 | RPM / 容器 | 源码部署（`deploy/host/run_frontend_nginx.sh`） |
| -------- | ----------- | -------------------------------------- |
| 错误日志 | `/var/log/witty-ub-web/error.log`（级别 warn） | `<仓库>/.deploy-logs/web-error.log` |
| 访问日志 | `/var/log/witty-ub-web/access.log` | `<仓库>/.deploy-logs/web-access.log` |
| PID 文件 | `/run/witty-ub-web/nginx.pid` | `<仓库>/.deploy-run/nginx.pid` |

---

## OpenCode 配置

### 配置文件位置（OpenCode）

- **宿主机**：`~/.config/opencode/opencode.jsonc`
- **容器内**：`/root/.config/opencode/opencode.jsonc`

### 配置示例

```jsonc
{
   "$schema": "https://opencode.ai/config.json",
   "provider": {
        "provider-ID": {
            "name": "provider-name",
            "npm": "@ai-sdk/openai-compatible",
            "options": {
                "apiKey": "your-api-key",
                "baseURL": "your-base-url",
                "setCacheKey": true
            },
            "models": {
                "model-name": {
                    "name": "model-name"
                }
            }
        }
    }
}
```

### 随包 Agent 与 Skills

随包 bundle 提供 `witty-ub-diagnostician` 诊断 Agent 与诊断 Skills（latency-analysis、failure-code-analysis、brpc-diagnosis、diagnostic-report-generation、experience-skill），OpenCode 启动时经 `OPENCODE_CONFIG_DIR` 注入：

| 部署形态 | bundle 位置 |
| -------- | ----------- |
| 源码 | `<仓库>/witty_ub_diagnostician/` |
| 容器 | `/var/witty-ub/witty_ub_diagnostician/.opencode/` |
| RPM | `/var/witty-ub/config/` |

与用户配置的合并关系：

- `~/.config/opencode/` 下的用户配置、模型与 Skills 始终生效；bundle 的 agents/skills 与其合并，同名项以 bundle 为准
- 环境变量 `OPENCODE_CONFIG` / `OPENCODE_CONFIG_DIR` 已设置时使用用户值，脚本不覆盖
- 自定义 Skills 放 `~/.config/opencode/skills/<名称>/SKILL.md` 即可被诊断 Agent 使用

### 启动命令

```bash
# 启动 OpenCode 后台服务
bash /var/witty-ub/deploy/deploy_opencode.sh
```

### 配置注意事项

> **API-key 仅支持直接修改配置文件时**：如果用户的 API-key 只支持直接修改 opencode 的配置文件（即无法通过前端页面配置），此时无需在前端页面进行配置，直接在本机的 opencode 配置文件（通常是 `~/.config/opencode/opencode.jsonc`）按照 API-key 提供方给出的教程进行配置即可，平台会自动识别大模型。
>
> **Docker 部署修改 opencode 配置**：docker 部署时，如果需要修改 opencode 配置文件，请在宿主机上进行操作。部署时会将宿主机的 opencode 配置目录（`~/.config/opencode/`）映射到容器中（`/root/.config/opencode/`），在容器内直接修改不会持久化。
>
> **Docker 部署的会话历史**：会话、消息与登录凭据位于数据卷 `witty-ub-opencode-data`（容器内 `/root/.local/share/opencode`），不随镜像升级/容器重建丢失。会话与知识库的对应关系同时写入 OpenCode session metadata（`witty_ub_kb_id`），换浏览器或清理 localStorage 后仍可恢复；历史会话在容器启动时由首条 prompt 中的知识库 ID 自动回填。

---

## deploy.conf 配置

### 数据库连接配置

| 配置项 | 默认值 | 说明 |
| -------- | -------- | ------ |
| `PG_HOST` | `127.0.0.1` | PostgreSQL 主机地址 |
| `PG_PORT` | `15432` | PG 容器的宿主机映射端口，只影响宿主机侧客户端 |
| `PG_HOST_IN_CONTAINER` | 空 | 应用容器内看到的 PG 地址，留空自动探测 |
| `PG_PORT_IN_CONTAINER` | 空 | 应用容器内看到的 PG 端口，留空自动探测 |
| `PG_PORT_RPM` | `5432` | PostgreSQL 监听端口，源码/RPM 部署使用 |
| `PG_DATABASE` | `witty-ub` | 数据库名 |
| `PG_USER` | `witty-ub` | 用户名 |
| `PG_PASSWORD` | `<CHANGE_ME>` | 密码占位符；实际口令存于密钥文件 `pg.passwd`（源码 host: `deploy/pg.passwd`，Docker/RPM: `/etc/witty-ub/pg.passwd`），不回写本文件 |
| `PG_POOL_SIZE` | `10` | 连接池大小，部署脚本不注入；应用读取 `config/diagnosis_config.toml` 的 `[db]` |
| `PG_MAX_OVERFLOW` | `20` | 连接池最大溢出数，同上 |

### PG_HOST 场景说明

| 场景 | PG_HOST | PG_PORT | 说明 |
| ------ | --------- | --------- | ------ |
| 源码部署，宿主机访问 | `127.0.0.1` | `5432` | `PG_PORT_RPM` 默认值 |
| RPM 部署，宿主机访问 | `127.0.0.1` | `5432` | `PG_PORT_RPM` 默认值 |
| 容器访问宿主机 RPM PG | `172.18.0.1` | `5432` | Docker 网络网关 |
| 容器访问 PG 容器 | `postgres` | `5432` | Docker 网络 DNS |

### Docker 部署专用配置

| 配置项 | 默认值 | 说明 |
| -------- | -------- | ------ |
| `PG_CONTAINER_NAME` | `postgres` | PostgreSQL 容器名称 |
| `PG_IMAGE` | `quay.io/sclorg/postgresql-15-c9s:latest` | PostgreSQL 镜像；部署入口从只读 secret mount 加载密码 |
| `PG_NETWORK` | `witty-ub-network` | Docker 网络名称 |
| `PG_VOLUME` | `pg15-data` | 数据卷名称 |
| `PG_CONTAINER_DATA_DIR` | `/var/lib/pgsql/data` | 容器内数据目录 |

### witty-ub 容器部署专用配置

| 配置项 | 默认值 | 说明 |
| -------- | -------- | ------ |
| `WITTY_CONTAINER_NAME` | `witty-ub` | witty-ub 容器名称 |
| `WITTY_IMAGE` | （自动选择） | witty-ub 镜像 |
| `WITTY_HOST_PORT` | `32412` | 宿主机端口 |
| `WITTY_LOG_LEVEL` | `info` | 日志级别 |
| `OPENCODE_CONFIG_DIR` | `${HOME}/.config/opencode` | OpenCode 配置目录 |
| `OPENCODE_DATA_VOLUME` | `witty-ub-opencode-data` | OpenCode 数据卷（会话历史、登录凭据、知识库关联）；升级时沿用，旧容器数据自动迁入 |
| `WITTY_EXTRA_MOUNTS` | `/home:/home:ro` | 额外目录挂载 |
| `WITTY_NETWORK_MODE` | `bridge` | 容器网络模式：`bridge` 接入 `PG_NETWORK` 组网，容器间用容器名互访；`host` 共享宿主机网络（端口映射失效、PG 走 `127.0.0.1:5432`），用于服务器把 Docker 网络视为不可信区域的场景 |
| `WITTY_SSL_VERIFY` | `true` | 是否校验 OpenCode/LLM 出网 HTTPS 证书（同上表） |
| `WITTY_SECCOMP` | `default` | seccomp 策略：`default` 用 Docker 默认过滤；`unconfined` 关闭过滤（旧版 Docker(<20.10)/libseccomp(<2.5) 因 clone3 报 `can't start new thread` 时使用） |
| `WITTY_TZ` | `Asia/Shanghai` | 应用与 PG 容器时区（`-e TZ`，PG 另加 `-e PGTZ`），默认与日志来源的 +08 墙钟一致。资产时间 API 保留偏移，前端显示跟随浏览器时区。修改配置后需重新创建容器以更新环境变量（默认情况下 `docker exec <容器> date` 应为 `+0800`） |
| `WITTY_NETWORK_MODE_PG` | （空） | PG 容器（`postgres`）的网络模式，留空继承 `WITTY_NETWORK_MODE` |
| `WITTY_NETWORK_MODE_APP` | （空） | 一体容器（`--role all`）的网络模式，留空继承全局值 |
| `WITTY_NETWORK_MODE_BACKEND` | （空） | 分离部署后端容器（`--role backend`）的网络模式，留空继承全局值 |
| `WITTY_NETWORK_MODE_FRONTEND` | （空） | 分离部署前端容器（`--role frontend`）的网络模式，留空继承全局值 |
| `WITTY_NETWORK_SELFCHECK` | `true` | 部署后是否逐链路自检（探针打容器内 `/health_check`）；`false` 只做宿主机端口探测 |
| `WITTY_NETWORK_FALLBACK` | `prompt` | 自检失败后的回退策略：`prompt` 打印归因与带环境变量覆盖的回退命令（不回写本文件）；`auto` 自动切 `host` 重建一次；`off` 只报错退出 |

#### 容器级网络模式与部署形态

优先级为 **容器级键 > `WITTY_NETWORK_MODE`（全局）> `bridge`**。按部署形态决定哪些键生效：

| 部署形态 | 生效的键 | 说明 |
| -------- | -------- | ---- |
| 一体（`--role all`） | `_PG` + `_APP` | 前后端在同一容器，`_BACKEND`/`_FRONTEND` 非空会告警忽略 |
| 分离·同一台机器 | `_PG` + `_BACKEND` + `_FRONTEND` | 前后端**必须同模式**，不一致脚本直接报错退出（混合模式需要把后端 9772 发布到宿主机，本方案不支持） |
| 分离·前后端分机器 | 各机器各读本机的键 | 前端机读 `_FRONTEND`，后端机读 `_PG` + `_BACKEND`；其余键留空 |

> 混合组合（如 `PG=host` + 应用 `bridge`）脚本会按组合推导连接地址（`127.0.0.1:<PG_PORT>` / `Docker 网关:5432`），
> 但**不保证可用**，建议整机统一为 `host`。

#### 部署后逐链路自检与回退

`WITTY_NETWORK_SELFCHECK=true`（默认）时，部署完成后按拓扑逐链路探针：

| 角色 | 探测链路 | 探针与判定 |
| ---- | -------- | ---------- |
| 一体 / 后端 | 应用 → PG | 容器内打 `http://127.0.0.1:9772/health_check`：`200` 通（且响应体含 `status`）；`503` 应用在跑但连不上 PG；`200` 但响应体不含 `status` 说明该端口不是本 API |
| 前端 | 前端 → 后端 | 容器内经 Nginx 打 `http://127.0.0.1:8080/health_check`，上游为 `WITTY_BACKEND_URL` |
| 全部角色 | 宿主机 → 发布端口 | 宿主机打 `http://localhost:<访问端口>/health_check` |

失败时按 `WITTY_NETWORK_FALLBACK` 处理：`prompt`（默认）打印归因与回退命令，回退通过环境变量覆盖实现
（**不修改 `deploy.conf`**），命令由脚本按角色打印，例如：

```bash
# 一体 / 后端角色：PG 容器与应用容器都要切 host
WITTY_NETWORK_MODE_PG=host bash deploy/deploy_pg.sh --docker
WITTY_NETWORK_MODE_APP=host WITTY_NETWORK_MODE_PG=host bash deploy/docker/deploy_witty.sh

# 前端角色（同机分离）：切 host 后必须改用回环地址访问后端（容器名在 host 网络下无法解析）；
# _BACKEND 要一并给 host，否则同机分离的一致性校验会把该命令自身拦下
WITTY_NETWORK_MODE_BACKEND=host WITTY_NETWORK_MODE_FRONTEND=host \
  WITTY_BACKEND_URL=http://127.0.0.1:9772 bash deploy/docker/deploy_witty.sh --role frontend
```

`auto` 会用 host 模式自动重建一次（前端角色同样会一并声明 `_BACKEND=host` 并改写 `WITTY_BACKEND_URL`）；
`off` 只报错退出。跨机分离部署失败时只提示检查对端地址与防火墙，不会建议改 host。

#### host 网络模式的联动变化

`WITTY_NETWORK_MODE=host` 时部署脚本会自动处理以下差异（脚本与 `docker-compose.yml` 两种入口都适用）：

| 项 | bridge（默认） | host |
| ---- | ---- | ---- |
| 端口映射 | `-p <宿主机端口>:8080` 生效 | 被 Docker 忽略；Web UI 直接绑定宿主机 `8080`，后端 `9772` |
| 容器间访问 | 容器名（`postgres`） | `127.0.0.1` |
| PG 端口 | PG 容器映射为宿主机 `15432` | PG 直接占用宿主机 `5432` |
| 前端反代后端 | `http://witty-ub-backend:9772` | `http://127.0.0.1:9772` |

> compose 无法用变量在 bridge/host 间切换，`docker-compose.yml` 的 host 模式需手工改（`network_mode: host` 并删除 `networks:`/`ports:`），详见该文件头部说明与 [容器运行时问题排查](../troubleshooting/02-container-runtime.md)。

### RPM 部署专用配置

- `PG_DATA_DIR`（自动探测）：PostgreSQL 数据目录
- `PG_SERVICE_NAME`（自动探测）：PostgreSQL 服务名

---

## 健康检查配置

### PostgreSQL 健康检查

```yaml
test: ["CMD", "pg_isready", "-U", "witty-ub", "-d", "witty-ub"]
interval: 30s
timeout: 10s
retries: 3
start_period: 40s
```

### witty-ub 健康检查

```yaml
test: ["CMD", "curl", "-f", "http://localhost:9772/health_check"]
interval: 30s
timeout: 10s
retries: 3
start_period: 40s
```

---

## 相关文档

- 平台操作指南 → [01-platform-guide.md](01-platform-guide.md)
- 数据采集工具 → [02-data-collection-guide.md](02-data-collection-guide.md)
- 部署指南 → [../deployment/01-overview.md](../deployment/01-overview.md)
