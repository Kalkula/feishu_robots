#!/usr/bin/env python3
"""校验各机器人飞书应用是否已开通 feishu_permissions.json 里的权限。

用法（在项目根目录执行）：
    python3 tools/check_feishu_scopes.py            # 检查 bots/*/.env 里的全部应用
    python3 tools/check_feishu_scopes.py --bot product
    python3 tools/check_feishu_scopes.py --strict   # 有缺失时退出码 1，适合发布前卡点

说明：
- 只读取，不修改任何权限。
- 已知未开通的权限会在「权限管理 → 批量导入」上传 feishu_permissions.json 时补齐，
  导入后需要重新发布应用版本才会生效，再跑一遍本脚本即可确认。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import requests

BASE = "https://open.feishu.cn/open-apis"
ROOT = Path(__file__).resolve().parents[1]
DEFAULT_JSON = ROOT / "bots" / "feishu_permissions.json"
BOTS_DIR = ROOT / "bots"


def parse_env(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        env[key.strip()] = value.strip().strip("'\"")
    return env


def load_required(path: Path) -> list[str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    tenant = ((data.get("scopes") or {}).get("tenant")) or []
    if not isinstance(tenant, list) or not tenant:
        raise SystemExit(f"❌ {path} 里没有 scopes.tenant 列表")
    seen: list[str] = []
    for scope in tenant:
        if not isinstance(scope, str) or not scope.strip():
            raise SystemExit(f"❌ {path} 里有非法 scope：{scope!r}")
        if scope not in seen:
            seen.append(scope)
    return seen


def tenant_token(app_id: str, app_secret: str) -> str:
    resp = requests.post(
        f"{BASE}/auth/v3/tenant_access_token/internal",
        json={"app_id": app_id, "app_secret": app_secret},
        timeout=10,
    )
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"获取 tenant_access_token 失败：{data.get('msg')}")
    return str(data["tenant_access_token"])


def granted_scopes(token: str) -> set[str]:
    resp = requests.get(
        f"{BASE}/application/v6/scopes",
        headers={"Authorization": f"Bearer {token}"},
        timeout=10,
    )
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"查询应用权限失败：{data.get('msg')}")
    scopes = ((data.get("data") or {}).get("scopes")) or []
    return {s.get("scope_name") for s in scopes if s.get("grant_status") == 1}


def main() -> int:
    parser = argparse.ArgumentParser(description="校验飞书应用权限开通情况")
    parser.add_argument("--json", default=str(DEFAULT_JSON), help="权限清单 JSON")
    parser.add_argument("--bot", help="只检查某个角色（bots/<角色>/.env）")
    parser.add_argument("--strict", action="store_true", help="有缺失时退出码 1")
    args = parser.parse_args()

    required = load_required(Path(args.json))
    print(f"📋 权限清单：{args.json}（{len(required)} 项）\n")

    if args.bot:
        env_files = [BOTS_DIR / args.bot / ".env"]
    else:
        env_files = sorted(BOTS_DIR.glob("*/.env"))

    missing_apps = 0
    checked = 0
    for env_file in env_files:
        role = env_file.parent.name
        env = parse_env(env_file)
        app_id = env.get("FEISHU_APP_ID", "")
        app_secret = env.get("FEISHU_APP_SECRET", "")
        if not app_id or not app_secret:
            print(f"  ⚪ {role:<10} 未配置凭证，跳过")
            continue
        checked += 1
        try:
            token = tenant_token(app_id, app_secret)
            granted = granted_scopes(token)
        except Exception as exc:  # noqa: BLE001
            print(f"  ⚠️  {role:<10} 查询失败：{exc}")
            continue
        missing = [s for s in required if s not in granted]
        if missing:
            missing_apps += 1
            print(f"  ❌ {role:<10} 缺 {len(missing)} 项：{', '.join(missing)}")
        else:
            print(f"  ✅ {role:<10} 全部开通")

    print()
    if checked == 0:
        print("没有可检查的应用（bots/*/.env 里没有 FEISHU_APP_ID / FEISHU_APP_SECRET）")
        return 0
    if missing_apps:
        print(f"共检查 {checked} 个应用，{missing_apps} 个有缺失。")
        print("修复：开放平台 → 应用 → 权限管理 → 批量导入 → 选择 feishu_permissions.json → 发布新版本。")
        return 1 if args.strict else 0
    print(f"共检查 {checked} 个应用，全部已开通所需权限 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
