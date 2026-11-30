"""本地离线测试：头脑风暴 + 圆桌（不联网、不真发消息）。

运行：
    cd /Users/qinyzh/feishu_robot/version3
    /Users/qinyzh/.workbuddy/binaries/python/versions/3.13.12/bin/python3 tests/test_brainstorm.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  ✅ {name}")
    else:
        FAILED.append(name)
        print(f"  ❌ {name} {detail}")


class FakeLLM:
    """假的 LLM：直接返回可预期的文本，方便断言。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def chat(self, role, history, prompt=None, **kwargs) -> str:
        prompt = prompt or ""
        self.calls.append((getattr(role, "key", "?"), prompt))
        if "纪要" in prompt:
            return "## 结论\n1. 结论A\n## 关键分歧\n1. 分歧A\n## 待办 / 下一步\n1. 待办A"
        if "头脑风暴开始" in prompt:
            return "理解：话题A。方向：a/b/c。关键问题：Q?"
        return f"观点-{len(self.calls)}"


def fake_msg(chat_id="oc_test", message_id="om_test", sender_id="ou_user", mentions=None):
    return types.SimpleNamespace(
        chat_id=chat_id,
        message_id=message_id,
        sender_id=sender_id,
        mention_open_ids=mentions or [],
    )


TMP = tempfile.mkdtemp(prefix="bs-test-")
DB = os.path.join(TMP, "brainstorm.db")
os.environ["BRAINSTORM_DB"] = DB
os.environ["USAGE_DB"] = os.path.join(TMP, "usage.db")

from src.store import Store  # noqa: E402
from src.session import SessionStore  # noqa: E402
from src.brainstorm import parse_command, is_roundtable_trigger, Brainstorm  # noqa: E402
from src.config import Settings  # noqa: E402
from src.roundtable import (  # noqa: E402
    MAX_PARTICIPANTS,
    load_directory,
    resolve_participants,
    turn_prompt,
    kickoff_text,
    payload_from_message,
    health,
)

print("== 1. store：话题 / 消息 / 去重 / 会话 ==")
st = Store(path=DB)
tid = st.create_topic("oc_1", "话题A", mode="brainstorm", host_role="product", participants=["product"])
st.add_message(tid, "user", "开场", is_bot=False, sender_id="ou_user")
st.add_message(tid, "product", "回答", is_bot=True)
check("话题可查", st.get_topic(tid)["title"] == "话题A")
check("活跃话题命中", (st.active_topic("oc_1", "product") or {}).get("id") == tid)
check("消息 2 条", st.count_messages(tid) == 2)
check("transcript 带角色名", "产品" in st.transcript(tid, 10, lambda k: "产品" if k == "product" else k))
check("同 key 只 claim 一次", st.claim("k1") is True and st.claim("k1") is False)
st.put_session("s1", [{"role": "user", "content": "hi"}])
check("会话写入/读出", st.get_session("s1")[0]["content"] == "hi")
check("前缀清理", st.clear_sessions_by_prefix("s") == 1)
st.close_topic(tid)
check("关闭后无活跃话题", st.active_topic("oc_1") is None)

print("== 2. session 持久化 ==")
ss = SessionStore(ttl_seconds=3600, max_rounds=2, store=st)
k = SessionStore.make_key("oc_1", "ou_u", "product")
ss.append(k, "问题1", "回答1")
ss.append(k, "问题2", "回答2")
ss.append(k, "问题3", "回答3")
msgs = ss.get(k)
check("按轮数截断（2 轮 = 4 条）", len(msgs) == 4, f"got {len(msgs)}")
check("保留最近内容", msgs[-1]["content"] == "回答3")

print("== 3. 指令解析 ==")
check("/bs 话题 -> start", parse_command("/bs 下一代架构").action == "start")
check("/bs 话题 title", parse_command("/bs 下一代架构").title == "下一代架构")
check("/bs note -> note", parse_command("/bs note").action == "note")
check("/bs end -> end", parse_command("/bs end").action == "end")
check("/bs -> help", parse_command("/bs").action == "help")
check("头脑风暴：x -> start", parse_command("头脑风暴：PEX 取舍").action == "start")
check("普通聊天 -> none", parse_command("今天天气不错").action == "none")
check("/rt 触发圆桌", is_roundtable_trigger("/rt 聊聊封装"))
check("关键词触发圆桌", is_roundtable_trigger("大家来头脑风暴一下"))
check("普通文本不触发", not is_roundtable_trigger("这个 bug 怎么修"))

print("== 4. Brainstorm 全流程（假 LLM） ==")
settings = Settings.load()
role = settings.get_role("product")
llm = FakeLLM()
replies: list[str] = []
bs = Brainstorm(settings, llm, st, reply_fn=lambda mid, text: replies.append(text) or True)
msg = fake_msg(message_id="om_bs1")
bs.handle(msg, role, parse_command("/bs 下一代 PEX 架构"))
check("开场回复 1 条", len(replies) == 1)
check("开场含话题", "下一代 PEX 架构" in replies[-1])
check("有活跃话题", bs.has_active("oc_test", role.key))
check("开场 prompt 进入 LLM", any("头脑风暴开始" in p for _, p in llm.calls))

check("turn 返回 True", bs.turn(fake_msg(message_id="om_bs2"), role, "我觉得封装更重要"))
check("turn 带了讨论记录", "头脑风暴进行中" in llm.calls[-1][1])
topic = st.active_topic("oc_test", role.key)
check("轮次 +1", (topic or {}).get("rounds") == 1, f"rounds={topic and topic.get('rounds')}")

check("note 生成纪要", bs.note(fake_msg(message_id="om_bs3"), role))
check("纪要含三小节", "## 结论" in replies[-1] and "## 关键分歧" in replies[-1])
check("end 结束话题", bs.end(fake_msg(message_id="om_bs4"), role))
check("结束后无活跃话题", not bs.has_active("oc_test", role.key))

print("== 5. 圆桌：目录 / 参与者 / 提示词 ==")
directory = load_directory(ROOT)
# assistant 的凭证可能还没填（跳过扫描），其余 12 个角色必须都在
check("扫描到全部已配置的机器人应用", len(directory.by_role) >= 12, f"got {len(directory.by_role)}")
idents = list(directory.by_role.values())
pair = [idents[0], idents[1]]
part = resolve_participants([pair[0].open_id, pair[1].open_id], directory)
check("解析 2 个参与者", [p.role_key for p in part] == [pair[0].role_key, pair[1].role_key])
check("重复 open_id 去重", len(resolve_participants([pair[0].open_id] * 3, directory)) == 1)
check("未知 open_id 忽略", resolve_participants(["ou_not_exist"], directory) == [])
check("参与者上限", len(resolve_participants([i.open_id for i in idents] * 2, directory)) <= MAX_PARTICIPANTS)
ptxt = turn_prompt(
    topic_title="T", transcript="甲：观点甲", round_no=2, total_rounds=2,
    participant_names=["产品", "架构"], user_text="T",
)
check("第 2 轮提示词要求反驳/新观点", "反对或存疑" in ptxt and "观点甲" in ptxt)
kick = kickoff_text("T", pair[:1], 2)
check("开球文案含参与角色", pair[0].name in kick and "2 轮" in kick)
payload = payload_from_message(fake_msg(mentions=[pair[0].open_id, pair[1].open_id]), title="T", self_role=pair[0].role_key)
check("payload 字段完整", set(payload) == {"chat_id", "message_id", "title", "mention_open_ids", "self_role", "sender_id"})

print("== 6. Orchestrator 端到端（假 LLM + 假发送器） ==")
import supervisor  # noqa: E402

orch = supervisor.Orchestrator()
orch.llm = FakeLLM()
sent: list[tuple[str, str, str]] = []
orch.sender.send = lambda ident, chat_id, text: sent.append((ident.role_key, chat_id, text)) or True

ok, message = orch.handle_roundtable(
    {
        "chat_id": "oc_rt",
        "message_id": "om_rt_1",
        "title": "圆桌测试",
        "mention_open_ids": [pair[0].open_id, pair[1].open_id],
        "self_role": pair[0].role_key,
        "sender_id": "ou_user",
    }
)
check("圆桌受理", ok and message == "已开始", message)
ok2, message2 = orch.handle_roundtable(
    {
        "chat_id": "oc_rt",
        "message_id": "om_rt_1",
        "title": "圆桌测试",
        "mention_open_ids": [pair[0].open_id, pair[1].open_id],
        "self_role": pair[0].role_key,
    }
)
check("同消息重复请求被忽略", ok2 and "重复" in message2, message2)

deadline = time.time() + 20
while time.time() < deadline and (orch._running or not any("纪要" in t for _, _, t in sent)):
    time.sleep(0.1)
rounds_sent = [t for _, _, t in sent if "（第 1 轮）" in t]
rounds2_sent = [t for _, _, t in sent if "（第 2 轮）" in t]
check("开球 1 条", any("头脑风暴圆桌" in t for _, _, t in sent))
check("每人每轮发言（2×2=4）", len(rounds_sent) == 2 and len(rounds2_sent) == 2, f"r1={len(rounds_sent)} r2={len(rounds2_sent)}")
check("纪要已发", any("圆桌纪要" in t for _, _, t in sent))
check("发言身份正确", {r for r, _, t in sent if "（第 " in t} <= {p.role_key for p in part})
topics = st.messages(orch.store.active_topic("oc_rt")["id"]) if orch.store.active_topic("oc_rt") else []
check("话题已关闭", orch.store.active_topic("oc_rt") is None)
check("超过 2 人失败", orch.handle_roundtable({"chat_id": "oc_x", "message_id": "om_x", "mention_open_ids": [], "title": "T"})[0] is False)

print("== 7. supervisor 不可达时 dispatch 返回失败 ==")
import src.roundtable as rt  # noqa: E402

old_url = rt.SUPERVISOR_URL
rt.SUPERVISOR_URL = "http://127.0.0.1:1"
try:
    ok, msg = rt.dispatch({"chat_id": "x", "message_id": "y"}, timeout=1)
    check("不可达时 dispatch 返回失败", ok is False and bool(msg))
finally:
    rt.SUPERVISOR_URL = old_url
check("health 返回 dict", isinstance(health(), dict))

print()
if FAILED:
    print(f"❌ {len(FAILED)} 项失败：{FAILED}")
    sys.exit(1)
print("✅ 全部通过")
