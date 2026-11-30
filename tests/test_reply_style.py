"""回复风格硬约束测试：确保 system prompt 里带上了「300 字 + 尖锐反问 + 禁宽表格」。

离线运行，不调用飞书或真实 LLM：
    python3 tests/test_reply_style.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TMP = tempfile.mkdtemp(prefix="reply-style-test-")
os.environ["BRAINSTORM_DB"] = os.path.join(TMP, "brainstorm.db")
os.environ["USAGE_DB"] = os.path.join(TMP, "usage.db")
os.environ["BOT_ENV_FILE"] = "bots/product/.env"

from src.brainstorm import Brainstorm  # noqa: E402
from src.config import Settings  # noqa: E402
from src.roundtable import turn_prompt  # noqa: E402

checks = []


def check(name, condition):
    checks.append((name, bool(condition)))
    print(("  ✅ " if condition else "  ❌ ") + name)


settings = Settings.load()
rules = settings.reply_style_rules
check("风格约束已加载", bool(rules.strip()))
check("约束里有 300 字上限", "300 字" in rules)
check("约束里有尖锐反问要求", "反问" in rules)
check("约束里禁止宽表格", "表格" in rules and "禁止" in rules)
check("约束里有术语纪律", "术语" in rules and "生造" in rules)
check("约束禁止靠造词省字数", "生造缩略词" in rules or "自造缩略词" in rules)

appended = all(rules in role.system_prompt for role in settings.roles)
check("约束已追加到所有角色 prompt", appended)

# 环境变量覆盖字数与关闭开关
os.environ["REPLY_STYLE_MAX_CHARS"] = "250"
overridden = Settings.load().reply_style_rules
check("REPLY_STYLE_MAX_CHARS 可覆盖字数", "250 字" in overridden)
del os.environ["REPLY_STYLE_MAX_CHARS"]

os.environ["REPLY_STYLE"] = "off"
disabled = Settings.load()
check("REPLY_STYLE=off 可关闭约束", not disabled.reply_style_rules.strip())
check("关闭后角色 prompt 不含约束", not any("回复硬约束" in r.system_prompt for r in disabled.roles))
del os.environ["REPLY_STYLE"]

# 头脑风暴/圆桌的模板提示词也要带上「反问 + 不要表格」
import inspect  # noqa: E402

source = inspect.getsource(Brainstorm)
check("头脑风暴开场要求反问", "尖锐的反问" in source)
check("头脑风暴要求不要表格", "不要 Markdown 表格" in source)
check("头脑风暴禁止生造术语", "生造" in source)

prompt = turn_prompt(
    topic_title="下一代 PEX 架构取舍",
    transcript="",
    round_no=1,
    total_rounds=2,
    participant_names=["产品工程师", "寄生后仿专家"],
    user_text="怎么把后仿周期压到 3 天",
)
check("圆桌提示词要求反问", "尖锐反问" in prompt)
check("圆桌提示词限制字数", "200 字" in prompt)
check("圆桌提示词禁止表格", "表格" in prompt)
check("圆桌提示词禁止生造术语", "生造" in prompt)

# ---------- 单对单问答的放宽版约束：只按次追加，不进 system_prompt ----------
chat_rules = settings.reply_style_chat_rules
check("单对单放宽约束已加载", bool(chat_rules.strip()))
check("单对单上限默认 600 字", "600" in chat_rules)
check("单对单放宽约束说明覆盖篇幅条款", "覆盖" in chat_rules)
check("单对单放宽仍保留术语纪律", "生造" in chat_rules)
check(
    "单对单放宽不进 system_prompt",
    not any(chat_rules in role.system_prompt for role in settings.roles),
)

os.environ["REPLY_STYLE_CHAT_MAX_CHARS"] = "800"
check("REPLY_STYLE_CHAT_MAX_CHARS 可覆盖单对单上限", "800" in Settings.load().reply_style_chat_rules)
del os.environ["REPLY_STYLE_CHAT_MAX_CHARS"]

# 追加方式：约束拼在用户消息前面，历史不受污染；没有约束时原样返回。
from src.llm import _with_extra_rules  # noqa: E402

merged = _with_extra_rules("寄生电阻怎么提准？", chat_rules)
check("约束拼在用户消息前", merged.startswith("【本次回复要求】") and "寄生电阻怎么提准？" in merged)
check("约束与问题分区标记", "【用户消息】" in merged)
check("没有约束时原样返回", _with_extra_rules("原始问题", "") == "原始问题")

failed = [name for name, ok in checks if not ok]
if failed:
    print(f"❌ 失败：{failed}")
    raise SystemExit(1)
print(f"✅ 回复风格约束 {len(checks)} 项检查全部通过")
