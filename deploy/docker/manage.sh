#!/bin/bash
# Copyright (c) Huawei Technologies Co., Ltd. 2023-2026. All rights reserved.
# witty-ub 部署管理器（交互式菜单）
#
# 直接运行: bash deploy/docker/manage.sh

set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DEPLOY_DIR="$SCRIPT_DIR"
CONF_FILE="${DEPLOY_DIR}/../deploy.conf"
[ -f "$CONF_FILE" ] || CONF_FILE="${DEPLOY_DIR}/../pg.conf" # 兼容旧名

# 保存环境变量传入的值（优先级高于配置文件）。deploy.conf 会覆盖同名 shell 变量，
# 因此必须按清单快照并回填，否则 `WITTY_BACKEND_URL=… bash manage.sh install-frontend`
# 这类命令中的值会被配置文件里的空值/默认值悄悄吃掉。
# 说明：不使用关联数组（bash 3.2 / macOS 自带 bash 不支持），改用 "KEY=VALUE" 行列表。
CONFIG_KEYS=(
    WITTY_HOST_PORT WITTY_EXTRA_MOUNTS WITTY_IMAGE WITTY_LOG_LEVEL WITTY_CONTAINER_NAME
    WITTY_BACKEND_URL WITTY_BACKEND_HOST_PORT WITTY_FRONTEND_HOST_PORT WITTY_NETWORK
    WITTY_NETWORK_MODE WITTY_SSL_VERIFY WITTY_SECCOMP WITTY_TZ
    WITTY_NETWORK_MODE_PG WITTY_NETWORK_MODE_APP WITTY_NETWORK_MODE_BACKEND
    WITTY_NETWORK_MODE_FRONTEND WITTY_NETWORK_SELFCHECK WITTY_NETWORK_FALLBACK
    PG_HOST PG_PORT PG_DATABASE PG_USER PG_PASSWORD PG_SECRET_FILE
    PG_HOST_IN_CONTAINER PG_PORT_IN_CONTAINER PG_CONTAINER_NAME PG_NETWORK PG_VOLUME
    OPENCODE_CONFIG_DIR OPENCODE_DATA_VOLUME
    WITTY_RAG_MCP_URL WITTY_RAG_NETWORK RAG_CONFIG_FILE RAG_DB_SECRET_FILE RAG_DB_PASSWORD
    RAG_ACCESS_KEY_SECRET_FILE
    RAG_MODEL_API_KEY_SECRET_FILE RAG_MODEL_API_KEY
    RAG_EMBEDDING_MODEL_NAME RAG_EMBEDDING_MODEL_PROVIDER RAG_EMBEDDING_ENDPOINT
    RAG_EMBEDDING_API_KEY RAG_EMBEDDING_DIMENSION RAG_RERANK_ENABLED
    RAG_RERANK_MODEL_NAME RAG_RERANK_MODEL_PROVIDER RAG_RERANK_ENDPOINT
    WITTY_RAG_MCP_IMAGE WITTY_RAG_MCP_BUILD WITTY_RAG_MCP_URL WITTY_RAG_NETWORK
    RAG_CORE_URL RAG_ACCESS_KEY_FILE RAG_PHENOMENON_KB_ID PHENOMENON_INDEX_ENABLED PHENOMENON_SEARCH_ENABLED
    OPENGAUSS_RAG_IMAGE OPENGAUSS_RAG_IMAGE_NO_LSE OPENGAUSS_RAG_IMAGE_X86_AVX2
    WITTY_RAG_CORE_IMAGE
)
ENV_OVERRIDES=""
for _key in "${CONFIG_KEYS[@]}"; do
    [ -n "${!_key:-}" ] || continue
    ENV_OVERRIDES="${ENV_OVERRIDES}${_key}=${!_key}"$'\n'
done
unset _key

# 把快照回填到当前 shell 并导出给子脚本（deploy_witty.sh / deploy_pg.sh）
restore_env_overrides() {
    local _line _k _v
    while IFS= read -r _line; do
        [ -n "$_line" ] || continue
        _k="${_line%%=*}"
        _v="${_line#*=}"
        printf -v "$_k" '%s' "$_v"
        export "${_k?}"
    done <<EOF
${ENV_OVERRIDES}
EOF
}

# ---------- 全局选项：-y / --yes 跳过确认（卸载类命令在非交互环境下必需） ----------
ASSUME_YES=0
_cli_args=()
for _arg in "$@"; do
    case "$_arg" in
    -y | --yes) ASSUME_YES=1 ;;
    *) _cli_args+=("$_arg") ;;
    esac
done
unset _arg
if [ ${#_cli_args[@]} -gt 0 ]; then
    set -- "${_cli_args[@]}"
else
    set --
fi
unset _cli_args

# ---------- 加载配置 ----------
if [ -f "$CONF_FILE" ]; then
    # --help/help 时不打印配置加载日志，保持帮助输出干净
    case "${1:-}" in
    -h | --help | help) ;;
    *) echo "[INFO]  Loading config from ${CONF_FILE}" ;;
    esac
    # shellcheck disable=SC1090
    source "$CONF_FILE"
fi

# 环境变量优先级高于配置文件（导出给 deploy_witty.sh / deploy_pg.sh 子进程）
restore_env_overrides
unset ENV_OVERRIDES CONFIG_KEYS

# ---------- 容器名/卷名派生（必须在配置加载后计算，否则 deploy.conf 的自定义名会失效） ----------
PG_CONTAINER="${PG_CONTAINER_NAME:-postgres}"
WITTY_CONTAINER="${WITTY_CONTAINER_NAME:-witty-ub}"
# 分离部署角色容器（deploy_witty.sh --role backend/frontend）
WITTY_BACKEND_CONTAINER="${WITTY_CONTAINER_NAME:-witty-ub}-backend"
WITTY_FRONTEND_CONTAINER="${WITTY_CONTAINER_NAME:-witty-ub}-frontend"
PG_VOLUME="${PG_VOLUME:-pg15-data}"
OPENCODE_DATA_VOLUME="${OPENCODE_DATA_VOLUME:-witty-ub-opencode-data}"
RAG_DB_CONTAINER="${OPENGAUSS_RAG_CONTAINER:-opengauss-rag}"
RAG_CORE_CONTAINER="${WITTY_RAG_CORE_CONTAINER:-witty-rag-core}"
RAG_DB_VOLUME="${OPENGAUSS_RAG_VOLUME:-opengauss-rag-data}"

# ---------- 工具函数 ----------
log_info() { echo "[INFO]  $*"; }
log_ok() { echo "[OK]    $*"; }
log_warn() { echo "[WARN]  $*"; }
log_error() { echo "[ERROR] $*"; }

sep() { echo "----------------------------------------"; }

check_docker() {
    if ! command -v docker &>/dev/null; then
        log_error "Docker not found. Please install Docker first."
        return 1
    fi
    if ! docker info &>/dev/null; then
        local _err _user
        _err="$(docker info 2>&1 || true)"
        _user="$(id -un 2>/dev/null || echo '<user>')"
        if printf '%s' "$_err" | grep -qiE 'permission denied|docker\.sock'; then
            log_error "Cannot access the Docker daemon socket (permission denied)."
            log_error "Current user '${_user}' is probably not in the 'docker' group."
            log_error "  sudo usermod -aG docker ${_user} && newgrp docker   # or re-login"
        else
            log_error "Docker daemon is not running."
            log_error "  sudo systemctl start docker"
        fi
        return 1
    fi
    return 0
}

container_exists() {
    docker ps -a --format '{{.Names}}' 2>/dev/null | grep -qx "$1"
}

container_running() {
    docker ps --format '{{.Names}}' 2>/dev/null | grep -qx "$1"
}

container_health() {
    local status
    status="$(docker inspect --format='{{if .State.Health}}{{.State.Health.Status}}{{end}}' "$1" 2>/dev/null)"
    # 没有 HEALTHCHECK 的镜像（openGauss / rag-core）以运行状态代替
    [ -n "$status" ] || status="running"
    printf '%s' "$status"
}

volume_exists() {
    docker volume ls --format '{{.Name}}' 2>/dev/null | grep -qx "$1"
}

# 容器网络模式（bridge / host / ...）
container_network_mode() {
    docker inspect --format '{{.HostConfig.NetworkMode}}' "$1" 2>/dev/null || echo ""
}

# 容器对外端口：bridge 取 docker port 实际映射；host 无映射，用容器内监听端口
container_access_port() {
    local name="$1" inport="$2"
    if [ "$(container_network_mode "$name")" = "host" ]; then
        echo "$inport"
    else
        docker port "$name" 2>/dev/null | grep "$inport" | sed 's/.*://' | head -1 || true
    fi
}

# 状态展示用端口串：host 模式标注 "host net (:端口)"，bridge 取第一条映射
container_ports() {
    local name="$1"
    if [ "$(container_network_mode "$name")" = "host" ]; then
        case "$name" in
        "$WITTY_BACKEND_CONTAINER") echo "host net (:9772)" ;;
        "$WITTY_FRONTEND_CONTAINER" | "$WITTY_CONTAINER") echo "host net (:8080)" ;;
        *) echo "host net (:${PG_PORT_RPM:-5432})" ;;
        esac
    else
        docker port "$name" 2>/dev/null | head -1 || true
    fi
}

get_container_image() {
    docker inspect --format='{{.Config.Image}}' "$1" 2>/dev/null || echo ""
}

remove_image_if_unused() {
    local image="$1"
    if [ -z "$image" ]; then
        return
    fi
    # 检查该镜像是否还被其他容器使用
    local used_by
    used_by=$(docker ps -a --format '{{.Image}}' 2>/dev/null | grep -Fx "$image" || true)
    if [ -z "$used_by" ]; then
        log_info "Removing image: $image"
        docker rmi "$image" 2>/dev/null || true
        log_ok "Removed image: $image"
    else
        log_warn "Image $image is still used by other containers; skipping removal"
    fi
}

confirm() {
    local msg="$1"
    if [ "${ASSUME_YES:-0}" = "1" ]; then
        log_info "${msg} (auto-confirmed by --yes)"
        return 0
    fi
    echo ""
    ask "${msg} (y/N): " choice
    case "$choice" in
    [yY][eE][sS] | [yY]) return 0 ;;
    *) return 1 ;;
    esac
}

# 交互输入：无 TTY（CI / ssh 非交互 / 管道）时 read 会失败，配合 set -e 会直接终止
# 脚本；这里统一吞掉失败，让"回车取默认值"的语义在脚本里也成立。
ask() {
    local prompt="$1" var="$2"
    # shellcheck disable=SC2162,SC2229
    read -r -p "$prompt" "$var" || true
}

# 提示当前处于非交互输入模式（所有提示取默认值 / 环境变量 / deploy.conf）
noninteractive_hint() {
    if [ ! -t 0 ]; then
        log_info "Non-interactive input: all prompts use their defaults (override with env vars or deploy.conf)"
    fi
}

# 容器运行时选项（网络模式 / SSL 校验 / seccomp）；回车取 deploy.conf 中的当前值。
# 参数: $1 = 起始编号（跟随调用处的提示序号）
ask_container_runtime_options() {
    local idx="${1:-1}"
    local default_mode default_ssl default_seccomp input

    default_mode="${WITTY_NETWORK_MODE:-bridge}"
    default_ssl="${WITTY_SSL_VERIFY:-true}"
    default_seccomp="${WITTY_SECCOMP:-default}"

    echo ""
    echo "  [${idx}] Network mode       [${default_mode}]"
    echo "      bridge = Docker network ${WITTY_NETWORK:-${PG_NETWORK:-witty-ub-network}} / host = share the host network"
    echo "      Use 'host' when the Docker network is untrusted (per-container WITTY_NETWORK_MODE_* keys override this)"
    ask "                           [${default_mode}]: " input
    WITTY_NETWORK_MODE="${input:-${default_mode}}"

    idx=$((idx + 1))
    echo ""
    echo "  [${idx}] SSL verification   [${default_ssl}]"
    echo "      true = verify OpenCode/LLM HTTPS certificates / false = disable verification"
    ask "                           [${default_ssl}]: " input
    WITTY_SSL_VERIFY="${input:-${default_ssl}}"

    idx=$((idx + 1))
    echo ""
    echo "  [${idx}] seccomp policy     [${default_seccomp}]"
    echo "      default = Docker default filter / unconfined = disable (old Docker/libseccomp)"
    ask "                           [${default_seccomp}]: " input
    WITTY_SECCOMP="${input:-${default_seccomp}}"

    export WITTY_NETWORK_MODE WITTY_SSL_VERIFY WITTY_SECCOMP
}

# ============================================================
# 安装
# ============================================================
do_install_all() {
    sep
    echo "One-shot install: PostgreSQL + openGauss + RAG Core + witty-ub"
    sep
    check_docker || return 1
    echo ""
    echo "┌─────────────────────────────────────────────────────┐"
    echo "│    Container runtime options (PG + witty-ub)        │"
    echo "│    Press Enter to use the default shown in [ ]      │"
    echo "└─────────────────────────────────────────────────────┘"
    noninteractive_hint
    # [1]-[3] 网络模式 / SSL / seccomp（全局默认值，PG 与应用容器默认继承，容器级键非空时优先）
    ask_container_runtime_options 1
    echo ""
    if ! bash "${DEPLOY_DIR}/../deploy_pg.sh" --docker; then
        log_error "PostgreSQL deployment failed; aborting the one-shot install (witty-ub will not be deployed)"
        return 1
    fi
    echo ""
    if ! do_install_rag; then
        log_error "RAG deployment failed; aborting the one-shot install"
        return 1
    fi
    echo ""
    if ! bash "${DEPLOY_DIR}/deploy_witty.sh"; then
        log_error "witty-ub deployment failed; check the log above and retry"
        return 1
    fi
    sep
    log_ok "One-shot install completed!"
    show_status
}

configure_rag_inputs() {
    local default_config="${RAG_CONFIG_FILE:-${DEPLOY_DIR}/../rag-core.toml}"
    local default_secret="${RAG_DB_SECRET_FILE:-/etc/witty-ub/rag-opengauss.passwd}"
    local rag_password="${RAG_DB_PASSWORD:-}"
    local secret_dir secret_tmp generated=""

    noninteractive_hint
    ask "  RAG config file [${default_config}]: " input_config
    RAG_CONFIG_FILE="${input_config:-${default_config}}"
    RAG_DB_SECRET_FILE="$default_secret"

    if [ ! -f "$RAG_CONFIG_FILE" ]; then
        log_error "RAG config file does not exist: $RAG_CONFIG_FILE"
        return 1
    fi

    # openGauss 口令：未提供时自动生成，部署者无需手工准备（满足 8 位 + 三类字符）。
    if [ ! -s "$RAG_DB_SECRET_FILE" ] && [ -z "$rag_password" ]; then
        rag_password="Og$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 12)9#$(head -c 16 /dev/urandom | base64 | tr -dc 'a-z' | head -c 4)"
        generated="yes"
    fi
    if [ ! -s "$RAG_DB_SECRET_FILE" ]; then
        [ ${#rag_password} -ge 8 ] || {
            log_error "The openGauss password must contain at least 8 characters"
            return 1
        }
        secret_dir="$(dirname "$RAG_DB_SECRET_FILE")"
        secret_tmp="$(mktemp)"
        chmod 0600 "$secret_tmp"
        printf '%s' "$rag_password" >"$secret_tmp"
        if mkdir -p "$secret_dir" 2>/dev/null && install -m 600 "$secret_tmp" "$RAG_DB_SECRET_FILE" 2>/dev/null; then
            :
        elif command -v sudo >/dev/null 2>&1 &&
            sudo install -d -m 700 "$secret_dir" &&
            sudo install -m 600 "$secret_tmp" "$RAG_DB_SECRET_FILE"; then
            :
        else
            rm -f "$secret_tmp"
            log_error "Cannot create password file: $RAG_DB_SECRET_FILE"
            return 1
        fi
        rm -f "$secret_tmp"
        unset rag_password RAG_DB_PASSWORD
        if [ -n "$generated" ]; then
            log_ok "已自动生成 openGauss 口令: $RAG_DB_SECRET_FILE"
        else
            log_ok "Created protected openGauss password file: $RAG_DB_SECRET_FILE"
        fi
    fi
    chmod 0600 "$RAG_DB_SECRET_FILE" 2>/dev/null || true

    # 模型 API Key 可选：本地 OpenAI 兼容服务可能无鉴权，或使用非标准短口令。
    RAG_MODEL_API_KEY_SECRET_FILE="${RAG_MODEL_API_KEY_SECRET_FILE:-/etc/witty-ub/rag-secrets/model-api-key}"
    if [ ! -s "$RAG_MODEL_API_KEY_SECRET_FILE" ] && [ -n "${RAG_MODEL_API_KEY:-}${RAG_EMBEDDING_API_KEY:-}" ]; then
        local key_value="${RAG_EMBEDDING_API_KEY:-${RAG_MODEL_API_KEY}}"
        secret_dir="$(dirname "$RAG_MODEL_API_KEY_SECRET_FILE")"
        secret_tmp="$(mktemp)"
        chmod 0600 "$secret_tmp"
        printf '%s' "$key_value" >"$secret_tmp"
        if mkdir -p "$secret_dir" 2>/dev/null && install -m 600 "$secret_tmp" "$RAG_MODEL_API_KEY_SECRET_FILE" 2>/dev/null; then
            :
        elif command -v sudo >/dev/null 2>&1 &&
            sudo install -d -m 700 "$secret_dir" &&
            sudo install -m 600 "$secret_tmp" "$RAG_MODEL_API_KEY_SECRET_FILE"; then
            :
        else
            log_warn "无法写入模型 API Key 文件，将仅在本次部署中通过环境变量传递"
        fi
        rm -f "$secret_tmp"
        unset key_value RAG_MODEL_API_KEY
        log_ok "模型 API Key 已保存到 $RAG_MODEL_API_KEY_SECRET_FILE"
    elif [ ! -s "$RAG_MODEL_API_KEY_SECRET_FILE" ]; then
        log_warn "未提供模型 API Key，将按无鉴权 embedding 端点连接"
    fi
    chmod 0600 "$RAG_MODEL_API_KEY_SECRET_FILE" 2>/dev/null || true

    # 端点与模型：默认硅基流动，可用环境变量指向任意 OpenAI 兼容 /v1/embeddings。
    RAG_EMBEDDING_MODEL_NAME="${RAG_EMBEDDING_MODEL_NAME:-BAAI/bge-m3}"
    RAG_EMBEDDING_ENDPOINT="${RAG_EMBEDDING_ENDPOINT:-https://api.siliconflow.cn/v1/embeddings}"
    RAG_EMBEDDING_DIMENSION="${RAG_EMBEDDING_DIMENSION:-1024}"
    RAG_RERANK_ENABLED="${RAG_RERANK_ENABLED:-0}"
    log_info "Embedding: ${RAG_EMBEDDING_MODEL_NAME} @ ${RAG_EMBEDDING_ENDPOINT} (${RAG_EMBEDDING_DIMENSION}d)"
    log_info "Rerank:    $([ "$RAG_RERANK_ENABLED" = "1" ] && echo enabled || echo "disabled (default)")"

    export RAG_CONFIG_FILE RAG_DB_SECRET_FILE RAG_MODEL_API_KEY_SECRET_FILE
    export RAG_EMBEDDING_MODEL_NAME RAG_EMBEDDING_ENDPOINT RAG_EMBEDDING_DIMENSION RAG_RERANK_ENABLED
}

do_install_rag() {
    sep
    echo "Install: openGauss + RAG Core"
    sep
    check_docker || return 1
    configure_rag_inputs || return 1
    bash "${DEPLOY_DIR}/deploy_rag.sh"
}

do_install_pg() {
    sep
    echo "Install: PostgreSQL"
    sep
    echo ""
    echo "Select install method:"
    echo "  1) Docker container (recommended)"
    echo "  2) RPM package (requires sudo)"
    echo ""
    ask "Select [1-2, default 1]: " choice
    choice="${choice:-1}"
    case "$choice" in
    1)
        check_docker || return 1
        bash "${DEPLOY_DIR}/../deploy_pg.sh" --docker
        ;;
    2) sudo bash "${DEPLOY_DIR}/../deploy_pg.sh" --rpm ;;
    *) log_error "Invalid option" ;;
    esac
}

do_install_witty() {
    sep
    echo "Install: witty-ub"
    sep
    check_docker || return 1

    # ---------- 交互式配置 ----------
    echo ""
    echo "┌─────────────────────────────────────────────────────┐"
    echo "│    witty-ub deployment parameters                   │"
    echo "│    Press Enter to use the default shown in [ ]      │"
    echo "└─────────────────────────────────────────────────────┘"
    echo ""

    default_port="${WITTY_HOST_PORT:-32412}"
    noninteractive_hint
    ask "  [1] Host port          [${default_port}]: " input_port
    WITTY_HOST_PORT="${input_port:-${default_port}}"

    default_mounts="${WITTY_EXTRA_MOUNTS:-}"
    echo ""
    echo "  [2] Extra directory mounts (container access to host logs/data)"
    echo "      Format: host_path:container_path[:ro|rw], space-separated"
    echo "      ro=read-only (recommended), rw=read-write, empty=skip"
    if [ -n "${default_mounts}" ]; then
        ask "                         [${default_mounts}]: " input_mounts
    else
        ask "                         [skip if empty]: " input_mounts
    fi
    WITTY_EXTRA_MOUNTS="${input_mounts:-${default_mounts}}"

    default_image="${WITTY_IMAGE:-}"
    echo ""
    if [ -n "${default_image}" ]; then
        ask "  [3] Image            [${default_image}]: " input_image
    else
        ask "  [3] Image            [auto-select if empty]: " input_image
    fi
    WITTY_IMAGE="${input_image:-${default_image}}"

    # [4]-[6] 网络模式 / SSL 校验 / seccomp
    ask_container_runtime_options 4

    # ---------- 配置汇总 ----------
    echo ""
    echo "┌─────────────────────────────────────────────────────┐"
    echo "│    Configuration summary                            │"
    echo "├─────────────────────────────────────────────────────┤"
    printf "│  %-19s %-30s │\n" "Host port" "${WITTY_HOST_PORT}"
    printf "│  %-19s %-30s │\n" "Image" "${WITTY_IMAGE:-auto}"
    printf "│  %-19s %-30s │\n" "Network mode" "${WITTY_NETWORK_MODE}"
    printf "│  %-19s %-30s │\n" "SSL verify" "${WITTY_SSL_VERIFY}"
    printf "│  %-19s %-30s │\n" "seccomp" "${WITTY_SECCOMP}"
    printf "│  %-19s %-30s │\n" "Timezone" "${WITTY_TZ:-Asia/Shanghai}"
    if [ -n "${WITTY_EXTRA_MOUNTS}" ]; then
        first=1
        for m in ${WITTY_EXTRA_MOUNTS}; do
            if [ "$first" -eq 1 ]; then
                printf "│  %-19s %-30s │\n" "Extra mounts" "${m}"
                first=0
            else
                printf "│  %-19s %-30s │\n" "" "${m}"
            fi
        done
    else
        printf "│  %-19s %-30s │\n" "Extra mounts" "none"
    fi
    echo "└─────────────────────────────────────────────────────┘"
    echo ""

    # ---------- 检测 PostgreSQL ----------
    PG_DETECTED="unknown"
    PG_DETAIL=""
    if container_running "$PG_CONTAINER"; then
        PG_DETECTED="container"
        PG_DETAIL="docker container (${PG_CONTAINER})"
        log_ok "Detected PostgreSQL: ${PG_DETAIL}"
    fi
    if [ "$PG_DETECTED" = "unknown" ] && command -v systemctl &>/dev/null; then
        PG_RPM=$(systemctl list-units --type=service --state=running 2>/dev/null | grep -o 'postgresql[^ ]*' | head -1 || true)
        if [ -n "$PG_RPM" ]; then
            PG_DETECTED="rpm"
            PG_PORT_DETECTED=$(ss -tlnp 2>/dev/null | grep 'postgres' | head -1 | awk '{print $4}' | rev | cut -d: -f1 | rev)
            PG_DETAIL="host service (${PG_RPM}, port ${PG_PORT_DETECTED:-${PG_PORT_RPM:-5432}})"
            log_ok "Detected PostgreSQL: ${PG_DETAIL}"
        fi
    fi

    if [ "$PG_DETECTED" = "unknown" ]; then
        log_warn "No running PostgreSQL detected"
        log_warn "witty-ub may fail to connect to the database after start"
        if ! confirm "Continue?"; then
            return 0
        fi
    fi

    # ---------- 导出环境变量并调用部署脚本 ----------
    export WITTY_HOST_PORT WITTY_EXTRA_MOUNTS WITTY_IMAGE
    bash "${DEPLOY_DIR}/deploy_witty.sh"
}

# ============================================================
# 分离部署（前后端分角色）
# ============================================================
do_install_witty_role() {
    local role="$1"
    sep
    echo "Install: witty-ub ${role} (split frontend/backend deployment)"
    sep
    check_docker || return 1

    echo ""
    echo "┌─────────────────────────────────────────────────────┐"
    echo "│    witty-ub ${role} deployment parameters           │"
    echo "│    Press Enter to use the default shown in [ ]      │"
    echo "└─────────────────────────────────────────────────────┘"
    echo ""

    local default_port input_port input_image input_backend_url
    if [ "$role" = "backend" ]; then
        default_port="${WITTY_BACKEND_HOST_PORT:-9772}"
        noninteractive_hint
        ask "  [1] Host port          [${default_port}]: " input_port
        WITTY_BACKEND_HOST_PORT="${input_port:-${default_port}}"

        echo ""
        ask "  [2] Image            [${WITTY_IMAGE:-auto-select witty-ub:backend if empty}]: " input_image
        WITTY_IMAGE="${input_image:-${WITTY_IMAGE:-}}"

        # [3]-[5] 网络模式 / SSL 校验 / seccomp
        ask_container_runtime_options 3

        export WITTY_BACKEND_HOST_PORT WITTY_IMAGE
    else
        default_port="${WITTY_FRONTEND_HOST_PORT:-32413}"
        noninteractive_hint
        ask "  [1] Host port          [${default_port}]: " input_port
        WITTY_FRONTEND_HOST_PORT="${input_port:-${default_port}}"

        echo ""
        echo "  [2] Backend URL (frontend nginx upstream)"
        echo "      Same-machine split default: http://witty-ub-backend:9772"
        echo "      Cross-machine: http://<backend-ip>:9772"
        ask "  [2] Backend URL         [${WITTY_BACKEND_URL:-default}]: " input_backend_url
        WITTY_BACKEND_URL="${input_backend_url:-${WITTY_BACKEND_URL:-}}"

        echo ""
        ask "  [3] Image            [${WITTY_IMAGE:-auto-select witty-ub:frontend if empty}]: " input_image
        WITTY_IMAGE="${input_image:-${WITTY_IMAGE:-}}"

        # [4]-[6] 网络模式 / SSL 校验 / seccomp
        ask_container_runtime_options 4

        export WITTY_FRONTEND_HOST_PORT WITTY_BACKEND_URL WITTY_IMAGE
    fi

    bash "${DEPLOY_DIR}/deploy_witty.sh" --role "${role}"
}

# ============================================================
# 卸载
# ============================================================
do_uninstall_all() {
    sep
    echo "Uninstall everything: remove all containers and data"
    sep
    check_docker || return 1
    echo ""

    echo "Select uninstall scope:"
    echo "  1) Containers + volumes (recommended)"
    echo "  2) Containers + volumes + images"
    echo ""
    ask "Select [1-2, default 1]: " scope
    scope="${scope:-1}"

    echo ""
    log_warn "About to delete:"
    echo "  - Containers: ${WITTY_CONTAINER}, ${WITTY_BACKEND_CONTAINER} (split), ${WITTY_FRONTEND_CONTAINER} (split), ${RAG_CORE_CONTAINER}, ${RAG_DB_CONTAINER}, ${PG_CONTAINER}"
    echo "  - Volumes: witty-ub-data, witty-ub-case, witty-ub-logs, witty-ub-uploads, witty-ub-report-logs, witty-ub-results, witty-ub-reports, witty-ub-builtin-reports, witty-ub-experience-data, witty-ub-classifier-models, ${OPENCODE_DATA_VOLUME}, ${RAG_DB_VOLUME}, ${PG_VOLUME}"
    if [ "$scope" = "2" ]; then
        echo "  - Images: images used by the containers above"
    fi
    echo ""
    if ! confirm "Delete everything? This cannot be undone!"; then
        log_info "Cancelled"
        return 0
    fi

    # 先记录每个容器使用的镜像（删容器后就查不到了）。
    # 用并列数组保存 容器名/镜像名，避免关联数组（bash 3.2 不支持）。
    local -a _doomed_names=() _doomed_images=()
    local _idx
    for c in "$WITTY_CONTAINER" "$WITTY_BACKEND_CONTAINER" "$WITTY_FRONTEND_CONTAINER" "$RAG_CORE_CONTAINER" "$RAG_DB_CONTAINER" "$PG_CONTAINER"; do
        if container_exists "$c"; then
            _doomed_names+=("$c")
            _doomed_images+=("$(get_container_image "$c")")
        fi
    done

    # 先停 witty（含分离角色容器）再停 pg（优雅关闭）
    for c in "$WITTY_CONTAINER" "$WITTY_BACKEND_CONTAINER" "$WITTY_FRONTEND_CONTAINER" "$RAG_CORE_CONTAINER" "$RAG_DB_CONTAINER" "$PG_CONTAINER"; do
        if container_exists "$c"; then
            log_info "Removing container: $c"
            docker rm -f "$c" &>/dev/null
            log_ok "Removed: $c"
        fi
    done

    # 删除所有数据卷
    for v in witty-ub-data witty-ub-case witty-ub-logs witty-ub-uploads witty-ub-report-logs witty-ub-results witty-ub-reports witty-ub-builtin-reports witty-ub-experience-data witty-ub-classifier-models "$OPENCODE_DATA_VOLUME" "$RAG_DB_VOLUME" "$PG_VOLUME"; do
        if volume_exists "$v"; then
            log_info "Removing volume: $v"
            docker volume rm "$v" &>/dev/null
            log_ok "Removed: $v"
        fi
    done

    # 删除镜像（如果选了选项 2）
    if [ "$scope" = "2" ]; then
        for _idx in "${!_doomed_names[@]}"; do
            if [ -n "${_doomed_images[$_idx]}" ]; then
                remove_image_if_unused "${_doomed_images[$_idx]}"
            fi
        done
    fi

    sep
    log_ok "Uninstall completed"
}

do_uninstall_witty() {
    sep
    echo "Uninstall: witty-ub containers (including split role containers)"
    sep
    check_docker || return 1

    # 收集实际存在的 witty-ub* 容器
    local targets=()
    local c
    for c in "$WITTY_CONTAINER" "$WITTY_BACKEND_CONTAINER" "$WITTY_FRONTEND_CONTAINER"; do
        container_exists "$c" && targets+=("$c")
    done
    if [ ${#targets[@]} -eq 0 ]; then
        log_warn "No witty-ub containers found (${WITTY_CONTAINER} / ${WITTY_BACKEND_CONTAINER} / ${WITTY_FRONTEND_CONTAINER})"
        return 0
    fi

    echo ""
    echo "Found the following witty-ub containers:"
    local idx=1
    for c in "${targets[@]}"; do
        echo "  ${idx}) $c"
        idx=$((idx + 1))
    done
    echo ""
    echo "Select uninstall scope:"
    echo "  a) Remove all (keep volumes)"
    echo "  or a number to remove a single container"
    echo ""
    ask "Select [a or 1-${#targets[@]}, default a]: " pick
    pick="${pick:-a}"

    local to_remove=()
    if [ "$pick" = "a" ]; then
        to_remove=("${targets[@]}")
    elif [[ "$pick" =~ ^[0-9]+$ ]] && [ "$pick" -ge 1 ] && [ "$pick" -le ${#targets[@]} ]; then
        to_remove=("${targets[$((pick - 1))]}")
    else
        log_error "Invalid option"
        return 1
    fi

    echo ""
    echo "Select what to remove:"
    echo "  1) Containers only (keep volumes and images)"
    echo "  2) Containers + images (keep volumes)"
    echo ""
    ask "Select [1-2, default 1]: " scope
    scope="${scope:-1}"

    local img
    for c in "${to_remove[@]}"; do
        img=""
        if [ "$scope" = "2" ]; then
            img=$(get_container_image "$c")
        fi
        log_info "Removing container: $c"
        docker rm -f "$c"
        log_ok "$c removed (volumes kept)"
        if [ "$scope" = "2" ] && [ -n "$img" ]; then
            remove_image_if_unused "$img"
        fi
    done
}

do_uninstall_pg() {
    sep
    echo "Uninstall: PostgreSQL container"
    sep
    check_docker || return 1

    if ! container_exists "$PG_CONTAINER"; then
        log_warn "Container ${PG_CONTAINER} does not exist"
        return 0
    fi

    # 先记录使用的镜像
    local pg_image
    pg_image=$(get_container_image "$PG_CONTAINER")

    echo ""
    echo "Select:"
    echo "  1) Containers only (keep volumes and images)"
    echo "  2) Containers + volumes (keep images)"
    echo "  3) Containers + volumes + images (remove everything)"
    echo ""
    ask "Select [1-3, default 1]: " choice
    choice="${choice:-1}"

    case "$choice" in
    1)
        log_info "Removing container: ${PG_CONTAINER}"
        docker rm -f "$PG_CONTAINER"
        log_ok "PostgreSQL container removed (volume and image kept)"
        ;;
    2)
        if confirm "Delete the PostgreSQL container and its volume?"; then
            log_info "Removing container: ${PG_CONTAINER}"
            docker rm -f "$PG_CONTAINER" &>/dev/null
            if volume_exists "$PG_VOLUME"; then
                log_info "Removing volume: ${PG_VOLUME}"
                docker volume rm "$PG_VOLUME"
            fi
            log_ok "PostgreSQL container and volume removed (image kept)"
        fi
        ;;
    3)
        if confirm "Delete the PostgreSQL container, volume and image? This cannot be undone!"; then
            log_info "Removing container: ${PG_CONTAINER}"
            docker rm -f "$PG_CONTAINER" &>/dev/null
            if volume_exists "$PG_VOLUME"; then
                log_info "Removing volume: ${PG_VOLUME}"
                docker volume rm "$PG_VOLUME"
            fi
            if [ -n "$pg_image" ]; then
                remove_image_if_unused "$pg_image"
            fi
            log_ok "PostgreSQL container, volume and image removed"
        fi
        ;;
    *)
        log_error "Invalid option"
        ;;
    esac
}

# ============================================================
# 启停/重启/状态/日志
# ============================================================
do_start() {
    check_docker || return 1
    local -a start_targets=("$PG_CONTAINER" "$RAG_DB_CONTAINER" "$RAG_CORE_CONTAINER" "$WITTY_CONTAINER" "$WITTY_BACKEND_CONTAINER" "$WITTY_FRONTEND_CONTAINER")
    local c
    for c in "${start_targets[@]}"; do
        if container_exists "$c"; then
            if container_running "$c"; then
                log_ok "$c is already running"
            else
                log_info "Starting: $c"
                docker start "$c" &>/dev/null
                log_ok "Started: $c"
            fi
        elif [ "$c" = "$PG_CONTAINER" ] || [ "$c" = "$WITTY_CONTAINER" ]; then
            log_warn "$c container does not exist, install it first"
        fi
    done
}

do_stop() {
    check_docker || return 1
    local -a stop_targets=("$WITTY_CONTAINER" "$WITTY_BACKEND_CONTAINER" "$WITTY_FRONTEND_CONTAINER" "$RAG_CORE_CONTAINER" "$RAG_DB_CONTAINER")
    local c
    for c in "${stop_targets[@]}"; do
        if container_running "$c"; then
            log_info "Stopping: $c"
            docker stop "$c" &>/dev/null
            log_ok "Stopped: $c"
        elif container_exists "$c"; then
            log_info "$c is stopped"
        fi
    done
    if container_running "$PG_CONTAINER"; then
        log_info "Stopping: $PG_CONTAINER"
        docker stop "$PG_CONTAINER" &>/dev/null
        log_ok "Stopped: $PG_CONTAINER"
    elif container_exists "$PG_CONTAINER"; then
        log_info "$PG_CONTAINER is stopped"
    fi
}

do_restart() {
    check_docker || return 1
    local -a restart_targets=("$PG_CONTAINER" "$RAG_DB_CONTAINER" "$RAG_CORE_CONTAINER" "$WITTY_CONTAINER" "$WITTY_BACKEND_CONTAINER" "$WITTY_FRONTEND_CONTAINER")
    local c
    for c in "${restart_targets[@]}"; do
        if container_exists "$c"; then
            log_info "Restarting: $c"
            docker restart "$c" &>/dev/null
            log_ok "Restarted: $c"
        elif [ "$c" = "$PG_CONTAINER" ] || [ "$c" = "$WITTY_CONTAINER" ]; then
            log_warn "$c container does not exist"
        fi
    done
}

# 从运行时配置读取 embedding 设置（容器内重写过数据库段，模型段仍然有效）。
# 运行时配置是实际生效值（deploy.conf 只是期望值），优先读取它。
_read_rag_embedding_settings() {
    local cfg="/opt/witty-rag/config/config.toml"
    [ -r "$cfg" ] || { RAG_RERANK_ENABLED="${RAG_RERANK_ENABLED:-0}"; return 0; }
    RAG_EMBEDDING_ENDPOINT="$(awk '/^\[embedding_model]/{f=1;next} /^\[/{f=0} f&&/^\s*end_point/{gsub(/^[^=]*= *"?|"? *$/,"");print}' "$cfg")"
    RAG_EMBEDDING_MODEL_NAME="$(awk '/^\[embedding_model]/{f=1;next} /^\[/{f=0} f&&/^\s*model_name/{gsub(/^[^=]*= *"?|"? *$/,"");print}' "$cfg")"
    RAG_RERANK_ENABLED="$(awk '/^\[rerank_model]/{f=1;next} /^\[/{f=0} f&&/^\s*online_status/{gsub(/^[^=]*= *"?|"? *$/,"");print}' "$cfg" | sed 's/^online$/1/;s/^offline$/0/')"
    RAG_RERANK_ENABLED="${RAG_RERANK_ENABLED:-0}"
    export RAG_EMBEDDING_ENDPOINT RAG_EMBEDDING_MODEL_NAME RAG_RERANK_ENABLED
}

# 探测 embedding 端点：输出 "ok|fail  描述"。400/404 视为可达（仅模型名不符）。
_probe_embedding_endpoint() {
    [ -n "${RAG_EMBEDDING_ENDPOINT:-}" ] || { echo "unknown endpoint-not-configured"; return 0; }
    local key code
    key="${RAG_EMBEDDING_API_KEY:-}"
    if [ -z "$key" ] && [ -s "${RAG_MODEL_API_KEY_SECRET_FILE:-/etc/witty-ub/rag-secrets/model-api-key}" ]; then
        key="$(tr -d '\r\n' <"${RAG_MODEL_API_KEY_SECRET_FILE:-/etc/witty-ub/rag-secrets/model-api-key}")"
    fi
    code="$(docker run --rm --network "${WITTY_NETWORK:-witty-ub-network}" \
        -e E="$RAG_EMBEDDING_ENDPOINT" -e K="${key:-none}" \
        --entrypoint sh "$(docker inspect -f '{{.Config.Image}}' "$RAG_CORE_CONTAINER" 2>/dev/null)" -c '
            c=$(curl -sS --max-time 8 -o /dev/null -w "%{http_code}" -X POST "$E" \
                -H "Content-Type: application/json" -H "Authorization: Bearer $K" \
                -d "{\"model\":\"probe\",\"input\":[\"probe\"]}" 2>/dev/null || echo 000)
            echo "$c"' 2>/dev/null | tr -d '\r\n')"
    case "$code" in
    2*) echo "ok ${RAG_EMBEDDING_MODEL_NAME:-} @ ${RAG_EMBEDDING_ENDPOINT}" ;;
    400|404|405|422) echo "ok ${RAG_EMBEDDING_MODEL_NAME:-} @ ${RAG_EMBEDDING_ENDPOINT} (reachable)" ;;
    401|403) echo "auth-failed ${RAG_EMBEDDING_ENDPOINT} (check API key)" ;;
    000|"") echo "unreachable ${RAG_EMBEDDING_ENDPOINT}" ;;
    *) echo "fail($code) ${RAG_EMBEDDING_ENDPOINT}" ;;
    esac
}

show_status() {
    check_docker || return 1
    sep
    printf "%-15s %-10s %-12s %s\n" "CONTAINER" "STATUS" "HEALTH" "PORTS"
    sep
    for c in "$PG_CONTAINER" "$RAG_DB_CONTAINER" "$RAG_CORE_CONTAINER" "$WITTY_CONTAINER" "$WITTY_BACKEND_CONTAINER" "$WITTY_FRONTEND_CONTAINER"; do
        # 分离角色容器仅在已创建时显示
        if { [ "$c" = "$WITTY_BACKEND_CONTAINER" ] || [ "$c" = "$WITTY_FRONTEND_CONTAINER" ]; } && ! container_exists "$c"; then
            continue
        fi
        if container_exists "$c"; then
            if container_running "$c"; then
                status="running"
                health=$(container_health "$c")
                ports=$(container_ports "$c")
            else
                status="stopped"
                health="-"
                ports="-"
            fi
            printf "%-15s %-10s %-12s %s\n" "$c" "$status" "$health" "$ports"
        else
            printf "%-15s %-10s %-12s %s\n" "$c" "not found" "-" "-"
        fi
    done
    sep

    # 网络模式：actual 取自容器（bridge 显示组网名，host 显示 host），config 取自 deploy.conf
    echo ""
    echo "Network modes (actual / configured):"
    local _c _mode _cfg
    for _c in "$PG_CONTAINER" "$WITTY_CONTAINER" "$WITTY_BACKEND_CONTAINER" "$WITTY_FRONTEND_CONTAINER"; do
        container_exists "$_c" || continue
        _mode="$(container_network_mode "$_c")"
        case "$_c" in
        "$PG_CONTAINER") _cfg="WITTY_NETWORK_MODE_PG=${WITTY_NETWORK_MODE_PG:-<inherit>}" ;;
        "$WITTY_CONTAINER") _cfg="WITTY_NETWORK_MODE_APP=${WITTY_NETWORK_MODE_APP:-<inherit>}" ;;
        "$WITTY_BACKEND_CONTAINER") _cfg="WITTY_NETWORK_MODE_BACKEND=${WITTY_NETWORK_MODE_BACKEND:-<inherit>}" ;;
        *) _cfg="WITTY_NETWORK_MODE_FRONTEND=${WITTY_NETWORK_MODE_FRONTEND:-<inherit>}" ;;
        esac
        printf "  %-22s %-22s %s\n" "$_c" "${_mode:--}" "${_cfg} (global: ${WITTY_NETWORK_MODE:-bridge})"
    done

    # 从 docker port 获取实际映射端口；host 模式下无端口映射，直接用容器内端口
    local actual_port=""
    if container_running "$WITTY_CONTAINER"; then
        actual_port=$(container_access_port "$WITTY_CONTAINER" 8080)
    fi
    actual_port="${actual_port:-${WITTY_HOST_PORT:-32412}}"

    echo ""
    echo "Access URLs:"
    [ "$(container_network_mode "$WITTY_CONTAINER")" = "host" ] &&
        echo "  (host network mode: ports are bound directly on the host)"
    echo "  Web UI:   http://localhost:${actual_port}"
    echo "  API:      http://localhost:${actual_port}/health_check"
    echo "  Agent API: http://localhost:${actual_port}/agent-api/ (OpenCode via Nginx)"
    echo "  RAG Core: http://localhost:${WITTY_RAG_CORE_HOST_PORT:-9990}/health_check"

    # RAG 健康明细：连接不上 embedding 时语义检索不可用，必须在 status 里可见。
    echo ""
    echo "RAG health:"
    if ! container_exists "$RAG_CORE_CONTAINER"; then
        echo "  RAG         not installed (run: manage.sh install-rag)"
    else
        local _rag_db _rag_rest _rag_mcp _emb_state _emb_desc
        _rag_db="$(container_running "$RAG_DB_CONTAINER" && container_health "$RAG_DB_CONTAINER" || echo missing)"
        _rag_db="$(printf '%s' "$_rag_db" | head -1)"
        _rag_rest="$(docker exec "$RAG_CORE_CONTAINER" curl -fsS --max-time 3 http://127.0.0.1:9988/health_check >/dev/null 2>&1 && echo ok || echo fail)"
        _rag_mcp="$(docker exec "$RAG_CORE_CONTAINER" sh -lc '[ "$(curl -sS --max-time 3 -o /dev/null -w "%{http_code}" http://127.0.0.1:12312/sse 2>/dev/null)" = 200 ]' 2>/dev/null && echo ok || echo fail)"
        printf "  %-11s %s\n" "openGauss" "$_rag_db"
        printf "  %-11s %s\n" "RAG REST" "$_rag_rest"
        printf "  %-11s %s\n" "RAG MCP" "$_rag_mcp"
        _read_rag_embedding_settings
        read -r _emb_state _emb_desc <<<"$(_probe_embedding_endpoint)"
        printf "  %-11s %s\n" "embedding" "${_emb_desc:-unknown} [${_emb_state}]"
        [ "$_emb_state" = "ok" ] || echo "             → 语义检索不可用；检查 RAG_EMBEDDING_ENDPOINT / RAG_EMBEDDING_API_KEY"
        printf "  %-11s %s\n" "rerank" "$([ "${RAG_RERANK_ENABLED:-0}" = "1" ] && echo "enabled: ${RAG_RERANK_MODEL_NAME:-}" || echo "disabled")"
    fi
    if container_running "$WITTY_FRONTEND_CONTAINER"; then
        local fe_port
        fe_port=$(container_access_port "$WITTY_FRONTEND_CONTAINER" 8080)
        echo "  Split frontend: http://localhost:${fe_port:-${WITTY_FRONTEND_HOST_PORT:-32413}} (proxying witty-ub-backend)"
    fi
}

do_logs() {
    check_docker || return 1
    echo ""
    echo "Select logs to view:"
    echo "  1) PostgreSQL"
    echo "  2) witty-ub"
    if container_exists "$WITTY_BACKEND_CONTAINER"; then
        echo "  3) witty-ub-backend (split backend)"
    fi
    if container_exists "$WITTY_FRONTEND_CONTAINER"; then
        echo "  4) witty-ub-frontend (split frontend)"
    fi
    echo "  5) openGauss (RAG)"
    echo "  6) RAG Core"
    echo ""
    ask "Select [default 2]: " choice
    choice="${choice:-2}"
    case "$choice" in
    1) container="$PG_CONTAINER" ;;
    2) container="$WITTY_CONTAINER" ;;
    3) container="$WITTY_BACKEND_CONTAINER" ;;
    4) container="$WITTY_FRONTEND_CONTAINER" ;;
    5) container="$RAG_DB_CONTAINER" ;;
    6) container="$RAG_CORE_CONTAINER" ;;
    *)
        log_error "Invalid option"
        return 1
        ;;
    esac

    if container_exists "$container"; then
        log_info "Showing logs of $container (Ctrl+C to exit)"
        docker logs -f "$container"
    else
        log_error "Container $container does not exist"
    fi
}

do_psql() {
    check_docker || return 1
    if ! container_running "$PG_CONTAINER"; then
        log_error "PostgreSQL container is not running"
        return 1
    fi
    log_info "Entering psql (type \q to quit)"
    docker exec -it "$PG_CONTAINER" psql -U "${PG_USER:-witty-ub}" -d "${PG_DATABASE:-witty-ub}"
}

do_shell() {
    check_docker || return 1
    echo ""
    echo "Select the container to enter:"
    echo "  1) PostgreSQL"
    echo "  2) witty-ub"
    echo "  3) openGauss (RAG)"
    echo "  4) RAG Core"
    echo ""
    ask "Select [1-4, default 2]: " choice
    choice="${choice:-2}"
    case "$choice" in
    1) container="$PG_CONTAINER" ;;
    2) container="$WITTY_CONTAINER" ;;
    3) container="$RAG_DB_CONTAINER" ;;
    4) container="$RAG_CORE_CONTAINER" ;;
    *)
        log_error "Invalid option"
        return 1
        ;;
    esac

    if container_running "$container"; then
        log_info "Entering $container (type 'exit' to leave)"
        docker exec -it "$container" bash
    else
        log_error "Container $container is not running"
    fi
}

# ============================================================
# 主菜单
# ============================================================
show_menu() {
    echo ""
    echo "========================================"
    echo "  witty-ub Deployment Manager"
    echo "========================================"
    echo ""
    echo "  📦  Install"
    echo "    1) One-shot install: PG + openGauss + RAG Core + witty-ub"
    echo "    2) Install PostgreSQL only"
    echo "    3) Install witty-ub only"
    echo ""
    echo "  🗑️  Uninstall"
    echo "    4) Uninstall everything (including data)"
    echo "    5) Uninstall witty-ub containers only"
    echo "    6) Uninstall the PostgreSQL container only"
    echo ""
    echo "  🔧  Manage"
    echo "    7) Start all"
    echo "    8) Stop all"
    echo "    9) Restart all containers"
    echo "   10) Show status"
    echo "   11) Show logs"
    echo ""
    echo "  💻  Tools"
    echo "   12) Open psql (PG)"
    echo "   13) Open container shell"
    echo ""
    echo "  🔀  Split frontend/backend deployment"
    echo "   14) Install the witty-ub backend only (role=backend)"
    echo "   15) Install the witty-ub frontend only (role=frontend)"
    echo "   16) Install openGauss + RAG Core only"
    echo ""
    echo "    0) Quit"
    echo ""
    echo "========================================"
}

main() {
    while true; do
        show_menu
        ask "Select an action [0-16]: " choice
        echo ""
        case "$choice" in
        1) do_install_all ;;
        2) do_install_pg ;;
        3) do_install_witty ;;
        4) do_uninstall_all ;;
        5) do_uninstall_witty ;;
        6) do_uninstall_pg ;;
        7) do_start ;;
        8) do_stop ;;
        9) do_restart ;;
        10) show_status ;;
        11) do_logs ;;
        12) do_psql ;;
        13) do_shell ;;
        14) do_install_witty_role backend ;;
        15) do_install_witty_role frontend ;;
        16) do_install_rag ;;
        0)
            echo "Bye!"
            exit 0
            ;;
        *)
            log_error "Invalid option, please try again"
            ;;
        esac
        echo ""
        ask "Press Enter to continue..." _
    done
}

# 如果直接带参数运行，走命令行模式
if [ $# -gt 0 ]; then
    case "$1" in
    install | install-all) do_install_all ;;
    install-pg) do_install_pg ;;
    install-rag) do_install_rag ;;
    install-witty) do_install_witty ;;
    install-backend) do_install_witty_role backend ;;
    install-frontend) do_install_witty_role frontend ;;
    uninstall | uninstall-all) do_uninstall_all ;;
    uninstall-witty) do_uninstall_witty ;;
    uninstall-pg) do_uninstall_pg ;;
    start) do_start ;;
    stop) do_stop ;;
    restart) do_restart ;;
    status) show_status ;;
    logs) do_logs ;;
    psql) do_psql ;;
    shell) do_shell ;;
    -h | --help | help)
        cat <<EOF
witty-ub Deployment Manager

Usage:
  bash deploy/docker/manage.sh              # interactive menu (default)
  bash deploy/docker/manage.sh <command>    # command-line mode
  bash deploy/docker/manage.sh uninstall --yes   # non-interactive uninstall

Commands:
  install           One-shot install: PG + openGauss + RAG Core + witty-ub
  install-pg        Install PostgreSQL only
  install-rag       Install openGauss + RAG Core only
  install-witty     Install witty-ub only (All-in-One)
  install-backend   Install witty-ub backend only (split, role=backend)
  install-frontend  Install witty-ub frontend only (split, role=frontend)
  uninstall         Uninstall everything (including data); --yes = non-interactive
  uninstall-witty   Uninstall witty-ub containers only (including split roles)
  uninstall-pg      Uninstall the PostgreSQL container only
  start             Start all
  stop              Stop all
  restart           Restart all containers
  status            Show status
  logs              Show logs
  psql              Open psql
  shell             Open container shell

Options:
  -y, --yes         Assume "yes" for confirmation prompts (required by uninstall
                    in CI / ssh sessions; otherwise the prompt defaults to No)
EOF
        ;;
    *)
        echo "Unknown command: $1"
        echo "Run 'bash deploy/docker/manage.sh --help' for help"
        exit 1
        ;;
    esac
else
    main
fi
