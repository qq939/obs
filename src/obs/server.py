# 服务对外访问地址前缀（站点域名，用于服务端生成的静态链接与示例文字）
#   - 站点域名：https://ocs.dimond.top（反代终止 TLS；http 会 301 跳转到 https）
#     = 宿主机 http://localhost:19082 = 容器内 http://localhost:8082
#   - 网页端的「上传/下载」动作只用当前页面 origin：LAN 打开即 LAN，公网域名打开即公网
# 使用位置：
#   - 首页「文件托管」curl 上传示例、文件列表下载链接前缀、上传成功响应文本、启动日志示例
import os
import mimetypes
import signal

# 可用环境变量 URL_HEAD 覆盖（部署到别的机器时指向本机地址，例如 http://192.168.0.201:8080）
url_head = os.environ.get("URL_HEAD", "https://ocs.dimond.top").rstrip("/")
import time
import shutil
import json
import uuid
import zipfile
import asyncio
import threading
import subprocess
import re
import ipaddress
from datetime import datetime, timedelta, timezone
from contextlib import asynccontextmanager, suppress
from typing import List, Optional, Dict
from urllib.parse import quote, unquote, urlencode
import urllib.parse as urllib_parse
import urllib.request as urllib_request
from concurrent.futures import ThreadPoolExecutor
from html import escape as html_escape

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, UploadFile, File, Request, HTTPException, Query
from fastapi.responses import HTMLResponse, FileResponse, Response, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv
import uvicorn
import aiofiles
from contextlib import asynccontextmanager
import hashlib
import downloader            # 同目录模块（server.py 是脚本启动，目录本身就在 sys.path 上）
import base64

# 视频相关配置
HLS_DIR = os.environ.get("HLS_DIR", "obs_shards")
video_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="video_worker")

# 加载环境变量
load_dotenv()
load_dotenv("env")
load_dotenv("asset/.env")

# 服务器配置
# PORT 默认 8082：容器内 Web App 统一端口（可用环境变量覆盖）
PORT = int(os.environ.get("PORT", 8082))
UPLOAD_DIR = os.environ.get("UPLOAD_DIR", "obs")
# 日志目录（全局参数；docker-compose 挂载到主机 logs/，容器内为 /app/logs）
# 使用位置：log_line() 拼接 {LOG_DIR}/server.log；lifespan 启动日志打印 logs dir
LOG_DIR = os.environ.get("LOG_DIR", "logs")


def log_line(message: str) -> None:
    """把带时间戳的一行追加写入 {LOG_DIR}/server.log，同时打到标准输出（便于 docker logs 查看）。
    写文件失败不影响业务。
    使用位置：lifespan 启动；upload_init / upload_chunk / upload_complete / upload_file_put / upload_file_form 的成功与失败分支"""
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {message}"
    print(line, flush=True)
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(os.path.join(LOG_DIR, "server.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass

# 全局性能参数（使用位置见行内注释）
# MAX_UPLOAD_SIZE: 上传大小限制（None 表示无限制）
# 使用位置：upload_file_form 写入循环累计判断；upload_file_put 流式写入累计判断
MAX_UPLOAD_SIZE = None
# UPLOAD_CHUNK_SIZE: 表单上传读取分片大小（10MB）
# 使用位置：upload_file_form 读取循环
UPLOAD_CHUNK_SIZE = 10 * 1024 * 1024
# ---------------------------------------------------------------------------
# 文件夹上传（暂存 → 打包 zip → 清理源目录）
# ---------------------------------------------------------------------------
# FOLDER_STAGING_ROOT: 暂存根目录（位于 UPLOAD_DIR 下；点开头，首页列表不展示）
#   使用位置：_staging_root / _staging_dir / _enforce_staging_quota
FOLDER_STAGING_ROOT = ".folder-staging"
# FOLDER_STAGING_LIMIT: 暂存区总容量上限，默认 200GB（可用环境变量覆盖）
#   使用位置：_enforce_staging_quota
FOLDER_STAGING_LIMIT = int(os.environ.get("FOLDER_STAGING_LIMIT", 200 * 1024 ** 3))
# FOLDER_ACTIVE_GRACE_SECONDS: 最近 N 秒内仍有更新的会话视为「活跃」，配额清理时绝不删除
#   使用位置：_cleanup_candidates
FOLDER_ACTIVE_GRACE_SECONDS = int(os.environ.get("FOLDER_ACTIVE_GRACE_SECONDS", 600))
# 打包任务状态表 folder_id -> {status, zip_name, ...}
#   使用位置：/api/folder/{id}/zip、/api/folder/{id}/zip/status、_run_pack_job
_folder_jobs: Dict[str, dict] = {}
_folder_jobs_lock = threading.Lock()
# RANGE_DOWNLOAD_CHUNK_SIZE: Range 分片下载时的单次读取分片大小（10MB）
# 使用位置：download_file -> iterfile(chunk_size=...)
RANGE_DOWNLOAD_CHUNK_SIZE = 10 * 1024 * 1024
# STREAM_DOWNLOAD_CHUNK_SIZE: 完整流式下载分片大小（40MB）
# 使用位置：download_file 无 Range 分支的 StreamingResponse 生成器
STREAM_DOWNLOAD_CHUNK_SIZE = 40 * 1024 * 1024
# UVICORN 运行参数
# 使用位置：__main__ 中的 uvicorn.run(...)
UVICORN_CONFIG = {
    "limit_concurrency": 1000,
    # 0/None 禁用请求总数上限；旧值 10000 会让服务在累计请求后自行退出。
    "limit_max_requests": None,
    "timeout_keep_alive": 300,
    "backlog": 2048,
}
def get_upload_dir() -> str:
    return os.environ.get("UPLOAD_DIR", UPLOAD_DIR)

def get_chunk_dir() -> str:
    return os.path.join(get_upload_dir(), ".chunks")

# 软删除回收站目录（位于 UPLOAD_DIR 下，首页/视频列表均不展示）
TRASH_DIRNAME = os.environ.get("TRASH_DIRNAME", "delete")

def get_trash_dir() -> str:
    return os.path.join(get_upload_dir(), TRASH_DIRNAME)

def unique_trash_path(upload_dir: str, rel_name: str) -> str:
    """在 <upload_dir>/delete/ 下算一个不冲突的目标路径（同名自动加时间戳后缀）。"""
    trash_root = os.path.join(upload_dir, TRASH_DIRNAME)
    rel_name = (rel_name or "").replace("\\", "/").lstrip("/")
    target = os.path.join(trash_root, rel_name)
    os.makedirs(os.path.dirname(target) or trash_root, exist_ok=True)
    if not os.path.exists(target):
        return target
    stem, ext = os.path.splitext(target)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    candidate = f"{stem}.{stamp}{ext}"
    n = 1
    while os.path.exists(candidate):
        candidate = f"{stem}.{stamp}-{n}{ext}"
        n += 1
    return candidate

def get_hls_dir() -> str:
    return os.environ.get("HLS_DIR", HLS_DIR)

# ============================================================================
# 视频相关辅助函数
# ============================================================================

VIDEO_EXTS = {".mp4", ".webm", ".ogv", ".mov", ".m4v", ".mkv"}
# 媒体策略：只有 MKV 走 HLS；MP4/M4V/MOV 走 faststart 副本。
HLS_EXTS = {".mkv"}
FASTSTART_EXTS = (".mp4", ".m4v", ".mov")
FASTSTART_DIRNAME = os.environ.get("FASTSTART_DIRNAME", ".faststart")
FASTSTART_TIMEOUT = int(os.environ.get("FASTSTART_TIMEOUT", "1800"))


def is_hls_candidate(filename: str) -> bool:
    return os.path.splitext(filename or "")[1].lower() in HLS_EXTS

# ---------------------------------------------------------------------------
# HLS 生成配置（全局参数，使用位置见行内注释）
# ---------------------------------------------------------------------------
# HLS_GEN_VERSION: 产物版本号，写入 hls/<name>/meta.json；hls_exists 会用它与源文件 size 校验，
#   版本号递增（或源文件被替换）会让旧产物自动失效并按需重新生成。
#   R36: 7——分片 3s；旧产物不批量重压，只在播放/构建时重建。
#   使用位置：hls_exists 校验、write_hls_meta 写入
HLS_GEN_VERSION = 7
# HLS_VERSION_MARK: 记录上次生成时的版本；版本变化时跳过启动全量扫描。
HLS_VERSION_MARK = os.environ.get(
    "HLS_VERSION_MARK", os.path.join("logs", "hls_gen_version.json"))
# HLS_SEGMENT_BYTES: 单个 TS 分片目标大小 4MiB（GOP 对齐，实际略有浮动）
#   使用位置：build_hls_args 的 -hls_segment_size
HLS_SEGMENT_BYTES = 4 * 1024 * 1024
# HLS_TIMEOUT_SECONDS: 单个视频生成 HLS 的硬超时。R32：超过 3 分钟即判 slow_timeout，
#   杀掉当前 ffmpeg、持久化标记，之后自动扫描永久跳过（只能手动重置）。
#   使用位置：_do_generate_hls 的 asyncio.wait_for / hls_slow_timeout_* / 状态 API
HLS_TIMEOUT_SECONDS = int(os.environ.get("HLS_TIMEOUT_SECONDS", "180"))
# R32：slow_timeout 持久化文件（相对启动目录；NFS/9p 上也只写这一份小 JSON）
HLS_SLOW_TIMEOUT_STATE_PATH = os.environ.get(
    "HLS_SLOW_TIMEOUT_STATE", os.path.join("logs", "hls_slow_timeout.json"))
# 全量 HLS 默认开启；页面开关仍可关闭，状态持久化到 logs/hls_cron.json
HLS_CRON_ENABLED = os.environ.get("HLS_CRON_ENABLED", "1").lower() not in ("0", "false", "no")
# 运行时开关状态文件（相对启动目录，user_start.sh 会 cd 到项目根）
HLS_CRON_STATE_PATH = os.environ.get("HLS_CRON_STATE", os.path.join("logs", "hls_cron.json"))
HLS_CRON_HOUR = int(os.environ.get("HLS_CRON_HOUR", 4))
HLS_CRON_MINUTE = int(os.environ.get("HLS_CRON_MINUTE", 0))
HLS_CRON_TZ = os.environ.get("HLS_CRON_TZ", "Asia/Shanghai")
# HLS_CRON_TICK_SECONDS: 轮询粒度；30s 足以在 04:00 那一分钟内命中
#   使用位置：_hls_cron_loop 的 asyncio.sleep
HLS_CRON_TICK_SECONDS = 30

# 已触发日期键（'YYYY-MM-DD'，本地时区），保证每天只跑一次
#   使用位置：hls_cron_tick
_hls_cron_last_key: Optional[str] = None
# per-name 生成锁：同一视频并发请求只跑一次 ffmpeg
#   使用位置：_get_hls_lock / generate_hls
HLS_LOCKS: Dict[str, asyncio.Lock] = {}
_HLS_LOCKS_GUARD = threading.Lock()
# R32：全局只允许 1 路 ffmpeg（串行/限并发）；手动 /api/hls/build 与全量扫描共用。
HLS_GENERATION_SEMAPHORE = asyncio.Semaphore(1)
# slow_timeout 状态文件读写锁（只在事件循环线程里写，但状态 API 是并发的）
_HLS_SLOW_TIMEOUT_LOCK = threading.Lock()
# 最近一次扫描的轻量状态：/api/hls-cron 不再每次遍历整个 9p 目录（127 文件时接口会超时）
_HLS_LAST_STATUS: Dict[str, object] = {"pending": 0, "total": 0, "updated_at": None}


class HlsSlowTimeoutError(RuntimeError):
    """R32：单视频转码超过 HLS_TIMEOUT_SECONDS，已标记 forever-skip。"""


def _load_hls_slow_timeouts() -> Dict[str, dict]:
    """读取 slow_timeout 持久化标记；坏文件/不存在都按空处理。"""
    try:
        with open(HLS_SLOW_TIMEOUT_STATE_PATH, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def hls_slow_timeout_get(name: str) -> Optional[dict]:
    """某视频的 slow_timeout 标记；无标记返回 None。"""
    with _HLS_SLOW_TIMEOUT_LOCK:
        item = _load_hls_slow_timeouts().get(name)
    return item if isinstance(item, dict) else None


def hls_slow_timeout_mark(name: str, info: Optional[dict] = None) -> dict:
    """持久化 slow_timeout 标记（原子替换，避免半截 JSON）。"""
    payload = dict(info or {})
    payload.update({
        "status": "slow_timeout",
        "name": name,
        "marked_at": datetime.now(timezone.utc).isoformat(),
    })
    with _HLS_SLOW_TIMEOUT_LOCK:
        data = _load_hls_slow_timeouts()
        data[name] = payload
        d = os.path.dirname(HLS_SLOW_TIMEOUT_STATE_PATH)
        if d:
            os.makedirs(d, exist_ok=True)
        tmp = f"{HLS_SLOW_TIMEOUT_STATE_PATH}.tmp-{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, HLS_SLOW_TIMEOUT_STATE_PATH)
    return payload


def hls_slow_timeout_clear(name: Optional[str] = None) -> int:
    """手动重置：name 为空清空全部，返回清掉的条数。"""
    with _HLS_SLOW_TIMEOUT_LOCK:
        data = _load_hls_slow_timeouts()
        before = len(data)
        if name:
            data.pop(name, None)
        else:
            data = {}
        d = os.path.dirname(HLS_SLOW_TIMEOUT_STATE_PATH)
        if d:
            os.makedirs(d, exist_ok=True)
        tmp = f"{HLS_SLOW_TIMEOUT_STATE_PATH}.tmp-{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, HLS_SLOW_TIMEOUT_STATE_PATH)
    return before - len(data)


def hls_slow_timeout_snapshot() -> Dict[str, dict]:
    """给状态 API 用的快照（按标记时间倒序）。"""
    with _HLS_SLOW_TIMEOUT_LOCK:
        data = _load_hls_slow_timeouts()
    return dict(sorted(data.items(), key=lambda kv: str((kv[1] or {}).get("marked_at", "")), reverse=True))

def hls_exists(filename: str) -> bool:
    """检查 HLS 是否为「有效且与当前源文件匹配」的产物。
    需要 index.m3u8 + meta.json，且 meta.version == HLS_GEN_VERSION、meta.size == 源文件大小；
    源文件不存在（孤儿产物）或版本过期都视为未生成，交由定时任务重新生成。
    只有 MKV 有 HLS；MP4/M4V/MOV 使用 faststart，不允许 HLS 产物。"""
    if not is_hls_candidate(filename):
        return False
    d = os.path.join(get_hls_dir(), filename)
    m3u8 = os.path.join(d, "index.m3u8")
    meta_path = os.path.join(d, "meta.json")
    if not (os.path.isdir(d) and os.path.isfile(m3u8) and os.path.isfile(meta_path)):
        return False
    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
        if meta.get("version") != HLS_GEN_VERSION:
            return False
        src = os.path.join(get_upload_dir(), filename)
        if not os.path.isfile(src):
            return False
        return meta.get("size") == os.path.getsize(src)
    except Exception:
        return False

def hls_product_dir(filename: str) -> bool:
    """已存在 HLS 目录（含 index.m3u8）：旧版本也保留，按需重建，不进入全量队列。"""
    if not is_hls_candidate(filename):
        return False
    d = os.path.join(get_hls_dir(), filename)
    return os.path.isdir(d) and os.path.isfile(os.path.join(d, "index.m3u8"))


def hls_duration_sync(name: str) -> float:
    """从 HLS index.m3u8 求和 EXTINF 获取时长"""
    try:
        m3u8_path = os.path.join(get_hls_dir(), name, "index.m3u8")
        if os.path.exists(m3u8_path):
            with open(m3u8_path, "r") as f:
                content = f.read()
            matches = re.findall(r"#EXTINF:([0-9.]+)", content)
            total = sum(float(m) for m in matches if float(m) > 0)
            if total > 0:
                return total
    except Exception:
        pass
    return 0

# ---------------------------------------------------------------------------
# HLS 生成（ffmpeg）
# ---------------------------------------------------------------------------

def detect_codecs(file_path: str) -> Dict[str, Optional[str]]:
    """用 ffprobe 探测首个视频/音频编码（限制探测窗口，慢速存储上也很快）"""
    result = subprocess.run(
        ["ffprobe", "-v", "error",
         "-analyzeduration", "1000000", "-probesize", "1000000",
         "-show_entries", "stream=codec_type,codec_name",
         "-of", "json", file_path],
        capture_output=True, text=True, timeout=30
    )
    data = json.loads(result.stdout or "{}")
    video = audio = None
    for s in data.get("streams", []):
        if s.get("codec_type") == "video" and not video:
            video = s.get("codec_name")
        if s.get("codec_type") == "audio" and not audio:
            audio = s.get("codec_name")
    return {"video": video, "audio": audio}

def detect_rotation(file_path: str) -> int:
    """探测视频旋转角度（0/90/180/270）"""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream_tags=rotate:stream_side_data=rotation",
         "-of", "json", file_path],
        capture_output=True, text=True, timeout=30
    )
    data = json.loads(result.stdout or "{}")
    streams = data.get("streams", [])
    if not streams:
        return 0
    s = streams[0]
    tag = (s.get("tags") or {}).get("rotate")
    if tag:
        try:
            return int(tag)
        except (TypeError, ValueError):
            return 0
    for sd in (s.get("side_data_list") or []):
        if "rotation" in sd:
            try:
                return int(sd["rotation"])
            except (TypeError, ValueError):
                return 0
    return 0

def can_remux(src_path: str, codecs: Dict[str, Optional[str]], rotation: int) -> bool:
    """H.264 且未旋转的 MKV 可只 copy 视频流，音频单独转 AAC。
    仅 MKV 进入 HLS；MP4/M4V/MOV 走 faststart。"""
    if rotation != 0:
        return False
    if codecs.get("video") != "h264":
        return False
    return os.path.splitext(src_path)[1].lower() in HLS_EXTS

def build_hls_args(src_path: str, codecs: Dict[str, Optional[str]], rotation: int) -> List[str]:
    """构造 MKV HLS 参数（cwd=输出目录，playlist 使用相对分片名）。
    显式白名单：1 路视频 + 1 路音频；内嵌字幕/附件/字体/data/chapter 全部丢弃。"""
    args = ["-y", "-i", src_path,
            "-sn",
            "-map", "0:v:0",
            "-map", "0:a:0?",
            "-map_metadata", "-1",
            "-map_chapters", "-1"]
    common = [
        "-f", "hls",
        "-hls_time", "3",
        "-hls_list_size", "0",
        "-hls_playlist_type", "vod",
        "-hls_segment_filename", "seg-%05d.ts",
        "index.m3u8",
    ]
    if can_remux(src_path, codecs, rotation):
        args += ["-c:v", "copy"]
        args += ["-c:a", "aac", "-ac", "2", "-b:a", "128k"] if codecs.get("audio") else ["-an"]
        return args + common
    args += ["-c:v", "libx264", "-preset", "medium", "-crf", "23",
             "-pix_fmt", "yuv420p", "-vf", "scale='min(1920,iw)':-2"]
    args += ["-c:a", "aac", "-ac", "2", "-b:a", "128k"] if codecs.get("audio") else ["-an"]
    return args + common

def _get_hls_lock(name: str) -> asyncio.Lock:
    """取（或创建）某个视频专属的生成锁"""
    with _HLS_LOCKS_GUARD:
        lock = HLS_LOCKS.get(name)
        if lock is None:
            lock = asyncio.Lock()
            HLS_LOCKS[name] = lock
        return lock

async def generate_hls(name: str) -> bool:
    """为单个视频生成 HLS（幂等 + 并发去重 + 全局串行）。
    R32：带 slow_timeout 标记的视频直接跳过，绝不自动重试。"""
    async with _get_hls_lock(name):
        if hls_exists(name):
            return False
        if hls_slow_timeout_get(name):
            log_line(f"HLS 跳过 file={name}：已标记 slow_timeout，等待手动重置")
            return False
        async with HLS_GENERATION_SEMAPHORE:
            # 等锁/等并发槽期间可能已被别的请求生成，或刚刚被标记
            if hls_exists(name):
                return False
            if hls_slow_timeout_get(name):
                return False
            await _do_generate_hls(name)
            return True


async def _kill_ffmpeg_tree(proc) -> None:
    """杀掉当前 ffmpeg 及其进程组，确保超时后不留转码进程。"""
    if proc.returncode is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        with suppress(ProcessLookupError):
            proc.kill()
    with suppress(Exception):
        await asyncio.wait_for(proc.wait(), timeout=5)


async def _do_generate_hls(name: str) -> None:
    """实际执行 ffmpeg 生成：先写临时目录，成功后再原子替换到 hls/<name>/，避免半成品被读到"""
    # 用绝对路径：ffmpeg 以 cwd=tmp_dir 运行，UPLOAD_DIR 为相对路径（如 "obs"）时相对路径会解析失败
    src_path = os.path.abspath(os.path.join(get_upload_dir(), name))
    if not os.path.isfile(src_path):
        raise RuntimeError("源视频不存在")
    hls_root = get_hls_dir()
    os.makedirs(hls_root, exist_ok=True)
    tmp_dir = os.path.join(hls_root, f".tmp-{int(time.time() * 1000)}-{os.urandom(4).hex()}")
    os.makedirs(tmp_dir, exist_ok=True)
    started = time.monotonic()
    try:
        codecs, rotation = await asyncio.gather(
            asyncio.to_thread(detect_codecs, src_path),
            asyncio.to_thread(detect_rotation, src_path),
        )
        args = build_hls_args(src_path, codecs, rotation)
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", *args, cwd=tmp_dir,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=HLS_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            elapsed = time.monotonic() - started
            await _kill_ffmpeg_tree(proc)
            stat = None
            try:
                stat = os.stat(src_path)
            except OSError:
                pass
            hls_slow_timeout_mark(name, {
                "reason": "exceeded_3_minutes",
                "elapsed_seconds": round(elapsed, 3),
                "timeout_seconds": HLS_TIMEOUT_SECONDS,
                "source_size": stat.st_size if stat else None,
                "source_mtime": stat.st_mtime if stat else None,
            })
            log_line(
                f"HLS slow_timeout file={name} elapsed={elapsed:.1f}s "
                f"limit={HLS_TIMEOUT_SECONDS}s ffmpeg=killed; 后续自动转码永久跳过"
            )
            raise HlsSlowTimeoutError(f"HLS 生成超时（>{HLS_TIMEOUT_SECONDS}s），已标记 slow_timeout")
        if proc.returncode != 0:
            tail = (stderr or b"").decode("utf-8", "ignore").strip().splitlines()[-3:]
            raise RuntimeError(f"ffmpeg 退出码 {proc.returncode}: {' '.join(tail)}")
        if not os.path.isfile(src_path):
            raise RuntimeError("生成期间源视频被删除")
        if not os.path.isfile(os.path.join(tmp_dir, "index.m3u8")):
            raise RuntimeError("ffmpeg 未产出 index.m3u8")

        final_dir = os.path.join(hls_root, name)
        if os.path.isdir(final_dir):
            shutil.rmtree(final_dir, ignore_errors=True)
        os.replace(tmp_dir, final_dir)

        stat = os.stat(src_path)
        duration = await asyncio.to_thread(probe_duration_sync, src_path, name)
        segs = len([f for f in os.listdir(final_dir) if re.match(r"^seg-\d+\.ts$", f)])
        with open(os.path.join(final_dir, "meta.json"), "w", encoding="utf-8") as f:
            json.dump({
                "version": HLS_GEN_VERSION,
                "size": stat.st_size,
                "mtime": stat.st_mtime,
                "rotation": rotation,
                "duration": duration,
            }, f)
        log_line(f"HLS 生成完成 file={name} segments={segs} rotation={rotation} duration={duration:.2f}s")
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise


def _list_missing_hls() -> List[str]:
    """列出需要批量补 HLS 的视频：只含「完全没有产物」的。
    旧版本/源文件变化的产物保留在原地，等播放/构建时按需重建，避免一次全量压满 CPU。"""
    upload_dir = get_upload_dir()
    pending: List[str] = []
    try:
        for name in sorted(os.listdir(upload_dir)):
            if not is_hls_candidate(name):
                continue
            if not os.path.isfile(os.path.join(upload_dir, name)):
                continue
            if hls_slow_timeout_get(name):
                continue
            if hls_product_dir(name):
                continue
            if not hls_exists(name):
                pending.append(name)
    except OSError:
        pass
    return pending

def _count_videos() -> int:
    """统计 obs/ 下视频文件总数（阻塞 IO，调用方负责 offload）"""
    upload_dir = get_upload_dir()
    try:
        return sum(1 for n in os.listdir(upload_dir)
                   if os.path.splitext(n)[1].lower() in VIDEO_EXTS
                   and os.path.isfile(os.path.join(upload_dir, n)))
    except OSError:
        return 0

async def sweep_missing_hls(trigger: str = "manual") -> Dict[str, object]:
    """扫描并为缺 HLS 的视频串行生成（R32：全局 1 路 ffmpeg，slow_timeout 永久跳过）。"""
    pending = await asyncio.to_thread(_list_missing_hls)
    total = len(pending)
    _HLS_LAST_STATUS.update({
        "pending": total,
        "total": await asyncio.to_thread(_count_videos),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    })
    if total == 0:
        log_line(f"HLS 扫描[{trigger}]：无待处理视频（slow_timeout 跳过 {len(hls_slow_timeout_snapshot())}）")
        return {"total": 0, "pending": 0, "queue": [], "done": [], "failed": [],
                "skipped_slow_timeout": len(hls_slow_timeout_snapshot())}
    log_line(f"HLS 扫描[{trigger}]：{total} 个视频待生成（串行，1 路 ffmpeg）")
    done: List[str] = []
    failed: List[str] = []
    slow: List[str] = []
    for i, name in enumerate(pending, 1):
        try:
            ok = await generate_hls(name)
            if ok:
                done.append(name)
                log_line(f"HLS 扫描[{trigger}] [{i}/{total}] {name}: 完成")
            else:
                log_line(f"HLS 扫描[{trigger}] [{i}/{total}] {name}: 跳过（已存在或已标记）")
        except HlsSlowTimeoutError as e:
            slow.append(name)
            failed.append(name)
            log_line(f"HLS 扫描[{trigger}] [{i}/{total}] {name}: slow_timeout {e}")
        except Exception as e:
            failed.append(name)
            log_line(f"HLS 扫描[{trigger}] [{i}/{total}] {name}: 失败 {e}")
    log_line(f"HLS 扫描[{trigger}] 结束：成功 {len(done)}，失败 {len(failed)}，slow_timeout {len(slow)}")
    return {"total": total, "pending": total, "queue": pending, "done": done,
            "failed": failed, "slow_timeout": slow,
            "skipped_slow_timeout": len(hls_slow_timeout_snapshot())}


async def _hls_startup_sweep() -> None:
    """启动扫描：新视频补 HLS；HLS_GEN_VERSION 刚变化时跳过全量，旧产物按需重建。"""
    await asyncio.sleep(15)
    if not hls_cron_enabled_runtime():
        return
    if _hls_version_mark_changed():
        log_line("HLS 版本升级：旧产物按需重建，跳过启动全量扫描")
        return
    try:
        await sweep_missing_hls(trigger="startup")
    except Exception as e:
        log_line(f"HLS 启动扫描异常：{e}")


def _hls_version_mark_changed() -> bool:
    """HLS_GEN_VERSION 是否刚变过：变过就跳过启动全量扫描，旧产物按需重建。"""
    cur = str(HLS_GEN_VERSION)
    prev = None
    try:
        with open(HLS_VERSION_MARK, "r", encoding="utf-8-sig") as f:
            prev = str(json.load(f).get("version"))
    except Exception:
        prev = None
    try:
        d = os.path.dirname(HLS_VERSION_MARK)
        if d:
            os.makedirs(d, exist_ok=True)
        tmp = HLS_VERSION_MARK + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"version": cur,
                       "updated_at": datetime.now(timezone.utc).isoformat()}, f)
        os.replace(tmp, HLS_VERSION_MARK)
    except Exception:
        pass
    return prev is not None and prev != cur


def _kill_orphan_hls_ffmpeg() -> None:
    """R32：服务重启不会自动带走旧 ffmpeg；启动时清掉遗留 HLS 转码，保证全局只有 1 路。"""
    try:
        r = subprocess.run(["pkill", "-f", r"ffmpeg .* -f hls"],
                           capture_output=True, text=True, timeout=10)
        if r.returncode == 0:
            log_line("HLS 启动清理：已终止上次进程遗留的 ffmpeg")
    except Exception as e:
        log_line(f"HLS 启动清理失败（继续启动）：{e}")

# ---------------------------------------------------------------------------
# 每日定时任务：每天 04:00（HLS_CRON_TZ）检查并生成缺 HLS 的视频
# ---------------------------------------------------------------------------

def _cron_tzinfo(tz_name: str):
    """取时区对象；系统无 tzdata 时回退到固定 UTC+8（Asia/Shanghai 无夏令时）"""
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(tz_name)
    except Exception:
        return timezone(timedelta(hours=8))

def hls_cron_enabled_runtime() -> bool:
    """运行时开关：优先读状态文件；文件不存在时用环境变量（默认关闭）。"""
    try:
        with open(HLS_CRON_STATE_PATH, "r", encoding="utf-8-sig") as f:
            return bool(json.load(f).get("enabled"))
    except Exception:
        return HLS_CRON_ENABLED


def set_hls_cron_enabled(enabled: bool) -> bool:
    """写入开关状态（持久化到 logs/hls_cron.json，重启后仍生效）。"""
    d = os.path.dirname(HLS_CRON_STATE_PATH)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(HLS_CRON_STATE_PATH, "w", encoding="utf-8") as f:
        json.dump({"enabled": bool(enabled),
                   "updated_at": datetime.now(timezone.utc).isoformat()}, f)
    return bool(enabled)


def hls_cron_key(now: datetime, tz_name: str, hour: int, minute: int) -> Optional[str]:
    """若 now（带时区）落在目标时区的 hour:minute，返回该天的日期键 'YYYY-MM-DD'，否则 None。
    日期键用于「每天只触发一次」的去重。"""
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    try:
        local = now.astimezone(_cron_tzinfo(tz_name))
    except Exception:
        local = now.astimezone(timezone(timedelta(hours=8)))
    if local.hour != hour or local.minute != minute:
        return None
    return local.strftime("%Y-%m-%d")

async def hls_cron_tick() -> None:
    """定时轮询：命中 04:00 且当天未跑过，就执行一次扫描生成"""
    global _hls_cron_last_key
    if not hls_cron_enabled_runtime():
        return
    key = hls_cron_key(datetime.now(timezone.utc), HLS_CRON_TZ, HLS_CRON_HOUR, HLS_CRON_MINUTE)
    if key is None or key == _hls_cron_last_key:
        return
    _hls_cron_last_key = key
    log_line(f"每日定时任务触发：{HLS_CRON_TZ} {HLS_CRON_HOUR:02d}:{HLS_CRON_MINUTE:02d}（{key}）开始检查缺 HLS 的视频")
    try:
        await sweep_missing_hls(trigger="cron")
    except Exception as e:
        log_line(f"每日定时任务异常：{e}")

async def _hls_cron_loop() -> None:
    """后台常驻协程：按 HLS_CRON_TICK_SECONDS 轮询，命中目标时刻则触发一次"""
    log_line(f"HLS 定时任务已启动：{HLS_CRON_TZ} 每天 {HLS_CRON_HOUR:02d}:{HLS_CRON_MINUTE:02d}（{HLS_CRON_TICK_SECONDS}s 轮询）")
    while True:
        try:
            await hls_cron_tick()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log_line(f"HLS 定时任务轮询异常：{e}")
        await asyncio.sleep(HLS_CRON_TICK_SECONDS)

# 时长探测并发度（用于 /videos 首次加载时并发跑 ffprobe，避免 28 个视频串行等待）
# 使用位置：list_video_files 中的 duration_executor.map
DURATION_PROBE_WORKERS = 4
# 时长缓存：key = (绝对路径, size, mtime_ns, HLS 签名) -> duration 秒。
# 使用位置：probe_duration_sync 读/写；避免每次 /videos 重复启动 ffprobe 子进程。
_duration_cache: Dict[tuple, float] = {}
_DURATION_CACHE_LOCK = threading.Lock()
duration_executor = ThreadPoolExecutor(max_workers=DURATION_PROBE_WORKERS, thread_name_prefix="ffprobe")
# 9p 上单次 stat 约 3ms；/videos 对 127 个文件串行 stat 要 0.4s。
# 用独立小线程池并发取 size/mtime，避免和 ffprobe 抢 duration_executor。
video_stat_executor = ThreadPoolExecutor(max_workers=16, thread_name_prefix="video_stat")

def _hls_signature(name: str) -> float:
    """HLS m3u8 的 mtime（无 HLS 返回 0），用于让缓存能感知 HLS 生成/更新"""
    try:
        m3u8 = os.path.join(get_hls_dir(), name, "index.m3u8")
        return os.path.getmtime(m3u8) if os.path.exists(m3u8) else 0.0
    except OSError:
        return 0.0

def probe_duration_sync(file_path: str, name: str = "") -> float:
    """获取视频时长（秒）。结果按 (路径, size, mtime, HLS 签名) 缓存，避免重复 ffprobe。"""
    # 缓存 key：文件被替换/修改（size/mtime 变化）或 HLS 生成后自动失效
    try:
        st = os.stat(file_path)
        key = (os.path.abspath(file_path), st.st_size, st.st_mtime_ns, _hls_signature(name))
    except OSError:
        key = None
    if key is not None:
        with _DURATION_CACHE_LOCK:
            cached = _duration_cache.get(key)
        if cached is not None:
            return cached

    duration = 0.0
    # 1) 从 HLS 求和 EXTINF
    if name:
        d = hls_duration_sync(name)
        if d > 0:
            duration = d
    # 2) ffprobe 兜底
    if duration <= 0:
        try:
            result = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", file_path],
                capture_output=True, text=True, timeout=15
            )
            data = json.loads(result.stdout)
            d = float(data.get("format", {}).get("duration", 0))
            duration = d if d > 0 else 0.0
        except Exception:
            duration = 0.0

    if key is not None:
        with _DURATION_CACHE_LOCK:
            _duration_cache[key] = duration
    return duration

# ============================================================================
# 视频全量索引（logs/videos_index.json）
#   目的：视频列表/播放列表不再每次现场全量探测（大库里 ffprobe 很慢）。
#   刷新：后台线程每 10 分钟看一次，超过 VIDEO_INDEX_MAX_AGE（默认 24h）就重建；
#        和「每日 HLS 分片任务」开关完全无关，HLS 关了也照常更新。
#   自愈：list_video_files() 会把索引和真实目录合并，新文件/改过的文件才补探测。
# ============================================================================
VIDEO_INDEX_PATH = os.environ.get("VIDEO_INDEX_PATH", os.path.join(LOG_DIR, "videos_index.json"))
VIDEO_INDEX_MAX_AGE = int(os.environ.get("VIDEO_INDEX_MAX_AGE", str(24 * 3600)))
VIDEO_INDEX_TICK = int(os.environ.get("VIDEO_INDEX_TICK", "600"))
_video_index_memo = {"mtime": None, "data": {}}
_video_index_lock = threading.Lock()
_video_index_building = False


def _load_video_index() -> dict:
    """读索引（按文件 mtime 做内存缓存）。读不到/坏了就返回 {}。"""
    try:
        st = os.stat(VIDEO_INDEX_PATH)
    except OSError:
        return {}
    if _video_index_memo["mtime"] == st.st_mtime and _video_index_memo["data"]:
        return _video_index_memo["data"]
    try:
        with open(VIDEO_INDEX_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    _video_index_memo["mtime"] = st.st_mtime
    _video_index_memo["data"] = data
    return data


def _save_video_index(videos: List[dict]) -> None:
    """原子写索引（先写 .tmp 再 rename），避免读到半截文件。"""
    data = {
        "generated_at": time.time(),
        "generated_at_text": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "count": len(videos),
        "videos": videos,
    }
    try:
        os.makedirs(os.path.dirname(VIDEO_INDEX_PATH) or ".", exist_ok=True)
        tmp = VIDEO_INDEX_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, VIDEO_INDEX_PATH)
        _video_index_memo["mtime"] = None      # 下次按新文件重新读
        _video_index_memo["data"] = data
    except Exception as e:
        log_line(f"视频索引写入失败: {e}")


def build_video_index() -> dict:
    """重建索引（增量）：旧索引里同名 + 同大小 + 同 mtime 的时长直接沿用，只 probe 新/改过的。

    NAS 的 CPU 很弱（1457 个视频全量 ffprobe 要 80s），所以每天这次重建基本是「读一次目录 + 读旧索引」，
    正常情况下几乎不花 CPU。"""
    global _video_index_building
    with _video_index_lock:
        if _video_index_building:
            return _load_video_index()
        _video_index_building = True
    try:
        upload_dir = get_upload_dir()
        old = {}
        for v in (_load_video_index().get("videos") or []):
            if isinstance(v, dict) and v.get("name"):
                old[v["name"]] = v

        videos = []
        reused = 0
        try:
            names = os.listdir(upload_dir)
        except Exception:
            names = []
        for name in names:
            if os.path.splitext(name)[1].lower() not in VIDEO_EXTS:
                continue
            p = os.path.join(upload_dir, name)
            try:
                if not os.path.isfile(p):
                    continue
                st = os.stat(p)
            except OSError:
                continue
            prev = old.get(name)
            if prev and prev.get("size") == st.st_size and prev.get("mtime") == st.st_mtime:
                duration = float(prev.get("duration") or 0.0)
                reused += 1
            else:
                duration = 0.0
            videos.append({
                "name": name,
                "size": st.st_size,
                "mtime": st.st_mtime,
                "duration": duration,
                "url": f"/obs/{quote(name)}",
                "hls": f"/hls/{quote(name)}/index.m3u8",
                "hlsReady": hls_exists(name) if is_hls_candidate(name) else False,
                "hlsVersion": HLS_GEN_VERSION if is_hls_candidate(name) else 0,
                "_probe": prev is None or prev.get("size") != st.st_size or prev.get("mtime") != st.st_mtime,
            })

        need = [v for v in videos if v.pop("_probe", False)]
        if need:
            def _fill(item):
                item["duration"] = probe_duration_sync(os.path.join(upload_dir, item["name"]), item["name"])
                return item
            try:
                list(duration_executor.map(_fill, need))
            except Exception:
                pass

        _save_video_index(videos)
        log_line(f"视频索引已更新：{len(videos)} 个视频（复用 {reused}，现探测 {len(need)}）")
        return _load_video_index()
    finally:
        with _video_index_lock:
            _video_index_building = False


def video_index_age() -> float:
    """索引距上次生成多少秒；没有索引返回 -1。"""
    data = _load_video_index()
    ts = data.get("generated_at") if isinstance(data, dict) else None
    if not isinstance(ts, (int, float)):
        return -1.0
    return max(0.0, time.time() - float(ts))


def _lower_priority() -> None:
    """把当前线程的 CPU 优先级调低（Linux nice），别和播放/上传抢 NAS 那点算力。"""
    try:
        os.nice(10)
    except Exception:
        pass


async def _video_index_loop() -> None:
    """后台刷新：启动后先等 30s，之后每 10 分钟看一次，索引缺失或超过 24h 就重建（与 HLS 开关无关）。"""
    await asyncio.sleep(30)
    while True:
        try:
            age = video_index_age()
            if age < 0 or age > VIDEO_INDEX_MAX_AGE:
                await asyncio.to_thread(_lower_priority)
                await asyncio.to_thread(build_video_index)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log_line(f"视频索引刷新失败: {e}")
        await asyncio.sleep(VIDEO_INDEX_TICK)


def list_video_files() -> List[dict]:
    """列出所有视频文件 - 与 obs-video-app 格式一致。
    走「全量索引」：同名 + 同大小 + 同 mtime 直接复用索引里的时长，只有新/改过的文件才 ffprobe；
    索引与目录不一致时顺手回写，保证越用越准。"""
    upload_dir = get_upload_dir()
    idx = _load_video_index()
    cached = {}
    for v in (idx.get("videos") or []):
        if isinstance(v, dict) and v.get("name"):
            cached[v["name"]] = v

    videos = []
    stale = False
    entries = []
    try:
        with os.scandir(upload_dir) as it:
            for entry in it:
                if (os.path.splitext(entry.name)[1].lower() in VIDEO_EXTS
                        and entry.is_file()):
                    entries.append(entry)
    except Exception:
        entries = []

    def _stat_entry(entry):
        try:
            return entry.name, entry.stat()
        except OSError:
            return entry.name, None

    stat_map = {}
    if entries:
        try:
            for _name, _st in video_stat_executor.map(_stat_entry, entries):
                if _st is not None:
                    stat_map[_name] = _st
        except Exception:
            # 线程池异常时退回串行，保证列表不丢文件
            for entry in entries:
                _name, _st = _stat_entry(entry)
                if _st is not None:
                    stat_map[_name] = _st

    for entry in entries:
        name = entry.name
        st = stat_map.get(name)
        if st is None:
            continue
        old = cached.get(name)
        same = bool(old and old.get("size") == st.st_size and old.get("mtime") == st.st_mtime)
        hls_ok = is_hls_candidate(name)
        if same:
            duration = float(old.get("duration") or 0.0)
            # 只有 MKV 有 HLS；版本变化时缓存必须失效。
            hls_ready = bool(old.get("hlsReady")) if (
                hls_ok and old.get("hlsVersion") == HLS_GEN_VERSION
            ) else (hls_exists(name) if hls_ok else False)
        else:
            duration = None      # 新文件/改过 → 下面补探测
            hls_ready = hls_exists(name) if hls_ok else False
            stale = True
        videos.append({
            "name": name,
            "size": st.st_size,
            "mtime": st.st_mtime,
            "duration": duration,
            "url": f"/obs/{quote(name)}",
            "hls": f"/hls/{quote(name)}/index.m3u8",
            "hlsReady": hls_ready,
            "hlsVersion": HLS_GEN_VERSION if hls_ok else 0,
        })

    if len(cached) != len(videos):
        stale = True

    need = [v for v in videos if v["duration"] is None]
    if need:
        def _fill(item):
            item["duration"] = probe_duration_sync(os.path.join(upload_dir, item["name"]), item["name"])
            return item
        try:
            list(duration_executor.map(_fill, need))
        except Exception:
            for v in need:
                if v["duration"] is None:
                    v["duration"] = 0.0
    for v in videos:
        if v["duration"] is None:
            v["duration"] = 0.0

    if stale and not _video_index_building:
        try:
            _save_video_index(videos)
        except Exception:
            pass
    return videos

def get_video_static_dir() -> str:
    """获取 video_static 目录的绝对路径"""
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "video_static")

# 内存存储 Notice 内容
NOTICE_CONTENT = ""
NOTICE_LOCK = asyncio.Lock()

# 上传会话管理器（存储分片哈希和总体哈希）（使用位置：upload_init, upload_chunk, upload_complete, upload_status）
# 结构：{
#   "chunk_hashes": {0: "hash0", 1: "hash1", ...},
#   "overall_hash": "hash",
#   "overall_hash_computed": False,
#   "file_hash_obj": hashlib sha256 object,
#   "total_chunks": int,
#   "uploaded_chunks": set
# }
upload_sessions: Dict[str, dict] = {}
SESSION_LOCK = threading.Lock()

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: capture env-config to app.state (isolation per server instance)
    app.state.upload_dir = os.environ.get("UPLOAD_DIR", UPLOAD_DIR)
    app.state.chunk_dir = os.path.join(app.state.upload_dir, ".chunks")
    os.makedirs(app.state.upload_dir, exist_ok=True)
    os.makedirs(app.state.chunk_dir, exist_ok=True)
    os.makedirs(get_hls_dir(), exist_ok=True)
    # 启动日志落盘（供主机 logs/server.log 查看）
    log_line(f"OBS web app running on port {PORT} (obs dir: {app.state.upload_dir}, logs dir: {LOG_DIR})")
    # 电视注册表：重启后先从磁盘恢复，避免等电视下一次 5 分钟心跳造成离线空窗
    try:
        _ensure_tv_registry_loaded()
    except Exception as exc:
        log_line("[cast] 启动加载电视注册表失败：%s" % exc)
    try:
        _start_server_announcer()
    except Exception as exc:
        log_line("[servers] 启动公网注册线程失败：%s" % exc)
    # 启动每日 04:00 的 HLS 检查任务（每天检查缺 HLS 的视频并生成分片）
    # R32：HLS 全量默认开启。定时循环始终启动，运行时开关关闭时它只是空转（30s/次），
    # 这样首页开关无需重启服务即可生效；启动后再做一次全量补扫（串行）。
    _kill_orphan_hls_ffmpeg()
    cron_task = asyncio.create_task(_hls_cron_loop())
    startup_hls_task = asyncio.create_task(_hls_startup_sweep()) if hls_cron_enabled_runtime() else None
    # 视频全量索引：与 HLS 开关无关，每天必刷
    index_task = asyncio.create_task(_video_index_loop())
    # 磁力下载：libtorrent 跑在进程内（不再依赖外部 aria2 守护进程）
    downloader.configure(DL_ROOT, app.state.upload_dir)
    downloader.set_logger(log_line)
    downloader.start_loop()
    # DLNA 投屏接收端：默认关；DLNA_RECEIVER=1 才起。起不来只记日志，不影响其它功能。
    if DLNA_RECEIVER_ENABLED:
        try:
            _start_dlna_receiver()
            log_line("[dlna] 接收端已启动 name=%s port=%d" % (DLNA_NAME, DLNA_PORT))
        except Exception as exc:
            log_line("[dlna] 接收端启动失败（其它功能不受影响）：%s" % exc)
    yield
    _stop_dlna_receiver()
    # Shutdown：取消定时任务
    for t in (cron_task, startup_hls_task, index_task):
        if t is not None:
            t.cancel()
            with suppress(asyncio.CancelledError):
                await t
    log_line("OBS web app shutting down")

app = FastAPI(lifespan=lifespan)

# 跨域：上传/接口只走当前页面 origin；保留 CORS 配置兼容旧客户端。
# 不放开 CORS，分片上传的预检（PUT + X-Chunk-SHA256）会被浏览器拦截。
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)

# WebSocket 连接管理器
class ConnectionManager:
    def __init__(self):
        self.active_connections: List[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)
        print(f"WebSocket Client connected: {websocket.client}", flush=True)

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)
            print(f"WebSocket Client disconnected: {websocket.client}", flush=True)

    async def broadcast(self, message: str, exclude: Optional[WebSocket] = None):
        print(f"Broadcasting update to {len(self.active_connections)} clients", flush=True)
        send_tasks = []
        for connection in self.active_connections:
            if connection != exclude:
                send_tasks.append(connection.send_text(message))
        
        if send_tasks:
            results = await asyncio.gather(*send_tasks, return_exceptions=True)
            for result in results:
                if isinstance(result, Exception):
                    print(f"Failed to send update to client: {result}", flush=True)

manager = ConnectionManager()

# --- Helper Functions ---

async def get_notice():
    global NOTICE_CONTENT
    return NOTICE_CONTENT

async def update_notice(content: str):
    global NOTICE_CONTENT
    async with NOTICE_LOCK:
        NOTICE_CONTENT = content
    return True

# --- Routes ---

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        # 发送初始化内容
        current_content = await get_notice()
        await websocket.send_text(json.dumps({"type": "init", "content": current_content}))
        
        while True:
            data = await websocket.receive_text()
            try:
                message = json.loads(data)
                msg_type = message.get("type")
                
                if msg_type == "update":
                    new_content = message.get("content", "")
                    await update_notice(new_content)
                    print(f"Notice updated by {websocket.client}. Length: {len(new_content)}", flush=True)
                    # 广播给其他客户端
                    broadcast_msg = json.dumps({"type": "update", "content": new_content})
                    await manager.broadcast(broadcast_msg, exclude=websocket)
                    
                elif msg_type == "reset":
                    default_text = ""
                    await update_notice(default_text)
                    print(f"Notice reset by {websocket.client}", flush=True)
                    # 广播给所有客户端
                    broadcast_msg = json.dumps({"type": "update", "content": default_text})
                    await manager.broadcast(broadcast_msg)
                    
            except json.JSONDecodeError:
                print(f"Invalid JSON received from {websocket.client}", flush=True)
            except Exception as e:
                print(f"Error processing message from {websocket.client}: {e}", flush=True)
                
    except WebSocketDisconnect:
        manager.disconnect(websocket)
    except Exception as e:
        print(f"WebSocket Handler Error: {e}", flush=True)
        manager.disconnect(websocket)

@app.api_route("/api/net", methods=["GET", "HEAD"])
async def api_net():
    """返回本机当前内网地址，供 OCS App 服务列表刷新。

    宿主机任务写 lan_base.txt 后立即以文件为准（每次请求都重读，不缓存旧 IP）；
    文件缺失时才回源公网 /api/servers，再退回本机最近一次上报值。
    不读固定 IP、不扫网段。
    """
    name = _server_name()
    lan_base = _read_lan_base()
    source = "local_file"
    rec = {}
    if not lan_base:
        servers = await asyncio.to_thread(_fetch_public_servers)
        me = next((s for s in servers if s.get("name") == name), None)
        if me is None:
            me = next((s for s in servers if s.get("public_base") == _server_public_base()), None)
        rec = me or (dict(_SERVER_SELF) if _SERVER_SELF.get("name") == name else _server_identity())
        lan_base = str(rec.get("lan_base") or "").strip()
        source = "public_registry" if me else "self_announce"
    parsed = urllib_parse.urlparse(lan_base)
    return JSONResponse({
        "ok": bool(lan_base),
        "name": name,
        "lan_base": lan_base,
        "host": parsed.hostname or "",
        "port": parsed.port or (443 if parsed.scheme == "https" else 80),
        "public_base": rec.get("public_base") or _server_public_base(),
        "version": rec.get("version") or _SERVER_VERSION,
        "source": source,
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    })


@app.get("/api/env-check")
async def env_check():
    """冒烟/诊断用：只暴露非敏感运行配置，确认重建后 env 没丢。"""
    keys = ["SITE_NAME", "OCS_SERVER_NAME", "OCS_PUBLIC_BASE",
            "OCS_TV_PUBLIC_BASE", "OCS_LOCAL_BASE", "URL_HEAD",
            "HLS_CRON_ENABLED", "HLS_TIMEOUT_SECONDS",
            "FFMPEG_BIN", "FFPROBE_BIN"]
    return JSONResponse({k: os.environ.get(k) for k in keys})


@app.api_route("/health", methods=["GET", "HEAD"])
async def health():
    # HEAD 也要支持：面板/其它服务用 HEAD 探活，只注册 GET 会返回 405
    # 轻量健康探针：不触碰上传目录/视频解码等重资源，供 docker-compose healthcheck 探测
    return {"status": "ok"}

# ============================================================================
# 平台接口：/ask/claude —— 向 Claude 提问
# 规范（systemreadme.md 核心一/二）：所有 Claude 调用统一走 run_claude.js，
# 这样问答才会记录到 logs/agent_tui.log。禁止直接调用 claude CLI。
# 编码识别：q 含空格或长度 < 50 -> URL 解码；否则 -> base64 解码。
# 成功 200 纯文本；失败 500 + 错误信息。
# ============================================================================
WORKSPACE_DIR = os.environ.get("WORKSPACE_DIR", "/home/agent/.claude/workspace/project")
ASK_TIMEOUT_SECONDS = int(os.environ.get("ASK_TIMEOUT_SECONDS", 3600))

def _decode_question(q: str) -> str:
    """按平台规范识别 q 的编码方式并解码。"""
    if " " in q or len(q) < 50:
        return unquote(q)
    try:
        return base64.b64decode(q).decode("utf-8")
    except Exception:
        return unquote(q)

async def _run_claude(question: str):
    """spawn node run_claude.js，返回 (status_code, text)。"""
    msg_b64 = base64.b64encode(question.encode("utf-8")).decode("ascii")
    run_claude = os.path.join(WORKSPACE_DIR, "run_claude.js")
    if not os.path.exists(run_claude):
        return 500, f"run_claude.js not found at {run_claude}"
    env = {
        **os.environ,
        "ANTHROPIC_DISABLE_PREFLIGHT": "1",
        "CLAUDE_CAPTURE_STDIO": "1",
        "CLAUDE_MSG": msg_b64,
        "CLAUDE_PERMISSION_MODE": os.environ.get("CLAUDE_PERMISSION_MODE", "bypassPermissions"),
    }
    try:
        proc = await asyncio.create_subprocess_exec(
            "node", run_claude,
            cwd=WORKSPACE_DIR,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
    except Exception as e:
        return 500, f"spawn error: {e}"
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=ASK_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        with suppress(Exception):
            proc.kill()
        return 504, "Request timeout"
    if proc.returncode == 0:
        return 200, out.decode("utf-8", "replace").strip()
    return 500, (err.decode("utf-8", "replace").strip() or f"Exit code: {proc.returncode}")

@app.api_route("/ask/claude", methods=["GET", "POST"])
async def ask_claude(request: Request):
    q: Optional[str] = request.query_params.get("q")
    if request.method == "POST":
        raw = await request.body()
        if raw:
            body_text = raw.decode("utf-8", "replace")
            try:
                data = json.loads(body_text)
                if isinstance(data, dict):
                    q = data.get("q") or data.get("message") or q
            except Exception:
                q = body_text or q
    if not q:
        return Response(content="Missing q parameter", status_code=400, media_type="text/plain; charset=utf-8")
    question = _decode_question(q)
    if not question.strip():
        return Response(content="Empty question", status_code=400, media_type="text/plain; charset=utf-8")
    status, text = await _run_claude(question)
    return Response(content=text, status_code=status, media_type="text/plain; charset=utf-8")

@app.get("/notice")
async def get_notice_http():
    content = await get_notice()
    return {"content": content}

@app.post("/notice")
async def update_notice_http(request: Request):
    try:
        data = await request.json()
        if 'content' in data:
            await update_notice(data['content'])
            return {"status": "ok"}
        else:
            raise HTTPException(status_code=400, detail="Missing content")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/save_notice")
async def save_notice_file(request: Request):
    content = await get_notice()
    if not content:
        raise HTTPException(status_code=400, detail="Notice is empty")
    
    # Generate filename: YYYYMMDDHHMMSS公告板.txt
    filename = datetime.now().strftime("%Y%m%d%H%M%S") + "公告板.txt"
    upload_dir = getattr(request.app.state, "upload_dir", get_upload_dir())
    save_path = os.path.join(upload_dir, filename)
    
    try:
        os.makedirs(upload_dir, exist_ok=True)
        async with aiofiles.open(save_path, 'w', encoding='utf-8') as f:
            await f.write(content)
        return {"status": "ok", "filename": filename}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to save notice: {str(e)}")

def _request_origin(request: Request) -> str:
    """当前请求的对外 origin：LAN 页面返回 LAN，公网反代进入时保留公网入口。

    request.url.scheme 在反代后可能是 http，所以 Host 等于 URL_HEAD 的公网域名时
    按 url_head 的 scheme 还原；其余情况一律用当前请求自己的 Host。
    """
    host = request.headers.get("host") or request.url.netloc
    public_host = urllib_parse.urlparse(url_head).netloc
    scheme = (request.headers.get("x-forwarded-proto")
              or ("https" if host == public_host and url_head.startswith("https")
                  else request.url.scheme))
    return ("%s://%s" % (scheme, host)) if host else url_head


def _request_file_url(request: Request, name: str) -> str:
    """上传响应/直链：优先跟随当前请求 origin，不回退公网 FALLBACK。"""
    return "%s/%s" % (_request_origin(request), name)


@app.get("/")
async def homepage(request: Request, sort: str = Query("time")):
    # 获取文件列表
    files_list = []
    upload_dir = getattr(request.app.state, "upload_dir", get_upload_dir())
    if os.path.exists(upload_dir):
        try:
            raw_files = [
                f for f in os.listdir(upload_dir)
                if not f.startswith('.') and f != TRASH_DIRNAME
                and os.path.isfile(os.path.join(upload_dir, f))
            ]
            
            if sort == 'ext':
                # 按扩展名排序 (A-Z)
                raw_files.sort(key=lambda x: (os.path.splitext(x)[1].lower(), x))
            else:
                raw_files.sort(key=lambda x: os.path.getmtime(os.path.join(upload_dir, x)), reverse=True)
                
            files_list = raw_files
        except Exception:
            files_list = []

    # 构建HTML
    html = """
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8">
        <title>__SITE_NAME__</title>
        <style>
            body { font-family: sans-serif; max-width: 800px; margin: 2rem auto; padding: 0 1rem; }
            h1 { color: #333; }
            /* 首页标题：点击跳转到 /video 视频页（使用位置：<body> 内的 .site-title） */
            .site-title { margin: 0 0 16px 0; font-size: 1.6em; }
            .site-title a { color: #333; text-decoration: none; }
            .site-title a:hover { text-decoration: underline; }
            ul { list-style: none; padding: 0; }
            li { padding: 10px; border-bottom: 1px solid #eee; display: flex; justify-content: space-between; align-items: center; }
            a { text-decoration: none; color: #007bff; }
            a:hover { text-decoration: underline; }
            .empty { color: #999; font-style: italic; }
            .actions { display: flex; gap: 10px; }
            .btn-delete { cursor: pointer; background: none; border: none; font-size: 1.2em; }
            .btn-delete:hover { opacity: 0.7; }
            .sort-controls { margin-bottom: 20px; }
            .sort-controls a { margin-right: 15px; font-weight: bold; }
            .sort-controls a.active { color: #333; cursor: default; text-decoration: none; }
            
            /* 公告板样式 */
            .notice-board {
                margin: 20px 0; 
                padding: 10px; 
                border: 1px solid #eee; 
                background: #f9f9f9; 
                position: relative;
            }
            .notice-board textarea {
                width: 100%;
                height: 150px;
                border: 1px solid #ccc;
                border-bottom: none;
                resize: vertical;
                font-family: monospace;
                box-sizing: border-box; /* ensure padding doesn't overflow */
            }
            .notice-copy-btn {
                /* 高度 ×3（原来约 24px） */
                display: flex;
                align-items: center;
                justify-content: center;
                height: 72px;
                box-sizing: border-box;
                margin-top: 0;
                padding: 0 12px;
                border: 1px solid #ccc;
                border-top: none;
                background: #81D8D0;
                color: #fff;
                cursor: pointer;
                flex: 20;
            }
            .notice-copy-btn:hover {
                background: #73cbc3;
            }
            .notice-save-btn {
                /* 高度 ×3（原来约 24px） */
                display: flex;
                align-items: center;
                justify-content: center;
                height: 72px;
                box-sizing: border-box;
                padding: 0 12px;
                border: 1px solid #ccc;
                border-top: none;
                background: #fff;
                color: #333;
                cursor: pointer;
                flex: 1;
            }
            .notice-save-btn:hover {
                background: #f2f2f2;
            }
            .notice-copy-bar {
                position: static;
                padding: 0;
                display: flex;
                gap: 6px;
            }
            .notice-board {
                padding-bottom: 0;
            }
            .btn-close-notice {
                position: absolute;
                top: 5px;
                right: 5px;
                border: none;
                background: transparent;
                cursor: pointer;
                font-size: 16px;
                color: #999;
            }
            .btn-close-notice:hover { color: #333; }
            #ws-status-indicator {
                position: absolute;
                top: 5px;
                left: 5px;
                width: 10px;
                height: 10px;
                border-radius: 50%;
                background-color: red; /* Default to disconnected */
                border: 1px solid #ccc;
            }
            .notice-tools {
                position: absolute;
                bottom: 8px;
                right: 8px;
                z-index: 2;
            }
            .notice-tools button {
                cursor: pointer;
                background: none;
                border: none;
                font-size: 16px;
                color: #999;
            }
            .notice-tools button:hover { color: #333; }
            .notice-copy-bar {
                position: static;
                padding: 0;
                display: flex;
                gap: 6px;
            }
            .notice-board {
                padding-bottom: 0;
            }

            /* 粘贴上传确认对话框（使用位置：showPasteConfirm / cancelPasteUpload） */
            .paste-modal-mask {
                position: fixed;
                top: 0; right: 0; bottom: 0; left: 0;
                background: rgba(0, 0, 0, 0.45);
                display: flex;
                align-items: center;
                justify-content: center;
                z-index: 9999;
            }
            .paste-modal {
                background: #fff;
                border-radius: 8px;
                padding: 20px 24px;
                min-width: 320px;
                max-width: 90vw;
                box-shadow: 0 8px 30px rgba(0, 0, 0, 0.2);
            }
            .paste-modal h3 { margin: 0 0 8px 0; font-size: 1.05em; color: #333; }
            .paste-modal p { margin: 0 0 6px 0; font-size: 0.9em; color: #666; }
            .paste-file-list {
                margin: 10px 0;
                padding-left: 20px;
                list-style: disc;
                max-height: 30vh;
                overflow: auto;
            }
            .paste-file-list li {
                display: list-item;
                justify-content: flex-start;
                padding: 4px 0;
                border-bottom: 1px dashed #eee;
                font-size: 0.9em;
                color: #333;
            }
            .paste-modal-actions {
                display: flex;
                gap: 10px;
                justify-content: flex-end;
                margin-top: 14px;
            }
            .paste-modal-actions button {
                padding: 6px 18px;
                border-radius: 4px;
                cursor: pointer;
                border: 1px solid #ccc;
            }
            .paste-btn-cancel { background: #fff; color: #333; }
            .paste-btn-cancel:hover { background: #f2f2f2; }
            .paste-btn-ok { background: #4A90D9; border-color: #4A90D9; color: #fff; }
            .paste-btn-ok:hover { background: #3a7ec0; }
            /* 文件夹多选：已选列表 + 醒目的「继续添加」 */
            .folder-pick-hint {
                font-size: 0.82em;
                color: #888;
                margin: 0 0 8px 0;
                line-height: 1.5;
            }
            .folder-group-list {
                margin: 8px 0;
                padding: 0;
                list-style: none;
                max-height: 26vh;
                overflow: auto;
            }
            .folder-group-list li {
                display: flex;
                align-items: center;
                gap: 8px;
                padding: 5px 0;
                border-bottom: 1px dashed #eee;
                font-size: 0.9em;
                color: #333;
            }
            .folder-group-list .fg-name {
                flex: 1;
                min-width: 0;
                overflow: hidden;
                text-overflow: ellipsis;
                white-space: nowrap;
            }
            .folder-group-list .fg-meta { color: #999; font-size: 0.82em; white-space: nowrap; }
            .folder-group-list .fg-del {
                border: none;
                background: transparent;
                color: #c00;
                cursor: pointer;
                font-size: 1.1em;
                line-height: 1;
                padding: 0 4px;
            }
            .folder-group-list .fg-del:hover { color: #900; }
            .folder-add-more {
                background: #eaf3fc !important;
                border-color: #4A90D9 !important;
                color: #2a6fb0 !important;
                font-weight: 600;
            }
            .folder-add-more:hover { background: #d9eafb !important; }
            /* 子文件夹勾选（一次选父目录、勾选多个子文件夹分别打包） */
            .folder-sub-list {
                margin: 6px 0 0;
                padding: 0;
                list-style: none;
                max-height: 26vh;
                overflow: auto;
                border: 1px solid #e6e6e6;
                border-radius: 4px;
            }
            .folder-sub-list li { border-bottom: 1px dashed #eee; }
            .folder-sub-list li:last-child { border-bottom: none; }
            .folder-sub-label {
                display: flex;
                align-items: center;
                gap: 8px;
                padding: 5px 8px;
                font-size: 0.9em;
                color: #333;
                cursor: pointer;
            }
            .folder-sub-label:hover { background: #f7fbff; }
            .folder-sub-label input[type="checkbox"] { margin: 0; flex: none; }
        </style>
        <script>
            const CHUNK_SIZE_BROWSER = 10 * 1024 * 1024; // 浏览器分片上传大小 10MB
            const UPLOAD_CONCURRENCY = 3;                // 分片并发上传路数
            // 文件夹内相对路径编码：逐段 encodeURIComponent，保留 / 作为目录分隔符
            // 使用位置：uploadOneFileDirect（PUT /api/folder/{id}/file/{relpath}）
            function encodeRelPath(p) {
                return String(p || "").split("/").map(encodeURIComponent).join("/");
            }
            // 单文件在界面上的显示名/上传路径：文件夹上传优先用遍历得到的相对路径；
            // 按子文件夹拆分上传时用 WeakMap 临时覆盖（Root/sub/x → sub/x），不改动原始分组。
            const FILE_REL_OVERRIDES = new WeakMap();
            function fileRelPath(file) {
                if (!file) return "";
                const override = FILE_REL_OVERRIDES.get(file);
                return override || file._relPath || file.webkitRelativePath || file.name || "";
            }
            // crypto.subtle 只在安全上下文（https / localhost）可用；
            // 通过 http://<局域网IP> 等非安全上下文访问时它是 undefined，
            // 若直接调用则大文件（>10MB 走分片）全部上传失败，故这里先探测再决定实现。
            const HAS_SUBTLE = !!(globalThis.crypto && globalThis.crypto.subtle && globalThis.crypto.subtle.digest);
            // 纯 JS SHA-256 兜底实现（非安全上下文用）。输出与 crypto.subtle.digest("SHA-256") 完全一致。
            // 使用位置：sha256Hex() 在 HAS_SUBTLE 为 false 时调用
            function sha256HexJS(bytes) {
                const K = [
                    0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
                    0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
                    0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
                    0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
                    0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
                    0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
                    0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
                    0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2
                ];
                const rotr = (x, n) => ((x >>> n) | (x << (32 - n))) >>> 0;
                let h0=0x6a09e667,h1=0xbb67ae85,h2=0x3c6ef372,h3=0xa54ff53a,
                    h4=0x510e527f,h5=0x9b05688c,h6=0x1f83d9ab,h7=0x5be0cd19;
                const len = bytes.length;
                const totalLen = Math.ceil((len + 9) / 64) * 64; // 补 0x80 + 8 字节长度，再补齐到 64 的倍数
                const m = new Uint8Array(totalLen);
                m.set(bytes);
                m[len] = 0x80;
                const bitsHi = Math.floor(len / 536870912); // len*8 的高 32 位（len/2^29）
                const bitsLo = (len << 3) >>> 0;
                m[totalLen - 8] = (bitsHi >>> 24) & 0xff;
                m[totalLen - 7] = (bitsHi >>> 16) & 0xff;
                m[totalLen - 6] = (bitsHi >>> 8) & 0xff;
                m[totalLen - 5] = bitsHi & 0xff;
                m[totalLen - 4] = (bitsLo >>> 24) & 0xff;
                m[totalLen - 3] = (bitsLo >>> 16) & 0xff;
                m[totalLen - 2] = (bitsLo >>> 8) & 0xff;
                m[totalLen - 1] = bitsLo & 0xff;
                const w = new Uint32Array(64);
                for (let off = 0; off < totalLen; off += 64) {
                    for (let t = 0; t < 16; t++) {
                        const j = off + t * 4;
                        w[t] = ((m[j] << 24) | (m[j + 1] << 16) | (m[j + 2] << 8) | m[j + 3]) >>> 0;
                    }
                    for (let t = 16; t < 64; t++) {
                        const x = w[t - 15], y = w[t - 2];
                        const s0 = rotr(x, 7) ^ rotr(x, 18) ^ (x >>> 3);
                        const s1 = rotr(y, 17) ^ rotr(y, 19) ^ (y >>> 10);
                        w[t] = (w[t - 16] + s0 + w[t - 7] + s1) >>> 0;
                    }
                    let a=h0,b=h1,c=h2,d=h3,e=h4,f=h5,g=h6,h=h7;
                    for (let t = 0; t < 64; t++) {
                        const S1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
                        const ch = (e & f) ^ (~e & g);
                        const t1 = (h + S1 + ch + K[t] + w[t]) >>> 0;
                        const S0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
                        const maj = (a & b) ^ (a & c) ^ (b & c);
                        const t2 = (S0 + maj) >>> 0;
                        h=g; g=f; f=e; e=(d + t1) >>> 0; d=c; c=b; b=a; a=(t1 + t2) >>> 0;
                    }
                    h0=(h0+a)>>>0; h1=(h1+b)>>>0; h2=(h2+c)>>>0; h3=(h3+d)>>>0;
                    h4=(h4+e)>>>0; h5=(h5+f)>>>0; h6=(h6+g)>>>0; h7=(h7+h)>>>0;
                }
                return [h0,h1,h2,h3,h4,h5,h6,h7].map(x => x.toString(16).padStart(8, "0")).join("");
            }
            // data 可以是 Blob / ArrayBuffer / TypedArray；只对传入的这一块数据算哈希，不读整个文件
            async function sha256Hex(data) {
                const buf = (data instanceof Blob) ? await data.arrayBuffer() : data;
                const bytes = (buf instanceof Uint8Array) ? buf : new Uint8Array(buf);
                if (HAS_SUBTLE) {
                    const digest = await crypto.subtle.digest("SHA-256", bytes);
                    return Array.from(new Uint8Array(digest)).map(b => b.toString(16).padStart(2, "0")).join("");
                }
                // http（非安全上下文）下 crypto.subtle 不存在，走纯 JS 兜底，保证手机也能上传
                return sha256HexJS(bytes);
            }
            // 各分片 sha256（hex）拼接后再取一次 sha256，作为整文件指纹。
            // 与「整文件 sha256」等价强度地绑定分片集合与顺序，但只需顺序读一遍文件，内存 O(分片)
            async function fileFingerprint(chunkHashes) {
                return await sha256Hex(new TextEncoder().encode(chunkHashes.join("")));
            }
            // 顺序读取文件、逐片算 sha256：内存只占一个分片（不会把整个文件读进内存，手机上传大文件不会 OOM）
            async function computeChunkHashes(file, chunkSize, totalChunks, onProgress) {
                const hashes = new Array(totalChunks);
                for (let i = 0; i < totalChunks; i++) {
                    const blob = file.slice(i * chunkSize, Math.min((i + 1) * chunkSize, file.size));
                    hashes[i] = await sha256Hex(blob);
                    if (onProgress) onProgress(Math.round((i + 1) / totalChunks * 100));
                }
                return hashes;
            }
            async function deleteFile(filename) {
                if (!confirm(`确定要删除 ${filename} 吗？`)) return;
                try {
                    const response = await obsFetch(`/${filename}`, { method: 'DELETE' });
                    if (response.ok) {
                        window.location.reload();
                    } else {
                        alert('删除失败');
                    }
                } catch (e) {
                    alert('删除出错: ' + e);
                }
            }

            // 单文件直传（≤10MB）：整段上传 + 整段校验（X-File-SHA256，服务端校验后才落账）
            // 只走当前页面 origin；folderId 非空时走文件夹暂存接口
            // folderId 非空时走文件夹暂存接口，URL 使用相对路径（保留目录层级）
            async function uploadOneFileDirect(file, onProgress, folderId) {
                const base = await obsBase();
                const rel = fileRelPath(file);
                return new Promise((resolve, reject) => {
                    const xhr = new XMLHttpRequest();
                    xhr.upload.onprogress = (e) => {
                        if (e.lengthComputable && onProgress) {
                            onProgress(Math.round(e.loaded / e.total * 100), e.loaded);
                        }
                    };
                    xhr.onload = () => {
                        if (xhr.status === 201) resolve(xhr.responseText);
                        else reject(new Error(xhr.responseText || `HTTP ${xhr.status}`));
                    };
                    xhr.onerror = () => reject(new Error('网络错误'));
                    // 整段校验：直传前算一次整文件 SHA-256，服务端比对通过才保留文件
                    const start = async () => {
                        let digest = '';
                        try {
                            digest = await sha256Hex(file);
                        } catch (e) {
                            digest = '';
                        }
                        const url = folderId
                            ? `${base}/api/folder/${folderId}/file/${encodeRelPath(rel)}`
                            : `${base}/${encodeURIComponent(file.name)}`;
                        xhr.open('PUT', url);
                        if (digest) xhr.setRequestHeader('X-File-SHA256', digest);
                        xhr.send(file);
                    };
                    start();
                });
            }

            // 大文件分片上传（>10MB）：/upload/init + /upload/chunk + /upload/complete，支持秒传/断点续传
            //  - 分片哈希只算一次并缓存复用（重试/重传不再重算、不再重读文件）
            //  - 分片 UPLOAD_CONCURRENCY 路并发上传
            async function uploadOneFileResumable(file, onProgress, folderId) {
                const chunkSize = CHUNK_SIZE_BROWSER;
                const size = file.size;
                const totalChunks = Math.ceil(size / chunkSize) || 1;
                const hashAlgo = "sha256";
                const rel = fileRelPath(file);

                // 1) 单遍顺序读取：拿到每片哈希（内存 O(分片)），并合并成整文件指纹
                const chunkHashes = await computeChunkHashes(file, chunkSize, totalChunks,
                    (pct) => { if (onProgress) onProgress(pct, 0, '校验中'); });
                const hash = await fileFingerprint(chunkHashes);

                // 2) 初始化会话（含秒传判定与已上传分片枚举）
                const initResp = await obsFetch('/upload/init', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ filename: file.name, size, hash_algo: hashAlgo, hash, chunk_size: chunkSize, total_chunks: totalChunks,
                                           folder_id: folderId || null, relpath: folderId ? rel : null })
                });
                if (!initResp.ok) throw new Error('初始化失败: ' + await initResp.text());
                const info = await initResp.json();
                if (info.skip) {                                   // 秒传
                    if (onProgress) onProgress(100, size, '上传中');
                    return info.url;
                }
                const uploadId = info.uploadId;
                const uploaded = new Set(info.uploaded || []);

                // 3) 并发上传缺失分片（哈希复用第 1 步结果，重试也不重算）
                let doneBytes = 0;
                for (const i of uploaded) doneBytes += Math.min(chunkSize, size - i * chunkSize);
                let nextIndex = 0;
                const worker = async () => {
                    while (true) {
                        const i = nextIndex++;
                        if (i >= totalChunks) return;
                        if (uploaded.has(i)) continue;
                        const blob = file.slice(i * chunkSize, Math.min((i + 1) * chunkSize, size));
                        let ok = false;
                        for (let attempt = 0; attempt < 3 && !ok; attempt++) {
                            try {
                                const r = await obsFetch(`/upload/chunk/${encodeURIComponent(uploadId)}/${i}`, {
                                    method: 'PUT',
                                    // 逐片校验用哈希；重试直接复用，避免重复计算
                                    headers: { 'X-Chunk-SHA256': chunkHashes[i] },
                                    body: blob,
                                });
                                ok = r.status === 201;
                            } catch (e) {
                                // 网络/跨域等异常同样进入下一次重试：避免单个分片抖动导致整文件上传失败
                            }
                        }
                        if (!ok) throw new Error('分片上传失败: ' + i);
                        doneBytes += blob.size;
                        if (onProgress) onProgress(Math.round(Math.min(size, doneBytes) / size * 100),
                                                   Math.min(size, doneBytes), '上传中');
                    }
                };
                const workers = [];
                for (let w = 0; w < Math.min(UPLOAD_CONCURRENCY, totalChunks); w++) workers.push(worker());
                await Promise.all(workers);

                // 4) 合并（服务端按分片指纹再校验一次）
                const c = await obsFetch(`/upload/complete/${encodeURIComponent(uploadId)}`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ filename: file.name, size, total_chunks: totalChunks, chunk_size: chunkSize, hash_algo: hashAlgo, hash,
                                           folder_id: folderId || null, relpath: folderId ? rel : null })
                });
                if (!c.ok) throw new Error('合并失败: ' + await c.text());
                return await c.text();
            }

            // 拖拽/选择文件的统一入口（小文件直传，大文件走分片+秒传）
            // opts.folderId：非空时每个文件落到该文件夹暂存区，路径用 file._relPath
            // opts.noReload：文件夹流程要等打包完成再刷新，这里不自动 reload
            async function uploadFiles(files, opts) {
                if (!files || files.length === 0) return { success: 0, fail: 0, failedNames: [], totalFiles: 0 };
                opts = opts || {};
                const folderId = opts.folderId || null;
                const statusEl = document.getElementById('formUploadStatus');
                const totalFiles = files.length;
                let success = 0, fail = 0;
                const failedNames = [];
                const lastSpeedByFile = {};   // 每个文件最近一次测得的速度（用于阶段切换时沿用）
                let overallBytes = 0, totalBytes = 0;
                for (let i = 0; i < totalFiles; i++) totalBytes += files[i].size;
                for (let i = 0; i < totalFiles; i++) {
                    const file = files[i];
                    const displayName = fileRelPath(file);   // 文件夹上传时显示相对路径，便于看清层级
                    statusEl.textContent = `上传中... (${i + 1}/${totalFiles}) ${displayName} 0%`;
                    // 每个文件一个速度计：滑窗 3s 内算实时速度，全程算平均速度
                    const meter = createSpeedMeter(3000);
                    const report = (pct, loaded, stage) => {
                        const bytes = loaded || 0;
                        const sp = meter(bytes);
                        // 传入字节没变化（如进入「校验中」阶段）时沿用上一次测得的速度，避免闪成 0
                        const shownSpeed = sp.speed > 0 ? sp.speed : (lastSpeedByFile[i] || 0);
                        if (sp.speed > 0) lastSpeedByFile[i] = sp.speed;
                        const overallPct = totalBytes > 0 ? Math.round((overallBytes + bytes) / totalBytes * 100) : 0;
                        statusEl.textContent = reportUploadStatus({
                            stage: stage, index: i + 1, totalFiles: totalFiles, filename: displayName,
                            pct: pct, overallPct: overallPct,
                            speedText: fmtSpeed(shownSpeed)
                        });
                    };
                    try {
                        // ≤10MB：整段校验 + 整段上传；>10MB：分段校验 + 分段上传（断点续传）
                        if (file.size <= CHUNK_SIZE_BROWSER) {
                            await uploadOneFileDirect(file, report, folderId);
                        } else {
                            await uploadOneFileResumable(file, report, folderId);
                        }
                        overallBytes += file.size;
                        success++;
                    } catch (err) {
                        fail++;
                        failedNames.push(displayName + ' (' + err.message + ')');
                    }
                }
                if (fail === 0) {
                    statusEl.textContent = `全部上传成功！(${success}个文件)`;
                    if (!opts.noReload) window.location.reload();
                } else {
                    statusEl.textContent = `上传完成：成功${success}个，失败${fail}个 → ${failedNames.join('; ')}`;
                    if (success > 0 && !opts.noReload) setTimeout(() => window.location.reload(), 1500);
                }
                return { success, fail, failedNames, totalFiles };
            }

            function handleDragUpload(fileList) {
                if (!fileList || fileList.length === 0) return;
                uploadFiles(fileList);
            }

            // 上传速度计：滑动窗口内算「实时速度」，全程算「平均速度」
            // sample(bytes, nowMs) → { speed, avg }（字节/秒）；nowMs 可注入便于测试
            function createSpeedMeter(windowMs) {
                const window = windowMs > 0 ? windowMs : 3000;
                let samples = [];
                let firstT = 0, firstBytes = 0, prevBytes = null;
                return function sample(bytes, nowMs) {
                    const t = (nowMs === undefined) ? performance.now() : nowMs;
                    if (samples.length === 0) { firstT = t; firstBytes = bytes; }
                    samples.push({ t: t, bytes: bytes });
                    // 丢弃滑出窗口的旧样本（至少保留 2 个，避免除零）
                    while (samples.length > 2 && t - samples[0].t > window) samples.shift();
                    const oldest = samples[0];
                    const dt = (t - oldest.t) / 1000;
                    let inst = dt > 0 ? (bytes - oldest.bytes) / dt : 0;
                    // 本次采样字节没有增长（上传停滞 / 进入校验阶段）→ 实时速度归零，避免显示假速度
                    const stalled = (prevBytes !== null && bytes <= prevBytes);
                    prevBytes = bytes;
                    if (stalled) inst = 0;
                    const totalDt = (t - firstT) / 1000;
                    const avg = totalDt > 0 ? (bytes - firstBytes) / totalDt : 0;
                    return { speed: inst > 0 ? inst : 0, avg: avg > 0 ? avg : 0 };
                };
            }

            // 人类可读的传输速度（使用位置：reportUploadStatus）
            function fmtSpeed(bytesPerSec) {
                if (!bytesPerSec || bytesPerSec <= 0 || !isFinite(bytesPerSec)) return '';
                const units = ['B/s', 'KB/s', 'MB/s', 'GB/s'];
                let n = Number(bytesPerSec), i = 0;
                while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
                return (i === 0 ? String(Math.round(n)) : n.toFixed(1)) + units[i];
            }

            // 统一进度文案（使用位置：uploadFiles 的 report 回调）
            function reportUploadStatus(o) {
                const head = (o.stage || '上传中') + '... (' + o.index + '/' + o.totalFiles + ') ' + o.filename;
                const speed = o.speedText ? ' [' + o.speedText + ']' : '';
                return head + ' ' + o.pct + '%' + speed + ' [总进度 ' + o.overallPct + '%]';
            }

            // 从剪贴板事件中提取文件；无文件（纯文本粘贴）返回空数组
            // 说明：右键菜单「粘贴」与 Ctrl/Cmd+V 都会触发 paste 事件
            function collectPasteFiles(clipboardData) {
                if (!clipboardData) return [];
                const out = [];
                const direct = clipboardData.files;
                if (direct && direct.length) {
                    for (let i = 0; i < direct.length; i++) out.push(direct[i]);
                }
                if (out.length === 0 && clipboardData.items) {
                    for (let i = 0; i < clipboardData.items.length; i++) {
                        const it = clipboardData.items[i];
                        if (it && it.kind === 'file' && typeof it.getAsFile === 'function') {
                            const f = it.getAsFile();
                            if (f) out.push(f);
                        }
                    }
                }
                return out;
            }

            // 剪贴板里的截图/图片常常没有文件名，按 MIME 兜底生成一个
            function guessPasteName(mime, index) {
                const map = {
                    'image/png': 'png', 'image/jpeg': 'jpg', 'image/gif': 'gif',
                    'image/webp': 'webp', 'image/bmp': 'bmp', 'image/svg+xml': 'svg',
                    'video/mp4': 'mp4', 'video/quicktime': 'mov', 'video/webm': 'webm',
                    'application/pdf': 'pdf', 'text/plain': 'txt', 'application/zip': 'zip'
                };
                let ext = map[mime];
                if (!ext && mime && mime.indexOf('/') > -1) ext = mime.split('/')[1].split('+')[0];
                if (!ext) ext = 'bin';
                const ts = new Date().toISOString().replace(/[-:T]/g, '').slice(0, 14);
                return '粘贴文件-' + ts + '-' + (index + 1) + '.' + ext;
            }

            // 无 name 的剪贴板文件补一个名字，保证后续 uploadFiles 逻辑可用
            function withPasteName(file, index) {
                if (file && file.name) return file;
                try {
                    return new File([file], guessPasteName(file && file.type, index),
                                    { type: (file && file.type) || '' });
                } catch (e) {
                    return file;
                }
            }

            // 同步读取剪贴板内容（必须在 paste 事件里、任何 await 之前调用）。
            // Chrome 在 paste 事件结束后会把 clipboardData.files/items 置空（保护模式），
            // 晚读会得到空列表；目录 entry 与 File 对象都要在这里一次性取出。
            function snapshotClipboardPaste(cb) {
                const out = { files: [], dirEntries: [], fileEntries: [],
                              hasDirectory: false, text: '' };
                if (!cb) return out;
                if (cb.items) {
                    for (let i = 0; i < cb.items.length; i++) {
                        const it = cb.items[i];
                        if (!it || it.kind !== 'file') continue;
                        let ent = null;
                        try { ent = it.webkitGetAsEntry ? it.webkitGetAsEntry() : null; } catch (err) { ent = null; }
                        if (ent && ent.isDirectory) {
                            out.hasDirectory = true;
                            out.dirEntries.push(ent);
                        } else if (ent && ent.isFile) {
                            out.fileEntries.push(ent);
                        }
                    }
                }
                if (cb.files && cb.files.length) {
                    for (let i = 0; i < cb.files.length; i++) out.files.push(cb.files[i]);
                }
                if (out.files.length === 0 && cb.items) {
                    for (let i = 0; i < cb.items.length; i++) {
                        const it = cb.items[i];
                        if (it && it.kind === 'file' && typeof it.getAsFile === 'function') {
                            const f = it.getAsFile();
                            if (f) out.files.push(f);
                        }
                    }
                }
                try { out.text = (cb.getData && cb.getData('text/plain')) || ''; } catch (err) { out.text = ''; }
                return out;
            }

            // 人类可读的文件大小（使用位置：showPasteConfirm 列表）
            function fmtSize(bytes) {
                if (bytes === null || bytes === undefined || isNaN(bytes)) return '';
                const units = ['B', 'KB', 'MB', 'GB', 'TB'];
                let n = Number(bytes), i = 0;
                while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
                return (i === 0 ? String(n) : n.toFixed(1)) + units[i];
            }

            // 待确认的剪贴板文件（确认后交给 uploadFiles）
            let pastePendingFiles = null;

            function showPasteConfirm(files) {
                pastePendingFiles = files;
                const listEl = document.getElementById('pasteFileList');
                const countEl = document.getElementById('pasteConfirmCount');
                const modalEl = document.getElementById('pasteConfirmModal');
                if (!listEl || !countEl || !modalEl) return;
                listEl.innerHTML = '';
                for (let i = 0; i < files.length; i++) {
                    const li = document.createElement('li');
                    const nm = files[i].name || guessPasteName(files[i].type, i);
                    li.textContent = nm + ' (' + fmtSize(files[i].size) + ')';
                    listEl.appendChild(li);
                }
                countEl.textContent = files.length;
                modalEl.style.display = 'flex';
            }

            function cancelPasteUpload() {
                pastePendingFiles = null;
                const modalEl = document.getElementById('pasteConfirmModal');
                if (modalEl) modalEl.style.display = 'none';
            }

            function confirmPasteUpload() {
                const files = pastePendingFiles;
                cancelPasteUpload();
                if (files && files.length) uploadFiles(files);
            }

            // ==================================================================
            // 文件夹上传：目录遍历（拖拽/粘贴/选择框）→ 确认弹窗 → 逐个上传 → 打包 zip
            // ==================================================================
            function entryFile(entry) {
                return new Promise((resolve) => {
                    try { entry.file(resolve, () => resolve(null)); }
                    catch (e) { resolve(null); }
                });
            }
            // readEntries 每次只返回一批，必须循环读到空数组为止
            function readAllEntries(reader) {
                return new Promise((resolve, reject) => {
                    const out = [];
                    const step = () => {
                        try {
                            reader.readEntries((batch) => {
                                if (!batch || batch.length === 0) { resolve(out); return; }
                                for (let i = 0; i < batch.length; i++) out.push(batch[i]);
                                step();
                            }, reject);
                        } catch (e) { reject(e); }
                    };
                    step();
                });
            }
            async function walkEntry(entry, prefix, files, emptyDirs) {
                if (!entry) return;
                if (entry.isFile) {
                    const f = await entryFile(entry);
                    if (f) {
                        try { f._relPath = (prefix ? prefix + '/' : '') + entry.name; } catch (e) {}
                        files.push(f);
                    }
                    return;
                }
                if (entry.isDirectory) {
                    const dirPath = (prefix ? prefix + '/' : '') + entry.name;
                    let children = [];
                    try { children = await readAllEntries(entry.createReader()); } catch (e) { children = []; }
                    if (children.length === 0) { emptyDirs.push(dirPath); return; }
                    for (let i = 0; i < children.length; i++) await walkEntry(children[i], dirPath, files, emptyDirs);
                }
            }
            // 把若干顶层 Entry 递归收集为「按顶层文件夹分组」的结果：
            // groups = [{folderName, files, emptyDirs}]，顶层散文件放 looseFiles
            async function collectEntriesFromRoots(roots) {
                const groups = [], looseFiles = [];
                let hasDirs = false;
                for (let i = 0; i < roots.length; i++) {
                    const root = roots[i];
                    if (root && root.isDirectory) {
                        hasDirs = true;
                        const group = { folderName: root.name, files: [], emptyDirs: [] };
                        let children = [];
                        try { children = await readAllEntries(root.createReader()); } catch (e) { children = []; }
                        if (children.length === 0) group.emptyDirs.push(root.name);
                        for (let j = 0; j < children.length; j++) {
                            await walkEntry(children[j], root.name, group.files, group.emptyDirs);
                        }
                        groups.push(group);
                    } else if (root && root.isFile) {
                        const f = await entryFile(root);
                        if (f) {
                            try { f._relPath = f.name; } catch (e) {}
                            looseFiles.push(f);
                        }
                    }
                }
                return { groups: groups, looseFiles: looseFiles, hasDirs: hasDirs };
            }
            async function entriesFromDataTransfer(dt) {
                if (!dt || !dt.items || !dt.items.length) return null;
                const roots = [];
                for (let i = 0; i < dt.items.length; i++) {
                    const it = dt.items[i];
                    if (!it || it.kind !== 'file' || typeof it.webkitGetAsEntry !== 'function') continue;
                    const ent = it.webkitGetAsEntry();
                    if (ent) roots.push(ent);
                }
                if (!roots.length) return null;
                return await collectEntriesFromRoots(roots);
            }
            async function entriesFromClipboard(cb) {
                if (!cb || !cb.items || !cb.items.length) return null;
                const roots = [];
                for (let i = 0; i < cb.items.length; i++) {
                    const it = cb.items[i];
                    if (!it || it.kind !== 'file' || typeof it.webkitGetAsEntry !== 'function') continue;
                    const ent = it.webkitGetAsEntry();
                    if (ent) roots.push(ent);
                }
                if (!roots.length) return null;
                return await collectEntriesFromRoots(roots);
            }

            // File System Access API（showDirectoryPicker，需 https/localhost）。
            // 注意：标准没有目录多选选项，multiple:true 会被浏览器忽略，一次只返回一个目录。
            async function walkDirectoryHandle(dirHandle, prefix, files, emptyDirs) {
                let hasChild = false;
                let iter;
                try {
                    iter = (typeof dirHandle.values === 'function') ? dirHandle.values() : dirHandle.entries();
                } catch (e) { emptyDirs.push(prefix); return; }
                for await (const item of iter) {
                    hasChild = true;
                    let handle = item, name = item && item.name;
                    if (Array.isArray(item)) { name = item[0]; handle = item[1]; }
                    if (!handle) continue;
                    const rel = prefix ? (prefix + '/' + name) : name;
                    if (handle.kind === 'file') {
                        try {
                            const f = await handle.getFile();
                            try { f._relPath = rel; } catch (e) {}
                            files.push(f);
                        } catch (e) {}
                    } else {
                        await walkDirectoryHandle(handle, rel, files, emptyDirs);
                    }
                }
                if (!hasChild) emptyDirs.push(prefix);
            }
            async function collectGroupsFromDirectoryHandles(handles) {
                const groups = [];
                for (let i = 0; i < handles.length; i++) {
                    const h = handles[i];
                    if (!h || h.kind !== 'directory') continue;
                    const group = { folderName: h.name, files: [], emptyDirs: [] };
                    await walkDirectoryHandle(h, h.name, group.files, group.emptyDirs);
                    groups.push(group);
                }
                return groups;
            }
            async function pickDirectoriesNative() {
                if (typeof window.showDirectoryPicker !== 'function') return null;
                try {
                    // 标准不支持目录多选（没有 multiple 选项），一次返回一个目录句柄
                    const picked = await window.showDirectoryPicker({ mode: 'read' });
                    if (!picked) return [];
                    return [picked];
                } catch (e) {
                    if (e && e.name === 'AbortError') return [];  // 用户取消
                    return null;  // 不支持/权限被拒 → 回退 webkitdirectory
                }
            }

            // 文件夹确认弹窗（复用粘贴弹窗样式）；支持一次累积多个文件夹
            let folderPending = null;
            let folderPickAppend = false;

            function groupKey(g) {
                let bytes = 0;
                for (let i = 0; i < g.files.length; i++) bytes += g.files[i].size || 0;
                const first = g.files.length ? fileRelPath(g.files[0]) : '';
                return g.folderName + '|' + g.files.length + '|' + bytes + '|' + first;
            }
            // 把单个根文件夹按「直接子文件夹」拆成多个候选分组。
            // 用途：浏览器目录选择器一次只能选一个文件夹，选父目录后勾选多个子文件夹即可分别打包。
            function subfolderGroups(group) {
                const map = new Map();
                const rootPrefix = group && group.folderName ? (group.folderName + '/') : '';
                const strip = (p) => {
                    let r = String(p || '');
                    if (rootPrefix && r.indexOf(rootPrefix) === 0) r = r.slice(rootPrefix.length);
                    return r;
                };
                const ensure = (name) => {
                    if (!map.has(name)) map.set(name, { folderName: name, files: [], emptyDirs: [] });
                    return map.get(name);
                };
                const groupFiles = (group && group.files) || [];
                for (let i = 0; i < groupFiles.length; i++) {
                    const rel = strip(fileRelPath(groupFiles[i]));
                    const slash = rel.indexOf('/');
                    if (slash <= 0) continue;   // 根目录下的散文件不参与拆分
                    ensure(rel.slice(0, slash)).files.push(groupFiles[i]);
                }
                const emptyDirs = (group && group.emptyDirs) || [];
                for (let i = 0; i < emptyDirs.length; i++) {
                    const rel = strip(emptyDirs[i]);
                    const slash = rel.indexOf('/');
                    if (slash <= 0) continue;
                    ensure(rel.slice(0, slash)).emptyDirs.push(rel);
                }
                return Array.from(map.values());
            }
            // 只有「当前恰好一个根文件夹」时才允许按子文件夹拆分；缓存拆分结果，避免每次渲染都重算
            function ensureSplitGroups(pending) {
                if (!pending) return [];
                const groups = pending.groups || [];
                if (groups.length !== 1) {
                    pending.splitGroups = [];
                    pending._splitFor = null;
                    pending.splitSelected = {};
                    return [];
                }
                if (pending._splitFor !== groups[0]) {
                    pending.splitGroups = subfolderGroups(groups[0]);
                    pending._splitFor = groups[0];
                    const valid = {};
                    for (let i = 0; i < pending.splitGroups.length; i++) valid[pending.splitGroups[i].folderName] = true;
                    const sel = pending.splitSelected || {};
                    for (const name in sel) { if (!valid[name]) delete sel[name]; }
                    pending.splitSelected = sel;
                }
                return pending.splitGroups;
            }
            function toggleSplitFolder(name, checked) {
                if (!folderPending) return;
                if (!folderPending.splitSelected) folderPending.splitSelected = {};
                if (checked) folderPending.splitSelected[name] = true;
                else delete folderPending.splitSelected[name];
                renderFolderConfirm();
            }
            // 确认上传前把勾选的子文件夹转成独立上传组；文件相对路径去掉父目录前缀（Root/sub/x → sub/x）
            function applyFolderSplit(pending) {
                if (!pending) return;
                const splitGroups = pending.splitGroups || [];
                const selected = [];
                for (let i = 0; i < splitGroups.length; i++) {
                    const g = splitGroups[i];
                    if (pending.splitSelected && pending.splitSelected[g.folderName]) selected.push(g);
                }
                if (!selected.length) return;   // 未勾选 → 保持整个文件夹
                const rootGroup = (pending.groups || [])[0];
                const rootPrefix = rootGroup && rootGroup.folderName ? (rootGroup.folderName + '/') : '';
                const strip = (p) => {
                    let r = String(p || '');
                    if (rootPrefix && r.indexOf(rootPrefix) === 0) r = r.slice(rootPrefix.length);
                    return r;
                };
                const loose = (pending.looseFiles || []).slice();
                if (rootGroup) {
                    const rootFiles = rootGroup.files || [];
                    for (let i = 0; i < rootFiles.length; i++) {
                        if (strip(fileRelPath(rootFiles[i])).indexOf('/') < 0) loose.push(rootFiles[i]);
                    }
                }
                const finalGroups = [];
                for (let i = 0; i < selected.length; i++) {
                    const g = selected[i];
                    const files = [];
                    for (let j = 0; j < g.files.length; j++) {
                        const f = g.files[j];
                        FILE_REL_OVERRIDES.set(f, strip(fileRelPath(f)));
                        files.push(f);
                    }
                    finalGroups.push({ folderName: g.folderName, files: files, emptyDirs: (g.emptyDirs || []).slice() });
                }
                pending.groups = finalGroups;
                pending.looseFiles = loose;
                pending.splitSelected = {};
            }
            function renderFolderConfirm() {
                const modalEl = document.getElementById('folderConfirmModal');
                if (!modalEl || !folderPending) return;
                const groups = folderPending.groups;
                const splitGroups = ensureSplitGroups(folderPending);
                const selectedNames = [];
                for (let i = 0; i < splitGroups.length; i++) {
                    const name = splitGroups[i].folderName;
                    if (folderPending.splitSelected && folderPending.splitSelected[name]) selectedNames.push(name);
                }
                const splitMode = selectedNames.length > 0;
                // 拆分模式下只统计勾选的子文件夹；否则统计整个（或累积的多个）文件夹
                const displayGroups = splitMode
                    ? splitGroups.filter((g) => folderPending.splitSelected[g.folderName])
                    : groups;
                const files = [];
                let emptyDirs = 0, total = 0;
                for (let i = 0; i < displayGroups.length; i++) {
                    emptyDirs += (displayGroups[i].emptyDirs || []).length;
                    for (let j = 0; j < displayGroups[i].files.length; j++) {
                        files.push(displayGroups[i].files[j]);
                        total += displayGroups[i].files[j].size || 0;
                    }
                }
                for (let i = 0; i < folderPending.looseFiles.length; i++) {
                    files.push(folderPending.looseFiles[i]);
                    total += folderPending.looseFiles[i].size || 0;
                }
                const names = displayGroups.map((g) => g.folderName).join('、');
                document.getElementById('folderConfirmName').textContent = splitMode
                    ? ('已勾选 ' + selectedNames.length + ' 个子文件夹：' + names)
                    : (groups.length > 1 ? ('已选 ' + groups.length + ' 个：' + names) : (names || '文件夹'));
                document.getElementById('folderConfirmCount').textContent = files.length;
                document.getElementById('folderConfirmSize').textContent = fmtSize(total);
                let extra = '';
                if (emptyDirs) extra += '，含 ' + emptyDirs + ' 个空文件夹';
                if (folderPending.looseFiles.length) extra += '，另有 ' + folderPending.looseFiles.length + ' 个散文件直接上传';
                document.getElementById('folderConfirmEmpty').textContent = extra;
                document.getElementById('folderConfirmWarn').style.display =
                    folderPending.structureLost ? 'block' : 'none';
                // 说明多选方式：目录选择器（showDirectoryPicker）按标准一次只返回一个目录，
                // 没有 multiple 选项；因此提供三种多选方式：勾选子文件夹 / 逐个追加 / 一次拖入多个。
                const secureCtx = !!window.isSecureContext;
                const canSplit = groups.length === 1 && splitGroups.length > 0;
                const hintEl = document.getElementById('folderPickHint');
                if (hintEl) {
                    if (!secureCtx) {
                        hintEl.textContent = '当前页面不是安全上下文（需 https 或 localhost），无法直接选择文件夹。'
                            + '请改用 https 访问，或把多个文件夹一次拖到页面。';
                    } else {
                        let hintText = '浏览器目录选择器一次只能选一个文件夹（Web 标准限制），可用以下方式多选：';
                        if (canSplit) hintText += '在下方勾选该文件夹内的多个子文件夹分别打包；';
                        hintText += '点「＋ 继续添加文件夹」从其他位置继续添加；或直接把多个文件夹一次拖到页面。'
                            + '每个文件夹会分别打包为一个 zip。';
                        hintEl.textContent = hintText;
                    }
                }
                // 已选文件夹列表（每个可单独移除；按子文件夹拆分时显示勾选项，不显示移除）
                const groupListEl = document.getElementById('folderGroupList');
                if (groupListEl) {
                    groupListEl.innerHTML = '';
                    for (let i = 0; i < displayGroups.length; i++) {
                        const g = displayGroups[i];
                        let gSize = 0;
                        for (let j = 0; j < g.files.length; j++) gSize += g.files[j].size || 0;
                        const li = document.createElement('li');
                        const nameEl = document.createElement('span');
                        nameEl.className = 'fg-name';
                        nameEl.textContent = g.folderName;
                        nameEl.title = g.folderName;
                        const metaEl = document.createElement('span');
                        metaEl.className = 'fg-meta';
                        metaEl.textContent = g.files.length + ' 个文件 · ' + fmtSize(gSize)
                            + ((g.emptyDirs || []).length ? ' · ' + g.emptyDirs.length + ' 空目录' : '');
                        li.appendChild(nameEl);
                        li.appendChild(metaEl);
                        if (!splitMode) {
                            const delEl = document.createElement('button');
                            delEl.type = 'button';
                            delEl.className = 'fg-del';
                            delEl.title = '移除该文件夹';
                            delEl.textContent = '×';
                            delEl.onclick = (function (idx) {
                                return function () { removeFolderGroup(idx); };
                            })(i);
                            li.appendChild(delEl);
                        }
                        groupListEl.appendChild(li);
                    }
                }
                // 子文件夹勾选：一次选择父目录后，可勾选多个子文件夹分别打包
                const splitBox = document.getElementById('folderSplitBox');
                const splitList = document.getElementById('folderSubList');
                const splitNote = document.getElementById('folderSplitNote');
                if (splitBox && splitList) {
                    if (canSplit) {
                        splitBox.style.display = 'block';
                        if (splitNote) {
                            let rootFiles = 0;
                            const rootPrefix = groups[0].folderName ? (groups[0].folderName + '/') : '';
                            const rootGroupFiles = groups[0].files || [];
                            for (let i = 0; i < rootGroupFiles.length; i++) {
                                let rel = String(fileRelPath(rootGroupFiles[i]) || '');
                                if (rootPrefix && rel.indexOf(rootPrefix) === 0) rel = rel.slice(rootPrefix.length);
                                if (rel.indexOf('/') < 0) rootFiles++;
                            }
                            splitNote.textContent = '该文件夹下有 ' + splitGroups.length + ' 个子文件夹：勾选的会分别打包为独立 zip'
                                + '（未勾选的不会上传）；不勾选任何项则把整个文件夹打包成一个 zip。'
                                + (rootFiles ? ' 根目录下 ' + rootFiles + ' 个文件在拆分时会直接上传。' : '');
                        }
                        splitList.innerHTML = '';
                        for (let i = 0; i < splitGroups.length; i++) {
                            const sg = splitGroups[i];
                            let sgSize = 0;
                            for (let j = 0; j < sg.files.length; j++) sgSize += sg.files[j].size || 0;
                            const li = document.createElement('li');
                            const label = document.createElement('label');
                            label.className = 'folder-sub-label';
                            const cb = document.createElement('input');
                            cb.type = 'checkbox';
                            cb.checked = !!(folderPending.splitSelected && folderPending.splitSelected[sg.folderName]);
                            cb.onchange = (function (name) {
                                return function () { toggleSplitFolder(name, this.checked); };
                            })(sg.folderName);
                            const nameEl = document.createElement('span');
                            nameEl.className = 'fg-name';
                            nameEl.textContent = sg.folderName;
                            nameEl.title = sg.folderName;
                            const metaEl = document.createElement('span');
                            metaEl.className = 'fg-meta';
                            metaEl.textContent = sg.files.length + ' 个文件 · ' + fmtSize(sgSize)
                                + ((sg.emptyDirs || []).length ? ' · ' + sg.emptyDirs.length + ' 空目录' : '');
                            label.appendChild(cb);
                            label.appendChild(nameEl);
                            label.appendChild(metaEl);
                            li.appendChild(label);
                            splitList.appendChild(li);
                        }
                    } else {
                        splitBox.style.display = 'none';
                        splitList.innerHTML = '';
                    }
                }
                const listEl = document.getElementById('folderFileList');
                listEl.innerHTML = '';
                const limit = Math.min(files.length, 50);
                for (let i = 0; i < limit; i++) {
                    const li = document.createElement('li');
                    li.textContent = fileRelPath(files[i]) + ' (' + fmtSize(files[i].size) + ')';
                    listEl.appendChild(li);
                }
                if (files.length > limit) {
                    const li = document.createElement('li');
                    li.textContent = '… 等共 ' + files.length + ' 个文件';
                    listEl.appendChild(li);
                }
                const addBtn = document.getElementById('folderAddMoreBtn');
                if (addBtn) {
                    addBtn.style.display = (displayGroups.length || folderPending.looseFiles.length) ? 'inline-block' : 'none';
                    addBtn.textContent = '＋ 继续添加文件夹（已选 ' + displayGroups.length + ' 个）';
                }
                const okBtn = document.getElementById('folderConfirmBtn');
                if (okBtn) {
                    if (splitMode) {
                        okBtn.textContent = '上传并打包（' + selectedNames.length + ' 个 zip）';
                    } else if (groups.length > 1) {
                        okBtn.textContent = '上传并打包（' + groups.length + ' 个文件夹）';
                    } else {
                        okBtn.textContent = '上传并打包';
                    }
                }
                modalEl.style.display = 'flex';
            }
            function removeFolderGroup(index) {
                if (!folderPending || !folderPending.groups[index]) return;
                folderPending.groups.splice(index, 1);
                if (!folderPending.groups.length && !folderPending.looseFiles.length) {
                    cancelFolderUpload();
                    return;
                }
                renderFolderConfirm();
            }
            function addGroupsToPending(groups, looseFiles, structureLost) {
                if (!folderPending) folderPending = { groups: [], looseFiles: [], structureLost: false };
                const seen = {};
                for (let i = 0; i < folderPending.groups.length; i++) {
                    seen[groupKey(folderPending.groups[i])] = true;
                }
                for (let i = 0; i < groups.length; i++) {
                    const g = groups[i];
                    if (!g || (!g.files.length && !(g.emptyDirs || []).length)) continue;
                    const k = groupKey(g);
                    if (seen[k]) continue;  // 重复选择同一文件夹时去重
                    seen[k] = true;
                    folderPending.groups.push(g);
                }
                if (looseFiles && looseFiles.length) {
                    folderPending.looseFiles = folderPending.looseFiles.concat(looseFiles);
                }
                folderPending.structureLost = folderPending.structureLost || !!structureLost;
                renderFolderConfirm();
            }
            // append=true 时把新选文件夹追加到当前待上传列表

            // ------------------------------------------------------------------
            // 上传文件夹的两种方式（使用位置：chooseFolderUploadMode / showFolderConfirm）
            //   flat：打散上传——遍历出每个文件，逐个直接进文件列表（不打包）
            //   zip ：压缩上传——整个文件夹打包成 .tar.gz，作为一个文件上传（保留目录结构）
            // 注意：拖拽/粘贴文件夹仍走原来的「暂存 → 服务端打包 zip」流程，不受这里影响。
            // ------------------------------------------------------------------
            function chooseFolderUploadMode() {
                const m = document.getElementById('folderModeModal');
                if (m) m.style.display = 'block';
            }
            function closeFolderMode() {
                const m = document.getElementById('folderModeModal');
                if (m) m.style.display = 'none';
            }
            function pickFolderMode(mode) {
                closeFolderMode();
                // 上传方式跟着选择器一起传下去（不用全局变量，避免用户取消后污染下一次上传）
                openFolderPicker(false, mode === 'zip' ? 'zip' : 'flat');
            }

            // 纯 JS 生成 tar（ustar），再交给 CompressionStream('gzip') 压缩
            // 注意：不能写 NUL 的反斜杠转义字面量——这段 JS 在 Python 字符串里，会被 Python 先解释成真正的
            // NUL 字节，HTML 解析器再把 NUL 换成 U+FFFD，tar 头就坏了（报「不是 tar 包」）。
            const TAR_NUL = String.fromCharCode(0);
            function tarOctal(value, len) {
                const s = value.toString(8);
                return s.padStart(len - 1, '0') + TAR_NUL;
            }
            function tarHeader(name, size, mtime) {
                const enc = new TextEncoder();
                const buf = new Uint8Array(512);
                let nm = name, prefix = '';
                if (enc.encode(nm).length > 100) {
                    const cut = nm.lastIndexOf('/', 155);
                    if (cut > 0) { prefix = nm.slice(0, cut); nm = nm.slice(cut + 1); }
                }
                const put = (str, off, len) => {
                    const b = enc.encode(str);
                    buf.set(b.subarray(0, len), off);
                };
                put(nm, 0, 100);
                put(tarOctal(0o644, 8), 100, 8);
                put(tarOctal(0, 8), 108, 8);
                put(tarOctal(0, 8), 116, 8);
                put(tarOctal(size, 12), 124, 12);
                put(tarOctal(mtime, 12), 136, 12);
                for (let i = 148; i < 156; i++) buf[i] = 0x20;   // 校验和先填空格
                buf[156] = 0x30;                                  // typeflag '0' = 普通文件
                put('ustar' + TAR_NUL + '00', 257, 8);
                put('root', 265, 32);
                put('root', 297, 32);
                put(prefix, 345, 155);
                let sum = 0;
                for (let i = 0; i < 512; i++) sum += buf[i];
                put(sum.toString(8).padStart(6, '0') + TAR_NUL + ' ', 148, 8);
                return buf;
            }

            // groups: [{folderName, files:[File]}]  looseFiles: [File]
            async function buildTarGz(groups, looseFiles) {
                const parts = [];
                const entries = [];
                for (const g of (groups || [])) {
                    for (const f of (g.files || [])) {
                        let rel = f._relPath || f.webkitRelativePath || f.name;
                        if (g.folderName && !rel.startsWith(g.folderName + '/')) {
                            rel = g.folderName + '/' + rel.replace(/^\/+/, '');
                        }
                        entries.push([rel, f]);
                    }
                }
                for (const f of (looseFiles || [])) entries.push([f.name, f]);

                for (const [rel, f] of entries) {
                    const mtime = Math.floor((f.lastModified || Date.now()) / 1000);
                    parts.push(tarHeader(rel, f.size, mtime));
                    parts.push(f);
                    const pad = (512 - (f.size % 512)) % 512;
                    if (pad) parts.push(new Uint8Array(pad));
                }
                parts.push(new Uint8Array(1024));   // 两个结束块

                const tarBlob = new Blob(parts, { type: 'application/x-tar' });
                const base = (groups && groups[0] && groups[0].folderName) ? groups[0].folderName : 'archive';
                if (typeof CompressionStream === 'function') {
                    const gz = await new Response(tarBlob.stream().pipeThrough(new CompressionStream('gzip'))).blob();
                    return { blob: gz, name: base + '.tar.gz' };
                }
                return { blob: tarBlob, name: base + '.tar' };
            }

            async function zipAndUpload(groups, looseFiles) {
                const statusEl = document.getElementById('formUploadStatus');
                if (statusEl) statusEl.textContent = '正在打包并压缩（' + ((groups || []).length) + ' 个文件夹）…';
                const { blob, name } = await buildTarGz(groups, looseFiles);
                if (statusEl) statusEl.textContent = '压缩完成：' + name + '（' + (blob.size / 1048576).toFixed(2) + ' MB），开始上传…';
                const file = new File([blob], name, { type: 'application/gzip', lastModified: Date.now() });
                return await uploadFiles([file], {});
            }

            // 打散上传：把选中的文件逐个直接放进文件列表（不打包、不压缩）
            // 同名文件自动用「目录__文件名」区分，避免互相覆盖；File 不能改名，所以包一层新 File
            async function flatUpload(groups, looseFiles) {
                const statusEl = document.getElementById('formUploadStatus');
                const originals = [];
                for (const g of (groups || [])) {
                    for (const f of (g.files || [])) originals.push(f);
                }
                for (const f of (looseFiles || [])) originals.push(f);
                if (!originals.length) return;
                const used = new Set();
                const files = [];
                for (const f of originals) {
                    const rel = (fileRelPath(f) || f.name || '').replace(/^\/+/, '');
                    const base = rel.split('/').pop() || f.name;
                    let name = base;
                    if (used.has(name)) name = rel.replace(/\//g, '__');
                    let n = 2;
                    while (used.has(name)) name = rel.replace(/\//g, '__') + '(' + (n++) + ')';
                    used.add(name);
                    let nf = f;
                    if (name !== f.name) {
                        try { nf = new File([f], name, { type: f.type, lastModified: f.lastModified || Date.now() }); }
                        catch (e) { nf = f; }
                    }
                    try { nf._relPath = name; } catch (e) {}
                    files.push(nf);
                }
                if (statusEl) statusEl.textContent = '逐个上传 ' + files.length + ' 个文件…';
                return await uploadFiles(files, {});
            }

            async function showFolderConfirm(groups, looseFiles, structureLost, append, uploadMode) {
                // 「上传文件夹」选定方式后不再逐文件确认：压缩 → 打成一个 tar.gz；打散 → 逐个直接上传
                if (uploadMode === 'zip') {
                    try { return await zipAndUpload(groups, looseFiles); }
                    catch (e) { alert('压缩上传失败：' + e.message); return; }
                }
                if (uploadMode === 'flat') {
                    try { return await flatUpload(groups, looseFiles); }
                    catch (e) { alert('打散上传失败：' + e.message); return; }
                }
                if (!append) folderPending = null;
                addGroupsToPending(groups || [], looseFiles || [], structureLost);
            }
            function cancelFolderUpload() {
                folderPending = null;
                folderPickAppend = false;
                const el = document.getElementById('folderConfirmModal');
                if (el) el.style.display = 'none';
            }
            function confirmFolderUpload() {
                const pending = folderPending;
                if (!pending) { cancelFolderUpload(); return; }
                applyFolderSplit(pending);   // 勾选了子文件夹则转成多个独立上传组
                cancelFolderUpload();
                uploadFolder(pending);
            }
            // 选择文件夹：优先用 File System Access API（https/localhost 可用，但标准规定一次只返回一个目录）；
            // 否则回退 webkitdirectory。两者都靠弹窗「＋ 继续添加文件夹」累积多个，或直接拖拽多个文件夹。
            // 触发 webkitdirectory 原生选择器；上传方式挂在 input 的 dataset 上，由 onchange 带回
            function pickFolderViaInput(addMore, uploadMode) {
                folderPickAppend = !!addMore;
                const inp = document.getElementById('folderInput');
                if (!inp) return;
                try { inp.value = ''; } catch (e) {}
                try { inp.dataset.uploadMode = (uploadMode === 'zip') ? 'zip' : 'flat'; } catch (e) {}
                inp.click();
            }
            async function openFolderPicker(addMore, uploadMode) {
                if (!addMore) { folderPending = null; folderPickAppend = false; }
                // 非安全上下文或浏览器不支持该 API 时，直接同步触发 input，避免丢失用户手势
                if (!window.isSecureContext || typeof window.showDirectoryPicker !== 'function') {
                    pickFolderViaInput(addMore, uploadMode);
                    return;
                }
                const nativeHandles = await pickDirectoriesNative();
                if (nativeHandles === null) {
                    pickFolderViaInput(addMore, uploadMode);
                    return;
                }
                if (!nativeHandles.length) return;  // 用户取消
                let groups = [];
                try { groups = await collectGroupsFromDirectoryHandles(nativeHandles); } catch (e) { groups = []; }
                if (groups.length) showFolderConfirm(groups, [], false, !!addMore, uploadMode);
            }
            // webkitdirectory 回退：webkitRelativePath 已含顶层文件夹名，按首段分组
            function groupsFromFileList(fileList) {
                const map = new Map();
                for (let i = 0; i < fileList.length; i++) {
                    const f = fileList[i];
                    const rel = f.webkitRelativePath || f.name;
                    try { f._relPath = rel; } catch (e) {}
                    const slash = rel.indexOf('/');
                    const rootName = slash >= 0 ? rel.slice(0, slash) : '';
                    if (!map.has(rootName)) {
                        map.set(rootName, { folderName: rootName || '文件夹', files: [], emptyDirs: [] });
                    }
                    map.get(rootName).files.push(f);
                }
                return Array.from(map.values());
            }
            function uploadFolderFromInput(fileList, uploadMode) {
                if (!fileList || !fileList.length) return;
                const groups = groupsFromFileList(fileList);
                showFolderConfirm(groups, [], false, folderPickAppend, uploadMode);
                folderPickAppend = false;
                const inp = document.getElementById('folderInput');
                if (inp) { try { inp.value = ''; delete inp.dataset.uploadMode; } catch (e) {} }
            }

            // 同一文件夹（名称/文件数/总大小/首个文件路径一致）的会话 key：刷新后可续传
            function folderResumeKey(folderName, files, totalBytes) {
                const first = files.length ? fileRelPath(files[0]) : '';
                return 'ocs-folder:' + folderName + ':' + files.length + ':' + totalBytes + ':' + first;
            }
            // 多文件夹上传主流程：逐个 init → 上传 → /zip → 轮询，全部完成后统一刷新
            async function uploadFolder(pending) {
                const statusEl = document.getElementById('formUploadStatus');
                const groups = (pending.groups || []).slice();
                const looseFiles = pending.looseFiles || [];
                const failed = [];
                for (let i = 0; i < groups.length; i++) {
                    const ok = await uploadFolderGroup(groups[i], i + 1, groups.length, statusEl);
                    if (!ok) failed.push(groups[i].folderName || '文件夹');
                }
                if (looseFiles.length) {
                    statusEl.textContent = (groups.length ? '文件夹处理完成，' : '') + '正在上传散文件...';
                    const res = await uploadFiles(looseFiles, { noReload: true });
                    if (res.fail > 0) failed.push(res.failedNames.join('; '));
                }
                if (failed.length) {
                    statusEl.textContent = `上传未完成：${failed.length} 项失败 → ${failed.join('; ')}（暂存已保留，重新选择可续传）`;
                    return;
                }
                if (groups.length || looseFiles.length) {
                    statusEl.textContent = (groups.length > 1
                        ? `全部 ${groups.length} 个文件夹已打包完成`
                        : '上传完成') + '，正在刷新...';
                    setTimeout(() => window.location.reload(), 800);
                }
            }
            async function uploadFolderGroup(group, index, totalGroups, statusEl) {
                const files = group.files || [];
                const folderName = group.folderName || '文件夹';
                const emptyDirs = group.emptyDirs || [];
                if (!files.length && !emptyDirs.length) return true;
                let totalBytes = 0;
                for (let i = 0; i < files.length; i++) totalBytes += files[i].size || 0;
                const prefix = totalGroups > 1 ? `[${index}/${totalGroups}] ${folderName}：` : '';
                const resumeKey = folderResumeKey(folderName, files, totalBytes);
                let resumeId = null;
                try { resumeId = localStorage.getItem(resumeKey); } catch (e) { resumeId = null; }
                statusEl.textContent = prefix + '创建文件夹上传会话...';
                let info;
                try {
                    const initResp = await obsFetch('/api/folder/init', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({
                            folder_name: folderName,
                            total_files: files.length,
                            total_bytes: totalBytes,
                            empty_dirs: emptyDirs,
                            resume_folder_id: resumeId || null
                        })
                    });
                    if (!initResp.ok) { statusEl.textContent = prefix + '创建会话失败: ' + await initResp.text(); return false; }
                    info = await initResp.json();
                } catch (e) {
                    statusEl.textContent = prefix + '创建会话失败: ' + e;
                    return false;
                }
                const folderId = info.folder_id;
                try { localStorage.setItem(resumeKey, folderId); } catch (e) {}
                if (files.length) {
                    const res = await uploadFiles(files, { folderId: folderId, noReload: true });
                    if (res.fail > 0) {
                        statusEl.textContent = `${prefix}上传未完成：成功${res.success}个，失败${res.fail}个 → ${res.failedNames.join('; ')}（暂存已保留，重新选择可续传）`;
                        return false;
                    }
                }
                statusEl.textContent = prefix + '文件上传完成，正在打包 zip...';
                try {
                    const zipResp = await obsFetch('/api/folder/' + folderId + '/zip', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ zip_name: folderName + '.zip' })
                    });
                    if (!zipResp.ok) { statusEl.textContent = prefix + '打包失败: ' + await zipResp.text(); return false; }
                } catch (e) {
                    statusEl.textContent = prefix + '打包失败: ' + e;
                    return false;
                }
                return await pollFolderZip(folderId, resumeKey, prefix);
            }
            async function pollFolderZip(folderId, resumeKey, prefix) {
                const statusEl = document.getElementById('formUploadStatus');
                for (let i = 0; i < 600; i++) {
                    await new Promise((resolve) => setTimeout(resolve, 1000));
                    try {
                        const r = await obsFetch('/api/folder/' + folderId + '/zip/status', { cache: 'no-store' });
                        if (!r.ok) { statusEl.textContent = (prefix || '') + '查询打包状态失败: ' + await r.text(); return false; }
                        const st = await r.json();
                        if (st.status === 'done') {
                            try { localStorage.removeItem(resumeKey); } catch (e) {}
                            statusEl.textContent = `${prefix || ''}打包完成：${st.zip_name} (${fmtSize(st.zip_size || 0)})`;
                            return true;
                        }
                        if (st.status === 'failed') {
                            statusEl.textContent = (prefix || '') + '打包失败: ' + (st.error || '未知错误') + '（暂存已保留，可重试）';
                            return false;
                        }
                        statusEl.textContent = (prefix || '') + '正在打包 zip...';
                    } catch (e) {
                        // 网络抖动：继续轮询
                    }
                }
                statusEl.textContent = (prefix || '') + '打包超时，请稍后刷新页面查看结果';
                return false;
            }

            // 首页粘贴区：磁力链接走 libtorrent，http(s) 下载链接由服务器下载
            // （进度和选文件在右上角「设置」里看；.torrent 直链会自动转成种子流程）
            async function submitDlLink(raw) {
                const target = (raw || '').trim();
                const el = document.getElementById('formUploadStatus');
                if (!target) return;
                const isHttp = /^https?:\/\//i.test(target);
                if (!isHttp && !/^magnet:\?/i.test(target)) {
                    if (el) el.textContent = '只支持磁力链接（magnet:?）或 http(s) 直链';
                    return;
                }
                if (el) el.textContent = isHttp ? '已提交直链下载任务…' : '已提交磁力任务，正在获取元数据…';
                try {
                    const r = await fetch('/api/dl/magnet', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify(isHttp ? { url: target } : { magnet: target }),
                    });
                    const d = await r.json();
                    if (!r.ok || !d.ok) throw new Error(d.error || ('HTTP ' + r.status));
                    if (el) el.textContent = isHttp
                        ? ('已开始下载' + (d.name ? '：' + d.name : '') + '，进度在右上角「设置」里')
                        : '已开始取元数据，进度和选文件都在右上角「设置」里';
                    setTimeout(() => { if (el && el.textContent.indexOf('右上角') >= 0) el.textContent = ''; }, 8000);
                } catch (err) {
                    if (el) el.textContent = '下载任务失败：' + err.message;
                    else alert('下载任务失败：' + err.message);
                }
            }
            const submitMagnet = submitDlLink;   // 粘贴入口沿用旧名字

            // 页面任意位置粘贴：优先用 Entry API 还原文件夹结构；纯文本粘贴保持默认行为
            // 页面粘贴统一入口（捕获阶段）：先同步分流「文件夹 / 文件 / 文本」。
            // 文件与文本同时存在时文件优先，绝不把文件名/路径 append 到公告栏。
            document.addEventListener('paste', function (e) {
                const cb = (e && e.clipboardData) || window.clipboardData;
                if (!cb) return;
                const snap = snapshotClipboardPaste(cb);
                if (snap.hasDirectory || snap.files.length > 0) {
                    // 文件/文件夹路径已经消费本次 Ctrl+V；清掉公告栏的 250ms
                    // 异步文本兜底，避免文件粘贴后又提示“剪贴板为空”。
                    const na = document.getElementById('notice-content');
                    if (na) na.__ctrlVPending = 0;
                }

                // 1) 文件夹：保留目录层级，交给现有文件夹 init/PUT/zip 流程
                if (snap.hasDirectory) {
                    e.preventDefault();
                    e.stopPropagation();
                    const roots = snap.dirEntries.concat(snap.fileEntries);
                    (async function () {
                        let res = null;
                        try { res = await collectEntriesFromRoots(roots); } catch (err) { res = null; }
                        if (res && (res.groups.length > 0 || res.looseFiles.length > 0)) {
                            showFolderConfirm(res.groups, res.looseFiles, false, false);
                        } else {
                            const st = document.getElementById('formUploadStatus');
                            if (st) {
                                st.textContent = '粘贴的文件夹为空，未发现可上传文件';
                                setTimeout(function () { st.textContent = ''; }, 3000);
                            }
                        }
                    })();
                    return;
                }

                // 2) 文件/图片：直接走既有 uploadFiles（单文件/多文件同一入口）
                if (snap.files.length > 0) {
                    e.preventDefault();
                    e.stopPropagation();
                    const named = snap.files.map(function (f, i) { return withPasteName(f, i); });
                    const st = document.getElementById('formUploadStatus');
                    if (st) st.textContent = '检测到剪贴板文件，开始上传...';
                    uploadFiles(named);
                    return;
                }

                // 3) 纯文本：可编辑区域交给公告栏自己的 paste（append）；
                //    非编辑区域保留原来的磁力/直链下载确认。
                if (snap.text) {
                    const tgt = e.target;
                    const editable = !!(tgt && (tgt.tagName === 'TEXTAREA' || tgt.tagName === 'INPUT'
                        || tgt.isContentEditable
                        || (tgt.closest && tgt.closest('textarea, input, [contenteditable="true"]'))));
                    if (editable) return;
                    const m = snap.text.match(/magnet:\\?[^\\s"']+/i);
                    const u = m ? null : snap.text.match(/https?:\\/\\/[^\\s"'<>]+/i);
                    const link = m ? m[0] : (u ? u[0] : '');
                    if (link) {
                        e.preventDefault();
                        if (typeof showLinkConfirm === 'function') showLinkConfirm(link);
                        else if (m && typeof submitMagnet === 'function') submitMagnet(link);
                        else if (typeof submitDlLink === 'function') submitDlLink(link);
                    }
                }
            }, true);


            document.addEventListener('DOMContentLoaded', () => {
                const zone = document.getElementById('uploadZone');
                if (!zone) return;
                ['dragenter', 'dragover', 'dragleave', 'drop'].forEach(evt => {
                    zone.addEventListener(evt, (e) => { e.preventDefault(); e.stopPropagation(); });
                });
                ['dragenter', 'dragover'].forEach(evt => {
                    zone.addEventListener(evt, () => { zone.style.borderColor = '#4A90D9'; zone.style.background = '#eef6ff'; });
                });
                ['dragleave', 'drop'].forEach(evt => {
                    zone.addEventListener(evt, () => { zone.style.borderColor = '#ccc'; zone.style.background = '#f9f9f9'; });
                });
                zone.addEventListener('drop', async (e) => {
                    e.preventDefault(); e.stopPropagation();
                    let entRes = null;
                    try { entRes = await entriesFromDataTransfer(e.dataTransfer); } catch (err) { entRes = null; }
                    if (entRes && (entRes.groups.length > 0 || entRes.looseFiles.length > 0)) {
                        if (entRes.groups.length > 0) {
                            showFolderConfirm(entRes.groups, entRes.looseFiles, false, false);
                        } else {
                            handleDragUpload(entRes.looseFiles);
                        }
                        return;
                    }
                    const files = e.dataTransfer.files;
                    if (files.length > 0) handleDragUpload(files);
                });
            });

            async function saveNotice() {
                try {
                    const response = await fetch('/save_notice', { method: 'POST' });
                    if (response.ok) {
                        const data = await response.json();
                        alert(`公告已保存为: ${data.filename}`);
                        window.location.reload();
                    } else {
                        const err = await response.json();
                        alert('保存失败: ' + (err.detail || '未知错误'));
                    }
                } catch (e) {
                    alert('保存出错: ' + e);
                }
            }

            function copyNoticeToClipboard() {
                try {
                    const contentEl = document.getElementById('notice-content');
                    const content = contentEl.value || '';

                    if (navigator.clipboard && navigator.clipboard.writeText) {
                        navigator.clipboard.writeText(content)
                            .then(() => {})
                            .catch(() => legacyCopy(contentEl, content));
                    } else {
                        legacyCopy(contentEl, content);
                    }
                } catch (e) {
                    alert('复制出错: ' + e);
                }
            }

            function legacyCopy(el, text) {
                try {
                    const ta = document.createElement('textarea');
                    ta.value = text;
                    ta.style.position = 'fixed';
                    ta.style.top = '-1000px';
                    ta.style.left = '-1000px';
                    document.body.appendChild(ta);
                    ta.focus();
                    ta.select();
                    const ok = document.execCommand('copy');
                    document.body.removeChild(ta);
                    if (!ok) {
                        alert('复制失败，请手动选择文本后复制');
                    }
                } catch (err) {
                    try {
                        el.focus();
                        el.select();
                        const ok2 = document.execCommand('copy');
                        if (!ok2) {
                            alert('复制失败，请手动选择文本后复制');
                        }
                    } catch (err2) {
                        alert('复制失败，请手动选择文本后复制');
                    }
                }
            }

            // 公告栏粘贴：统一走 append（不覆盖、不按光标插入），手机长按粘贴与
            // 桌面 Ctrl+V 都落到这里；读不到 clipboardData 时再用异步剪贴板兜底。
            function appendNoticeText(text) {
                var el = document.getElementById('notice-content');
                if (!el) return false;
                var add = String(text == null ? '' : text);
                if (!add) return false;
                el.value = (el.value || '') + add;
                el.dispatchEvent(new Event('input', { bubbles: true }));
                try {
                    el.focus();
                    el.setSelectionRange(el.value.length, el.value.length);
                } catch (e) {}
                var st = document.getElementById('formUploadStatus');
                if (st) {
                    st.textContent = '已追加粘贴内容';
                    setTimeout(function () { st.textContent = ''; }, 1500);
                }
                return true;
            }

            function pasteClipboardIntoNotice() {
                var st = document.getElementById('formUploadStatus');
                if (!(navigator.clipboard && navigator.clipboard.readText)) {
                    if (st) {
                        st.textContent = '浏览器不支持读取剪贴板，请长按输入框选择粘贴';
                        setTimeout(function () { st.textContent = ''; }, 2500);
                    }
                    return;
                }
                navigator.clipboard.readText().then(function (t) {
                    if (!appendNoticeText(t) && st) {
                        st.textContent = '剪贴板为空';
                        setTimeout(function () { st.textContent = ''; }, 1500);
                    }
                }).catch(function () {
                    if (st) {
                        st.textContent = '未授权读取剪贴板，请长按输入框选择粘贴';
                        setTimeout(function () { st.textContent = ''; }, 2500);
                    }
                });
            }

            // Notice Board Logic
            document.addEventListener('DOMContentLoaded', () => {
                const noticeArea = document.getElementById('notice-content');
                // 公告栏粘贴超链接/磁力：文字照常粘进去，同时弹下载确认
                if (noticeArea && !noticeArea.__noticePasteBound) {
                    noticeArea.__noticePasteBound = true;
                    // 手机 Chrome：软键盘常常不发 ctrlKey，textarea 自身监听兜底
                    if (!noticeArea.__noticeKeysV2) {
                        noticeArea.__noticeKeysV2 = true;
                        noticeArea.addEventListener('keydown', function (ev) {
                            if (!(ev.ctrlKey || ev.metaKey)) return;
                            var k = (ev.key || '').toLowerCase();
                            if (k === 'x') {
                                ev.preventDefault();
                                if (typeof resetNotice === 'function') resetNotice();
                                else noticeArea.value = '';
                            } else if (k === 'c') {
                                var sel = String(window.getSelection() || '');
                                if (sel.trim()) return;
                                ev.preventDefault();
                                var text = noticeArea.value || '';
                                if (navigator.clipboard && navigator.clipboard.writeText) {
                                    navigator.clipboard.writeText(text).catch(function () {});
                                }
                            } else if (k === 'v') {
                                // Ctrl+V：不阻止默认，优先让 paste 事件带 clipboardData；
                                // 手机 Chrome / CDP 不发带数据的 paste 时，250ms 后读剪贴板兜底。
                                noticeArea.__ctrlVPending = Date.now();
                                setTimeout(function () {
                                    if (noticeArea.__ctrlVPending) {
                                        noticeArea.__ctrlVPending = 0;
                                        pasteClipboardIntoNotice();
                                    }
                                }, 250);
                            }
                        });
                    }
                    // Ctrl+C：没有选中文字时直接复制公告栏
                    if (!noticeArea.__noticeCopyBound) {
                        noticeArea.__noticeCopyBound = true;
                        noticeArea.__noticeCutBound = true;
                        document.addEventListener('keydown', function (ev) {
                            if (ev.defaultPrevented) return;
                            var key = (ev.key || '').toLowerCase();
                            if (!(ev.ctrlKey || ev.metaKey)) return;
                            if (key === 'x') {
                                // Ctrl+X：清空公告栏（等同右上角 x）
                                var t2 = ev.target || {};
                                var inNotice2 = (t2 === noticeArea);
                                if (!inNotice2 && (t2.tagName === 'TEXTAREA' || t2.tagName === 'INPUT' || t2.isContentEditable)) return;
                                ev.preventDefault();
                                if (typeof resetNotice === 'function') { resetNotice(); }
                                else { noticeArea.value = ''; }
                                var el2 = document.getElementById('formUploadStatus');
                                if (el2) { el2.textContent = '公告栏已清空'; setTimeout(function () { el2.textContent = ''; }, 1500); }
                                return;
                            }
                            if (key !== 'c') return;
                            var t = ev.target || {};
                            var inNotice = (t === noticeArea);
                            if (!inNotice && (t.tagName === 'TEXTAREA' || t.tagName === 'INPUT' || t.isContentEditable)) return;
                            var sel = (window.getSelection && String(window.getSelection())) || '';
                            if (sel.trim()) return;   // 有选中文字就走浏览器默认复制
                            var text = (noticeArea.value || '').trim();
                            if (!text) return;
                            ev.preventDefault();
                            var done = function () {
                                var el = document.getElementById('formUploadStatus');
                                if (el) { el.textContent = '已复制公告栏内容'; setTimeout(function () { el.textContent = ''; }, 1500); }
                            };
                            if (navigator.clipboard && navigator.clipboard.writeText) {
                                navigator.clipboard.writeText(text).then(done).catch(function () {});
                            } else {
                                var ta = document.createElement('textarea');
                                ta.value = text; document.body.appendChild(ta); ta.select();
                                try { document.execCommand('copy'); done(); } catch (e) {}
                                document.body.removeChild(ta);
                            }
                        });
                    }
                    noticeArea.addEventListener('paste', function (ev) {
                        var cb = ev.clipboardData || window.clipboardData;
                        // 文件/文件夹粘贴由 document 捕获阶段统一处理；这里绝不能把
                        // 文件当成空文本去读异步剪贴板（否则会误报“剪贴板为空”）。
                        if (cb) {
                            if (cb.files && cb.files.length) return;
                            if (cb.items) {
                                for (var fi = 0; fi < cb.items.length; fi++) {
                                    if (cb.items[fi] && cb.items[fi].kind === 'file') return;
                                }
                            }
                        }
                        var t = '';
                        if (cb) {
                            try { t = cb.getData('text/plain') || ''; } catch (err) { t = ''; }
                        }
                        // paste 事件到了：取消 Ctrl+V 的兜底，避免追加两次
                        noticeArea.__ctrlVPending = 0;
                        if (!t) {
                            // 文件粘贴交给页面级上传处理，避免误报“剪贴板为空”
                            if (cb && cb.items) {
                                for (var i = 0; i < cb.items.length; i++) {
                                    if (cb.items[i] && cb.items[i].kind === 'file') return;
                                }
                            }
                            if (cb && cb.files && cb.files.length) return;
                            // 手机 Chrome 有时 paste 事件里没有 clipboardData，改用异步读取
                            ev.preventDefault();
                            pasteClipboardIntoNotice();
                            return;
                        }
                        // 统一 append：不按光标插入、不覆盖原公告
                        ev.preventDefault();
                        appendNoticeText(t);
                        var mm = t.match(/magnet:\?[^\s"']+/i);
                        var uu = mm ? null : t.match(/https?:\/\/[^\s"'<>]+/i);
                        var link = mm ? mm[0] : (uu ? uu[0] : '');
                        if (link && typeof showLinkConfirm === 'function') {
                            setTimeout(function () { showLinkConfirm(link); }, 0);
                        }
                    }, true);
                }
                const statusIndicator = document.getElementById('ws-status-indicator');
                
                // WebSocket connection
                const wsProtocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
                // 使用当前 host 和 protocol 连接 WebSocket，路径为 /ws
                const wsUrl = `${wsProtocol}//${window.location.host}/ws`;
                
                let ws;
                let isConnected = false;

                function connect() {
                    statusIndicator.style.backgroundColor = 'yellow'; // Connecting
                    statusIndicator.title = `Connecting to ${wsUrl}...`;
                    console.log('Connecting to WebSocket:', wsUrl);
                    ws = new WebSocket(wsUrl);

                    ws.onopen = () => {
                        console.log('WebSocket connected');
                        isConnected = true;
                        statusIndicator.style.backgroundColor = 'green'; // Connected
                        statusIndicator.title = 'Connected';
                    };

                    ws.onmessage = (event) => {
                        console.log('WebSocket message received:', event.data);
                        try {
                            const data = JSON.parse(event.data);
                            if (data.type === 'init' || data.type === 'update') {
                                if (noticeArea.value !== data.content) {
                                    const start = noticeArea.selectionStart;
                                    const end = noticeArea.selectionEnd;
                                    
                                    noticeArea.value = data.content;
                                    
                                    if (document.activeElement === noticeArea) {
                                        noticeArea.setSelectionRange(start, end);
                                    }
                                }
                            }
                        } catch (e) {
                            console.error('Error parsing WebSocket message:', e);
                        }
                    };

                    ws.onclose = () => {
                        console.log('WebSocket disconnected, reconnecting...');
                        isConnected = false;
                        statusIndicator.style.backgroundColor = 'red'; // Disconnected
                        statusIndicator.title = 'Disconnected (Reconnecting...)';
                        setTimeout(connect, 3000);
                    };

                    ws.onerror = (err) => {
                        console.error('WebSocket error:', err);
                        ws.close();
                    };
                }

                connect();

                // 监听输入事件，发送更新
                noticeArea.addEventListener('input', () => {
                    if (ws && isConnected) {
                        ws.send(JSON.stringify({
                            type: 'update',
                            content: noticeArea.value
                        }));
                    }
                });

                // 暴露重置函数给全局作用域
                window.resetNotice = function() {
                    if (ws && isConnected) {
                        ws.send(JSON.stringify({
                            type: 'reset'
                        }));
                    } else {
                        alert('未连接到服务器，无法重置');
                    }
                };
            });
        </script>
        <script>
            // 上传/下载/接口只走当前页面 origin：LAN 打开就是 LAN，公网域名打开就是公网。
            // 不再探测 localhost 或回退另一个域名，避免 LAN 页面把上传/下载发到公网。
            var OBS_HOSTS = [""];
            var _obsBasePromise = null;
            function obsBase() {
                if (!_obsBasePromise) {
                    _obsBasePromise = Promise.resolve("");   // 相对地址 = 当前页面 origin
                }
                return _obsBasePromise;
            }
            async function obsFetch(url, opts) {
                var base = await obsBase();
                return fetch(base + url, opts);
            }
            obsBase();   // 页面加载即预热探测，首次上传无需等待

            function _fileUrl(host, name) {
                return host + "/" + String(name).split("/").map(encodeURIComponent).join("/");
            }

            // 下载/查看地址：页面加载后统一改写为当前页面 origin（相对地址）。
            // 关键：不能在点击回调里先 preventDefault 再异步探测、之后用 a.click() 触发下载——
            // 程序化点击发生在用户手势之外，会被浏览器当作弹窗拦截（点击「没反应」）；
            // 而复制链接粘贴到地址栏属于直接导航，不受拦截，所以才「粘贴能下、点击不能」。
            // 正确做法：在页面加载时把 href 写好，点击走浏览器原生跳转；服务端响应带
            // Content-Disposition: attachment，原生跳转即直接下载。
            function applyDownloadHosts(base) {
                var links = document.querySelectorAll("a[data-name]");
                for (var i = 0; i < links.length; i++) {
                    var name = links[i].getAttribute("data-name") || "";
                    links[i].href = _fileUrl(base || "", name);   // base 为空则用相对地址（当前 origin）
                }
            }
            function initDownloadHosts() {
                obsBase().then(applyDownloadHosts);
            }
            if (document.readyState === "loading") {
                document.addEventListener("DOMContentLoaded", initDownloadHosts);
            } else {
                initDownloadHosts();
            }
        </script>
    </head>
    <body>

        <!-- 设置入口：右上角⚙，开关「每日 HLS 分片任务」（使用位置：本文件的 #settings-fab 样式与脚本） -->
        <style>
            /* 右上角操作组：贴在公告板「x」按钮正上方（app 下载 + 设置） */
            #settings-anchor{position:absolute;right:5px;bottom:calc(100% + 4px);z-index:9999;
                display:flex;align-items:center;gap:8px}
            #app-download,#tv-download{font-size:12px;line-height:22px;color:#2f7cf6;text-decoration:none;
                white-space:nowrap;padding:0 3px;border-radius:4px}
            #app-download:hover,#tv-download:hover{text-decoration:underline;background:#eef4ff}
            #settings-fab{width:22px;height:22px;border-radius:50%;
                border:1px solid #ddd;background:#fff;box-shadow:0 1px 4px rgba(0,0,0,.10);cursor:pointer;
                font-size:13px;line-height:20px;text-align:center;user-select:none}
            #settings-fab:hover{background:#f5f5f5}
            #settings-panel{position:absolute;top:calc(100% + 6px);right:0;z-index:9999;width:320px;background:#fff;
                border:1px solid #e2e2e2;border-radius:10px;box-shadow:0 8px 28px rgba(0,0,0,.16);padding:14px 16px;
                font-size:14px;color:#333}
            #settings-panel[hidden]{display:none}
            #settings-panel .sp-title{font-weight:600;margin-bottom:10px}
            #settings-panel .sp-row{display:flex;align-items:flex-start;gap:10px;cursor:pointer}
            #settings-panel .sp-row span{flex:1;line-height:1.35}
            #settings-panel .sp-row small{color:#999;font-size:12px}
            #settings-panel input[type=checkbox]{width:18px;height:18px;margin-top:2px;cursor:pointer}
            #settings-panel .sp-status{margin-top:10px;font-size:12px;color:#888}
            #settings-panel .sp-actions{display:flex;gap:8px;margin-top:10px;flex-wrap:wrap}
            #settings-panel .sp-actions button{padding:6px 10px;border:1px solid #d0d0d0;border-radius:6px;
                background:#fff;color:#333;cursor:pointer;font-size:12px}
            #settings-panel .sp-actions button:hover{background:#f5f5f5}
            #settings-panel .sp-actions button.primary{background:#4A90D9;border-color:#4A90D9;color:#fff}
            #settings-panel .sp-actions button.danger{color:#b42318;border-color:#f1b5b0}
        </style>
        <script>
        // 按钮标记在公告板里（页面靠后），所以等 DOM 就绪再初始化
        document.addEventListener('DOMContentLoaded', function () {
            const fab = document.getElementById('settings-fab');
            const panel = document.getElementById('settings-panel');
            const toggle = document.getElementById('hlsCronToggle');
            const status = document.getElementById('hlsCronStatus');
            const hlsAllBtn = document.getElementById('hlsAllBtn');
            const hlsResetBtn = document.getElementById('hlsResetBtn');
            if (!fab || !panel || !toggle) return;

            fab.addEventListener('click', (e) => {
                e.stopPropagation();
                panel.hidden = !panel.hidden;
            });
            document.addEventListener('click', (e) => {
                if (!panel.hidden && !panel.contains(e.target) && e.target !== fab) panel.hidden = true;
            });
            document.addEventListener('keydown', (e) => { if (e.key === 'Escape') panel.hidden = true; });

            // ---- 磁力下载：进度 + 勾选文件，都放在这个设置面板里 ----
            const dlSection = document.getElementById('dl-section');
            const dlList = document.getElementById('dl-list');
            const dlStatus = document.getElementById('dl-status');

            function fmtBytes(n) {
                if (!n) return '0 B';
                const u = ['B', 'KB', 'MB', 'GB', 'TB'];
                let i = 0;
                let v = n;
                while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
                return v.toFixed(v >= 10 || i === 0 ? 0 : 1) + ' ' + u[i];
            }

            function renderDl(tasks) {
                if (!dlSection || !dlList) return;
                if (!tasks || tasks.length === 0) {
                    dlSection.hidden = true;
                    dlList.innerHTML = '';
                    return;
                }
                dlSection.hidden = false;
                dlList.innerHTML = '';
                for (const t of tasks) {
                    const box = document.createElement('div');
                    box.style.cssText = 'background:#f6f7f9;border-radius:8px;padding:8px;margin-bottom:8px;font-size:12px;color:#333;';

                    const top = document.createElement('div');
                    top.style.cssText = 'display:flex;justify-content:space-between;gap:8px;';
                    const nm = document.createElement('span');
                    nm.textContent = t.name || '(等待元数据)';
                    nm.style.cssText = 'overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:60%;';
                    const st = document.createElement('span');
                    st.style.color = t.done ? '#1a9c56' : (t.error ? '#d33' : '#888');
                    if (t.phase === 'choose') st.textContent = '选择文件';
                    else st.textContent = t.done
                        ? ('完成 · 留了 ' + ((t.files && t.files.length) || 0) + ' 个')
                        : (t.error ? '出错' : (t.percent > 0 ? t.percent + '%' : '找资源中…'));
                    top.appendChild(nm);
                    top.appendChild(st);
                    box.appendChild(top);

                    if (t.phase === 'choose' && t.fileList && t.fileList.length) {
                        const fl = document.createElement('div');
                        fl.style.cssText = 'display:flex;flex-direction:column;gap:2px;max-height:170px;overflow:auto;margin:6px 0;';
                        t.fileList.forEach((f) => {
                            const lab = document.createElement('label');
                            lab.style.cssText = 'display:flex;align-items:center;gap:6px;font-size:11px;';
                            const cb = document.createElement('input');
                            cb.type = 'checkbox';
                            cb.checked = true;
                            cb.className = 'dl-file';
                            cb.dataset.gid = t.gid;
                            cb.dataset.index = String(f.index);
                            const txt = document.createElement('span');
                            txt.textContent = f.name + '  (' + fmtBytes(f.size) + ')';
                            txt.style.cssText = 'overflow:hidden;text-overflow:ellipsis;white-space:nowrap;';
                            lab.appendChild(cb);
                            lab.appendChild(txt);
                            fl.appendChild(lab);
                        });
                        box.appendChild(fl);
                        const btn = document.createElement('button');
                        btn.textContent = '开始下载所选';
                        btn.style.cssText = 'width:100%;padding:6px;border:none;border-radius:6px;background:#4A90D9;color:#fff;cursor:pointer;';
                        btn.addEventListener('click', async () => {
                            const idx = Array.from(document.querySelectorAll('.dl-file'))
                                .filter((c) => c.checked && c.dataset.gid === t.gid)
                                .map((c) => Number(c.dataset.index));
                            if (idx.length === 0) { alert('至少选一个文件'); return; }
                            btn.disabled = true;
                            btn.textContent = '开始中…';
                            try {
                                await fetch('/api/dl/start', {
                                    method: 'POST',
                                    headers: { 'Content-Type': 'application/json' },
                                    body: JSON.stringify({ gid: t.gid, indexes: idx }),
                                });
                            } catch (e) {}
                            refreshDl();
                        });
                        box.appendChild(btn);
                        dlList.appendChild(box);
                        continue;
                    }

                    const bar = document.createElement('div');
                    bar.style.cssText = 'height:4px;background:#e3e5e8;border-radius:2px;overflow:hidden;margin-top:6px;';
                    const fill = document.createElement('div');
                    fill.style.cssText = 'height:100%;width:' + Math.max(2, Math.min(100, t.percent || 0)) + '%;background:' + (t.done ? '#1a9c56' : '#4A90D9') + ';transition:width .3s;';
                    bar.appendChild(fill);
                    box.appendChild(bar);

                    if (!t.done) {
                        const info = document.createElement('div');
                        info.style.cssText = 'font-size:11px;color:#999;margin-top:4px;';
                        info.textContent = fmtBytes(t.completed) + ' / ' + (t.total ? fmtBytes(t.total) : '?')
                            + '   ' + (t.speed ? fmtBytes(t.speed) + '/s' : '—')
                            + '   种子 ' + (t.seeders || 0);
                        box.appendChild(info);
                    }
                    dlList.appendChild(box);
                }
            }

            async function refreshDl() {
                try {
                    const r = await fetch('/api/dl/list', { cache: 'no-store' });
                    const d = await r.json();
                    renderDl(d.tasks || []);
                } catch (e) {
                    if (dlSection) dlSection.hidden = true;
                }
            }
            refreshDl();
            setInterval(refreshDl, 3000);

            function render(d) {
                toggle.checked = !!d.enabled;
                const slow = d.slow_timeout_count || 0;
                const pending = d.pending || 0;
                status.textContent = (d.enabled ? '已开启' : '已关闭')
                    + ' · 3 分钟超时 · 待转码 ' + pending + ' · slow_timeout ' + slow;
                status.title = slow ? ('已跳过：' + Object.keys(d.slow_timeouts || {}).join(String.fromCharCode(10))) : '';
            }

            async function load() {
                try {
                    const r = await fetch('/api/hls-cron', { cache: 'no-store' });
                    render(await r.json());
                } catch (e) { status.textContent = '读取失败：' + e.message; }
            }

            toggle.addEventListener('change', async () => {
                status.textContent = '保存中…';
                try {
                    const r = await fetch('/api/hls-cron', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ enabled: toggle.checked })
                    });
                    const d = await r.json();
                    render(d);
                } catch (e) { status.textContent = '保存失败：' + e.message; }
            });

            if (hlsAllBtn) hlsAllBtn.addEventListener('click', async () => {
                status.textContent = '已提交全量转码，后台串行执行…';
                try {
                    await fetch('/api/hls-cron', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ enabled: true })
                    });
                    const r = await fetch('/hls/generate-all', { method: 'POST' });
                    const d = await r.json();
                    status.textContent = '已排队 ' + (d.pending || 0) + ' 个 · slow_timeout '
                        + (d.slow_timeout_count || 0) + '（1 路 ffmpeg 串行）';
                } catch (e) { status.textContent = '提交失败：' + e.message; }
            });

            if (hlsResetBtn) hlsResetBtn.addEventListener('click', async () => {
                if (!confirm('清空全部 slow_timeout 标记？清空后这些视频会再次进入自动转码。')) return;
                status.textContent = '重置中…';
                try {
                    const r = await fetch('/api/hls/slow-timeout/reset', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({})
                    });
                    const d = await r.json();
                    status.textContent = '已重置 ' + (d.removed || 0) + ' 个标记';
                } catch (e) { status.textContent = '重置失败：' + e.message; }
            });

            load();
        });
        </script>
        <!-- 页面标题：点击跳转到 /video 视频页（使用位置：.site-title 样式） -->
        <h1 class="site-title"><a href="/video">__SITE_NAME__</a></h1>


        <!-- 上传文件夹方式选择：打散上传 / 压缩上传（使用位置：chooseFolderUploadMode） -->
        <div id="folderModeModal" style="display:none; position:fixed; inset:0; z-index:10000; background:rgba(0,0,0,.45);">
            <div style="position:absolute; left:50%; top:50%; transform:translate(-50%,-50%); width:min(440px,92vw);
                        background:#fff; border-radius:12px; box-shadow:0 12px 40px rgba(0,0,0,.28); padding:20px 22px;">
                <div style="font-size:16px; font-weight:600; margin-bottom:6px;">上传文件夹</div>
                <div style="font-size:13px; color:#888; line-height:1.5; margin-bottom:16px;">
                    请选择处理方式：打散上传把每个文件单独放进文件列表；压缩上传把整个文件夹打成一个包。
                </div>
                <button type="button" onclick="pickFolderMode('files')" style="display:block; width:100%; text-align:left;
                        padding:12px 14px; margin-bottom:10px; border:1px solid #dcdcdc; border-radius:8px;
                        background:#fff; cursor:pointer; font-size:14px;">
                    <b>打散上传</b><br><span style="font-size:12px; color:#888;">遍历出每个文件逐个上传，文件列表里看到的是一个个文件（不打包；同名自动加目录前缀）</span>
                </button>
                <button type="button" onclick="pickFolderMode('zip')" style="display:block; width:100%; text-align:left;
                        padding:12px 14px; margin-bottom:14px; border:1px solid #dcdcdc; border-radius:8px;
                        background:#fff; cursor:pointer; font-size:14px;">
                    <b>压缩上传</b><br><span style="font-size:12px; color:#888;">整个文件夹打成 <code>.tar.gz</code>，作为一个文件上传（保留目录结构）</span>
                </button>
                <div style="text-align:right;">
                    <button type="button" onclick="closeFolderMode()" style="padding:6px 16px; border:1px solid #ccc;
                            background:#fff; border-radius:6px; cursor:pointer;">取消</button>
                </div>
            </div>
        </div>
        <!-- 公告板模块 -->
        <div class="notice-board">
            <!-- 设置入口：绝对定位在「x」按钮正上方 -->
            <div id="settings-anchor">
                __APP_DOWNLOAD__
                <div id="settings-fab" title="设置" role="button" aria-label="设置">⚙</div>
                <div id="settings-panel" hidden>
                    <div class="sp-title">设置</div>
                    <label class="sp-row">
                        <span>HLS 全量转码<br><small>默认开启；缺失分片串行生成。单视频超过 3 分钟标记 slow_timeout，杀 ffmpeg 并永久跳过，需手动重置。</small></span>
                        <input type="checkbox" id="hlsCronToggle">
                    </label>
                    <div class="sp-actions">
                        <button type="button" id="hlsAllBtn" class="primary">立即全量转码</button>
                        <button type="button" id="hlsResetBtn" class="danger">重置超时标记</button>
                    </div>
                    <div class="sp-status" id="hlsCronStatus">读取中…</div>
                    <!-- 下载进度：磁力（含 .torrent 直链）和直链文件都在这里看 -->
                    <div id="dl-section" hidden>
                        <div class="sp-title" style="margin-top:14px">下载</div>
                        <div id="dl-list"></div>
                        <div class="sp-status" id="dl-status"></div>
                    </div>
                </div>
            </div>
            <div id="ws-status-indicator" title="Connecting..."></div>
            <button class="btn-close-notice" onclick="resetNotice()" title="重置公告">x</button>
            <textarea id="notice-content" placeholder="公告板..."></textarea>
            <div class="notice-copy-bar">
                <button class="notice-copy-btn" onclick="copyNoticeToClipboard()">复制公告到剪贴板</button>
                <button class="notice-save-btn" onclick="saveNotice()" title="保存公告">保存</button>
            </div>
        </div>

        <div id="uploadZone" style="margin: 20px 0; padding: 30px; border: 2px dashed #ccc; background: #f9f9f9; text-align: center; border-radius: 8px; transition: border-color 0.3s, background 0.3s;">
            <p style="font-size: 0.8em; margin: 0 0 10px 0; color: #999;">拖拽文件/文件夹到此处上传（文件夹可一次拖入多个），或在页面按 Ctrl+V / Cmd+V 粘贴上传；磁力链接和 http(s) 下载链接也可以直接粘贴</p>
            <p style="font-size: 0.8em; margin: 0 0 10px 0; color: #999;">文件托管上传： <code>curl --upload-file file.txt {url_head}/file.txt</code></p>
            <input type="file" id="formFile" onchange="uploadFiles(this.files)" style="display:none;" multiple>
            <!-- 文件夹上传：https/localhost 优先 showDirectoryPicker（一次一个目录）；webkitdirectory 为回退；弹窗内「继续添加文件夹」累积 -->
            <input type="file" id="folderInput" webkitdirectory directory multiple onchange="uploadFolderFromInput(this.files, this.dataset.uploadMode)" style="display:none;">
            <button type="button" onclick="document.getElementById('formFile').click()" style="cursor:pointer; padding:6px 18px; border:1px solid #ccc; background:#fff; border-radius:4px;">上传文件</button>
            <button type="button" onclick="chooseFolderUploadMode()" title="先选上传方式：逐文件上传，或整个文件夹打包成 tar.gz" style="cursor:pointer; padding:6px 18px; border:1px solid #ccc; background:#fff; border-radius:4px; margin-left:8px;">上传文件夹</button>
            <span id="formUploadStatus" style="display:block; margin-top:8px; font-size:0.85em; color:#999;"></span>
        </div>

        <!-- 粘贴上传确认对话框（默认隐藏；使用位置：showPasteConfirm 显示 / cancelPasteUpload 隐藏 / confirmPasteUpload 确认后走 uploadFiles） -->
        <div id="pasteConfirmModal" class="paste-modal-mask" style="display:none;">
            <div class="paste-modal">
                <h3>检测到剪贴板中的文件</h3>
                <p>共 <b id="pasteConfirmCount">0</b> 个文件，是否上传？</p>
                <ul id="pasteFileList" class="paste-file-list"></ul>
                <div class="paste-modal-actions">
                    <button type="button" class="paste-btn-cancel" onclick="cancelPasteUpload()">取消</button>
                    <button type="button" class="paste-btn-ok" onclick="confirmPasteUpload()">确认上传</button>
                </div>
            </div>
        </div>

        <!-- 文件夹上传确认对话框（默认隐藏；使用位置：showFolderConfirm / cancelFolderUpload / confirmFolderUpload） -->
        <div id="folderConfirmModal" class="paste-modal-mask" style="display:none;">
            <div class="paste-modal">
                <h3>已选择的文件夹（可多选）</h3>
                <p id="folderPickHint" class="folder-pick-hint"></p>
                <p>文件夹：<b id="folderConfirmName"></b></p>
                <ul id="folderGroupList" class="folder-group-list"></ul>
                <div id="folderSplitBox" style="display:none; margin:8px 0;">
                    <p id="folderSplitNote" class="folder-pick-hint"></p>
                    <ul id="folderSubList" class="folder-sub-list"></ul>
                </div>
                <p>共 <b id="folderConfirmCount">0</b> 个文件，合计 <b id="folderConfirmSize">0 B</b><span id="folderConfirmEmpty"></span></p>
                <p id="folderConfirmWarn" style="display:none; color:#c00;">粘贴只拿到文件列表、目录结构已丢失，是否继续扁平上传？</p>
                <ul id="folderFileList" class="paste-file-list"></ul>
                <div class="paste-modal-actions">
                    <button type="button" class="paste-btn-cancel" onclick="cancelFolderUpload()">取消</button>
                    <button type="button" id="folderAddMoreBtn" class="paste-btn-cancel folder-add-more" onclick="openFolderPicker(true)" style="display:none;">＋ 继续添加文件夹</button>
                    <button type="button" id="folderConfirmBtn" class="paste-btn-ok" onclick="confirmFolderUpload()">上传并打包</button>
                </div>
            </div>
        </div>

        <div class="sort-controls">
            排序方式: 
            <a href="?sort=time" class="{time_active}">按时间 (最新)</a>
            <a href="?sort=ext" class="{ext_active}">按扩展名 (A-Z)</a>
        </div>

        <ul>
    """
    
    # 动态设置 active 类
    time_active = "active" if sort != 'ext' else ""
    ext_active = "active" if sort == 'ext' else ""
    page_origin = _request_origin(request)
    html = html.replace("{time_active}", time_active).replace("{ext_active}", ext_active).replace("{url_head}", page_origin)
    
    if not files_list:
        html += '<li class="empty">暂无文件</li>'
    else:
        for f in files_list:
            file_url = f"{page_origin}/{f}"
            safe_f = html_escape(f)
            # 可预览的扩展名：点击文件名先进预览页（右上角有明显下载按钮）
            if is_previewable(f):
                name_link = (f'<a href="/preview/{quote(f, safe="")}" data-preview="{safe_f}" '
                             f'title="点击预览">{safe_f}</a>')
            else:
                name_link = f'<a href="{file_url}" target="_blank" data-name="{safe_f}">{safe_f}</a>'
            html += f'''
            <li>
                {name_link}
                <span class="actions">
                    <a href="{file_url}" download data-name="{safe_f}">下载</a>
                    <button class="btn-delete" onclick="deleteFile('{safe_f}')" title="删除">🗑️</button>
                </span>
            </li>
            '''
    
    html += """
        </ul>
    </body>
    </html>
    """
    html = html.replace("__SITE_NAME__", os.environ.get("SITE_NAME", "文件托管服务"))
    # 安卓 App 下载入口：upload 目录里放了 ocs.apk / ocstv.apk 才显示（TV 版另给一个链接）
    try:
        _updir = get_upload_dir()
        _apk_ok = os.path.exists(os.path.join(_updir, "ocs.apk"))
        _tv_ok = os.path.exists(os.path.join(_updir, "ocstv.apk"))
        _key_ok = os.path.exists(os.path.join(_updir, "tvkeytest.apk"))
    except Exception:
        _apk_ok = _tv_ok = _key_ok = False
    _links = []
    if _apk_ok:
        _links.append('<a id="app-download" href="/ocs.apk" download="ocs.apk" '
                      'title="下载 ocs 安卓版 App">安卓版</a>')
    if _tv_ok:
        _links.append('<a id="tv-download" href="/ocstv.apk" download="ocstv.apk" '
                      'title="下载 ocs 电视版 App（含无线显示）">TV版</a>')
    # 按键探针（tvkeytest.apk）不放右上角，走文件列表里的「下载」那一项
    html = html.replace("__APP_DOWNLOAD__", "".join(_links))
    return HTMLResponse(content=html)

def make_upload_id(filename: str, size: int, hash_algo: str, file_hash: str) -> str:
    safe_name = filename.replace("/", "_")
    return f"{hash_algo}:{file_hash}:{size}:{safe_name}"

def file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()

def chunk_fingerprint(path: str, chunk_size: int) -> str:
    """按 chunk_size 顺序切分文件，对各分片 sha256（hex）拼接后再取一次 sha256，作为整文件指纹。
    流式读取，内存占用 O(chunk_size)，不会把整个文件读进内存。
    与前端 computeChunkHashes + fileFingerprint 的实现一一对应。
    （使用位置：upload_init 秒传判定、upload_complete 整文件校验）"""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            part = f.read(chunk_size)
            if not part:
                break
            h.update(hashlib.sha256(part).hexdigest().encode())
    return h.hexdigest()

def _scan_uploaded_parts(up_dir: str):
    """枚举已上传分片（由 upload_init 放进线程池执行，避免阻塞事件循环）"""
    uploaded = []
    chunk_hashes = {}
    try:
        for name in os.listdir(up_dir):
            if name.endswith(".part"):
                try:
                    idx = int(name[:-5])
                    uploaded.append(idx)
                    chunk_hashes[idx] = file_sha256(os.path.join(up_dir, name))
                except Exception:
                    pass
    except Exception:
        uploaded = []
    return uploaded, chunk_hashes

# ============================================================================
# 文件夹上传：暂存区 / manifest / 配额 / 打包
# 流程：/api/folder/init 建会话 → 逐文件上传到 obs/.folder-staging/<id>/data/
#       → /api/folder/<id>/zip 后台打包 → 成功后删暂存，首页只留一个 zip
# ============================================================================

_FOLDER_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_MANIFEST_LOCK = threading.Lock()
# 文件夹最近活动时间（folder_id -> epoch 秒）：配额清理时绝不删除活跃会话
#   使用位置：_touch_folder / _cleanup_candidates
_folder_activity: Dict[str, float] = {}
_folder_activity_lock = threading.Lock()


def _touch_folder(folder_id: str) -> None:
    with _folder_activity_lock:
        _folder_activity[folder_id] = time.time()


def _folder_last_active(folder_id: str) -> float:
    with _folder_activity_lock:
        return _folder_activity.get(folder_id, 0.0)


def _staging_root() -> str:
    return os.path.join(get_upload_dir(), FOLDER_STAGING_ROOT)


def _check_folder_id(folder_id: str) -> str:
    """校验 folder_id 形态（uuid4().hex），避免借 folder_id 做目录穿越。"""
    if not folder_id or not _FOLDER_ID_RE.match(folder_id):
        raise HTTPException(status_code=400, detail="folder_id 非法")
    return folder_id


def _staging_dir(folder_id: str) -> str:
    return os.path.join(_staging_root(), _check_folder_id(folder_id))


def _staging_data_dir(folder_id: str) -> str:
    return os.path.join(_staging_dir(folder_id), "data")


def _manifest_path(folder_id: str) -> str:
    return os.path.join(_staging_dir(folder_id), "manifest.json")


def _safe_relpath(relpath: str) -> str:
    """把浏览器给的相对路径规范化，拒绝绝对路径 / 目录穿越 / NUL 字节。
    返回 posix 风格（/ 分隔）的相对路径。"""
    if relpath is None:
        raise HTTPException(status_code=400, detail="缺少 relpath")
    if "\x00" in str(relpath):
        raise HTTPException(status_code=400, detail="relpath 含非法字符")
    p = str(relpath).replace("\\", "/").strip()
    if not p:
        raise HTTPException(status_code=400, detail="relpath 不能为空")
    if p.startswith("/") or re.match(r"^[A-Za-z]:", p):
        raise HTTPException(status_code=400, detail="relpath 不能是绝对路径")
    parts = []
    for seg in p.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            raise HTTPException(status_code=400, detail="relpath 不能包含 ..")
        parts.append(seg)
    if not parts:
        raise HTTPException(status_code=400, detail="relpath 不能为空")
    return "/".join(parts)


def _resolve_staging_target(folder_id: str, relpath: str) -> str:
    """规范化 relpath 并解析为暂存 data 目录下的绝对路径，确保不越界。"""
    safe = _safe_relpath(relpath)
    base = os.path.realpath(_staging_data_dir(folder_id))
    target = os.path.realpath(os.path.join(base, *safe.split("/")))
    if target == base or not target.startswith(base + os.sep):
        raise HTTPException(status_code=400, detail="relpath 越界")
    return target


def _read_manifest(folder_id: str) -> Optional[dict]:
    try:
        with open(_manifest_path(folder_id), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _write_manifest(folder_id: str, manifest: dict) -> None:
    """原子写 manifest（先写临时文件再 replace），避免读到半截 JSON。"""
    path = _manifest_path(folder_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False)
    os.replace(tmp, path)


def _manifest_update(folder_id: str, mutate) -> Optional[dict]:
    """在全局锁内读-改-写 manifest；mutate(manifest) 原地修改。"""
    with _MANIFEST_LOCK:
        manifest = _read_manifest(folder_id)
        if manifest is None:
            return None
        mutate(manifest)
        manifest["updated_at"] = time.time()
        _write_manifest(folder_id, manifest)
        return manifest


def _manifest_mark_file(folder_id: str, relpath: str, size: int, sha256: str,
                        status: str = "done") -> None:
    def _mut(m):
        files = m.setdefault("files", {})
        files[relpath] = {
            "relpath": relpath,
            "size": int(size or 0),
            "sha256": sha256 or "",
            "status": status,
            "updated_at": time.time(),
        }
    _manifest_update(folder_id, _mut)


def _manifest_stats(manifest: dict) -> dict:
    files = manifest.get("files") or {}
    done = sum(1 for v in files.values() if v.get("status") == "done")
    partial = sum(1 for v in files.values() if v.get("status") != "done")
    return {
        "total_files": int(manifest.get("total_files") or 0),
        "done_files": done,
        "partial_files": partial,
        "total_bytes": int(manifest.get("total_bytes") or 0),
        "uploaded_bytes": sum(int(v.get("size") or 0) for v in files.values()
                              if v.get("status") == "done"),
    }


def _dir_size(path: str) -> int:
    total = 0
    try:
        for root, _dirs, files in os.walk(path):
            for name in files:
                try:
                    total += os.path.getsize(os.path.join(root, name))
                except OSError:
                    pass
    except OSError:
        pass
    return total


def _staging_entry_size(folder_id: str, path: str) -> int:
    """单个暂存会话的占用：优先用 manifest 声明的大小（避免每次 init 遍历数 GB 目录），
    manifest 不可用时才回退实际遍历；打包中的临时 zip 额外计入。"""
    total = 0
    manifest = _read_manifest(folder_id)
    if manifest is not None:
        try:
            total = max(0, int(manifest.get("total_bytes") or 0))
        except (TypeError, ValueError):
            total = 0
    if total <= 0:
        total = _dir_size(path)
    try:
        total += os.path.getsize(os.path.join(path, ".packing.zip.tmp"))
    except OSError:
        pass
    return total


def _staging_total_bytes() -> int:
    root = _staging_root()
    if not os.path.isdir(root):
        return 0
    total = 0
    for name in os.listdir(root):
        d = os.path.join(root, name)
        if os.path.isdir(d) and _FOLDER_ID_RE.match(name):
            total += _staging_entry_size(name, d)
    return total


def _cleanup_candidates(protect: Optional[str]) -> List[tuple]:
    """列出可清理的暂存会话 [(last_active, folder_id, size)]，按「最久未活动」升序。
    保护当前会话（protect）、最近仍在活跃的会话（FOLDER_ACTIVE_GRACE_SECONDS 内）以及正在打包的会话。"""
    root = _staging_root()
    if not os.path.isdir(root):
        return []
    now = time.time()
    out = []
    for name in os.listdir(root):
        if name == protect:
            continue
        d = os.path.join(root, name)
        if not os.path.isdir(d) or not _FOLDER_ID_RE.match(name):
            continue
        try:
            mtime = os.path.getmtime(os.path.join(d, "manifest.json"))
        except OSError:
            try:
                mtime = os.path.getmtime(d)
            except OSError:
                continue
        last_active = max(mtime, _folder_last_active(name))
        if now - last_active < FOLDER_ACTIVE_GRACE_SECONDS:
            continue   # 最近仍在活动：不删
        with _folder_jobs_lock:
            job = _folder_jobs.get(name) or {}
        if job.get("status") in ("queued", "running"):
            continue   # 正在打包：不删
        out.append((last_active, name, _staging_entry_size(name, d)))
    out.sort(key=lambda x: x[0])
    return out


def _enforce_staging_quota(extra_bytes: int, protect: Optional[str] = None) -> None:
    """确保新增 extra_bytes 后不超过 FOLDER_STAGING_LIMIT。
    空间不足时按「最久未活动优先」清理旧会话；清理后仍不足则拒绝新会话（活跃会话绝不删除）。"""
    if FOLDER_STAGING_LIMIT <= 0:
        return
    extra = max(0, int(extra_bytes or 0))
    total = _staging_total_bytes()
    if total + extra <= FOLDER_STAGING_LIMIT:
        return
    for _last_active, folder_id, size in _cleanup_candidates(protect):
        if total + extra <= FOLDER_STAGING_LIMIT:
            break
        shutil.rmtree(_staging_dir(folder_id), ignore_errors=True)
        total -= size
        with _folder_jobs_lock:
            _folder_jobs.pop(folder_id, None)
        with _folder_activity_lock:
            _folder_activity.pop(folder_id, None)
        log_line(f"文件夹暂存配额清理：删除会话 {folder_id}（{size} 字节，最久未活动）")
    if total + extra > FOLDER_STAGING_LIMIT:
        raise HTTPException(
            status_code=507,
            detail="暂存区空间不足（上限 %d 字节），请等待当前上传/打包完成或稍后重试" % FOLDER_STAGING_LIMIT,
        )


def _sanitize_zip_name(zip_name: Optional[str], folder_name: str) -> str:
    """生成安全的 zip 文件名：去掉路径分隔符与控制字符，补齐 .zip 后缀。"""
    raw = (zip_name or "").strip() or (folder_name or "").strip() or "folder"
    raw = raw.replace("\\", "/").split("/")[-1]
    raw = re.sub(r"[\x00-\x1f\x7f]", "", raw).strip().strip(".")
    if not raw:
        raw = "folder"
    if not raw.lower().endswith(".zip"):
        raw += ".zip"
    return raw


def _unique_zip_path(upload_dir: str, zip_name: str) -> str:
    """同名 zip 已存在时追加时间戳后缀，避免静默覆盖已有文件。"""
    candidate = os.path.join(upload_dir, zip_name)
    if not os.path.exists(candidate):
        return candidate
    stem, ext = os.path.splitext(zip_name)
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    candidate = os.path.join(upload_dir, f"{stem}-{stamp}{ext}")
    n = 1
    while os.path.exists(candidate):
        candidate = os.path.join(upload_dir, f"{stem}-{stamp}-{n}{ext}")
        n += 1
    return candidate


def _free_disk_bytes() -> int:
    try:
        return shutil.disk_usage(get_upload_dir()).free
    except OSError:
        return 0


def _pack_folder_sync(folder_id: str, zip_name: str) -> dict:
    """把暂存 data 目录打包成 zip（阻塞，调用方 offload 到线程）。
    校验：zip 可打开、文件条目数与 manifest 完成数一致、大小 > 0；成功后删除暂存目录。"""
    manifest = _read_manifest(folder_id)
    if manifest is None:
        raise RuntimeError("manifest 不存在")
    data_dir = _staging_data_dir(folder_id)
    if not os.path.isdir(data_dir):
        raise RuntimeError("暂存数据目录不存在")
    expected = int(manifest.get("total_files") or 0)
    done = sum(1 for v in (manifest.get("files") or {}).values() if v.get("status") == "done")
    if expected and done < expected:
        raise RuntimeError(f"仍有文件未上传完成（{done}/{expected}），暂不打包")
    empty_dirs = [d for d in (manifest.get("empty_dirs") or []) if isinstance(d, str)]

    upload_dir = get_upload_dir()
    os.makedirs(upload_dir, exist_ok=True)
    final_path = _unique_zip_path(upload_dir, zip_name)
    tmp_path = os.path.join(_staging_dir(folder_id), ".packing.zip.tmp")

    file_count = 0
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED,
                             allowZip64=True) as zf:
            for root, _dirs, files in os.walk(data_dir):
                for name in files:
                    src = os.path.join(root, name)
                    arc = os.path.relpath(src, data_dir).replace(os.sep, "/")
                    zf.write(src, arcname=arc)
                    file_count += 1
            # 空目录写成显式目录条目，解压后目录结构才完整
            for d in empty_dirs:
                safe = _safe_relpath(d)
                zf.writestr(safe.rstrip("/") + "/", b"")
        size = os.path.getsize(tmp_path)
        if size <= 0:
            raise RuntimeError("打包产物为空")
        # 校验：可打开、无损坏条目、文件条目数与 manifest 完成数一致
        with zipfile.ZipFile(tmp_path, "r") as zf:
            names = zf.namelist()
            actual_files = sum(1 for n in names if not n.endswith("/"))
            if zf.testzip() is not None:
                raise RuntimeError("zip 校验失败（存在损坏条目）")
        if expected and actual_files != expected:
            raise RuntimeError(f"zip 文件数 {actual_files} 与 manifest 完成数 {expected} 不一致")
        os.replace(tmp_path, final_path)
    except Exception:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise

    # 打包成功：清理暂存（源文件夹不再保留）
    shutil.rmtree(_staging_dir(folder_id), ignore_errors=True)
    with _folder_activity_lock:
        _folder_activity.pop(folder_id, None)
    log_line(f"文件夹打包完成 folder={manifest.get('folder_name')} zip={os.path.basename(final_path)} "
             f"files={file_count} size={size}")
    return {"zip_name": os.path.basename(final_path), "zip_path": final_path, "zip_size": size,
            "file_count": file_count, "folder_name": manifest.get("folder_name")}


async def _run_pack_job(folder_id: str, zip_name: str) -> None:
    with _folder_jobs_lock:
        _folder_jobs[folder_id] = {"status": "running", "zip_name": zip_name,
                                   "started_at": time.time()}
    try:
        result = await asyncio.to_thread(_pack_folder_sync, folder_id, zip_name)
        with _folder_jobs_lock:
            _folder_jobs[folder_id] = {"status": "done", "zip_name": result["zip_name"],
                                       "zip_size": result["zip_size"],
                                       "file_count": result["file_count"],
                                       "url": "/" + quote(result["zip_name"]),
                                       "finished_at": time.time()}
        log_line(f"文件夹打包任务成功 folder_id={folder_id} zip={result['zip_name']}")
    except Exception as e:
        with _folder_jobs_lock:
            _folder_jobs[folder_id] = {"status": "failed", "zip_name": zip_name,
                                       "error": str(e), "finished_at": time.time()}
        log_line(f"文件夹打包任务失败 folder_id={folder_id} error={e}")

@app.post("/upload/init")
async def upload_init(request: Request):
    data = await request.json()
    filename = data.get("filename")
    size = int(data.get("size", 0))
    hash_algo = data.get("hash_algo", "sha256")
    file_hash = data.get("hash")
    total_chunks = int(data.get("total_chunks", 0))
    chunk_size = int(data.get("chunk_size", 0))
    if not filename or not size or not file_hash or chunk_size <= 0 or total_chunks <= 0:
        raise HTTPException(status_code=400, detail="缺少必要参数（filename/size/hash/chunk_size/total_chunks）")
    upload_dir = getattr(request.app.state, "upload_dir", get_upload_dir())
    chunk_dir = getattr(request.app.state, "chunk_dir", get_chunk_dir())
    os.makedirs(upload_dir, exist_ok=True)
    os.makedirs(chunk_dir, exist_ok=True)
    # 文件夹上传：目标路径改为暂存区 data/<relpath>（否则仍走首页根目录）
    folder_id = (data.get("folder_id") or "").strip() or None
    relpath = data.get("relpath") or filename
    if folder_id:
        _check_folder_id(folder_id)
        if _read_manifest(folder_id) is None:
            raise HTTPException(status_code=404, detail="文件夹会话不存在")
        relpath = _safe_relpath(relpath)
        _touch_folder(folder_id)
        final_path = _resolve_staging_target(folder_id, relpath)
        os.makedirs(os.path.dirname(final_path), exist_ok=True)
        target_name = f"{folder_id}/{relpath}"
    else:
        final_path = os.path.join(upload_dir, filename)
        target_name = filename
    if os.path.exists(final_path) and os.path.getsize(final_path) == size:
        # 进行秒传校验（按同一分片大小重算指纹，流式读取不占内存）
        if hash_algo == "sha256":
            existing_hash = await asyncio.to_thread(chunk_fingerprint, final_path, chunk_size)
            if existing_hash == file_hash:
                if folder_id:
                    _manifest_mark_file(folder_id, relpath, size, file_hash, status="done")
                    url = f"/api/folder/{folder_id}/file/{quote(relpath, safe='/')}"
                    log_line(f"文件夹秒传命中 folder={folder_id} file={relpath} size={size} chunks={total_chunks}")
                else:
                    url = _request_file_url(request, filename)
                    log_line(f"秒传命中 file={filename} size={size} chunks={total_chunks}")
                return JSONResponse({"skip": True, "url": url,
                                     "folder_id": folder_id, "relpath": relpath if folder_id else None})
    upload_id = make_upload_id(target_name, size, hash_algo, file_hash)
    up_dir = os.path.join(chunk_dir, upload_id)
    os.makedirs(up_dir, exist_ok=True)

    # 枚举已上传分片（放线程池，避免阻塞事件循环）
    uploaded, chunk_hashes = await asyncio.to_thread(_scan_uploaded_parts, up_dir)

    # 初始化上传会话（存储分片哈希和总体哈希）
    with SESSION_LOCK:
        upload_sessions[upload_id] = {
            "chunk_hashes": chunk_hashes,
            "overall_hash": None,
            "overall_hash_computed": False,
            "file_hash_obj": hashlib.sha256() if hash_algo == "sha256" else None,
            "total_chunks": total_chunks,
            "uploaded_chunks": set(uploaded),
            "folder_id": folder_id,
            "relpath": relpath if folder_id else None,
        }

    if folder_id:
        _manifest_mark_file(folder_id, relpath, size, file_hash or "", status="partial")

    return JSONResponse({
        "uploadId": upload_id,
        "uploaded": sorted(uploaded),
        "totalChunks": total_chunks,
        "chunkSize": chunk_size,
        "folder_id": folder_id,
        "relpath": relpath if folder_id else None,
    })

@app.put("/upload/chunk/{upload_id}/{index}")
async def upload_chunk(upload_id: str, index: int, request: Request):
    """上传分片：落盘后立即用客户端声明的分片哈希（X-Chunk-SHA256）校验，不一致则丢弃分片并拒绝"""
    if index < 0:
        raise HTTPException(status_code=400, detail="分片序号非法")
    chunk_dir = getattr(request.app.state, "chunk_dir", get_chunk_dir())
    up_dir = os.path.join(chunk_dir, upload_id)
    os.makedirs(up_dir, exist_ok=True)
    part_path = os.path.join(up_dir, f"{index}.part")
    expected_hash = (request.headers.get("x-chunk-sha256") or "").strip().lower()

    with SESSION_LOCK:
        session = upload_sessions.get(upload_id)
    if session and session["total_chunks"] and index >= session["total_chunks"]:
        raise HTTPException(status_code=400, detail=f"分片序号 {index} 超出总数 {session['total_chunks']}")
    if session and session.get("folder_id"):
        _touch_folder(session["folder_id"])

    try:
        # 写入文件
        async with aiofiles.open(part_path, "wb") as f:
            async for chunk in request.stream():
                await f.write(chunk)

        # 逐片校验：必须与客户端声明一致（缺失声明视为不合格，不允许跳过校验）
        actual_hash = await asyncio.to_thread(file_sha256, part_path)
        if not expected_hash or actual_hash != expected_hash:
            try:
                os.remove(part_path)
            except OSError:
                pass
            with SESSION_LOCK:
                if upload_id in upload_sessions:
                    upload_sessions[upload_id]["chunk_hashes"].pop(index, None)
                    upload_sessions[upload_id]["uploaded_chunks"].discard(index)
            detail = "缺少分片哈希声明 X-Chunk-SHA256" if not expected_hash else \
                f"分片 {index} 哈希校验失败"
            raise HTTPException(status_code=422, detail=detail)

        # 校验通过才落账（哈希已经是可信值，直接记录，无需再算一遍）
        with SESSION_LOCK:
            if upload_id in upload_sessions:
                upload_sessions[upload_id]["chunk_hashes"][index] = actual_hash
                upload_sessions[upload_id]["uploaded_chunks"].add(index)

        return Response(content="OK", status_code=201)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"分片写入失败: {str(e)}")

@app.post("/upload/status/{upload_id}")
async def upload_status(upload_id: str):
    """查询上传状态，包括分片哈希和总体哈希"""
    with SESSION_LOCK:
        if upload_id not in upload_sessions:
            raise HTTPException(status_code=404, detail="上传会话不存在")
        
        session = upload_sessions[upload_id]
        
        # 获取分片哈希列表
        chunk_hashes = []
        for i in range(session["total_chunks"]):
            if i in session["chunk_hashes"]:
                chunk_hashes.append(session["chunk_hashes"][i])
            else:
                chunk_hashes.append(None)
        
        return JSONResponse({
            "uploadId": upload_id,
            "totalChunks": session["total_chunks"],
            "uploaded": list(session["uploaded_chunks"]),
            "chunkHashes": chunk_hashes,
            "overallHash": session["overall_hash"],
            "overallHashComputed": session["overall_hash_computed"]
        })

@app.post("/upload/complete/{upload_id}")
async def upload_complete(upload_id: str, request: Request):
    data = await request.json()
    filename = data.get("filename")
    size = int(data.get("size", 0))
    total_chunks = int(data.get("total_chunks", 0))
    chunk_size = int(data.get("chunk_size", 0))
    hash_algo = data.get("hash_algo", "sha256")
    file_hash = data.get("hash")
    if not filename or not size or total_chunks <= 0 or chunk_size <= 0:
        raise HTTPException(status_code=400, detail="缺少必要参数（filename/size/total_chunks/chunk_size）")
    chunk_dir = getattr(request.app.state, "chunk_dir", get_chunk_dir())
    upload_dir = getattr(request.app.state, "upload_dir", get_upload_dir())
    up_dir = os.path.join(chunk_dir, upload_id)
    if not os.path.exists(up_dir):
        raise HTTPException(status_code=404, detail="上传会话不存在")
    # 会话匹配校验：会话存在时必须与本次声明的分片总数一致（进程重启后会话丢失则跳过，交由下方整文件哈希兜底）
    with SESSION_LOCK:
        session = upload_sessions.get(upload_id)
    if session and session["total_chunks"] and session["total_chunks"] != total_chunks:
        raise HTTPException(
            status_code=409,
            detail=f"上传会话不匹配：会话分片数 {session['total_chunks']}，本次声明 {total_chunks}"
        )
    # 文件夹上传：最终落点改为暂存区 data/<relpath>（会话里记录的优先，防止客户端漏传）
    folder_id = (data.get("folder_id") or "").strip() or None
    relpath = data.get("relpath") or filename
    if session:
        if not folder_id and session.get("folder_id"):
            folder_id = session["folder_id"]
        if session.get("relpath"):
            relpath = session["relpath"]
    if folder_id:
        _check_folder_id(folder_id)
        if _read_manifest(folder_id) is None:
            raise HTTPException(status_code=404, detail="文件夹会话不存在")
        relpath = _safe_relpath(relpath)
        _touch_folder(folder_id)
    # 校验分片完整
    for i in range(total_chunks):
        if not os.path.exists(os.path.join(up_dir, f"{i}.part")):
            raise HTTPException(status_code=409, detail=f"缺少分片 {i}")
    
    # 合并
    tmp_path = os.path.join(up_dir, "__merge.tmp")
    try:
        async with aiofiles.open(tmp_path, "wb") as out:
            for i in range(total_chunks):
                p = os.path.join(up_dir, f"{i}.part")
                async with aiofiles.open(p, "rb") as inp:
                    while True:
                        chunk = await inp.read(1024 * 1024)
                        if not chunk:
                            break
                        await out.write(chunk)
        
        # 校验大小
        real_size = os.path.getsize(tmp_path)
        if real_size != size:
            raise HTTPException(status_code=422, detail="合并后大小不匹配")
        
        # 哈希验证：逐片校验已在 /upload/chunk 完成，这里按同一分片大小重算整文件指纹，
        # 把「服务端拿到的字节」与「客户端声明的指纹」真正绑定（流式读取，内存 O(chunk_size)）
        if hash_algo == "sha256" and file_hash:
            actual_hash = await asyncio.to_thread(chunk_fingerprint, tmp_path, chunk_size)
            if actual_hash != file_hash:
                raise HTTPException(status_code=422, detail="文件指纹校验失败")
        
        # 移动到最终位置（文件夹上传 → 暂存区 data/<relpath>）
        if folder_id:
            final_path = _resolve_staging_target(folder_id, relpath)
            os.makedirs(os.path.dirname(final_path), exist_ok=True)
        else:
            final_path = os.path.join(upload_dir, filename)
        os.replace(tmp_path, final_path)

        # 清理分片和会话
        try:
            for i in range(total_chunks):
                os.remove(os.path.join(up_dir, f"{i}.part"))
            os.remove(os.path.join(up_dir, "__merge.tmp")) if os.path.exists(os.path.join(up_dir, "__merge.tmp")) else None
            os.rmdir(up_dir)
        except Exception:
            pass

        # 清理会话
        with SESSION_LOCK:
            if upload_id in upload_sessions:
                del upload_sessions[upload_id]

        if folder_id:
            _manifest_mark_file(folder_id, relpath, size, file_hash or "", status="done")
            url = f"/api/folder/{folder_id}/file/{quote(relpath, safe='/')}"
            log_line(f"上传完成(文件夹分片) folder={folder_id} file={relpath} size={size} chunks={total_chunks}")
            return JSONResponse({"ok": True, "url": url, "filename": filename,
                                 "folder_id": folder_id, "relpath": relpath})
        url = f"/obs/{quote(filename)}"
        log_line(f"上传完成(分片) file={filename} size={size} chunks={total_chunks} -> {final_path}")
        return JSONResponse({"ok": True, "url": url, "filename": filename})
    except HTTPException as he:
        log_line(f"上传失败(分片合并) file={filename} status={he.status_code} detail={he.detail}")
        raise
    except Exception as e:
        log_line(f"上传失败(分片合并) file={filename} error={e}")
        raise HTTPException(status_code=500, detail=f"合并失败: {str(e)}")

# ============================================================================
# 文件夹上传 API：init / manifest / 文件直传 / 打包 / 打包状态
# 注意：这些路由都带 /api/folder 前缀且为多段路径，不会与 /{filename} 冲突
# ============================================================================

@app.post("/api/folder/init")
async def folder_init(request: Request):
    """创建（或复用）文件夹上传会话，返回 folder_id。
    前端把 folder_id 传入后续的单文件/分片上传接口，文件落到暂存区。"""
    data = await request.json()
    folder_name = (data.get("folder_name") or "").strip() or "folder"
    total_files = int(data.get("total_files", 0))
    total_bytes = int(data.get("total_bytes", 0))
    empty_dirs_raw = data.get("empty_dirs") or []
    if total_files <= 0 and not empty_dirs_raw:
        raise HTTPException(status_code=400, detail="文件夹为空")
    if total_files < 0 or total_bytes < 0:
        raise HTTPException(status_code=400, detail="参数非法")
    empty_dirs = []
    for d in empty_dirs_raw:
        try:
            empty_dirs.append(_safe_relpath(d))
        except HTTPException:
            continue

    # 断点续传：前端把上次的 folder_id 存在 localStorage，重新选同一文件夹时带上
    resume_id = (data.get("resume_folder_id") or "").strip() or None
    if resume_id and _FOLDER_ID_RE.match(resume_id):
        manifest = _read_manifest(resume_id)
        if (manifest is not None
                and int(manifest.get("total_files") or 0) == total_files
                and int(manifest.get("total_bytes") or 0) == total_bytes
                and manifest.get("status") == "uploading"):
            _touch_folder(resume_id)
            await asyncio.to_thread(_enforce_staging_quota, 0, resume_id)
            stats = _manifest_stats(manifest)
            log_line(f"文件夹上传会话复用 folder={folder_name} id={resume_id} "
                     f"done={stats['done_files']}/{stats['total_files']}")
            return JSONResponse({"folder_id": resume_id, "folder_name": manifest.get("folder_name"),
                                 "total_files": total_files, "total_bytes": total_bytes,
                                 "empty_dirs": manifest.get("empty_dirs") or [],
                                 "resume": True, **stats})

    # 配额：按预计总大小检查，必要时按「最久未活动优先」清理旧会话
    await asyncio.to_thread(_enforce_staging_quota, total_bytes, None)

    folder_id = uuid.uuid4().hex
    os.makedirs(_staging_data_dir(folder_id), exist_ok=True)
    manifest = {
        "folder_id": folder_id,
        "folder_name": folder_name,
        "total_files": total_files,
        "total_bytes": total_bytes,
        "empty_dirs": sorted(set(empty_dirs)),
        "files": {},
        "created_at": time.time(),
        "updated_at": time.time(),
        "status": "uploading",
    }
    _write_manifest(folder_id, manifest)
    _touch_folder(folder_id)
    log_line(f"文件夹上传会话创建 folder={folder_name} id={folder_id} "
             f"files={total_files} bytes={total_bytes} empty_dirs={len(empty_dirs)}")
    return JSONResponse({"folder_id": folder_id, "folder_name": folder_name,
                         "total_files": total_files, "total_bytes": total_bytes,
                         "empty_dirs": manifest["empty_dirs"], "resume": False,
                         **_manifest_stats(manifest)})


@app.get("/api/folder/{folder_id}/manifest")
async def folder_manifest(folder_id: str):
    """查询文件夹上传进度（已完成/未完成文件、字节数、空目录）。"""
    _check_folder_id(folder_id)
    manifest = _read_manifest(folder_id)
    if manifest is None:
        raise HTTPException(status_code=404, detail="文件夹会话不存在")
    stats = _manifest_stats(manifest)
    return JSONResponse({**manifest, **stats})


@app.put("/api/folder/{folder_id}/file/{relpath:path}")
async def folder_file_put(folder_id: str, relpath: str, request: Request):
    """文件夹内单文件直传（≤10MB 走此路径）：写入暂存区，可选 X-File-SHA256 整段校验。"""
    _check_folder_id(folder_id)
    if _read_manifest(folder_id) is None:
        raise HTTPException(status_code=404, detail="文件夹会话不存在")
    safe = _safe_relpath(relpath)
    save_path = _resolve_staging_target(folder_id, safe)
    expected_hash = (request.headers.get("x-file-sha256") or "").strip().lower()
    os.makedirs(os.path.dirname(save_path), exist_ok=True)
    try:
        async with aiofiles.open(save_path, "wb") as out_file:
            total_written = 0
            async for chunk in request.stream():
                await out_file.write(chunk)
                total_written += len(chunk)
                if MAX_UPLOAD_SIZE is not None and total_written > MAX_UPLOAD_SIZE:
                    raise HTTPException(status_code=413, detail="文件过大")
        if expected_hash:
            actual_hash = await asyncio.to_thread(file_sha256, save_path)
            if actual_hash != expected_hash:
                try:
                    os.remove(save_path)
                except OSError:
                    pass
                log_line(f"上传失败(文件夹PUT-校验) folder={folder_id} file={safe} 整段 SHA-256 不一致")
                raise HTTPException(status_code=400, detail="整段 SHA-256 校验失败")
        recorded = expected_hash or await asyncio.to_thread(file_sha256, save_path)
        _manifest_mark_file(folder_id, safe, total_written, recorded, status="done")
        _touch_folder(folder_id)
        log_line(f"上传完成(文件夹PUT) folder={folder_id} file={safe} bytes={total_written}")
        return Response(content=f"/api/folder/{folder_id}/file/{quote(safe, safe='/')}",
                        media_type="text/plain", status_code=201)
    except HTTPException:
        raise
    except Exception as e:
        log_line(f"上传失败(文件夹PUT) folder={folder_id} file={safe} error={e}")
        raise HTTPException(status_code=500, detail=f"上传失败: {str(e)}")


@app.post("/api/folder/{folder_id}/zip")
async def folder_zip(folder_id: str, request: Request):
    """后台把暂存文件夹打包成单个 zip；成功后删除暂存目录，首页只留下一份 zip。"""
    _check_folder_id(folder_id)
    manifest = _read_manifest(folder_id)
    if manifest is None:
        raise HTTPException(status_code=404, detail="文件夹会话不存在")
    try:
        data = await request.json()
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    zip_name = _sanitize_zip_name(data.get("zip_name"), manifest.get("folder_name") or "folder")
    stats = _manifest_stats(manifest)
    if stats["total_files"] and stats["done_files"] < stats["total_files"]:
        raise HTTPException(
            status_code=409,
            detail=f"仍有文件未上传完成（{stats['done_files']}/{stats['total_files']}），暂不打包",
        )
    # 打包前检查磁盘余量（源 + zip 保守 ×2）；有 manifest 声明大小就不遍历大目录
    try:
        source_size = sum(int(f.get("size") or 0) for f in (manifest.get("files") or {}).values())
    except (TypeError, ValueError):
        source_size = 0
    if source_size <= 0:
        source_size = await asyncio.to_thread(_dir_size, _staging_data_dir(folder_id))
    need = source_size * 2 + 16 * 1024 * 1024
    free = await asyncio.to_thread(_free_disk_bytes)
    if free and free < need:
        raise HTTPException(status_code=507, detail=f"磁盘空间不足（需要约 {need} 字节，剩余 {free} 字节）")
    with _folder_jobs_lock:
        existing = _folder_jobs.get(folder_id)
        if existing and existing.get("status") in ("queued", "running"):
            return JSONResponse({"status": existing["status"], "folder_id": folder_id,
                                 "zip_name": existing.get("zip_name")})
        _folder_jobs[folder_id] = {"status": "queued", "zip_name": zip_name,
                                   "queued_at": time.time()}
    _manifest_update(folder_id, lambda m: m.__setitem__("status", "packing"))
    _touch_folder(folder_id)
    asyncio.create_task(_run_pack_job(folder_id, zip_name))
    log_line(f"文件夹打包任务已排队 folder={manifest.get('folder_name')} id={folder_id} zip={zip_name}")
    return JSONResponse({"status": "started", "folder_id": folder_id, "zip_name": zip_name})


@app.get("/api/folder/{folder_id}/zip/status")
async def folder_zip_status(folder_id: str):
    """查询打包进度；完成后返回 zip 名称/大小/下载地址。"""
    _check_folder_id(folder_id)
    with _folder_jobs_lock:
        job = dict(_folder_jobs.get(folder_id) or {})
    if not job:
        manifest = _read_manifest(folder_id)
        if manifest is None:
            raise HTTPException(status_code=404, detail="文件夹会话不存在")
        stats = _manifest_stats(manifest)
        return JSONResponse({"status": "idle", "folder_id": folder_id, **stats})
    return JSONResponse({"folder_id": folder_id, **job})

@app.post("/")
async def upload_file_form(request: Request):
    # Flexible file upload handler
    try:
        form = await request.form()
        
        # Find the first UploadFile field
        upload_file: UploadFile = None
        for key, value in form.items():
            # Duck typing check for UploadFile (has filename and file attribute)
            if hasattr(value, "filename") and hasattr(value, "file"):
                upload_file = value
                break
        
        if not upload_file:
            # Fallback for "file" param if it was somehow passed differently or check body
            raise HTTPException(status_code=422, detail="No file field found in form data")

        filename = upload_file.filename
        if not filename:
            raise HTTPException(status_code=400, detail="Filename is empty")
            
        upload_dir = getattr(request.app.state, "upload_dir", get_upload_dir())
        save_path = os.path.join(upload_dir, filename)
        
        async with aiofiles.open(save_path, 'wb') as out_file:
            # 使用 10MB 分片读取并写入；若设置了 MAX_UPLOAD_SIZE，则进行累计校验
            total_written = 0
            while content := await upload_file.read(UPLOAD_CHUNK_SIZE):
                os.makedirs(upload_dir, exist_ok=True)
                await out_file.write(content)
                total_written += len(content)
                if MAX_UPLOAD_SIZE is not None and total_written > MAX_UPLOAD_SIZE:
                    raise HTTPException(status_code=413, detail="文件过大")
        
        log_line(f"上传完成(表单) file={filename} bytes={total_written} -> {save_path}")
        return Response(content=f"文件上传成功: {_request_file_url(request, filename)}", media_type="text/plain", status_code=201)
        
    except Exception as e:
        log_line(f"上传失败(表单) error={e}")
        raise HTTPException(status_code=500, detail=f"Upload failed: {str(e)}")

@app.put("/{filename}")
async def upload_file_put(filename: str, request: Request):
    """整段直传（≤10MB 走此路径）。
    若客户端声明了 X-File-SHA256（整段校验），落盘后必须比对通过，否则删除文件并报错；
    未声明则视为旧客户端（如 curl --upload-file），保持兼容不做校验。"""
    filename = unquote(filename)
    if not filename:
        raise HTTPException(status_code=400, detail="文件名不能为空")

    upload_dir = getattr(request.app.state, "upload_dir", get_upload_dir())
    save_path = os.path.join(upload_dir, filename)
    expected_hash = (request.headers.get("x-file-sha256") or "").strip().lower()
    try:
        async with aiofiles.open(save_path, 'wb') as out_file:
            # 保持与客户端流大小一致；若设置了 MAX_UPLOAD_SIZE，则进行累计校验
            total_written = 0
            async for chunk in request.stream():
                os.makedirs(upload_dir, exist_ok=True)
                await out_file.write(chunk)
                total_written += len(chunk)
                if MAX_UPLOAD_SIZE is not None and total_written > MAX_UPLOAD_SIZE:
                    raise HTTPException(status_code=413, detail="文件过大")

        # 整段校验：声明了整文件 SHA-256 就比对，不通过则删除，避免留下损坏文件
        if expected_hash:
            actual_hash = await asyncio.to_thread(file_sha256, save_path)
            if actual_hash != expected_hash:
                try:
                    os.remove(save_path)
                except OSError:
                    pass
                log_line(f"上传失败(PUT-校验) file={filename} 整段 SHA-256 不一致")
                raise HTTPException(status_code=400, detail="整段 SHA-256 校验失败")

        file_url = _request_file_url(request, filename)
        log_line(f"上传完成(PUT) file={filename} bytes={total_written} -> {save_path}")
        return Response(content=file_url, media_type="text/plain", status_code=201)
    except HTTPException:
        raise
    except Exception as e:
        log_line(f"上传失败(PUT) file={filename} error={e}")
        raise HTTPException(status_code=500, detail=f"上传失败: {str(e)}")

# ============================================================================
# 视频页面（使用 obs-video-app master 分支的 UI）
# 注意：/{filename} 路由必须在 /video 等特定路由之后定义，避免被错误匹配
# ============================================================================

@app.get("/video")
async def video_page(request: Request):
    """视频页面 - 使用静态文件。
    页面里 app.js 是静态文件，拿不到服务端模板替换，所以在这里注入 window.__OCS_CFG__：
    hosts = 当前页面 origin；urlHead = 对外地址前缀。
    不注入的话 app.js 只能写死，换机器部署就会去拉别的机器的视频列表。"""
    static_dir = get_video_static_dir()
    index_path = os.path.join(static_dir, "index.html")
    if not os.path.exists(index_path):
        return HTMLResponse(content="<h1>Video page not found</h1>", status_code=404)
    with open(index_path, "r", encoding="utf-8") as f:
        html = f.read()
    # 不再展示/回退外网域名：从哪个地址打开 video 就用哪个 origin
    # 反向代理后面 request 是 http，Host 是公网域名时按 url_head 的 scheme 还原 https
    host = request.headers.get("host") or request.url.netloc
    public_host = urllib_parse.urlparse(url_head).netloc
    scheme = (request.headers.get("x-forwarded-proto")
              or ("https" if host == public_host and url_head.startswith("https")
                  else request.url.scheme))
    host_origin = "%s://%s" % (scheme, host) if host else ""
    hosts = [host_origin] if host_origin else []
    cfg = '{"hosts": %s, "urlHead": %s}' % (json.dumps(hosts), json.dumps(url_head))
    inject = '<script>window.__OCS_CFG__ = %s;</script>' % cfg
    if "</head>" in html:
        html = html.replace("</head>", inject + "\n</head>", 1)
    else:
        html = inject + html
    html = html.replace("__OCS_URL_HEAD__", url_head)
    return HTMLResponse(content=html, headers={"Cache-Control": "no-cache, must-revalidate"})

@app.get("/video/style.css")
async def video_css():
    """视频页面 CSS"""
    static_dir = get_video_static_dir()
    css_path = os.path.join(static_dir, "style.css")
    if os.path.exists(css_path):
        with open(css_path, "r", encoding="utf-8") as f:
            return Response(content=f.read(), media_type="text/css")
    return Response(content="Not found", status_code=404)

@app.get("/video/app.js")
async def video_js():
    """视频页面 JS"""
    static_dir = get_video_static_dir()
    js_path = os.path.join(static_dir, "app.js")
    if os.path.exists(js_path):
        with open(js_path, "r", encoding="utf-8") as f:
            return Response(content=f.read(), media_type="application/javascript",
                            headers={"Cache-Control": "no-cache, must-revalidate"})
    return Response(content="Not found", status_code=404)

@app.get("/video/vendor/hls.min.js")
async def video_hls_js():
    """HLS.js 库"""
    static_dir = get_video_static_dir()
    hls_path = os.path.join(static_dir, "vendor", "hls.min.js")
    if os.path.exists(hls_path):
        with open(hls_path, "r", encoding="utf-8") as f:
            return Response(content=f.read(), media_type="application/javascript")
    return Response(content="Not found", status_code=404)

# ============================================================================
# 视频 API（兼容 obs-video-app master 分支）
# ============================================================================

def _parse_byte_range(header: str, size: int):
    """"bytes=0-1023" → (0, 1023)；解析不了返回 None（按整文件回）。"""
    try:
        units, _, spec = header.partition("=")
        if units.strip().lower() != "bytes":
            return None
        spec = spec.strip()
        if spec.startswith("-"):
            n = int(spec[1:])
            if n <= 0:
                return None
            return max(0, size - n), size - 1
        start_s, _, end_s = spec.partition("-")
        start = int(start_s) if start_s else 0
        end = int(end_s) if end_s else size - 1
        if start > end or start >= size:
            return None
        return start, min(end, size - 1)
    except Exception:
        return None


# ── 磁力下载（aria2）──────────────────────────────────────────────────────
# 网页里 Ctrl+V 粘一个 magnet: 链接，服务器用 aria2 下载；下完只留视频和字幕，
# 平铺进 obs 目录（其余 .nfo/.jpg/样本文件全删），所以下载目录是临时的。
DL_ROOT = os.path.join(LOG_DIR or ".", "downloads")
ARIA2_RPC = "http://127.0.0.1:6800/jsonrpc"
ARIA2_SECRET = "ocs"
ARIA2_PORT = 6800
_DL_LOCK = threading.Lock()
_DL_TASKS: Dict[str, dict] = {}       # gid -> {gid, name, dir, started, done, result}
_ARIA2_SPAWN_AT = 0.0
_ARIA2 = {"pid": 0}                   # 我们拉起来的 aria2c 进程号
DL_VIDEO_EXT = {".mp4", ".mkv", ".mov", ".m4v", ".webm", ".avi", ".ts", ".flv", ".wmv", ".mpg", ".mpeg"}
DL_SUB_EXT = {".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".sup"}
# 只给了 infohash、没带 tracker 的磁力链接，光靠 DHT 常常一个 peer 都找不到。
# 粘链接时如果没带 tr=，就补上这几个公共 tracker（只影响发现，不影响种子本身）。
DL_DEFAULT_TRACKERS = [
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.demonii.com:1337/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://tracker.openbittorrent.com:6969/announce",
    "https://tracker.gbitt.info/announce",
]


def _aria2_call(method: str, params=None, timeout: float = 4.0):
    """调 aria2 的 JSON-RPC；任何失败都返回 None（调用方按「没起来」处理）。"""
    body = json.dumps({"jsonrpc": "2.0", "id": "ocs", "method": method,
                       "params": ["token:" + ARIA2_SECRET] + list(params or [])}).encode("utf-8")
    req = urllib_request.Request(ARIA2_RPC, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib_request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8") or "{}")
        return data.get("result")
    except Exception:
        return None


def _aria2_alive() -> bool:
    """看我们拉起来的那个 aria2c 进程还在不在（别用 RPC 判断：RPC 忙的时候会误判成挂了）。"""
    pid = _ARIA2["pid"]
    if not pid:
        return False
    return os.path.exists("/proc/%d" % pid)


def _kill_stale_aria2() -> None:
    """杀掉历史遗留的 aria2c（这个容器里既没有 pkill 也没有 ps，只能自己翻 /proc）。"""
    me = os.getpid()
    for entry in os.listdir("/proc"):
        if not entry.isdigit() or int(entry) == me:
            continue
        try:
            with open("/proc/%s/cmdline" % entry, "rb") as f:
                cmd = f.read().decode("utf-8", "ignore")
        except OSError:
            continue
        if "aria2c" in cmd:
            try:
                os.kill(int(entry), 9)
            except OSError:
                pass


def _ensure_aria2(force: bool = False) -> bool:
    """确保 aria2c 在跑：进程没了才用 setsid 拉起来（容器里没有 systemd，只能这样托管）。

    force=True 用于服务启动时接管：先清掉上一代进程，再起自己的，免得两个实例抢 6800 端口。"""
    global _ARIA2_SPAWN_AT
    if not force:
        if _aria2_alive():
            return True
        if _aria2_call("aria2.getVersion", timeout=2) is not None:
            return True                  # 有别的实例在跑（比如手工起的），直接用
    now = time.time()
    if now - _ARIA2_SPAWN_AT < 10:      # 刚拉过就别刷屏
        return False
    _ARIA2_SPAWN_AT = now
    try:
        os.makedirs(DL_ROOT, exist_ok=True)
        # 先把历史遗留的 aria2c 清干净：服务重启后老进程还占着 6800，新拉起来的绑不上就退出，
        # 结果两个实例轮流写 dht.dat、互相顶掉任务（日志里 "InfoHash already registered" 就是这么来的）。
        try:
            _kill_stale_aria2()
            time.sleep(1.0)
        except Exception:
            pass
        # dht.dat 放内存盘：aria2 每次重启都会反序列化它，读到一次坏文件就直接退出，
        # 而重启后 /dev/shm 是空的，天然干净。上次写坏的也一并删掉。
        dht_dir = "/dev/shm" if os.path.isdir("/dev/shm") else (LOG_DIR or ".")
        for name in ("dht.dat", "dht6.dat"):
            for base in (dht_dir, LOG_DIR or "."):
                try:
                    os.unlink(os.path.join(base, name))
                except OSError:
                    pass
        out = open(os.path.join(LOG_DIR or ".", "aria2.out"), "ab")
        proc = subprocess.Popen(
            ["setsid", "aria2c", "--enable-rpc", "--rpc-listen-port=%d" % ARIA2_PORT,
             "--rpc-secret=" + ARIA2_SECRET, "--dir=" + DL_ROOT,
             "--seed-time=0", "--file-allocation=none", "--continue=true",
             "--enable-dht=true", "--disable-ipv6=true", "--bt-max-peers=80",
             "--dht-file-path=" + os.path.join(dht_dir, "dht.dat"),
             "--dht-file-path6=" + os.path.join(dht_dir, "dht6.dat"),
             "--console-log-level=warn", "--summary-interval=0",
             "--log=" + os.path.join(LOG_DIR or ".", "aria2.log")],
            stdout=out, stderr=out, stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        _ARIA2["pid"] = proc.pid
        log_line("[dl] 已启动 aria2c（pid %d）" % proc.pid)
    except Exception as exc:
        log_line("[dl] 启动 aria2c 失败：%s" % exc)
        return False
    for _ in range(10):
        time.sleep(0.4)
        if _aria2_call("aria2.getVersion", timeout=2) is not None:
            return True
    return False


def _unique_dest(upload_dir: str, name: str) -> str:
    """重名就加 (1)(2)，绝不覆盖已有文件。"""
    base, ext = os.path.splitext(name)
    dest = os.path.join(upload_dir, name)
    i = 1
    while os.path.exists(dest):
        dest = os.path.join(upload_dir, "%s (%d)%s" % (base, i, ext))
        i += 1
    return dest


def _harvest_download(gid: str) -> dict:
    """下载完成后的收尾：只搬视频/字幕到 obs 目录（平铺），其余全删。"""
    with _DL_LOCK:
        task = _DL_TASKS.get(gid)
        if not task or task.get("harvested"):
            return {}
        task["harvested"] = True      # 多个轮询同时到达时只收尾一次，避免搬出 "(1)" 副本
    if not task:
        return {}
    src_dir = task["dir"]
    upload_dir = get_upload_dir()
    kept, dropped = [], 0
    try:
        for root, _dirs, files in os.walk(src_dir):
            for fn in files:
                ext = os.path.splitext(fn)[1].lower()
                path = os.path.join(root, fn)
                if ext in DL_VIDEO_EXT or ext in DL_SUB_EXT:
                    dest = _unique_dest(upload_dir, fn)
                    shutil.move(path, dest)
                    kept.append(os.path.basename(dest))
                else:
                    dropped += 1
        shutil.rmtree(src_dir, ignore_errors=True)
    except Exception as exc:
        log_line("[dl] 收尾失败 %s：%s" % (gid, exc))
    with _DL_LOCK:
        task["done"] = True
        task["status"] = "done"
        task["files"] = kept
        task["dropped"] = dropped
    log_line("[dl] %s 完成：保留 %d 个文件，丢弃 %d 个" % (gid, len(kept), dropped))
    try:
        build_video_index()      # 让新视频立刻出现在列表里
    except Exception:
        pass
    return task


def _refresh_tasks() -> None:
    """把 aria2 的状态同步到 _DL_TASKS；完成的顺手收尾。"""
    with _DL_LOCK:
        pending = [g for g, t in _DL_TASKS.items() if not t.get("done")]
    if not pending:
        return
    for gid in pending:
        info = _aria2_call("aria2.tellStatus",
                           [gid, ["status", "totalLength", "completedLength",
                                  "downloadSpeed", "numSeeders", "connections",
                                  "bittorrent", "errorMessage", "files", "followedBy"]])
        if not isinstance(info, dict):
            # 查不到就按 infohash 在引擎里找一遍：元数据任务转正式任务、引擎重启、
            # gid 变来变去的时候，靠 gid 找不回来，靠 infohash 能找回来。
            moved = None
            ih = ""
            with _DL_LOCK:
                t0 = _DL_TASKS.get(gid)
                ih = (t0 or {}).get("infohash") or ""
            if ih:
                keys = ["gid", "infoHash", "status"]
                # 注意参数形态不一样：tellActive 只收 keys，tellWaiting 还要 offset/num
                lookups = [("aria2.tellActive", [keys]),
                           ("aria2.tellWaiting", [0, 100, keys])]
                for method, params in lookups:
                    lst = _aria2_call(method, params) or []
                    for item in lst if isinstance(lst, list) else []:
                        if (item.get("infoHash") or "").lower() == ih:
                            moved = item.get("gid")
                            break
                    if moved:
                        break
            if moved and moved != gid:
                with _DL_LOCK:
                    t = _DL_TASKS.pop(gid, None)
                    if t:
                        t["gid"] = moved
                        t["misses"] = 0
                        _DL_TASKS[moved] = t
                log_line("[dl] gid 变了，按 infohash 重新挂上：%s → %s" % (gid, moved))
                continue
            with _DL_LOCK:
                t = _DL_TASKS.get(gid)
                if t:
                    t["misses"] = int(t.get("misses") or 0) + 1
                    if t["misses"] >= 3:
                        t["done"] = True
                        t["status"] = "removed"
                        t["error"] = "任务已不在下载引擎里"
            continue
        with _DL_LOCK:
            t = _DL_TASKS.get(gid)
            if t:
                t["misses"] = 0
        # 磁力链接先下一个 "[METADATA]xxx" 的元数据小任务，下完会接着起一个真正的新任务，
        # 新任务的 gid 在 followedBy 里——不跟着换，进度就永远停在元数据那一步。
        followed = info.get("followedBy") or []
        if followed:
            new_gid = followed[0]
            # 新任务是「暂停」状态（加了 --pause-metadata=true）：先让用户在设置里挑文件
            flist = _aria2_call("aria2.getFiles", [new_gid]) or []
            picked = []
            for f in flist:
                picked.append({
                    "index": int(f.get("index") or 0),
                    "path": f.get("path") or "",
                    "name": os.path.basename(f.get("path") or "") or (f.get("path") or ""),
                    "size": int(f.get("length") or 0),
                    "selected": bool(f.get("selected") == "true"),
                })
            with _DL_LOCK:
                task = _DL_TASKS.pop(gid, None)
                if task:
                    task["gid"] = new_gid
                    task["name"] = ""
                    task["total"] = 0
                    task["completed"] = 0
                    task["status"] = "paused"
                    task["phase"] = "choose"
                    task["fileList"] = picked
                    _DL_TASKS[new_gid] = task
            log_line("[dl] 元数据到手，等用户挑文件：%s → %s（%d 个文件）" % (gid, new_gid, len(picked)))
            continue
        total = int(info.get("totalLength") or 0)
        done_len = int(info.get("completedLength") or 0)
        name = ""
        try:
            files = info.get("files") or []
            if files:
                name = os.path.basename(files[0].get("path") or "")
            bt = info.get("bittorrent") or {}
            name = bt.get("info", {}).get("name") or name
        except Exception:
            pass
        with _DL_LOCK:
            t = _DL_TASKS.get(gid)
            if not t:
                continue
            t["status"] = info.get("status") or t.get("status")
            if t.get("phase") != "choose":
                t["phase"] = t.get("phase") or "active"
            if t.get("phase") == "choose":
                continue          # 等用户挑文件，别用 aria2 的 0 进度覆盖界面状态
            t["total"] = total
            t["completed"] = done_len
            t["speed"] = int(info.get("downloadSpeed") or 0)
            t["seeders"] = int(info.get("numSeeders") or 0)
            t["connections"] = int(info.get("connections") or 0)
            t["error"] = info.get("errorMessage") or ""
            if name:
                t["name"] = name
            if t["status"] == "complete" and not t.get("done"):
                t["needs_harvest"] = True
        if info.get("status") == "complete":
            _harvest_download(gid)
        elif info.get("status") == "error":
            with _DL_LOCK:
                _DL_TASKS[gid]["done"] = True


def _magnet_infohash(magnet: str) -> str:
    """从 magnet 里抠出 btih（大写/小写/hex 都统一成小写）。"""
    try:
        query = urllib_parse.parse_qs(urllib_parse.urlparse(magnet).query)
        xt = (query.get("xt") or [""])[0]
        if xt.lower().startswith("urn:btih:"):
            return xt[9:].strip().lower()
    except Exception:
        return ""
    return ""


# ── http(s) 直链 ─────────────────────────────────────────────────────────
# 磁力之外的第二种来源：网页里贴一个 http(s) 链接。能当种子用的（.torrent）先抓下来
# 交给 libtorrent，其余当普通文件落到 DL_ROOT。容器里没有 aria2c 时用进程内流式下载，
# 有 aria2c 就先走已有的 _aria2_call RPC，不另起一套。
_DL_UA = "Mozilla/5.0 (compatible; OCS-downloader/1.0)"
_DL_TORRENT_MAX = 20 * 1024 * 1024
_DL_CHUNK = 256 * 1024
_HTTP_DL_LOCK = threading.Lock()
_HTTP_DL_TASKS: Dict[str, dict] = {}       # gid -> 直链任务（和 libtorrent 任务分开存）


def _http_probe(url: str):
    """探测响应头（Content-Type / Content-Disposition）。

    先 HEAD；有些服务（实测 18119 的下载接口）对 HEAD 直接 405，所以 HEAD 失败时
    改用 GET + Range: bytes=0-0 只拿头，读到响应就关连接，不会把整个文件拉下来。"""
    try:
        req = urllib_request.Request(url, method="HEAD", headers={"User-Agent": _DL_UA})
        with urllib_request.urlopen(req, timeout=20) as resp:
            return (resp.headers.get("Content-Type") or ""), (resp.headers.get("Content-Disposition") or "")
    except Exception:
        pass
    try:
        req = urllib_request.Request(url, headers={"User-Agent": _DL_UA, "Range": "bytes=0-0"})
        with urllib_request.urlopen(req, timeout=20) as resp:
            return (resp.headers.get("Content-Type") or ""), (resp.headers.get("Content-Disposition") or "")
    except Exception:
        return "", ""


def _safe_dl_name(raw: str) -> str:
    """URL/头部给的名字 → 安全文件名：去掉路径分隔符、控制字符和开头的点。"""
    name = unquote(os.path.basename((raw or "").replace("\\", "/"))).strip()
    name = re.sub(r'[\x00-\x1f/\\:*?"<>|]', "_", name).strip().strip(".")
    if not name or name in (".", ".."):
        return ""
    if len(name) > 120:
        base, ext = os.path.splitext(name)
        name = base[:max(1, 120 - len(ext))] + ext[:20]
    return name


def _cd_filename(value: str) -> str:
    """从 Content-Disposition 取文件名：先 RFC 5987 的 filename*=utf-8''…，再 filename=…。

    filename* 的值是 charset'lang'percent-encoded，按 RFC 5987 解出第三段再 unquote；
    普通 filename 可能是带引号/不带引号两种写法。"""
    if not value:
        return ""
    m = re.search(r"filename\*\s*=\s*\"?([^;\"]+)", value, re.I)
    if m:
        raw = m.group(1).strip()
        parts = raw.split("'", 2)
        if len(parts) == 3:
            raw = parts[2]
        name = unquote(raw).strip()
        if name:
            return name
    m = re.search(r'filename\s*=\s*"([^"]*)"', value, re.I) or \
        re.search(r"filename\s*=\s*\"?([^;\"]+)", value, re.I)
    return unquote((m.group(1) if m else "").strip())


def _is_torrent(url: str, content_type: str) -> bool:
    """路径以 .torrent 结尾，或响应头说是 torrent，都按种子处理。"""
    if (urllib_parse.urlparse(url).path or "").lower().endswith(".torrent"):
        return True
    ct = (content_type or "").split(";")[0].strip().lower()
    return ct in ("application/x-bittorrent", "application/bittorrent")


def _http_dl_update(gid: str, **fields) -> None:
    with _HTTP_DL_LOCK:
        task = _HTTP_DL_TASKS.get(gid)
        if task:
            task.update(fields)


def _http_dl_attach_aria2(url: str, name: str, gid: str) -> bool:
    """有 aria2c 就把直链交给它（复用 _aria2_call）；返回是否挂上。"""
    if not shutil.which("aria2c"):
        return False
    try:
        if not _ensure_aria2():
            return False
        agid = _aria2_call("aria2.addUri", [[url], {"dir": DL_ROOT, "out": name,
                                                    "continue": "true", "auto-file-renaming": "false"}],
                           timeout=8)
    except Exception as exc:
        log_line("[dl] aria2 接直链失败：%s" % exc)
        return False
    if not agid:
        return False
    _http_dl_update(gid, engine="aria2", aria2_gid=agid)
    log_line("[dl] 直链已交给 aria2：%s" % url)
    return True


def _move_into_library(src: str, gid: str = "") -> dict:
    """下载完成后把文件从 DL_ROOT 迁到 UPLOAD_DIR（页面列表读的就是这个目录）。

    源可以是单文件，也可以是目录（torrent 解出来的 <子目录>/...），按相对 DL_ROOT 的
    结构落盘；同名直接覆盖（下载是「最新一次为准」的语义，不再留 (1) 副本），覆盖前
    记旧字节数。迁移失败只记 move_error，任务保持 done、文件留在 DL_ROOT。"""
    upload_dir = get_upload_dir()
    moved, errors = [], []
    if not src or not os.path.exists(src):
        return {"moved": moved, "errors": ["源文件不存在：%s" % src]}
    if os.path.isdir(src):
        paths = []
        for root, _dirs, files in os.walk(src):
            for fn in files:
                if not fn.endswith(".part"):        # 半成品不迁
                    paths.append(os.path.join(root, fn))
    else:
        paths = [] if src.endswith(".part") else [src]
    for path in paths:
        try:
            rel_dir = os.path.dirname(os.path.relpath(path, DL_ROOT))
            target_dir = upload_dir if rel_dir in ("", ".") else os.path.join(upload_dir, rel_dir)
            os.makedirs(target_dir, exist_ok=True)
            dest = os.path.join(target_dir, os.path.basename(path))
            old_size = os.path.getsize(dest) if os.path.exists(dest) else -1
            if old_size < 0:
                shutil.move(path, dest)
            else:
                try:
                    os.replace(path, dest)          # 同文件系统：原子替换
                except OSError:
                    os.remove(dest)                 # 跨挂载点：删旧的再搬
                    shutil.move(path, dest)
            size = os.path.getsize(dest)
            moved.append(os.path.relpath(dest, upload_dir))
            if old_size >= 0:
                log_line("[dl] 覆盖同名文件：%s（旧 %d → 新 %d）" % (dest, old_size, size))
            else:
                log_line("[dl] 已移入文件列表：%s（%d 字节）" % (dest, size))
        except Exception as exc:
            errors.append("%s: %s" % (path, exc))
            log_line("[dl] 移入文件列表失败：%s（%s）" % (path, exc))
    if os.path.isdir(src):
        shutil.rmtree(src, ignore_errors=True)      # 空目录一并清掉
    if gid:
        if moved:
            _http_dl_update(gid, moved_to=moved[0] if len(moved) == 1 else moved)
        if errors:
            _http_dl_update(gid, move_error="; ".join(errors))
    return {"moved": moved, "errors": errors}


def _http_dl_worker(gid: str) -> None:
    """进程内流式下载：分块写 .part，完成后原子改名（没有 aria2 时的兜底）。"""
    with _HTTP_DL_LOCK:
        task = _HTTP_DL_TASKS.get(gid)     # 持有任务引用：取消时写进去的 cancelled 才看得见
    if not task:
        return
    url, dest = task.get("url") or "", task.get("dest") or ""
    part = dest + ".part"
    done, started, last = 0, time.time(), 0.0
    try:
        req = urllib_request.Request(url, headers={"User-Agent": _DL_UA, "Accept": "*/*"})
        with urllib_request.urlopen(req, timeout=60) as resp, open(part, "wb") as fh:
            total = int(resp.headers.get("Content-Length") or 0)
            _http_dl_update(gid, total=total, status="active")
            while True:
                chunk = resp.read(_DL_CHUNK)
                if not chunk:
                    break
                if task.get("cancelled"):
                    break
                fh.write(chunk)
                done += len(chunk)
                now = time.time()
                if now - last >= 0.5:
                    _http_dl_update(gid, completed=done, speed=int(done / max(now - started, 0.001)))
                    last = now
        if task.get("cancelled"):
            try:
                os.unlink(part)
            except OSError:
                pass
            with _HTTP_DL_LOCK:
                _HTTP_DL_TASKS.pop(gid, None)
            log_line("[dl] 直链下载已取消：%s" % url)
            return
        os.replace(part, dest)
        size = os.path.getsize(dest)
        _http_dl_update(gid, completed=size, total=size or task.get("total") or 0,
                        percent=100.0, speed=0, done=True, status="done",
                        phase="done", files=[os.path.basename(dest)])
        log_line("[dl] 直链下载完成：%s（%d 字节）" % (dest, size))
        _move_into_library(dest, gid)          # 下完立刻进页面文件列表
        if os.path.splitext(dest)[1].lower() in DL_VIDEO_EXT:
            try:
                build_video_index()      # 新视频立刻出现在列表里
            except Exception:
                pass
    except Exception as exc:
        try:
            os.unlink(part)
        except OSError:
            pass
        _http_dl_update(gid, done=True, status="error", error=str(exc), speed=0)
        log_line("[dl] 直链下载失败 %s：%s" % (url, exc))


def _http_dl_start(url: str, name: str) -> dict:
    """普通文件：占一个唯一落盘名，再决定交给 aria2 还是进程内下载。"""
    os.makedirs(DL_ROOT, exist_ok=True)
    dest = _unique_dest(DL_ROOT, name)
    gid = "http-" + uuid.uuid4().hex[:10]
    task = {"gid": gid, "name": os.path.basename(dest), "url": url, "dest": dest,
            "dir": DL_ROOT, "status": "active", "phase": "active", "done": False,
            "error": "", "total": 0, "completed": 0, "speed": 0, "seeders": 0,
            "connections": 1, "files": [], "started": time.time(), "engine": "inproc"}
    with _HTTP_DL_LOCK:
        _HTTP_DL_TASKS[gid] = task
    if _http_dl_attach_aria2(url, os.path.basename(dest), gid):
        return {"ok": True, "gid": gid, "name": task["name"], "kind": "file", "engine": "aria2"}
    threading.Thread(target=_http_dl_worker, args=(gid,), daemon=True, name="http-dl").start()
    log_line("[dl] 直链开始下载：%s → %s" % (url, dest))
    return {"ok": True, "gid": gid, "name": task["name"], "kind": "file", "engine": "inproc"}


def _http_dl_list() -> List[dict]:
    """给 /api/dl/list 用的直链任务快照（字段和 libtorrent 任务对齐）。"""
    with _HTTP_DL_LOCK:
        snapshot = [dict(t) for t in sorted(_HTTP_DL_TASKS.values(),
                                            key=lambda t: t.get("started", 0), reverse=True)[:12]]
    for t in snapshot:
        if t.get("engine") == "aria2" and not t.get("done"):
            info = _aria2_call("aria2.tellStatus",
                               [t.get("aria2_gid"),
                                ["status", "totalLength", "completedLength", "downloadSpeed", "errorMessage"]],
                               timeout=2)
            if isinstance(info, dict):
                t["status"] = info.get("status") or t.get("status")
                t["total"] = int(info.get("totalLength") or 0)
                t["completed"] = int(info.get("completedLength") or 0)
                t["speed"] = int(info.get("downloadSpeed") or 0)
                t["error"] = info.get("errorMessage") or ""
                if t["status"] == "complete":
                    if not t.get("moved"):          # aria2 下完也要进页面文件列表，且只迁一次
                        _move_into_library(t.get("dest") or os.path.join(DL_ROOT, t.get("name") or ""),
                                           t["gid"])
                        _http_dl_update(t["gid"], moved=True)
                    t.update(done=True, status="done", phase="done", percent=100.0,
                             files=[t.get("name") or ""])
                _http_dl_update(t["gid"], total=t["total"], completed=t["completed"],
                                speed=t["speed"], status=t["status"], done=t.get("done", False),
                                error=t["error"])
        total = t.get("total") or 0
        t["percent"] = round(100.0 * (t.get("completed") or 0) / total, 1) if total else 0
        t.pop("url", None)
        t.pop("dest", None)
    return snapshot


def _dl_http(url: str) -> dict:
    """http(s) 直链入口：torrent 交给 libtorrent，其它当普通文件下载。"""
    ctype, cdisp = _http_probe(url)
    if _is_torrent(url, ctype):
        req = urllib_request.Request(url, headers={"User-Agent": _DL_UA})
        with urllib_request.urlopen(req, timeout=60) as resp:
            data = resp.read(_DL_TORRENT_MAX + 1)
        if len(data) > _DL_TORRENT_MAX:
            return {"ok": False, "error": "torrent 文件超过 20MB，拒绝下载"}
        if not data.startswith(b"d"):
            return {"ok": False, "error": "下载到的内容不是有效的 torrent 文件"}
        os.makedirs(DL_ROOT, exist_ok=True)
        tmp = os.path.join(DL_ROOT, ".dl-%s.torrent" % uuid.uuid4().hex[:10])
        try:
            with open(tmp, "wb") as fh:
                fh.write(data)
            res = downloader.add_torrent_file(tmp)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        if res.get("ok"):
            res["kind"] = "torrent"
            log_line("[dl] torrent 直链已交给 libtorrent：%s → %s" % (url, res.get("gid")))
        return res
    name = _safe_dl_name(_cd_filename(cdisp)) or _safe_dl_name(urllib_parse.urlparse(url).path)
    if not name:
        name = "download-%s" % time.strftime("%Y%m%d-%H%M%S")
    return _http_dl_start(url, name)


def _dl_watcher():
    """后台线程：没人看页面时也要把下完的任务收尾；顺便看住 aria2c（挂了就拉起来）。"""
    while True:
        try:
            if _DL_TASKS:
                _refresh_tasks()
            # 有没下完的任务、或者一直有人用，就保证引擎活着
            if _DL_TASKS:
                _ensure_aria2()
        except Exception as exc:
            log_line("[dl] 轮询异常：%s" % exc)
        time.sleep(5)


@app.post("/api/dl/magnet")
async def dl_magnet(request: Request):
    """网页粘一个下载链接：磁力走进程内 libtorrent，http(s) 直链落到 DL_ROOT。

    字段兼容三种写法：{"magnet": "magnet:?..."}、{"url": "https://..."}、
    {"magnet": "https://..."}（老调用只发 magnet，新调用发 url）。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    target = (body.get("url") or body.get("magnet") or "").strip()
    low = target.lower()
    if low.startswith("magnet:?"):
        magnet = target
        if "&tr=" not in magnet and "?tr=" not in magnet:
            magnet += "".join("&tr=" + quote(t, safe="") for t in DL_DEFAULT_TRACKERS)
            log_line("[dl] 磁力链接没带 tracker，补了 %d 个公共 tracker" % len(DL_DEFAULT_TRACKERS))
        try:
            res = await asyncio.to_thread(downloader.add, magnet)
        except Exception as exc:
            log_line("[dl] 添加失败：%s" % exc)
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)
        if not res.get("ok"):
            return JSONResponse(res, status_code=502)
        res["kind"] = "magnet"
        return JSONResponse(res)
    if low.startswith("http://") or low.startswith("https://"):
        try:
            res = await asyncio.to_thread(_dl_http, target)
        except Exception as exc:
            log_line("[dl] 直链处理失败 %s：%s" % (target, exc))
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)
        if not res.get("ok"):
            return JSONResponse(res, status_code=502)
        return JSONResponse(res)
    return JSONResponse({"ok": False,
                         "error": "不支持的链接：只支持 magnet:? 磁力链接和 http:// / https:// 直链"},
                        status_code=400)


@app.post("/api/dl/start")
async def dl_start(request: Request):
    """用户在设置里勾好文件后开始下载。

    indexes 是文件序号（从 1 开始）；不选就全下。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    gid = (body.get("gid") or "").strip()
    indexes = body.get("indexes") or []
    if not gid:
        return JSONResponse({"ok": False, "error": "缺 gid"}, status_code=400)
    res = await asyncio.to_thread(downloader.start, gid, indexes)
    if not res.get("ok"):
        return JSONResponse(res, status_code=404)
    return JSONResponse(res)


@app.get("/api/dl/list")
async def dl_list():
    """下载进度：给设置页轮询（libtorrent 磁力任务 + 直链任务合并返回）。"""
    data = await asyncio.to_thread(downloader.list_tasks)
    tasks = _http_dl_list() + (data.get("tasks") or [])
    return JSONResponse({"ok": True, "tasks": tasks})


@app.post("/api/dl/cancel")
async def dl_cancel(request: Request):
    """取消一个下载并清掉临时目录。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    gid = (body.get("gid") or "").strip() if isinstance(body, dict) else ""
    if not gid:
        return JSONResponse({"ok": False, "error": "缺 gid"}, status_code=400)
    await asyncio.to_thread(downloader.cancel, gid)
    with _HTTP_DL_LOCK:
        http_task = _HTTP_DL_TASKS.get(gid)
        if http_task is not None:
            http_task["cancelled"] = True         # 工作线程看到标记会删掉 .part 并退出
            _HTTP_DL_TASKS.pop(gid, None)
    return JSONResponse({"ok": True})


def _subs_dir() -> str:
    d = os.path.join(get_hls_dir(), "_subs")
    os.makedirs(d, exist_ok=True)
    return d


def _find_sidecar_subs(name: str) -> str:
    """找同名/同前缀的字幕文件（xxx.srt、xxx.en.srt 这种）。"""
    upload_dir = get_upload_dir()
    base = os.path.splitext(name)[0]
    try:
        entries = os.listdir(upload_dir)
    except OSError:
        return ""
    wanted = (".srt", ".ass", ".ssa", ".vtt")
    for fn in entries:
        low = fn.lower()
        if not low.endswith(wanted):
            continue
        stem = os.path.splitext(fn)[0]
        if stem == base or stem.startswith(base + "."):
            return os.path.join(upload_dir, fn)
    return ""


async def _extract_embedded_subs(name: str, src_path: str) -> bool:
    """从 mkv 里把第一条文本字幕轨抽成 WebVTT（图形字幕 PGS 抽不出来，直接放弃）。"""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-select_streams", "s",
            "-show_entries", "stream=index,codec_name", "-of", "csv=p=0", src_path,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
    except Exception:
        return False
    text_codecs = {"subrip", "ass", "ssa", "mov_text", "webvtt", "text"}
    idx = None
    for line in (out or b"").decode("utf-8", "ignore").splitlines():
        parts = line.strip().split(",")
        if len(parts) >= 2 and parts[1].strip().lower() in text_codecs:
            try:
                idx = int(parts[0])
            except ValueError:
                idx = None
            if idx is not None:
                break
    if idx is None:
        return False
    dst = os.path.join(_subs_dir(), "%s.vtt" % name)
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-v", "error", "-i", src_path,
            "-map", "0:%d" % idx, "-c:s", "webvtt", dst,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.communicate(), timeout=600)
        return os.path.isfile(dst) and os.path.getsize(dst) > 0
    except Exception:
        return False


@app.get("/api/subs")
async def api_subs(name: str = ""):
    """有没有字幕：先找同名 srt/ass，再从 mkv 里抽内嵌文本轨，统一转成 WebVTT 给浏览器。"""
    name = (name or "").strip()
    if not name:
        return JSONResponse({"ok": False, "tracks": []})
    cached = os.path.join(_subs_dir(), "%s.vtt" % name)
    if os.path.isfile(cached) and os.path.getsize(cached) > 0:
        return JSONResponse({"ok": True, "tracks": [{"label": "字幕", "lang": "und",
                                                     "url": "/subs/" + quote(name) + ".vtt"}]})
    src_path = os.path.abspath(os.path.join(get_upload_dir(), name))
    if not os.path.isfile(src_path):
        return JSONResponse({"ok": False, "tracks": []})
    sidecar = _find_sidecar_subs(name)
    if sidecar:
        try:
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-y", "-v", "error", "-i", sidecar, "-c:s", "webvtt", cached,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.communicate(), timeout=300)
        except Exception:
            pass
    if not (os.path.isfile(cached) and os.path.getsize(cached) > 0):
        if not await _extract_embedded_subs(name, src_path):
            return JSONResponse({"ok": False, "tracks": []})
    return JSONResponse({"ok": True, "tracks": [{"label": "字幕", "lang": "und",
                                                 "url": "/subs/" + quote(name) + ".vtt"}]})


@app.get("/subs/{filename:path}")
async def subs_file(filename: str, request: Request):
    """给浏览器用的 WebVTT（HLS 目录下 _subs/ 里的缓存）。"""
    path = os.path.join(_subs_dir(), unquote(filename))
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="Subtitle not found")
    return FileResponse(path, media_type="text/vtt; charset=utf-8")


def get_faststart_dir() -> str:
    return os.path.join(get_upload_dir(), FASTSTART_DIRNAME)


def _faststart_rel(src_path: str) -> Optional[str]:
    try:
        rel = os.path.relpath(src_path, get_upload_dir())
    except ValueError:
        return None
    if rel == os.pardir or rel.startswith(os.pardir + os.sep) or os.path.isabs(rel):
        return None
    return rel


def faststart_cache_path(src_path: str) -> Optional[str]:
    if os.path.splitext(src_path)[1].lower() not in FASTSTART_EXTS:
        return None
    rel = _faststart_rel(src_path)
    if not rel:
        return None
    dst = os.path.join(get_faststart_dir(), rel)
    meta_path = dst + ".meta.json"
    try:
        if not (os.path.isfile(dst) and os.path.getsize(dst) > 0):
            return None
        with open(meta_path, "r", encoding="utf-8") as f:
            meta = json.load(f)
        st = os.stat(src_path)
        if int(meta.get("size") or -1) != st.st_size:
            return None
        if abs(float(meta.get("mtime") or 0.0) - st.st_mtime) > 0.01:
            return None
        return dst
    except (OSError, ValueError, TypeError):
        return None


_FASTSTART_BUILD_LOCK = threading.Lock()
_FASTSTART_BUILDING = set()
_FASTSTART_BUILDING_LOCK = threading.Lock()


def build_faststart_cache(src_path: str) -> dict:
    name = os.path.basename(src_path)
    ext = os.path.splitext(src_path)[1].lower()
    if ext not in FASTSTART_EXTS:
        return {"ok": False, "name": name, "error": "not mp4"}
    rel = _faststart_rel(src_path)
    if not rel:
        return {"ok": False, "name": name, "error": "outside upload dir"}
    dst = os.path.join(get_faststart_dir(), rel)
    try:
        os.makedirs(os.path.dirname(dst) or get_faststart_dir(), exist_ok=True)
    except OSError as exc:
        return {"ok": False, "name": name, "error": "mkdir: %s" % exc}
    tmp = dst + ".tmp.%d" % os.getpid()
    ffmpeg = os.environ.get("FFMPEG_BIN") or shutil.which("ffmpeg") or "ffmpeg"
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", src_path,
           "-c", "copy", "-movflags", "+faststart", "-f", "mp4", tmp]
    try:
        with _FASTSTART_BUILD_LOCK:
            st_before = os.stat(src_path)
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=FASTSTART_TIMEOUT)
            if proc.returncode != 0:
                raise RuntimeError((proc.stderr or "").strip()[:300] or ("ffmpeg rc=%d" % proc.returncode))
            st_after = os.stat(src_path)
            if (st_after.st_size, st_after.st_mtime) != (st_before.st_size, st_before.st_mtime):
                raise RuntimeError("source changed during remux")
            os.replace(tmp, dst)
            meta_tmp = dst + ".meta.json.tmp.%d" % os.getpid()
            with open(meta_tmp, "w", encoding="utf-8") as f:
                json.dump({"size": st_before.st_size, "mtime": round(st_before.st_mtime, 3),
                           "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                           "src": rel}, f, ensure_ascii=False)
            os.replace(meta_tmp, dst + ".meta.json")
        log_line("[faststart] 已生成 %s（%d 字节）" % (rel, os.path.getsize(dst)))
        return {"ok": True, "name": name, "path": dst, "size": os.path.getsize(dst)}
    except Exception as exc:
        for path in (tmp, dst + ".meta.json.tmp.%d" % os.getpid()):
            try:
                if os.path.exists(path):
                    os.unlink(path)
            except OSError:
                pass
        log_line("[faststart] 生成失败 %s：%s" % (rel, exc))
        return {"ok": False, "name": name, "error": str(exc)}


def _kick_faststart_build(src_path: str) -> bool:
    if os.path.splitext(src_path)[1].lower() not in FASTSTART_EXTS:
        return False
    rel = _faststart_rel(src_path)
    if not rel:
        return False
    with _FASTSTART_BUILDING_LOCK:
        if rel in _FASTSTART_BUILDING:
            return False
        _FASTSTART_BUILDING.add(rel)

    def _run():
        try:
            if not faststart_cache_path(src_path):
                build_faststart_cache(src_path)
        except Exception as exc:
            log_line("[faststart] 后台生成异常 %s：%s" % (rel, exc))
        finally:
            with _FASTSTART_BUILDING_LOCK:
                _FASTSTART_BUILDING.discard(rel)

    threading.Thread(target=_run, name="faststart-build", daemon=True).start()
    return True


@app.post("/api/video/faststart")
async def api_video_faststart(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    if body.get("all"):
        names = [v.get("name") for v in await asyncio.to_thread(list_video_files)
                 if v.get("name")]
    else:
        names = [str(body.get("name") or "").strip()]
    results = []
    for n in names:
        if not n:
            continue
        src = os.path.join(get_upload_dir(), n)
        if not os.path.isfile(src):
            results.append({"ok": False, "name": n, "error": "not found"})
            continue
        if faststart_cache_path(src):
            results.append({"ok": True, "name": n, "cached": True})
            continue
        results.append(await asyncio.to_thread(build_faststart_cache, src))
    return JSONResponse({"ok": all(r.get("ok") for r in results), "results": results})


@app.get("/obs/{filename:path}")
async def obs_file(filename: str, request: Request):
    """访问 obs 目录下的文件。

    必须支持 Range：电视/手机的 MediaPlayer 靠 206 分段拉流判断能不能播，
    只回 200 整文件时（uvicorn 直连、前面没有 nginx 的部署）会一直卡在 0:00。"""
    upload_dir = getattr(app.state, "upload_dir", get_upload_dir())
    file_path = os.path.join(upload_dir, unquote(filename))
    if not os.path.isfile(file_path):
        raise HTTPException(status_code=404, detail="File not found")

    # MP4/M4V/MOV 优先返回 moov 前置的 faststart 副本；缺失时回退原文件并后台生成。
    served_path = faststart_cache_path(file_path)
    cache_state = "hit"
    if not served_path:
        served_path = file_path
        cache_state = "building" if _kick_faststart_build(file_path) else "miss"

    size = os.path.getsize(served_path)
    media_type = mimetypes.guess_type(file_path)[0] or "application/octet-stream"
    cache_header = {"X-Faststart": cache_state}
    range_header = request.headers.get("range")
    span = _parse_byte_range(range_header, size) if range_header else None

    if span is None:
        resp = FileResponse(served_path, media_type=media_type)
        resp.headers["Accept-Ranges"] = "bytes"
        resp.headers.update(cache_header)
        return resp

    start, end = span

    async def _iter():
        async with aiofiles.open(served_path, "rb") as f:
            await f.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                chunk = await f.read(min(RANGE_DOWNLOAD_CHUNK_SIZE, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    return StreamingResponse(_iter(), status_code=206, media_type=media_type, headers={
        "Content-Range": "bytes %d-%d/%d" % (start, end, size),
        "Content-Length": str(end - start + 1),
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-store",
        "X-Faststart": cache_state,
    })

@app.get("/videos")
async def videos_list():
    """获取视频列表。
    走 asyncio.to_thread：list_video_files 内部有 ffprobe 等阻塞调用，
    放在线程池执行，避免阻塞事件循环拖慢正在播放的视频流（多客户端并发时的卡顿根因）。
    实际数据来自「视频全量索引」（logs/videos_index.json，每天后台刷新），只有新文件才现探测。"""
    return JSONResponse({"videos": await asyncio.to_thread(list_video_files)})


@app.get("/api/videos-index")
async def videos_index_status():
    """视频索引状态：给运维/客户端确认「全量表」是不是新鲜的。"""
    idx = _load_video_index()
    age = video_index_age()
    return JSONResponse({
        "exists": bool(idx),
        "path": VIDEO_INDEX_PATH,
        "generated_at": idx.get("generated_at_text"),
        "age_seconds": round(age, 1),
        "count": idx.get("count", 0),
        "max_age_seconds": VIDEO_INDEX_MAX_AGE,
        "building": _video_index_building,
    })


# ── 投屏（手机 → 电视）────────────────────────────────────────────────────
# 手机在 OCS 里点「投屏」时 POST 一个文件名；电视上装的 ocs-tv 每 3 秒轮询
# /api/cast/current，发现 seq 变了就自己拉 /obs/<file> 播放。
# 不走 Cast / AirPlay：两端只要能访问同一台 OCS 就行（跨网段、跨公网都可以）。
_CAST_LOCK = threading.Lock()
_CAST_EPOCH = uuid.uuid4().hex[:12]
_CAST_STATE = {"seq": 0, "file": None, "at": 0.0, "source_base": None, "epoch": _CAST_EPOCH}
_CAST_LAST_CTL = {"pos": -1.0, "paused": None, "rate": -1.0}
_CAST_LAST_SEEN = 0.0
# 电视真正开始播放后回执的 seq：网页只有看到 acked >= 自己发的 seq 才显示「已投屏」
_CAST_ACK = 0

# ── R36 快速切换事务 ──────────────────────────────────────────────────────
# 手机连续点 A/B/C 时前端只会发最后一次；服务端同样只认当前 seq/epoch：
#   - 切换中 /api/cast/ctl 只记最后目标 pos，不回放中间态；
#   - 电视 ack（新视频 ready）后补一次最后 seek；
#   - 旧 seq/epoch 的 ctl/ack 直接丢弃，不改当前状态。
_CAST_SWITCH = {"seq": 0, "active": False, "ready": False,
                "pending": None, "at": 0.0}
_CAST_SWITCH_TTL = 30.0


def _cast_switch_begin(seq: int) -> None:
    with _CAST_LOCK:
        _CAST_SWITCH.update({"seq": int(seq), "active": True, "ready": False,
                             "pending": None, "at": time.time()})


def _cast_switch_abort() -> None:
    with _CAST_LOCK:
        _CAST_SWITCH.update({"seq": 0, "active": False, "ready": False,
                             "pending": None, "at": 0.0})


def _cast_switch_active() -> int:
    """当前正在切换的 seq；0 表示不在切换。超过 TTL 自动结束，避免电视不 ack 时永久卡住 ctl。"""
    with _CAST_LOCK:
        sw = dict(_CAST_SWITCH)
    if not sw.get("active"):
        return 0
    if time.time() - float(sw.get("at") or 0.0) > _CAST_SWITCH_TTL:
        _cast_switch_abort()
        return 0
    return int(sw.get("seq") or 0)


def _cast_switch_queue(pos: float, paused: bool, rate: float) -> bool:
    """切换中收到 ctl：只保留最后一个目标，不回推中间态。"""
    with _CAST_LOCK:
        if not _CAST_SWITCH.get("active"):
            return False
        _CAST_SWITCH["pending"] = {"pos": pos, "paused": paused, "rate": rate}
        _CAST_SWITCH["at"] = time.time()
    return True


def _cast_switch_ready(seq: int):
    """新视频 ready：返回待补发的最后一个 ctl（没有则 None），并结束切换相位。"""
    with _CAST_LOCK:
        if not _CAST_SWITCH.get("active") or int(_CAST_SWITCH.get("seq") or 0) != int(seq):
            return None
        if time.time() - float(_CAST_SWITCH.get("at") or 0.0) > _CAST_SWITCH_TTL:
            _CAST_SWITCH.update({"seq": 0, "active": False, "ready": False, "pending": None})
            return None
        pending = _CAST_SWITCH.get("pending")
        _CAST_SWITCH.update({"active": False, "ready": True, "pending": None})
        return dict(pending) if isinstance(pending, dict) else None


def _cast_current_tv():
    """取当前电视（各实例实现不同：19082/19086 用 _tv_cache_view，202/18118 用 _cached_tv）。"""
    view = globals().get("_tv_cache_view")
    if view is not None:
        try:
            fresh, last, _age = view()
            if fresh or last:
                return fresh or last
        except Exception:
            pass
    cached = globals().get("_cached_tv")
    if cached is not None:
        try:
            tv = cached()
            if tv:
                return tv
        except Exception:
            pass
    discover = globals().get("_discover_tv")
    if discover is not None:
        try:
            return discover(False)
        except Exception:
            pass
    return None


def _cast_stop_tv(tv: dict) -> bool:
    """停掉电视上的旧视频：优先复用本进程已有的 _push_stop；没有就自己 POST /stop。"""
    if not tv or not tv.get("ip"):
        return False
    fn = globals().get("_push_stop")
    if fn is not None:
        try:
            return bool(fn(tv))
        except Exception:
            return False
    try:
        req = urllib_request.Request(
            "http://%s:%d/stop" % (tv["ip"], int(tv.get("port") or _TV_PORT_DEFAULT)),
            data=b"", method="POST")
        with urllib_request.urlopen(req, timeout=2.5) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


async def _cast_switch_flush(seq: int) -> None:
    """电视 ready 后补一次最后 seek（只补一个目标，不发中间态）。"""
    pending = _cast_switch_ready(seq)
    if not pending:
        return
    try:
        pos = float(pending.get("pos") or 0)
    except (TypeError, ValueError):
        pos = 0.0
    paused = bool(pending.get("paused"))
    try:
        rate = float(pending.get("rate") if pending.get("rate") is not None else 1)
    except (TypeError, ValueError):
        rate = 1.0
    evt = {"type": "ctl", "pos": pos, "paused": paused, "rate": rate,
           "seq": int(seq), "epoch": _CAST_EPOCH}
    if "_cast_broadcast" in globals():
        _cast_broadcast(evt)
    tv = _cast_current_tv()
    if not tv:
        log_line("[cast] 切换 ready seq=%s 无电视，跳过补 seek" % seq)
        return
    ok = False
    if "_reverse_ws_send" in globals() and not globals().get("_TV_WS"):
        ok = await asyncio.to_thread(_reverse_ws_send, tv, evt, False)
    if not ok:
        ok = await asyncio.to_thread(_push_ctl, tv, pos, paused, rate)
    log_line("[cast] 切换 ready seq=%s 补发最后 ctl pos=%.2f ok=%s" % (seq, pos, ok))

# 电视端长轮询：电视只发一个 /api/cast/wait 请求挂着，服务器有变化立刻回。
# 比每 3 秒轮询省流量、也比服务器主动推更可靠（8.x 在 NAT 后面，服务器推不进去）。
_CAST_WAITERS: "set[asyncio.Queue]" = set()
# 电视主动连上来的 WebSocket（电视在 NAT 后面，只能它拨号，服务器顺着这条连接回推）
_TV_WS: "set" = set()


def _cast_broadcast(event: dict) -> None:
    """把事件发给所有挂着的长轮询连接和 WebSocket（非阻塞）。"""
    if isinstance(event, dict) and event.get("type") == "cast":
        log_line("[cast] 广播 seq=%s file=%s source_base=%s"
                 % (event.get("seq"), event.get("file"), event.get("source_base")))
    for q in list(_CAST_WAITERS):
        try:
            q.put_nowait(event)
        except Exception:
            pass
    if _TV_WS:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        for ws in list(_TV_WS):
            loop.create_task(_ws_send_safe(ws, event))


async def _ws_send_safe(ws, event: dict) -> None:
    try:
        await ws.send_json(event)
    except Exception:
        _TV_WS.discard(ws)


@app.websocket("/ws/tv")
async def tv_ws(ws: WebSocket):
    """电视主动拨号的长连接：连上就视为在线，服务器顺着它推送投屏指令与进度。

    NAT 只挡服务器→电视，电视→服务器的出站连接是通的，所以由电视发起。
    """
    global _CAST_LAST_SEEN
    await ws.accept()
    _TV_WS.add(ws)
    ip = ws.client.host if ws.client else ""
    _CAST_LAST_SEEN = time.time()
    # WS 的 client.host 可能是反代/网关地址，不能当作电视身份；WS 只用于判断在线，
    # tv_ip/tv_ver 仍由真实 probe/push/announce 提供。
    _kick_tv_probe()
    log_line("[cast] 电视 WebSocket 已连接：%s" % ip)
    try:
        with _CAST_LOCK:
            snap = dict(_CAST_STATE)
        if snap.get("file"):
            await ws.send_json(dict({"type": "cast"}, **snap))
        while True:
            txt = await ws.receive_text()
            _CAST_LAST_SEEN = time.time()
            if txt and ("ack" in txt):
                pass
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        log_line("[cast] WebSocket 异常：%s" % exc)
    finally:
        _TV_WS.discard(ws)
        log_line("[cast] 电视 WebSocket 断开：%s" % ip)

# 电视地址（唯一来源：OCS 公网注册表）。
# TV App 启动时 + 每 5 分钟向 OCS 公网 /api/tv/announce 报到；所有服务端只从
# OCS 公网 /api/tv/registry 拉地址（缓存 60 秒）。不扫局域网、不落盘、不读固定 IP，
# 查询失败就等下一轮。
_TV_PORT_DEFAULT = 18099
_TV_PUBLIC_BASE = os.environ.get("OCS_TV_PUBLIC_BASE", "https://ocs.dimond.top").rstrip("/")
_TV_REGISTRY_URL = _TV_PUBLIC_BASE + "/api/tv/registry"
_TV_ANNOUNCE_URL = _TV_PUBLIC_BASE + "/api/tv/announce"
_TV_REGISTRY: Dict[str, dict] = {}      # 报到落库（公网实例是注册表数据源）
_TV_REGISTRY_LOCK = threading.Lock()
_TV_REGISTRY_IO_LOCK = threading.Lock()
_TV_REGISTRY_LOADED = {"done": False}
_TV_TTL = 900.0                         # 15 分钟：电视 5 分钟一次心跳，掉线后仍可查
_TV_PUBLIC_CACHE_TTL = 60.0             # 公网注册表缓存 60 秒，避免每次投屏都请求
_TV_PUBLIC_CACHE = {"at": 0.0, "tvs": [], "error": None}
_TV_PUBLIC_LOCK = threading.Lock()
_TV_PUBLIC_LAST = {"key": None}
_TV_PROBE_TTL = 3.0                     # 探测结果缓存：网页 5 秒一问，实际最多 3 秒探一次
_TV_PROBE_TIMEOUT = 0.6
_TV_PROBE_CACHE = {"at": 0.0, "tv": None}
_TV_PROBE_LOCK = threading.Lock()
# 最近一次成功 probe/push 的电视：/api/cast/status 与 /api/cast/ctl 用它兜底，
# 避免一次探测失败就清空 tv_ip/tv_ver、让 ctl 误报 503。掉线由 tv_online 单独判断。
_TV_LAST_GOOD = {"at": 0.0, "tv": None}
_TV_LAST_GOOD_TTL = 900.0
_TV_ONLINE_GRACE = 300.0            # 最近成功 5 分钟内仍算在线（TV 每 5 分钟心跳），避免 probe 偶发失败让 tv_online 抖动


def _remember_tv(tv: Optional[dict]) -> None:
    """记录一次成功接触到的电视（probe/push/announce），供 status/ctl 兜底。"""
    if not isinstance(tv, dict) or not tv.get("ip"):
        return
    now = time.time()
    row = dict(tv)
    with _TV_PROBE_LOCK:
        _TV_PROBE_CACHE["at"] = now
        _TV_PROBE_CACHE["tv"] = dict(row)
        _TV_LAST_GOOD["at"] = now
        _TV_LAST_GOOD["tv"] = dict(row)


def _tv_cache_view():
    """只读缓存快照：(本次探测有效的 tv, 最近成功 tv, 最近成功年龄秒)。"""
    now = time.time()
    with _TV_PROBE_LOCK:
        fresh = _TV_PROBE_CACHE["tv"]
        fresh = dict(fresh) if fresh and now - _TV_PROBE_CACHE["at"] < _TV_PROBE_TTL else None
        good = _TV_LAST_GOOD["tv"]
        age = now - _TV_LAST_GOOD["at"] if good else None
        good = dict(good) if good and age <= _TV_LAST_GOOD_TTL else None
    return fresh, good, (round(age, 1) if good and age is not None else None)


def _valid_tv_ip(ip: str) -> bool:
    if not re.match(r"^\d{1,3}(\.\d{1,3}){3}$", ip or ""):
        return False
    try:
        return all(0 <= int(part) <= 255 for part in ip.split("."))
    except Exception:
        return False


def _tv_registry_disk_path() -> str:
    """电视注册表落盘路径：logs/tv_registry.json（LOG_DIR 与 server.log 相同）。"""
    return os.path.join(LOG_DIR, "tv_registry.json")


def _tv_registry_row(rec: dict, now: float) -> Optional[dict]:
    """把一条磁盘/内存记录规整成稳定结构；IP 非法或已过 TTL 返回 None。"""
    if not isinstance(rec, dict):
        return None
    ip = str(rec.get("ip") or "").strip()
    if not _valid_tv_ip(ip):
        return None
    try:
        port = int(rec.get("port") or _TV_PORT_DEFAULT)
    except (TypeError, ValueError):
        port = _TV_PORT_DEFAULT
    if not (1 <= port <= 65535):
        port = _TV_PORT_DEFAULT
    raw_seen = rec.get("last_seen")
    if raw_seen is None:
        raw_seen = rec.get("last_seen_ts")
    try:
        seen_at = float(raw_seen or 0)
    except (TypeError, ValueError):
        seen_at = 0.0
    if seen_at <= 0 or now - seen_at > _TV_TTL:
        return None
    return {"ip": ip, "port": port,
            "name": str(rec.get("name") or "")[:64],
            "ver": str(rec.get("ver") or "")[:32],
            "last_seen": seen_at}


def _tv_registry_load_from_disk() -> int:
    """启动时把磁盘注册表读回内存；只保留 TTL 内的合法记录，绝不扫网段。"""
    path = _tv_registry_disk_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        log_line("[cast] 电视注册表磁盘文件不存在，从空表开始：%s" % path)
        return 0
    except Exception as exc:
        log_line("[cast] 读取电视注册表失败（%s）：%s；从空表开始" % (path, exc))
        return 0
    records = data.get("tvs") if isinstance(data, dict) else data
    if not isinstance(records, list):
        records = []
    now = time.time()
    loaded: Dict[str, dict] = {}
    for rec in records:
        row = _tv_registry_row(rec, now)
        if row is not None:
            loaded["%s:%d" % (row["ip"], row["port"])] = row
    with _TV_REGISTRY_LOCK:
        _TV_REGISTRY.clear()
        _TV_REGISTRY.update(loaded)
    log_line("[cast] 已从磁盘加载电视注册表 %d 条（TTL %ds）：%s" % (
        len(loaded), int(_TV_TTL),
        ", ".join("%s:%s" % (r["ip"], r["port"]) for r in loaded.values()) or "-"))
    # 磁盘里的 TV 是最近一次成功报到：启动后先作为 last-known 电视，
    # 避免 status 在第一次 probe 完成前 tv_ip/tv_ver 为 null。
    if loaded:
        newest = max(loaded.values(), key=lambda r: r.get("last_seen") or 0)
        if now - (newest.get("last_seen") or 0) <= _TV_LAST_GOOD_TTL:
            with _TV_PROBE_LOCK:
                if not _TV_LAST_GOOD["tv"]:
                    _TV_LAST_GOOD["at"] = newest["last_seen"]
                    _TV_LAST_GOOD["tv"] = {"ip": newest["ip"], "port": newest["port"],
                                           "name": newest.get("name") or "",
                                           "ver": newest.get("ver") or "",
                                           "source": "registry_disk"}
    return len(loaded)


def _ensure_tv_registry_loaded() -> None:
    """幂等加载：启动时调用；registry/presence 首次读取也会兜底调用。"""
    if _TV_REGISTRY_LOADED["done"]:
        return
    with _TV_REGISTRY_IO_LOCK:
        if _TV_REGISTRY_LOADED["done"]:
            return
        _tv_registry_load_from_disk()
        _TV_REGISTRY_LOADED["done"] = True


def _tv_registry_persist() -> None:
    """把当前内存注册表原子写入 logs/tv_registry.json；失败只记日志，不影响报到。"""
    path = _tv_registry_disk_path()
    with _TV_REGISTRY_IO_LOCK:
        now = time.time()
        with _TV_REGISTRY_LOCK:
            rows = []
            for rec in _TV_REGISTRY.values():
                row = _tv_registry_row(rec, now)
                if row is not None:
                    rows.append(row)
        payload = {"updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                   "ttl_sec": int(_TV_TTL), "tvs": rows}
        tmp = path + ".tmp"
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except Exception as exc:
            log_line("[cast] 写电视注册表失败（%s）：%s" % (path, exc))
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _remember_public_tvs(tvs: list) -> None:
    """把公网注册表结果缓存到本机内存并落盘，重启后仍能读到同一台电视。"""
    if not tvs:
        return
    now = time.time()
    changed = False
    with _TV_REGISTRY_LOCK:
        for rec in tvs:
            row = _tv_registry_row(rec, now)
            if row is None:
                continue
            key = "%s:%d" % (row["ip"], row["port"])
            old = _TV_REGISTRY.get(key)
            if old is None or row["last_seen"] > (old.get("last_seen") or 0):
                _TV_REGISTRY[key] = row
                changed = True
    if changed:
        _tv_registry_persist()


def _tv_registry_snapshot() -> list:
    """注册表快照：按最近报到排序，过期的顺手清掉。"""
    now = time.time()
    out = []
    with _TV_REGISTRY_LOCK:
        for key, rec in list(_TV_REGISTRY.items()):
            last_seen = rec.get("last_seen") or rec.get("at") or 0
            if now - last_seen > _TV_TTL:
                _TV_REGISTRY.pop(key, None)
                continue
            out.append({"ip": rec.get("ip"), "port": rec.get("port") or _TV_PORT_DEFAULT,
                        "name": rec.get("name") or "", "ver": rec.get("ver") or "",
                        "last_seen": last_seen, "age_sec": round(now - last_seen, 1)})
    out.sort(key=lambda r: r.get("last_seen") or 0, reverse=True)
    return out


def _is_public_registry_self() -> bool:
    """本机就是公网注册表宿主时（ocs.dimond.top），不必再 HTTP 回环问自己。"""
    return _TV_PUBLIC_BASE.rstrip("/") == str(url_head).rstrip("/")


def _fetch_public_tv_registry(force: bool = False) -> list:
    """从 OCS 公网注册表拉电视列表，缓存 60 秒；失败也缓存空列表，绝不转去扫网段。"""
    if _is_public_registry_self():
        return _tv_registry_snapshot()
    now = time.time()
    with _TV_PUBLIC_LOCK:
        if not force and now - _TV_PUBLIC_CACHE["at"] < _TV_PUBLIC_CACHE_TTL:
            return [dict(t) for t in _TV_PUBLIC_CACHE["tvs"]]
        tvs, error = [], None
        try:
            req = urllib_request.Request(_TV_REGISTRY_URL, headers={
                "Accept": "application/json", "User-Agent": "ocs-tv-registry/1.0"})
            with urllib_request.urlopen(req, timeout=4.0) as resp:
                data = json.loads(resp.read().decode("utf-8") or "{}")
            if not isinstance(data, dict):
                raise ValueError("bad registry payload")
            for rec in (data.get("tvs") or []):
                if not isinstance(rec, dict):
                    continue
                ip = str(rec.get("ip") or "").strip()
                if not _valid_tv_ip(ip):
                    continue
                try:
                    port = int(rec.get("port") or _TV_PORT_DEFAULT)
                except (TypeError, ValueError):
                    port = _TV_PORT_DEFAULT
                tvs.append({"ip": ip, "port": port,
                            "name": str(rec.get("name") or "")[:64],
                            "ver": str(rec.get("ver") or "")[:32],
                            "last_seen": rec.get("last_seen"),
                            "age_sec": rec.get("age_sec")})
        except Exception as exc:
            error = str(exc)
        _TV_PUBLIC_CACHE.update({"at": time.time(), "tvs": tvs, "error": error})
        key = ("err:" + error) if error else "ok:" + ",".join(
            "%s:%s" % (t["ip"], t["port"]) for t in tvs)
        if key != _TV_PUBLIC_LAST["key"]:
            _TV_PUBLIC_LAST["key"] = key
            if error:
                log_line("[cast] 公网电视注册表查询失败（%s）：%s；等下一轮，不扫网段" % (_TV_REGISTRY_URL, error))
            elif tvs:
                log_line("[cast] 公网电视注册表：%s" % ", ".join(
                    "%s:%s" % (t["ip"], t["port"]) for t in tvs))
            else:
                log_line("[cast] 公网电视注册表为空（电视 App 尚未报到）")
        _remember_public_tvs(tvs)
        return [dict(t) for t in tvs]


def _split_host(host: str):
    """"192.168.0.116:18099" / "192.168.0.116" → (ip, port)"""
    host = host.strip()
    if not host:
        return None
    if ":" in host and not host.startswith("["):
        ip, _, port = host.partition(":")
        try:
            return ip.strip(), int(port)
        except ValueError:
            return ip.strip(), _TV_PORT_DEFAULT
    return host, _TV_PORT_DEFAULT


def _forward_ocs(path: str, payload: Optional[dict] = None) -> Optional[dict]:
    """非 OCS 主实例把投屏/进度指令转发到公网 OCS；OCS 自己绝不转发（防递归）。

    18118 在 bridge 网络里探不到电视、也没有电视拨号进来的 WS 时，必须把 cast
    交给 OCS 公网实例（OCS 再 push 给电视）；19086 直推失败时同样适用。
    """
    if _server_name() == "ocs":
        return None
    url = _TV_PUBLIC_BASE + path
    data = None
    method = "GET"
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        method = "POST"
    req = urllib_request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib_request.urlopen(req, timeout=8.0) as resp:
            return json.loads(resp.read().decode("utf-8") or "{}")
    except Exception as exc:
        log_line("[cast] 转发 OCS %s 失败：%s" % (path, exc))
        return None


def _tv_candidates(include_public: bool = True) -> list:
    """候选电视地址，去重后按优先级排：本地报到 → 最近成功 → 公网注册表。

    本地报到是电视直接 POST /api/tv/announce 的落库记录，不依赖公网回环：
    容器重建后公网注册表冷启动/超时的时候，仍能在同一内网探到电视。"""
    out = []
    for rec in _tv_registry_snapshot():
        out.append("%s:%s" % (rec.get("ip"), rec.get("port") or _TV_PORT_DEFAULT))
    with _TV_PROBE_LOCK:
        good = dict(_TV_LAST_GOOD["tv"]) if _TV_LAST_GOOD["tv"] else None
    if good and good.get("ip"):
        out.append("%s:%s" % (good.get("ip"), good.get("port") or _TV_PORT_DEFAULT))
    if include_public:
        for rec in _fetch_public_tv_registry():
            out.append("%s:%s" % (rec.get("ip"), rec.get("port") or _TV_PORT_DEFAULT))
    seen, unique = set(), []
    for h in out:
        if h and h not in seen:
            seen.add(h)
            unique.append(h)
    return unique


def _probe_one(ip: str, port: int) -> Optional[dict]:
    url = "http://%s:%d/ping" % (ip, int(port))
    try:
        with urllib_request.urlopen(url, timeout=_TV_PROBE_TIMEOUT) as resp:
            if not (200 <= resp.status < 300):
                return None
            info = json.loads(resp.read().decode("utf-8") or "{}")
    except Exception:
        return None
    if not isinstance(info, dict):
        return None
    return {"ip": ip, "port": int(port), "name": info.get("name") or "",
            "ver": info.get("ver") or "", "source": "probe"}


def _probe_hosts(hosts) -> Optional[dict]:
    """并行探测一组 host:port，返回第一个响应的电视。"""
    pairs = [p for p in (_split_host(h) for h in hosts) if p]
    if not pairs:
        return None
    try:
        with ThreadPoolExecutor(max_workers=min(16, len(pairs))) as pool:
            for res in pool.map(lambda p: _probe_one(*p), pairs):
                if res:
                    return res
    except Exception as exc:
        log_line("[cast] 探测电视失败：%s" % exc)
    return None


def _discover_tv(force: bool = False) -> Optional[dict]:
    """探测电视是否在线（结果缓存 3 秒）。在线返回 {ip,port,name,ver}，否则 None。

    探测网络操作不持 _TV_PROBE_LOCK，避免一次 4 秒的公网 registry 查询把
    /api/cast/status 也堵住；失败只更新本次探测缓存，最近成功记录 (_TV_LAST_GOOD) 保留。
    """
    now = time.time()
    with _TV_PROBE_LOCK:
        if not force and now - _TV_PROBE_CACHE["at"] < _TV_PROBE_TTL:
            tv = _TV_PROBE_CACHE["tv"]
            return dict(tv) if tv else None
    # 先探本地报到 + 最近成功（不走公网，重建后也能立刻用）；都探不到再刷新公网注册表。
    found = _probe_hosts(_tv_candidates(include_public=False))
    if not found:
        found = _probe_hosts(_tv_candidates(include_public=True))
    now = time.time()
    with _TV_PROBE_LOCK:
        _TV_PROBE_CACHE["at"] = now
        _TV_PROBE_CACHE["tv"] = dict(found) if found else None
        if found:
            _TV_LAST_GOOD["at"] = now
            _TV_LAST_GOOD["tv"] = dict(found)
    return found


_TV_PROBE_BG = {"running": False}


def _kick_tv_probe() -> None:
    """后台探测电视，不阻塞请求：本机 0.x/8.x 两个网段扫一遍要 ~10 秒，
    前端等不起，所以 /api/cast/status 只读缓存，冷启动时把探测丢到后台线程。"""
    if _TV_PROBE_BG["running"]:
        return
    if time.time() - _TV_PROBE_CACHE["at"] < _TV_PROBE_TTL:
        return
    _TV_PROBE_BG["running"] = True

    def _run():
        try:
            _discover_tv(force=True)
        except Exception as exc:
            log_line("[cast] 后台探测失败：%s" % exc)
        finally:
            _TV_PROBE_BG["running"] = False

    threading.Thread(target=_run, name="tv-probe", daemon=True).start()

def _push_ctl(tv: dict, pos: float, paused: bool, rate: float) -> bool:
    """把「进度 / 播放暂停 / 倍速」同步给电视。投屏进行中每 0.5 秒一次；失败就算了，下一拍再来。"""
    query = urlencode({"pos": "%.2f" % pos, "paused": "1" if paused else "0", "rate": "%.2f" % rate})
    url = "http://%s:%d/ctl?%s" % (tv["ip"], int(tv["port"]), query)
    req = urllib_request.Request(url, data=b"", method="POST")
    try:
        with urllib_request.urlopen(req, timeout=1.2) as resp:
            ok = 200 <= resp.status < 300
        if ok:
            _remember_tv(tv)
        return ok
    except Exception:
        return False


def _push_open_wireless_display(tv: dict) -> dict:
    """让电视打开自带的「无线显示」（Miracast 接收端）界面。

    只是把电视那一端的入口点开：Miracast 走 Wi-Fi Direct，不经过 IP，
    手机还得在同一房间用系统「无线显示 / 投屏」自己去连，服务器代替不了。
    返回电视的原始 JSON；电视是老版本（没有这个端点）时如实标出来。"""
    url = "http://%s:%d/open-wireless-display" % (tv["ip"], int(tv["port"]))
    status = 0
    raw = ""
    try:
        with urllib_request.urlopen(url, timeout=6.0) as resp:
            status = resp.status
            raw = resp.read().decode("utf-8", "replace")
    except Exception as exc:
        status = int(getattr(exc, "code", 0) or 0)
        try:
            raw = exc.read().decode("utf-8", "replace")
        except Exception as read_exc:
            # 读不到错误响应体（连接断开/超时）：按不可达处理，原因写进 detail
            raw = ""
            if not status:
                return {"ok": False, "error": "tv unreachable", "detail": str(read_exc) or str(exc)}
        if not status:
            return {"ok": False, "error": "tv unreachable", "detail": str(exc)}
    try:
        data = json.loads(raw) if raw else {}
    except Exception:
        data = {"ok": False, "error": "bad json from tv", "raw": raw[:200]}
    if not isinstance(data, dict):
        data = {"ok": False, "error": "bad json from tv"}
    if status == 404:
        data["ok"] = False
        data["error"] = "tv app has no /open-wireless-display (ocs-tv < 1.10)"
    data["tv_status"] = status
    return data


def _same_lan(ip: str, base: str) -> bool:
    """ip 与 base 的 host 是否同一 /24（家用网段足够；不做扫描）。"""
    host = urllib_parse.urlparse(base).hostname or ""
    try:
        a = ipaddress.ip_address(ip)
        b = ipaddress.ip_address(host)
        if a.version != b.version:
            return False
        return a in ipaddress.ip_network("%s/24" % host, strict=False)
    except ValueError:
        return False


def _tv_play_base(tv: dict) -> str:
    """电视拉流用的 base：同网段强制 LAN，跨网段才回退公网。

    公网入口对「起点>0」的 Range 按偏移线性等待，moov 在尾部的 MP4 会被拖到
    几十秒才出第一帧；电视和 OCS 在同一内网时没有理由绕公网。
    """
    lan = _read_lan_base()
    ip = str((tv or {}).get("ip") or "")
    if lan and ip and _same_lan(ip, lan):
        return lan
    return url_head


def _reverse_ws_send(tv: dict, payload: dict, expect_ack: bool = False) -> bool:
    """TV 主动连 OCS 失败时，由服务端反向连 TV:18099/ws。

    不复用 HTTP /play：这是真正的 WebSocket 控制通道，TV 端由 TvHttpServer
    接受 upgrade，收到 cast/ctl/stop 后走同一套 CastPoller/PlayerActivity。
    """
    try:
        from websockets.sync.client import connect
    except Exception:
        return False
    uri = "ws://%s:%d/ws" % (tv["ip"], int(tv["port"]))
    try:
        with connect(uri, open_timeout=2.5, close_timeout=1.0, proxy=None,
                     max_size=1024 * 1024) as ws:
            ws.send(json.dumps(payload, ensure_ascii=False))
            if not expect_ack:
                return True
            deadline = time.time() + 4.0
            while time.time() < deadline:
                try:
                    raw = ws.recv(timeout=max(0.2, deadline - time.time()))
                except Exception:
                    break
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                if isinstance(msg, dict) and msg.get("type") == "ack":
                    try:
                        seq = int(msg.get("seq") or 0)
                    except (TypeError, ValueError):
                        seq = 0
                    if seq > 0:
                        with _CAST_LOCK:
                            global _CAST_ACK
                            if seq == _CAST_STATE["seq"] and seq > _CAST_ACK:
                                _CAST_ACK = seq
                        log_line("[cast] 反向 WS ack seq=%s" % seq)
                        return True
            return False
    except Exception as e:
        log_line("[cast] 反向 WS 失败 tv=%s:%s error=%s" % (tv.get("ip"), tv.get("port"), e))
        return False


def _push_play(tv: dict, name: str, seq: int, base: str) -> bool:
    """把播放指令直接 POST 到电视的常驻端口。

    返回 True 只代表「电视收到了指令」，不等于「放起来了」——
    真正播起来还是靠播放器 onPrepared 时的 /api/cast/ack，网页不会误报成功。"""
    query = urlencode({"file": name, "seq": seq, "base": base, "epoch": _CAST_EPOCH})
    url = "http://%s:%d/play?%s" % (tv["ip"], int(tv["port"]), query)
    req = urllib_request.Request(url, data=b"", method="POST")
    try:
        with urllib_request.urlopen(req, timeout=2.5) as resp:
            status = resp.status
            text = resp.read(200).decode("utf-8", "replace").strip()
        data = {}
        if text:
            try:
                data = json.loads(text)
            except Exception:
                data = {}
        if isinstance(data, dict) and data.get("ok") is False:
            log_line("[cast] 电视拒绝 /play tv=%s status=%s body=%s"
                     % (tv["ip"], status, text[:160]))
            return False
        ok = 200 <= status < 300
        if ok:
            _remember_tv(tv)
        else:
            log_line("[cast] 电视拒绝 /play tv=%s status=%s body=%s"
                     % (tv["ip"], status, text[:160]))
        return ok
    except Exception as exc:
        log_line("[cast] 推送到 %s 失败：%s" % (tv["ip"], exc))
        return False


def _push_stop(tv: dict) -> bool:
    """让电视停止当前播放（空 file 投屏 = 停止）。"""
    url = "http://%s:%d/stop" % (tv["ip"], int(tv["port"]))
    req = urllib_request.Request(url, data=b"", method="POST")
    try:
        with urllib_request.urlopen(req, timeout=2.5) as resp:
            ok = 200 <= resp.status < 300
        if ok:
            _remember_tv(tv)
        return ok
    except Exception as exc:
        log_line("[cast] 停止 %s 失败：%s" % (tv["ip"], exc))
        return False


def _tv_state(tv: dict) -> Optional[dict]:
    """读电视 /state（补发 stop 前确认它还在播同一部，避免误杀别的实例的投屏）。"""
    try:
        with urllib_request.urlopen("http://%s:%d/state" % (tv["ip"], int(tv["port"])),
                                    timeout=0.8) as resp:
            data = json.loads(resp.read().decode("utf-8") or "{}")
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _stop_retry(tv: dict, stop_seq: int, expected_name: str) -> None:
    """补发几次 stop：电视的长轮询/直推两条通道可能让迟到的 cast 在 stop 后重新起播。

    只在服务端仍处于「已停止且 seq 未变」、且电视还停在**同一部**视频时补发；
    用户投了新的文件、或另一台实例投了别的文件，就立即退出，不会误杀下一次投屏。"""
    for _ in range(8):
        time.sleep(0.7)
        with _CAST_LOCK:
            if _CAST_STATE.get("file") or _CAST_STATE.get("seq") != stop_seq:
                return
        st = _tv_state(tv)
        if isinstance(st, dict):
            if not st.get("playing"):
                return
            cur = str(st.get("name") or "")
            if expected_name and cur and cur != expected_name:
                return
        _push_stop(tv)


@app.get("/api/cast/current")
async def cast_current():
    """电视端轮询：返回当前要播的文件；seq 变化即视为新指令。

    顺带记一下「最近一次电视轮询的时间」——网页用它判断电视端在不在线，
    在线就把「投屏到电视」排在 AirPlay 前面。"""
    global _CAST_LAST_SEEN
    with _CAST_LOCK:
        _CAST_LAST_SEEN = time.time()
        snap = dict(_CAST_STATE)
    if snap.get("file") and _CAST_CURRENT_LOGGED.get("seq") != snap.get("seq"):
        _CAST_CURRENT_LOGGED["seq"] = snap.get("seq")
        log_line("[cast] current seq=%s file=%s source_base=%s"
                 % (snap.get("seq"), snap.get("file"), snap.get("source_base")))
    return JSONResponse(snap)


@app.get("/api/cast/wait")
async def cast_wait(timeout: float = 25.0, since: int = -1):
    """电视端长轮询：挂住连接，直到有投屏指令/进度更新或超时。
    返回 {"type":"cast"|"ctl"|"idle", ...}；idle 表示超时，电视立刻再挂一次即可。

    since 是电视已处理的 seq：只有比它新的当前投屏才立即返回。
    以前每次都把当前文件立即返回，轮询兜底会和 WS 并行空转（每秒多次），
    导致 TV 反复处理同一 cast/ctl、播放卡顿。"""
    global _CAST_LAST_SEEN
    q = asyncio.Queue()
    _CAST_WAITERS.add(q)
    with _CAST_LOCK:
        _CAST_LAST_SEEN = time.time()
        snap = dict(_CAST_STATE)
    try:
        if snap.get("file") and int(snap.get("seq") or 0) > int(since):
            log_line("[cast] wait 立即返回 seq=%s file=%s source_base=%s"
                     % (snap.get("seq"), snap.get("file"), snap.get("source_base")))
            return JSONResponse(dict({"type": "cast"}, **snap))
        ev = await asyncio.wait_for(q.get(), timeout=max(1.0, min(timeout, 60.0)))
        if isinstance(ev, dict) and ev.get("type") == "cast":
            log_line("[cast] wait 返回 seq=%s file=%s source_base=%s"
                     % (ev.get("seq"), ev.get("file"), ev.get("source_base")))
        return JSONResponse(ev)
    except asyncio.TimeoutError:
        return JSONResponse({"type": "idle"})
    finally:
        _CAST_WAITERS.discard(q)

@app.post("/api/trash")
async def api_trash(request: Request, name: str = ""):
    """软删除：把文件移到 <UPLOAD_DIR>/deleted/，不真删（电视端长按 OK 用）。"""
    if not name:
        try:
            body = await request.json()
        except Exception:
            body = {}
        name = (body.get("name") or "").strip() if isinstance(body, dict) else ""
    name = unquote(name).strip().lstrip("/")
    if not name or ".." in name.split("/"):
        return JSONResponse({"ok": False, "error": "bad name"}, status_code=400)
    src = os.path.join(UPLOAD_DIR, name)
    if not os.path.exists(src):
        return JSONResponse({"ok": False, "error": "not found"}, status_code=404)
    trash = os.path.join(UPLOAD_DIR, "deleted")
    os.makedirs(trash, exist_ok=True)
    base = os.path.basename(name)
    dst = os.path.join(trash, base)
    if os.path.exists(dst):
        stem, ext = os.path.splitext(base)
        dst = os.path.join(trash, "%s-%d%s" % (stem, int(time.time()), ext))
    shutil.move(src, dst)
    log_line("[trash] %s -> deleted/%s" % (name, os.path.basename(dst)))
    return {"ok": True, "to": "deleted/" + os.path.basename(dst)}

@app.get("/api/cast/status")
async def cast_status():
    """网页端查询：电视端是否在线 + 最近一次回执的 seq。

    在线靠「探测」：服务器自己 GET 电视的 /ping（结果缓存 3 秒），而不是等电视上报。
    电视还在轮询本机（老版本）也算在线，那种情况走轮询通道。"""
    with _CAST_LOCK:
        seen = _CAST_LAST_SEEN
        seq = _CAST_STATE["seq"]
        acked = _CAST_ACK
    # 非阻塞：只读缓存。优先本次探测，过期后回退最近一次成功 probe/push 的电视，
    # 避免探测偶发失败导致 tv_ip/tv_ver 在 null 与真实值之间抖动。
    fresh_tv, last_tv, last_age = _tv_cache_view()
    local_tvs = _tv_registry_snapshot()
    local_tv = local_tvs[0] if local_tvs else None
    tv = fresh_tv or last_tv or local_tv
    _kick_tv_probe()
    polled = bool(seen) and (time.time() - seen) < 10
    # 本机收到过电视报到（15 分钟 TTL 内）就算在线：电视只跟它选中的那台服务器建
    # WS，别的服务器不能因此显示「电视不在线」。
    online = bool(_TV_WS) or polled or bool(fresh_tv) or bool(local_tv) or (
        last_age is not None and last_age <= _TV_ONLINE_GRACE)
    return JSONResponse({"tv_online": online, "seq": seq, "acked": acked, "epoch": _CAST_EPOCH,
                         "age": round(time.time() - seen, 1) if seen else None,
                         "tv_ip": tv["ip"] if tv else None,
                         "tv_ver": tv["ver"] if tv else None,
                         "tv_fresh": bool(fresh_tv),
                         "tv_age": last_age,
                         "push": bool(tv)})


@app.post("/api/tv/announce")
async def tv_announce(request: Request):
    """电视端报到：{"ip": "...", "port": 18099, "name": "...", "ver": "..."}。

    TV App 启动时 + 每 5 分钟报一次；公网实例把它落进注册表，其它实例只读不写。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    ip = str(body.get("ip") or "").strip()
    if not _valid_tv_ip(ip):
        return JSONResponse({"ok": False, "error": "bad ip"}, status_code=400)
    try:
        port = int(body.get("port") or _TV_PORT_DEFAULT)
    except (TypeError, ValueError):
        port = _TV_PORT_DEFAULT
    if not (1 <= port <= 65535):
        port = _TV_PORT_DEFAULT
    name = str(body.get("name") or "")[:64]
    ver = str(body.get("ver") or "")[:32]
    now = time.time()
    key = "%s:%d" % (ip, port)
    _ensure_tv_registry_loaded()
    with _TV_REGISTRY_LOCK:
        _TV_REGISTRY[key] = {"ip": ip, "port": port, "name": name, "ver": ver, "last_seen": now}
        for k, rec in list(_TV_REGISTRY.items()):
            if now - (rec.get("last_seen") or rec.get("at") or 0) > _TV_TTL:
                _TV_REGISTRY.pop(k, None)
    # 先落盘再响应：电视下一次心跳在 5 分钟后，重启窗口里只能靠这份文件
    _tv_registry_persist()
    # 电视主动报到也是一次成功接触：立刻更新 status/ctl 的最近可用电视
    _remember_tv({"ip": ip, "port": port, "name": name, "ver": ver, "source": "announce"})
    # 公网实例自己收到报到：立刻让本机 registry 缓存失效，presence 不必等 60 秒
    with _TV_PUBLIC_LOCK:
        _TV_PUBLIC_CACHE["at"] = 0.0
    log_line("[cast] 电视报到 %s（%s / %s）" % (key, name or "?", ver or "?"))
    return JSONResponse({"ok": True,
                         "registered": {"ip": ip, "port": port, "name": name, "ver": ver},
                         "registry": _TV_REGISTRY_URL, "ttl_sec": int(_TV_TTL)})


@app.get("/api/tv/registry")
async def tv_registry():
    """电视注册表：公网实例返回本地注册表；其它实例回源 OCS 公网并落盘缓存。"""
    _ensure_tv_registry_loaded()
    tvs = _fetch_public_tv_registry()
    if not tvs:
        tvs = _tv_registry_snapshot()
    return JSONResponse({"ok": True, "tvs": tvs, "count": len(tvs),
                         "ttl_sec": int(_TV_TTL), "server": url_head})


# ============================================================================
# 服务端地址注册表（唯一来源：OCS 公网 /api/servers）
# 每个实例启动时 + 每 5 分钟上报 {name, lan_base, public_base, version, at}；
# 读取别人的内网地址也只走公网，缓存 60 秒；失败就等下一轮，不扫网段、不读固定 IP。
# ============================================================================
_SERVER_REGISTRY_URL = _TV_PUBLIC_BASE + "/api/servers"
_SERVER_ANNOUNCE_URL = _TV_PUBLIC_BASE + "/api/servers/announce"
_SERVER_VERSION = os.environ.get("OCS_SERVER_VERSION") or "1.0"
_SERVER_TTL = 900.0
_SERVER_CACHE_TTL = 60.0
_SERVER_ANNOUNCE_INTERVAL = 300.0
_SERVER_ANNOUNCE_POLL = 10.0
_SERVER_CACHE = {"at": 0.0, "servers": [], "error": None}
_SERVER_CACHE_LOCK = threading.Lock()
_SERVER_CACHE_LAST = {"key": None}
_SERVER_SELF = {"name": "", "lan_base": "", "public_base": "", "version": _SERVER_VERSION, "at": ""}
_SERVER_ANNOUNCE_STARTED = {"done": False}
_SERVER_REGISTRY: Dict[str, dict] = {}
_SERVER_REGISTRY_LOCK = threading.Lock()


def _server_name() -> str:
    return (os.environ.get("OCS_SERVER_NAME") or os.environ.get("SITE_NAME") or "ocs").strip()[:64]


def _server_public_base() -> str:
    return (os.environ.get("OCS_PUBLIC_BASE") or url_head).rstrip("/")


def _read_lan_base() -> str:
    """读宿主机任务每分钟写入的 lan_base.txt（19082/19086）。

    host-network 容器（202）没有这个文件时，用 UDP connect 让内核选出口网卡，
    取本机地址；仍然不扫描。bridge 容器取到 172.x 时返回空，等宿主机任务写文件。
    """
    candidates = [
        os.path.join(os.getcwd(), "lan_base.txt"),
        "/data/lan_base.txt",
        # 19082：项目根 lan_base.txt（src/obs 上两级）
        os.path.join(os.path.dirname(__file__), "..", "..", "lan_base.txt"),
        # 19086：obs_ref/src/obs 上三级才是 wrapper 根，lan_base.txt 在 wrapper 根
        os.path.join(os.path.dirname(__file__), "..", "..", "..", "lan_base.txt"),
    ]
    for path in candidates:
        try:
            if os.path.isfile(path):
                base = open(path, encoding="utf-8").read().strip()
                if base.startswith("http://") or base.startswith("https://"):
                    return base.rstrip("/")
        except OSError:
            pass
    env = (os.environ.get("OCS_LAN_BASE") or "").strip()
    if env.startswith("http://") or env.startswith("https://"):
        return env.rstrip("/")
    try:
        import socket as _socket
        sock = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
        try:
            # UDP connect 不发包，只让内核按默认路由选一个本机地址
            sock.connect(("223.5.5.5", 53))
            ip = sock.getsockname()[0]
        finally:
            sock.close()
        if ip and not ip.startswith(("127.", "169.254.", "172.", "192.168.65.")):
            return "http://%s:%d" % (ip, PORT)
    except Exception:
        pass
    return ""


# ── 投屏 source_base 推导 ──────────────────────────────────────────────────
# source_base 是电视拉 /obs/<file> 的根地址：投屏手机/上游服务所在的那台 OCS/ODS。
# 只接受 http(s)、只接受本机或配置/registry 内地址，避免被当成任意 SSRF 跳板。
_CAST_BASE_ENV_KEYS = ("OCS_LOCAL_BASE", "OCS_PUBLIC_BASE", "OCS_FALLBACK_BASE",
                       "OCS_TV_PUBLIC_BASE", "URL_HEAD")
_CAST_CURRENT_LOGGED = {"seq": None}


def _cast_known_hosts() -> set:
    """配置里出现过的域名/主机 + 家族实例注册表：显式 source_base 只额外放行这些。"""
    hosts = set()
    for key in _CAST_BASE_ENV_KEYS:
        raw = os.environ.get(key) or (url_head if key == "URL_HEAD" else "")
        try:
            host = (urllib_parse.urlsplit(raw).hostname or "").lower().rstrip(".")
        except Exception:
            host = ""
        if host:
            hosts.add(host)
    # 家族实例（每台启动/每 5 分钟上报）：允许投屏源指向别的实例。
    # 典型场景：18118（bridge）探不到电视，把 cast 转发给 OCS，源是 obs.dimond.top；
    # OCS 只认配置里出现过的域名，必须把注册表里的 public_base/lan_base 也算进来。
    try:
        regs = (_server_registry_snapshot() if _is_public_registry_self()
                else _fetch_public_servers())
    except Exception:
        regs = []
    for rec in regs:
        for key in ("public_base", "lan_base"):
            raw = str(rec.get(key) or "")
            try:
                host = (urllib_parse.urlsplit(raw).hostname or "").lower().rstrip(".")
            except Exception:
                host = ""
            if host:
                hosts.add(host)
    return hosts


def _cast_host_allowed(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    if not host:
        return False
    if host in _cast_known_hosts() or host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # 非 IP 只放行内网域名；公网域名必须显式出现在配置里
        return host.endswith(".local") or host.endswith(".lan")
    return ip.is_private or ip.is_loopback or ip.is_link_local


def _cast_normalize_base(raw) -> str:
    """把 source_base 收成 scheme://host[:port]；非法/非本机地址返回空串。"""
    if not isinstance(raw, str):
        return ""
    raw = raw.strip()
    if not raw or len(raw) > 200 or any(ch in raw for ch in "\r\n\t "):
        return ""
    try:
        parts = urllib_parse.urlsplit(raw)
        host = (parts.hostname or "").lower().rstrip(".")
        port = parts.port
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https") or not host:
        return ""
    if parts.username or parts.password or parts.query or parts.fragment:
        return ""
    if parts.path not in ("", "/"):
        return ""
    if port is not None and not 0 < port < 65536:
        return ""
    if not _cast_host_allowed(host):
        return ""
    # 80/443 是默认端口，去掉后 202 才能稳定是 http://192.168.0.202
    if (parts.scheme == "http" and port == 80) or (parts.scheme == "https" and port == 443):
        port = None
    netloc = ("[%s]" % host) if ":" in host else host
    if port:
        netloc = "%s:%d" % (netloc, port)
    return "%s://%s" % (parts.scheme, netloc)


def _cast_origin_usable(base: str) -> bool:
    """请求 Host 是 127/容器地址时不能给电视用，继续回退 lan_base。"""
    try:
        host = (urllib_parse.urlsplit(base).hostname or "").lower()
        ip = ipaddress.ip_address(host)
    except ValueError:
        return bool(host) and host != "localhost"
    if ip.is_loopback or ip.is_unspecified or ip.is_link_local:
        return False
    # Docker 默认 bridge：电视不可能通过它访问服务
    return not (ip.is_private and str(ip).startswith("172.17."))


def _cast_source_base(request: Request, body) -> str:
    """显式 body.source_base 优先；否则 request origin → 本机 LAN → url_head。"""
    raw_source = body.get("source_base") if isinstance(body, dict) else ""
    explicit = raw_source.strip() if isinstance(raw_source, str) else ""
    if explicit:
        base = _cast_normalize_base(explicit)
        if base:
            log_line("[cast] source_base=%s（body 显式）" % base)
            return base
        log_line("[cast] 忽略非法 source_base=%s" % explicit[:160])
    origin = _cast_normalize_base(_request_origin(request))
    lan = _cast_normalize_base(_read_lan_base())
    local = _cast_normalize_base(os.environ.get("OCS_LOCAL_BASE"))
    # 本机配置的规范地址优先于请求 origin（202 固定为 http://192.168.0.202，
    # 不因从 127.0.0.1 / :8082 进来而变）；但只在本机 IP 没漂移时采用。
    if local:
        local_host = (urllib_parse.urlsplit(local).hostname or "").lower()
        origin_host = (urllib_parse.urlsplit(origin).hostname or "").lower() if origin else ""
        lan_host = (urllib_parse.urlsplit(lan).hostname or "").lower() if lan else ""
        if local_host and (not lan or local_host == lan_host or local_host == origin_host):
            log_line("[cast] source_base=%s（OCS_LOCAL_BASE）" % local)
            return local
    for label, base in (("request origin", origin), ("lan_base", lan),
                        ("url_head", _cast_normalize_base(url_head))):
        if not base:
            continue
        if label == "request origin" and not _cast_origin_usable(base):
            continue
        log_line("[cast] source_base=%s（%s）" % (base, label))
        return base
    log_line("[cast] source_base 推导失败（无可用本机/registry 地址）")
    return ""


def _server_identity() -> dict:
    return {
        "name": _server_name(),
        "lan_base": _read_lan_base(),
        "public_base": _server_public_base(),
        "version": _SERVER_VERSION,
    }


def _fetch_public_servers(force: bool = False) -> list:
    """读 OCS 公网服务注册表，缓存 60 秒；失败缓存空列表，等下一轮。"""
    now = time.time()
    with _SERVER_CACHE_LOCK:
        if not force and now - _SERVER_CACHE["at"] < _SERVER_CACHE_TTL:
            return [dict(s) for s in _SERVER_CACHE["servers"]]
        servers, error = [], None
        try:
            req = urllib_request.Request(_SERVER_REGISTRY_URL, headers={
                "Accept": "application/json", "User-Agent": "ocs-server-registry/1.0"})
            with urllib_request.urlopen(req, timeout=4.0) as resp:
                data = json.loads(resp.read().decode("utf-8") or "{}")
            if not isinstance(data, dict):
                raise ValueError("bad servers payload")
            for rec in (data.get("servers") or []):
                if not isinstance(rec, dict):
                    continue
                name = str(rec.get("name") or "").strip()[:64]
                if not name:
                    continue
                servers.append({
                    "name": name,
                    "lan_base": str(rec.get("lan_base") or "").strip()[:200],
                    "public_base": str(rec.get("public_base") or "").strip()[:200],
                    "version": str(rec.get("version") or "")[:32],
                    "last_seen": rec.get("last_seen"),
                    "age_sec": rec.get("age_sec"),
                })
        except Exception as exc:
            error = str(exc)
        _SERVER_CACHE.update({"at": time.time(), "servers": servers, "error": error})
        key = ("err:" + error) if error else "ok:" + ",".join(
            "%s=%s" % (s["name"], s["lan_base"]) for s in servers)
        if key != _SERVER_CACHE_LAST["key"]:
            _SERVER_CACHE_LAST["key"] = key
            if error:
                log_line("[servers] 公网服务注册表查询失败（%s）：%s；等下一轮" % (_SERVER_REGISTRY_URL, error))
            else:
                log_line("[servers] 公网服务注册表：%s" % ", ".join(
                    "%s=%s" % (s["name"], s["lan_base"] or "-") for s in servers))
        return [dict(s) for s in servers]


def _announce_server_once() -> bool:
    payload = _server_identity()
    payload["at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    data = json.dumps(payload).encode("utf-8")
    req = urllib_request.Request(_SERVER_ANNOUNCE_URL, data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib_request.urlopen(req, timeout=5.0) as resp:
            if not (200 <= resp.status < 300):
                raise ValueError("HTTP %s" % resp.status)
    except Exception as exc:
        log_line("[servers] 公网服务注册上报失败（等 5 分钟重试）：%s" % exc)
        return False
    _SERVER_SELF.update(payload)
    log_line("[servers] 已上报 %s lan=%s public=%s" % (
        payload["name"], payload["lan_base"] or "-", payload["public_base"]))
    return True


def _start_server_announcer() -> None:
    """启动后台线程：立即上报一次，之后每 5 分钟一次；lan_base 一变立即补报。

    只轮询宿主机写的 lan_base.txt，不扫网段；失败 60 秒后重试。
    """
    if _SERVER_ANNOUNCE_STARTED["done"]:
        return
    _SERVER_ANNOUNCE_STARTED["done"] = True

    def _loop():
        last_lan = None
        last_ok_at = 0.0
        retry_at = 0.0
        while True:
            try:
                now = time.time()
                lan = _read_lan_base()
                if now >= retry_at and (lan != last_lan or now - last_ok_at >= _SERVER_ANNOUNCE_INTERVAL):
                    if _announce_server_once():
                        last_lan = lan
                        last_ok_at = time.time()
                        retry_at = 0.0
                    else:
                        retry_at = time.time() + 60.0
            except Exception as exc:
                log_line("[servers] 上报线程异常：%s" % exc)
                retry_at = time.time() + 60.0
            time.sleep(_SERVER_ANNOUNCE_POLL)

    threading.Thread(target=_loop, name="server-registry-announce", daemon=True).start()


def _prune_server_registry(now=None) -> None:
    now = now or time.time()
    with _SERVER_REGISTRY_LOCK:
        for key, rec in list(_SERVER_REGISTRY.items()):
            if now - (rec.get("last_seen") or 0) > _SERVER_TTL:
                _SERVER_REGISTRY.pop(key, None)


def _server_registry_snapshot() -> list:
    now = time.time()
    _prune_server_registry(now)
    out = []
    with _SERVER_REGISTRY_LOCK:
        for rec in list(_SERVER_REGISTRY.values()):
            seen_at = rec.get("last_seen") or 0
            out.append({
                "name": rec.get("name") or "",
                "lan_base": rec.get("lan_base") or "",
                "public_base": rec.get("public_base") or "",
                "version": rec.get("version") or "",
                "at": rec.get("at") or "",
                "last_seen": datetime.fromtimestamp(seen_at).isoformat(timespec="seconds"),
                "last_seen_ts": round(seen_at, 3),
                "age_sec": int(max(0.0, now - seen_at)),
            })
    out.sort(key=lambda r: r["name"])
    return out


@app.post("/api/servers/announce")
async def server_announce(request: Request):
    """服务端上报自己的内网/公网地址：{name, lan_base, public_base, version, at}。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    name = str(body.get("name") or "").strip()[:64]
    if not name:
        return JSONResponse({"ok": False, "error": "bad name"}, status_code=400)
    lan_base = str(body.get("lan_base") or "").strip()[:200]
    public_base = str(body.get("public_base") or "").strip()[:200]
    version = str(body.get("version") or "")[:32]
    at = str(body.get("at") or "")[:64]
    now = time.time()
    with _SERVER_REGISTRY_LOCK:
        _SERVER_REGISTRY[name] = {"name": name, "lan_base": lan_base, "public_base": public_base,
                                  "version": version, "at": at, "last_seen": now}
        for k, rec in list(_SERVER_REGISTRY.items()):
            if now - (rec.get("last_seen") or 0) > _SERVER_TTL:
                _SERVER_REGISTRY.pop(k, None)
    with _SERVER_CACHE_LOCK:
        _SERVER_CACHE["at"] = 0.0
    log_line("[servers] 报到 %s lan=%s public=%s" % (name, lan_base or "-", public_base or "-"))
    return JSONResponse({"ok": True,
                         "registered": {"name": name, "lan_base": lan_base,
                                        "public_base": public_base, "version": version},
                         "ttl_sec": int(_SERVER_TTL)})


@app.get("/api/servers")
async def servers_list():
    """服务端地址注册表：公网实例读本地；其它实例回源 OCS 公网，失败退回本机缓存。"""
    if _is_public_registry_self():
        servers = _server_registry_snapshot()
    else:
        servers = _fetch_public_servers()
        if not servers:
            servers = _server_registry_snapshot()
    return JSONResponse({"ok": True, "servers": servers, "count": len(servers),
                         "ttl_sec": int(_SERVER_TTL), "server": url_head})


@app.get("/api/tv/presence")
async def tv_presence():
    """电视的探测结果 + 公网注册表 + 候选地址（调试用）。"""
    fresh_tv, last_tv, _ = _tv_cache_view()
    tv = fresh_tv or last_tv
    _kick_tv_probe()
    public = _fetch_public_tv_registry()
    if not tv and public:
        rec = public[0]
        tv = {"ip": rec.get("ip"), "port": rec.get("port") or _TV_PORT_DEFAULT,
              "name": rec.get("name") or "", "ver": rec.get("ver") or "",
              "source": "public_registry"}
    return JSONResponse({"tv": tv, "candidates": _tv_candidates(),
                         "registry": _tv_registry_snapshot(), "public_registry": public,
                         "registry_url": _TV_REGISTRY_URL, "server": url_head})


@app.post("/api/cast/ack")
async def cast_ack(request: Request):
    """电视端回执：播放器拿到第一帧（onPrepared）后调用，告诉服务端「真的放起来了」。

    只认当前 seq/epoch：迟到的旧 ack 不标记新投屏；当前 seq 的 ack 同时视为切换 ready，
    触发一次最后 seek 补发（见 _cast_switch_flush）。"""
    global _CAST_ACK
    try:
        body = await request.json()
    except Exception:
        body = {}
    seq = 0
    epoch = ""
    if isinstance(body, dict):
        try:
            seq = int(body.get("seq") or 0)
        except (TypeError, ValueError):
            seq = 0
        epoch = str(body.get("epoch") or "").strip()
    if epoch and epoch != _CAST_EPOCH:
        # 跨实例 ack（电视把回执发给 source_base 实例）或旧实例残留：不据此改状态，
        # 但仍按 seq 校验后转发/记账，避免把正在播的新 cast 卡在「等待电视」。
        log_line("[cast] ack epoch 不匹配 tv_epoch=%s current=%s（按 seq 校验）"
                 % (epoch[:16], _CAST_EPOCH))
    with _CAST_LOCK:
        # ACK_RESET_ON_CAST: ignore late acks from an older cast.
        if seq == _CAST_STATE["seq"] and seq > _CAST_ACK:
            _CAST_ACK = seq
        acked = _CAST_ACK
        current = int(_CAST_STATE.get("seq") or 0)
    fwd = globals().get("_forward_ocs")
    if fwd is not None and seq > 0 and _server_name() != "ocs":
        remote = await asyncio.to_thread(fwd, "/api/cast/ack", {"seq": seq})
        if isinstance(remote, dict):
            try:
                acked = max(acked, int(remote.get("acked") or 0))
            except (TypeError, ValueError):
                pass
    if seq == current and seq > 0:
        asyncio.create_task(_cast_switch_flush(seq))
    return JSONResponse({"ok": True, "acked": acked, "seq": current,
                         "epoch": _CAST_EPOCH})


@app.post("/api/cast")
async def cast_play(request: Request):
    """手机端投屏（含快速切换事务）。

    body {"file": "...", "epoch": "...", "seq": N, "source_base": "..."}
      - epoch/seq 是客户端上次看到的服务端状态：过期就拒绝，绝不改坏当前状态；
      - 切换前先 stop 旧视频，再下发新 file + source_base + 新 seq；
      - 切换期间 ctl 暂停，只记最后目标；电视 ack（ready）后补一次最后 seek。
    file 为空表示停止投屏。"""
    global _CAST_ACK
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    name = (body.get("file") or "").strip()
    if "_cast_source_base" in globals():
        source_base = _cast_source_base(request, body)
    else:
        source_base = (body.get("source_base") or "").strip() or None
    req_epoch = str(body.get("epoch") or "").strip()
    try:
        req_seq = int(body.get("seq") or 0)
    except (TypeError, ValueError):
        req_seq = 0
    if req_epoch and req_epoch != _CAST_EPOCH:
        log_line("[cast] 拒绝过期 epoch=%s current=%s" % (req_epoch, _CAST_EPOCH))
        return JSONResponse({"ok": False, "error": "stale_epoch",
                             "epoch": _CAST_EPOCH,
                             "seq": int(_CAST_STATE.get("seq") or 0)},
                            status_code=409)
    with _CAST_LOCK:
        prev_file = _CAST_STATE.get("file")
        cur_seq = int(_CAST_STATE.get("seq") or 0)
        cur_file = _CAST_STATE.get("file")
        cur_base = _CAST_STATE.get("source_base")
        dedupe = bool(name and req_seq and req_seq == cur_seq and name == cur_file
                      and (source_base or None) == (cur_base or None))
        snap = dict(_CAST_STATE) if dedupe else None
    if snap is not None:
        snap["acked"] = _CAST_ACK
        snap["deduped"] = True
        snap["switching"] = False
        log_line("[cast] 重复 cast 已存在 seq=%s file=%s（不改状态）" % (cur_seq, name))
        return JSONResponse(snap)
    # 切换前先停旧视频（同一个文件重复投不做 stop，保持当前播放）
    tv = await asyncio.to_thread(_discover_tv, True)
    if name and prev_file and prev_file != name:
        stopped = await asyncio.to_thread(_cast_stop_tv, tv) if tv else False
        log_line("[cast] 切换前停止旧视频 prev=%s tv=%s stopped=%s"
                 % (prev_file, tv.get("ip") if tv else None, stopped))
    with _CAST_LOCK:
        _CAST_STATE["seq"] += 1
        # ACK_RESET_ON_CAST: never reuse a previous cast's ack for a new seq.
        _CAST_ACK = 0
        _CAST_STATE["file"] = name or None
        _CAST_STATE["at"] = time.time()
        _CAST_STATE["source_base"] = source_base
        if "_CAST_LAST_CTL" in globals():
            _CAST_LAST_CTL.update({"pos": -1.0, "paused": None, "rate": -1.0})
        state = dict(_CAST_STATE)
        state["acked"] = 0
    state["epoch"] = _CAST_EPOCH
    if name:
        _cast_switch_begin(state["seq"])
    else:
        _cast_switch_abort()
    cast_event = {"type": "cast", "seq": state["seq"], "file": state["file"] or "",
                  "source_base": source_base, "epoch": _CAST_EPOCH}
    if "_cast_broadcast" in globals():
        _cast_broadcast(cast_event)
    pushed = False
    reverse_ws = False
    play_base = None
    if tv and name:
        play_base = source_base or _tv_play_base(tv)
        log_line("[cast] play base=%s tv=%s file=%s" % (play_base, tv.get("ip"), name))
        # TV 主动 WS 没连上时，先由服务端反向 WS 发控制；不要用 HTTP /play 冒充。
        if "_reverse_ws_send" in globals() and not globals().get("_TV_WS"):
            reverse_ws = await asyncio.to_thread(
                _reverse_ws_send, tv,
                {"type": "cast", "seq": state["seq"], "file": name,
                 "source_base": play_base, "epoch": _CAST_EPOCH,
                 "pos": 0, "paused": False, "rate": 1},
                True)
        if not reverse_ws:
            pushed = await asyncio.to_thread(_push_play, tv, name, state["seq"], play_base)
    elif tv:
        # 空 file 是停止投屏：必须把 stop 推到电视，不能只改服务端状态。
        if "_reverse_ws_send" in globals() and not globals().get("_TV_WS"):
            reverse_ws = await asyncio.to_thread(
                _reverse_ws_send, tv,
                {"type": "stop", "seq": state["seq"], "file": "",
                 "source_base": source_base, "epoch": _CAST_EPOCH},
                False)
        if not reverse_ws:
            pushed = await asyncio.to_thread(_cast_stop_tv, tv)
        retry = globals().get("_stop_retry")
        if pushed and prev_file and retry is not None:
            threading.Thread(target=retry, args=(tv, state["seq"], prev_file),
                             name="cast-stop-retry", daemon=True).start()
    state["pushed"] = pushed
    state["reverse_ws"] = reverse_ws
    if not pushed and not reverse_ws and "_forward_ocs" in globals() and _server_name() != "ocs":
        # 本实例没有可直推的电视：交给 OCS 公网实例，本地事务结束（旧行为保留）
        remote = await asyncio.to_thread(_forward_ocs, "/api/cast",
                                         {"file": name, "source_base": source_base})
        if isinstance(remote, dict) and remote.get("seq") is not None:
            remote["forwarded_to_ocs"] = True
            remote["local_seq"] = int(state["seq"])
            remote["local_epoch"] = _CAST_EPOCH
            _cast_switch_abort()
            log_line("[cast] 已转发 OCS：%s" % (name or "停止"))
            return JSONResponse(remote)
    remember = globals().get("_remember_tv")
    if (pushed or reverse_ws) and remember is not None:
        remember(tv)
    state["tv_ip"] = tv["ip"] if tv else None
    state["base"] = play_base
    state["source_base"] = source_base
    state["switching"] = bool(name)
    log_line("[cast] " + ("停止" if not name else name)
             + (" → 推送 %s" % tv["ip"] if pushed else "")
             + (" switching=1" if name else " switching=0"))
    return JSONResponse(state)


@app.post("/api/cast/ctl")
async def cast_ctl(request: Request):
    """手机端同步：{"pos": 秒, "paused": bool, "rate": 倍速, "seq": N, "epoch": "..."}。

    只认当前 seq/epoch：旧请求直接丢弃，不覆盖新状态。
    切换中只记最后目标 pos（不回放中间态），电视 ack 后由 _cast_switch_flush 补一次 seek。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    try:
        pos = float(body.get("pos") or 0)
    except (TypeError, ValueError):
        pos = 0.0
    try:
        rate = float(body.get("rate") or 0)
    except (TypeError, ValueError):
        rate = 0.0
    paused = bool(body.get("paused"))
    req_epoch = str(body.get("epoch") or "").strip()
    try:
        req_seq = int(body.get("seq") or 0)
    except (TypeError, ValueError):
        req_seq = 0
    with _CAST_LOCK:
        cur_epoch = _CAST_EPOCH
        cur_seq = int(_CAST_STATE.get("seq") or 0)
    if req_epoch and req_epoch != cur_epoch:
        return JSONResponse({"ok": False, "stale": True, "reason": "epoch",
                             "epoch": cur_epoch, "seq": cur_seq}, status_code=409)
    if req_seq and req_seq != cur_seq:
        return JSONResponse({"ok": False, "stale": True, "reason": "seq",
                             "seq": cur_seq, "epoch": cur_epoch}, status_code=409)
    if _cast_switch_active():
        _cast_switch_queue(pos, paused, rate)
        with _CAST_LOCK:
            _CAST_STATE["pos"] = pos
            _CAST_STATE["paused"] = paused
            _CAST_STATE["rate"] = rate
        log_line("[cast] 切换中暂存 ctl seq=%s pos=%.2f paused=%s" % (cur_seq, pos, paused))
        return JSONResponse({"ok": True, "queued": True, "switching": True,
                             "seq": cur_seq, "epoch": cur_epoch})
    with _CAST_LOCK:
        last = dict(_CAST_LAST_CTL) if "_CAST_LAST_CTL" in globals() else {}
        duplicate = (last.get("paused") == paused
                     and abs(rate - float(last.get("rate") if last.get("rate") is not None else -1)) < 0.05
                     and abs(pos - float(last.get("pos") if last.get("pos") is not None else -1)) < 0.75)
        _CAST_STATE["pos"] = pos
        _CAST_STATE["paused"] = paused
        _CAST_STATE["rate"] = rate
        if not duplicate and "_CAST_LAST_CTL" in globals():
            _CAST_LAST_CTL.update({"pos": pos, "paused": paused, "rate": rate})
    if duplicate:
        return JSONResponse({"ok": True, "skipped": True, "reason": "unchanged",
                             "seq": cur_seq, "epoch": cur_epoch})
    if "_cast_broadcast" in globals():
        _cast_broadcast({"type": "ctl", "pos": pos, "paused": paused, "rate": rate,
                         "seq": cur_seq, "epoch": cur_epoch})
    tv = _cast_current_tv()
    kick = globals().get("_kick_tv_probe")
    if kick is not None:
        try:
            kick()
        except Exception:
            pass
    if not tv and "_forward_ocs" in globals() and _server_name() != "ocs":
        remote = await asyncio.to_thread(_forward_ocs, "/api/cast/ctl",
                                         {"pos": pos, "paused": paused, "rate": rate})
        if isinstance(remote, dict):
            remote["forwarded_to_ocs"] = True
            return JSONResponse(remote)
    if not tv:
        return JSONResponse({"ok": False, "error": "no tv", "seq": cur_seq,
                             "epoch": cur_epoch}, status_code=503)
    ok = False
    if "_reverse_ws_send" in globals() and not globals().get("_TV_WS"):
        ok = await asyncio.to_thread(
            _reverse_ws_send, tv,
            {"type": "ctl", "pos": pos, "paused": paused, "rate": rate,
             "epoch": _CAST_EPOCH}, False)
    else:
        ok = await asyncio.to_thread(_push_ctl, tv, pos, paused, rate)
    return JSONResponse({"ok": ok, "tv_ip": tv["ip"], "seq": cur_seq,
                         "epoch": cur_epoch})


# ===========================================================================
# DLNA / UPnP 投屏接收端（手机「投屏」→ OCS → 电视）
# ---------------------------------------------------------------------------
# 实现在 tools/dlna/receiver.py（手机发现设备、发 SOAP，接收端再回调本进程的
# /api/cast，由电视上的 ocs-tv 播放）。两种跑法共用同一份状态：
#   1) 进程内：环境变量 DLNA_RECEIVER=1 时随 lifespan 起线程（容器要 --network host
#      或把 9197 映射出去，组播才出得去）；
#   2) 独立进程：宿主机跑 tools/dlna/receiver.py --report，通过 /api/dlna/report
#      把状态回填到这里（docker bridge 收不到组播，这是实际可用的跑法）。
# /api/cast 的契约不变，这里只读它。
_DLNA_LOCK = threading.Lock()
_DLNA_RENDERER = None            # 进程内接收端对象（DLNA_RECEIVER=1 且启动成功）
_DLNA_EXTERNAL: Dict[str, dict] = {}   # 独立进程上报的状态
_DLNA_EXTERNAL_AT = 0.0          # 上一次上报的时间戳
_DLNA_EXTERNAL_TTL = 45.0        # 超过这么久没上报就当接收端没在跑
DLNA_RECEIVER_ENABLED = os.environ.get("DLNA_RECEIVER", "").strip().lower() in ("1", "true", "yes", "on")
DLNA_NAME = os.environ.get("DLNA_NAME", "OCS 投屏")
DLNA_DIR = os.environ.get("DLNA_DIR") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "tools", "dlna")


def _env_int(name: str, default: int) -> int:
    """读整数环境变量：写错了用默认值并记一笔，不因为配置手误把整个服务带崩。"""
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        log_line("[dlna] 环境变量 %s=%r 不是整数，改用默认值 %d" % (name, raw, default))
        return default


DLNA_PORT = _env_int("DLNA_PORT", 9197)


def _load_dlna_module():
    """按文件路径加载 tools/dlna/receiver.py，避免往 sys.path 里塞项目目录。"""
    import importlib.util
    path = os.path.join(DLNA_DIR, "receiver.py")
    if not os.path.exists(path):
        raise RuntimeError("找不到 DLNA 接收端实现: %s" % path)
    spec = importlib.util.spec_from_file_location("ocs_dlna_receiver", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("无法加载 DLNA 接收端: %s" % path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _start_dlna_receiver():
    """进程内启动接收端（幂等）。失败让调用方决定是否只记日志。"""
    global _DLNA_RENDERER
    with _DLNA_LOCK:
        if _DLNA_RENDERER is not None:
            return _DLNA_RENDERER
    module = _load_dlna_module()
    ifaces = [ip.strip() for ip in os.environ.get("DLNA_IFACES", "").split(",") if ip.strip()]
    extra_hosts = [h.strip() for h in os.environ.get("DLNA_OCS_HOSTS", "").split(",") if h.strip()]
    renderer = module.Renderer(
        ocs_base=os.environ.get("DLNA_OCS_BASE", "http://127.0.0.1:%d" % PORT),
        name=DLNA_NAME,
        http_port=DLNA_PORT,
        http_host=os.environ.get("DLNA_BIND", "0.0.0.0"),
        ifaces=ifaces,
        ssdp_port=_env_int("DLNA_SSDP_PORT", 1900),
        log_path=os.environ.get("DLNA_LOG"),
        extra_hosts=extra_hosts,
    )
    renderer.start()
    with _DLNA_LOCK:
        _DLNA_RENDERER = renderer
    return renderer


def _stop_dlna_receiver():
    global _DLNA_RENDERER
    with _DLNA_LOCK:
        renderer, _DLNA_RENDERER = _DLNA_RENDERER, None
    if renderer is not None:
        try:
            renderer.stop()
        except Exception as exc:
            log_line("[dlna] 停止接收端失败：%s" % exc)


def _dlna_status_payload() -> dict:
    """GET /api/dlna/status 的内容：进程内优先，其次看独立进程的心跳。"""
    with _DLNA_LOCK:
        renderer = _DLNA_RENDERER
        external = dict(_DLNA_EXTERNAL)
        external_at = _DLNA_EXTERNAL_AT
    empty = {"running": False, "mode": "off", "name": DLNA_NAME, "port": DLNA_PORT,
             "last_uri": None, "last_cast_at": None, "last_cast_ts": None,
             "transport_state": None, "current_file": None, "ifaces": [],
             "age": None, "enabled": DLNA_RECEIVER_ENABLED}
    if renderer is not None and renderer.alive:
        snap = renderer.snapshot()
        return {"running": True, "mode": "inproc", "name": snap.get("name"),
                "port": snap.get("port"), "last_uri": snap.get("last_uri"),
                "last_cast_at": snap.get("last_cast_at"), "last_cast_ts": snap.get("last_cast_ts"),
                "transport_state": snap.get("transport_state"),
                "current_file": snap.get("current_file"), "ifaces": snap.get("ifaces"),
                "ssdp_ok": snap.get("ssdp_ok"), "ocs": snap.get("ocs"),
                "age": 0.0, "enabled": True}
    if external and (time.time() - external_at) <= _DLNA_EXTERNAL_TTL:
        payload = dict(empty)
        payload.update(external)
        payload.update({"running": True, "mode": "external",
                        "age": round(time.time() - external_at, 1), "enabled": True})
        return payload
    return empty


@app.get("/api/dlna/status")
async def dlna_status():
    """DLNA 接收端状态：网页/手机看「设备在不在、上一次收到什么 URI、什么时候投的」。

    running 为 true 有两种来源：进程内接收端（DLNA_RECEIVER=1），或宿主机上独立跑的
    receiver.py 每 10 秒往 /api/dlna/report 打的心跳（45 秒没心跳算掉线）。"""
    return JSONResponse(_dlna_status_payload())


@app.post("/api/dlna/report")
async def dlna_report(request: Request):
    """独立进程的 DLNA 接收端上报状态（心跳 + 每次投屏后立刻上报一次）。

    body 里只取白名单字段，避免把任意 JSON 塞进状态接口。"""
    global _DLNA_EXTERNAL, _DLNA_EXTERNAL_AT
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    report = {}
    for key in ("name", "last_uri", "last_cast_at", "transport_state", "current_file",
                "ocs", "started_at"):
        value = body.get(key)
        report[key] = str(value)[:512] if value is not None else None
    for key in ("port",):
        try:
            report[key] = int(body.get(key) or 0)
        except (TypeError, ValueError):
            report[key] = 0
    for key in ("position", "volume"):
        try:
            report[key] = float(body.get(key) or 0)
        except (TypeError, ValueError):
            report[key] = 0.0
    for key in ("last_cast_ts",):
        try:
            report[key] = float(body[key]) if body.get(key) is not None else None
        except (TypeError, ValueError):
            report[key] = None
    report["muted"] = bool(body.get("muted"))
    ifaces = body.get("ifaces")
    report["ifaces"] = [str(ip)[:64] for ip in ifaces][:8] if isinstance(ifaces, list) else []
    with _DLNA_LOCK:
        _DLNA_EXTERNAL = report
        _DLNA_EXTERNAL_AT = time.time()
    return JSONResponse({"ok": True})


# ============================================================================
# 视频索引重建 / HLS 全量扫描
# ============================================================================

@app.post("/api/cast/wireless-display")
async def cast_wireless_display():
    """手机端「无线显示」：让电视打开自带的 Miracast 接收界面。

    能做的到此为止——Miracast 走 Wi-Fi Direct（P2P），不是 IP 连接：手机和电视
    必须在同一房间直连，跨网段不可能；AOSP 也没有 sink（接收端）API，真正的
    连接只能由两端的系统完成。这里只是替用户按一下电视上的那个入口。"""
    tv = await asyncio.to_thread(_discover_tv, True)
    if not tv:
        return JSONResponse({"ok": False, "error": "no tv"}, status_code=503)
    result = await asyncio.to_thread(_push_open_wireless_display, tv)
    result["tv_ip"] = tv["ip"]
    result["tv_ver"] = tv.get("ver")
    log_line("[cast] 无线显示 → %s：%s" % (tv["ip"], "已打开" if result.get("ok") else result.get("error")))
    return JSONResponse(result)


@app.post("/api/videos-index/rebuild")
async def videos_index_rebuild():
    """立刻重建视频索引（上传完一批文件后想马上看到列表可以调一下）。"""
    data = await asyncio.to_thread(build_video_index)
    return JSONResponse({"ok": True, "generated_at": data.get("generated_at_text"),
                         "count": data.get("count", 0)})

@app.post("/hls/generate-all")
async def hls_generate_all(dry_run: bool = Query(False)):
    """触发一次全量扫描：为所有缺（或过期）HLS 的视频生成分片。
    - 默认：后台串行生成，立即返回待处理队列（与旧版 obs-video-app 行为一致）。
    - ?dry_run=true：只返回待处理队列、不启动生成（便于运维先确认影响范围）。
    注意：本路由必须在 /hls/{filename}/{path} 之前声明。"""
    pending = await asyncio.to_thread(_list_missing_hls)
    total = await asyncio.to_thread(_count_videos)
    slow_count = len(hls_slow_timeout_snapshot())
    _HLS_LAST_STATUS.update({"pending": len(pending), "total": total,
                             "updated_at": datetime.now(timezone.utc).isoformat()})
    if not pending:
        log_line(f"HLS 扫描[manual]：无待处理视频（共 {total} 个视频，slow_timeout {slow_count}）")
        return JSONResponse({"total": total, "pending": 0, "queue": [],
                             "done": [], "failed": [], "slow_timeout_count": slow_count,
                             "started": False})
    if dry_run:
        log_line(f"HLS 扫描[manual][dry-run]：{len(pending)} 个视频待生成（未启动）")
        return JSONResponse({"total": total, "pending": len(pending),
                             "queue": pending, "slow_timeout_count": slow_count, "started": False})
    # R32「一键全开」：手动全量扫描同时把总开关落到开启状态
    set_hls_cron_enabled(True)
    asyncio.create_task(sweep_missing_hls(trigger="manual"))
    log_line(f"HLS 扫描[manual]：已排队 {len(pending)} 个视频（串行 1 路 ffmpeg）")
    return JSONResponse({"total": total, "pending": len(pending),
                         "queue": pending, "slow_timeout_count": slow_count, "started": True})

@app.get("/hls/cron")
async def hls_cron_status():
    """每日 HLS 检查任务的调度信息（便于运维确认 04:00 定时任务已生效）"""
    return JSONResponse({
        "enabled": HLS_CRON_ENABLED,
        "hour": HLS_CRON_HOUR,
        "minute": HLS_CRON_MINUTE,
        "timezone": HLS_CRON_TZ,
        "tickSeconds": HLS_CRON_TICK_SECONDS,
        "lastFiredKey": _hls_cron_last_key,
    })

@app.get("/hls/{filename}/{path:path}")
async def hls_playlist(filename: str, path: str):
    """HLS 播放列表和分片。

    m3u8 必须 no-cache（切换版本后立刻拿到新序列）；旧版本产物只重建被请求的这一个，
    不在启动/全量扫描时批量重压。"""
    hls_dir = os.path.join(get_hls_dir(), filename)
    file_path = os.path.join(hls_dir, path)
    if not os.path.exists(hls_dir):
        raise HTTPException(status_code=404, detail="HLS 目录不存在")
    stale_build = False
    if path.endswith(".m3u8") and is_hls_candidate(filename):
        if not hls_exists(filename) and not hls_slow_timeout_get(filename):
            stale_build = True
    if stale_build:
        asyncio.create_task(generate_hls(filename))
        return JSONResponse({"ok": False, "building": True, "retry_after": 5},
                            status_code=503,
                            headers={"Retry-After": "5",
                                     "Cache-Control": "no-cache, must-revalidate"})
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="文件不存在")
    if path.endswith(".m3u8"):
        resp = FileResponse(file_path, media_type="application/vnd.apple.mpegurl")
        resp.headers["Cache-Control"] = "no-cache, must-revalidate"
        return resp
    resp = FileResponse(file_path, media_type="video/mp2t")
    resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return resp

@app.post("/compress/{filename}")
async def compress_video(filename: str):
    """压缩视频"""
    filename = unquote(filename)
    if not filename:
        raise HTTPException(status_code=400, detail="文件名不能为空")

    upload_dir = getattr(app.state, "upload_dir", get_upload_dir())
    file_path = os.path.join(upload_dir, filename)

    if not os.path.exists(file_path) or not os.path.isfile(file_path):
        raise HTTPException(status_code=404, detail="视频不存在")

    # 后台执行压缩
    asyncio.create_task(run_compress_async(filename))
    return JSONResponse({"ok": True, "message": "压缩任务已启动"})

async def run_compress_async(filename: str):
    """后台执行视频压缩"""
    import tempfile
    upload_dir = getattr(app.state, "upload_dir", get_upload_dir())
    file_path = os.path.join(upload_dir, filename)
    tmp_out = os.path.join(upload_dir, f".comp-{datetime.now().strftime('%Y%m%d%H%M%S')}.mp4")

    try:
        args = [
            "ffmpeg", "-y", "-i", file_path,
            "-c:v", "libx264", "-preset", "medium", "-crf", "23",
            "-pix_fmt", "yuv420p", "-vf", "scale='min(1920,iw)':-2",
            "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
            tmp_out
        ]
        await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        if os.path.exists(tmp_out) and os.path.getsize(tmp_out) < os.path.getsize(file_path):
            os.replace(tmp_out, file_path)
    except Exception as e:
        print(f"Compression failed: {e}")
    finally:
        if os.path.exists(tmp_out):
            try:
                os.remove(tmp_out)
            except:
                pass

# ============================================================================
# 文件预览路由（/{filename} 之前声明，避免被后面 catch-all 抢先匹配）
# 需求：点击 csv/xls/xlsx/doc/docx/pdf/html/jpeg/png/mp3 等文件先进入预览页，
#       页面右上角有明显的「下载」按钮（下载走 /{filename}，服务端强制 attachment）。
# ============================================================================

PREVIEW_IMAGE_EXTS = {"jpg", "jpeg", "png", "gif", "webp", "bmp", "svg", "ico", "avif", "jfif"}
PREVIEW_AUDIO_EXTS = {"mp3", "wav", "ogg", "oga", "m4a", "aac", "flac", "opus"}
PREVIEW_VIDEO_EXTS = {"mp4", "webm", "mov", "m4v", "ogv", "mkv"}
PREVIEW_PDF_EXTS = {"pdf"}
PREVIEW_HTML_EXTS = {"html", "htm"}
PREVIEW_TEXT_EXTS = {"txt", "csv", "tsv", "json", "md", "log", "xml", "yml", "yaml",
                     "ini", "conf", "cfg", "toml", "env", "py", "js", "mjs", "cjs",
                     "ts", "tsx", "jsx", "css", "sh", "bash", "sql", "c", "h", "cpp",
                     "hpp", "cc", "java", "go", "rs", "rb", "php", "vue", "bat", "ps1",
                     "lua", "kt", "swift", "scala", "pl", "dart", "r"}
# 允许在预览页直接编辑并保存的后缀（纯文本；写入统一按 UTF-8）。
EDITABLE_TEXT_EXTS = {"txt", "md"}
# 在线编辑的体积上限，避免把超大文件整段读进内存。
MAX_EDIT_TEXT_BYTES = 5 * 1024 * 1024
PREVIEW_OFFICE_EXTS = {"doc", "docx", "xls", "xlsx", "ppt", "pptx", "odt", "ods", "odp", "rtf"}

PREVIEW_EXTS = (PREVIEW_IMAGE_EXTS | PREVIEW_AUDIO_EXTS | PREVIEW_VIDEO_EXTS |
                PREVIEW_PDF_EXTS | PREVIEW_HTML_EXTS | PREVIEW_TEXT_EXTS | PREVIEW_OFFICE_EXTS)


def file_ext(name: str) -> str:
    """取文件名扩展名（小写，不含点）。无扩展名返回空串。"""
    base = os.path.basename(name)
    if "." not in base:
        return ""
    return base.rsplit(".", 1)[1].strip().lower()


def is_previewable(name: str) -> bool:
    return file_ext(name) in PREVIEW_EXTS


def preview_kind(name: str) -> str:
    e = file_ext(name)
    if e in PREVIEW_IMAGE_EXTS:
        return "image"
    if e in PREVIEW_AUDIO_EXTS:
        return "audio"
    if e in PREVIEW_VIDEO_EXTS:
        return "video"
    if e in PREVIEW_PDF_EXTS:
        return "pdf"
    if e in PREVIEW_HTML_EXTS:
        return "html"
    if e in PREVIEW_TEXT_EXTS:
        return "text"
    if e in PREVIEW_OFFICE_EXTS:
        return "office"
    return "other"


def is_editable_text(name: str, size: int = 0) -> bool:
    """txt/md 且不超过编辑体积上限时，允许在预览页直接编辑保存。"""
    return file_ext(name) in EDITABLE_TEXT_EXTS and 0 <= size <= MAX_EDIT_TEXT_BYTES


def safe_upload_path(upload_dir: str, filename: str) -> str:
    """把 filename 解析为 upload_dir 下的绝对路径；越界（../ 等）或非法返回空串。"""
    base = os.path.realpath(upload_dir)
    target = os.path.realpath(os.path.join(base, filename))
    if target == base or target.startswith(base + os.sep):
        return target
    return ""


def human_size(n: int) -> str:
    f = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if f < 1024 or unit == "TB":
            return f"{int(f)} {unit}" if unit == "B" else f"{f:.1f} {unit}"
        f /= 1024
    return f"{f:.1f} TB"


# ---- Office 文档在线预览 ----
# 不依赖 LibreOffice 等 Office 套件，改用纯 Python 库把文档转成 HTML 片段，
# 再由预览页用 iframe 内嵌显示（思路参考 qq939/interview-jobfinder：服务端转 HTML + iframe 渲染）。
#   docx → mammoth；xlsx/xlsm → openpyxl；xls → xlrd；pptx → python-pptx；
#   其余（doc/ppt/odt/ods/odp/rtf）无纯 Python 解析器，退化为下载占位页。
OFFICE_CONVERTIBLE_EXTS = {"docx", "xlsx", "xlsm", "xls", "pptx"}
OFFICE_MAX_BYTES = 25 * 1024 * 1024      # 超过则不转换，退化为下载占位
OFFICE_MAX_ROWS = 3000                   # 表格最多渲染行数
_OFFICE_HTML_CACHE = {}
_OFFICE_HTML_CACHE_LOCK = threading.Lock()
_OFFICE_HTML_CACHE_MAX = 24


def _cell_text(val) -> str:
    """单元格取值转文本：None→空串；整数值的浮点去掉多余的 .0（xlrd 会把数字读成 float）。"""
    if val is None:
        return ""
    if isinstance(val, float) and val.is_integer():
        return str(int(val))
    return str(val)


def _rows_to_table(rows) -> str:
    """把二维行/列数据渲染成 HTML 表格；首行作表头，最多 OFFICE_MAX_ROWS 行。"""
    out, truncated = [], False
    for i, row in enumerate(rows):
        if i >= OFFICE_MAX_ROWS:
            truncated = True
            break
        cells = []
        for val in row:
            tag = "th" if i == 0 else "td"
            cells.append("<" + tag + ">" + html_escape(_cell_text(val)) + "</" + tag + ">")
        out.append("<tr>" + "".join(cells) + "</tr>")
    table = "<table>" + "".join(out) + "</table>"
    if truncated:
        table += '<p class="muted">（内容过多，仅显示前 %d 行）</p>' % OFFICE_MAX_ROWS
    return table


def _sheet_sections(sections) -> str:
    """渲染多 sheet 工作簿：顶部 sheet 切换条 + 每张表独立锚点区块（逐个都可预览）。
    sections 为 (标题, 行数据) 的可迭代对象。"""
    nav, body, count = [], [], 0
    for title, rows in sections:
        count += 1
        sid = "sheet-%d" % count
        nav.append('<a href="#%s">%s</a>' % (sid, html_escape(title)))
        body.append('<h3 id="%s">%s</h3>' % (sid, html_escape(title)))
        body.append(_rows_to_table(rows))
    if count <= 1:
        # 单 sheet 无需切换条
        return "".join(body)
    return ('<nav class="sheet-nav">' + "".join(nav) + "</nav>" + "".join(body))


def office_to_html(file_path: str) -> str:
    """用纯 Python 库把受支持的 Office 文件转成 HTML 片段；不支持/失败返回空串。"""
    ext = file_ext(file_path)
    try:
        if ext == "docx":
            import mammoth
            with open(file_path, "rb") as f:
                return mammoth.convert_to_html(f).value
        if ext in ("xlsx", "xlsm"):
            import openpyxl
            wb = openpyxl.load_workbook(file_path, data_only=True, read_only=True)
            try:
                # 每张 sheet 都渲染（顶部切换条 + 各自锚点区块）
                return _sheet_sections(
                    (ws.title, ws.iter_rows(values_only=True)) for ws in wb.worksheets)
            finally:
                wb.close()
        if ext == "xls":
            import xlrd
            bk = xlrd.open_workbook(file_path)
            return _sheet_sections(
                (sh.name,
                 ([sh.cell_value(r, c) for c in range(sh.ncols)] for r in range(sh.nrows)))
                for sh in bk.sheets())
        if ext == "pptx":
            from pptx import Presentation
            parts = []
            for i, slide in enumerate(Presentation(file_path).slides, 1):
                parts.append("<h3>第 %d 页</h3>" % i)
                buf = []
                for shape in slide.shapes:
                    if getattr(shape, "has_text_frame", False):
                        txt = (shape.text_frame.text or "").strip()
                        if txt:
                            buf.append("<p>" + "<br>".join(html_escape(txt).split("\n")) + "</p>")
                parts.append("".join(buf) or '<p class="muted">（本页无文本）</p>')
            return "".join(parts)
    except Exception as e:
        log_line(f"office 预览转换失败: {file_path} {e}")
        return ""
    return ""


def office_html_cached(file_path: str) -> str:
    """按 mtime+size 失效的内存缓存；失败结果（空串）也缓存，避免反复触发转换。"""
    try:
        st = os.stat(file_path)
    except OSError:
        return ""
    key = (file_path, st.st_mtime_ns, st.st_size)
    with _OFFICE_HTML_CACHE_LOCK:
        if key in _OFFICE_HTML_CACHE:
            return _OFFICE_HTML_CACHE[key]
    result = office_to_html(file_path)
    with _OFFICE_HTML_CACHE_LOCK:
        if len(_OFFICE_HTML_CACHE) >= _OFFICE_HTML_CACHE_MAX:
            _OFFICE_HTML_CACHE.clear()
        _OFFICE_HTML_CACHE[key] = result
    return result


_OFFICE_DOC_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{TITLE}}</title>
<style>
    body { margin: 0; padding: 20px 26px 48px; background: #fff; color: #222; line-height: 1.65;
           font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
           font-size: 15px; word-wrap: break-word; }
    h1, h2, h3 { margin: 1.1em 0 .5em; }
    h3 { font-size: 16px; color: #1f4fa3; border-bottom: 1px solid #e6e6e6; padding-bottom: 4px; }
    p { margin: .6em 0; }
    img { max-width: 100%; height: auto; }
    table { border-collapse: collapse; width: 100%; margin: .6em 0; font-size: 13.5px; }
    th, td { border: 1px solid #d9d9d9; padding: 6px 10px; text-align: left; vertical-align: top; }
    th { background: #f2f5fa; }
    tr:nth-child(even) td { background: #fafbfd; }
    .muted { color: #999; font-size: 13px; }
    .sheet-nav { position: sticky; top: 0; z-index: 5; display: flex; flex-wrap: wrap; gap: 6px;
                 margin: -4px 0 14px; padding: 8px 0; background: #fff; border-bottom: 1px solid #e6e6e6; }
    .sheet-nav a { padding: 4px 12px; border: 1px solid #cdd8ea; border-radius: 14px;
                   background: #f2f5fa; color: #1f4fa3; text-decoration: none; font-size: 13px; }
    .sheet-nav a:hover { background: #e4ebf7; }
</style>
</head>
<body>
{{BODY}}
</body>
</html>
"""


_PREVIEW_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{TITLE}}</title>
<style>
    * { box-sizing: border-box; }
    html, body { margin: 0; padding: 0; height: 100%; }
    body { background: #0f1115; color: #e6e6e6; height: 100vh; display: flex; flex-direction: column;
           font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif; }
    .topbar { flex: 0 0 auto; display: flex; align-items: center; gap: 10px; padding: 10px 16px;
              background: #171a21; border-bottom: 1px solid #262b36; }
    .btn-back { flex: 0 0 auto; color: #9aa2b1; text-decoration: none; font-size: 14px; padding: 6px 10px; border-radius: 6px; }
    .btn-back:hover { background: #222732; color: #e6e6e6; }
    .name { flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
            font-size: 14px; color: #cfd3dc; }
    .name .meta { color: #7d8494; font-size: 12px; margin-left: 10px; }
    .btn-download { flex: 0 0 auto; display: inline-flex; align-items: center; gap: 6px; background: #2f6feb;
                    color: #fff; text-decoration: none; padding: 9px 18px; border-radius: 8px; font-size: 14px;
                    font-weight: 600; box-shadow: 0 2px 10px rgba(47,111,235,.35); }
    .btn-download:hover { background: #3b7cf7; }
    .btn-edit { flex: 0 0 auto; display: none; align-items: center; gap: 6px; background: #262b36; color: #e6e6e6;
                border: 1px solid #39404f; padding: 8px 16px; border-radius: 8px; font-size: 14px; cursor: pointer; }
    .btn-edit:hover { background: #303744; }
    .btn-edit[disabled] { opacity: .55; cursor: default; }
    .save-state { flex: 0 0 auto; color: #7d8494; font-size: 12px; white-space: nowrap; }
    .save-state.ok { color: #4ade80; }
    .save-state.err { color: #ff7b72; }
    .stage { flex: 1 1 auto; min-height: 0; position: relative; overflow: auto; padding: 16px;
             display: flex; align-items: center; justify-content: center; }
    .stage img { max-width: 100%; max-height: 100%; object-fit: contain; background: #000;
                 box-shadow: 0 4px 24px rgba(0,0,0,.45); }
    .stage video { max-width: 100%; max-height: 100%; background: #000; }
    .stage audio { width: min(720px, 100%); }
    iframe.frame { width: 100%; height: 100%; border: 0; background: #fff; border-radius: 8px; }
    .csv-wrap, .text-wrap, .editor-wrap { width: 100%; height: 100%; overflow: auto; border: 1px solid #262b36; border-radius: 10px; background: #12151b; }
    .editor-wrap { display: none; flex-direction: column; }
    .editor-head { flex: 0 0 auto; display: flex; align-items: center; gap: 8px; padding: 10px 16px;
                   background: #171a21; border-bottom: 1px solid #262b36; color: #9aa2b1; font-size: 13px; }
    .editor-head input { flex: 1 1 auto; min-width: 0; background: #12151b; color: #e6e6e6; border: 1px solid #39404f;
                         border-radius: 6px; padding: 7px 10px; font-size: 13px; font-family: inherit; }
    .editor-head input:focus { outline: none; border-color: #2f6feb; }
    .editor-head .ext-tip { flex: 0 0 auto; color: #7d8494; font-size: 12px; }
    pre.text { margin: 0; padding: 18px 22px; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
               font-size: 13px; line-height: 1.6; white-space: pre; tab-size: 4; }
    textarea.editor { display: block; flex: 1 1 auto; min-height: 0; width: 100%; margin: 0; padding: 18px 22px; border: 0; outline: none;
                      resize: none; overflow: auto; background: #12151b; color: #e6e6e6;
                      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
                      font-size: 13px; line-height: 1.6; white-space: pre; tab-size: 4; }
    table.csv { border-collapse: collapse; width: 100%; font-size: 13px; }
    table.csv th, table.csv td { border: 1px solid #2a3040; padding: 6px 10px; text-align: left; white-space: nowrap; }
    table.csv th { background: #1c2230; position: sticky; top: 0; }
    table.csv tr:nth-child(even) td { background: #161a22; }
    .fallback { max-width: 560px; text-align: center; padding: 40px 28px; background: #171a21;
                border: 1px solid #262b36; border-radius: 14px; }
    .fallback .icon { font-size: 56px; line-height: 1; margin-bottom: 14px; }
    .fallback h2 { margin: 0 0 8px; font-size: 18px; word-break: break-all; }
    .fallback p { margin: 0 0 22px; color: #9aa2b1; font-size: 14px; }
    .fallback .btn-download { padding: 12px 26px; font-size: 15px; }
    .err { color: #ff7b72; }
</style>
</head>
<body>
<div class="topbar">
    <a class="btn-back" href="/">← 返回</a>
    <div class="name" title="{{NAME}}"><span id="fileNameText">{{NAME}}</span><span class="meta" id="fileMeta">{{META}}</span></div>
    <span class="save-state" id="saveState"></span>
    <button class="btn-edit" id="editBtn" type="button">✎ 编辑</button>
    <a class="btn-download" id="dlBtn" href="{{DOWNLOAD_URL}}" download>⬇ 下载</a>
</div>
<div class="stage">
{{BODY}}
</div>
<script>
(function () {
    var inlineUrl = {{INLINE_JSON}};
    var kind = {{KIND_JSON}};
    var delim = {{DELIM_JSON}};
    var editable = {{EDITABLE_JSON}};
    var saveUrl = {{SAVE_JSON}};
    var fileExt = {{EXT_JSON}};
    var currentName = {{FILENAME_JSON}};
    var prevFile = {{PREV_JSON}};
    var nextFile = {{NEXT_JSON}};

    // 方向键切换同目录下的预览文件：↑/↓ 和 ←/→ 都行。
    // 输入框、文本编辑器、video 原生控件里不拦（那些地方方向键有自己的含义）。
    document.addEventListener("keydown", function (e) {
        if (e.defaultPrevented || e.altKey || e.ctrlKey || e.metaKey) { return; }
        var t = e.target;
        if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.tagName === "VIDEO" || t.isContentEditable)) { return; }
        var target = null;
        if (e.key === "ArrowDown" || e.key === "ArrowRight") { target = nextFile; }
        else if (e.key === "ArrowUp" || e.key === "ArrowLeft") { target = prevFile; }
        if (!target) { return; }
        e.preventDefault();
        location.href = "/preview/" + target.split("/").map(encodeURIComponent).join("/");
    });
    var editBtn = document.getElementById("editBtn");
    var saveState = document.getElementById("saveState");
    var textView = document.getElementById("textView");
    var editorWrap = document.getElementById("editorWrap");
    var editor = document.getElementById("editorText");
    var nameInput = document.getElementById("fileNameInput");
    var fileNameText = document.getElementById("fileNameText");
    var dlBtn = document.getElementById("dlBtn");
    var loadedText = null;
    var editing = false;
    var dirty = false;

    function decodeResp(r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.text(); }
    function fmtSize(n) {
        var v = Number(n) || 0;
        if (v < 1024) { return v + " B"; }
        var units = ["KB", "MB", "GB", "TB"], i = -1;
        do { v /= 1024; i++; } while (v >= 1024 && i < units.length - 1);
        return v.toFixed(1) + " " + units[i];
    }
    function setSaveState(msg, cls) {
        if (!saveState) { return; }
        saveState.textContent = msg || "";
        saveState.className = "save-state" + (cls ? " " + cls : "");
    }
    function encPath(name) {
        return String(name).split("/").map(encodeURIComponent).join("/");
    }
    function baseName(name) {
        var s = String(name || "");
        var i = s.lastIndexOf("/");
        return i >= 0 ? s.slice(i + 1) : s;
    }
    function updateNameUi(newName) {
        currentName = newName;
        saveUrl = "/api/text/" + encPath(newName);
        fileExt = (baseName(newName).split(".").pop() || "").toLowerCase();
        if (fileNameText) { fileNameText.textContent = baseName(newName); }
        if (nameInput) { nameInput.value = baseName(newName); }
        if (dlBtn) { dlBtn.href = "/" + encodeURIComponent(newName); }
        document.title = baseName(newName) + " - 预览";
        try { history.replaceState(null, "", "/preview/" + encPath(newName)); } catch (e) {}
    }
    function validateName(name) {
        if (!name) { return "文件名不能为空"; }
        if (name === "." || name === "..") { return "文件名不合法"; }
        if (name.indexOf("/") >= 0 || name.indexOf(String.fromCharCode(92)) >= 0) { return "文件名不能包含路径分隔符"; }
        if (name.length > 200) { return "文件名过长"; }
        if (!/[.](txt|md)$/i.test(name)) { return "仅支持 .txt / .md 后缀"; }
        return "";
    }
    function apiErr(r) {
        return r.json().catch(function () { return {}; }).then(function (d) {
            throw new Error("HTTP " + r.status + (d && d.detail ? "：" + d.detail : ""));
        });
    }
    function enterEdit() {
        if (loadedText === null || !editorWrap || !editor) { return; }
        editor.value = loadedText;
        if (nameInput) { nameInput.value = baseName(currentName); }
        editing = true; dirty = false;
        if (textView) { textView.style.display = "none"; }
        editorWrap.style.display = "flex";
        editBtn.textContent = "💾 保存";
        setSaveState("文件名与正文均可修改 · Ctrl+S 保存", "");
        editor.focus();
    }
    function exitEdit() {
        editing = false; dirty = false;
        if (editorWrap) { editorWrap.style.display = "none"; }
        if (textView) { textView.style.display = "block"; }
        if (editBtn) { editBtn.textContent = "✎ 编辑"; }
        setSaveState("", "");
    }
    function saveEdit() {
        if (!editing || !editor) { return; }
        var value = editor.value;
        var newBase = nameInput ? nameInput.value.trim() : baseName(currentName);
        var nameErr = nameInput ? validateName(newBase) : "";
        if (nameErr) { setSaveState(nameErr, "err"); return; }
        editBtn.disabled = true;
        setSaveState("保存中…", "");
        var renamePromise = Promise.resolve();
        if (newBase !== baseName(currentName)) {
            renamePromise = fetch("/api/text/" + encPath(currentName) + "/rename", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ new_name: newBase })
            }).then(function (r) {
                if (!r.ok) { return apiErr(r); }
                return r.json();
            }).then(function (data) {
                updateNameUi(data.filename);
            });
        }
        renamePromise.then(function () {
            return fetch(saveUrl, {
                method: "PUT",
                headers: { "Content-Type": "text/plain;charset=utf-8" },
                body: value
            });
        }).then(function (r) {
            if (!r.ok) { return apiErr(r); }
            return r.json();
        }).then(function (data) {
            loadedText = value;
            var pre = document.getElementById("previewText");
            if (pre) { pre.textContent = value; }
            var meta = document.getElementById("fileMeta");
            if (meta) { meta.textContent = fmtSize(data.size) + (fileExt ? " · " + fileExt.toUpperCase() : ""); }
            editBtn.disabled = false;
            exitEdit();
            setSaveState("已保存 · " + fmtSize(data.size), "ok");
            setTimeout(function () { if (!dirty) { setSaveState("", ""); } }, 4000);
        }).catch(function (e) {
            editBtn.disabled = false;
            setSaveState("保存失败：" + e.message, "err");
        });
    }
    if (editable && editBtn && editor) {
        editBtn.style.display = "inline-flex";
        editBtn.disabled = true;
        editBtn.addEventListener("click", function () {
            if (editing) { saveEdit(); } else { enterEdit(); }
        });
        editor.addEventListener("input", function () {
            dirty = true;
            setSaveState("未保存", "");
        });
        if (nameInput) {
            nameInput.addEventListener("input", function () {
                dirty = true;
                setSaveState("未保存", "");
            });
            nameInput.addEventListener("keydown", function (e) {
                if ((e.ctrlKey || e.metaKey) && (e.key === "s" || e.key === "S")) {
                    e.preventDefault(); saveEdit();
                }
            });
        }
        editor.addEventListener("keydown", function (e) {
            if ((e.ctrlKey || e.metaKey) && (e.key === "s" || e.key === "S")) {
                e.preventDefault(); saveEdit();
            } else if (e.key === "Escape") {
                if (dirty && !window.confirm("放弃未保存的修改？")) { return; }
                exitEdit();
            }
        });
        window.addEventListener("beforeunload", function (e) {
            if (dirty) { e.preventDefault(); e.returnValue = ""; }
        });
    }
    function escapeHtml(s) {
        return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
    }
    function parseCsv(text, d) {
        var rows = [], row = [], cur = "", inQ = false, i, code, ch, n = text.length;
        for (i = 0; i < n; i++) {
            ch = text[i];
            code = text.charCodeAt(i);
            if (inQ) {
                if (ch === '"') {
                    if (text[i + 1] === '"') { cur += '"'; i++; continue; }
                    inQ = false; continue;
                }
                cur += ch; continue;
            }
            if (ch === '"') { inQ = true; continue; }
            if (ch === d) { row.push(cur); cur = ""; continue; }
            if (code === 10) { row.push(cur); rows.push(row); row = []; cur = ""; continue; }
            if (code === 13) { continue; }
            cur += ch;
        }
        row.push(cur);
        if (!(row.length === 1 && row[0] === "")) { rows.push(row); }
        return rows;
    }
    function renderCsv(text) {
        var wrap = document.getElementById("csvWrap");
        if (!wrap) { return; }
        var rows = parseCsv(text, delim);
        if (!rows.length) { wrap.innerHTML = '<pre class="text">（空文件）</pre>'; return; }
        var maxCols = 0, r, c, val, tag, html = '<table class="csv">';
        for (r = 0; r < rows.length; r++) { if (rows[r].length > maxCols) { maxCols = rows[r].length; } }
        for (r = 0; r < rows.length; r++) {
            html += '<tr>';
            for (c = 0; c < maxCols; c++) {
                val = rows[r][c] === undefined ? '' : rows[r][c];
                tag = (r === 0) ? 'th' : 'td';
                html += '<' + tag + '>' + escapeHtml(val) + '</' + tag + '>';
            }
            html += '</tr>';
        }
        html += '</table>';
        wrap.innerHTML = html;
    }
    if (kind === "text") {
        fetch(inlineUrl, { cache: "no-store" }).then(decodeResp).then(function (t) {
            loadedText = t;
            var pre = document.getElementById("previewText");
            if (pre) { pre.textContent = t; }
            if (editable && editBtn) { editBtn.disabled = false; }
        }).catch(function (e) {
            var pre = document.getElementById("previewText");
            if (pre) { pre.textContent = "加载失败：" + e.message; pre.className = "text err"; }
            if (editable && editBtn) { editBtn.disabled = true; }
        });
    } else if (kind === "csv") {
        fetch(inlineUrl, { cache: "no-store" }).then(decodeResp).then(renderCsv).catch(function (e) {
            var w = document.getElementById("csvWrap");
            if (w) { w.innerHTML = '<pre class="text err">加载失败：' + escapeHtml(e.message) + '</pre>'; }
        });
    }
})();
</script>
</body>
</html>
"""


def preview_neighbors(filename: str):
    """同目录下按名字排序的前一个/后一个文件（用于方向键切换预览）。取不到就返回 (None, None)。"""
    root = get_upload_dir()
    target = safe_upload_path(root, filename)
    if not target:
        return None, None
    folder = os.path.dirname(target)
    try:
        names = sorted(
            os.path.join(os.path.dirname(filename), entry)
            for entry in os.listdir(folder)
            if os.path.isfile(os.path.join(folder, entry))
        )
    except OSError:
        return None, None
    if filename not in names:
        return None, None
    i = names.index(filename)
    return (names[i - 1] if i > 0 else None, names[i + 1] if i + 1 < len(names) else None)


def render_preview_page(filename: str, size: int, kind: str, office_ok: bool = False) -> str:
    name = os.path.basename(filename) or filename
    ext = file_ext(filename)
    inline_url = "/obs/" + quote(filename, safe="/")
    download_url = "/" + quote(filename, safe="")   # safe='' → 斜杠编码成 %2F，确保命中 /{filename}
    kind_token = "none"
    delim = ","
    editable = False
    save_url = ""

    if kind == "office" and office_ok:
        content_url = "/preview-content/" + quote(filename, safe="/")
        body = '<iframe class="frame" src="' + content_url + '" title="Office 预览"></iframe>'
    elif kind == "image":
        body = '<img src="' + inline_url + '" alt="' + html_escape(name) + '">'
    elif kind == "audio":
        body = '<audio controls autoplay src="' + inline_url + '"></audio>'
    elif kind == "video":
        body = '<video controls autoplay playsinline src="' + inline_url + '"></video>'
    elif kind == "pdf":
        body = '<iframe class="frame" src="' + inline_url + '" title="PDF 预览"></iframe>'
    elif kind == "html":
        body = '<iframe class="frame" sandbox="allow-scripts allow-popups" src="' + inline_url + '" title="HTML 预览"></iframe>'
    elif kind == "text" and ext in ("csv", "tsv"):
        kind_token = "csv"
        delim = "," if ext == "csv" else "\t"
        body = '<div class="csv-wrap" id="csvWrap"><pre class="text">加载中…</pre></div>'
    elif kind == "text":
        kind_token = "text"
        editable = is_editable_text(filename, size)
        save_url = "/api/text/" + quote(filename, safe="/") if editable else ""
        body = '<div class="text-wrap" id="textView"><pre class="text" id="previewText">加载中…</pre></div>'
        if editable:
            # 编辑态的 textarea 与只读预览并排存在，切换时只改 display
            body += ('<div class="editor-wrap" id="editorWrap">'
                     '<div class="editor-head"><span>文件名</span>'
                     '<input id="fileNameInput" type="text" spellcheck="false" autocomplete="off">'
                     '<span class="ext-tip">.txt / .md</span></div>'
                     '<textarea class="editor" id="editorText" spellcheck="false"></textarea></div>')
    else:
        icon = "📄" if kind == "office" else "📦"
        desc = ("此格式暂不支持在线预览（支持 docx/xlsx/xls/pptx），请点击右上角「下载」按钮下载后查看。"
                if kind == "office" else "该文件类型暂不支持在线预览，请下载后查看。")
        body = ('<div class="fallback"><div class="icon">' + icon + '</div>'
                '<h2>' + html_escape(name) + '</h2>'
                '<p>' + desc + '</p>'
                '<a class="btn-download" href="' + download_url + '" download>⬇ 下载文件</a></div>')

    meta = human_size(size) + (" · " + ext.upper() if ext else "")
    html = _PREVIEW_TEMPLATE
    html = html.replace("{{TITLE}}", html_escape(name) + " - 预览")
    html = html.replace("{{NAME}}", html_escape(name))
    html = html.replace("{{META}}", html_escape(meta))
    html = html.replace("{{DOWNLOAD_URL}}", html_escape(download_url))
    html = html.replace("{{BODY}}", body)
    html = html.replace("{{INLINE_JSON}}", json.dumps(inline_url))
    html = html.replace("{{KIND_JSON}}", json.dumps(kind_token))
    html = html.replace("{{DELIM_JSON}}", json.dumps(delim))
    html = html.replace("{{EDITABLE_JSON}}", json.dumps(bool(editable)))
    html = html.replace("{{SAVE_JSON}}", json.dumps(save_url))
    html = html.replace("{{EXT_JSON}}", json.dumps(ext))
    # currentName 是相对路径，注入到 <script> 前转义 < > &，防止文件名里的 </script> 破坏页面
    html = html.replace("{{FILENAME_JSON}}", json.dumps(filename).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))
    prev_name, next_name = preview_neighbors(filename)
    html = html.replace("{{PREV_JSON}}", json.dumps(prev_name))
    html = html.replace("{{NEXT_JSON}}", json.dumps(next_name))
    return html


@app.get("/preview/{filename:path}")
async def preview_file(filename: str, request: Request):
    """文件预览页：图片/PDF/HTML/音视频/文本(CSV)/Office 等先在页面内预览，右上角提供下载按钮。"""
    upload_dir = getattr(request.app.state, "upload_dir", get_upload_dir())
    filename = unquote(filename)
    file_path = safe_upload_path(upload_dir, filename)
    if not file_path or not os.path.isfile(file_path):
        raise HTTPException(status_code=404, detail="文件不存在")
    try:
        size = os.path.getsize(file_path)
    except OSError:
        size = 0
    kind = preview_kind(filename)
    office_ok = False
    if (kind == "office" and file_ext(filename) in OFFICE_CONVERTIBLE_EXTS
            and size <= OFFICE_MAX_BYTES):
        # 先转换一次（结果进内存缓存）：成功则内嵌 iframe，失败则退化为下载占位页
        office_ok = bool(await asyncio.to_thread(office_html_cached, file_path))
    return HTMLResponse(content=render_preview_page(filename, size, kind, office_ok))


@app.get("/preview-content/{filename:path}")
async def preview_content(filename: str, request: Request):
    """把 Office 文档转成的 HTML 片段包成独立文档，供预览页 iframe 内嵌（纯 Python 库，无需 Office 套件）。"""
    upload_dir = getattr(request.app.state, "upload_dir", get_upload_dir())
    filename = unquote(filename)
    file_path = safe_upload_path(upload_dir, filename)
    if (not file_path or not os.path.isfile(file_path)
            or file_ext(filename) not in OFFICE_CONVERTIBLE_EXTS):
        raise HTTPException(status_code=404, detail="该文件不支持内容预览")
    body = await asyncio.to_thread(office_html_cached, file_path)
    if not body:
        raise HTTPException(status_code=415, detail="该文件无法转换预览")
    page = (_OFFICE_DOC_TEMPLATE
            .replace("{{TITLE}}", html_escape(os.path.basename(filename)))
            .replace("{{BODY}}", body))
    return HTMLResponse(content=page)


@app.put("/api/text/{filename:path}")
async def save_text_content(filename: str, request: Request):
    """保存预览页里编辑过的 txt/md 内容。

    仅允许已存在、后缀为 txt/md、且不超过 MAX_EDIT_TEXT_BYTES 的文件；
    请求体按 UTF-8 文本处理，先写同目录临时文件再原子替换，避免半截文件。
    路径经 safe_upload_path() 校验，越界一律 404。
    """
    upload_dir = getattr(request.app.state, "upload_dir", get_upload_dir())
    filename = unquote(filename)
    file_path = safe_upload_path(upload_dir, filename)
    if not file_path or not os.path.isfile(file_path):
        raise HTTPException(status_code=404, detail="文件不存在")
    if file_ext(filename) not in EDITABLE_TEXT_EXTS:
        raise HTTPException(status_code=415, detail="该文件类型不支持在线编辑")
    try:
        old_size = os.path.getsize(file_path)
    except OSError:
        old_size = 0
    if old_size > MAX_EDIT_TEXT_BYTES:
        raise HTTPException(status_code=413, detail="文件过大，不支持在线编辑")

    body = await request.body()
    if len(body) > MAX_EDIT_TEXT_BYTES:
        raise HTTPException(status_code=413, detail="内容超过在线编辑上限")
    try:
        body.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="内容必须是 UTF-8 文本")

    tmp_path = file_path + ".edit.tmp"
    try:
        async with aiofiles.open(tmp_path, "wb") as out_file:
            await out_file.write(body)
        await asyncio.to_thread(os.replace, tmp_path, file_path)
    except Exception as e:
        with suppress(OSError):
            os.remove(tmp_path)
        log_line(f"在线编辑保存失败 file={filename} error={e}")
        raise HTTPException(status_code=500, detail=f"保存失败: {str(e)}")

    log_line(f"在线编辑保存 file={filename} bytes={len(body)}")
    return JSONResponse({
        "ok": True,
        "filename": filename,
        "size": len(body),
        "url": f"{url_head}/{filename}",
    })


@app.post("/api/text/{filename:path}/rename")
async def rename_text_file(filename: str, request: Request):
    """重命名已存在的 txt/md（仅改文件名，保留所在目录）。

    新文件名只允许同目录下的 basename：不含路径分隔符/NUL，后缀仍须为 txt/md，
    且目标不能已存在（409）。源文件同样必须是已存在的 txt/md。
    """
    upload_dir = getattr(request.app.state, "upload_dir", get_upload_dir())
    filename = unquote(filename)
    file_path = safe_upload_path(upload_dir, filename)
    if not file_path or not os.path.isfile(file_path):
        raise HTTPException(status_code=404, detail="文件不存在")
    if file_ext(filename) not in EDITABLE_TEXT_EXTS:
        raise HTTPException(status_code=415, detail="该文件类型不支持在线重命名")

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="请求体必须是 JSON")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    new_name = str(payload.get("new_name") or "").strip()
    if (not new_name or new_name in (".", "..")
            or "/" in new_name or "\\" in new_name or "\x00" in new_name
            or len(new_name.encode("utf-8")) > 255):
        raise HTTPException(status_code=400, detail="文件名不合法")
    if file_ext(new_name) not in EDITABLE_TEXT_EXTS:
        raise HTTPException(status_code=415, detail="文件名后缀必须为 .txt 或 .md")

    parent = os.path.dirname(filename)
    new_rel = f"{parent}/{new_name}" if parent else new_name
    new_path = safe_upload_path(upload_dir, new_rel)
    if not new_path:
        raise HTTPException(status_code=400, detail="文件名不合法")
    if new_path == file_path:
        return JSONResponse({
            "ok": True, "filename": new_rel, "old_filename": filename,
            "size": os.path.getsize(file_path), "url": f"{url_head}/{new_rel}",
        })
    if os.path.exists(new_path):
        raise HTTPException(status_code=409, detail="目标文件名已存在")

    try:
        await asyncio.to_thread(os.rename, file_path, new_path)
    except OSError as e:
        log_line(f"在线重命名失败 file={filename} -> {new_rel} error={e}")
        raise HTTPException(status_code=500, detail=f"重命名失败: {str(e)}")
    log_line(f"在线重命名 file={filename} -> {new_rel}")
    try:
        size = os.path.getsize(new_path)
    except OSError:
        size = 0
    return JSONResponse({
        "ok": True,
        "filename": new_rel,
        "old_filename": filename,
        "size": size,
        "url": f"{url_head}/{new_rel}",
    })


# ============================================================================
# 文件下载和删除路由（/{filename}）
# 注意：这些路由必须在所有特定路由之后定义，避免被错误匹配
# ============================================================================

@app.get("/{filename}")
async def download_file(filename: str, request: Request):
    filename = unquote(filename)
    upload_dir = getattr(request.app.state, "upload_dir", get_upload_dir())
    file_path = os.path.join(upload_dir, filename)
    
    if os.path.exists(file_path) and os.path.isfile(file_path):
        encoded_filename = quote(filename)
        file_size = os.path.getsize(file_path)
        range_header = request.headers.get("range")
        # 图床用途：图片/视频这类要能在别的站点直接 <img src> 引用的，必须
        # 1) 给对 Content-Type（不是 octet-stream）
        # 2) 不要 Content-Disposition: attachment（那会让浏览器只下载、不显示）
        ext = os.path.splitext(filename)[1].lower()
        inline_ok = ext in {".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".bmp", ".avif",
                            ".mp4", ".webm", ".mov", ".mp3", ".m4a", ".wav", ".ogg", ".pdf"}
        base_headers = {"Accept-Ranges": "bytes"}
        if not inline_ok:
            base_headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{encoded_filename}"
        # .apk 必须给安卓的 MIME：否则电视/手机浏览器只当一个未知二进制下载，
        # 下载完点开也不会进安装器（表现为"下载了但装不了"）。
        if filename.lower().endswith(".apk"):
            media_type = "application/vnd.android.package-archive"
        elif inline_ok:
            media_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        else:
            media_type = "application/octet-stream"
        if range_header:
            try:
                unit, rng = range_header.strip().split("=")
                if unit != "bytes":
                    raise ValueError()
                if "," in rng:
                    raise ValueError()
                if rng.startswith("-"):
                    length = int(rng[1:])
                    start = max(file_size - length, 0)
                    end = file_size - 1
                else:
                    parts = rng.split("-")
                    start = int(parts[0]) if parts[0] else 0
                    end = int(parts[1]) if len(parts) > 1 and parts[1] != "" else file_size - 1
                if start > end or start >= file_size:
                    return Response(
                        status_code=416,
                        headers={**base_headers, "Content-Range": f"bytes */{file_size}"}
                    )
                async def iterfile(path, start_pos, end_pos, chunk_size=RANGE_DOWNLOAD_CHUNK_SIZE):
                    async with aiofiles.open(path, "rb") as f:
                        await f.seek(start_pos)
                        remain = end_pos - start_pos + 1
                        while remain > 0:
                            read_size = min(chunk_size, remain)
                            data = await f.read(read_size)
                            if not data:
                                break
                            remain -= len(data)
                            yield data
                headers = {
                    **base_headers,
                    "Content-Range": f"bytes {start}-{end}/{file_size}",
                    "Content-Length": str(end - start + 1),
                }
                return StreamingResponse(iterfile(file_path, start, end), status_code=206, headers=headers, media_type=media_type)
            except Exception:
                return Response(
                    status_code=416,
                    headers={**base_headers, "Content-Range": f"bytes */{file_size}"}
                )
        else:
            async def iter_all(path, chunk_size=STREAM_DOWNLOAD_CHUNK_SIZE):
                async with aiofiles.open(path, "rb") as f:
                    while True:
                        data = await f.read(chunk_size)
                        if not data:
                            break
                        yield data
            headers = {
                **base_headers,
                "Content-Length": str(file_size),
            }
            return StreamingResponse(iter_all(file_path), status_code=200, headers=headers, media_type=media_type)
    else:
        raise HTTPException(status_code=404, detail="File not found")

@app.delete("/{filename}")
async def delete_file(filename: str, request: Request):
    """删除文件：同时清理该文件的 HLS 分片目录，避免留下孤儿产物。
    使用位置：首页文件列表删除按钮、视频页播放器浮层删除按钮、视频页设置页「删除」按钮。"""
    filename = unquote(filename)
    upload_dir = getattr(request.app.state, "upload_dir", get_upload_dir())
    file_path = os.path.join(upload_dir, filename)

    if not (os.path.exists(file_path) and os.path.isfile(file_path)):
        raise HTTPException(status_code=404, detail="File not found")

    try:
        trash_path = unique_trash_path(upload_dir, filename)
        os.replace(file_path, trash_path)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Delete failed: {str(e)}")

    # 一并删除 HLS 分片目录（不存在则忽略；失败不影响原文件删除结果）
    hls_sub = os.path.join(get_hls_dir(), filename)
    hls_removed = False
    if os.path.isdir(hls_sub):
        try:
            await asyncio.to_thread(shutil.rmtree, hls_sub, True)
            hls_removed = True
        except Exception as e:
            log_line(f"删除 HLS 目录失败 file={filename} error={e}")
    log_line(f"软删除文件 file={filename} -> {trash_path} hls_removed={hls_removed}")
    return Response(content="Deleted", status_code=200)

@app.post("/api/hls/build")
async def hls_build(request: Request):
    """给单个视频补生成 HLS 分片（浏览器放不了 mkv 这类容器，只能靠 HLS 转一道）。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    name = (body.get("name") or "").strip() if isinstance(body, dict) else ""
    if not name:
        return JSONResponse({"ok": False, "error": "缺 name"}, status_code=400)
    if not is_hls_candidate(name):
        return JSONResponse({
            "ok": False, "ready": False,
            "error": "只有 MKV 生成 HLS；MP4/M4V/MOV 使用 faststart 副本",
        }, status_code=400)
    if hls_exists(name):
        return JSONResponse({"ok": True, "ready": True})
    if hls_slow_timeout_get(name):
        return JSONResponse({
            "ok": False, "ready": False, "slow_timeout": True,
            "error": "该视频已标记 slow_timeout，自动转码永久跳过；请先手动重置标记",
        }, status_code=409)
    ok = await generate_hls(name)
    return JSONResponse({"ok": bool(ok), "ready": bool(ok)})


@app.get("/api/hls-cron")
async def get_hls_cron():
    """查询 HLS 全量转码开关、3 分钟超时配置与 slow_timeout 列表。"""
    slow = await asyncio.to_thread(hls_slow_timeout_snapshot)
    # 只读最近一次扫描缓存：避免每次打开设置面板都遍历 9p 上 100+ 文件导致接口超时
    last = dict(_HLS_LAST_STATUS)
    return {"enabled": hls_cron_enabled_runtime(), "hour": HLS_CRON_HOUR,
            "minute": HLS_CRON_MINUTE, "tz": HLS_CRON_TZ,
            "timeout_seconds": HLS_TIMEOUT_SECONDS,
            "serial": True, "pending": last.get("pending", 0),
            "total": last.get("total", 0), "last_scan_at": last.get("updated_at"),
            "slow_timeout_count": len(slow), "slow_timeouts": slow}

@app.post("/api/hls-cron")
async def post_hls_cron(request: Request):
    """打开/关闭 HLS 全量转码（持久化，重启后仍生效）。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    enabled = bool(body.get("enabled"))
    set_hls_cron_enabled(enabled)
    log_line(f"HLS 全量转码开关 -> {'开启' if enabled else '关闭'}")
    if enabled:
        # 打开即排队一次全量补扫（后台串行；不阻塞本请求）
        asyncio.create_task(sweep_missing_hls(trigger="enable"))
    return {"enabled": enabled, "hour": HLS_CRON_HOUR,
            "minute": HLS_CRON_MINUTE, "tz": HLS_CRON_TZ,
            "timeout_seconds": HLS_TIMEOUT_SECONDS}


@app.post("/api/hls/slow-timeout/reset")
async def post_hls_slow_timeout_reset(request: Request):
    """手动重置 slow_timeout 标记；body.name 为空则清空全部。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    name = (body.get("name") or "").strip() if isinstance(body, dict) else ""
    removed = await asyncio.to_thread(hls_slow_timeout_clear, name or None)
    log_line(f"HLS slow_timeout 手动重置 name={name or '*'} removed={removed}")
    return {"ok": True, "removed": removed, "remaining": len(hls_slow_timeout_snapshot())}

# 启动服务器
if __name__ == "__main__":
    print(f"文件托管服务器启动: http://localhost:{PORT}", flush=True)
    print(f"上传命令示例: curl --upload-file your-file.wav {url_head}/your-file.wav", flush=True)
    print(f"文件保存目录: {os.path.abspath(UPLOAD_DIR)}", flush=True)
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=PORT,
        limit_concurrency=UVICORN_CONFIG["limit_concurrency"],
        limit_max_requests=UVICORN_CONFIG["limit_max_requests"],
        timeout_keep_alive=UVICORN_CONFIG["timeout_keep_alive"],
        backlog=UVICORN_CONFIG["backlog"],
    )
