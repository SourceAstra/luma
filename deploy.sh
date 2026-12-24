#!/bin/bash
# 寻知 · Luma 一键部署 / 调试入口：
#   ./deploy.sh                                  部署或重启后台服务（默认 127.0.0.1:8787）
#   ./deploy.sh status                           健康检查（打印 /api/v1/health JSON）
#   ./deploy.sh stop                             停止本工作区在该端口的服务
#   ./deploy.sh 8798                             指定端口部署，便于多实例调试
#   ./deploy.sh 8798 --data-dir /tmp/luma-test   指定数据目录（建议绝对路径；不碰真实 .data）
# Luma 前端是免构建的静态单文件，因此无需前端构建环节。
set -euo pipefail

LUMA_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
DEFAULT_PORT=8787
PORT=$DEFAULT_PORT
ACTION=deploy
DATA_DIR_ARG=()

usage() {
    printf '%s\n' '用法 ./deploy.sh [deploy|status|stop] [PORT] [--data-dir 目录]'
}

while (($#)); do
    case "$1" in
        deploy|status|stop) ACTION="$1" ;;
        --data-dir=*) DATA_DIR_ARG=(--data-dir "${1#*=}") ;;
        --data-dir)
            (($# >= 2)) || { printf -- '--data-dir 需要一个目录参数\n' >&2; exit 1; }
            DATA_DIR_ARG=(--data-dir "$2")
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            if [[ "$1" =~ ^[1-9][0-9]{0,4}$ ]] && (( $1 <= 65535 )); then
                PORT="$1"
            else
                printf '未知参数 %s\n' "$1" >&2
                exit 1
            fi
            ;;
    esac
    shift
done

LOG_DIR="$LUMA_ROOT/logs"
LUMA_LOG="$LOG_DIR/luma.log"
URL="http://127.0.0.1:${PORT}"

# 只认本工作区启动的实例（cwd 在项目根或 backend/，或 PYTHONPATH 指向本项目 backend），
# 且命令行为 `python3 .../server.py`；--port 未显式给出时按默认端口 8787 归属。
find_workspace_pids() {
    local pid cwd port i
    local -a argv=()
    for pid in $(pgrep -f '^python3(\.[0-9]+)? (.*/)?server\.py( |$)' || true); do
        cwd=$(readlink "/proc/$pid/cwd" 2>/dev/null) || continue
        if [[ "$cwd" != "$LUMA_ROOT" && "$cwd" != "$LUMA_ROOT/backend" ]]; then
            tr '\0' '\n' < "/proc/$pid/environ" 2>/dev/null | grep -q "^PYTHONPATH=$LUMA_ROOT/backend" || continue
        fi
        port=$DEFAULT_PORT
        mapfile -t argv < <(tr '\0' '\n' < "/proc/$pid/cmdline" 2>/dev/null)
        for (( i = 3; i < ${#argv[@]} - 1; i++ )); do
            [[ "${argv[$i]}" == '--port' ]] && port=${argv[$((i + 1))]}
        done
        [[ "$port" == "$PORT" ]] && printf '%s\n' "$pid"
    done
}

stop_workspace() {
    local pid attempt
    local -a pids=()
    mapfile -t pids < <(find_workspace_pids)
    if ((${#pids[@]} == 0)); then
        return
    fi
    for pid in "${pids[@]}"; do
        kill "$pid" 2>/dev/null || true
    done
    for (( attempt = 0; attempt < 15; attempt++ )); do
        if [[ -z "$(find_workspace_pids)" ]]; then
            return
        fi
        sleep 1
    done
    printf '%s\n' '服务尚未停止，请检查日志。' >&2
    return 1
}

health() {
    curl --noproxy '*' --max-time 2 -fsS "$URL/api/v1/health"
}

if [[ "$ACTION" == status ]]; then
    health && printf '\n'
    exit $?
fi

mkdir -p "$LOG_DIR"
exec 8>"$LOG_DIR/deploy.lock"
if ! flock -n 8; then
    printf '%s\n' '已有部署或停止操作正在执行。' >&2
    exit 1
fi

if [[ "$ACTION" == stop ]]; then
    stop_workspace
    exit 0
fi

stop_workspace

(
    cd "$LUMA_ROOT/backend"
    exec 8>&-
    exec nohup python3 server.py --host 127.0.0.1 --port "$PORT" "${DATA_DIR_ARG[@]}" >>"$LUMA_LOG" 2>&1
) &
luma_pid=$!

for (( attempt = 0; attempt < 30; attempt++ )); do
    if ! kill -0 "$luma_pid" 2>/dev/null; then
        break
    fi
    if result=$(health 2>/dev/null) && [[ "$result" == *'"app":"luma"'* ]] && kill -0 "$luma_pid" 2>/dev/null; then
        printf 'Luma %s/\n日志 %s\n' "$URL" "$LUMA_LOG"
        exit 0
    fi
    sleep 1
done
printf 'Luma 未就绪，日志 %s\n' "$LUMA_LOG" >&2
tail -n 20 "$LUMA_LOG" >&2
exit 1
