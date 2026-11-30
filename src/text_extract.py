"""把用户上传的文件抽成纯文本，供 LLM 阅读。

只依赖标准库（docx/xlsx 直接解 zip + XML；PDF 需要 pypdf，未安装时返回空串）。
输出统一截断到 MAX_CHARS 字符，避免把超长文件塞进模型上下文。
"""
from __future__ import annotations

import logging
import re
import zipfile
from pathlib import Path

logger = logging.getLogger(__name__)

MAX_CHARS = 20_000

# 纯文本类扩展名：直接按 UTF-8 读取（失败再按 GB18030 兜底）
TEXT_EXTS = {
    ".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".log",
    ".py", ".yaml", ".yml", ".ini", ".conf", ".xml", ".html", ".htm",
    ".sql", ".sh", ".bat", ".c", ".h", ".cpp", ".java", ".sp", ".scs",
}

_TAG = re.compile(r"<[^>]+>")


def _truncate(text: str) -> str:
    text = text.strip()
    if len(text) <= MAX_CHARS:
        return text
    return text[:MAX_CHARS] + f"\n…（内容过长，已截断，原文件共 {len(text)} 字符）"


def _strip_xml(text: str) -> str:
    import html

    return html.unescape(_TAG.sub("", text))


def _docx_text(path: Path) -> str:
    with zipfile.ZipFile(path) as zf:
        xml = zf.read("word/document.xml").decode("utf-8", "ignore")
    xml = xml.replace("</w:p>", "\n")
    xml = re.sub(r"<w:tab[^>]*/>", "\t", xml)
    xml = re.sub(r"<w:br[^>]*/>", "\n", xml)
    return _strip_xml(xml)


def _xlsx_text(path: Path) -> str:
    with zipfile.ZipFile(path) as zf:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            shared_xml = zf.read("xl/sharedStrings.xml").decode("utf-8", "ignore")
            for item in re.findall(r"<si>(.*?)</si>", shared_xml, re.S):
                shared.append(_strip_xml(item).strip())
        sheets = sorted(
            name for name in zf.namelist()
            if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", name)
        )
        blocks: list[str] = []
        for name in sheets[:3]:
            xml = zf.read(name).decode("utf-8", "ignore")
            lines: list[str] = []
            for row in re.findall(r"<row[^>]*>(.*?)</row>", xml, re.S)[:500]:
                cells: list[str] = []
                for attrs, cell_xml in re.findall(r"<c([^>]*)>(.*?)</c>", row, re.S):
                    value = ""
                    if 't="s"' in attrs:
                        m = re.search(r"<v>(\d+)</v>", cell_xml)
                        if m:
                            idx = int(m.group(1))
                            value = shared[idx] if 0 <= idx < len(shared) else ""
                    elif 't="inlineStr"' in attrs:
                        m = re.search(r"<is>(.*?)</is>", cell_xml, re.S)
                        value = _strip_xml(m.group(1)).strip() if m else ""
                    else:
                        m = re.search(r"<v>(.*?)</v>", cell_xml, re.S)
                        value = m.group(1) if m else ""
                    cells.append(value)
                if any(cells):
                    lines.append("\t".join(cells))
            if lines:
                blocks.append(f"【工作表 {Path(name).stem}】\n" + "\n".join(lines))
        return "\n\n".join(blocks)


def _pdf_text(path: Path) -> str:
    try:
        from pypdf import PdfReader  # type: ignore
    except Exception:  # noqa: BLE001
        logger.info("未安装 pypdf，无法解析 PDF 文本：%s", path.name)
        return ""
    try:
        reader = PdfReader(str(path))
        pages = []
        for page in reader.pages[:50]:
            pages.append(page.extract_text() or "")
        return "\n".join(pages)
    except Exception as exc:  # noqa: BLE001
        logger.warning("解析 PDF 失败：%s（%s）", path.name, exc)
        return ""


def extract_text(path: str | Path) -> str:
    """抽取文件文本；不支持的格式返回空串（调用方应回退为「无法解析」提示）。"""
    path = Path(path)
    suffix = path.suffix.lower()
    try:
        if suffix == ".docx":
            return _truncate(_docx_text(path))
        if suffix == ".xlsx":
            return _truncate(_xlsx_text(path))
        if suffix == ".pdf":
            return _truncate(_pdf_text(path))
        if suffix in TEXT_EXTS or not suffix:
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                text = path.read_text(encoding="gb18030", errors="replace")
            return _truncate(text)
    except Exception as exc:  # noqa: BLE001
        logger.warning("抽取文件文本失败：%s（%s）", path.name, exc)
    return ""
