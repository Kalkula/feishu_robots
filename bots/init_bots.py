#!/usr/bin/env python3
"""生成各机器人实例的 .env 配置（幂等：已存在的 .env 不覆盖）。

用法：
    python3 bots/init_bots.py            # 生成所有缺失的机器人配置
    python3 bots/init_bots.py --role pex # 只生成指定角色

设计：
  - 模型方案（base_url / model / 平台）由 config/model_plans.yaml 统一管理，可在群里切全局方案；
  - ROLE_PRESETS 仅为本脚本生成实例 .env 时写入的「默认示例模型」，运行时以方案系统为准，可忽略；
  - 通用行为参数（超时/轮数/TTL 等）与 API key 从项目根 .env 读取（key 集中填一次，所有机器人共用）；
  - BOT_ROLE / BOT_NAME 由本脚本写入，标识该实例扮演的角色；
  - 飞书凭证默认留空（需为每个机器人新建飞书应用后填入）；
  - 幂等：已存在的 .env 不覆盖，避免重置已填好的凭证。
"""
from __future__ import annotations

import argparse
import os
import stat
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
BOTS_DIR = ROOT / "bots"
# 权限清单（唯一来源）：生成机器人实例时复制到每个 bots/<角色>/，方便建应用时直接批量导入
PERMISSIONS_FILE = BOTS_DIR / "feishu_permissions.json"

# 角色 key -> (实例名, base_url, model_id, 分配理由, api_key 平台提示)
# 按 2026-11 最新综合能力榜分层：gemini-4-neon(榜首) > hydrogen > kimi-k3.1-pro > deepseek-flash > glm-5.3。
# 最强模型给核心决策/创意角色；高频轻量用便宜快速档；Google 系走 OpenAI 兼容端点，其余走 tokenplus。
_TP = "https://api.tokenplus.cn/v1"
_GG = "https://generativelanguage.googleapis.com/v1beta/openai/"
_K_TP = "填 tokenplus 的 API key"
_K_GG = "填 Google AI Studio 的 API key"

ROLE_PRESETS: list[tuple[str, str, str, str, str, str]] = [
    ("assistant", "EDA产品助理",     _TP, "deepseek/deepseek-v4.1-flash-1017", "默认助理·最高频 → 最便宜快速 flash",           _K_TP),
    ("product",   "产品工程师",       _GG, "gemini-4-neon",                     "核心决策/PRD → 综合榜第一(最强)",             _K_GG),
    ("layout",    "版图工具专家",     _TP, "z-ai/glm-5.3",                       "版图工具·逻辑结构化 → 低成本档",              _K_TP),
    ("signoff",   "签核工具专家",     _TP, "z-ai/glm-5.3",                       "签核规则·严谨逻辑 → 低成本档",                _K_TP),
    ("pdk",       "PDK工艺专家",      _TP, "deepseek/deepseek-v4.1-flash-1017",  "工艺适配查询·高频 → 便宜快速",                _K_TP),
    ("ui",        "UI交互设计师",     _GG, "gemini-4-neon",                     "交互设计·创意理解 → 综合榜第一(最强)",       _K_GG),
    ("demo",      "Demo研发工程师",   _TP, "z-ai/glm-5.3",                       "脚本研发 → 低成本档",                         _K_TP),
    ("market",    "竞品市场分析师",   _GG, "gemini-4-hydrogen",                  "竞品查询·中频 → Google 快速日常档",           _K_GG),
    ("support",   "客户支持专家",     _GG, "gemini-4-hydrogen",                  "客户问答·高频 → Google 快速日常档",           _K_GG),
    ("pex",       "寄生后仿专家",     _TP, "moonshot-ai/kimi-k3.1-pro",          "精度基准·深度分析 → 开源旗舰(次强)",         _K_TP),
    ("yield",     "良率数据专家",     _TP, "moonshot-ai/kimi-k3.1-pro",          "硅后数据分析 → 开源旗舰(次强)",              _K_TP),
    ("debug",     "模拟设计Debug工程师", _TP, "moonshot-ai/kimi-k3.1-pro",       "前后仿根因定位·深度推理 → 开源旗舰(次强)",   _K_TP),
    ("rdlead",    "研发技术负责人",   _TP, "moonshot-ai/kimi-k3.1-pro",      "研发方案/可行性 + 架构算法把关 → Kimi K3.1 Pro", _K_TP),
]

ENV_TEMPLATE = """# ============================================================
# 机器人实例：{bot_name}（角色 key: {role}）
# 由 bots/init_bots.py 生成。飞书凭证需填入【新建的独立应用】的信息。
# 同一群里多个机器人 = 多个飞书应用，每个用各自的 App ID/Secret/OpenID。
# ============================================================

# ---- 该机器人扮演的角色（请勿改动，决定它的人设）----
BOT_ROLE={role}
BOT_NAME={bot_name}

# ---- 飞书凭证（必填：每个机器人一个独立自建应用）----
FEISHU_APP_ID=
FEISHU_APP_SECRET=
# 机器人 open_id：留空则启动时自动从飞书 REST 接口获取
FEISHU_BOT_OPEN_ID=

# ---- 模型配置 ----
# 说明：运行时实际使用的模型由 config/model_plans.yaml 的共享方案决定，
#       可在群里 @助理机器人 说「切换到 Gemini 方案」全局切换，无需重启。
#       以下 LLM_* 只是旧版兜底值（无方案系统时才用），API key 集中填在项目根 .env。
# 【示例模型／分配理由】{note}（示例平台：{key_hint}）
LLM_BASE_URL={base_url}
LLM_API_KEY=
LLM_MODEL={model}
LLM_TIMEOUT={timeout}

# ---- 通用行为 ----
REQUIRE_MENTION_IN_GROUP={mention}
MAX_HISTORY_ROUNDS={rounds}
SESSION_TTL_SECONDS={ttl}
LOG_LEVEL={log_level}
"""


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--role", help="只生成指定角色（默认生成全部）")
    args = ap.parse_args()

    # 读取根 .env 仅作为通用行为默认值（不继承 key，避免不同平台 key 串用）
    base = dotenv_values(ROOT / ".env")
    common = {
        "timeout": base.get("LLM_TIMEOUT", "60"),
        "mention": base.get("REQUIRE_MENTION_IN_GROUP", "true"),
        "rounds": base.get("MAX_HISTORY_ROUNDS", "10"),
        "ttl": base.get("SESSION_TTL_SECONDS", "3600"),
        "log_level": base.get("LOG_LEVEL", "INFO"),
    }

    created, skipped = [], []
    for role, name, base_url, model, note, key_hint in ROLE_PRESETS:
        if args.role and args.role != role:
            continue
        d = BOTS_DIR / role
        d.mkdir(parents=True, exist_ok=True)
        # 权限清单随实例生成（每次运行都同步最新版本，幂等）
        if PERMISSIONS_FILE.exists():
            (d / "feishu_permissions.json").write_text(
                PERMISSIONS_FILE.read_text(encoding="utf-8"), encoding="utf-8"
            )
        env_file = d / ".env"
        if env_file.exists():
            skipped.append(role)
            continue
        env_file.write_text(
            ENV_TEMPLATE.format(role=role, bot_name=name, base_url=base_url,
                                model=model, note=note, key_hint=key_hint, **common),
            encoding="utf-8",
        )
        env_file.chmod(stat.S_IRUSR | stat.S_IWUSR)  # 600
        created.append(role)

    print(f"已生成 {len(created)} 个机器人配置：{', '.join(created) or '无'}")
    if skipped:
        print(f"已存在、跳过（未覆盖）：{', '.join(skipped)}")

    # 权限清单同步：根目录副本与 bots/ 保持一致，避免两处漂移
    if PERMISSIONS_FILE.exists():
        (ROOT / "feishu_permissions.json").write_text(
            PERMISSIONS_FILE.read_text(encoding="utf-8"), encoding="utf-8"
        )
        print(f"\n权限清单已同步到每个机器人目录：bots/<角色>/feishu_permissions.json")

    print(f"\n配置目录：{BOTS_DIR}")
    print("下一步：① 为每个机器人新建飞书应用，把 App ID/Secret 填进对应 .env")
    print("        ② 建应用时在「权限管理 → 批量导入」上传 bots/<角色>/feishu_permissions.json（见 bots/权限配置说明.md）")
    print("        ③ 在项目根 .env 集中填 API key（TOKENPLUS_API_KEY；Gemini 方案另填 GOOGLE_API_KEY）")
    print("        ④ 用 ./botctl.sh plan 查看/切换模型方案（默认全国产）")


if __name__ == "__main__":
    main()
