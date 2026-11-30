"""媒体工具单测：路径白名单、类型映射、附件指令解析（离线，不联网）。"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="media-test-"))
os.environ["INCOMING_DIR"] = str(TMP / "incoming")

from main import _extract_attachments  # noqa: E402
from src.media import (  # noqa: E402
    FILE_MAX_BYTES,
    IMAGE_MAX_BYTES,
    MediaError,
    feishu_file_type,
    format_size,
    is_image,
    max_bytes_for,
    resolve_media_path,
    safe_filename,
    save_incoming_media,
)

checks = []


def check(name, condition):
    checks.append((name, bool(condition)))
    print(("  ✅ " if condition else "  ❌ ") + name)


def expect_error(fn, contains=""):
    try:
        fn()
    except MediaError as exc:
        return contains in str(exc)
    return False


# ---------- 路径校验 ----------
png = TMP / "封面.PNG"
png.write_bytes(b"x" * 100)
check("允许目录内的文件可以发送", resolve_media_path(str(png), [TMP]) == png.resolve())
check("~ 与相对目录会被规范到绝对路径", resolve_media_path(str(png), [TMP]).is_absolute())

outside = Path(tempfile.gettempdir()) / "outside-media-test.txt"
outside.write_text("secret", encoding="utf-8")
check(
    "白名单外文件被拒绝",
    expect_error(lambda: resolve_media_path(str(outside), [TMP]), "不在允许发送的目录"),
)
check(
    "不存在的文件被拒绝",
    expect_error(lambda: resolve_media_path(str(TMP / "nope.pdf"), [TMP]), "不存在"),
)
check(
    "相对路径被拒绝",
    expect_error(lambda: resolve_media_path("a.txt", [TMP]), "绝对路径"),
)
check(
    "空路径被拒绝",
    expect_error(lambda: resolve_media_path("  ", [TMP]), "请提供文件路径"),
)

empty = TMP / "empty.txt"
empty.write_bytes(b"")
check("空文件被拒绝", expect_error(lambda: resolve_media_path(str(empty), [TMP]), "文件为空"))

big_image = TMP / "big.png"
with big_image.open("wb") as fh:
    fh.truncate(IMAGE_MAX_BYTES + 1)
check(
    "超过 10MB 的图片被拒绝",
    expect_error(lambda: resolve_media_path(str(big_image), [TMP]), "超过上限"),
)

big_file = TMP / "big.bin"
with big_file.open("wb") as fh:
    fh.truncate(IMAGE_MAX_BYTES + 1)
check("10MB 出头的普通文件可以发送", resolve_media_path(str(big_file), [TMP]) == big_file.resolve())
with big_file.open("wb") as fh:
    fh.truncate(FILE_MAX_BYTES + 1)
check(
    "超过 30MB 的普通文件被拒绝",
    expect_error(lambda: resolve_media_path(str(big_file), [TMP]), "超过上限"),
)

link = TMP / "link.png"
link.symlink_to(outside)
check(
    "指向白名单外的符号链接被拒绝",
    expect_error(lambda: resolve_media_path(str(link), [TMP]), "不在允许发送的目录"),
)

# ---------- 类型与展示 ----------
check("识别图片扩展名", is_image("a.jpg") and is_image("B.WebP") and not is_image("a.pdf"))
check("pdf 映射为 pdf", feishu_file_type("x.pdf") == "pdf")
check("docx 映射为 doc", feishu_file_type("x.docx") == "doc")
check("xlsx 映射为 xls", feishu_file_type("x.xlsx") == "xls")
check("未知类型用 stream", feishu_file_type("x.bin") == "stream")
check("图片上限 10MB", max_bytes_for("a.png") == IMAGE_MAX_BYTES)
check("文件上限 30MB", max_bytes_for("a.zip") == FILE_MAX_BYTES)
check("大小格式化", format_size(1024) == "1.0 KB" and format_size(1536) == "1.5 KB")
check("文件名清洗", safe_filename("../a/b:c?.pdf") == "_a_b_c_.pdf")
check("空文件名兜底", safe_filename("") == "file")

# ---------- 入站附件落盘 ----------
saved = save_incoming_media(b"hello", "om_1", "../报告.txt")
check("入站附件落盘并可读", saved.exists() and saved.read_bytes() == b"hello")
check("入站附件路径被清洗", saved.parent.name == "om_1" and saved.name == "_报告.txt")

# ---------- 模型附件指令 ----------
clean, paths = _extract_attachments("报表如下\n[[附件: /tmp/a.pdf]]")
check("解析 [[附件: path]]", paths == ["/tmp/a.pdf"] and clean == "报表如下")
clean2, paths2 = _extract_attachments("文件：\n【附件：/tmp/b.xlsx】\n谢谢")
check("解析全角【附件：path】", paths2 == ["/tmp/b.xlsx"] and "谢谢" in clean2)
_, paths3 = _extract_attachments("[[附件: /a]]\n[[附件: /a]]\n[[附件: /b]]\n[[附件: /c]]\n[[附件: /d]]")
check("附件指令去重且最多 3 个", paths3 == ["/a", "/b", "/c"])
_, none = _extract_attachments("普通回答")
check("没有附件指令时原样返回", none == [])

failed = [name for name, ok in checks if not ok]
if failed:
    print(f"❌ 失败：{failed}")
    raise SystemExit(1)
print(f"✅ 媒体工具 {len(checks)} 项检查全部通过")
