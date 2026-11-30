"""
端到端集成测试（离线，无需真实飞书凭证 / 模型 key）
用真实的飞书 SDK 事件对象喂给 AgentApp，Mock 掉「发消息」和「LLM 调用」，
验证：消息解析 -> 角色路由 -> 会话记忆 -> 回复 整条链路是否真的能跑通。
运行： python3 test_integration.py
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

# 用假环境变量加载配置，避免依赖真实 .env
os.environ.setdefault("FEISHU_APP_ID", "cli_test")
os.environ.setdefault("FEISHU_APP_SECRET", "secret")
os.environ.setdefault("FEISHU_BOT_OPEN_ID", "ou_bot_test")
os.environ.setdefault("LLM_BASE_URL", "https://api.openai.com/v1")
os.environ.setdefault("LLM_API_KEY", "sk-test")
os.environ.setdefault("LLM_MODEL", "gpt-4o-mini")
os.environ.setdefault("LOG_LEVEL", "ERROR")

from lark_oapi.api.im.v1 import P2ImMessageReceiveV1  # noqa: E402

from src.config import Settings  # noqa: E402
from src.feishu_client import FeishuClient  # noqa: E402
from src.llm import LLMClient  # noqa: E402
from src.router import RoleRouter  # noqa: E402
from src.session import SessionStore  # noqa: E402
from main import AgentApp  # noqa: E402

# 用于记录被 Mock 的 Reply 调用
REPLIES: list[tuple[str, str]] = []
LLM_CALLS: list[dict] = []


def make_event(text: str, *, msg_id: str = "om_1", chat_type: str = "group",
               mention_bot: bool = True, sender_type: str = "user") -> P2ImMessageReceiveV1:
    """构造一个真实的 im.message.receive_v1 事件对象。"""
    mention_xml = '<at user_id="ou_bot_test">机器人</at> ' if mention_bot else ""
    content = json.dumps({"text": mention_xml + text}, ensure_ascii=False)
    mentions = [{"key": "0", "id": {"open_id": "ou_bot_test"}, "name": "机器人"}] if mention_bot else []
    d = {
        "event": {
            "message": {
                "message_id": msg_id,
                "chat_id": "oc_chat_1",
                "chat_type": chat_type,
                "message_type": "text",
                "content": content,
                "mentions": mentions,
            },
            "sender": {
                "sender_id": {"open_id": "ou_user_1"},
                "sender_type": sender_type,
            },
        }
    }
    return P2ImMessageReceiveV1(d)


def fake_reply(self, message_id: str, text: str) -> bool:
    REPLIES.append((message_id, text))
    return True


def fake_llm(self, role, history, user_text):
    LLM_CALLS.append({"role": role.key, "history": len(history), "text": user_text})
    return f"[{role.name}]的模拟回复：{user_text[:20]}"


def run_case(name, event, check_fn):
    REPLIES.clear(); LLM_CALLS.clear()
    app._handle_message(event)
    ok, detail = check_fn(REPLIES, LLM_CALLS)
    print(f"{'PASS' if ok else 'FAIL'} | {name}")
    if not ok:
        print(f"       {detail}")
    return ok


if __name__ == "__main__":
    settings = Settings.load()
    app = AgentApp(settings)
    app.feishu.bot_open_id = "ou_bot_test"  # 精确匹配模式
    app.sessions = SessionStore(settings.session_ttl_seconds, settings.max_history_rounds)

    results = []
    with patch.object(FeishuClient, "reply", fake_reply), \
         patch.object(LLMClient, "chat", fake_llm):

        # 1. /help 指令 -> 返回角色列表，不调用 LLM
        results.append(run_case(
            "/help 返回角色列表",
            make_event("/help", msg_id="om_help"),
            lambda r, l: (len(r) == 1 and "角色" in r[0][1] and len(l) == 0,
                          f"replies={r} llm_calls={l}"),
        ))

        # 2. 指定角色 /product -> 路由到 product（产品工程师）；旧指令 /prd 作为别名也应命中
        results.append(run_case(
            "/prd 兼容别名 -> 路由到产品工程师",
            make_event("/prd 帮我写个寄生提取工具的PRD", msg_id="om_prd"),
            lambda r, l: (len(l) == 1 and l[0]["role"] == "product" and "产品工程师" in r[0][1],
                          f"llm_calls={l} replies={r}"),
        ))

        # 3. @机器人 + 别名「寄生」 -> 路由到 pex（寄生与后仿工具专家）
        results.append(run_case(
            "@机器人 寄生 路由到寄生后仿工具专家",
            make_event("寄生 精度基准怎么定", msg_id="om_pex"),
            lambda r, l: (len(l) == 1 and l[0]["role"] == "pex", f"llm_calls={l}"),
        ))

        # 3b. @机器人 + 别名「版图」 -> 路由到 layout（版图工具产品专家）
        results.append(run_case(
            "@机器人 版图 路由到版图工具产品专家",
            make_event("版图 竞品的匹配辅助功能", msg_id="om_layout"),
            lambda r, l: (len(l) == 1 and l[0]["role"] == "layout", f"llm_calls={l}"),
        ))

        # 3c. /ui -> 路由到 ui（工具 UI 与交互设计师）
        results.append(run_case(
            "/ui 路由到工具 UI 与交互设计师",
            make_event("/ui 版图编辑器的匹配辅助面板怎么设计", msg_id="om_ui"),
            lambda r, l: (len(l) == 1 and l[0]["role"] == "ui" and "UI" in r[0][1], f"llm_calls={l} replies={r}"),
        ))

        # 3d. @机器人 + 别名「演示」 -> 路由到 demo（Demo 研发工程师）
        results.append(run_case(
            "@机器人 演示 路由到 Demo 研发工程师",
            make_event("演示 写个竞品对比脚本", msg_id="om_demo"),
            lambda r, l: (len(l) == 1 and l[0]["role"] == "demo", f"llm_calls={l}"),
        ))

        # 3e. /debug -> 路由到 debug（模拟设计 Debug 工程师，前后仿根因定位）
        results.append(run_case(
            "/debug 路由到模拟设计 Debug 工程师",
            make_event("/debug 前仿正常后仿增益掉了，是版图还是提取问题", msg_id="om_debug"),
            lambda r, l: (len(l) == 1 and l[0]["role"] == "debug" and "Debug" in r[0][1], f"llm_calls={l} replies={r}"),
        ))

        # 4. 多轮对话 -> 第二轮带上历史（用独立用户避免用例间状态污染）
        REPLIES.clear(); LLM_CALLS.clear()
        orig_make = make_event
        def make_event_user4(text, msg_id):
            ev = orig_make(text, msg_id=msg_id)
            ev.event.sender.sender_id.open_id = "ou_user_4"
            return ev
        app._handle_message(make_event_user4("/layout 第一轮问题", "om_t1"))
        app._handle_message(make_event_user4("/layout 第二轮问题", "om_t2"))
        ok = len(LLM_CALLS) == 2 and LLM_CALLS[0]["history"] == 0 and LLM_CALLS[1]["history"] == 2
        print(f"{'PASS' if ok else 'FAIL'} | 多轮对话历史累积（首轮 history=0，次轮 history=2）")
        if not ok:
            print(f"       llm_calls={LLM_CALLS}")
        results.append(ok)

        # 5. 群聊未 @机器人 -> 不响应（防打扰）
        results.append(run_case(
            "群聊未@机器人 -> 不响应",
            make_event("随便一句话", msg_id="om_noat", mention_bot=False),
            lambda r, l: (len(r) == 0 and len(l) == 0, f"replies={r} llm_calls={l}"),
        ))

        # 6. 机器人自己发的消息 -> 忽略（防死循环）
        results.append(run_case(
            "机器人自身消息 -> 忽略防循环",
            make_event("/help", msg_id="om_bot", sender_type="bot"),
            lambda r, l: (len(r) == 0 and len(l) == 0, f"replies={r} llm_calls={l}"),
        ))

        # 7. 事件去重 -> 同一 message_id 只处理一次
        REPLIES.clear(); LLM_CALLS.clear()
        ev = make_event("/market 竞品分析", msg_id="om_dup")
        app._handle_message(ev)
        app._handle_message(ev)
        ok = len(LLM_CALLS) == 1
        print(f"{'PASS' if ok else 'FAIL'} | 事件去重（重复消息只处理1次）")
        if not ok:
            print(f"       llm_calls={LLM_CALLS}")
        results.append(ok)

        # 8. /reset -> 清空该用户在该群的所有角色会话
        REPLIES.clear(); LLM_CALLS.clear()
        app._handle_message(make_event("/product 第一轮", msg_id="om_r1"))
        app._handle_message(make_event("/layout 另一角色", msg_id="om_r1b"))
        app._handle_message(make_event("/reset", msg_id="om_r2"))
        app._handle_message(make_event("/product 新会话问题", msg_id="om_r3"))
        ok = len(LLM_CALLS) == 3 and LLM_CALLS[2]["role"] == "product" and LLM_CALLS[2]["history"] == 0
        print(f"{'PASS' if ok else 'FAIL'} | /reset 清空全部角色会话（重置后 product history=0）")
        if not ok:
            print(f"       llm_calls={LLM_CALLS}")
        results.append(ok)

        # ===== 模型方案切换（用临时状态文件，避免污染真实配置）=====
        from src.plan import PlanManager, parse_plan_command

        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "active_plan.json"
            pm = PlanManager(state_path=state)
            # 用这套方案管理器造一个独立的助理实例
            app_plan = AgentApp(settings, plans=pm)

            # 9. 默认方案为全国产 cn
            ok = (pm.current_plan() == "cn"
                  and pm.resolve("product").provider == "tokenplus"
                  and "kimi" in pm.resolve("product").model)
            results.append(ok)
            print(f"{'PASS' if ok else 'FAIL'} | 默认方案=全国产 cn，product 用国产 kimi")

            # 10. 助理收到 /plan gemini -> 全局切换到 Gemini 方案
            REPLIES.clear(); LLM_CALLS.clear()
            with patch.object(FeishuClient, "reply", fake_reply), patch.object(LLMClient, "chat", fake_llm):
                app_plan._handle_message(make_event("/plan gemini", msg_id="om_plan_gemini"))
            ok = (pm.current_plan() == "gemini"
                  and pm.resolve("product").provider == "google"
                  and pm.resolve("product").model == "gemini-4-neon"
                  and len(REPLIES) == 1 and "切换" in REPLIES[0][1] and len(LLM_CALLS) == 0)
            results.append(ok)
            print(f"{'PASS' if ok else 'FAIL'} | /plan gemini 切换后 product 解析到 gemini-4-neon（未走 LLM）")
            if not ok:
                print(f"       plan={pm.current_plan()} resolve={pm.resolve('product')} replies={REPLIES}")

            # 11. 自然语言「切回国产模型」 -> 切回 cn
            with patch.object(FeishuClient, "reply", fake_reply), patch.object(LLMClient, "chat", fake_llm):
                app_plan._handle_message(make_event("切回国产模型", msg_id="om_plan_cn"))
            ok = (pm.current_plan() == "cn"
                  and all(pm.resolve(r).provider == "tokenplus"
                          for r in ["assistant", "product", "ui", "market"]))
            results.append(ok)
            print(f"{'PASS' if ok else 'FAIL'} | 自然语言「切回国产模型」-> cn，全部角色走 tokenplus")

            # 12. 非法方案名 -> 不切换、给出提示
            ok_cmd = parse_plan_command("/plan 不存在的方案")
            before = pm.current_plan()
            REPLIES.clear(); LLM_CALLS.clear()
            with patch.object(FeishuClient, "reply", fake_reply), patch.object(LLMClient, "chat", fake_llm):
                app_plan._handle_message(make_event("/plan 不存在的方案", msg_id="om_plan_bad"))
            ok = (ok_cmd.action == "switch" and pm.current_plan() == before
                  and len(REPLIES) == 1 and "未知方案" in REPLIES[0][1])
            results.append(ok)
            print(f"{'PASS' if ok else 'FAIL'} | 非法方案名不切换并给出提示")
            if not ok:
                print(f"       cmd={ok_cmd} plan={pm.current_plan()} replies={REPLIES}")

            # 13. 查询当前方案 /plan -> 返回状态，不走 LLM
            REPLIES.clear(); LLM_CALLS.clear()
            with patch.object(FeishuClient, "reply", fake_reply), patch.object(LLMClient, "chat", fake_llm):
                app_plan._handle_message(make_event("/plan", msg_id="om_plan_status"))
            ok = (len(REPLIES) == 1 and "模型方案" in REPLIES[0][1] and len(LLM_CALLS) == 0)
            results.append(ok)
            print(f"{'PASS' if ok else 'FAIL'} | /plan 查询当前方案，不走 LLM")

    print("\n" + "=" * 50)
    print(f"总计：{sum(results)}/{len(results)} 通过")
    if all(results):
        print("端到端链路全部跑通 ✅")
    else:
        raise SystemExit("存在失败用例 ❌")
