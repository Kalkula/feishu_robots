"""媒体文件工具：类型判定、飞书 file_type 映射、发送路径白名单校验、入站文件落盘。

设计要点：
- 群成员可以让机器人发本地文件，所以必须限制可读目录（否则可能把 ~/.ssh 之类发出去）；
  允许目录由 Settings.media_allowed_dirs 控制（环境变量 MEDIA_ALLOWED_DIRS 覆盖）。
- 只接受「绝对路径 + 已存在的普通文件」；符号链接按真实路径（resolve）校验。
- 图片与文件的大小上限不同：图片 10MB、其它文件 30MB（飞书接口限制）。
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from .config import ROOT_DIR

# 飞书图片消息支持的扩展名（im/v1/images 上传）
IMAGE_EXTS = {
    ".png", ".jpg", ".jpeg", ".webp", ".gif",
    ".bmp", ".ico", ".tif", ".tiff", ".heic",
}

# 飞书 im/v1/files 的 file_type 枚举：只认这些值，其它一律按二进制文件 stream 上传
FEISHU_FILE_TYPES = {
    ".pdf": "pdf",
    ".doc": "doc",
    ".docx": "doc",
    ".xls": "xls",
    ".xlsx": "xls",
    ".ppt": "ppt",
    ".pptx": "ppt",
    ".mp4": "mp4",
    ".mov": "mp4",
    ".opus": "opus",
}

IMAGE_MAX_BYTES = 10 * 1024 * 1024   # 飞书图片上限 10MB
FILE_MAX_BYTES = 30 * 1024 * 1024    # 飞书文件上限 30MB

# 入站附件落盘目录（data/incoming/<message_id>/<文件名>）；可用 INCOMING_DIR 覆盖（测试用）
INCOMING_DIR = Path(
    os.getenv("INCOMING_DIR", str(ROOT_DIR / "data" / "incoming"))
)


class MediaError(ValueError):
    """发送媒体前的校验错误；message 可直接展示给用户。"""


def is_image(path: str | Path) -> bool:
    return Path(path).suffix.lower() in IMAGE_EXTS


def feishu_file_type(path: str | Path) -> str:
    """把本地扩展名映射成飞书 file_type，未知类型用 stream。"""
    return FEISHU_FILE_TYPES.get(Path(path).suffix.lower(), "stream")


def max_bytes_for(path: str | Path) -> int:
    return IMAGE_MAX_BYTES if is_image(path) else FILE_MAX_BYTES


def format_size(size: int) -> str:
    value = float(max(0, size))
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def safe_filename(name: str) -> str:
    """清洗文件名：去掉路径分隔符/控制字符，保留可读性。"""
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", (name or "").strip())
    cleaned = cleaned.strip(". ")
    return cleaned[:120] or "file"


def resolve_media_path(
    raw: str,
    allowed_roots: list[Path] | tuple[Path, ...],
    max_bytes: int | None = None,
) -> Path:
    """校验用户给的路径并返回真实路径；不合法时抛 MediaError。

    校验项：非空、绝对路径（支持 ~ 与 $VAR）、存在、是普通文件、位于允许目录内、大小不超限。
    """
    text = (raw or "").strip().strip("'\"")
    if not text:
        raise MediaError("请提供文件路径，例如：/send ~/Documents/report.pdf")

    path = Path(os.path.expandvars(text)).expanduser()
    if not path.is_absolute():
        raise MediaError(f"请使用绝对路径（或 ~ 开头）：{text}")

    try:
        path = path.resolve()
    except OSError as exc:  # 路径过长/符号链接环等
        raise MediaError(f"路径无法解析：{text}（{exc}）") from exc

    if not path.exists():
        raise MediaError(f"文件不存在：{path}")
    if not path.is_file():
        raise MediaError(f"不是普通文件：{path}")

    real_roots = [root.expanduser().resolve() for root in allowed_roots]
    if not any(path == root or root in path.parents for root in real_roots):
        raise MediaError("该文件不在允许发送的目录内（可用 MEDIA_ALLOWED_DIRS 配置）")

    limit = max_bytes_for(path)
    if max_bytes is not None:
        limit = min(limit, max_bytes)

    size = path.stat().st_size
    if size <= 0:
        raise MediaError(f"文件为空，无法发送：{path.name}")
    if size > limit:
        raise MediaError(f"{path.name} 大小 {format_size(size)}，超过上限 {format_size(limit)}")
    return path


def save_incoming_media(data: bytes, message_id: str, name: str) -> Path:
    """把入站图片/文件保存到 data/incoming/<message_id>/ 下，返回落盘路径。"""
    target_dir = INCOMING_DIR / safe_filename(message_id or "unknown")
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / safe_filename(name)
    path.write_bytes(data)
    return path
