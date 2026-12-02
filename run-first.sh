#!/bin/bash
# 以 root 身份立刻在后台跑一轮同步（定时任务照常在每天 03:00 运行）
ROOT="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$ROOT/logs" "$ROOT/state"
nohup /bin/bash "$ROOT/sync-to-115.sh" >> "$ROOT/logs/first-run.out" 2>&1 &
sleep 2
echo "已在后台启动。日志：$ROOT/logs/first-run.out"
echo "当天日志：$ROOT/logs/sync-$(date +%Y%m%d).log"
