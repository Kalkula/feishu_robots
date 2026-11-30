#!/usr/bin/env python3
"""批量导入 12 个机器人的飞书凭证（一次填写，自动写入全部实例配置）。

背景：飞书里「一个机器人 = 一个企业自建应用」，所以每个角色都要在飞书开放平台
建一个独立应用，各有自己的 App ID / App Secret。本工具把你收集到的 12 组凭证
一次性写进 bots/<角色>/.env，省去逐个手工编辑；并可按角色自动生成/拉取 open_id。

凭证文件格式（纯文本，每行一个角色，字段用空白或逗号分隔，# 开头为注释）：
    assistant  cli_xxxx  your_secret_xxxx
    product    cli_yyyy  your_secret_yyyy
    ...

用法：
    python3 bots/setup_credentials.py --template            # 生成填写模板 credentials.txt
    python3 bots/setup_credentials.py --preview creds.txt   # 预演校验，不写入
    python3 bots/setup_credentials.py creds.txt             # 写入配置
    python3 bots/setup_credentials.py creds.txt --fetch-openid  # 写入并自动拉取 open_id

安全说明：
  - 本工具不会打印任何 App Secret / API key 的完整内容；
  - 写入的 .env 权限设为 600；
  - credentials.txt 含明文密钥，用完请删除或加入 .gitignore。
"""
from __future__ import annotations

import argparse
import re
import stat
import sys
from pathlib import Path

from dotenv import dotenv_values

from init_bots import BOTS_DIR, ROLE_PRESETS

VALID_ROLES = [p[0] for p in ROLE_PRESETS]
ROLE_NAMES = {p[0]: p[1] for p in ROLE_PRESETS}
TEMPLATE_FILE = Path(__file__).resolve().parent / "credentials.txt"


def mask(value: str) -> str:
    """脱敏展示：只显示前后各 4 位。"""
    value = (value or "").strip()
    if not value:
        return "<空>"
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}{'*' * (len(value) - 8)}{value[-4:]}"


def parse_credentials(path: Path) -> tuple[dict[str, tuple[str, str]], list[str]]:
    """解析凭证文件，返回 (role -> (app_id, secret), 错误列表)。"""
    result: dict[str, tuple[str, str]] = {}
    errors: list[str] = []
    if not path.exists():
        return result, [f"文件不存在：{path}"]

    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        # 支持空白、逗号、制表符分隔
        parts = [p for p in re.split(r"[\s,]+", line) if p]
        if len(parts) < 3:
            errors.append(f"第 {lineno} 行字段不足（应为：角色 AppID AppSecret）：{line[:40]}")
            continue
        role, app_id, secret = parts[0], parts[1], parts[2]
        if role not in VALID_ROLES:
            errors.append(f"第 {lineno} 行角色「{role}」无效，可用：{', '.join(VALID_ROLES)}")
            continue
        if role in result:
            errors.append(f"第 {lineno} 行角色「{role}」重复")
            continue
        if not app_id.startswith("cli_"):
            errors.append(f"第 {lineno} 行 App ID 格式异常（应以 cli_ 开头）：{mask(app_id)}")
        result[role] = (app_id, secret)
    return result, errors


def write_env(role: str, app_id: str, secret: str, open_id: str = "") -> bool:
    """把凭证写入 bots/<role>/.env，保留其他字段，权限 600。返回是否成功。"""
    env_file = BOTS_DIR / role / ".env"
    if not env_file.exists():
        print(f"  [跳过] {role}: 配置文件不存在，请先运行 init_bots.py")
        return False
    lines = env_file.read_text(encoding="utf-8").splitlines()
    replacements = {
        "FEISHU_APP_ID": app_id,
        "FEISHU_APP_SECRET": secret,
    }
    if open_id:
        replacements["FEISHU_BOT_OPEN_ID"] = open_id
    out = []
    seen = set()
    for ln in lines:
        key = ln.split("=", 1)[0].strip() if "=" in ln else ""
        if key in replacements:
            out.append(f"{key}={replacements[key]}")
            seen.add(key)
        else:
            out.append(ln)
    # 若原文件缺字段则补上
    for key, val in replacements.items():
        if key not in seen:
            out.append(f"{key}={val}")
    env_file.write_text("\n".join(out) + "\n", encoding="utf-8")
    env_file.chmod(stat.S_IRUSR | stat.S_IWUSR)  # 600
    return True


def fetch_open_id(app_id: str, secret: str) -> str:
    """用凭证换取机器人 open_id；失败返回空串（留空启动时会自动获取）。"""
    try:
        import json
        import urllib.request

        def post(url: str, payload: dict) -> dict:
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:  # nosec B310 - 固定 https 官方域名
                return json.loads(resp.read().decode("utf-8"))

        token_data = post(
            "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
            {"app_id": app_id, "app_secret": secret},
        )
        token = token_data.get("tenant_access_token", "")
        if not token:
            return ""
        req = urllib.request.Request(
            "https://open.feishu.cn/open-apis/bot/v3/info",
            headers={"Authorization": f"Bearer {token}"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:  # nosec B310
            info = json.loads(resp.read().decode("utf-8"))
        return ((info.get("bot") or {}).get("open_id") or "").strip()
    except Exception:
        return ""


def make_template() -> None:
    if TEMPLATE_FILE.exists():
        print(f"模板已存在，未覆盖：{TEMPLATE_FILE}")
    else:
        lines = [
            "# 飞书凭证填写模板",
            "# 每行：角色  App ID  App Secret       （用空格或逗号分隔；# 开头为注释）",
            "# 从飞书开放平台 https://open.feishu.cn/app 各应用的「凭证与基础信息」页复制。",
            "# 用完请删除本文件——它含明文密钥。",
            "",
        ]
        for role in VALID_ROLES:
            lines.append(f"{role:<12} cli_你的{role}应用ID  你的{role}应用密钥   # {ROLE_NAMES[role]}")
        TEMPLATE_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
        TEMPLATE_FILE.chmod(stat.S_IRUSR | stat.S_IWUSR)  # 600
        print(f"已生成模板：{TEMPLATE_FILE}（权限 600）")
    print("填好后运行：python3 bots/setup_credentials.py --preview bots/credentials.txt")
    print("确认无误再运行：python3 bots/setup_credentials.py bots/credentials.txt")


def main() -> None:
    ap = argparse.ArgumentParser(description="批量导入机器人飞书凭证")
    ap.add_argument("file", nargs="?", help="凭证文本文件（每行：角色 AppID AppSecret）")
    ap.add_argument("--template", action="store_true", help="生成填写模板 credentials.txt")
    ap.add_argument("--preview", action="store_true", help="只校验和预演，不写入")
    ap.add_argument("--fetch-openid", action="store_true", help="写入后自动从飞书拉取机器人 open_id")
    args = ap.parse_args()

    if args.template:
        make_template()
        return

    if not args.file:
        ap.error("请提供凭证文件，或用 --template 生成模板")

    creds, errors = parse_credentials(Path(args.file).expanduser())
    if errors:
        print("凭证文件有问题，未做任何写入：")
        for e in errors:
            print(f"  - {e}")
        sys.exit(1)
    if not creds:
        print("凭证文件为空或未填任何角色，未做任何写入。")
        sys.exit(1)

    missing = [r for r in VALID_ROLES if r not in creds]
    mode = "预演（不写入）" if args.preview else "写入"
    print(f"{mode}：{len(creds)}/{len(VALID_ROLES)} 个角色")
    if missing:
        print(f"未填写（将保持原样）：{', '.join(missing)}")
    print("-" * 70)
    for role, (app_id, secret) in creds.items():
        print(f"  {role:<12} {ROLE_NAMES[role]:<20} AppID={mask(app_id)} Secret={mask(secret)}")

    if args.preview:
        print("-" * 70)
        print("预演完成，未修改任何文件。确认无误后去掉 --preview 重跑。")
        return

    print("-" * 70)
    ok = 0
    for role, (app_id, secret) in creds.items():
        open_id = ""
        if args.fetch_openid:
            open_id = fetch_open_id(app_id, secret)
            tag = "OK" if open_id else "失败(留空,启动时自动获取)"
            print(f"  {role:<12} 拉取 open_id：{tag}")
        if write_env(role, app_id, secret, open_id):
            ok += 1
            print(f"  {role:<12} 已写入 bots/{role}/.env" + ("（含 open_id）" if open_id else ""))
    print("-" * 70)
    print(f"完成：{ok}/{len(creds)} 个实例配置已更新（权限 600）。")
    print("下一步：把每个机器人拉进同一个群，然后 ./botctl.sh start-all")
    if not args.fetch_openid:
        print("提示：open_id 留空即可，机器人启动时会自动获取；也可加 --fetch-openid 提前拉取。")


if __name__ == "__main__":
    main()
