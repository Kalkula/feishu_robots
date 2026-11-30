"""Token 用量与费用统计。

作用：
  1. 记录：每次模型调用后写一行到 data/usage.db（SQLite），实时落库；
  2. 统计：按时间窗口（本次服务期 / 今日 / 近 7 天 / 本月 / 累计）与维度（角色 / 模型）汇总；
  3. 报表：`./botctl.sh usage` 打印终端表格，`--json` 供程序消费，`--brief` 单行摘要。

设计要点：
  - 12 个机器人进程共用一个库；WAL + busy_timeout，短事务写入，互不阻塞；
  - 价格表 config/pricing.yaml（按模型服务商单价）每次统计时实时读取，改价不用重启机器人；
  - 「本次服务期」由 run/service.started（服务启动时间戳）界定，bots-service.sh stop 会自动汇报；
  - 记录失败绝不影响正常对话（record_usage 内部吞掉所有异常）。
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import sys
import time
import unicodedata
from datetime import date, datetime, timedelta
from pathlib import Path

import yaml
from dotenv import dotenv_values

from .config import ROOT_DIR

logger = logging.getLogger(__name__)

DB_PATH = Path(os.getenv("USAGE_DB", str(ROOT_DIR / "data" / "usage.db")))
PRICING_PATH = Path(os.getenv("PRICING_FILE", str(ROOT_DIR / "config" / "pricing.yaml")))
SESSION_FILE = Path(os.getenv("SERVICE_START_FILE", str(ROOT_DIR / "run" / "service.started")))

ROLE_NAMES = {
    "assistant": "EDA产品助理",
    "market": "竞品市场分析师",
    "product": "产品工程师",
    "layout": "版图工具专家",
    "pex": "寄生后仿专家",
    "signoff": "签核工具专家",
    "pdk": "PDK工艺专家",
    "support": "客户支持专家",
    "yield": "良率数据专家",
    "ui": "UI交互设计师",
    "demo": "Demo研发工程师",
    "debug": "模拟设计Debug工程师",
}

_FALLBACK_PRICING = {
    "currency": "CNY",
    "unit_tokens": 1_000_000,
    "default": {"input": 3.0, "output": 12.0},
    "models": {},
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS llm_usage (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    ts                REAL    NOT NULL,
    day               TEXT    NOT NULL,
    role              TEXT    NOT NULL,
    model             TEXT    NOT NULL DEFAULT '',
    provider          TEXT    NOT NULL DEFAULT '',
    plan              TEXT    NOT NULL DEFAULT '',
    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens      INTEGER NOT NULL DEFAULT 0,
    cached_tokens     INTEGER NOT NULL DEFAULT 0,
    cost_cny          REAL    NOT NULL DEFAULT 0,
    latency_ms        INTEGER,
    ok                INTEGER NOT NULL DEFAULT 1,
    err               TEXT
);
CREATE INDEX IF NOT EXISTS idx_usage_day  ON llm_usage(day);
CREATE INDEX IF NOT EXISTS idx_usage_ts   ON llm_usage(ts);
CREATE INDEX IF NOT EXISTS idx_usage_role ON llm_usage(role, day);
"""


# ---------------------------------------------------------------- 价格
_PRICE_CACHE: dict[str, object] = {"key": None, "data": None}


def load_pricing(path: Path | None = None) -> dict:
    """读取价格表（带 mtime 缓存，改文件即生效）。"""
    p = Path(path or PRICING_PATH)
    try:
        mtime = p.stat().st_mtime
    except OSError:
        return _FALLBACK_PRICING
    key = f"{p}:{mtime}"
    if _PRICE_CACHE["key"] == key:
        return _PRICE_CACHE["data"]  # type: ignore[return-value]
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("价格表解析失败，使用兜底价：%s", exc)
        data = dict(_FALLBACK_PRICING)
    if not isinstance(data.get("default"), dict):
        data["default"] = dict(_FALLBACK_PRICING["default"])
    data.setdefault("models", {})
    data.setdefault("unit_tokens", 1_000_000)
    data.setdefault("currency", "CNY")
    _PRICE_CACHE["key"], _PRICE_CACHE["data"] = key, data
    return data


def _rate(pricing: dict | None) -> float:
    """美元 → 人民币折算汇率（价格表里可能用美元标价）。"""
    try:
        return float((pricing or {}).get("usd_cny") or 7.1)
    except (TypeError, ValueError):
        return 7.1


def _discount(pricing: dict | None) -> float:
    """全局折扣系数（中转站报价 = 官方价 × discount）。"""
    try:
        value = float((pricing or {}).get("discount") or 1.0)
    except (TypeError, ValueError):
        return 1.0
    return value if value > 0 else 1.0


def _pair(item, pricing: dict | None = None) -> tuple[float, float]:
    """把一条价格解析成 (输入价, 输出价)，单位：货币/百万 tokens。

    支持三种写法：
      {input: 2, output: 8}            人民币（或 currency 指定货币）
      {input_usd: 3, output_usd: 15}   美元标价，按 usd_cny 折算
      [2, 8]                           旧式二元组
    所有结果都会乘上全局 discount。
    """
    rate, disc = _rate(pricing), _discount(pricing)
    if isinstance(item, dict):
        if "input_usd" in item or "output_usd" in item:
            p_in = float(item.get("input_usd", 0) or 0) * rate
            p_out = float(item.get("output_usd", 0) or 0) * rate
        else:
            p_in = float(item.get("input", 0) or 0)
            p_out = float(item.get("output", 0) or 0)
        return round(p_in * disc, 6), round(p_out * disc, 6)
    if isinstance(item, (list, tuple)) and len(item) >= 2:
        return round(float(item[0] or 0) * disc, 6), round(float(item[1] or 0) * disc, 6)
    return 0.0, 0.0


def _cached_price(item, pricing: dict | None = None) -> float | None:
    """缓存命中的输入价；未配置时返回 None（按正常输入价保守估算）。"""
    if not isinstance(item, dict):
        return None
    rate, disc = _rate(pricing), _discount(pricing)
    if "input_cached_usd" in item:
        return round(float(item.get("input_cached_usd", 0) or 0) * rate * disc, 6)
    if "input_cached" in item:
        return round(float(item.get("input_cached", 0) or 0) * disc, 6)
    return None


def price_entry(model: str, pricing: dict | None = None) -> dict:
    """返回某模型命中的价格条目（含匹配方式，便于核对价格表覆盖情况）。"""
    pricing = pricing or load_pricing()
    models = pricing.get("models") or {}
    name = (model or "").strip()
    if name in models:
        item, key, kind = models[name], name, "exact"
    else:
        best = ""
        for candidate in models:
            if name.startswith(candidate) and len(candidate) > len(best):
                best = candidate
        if best:
            item, key, kind = models[best], best, "prefix"
        else:
            item, key, kind = pricing.get("default") or _FALLBACK_PRICING["default"], "", "default"
    p_in, p_out = _pair(item, pricing)
    return {
        "key": key,
        "kind": kind,
        "input": p_in,
        "output": p_out,
        "input_cached": _cached_price(item, pricing),
        "note": (item.get("note") if isinstance(item, dict) else "") or "",
        "source": (item.get("source") if isinstance(item, dict) else "") or "",
    }


def price_of(model: str, pricing: dict | None = None) -> tuple[float, float]:
    """返回 (输入价, 输出价)，单位：货币/百万 tokens。"""
    entry = price_entry(model, pricing)
    return entry["input"], entry["output"]


def estimate_cost(
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    pricing: dict | None = None,
    cached_tokens: int = 0,
) -> float:
    """按价格表估算一次调用费用（有缓存命中价时按缓存价算那部分输入）。"""
    pricing = pricing or load_pricing()
    unit = float(pricing.get("unit_tokens") or 1_000_000) or 1_000_000
    entry = price_entry(model, pricing)
    prompt = max(0, int(prompt_tokens or 0))
    cached = max(0, min(int(cached_tokens or 0), prompt))
    cached_price = entry.get("input_cached")
    plain = prompt - cached if cached_price is not None else prompt
    cost = (plain / unit) * entry["input"] + (int(completion_tokens or 0) / unit) * entry["output"]
    if cached_price is not None:
        cost += (cached / unit) * cached_price
    return round(cost, 8)


# ---------------------------------------------------------------- 写入
def _connect(path: Path | None = None) -> sqlite3.Connection:
    db = Path(path or DB_PATH)
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db, timeout=10.0)
    conn.execute("PRAGMA busy_timeout=10000")
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error:
        pass
    conn.executescript(_SCHEMA)
    return conn


def record_usage(
    role: str,
    model: str,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    *,
    provider: str = "",
    plan: str = "",
    latency_ms: int | None = None,
    cached_tokens: int = 0,
    ok: bool = True,
    err: str | None = None,
    db_path: Path | None = None,
) -> bool:
    """记一行用量；永不抛异常（统计失败不能影响对话）。"""
    try:
        p = max(0, int(prompt_tokens or 0))
        c = max(0, int(completion_tokens or 0))
        total = p + c
        cached = max(0, min(int(cached_tokens or 0), p))
        cost = estimate_cost(model, p, c, cached_tokens=cached) if ok else 0.0
        now = time.time()
        day = datetime.now().strftime("%Y-%m-%d")
        conn = _connect(db_path)
        try:
            conn.execute(
                "INSERT INTO llm_usage(ts, day, role, model, provider, plan, prompt_tokens,"
                " completion_tokens, total_tokens, cached_tokens, cost_cny, latency_ms, ok, err)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    now, day, role, model or "", provider or "", plan or "",
                    p, c, total, max(0, int(cached_tokens or 0)), cost,
                    int(latency_ms) if latency_ms is not None else None,
                    1 if ok else 0,
                    (err or "")[:400] or None,
                ),
            )
            conn.commit()
        finally:
            conn.close()
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("用量记录失败（不影响对话）：%s", exc)
        return False


# ---------------------------------------------------------------- 服务期
def session_start_ts() -> float | None:
    """读本次服务期开始时间（run/service.started，由 bots-service.sh 写入）。"""
    try:
        return float(SESSION_FILE.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _fmt_ts(ts: float | None) -> str:
    if not ts:
        return "未知"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _fmt_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m, _ = divmod(rem, 60)
    if d:
        return f"{d}天{h}小时"
    if h:
        return f"{h}小时{m}分"
    return f"{m}分钟"


# ---------------------------------------------------------------- 查询
def first_day(db_path: Path | None = None) -> str | None:
    try:
        conn = _connect(db_path)
        try:
            row = conn.execute("SELECT MIN(day) FROM llm_usage").fetchone()
        finally:
            conn.close()
        return row[0] if row and row[0] else None
    except Exception:  # noqa: BLE001
        return None


def _since_day(window: str, first: str | None) -> str | None:
    today = date.today()
    if window == "today":
        return today.isoformat()
    if window == "week":
        return (today - timedelta(days=6)).isoformat()
    if window == "month":
        return today.replace(day=1).isoformat()
    return None


def fetch_summary(
    window: str = "all",
    role: str | None = None,
    db_path: Path | None = None,
    since_ts: float | None = None,
) -> dict:
    """按 (角色, 模型) 聚合，返回统计结果。窗口支持 session/today/week/month/all。"""
    fd = first_day(db_path)
    conds: list[str] = []
    params: list = []

    if window == "session":
        ts = since_ts if since_ts is not None else session_start_ts()
        if ts is None:  # 没有服务期标记时退化为累计
            window = "all"
        else:
            conds.append("ts >= ?")
            params.append(float(ts))
    if window != "all":
        since = _since_day(window, fd)
        if since:
            conds.append("day >= ?")
            params.append(since)
    if role:
        conds.append("role = ?")
        params.append(role)

    where = (" WHERE " + " AND ".join(conds)) if conds else ""
    sql = (
        "SELECT role, model, COUNT(*), SUM(ok),"
        " SUM(prompt_tokens), SUM(completion_tokens), SUM(total_tokens),"
        " SUM(cached_tokens), SUM(cost_cny), AVG(latency_ms)"
        f" FROM llm_usage{where} GROUP BY role, model"
        " ORDER BY role, SUM(total_tokens) DESC"
    )

    rows: list[dict] = []
    try:
        conn = _connect(db_path)
        try:
            for r in conn.execute(sql, params):
                rows.append(
                    {
                        "role": r[0],
                        "model": r[1] or "",
                        "calls": int(r[2] or 0),
                        "ok_calls": int(r[3] or 0),
                        "prompt": int(r[4] or 0),
                        "completion": int(r[5] or 0),
                        "total": int(r[6] or 0),
                        "cached": int(r[7] or 0),
                        "cost": float(r[8] or 0),
                        "avg_latency_ms": float(r[9]) if r[9] is not None else None,
                    }
                )
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        logger.warning("用量查询失败：%s", exc)

    return {
        "window": window,
        "since": _since_day(window, fd) if window != "session" else None,
        "first_day": fd,
        "role": role,
        "rows": rows,
        "totals": _sum_rows(rows),
    }


def _sum_rows(rows: list[dict]) -> dict:
    t = {
        "calls": 0, "ok_calls": 0, "fail_calls": 0,
        "prompt": 0, "completion": 0, "total": 0, "cached": 0, "cost": 0.0,
    }
    for r in rows:
        t["calls"] += r["calls"]
        t["ok_calls"] += r["ok_calls"]
        t["prompt"] += r["prompt"]
        t["completion"] += r["completion"]
        t["total"] += r["total"]
        t["cached"] += r["cached"]
        t["cost"] += r["cost"]
    t["fail_calls"] = t["calls"] - t["ok_calls"]
    t["cost"] = round(t["cost"], 6)
    return t


def aggregate_by(rows: list[dict], dim: str) -> list[dict]:
    """把 (角色,模型) 明细再按角色或模型汇总。"""
    out: dict[str, dict] = {}
    key_field = "role" if dim == "role" else "model"
    for r in rows:
        k = r[key_field] or "（未记录）"
        item = out.setdefault(
            k,
            {"key": k, "calls": 0, "ok_calls": 0, "prompt": 0, "completion": 0,
             "total": 0, "cached": 0, "cost": 0.0},
        )
        for f in ("calls", "ok_calls", "prompt", "completion", "total", "cached"):
            item[f] += r[f]
        item["cost"] += r["cost"]
    for item in out.values():
        item["cost"] = round(item["cost"], 6)
    return sorted(out.values(), key=lambda x: x["total"], reverse=True)


# ---------------------------------------------------------------- 价格表维护
def staleness_days(pricing: dict | None = None) -> int | None:
    """价格表距今多少天；没写 updated 或解析失败返回 None。"""
    if pricing is None:
        pricing = load_pricing()
    raw = str(pricing.get("updated") or "").strip()
    if not raw:
        return None
    try:
        updated = datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        return None
    return (date.today() - updated).days


def configured_models() -> dict[str, list[str]]:
    """扫描项目里实际配置过的模型，返回 {模型: [来源说明...]}。

    来源包括：config/model_plans.yaml 的所有方案与角色、根 .env 的 LLM_MODEL、
    bots/<role>/.env 的 LLM_MODEL。这样「价格表有没有漏配」可以自动核对。
    """
    out: dict[str, list[str]] = {}

    def add(model: str, source: str) -> None:
        model = (model or "").strip()
        if not model:
            return
        bucket = out.setdefault(model, [])
        if source not in bucket:
            bucket.append(source)

    plans_path = ROOT_DIR / "config" / "model_plans.yaml"
    try:
        plans = yaml.safe_load(plans_path.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取模型方案失败：%s", exc)
        plans = {}
    for plan_key, plan in (plans.get("plans") or {}).items():
        add(str(plan.get("default_model") or ""), f"方案 {plan_key} 默认模型")
        for role, ref in (plan.get("roles") or {}).items():
            _, _, model = str(ref).partition("|")
            add(model, f"方案 {plan_key} · {role}")

    def env_model(path: Path, source: str) -> None:
        try:
            values = dotenv_values(path)
        except Exception:  # noqa: BLE001
            return
        add(str(values.get("LLM_MODEL") or ""), source)

    env_model(ROOT_DIR / ".env", "根 .env LLM_MODEL")
    for bot_env in sorted((ROOT_DIR / "bots").glob("*/.env")):
        role = bot_env.parent.name
        env_model(bot_env, f"机器人 {role} 的 LLM_MODEL")
    return out


def check_pricing(pricing: dict | None = None) -> list[dict]:
    """核对每个已配置模型的价格覆盖情况（精确 / 前缀 / 兜底）。"""
    pricing = pricing or load_pricing()
    rows = []
    for model, sources in sorted(configured_models().items()):
        entry = price_entry(model, pricing)
        rows.append(
            {
                "model": model,
                "sources": sources,
                "kind": entry["kind"],
                "key": entry["key"],
                "input": entry["input"],
                "output": entry["output"],
                "input_cached": entry["input_cached"],
                "note": entry["note"],
            }
        )
    return rows


def render_price_check(pricing: dict | None = None) -> str:
    """价格表核对视图：已配置模型 → 命中价格、覆盖方式、时效。"""
    pricing = pricing or load_pricing()
    cur = _cur()
    rows = check_pricing(pricing)
    table_rows = []
    missing = 0
    for r in rows:
        kind_label = {"exact": "精确", "prefix": "前缀匹配", "default": "⚠️ 兜底"}[r["kind"]]
        if r["kind"] != "exact":
            missing += 1
        cached = "—" if r["input_cached"] is None else f"{r['input_cached']:,.2f}"
        table_rows.append(
            [
                r["model"],
                kind_label + (f"（{r['key']}）" if r["key"] else ""),
                f"{r['input']:,.2f}",
                cached,
                f"{r['output']:,.2f}",
            ]
        )

    days = staleness_days(pricing)
    recheck = int(pricing.get("recheck_days") or 90)
    if days is None:
        stale_line = "⚠️ 价格表未标注 updated，建议补上核对日期"
    elif days > recheck:
        stale_line = f"⚠️ 价格表已 {days} 天未复核（建议每 {recheck} 天更新一次）"
    else:
        stale_line = f"✅ 价格表 {days} 天前核对过（建议每 {recheck} 天复核一次）"

    lines = [
        "💰 价格表核对（用于费用估算）",
        f"文件：{PRICING_PATH}",
        f"口径：{cur}/{int(pricing.get('unit_tokens') or 1_000_000):,} tokens"
        f"｜汇率 usd_cny={_rate(pricing):.2f}｜折扣 discount={_discount(pricing):.2f}",
        stale_line,
        "",
        _table(["已配置模型", "价格来源", "输入价", "缓存输入", "输出价"], table_rows, right_from=2),
    ]
    if missing:
        lines.append("")
        lines.append(
            f"提示：{missing} 个模型没有「精确」条目，正在用前缀或 default 兜底；"
            "如介意估算偏差，可在 config/pricing.yaml 里补一条精确价格。"
        )
    lines.extend(
        [
            "",
            "更新方法：改 config/pricing.yaml 的 models 与 updated 日期即可，实时生效、无需重启；",
            "修改 discount 可套用中转折扣；按美元报价的模型直接写 input_usd / output_usd。",
        ]
    )
    return "\n".join(lines)


def render_round_cost(window: str = "all", db_path: Path | None = None) -> str:
    """每轮费用估算：按角色统计平均每次调用的 token 与费用。"""
    cur = _cur()
    data = fetch_summary(window, db_path=db_path)
    label = _detail_scope(window)[0]
    rows = []
    for r in aggregate_by(data["rows"], "role"):
        calls = r["calls"] or 1
        avg_in = r["prompt"] / calls
        avg_out = r["completion"] / calls
        rows.append(
            [
                ROLE_NAMES.get(r["key"], r["key"]),
                _num(r["calls"]),
                _num(int(round(avg_in))),
                _num(int(round(avg_out))),
                f"{cur}{r['cost'] / calls:,.4f}",
            ]
        )
    if not rows:
        return f"💸 每轮费用估算 · {label}\n\n  暂无调用记录，先聊几轮再看。"

    totals = data["totals"]
    calls = totals["calls"] or 1
    avg_cost = totals["cost"] / calls
    avg_tokens = totals["total"] / calls
    rows.append(
        [
            "平均",
            _num(totals["calls"]),
            _num(int(round(totals["prompt"] / calls))),
            _num(int(round(totals["completion"] / calls))),
            f"{cur}{avg_cost:,.4f}",
        ]
    )
    lines = [
        f"💸 每轮费用估算 · {label}",
        f"口径：每「一次模型调用」= 一轮对话；按 config/pricing.yaml 估算（{_cur_desc()}）",
        "",
        _table(["角色", "调用次数", "平均输入", "平均输出", "平均每轮费用"], rows, right_from=1),
        "",
        f"整体平均每轮 ≈ {avg_tokens:,.0f} tokens / {cur}{avg_cost:,.4f}",
        "想要更精确？用 `./botctl.sh usage estimate --model <模型> --in <输入token> --out <输出token>` 试算。",
    ]
    return "\n".join(lines)


def _cur_desc() -> str:
    pricing = load_pricing()
    return f"{pricing.get('currency', 'CNY')}，{pricing.get('updated', '未标注')} 版本"


# ---------------------------------------------------------------- 终端渲染
def _w(s: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in s)


def _pad(s, width: int, right: bool = False) -> str:
    s = str(s)
    gap = " " * max(0, width - _w(s))
    return gap + s if right else s + gap


def _table(headers: list[str], rows: list[list], right_from: int = 1) -> str:
    widths = [max([_w(h)] + [_w(str(r[i])) for r in rows]) for i, h in enumerate(headers)]
    lines = [
        "  ".join(_pad(h, widths[i], i >= right_from) for i, h in enumerate(headers)),
        "  ".join("-" * w for w in widths),
    ]
    for r in rows:
        lines.append(
            "  ".join(_pad(c, widths[i], i >= right_from) for i, c in enumerate(r))
        )
    return "\n".join(lines)


def _num(v: int) -> str:
    return f"{v:,}"


def _cur() -> str:
    return "¥" if load_pricing().get("currency", "CNY") == "CNY" else "$"


WINDOW_LABELS = {
    "today": "今日",
    "week": "近 7 天",
    "month": "本月",
    "all": "累计",
    "session": "本次服务期",
}


def _detail_scope(window: str) -> tuple[str, dict]:
    """返回明细窗口的 (副标题, 汇总)。"""
    if window == "session":
        start = session_start_ts()
        s = fetch_summary("session")
        if start is None:
            return "本次服务期（未找到服务启动标记，以下为累计数据）", fetch_summary("all")
        label = f"本次服务期（自 {_fmt_ts(start)} 起，已运行 {_fmt_duration(time.time() - start)}）"
        return label, s
    return WINDOW_LABELS.get(window, window), fetch_summary(window)


def render_brief(window: str = "session") -> str:
    """单行摘要，给 stop/status 用。"""
    label, s = _detail_scope(window)
    t = s["totals"]
    cur = _cur()
    cost = f"{cur}{t['cost']:,.4f}"
    if window == "session":
        start = session_start_ts()
        span = f"自 {_fmt_ts(start)}" if start else "累计"
        return (
            f"📈 {span}｜调用 {_num(t['calls'])} 次"
            f"{'（失败 %d）' % t['fail_calls'] if t['fail_calls'] else ''}"
            f"｜输入 {_num(t['prompt'])} · 输出 {_num(t['completion'])}"
            f"｜合计 {_num(t['total'])} tokens｜估算 {cost}"
        )
    return (
        f"📈 {label}｜调用 {_num(t['calls'])} 次｜合计 {_num(t['total'])} tokens｜估算 {cost}"
    )


def render_report(
    window: str = "all", role: str | None = None, db_path: Path | None = None
) -> str:
    pricing = load_pricing()
    cur = _cur()

    detail = fetch_summary(window, role=role, db_path=db_path)
    scope = f"（角色：{role}）" if role else ""
    label = WINDOW_LABELS.get(window, window)
    if window == "session":
        start = session_start_ts()
        if start is None:
            label = "本次服务期（未找到服务启动标记，以下为累计）"
            detail = fetch_summary("all", role=role, db_path=db_path)
        else:
            label = (
                f"本次服务期（自 {_fmt_ts(start)} 起，"
                f"已运行 {_fmt_duration(time.time() - start)}）"
            )

    # 总览：今日 / 本月 / 累计
    overview_rows = []
    for win, name in (("today", "今日"), ("month", "本月"), ("all", "累计")):
        s = fetch_summary(win, role=role, db_path=db_path)
        t = s["totals"]
        win_label = name if win != "all" else f"累计(自 {first_day(db_path) or date.today().isoformat()})"
        overview_rows.append(
            [
                win_label,
                _num(t["calls"]) + (f" (失败{t['fail_calls']})" if t["fail_calls"] else ""),
                _num(t["prompt"]),
                _num(t["completion"]),
                _num(t["total"]),
                cur + f"{t['cost']:,.4f}",
            ]
        )

    out = [
        "📊 Token 用量与费用统计" + scope,
        f"计价依据：config/pricing.yaml（{pricing.get('updated', '未标注')} 版本，"
        f"单位 {pricing.get('currency', 'CNY')}/百万 tokens，估算值）",
        f"数据库：{db_path or DB_PATH}",
    ]
    days = staleness_days(pricing)
    recheck = int(pricing.get("recheck_days") or 90)
    if days is not None and days > recheck:
        out.append(f"⚠️ 价格表已 {days} 天未复核，建议更新后估算更准（`./botctl.sh usage price --check`）")
    out += [
        "",
        "【总览】",
        _table(
            ["窗口", "调用次数", "输入 token", "输出 token", "总 token", "估算费用"],
            overview_rows,
        ),
        "",
        f"【按角色 · {label}】",
    ]

    if detail["rows"]:
        by_role = aggregate_by(detail["rows"], "role")
        rows = [
            [
                ROLE_NAMES.get(r["key"], r["key"]),
                _num(r["calls"]),
                _num(r["prompt"]),
                _num(r["completion"]),
                _num(r["total"]),
                cur + f"{r['cost']:,.4f}",
            ]
            for r in by_role
        ]
        t = detail["totals"]
        rows.append(
            ["合计", _num(t["calls"]), _num(t["prompt"]), _num(t["completion"]),
             _num(t["total"]), cur + f"{t['cost']:,.4f}"]
        )
        out.append(
            _table(["角色", "调用", "输入 token", "输出 token", "总 token", "估算费用"], rows)
        )
        out.append("")
        out.append(f"【按模型 · {label}】")
        by_model = aggregate_by(detail["rows"], "model")
        mrows = [
            [r["key"] or "（未记录）", _num(r["calls"]), _num(r["total"]), cur + f"{r['cost']:,.4f}"]
            for r in by_model
        ]
        out.append(_table(["模型", "调用", "总 token", "估算费用"], mrows))
        t = detail["totals"]
        calls = t["calls"] or 1
        out.append("")
        out.append(
            f"【每轮费用 · {label}】平均一次调用 ≈ {t['total'] / calls:,.0f} tokens / "
            f"{cur}{t['cost'] / calls:,.4f}（明细：`./botctl.sh usage --rounds`）"
        )
    else:
        out.append("  暂无记录。")

    out.append("")
    fd = first_day(db_path)
    if fd:
        out.append(f"统计自 {fd} 起记录；功能上线前的历史调用无法回溯。")
    else:
        out.append("统计从本功能上线后开始记录；此前的调用无法回溯。")
    out.append("提示：价格可随时修改 config/pricing.yaml，下次统计即生效；真实账单请以模型服务商后台为准。")
    return "\n".join(out)


def render_price_table() -> str:
    """完整价格表（所有条目，含前缀/兜底），调试与核对用。"""
    pricing = load_pricing()
    cur = pricing.get("currency", "CNY")
    unit = int(pricing.get("unit_tokens") or 1_000_000)
    rows = []
    for name, item in (pricing.get("models") or {}).items():
        p_in, p_out = _pair(item, pricing)
        rows.append([name, f"{p_in:,.4f}", f"{p_out:,.4f}"])
    d_in, d_out = _pair(pricing.get("default") or {}, pricing)
    rows.append(["（default 兜底）", f"{d_in:,.4f}", f"{d_out:,.4f}"])
    return "\n".join(
        [
            f"价格表：{PRICING_PATH}",
            f"单位：{cur} / {unit:,} tokens（估算用，实际以服务商账单为准）",
            f"汇率 usd_cny={_rate(pricing):.2f}｜折扣 discount={_discount(pricing):.2f}",
            "",
            _table(["模型（支持前缀匹配）", "输入价", "输出价"], rows),
        ]
    )


# ---------------------------------------------------------------- CLI
USAGE_TEXT = """用法：
  ./botctl.sh usage [窗口] [选项]

窗口（默认 all 累计）：
  --session    本次服务期（自 bots-service.sh start/install 起）
  --today      今天
  --week       近 7 天
  --month      本月
  --all        累计（自开始记录）

选项：
  --role <角色>   只看某个角色（assistant/product/layout/...）
  --brief         单行摘要（stop/status 用）
  --rounds        每轮费用估算（按角色平均每次调用的 token 与费用）
  --json          输出 JSON（便于程序/看板消费）
  --db <路径>     指定数据库（默认 data/usage.db）

子命令：
  usage price --check     核对已配置模型的价格覆盖情况与价格表时效（默认）
  usage price --all       列出完整价格表
  usage estimate --model <模型> --in <输入token> --out <输出token> [--cached <缓存token>]
                          试算一次调用的费用
  -h, --help              显示本帮助
"""


def _to_int(raw: str) -> int:
    try:
        return max(0, int(float(str(raw).replace(",", "").strip())))
    except (TypeError, ValueError):
        return 0


def _cli_estimate(args: list[str]) -> int:
    """试算：usage estimate --model X --in N --out M [--cached K]"""
    model = ""
    p_in = p_out = cached = 0
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("--model", "-m") and i + 1 < len(args):
            i += 1
            model = args[i]
        elif a.startswith("--model="):
            model = a.split("=", 1)[1]
        elif a in ("--in", "--input") and i + 1 < len(args):
            i += 1
            p_in = _to_int(args[i])
        elif a.startswith(("--in=", "--input=")):
            p_in = _to_int(a.split("=", 1)[1])
        elif a in ("--out", "--output") and i + 1 < len(args):
            i += 1
            p_out = _to_int(args[i])
        elif a.startswith(("--out=", "--output=")):
            p_out = _to_int(a.split("=", 1)[1])
        elif a == "--cached" and i + 1 < len(args):
            i += 1
            cached = _to_int(args[i])
        elif a.startswith("--cached="):
            cached = _to_int(a.split("=", 1)[1])
        elif a in ("-h", "--help"):
            print(USAGE_TEXT)
            return 0
        i += 1
    if not model:
        print("用法：./botctl.sh usage estimate --model <模型> --in <输入token> --out <输出token> [--cached N]", file=sys.stderr)
        return 2

    pricing = load_pricing()
    cur = _cur()
    unit = int(pricing.get("unit_tokens") or 1_000_000)
    entry = price_entry(model, pricing)
    cached = min(cached, p_in)
    plain = p_in - cached if entry.get("input_cached") is not None else p_in
    in_cost = plain / unit * entry["input"]
    cached_cost = (cached / unit * entry["input_cached"]) if entry.get("input_cached") is not None else 0.0
    out_cost = p_out / unit * entry["output"]
    total = round(in_cost + cached_cost + out_cost, 6)

    kind_label = {"exact": "精确匹配", "prefix": "前缀匹配", "default": "⚠️ 兜底价"}[entry["kind"]]
    lines = [
        f"🧮 单次调用试算 · {model}",
        f"命中价格：{entry['key'] or 'default'}（{kind_label}）｜输入 {cur}{entry['input']:,.2f} / "
        f"输出 {cur}{entry['output']:,.2f} / 百万 tokens"
        + (f"｜缓存输入 {cur}{entry['input_cached']:,.2f}" if entry.get("input_cached") is not None else ""),
        "",
        f"  输入 {p_in:>10,} tokens" + (f"（其中缓存命中 {cached:,}）" if cached else "") + f"  →  {cur}{in_cost + cached_cost:.6f}",
        f"  输出 {p_out:>10,} tokens  →  {cur}{out_cost:.6f}",
        f"  合计 {p_in + p_out:>10,} tokens  →  {cur}{total:.6f}",
    ]
    if entry.get("note"):
        lines.append("")
        lines.append(f"备注：{entry['note']}")
    if entry.get("source"):
        lines.append(f"来源：{entry['source']}")
    print("\n".join(lines))
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    window = "all"
    role = None
    as_json = False
    brief = False
    rounds = False
    db_path: Path | None = None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--session":
            window = "session"
        elif a == "--today":
            window = "today"
        elif a == "--week":
            window = "week"
        elif a == "--month":
            window = "month"
        elif a == "--all":
            window = "all"
        elif a in ("--role", "--role="):
            i += 1
            role = argv[i] if i < len(argv) else None
        elif a.startswith("--role="):
            role = a.split("=", 1)[1]
        elif a == "--db":
            i += 1
            db_path = Path(argv[i]) if i < len(argv) else None
        elif a.startswith("--db="):
            db_path = Path(a.split("=", 1)[1])
        elif a in ("--json", "-j"):
            as_json = True
        elif a in ("--brief", "-b"):
            brief = True
        elif a in ("price", "--price"):
            show_all = any(x in argv for x in ("--all", "--list", "--table"))
            print(render_price_table() if show_all else render_price_check())
            return 0
        elif a in ("estimate", "--estimate"):
            return _cli_estimate(argv[i + 1:])
        elif a in ("--rounds", "--round"):
            rounds = True
        elif a in ("-h", "--help", "help"):
            print(USAGE_TEXT)
            return 0
        else:
            print(f"未知参数：{a}\n\n{USAGE_TEXT}", file=sys.stderr)
            return 2
        i += 1

    if rounds:
        print(render_round_cost(window, db_path=db_path))
        return 0

    if as_json:
        data = fetch_summary(window, role=role, db_path=db_path)
        data["by_role"] = aggregate_by(data["rows"], "role")
        data["by_model"] = aggregate_by(data["rows"], "model")
        data["pricing"] = {
            "currency": load_pricing().get("currency"),
            "updated": load_pricing().get("updated"),
        }
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    if brief:
        print(render_brief(window))
        return 0

    print(render_report(window, role=role, db_path=db_path))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
