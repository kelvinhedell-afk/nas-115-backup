#!/bin/bash
# 立刻在后台跑一轮主同步（不改定时任务）。等价于网页里的「立即同步」。
# 旧实现调用 CD2 路线脚本（已随 CD2 方案一起移除）；这里改成官方接口直传版本。
ROOT="$(cd "$(dirname "$0")" && pwd)"
PY="$ROOT/.venv/bin/python"
[ -x "$PY" ] || PY=python3
mkdir -p "$ROOT/logs" "$ROOT/state"
nohup "$PY" "$ROOT/sync_direct.py" >> "$ROOT/logs/first-run.out" 2>&1 &
sleep 2
echo "已在后台启动（PID $!）。日志：$ROOT/logs/first-run.out"
echo "当天日志：$ROOT/logs/sync-$(date +%Y%m%d).log"
echo "看进度：网页「运行中心」，或 GET /api/progress"
