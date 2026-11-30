"""飞书客户端封装：解析消息事件、判断 @、发送/回复消息（文本 + 文件/图片）、事件去重。"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import lark_oapi as lark
import requests
from dotenv import load_dotenv
from lark_oapi.api.im.v1 import (
    CreateFileRequest,
    CreateFileRequestBody,
    CreateImageRequest,
    CreateImageRequestBody,
    CreateMessageRequest,
    CreateMessageRequestBody,
    GetMessageResourceRequest,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
)

from .config import Settings
from .media import feishu_file_type, is_image, safe_filename

logger = logging.getLogger(__name__)

# 匹配飞书消息里的 @ 标记：<at user_id="ou_xxx">名字</at>
_AT_PATTERN = re.compile(r"<at\b[^>]*>.*?</at>", re.DOTALL)

# 支持解析的带附件消息类型（图片/文件/音视频/表情包）
MEDIA_MSG_TYPES = frozenset({"image", "file", "media", "audio", "sticker"})

# 图片消息下载时使用的资源类型
_IMAGE_RESOURCE_TYPE = "image"


def _post_to_text(content: dict) -> str:
    """把飞书富文本（post）消息展平为纯文本。

    post 的 content 结构：{"title": "...", "content": [[{"tag": "text", "text": ...},
    {"tag": "at", "user_id": "ou_...", "user_name": "..."}, ...], ...]}
    每个内层列表是一个段落，段落之间用换行连接。
    """
    parts: list[str] = []
    title = str(content.get("title") or "").strip()
    if title:
        parts.append(title)
    for para in content.get("content") or []:
        if not isinstance(para, list):
            continue
        line: list[str] = []
        for el in para:
            if not isinstance(el, dict):
                continue
            tag = el.get("tag")
            if tag in ("text", "a"):
                line.append(str(el.get("text") or ""))
            elif tag == "at":
                name = str(el.get("user_name") or "").strip()
                if name:
                    line.append(f"@{name}")
        text_line = "".join(line).strip()
        if text_line:
            parts.append(text_line)
    return "\n".join(parts)


def _post_media(content: dict) -> list[tuple[str, str]]:
    """提取富文本里的图片/文件元素，返回 [(kind, key)]（保持出现顺序）。

    富文本消息可以「一段文字 + 一张图」混排，单机器人能看图占位、能抽文件正文，
    圆桌/头脑风暴也必须能拿到同样的输入，所以这里把媒体元素也解析成附件。
    """
    found: list[tuple[str, str]] = []
    for para in content.get("content") or []:
        if not isinstance(para, list):
            continue
        for el in para:
            if not isinstance(el, dict):
                continue
            tag = el.get("tag")
            if tag == "img":
                key = str(el.get("image_key") or "")
                if key:
                    found.append(("image", key))
            elif tag in ("media", "file"):
                key = str(el.get("file_key") or "")
                if key:
                    found.append(("file", key))
    return found


@dataclass
class Attachment:
    """入站消息里的一个附件（图片/文件），需要再调 resources 接口才能拿到内容。"""

    kind: str  # "image" / "file"
    file_key: str
    name: str = ""
    message_id: str = ""


@dataclass
class IncomingMessage:
    """解析后的入站消息。"""

    message_id: str
    chat_id: str
    chat_type: str  # "p2p" 单聊 / "group" 群聊
    sender_id: str
    sender_type: str
    text: str
    mentioned_bot: bool
    # 本条消息里被 @ 的全部 open_id（按 @ 出现顺序），圆桌模式用来解析参与者
    mention_open_ids: list[str] = field(default_factory=list)
    mention_names: list[str] = field(default_factory=list)
    # 消息携带的图片/文件（text 会是「【用户发送了文件：xxx】」这类占位描述）
    attachments: list[Attachment] = field(default_factory=list)


class FeishuClient:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.client = (
            lark.Client.builder()
            .app_id(settings.app_id)
            .app_secret(settings.app_secret)
            .build()
        )
        # 机器人 open_id：用于精确判断群里是否 @了本机器人
        # 优先级：.env 手动配置 > 启动时自动从飞书 REST API 拉取
        self.bot_open_id: str | None = settings.bot_open_id or None
        if self.bot_open_id:
            logger.info("机器人 open_id：%s（来自 .env 配置）", self.bot_open_id)
        else:
            logger.info("未配置 FEISHU_BOT_OPEN_ID，将在启动时自动获取")
        # 事件去重：message_id -> 首次seen时间戳
        self._seen: dict[str, float] = {}
        self._seen_lock = threading.RLock()

    def refresh_bot_open_id(self) -> None:
        """获取机器人自身 open_id，用于精确判断群里是否 @了本机器人。

        若 .env 已配置则直接使用；否则通过飞书官方 REST API 自动获取
        （新版 lark-oapi SDK 移除了 bot.v3.info 封装，但 REST 接口仍在）：
          1) POST /open-apis/auth/v3/tenant_access_token/internal 换 token
          2) GET  /open-apis/bot/v3/info 拿 open_id
        失败不影响主流程：降级为「mentions 非空即视为被 @」。
        """
        if self.bot_open_id:
            return
        try:
            resp = requests.post(
                "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
                json={
                    "app_id": self.settings.app_id,
                    "app_secret": self.settings.app_secret,
                },
                timeout=10,
            )
            data = resp.json()
            if data.get("code") != 0:
                logger.warning("获取 tenant_access_token 失败：code=%s msg=%s", data.get("code"), data.get("msg"))
                return
            token = data.get("tenant_access_token", "")
            info = requests.get(
                "https://open.feishu.cn/open-apis/bot/v3/info",
                headers={"Authorization": f"Bearer {token}"},
                timeout=10,
            ).json()
            if info.get("code") == 0:
                open_id = (info.get("bot") or {}).get("open_id", "")
                if open_id:
                    self.bot_open_id = open_id
                    logger.info("机器人 open_id：%s（自动获取，精确判断群里 @）", open_id)
                    return
            logger.warning("获取机器人信息失败：code=%s msg=%s", info.get("code"), info.get("msg"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("自动获取机器人 open_id 失败：%s", exc)
        logger.warning("群聊 @ 判断降级为「mentions 非空即视为被 @」")

    # ---------- 去重 ----------

    def is_duplicate(self, message_id: str) -> bool:
        now = time.time()
        with self._seen_lock:
            # 清理 10 分钟前的记录
            stale = [k for k, t in self._seen.items() if now - t > 600]
            for k in stale:
                self._seen.pop(k, None)
            if message_id in self._seen:
                return True
            self._seen[message_id] = now
            return False

    # ---------- 解析 ----------

    def parse_event(self, data) -> IncomingMessage | None:
        """把 im.message.receive_v1 事件解析成 IncomingMessage（含图片/文件附件）。"""
        try:
            event = data.event
            msg = event.message
            msg_type = msg.message_type
            if msg_type not in ("text", "post", *MEDIA_MSG_TYPES):
                # 其它类型（合并转发等）暂不处理，INFO 级别便于线上排查
                logger.info("忽略不支持的消息类型：%s", msg_type)
                return None

            content = json.loads(msg.content or "{}")
            attachments: list[Attachment] = []
            message_id = msg.message_id or ""
            if msg_type == "post":
                raw_text = _post_to_text(content)
                # 富文本里的图片/文件也当附件处理：下载 → 落盘 → 文本抽取说明，
                # 由 main.py::_build_user_input 统一拼进模型输入（圆桌/头脑风暴同样受益）。
                for kind, key in _post_media(content):
                    attachments.append(
                        Attachment(kind=kind, file_key=key, message_id=message_id)
                    )
            elif msg_type == "text":
                raw_text = content.get("text", "")
            elif msg_type == "image":
                image_key = str(content.get("image_key") or "")
                if image_key:
                    attachments.append(
                        Attachment(kind="image", file_key=image_key, message_id=message_id)
                    )
                    raw_text = "【用户发送了一张图片】"
                else:
                    raw_text = ""
            elif msg_type == "sticker":
                file_key = str(content.get("file_key") or "")
                if file_key:
                    # 表情包本质是图片资源，按图片下载
                    attachments.append(
                        Attachment(kind="image", file_key=file_key, message_id=message_id)
                    )
                raw_text = "【用户发送了一个表情包】"
            else:  # file / media / audio
                file_key = str(content.get("file_key") or "")
                name = str(content.get("file_name") or "").strip() or "未命名文件"
                if file_key:
                    attachments.append(
                        Attachment(
                            kind="file", file_key=file_key, name=name, message_id=message_id
                        )
                    )
                raw_text = f"【用户发送了文件：{name}】"

            mentions = msg.mentions or []
            mentioned_bot = self._is_bot_mentioned(mentions)
            mention_open_ids = self._mention_open_ids(mentions)
            mention_names = self._mention_names(mentions)

            # 去掉 @ 标记，得到纯文本
            text = _AT_PATTERN.sub("", raw_text).strip()

            sender = event.sender
            return IncomingMessage(
                message_id=message_id,
                chat_id=msg.chat_id or "",
                chat_type=msg.chat_type or "",
                sender_id=getattr(sender.sender_id, "open_id", "") if sender and sender.sender_id else "",
                sender_type=sender.sender_type if sender else "",
                text=text,
                mentioned_bot=mentioned_bot,
                mention_open_ids=mention_open_ids,
                mention_names=mention_names,
                attachments=attachments,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("解析飞书事件失败：%s", exc)
            return None

    @staticmethod
    def _mention_names(mentions) -> list[str]:
        """按出现顺序取出被 @ 的显示名（如「EDA·产品工程师」），用于 open_id 缺失时兜底匹配。"""
        names: list[str] = []
        for m in mentions or []:
            name = (getattr(m, "name", "") or "").strip()
            if name and name not in names:
                names.append(name)
        return names

    @staticmethod
    def _mention_open_ids(mentions) -> list[str]:
        """按出现顺序取出被 @ 的 open_id（去重）。"""
        ids: list[str] = []
        for m in mentions or []:
            mid = getattr(m, "id", None)
            open_id = ""
            if mid is None:
                open_id = ""
            elif isinstance(mid, str):
                open_id = mid
            else:
                open_id = getattr(mid, "open_id", "") or ""
            if not open_id:
                key = getattr(m, "key", "") or ""
                if key.startswith("ou_"):
                    open_id = key
            if open_id and open_id not in ids:
                ids.append(open_id)
        return ids

    def _is_bot_mentioned(self, mentions) -> bool:
        if not mentions:
            return False
        if self.bot_open_id:
            for m in mentions:
                # 新版 SDK：m.id 是 UserId 对象，open_id 在其中；旧版可能是字符串
                mid = getattr(m, "id", None)
                id_open = getattr(mid, "open_id", None) if mid is not None else None
                if id_open == self.bot_open_id or mid == self.bot_open_id:
                    return True
                if getattr(m, "key", None) == self.bot_open_id:
                    return True
            return False
        # 降级：群里只要有 @ 就认为在跟机器人说话
        return True

    # ---------- 发送：文本 ----------

    def reply(self, message_id: str, text: str) -> bool:
        """回复某条消息（在原消息下形成对话串），成功返回 True。"""
        request = (
            ReplyMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                ReplyMessageRequestBody.builder()
                .msg_type("text")
                .content(json.dumps({"text": text}, ensure_ascii=False))
                .build()
            )
            .build()
        )
        try:
            resp = self.client.im.v1.message.reply(request)
            if resp.success():
                return True
            logger.error("回复消息失败：code=%s msg=%s", resp.code, resp.msg)
            return False
        except Exception as exc:  # noqa: BLE001
            logger.exception("回复消息异常：%s", exc)
            return False

    def send_to_chat(self, chat_id: str, text: str) -> bool:
        """主动向会话发送消息（不依赖原消息）。"""
        request = (
            CreateMessageRequest.builder()
            .receive_id_type("chat_id")
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(chat_id)
                .msg_type("text")
                .content(json.dumps({"text": text}, ensure_ascii=False))
                .build()
            )
            .build()
        )
        try:
            resp = self.client.im.v1.message.create(request)
            if resp.success():
                return True
            logger.error("发送消息失败：code=%s msg=%s", resp.code, resp.msg)
            return False
        except Exception as exc:  # noqa: BLE001
            logger.exception("发送消息异常：%s", exc)
            return False

    # ---------- 发送：文件 / 图片 ----------

    def _upload_image(self, path: Path) -> str | None:
        """上传图片拿 image_key；失败返回 None（已打日志）。"""
        try:
            with path.open("rb") as fh:
                request = CreateImageRequest.builder().request_body(
                    CreateImageRequestBody.builder().image_type("message").image(fh).build()
                ).build()
                resp = self.client.im.v1.image.create(request)
            if resp.success() and resp.data and resp.data.image_key:
                return resp.data.image_key
            logger.error("上传图片失败：code=%s msg=%s", resp.code, resp.msg)
        except Exception as exc:  # noqa: BLE001
            logger.exception("上传图片异常：%s（%s）", path, exc)
        return None

    def _upload_file(self, path: Path) -> str | None:
        """上传文件拿 file_key；失败返回 None（已打日志）。"""
        try:
            with path.open("rb") as fh:
                request = CreateFileRequest.builder().request_body(
                    CreateFileRequestBody.builder()
                    .file_type(feishu_file_type(path))
                    .file_name(safe_filename(path.name))
                    .file(fh)
                    .build()
                ).build()
                resp = self.client.im.v1.file.create(request)
            if resp.success() and resp.data and resp.data.file_key:
                return resp.data.file_key
            logger.error("上传文件失败：code=%s msg=%s", resp.code, resp.msg)
        except Exception as exc:  # noqa: BLE001
            logger.exception("上传文件异常：%s（%s）", path, exc)
        return None

    def build_media_content(self, path: str | Path) -> tuple[str, str] | None:
        """上传本地文件，返回 (msg_type, content_json)；失败返回 None。"""
        path = Path(path)
        if is_image(path):
            image_key = self._upload_image(path)
            if not image_key:
                return None
            return "image", json.dumps({"image_key": image_key})
        file_key = self._upload_file(path)
        if not file_key:
            return None
        return "file", json.dumps({"file_key": file_key})

    def send_media(self, chat_id: str, path: str | Path) -> bool:
        """向会话发送本机文件或图片（自动区分 image/file）。"""
        info = self.build_media_content(path)
        if not info:
            return False
        msg_type, content = info
        request = (
            CreateMessageRequest.builder()
            .receive_id_type("chat_id")
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(chat_id)
                .msg_type(msg_type)
                .content(content)
                .build()
            )
            .build()
        )
        try:
            resp = self.client.im.v1.message.create(request)
            if resp.success():
                return True
            logger.error("发送媒体消息失败：code=%s msg=%s", resp.code, resp.msg)
            return False
        except Exception as exc:  # noqa: BLE001
            logger.exception("发送媒体消息异常：%s", exc)
            return False

    def reply_media(self, message_id: str, path: str | Path) -> bool:
        """以「回复」形式发送本机文件或图片。"""
        info = self.build_media_content(path)
        if not info:
            return False
        msg_type, content = info
        request = (
            ReplyMessageRequest.builder()
            .message_id(message_id)
            .request_body(
                ReplyMessageRequestBody.builder().msg_type(msg_type).content(content).build()
            )
            .build()
        )
        try:
            resp = self.client.im.v1.message.reply(request)
            if resp.success():
                return True
            logger.error("回复媒体消息失败：code=%s msg=%s", resp.code, resp.msg)
            return False
        except Exception as exc:  # noqa: BLE001
            logger.exception("回复媒体消息异常：%s", exc)
            return False

    # ---------- 下载入站附件 ----------

    def download_resource(
        self, message_id: str, file_key: str, kind: str = "file"
    ) -> bytes | None:
        """下载消息里的图片/文件资源；kind 为 "image" 或 "file"。"""
        resource_type = _IMAGE_RESOURCE_TYPE if kind == "image" else "file"
        try:
            request = (
                GetMessageResourceRequest.builder()
                .message_id(message_id)
                .file_key(file_key)
                .type(resource_type)
                .build()
            )
            resp = self.client.im.v1.message_resource.get(request)
            if not resp.success():
                logger.error("下载消息资源失败：code=%s msg=%s", resp.code, resp.msg)
                return None
            raw = resp.file
            if raw is None:
                return None
            if hasattr(raw, "getvalue"):
                return raw.getvalue()
            if hasattr(raw, "read"):
                return raw.read()
            return bytes(raw)  # pragma: no cover - 兜底
        except Exception as exc:  # noqa: BLE001
            logger.exception("下载消息资源异常：%s", exc)
            return None
