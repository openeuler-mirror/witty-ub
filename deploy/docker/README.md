# witty-ub 容器部署脚本

## 概述

本目录包含 witty-ub 的容器部署脚本，提供交互式菜单和命令行两种部署方式。

---

## 脚本文件

| 文件 | 说明 |
| ------ | ------ |
| `manage.sh` | 统一管理入口（交互式菜单 + 命令行，含分离部署） |
| `deploy_witty.sh` | witty-ub 容器部署（`--role all/backend/frontend`） |
| `deploy_rag.sh` | openGauss + RAG Core 容器部署 |
| `../deploy_pg.sh` | PostgreSQL 部署（`--docker` / `--rpm` / `--apt`，位于 `deploy/` 目录） |

---

## 快速开始

### 交互式菜单

```bash
bash manage.sh
```

```text
========================================
  witty-ub Deployment Manager
========================================

  📦  Install
    1) One-shot install: PG + openGauss + RAG Core + witty-ub
    2) Install PostgreSQL only
    3) Install witty-ub only

  🗑️  Uninstall
    4) Uninstall everything (including data)
    5) Uninstall witty-ub containers only
    6) Uninstall the PostgreSQL container only

  🔧  Manage
    7) Start all
    8) Stop all
    9) Restart all containers
   10) Show status
   11) Show logs

  💻  Tools
   12) Open psql (PG)
   13) Open container shell

  🔀  Split frontend/backend deployment
   14) Install the witty-ub backend only (role=backend)
   15) Install the witty-ub frontend only (role=frontend)
   16) Install openGauss + RAG Core only

    0) Quit
```

### 命令行模式

```bash
# 分离部署：后端节点
bash manage.sh install-pg
bash manage.sh install-backend

# 分离部署：前端节点
WITTY_BACKEND_URL=http://<后端IP>:9772 bash manage.sh install-frontend

# 单机 All-in-One（一键安装）
bash manage.sh install-all

# 仅安装 witty-ub（复用已有 PG）
bash manage.sh install-witty

# 仅安装 openGauss + RAG Core
bash manage.sh install-rag

# 查看状态
bash manage.sh status

# 查看日志
bash manage.sh logs

# 非交互卸载（CI / ssh；缺省交互确认默认为 No，必须加 --yes）
bash manage.sh uninstall --yes
```

---

## 安装顺序

```text
manage.sh
  ├── [1] 一键安装
  │     ├── deploy_pg.sh --docker
  │     ├── deploy_rag.sh
  │     └── deploy_witty.sh
  ├── [2] 仅安装 PG
  │     └── deploy_pg.sh [--docker | --rpm]
  ├── [3] 仅安装 witty-ub
  │     └── deploy_witty.sh
  ├── [14] 仅安装 witty-ub 后端（分离）
  │     └── deploy_witty.sh --role backend
  └── [15] 仅安装 witty-ub 前端（分离）
        └── deploy_witty.sh --role frontend
```

RAG Core 的模型与数据库段由 `deploy_rag.sh` 在部署时按环境变量或 `deploy.conf` 渲染，
`deploy/rag-core.toml` 只作模板。默认使用硅基流动的 `BAAI/bge-m3`（1024 维），端点为
`https://api.siliconflow.cn/v1/embeddings`，需提供有效的 API Key。可用
`RAG_EMBEDDING_*` 覆盖端点、模型与鉴权配置；无鉴权服务可不填 API Key。
传入的 API Key 写入 `RAG_MODEL_API_KEY_SECRET_FILE`
（默认 `/etc/witty-ub/rag-secrets/model-api-key`），端点与模型名写入同目录的 `embedding.conf`，
均为 `0600` 并在下次部署时复用。同时准备 `/etc/witty-ub/rag-opengauss.passwd`（权限 `0600`）。

---

## 部署流程

### PostgreSQL 数据库部署

脚本自动完成以下步骤：

1. **拉取镜像**：使用 `quay.io/sclorg/postgresql-15-c9s:latest`，由安全入口从密钥挂载读取密码
2. **创建网络**：创建 Docker 网络 `witty-ub-network`
3. **创建数据卷**：创建持久化数据卷 `pg15-data`
4. **启动容器**：启动 PostgreSQL 容器
5. **健康检查**：等待数据库就绪（最多 120 秒）
6. **连接验证**：测试数据库连接是否正常

### witty-ub 应用部署

脚本自动完成以下步骤（按 `--role` 分角色，默认 all）：

1. **拉取镜像**：优先使用本地镜像，否则从 `hub-harbor.oepkgs.net/neocopilot/witty-ub:<角色tag>` 拉取
2. **验证镜像**：按角色检查报告脚本、分类规则、标签字典、经验检索、上传路径及下载接口，再校验 Web 或 BRPC 资产
3. **创建网络**：复用已有的 Docker 网络
4. **创建数据卷**：all/backend 建 `witty-ub-data/case/uploads/report-logs/results`，all/frontend 建 `witty-ub-experience-data` 与 `witty-ub-opencode-data`；所有角色挂载 `witty-ub-logs/reports`
5. **配置 OpenCode**：all/frontend 准备 OpenCode 配置目录，并挂载保存会话历史的 `witty-ub-opencode-data` 卷
6. **自动检测 PG**：all/backend 检测 PostgreSQL 部署方式，自动配置连接参数；frontend 不连数据库
7. **启动容器**：容器名分别为 `<名称>`、`<名称>-backend`、`<名称>-frontend`；backend 暴露 9772，frontend 暴露 32413 并按 `WITTY_BACKEND_URL` 反代后端
8. **健康检查**：等待应用就绪（最多 180 秒）；all/frontend 除检查后端，还经 Nginx 检查 SKILL/WIKI 两类管理接口

启用现象索引时，`all` 和 `backend` 容器每次启动或重启都会先等待 RAG REST 服务，最多 30 秒。
RAG 就绪后立即启动应用；超时则记录警告并继续启动，结构化检索、普通诊断和页面服务不受
RAG 故障影响。现象索引任务会周期性重试，RAG 恢复后继续处理。

### KVCache 报告取证和升级

分离部署先升级 backend，再升级 frontend。脚本会跳过缺少新版报告能力的本地候选镜像。
通过 `--image` 或 `WITTY_IMAGE` 指定的镜像校验失败时，脚本在停止已有容器前退出。
可在部署前独立运行校验，将 `all` 换成对应角色即可。

```bash
docker run --rm --network none --entrypoint /bin/bash witty-ub:latest /usr/local/bin/verify_report_runtime.sh all
```

- 上传和远程下载的归档保存在 `witty-ub-uploads` 卷的 `/var/witty-ub/latency/file/file_upload`。
  首次用脚本升级同名容器时，先停旧容器，再把旧路径 `/var/witty-ub/latency/latency/file/file_upload`
  下的文件迁移到卷内。相同内容可重试。发生冲突或复制失败时保留旧容器并中止，核对并备份冲突文件后重试。
  新容器用符号链接兼容数据库里的旧路径。升级前不要删除旧容器。Compose 自行重建时不会执行脚本迁移。
- 后端将 KVCache 上传归档的解压、拆分结果持久化到 `witty-ub-report-logs` 卷，
  容器路径为 `/var/witty-ub/report-logs/<日志 ID>/logs`。解析和报告共用同一次预处理。
  升级前已上传的归档在第一次生成报告时按需重建。请按解压和拆分后的体积预留空间，
  删除日志或知识库会一并删除对应结果。容器重建时保留两个卷。
- 同机分离的 frontend 只读挂载上传卷和预处理卷。跨机前端向后端校验知识库和日志 ID，
  流式接收处理后的 `.log` 和 `.log.gz`，临时副本随本次分类结束清理。
  仅在受信网络内访问后端，跨不可信网络时使用 HTTPS。后端和前端请配套升级。
- 通过本机路径登记的外部日志目录不开放远程下载。分离部署请用 `WITTY_EXTRA_MOUNTS`
  将同一份日志只读挂载到两端相同的容器路径。跨机时使用共享存储，或上传 ZIP。
  离线取证可用 `--log-dir` 指定已解压的现场目录。

### experience-skill Web 服务

`all` 和 `frontend` 容器自动启动经验库 Web 服务；分离部署时服务和经验库数据都留在前端容器。启动流程参照 host/RPM：使用镜像内已安装的技能 venv，先执行 `python -m experience_skill_cli.cli sync`，再执行 `web --host 127.0.0.1 --port 8082 --no-browser`，启动时不下载依赖。

访问路径为 `http://<部署地址>:<Web端口>/experience_api/experiences`，Nginx 转发到容器内 `8082`，无需发布此端口。经验库通过 `witty-ub-experience-data` 卷持久化，运行日志为 `/var/log/witty-ub/experience_server.log`（同时输出到 `docker logs`）。依赖缺失、同步失败或 SKILL/WIKI 接口未就绪会使启动失败；运行期间接口失败会使容器健康检查失败。

源码镜像和 RPM 容器镜像均在构建时准备技能运行环境，容器启动时无需安装依赖。

OpenCode 的会话历史、登录凭据以及会话与知识库的关联保存在 `witty-ub-opencode-data`
卷（容器内 `/root/.local/share/opencode`），镜像升级重建容器不会丢失。首次从旧版本
升级时，脚本会在删除旧容器前把该目录复制到卷中；复制失败会保留旧容器并中止，不会
静默丢历史。会话与知识库的关联同时写入 OpenCode session metadata，换浏览器或清理
localStorage 后仍可恢复。

> 分离部署顺序：先后端（`install-pg` + `install-backend`），后前端（`install-frontend`）。
> 密钥权限按读取方自动设置：容器化 PG → `0440`，宿主机/远端 PG → `0400`。

---

## 配置文件

所有脚本共用 `deploy/deploy.conf`（旧名 `pg.conf` 仍兼容）。`manage.sh` 与 `deploy_witty.sh` 都会加载该文件，配置优先级为：**环境变量 > `deploy.conf` > 脚本内置默认值**。

> 无 TTY 环境（CI、`ssh host 'cmd'`、脚本调用）下所有交互提示自动取默认值（即上面的优先级结果），可直接使用 `install-all` / `install-pg` / `install-backend` / `install-frontend` 等命令行子命令。
> 例外是**卸载类命令**：二次确认的安全默认值是 No，非交互执行必须显式加 `--yes`，否则会"未删除任何资源但退出码为 0"（`bash manage.sh uninstall --yes`）。

### 完整配置项

```conf
# ---------- PG 连接 ----------
PG_HOST="127.0.0.1"
PG_PORT="15432"
PG_DATABASE="witty-ub"
PG_USER="witty-ub"
PG_PASSWORD="<CHANGE_ME>"    # 占位符，实际口令在 /etc/witty-ub/pg.passwd

# 容器内访问 PG（留空自动检测）
PG_HOST_IN_CONTAINER=""
PG_PORT_IN_CONTAINER=""

# ---------- PG Docker ----------
PG_CONTAINER_NAME="postgres"
PG_IMAGE="quay.io/sclorg/postgresql-15-c9s:latest"
PG_NETWORK="witty-ub-network"
PG_VOLUME="pg15-data"

# ---------- witty-ub ----------
WITTY_CONTAINER_NAME="witty-ub"
WITTY_IMAGE=""                          # 留空自动选择
WITTY_HOST_PORT="32412"
WITTY_LOG_LEVEL="info"
WITTY_EXTRA_MOUNTS="/home:/home:ro"     # 额外挂载（可选）

# ---------- 前后端分离部署 ----------
WITTY_BACKEND_HOST_PORT="9772"          # 后端容器宿主机端口（容器内 9772）
WITTY_FRONTEND_HOST_PORT="32413"        # 前端容器宿主机端口（容器内 8080）
WITTY_BACKEND_URL=""                    # 前端容器内反代上游；留空 = http://witty-ub-backend:9772，跨机填 http://<后端IP>:9772

# ---------- 容器运行时（网络 / SSL / seccomp） ----------
WITTY_NETWORK_MODE="bridge"             # bridge（默认，接入 PG_NETWORK 组网）| host（共享宿主机网络）
WITTY_SSL_VERIFY="true"                 # true（默认校验 OpenCode/LLM 出网 HTTPS 证书）| false（关闭校验）
WITTY_SECCOMP="default"                 # default（Docker 默认过滤）| unconfined（关闭，旧版 Docker/libseccomp）

# 容器级网络模式覆盖（留空继承 WITTY_NETWORK_MODE）
WITTY_NETWORK_MODE_PG=""                # PG 容器（postgres）
WITTY_NETWORK_MODE_APP=""               # 一体容器（--role all）
WITTY_NETWORK_MODE_BACKEND=""           # 分离：后端容器（--role backend）
WITTY_NETWORK_MODE_FRONTEND=""          # 分离：前端容器（--role frontend）
WITTY_NETWORK_SELFCHECK="true"          # 部署后逐链路自检（true|false）
WITTY_NETWORK_FALLBACK="prompt"         # 自检失败回退：prompt（提示命令）| auto（自动切 host 重跑）| off
```

> **网络模式与自检**：`WITTY_NETWORK_MODE="host"` 时脚本改用 `--network host`、跳过 `-p` 端口映射与网络创建，
> 容器内 PG 地址改为 `127.0.0.1:5432`，前端反代改为 `http://127.0.0.1:9772`，Web UI 直接占用宿主机 8080
> （`WITTY_HOST_PORT` 不再生效）。容器级键 `WITTY_NETWORK_MODE_PG/_APP/_BACKEND/_FRONTEND` 可覆盖全局键（一体
> 只认 `_APP`，分离同机要求前后端一致）；自检失败按 `WITTY_NETWORK_FALLBACK`（`prompt`/`auto`/`off`）处理。
> 完整规则（含混合组合、探针判定、回退细节）见[配置参考](../../docs/usage/03-configuration-reference.md)。

### 镜像拉取优先级

| 脚本 | 角色 | 优先级 | 镜像 |
| ------ | ------ | ------ | ------ |
| `deploy_witty.sh` | all | 1 | `hub-harbor.oepkgs.net/neocopilot/witty-ub:latest` |
| | | 2 | `witty-ub:latest` |
| `deploy_witty.sh` | backend | 1 | `hub-harbor.oepkgs.net/neocopilot/witty-ub:backend` |
| | | 2 | `witty-ub:backend` |
| `deploy_witty.sh` | frontend | 1 | `hub-harbor.oepkgs.net/neocopilot/witty-ub:frontend` |
| | | 2 | `witty-ub:frontend` |
| `deploy_pg.sh` | - | 1 | `quay.io/sclorg/postgresql-15-c9s:latest` |

> 脚本优先使用本地可用镜像（短名称优先），本地无兼容镜像时按表中顺序拉取，失败自动回退到下一个。

### openGauss RAG 镜像选择

未显式设置 `OPENGAUSS_RAG_IMAGE` 时，`deploy_rag.sh` 按以下规则选择镜像：

- ARM64 无 LSE（`/proc/cpuinfo` 不含 `atomics`）：使用 `OPENGAUSS_RAG_IMAGE_NO_LSE`，
  默认为 `hub-harbor.oepkgs.net/neocopilot/opengauss:7.0.0-lite-noLSE`。
- ARM64 有 LSE：优先复用本地 Kunpeng HNSW 镜像；不存在时使用 ARM64 固定摘要。
- x86_64：要求 CPU 同时具备 AVX2 与 FMA，并使用
  `OPENGAUSS_RAG_IMAGE_X86_AVX2`；不再支持 AVX-512/native 或通用 x86 镜像。

显式设置 `OPENGAUSS_RAG_IMAGE` 可覆盖自动选择。noLSE 镜像基于 openGauss-Lite，
支持 HNSW，但不包含鲲鹏 SRA Recall 的 PQ 加速。

AVX2 镜像必须与现有数据库使用相同的 openGauss 源码版本和数据格式。
当前 x86 镜像对应提交 `22b8cbffbd33023b7be11e17297c11972ab2e378`；仓库中的
`deploy/patches/opengauss/22b8cbff-datavec-avx2.patch` 将 datavec 的
`-march=native` 固定替换为 AVX2+FMA。构建 AVX2 包时应用该补丁：

```bash
bash deploy/docker/build_opengauss_x86_package.sh \
  /path/to/openGauss-server \
  /path/to/binarylibs

bash deploy/docker/build_opengauss_x86_image.sh \
  /path/to/openGauss-server/output/openGauss-Server-7.0.0-RC3-openEuler22.03-x86_64.tar.bz2 \
  registry.example.com/witty/opengauss:7.0.0-rc3-avx2
```

构建脚本会校验源码提交、幂等应用补丁，并固定以 AVX2+FMA 和默认
`MAKEFLAGS=-j2` 生成 release 包；可通过 `OPENGAUSS_BUILD_JOBS` 调整并发。

第二个脚本以原 RAG openGauss 镜像为运行时基座，仅替换同版本的 openGauss 安装目录，
保留入口脚本与系统依赖。构建并发布镜像后，把镜像引用写入
`OPENGAUSS_RAG_IMAGE_X86_AVX2`。部署脚本只负责检测 CPU、拉取镜像和启动容器，不会在
目标机器现场编译 openGauss。已有容器的镜像不匹配时，部署脚本会保留原数据卷、执行
健康检查，并在失败时自动恢复旧容器。CPU 缺少 AVX2/FMA 或未配置 AVX2 镜像时，
脚本会明确失败。

### PG 连接自动检测

`deploy_witty.sh` 启动时自动检测 PostgreSQL 部署方式（all/backend 角色）：

| 优先级 | 检测条件 | 连接结果 |
| ------ | ------ | ------ |
| 0 | `deploy.conf` 显式设置 `PG_HOST_IN_CONTAINER` | 使用配置值 |
| 1 | PG 容器 `host` + 应用 `host` | `127.0.0.1:5432` |
| 2 | PG 容器 `host` + 应用 `bridge` | `Docker网关IP:5432`（混合组合，不保证） |
| 3 | PG 容器 `bridge` + 应用 `host` | `127.0.0.1:<PG_PORT>`（混合组合，不保证） |
| 4 | 同网络 PG 容器正在运行（都 `bridge`） | `postgres:5432` |
| 5 | 宿主机 RPM PG 正在运行 | `Docker网关IP:监听端口` |
| 6 | 以上都未检测到 | 默认 `postgres:5432` |

---

## 常见场景

### 已有 PG 容器，只部署 witty-ub

```bash
bash manage.sh
# 选择 [3] 仅安装 witty-ub
# 脚本自动检测到 PG 容器并配置连接
```

### PG 在宿主机（RPM 部署）

```bash
# 1) 初始化宿主机 PG（写入 deploy/pg.passwd，配置 listen_addresses/pg_hba 并重启服务）
sudo bash deploy/deploy_pg.sh --rpm

# 2) 部署容器 witty-ub：脚本自动检测宿主机 PG，并自动查找 deploy/pg.passwd
bash manage.sh install-witty

# 如需手动指定容器内的 PG 地址（deploy.conf 中）：
# PG_HOST_IN_CONTAINER=172.18.0.1
# PG_PORT_IN_CONTAINER=5432
```

### 自定义端口部署

```bash
# 修改 deploy/deploy.conf
# WITTY_HOST_PORT=8080

bash manage.sh
# 选择 [1] 一键安装
```

### 多实例部署（修改容器名）

```bash
# 修改 deploy/deploy.conf
# WITTY_CONTAINER_NAME=witty-ub-test
# WITTY_HOST_PORT=32413

bash manage.sh
# 选择 [3] 仅安装 witty-ub
```

### 前后端分离部署（同机）

```bash
bash manage.sh
# 选择 [2] 仅安装 PostgreSQL（或复用已有 PG）
# 选择 [14] 安装后端（角色 backend，宿主机 9772）
# 选择 [15] 安装前端（角色 frontend，宿主机 32413，反代 witty-ub-backend:9772）
```

### 前后端分离部署（跨机）

```bash
# 后端机器：部署 PG + backend，并对前端机器开放 9772
bash manage.sh install-pg
bash manage.sh install-backend

# 前端机器：WITTY_BACKEND_URL 指向后端机器
WITTY_BACKEND_URL=http://<后端机器IP>:9772 bash manage.sh install-frontend
```

### Docker 网络不被信任（容器间无法通信）

PG 容器 `healthy` 但与应用容器互相不可达时，多为宿主机把 Docker 网桥视为不可信区域：

```bash
# 方案 A（推荐）: 把 Docker 网络加入 firewalld 信任域
SUBNET=$(docker network inspect witty-ub-network --format '{{(index .IPAM.Config 0).Subnet}}')
sudo firewall-cmd --permanent --zone=trusted --add-source="$SUBNET" && sudo firewall-cmd --reload
# 方案 B: PG 与应用都改用 host 网络模式
WITTY_NETWORK_MODE=host bash manage.sh install-all
```

> 完整取证步骤与两方案取舍见[故障排查 §3](../../docs/troubleshooting/02-container-runtime.md)。

### 内网自签证书导致 OpenCode 调用 LLM 报证书错误

在 `deploy/deploy.conf` 设 `WITTY_SSL_VERIFY="false"`（关闭的只是 OpenCode/LLM 出网 HTTPS 证书校验，不影响 Nginx 与数据库连接）。

### 完全卸载

```bash
bash manage.sh
# 选择 [4] 一键卸载
# 选择是否同时删除镜像
```

### 查看实时日志

```bash
bash manage.sh
# 选择 [11] 查看日志
# 选择查看 PG、witty-ub 或分离角色容器（backend/frontend）日志
```

---

## 故障排查

| 问题 | 排查方式 |
| ------ | ------ |
| 镜像拉取失败 | 检查网络、镜像仓库地址、本地 tag 是否已设置 |
| 容器启动后健康检查失败 | `docker logs witty-ub`（或 `witty-ub-backend` / `witty-ub-frontend`）查看日志 |
| PG 连接被拒 | 确认 PG 容器状态 `docker ps \| grep postgres` |
| PG 容器反复重启（`Permission denied`） | `sudo chmod 0440 /etc/witty-ub/pg.passwd` |
| PG RPM 未检测到 | 在 `deploy.conf` 中手动设置 `PG_HOST_IN_CONTAINER`（宿主机 PG 需 `listen_addresses='*'` 且已重启） |
| 部署失败只提示 `Latency Plugin failed to start` | PG 口令不匹配：查看脚本追加打印的 `/var/log/witty-ub/latency_server.log`，见[常见问题 §10](../../docs/troubleshooting/01-common-issues.md) |
| 分离前端 unhealthy，但前端页面能打开 | 远端后端不可达：先在 BE 执行 `curl http://<BE>:9772/health_check`，见[常见问题 §11](../../docs/troubleshooting/01-common-issues.md) |
| Skill/Wiki 管理 502 或容器 unhealthy | 检查 `/var/log/witty-ub/experience_server.log`；在容器内执行 `/healthcheck.sh --experience` 检查 Nginx → experience-skill 链路 |
| 报 `Cannot access the Docker daemon socket (permission denied)` | 当前用户不在 `docker` 组：`sudo usermod -aG docker $USER && newgrp docker` |
| 端口冲突 | `ss -tlnp \| grep <端口>` 检查占用 |
| 同网络内 PG 与 witty-ub 互相不可达（PG 自身 healthy） | Docker 网络被服务器视为不可信：加 firewalld 信任域，或设 `WITTY_NETWORK_MODE=host`，见[故障排查 §3](../../docs/troubleshooting/02-container-runtime.md) |
| host 模式下 `docker port witty-ub` 输出为空 | 正常现象（host 模式无端口映射）：Web UI 直接占用宿主机 8080，`manage.sh status` 显示为 `host net (:8080)` |
| OpenCode 调用 LLM 报证书错误 | 内网自签证书/代理拦截：导入 CA，或设 `WITTY_SSL_VERIFY="false"` 关闭校验 |
| 旧版 Docker 容器启动报 `can't start new thread` | 设 `WITTY_SECCOMP="unconfined"` 关闭 seccomp 过滤（Docker<20.10 / libseccomp<2.5） |
| 容器已有数据但无法启动 | 检查数据卷完整性、PG 数据目录权限 |
| 与 compose 混用报容器名冲突 | 脚本与 `docker-compose.yml` 互斥（容器名/卷名/网络名一致），请二选一 |

---

## 相关文档

- [宿主机脚本部署](../../docs/deployment/02-script-host.md)
- [容器脚本部署](../../docs/deployment/03-script-container.md)
- [配置参考](../../docs/usage/03-configuration-reference.md)
- [手动数据库部署](../../docs/deployment/05-database.md)
- [手动源码部署](../../docs/deployment/06-source.md)
- [手动 RPM 部署](../../docs/deployment/07-rpm.md)
- [手动容器部署](../../docs/deployment/08-container.md)

## 故障分类器与自动重训

升级时请重新构建或拉取同一版本的前后端镜像。使用 Compose 时请加 `--build` 重新构建。`deploy_witty.sh` 在替换容器前检查异常 Trace 筛选和内置参考库，自动选择镜像时会跳过不兼容的缓存，显式指定旧镜像时会停止部署。

后端和 Agent 统一读取 `/var/witty-ub/fault_classifier/` 的已发布权重。
训练依赖、升级保留规则、跨机器共享目录及验证方式见[分类器部署说明](../CLASSIFIER_RUNTIME.md)。
