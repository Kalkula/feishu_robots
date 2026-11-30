#!/usr/bin/env bash
# 多机器人后台常驻管理脚本（手动控制，不注册开机自启）
#
# 用法：
#   ./botctl.sh status              查看所有机器人状态（配置 + 运行）
#   ./botctl.sh start <role>        后台启动一个机器人（如 layout）
#   ./botctl.sh stop <role>         停止一个机器人
#   ./botctl.sh restart <role>      重启一个机器人
#   ./botctl.sh logs <role>         查看某机器人日志（tail）
#   ./botctl.sh follow <role>       实时跟踪某机器人日志
#   ./botctl.sh start-all           启动所有【配置齐全】的机器人
#   ./botctl.sh stop-all            停止所有正在运行的机器人
#   ./botctl.sh roles               列出所有可用角色/实例名
#   ./botctl.sh plan                查看当前模型方案
#   ./botctl.sh plan <方案>         切换方案（cn 全国产 / gemini 混合）
#   ./botctl.sh plans               列出所有可用方案
#   ./botctl.sh usage [窗口]         查看 token 用量与费用统计（--today/--week/--month/--all）
#   ./botctl.sh usage --role <角色>  只看某个角色
#   ./botctl.sh usage --json         以 JSON 输出（给看板/程序用）
#   ./botctl.sh usage price          核对已配置模型的价格覆盖与时效（--all 看全表）
#   ./botctl.sh usage --rounds       每轮费用估算（各角色平均每次调用费用）
#   ./botctl.sh usage estimate --model <模型> --in <N> --out <M>   试算单次调用费用
#   ./botctl.sh supervisor-start     启动圆桌编排进程（supervisor，端口 8901）
#   ./botctl.sh supervisor-stop      停止 supervisor
#   ./botctl.sh supervisor-status    查看 supervisor 状态

set -u

ROOT="$(cd "$(dirname "$0")" && pwd)"
BOTS_DIR="$ROOT/bots"
RUN_DIR="$ROOT/run"
LOG_DIR="$ROOT/logs"

mkdir -p "$RUN_DIR" "$LOG_DIR"

# 自动挑选装有依赖的 Python
find_python() {
  local candidates=(
    "/Users/qinyzh/.workbuddy/binaries/python/versions/3.13.12/bin/python3"
    "$(command -v python3 2>/dev/null)"
  )
  local p
  for p in "${candidates[@]}"; do
    if [ -n "$p" ] && [ -x "$p" ] && "$p" -c "import lark_oapi, openai, dotenv, yaml, requests" >/dev/null 2>&1; then
      echo "$p"
      return 0
    fi
  done
  return 1
}

# 角色清单与实例名（与 bots/init_bots.py 保持一致）
ROLES=(assistant market product layout pex signoff pdk support yield ui demo debug rdlead)
NAMES=("EDA产品助理" "竞品市场分析师" "产品工程师" "版图工具专家" "寄生后仿专家" "签核工具专家" "PDK工艺专家" "客户支持专家" "良率数据专家" "UI交互设计师" "Demo研发工程师" "模拟设计Debug工程师" "研发技术负责人")

name_of() {
  local target="$1" i
  for i in "${!ROLES[@]}"; do
    if [ "${ROLES[$i]}" = "$target" ]; then echo "${NAMES[$i]}"; return; fi
  done
  echo "$target"
}

valid_role() {
  local target="$1" r
  for r in "${ROLES[@]}"; do [ "$r" = "$target" ] && return 0; done
  return 1
}

# 配置是否齐全：实例只需飞书凭证（模型/key 由共享方案系统 + 根 .env 集中提供）
is_ready() {
  local role="$1"
  local env_file="$BOTS_DIR/$role/.env"
  [ -f "$env_file" ] || return 1
  "$PYTHON_BIN" - "$env_file" <<'PY' >/dev/null 2>&1
import sys
from dotenv import dotenv_values
v = dotenv_values(sys.argv[1])
need = ["FEISHU_APP_ID", "FEISHU_APP_SECRET"]
sys.exit(0 if all((v.get(k) or "").strip() for k in need) else 1)
PY
}

# ---- 模型方案管理 ----
do_plan() {
  cd "$ROOT" || return 1
  if [ "$#" -eq 0 ] || [ "$1" = "status" ]; then
    "$PYTHON_BIN" -c "from src.plan import PlanManager; print(PlanManager().status_text())"
  else
    "$PYTHON_BIN" -c "from src.plan import PlanManager; ok,t=PlanManager().switch('$1'); print(('✅ ' if ok else '⚠️ ')+t); raise SystemExit(0 if ok else 1)"
  fi
}

do_plans() {
  cd "$ROOT" || return 1
  "$PYTHON_BIN" - <<'PY'
from src.plan import PlanManager
pm = PlanManager()
cur = pm.current_plan()
print("可用模型方案：")
for k, name in pm.available_plans():
    mark = " ← 当前" if k == cur else ""
    print(f"  {k:8} {name}{mark}")
PY
}

do_usage() {
  cd "$ROOT" || return 1
  "$PYTHON_BIN" -m src.usage "$@"
}

# ---- supervisor（多机器人圆桌编排） ----
SUPERVISOR_PID="$RUN_DIR/supervisor.pid"
SUPERVISOR_PORT="${SUPERVISOR_PORT:-8901}"

supervisor_pid() {
  [ -f "$SUPERVISOR_PID" ] || return 1
  local pid
  pid=$(cat "$SUPERVISOR_PID" 2>/dev/null)
  [ -n "$pid" ] || return 1
  kill -0 "$pid" 2>/dev/null && echo "$pid" || return 1
}

do_supervisor_start() {
  local running
  running=$(supervisor_pid 2>/dev/null)
  if [ -n "$running" ]; then
    echo "[supervisor] 已在运行（PID ${running}，端口 ${SUPERVISOR_PORT}）"
    return 0
  fi
  cd "$ROOT" || return 1
  local clean_no_proxy="localhost,127.0.0.1,::1,.feishu.cn,.larksuite.com,open.feishu.cn,api.tokenplus.cn,api.deepseek.com,.moonshot.cn,generativelanguage.googleapis.com,.bigmodel.cn"
  SUPERVISOR_PORT="$SUPERVISOR_PORT" PYTHONUNBUFFERED=1 \
    NO_PROXY="$clean_no_proxy" no_proxy="$clean_no_proxy" \
    HTTP_PROXY= HTTPS_PROXY= ALL_PROXY= http_proxy= https_proxy= all_proxy= \
    nohup "$PYTHON_BIN" supervisor.py >>"$LOG_DIR/supervisor.log" 2>&1 < /dev/null &
  echo $! >"$SUPERVISOR_PID"
  sleep 1
  if supervisor_pid >/dev/null 2>&1; then
    echo "[supervisor] 已后台启动（PID $(cat "$SUPERVISOR_PID")，端口 ${SUPERVISOR_PORT}），日志：$LOG_DIR/supervisor.log"
  else
    echo "[supervisor] 启动失败，请查看日志：$LOG_DIR/supervisor.log"
    return 1
  fi
}

do_supervisor_stop() {
  local pid
  pid=$(supervisor_pid 2>/dev/null)
  if [ -z "$pid" ]; then
    echo "[supervisor] 未在运行"
    rm -f "$SUPERVISOR_PID"
    return 0
  fi
  kill "$pid" 2>/dev/null
  local i=0
  while kill -0 "$pid" 2>/dev/null && [ "$i" -lt 15 ]; do sleep 0.2; i=$((i+1)); done
  kill -0 "$pid" 2>/dev/null && kill -9 "$pid" 2>/dev/null
  rm -f "$SUPERVISOR_PID"
  echo "[supervisor] 已停止（PID ${pid}）"
}

do_supervisor_status() {
  local pid
  pid=$(supervisor_pid 2>/dev/null)
  if [ -n "$pid" ]; then
    printf "[supervisor] 运行中（PID %s，端口 %s）\n" "$pid" "$SUPERVISOR_PORT"
    "$PYTHON_BIN" -c "from src.roundtable import health; print('  /health:', health())" 2>/dev/null
  else
    echo "[supervisor] 未运行（圆桌模式不可用；单机器人头脑风暴不受影响）"
  fi
}

pid_of() {
  local role="$1" pf="$RUN_DIR/$role.pid"
  [ -f "$pf" ] || return 1
  local pid
  pid=$(cat "$pf" 2>/dev/null)
  [ -n "$pid" ] || return 1
  kill -0 "$pid" 2>/dev/null && echo "$pid" || return 1
}

do_start() {
  local role="$1"
  valid_role "$role" || { echo "未知角色：${role}（用 ./botctl.sh roles 查看）"; return 1; }
  local running
  running=$(pid_of "$role" 2>/dev/null)
  if [ -n "$running" ]; then
    echo "[$role] 已在运行（PID ${running}）"
    return 0
  fi
  if ! is_ready "$role"; then
    echo "[$role] 配置未齐全，无法启动。请先填 bots/$role/.env 的飞书凭证与模型配置。"
    return 1
  fi
  local log_file="$LOG_DIR/$role.log"
  # nohup + < /dev/null 完全脱离终端，关掉终端后仍常驻（普通终端下有效）
  cd "$ROOT" || return 1
  # 清洗代理变量：从带 Clash/代理的终端里启动时，子进程会继承 HTTP_PROXY，
  # 导致访问 api.tokenplus.cn 被绕到本地代理上超时；这里显式清空，
  # NO_PROXY 里也带上模型服务商域名，双保险。
  local clean_no_proxy="localhost,127.0.0.1,::1,.feishu.cn,.larksuite.com,open.feishu.cn,api.tokenplus.cn,api.deepseek.com,.moonshot.cn,generativelanguage.googleapis.com,.bigmodel.cn"
  BOT_ENV_FILE="bots/$role/.env" PYTHONUNBUFFERED=1 \
    NO_PROXY="$clean_no_proxy" no_proxy="$clean_no_proxy" \
    HTTP_PROXY= HTTPS_PROXY= ALL_PROXY= http_proxy= https_proxy= all_proxy= \
    nohup "$PYTHON_BIN" main.py >>"$log_file" 2>&1 < /dev/null &
  echo $! >"$RUN_DIR/$role.pid"
  sleep 1
  local pid
  pid=$(pid_of "$role" 2>/dev/null)
  if [ -n "$pid" ]; then
    echo "[$role] 已后台启动（PID ${pid}），日志：${log_file}"
  else
    echo "[$role] 启动失败，请查看日志：${log_file}"
    return 1
  fi
}

do_stop() {
  local role="$1"
  valid_role "$role" || { echo "未知角色：$role"; return 1; }
  local pid
  pid=$(pid_of "$role" 2>/dev/null)
  if [ -z "$pid" ]; then
    echo "[$role] 未在运行"
    rm -f "$RUN_DIR/$role.pid"
    return 0
  fi
  kill "$pid" 2>/dev/null
  local i=0
  while kill -0 "$pid" 2>/dev/null && [ "$i" -lt 10 ]; do sleep 0.3; i=$((i+1)); done
  if kill -0 "$pid" 2>/dev/null; then
    kill -9 "$pid" 2>/dev/null
  fi
  rm -f "$RUN_DIR/$role.pid"
  echo "[$role] 已停止（PID ${pid}）"
}

do_status() {
  printf "%-12s %-16s %-10s %-10s %s\n" "角色" "实例名" "配置" "状态" "PID"
  printf "%s\n" "------------------------------------------------------------------------"
  local role ready pid running
  for role in "${ROLES[@]}"; do
    if is_ready "$role"; then ready="齐全"; else ready="待填"; fi
    pid=$(pid_of "$role" 2>/dev/null)
    if [ -n "$pid" ]; then running="运行中"; else running="停止"; pid="-"; fi
    printf "%-12s %-16s %-10s %-10s %s\n" "$role" "$(name_of "$role")" "$ready" "$running" "$pid"
  done
  printf "%s\n" "------------------------------------------------------------------------"
  printf "说明：配置“待填”的机器人需在 bots/<角色>/.env 填好飞书凭证（模型已由共享方案统一管理）；\n"
  printf "      API key 只需在项目根 .env 填一次；用 ./botctl.sh plan 查看/切换模型方案。\n"
  printf "      多个机器人需是【多个不同的飞书应用】，全部加入同一个群。\n"
}

do_logs() {
  local role="$1" mode="${2:-tail}" log_file="$LOG_DIR/$role.log"
  valid_role "$role" || { echo "未知角色：$role"; return 1; }
  if [ ! -f "$log_file" ]; then echo "[$role] 暂无日志文件"; return 1; fi
  if [ "$mode" = "follow" ]; then tail -f "$log_file"; else tail -n 50 "$log_file"; fi
}

do_roles() {
  local role i
  for i in "${!ROLES[@]}"; do
    printf "  %-12s %s\n" "${ROLES[$i]}" "${NAMES[$i]}"
  done
}

# ---- 主流程 ----
if ! PYTHON_BIN=$(find_python); then
  echo "未找到装有依赖的 Python，请先 pip install -r requirements.txt"
  exit 1
fi
export PYTHON_BIN

action="${1:-status}"
case "$action" in
  status)   do_status ;;
  roles)    do_roles ;;
  plan)     shift; do_plan "$@" ;;
  plans)    do_plans ;;
  usage)    shift; do_usage "$@" ;;
  supervisor-start)  do_supervisor_start ;;
  supervisor-stop)   do_supervisor_stop ;;
  supervisor-status) do_supervisor_status ;;
  start)    [ $# -ge 2 ] || { echo "用法：$0 start <role>"; exit 1; }; do_start "$2" ;;
  stop)     [ $# -ge 2 ] || { echo "用法：$0 stop <role>"; exit 1; }; do_stop "$2" ;;
  restart)  [ $# -ge 2 ] || { echo "用法：$0 restart <role>"; exit 1; }; do_stop "$2"; do_start "$2" ;;
  logs)     [ $# -ge 2 ] || { echo "用法：$0 logs <role>"; exit 1; }; do_logs "$2" tail ;;
  follow)   [ $# -ge 2 ] || { echo "用法：$0 follow <role>"; exit 1; }; do_logs "$2" follow ;;
  start-all)
    local_failed=0
    do_supervisor_start >/dev/null || local_failed=1
    for r in "${ROLES[@]}"; do
      if is_ready "$r"; then do_start "$r" || local_failed=1; fi
    done
    echo "start-all 完成（含 supervisor；配置未齐全的机器人已跳过）"
    [ "$local_failed" -eq 0 ] || exit 1
    ;;
  stop-all)
    do_supervisor_stop
    for r in "${ROLES[@]}"; do do_stop "$r"; done
    ;;
  *)
    echo "用法：$0 {status|roles|plan [方案]|plans|start <role>|stop <role>|restart <role>|logs <role>|follow <role>|start-all|stop-all|usage|supervisor-start|supervisor-stop|supervisor-status}"
    exit 1
    ;;
esac
