"""云文档读取回归测试（离线，不调用飞书接口）。

    python3 tests/test_feishu_docs.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.feishu_docs import (  # noqa: E402
    DocError,
    FeishuDocs,
    _cell_text,
    extract_links,
)

checks: list[tuple[str, bool]] = []


def check(name: str, condition: bool) -> None:
    checks.append((name, bool(condition)))
    print(("  ✅ " if condition else "  ❌ ") + name)


def ok(data: dict) -> dict:
    return {"code": 0, "msg": "success", "data": data}


class FakeDocs(FeishuDocs):
    """把 HTTP 层替换成路由表：[(匹配器, 返回数据 | 异常)]。"""

    def __init__(self, routes, **kwargs):
        super().__init__("cli_test", "secret", **kwargs)
        self.routes = routes
        self.calls: list[tuple[str, dict]] = []

    def _tenant_token(self) -> str:  # 不走网络
        return "t-fake"

    def _get(self, path, params=None):
        self.calls.append((path, dict(params or {})))
        for matcher, payload in self.routes:
            if callable(matcher):
                hit = matcher(path, params or {})
            else:
                hit = path == matcher or (matcher.endswith("*") and path.startswith(matcher[:-1]))
            if hit:
                if isinstance(payload, Exception):
                    raise payload
                # 和真实 _get 一样：校验 code 后只返回 data 段
                if isinstance(payload, dict) and "data" in payload:
                    if payload.get("code") != 0:
                        raise DocError(f"飞书接口返回 code={payload.get('code')}：{payload.get('msg')}")
                    return payload["data"]
                return payload
        raise AssertionError(f"未预期的请求：{path} {params}")


# ---------- 链接识别 ----------

text = (
    "帮忙看看 https://acme.feishu.cn/docx/AbC123 这篇，"
    "还有 https://acme.feishu.cn/wiki/Wk1?from=share、"
    "https://acme.feishu.cn/sheets/S1 "
    "https://acme.feishu.cn/base/B1?table=tbl9 "
    "以及 https://example.com/docx/nope "
    "重复的 https://acme.feishu.cn/docx/AbC123"
)
links = extract_links(text, limit=10)
check("识别出 4 个飞书文档链接", len(links) == 4)
check("docx 链接解析", links[0].kind == "docx" and links[0].token == "AbC123")
check("wiki 链接解析", links[1].kind == "wiki" and links[1].token == "Wk1")
check("sheets 链接解析", links[2].kind == "sheets" and links[2].token == "S1")
check("base 链接解析并带 table", links[3].kind == "bitable" and links[3].table == "tbl9")
check("忽略非飞书链接与重复链接", all("example.com" not in l.url for l in links) and len({l.token for l in links}) == 4)
check("无链接返回空", extract_links("普通消息，没有文档") == [])

# ---------- 新版文档 ----------

docs = FakeDocs(
    [("/docx/v1/documents/AbC123/raw_content", ok({"content": "第一段\n第二段"}))]
)
ctx = docs.build_context("看 https://acme.feishu.cn/docx/AbC123")
check("docx 内容进入上下文", "第一段" in ctx and "第二段" in ctx)
check("上下文带来源链接", "https://acme.feishu.cn/docx/AbC123" in ctx)
check("上下文带类型与结束标记", "类型：飞书文档" in ctx and "【文档内容结束】" in ctx)

# ---------- 知识库解引用 ----------

docs = FakeDocs(
    [
        ("/wiki/v2/spaces/get_node", ok({"node": {"title": "设计规范", "obj_type": "docx", "obj_token": "DocX1"}})),
        ("/docx/v1/documents/DocX1/raw_content", ok({"content": "知识库正文"})),
    ]
)
ctx = docs.build_context("https://acme.feishu.cn/wiki/Wk1")
check("wiki 解引用后读取正文", "知识库正文" in ctx)
check("wiki 使用节点标题", "标题：设计规范" in ctx)

# ---------- 电子表格 ----------

sheets_routes = [
    (
        "/sheets/v3/spreadsheets/S1/sheets/query",
        ok({"sheets": [{"sheet_id": "s1", "title": "Sheet1"}, {"sheet_id": "s2", "title": "Sheet2"}]}),
    ),
    (
        lambda p, q: p.startswith("/sheets/v2/spreadsheets/S1/values/"),
        ok({"valueRange": {"values": [["名称", "数量"], ["A", {"type": "number", "number": 3}]]}}),
    ),
]
docs = FakeDocs(sheets_routes)
ctx = docs.build_context("https://acme.feishu.cn/sheets/S1")
check("表格标题进入上下文", "【工作表：Sheet1】" in ctx and "【工作表：Sheet2】" in ctx)
check("表格行渲染为竖线分隔", "名称 | 数量" in ctx and "A | 3" in ctx)

# ---------- 多维表格 ----------

bitable_routes = [
    (
        "/bitable/v1/apps/B1/tables",
        ok({"items": [{"table_id": "tbl1", "name": "需求"}, {"table_id": "tbl2", "name": "排期"}]}),
    ),
    (
        lambda p, q: p.endswith("/tables/tbl1/records"),
        ok({"items": [{"fields": {"名称": "登录", "标签": ["a", "b"]}}]}),
    ),
    (
        lambda p, q: p.endswith("/tables/tbl2/records"),
        ok({"items": [{"fields": {"名称": "排期一"}}]}),
    ),
]
docs = FakeDocs(bitable_routes)
ctx = docs.build_context("https://acme.feishu.cn/base/B1?table=tbl1")
check("多维表格按 table 参数只读指定表", "数据表：需求" in ctx and "排期" not in ctx)
check("多维表格字段渲染", "名称：登录" in ctx and "标签：a / b" in ctx)

docs = FakeDocs(bitable_routes)
ctx = docs.build_context("https://acme.feishu.cn/base/B1")
check("无 table 参数时读取前两张表", "数据表：需求" in ctx and "数据表：排期" in ctx)

# ---------- 权限错误 ----------

docs = FakeDocs(
    [("/docx/v1/documents/Nope/raw_content", DocError("飞书接口返回 code=99991672：permission denied"))]
)
ctx = docs.build_context("https://acme.feishu.cn/docx/Nope")
check("读取失败时给出失败提示", "【云文档读取失败" in ctx)
check("失败提示保留原因", "99991672" in ctx)

# ---------- 截断 / 关闭 / 空内容 ----------

long_docs = FakeDocs([("/docx/v1/documents/Long/raw_content", ok({"content": "字" * 5000}))], max_chars=1200)
ctx = long_docs.build_context("https://acme.feishu.cn/docx/Long")
check("超长内容被截断", len(ctx) < 1400 and "已截断" in ctx)

docs = FakeDocs([("/docx/v1/documents/AbC123/raw_content", ok({"content": "x"}))])
docs.enabled = False
check("DOC_READ_ENABLED=off 时不读取", docs.build_context("https://acme.feishu.cn/docx/AbC123") == "")

docs = FakeDocs([("/docx/v1/documents/Empty/raw_content", ok({"content": "  "}))])
ctx = docs.build_context("https://acme.feishu.cn/docx/Empty")
check("空文档给出提示", "内容为空" in ctx)

# ---------- 单元格渲染 ----------

check("字符串单元格", _cell_text("x") == "x")
check("数字单元格", _cell_text(12) == "12")
check("列表单元格", _cell_text(["a", "b"]) == "a / b")
check("字典单元格取 text", _cell_text({"type": "text", "text": "你好"}) == "你好")

# ---------- 结果 ----------

failed = [name for name, passed in checks if not passed]
if failed:
    print(f"❌ 失败：{failed}")
    raise SystemExit(1)
print(f"✅ 云文档 {len(checks)} 项检查全部通过")
