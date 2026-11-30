"""本地离线测试：价格表覆盖、缓存价估算、每轮费用统计（不联网、不写真实库）。

运行：
    cd /Users/qinyzh/feishu_robot/version3
    /Users/qinyzh/.workbuddy/binaries/python/versions/3.13.12/bin/python3 tests/test_usage_pricing.py
"""
from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src import usage  # noqa: E402

FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  ✅ {name}")
    else:
        FAILED.append(name)
        print(f"  ❌ {name} {detail}")


def test_configured_models_covered():
    print("\n[1] 已配置模型都有精确价格")
    configured = usage.configured_models()
    check("扫描到已配置模型", len(configured) >= 5, f"{configured}")
    rows = {r["model"]: r for r in usage.check_pricing()}
    for model in configured:
        check(f"{model} 精确命中", rows[model]["kind"] == "exact", rows[model]["kind"])


def test_prices():
    print("\n[2] 价格解析")
    p = usage.load_pricing()
    check("deepseek 输入 ¥2", usage.price_of("deepseek/deepseek-v4.1-flash-1017")[0] == 2.0)
    check("kimi 输出 ¥68", usage.price_of("moonshot-ai/kimi-k3.1-pro")[1] == 68.0)
    check("glm 输入 ¥8", usage.price_of("z-ai/glm-5.3")[0] == 8.0)
    # Gemini 按美元报价 × usd_cny(7.10)
    hid = usage.price_entry("gemini-4-hydrogen")
    check("gemini hydrogen 折算 10.65", hid["input"] == 10.65, hid["input"])
    check("gemini hydrogen 输出 53.25", hid["output"] == 53.25, hid["output"])
    # 未知模型走 default 兜底
    unknown = usage.price_entry("unknown-model-x")
    check("未知模型走 default", unknown["kind"] == "default", unknown["kind"])
    # 前缀匹配
    prefix = usage.price_entry("deepseek/deepseek-v9-future")
    check("前缀 deepseek/ 命中", prefix["kind"] == "prefix", prefix["kind"])
    check("价格表标注了核对日期", bool(p.get("updated")))


def test_estimate_with_cache():
    print("\n[3] 缓存命中费用估算")
    # kimi: 输入 1200（其中 200 缓存）、输出 300
    # = 1000*13/1e6 + 200*1.3/1e6 + 300*68/1e6 = 0.03366
    cost = usage.estimate_cost(
        "moonshot-ai/kimi-k3.1-pro", 1200, 300, cached_tokens=200
    )
    check("kimi 含缓存合计 ¥0.03366", abs(cost - 0.03366) < 1e-9, cost)
    no_cache = usage.estimate_cost("moonshot-ai/kimi-k3.1-pro", 1200, 300)
    check("不传缓存时更贵", no_cache > cost, f"{no_cache} vs {cost}")
    # 缓存数不能超过输入数
    capped = usage.estimate_cost("moonshot-ai/kimi-k3.1-pro", 100, 0, cached_tokens=999)
    check("缓存数被截断到输入", abs(capped - 100 * 1.3 / 1e6) < 1e-9, capped)


def test_discount():
    print("\n[4] 折扣与汇率可调")
    pricing = {
        "currency": "CNY",
        "unit_tokens": 1000000,
        "usd_cny": 7.0,
        "discount": 0.5,
        "models": {"m1": {"input": 10, "output": 20}, "m2": {"input_usd": 2.0, "output_usd": 4.0}},
        "default": {"input": 1, "output": 2},
    }
    check("折扣 0.5 → 输入 5", usage.price_of("m1", pricing)[0] == 5.0)
    check("美元+折扣 → 7.1*7*0.5", usage.price_of("m2", pricing)[1] == 14.0)
    check("折扣后估算", abs(usage.estimate_cost("m1", 1000000, 0, pricing) - 5.0) < 1e-9)


def test_staleness():
    print("\n[5] 价格表时效")
    fresh = {"updated": time.strftime("%Y-%m-%d")}
    check("今天核对 → 0 天", usage.staleness_days(fresh) == 0)
    check("未标注 → None", usage.staleness_days({}) is None)
    check("格式错误 → None", usage.staleness_days({"updated": "not-a-date"}) is None)


def test_round_cost_and_report():
    print("\n[6] 每轮费用视图与报表")
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "usage.db"
        usage.record_usage(
            "product", "moonshot-ai/kimi-k3.1-pro", 1000, 500,
            provider="p", plan="cn", latency_ms=1200, db_path=db,
        )
        usage.record_usage(
            "assistant", "deepseek/deepseek-v4.1-flash-1017", 2000, 1000,
            provider="p", plan="cn", latency_ms=800, db_path=db,
        )
        rounds = usage.render_round_cost("all", db_path=db)
        check("每轮视图含平均", "整体平均每轮" in rounds)
        check("每轮视图含两角色", "产品工程师" in rounds and "EDA产品助理" in rounds)
        report = usage.render_report("all", db_path=db)
        check("报表含每轮费用行", "【每轮费用" in report)
        check("报表含价格版本", "计价依据" in report)
        summary = usage.fetch_summary("all", db_path=db)
        expect = usage.estimate_cost("moonshot-ai/kimi-k3.1-pro", 1000, 500) + usage.estimate_cost(
            "deepseek/deepseek-v4.1-flash-1017", 2000, 1000
        )
        check("入库费用与估算一致", abs(summary["totals"]["cost"] - expect) < 1e-6,
              f"{summary['totals']['cost']} vs {expect}")
    print("\n[7] 价格核对视图")
    view = usage.render_price_check()
    check("核对视图含时效行", ("✅" in view) or ("⚠️" in view))
    check("核对视图含每个已配置模型", all(m in view for m in usage.configured_models()))
    table = usage.render_price_table()
    check("完整价格表含 default", "default 兜底" in table)


def main() -> int:
    test_configured_models_covered()
    test_prices()
    test_estimate_with_cache()
    test_discount()
    test_staleness()
    test_round_cost_and_report()
    print()
    if FAILED:
        print(f"❌ 失败 {len(FAILED)} 项：{FAILED}")
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
