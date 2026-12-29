# witty-ub 容器化部署

## 部署当前源码

在源码仓根目录构建并显式选择本次镜像。工作区的修改也会进入构建。

```bash
bash build.sh --version local-test
bash deploy/docker/deploy_witty.sh --image witty-ub:local-test
```

本机已有从 `Dockerfile.base --target base` 构建的基础镜像时，可设置 `WITTY_BASE_IMAGE=<本地标签>` 复用。如果构建代理只监听宿主机回环地址，设置 `WITTY_BUILD_NETWORK=host` 并导出 `http_proxy`、`https_proxy`。

## 概述

容器化部署提供环境一致性、快速部署、易于扩展等优势。**分离部署使用按角色构建的镜像**：`witty-ub:backend` 承载数据卷与 FastAPI，无出网要求；`witty-ub:frontend` 承载 Nginx 与 OpenCode，LLM key 与经验库随前端节点。两者可以运行在不同机器上；单机部署使用全量镜像 `witty-ub:latest`。

> 推荐使用脚本部署 → [宿主机脚本部署](02-script-host.md) | [容器脚本部署](03-script-container.md)（`manage.sh` 菜单 `[14]`/`[15]` 或 `deploy_witty.sh --role backend/frontend` 支持分离部署）。本文档介绍手动 `docker run` 和 `docker compose` 方式。

---

## 前置条件

- Docker 20.10+ 已安装并运行
- PG 数据库已部署 → [05-database.md](05-database.md)
- 至少 4GB 内存、10GB 磁盘空间
- 前端节点：能出网访问 LLM，宿主机 `~/.config/opencode` 已配置 LLM key

### 获取镜像

```bash
# 拉取（单机全量镜像）
docker pull hub-harbor.oepkgs.net/neocopilot/witty-ub:latest
docker tag hub-harbor.oepkgs.net/neocopilot/witty-ub:latest witty-ub:latest

# 分离部署需在两台机器分别拉取角色镜像
docker pull hub-harbor.oepkgs.net/neocopilot/witty-ub:backend    # 后端机器
docker pull hub-harbor.oepkgs.net/neocopilot/witty-ub:frontend   # 前端机器

# 下面 docker run 示例使用本地 tag，角色镜像同样需要打 tag（All-in-One 已演示）
docker tag hub-harbor.oepkgs.net/neocopilot/witty-ub:backend  witty-ub:backend
docker tag hub-harbor.oepkgs.net/neocopilot/witty-ub:frontend witty-ub:frontend

# 离线导入
docker load -i witty-ub.tar
```

本地构建见[镜像构建](../package/01-docker-build.md)。

---

## 分离部署（默认：两台机器）

### 方式一：docker compose（仓库自带示例）

仓库 `docker-compose.yml` 用 profile 区分两种形态（两种 profile **互斥**，不要同时启动）：

| 形态 | 命令 | 启动的服务 |
| ------ | ------ | ------ |
| 前后端分离 | `docker compose --profile split up -d` | `postgres` + `witty-ub-backend` + `witty-ub-frontend` |
| 单机 All-in-One | `docker compose --profile allinone up -d` | `postgres` + `witty-ub` |

> 直接 `docker compose up -d`（不带 profile）只会拉起 `postgres`。`postgres` 服务不带 profile，两种形态共用数据库。
>
> **镜像来源**：compose 中每个服务同时声明了 `build`（源码构建）与 `image`（`witty-ub:<role>`）。
> 本地已有对应 tag 时 compose 直接使用；否则会转入源码构建（需要先构建 base 镜像，见[镜像构建](../package/01-docker-build.md)）。
> 使用现成镜像时，请先按上面的"获取镜像"完成 `docker pull` + `docker tag`，再执行 `up`。

```bash
docker compose --profile split up -d
```

| 服务 | 镜像 | 说明 |
| ------ | ------ | ------ |
| `witty-ub-backend` | `witty-ub:backend` | FastAPI + 数据卷（不对外暴露端口） |
| `witty-ub-frontend` | `witty-ub:frontend` | 32413 → 8080（Nginx + OpenCode），`WITTY_BACKEND_URL` 指向 backend |
| `postgres` | 数据库 | 容器内 5432（宿主机映射 15432），仅 backend 使用 |

前端容器健康检查经反代探测远端后端 `/health_check`；`depends_on: condition: service_healthy` 保证后端就绪后才启动前端。

> **与脚本部署互斥**：compose 与 `deploy/docker/manage.sh` 使用相同的容器名/卷名/网络名，同一台机器上二选一；脚本部署请见[容器脚本部署](03-script-container.md)。

**跨机部署**：把两个服务拆到各自机器的 compose 文件中，前端服务的 `WITTY_BACKEND_URL` 改为后端机器地址：

```yaml
# 前端机器的 docker-compose.yml
services:
  witty-ub-frontend:
    image: witty-ub:frontend
    ports:
      - "32413:8080"
    volumes:
      - ~/.config/opencode:/root/.config/opencode          # LLM key
      - witty-ub-opencode-data:/root/.local/share/opencode  # 会话历史与知识库关联
      - witty-ub-experience-data:/var/witty-ub/witty_ub_diagnostician/.opencode/skills/experience-skill/data
    environment:
      - WITTY_REMOTE_UPLOADS=1
      - WITTY_BACKEND_URL=http://<后端机器IP>:9772
    networks:
      - witty-ub-network
```

后端机器的 compose 文件中 backend 服务需对前端机器暴露 9772：

```yaml
services:
  witty-ub-backend:
    image: witty-ub:backend
    ports:
      - "9772:9772"        # 对前端机器开放
    volumes:
      - witty-ub-data:/var/witty-ub/data
      - witty-ub-uploads:/var/witty-ub/latency/file/file_upload
      - witty-ub-report-logs:/var/witty-ub/report-logs
      - witty-ub-results:/var/witty-ub/latency/file/file_parse_result
    secrets:
      - pg_password
    environment:
      - PG_HOST=<PG地址>
      - PG_PORT=5432
      - PG_DATABASE=witty-ub
      - PG_USER=witty-ub

secrets:
  pg_password:
    file: /etc/witty-ub/pg.passwd
```

### 方式二：docker run（分角色）

**后端机器**：

```bash
docker network create witty-ub-network
docker volume create witty-ub-data
docker volume create witty-ub-uploads
docker volume create witty-ub-report-logs
docker volume create witty-ub-results

docker run -d \
  --name witty-ub-backend \
  --restart unless-stopped \
  -p 9772:9772 \
  -v witty-ub-data:/var/witty-ub/data \
  -v witty-ub-uploads:/var/witty-ub/latency/file/file_upload \
  -v witty-ub-report-logs:/var/witty-ub/report-logs \
  -v witty-ub-results:/var/witty-ub/latency/file/file_parse_result \
  -v /etc/witty-ub/pg.passwd:/run/secrets/pg_password:ro \
  -e PYTHONPATH=/var/witty-ub \
  -e PG_HOST=172.18.0.1 \
  -e PG_PORT=5432 \
  -e PG_DATABASE=witty-ub \
  -e PG_USER=witty-ub \
  --network witty-ub-network \
  witty-ub:backend
```

**前端机器**：

```bash
docker run -d \
  --name witty-ub-frontend \
  --restart unless-stopped \
  -p 32413:8080 \
  -v ~/.config/opencode:/root/.config/opencode \
  -v witty-ub-opencode-data:/root/.local/share/opencode \
  -v witty-ub-experience-data:/var/witty-ub/witty_ub_diagnostician/.opencode/skills/experience-skill/data \
  -e WITTY_REMOTE_UPLOADS=1 \
  -e WITTY_BACKEND_URL=http://<后端机器IP>:9772 \
  witty-ub:frontend
```

容器启动时自动完成：envsubst 渲染 Nginx 配置（API 反代 `WITTY_BACKEND_URL`）→ 将 Agent 变量导出给 OpenCode → 启动 OpenCode(4096) + Nginx(8080)。Agent 提示词文件不会被改写。

### 验证

```bash
# 后端容器健康
docker inspect --format='{{.State.Health.Status}}' witty-ub-backend   # healthy

# 前端节点（宿主机访问, 如有代理需 --noproxy '*'）
curl http://<前端机器IP>:32413/                 # Web 200
curl http://<前端机器IP>:32413/health_check     # 远端后端经反代 200
curl http://<前端机器IP>:32413/agent-api/doc    # OpenCode 经反代 200
```

### 防火墙（后端机器，仅对前端机器开放）

```bash
firewall-cmd --permanent --add-rich-rule='rule family=ipv4 source address=<前端机器IP>/32 port port=9772 protocol=tcp accept'
firewall-cmd --reload
```

---

## 单机部署（前后端同机）

### docker compose

```yaml
services:
  witty-ub:
    image: witty-ub:latest
    container_name: witty-ub
    restart: unless-stopped
    ports:
      - "32412:8080"
    volumes:
      - witty-ub-data:/var/witty-ub/data
      - witty-ub-logs:/var/log/witty-ub
      - witty-ub-uploads:/var/witty-ub/latency/file/file_upload
      - witty-ub-report-logs:/var/witty-ub/report-logs
      - witty-ub-results:/var/witty-ub/latency/file/file_parse_result
      - ~/.config/opencode:/root/.config/opencode
      - witty-ub-opencode-data:/root/.local/share/opencode
    secrets:
      - pg_password
    environment:
      - PYTHONPATH=/var/witty-ub
      - LOG_LEVEL=info
      - PG_HOST=postgres
      - PG_PORT=5432
      - PG_DATABASE=witty-ub
      - PG_USER=witty-ub
    healthcheck:
      test: ["CMD", "curl", "-f", "http://localhost:9772/health_check"]
      interval: 30s
      timeout: 10s
      retries: 3
      start_period: 40s
    networks:
      - witty-ub-network

volumes:
  witty-ub-data:
  witty-ub-logs:
  witty-ub-uploads:
  witty-ub-report-logs:
  witty-ub-results:
  witty-ub-opencode-data:

networks:
  witty-ub-network:
    driver: bridge

secrets:
  pg_password:
    file: /etc/witty-ub/pg.passwd
```

```bash
docker compose up -d
docker compose down    # 停止并删除
```

### docker run

```bash
# 创建网络和数据卷
docker network create witty-ub-network
docker volume create witty-ub-data
docker volume create witty-ub-logs
docker volume create witty-ub-uploads
docker volume create witty-ub-report-logs
docker volume create witty-ub-results
docker volume create witty-ub-opencode-data

# 启动容器（默认 WITTY_ROLE=all）
docker run -d \
  --name witty-ub \
  --restart unless-stopped \
  -p 32412:8080 \
  -v witty-ub-data:/var/witty-ub/data \
  -v witty-ub-logs:/var/log/witty-ub \
  -v witty-ub-uploads:/var/witty-ub/latency/file/file_upload \
  -v witty-ub-report-logs:/var/witty-ub/report-logs \
  -v witty-ub-results:/var/witty-ub/latency/file/file_parse_result \
  -v ~/.config/opencode:/root/.config/opencode \
  -v witty-ub-opencode-data:/root/.local/share/opencode \
  -v /etc/witty-ub/pg.passwd:/run/secrets/pg_password:ro \
  -e PYTHONPATH=/var/witty-ub \
  -e LOG_LEVEL=info \
  -e PG_HOST=postgres \
  -e PG_PORT=5432 \
  -e PG_DATABASE=witty-ub \
  -e PG_USER=witty-ub \
  --health-cmd="curl -f http://localhost:9772/health_check" \
  --health-interval=30s \
  --health-timeout=10s \
  --health-retries=3 \
  --health-start-period=40s \
  --network witty-ub-network \
  witty-ub:latest
```

> **说明**：若需修改 opencode 配置文件，请在宿主机上操作。部署会将宿主机的 opencode 配置目录（`~/.config/opencode/`）映射到容器中（`/root/.config/opencode/`），在容器内修改不会持久化。详见 [配置参考手册 · OpenCode 配置](../usage/03-configuration-reference.md#opencode-配置)。

---

## PostgreSQL 连接（后端节点）

### 场景一：PG 也是容器（同网络）

```text
witty-ub-backend → postgres:5432  （Docker 内部 DNS）
```

确保两个容器在同一 `witty-ub-network` 网络中。

### 场景二：PG 在宿主机（RPM 部署）

```bash
# 获取 Docker 网关 IP
docker network inspect witty-ub-network --format '{{(index .IPAM.Config 0).Gateway}}'
# 典型: 172.18.0.1
```

```bash
docker run -d \
  ... \
  -e PG_HOST=172.18.0.1 \
  -e PG_PORT=5432 \
  ...
```

---

## 容器运行时选项

用部署脚本（`deploy/docker/manage.sh`）时这几项在 `deploy/deploy.conf` 中配置（`WITTY_NETWORK_MODE` / `WITTY_SSL_VERIFY` / `WITTY_SECCOMP` / `WITTY_TZ`，交互式安装也会询问）；手工 `docker run` 时对应下面的参数：

| 场景 | 参数 |
| ------ | ------ |
| Docker 网络被服务器视为不可信（PG 与 witty-ub 同组网却无法通信） | 每个容器加 `--network host`、去掉 `-p`，并把 `PG_HOST` 改为 `127.0.0.1`；或改用 firewalld 信任域方案，见[容器运行时问题排查 §3](../troubleshooting/02-container-runtime.md) |
| OpenCode 调用 LLM 报证书错误（内网自签证书 / 代理拦截，且无法导入 CA） | 给跑 OpenCode 的容器加 `-e WITTY_SSL_VERIFY=false`（容器入口导出 `NODE_TLS_REJECT_UNAUTHORIZED=0` 关闭出网 HTTPS 校验） |
| 旧版 Docker(<20.10)/libseccomp(<2.5) 启动报 `can't start new thread` | 加 `--security-opt seccomp=unconfined` 关闭 seccomp 过滤 |
| 界面时间与日志原文的时间对不上（API 时间戳口径） | 应用容器加 `-e TZ=Asia/Shanghai`，PG 容器加 `-e TZ=Asia/Shanghai -e PGTZ=Asia/Shanghai`；日志事件时间保持无偏移的墙钟格式，资产库与日志文件的创建、更新时间保留偏移并按浏览器本地时区显示 |

---

## 数据卷说明

| 卷名 | 容器路径 | 角色 | 用途 |
| ------ | --------- | ------ | ------ |
| `witty-ub-data` | `/var/witty-ub/data` | backend | 故障模式、KVCache |
| `witty-ub-uploads` | `/var/witty-ub/latency/file/file_upload` | backend | 上传文件 |
| `witty-ub-report-logs` | `/var/witty-ub/report-logs` | all / backend 写入，同机 frontend 只读 | KVCache 上传归档的解压和拆分结果，随日志或知识库删除 |
| `witty-ub-results` | `/var/witty-ub/latency/file/file_parse_result` | backend | 解析结果 |
| `~/.config/opencode` | `/root/.config/opencode` | frontend | LLM key 等配置 |
| `witty-ub-experience-data` | `.../experience-skill/data` | frontend | Agent 经验库（experience.db） |
| `witty-ub-opencode-data` | `/root/.local/share/opencode` | frontend / all | OpenCode 会话历史、登录凭据、会话与知识库关联（`opencode.db`） |
| `witty-ub-classifier-models` | `/var/witty-ub/fault_classifier` | backend / frontend / all | 分类器重训权重、参考库、训练状态及观测缓存 |
| `witty-ub-reports` | `/var/witty-ub/reports` | backend / frontend | 诊断报告（HTML + 侧车 JSON），前端「诊断报告」列表读取 |
| `witty-ub-builtin-reports` | `/var/witty-ub/builtin-reports` | backend | 内置定界报告的生效压缩包与导入状态（`reports.zip`、`import-state.json`） |
| `witty-ub-logs` | `/var/log/witty-ub` | 通用 | 应用日志 |

> 报告目录由 `WITTY_REPORT_DIR` 指定（容器内默认 `/var/witty-ub/reports`，与
> `witty-ub-reports` 卷同路径）。跨机分离部署时前端与后端不共享该卷，前端只能看到
> 本节点 agent 生成的报告。

分类器模型卷须由后端和 Agent 共享；跨机时须使用同一共享文件系统，
相同卷名本身不会同步不同宿主机的数据。具体配置见[分类器部署说明](../../deploy/CLASSIFIER_RUNTIME.md)。

### 升级与历史会话

镜像升级会重建容器，OpenCode 的会话历史、登录凭据与会话/知识库关联保存在
`witty-ub-opencode-data` 卷，不随容器删除。每次启动时前端还会把历史会话消息中的
知识库 ID 回填到 OpenCode session metadata（`witty_ub_kb_id`）；换浏览器或清理
localStorage 后，打开会话仍能恢复原知识库。回填日志见
`/var/log/witty-ub/opencode_session_migration.log`，失败不影响容器启动。

脚本部署（`deploy_witty.sh` / `manage.sh`）会自动创建并挂载该卷。首次从旧版本升级时，
脚本会在删除旧容器前把 `/root/.local/share/opencode` 复制到卷中；复制失败会保留旧容器
并以非 0 退出，不会静默丢历史。

手工 `docker run` / `docker compose` 部署需要自行挂载该卷。首次升级前（旧容器仍在时）先迁移：

```bash
mkdir -p /tmp/opencode-data
docker cp <旧容器名>:/root/.local/share/opencode/. /tmp/opencode-data/
docker run --rm -v witty-ub-opencode-data:/data -v /tmp/opencode-data:/src:ro \
  --entrypoint sh witty-ub:latest -c 'cp -a /src/. /data/'
```

不要在升级时删除该卷：`docker compose down -v`、`manage.sh uninstall --yes` 会删除
历史会话。

### 内置定界报告

镜像内置一份定界报告压缩包（仓库 `data/builtin-reports/builtin-diagnostic-reports.zip`），
后端与一体容器每次启动时都会核对当前镜像自带的报告版本。升级时无需清空数据库或数据卷。

1. 入口脚本将镜像内 `/usr/share/witty-ub/builtin-reports/reports.zip` 同步到卷内 `/var/witty-ub/builtin-reports/reports.zip`。
2. 导入器核对压缩包哈希、`import-state.json` 和数据库记录。版本一致、上次导入完成且报告索引齐全时跳过重复导入。压缩包变化、上次导入不完整或报告索引缺失时重新导入。
3. 新版完整导入后，系统根据上次导入状态和内置批次记录，物理删除过期内置案例和匹配信号，解除索引关联并移除不再使用的旧报告文件。用户自行建立的案例及其引用的报告会保留。已有诊断报告中的案例摘要仍可阅读，已删除的案例 ID 无法再用于查询详情。
4. 后台训练服务使用当前镜像的参考特征库。已有模型在新模型发布前继续提供服务。

导入在后台执行，`deploy/docker/deploy_witty.sh` 会等待同步结果。导入异常或部分失败时，部署命令返回非零状态，容器日志和案例库页面显示告警，容器健康检查失败。系统暂停自动训练，已导入的部分记录可能可见。请检查容器内 `/var/log/witty-ub/builtin_report_import.log` 和 `/var/witty-ub/builtin-reports/import-state.json`，排除原因后重启后端或一体容器重试。

替换内容只需更新仓库压缩包（文件名保持不变）并重新构建镜像；`WITTY_BUILTIN_REPORTS=0`
可关闭自动导入，`WITTY_BUILTIN_REPORT_OPERATOR` 指定导入人（默认 `builtin-reports`）。
导入按“导入时声明已验证”建案：满足确认闸门的结论形成有效案例，其余跳过并在日志中列出原因。

---

## 常用命令

```bash
# 查看状态
docker ps | grep witty-ub

# 查看日志
docker logs -f witty-ub-frontend

# 进入容器
docker exec -it witty-ub-frontend bash

# 启停
docker stop witty-ub-frontend
docker start witty-ub-frontend

# 数据备份
docker run --rm -v witty-ub-data:/data -v $(pwd):/backup alpine tar czf /backup/backup.tar.gz -C /data .

# OpenCode 会话历史、登录凭据与知识库关联备份
# 先停止承载 OpenCode 的容器（witty-ub / witty-ub-frontend），确保 SQLite WAL 已落盘
docker run --rm -v witty-ub-opencode-data:/data -v $(pwd):/backup alpine \
  tar czf /backup/opencode-data.tar.gz -C /data .
```

---

## 环境变量

| 变量 | 默认值 | 说明 |
| ------ | -------- | ------ |
| `WITTY_ROLE` | 镜像内置 | `backend`/`frontend` 镜像已内置角色，`latest` 默认 `all`，一般无需设置 |
| `WITTY_BACKEND_URL` | `http://127.0.0.1:9772` | frontend 角色的 API 反代上游，指向后端节点 |
| `WITTY_API_BASE` | 跟随 `WITTY_BACKEND_URL` | Agent 提示词中的后端 API 基址 |
| `WITTY_AGENT_URL` | `http://127.0.0.1:4096` | `/agent-api/` 反代上游 |
| `PG_HOST` | `postgres` | PG 主机（backend 视角） |
| `PG_PORT` | `5432` | PG 端口 |
| `PG_DATABASE` | `witty-ub` | PG 数据库名 |
| `PG_USER` | `witty-ub` | PG 用户名 |
| `PG_PASSWORD` | （见密钥文件） | 一般无需设置：容器入口从 `/run/secrets/pg_password`（挂载自 `/etc/witty-ub/pg.passwd`，0440 root:root）读取并注入后端进程；仅在 PG 已另行配置口令且不使用密钥文件时才需要显式传入 |
| `LOG_LEVEL` | `info` | 日志级别 |
| `WITTY_REPORT_DIR` | `/var/witty-ub/reports` | 诊断报告落盘根目录（`witty-ub-reports` 卷）；agent 写入，后端 `/diagnostic_report` 列表与下发读取 |

## 语义检索（可选）

手动 `docker run` 不包含 openGauss 与 RAG Core。需要语义检索时先运行 `bash deploy/docker/deploy_rag.sh`，embedding 与 API Key 配置见 [RAG 与 MCP 部署](../rag-mcp-deployment.md)。

ARM64 无 LSE（`/proc/cpuinfo` 不含 `atomics`）时，`deploy_rag.sh` 自动使用 openGauss-Lite
noLSE 镜像，可用 `OPENGAUSS_RAG_IMAGE_NO_LSE` 覆盖。显式设置 `OPENGAUSS_RAG_IMAGE`
时使用指定镜像。

使用 `deploy_witty.sh` 部署并启用现象索引时，`all` 和 `backend` 容器每次启动或重启
最多等待 RAG REST 服务 30 秒；超时会记录警告并启动应用，现象索引任务会周期性重试。
手动 `docker run` 或 Docker Compose 不包含这一步等待。

## 现象索引初始化

启用现象索引前，创建或校验专用知识库并跑闭环自检：

```bash
docker exec witty-ub python -m latency.access.phenomenon_cli --init-kb
docker exec witty-ub python -m latency.access.phenomenon_cli --self-check
```

`--init-kb` 在未配置 `RAG_PHENOMENON_KB_ID` 时创建知识库并输出 ID；将该值写回
`deploy.conf` 后重新部署。初始化期间可保持 `PHENOMENON_SEARCH_ENABLED=false`，
待卡片状态收敛到 `indexed` 后再开启检索。

---

## 后续步骤

- 宿主机脚本部署 → [02-script-host.md](02-script-host.md)
- 容器脚本部署 → [03-script-container.md](03-script-container.md)
- 手动数据库部署 → [05-database.md](05-database.md)
