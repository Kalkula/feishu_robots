"""圆桌报名制离线测试：supervisor 侧的报名聚合与结算。

背景：飞书 open_id 是「应用 × 机器人」维度的，A 应用看到的 B 机器人 open_id
不等于 B 应用自己的 open_id，所以没法用 bots/*/.env 里的 open_id 跨应用比对。
改成每个机器人用自己视角判断被 @ 后各自报名，supervisor 只做汇总。

这里不起真实 HTTP 服务，直接构造 Orchestrator 测 handle_join / _settle 的逻辑。
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("USAGE_DB", str(Path(tempfile.mkdtemp()) / "usage.db"))
os.environ.setdefault("BRAINSTORM_DB", str(Path(tempfile.mkdtemp()) / "brainstorm.db"))

import supervisor  # noqa: E402
from supervisor import Orchestrator  # noqa: E402
from src.config import Settings  # noqa: E402
from src.roundtable import load_directory, turn_prompt  # noqa: E402
from src.store import Store  # noqa: E402

checks: list[tuple[str, bool]] = []


def check(label: str, ok: bool) -> None:
    checks.append((label, bool(ok)))


class FakeSender:
    def __init__(self):
        self.sent: list[tuple[str, str, str]] = []

    def send(self, ident, chat_id, text):
        self.sent.append((ident.role_key, chat_id, text))
        return True


def make_orchestrator() -> Orchestrator:
    orch = object.__new__(Orchestrator)
    orch.settings = Settings.load()
    orch.directory = load_directory(ROOT)
    orch.store = Store(Path(tempfile.mkdtemp()) / "brainstorm.db")
    orch.sender = FakeSender()
    orch.llm = None
    orch._lock = threading.Lock()
    orch._running = 0
    orch._pending = {}
    orch._pending_lock = threading.Lock()
    orch.launched: list[dict] = []
    orch._launch = lambda chat_id, title, participants, payload: orch.launched.append(
        {
            "chat_id": chat_id,
            "title": title,
            "roles": [p.role_key for p in participants],
            "payload": payload,
        }
    )
    return orch


def join(orch, role, *, message_id="om_join_1", precise=True, expected=0, open_ids=None):
    return orch.handle_join(
        {
            "chat_id": "oc_join_test",
            "message_id": message_id,
            "title": "DSPF 建立 Rmap view / Cap view",
            "role_key": role,
            "precise": precise,
            "expected": expected,
            "sender_id": "ou_user",
            "user_text": "用 DSPF 建 Rmap/Cap view，按 net 看电阻瓶颈",
            "mention_open_ids": open_ids or [],
            "mention_names": [],
        }
    )


# 窗口调短，测试不用真等 4 秒
supervisor.JOIN_WINDOW_SECONDS = 0.25

# ---------- 场景 1：三个被 @ 的机器人各自报名 -> 开一桌，顺序按报名 ----------
orch = make_orchestrator()
for role in ("product", "rdlead", "pex"):
    ok, msg = join(orch, role)
    check(f"{role} 报名成功", ok)
time.sleep(0.8)
check("三个角色开成一桌", len(orch.launched) == 1)
check(
    "参与者按报名顺序",
    orch.launched and orch.launched[0]["roles"] == ["product", "rdlead", "pex"],
)
check("话题标题被带过去", orch.launched and "Rmap" in orch.launched[0]["title"])
check("开桌后不再发提示", not orch.sender.sent)

# user_text（用户原始诉求，可能含上万字云文档正文）必须原样带到 supervisor 侧，
# 不能被 120 字标题或 500 字上限截断——这是线上「圆桌读不到文档」事故的根因。
payload = orch.launched[0]["payload"] if orch.launched else {}
check("报名 payload 带完整 user_text", payload.get("user_text") == "用 DSPF 建 Rmap/Cap view，按 net 看电阻瓶颈")
check("payload 的 title 与 user_text 分开", payload.get("title") != payload.get("user_text"))

# ---------- 场景 2：同一条消息重复报名（同一机器人多次投递）----------
orch = make_orchestrator()
join(orch, "product", message_id="om_join_dup")
join(orch, "product", message_id="om_join_dup")
join(orch, "rdlead", message_id="om_join_dup")
time.sleep(0.8)
check("重复报名被合并", len(orch.launched) == 1 and orch.launched[0]["roles"] == ["product", "rdlead"])

# ---------- 场景 3：只有 1 个机器人报名 / 被 @ -> 发提示，不开桌 ----------
orch = make_orchestrator()
join(orch, "product", message_id="om_join_single")
time.sleep(0.8)
check("单个角色不开桌", not orch.launched)
check("单个角色时发提示", len(orch.sender.sent) == 1)
check(
    "提示里说明至少 @ 两个",
    orch.sender.sent and "至少 @ 两个" in orch.sender.sent[0][2],
)

# ---------- 场景 4：窗口关闭后再来的报名被丢弃 ----------
orch = make_orchestrator()
join(orch, "product", message_id="om_join_late")
time.sleep(0.8)
ok, msg = join(orch, "rdlead", message_id="om_join_late")
check("窗口关闭后仍返回成功（不报错）", ok)
check("窗口关闭后不再开桌", not orch.launched)

# ---------- 场景 5：未知角色被拒绝 ----------
orch = make_orchestrator()
ok, msg = join(orch, "not_a_role", message_id="om_join_bad")
check("未知角色被拒绝", not ok and "未知角色" in msg)

# ---------- 场景 6：expected 达标后立即结算，不用等满窗口 ----------
orch = make_orchestrator()
started = time.time()
join(orch, "product", message_id="om_join_fast", expected=2)
join(orch, "rdlead", message_id="om_join_fast", expected=2)
deadline = time.time() + 1.5
while time.time() < deadline and not orch.launched:
    time.sleep(0.02)
elapsed = time.time() - started
check("expected 达标后立即开桌", len(orch.launched) == 1)
check(f"立即结算足够快（{elapsed:.2f}s < 0.15s）", elapsed < 0.15)

# 圆桌每一轮的提示词必须带上用户原始诉求（含云文档正文），而不是只有话题标题。
prompt = turn_prompt(
    topic_title="DSPF 建立 Rmap view",
    transcript="",
    round_no=1,
    total_rounds=2,
    participant_names=["product", "rdlead"],
    user_text="云文档正文：ppoly 方阻 13Ω vs M1 0.1Ω，3mA 偏小",
)
check("圆桌提示词含用户原始诉求", "ppoly 方阻 13Ω" in prompt)

failed = [label for label, ok in checks if not ok]
for label, ok in checks:
    print(("  ✅ " if ok else "  ❌ ") + label)
if failed:
    print("❌ 失败：" + str(failed))
    sys.exit(1)
print(f"✅ 圆桌报名制 {len(checks)} 项检查全部通过")
