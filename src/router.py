"""角色路由模块：解析飞书消息里的角色切换指令，并生成角色列表帮助文本。"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .config import Role, Settings

# 匹配开头的 "/key" 指令，例如 "/pm 帮我写个需求"
_SLASH_CMD = re.compile(r"^\s*/([^\s]+)\s*(.*)$", re.DOTALL)


@dataclass
class RoutedMessage:
    """路由结果。"""

    role: Role
    content: str  # 去掉角色指令后的正文
    is_help: bool = False  # 是否为 /help 指令
    is_reset: bool = False  # 是否为 /reset 指令（清空会话）

    @property
    def has_content(self) -> bool:
        return bool(self.content.strip())


class RoleRouter:
    """根据用户输入的指令把消息路由到对应角色。"""

    HELP_TOKENS = {"help", "h", "帮助", "角色", "roles", "?", "？"}
    RESET_TOKENS = {"reset", "clear", "重置", "清空", "新会话"}
    # 协作模式指令不是角色名，必须原样交给 main.py 的对应处理器。
    # 否则会被「未知角色指令」分支加上提示前缀，导致 /bs、/rt 永远无法识别。
    MODE_TOKENS = {"bs", "brainstorm", "rt", "roundtable"}

    def __init__(self, settings: Settings):
        self.settings = settings

    def route(self, text: str, mentioned_bot: bool = False) -> RoutedMessage:
        """
        解析用户文本，决定用哪个角色。

        支持的写法：
          1. /pm 帮我写个需求          -> 用 pm 角色
          2. /help                     -> 列出所有角色
          3. @机器人 研发 这段代码      -> 用研发角色（别名匹配）
          4. @机器人 你好              -> 默认角色
          5. 你好                      -> 默认角色（单聊时）
        """
        text = (text or "").strip()

        # 情况 1/2：斜杠指令
        m = _SLASH_CMD.match(text)
        if m:
            token, rest = m.group(1), m.group(2).strip()
            t = token.lower()
            if t in self.HELP_TOKENS:
                return RoutedMessage(self.settings.default_role_obj, "", is_help=True)
            if t in self.RESET_TOKENS:
                return RoutedMessage(self.settings.default_role_obj, rest, is_reset=True)
            if t in self.MODE_TOKENS:
                return RoutedMessage(self.settings.default_role_obj, text)
            role = self.settings.resolve_role(token)
            if role:
                return RoutedMessage(role, rest)
            # 未知指令：当作正文交给默认角色，并提示可用角色
            hint = self.help_text()
            return RoutedMessage(
                self.settings.default_role_obj,
                f"（提示：未识别角色 /{token}。{hint}）\n\n{text}",
            )

        # 情况 3：被 @ 时，尝试用第一个词匹配角色别名
        if mentioned_bot:
            parts = text.split(maxsplit=1)
            if parts:
                token = parts[0]
                t = token.lower()
                if t in self.HELP_TOKENS:
                    return RoutedMessage(self.settings.default_role_obj, "", is_help=True)
                if t in self.RESET_TOKENS:
                    return RoutedMessage(
                        self.settings.default_role_obj,
                        parts[1] if len(parts) > 1 else "",
                        is_reset=True,
                    )
                role = self.settings.resolve_role(token)
                if role:
                    return RoutedMessage(role, parts[1] if len(parts) > 1 else "")

        # 情况 4/5：默认角色
        return RoutedMessage(self.settings.default_role_obj, text)

    def help_text(self) -> str:
        """生成角色帮助卡片文本。"""
        if self.settings.single_role_mode:
            role = self.settings.default_role_obj
            alias = "、".join(role.aliases[:4])
            who = self.settings.instance_name or role.name
            lines = [
                f"🤖 我是 **{who}**",
                "",
                f"• 专精领域：**{role.name}** — {role.description}",
            ]
            if alias:
                lines.append(f"• 也可以叫我：{alias}")
            lines += [
                "",
                "直接 @我 + 你的问题即可，无需切换角色。",
                "`/plan` 查看模型方案 · `/plan gemini` 切到 Gemini · `/plan cn` 切回国产（也可直接对我说「切换到 Gemini 方案」）",
                "`/send <路径>` 把本机文件/图片发到当前会话；也可以直接把文件发给我读内容",
                "`/reset` 清空与我的会话记忆",
            ]
            return "\n".join(lines)

        lines = ["🤖 **可用角色**（在群里用 `/角色名 内容` 或 `@机器人 角色名 内容` 切换）", ""]
        for role in self.settings.roles:
            aliases = "、".join(role.aliases[:4])
            default = "（默认）" if role.key == self.settings.default_role else ""
            lines.append(f"• **/{role.key}** {role.name}{default}：{role.description}")
            if aliases:
                lines.append(f"  别名：{aliases}")
        lines += [
            "",
            "其他指令：`/help` 查看帮助 · `/reset` 清空当前会话记忆",
            "`/send <路径>` 把本机文件/图片发到当前会话；也可以直接把文件发给我读内容",
            "模型方案：`/plan` 查看 · `/plan gemini` 切到 Gemini · `/plan cn` 切回国产（@助理机器人 也可用自然语言切换）",
        ]
        return "\n".join(lines)
