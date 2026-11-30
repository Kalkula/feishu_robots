"""飞书云文档读取：识别消息里的云文档链接，拉取纯文本内容供模型参考。

支持：
  - 新版文档  https://xxx.feishu.cn/docx/<token>
  - 旧版文档  https://xxx.feishu.cn/doc/<token>
  - 知识库    https://xxx.feishu.cn/wiki/<token>（自动解引用到实际文档/表格/多维表格）
  - 电子表格  https://xxx.feishu.cn/sheets/<token>
  - 多维表格  https://xxx.feishu.cn/base/<app_token>[?table=<table_id>]
  - 云空间文件 https://xxx.feishu.cn/file/<file_token>

所需应用权限（管理后台开通后发布版本）：
  docx:document:readonly / docs:doc:readonly / sheets:spreadsheet:readonly /
  bitable:app:readonly / wiki:wiki:readonly / drive:drive:readonly

环境变量：
  DOC_READ_ENABLED=off   关闭云文档读取
  DOC_MAX_CHARS=15000    单条消息注入的文档内容上限
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import requests

from .config import ROOT_DIR
from .media import INCOMING_DIR, safe_filename
from .text_extract import extract_text

logger = logging.getLogger(__name__)

FEISHU_API = "https://open.feishu.cn/open-apis"

# 消息里出现的链接（飞书卡片/富文本里可能带尾随标点）
_URL_RE = re.compile(r"https?://[^\s<>\"'\]】）)，。；;、]+", re.IGNORECASE)

# URL 第一段 -> 文档类型
_LINK_KINDS = {
    "docx": "docx",
    "doc": "doc",
    "wiki": "wiki",
    "sheets": "sheets",
    "base": "bitable",
    "file": "drive",
}

_KIND_LABELS = {
    "docx": "飞书文档",
    "doc": "旧版文档",
    "wiki": "知识库",
    "sheets": "飞书电子表格",
    "bitable": "飞书多维表格",
    "drive": "云空间文件",
}

# 这些错误码基本都指向「应用没开权限」或「文档没授权给应用」
_SCOPE_CODES = {99991672, 99991663, 1770001, 1770032}

# 单次消息最多读取的文档数
MAX_LINKS = 3
# 表格最多取几个 sheet / 每 sheet 多少行
MAX_SHEETS = 3
MAX_ROWS = 200


class DocError(RuntimeError):
    """云文档读取失败（链接无效、无权限、文档不存在等）。"""


@dataclass
class DocLink:
    kind: str  # docx / doc / wiki / sheets / bitable / drive
    token: str
    url: str
    table: str = ""  # 多维表格链接里的 ?table=tblxxx


def extract_links(text: str, limit: int = MAX_LINKS) -> list[DocLink]:
    """从消息文本里提取飞书云文档链接（去重，最多 limit 个）。"""
    links: list[DocLink] = []
    seen: set[str] = set()
    for match in _URL_RE.finditer(text or ""):
        url = match.group(0).rstrip(".,;:!?)】》\"'、")
        try:
            parsed = urlparse(url)
        except ValueError:
            continue
        host = (parsed.netloc or "").lower()
        if not any(domain in host for domain in ("feishu.cn", "larksuite.com", "larkoffice.com")):
            continue
        segments = [s for s in (parsed.path or "").split("/") if s]
        if len(segments) < 2:
            continue
        kind = _LINK_KINDS.get(segments[0].lower())
        if not kind:
            continue
        token = segments[1].strip()
        if not token or token in seen:
            continue
        query = parse_qs(parsed.query or "")
        table = (query.get("table") or [""])[0]
        seen.add(token)
        links.append(DocLink(kind=kind, token=token, url=url, table=table))
        if len(links) >= limit:
            break
    return links


def _cell_text(value: Any) -> str:
    """把表格/多维表格单元格渲染成一行文本。"""
    if value is None:
        return ""
    if isinstance(value, (str, int, float, bool)):
        return str(value)
    if isinstance(value, dict):
        for key in ("text", "name", "link", "value"):
            if key in value and value[key] not in (None, ""):
                return str(value[key])
        if "number" in value:
            return str(value["number"])
        return json.dumps(value, ensure_ascii=False)[:120]
    if isinstance(value, (list, tuple)):
        return " / ".join(_cell_text(v) for v in value if _cell_text(v))
    return str(value)


class FeishuDocs:
    """云文档读取客户端：用 tenant_access_token 调飞书开放接口。"""

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        *,
        max_chars: int | None = None,
        timeout: float = 15.0,
    ):
        self.app_id = app_id
        self.app_secret = app_secret
        self.timeout = timeout
        self.enabled = os.getenv("DOC_READ_ENABLED", "true").strip().lower() in (
            "true",
            "1",
            "yes",
            "on",
        )
        try:
            self.max_chars = int(max_chars or os.getenv("DOC_MAX_CHARS", "15000"))
        except ValueError:
            self.max_chars = 15000
        self.max_chars = max(1000, self.max_chars)
        self._token = ""
        self._token_deadline = 0.0

    # ---------- 底层 HTTP ----------

    def _tenant_token(self) -> str:
        if self._token and time.time() < self._token_deadline - 60:
            return self._token
        try:
            resp = requests.post(
                f"{FEISHU_API}/auth/v3/tenant_access_token/internal",
                json={"app_id": self.app_id, "app_secret": self.app_secret},
                timeout=self.timeout,
            )
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            raise DocError(f"获取飞书 tenant_access_token 失败：{exc}") from exc
        if data.get("code") != 0:
            raise DocError(f"获取飞书 tenant_access_token 失败：{data.get('msg')}")
        self._token = str(data.get("tenant_access_token") or "")
        if not self._token:
            raise DocError("飞书返回了空的 tenant_access_token")
        self._token_deadline = time.time() + int(data.get("expire") or 7200)
        return self._token

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._tenant_token()}"}

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            resp = requests.get(
                f"{FEISHU_API}{path}",
                headers=self._auth_headers(),
                params=params or {},
                timeout=self.timeout,
            )
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            raise DocError(f"请求飞书接口失败（{path}）：{exc}") from exc
        code = data.get("code", -1)
        if code != 0:
            msg = str(data.get("msg") or "")
            hint = ""
            if code in _SCOPE_CODES or "scope" in msg.lower() or "权限" in msg:
                hint = "（请确认应用已开通对应云文档权限并发布版本）"
            raise DocError(f"飞书接口返回 code={code}：{msg}{hint}")
        return data.get("data") or {}

    def _download(self, path: str) -> bytes:
        try:
            resp = requests.get(
                f"{FEISHU_API}{path}", headers=self._auth_headers(), timeout=self.timeout
            )
        except Exception as exc:  # noqa: BLE001
            raise DocError(f"下载云空间文件失败：{exc}") from exc
        if resp.status_code != 200:
            raise DocError(f"下载云空间文件失败：HTTP {resp.status_code}")
        return resp.content

    # ---------- 各类型文档 ----------

    def _fetch_docx(self, token: str) -> tuple[str, str]:
        data = self._get(f"/docx/v1/documents/{token}/raw_content")
        body = str(data.get("content") or "").strip()
        return "", body

    def _fetch_doc_old(self, token: str) -> tuple[str, str]:
        data = self._get(f"/doc/v2/{token}/raw_content")
        body = str(data.get("content") or "").strip()
        return "", body

    def _fetch_wiki(self, token: str) -> tuple[str, str]:
        data = self._get("/wiki/v2/spaces/get_node", {"token": token})
        node = data.get("node") or {}
        title = str(node.get("title") or "").strip()
        obj_type = str(node.get("obj_type") or "").lower()
        obj_token = str(node.get("obj_token") or "")
        if not obj_token:
            raise DocError("知识库节点没有对象 token（可能没权限查看该知识库）")
        if obj_type in ("docx", "doc"):
            _, body = self._fetch_docx(obj_token) if obj_type == "docx" else self._fetch_doc_old(obj_token)
            return title, body
        if obj_type in ("sheet", "sheets"):
            return title, self._fetch_sheets(obj_token)[1]
        if obj_type == "bitable":
            return title, self._fetch_bitable(obj_token)[1]
        raise DocError(f"暂不支持的知识库节点类型：{obj_type}")

    def _fetch_sheets(self, token: str) -> tuple[str, str]:
        meta = self._get(f"/sheets/v3/spreadsheets/{token}/sheets/query")
        sheets = (meta.get("sheets") or [])[:MAX_SHEETS]
        if not sheets:
            raise DocError("电子表格里没有找到工作表")
        blocks: list[str] = []
        for sheet in sheets:
            sheet_id = str(sheet.get("sheet_id") or "")
            title = str(sheet.get("title") or sheet_id)
            if not sheet_id:
                continue
            data = self._get(
                f"/sheets/v2/spreadsheets/{token}/values/{sheet_id}!A1:Z{MAX_ROWS}"
            )
            rows = ((data.get("valueRange") or {}).get("values")) or []
            lines = [f"【工作表：{title}】"]
            for row in rows:
                cells = [_cell_text(c) for c in (row or [])]
                if not any(cells):
                    continue
                lines.append(" | ".join(cells))
            if len(lines) == 1:
                lines.append("（空表）")
            blocks.append("\n".join(lines))
        return "", "\n\n".join(blocks)

    def _fetch_bitable(self, token: str, table: str = "") -> tuple[str, str]:
        tables_data = self._get(
            f"/bitable/v1/apps/{token}/tables", {"page_size": 50}
        )
        tables = tables_data.get("items") or []
        if not tables:
            raise DocError("多维表格里没有找到数据表（或没权限）")
        selected = [t for t in tables if str(t.get("table_id")) == table] if table else tables[:2]
        blocks: list[str] = []
        for table in selected:
            table_id = str(table.get("table_id") or "")
            name = str(table.get("name") or table_id)
            if not table_id:
                continue
            rec = self._get(
                f"/bitable/v1/apps/{token}/tables/{table_id}/records",
                {"page_size": MAX_ROWS},
            )
            rows = rec.get("items") or []
            lines = [f"【数据表：{name}】"]
            for row in rows:
                fields = (row or {}).get("fields") or {}
                if not isinstance(fields, dict):
                    continue
                cells = [f"{k}：{_cell_text(v)}" for k, v in fields.items() if _cell_text(v)]
                if cells:
                    lines.append(" | ".join(cells))
            if len(lines) == 1:
                lines.append("（空表）")
            blocks.append("\n".join(lines))
        return "", "\n\n".join(blocks)

    def _fetch_drive(self, token: str) -> tuple[str, str]:
        raw = self._download(f"/drive/v1/files/{token}/download")
        directory = INCOMING_DIR / "links"
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / safe_filename(f"{token}.bin")
        target.write_bytes(raw)
        text = extract_text(target)
        if not text:
            raise DocError("该云空间文件无法解析为文本（可下载后直接发给机器人）")
        return "", text

    # ---------- 对外入口 ----------

    def fetch(self, link: DocLink) -> tuple[str, str]:
        """抓取一个链接，返回（标题, 正文）。失败抛 DocError。"""
        if link.kind == "bitable":
            return self._fetch_bitable(link.token, link.table)
        handler = {
            "docx": self._fetch_docx,
            "doc": self._fetch_doc_old,
            "wiki": self._fetch_wiki,
            "sheets": self._fetch_sheets,
            "drive": self._fetch_drive,
        }.get(link.kind)
        if handler is None:
            raise DocError(f"不支持的链接类型：{link.kind}")
        return handler(link.token)

    def build_context(self, text: str) -> str:
        """把消息里的云文档抓成上下文段落；没有链接或关闭时返回空串。"""
        if not self.enabled:
            return ""
        links = extract_links(text)
        if not links:
            return ""
        blocks: list[str] = []
        for link in links:
            label = _KIND_LABELS.get(link.kind, link.kind)
            try:
                title, body = self.fetch(link)
            except DocError as exc:
                logger.warning("云文档读取失败：%s（%s）", link.url, exc)
                blocks.append(f"【云文档读取失败：{link.url}：{exc}】")
                continue
            body = (body or "").strip()
            if not body:
                blocks.append(f"【云文档内容为空：{link.url}】")
                continue
            header = f"【飞书云文档内容】\n来源：{link.url}\n类型：{label}"
            if title:
                header += f"\n标题：{title}"
            blocks.append(f"{header}\n\n{body}\n【文档内容结束】")
        if not blocks:
            return ""
        merged = "\n\n".join(blocks)
        if len(merged) > self.max_chars:
            merged = merged[: self.max_chars].rstrip() + f"\n…（文档内容过长，已截断到 {self.max_chars} 字符）"
        return merged
