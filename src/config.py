"""配置加载模块：读取 .env 与 roles.yaml，做校验并提供统一访问入口。"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List

import yaml
from dotenv import dotenv_values, load_dotenv

# 项目根目录（本文件的上一级）
ROOT_DIR = Path(__file__).resolve().parent.parent


@dataclass
class Role:
    """一个 agent 角色的定义。"""

    key: str
    name: str
    aliases: List[str]
    description: str
    system_prompt: str
    # 可选：角色级别覆盖模型参数
    model: str | None = None
    temperature: float | None = None

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Role":
        return cls(
            key=str(data["key"]),
            name=str(data.get("name", data["key"])),
            aliases=[str(a) for a in data.get("aliases", [])],
            description=str(data.get("description", "")),
            system_prompt=str(data.get("system_prompt", "")).strip(),
            model=data.get("model"),
            temperature=data.get("temperature"),
        )


@dataclass
class Settings:
    """全局运行配置。"""

    app_id: str
    app_secret: str
    bot_open_id: str  # 机器人 open_id，用于精确判断群里是否 @了本机器人（可留空）
    llm_base_url: str
    llm_api_key: str
    llm_model: str
    llm_timeout: float
    llm_max_retries: int
    group_ack: bool
    require_mention_in_group: bool
    max_history_rounds: int
    session_ttl_seconds: int
    log_level: str

    roles: List[Role] = field(default_factory=list)
    default_role: str = "assistant"
    instance_name: str = ""  # 机器人实例名（多机器人场景，仅用于日志/帮助标识）
    single_role_mode: bool = False  # 是否是「每个机器人只扮演一个角色」的模式
    reply_style_rules: str = ""  # 全局回复风格硬约束（追加到每个角色 system_prompt）
    reply_style_chat_rules: str = ""  # 单对单问答的放宽版约束（按次追加，不进 system_prompt）
    reply_style_chat_max_chars: int = 600  # 单对单问答的字数上限
    media_rules: str = ""  # 附件发送协议（追加到每个角色 system_prompt）
    media_enabled: bool = True  # 是否允许机器人发送本地文件/图片
    media_allowed_dirs: List[Path] = field(default_factory=list)  # 允许发送的目录白名单
    media_max_bytes: int = 30 * 1024 * 1024  # 单文件上限（图片另有 10MB 硬上限）

    @classmethod
    def load(cls, env_path: Path | None = None, roles_path: Path | None = None) -> "Settings":
        """加载配置。

        多机器人场景通过两个环境变量控制（由 botctl.sh 注入）：
          - BOT_ENV_FILE：指向该机器人的 .env（相对 ROOT_DIR 或绝对路径）
          - BOT_ROLE：该机器人只扮演的角色 key；设置后角色列表只保留这一个
        未设置时按单实例行为加载全部角色，与旧版完全兼容。
        """
        # 确定 .env 路径：显式参数 > BOT_ENV_FILE > 默认 ROOT_DIR/.env
        bot_env = os.getenv("BOT_ENV_FILE", "").strip()
        if env_path is None and bot_env:
            p = Path(bot_env).expanduser()
            env_path = p if p.is_absolute() else (ROOT_DIR / p)

        # 先加载项目根 .env（集中配置：API key / 通用行为），作为所有实例的公共默认值。
        # 多实例再叠加实例 .env（飞书凭证、BOT_ROLE），override=True 防止串配置。
        # 单实例只加载一次，override=False 兼容用环境变量临时覆盖做测试。
        root_env = ROOT_DIR / ".env"
        target_env = env_path or root_env
        if bot_env and target_env != root_env:
            load_dotenv(root_env, override=False)
            load_dotenv(target_env, override=True)
        else:
            load_dotenv(target_env, override=False)

        def req(name: str) -> str:
            value = os.getenv(name, "").strip()
            if not value:
                raise RuntimeError(f"缺少必需的环境变量：{name}，请参考 .env.example 配置")
            return value

        bot_role = os.getenv("BOT_ROLE", "").strip()
        settings = cls(
            app_id=req("FEISHU_APP_ID"),
            app_secret=req("FEISHU_APP_SECRET"),
            bot_open_id=os.getenv("FEISHU_BOT_OPEN_ID", "").strip(),
            # LLM 字段宽松读取：模型方案由 PlanManager 统一管理，实例 .env 可留空；
            # 这里的值仅作为无方案系统时的兜底（OpenAI client 构造需要非空 api_key）。
            llm_base_url=os.getenv("LLM_BASE_URL", "https://api.openai.com/v1").strip().rstrip("/"),
            llm_api_key=os.getenv("LLM_API_KEY", "sk-placeholder").strip() or "sk-placeholder",
            llm_model=os.getenv("LLM_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini",
            llm_timeout=float(os.getenv("LLM_TIMEOUT", "120")),
            # 默认不隐式重试：一次失败就快速反馈，避免群里静默等待 3 个超时周期。
            llm_max_retries=max(0, int(os.getenv("LLM_MAX_RETRIES", "0"))),
            group_ack=os.getenv("GROUP_ACK", "true").strip().lower() in ("true", "1", "yes"),
            require_mention_in_group=os.getenv(
                "REQUIRE_MENTION_IN_GROUP", "true"
            ).strip().lower() in ("true", "1", "yes"),
            max_history_rounds=int(os.getenv("MAX_HISTORY_ROUNDS", "10")),
            session_ttl_seconds=int(os.getenv("SESSION_TTL_SECONDS", "3600")),
            log_level=os.getenv("LOG_LEVEL", "INFO").strip().upper(),
            instance_name=os.getenv("BOT_NAME", "").strip(),
        )
        settings._load_reply_style()
        settings._load_media()
        settings._load_roles(roles_path or (ROOT_DIR / "config" / "roles.yaml"))

        # 单角色模式：只保留 BOT_ROLE 指定的角色，该角色成为默认角色
        if bot_role:
            role = settings.get_role(bot_role)
            if not role:
                raise RuntimeError(f"BOT_ROLE={bot_role!r} 在角色配置中不存在")
            settings.roles = [role]
            settings.default_role = role.key
            settings.single_role_mode = True
        return settings

    def _load_reply_style(self) -> None:
        """加载全局回复风格硬约束（config/reply_style.yaml）。

        - 目标：飞书群里做 EDA 需求脑暴时，限制篇幅（默认 300 字）、
          强制「2-3 个切入点 + 结尾一个尖锐反问」、禁止宽表格；
        - 可用环境变量关闭：REPLY_STYLE=off；覆盖字数：REPLY_STYLE_MAX_CHARS=250。
        """
        if os.getenv("REPLY_STYLE", "on").strip().lower() in ("off", "0", "false", "no"):
            return
        path = ROOT_DIR / "config" / "reply_style.yaml"
        if not path.exists():
            return
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except Exception:  # noqa: BLE001
            return
        if not data.get("enabled", True):
            return
        max_chars = int(os.getenv("REPLY_STYLE_MAX_CHARS") or data.get("max_chars") or 300)
        rules = str(data.get("rules") or "").replace("{max_chars}", str(max_chars)).strip()
        self.reply_style_rules = rules

        # 单对单问答（私聊 / 群里只问一个机器人）：篇幅稍放宽，只在问答链路按次追加，
        # 不写进 system_prompt —— 圆桌（200 字）和头脑风暴（300 字）保持简洁不变。
        chat_max_chars = int(
            os.getenv("REPLY_STYLE_CHAT_MAX_CHARS")
            or data.get("chat_max_chars")
            or 600
        )
        chat_overrides = str(data.get("chat_overrides") or "").replace(
            "{chat_max_chars}", str(chat_max_chars)
        ).replace("{max_chars}", str(max_chars)).strip()
        self.reply_style_chat_rules = chat_overrides
        self.reply_style_chat_max_chars = chat_max_chars

    def _load_media(self) -> None:
        """加载「发文件/图片」配置（config/media.yaml + 环境变量）。

        - MEDIA_ENABLED=off 可整体关闭附件发送；
        - MEDIA_ALLOWED_DIRS 用 , 或 : 分隔多个目录，覆盖默认白名单；
        - MEDIA_MAX_BYTES 控制普通文件上限（图片仍受飞书 10MB 硬限制）。
        """
        self.media_enabled = os.getenv("MEDIA_ENABLED", "true").strip().lower() in (
            "true", "1", "yes", "on",
        )
        try:
            self.media_max_bytes = max(1, int(os.getenv("MEDIA_MAX_BYTES", str(30 * 1024 * 1024))))
        except ValueError:
            self.media_max_bytes = 30 * 1024 * 1024

        raw_dirs = os.getenv("MEDIA_ALLOWED_DIRS", "").strip()
        if raw_dirs:
            parts = [p.strip() for p in re.split(r"[,;:]", raw_dirs) if p.strip()]
            self.media_allowed_dirs = [Path(p).expanduser() for p in parts]
        else:
            # 默认：项目目录 + 常见用户目录 + /tmp。刻意不含 ~ 根目录，避免把 ~/.ssh 发出去。
            self.media_allowed_dirs = [
                ROOT_DIR,
                ROOT_DIR / "data",
                Path.home() / "Downloads",
                Path.home() / "Desktop",
                Path.home() / "Documents",
                Path("/tmp"),
            ]

        if os.getenv("MEDIA_SEND_PROTOCOL", "on").strip().lower() in ("off", "0", "false", "no"):
            return
        path = ROOT_DIR / "config" / "media.yaml"
        if not path.exists():
            return
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except Exception:  # noqa: BLE001
            return
        if data.get("enabled", True):
            self.media_rules = str(data.get("rules") or "").strip()

    def _load_roles(self, path: Path) -> None:
        if not path.exists():
            raise RuntimeError(f"角色配置文件不存在：{path}")
        with path.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}

        raw_roles = data.get("roles") or []
        if not raw_roles:
            raise RuntimeError(f"角色配置为空：{path}")

        self.roles = [Role.from_dict(r) for r in raw_roles]
        self.default_role = str(data.get("default_role", self.roles[0].key))
        if self.reply_style_rules:
            for role in self.roles:
                role.system_prompt = (role.system_prompt + "\n\n" + self.reply_style_rules).strip()
        if self.media_rules:
            for role in self.roles:
                role.system_prompt = (role.system_prompt + "\n\n" + self.media_rules).strip()

        keys = [r.key for r in self.roles]
        if len(keys) != len(set(keys)):
            raise RuntimeError("角色 key 不能重复")
        if self.default_role not in keys:
            raise RuntimeError(f"默认角色 {self.default_role!r} 不存在于 roles 列表")

    # ---- 角色查询 ----

    def get_role(self, key: str) -> Role | None:
        for role in self.roles:
            if role.key.lower() == key.lower():
                return role
        return None

    def resolve_role(self, token: str) -> Role | None:
        """按 key 或别名解析角色（不区分大小写）。"""
        t = token.strip().lower()
        for role in self.roles:
            if role.key.lower() == t or any(a.lower() == t for a in role.aliases):
                return role
        return None

    @property
    def default_role_obj(self) -> Role:
        return self.get_role(self.default_role) or self.roles[0]
