"""LLM 客户端：调用 OpenAI 兼容接口，支持角色 system prompt 与动态模型方案。

模型方案说明：
  - 默认沿用构造时传入的 settings（单实例 .env 写死模型），保持向后兼容；
  - 若注入 PlanManager，则每次调用按「当前方案 + 角色」实时解析 base_url/key/model，
    这样在群里切换方案后无需重启任何机器人进程；
  - 按 (base_url, api_key) 缓存 OpenAI client，避免每次调用重建连接。

用量统计说明：
  - 每次调用结束（成功或失败）都会把 token 数、模型、耗时写入 data/usage.db，
    由 src/usage.py 负责落库与汇总（`./botctl.sh usage` 查看）；
  - 记录过程完全容错，统计代码出问题也不会影响对话本身。
"""
from __future__ import annotations

import logging
import time
from typing import Any

import httpx
from openai import OpenAI

from .config import Role, Settings
from .plan import ModelSpec, PlanManager, PlanError
from .usage import record_usage

logger = logging.getLogger(__name__)


def _usage_numbers(resp_usage: Any) -> tuple[int, int, int]:
    """从 OpenAI 兼容响应的 usage 里取 (prompt, completion, cached) token 数。"""
    if resp_usage is None:
        return 0, 0, 0
    if isinstance(resp_usage, dict):
        get = resp_usage.get
    else:
        get = lambda k, d=None: getattr(resp_usage, k, d)  # noqa: E731
    prompt = int(get("prompt_tokens", 0) or 0)
    completion = int(get("completion_tokens", 0) or 0)
    cached = 0
    details = get("prompt_tokens_details", None)
    if details is not None:
        d_get = details.get if isinstance(details, dict) else lambda k, d=None: getattr(details, k, d)  # noqa: E731
        cached = int(d_get("cached_tokens", 0) or 0)
    return prompt, completion, cached


def _with_extra_rules(user_text: str, extra_rules: str) -> str:
    """把「本次请求专用」的补充约束拼到用户消息前面（没有约束时原样返回）。"""
    rules = (extra_rules or "").strip()
    if not rules:
        return user_text
    return f"【本次回复要求】\n{rules}\n\n【用户消息】\n{user_text}"


class LLMClient:
    def __init__(self, settings: Settings, plans: PlanManager | None = None):
        self.settings = settings
        self.plans = plans
        self._clients: dict[tuple[str, str], OpenAI] = {}
        # 兼容旧用法：无 PlanManager 时才需要默认 client（延迟创建，避免方案模式下多建连接）
        self._default_client: OpenAI | None = None

    def _http_client(self) -> httpx.Client:
        """模型请求专用的 HTTP 客户端：**强制不走任何代理**。

        trust_env=False 让 httpx 完全忽略 HTTP_PROXY / HTTPS_PROXY / ALL_PROXY
        以及系统代理配置；这样即使机器人进程从一个开着 Clash/代理的终端启动，
        请求也会直连模型服务商，不会再出现「偷偷走代理导致超时」。
        """
        return httpx.Client(
            timeout=httpx.Timeout(self.settings.llm_timeout),
            trust_env=False,
            follow_redirects=True,
        )

    def _get_default_client(self) -> OpenAI:
        if self._default_client is None:
            self._default_client = OpenAI(
                base_url=self.settings.llm_base_url,
                api_key=self.settings.llm_api_key,
                timeout=self.settings.llm_timeout,
                max_retries=self.settings.llm_max_retries,
                http_client=self._http_client(),
            )
        return self._default_client

    def _client_for(self, spec: ModelSpec) -> OpenAI:
        key = (spec.base_url, spec.api_key)
        client = self._clients.get(key)
        if client is None:
            if not spec.api_key:
                raise PlanError(
                    f"方案「{spec.plan_name}」需要 API key（{spec.provider} 平台），"
                    "请在项目根 .env 填写对应 key（填写后下次对话即生效，无需重启）。"
                )
            client = OpenAI(
                base_url=spec.base_url,
                api_key=spec.api_key,
                timeout=self.settings.llm_timeout,
                max_retries=self.settings.llm_max_retries,
                http_client=self._http_client(),
            )
            self._clients[key] = client
            logger.info(
                "新建 LLM client（直连、不走代理）：方案=%s 平台=%s base_url=%s",
                spec.plan, spec.provider, spec.base_url,
            )
        return client

    def _resolve(self, role: Role) -> tuple[OpenAI, str, ModelSpec | None]:
        """返回 (client, model, spec)。有 PlanManager 时按方案解析，否则用静态配置。"""
        if self.plans is not None:
            spec = self.plans.resolve(role.key)
            return self._client_for(spec), spec.model, spec
        return self._get_default_client(), (role.model or self.settings.llm_model), None

    def chat(
        self, role: Role, history: list[dict], user_text: str, extra_rules: str = ""
    ) -> str:
        """根据角色 system prompt + 历史 + 当前问题，返回模型回复。

        extra_rules 是本次请求专用的补充约束（例如单对单问答放宽篇幅）：
        拼在最后一条用户消息前面，只影响这一次调用，不写进会话历史。
        """
        messages: list[dict] = [{"role": "system", "content": role.system_prompt}]
        messages.extend(history)
        messages.append({"role": "user", "content": _with_extra_rules(user_text, extra_rules)})

        client, model, spec = self._resolve(role)
        kwargs = {
            "model": model,
            "messages": messages,
            # 显式传到每一次调用，避免只依赖 client 默认值；
            # 重试次数由 LLM_MAX_RETRIES 控制，默认 0，超时后尽快反馈。
            "timeout": self.settings.llm_timeout,
        }
        if role.temperature is not None:
            kwargs["temperature"] = role.temperature

        logger.debug("调用 LLM：role=%s model=%s 历史轮数=%d", role.key, model, len(history) // 2)
        started = time.monotonic()
        try:
            resp = client.chat.completions.create(**kwargs)
        except Exception as exc:  # noqa: BLE001
            # 失败的调用也记一笔（token 记 0），方便看失败率
            record_usage(
                role.key,
                model,
                provider=spec.provider if spec else "",
                plan=spec.plan if spec else "",
                latency_ms=int((time.monotonic() - started) * 1000),
                ok=False,
                err=f"{type(exc).__name__}: {exc}",
            )
            raise
        latency_ms = int((time.monotonic() - started) * 1000)

        content = (resp.choices[0].message.content or "").strip()
        prompt_tokens, completion_tokens, cached_tokens = _usage_numbers(
            getattr(resp, "usage", None)
        )
        record_usage(
            role.key,
            model,
            prompt_tokens,
            completion_tokens,
            provider=spec.provider if spec else "",
            plan=spec.plan if spec else "",
            latency_ms=latency_ms,
            cached_tokens=cached_tokens,
        )
        logger.info(
            "LLM 完成：role=%s model=%s tokens=%d+%d 耗时=%dms",
            role.key, model, prompt_tokens, completion_tokens, latency_ms,
        )
        if not content:
            raise RuntimeError("模型返回了空内容")
        return content
