"""模型方案管理：两套方案（全国产 / 含 Gemini）的加载、查询、切换与指令解析。

设计要点：
  - 所有机器人进程共享同一份方案配置与状态文件，切一次全局生效；
  - resolve(role_key) 每次实时解析当前方案 -> provider -> base_url/key/model，
    因此切换后无需重启任何机器人进程；
  - API key 集中放在项目根 .env（所有机器人共用），也兼容环境变量覆盖。

用法：
    pm = PlanManager()
    pm.current_plan()            # -> 'cn'
    pm.switch('gemini')          # -> (True, '...')
    spec = pm.resolve('product') # -> ModelSpec(...)
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

import yaml
from dotenv import dotenv_values

from .config import ROOT_DIR

logger = logging.getLogger(__name__)

PLANS_PATH = ROOT_DIR / "config" / "model_plans.yaml"
STATE_PATH = ROOT_DIR / "config" / "active_plan.json"
ROOT_ENV_PATH = ROOT_DIR / ".env"


@dataclass(frozen=True)
class ModelSpec:
    """解析后的模型调用参数。"""

    plan: str
    plan_name: str
    provider: str
    base_url: str
    api_key: str
    model: str


class PlanError(RuntimeError):
    """方案配置或切换出错。"""


class PlanManager:
    def __init__(
        self,
        plans_path: Path | None = None,
        state_path: Path | None = None,
        env_path: Path | None = None,
    ):
        self.plans_path = Path(plans_path or PLANS_PATH)
        self.state_path = Path(state_path or STATE_PATH)
        self.env_path = Path(env_path or ROOT_ENV_PATH)
        self._data = self._load_plans()

    # ---- 配置加载 ----

    def _load_plans(self) -> dict:
        if not self.plans_path.exists():
            raise PlanError(f"模型方案配置不存在：{self.plans_path}")
        with self.plans_path.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        if not data.get("plans"):
            raise PlanError(f"模型方案配置为空：{self.plans_path}")
        if not data.get("providers"):
            raise PlanError(f"模型方案缺少 providers 定义：{self.plans_path}")
        default = data.get("default_plan")
        if default not in data["plans"]:
            raise PlanError(f"默认方案 {default!r} 未在 plans 中定义")
        # 校验每个方案的角色引用都是 provider|model 且 provider 已定义
        for plan_key, plan in data["plans"].items():
            for role, ref in (plan.get("roles") or {}).items():
                provider, _, model = str(ref).partition("|")
                if provider not in data["providers"] or not model:
                    raise PlanError(
                        f"方案 {plan_key} 角色 {role} 的引用 {ref!r} 无效"
                    )
        return data

    # ---- 状态读写 ----

    def available_plans(self) -> list[tuple[str, str]]:
        return [(k, str(v.get("name", k))) for k, v in self._data["plans"].items()]

    def current_plan(self) -> str:
        """读取当前激活方案；状态文件不存在/损坏时回退到默认方案。"""
        try:
            if self.state_path.exists():
                with self.state_path.open("r", encoding="utf-8") as f:
                    state = json.load(f)
                plan = str(state.get("plan", "")).strip()
                if plan in self._data["plans"]:
                    return plan
                logger.warning("状态文件中的方案 %r 无效，回退默认", plan)
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取方案状态失败，回退默认：%s", exc)
        return str(self._data.get("default_plan"))

    def switch(self, plan_key: str) -> tuple[bool, str]:
        """切换当前方案（原子写状态文件）。"""
        key = str(plan_key).strip().lower()
        if key not in self._data["plans"]:
            names = ", ".join(k for k, _ in self.available_plans())
            return False, f"未知方案 `{plan_key}`。可用方案：{names}"
        state = {
            "plan": key,
            "name": self._data["plans"][key].get("name", key),
        }
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        # 原子写：临时文件 + os.replace，避免并发读到半写状态
        fd, tmp = tempfile.mkstemp(
            prefix=".active_plan.", suffix=".tmp", dir=str(self.state_path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.state_path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        logger.info("模型方案已切换为：%s", key)
        return True, self.status_text()

    def _key_lookup(self, env_names: list[str]) -> str:
        """按顺序查 key：环境变量优先，其次项目根 .env（集中配置）。"""
        env_file_vals = dotenv_values(self.env_path) if self.env_path.exists() else {}
        for name in env_names:
            # 环境变量可能被子实例 .env 的空值覆盖，故空串视为未提供
            val = (os.getenv(name) or "").strip()
            if val:
                return val
            val = str(env_file_vals.get(name) or "").strip()
            if val:
                return val
        return ""

    # ---- 解析 ----

    def resolve(self, role_key: str) -> ModelSpec:
        """按当前方案和角色解析出实际调用参数。"""
        plan_key = self.current_plan()
        plan = self._data["plans"][plan_key]
        ref = (plan.get("roles") or {}).get(role_key)
        if not ref:
            provider = str(plan.get("default_provider", ""))
            model = str(plan.get("default_model", ""))
            if not provider or not model:
                raise PlanError(f"方案 {plan_key} 未定义角色 {role_key}，且无默认模型")
        else:
            provider, _, model = str(ref).partition("|")
        pcfg = self._data["providers"].get(provider)
        if not pcfg:
            raise PlanError(f"方案 {plan_key} 引用的服务商 {provider!r} 未定义")
        key_names = [str(pcfg.get("key_env", ""))]
        fallback = str(pcfg.get("key_fallback_env", "")).strip()
        if fallback:
            key_names.append(fallback)
        return ModelSpec(
            plan=plan_key,
            plan_name=str(plan.get("name", plan_key)),
            provider=provider,
            base_url=str(pcfg.get("base_url", "")).rstrip("/"),
            api_key=self._key_lookup(key_names),
            model=model,
        )

    def status_text(self) -> str:
        """生成当前方案摘要（供助理机器人回复）。"""
        plan_key = self.current_plan()
        plan = self._data["plans"][plan_key]
        lines = [
            f"当前模型方案：**{plan.get('name', plan_key)}**（`{plan_key}`）",
            str(plan.get("description", "")),
            "",
        ]
        # 统计各 provider 用到的角色，便于判断需要哪些 key
        by_provider: dict[str, list[str]] = {}
        for role, ref in (plan.get("roles") or {}).items():
            provider = str(ref).partition("|")[0]
            by_provider.setdefault(provider, []).append(role)
        lines.append("模型分布：")
        for provider, roles in by_provider.items():
            pname = self._data["providers"][provider].get("name", provider)
            sample = str(plan["roles"][roles[0]]).partition("|")[2]
            lines.append(f"• {pname}：{', '.join(roles)}（示例 {sample}）")
        lines.append("")
        # key 就绪情况
        key_lines = []
        for provider in by_provider:
            pcfg = self._data["providers"][provider]
            names = [str(pcfg.get("key_env", ""))]
            fb = str(pcfg.get("key_fallback_env", "")).strip()
            if fb:
                names.append(fb)
            ready = bool(self._key_lookup(names))
            label = "/".join(n for n in names if n)
            key_lines.append(
                f"• {pcfg.get('name', provider)}：{'已就绪' if ready else '未填 key'}（{label}）"
            )
        lines.append("API key：" + ("；".join(key_lines)))
        return "\n".join(lines)


# ---- 切换指令解析 ----

# 斜杠命令：/plan gemini、/plan status、/方案 国产
_PLAN_SLASH = ("plan", "model_plan", "modelplan", "方案", "模型方案", "切换方案")
# 方案别名
_CN_ALIASES = {"cn", "国产", "国产模型", "全国产", "国内", "a", "方案a", "方案一", "domestic"}
_GEMINI_ALIASES = {"gemini", "谷歌", "google", "混合", "方案b", "方案二", "b"}
_STATUS_ALIASES = {"status", "状态", "当前", "查看", "?"}


@dataclass
class PlanCommand:
    action: str  # 'switch' | 'status' | 'none'
    plan: str = ""


def parse_plan_command(text: str) -> PlanCommand:
    """解析模型方案切换指令。未命中返回 action='none'。

    支持：
      /plan gemini        /plan cn          /plan status
      /方案 gemini        /模型方案 国产
      切换到Gemini方案    切回国产模型       用国产模型
      当前是什么模型方案   查看模型方案
    """
    t = (text or "").strip()
    if not t:
        return PlanCommand("none")

    # 1) 斜杠命令
    if t.startswith("/"):
        parts = t[1:].split(maxsplit=1)
        token = parts[0].lower()
        if token in _PLAN_SLASH:
            arg = parts[1].strip().lower() if len(parts) > 1 else ""
            if not arg or arg in _STATUS_ALIASES:
                return PlanCommand("status")
            if arg in _CN_ALIASES:
                return PlanCommand("switch", "cn")
            if arg in _GEMINI_ALIASES:
                return PlanCommand("switch", "gemini")
            return PlanCommand("switch", arg)  # 交给 switch 给出友好报错
        return PlanCommand("none")

    # 2) 自然语言：需同时体现「切换意图」和「方案指向」，避免误伤普通聊天
    lower = t.lower()
    # 动词需明确（单字「用」过于宽泛，会误伤「用国产工具怎么做」这类正常提问）
    has_switch = any(
        k in lower for k in ("切换", "换到", "换成", "切回", "改用", "切换为", "切到")
    )
    has_plan_word = "方案" in t or "模型" in lower or "model" in lower
    if has_switch and has_plan_word:
        if any(k in lower for k in ("gemini", "google", "谷歌", "混合", "方案b", "方案二")):
            return PlanCommand("switch", "gemini")
        if any(k in lower for k in ("国产", "国内", "cn", "方案a", "方案一", "全国产")):
            return PlanCommand("switch", "cn")
    # 「用/使用 + 方案词」的简洁说法：要求整句是明确指令（不含疑问词），如「用国产模型」
    if (lower.startswith("用") or lower.startswith("使用")) and has_plan_word:
        if not any(k in t for k in ("怎么", "如何", "?", "？", "吗", "还是")):
            if any(k in lower for k in ("gemini", "google", "谷歌", "混合")):
                return PlanCommand("switch", "gemini")
            if any(k in lower for k in ("国产", "国内", "cn")):
                return PlanCommand("switch", "cn")
    # 查询类
    if has_plan_word and any(k in t for k in ("当前", "现在", "哪个", "什么", "查看")):
        if any(k in lower for k in ("切换", "换成", "换到")):
            return PlanCommand("none")
        return PlanCommand("status")
    return PlanCommand("none")
