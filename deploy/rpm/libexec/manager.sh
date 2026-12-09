#!/bin/bash
# Copyright (c) Huawei Technologies Co., Ltd. 2023-2026. All rights reserved.
# witty-ub is licensed under the Mulan PSL v2.
#
# witty-ub 部署管理器主逻辑（RPM 安装后由 witty-ub-manager 子包提供）
#
# 用法:
#   /usr/libexec/witty-ub-manager/manager.sh             # 交互式菜单
#   /usr/libexec/witty-ub-manager/manager.sh <subcommand> # 直接执行子命令
#
# 由 /usr/bin/witty-ub dispatcher 调用: `witty-ub manager <subcommand>`
#
# 部署角色按已安装子包自动探测（detect_role）:
#   backend  = witty-ub-backend   后端节点（PG + FastAPI latency）
#   frontend = witty-ub-web       前端节点（Nginx + Skill/Wiki API + OpenCode Agent）
#   all      = 两个子包都在        单机 All-in-One / 旧单包升级
#
# 子命令:
#   deploy [--backend URL]    按角色完整部署并启动服务（后端: 依赖+PG+凭据+latency;
#                             前端: 依赖+渲染 nginx/Agent 配置+web）
#   deps                      仅安装/更新本机角色所需依赖
#   config  [--backend URL]   前端机配置后端地址并自动生效（重渲染+重启 web）
#   config  --show            查看当前角色与连接配置
#   clean                     两档清理：运行数据 / 再加 venv 和日志（不可恢复）
#   start/stop/restart/status/logs   仅操作本机角色的服务
#   psql                      连接 PostgreSQL 终端

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/_lib.sh"

print_usage() {
    cat <<EOF
witty-ub 部署管理器

用法:
  witty-ub manager                # 交互式菜单
  witty-ub manager <subcommand>   # 直接执行子命令

子命令:
  deploy [--backend URL]    按角色完整部署并启动服务
                            后端节点: PG 初始化 + 凭据同步 + 启动 latency
                            前端节点: 渲染 nginx/Agent 配置 + 启动 Skill/Wiki API 与 web
                            单机: 两者依次执行
  deps                      仅安装/更新本机角色所需依赖
  config [--backend URL]    前端节点配置后端地址，自动重渲染并重启 web
  config --show             查看当前角色与连接配置
  clean                     一键清理（交互选择范围）
  start                     启动本机角色的服务，并导入后端内置定界报告
  stop                      systemctl stop 本机角色的服务
  restart                   systemctl restart 本机角色的服务
  status                    systemctl status 本机角色的服务
  logs                      journalctl 查看本机角色的服务日志
  psql                      连接 PostgreSQL 终端（仅后端角色）

角色:
  按已安装子包自动探测: witty-ub-backend → 后端, witty-ub-web → 前端,
  两者都在 → 单机。WITTY_ROLE_FORCE=all|backend|frontend 可覆盖。

说明:
  /var/witty-ub 下的业务数据/配置（data、config、witty_ub_diagnostician）由
  RPM 包管理（dnf install/remove 时安装/删除）。manager 仅管依赖安装、服务部署
  与启停；clean 只清运行时数据与 PG 表数据，不删 RPM 安装的业务数据/配置文件。

环境变量:
  NONINTERACTIVE=1   跳过交互确认（CI/自动化测试）
  CLEAN_SCOPE=1|2    指定 clean 清理范围并跳过范围选择
  WITTY_ROLE_FORCE   覆盖角色探测结果
EOF
}

# --help 无需角色探测
case "${1:-}" in
-h | --help | help)
    print_usage
    exit 0
    ;;
esac

# 启动即探测角色（WITTY_ROLE_FORCE 可覆盖）
detect_role || exit 1
role_services
_log "部署角色: ${WITTY_ROLE}（服务: ${WITTY_SERVICES[*]:-无}）"

# ──────────────────── PG 凭据同步 ────────────────────

# 仅将 PG 非敏感连接参数同步到 diagnosis_config.toml。密码保留在
# /etc/witty-ub/pg.passwd，由后端启动器读取并注入进程环境。
sync_pg_credentials() {
    _load_pg_credentials || {
        _warn "无法加载 PG 凭据，跳过同步"
        return 0
    }

    [ -f "$DIAG_CONFIG_FILE" ] || {
        _warn "diagnosis_config.toml 不存在: $DIAG_CONFIG_FILE"
        return 0
    }

    sed -i \
        -e "s|^pg_host = .*|pg_host = \"$PG_HOST\"|" \
        -e "s|^pg_port = .*|pg_port = $PG_PORT|" \
        -e "s|^pg_database = .*|pg_database = \"$PG_DATABASE\"|" \
        -e "s|^pg_user = .*|pg_user = \"$PG_USER\"|" \
        -e 's|^pg_password = .*|pg_password = ""|' \
        "$DIAG_CONFIG_FILE" 2>/dev/null || true
    chmod 0600 "$DIAG_CONFIG_FILE"
    _log "PG 非敏感配置已同步到 $DIAG_CONFIG_FILE (host=$PG_HOST port=$PG_PORT db=$PG_DATABASE user=$PG_USER；密码由密钥文件注入)"
}

# ──────────────────── 访问信息 ────────────────────

show_banner() {
    echo "╔══════════════════════════════════════════════╗"
    echo "║         witty-ub RPM 一键部署                ║"
    echo "║  灵衢(UB)超节点故障智能诊断平台              ║"
    echo "╚══════════════════════════════════════════════╝"
    echo ""
}

show_access_info() {
    local HOST_IP
    HOST_IP="$(hostname -I 2>/dev/null | awk '{print $1}')" || HOST_IP=""
    echo ""
    echo "╔══════════════════════════════════════════════╗"
    echo "║  witty-ub 部署完成！（角色: ${WITTY_ROLE}）      "
    if [ "$WITTY_ROLE" != "backend" ]; then
        echo "║  前端:   http://localhost:8080               ║"
        [ -n "$HOST_IP" ] && printf "║  前端:   http://%-26s ║\n" "${HOST_IP}:8080"
    fi
    if [ "$WITTY_ROLE" = "frontend" ]; then
        local BACKEND_URL
        BACKEND_URL="$(web_env_get WITTY_BACKEND_URL http://127.0.0.1:9772)"
        printf "║  后端:   http://%-26s ║\n" "${BACKEND_URL#http://}"
    else
        echo "║  后端:   http://localhost:9772               ║"
        echo "║  健康:   http://localhost:9772/health_check   ║"
    fi
    echo "║                                              ║"
    echo "║  管理入口: witty-ub manager                    ║"
    echo "╚══════════════════════════════════════════════╝"
    echo ""
}

# ──────────────────── 完整部署 / 依赖安装 ────────────────────

# 后端角色初始化: 依赖检查 → PG 初始化 → 凭据同步 → 启动 latency → 健康检查
install_backend() {
    _step_header "初始化后端节点（PostgreSQL + latency）"

    _info "初始化 PostgreSQL（如果尚未部署）..."
    bash "$SCRIPT_DIR/deploy_pg.sh" || {
        _err "PostgreSQL 初始化失败"
        return 1
    }

    sync_pg_credentials || return 1
    prepare_classifier_runtime || return 1

    _info "配置 SELinux 后端标签（若已启用）..."
    configure_backend_selinux || {
        _warn "SELinux 标签配置失败；若 enforcing 下后端启动失败，请查看 audit 日志"
    }

    _info "启动 witty-ub-latency 服务..."
    systemctl daemon-reload 2>/dev/null || true
    systemctl enable witty-ub-latency && systemctl restart witty-ub-latency || {
        _err "witty-ub-latency 启动失败"
        return 1
    }

    wait_backend_ready || return 1
    import_builtin_reports
}

# 前端角色初始化: 依赖检查 → 写 web env → 渲染 nginx/Agent → 启动 web → 探测
# $1: 后端地址（空则读 /etc/witty-ub/web/env 现值）
install_frontend() {
    _step_header "初始化前端节点（Nginx + Skill/Wiki API + Agent 配置）"
    prepare_classifier_runtime || return 1

    local backend_url agent_url
    backend_url="${1:-$(web_env_get WITTY_BACKEND_URL http://127.0.0.1:9772)}"
    agent_url="$(web_env_get WITTY_AGENT_URL http://127.0.0.1:4096)"

    write_web_env "$backend_url" "$agent_url"
    render_frontend_configs || return 1
    configure_experience_service || return 1

    _info "启动 witty-ub-experience 和 witty-ub-web 服务..."
    systemctl daemon-reload 2>/dev/null || true
    systemctl enable witty-ub-experience witty-ub-web &&
        systemctl restart witty-ub-experience witty-ub-web || {
        _err "前端服务启动失败"
        return 1
    }
    wait_experience_ready || return 1

    sleep 1
    if curl --noproxy 127.0.0.1 -sf -o /dev/null http://127.0.0.1:8080/ 2>/dev/null; then
        _log "前端页面就绪: http://127.0.0.1:8080"
    else
        _warn "前端页面未就绪，查看日志: sudo witty-ub manager logs"
    fi
    if curl --noproxy '*' -sf -o /dev/null --max-time 5 "${backend_url}/health_check" 2>/dev/null; then
        _log "后端可达: ${backend_url}/health_check"
    else
        _warn "后端不可达: ${backend_url}"
        _info "确认后端节点已执行 witty-ub manager deploy 且防火墙已放行 9772"
    fi

    _info "OpenCode Agent 维持手动启动:"
    _info "  set -a; source /etc/witty-ub/web/env; set +a"
    _info "  bash /var/witty-ub/deploy/deploy_opencode.sh"
}

check_subpackages() {
    if [ "$WITTY_ROLE" != "frontend" ]; then
        rpm -q witty-ub-backend >/dev/null 2>&1 || rpm -q witty-ub >/dev/null 2>&1 || {
            _err "witty-ub-backend 未安装。请先执行: sudo dnf install -y witty-ub-backend"
            return 1
        }
    fi
    if [ "$WITTY_ROLE" != "backend" ]; then
        rpm -q witty-ub-web >/dev/null 2>&1 || rpm -q witty-ub >/dev/null 2>&1 || {
            _err "witty-ub-web 未安装。请先执行: sudo dnf install -y witty-ub-web"
            return 1
        }
    fi
}

# 与源码部署一致，在完整部署前检测正在运行的服务或已有数据库数据。
detect_existing_deploy() {
    local found=0
    local svc
    for svc in "${WITTY_SERVICES[@]}"; do
        if systemctl is-active --quiet "$svc" 2>/dev/null; then
            _warn "检测到服务正在运行: $svc"
            found=1
        fi
    done
    if [ "$WITTY_ROLE" != "frontend" ] && _has_cmd psql && \
        _psql -tAc "SELECT count(*) FROM log_knowledge" >/dev/null 2>&1; then
        local count
        count="$(_psql -tAc "SELECT count(*) FROM log_knowledge" 2>/dev/null | tr -d '[:space:]')"
        if [ "${count:-0}" != "0" ]; then
            _warn "检测到 PostgreSQL 中已有知识库数据"
            found=1
        fi
    fi
    [ "$found" = "1" ]
}

main_deploy() {
    show_banner
    detect_os || return 1

    local backend_url=""
    while [ $# -gt 0 ]; do
        case "$1" in
        --backend)
            [ $# -ge 2 ] || {
                _err "--backend 需要参数: --backend http://<ip>:9772"
                return 1
            }
            backend_url="$2"
            shift 2
            ;;
        *)
            _err "未知参数: $1"
            return 1
            ;;
        esac
    done

    check_subpackages || return 1

    if detect_existing_deploy; then
        echo ""
        _warn "检测到环境中已有 witty-ub 部署痕迹"
        echo ""
        if _confirm "是否先清理旧环境再全新部署?(否则将直接叠加部署)"; then
            do_clean
            echo ""
            _info "旧环境已清理，开始全新部署..."
        else
            _info "保留现有环境，继续部署..."
        fi
    fi

    install_deps_only || return 1

    case "$WITTY_ROLE" in
    backend)
        install_backend || return 1
        ;;
    frontend)
        install_frontend "$backend_url" || return 1
        ;;
    all)
        install_backend || return 1
        [ -n "$backend_url" ] || backend_url="http://127.0.0.1:9772"
        install_frontend "$backend_url" || return 1
        ;;
    esac

    show_access_info
}

install_deps_only() {
    bash "$SCRIPT_DIR/install_deps.sh"
}

# ──────────────────── config ────────────────────

# 配置即生效: 写 web env → 重渲染 nginx → 重启 web
do_config() {
    local backend_url="" show=0
    while [ $# -gt 0 ]; do
        case "$1" in
        --backend)
            [ $# -ge 2 ] || {
                _err "--backend 需要参数: --backend http://<ip>:9772"
                return 1
            }
            backend_url="$2"
            shift 2
            ;;
        --show)
            show=1
            shift
            ;;
        *)
            _err "未知参数: $1"
            return 1
            ;;
        esac
    done

    if [ "$show" = "1" ]; then
        _step_header "witty-ub 连接配置"
        echo "  部署角色:      ${WITTY_ROLE}"
        echo "  本机服务:      ${WITTY_SERVICES[*]:-无}"
        if [ -f "$WITTY_WEB_ENV" ]; then
            echo "  配置文件:      $WITTY_WEB_ENV"
            grep -E '^(WITTY_BACKEND_URL|WITTY_API_BASE|WITTY_AGENT_URL|WITTY_NO_PROXY)=' "$WITTY_WEB_ENV" | sed 's/^/    /'
        else
            echo "  配置文件:      $WITTY_WEB_ENV（不存在）"
        fi
        return 0
    fi

    [ -n "$backend_url" ] || {
        _err "请指定 --backend http://<ip>:9772（或使用 --show 查看当前配置）"
        return 1
    }
    case "$backend_url" in
    http://* | https://*) : ;;
    *)
        _err "后端地址格式应为 http://<ip>:9772，当前: $backend_url"
        return 1
        ;;
    esac

    if [ "$WITTY_ROLE" = "backend" ]; then
        _warn "当前是后端节点（角色: backend），无需配置后端地址"
        _info "如需修改 PG 凭据: 编辑 /etc/witty-ub/deploy.conf 后重新执行 witty-ub manager deploy"
        return 0
    fi

    _step_header "配置后端地址: ${backend_url}"

    local agent_url
    agent_url="$(web_env_get WITTY_AGENT_URL http://127.0.0.1:4096)"
    write_web_env "$backend_url" "$agent_url"
    render_frontend_configs || return 1

    if systemctl is-active --quiet witty-ub-web 2>/dev/null; then
        _info "重启 witty-ub-web 使配置生效..."
        systemctl restart witty-ub-web || {
            _err "witty-ub-web 重启失败"
            return 1
        }
        _log "配置已生效"
    else
        _log "配置已写入（witty-ub-web 未运行，下次启动时生效）"
    fi

    _info "如 OpenCode 已在运行，需重启以加载新的后端地址:"
    _info "  set -a; source /etc/witty-ub/web/env; set +a"
    _info "  bash /var/witty-ub/deploy/deploy_opencode.sh"
}

# ──────────────────── clean ────────────────────

# 与源码部署保持两档清理：
#   1 = 服务 + PG 数据 + /var 运行数据（保留 venv，可快速重新部署）
#   2 = 以上全部 + venv + 日志（彻底清理）
do_clean() {
    _step_header "一键清理"

    _info "清理前环境检测:"
    local found=0
    local svc
    for svc in "${WITTY_SERVICES[@]}"; do
        if systemctl is-active --quiet "$svc" 2>/dev/null; then
            echo "  - 服务正在运行: $svc"
            found=1
        fi
    done
    if [ "$WITTY_ROLE" != "frontend" ] && _has_cmd psql && _psql -c "" >/dev/null 2>&1; then
        local n
        n="$(_psql -tAc "SELECT count(*) FROM log_knowledge" 2>/dev/null | tr -d ' ' || true)"
        echo "  - PostgreSQL 数据库存在 (知识库 ${n:-未知} 个)"
        found=1
    fi
    [ -d "${WITTY_LATENCY_DIR}/file" ] && echo "  - 运行数据: ${WITTY_LATENCY_DIR}/file"
    [ -d "${WITTY_LATENCY_DIR}/.venv" ] && echo "  - Python venv: ${WITTY_LATENCY_DIR}/.venv"
    [ -d /var/log/witty-ub ] && echo "  - 部署日志: /var/log/witty-ub"
    if [ "$found" = "0" ] && [ ! -d "${WITTY_LATENCY_DIR}/file" ] && \
        [ ! -d "${WITTY_LATENCY_DIR}/.venv" ] && [ ! -d /var/log/witty-ub ]; then
        _log "环境已是干净的，无需清理"
        return 0
    fi

    echo ""
    echo "请选择清理范围:"
    echo "  1) 停服务 + 清空 PostgreSQL 数据 + 清运行数据 (推荐, 保留 venv 可快速重装)"
    echo "  2) 以上全部 + 删除 .venv/ + 日志 (彻底干净, 下次需重新安装依赖)"
    echo ""
    local scope
    if [ -n "${CLEAN_SCOPE:-}" ]; then
        scope="$CLEAN_SCOPE"
    elif [ "${NONINTERACTIVE:-0}" = "1" ]; then
        scope=1
    else
        read -r -p "请选择 [1-2, 默认 1]: " scope
        scope="${scope:-1}"
    fi
    case "$scope" in
    1 | 2) ;;
    *)
        _err "无效选择: $scope"
        return 1
        ;;
    esac

    _warn "即将执行:"
    echo "  - 停止 witty-ub 服务"
    echo "  - 清空 PostgreSQL 全部数据表 (TRUNCATE CASCADE)"
    echo "  - 清空运行时数据: 上传文件、解析结果、BRPC 诊断结果、cache、分类器权重与训练状态"
    [ "$scope" = "2" ] && echo "  - (范围2) 另删除 ${WITTY_LATENCY_DIR}/.venv 和 /var/log/witty-ub"
    echo "  - 保留: RPM 安装的业务数据/配置（data、config、witty_ub_diagnostician）"
    echo "  - 保留: PG 库本身 / PG 用户"
    echo ""
    _info "彻底删除 RPM 安装的业务数据/配置: sudo dnf remove witty-ub*"
    echo ""
    if ! _confirm "确认全部清理？此操作不可恢复"; then
        _log "已取消清理"
        return 0
    fi

    # 1. 停服务
    _info "停止服务..."
    systemctl stop "${WITTY_SERVICES[@]}" 2>/dev/null || true

    # 2. 清 PG 数据表（保留库本身，只清表数据）
    if [ "$WITTY_ROLE" != "frontend" ] && _has_cmd psql && _psql -c "" >/dev/null 2>&1; then
        _info "清空 PostgreSQL 数据表..."
        _psql -c "
            DO \$\$ DECLARE t text; BEGIN
                FOR t IN SELECT tablename FROM pg_tables WHERE schemaname='public' LOOP
                    EXECUTE format('TRUNCATE TABLE %I CASCADE', t);
                END LOOP;
            END \$\$;" 2>&1 | tail -2
        _log "PostgreSQL 数据表已清空"
    else
        _warn "PostgreSQL 未连接，跳过清库（检查 /etc/witty-ub/deploy.conf）"
    fi

    # 3. 仅清运行时数据；RPM 安装的业务数据/配置由 dnf remove 删除
    _info "清理运行数据..."
    find "${WITTY_DIR}/latency/file/file_upload" -mindepth 1 -delete 2>/dev/null || true
    find "${WITTY_DIR}/latency/file/file_parse_result" -mindepth 1 -delete 2>/dev/null || true
    rm -rf "${WITTY_DIR}/brpc-tmp" "${WITTY_DIR}/cache" 2>/dev/null || true
    if [ "$WITTY_ROLE" != "frontend" ]; then
        case "$WITTY_CLASSIFIER_MODEL_DIR" in
            /*)
                rm -f -- "$WITTY_CLASSIFIER_MODEL_DIR/active.json" "$WITTY_CLASSIFIER_MODEL_DIR/training.json"
                rm -rf -- "$WITTY_CLASSIFIER_MODEL_DIR/versions" "$WITTY_CLASSIFIER_MODEL_DIR/samples" "$WITTY_CLASSIFIER_MODEL_DIR/jobs" "$WITTY_CLASSIFIER_MODEL_DIR/seed"
                ;;
            *) _warn "模型目录不是绝对路径，跳过清理: $WITTY_CLASSIFIER_MODEL_DIR" ;;
        esac
    fi
    _log "运行数据已清空"

    # 4. 范围2: 删 venv/日志；RPM 文件仍由包管理器保留。
    if [ "$scope" = "2" ]; then
        _info "删除 venv/日志..."
        rm -rf "${WITTY_LATENCY_DIR}/.venv" /var/log/witty-ub 2>/dev/null || true
        _log ".venv/、/var/log/witty-ub 已删除"
    fi

    _step_header "清理完成"
    _log "运行时数据已清理。下次运行 sudo witty-ub manager deploy 将重新部署。"
    _info "如需彻底卸载业务数据/配置: sudo dnf remove witty-ub*"
}

# ──────────────────── start/stop/restart/status ────────────────────

wait_backend_ready() {
    local i
    _info "等待后端启动（最多 60 秒）..."
    for i in $(seq 1 30); do
        if curl --noproxy 127.0.0.1 -sf \
            http://127.0.0.1:9772/health_check >/dev/null 2>&1; then
            _log "后端已就绪: http://127.0.0.1:9772/health_check"
            return 0
        fi
        sleep 2
    done
    _err "后端 60 秒内未通过健康检查"
    _info "查看日志: sudo witty-ub manager logs"
    return 1
}

# RPM 内置定界报告与导入状态全部保存在 /var/witty-ub 下。导入命令本身
# 具有哈希幂等语义：压缩包未变化时会直接跳过，升级替换压缩包后才重新导入。
import_builtin_reports() {
    local archive="${WITTY_DIR}/builtin-reports/builtin-diagnostic-reports.zip"
    local state="${WITTY_DIR}/builtin-reports/import-state.json"
    local python="${WITTY_LATENCY_DIR}/.venv/bin/python"

    [ -f "$archive" ] || {
        _err "内置定界报告压缩包不存在: $archive"
        return 1
    }
    [ -x "$python" ] || {
        _err "Python venv 不存在: $python"
        return 1
    }
    _load_pg_credentials || {
        _err "无法加载 PostgreSQL 凭据，内置定界报告导入失败"
        return 1
    }
    [ -n "${PG_PASSWORD:-}" ] || {
        _err "PostgreSQL 密码为空，内置定界报告导入失败"
        return 1
    }

    mkdir -p "${WITTY_DIR}/builtin-reports" "${WITTY_DIR}/reports"
    export PG_HOST PG_PORT PG_DATABASE PG_USER PG_PASSWORD
    export WITTY_REPORT_DIR="${WITTY_DIR}/reports"
    export WITTY_REPORT_RENDERER="${WITTY_REPORT_RENDERER:-/usr/share/witty-ub/report-renderer/scripts/render_report.py}"
    export WITTY_LABEL_TAXONOMY_FILE="${WITTY_LABEL_TAXONOMY_FILE:-/usr/share/witty-ub/report-renderer/references/log_label.json}"
    export PYTHONPATH="${WITTY_DIR}${PYTHONPATH:+:$PYTHONPATH}"

    _info "检查并导入内置定界报告..."
    "$python" -m latency.access.builtin_reports_cli \
        --archive "$archive" \
        --state "$state" \
        --operator builtin-reports || {
        _err "内置定界报告导入失败"
        return 1
    }
    _log "内置定界报告部署完成"
}

# 同时检查两种经验，并经过 Nginx 反代验证，避免页面 200 掩盖 API 502。
wait_experience_ready() {
    local i
    _info "等待 Skill/Wiki 管理接口启动..."
    for i in $(seq 1 30); do
        if curl --noproxy '*' -sf --max-time 2 -o /dev/null \
            'http://127.0.0.1:8080/experience_api/experiences?exp_type=SKILL&page_size=1' &&
            curl --noproxy '*' -sf --max-time 2 -o /dev/null \
            'http://127.0.0.1:8080/experience_api/experiences?exp_type=WIKI&page_size=1'; then
            _log "Skill/Wiki 管理接口已就绪（8080 → 8082）"
            return 0
        fi
        sleep 2
    done
    _err "Skill/Wiki 管理接口未通过健康检查"
    _info "查看日志: journalctl -u witty-ub-experience；检查 /var/log/witty-ub-web/error.log"
    return 1
}

do_start() {
    _step_header "启动 witty-ub 服务"
    check_subpackages || return 1
    prepare_classifier_runtime || return 1

    if [ "$WITTY_ROLE" != "frontend" ]; then
        [ -x "$WITTY_LATENCY_DIR/.venv/bin/python" ] || {
            _err "Python venv 不存在，请先执行完整部署: sudo witty-ub manager deploy"
            return 1
        }
        if ! _has_cmd psql || ! _psql -c "" >/dev/null 2>&1; then
            _err "PostgreSQL 未就绪，请先执行完整部署: sudo witty-ub manager deploy"
            return 1
        fi
        # systemd 启动 init_t 对 var_t:file 无 execute_no_trans，需要后端标签
        configure_backend_selinux || {
            _warn "SELinux 标签配置失败；若 enforcing 下启动失败请查看 audit 日志"
        }
    fi
    if [ "$WITTY_ROLE" != "backend" ]; then
        render_frontend_configs || return 1
        configure_experience_service || return 1
    fi

    systemctl daemon-reload 2>/dev/null || true
    systemctl start "${WITTY_SERVICES[@]}" 2>/dev/null || {
        _err "启动失败"
        _info "查看日志: sudo witty-ub manager logs"
        return 1
    }

    if [ "$WITTY_ROLE" != "frontend" ]; then
        wait_backend_ready || return 1
        import_builtin_reports || return 1
    fi
    if [ "$WITTY_ROLE" != "backend" ]; then
        wait_experience_ready || return 1
        sleep 1
        if curl --noproxy 127.0.0.1 -sf -o /dev/null http://127.0.0.1:8080/ 2>/dev/null; then
            _log "前端页面就绪: http://127.0.0.1:8080"
        else
            _warn "前端页面尚未就绪，查看日志: sudo witty-ub manager logs"
        fi
    fi
    _log "启动完成"
    _info "查看状态: witty-ub manager status"
    show_access_info
}

do_stop() {
    _step_header "停止 witty-ub 服务"
    systemctl stop "${WITTY_SERVICES[@]}" 2>/dev/null || true
    _log "已停止"
}

do_restart() {
    _step_header "重启 witty-ub 服务"
    prepare_classifier_runtime || return 1
    if [ "$WITTY_ROLE" != "backend" ]; then
        configure_experience_service || return 1
        systemctl daemon-reload
    fi
    systemctl restart "${WITTY_SERVICES[@]}" 2>/dev/null || {
        _err "重启失败"
        return 1
    }
    [ "$WITTY_ROLE" = "backend" ] || wait_experience_ready || return 1
    if [ "$WITTY_ROLE" != "frontend" ]; then
        wait_backend_ready || return 1
        import_builtin_reports || return 1
    fi
    _log "重启完成"
}

do_status() {
    _step_header "witty-ub 服务状态（角色: ${WITTY_ROLE}）"
    local svc
    for svc in "${WITTY_SERVICES[@]}"; do
        echo ""
        systemctl status "$svc" 2>/dev/null || true
    done
    echo ""
    _info "端口监听:"
    local PORTS="9772"
    [ "$WITTY_ROLE" != "backend" ] && PORTS="8080|8082|4096|${PORTS}"
    [ "$WITTY_ROLE" != "frontend" ] && PORTS="${PORTS}|5432"
    if _has_cmd ss; then
        ss -tlnp 2>/dev/null | grep -E ":(${PORTS}) " || true
    elif _has_cmd netstat; then
        netstat -tlnp 2>/dev/null | grep -E ":(${PORTS}) " || true
    fi
}

# ──────────────────── logs ────────────────────

do_logs() {
    _step_header "查看 witty-ub 日志 (Ctrl+C 退出)"
    local choice
    if [ "$WITTY_ROLE" = "frontend" ]; then
        journalctl -u witty-ub-web -u witty-ub-experience -f
        return 0
    fi
    if [ "$WITTY_ROLE" = "backend" ]; then
        journalctl -u witty-ub-latency -f
        return 0
    fi
    _info "选择查看哪个服务的日志:"
    echo "  1) witty-ub-web (Nginx 前端)"
    echo "  2) witty-ub-latency (FastAPI 后端)"
    echo "  3) witty-ub-experience (Skill/Wiki 管理)"
    echo "  4) 全部"
    read -r -p "请选择 [1-4, 默认 4]: " choice
    choice="${choice:-4}"
    case "$choice" in
    1) journalctl -u witty-ub-web -f ;;
    2) journalctl -u witty-ub-latency -f ;;
    3) journalctl -u witty-ub-experience -f ;;
    4) journalctl -u witty-ub-web -u witty-ub-latency -u witty-ub-experience -f ;;
    *)
        _err "无效选项"
        return 1
        ;;
    esac
}

# ──────────────────── psql ────────────────────

do_psql() {
    _step_header "连接 PostgreSQL 终端"
    if [ "$WITTY_ROLE" = "frontend" ]; then
        _err "当前是前端节点（角色: frontend），PostgreSQL 部署在后端节点"
        return 1
    fi
    if ! _has_cmd psql; then
        _err "psql 未安装"
        _info "安装: sudo dnf install -y postgresql"
        return 1
    fi
    if ! _psql -c "" >/dev/null 2>&1; then
        _err "无法连接 PostgreSQL，请先执行: sudo witty-ub manager deploy"
        return 1
    fi
    _info "进入 psql（输入 \\q 退出）"
    _psql
}

# ──────────────────── Agent 服务 ────────────────────

# 启动 Agent 服务 (OpenCode): 跑 $WITTY_DIR/deploy/deploy_opencode.sh,
# 脚本内自带健康检查、pidfile ($WITTY_DIR/opencode.pid) 写入、已运行早退逻辑。
do_agent_start() {
    _step_header "启动 Agent 服务 (OpenCode)"
    local agent_script="$WITTY_DIR/deploy/deploy_opencode.sh"
    if [[ ! -f "$agent_script" ]]; then
        _err "未找到 Agent 启动脚本: $agent_script"
        _info "请确认 witty-ub-web 子包已安装"
        return 1
    fi

    prepare_classifier_runtime || return 1

    # 加载前端连接配置 (WITTY_API_BASE / WITTY_NO_PROXY 等)
    if [[ -f "$WITTY_WEB_ENV" ]]; then
        set -a
        # shellcheck disable=SC1090
        source "$WITTY_WEB_ENV"
        set +a
    fi

    _info "Agent 后端基址: ${WITTY_API_BASE:-http://127.0.0.1:9772}"
    bash "$agent_script" || {
        _warn "Agent 服务启动失败 (查看 $WITTY_DIR/opencode_server.log)"
        return 1
    }
}

# 停止 Agent 服务: 优先读 $WITTY_DIR/opencode.pid (启动脚本写入),
# pidfile 缺失/失效时按端口 4096 兜底 kill。
do_agent_stop() {
    _step_header "停止 Agent 服务 (OpenCode)"
    local pidfile="$WITTY_DIR/opencode.pid"
    local pid=""
    if [[ -f "$pidfile" ]]; then
        pid="$(cat "$pidfile" 2>/dev/null || true)"
    fi

    if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
        kill "$pid" 2>/dev/null || true
        local i
        for i in $(seq 1 10); do
            kill -0 "$pid" 2>/dev/null || break
            sleep 0.5
        done
        if kill -0 "$pid" 2>/dev/null; then
            _warn "进程未响应 SIGTERM, 发送 SIGKILL"
            kill -9 "$pid" 2>/dev/null || true
        fi
        _log "已停止 Agent (PID: $pid)"
    else
        _info "pidfile 缺失或 PID 已不存活, 按端口兜底"
    fi

    _has_cmd fuser && fuser -k 4096/tcp 2>/dev/null || true
    rm -f "$pidfile"
}

# Agent 服务子菜单 (启动 / 停止)
do_agent() {
    if [ "$WITTY_ROLE" = "backend" ]; then
        _err "当前是后端节点（角色: backend），Agent 服务运行在前端节点"
        return 1
    fi
    _step_header "Agent 服务管理 (OpenCode)"
    while true; do
        echo "  1) 启动 Agent 服务"
        echo "  2) 停止 Agent 服务"
        echo "  q) 返回主菜单"
        echo ""
        read -r -p "选择 [1-2,q]: " sub
        echo ""
        case "$sub" in
        1) do_agent_start ;;
        2) do_agent_stop ;;
        q) return 0 ;;
        *) _err "无效选项" ;;
        esac
        echo ""
    done
}

# ──────────────────── 交互式菜单 ────────────────────

show_menu() {
    echo ""
    echo "========================================"
    echo "  witty-ub RPM 部署管理器（角色: ${WITTY_ROLE}）"
    echo "========================================"
    echo ""
    echo "  📦  安装"
    echo "    1) 完整部署（依赖 + PostgreSQL/配置 + 启动）"
    if [ "$WITTY_ROLE" != "backend" ]; then
        echo "    2) 配置后端地址（自动生效）"
        echo "    3) 查看连接配置"
    fi
    echo "    d) 仅安装依赖"
    echo ""
    echo "  🔧  管理"
    echo "    4) 仅启动服务（已部署过）"
    echo "    5) 停止所有服务"
    echo "    6) 重启服务"
    echo "    7) 查看状态"
    echo "    8) 查看日志"
    echo ""
    if [ "$WITTY_ROLE" != "backend" ]; then
        echo "  🤖  Agent 服务"
        echo "    a) 启动 / 停止 Agent 服务（OpenCode）"
        echo ""
    fi
    echo "  🗑️  清理"
    echo "    9) 一键清理（运行时数据 + PG 表，保留 RPM 业务数据/配置）"
    echo "       彻底卸载业务数据/配置: sudo dnf remove witty-ub*"
    echo ""
    echo "  💻  工具"
    echo "    p) 进入 psql（仅后端角色）"
    echo ""
    echo "    0) 退出"
    echo ""
    echo "========================================"
}

menu_main() {
    show_banner
    detect_os || return 1
    if [ "${NONINTERACTIVE:-0}" = "1" ]; then
        main_deploy
        return 0
    fi
    while true; do
        show_menu
        read -r -p "请选择操作 [0-9,a,d,p]: " choice
        echo ""
        case "$choice" in
        1) main_deploy || true ;;
        2) menu_config_backend || true ;;
        3) do_config --show || true ;;
        4) do_start || true ;;
        5) do_stop || true ;;
        6) do_restart || true ;;
        7) do_status || true ;;
        8) do_logs || true ;;
        9) do_clean || true ;;
        a) do_agent || true ;;
        d) install_deps_only || true ;;
        p) do_psql || true ;;
        0)
            echo "再见！"
            exit 0
            ;;
        *) _err "无效选项，请重新选择" ;;
        esac
        echo ""
        read -r -p "按回车继续..." _
    done
}

# 与修改前保持一致：菜单中交互输入后端地址，写入后立即重渲染并生效。
menu_config_backend() {
    if [ "$WITTY_ROLE" = "backend" ]; then
        _err "当前是后端节点，无需配置后端地址"
        return 1
    fi
    local url
    read -r -p "后端地址 (如 http://192.168.1.10:9772): " url
    [ -n "$url" ] || {
        _warn "未输入地址，已取消"
        return 0
    }
    do_config --backend "$url"
}

# ──────────────────── 参数解析 ────────────────────

case "${1:-menu}" in
deploy | --deploy | install | i)
    shift
    main_deploy "$@"
    ;;
deps | --deps | install-deps)
    install_deps_only
    ;;
config | cf)
    shift
    do_config "$@"
    ;;
clean | --clean | c) do_clean ;;
start | --start | s) do_start ;;
stop | --stop | x) do_stop ;;
restart | --restart | r) do_restart ;;
status | --status | st) do_status ;;
logs | --logs | l) do_logs ;;
psql | p) do_psql ;;
menu | -m | --menu) menu_main ;;
-h | --help | help) print_usage ;;
*)
    echo "未知子命令: $1" >&2
    echo "使用 'witty-ub manager --help' 查看帮助" >&2
    exit 1
    ;;
esac
