#!/usr/bin/env python3
"""
飞书多角色 Agent —— 真实连通性一键验证工具

用法：
    python3 verify_live.py                 # 验证配置/飞书凭证/模型/长连接
    python3 verify_live.py --wait 20       # 长连接观察 20 秒
    python3 verify_live.py --skip-ws       # 只验证凭证和模型，不拉起长连接

它会依次检查：
    [1/4] 配置完整性（是否还留着占位符）
    [2/4] 飞书凭证：换取 tenant_access_token + 调 bot/v3/info 自动拿机器人 open_id
    [3/4] 大模型：发一条极简 chat 请求，验证 base_url / key / model
    [4/4] 长连接：真实拉起 main.py 并观察日志，确认连上飞书服务端

说明：本工具只做只读验证 + 发一条测试模型请求，不会改动你的 .env 或业务数据。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import requests
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent
TENANT_TOKEN_URL = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
BOT_INFO_URL = "https://open.feishu.cn/open-apis/bot/v3/info"

OK, FAIL, WARN, INFO = "[ OK ]", "[FAIL]", "[WARN]", "[INFO]"


def load_config() -> dict:
    """读取 .env；环境变量优先级高于文件。"""
    cfg = {k: (v or "").strip() for k, v in dotenv_values(ROOT / ".env").items()}
    for k in (
        "FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_BOT_OPEN_ID",
        "LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL", "LLM_TIMEOUT", "LOG_LEVEL",
    ):
        if os.getenv(k):
            cfg[k] = os.getenv(k).strip()
    return cfg


def is_placeholder(value: str) -> bool:
    v = (value or "").strip().lower()
    if not v:
        return True
    markers = ("xxx", "xxxx", "your_", "changeme", "placeholder", "replace_me", "填", "这里")
    return any(m in v for m in markers)


def headline(n: int, total: int, title: str) -> None:
    print(f"\n[{n}/{total}] {title}")
    print("-" * 58)


def check_config(cfg: dict) -> bool:
    headline(1, 4, "配置完整性")
    required = ["FEISHU_APP_ID", "FEISHU_APP_SECRET", "LLM_BASE_URL", "LLM_API_KEY"]
    all_ok = True
    for k in required:
        v = cfg.get(k, "")
        if is_placeholder(v):
            print(f"{FAIL} {k} 仍是占位符或未填写")
            all_ok = False
        else:
            shown = v if k == "LLM_BASE_URL" else f"{v[:6]}...{v[-4:]}" if len(v) > 12 else "***"
            print(f"{OK} {k} = {shown}")
    bot_id = cfg.get("FEISHU_BOT_OPEN_ID", "")
    if bot_id and not is_placeholder(bot_id):
        print(f"{OK} FEISHU_BOT_OPEN_ID = {bot_id}")
    else:
        print(f"{INFO} FEISHU_BOT_OPEN_ID 未填（程序会自动获取，不影响启动）")
    print(f"{OK} LLM_MODEL = {cfg.get('LLM_MODEL') or 'gpt-4o-mini'}")
    if not all_ok:
        print("\n请先在 .env 填好上面标记 FAIL 的项，再重新运行本工具。")
    return all_ok


def verify_feishu(cfg: dict) -> tuple[bool, str]:
    headline(2, 4, "飞书凭证（tenant_access_token + 机器人信息）")
    app_id, app_secret = cfg["FEISHU_APP_ID"], cfg["FEISHU_APP_SECRET"]
    try:
        r = requests.post(
            TENANT_TOKEN_URL,
            json={"app_id": app_id, "app_secret": app_secret},
            timeout=15,
        )
        data = r.json()
    except Exception as exc:  # noqa: BLE001
        print(f"{FAIL} 请求飞书 token 接口失败：{exc}")
        return False, ""
    if data.get("code") != 0:
        print(f"{FAIL} 换取 tenant_access_token 失败：code={data.get('code')} msg={data.get('msg')}")
        print("       常见原因：App ID / App Secret 填错，或复制时带了空格。")
        return False, ""
    token = data.get("tenant_access_token", "")
    print(f"{OK} tenant_access_token 获取成功（有效期 {data.get('expire', '?')} 秒）")

    try:
        r2 = requests.get(
            BOT_INFO_URL,
            headers={"Authorization": f"Bearer {token}"},
            timeout=15,
        )
        info = r2.json()
    except Exception as exc:  # noqa: BLE001
        print(f"{WARN} 获取机器人信息失败（不影响连接）：{exc}")
        return True, ""

    if info.get("code") == 0:
        bot = info.get("bot") or {}
        open_id = bot.get("open_id", "")
        print(f"{OK} 机器人信息：{bot.get('app_name', '?')} | open_id={open_id}")
        print(f"{INFO} 若需精确判断群内 @，可在 .env 填：FEISHU_BOT_OPEN_ID={open_id}")
        return True, open_id
    print(f"{WARN} 获取机器人信息返回 code={info.get('code')} msg={info.get('msg')}")
    print("       机器人能力可能未启用或未发布版本——这会影响 @ 判断，但不影响长连接本身。")
    return True, ""


def verify_llm(cfg: dict) -> bool:
    headline(3, 4, "大模型接口（OpenAI 兼容）")
    try:
        from openai import OpenAI
    except ImportError:
        print(f"{FAIL} 缺少 openai 包，请先 pip install -r requirements.txt")
        return False
    try:
        client = OpenAI(
            base_url=cfg["LLM_BASE_URL"],
            api_key=cfg["LLM_API_KEY"],
            timeout=float(cfg.get("LLM_TIMEOUT") or 30),
            max_retries=0,
        )
        resp = client.chat.completions.create(
            model=cfg.get("LLM_MODEL") or "gpt-4o-mini",
            messages=[{"role": "user", "content": "只回复：收到"}],
            max_tokens=64,
        )
        answer = (resp.choices[0].message.content or "").strip()
        print(f"{OK} 模型 {cfg.get('LLM_MODEL') or 'gpt-4o-mini'} 响应正常：{answer[:40]!r}")
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"{FAIL} 模型调用失败：{type(exc).__name__}: {exc}")
        print("       常见原因：API Key 错误、base_url 填错、模型名不存在、账户无额度或被墙。")
        return False


def verify_long_connection(wait_seconds: int) -> bool:
    headline(4, 4, f"长连接（真实拉起 main.py，观察 {wait_seconds} 秒）")
    if wait_seconds <= 0:
        print(f"{INFO} 已跳过（--skip-ws）")
        return True
    main_py = ROOT / "main.py"
    if not main_py.exists():
        print(f"{FAIL} 找不到 {main_py}")
        return False
    try:
        proc = subprocess.Popen(
            [sys.executable, str(main_py)],
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"{FAIL} 启动 main.py 失败：{exc}")
        return False

    output_lines: list[str] = []

    def reader() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            output_lines.append(line.rstrip())

    import threading
    t = threading.Thread(target=reader, daemon=True)
    t.start()

    deadline = time.monotonic() + wait_seconds
    crashed_early = False
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            crashed_early = True
            break
        time.sleep(0.3)

    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    t.join(timeout=2)

    joined = "\n".join(output_lines)
    print("       启动日志摘录：")
    for line in output_lines[:18]:
        print(f"       | {line}")

    error_signals = ("connect failed", "traceback", "authentication failed", "invalid app")
    has_error = any(s in joined.lower() for s in error_signals)
    if crashed_early:
        print(f"{FAIL} main.py 提前退出（退出码 {proc.returncode}），请看上面的日志")
        return False
    if has_error:
        print(f"{FAIL} 日志里出现连接/鉴权错误，请看上面的日志")
        return False
    print(f"{OK} 进程持续运行且无连接错误，长连接已建立（超时终止属正常）")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="飞书多角色 Agent 真实连通性验证")
    parser.add_argument("--wait", type=int, default=12, help="长连接观察秒数（默认 12）")
    parser.add_argument("--skip-ws", action="store_true", help="跳过长连接验证")
    args = parser.parse_args()

    print("=" * 58)
    print("飞书多角色 Agent —— 真实连通性验证")
    print("=" * 58)

    cfg = load_config()
    results: list[bool] = []

    if not check_config(cfg):
        print("\n结果：配置未就绪，验证中止。")
        return 2

    ok, _ = verify_feishu(cfg)
    results.append(ok)
    results.append(verify_llm(cfg))
    results.append(verify_long_connection(0 if args.skip_ws else args.wait))

    print("\n" + "=" * 58)
    passed = sum(results)
    print(f"验证结果：{passed}/{len(results)} 项通过")
    if passed == len(results):
        print("全部通过！运行 ./run.sh（或 python3 main.py）即可启动机器人。")
        return 0
    print("有项目未通过，请按上面 FAIL 的提示修正后重跑。")
    return 1


if __name__ == "__main__":
    sys.exit(main())
