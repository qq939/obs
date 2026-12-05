#!/usr/bin/env python3
"""重建后投屏冒烟：env / 发现 / 开始 / ack / 停止 一次跑完。

用法（在宿主机）：
  python3 scripts/smoke_cast_after_recreate.py \
      --base http://127.0.0.1:19082 --name ocs \
      --file h3fast_b112ca479894.mp4 \
      --docker-container 19082-ocs

判定：pushed=true、base 是本机 LAN、acked>=seq、TV /state 正在播同名文件、
停止后 TV /state playing=false、日志有 "play base="。
"""
import argparse
import json
import subprocess
import sys
import time

import requests

TV_DEFAULT = "http://192.168.8.203:18099"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True, help="e.g. http://127.0.0.1:19082")
    ap.add_argument("--name", required=True, choices=["ocs", "ods"])
    ap.add_argument("--file", required=True, help="服务端 obs/ 下已存在的 faststart H.264 文件名")
    ap.add_argument("--tv", default=TV_DEFAULT)
    ap.add_argument("--docker-container", default="", help="可选：用于检查 server.log 的容器名")
    ap.add_argument("--timeout", type=float, default=25.0)
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    s = requests.Session()
    s.trust_env = False
    out = {"base": args.base, "name": args.name, "file": args.file,
           "tv": args.tv, "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    checks = {}

    def get(path, timeout=8):
        r = s.get(args.base + path, timeout=timeout)
        r.raise_for_status()
        return r.json()

    # 1) 重建后 env：身份/公网地址/TV 注册表源/HLS 参数都必须在
    env = get("/api/env-check")
    out["env"] = env
    checks["env_server_name"] = env.get("OCS_SERVER_NAME") == args.name
    checks["env_public_base"] = bool(env.get("OCS_PUBLIC_BASE"))
    checks["env_tv_registry"] = env.get("OCS_TV_PUBLIC_BASE") == "https://ocs.dimond.top"
    checks["env_hls"] = env.get("HLS_CRON_ENABLED") == "1" and env.get("HLS_TIMEOUT_SECONDS") == "180"

    # 2) health / net
    checks["health"] = get("/health").get("status") == "ok"
    net = get("/api/net")
    out["net"] = net
    checks["net_name"] = net.get("name") == args.name
    checks["net_lan"] = (net.get("lan_base") or "").startswith("http://192.168.8.114:")

    # 3) 电视在线 + 注册表（冷启动时允许 false，但不能崩）
    out["status_before"] = get("/api/cast/status")
    out["registry"] = get("/api/tv/registry")

    # 4) 投屏开始
    t0 = time.time()
    cast = s.post(args.base + "/api/cast", json={"file": args.file}, timeout=args.timeout).json()
    out["cast"] = cast
    checks["cast_pushed"] = cast.get("pushed") is True
    checks["cast_tv_ip"] = cast.get("tv_ip") == "192.168.8.203"
    want_base = net.get("lan_base", "").rstrip("/")
    checks["cast_base_lan"] = (cast.get("base") or "").rstrip("/") == want_base
    seq = int(cast.get("seq") or 0)

    # 5) ack：电视播放器拿到第一帧才回执
    acked = False
    deadline = time.time() + args.timeout
    while time.time() < deadline:
        st = get("/api/cast/status", timeout=6)
        if int(st.get("acked") or 0) >= seq:
            acked = True
            out["status_after_ack"] = st
            break
        time.sleep(0.25)
    checks["cast_acked"] = acked
    out["acked_elapsed"] = round(time.time() - t0, 2) if acked else None

    # 6) TV /state 真正在播同名文件
    tv_state = s.get(args.tv + "/state", timeout=4).json()
    out["tv_state"] = tv_state
    checks["tv_playing"] = tv_state.get("playing") is True and tv_state.get("name") == args.file

    # 7) 停止
    stop = s.post(args.base + "/api/cast", json={"file": ""}, timeout=args.timeout).json()
    out["stop"] = stop
    checks["stop_pushed"] = stop.get("pushed") is True
    stopped = False
    deadline = time.time() + 8
    final = None
    while time.time() < deadline:
        final = s.get(args.tv + "/state", timeout=4).json()
        if not final.get("playing"):
            stopped = True
            break
        time.sleep(0.25)
    out["tv_state_after_stop"] = final
    checks["tv_stopped"] = stopped

    # 8) 日志里有 base=，下次回归能直接分类「没收到 / base 错 / 拉不到」
    if args.docker_container:
        try:
            log = subprocess.run(
                ["docker", "exec", args.docker_container, "grep", "-a", "play base=",
                 "/home/agent/.claude/workspace/project/logs/server.log"],
                capture_output=True, text=True, timeout=10).stdout.strip().splitlines()
            out["log_play_base"] = log[-1] if log else ""
            checks["log_base"] = bool(log and args.file in log[-1] and want_base in log[-1])
        except Exception as exc:
            out["log_error"] = str(exc)
            checks["log_base"] = False
    else:
        checks["log_base"] = None

    out["checks"] = checks
    out["ok"] = all(v for v in checks.values() if v is not None)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=2)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
