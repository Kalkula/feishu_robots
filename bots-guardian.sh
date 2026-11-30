#!/bin/bash
# 12 个飞书机器人的看护进程：开机自启 + 每 30s 巡检，掉线自动拉起 + 日志轮转 + 用量快照
set -u
ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT" || exit 1
LOG="$ROOT/logs/guardian.log"
USAGE_LOG="$ROOT/logs/usage.log"
mkdir -p "$ROOT/logs"
log() { echo "[$(date '+%F %T')] $*" >>"$LOG"; }

log "guardian 启动 (pid $$)"
tick=0
while true; do
  out=$(./botctl.sh start-all 2>&1)
  started=$(printf '%s\n' "$out" | grep "已后台启动" | grep -vc '^\[supervisor\]')
  [ "$started" -gt 0 ] && log "巡检发现掉线，已拉起 $started 个机器人"
  printf '%s\n' "$out" | grep -q '^\[supervisor\] 已后台启动' && log "supervisor 已拉起（圆桌编排）"
  printf '%s\n' "$out" | grep -q '\[supervisor\] 启动失败' && log "⚠️ supervisor 启动失败，见 logs/supervisor.log"

  # 每 20 个周期（约 10 分钟）把实时用量快照写进 logs/usage.log
  if [ $((tick % 20)) -eq 0 ]; then
    line=$(./botctl.sh usage --session --brief 2>/dev/null)
    [ -n "$line" ] && echo "[$(date '+%F %T')] $line" >>"$USAGE_LOG"
  fi
  # 每 2880 个周期（约 24 小时）检查一次价格表时效，过期则在日志里提醒
  if [ $((tick % 2880)) -eq 0 ]; then
    chk=$(./botctl.sh usage price 2>/dev/null | grep -E '✅|⚠️' | head -1)
    [ -n "$chk" ] && echo "[$(date '+%F %T')] 价格表检查：$chk" >>"$USAGE_LOG"
  fi
  tick=$((tick + 1))

  # 日志轮转：单个文件超 20MB 清空
  for f in "$ROOT"/logs/*.log; do
    [ -f "$f" ] || continue
    sz=$(stat -f%z "$f" 2>/dev/null || echo 0)
    if [ "$sz" -gt 20971520 ]; then : >"$f"; log "轮转日志 $(basename "$f")"; fi
  done
  sleep 30
done
