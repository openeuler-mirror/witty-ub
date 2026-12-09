# witty-ub RPM 包部署

## 概述

适用于可安装 witty-ub RPM 包的 Linux 发行版，通过 systemd 管理服务。**前后端默认支持分离部署**：RPM 拆分为四个子包，按节点角色安装所需负载，管理工具 `witty-ub manager` 自动探测本机角色并只操作本机服务。

| 包名 | 内容 | 安装位置 |
| ------ | ------ | ------ |
| `witty-ub-backend` | FastAPI 后端、C++ 诊断工具、故障模式数据 | 后端节点 |
| `witty-ub-web` | Web 前端、Nginx 模板、OpenCode Agent 提示词与启动脚本 | 前端节点 |
| `witty-ub-manager` | `witty-ub` 命令与部署管理器 | 两端自动依赖安装 |
| `witty-ub` | meta 包，一键安装上述三个子包 | 单机部署 |

节点定义见[架构概览](01-overview.md)：后端节点部署在有数据的机器上，前端节点部署在能访问大模型服务的机器上。

| 节点 | 安装 | 运行的服务 |
| ------ | ------ | ----------- |
| 后端节点 | `witty-ub-backend` | `postgresql`(5432，服务名按已装包自动探测) + `witty-ub-latency`(9772) |
| 前端节点 | `witty-ub-web` | `witty-ub-web`(8080) + `witty-ub-experience`(本机 8082) + OpenCode(4096，手动启动) |
| 单机 | `witty-ub` | 以上全部 |

---

## 前置条件

- Linux（不限定发行版及版本；需具备 dnf/yum 和 systemd）
- 与当前系统架构及依赖 ABI 兼容的 witty-ub RPM 包或软件仓库
- root 或 sudo 权限

> PostgreSQL 不需要预装，`witty-ub manager deploy` 会自动初始化（仅后端节点需要）。

---

## 配置 RPM 仓库

两台机器均需配置（或使用离线 rpm 包安装）：

本地验证源码改动时，可在配套的打包仓用同一源码快照构建 RPM，并在空节点上安装同一批次的子包：

```bash
# 在包含 witty-ub.spec 和配套 Source0 归档的打包仓执行
rpmbuild -bb --define "_sourcedir $PWD" witty-ub.spec
# 在单机部署节点安装上述构建输出的四个 RPM（目录中仅放本次的安装包）
sudo dnf install ./packages/witty-ub{,-backend,-web,-manager}-[0-9]*.rpm
sudo witty-ub manager deploy
```

同一源码归档还会构建可选包 `witty-ub-web-exp`，提供 `src/web_new` 试验性前端。安装后用 `sudo witty-ub-web-exp-ctl enable` 在 8081 端口启动。

### openEuler 24.03-LTS-SP3 示例

```bash
sudo tee /etc/yum.repos.d/witty-ub.repo <<'EOF'
[witty-ub]
name=witty-ub
baseurl=http://121.36.84.172/dailybuild/EBS-openEuler-24.03-LTS-SP3/openeuler-2026-07-08-07-31-12/everything/$basearch/
enabled=1
gpgcheck=0
EOF
```

### openEuler 24.03-LTS-SP4 示例

```bash
sudo tee /etc/yum.repos.d/witty-ub.repo <<'EOF'
[witty-ub]
name=witty-ub
baseurl=http://121.36.84.172/dailybuild/EBS-openEuler-24.03-LTS-SP4/openeuler-2026-07-08-07-31-12/everything/$basearch/
enabled=1
gpgcheck=0
EOF
```

> 注意：repo 源中的日期目录（如 `2026-07-08-07-31-12`）需替换为最新的每日构建目录。

---

## 分离部署（默认：两台机器）

### ① 后端节点

```bash
sudo dnf install -y witty-ub-backend   # 自动依赖 witty-ub-manager
sudo witty-ub manager deploy           # 初始化 PostgreSQL + 启动 latency
```

验证并仅对前端节点开放 9772：

```bash
curl http://127.0.0.1:9772/health_check   # 200
firewall-cmd --permanent --add-rich-rule='rule family=ipv4 source address=<前端IP>/32 port port=9772 protocol=tcp accept'
firewall-cmd --reload
```

### ② 前端节点

```bash
sudo dnf install -y witty-ub-web       # 自动依赖 witty-ub-manager

# 配置后端地址并启动（渲染 Nginx 反代，Agent 通过环境变量取得后端地址）
sudo witty-ub manager deploy --backend http://<后端IP>:9772
```

> 前端由系统单元 `witty-ub-web.service` 托管 Nginx，监听 8080。单元的
> `RuntimeDirectory=` / `LogsDirectory=` 会预建 `/run/witty-ub-web` 与
> `/var/log/witty-ub-web`，pid、错误日志、访问日志写在这两个目录下。

Skill/Wiki 管理由前端节点的 `witty-ub-experience.service` 提供，监听
`127.0.0.1:8082`，Nginx 将 `/experience_api/*` 转发为它的 `/api/*`。
manager 在部署或启动时生成 `/etc/systemd/system/witty-ub-experience.service`，
使用 `/var/witty-ub/witty_ub_diagnostician/.opencode/skills/experience-skill/scripts/.venv`
启动服务，并在完整部署时设置开机启动。`start/stop/restart/status/logs` 同时管理此服务。
部署与启动会检查经 Nginx 转发的 Skill 和 Wiki 列表接口。

配置 OpenCode，然后通过交互菜单启动 Agent：

```bash
npm i -g opencode-ai   # 或参考 [opencode 官方文档](https://opencode.ai/zh/download)
vi ~/.config/opencode/opencode.jsonc   # 参考 [配置参考手册 · OpenCode 配置](../usage/03-configuration-reference.md#opencode-配置)

# 如果 OpenCode 连接大模型需要读取环境变量，先 export 再打开交互菜单
export XXX=value
sudo -E witty-ub manager
# 依次选择“a) 启动 / 停止 Agent 服务（OpenCode）”和“1) 启动 Agent 服务”
```

`sudo -E` 用于将当前 shell 中已 `export` 的环境变量传递给 RPM 管理器及其启动的 OpenCode 进程；是否允许保留环境变量受本机 sudo 策略控制。不需要额外环境变量时，可以直接执行 `sudo witty-ub manager`。

验证：

```bash
curl http://127.0.0.1:8080/                 # 前端页面 200
curl http://127.0.0.1:8080/health_check     # 远端后端经反代 200
curl http://127.0.0.1:8080/agent-api/doc    # OpenCode 经反代 200
```

浏览器访问 `http://<前端IP>:8080`。

### 切换后端地址

前端节点修改后端地址，自动重渲染配置并重启服务：

```bash
sudo witty-ub manager config --backend http://<新后端IP>:9772
sudo witty-ub manager config --show        # 查看当前角色与连接配置
```

OpenCode 如在运行，需重启以加载新地址：

```bash
sudo witty-ub manager
# 进入“a) 启动 / 停止 Agent 服务（OpenCode）”，先停止再启动 Agent 服务
```

---

## 单机部署

前后端在同一台机器时，安装 meta 包一键装入全部子包：

```bash
sudo dnf install -y witty-ub
sudo witty-ub manager deploy
```

完成后访问 `http://<服务器IP>:8080`。

---

## 兼容场景：升级后切换分离部署

从旧版单包升级，或直接安装 meta 包 `witty-ub` 的机器，backend 与 web 子包同机存在，角色自动探测为单机（`all`），`deploy` 会在本机同时部署前后端。若要按分离部署重新部署，用 `WITTY_ROLE_FORCE` 覆盖角色探测，并停用本机不再运行的服务：

```bash
# 后端节点（原单机或已装 meta 包）
sudo systemctl disable --now witty-ub-web                # 停用前端服务
sudo WITTY_ROLE_FORCE=backend witty-ub manager deploy    # 仅初始化 PostgreSQL + 启动 latency

# 前端节点
sudo systemctl disable --now witty-ub-latency            # 停用后端服务（如有）
sudo WITTY_ROLE_FORCE=frontend witty-ub manager deploy --backend http://<后端IP>:9772
```

> `WITTY_ROLE_FORCE` 仅对单次命令生效，后续 `start/stop/restart/status/logs/config` 均需携带同名变量。

若希望恢复角色自动探测，可移除本机不需要的子包（meta 包依赖子包，会随之移除）：

```bash
sudo dnf remove -y witty-ub-web       # 后端节点：保留 witty-ub-backend + witty-ub-manager
sudo dnf remove -y witty-ub-backend   # 前端节点：保留 witty-ub-web + witty-ub-manager
```

---

## PG 连接配置（后端节点）

PG 连接配置位于 `/etc/witty-ub/deploy.conf`（旧安装的 `pg.conf` 自动兼容）。默认值：`host=127.0.0.1 port=5432 db/user=witty-ub`。

密码存放在独立密钥文件 `/etc/witty-ub/pg.passwd`（权限 0600），由 `deploy_pg.sh` 首次部署时交互输入或自动生成随机口令。`deploy.conf` 中的 `PG_PASSWORD` 仅为 `<CHANGE_ME>` 占位符，不存放实际口令。

`diagnosis_config.toml` 只保存非敏感连接参数且权限为 `0600`。systemd 启动后端时由 `/var/witty-ub/latency/deploy/run_backend.sh` 读取密钥并仅注入后端进程环境。

如需修改，例如指向外部 PG，编辑 `deploy.conf` 的 host/port/user/db 后重新执行 `sudo witty-ub manager deploy`；如需轮换密码，删除 `/etc/witty-ub/pg.passwd` 后重新部署即可。

---

## 语义检索（可选）

RPM 包不部署 openGauss 与 RAG Core。需要现象语义检索时，先按 [RAG 与 MCP 部署](../rag-mcp-deployment.md) 部署 openGauss + RAG Core 并配置 embedding，再把连接信息注入后端服务：

```bash
sudo mkdir -p /etc/systemd/system/witty-ub-latency.service.d
sudo tee /etc/systemd/system/witty-ub-latency.service.d/rag.conf >/dev/null <<'EOF'
[Service]
Environment=RAG_CORE_URL=http://127.0.0.1:9990
Environment=RAG_ACCESS_KEY_FILE=/etc/witty-ub/rag-secrets/access-key
Environment=RAG_PHENOMENON_KB_ID=<知识库 ID>
EOF
sudo systemctl daemon-reload && sudo systemctl restart witty-ub-latency
```

`RAG_CORE_URL` 与 `RAG_ACCESS_KEY_FILE` 按实际部署的地址和密钥路径填写。`RAG_PHENOMENON_KB_ID` 由 `python -m latency.access.phenomenon_cli --init-kb` 创建后回填，命令与自检方式见 [容器化部署 · 现象索引初始化](08-container.md#现象索引初始化)。未配置时索引与语义检索保持关闭。

---

## 服务管理

`witty-ub manager` 按本机已安装子包探测角色，只操作本机服务；特殊场景可用 `WITTY_ROLE_FORCE=all|backend|frontend` 覆盖探测（见[兼容场景：升级后切换分离部署](#兼容场景升级后切换分离部署)）：

```bash
sudo witty-ub manager             # 交互式菜单
sudo witty-ub manager deploy      # 完整部署
sudo witty-ub manager deps        # 仅安装/更新依赖
sudo witty-ub manager start       # 启动本机角色的服务
sudo witty-ub manager stop        # 停止
sudo witty-ub manager restart     # 重启
sudo witty-ub manager status      # 查看状态
sudo witty-ub manager logs        # 查看日志
sudo witty-ub manager psql        # 进入 psql（仅后端节点）
```

| 服务 | 落位 | 端口 |
| ------ | ------ | ------ |
| `witty-ub-web` | 前端节点（Nginx） | 8080 |
| `witty-ub-experience` | 前端节点（Skill/Wiki API） | 127.0.0.1:8082 |
| `witty-ub-latency` | 后端节点（FastAPI） | 9772 |
| `postgresql` | 后端节点（数据库） | 5432 |

---

## 验证

```bash
# 后端节点
curl http://localhost:9772/health_check

# 前端节点
curl -I http://localhost:8080
curl http://localhost:8080/health_check   # 经反代访问远端后端
curl 'http://localhost:8080/experience_api/experiences?exp_type=SKILL&page_size=1'
curl 'http://localhost:8080/experience_api/experiences?exp_type=WIKI&page_size=1'
curl http://localhost:8080/case_library/list
curl http://localhost:8080/case_library/categories
```

---

## 升级 / 卸载 / 清理

```bash
sudo dnf update -y witty-ub-backend && sudo witty-ub manager restart   # 后端节点升级
sudo dnf update -y witty-ub-web && sudo witty-ub manager restart      # 前端节点升级
sudo witty-ub manager clean                # 两档清理（PG + 运行数据 / 再加 venv 和日志）
sudo dnf remove -y witty-ub-backend witty-ub-manager    # 后端节点彻底卸载
sudo dnf remove -y witty-ub-web witty-ub-manager        # 前端节点彻底卸载
sudo dnf remove -y witty-ub witty-ub-backend witty-ub-web witty-ub-manager   # 单机彻底卸载
```

> 从旧版单包 `witty-ub` 升级：直接 `sudo dnf update -y witty-ub`，meta 包会拉入三个子包，角色自动探测为单机，已有数据与配置保留。如需切换为分离部署，见[兼容场景：升级后切换分离部署](#兼容场景升级后切换分离部署)。

---

## 故障排查

| 问题 | 排查 |
| ------ | ------ |
| 后端 9772 起不来 | `sudo witty-ub manager logs`；最常见 PG 未就绪/密码不匹配 → `sudo witty-ub manager deploy` |
| 前端 8080 起不来 | `ss -tlnp \| grep 8080` 查端口占用；检查 `/etc/witty-ub/web/nginx.conf` 是否已渲染后端地址 |
| 前端页面接口 502 | 确认后端 9772 可达（`curl http://<后端IP>:9772/health_check`），检查后端防火墙 |
| 仅 Skill/Wiki 管理 502 | 上游是前端本机 8082，与远端 latency 9772 独立。检查 `systemctl status witty-ub-experience`、`journalctl -u witty-ub-experience` 和 `/var/log/witty-ub-web/error.log`；缺少单元时升级管理器后执行 `sudo witty-ub manager start`，缺少 venv 时先执行 `sudo witty-ub manager deps` |
| 案例管理为空或加载失败 | 检查 `/case_library/list` 和 `/case_library/categories` 是否返回 JSON；返回 HTML 表示 Nginx 缺少 `/case_library` 反代。升级模板后执行 `sudo witty-ub manager config --backend http://<后端IP>:9772` 重渲染并重启 Nginx。若 JSON 中 `result` 为空，再检查后端 `/var/witty-ub/case` 数据 |
| psql 连不上 | `systemctl status postgresql`；`stat -c '%a %U:%G' /etc/witty-ub/pg.passwd` 检查密钥权限，再查看后端日志 |
| 重置一切 | `sudo witty-ub manager clean` → `sudo witty-ub manager deploy` |

---

## 后续步骤

- 数据库手动部署 → [05-database.md](05-database.md)
- 宿主机脚本部署 → [02-script-host.md](02-script-host.md)
- 容器脚本部署 → [03-script-container.md](03-script-container.md)

### SELinux 与前端 413 排查

`前端页面未就绪` 只表示首页探测失败，并不能直接认定为 SELinux。
先查看 `journalctl -u witty-ub-web -n 50 --no-pager`、
`/var/log/witty-ub-web/error.log` 和 `ausearch -m AVC -ts recent`。
SELinux 拒绝通常伴随 `Permission denied`，需区分静态文件访问、端口监听和反代连接。

RPM manager 在渲染前端配置后会为 Web 静态文件、配置、日志和 PID 目录设置持久
SELinux 标签，将 TCP 8080 标记为 `http_port_t`，并开启
`httpd_can_network_connect` 以访问本机或远端后端。该布尔值作用于同一 SELinux
域的 Web 服务。Enforcing 保持启用；Web RPM 在 spec 中声明 SELinux 工具依赖，
由 dnf/yum 安装时拉齐。`/usr/sbin/semanage` 文件依赖用于适配不同发行版的软件包名称。
旧版 RPM 缺少工具时可先执行 `sudo dnf install -y /usr/sbin/semanage policycoreutils`
（使用 yum 的系统将 dnf 替换为 yum），再重新部署。缺少 `semanage` 时部署也会直接报出
需要安装 `policycoreutils-python-utils`（旧系统为 `policycoreutils-python`）与 `policycoreutils`。
升级后执行 `sudo witty-ub manager deploy`，会重新渲染配置并重启 Web 服务。

HTTP 413 表示请求体超过限制；本项目默认配置和模板均设为 `client_max_body_size 20G`，
后端上传采用流式转发。旧 RPM 默认配置缺少该设置；RPM 的 `%config(noreplace)`
可能保留旧配置，需要重新部署使模板生效。如果仍然报 413，检查实际加载的配置：
`sudo nginx -T -c /etc/witty-ub/web/nginx.conf`，并检查外层网关的上传限制。
20G 为整个请求体上限，包含 multipart 元数据。

## 故障分类器与自动重训

后端和 Agent 统一读取 `/var/witty-ub/fault_classifier/` 的已发布权重。
后端 RPM 同时安装 `/var/witty-ub/classifier-runtime/` 的初始模型和提取代码，无需安装前端包。
训练依赖、升级保留规则、跨机器共享目录及验证方式见[分类器部署说明](../../deploy/CLASSIFIER_RUNTIME.md)。
