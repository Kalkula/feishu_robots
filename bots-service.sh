#!/bin/bash
# 12 个飞书机器人的服务管理：开机自启 / 停止（自动汇报 token 费用）/ 状态
#   ./bots-service.sh install    安装开机自启（立即启动全部机器人，开始新服务期）
#   ./bots-service.sh uninstall  取消开机自启
#   ./bots-service.sh start      启动服务（开始新服务期）
#   ./bots-service.sh stop       停止服务并汇报本次服务期 token 消耗与费用
#   ./bots-service.sh restart    重启服务
#   ./bots-service.sh status     查看服务、机器人状态与实时用量
#   ./bots-service.sh usage      查看本次服务期用量明细
#   ./bots-service.sh logs       跟踪看护日志
set -u
ROOT="$(cd "$(dirname "$0")" && pwd)"
LABEL="com.feishu.robot.bots"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
UID_="$(id -u)"
GUARD="$ROOT/bots-guardian.sh"
SESSION_FILE="$ROOT/run/service.started"

mark_session() {
  mkdir -p "$ROOT/run"
  [ -f "$SESSION_FILE" ] || date +%s >"$SESSION_FILE"
}

usage_cmd() { ( cd "$ROOT" && ./botctl.sh usage "$@" ); }

write_plist() {
  mkdir -p "$HOME/Library/LaunchAgents" "$HOME/feishu_robot/logs"
  cat >"$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>$GUARD</string>
  </array>
  <key>WorkingDirectory</key><string>$ROOT</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>$HOME/feishu_robot/logs/guardian.stdout.log</string>
  <key>StandardErrorPath</key><string>$HOME/feishu_robot/logs/guardian.stderr.log</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>HOME</key><string>$HOME</string>
    <key>LANG</key><string>zh_CN.UTF-8</string>
    <key>NO_PROXY</key><string>localhost,127.0.0.1,::1,.feishu.cn,.larksuite.com,open.feishu.cn,api.tokenplus.cn,api.deepseek.com,.moonshot.cn,generativelanguage.googleapis.com,.bigmodel.cn</string>
    <key>no_proxy</key><string>localhost,127.0.0.1,::1,.feishu.cn,.larksuite.com,open.feishu.cn,api.tokenplus.cn,api.deepseek.com,.moonshot.cn,generativelanguage.googleapis.com,.bigmodel.cn</string>
    <key>HTTP_PROXY</key><string></string>
    <key>HTTPS_PROXY</key><string></string>
    <key>ALL_PROXY</key><string></string>
  </dict>
</dict>
</plist>
EOF
  chmod 644 "$PLIST"
}

case "${1:-status}" in
  install)
    chmod +x "$GUARD" "$0"
    write_plist
    mark_session
    launchctl bootout "gui/$UID_/$LABEL" 2>/dev/null
    launchctl bootstrap "gui/$UID_" "$PLIST" || { echo "bootstrap 失败"; exit 1; }
    echo "✅ 已安装开机自启：$LABEL"
    echo "   看护脚本：$GUARD"
    echo "   日志：$HOME/feishu_robot/logs/guardian.log"
    sleep 3; exec "$0" status
    ;;
  uninstall)
    launchctl bootout "gui/$UID_/$LABEL" 2>/dev/null
    rm -f "$PLIST"
    echo "✅ 已移除开机自启（$LABEL）"
    ;;
  start)
    [ -f "$PLIST" ] || write_plist
    mark_session
    launchctl bootstrap "gui/$UID_/" "$PLIST" 2>/dev/null
    launchctl enable "gui/$UID_/$LABEL" 2>/dev/null
    launchctl kickstart -k "gui/$UID_/$LABEL" 2>/dev/null || launchctl bootstrap "gui/$UID_" "$PLIST"
    echo "✅ 已启动（新服务期开始：$(date '+%Y-%m-%d %H:%M')）"
    ;;
  stop)
    had_session=0
    [ -f "$SESSION_FILE" ] && had_session=1
    launchctl bootout "gui/$UID_/$LABEL" 2>/dev/null && echo "已停止看护进程"
    "$ROOT/botctl.sh" stop-all >/dev/null 2>&1
    echo
    if [ "$had_session" -eq 1 ]; then
      echo "========== 本次服务期 Token 消耗与费用（按 config/pricing.yaml 实时结算） =========="
      stamp="$(date +%Y%m%d-%H%M%S)"
      out_file="$ROOT/logs/usage-$stamp.txt"
      if usage_cmd --session; then
        usage_cmd --session >"$out_file" 2>/dev/null || true
        echo
        echo "📄 明细已存档：$out_file"
      fi
      rm -f "$SESSION_FILE"
      echo
      echo "（本次服务期已结束；下次 start/install 重新计时）"
    else
      echo "（没有服务期记录，跳过用量汇报；如需历史数据用 ./botctl.sh usage）"
    fi
    ;;
  restart)
    "$0" stop; sleep 1; "$0" start
    ;;
  status)
    echo "=== 开机自启（launchd） ==="
    if launchctl print "gui/$UID_/$LABEL" >/dev/null 2>&1; then
      launchctl print "gui/$UID_/$LABEL" | grep -E "state|pid|last exit" | sed 's/^/  /'
    else
      echo "  未安装/未加载"
    fi
    echo
    "$ROOT/botctl.sh" status
    echo
    echo "=== Token 用量（实时） ==="
    usage_cmd --session --brief 2>/dev/null || echo "  （暂无服务期数据）"
    usage_cmd --all --brief 2>/dev/null | sed 's/^/  /'
    ;;
  usage)
    shift
    if [ $# -eq 0 ]; then usage_cmd --session; else usage_cmd "$@"; fi
    ;;
  logs)
    tail -f "$HOME/feishu_robot/logs/guardian.log" "$ROOT/logs/guardian.log" "$ROOT/logs/usage.log" "$ROOT/logs/supervisor.log" 2>/dev/null
    ;;
  *)
    sed -n '2,11p' "$0"; exit 1
    ;;
esac
