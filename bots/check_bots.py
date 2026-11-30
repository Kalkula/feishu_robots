#!/usr/bin/env python3
"""检查所有机器人实例的配置完整度（不打印任何密钥内容）。

用法：python3 bots/check_bots.py
"""
from __future__ import annotations

from pathlib import Path

from dotenv import dotenv_values

from init_bots import BOTS_DIR, ROLE_PRESETS


def status_of(values: dict) -> tuple[str, str]:
    """返回 (状态标记, 说明)。

    模型已由 config/model_plans.yaml 的共享方案统一管理、API key 集中在根 .env，
    因此实例是否可启动只取决于飞书凭证是否填好（与 botctl.sh 的 is_ready 一致）。
    """
    app_id = (values.get("FEISHU_APP_ID") or "").strip()
    secret = (values.get("FEISHU_APP_SECRET") or "").strip()

    if app_id and secret:
        return "READY", "飞书凭证齐全（模型由共享方案管理）"
    return "NO_FEISHU", "缺飞书 App ID/Secret"


def main() -> None:
    print(f"{'角色':<12}{'实例名':<20}{'状态':<12}{'说明'}")
    print("-" * 88)
    ready = 0
    for preset in ROLE_PRESETS:
        role, name = preset[0], preset[1]
        env_file = BOTS_DIR / role / ".env"
        if not env_file.exists():
            print(f"{role:<12}{name:<20}{'MISSING':<12}配置文件不存在，运行 init_bots.py")
            continue
        v = dotenv_values(env_file)
        st, desc = status_of(v)
        if st == "READY":
            ready += 1
        print(f"{role:<12}{name:<20}{st:<12}{desc}")
    print("-" * 88)
    print(f"可启动（READY）：{ready}/{len(ROLE_PRESETS)}")
    if ready == 0:
        print("提示：用 bots/setup_credentials.py 一次性导入飞书凭证，或手动填 bots/<角色>/.env。")
    gap = len(ROLE_PRESETS) - ready
    if gap > 0:
        print(f"提示：还有 {gap} 个机器人缺飞书凭证。API key 只需在项目根 .env 填一次。")


if __name__ == "__main__":
    main()
