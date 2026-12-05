#!/bin/bash
# =============================================================================
# user_start.sh — OBS Web App（端口 8082）启动脚本
# -----------------------------------------------------------------------------
# 由 project/start.sh 在容器启动时调用。
# 启动对象：src/obs/server.py（OBS 文件托管 + /video 视频流 二合一，FastAPI）
# 规范参考：systemreadme.md / skill hermit-ports、hermit-logging
#
# 行为：
#   1. 准备 obs/ obs_shards/ logs/ 运行目录
#   2. 若 8082 已有健康实例则跳过，避免重复启动
#   3. 后台启动应用，全部启动日志写入 logs/start.log
#   4. 轮询 /health 直到就绪（最多 30s），输出结果
# =============================================================================
set -u

PROJECT_DIR="/home/agent/.claude/workspace/project"
cd "$PROJECT_DIR" || exit 1

mkdir -p logs obs obs/.chunks obs_shards
LOG_FILE="$PROJECT_DIR/logs/start.log"
PORT=8082

log() {
    echo "[$(date '+%Y-%m-%d %H:%M:%S')] [user_start] $*" | tee -a "$LOG_FILE"
}

log "===== OBS web app 启动流程开始 (port $PORT) ====="

# 已有健康实例则不重复启动
if curl -sf -m 3 "http://127.0.0.1:${PORT}/health" > /dev/null 2>&1; then
    log "检测到 8082 已有健康实例，跳过启动。"
    log "===== 启动流程结束（已就绪）====="
    exit 0
fi

if [ ! -f src/obs/server.py ]; then
    log "[ERROR] 未找到 src/obs/server.py，终止启动。"
    exit 1
fi

log "启动: python3 src/obs/server.py (PORT=$PORT UPLOAD_DIR=obs HLS_DIR=obs_shards LOG_DIR=logs)"
# 优先使用项目挂载的静态 ffmpeg/ffprobe（bin/），使 HLS 转码与视频时长探测可用。
# 只接受挂载目录内的可执行文件；配置失效时回退到项目 bin/，绝不静默使用系统 ffmpeg。
FFMPEG_DIR="${FFMPEG_DIR:-$PROJECT_DIR/bin}"
FFMPEG_BIN="${FFMPEG_BIN:-$FFMPEG_DIR/ffmpeg}"
FFPROBE_BIN="${FFPROBE_BIN:-$FFMPEG_DIR/ffprobe}"
if [ ! -x "$FFMPEG_BIN" ] || [ ! -x "$FFPROBE_BIN" ]; then
    FFMPEG_DIR="$PROJECT_DIR/bin"
    FFMPEG_BIN="$FFMPEG_DIR/ffmpeg"
    FFPROBE_BIN="$FFMPEG_DIR/ffprobe"
    log "[WARN] 配置的 ffmpeg/ffprobe 不可执行，回退到挂载目录: $FFMPEG_DIR"
fi
if [ ! -x "$FFMPEG_BIN" ] || [ ! -x "$FFPROBE_BIN" ]; then
    log "[ERROR] 未找到可执行 ffmpeg/ffprobe: $FFMPEG_BIN / $FFPROBE_BIN"
    exit 1
fi
FFMPEG_DIR="$(dirname "$FFMPEG_BIN")"
if [ "$(dirname "$FFPROBE_BIN")" != "$FFMPEG_DIR" ]; then
    log "[ERROR] ffmpeg/ffprobe 必须在同一挂载目录: $FFMPEG_BIN / $FFPROBE_BIN"
    exit 1
fi
for pair in "ffmpeg:$FFMPEG_BIN" "ffprobe:$FFPROBE_BIN"; do
    name="${pair%%:*}"
    path="${pair#*:}"
    real="$(readlink -f "$path" 2>/dev/null || true)"
    case "$real" in
        "$PROJECT_DIR"/*) ;;
        *) log "[ERROR] $name 不在挂载目录 $PROJECT_DIR 内: $path -> ${real:-<unresolved>}"; exit 1 ;;
    esac
    "$path" -version >/dev/null 2>&1 || { log "[ERROR] $name 无法运行: $path"; exit 1; }
done
case ":$PATH:" in
    *":$FFMPEG_DIR:"*) ;;
    *) export PATH="$FFMPEG_DIR:$PATH" ;;
esac
export FFMPEG_BIN FFPROBE_BIN
log "已启用挂载 ffmpeg: $FFMPEG_BIN (ffprobe: $FFPROBE_BIN)"
# 幂等安装依赖（重建容器后不依赖镜像层里的 pip 包）
python3 -m pip install -q --break-system-packages -r requirements.txt >> logs/pip_boot.log 2>&1 || true
# 页面里的接口主机候选：第一项必须是**手机/电视也能访问的地址**。
# 原来是 http://localhost:19082，手机打开时会连到手机自己 → ERR_ADDRESS_UNREACHABLE。
export SITE_NAME="ocs"
# 重建后必须保留的身份与对外地址：这些值以前只在旧容器 env 里，重建就丢。
# 代码虽有 SITE_NAME/url_head 回退，但显式写进启动脚本才不会随重建漂移。
export OCS_SERVER_NAME="ocs"
export OCS_PUBLIC_BASE="https://ocs.dimond.top"
export URL_HEAD="https://ocs.dimond.top"
# 电视注册表唯一来源固定为 OCS 公网；19086 也读这里，不要改成各自的内网地址。
export OCS_TV_PUBLIC_BASE="https://ocs.dimond.top"
# 旧容器手工 env；重建后 control 不会重新注入，这里用默认值锁住（R32 行为）。
export HLS_CRON_ENABLED="${HLS_CRON_ENABLED:-1}"
export HLS_TIMEOUT_SECONDS="${HLS_TIMEOUT_SECONDS:-180}"
# 内网地址只读宿主机任务每分钟更新的 lan_base.txt；不再写死 192.168.0.209
LAN_BASE="$(cat "$PROJECT_DIR/lan_base.txt" 2>/dev/null | tr -d '\r\n')"
export OCS_LOCAL_BASE="${LAN_BASE:-}"
export OCS_FALLBACK_BASE="https://ocs.dimond.top"
PORT="$PORT" UPLOAD_DIR="obs" HLS_DIR="obs_shards" LOG_DIR="logs" \
    OCS_LOCAL_BASE="$OCS_LOCAL_BASE" OCS_FALLBACK_BASE="$OCS_FALLBACK_BASE" \
    nohup python3 src/obs/server.py >> "$LOG_FILE" 2>&1 &
PID=$!
log "obs server 已启动，PID=$PID"

# 等待就绪
READY=0
for i in $(seq 1 30); do
    if curl -sf -m 3 "http://127.0.0.1:${PORT}/health" > /dev/null 2>&1; then
        READY=1
        break
    fi
    sleep 1
done

if [ "$READY" = "1" ]; then
    log "健康检查通过: http://127.0.0.1:${PORT}/health (耗时 ${i}s)"
    log "OBS 文件托管首页: http://127.0.0.1:${PORT}/"
    log "视频流页面: http://127.0.0.1:${PORT}/video"
    log "===== 启动流程结束（成功）====="
else
    log "[ERROR] 8082 在 30s 内未通过健康检查，请查看 logs/start.log 末尾输出。"
    log "===== 启动流程结束（失败）====="
    exit 1
fi
