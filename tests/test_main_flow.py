"""主消息链路回归测试：防止普通聊天因新增模式缺少初始化而崩掉。

离线运行，不调用飞书或真实 LLM：
    python3 tests/test_main_flow.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TMP = tempfile.mkdtemp(prefix="main-flow-test-")
os.environ["BRAINSTORM_DB"] = os.path.join(TMP, "brainstorm.db")
os.environ["USAGE_DB"] = os.path.join(TMP, "usage.db")
os.environ["BOT_ENV_FILE"] = "bots/product/.env"
# 测试里允许发送/接收的文件都限制在临时目录内，避免碰真实用户目录
os.environ["MEDIA_ALLOWED_DIRS"] = TMP
os.environ["INCOMING_DIR"] = os.path.join(TMP, "incoming")

from main import AgentApp  # noqa: E402
from src.config import Settings  # noqa: E402
from src.feishu_client import IncomingMessage  # noqa: E402


class FakeLLM:
    def chat(self, role, history, user_text, extra_rules=""):
        return "离线测试回复"


class FakeFeishu:
    def __init__(self, real):
        self.real = real
        self.replies = []
        self.media = []  # [(kind, path)]
        self.bot_open_id = getattr(real, "bot_open_id", None)

    def parse_event(self, data):
        return self.real.parse_event(data)

    def is_duplicate(self, message_id):
        return False

    def reply(self, message_id, text):
        self.replies.append((message_id, text))
        return True

    def send_to_chat(self, chat_id, text):
        self.replies.append((chat_id, text))
        return True

    def reply_media(self, message_id, path):
        self.media.append(("reply", Path(path)))
        return True

    def send_media(self, chat_id, path):
        self.media.append(("send", Path(path)))
        return True

    def download_resource(self, message_id, file_key, kind="file"):
        return b"hello world\nline2\n"


def event(text, *, message_id, chat_type="p2p", mentions=None):
    mention_objects = []
    for open_id in mentions or []:
        mention_objects.append(
            types.SimpleNamespace(id=types.SimpleNamespace(open_id=open_id), key="")
        )
    sender = types.SimpleNamespace(
        sender_id=types.SimpleNamespace(open_id="ou_test_user"),
        sender_type="user",
    )
    message = types.SimpleNamespace(
        message_id=message_id,
        chat_id="oc_test_main",
        chat_type=chat_type,
        message_type="text",
        content=__import__("json").dumps({"text": text}, ensure_ascii=False),
        mentions=mention_objects,
    )
    return types.SimpleNamespace(event=types.SimpleNamespace(sender=sender, message=message))


settings = Settings.load()
app = AgentApp(settings)
fake_feishu = FakeFeishu(app.feishu)
app.feishu = fake_feishu
app.llm = FakeLLM()
app.brainstorm.llm = app.llm
app.brainstorm.reply = fake_feishu.reply

checks = []

def check(name, condition):
    checks.append((name, bool(condition)))
    print(("  ✅ " if condition else "  ❌ ") + name)


# 普通问答必须能走通（这次线上故障就是这里引用未初始化的 brainstorm）。
app._handle_message(event("普通问题：寄生参数怎么提准？", message_id="om_normal"))
check("AgentApp 初始化 brainstorm", hasattr(app, "brainstorm"))
check("普通消息得到正常回复", any("离线测试回复" in text for _, text in fake_feishu.replies))
check("普通消息没有通用报错", not any("处理时出错了" in text for _, text in fake_feishu.replies))

# 单机器人头脑风暴的完整入口。
fake_feishu.replies.clear()
app._handle_message(event("/bs 离线测试话题", message_id="om_bs_start"))
check("头脑风暴指令有回复", len(fake_feishu.replies) == 1)
check("头脑风暴指令未报错", not any("处理时出错了" in text for _, text in fake_feishu.replies))
check("头脑风暴话题已创建", app.brainstorm.has_active("oc_test_main", "product"))
app._handle_message(event("/bs end", message_id="om_bs_end"))
check("头脑风暴可正常结束", not app.brainstorm.has_active("oc_test_main", "product"))

# 圆桌触发后只投递 supervisor，当前机器人不自行回答。
from src.roundtable import load_directory  # noqa: E402
import main  # noqa: E402

directory = load_directory(ROOT)
pair = list(directory.by_role.values())[:2]
calls = []
main.dispatch_join = lambda payload: calls.append(payload) or (True, "已报名（2 个角色）")
fake_feishu.replies.clear()
app._handle_message(
    event(
        "/rt 离线圆桌测试",
        message_id="om_rt",
        chat_type="group",
        mentions=[settings.bot_open_id, pair[1].open_id],
    )
)
check("圆桌报名被投递", len(calls) == 1)
check("报名只报自己一个角色", calls and calls[0].get("role_key") == "product")
check("报名带 precise 标记", calls and calls[0].get("precise") is True)
check("报名带期望人数", calls and calls[0].get("expected") == 2)
check("圆桌报名成功后当前机器人不重复回复", not fake_feishu.replies)

# 没被 @ 到的机器人不应该报名（避免所有机器人都抢着进圆桌）。
calls.clear()
app._handle_message(
    event(
        "/rt 别人的圆桌",
        message_id="om_rt_other",
        chat_type="group",
        mentions=[pair[1].open_id],
    )
)
check("没被 @ 的机器人不报名", not calls)

# 群聊普通提问：先即时回执，再给最终答案，不再长时间静默。
fake_feishu.replies.clear()
app._handle_message(
    event(
        "普通群聊问题",
        message_id="om_group_ack",
        chat_type="group",
        mentions=[settings.bot_open_id],
    )
)
check("群聊先回正在思考", any("正在思考" in text for _, text in fake_feishu.replies))
check("群聊最终答案仍正常", any("离线测试回复" in text for _, text in fake_feishu.replies))

# 超时必须给用户可见反馈；原消息回复失败时，自动改为直接发到会话。
import httpx  # noqa: E402
from openai import APITimeoutError  # noqa: E402


class TimeoutLLM:
    def chat(self, role, history, user_text, extra_rules=""):
        raise APITimeoutError(request=httpx.Request("POST", "https://example.invalid/v1/chat"))


class ReplyFailFeishu(FakeFeishu):
    def reply(self, message_id, text):
        self.replies.append((message_id, text))
        return False


app.llm = TimeoutLLM()
fallback_feishu = ReplyFailFeishu(fake_feishu.real)
app.feishu = fallback_feishu
app._answer(
    types.SimpleNamespace(message_id="om_timeout", chat_id="oc_test_main", chat_type="p2p"),
    settings.roles[0],
    "触发超时",
    "timeout-test-session",
)
check("超时给出明确提示", any("模型响应超时" in text and "120" in text for _, text in fallback_feishu.replies))
check("回复失败时直接发送到会话", any(mid == "oc_test_main" for mid, _ in fallback_feishu.replies))

# 富文本（post）消息：带编号列表/格式排版的消息在飞书里是 post 而不是 text，
# 之前会被静默忽略（群里 @ 多个机器人开圆桌没反应就是这个原因）。
import json as _json  # noqa: E402


def post_event(paragraphs, *, message_id, mentions=None):
    mention_objects = [
        types.SimpleNamespace(id=types.SimpleNamespace(open_id=oid), key="")
        for oid in mentions or []
    ]
    sender = types.SimpleNamespace(
        sender_id=types.SimpleNamespace(open_id="ou_test_user"),
        sender_type="user",
    )
    message = types.SimpleNamespace(
        message_id=message_id,
        chat_id="oc_test_main",
        chat_type="group",
        message_type="post",
        content=_json.dumps({"title": "", "content": paragraphs}, ensure_ascii=False),
        mentions=mention_objects,
    )
    return types.SimpleNamespace(event=types.SimpleNamespace(sender=sender, message=message))


parsed = fake_feishu.real.parse_event(
    post_event(
        [
            [{"tag": "text", "text": "1. 基于R view C view结合DSPF ECO修改版图"}],
            [{"tag": "text", "text": "2. dspf必须抽geometry信息"}],
            [
                {"tag": "at", "user_id": "ou_x", "user_name": "EDA·寄生后仿专家"},
                {"tag": "text", "text": " /rt 头脑风暴：还缺什么功能吗"},
            ],
        ],
        message_id="om_post_1",
        mentions=[settings.bot_open_id],
    )
)
check("post 消息能解析", parsed is not None)
check("post 保留编号列表文本", parsed is not None and "1. 基于R view" in parsed.text and "2. dspf" in parsed.text)
check("post 保留 /rt 触发词", parsed is not None and "/rt 头脑风暴" in parsed.text)
check("post 识别 @ 机器人", parsed is not None and parsed.mentioned_bot)

# ---------- 文件 / 图片：出站 /send、模型附件指令、入站附件 ----------

app.feishu = fake_feishu
app.llm = FakeLLM()
app.brainstorm.llm = app.llm

media_file = Path(TMP) / "report.csv"
media_file.write_text("a,b\n1,2\n", encoding="utf-8")

fake_feishu.replies.clear()
fake_feishu.media.clear()
app._handle_message(event(f"/send {media_file}", message_id="om_send_ok"))
check("/send 发送成功有反馈", any("已发送" in text for _, text in fake_feishu.replies))
check(
    "/send 调用了发媒体接口",
    bool(fake_feishu.media)
    and fake_feishu.media[-1][1].resolve() == media_file.resolve(),
)

fake_feishu.replies.clear()
fake_feishu.media.clear()
app._handle_message(event("/send /etc/hosts", message_id="om_send_denied"))
check("/send 拒绝白名单外路径", any("无法发送" in text for _, text in fake_feishu.replies))
check("/send 拒绝时未发送", not fake_feishu.media)

fake_feishu.replies.clear()
app._handle_message(event("/send", message_id="om_send_usage"))
check("/send 缺参数给出用法", any("用法" in text for _, text in fake_feishu.replies))


class MediaLLM:
    def chat(self, role, history, user_text, extra_rules=""):
        return f"报表如下，请查收。\n[[附件: {media_file}]]"


app.llm = MediaLLM()
app.brainstorm.llm = app.llm
fake_feishu.replies.clear()
fake_feishu.media.clear()
app._answer(
    types.SimpleNamespace(message_id="om_attach", chat_id="oc_test_main", chat_type="p2p"),
    settings.roles[0],
    "把报表发我",
    "media-test-session",
)
check("附件指令触发发送", any(kind == "reply" for kind, _ in fake_feishu.media))
check("附件指令从正文里移除", all("[[附件" not in text for _, text in fake_feishu.replies))
check("回复里说明附件已发送", any("📎 附件" in text for _, text in fake_feishu.replies))


def media_event(*, message_id, message_type, content):
    sender = types.SimpleNamespace(
        sender_id=types.SimpleNamespace(open_id="ou_test_user"),
        sender_type="user",
    )
    message = types.SimpleNamespace(
        message_id=message_id,
        chat_id="oc_test_main",
        chat_type="p2p",
        message_type=message_type,
        content=_json.dumps(content, ensure_ascii=False),
        mentions=[],
    )
    return types.SimpleNamespace(event=types.SimpleNamespace(sender=sender, message=message))


parsed_file = fake_feishu.real.parse_event(
    media_event(
        message_id="om_file_evt",
        message_type="file",
        content={"file_key": "file_v3_x", "file_name": "spec.pdf"},
    )
)
check(
    "文件消息解析出附件",
    parsed_file is not None
    and parsed_file.attachments
    and parsed_file.attachments[0].file_key == "file_v3_x",
)
check("文件消息文本含文件名", parsed_file is not None and "spec.pdf" in parsed_file.text)

parsed_image = fake_feishu.real.parse_event(
    media_event(message_id="om_image_evt", message_type="image", content={"image_key": "img_v3_y"})
)
check(
    "图片消息解析出附件",
    parsed_image is not None
    and parsed_image.attachments
    and parsed_image.attachments[0].kind == "image",
)


class CapturingLLM:
    def __init__(self):
        self.user_text = ""
        self.extra_rules = ""

    def chat(self, role, history, user_text, extra_rules=""):
        self.user_text = user_text
        self.extra_rules = extra_rules
        return "已读取文件"


capture = CapturingLLM()
app.llm = capture
app.brainstorm.llm = capture
fake_feishu.replies.clear()
app._handle_message(
    media_event(
        message_id="om_file_in",
        message_type="file",
        content={"file_key": "file_v3_z", "file_name": "notes.txt"},
    )
)
check("入站文件内容交给模型", "hello world" in capture.user_text)
check("入站文件已落盘", any(Path(os.environ["INCOMING_DIR"]).rglob("notes.txt")))
check("入站文件消息有回复", any("已读取文件" in text for _, text in fake_feishu.replies))

# 消息里带飞书云文档链接时，先抓成上下文再交给模型。
class FakeDocs:
    def __init__(self):
        self.seen = []

    def build_context(self, text):
        self.seen.append(text)
        # 足够长的正文：用来证明圆桌拿到的不是被截断到 120 字的话题标题
        body = "焊盘与走线的寄生电阻估算需要结合 WPE/LoD 效应与电源 IR drop。" * 60
        return (
            "【飞书云文档内容】\n来源：https://acme.feishu.cn/docx/AbC123\n类型：飞书文档\n\n"
            f"离线文档正文\n{body}\n【文档内容结束】"
        )


app.docs = FakeDocs()
capture.user_text = ""
fake_feishu.replies.clear()
app._handle_message(event("看看 https://acme.feishu.cn/docx/AbC123", message_id="om_doc_in"))
check("有文档链接时抓取云文档", "离线文档正文" in capture.user_text)
check("文档上下文与用户消息一起交给模型", "用户消息：" in capture.user_text)
check("带文档链接的消息有回复", any("已读取文件" in text for _, text in fake_feishu.replies))

# ---------- 输入能力一致性：圆桌/头脑风暴必须能读单机器人能读的所有输入 ----------
# 背景：线上事故是「云文档只在普通问答分支注入」，圆桌报名只拿到 120 字标题。
# 这三条断言锁住「一份输入、三条链路」——新增输入能力时改一处即可，链路不再掉队。

app.llm = FakeLLM()
app.brainstorm.llm = app.llm
app.docs = FakeDocs()

calls.clear()
fake_feishu.replies.clear()
app._handle_message(
    event(
        "头脑风暴：这份文档里的问题怎么解 https://acme.feishu.cn/docx/AbC123",
        message_id="om_rt_doc",
        chat_type="group",
        mentions=[settings.bot_open_id, pair[1].open_id],
    )
)
rt_payload = calls[0] if calls else {}
check("圆桌+云文档：报名被投递", bool(rt_payload))
check("圆桌+云文档：报名内容含文档正文", "离线文档正文" in rt_payload.get("user_text", ""))
check("圆桌+云文档：内容远长于 120 字标题", len(rt_payload.get("user_text", "")) > 200)
check("圆桌+云文档：本机器人不抢答", not fake_feishu.replies)


def post_media_event(*, message_id, paragraphs, mentions=None, chat_type="group"):
    mention_objects = [
        types.SimpleNamespace(id=types.SimpleNamespace(open_id=oid), key="")
        for oid in mentions or []
    ]
    sender = types.SimpleNamespace(
        sender_id=types.SimpleNamespace(open_id="ou_test_user"),
        sender_type="user",
    )
    message = types.SimpleNamespace(
        message_id=message_id,
        chat_id="oc_test_main",
        chat_type=chat_type,
        message_type="post",
        content=_json.dumps({"title": "", "content": paragraphs}, ensure_ascii=False),
        mentions=mention_objects,
    )
    return types.SimpleNamespace(event=types.SimpleNamespace(sender=sender, message=message))


# 富文本「文字 + 图片」混排：附件也要进圆桌（图片落盘、路径交给每个角色）。
calls.clear()
fake_feishu.replies.clear()
app._handle_message(
    post_media_event(
        message_id="om_rt_post_img",
        paragraphs=[
            [{"tag": "text", "text": "头脑风暴：这张版图截图里寄生电阻偏大"}],
            [{"tag": "img", "image_key": "img_v3_post_1"}],
        ],
        mentions=[settings.bot_open_id, pair[1].open_id],
    )
)
post_payload = calls[0] if calls else {}
check("圆桌+富文本图片：仍然进入圆桌", bool(post_payload))
check(
    "圆桌+富文本图片：报名内容含图片说明",
    "用户上传了一张图片" in post_payload.get("user_text", ""),
)
check(
    "圆桌+富文本图片：报名内容含落盘路径",
    "已保存到" in post_payload.get("user_text", ""),
)
check("圆桌+富文本图片：本机器人不抢答", not fake_feishu.replies)

# 单机器人头脑风暴开场：同样要带云文档正文，而不是只有一句话话题。
capture.user_text = ""
fake_feishu.replies.clear()
app.llm = capture
app.brainstorm.llm = capture
app._handle_message(
    event(
        "头脑风暴：这份文档里的问题怎么解 https://acme.feishu.cn/docx/AbC123",
        message_id="om_bs_doc",
    )
)
check("头脑风暴+云文档：开场提示词含文档正文", "离线文档正文" in capture.user_text)
check("头脑风暴+云文档：提示词仍保留话题", "话题：" in capture.user_text)
if app.brainstorm.has_active("oc_test_main", "product"):
    app._handle_message(event("/bs end", message_id="om_bs_doc_end"))
check("头脑风暴+云文档：话题正常收尾", not app.brainstorm.has_active("oc_test_main", "product"))

# 单对单问答（私聊 / 群里只问一个机器人）：篇幅上限放宽，圆桌/头脑风暴不受影响。
capture.extra_rules = ""
capture.user_text = ""
app.llm = capture
app.brainstorm.llm = capture
fake_feishu.replies.clear()
app._handle_message(event("普通问答：寄生电阻怎么提准？", message_id="om_chat_style"))
check(
    "单对单问答带上放宽约束",
    "放宽" in capture.extra_rules and "600" in capture.extra_rules,
)
check("单对单问答正常回复", any("已读取文件" in text for _, text in fake_feishu.replies))

# 放开的是「问答」而不是「多机器人讨论」：头脑风暴开场不追加放宽约束。
capture.extra_rules = ""
fake_feishu.replies.clear()
app._handle_message(event("头脑风暴：换个角度聊寄生电阻", message_id="om_bs_style"))
check("头脑风暴不追加放宽约束", capture.extra_rules == "")
if app.brainstorm.has_active("oc_test_main", "product"):
    app._handle_message(event("/bs end", message_id="om_bs_style_end"))

failed = [name for name, ok in checks if not ok]
if failed:
    print(f"❌ 失败：{failed}")
    raise SystemExit(1)
print(f"✅ 主消息链路 {len(checks)} 项检查全部通过")
