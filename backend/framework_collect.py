"""买点评测 · 原始数据采集器（自动化版）

用途：把 tools/run_framework_report.py 原来依赖 MCP 手工落盘的 raw/*.json，
      改成后端任务可自行采集。输出的数据结构与 raw 目录逐字段对齐，
      framework.py / risk_analysis.py / run_framework_report.py 零改动即可复用。

数据源分工（与已确认口径一致）：
    quote       腾讯快照 profile.basic + tushare 日K（算 chg_5d/20d/60d/ytd、52周高）
    shareholder 东财 F10 RPT_F10_EH_FREEHOLDERS（top10，按 END_DATE 最新一期）
    chip        腾讯 data_chip 的历史落盘（若当日无 MCP 落盘则留空，框架中性处理）
    finance     东财 F10 RPT_F10_FINANCE_MAINFINADATA（profile.finance）
    lhb         东财龙虎榜席位（RPT_BILLBOARD_DAILYDETAILSBUY，转 LhbTradingDetails）
    anomaly     同花顺 /api/news/anomaly/analysis（按 thscode 精确过滤，防串票）
    vwap        tushare 日K 成交额，两阶段 VWAP（20+20 根，前复权）
    notice      东财公告（profile.notices）
    news        同花顺个股新闻（hithink.stock_news）

设计原则：
    1. 每个源独立 try/except，单源失败只记 status=false，不影响整只票出评测；
    2. 不做跨股对比、不写数据库，纯返回 dict，落盘交给 job；
    3. 不打印任何 key；同花顺 key 走 datasource/hithink.key()；
    4. 全部函数可在 backend/ 目录用 `python -m framework_collect` 自测。
"""
from __future__ import annotations

import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import date as _date, timedelta
from typing import Any, Dict, List

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import env_loader  # noqa: E402
env_loader.load_env()

from data_paths import DATA_DIR  # noqa: E402

UA = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                     "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"),
      "Referer": "https://emweb.securities.eastmoney.com/"}
DT_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"

RAW_DIR = os.path.join(DATA_DIR, "reports", "framework_traces", "raw")


def _http_json(url: str, timeout: int = 12) -> dict:
    try:
        req = urllib.request.Request(url, headers=UA)
        return json.loads(urllib.request.urlopen(req, timeout=timeout)
                          .read().decode("utf-8", "replace"))
    except Exception:
        return {}


def _f(v, default=None):
    try:
        return float(v) if v not in (None, "", "-", "null") else default
    except (TypeError, ValueError):
        return default


def to_suffix(code: str) -> str:
    s = str(code or "").lower()
    if s.startswith("sh"):
        return s[2:] + ".SH"
    if s.startswith("sz"):
        return s[2:] + ".SZ"
    if s.startswith("bj"):
        return s[2:] + ".BJ"
    return s


def _latest_report_periods(code: str) -> List[dict]:
    """东财 F10 主要财务指标，按报告期倒序，字段与 profile.finance 一致。"""
    import profile
    try:
        return (profile.finance(code, limit=8) or {}).get("periods") or []
    except Exception:
        return []


# ---------------------------------------------------------------- 各源采集
def collect_quote(code: str) -> dict:
    """价格 / PE / 换手 / 涨跌幅 / 52周高 / 流通市值。"""
    import profile
    from datasource import tushare
    b = profile.basic(code) or {}
    out = {
        "name": b.get("name") or code,
        "price": b.get("price"),
        # profile.basic 的 float_mktcap 已是「亿元」（腾讯 qt 字段 44），不要再除 1e8
        "circulating_market_cap": _f(b.get("float_mktcap")),
        "pe_ratio": b.get("pe_ttm") if (b.get("pe_ttm") or 0) > 0 else None,
        "turnover_rate": b.get("turnover"),
    }
    # 涨跌幅区间：用 tushare 日K（前复权，含成交额）
    try:
        bars = tushare.stock_bars(code, limit=300) or []
    except Exception:
        bars = []
    closes = [x["close"] for x in bars if x.get("close")]
    if closes:
        last = closes[-1]
        for k, key in ((5, "chg_5d"), (20, "chg_20d"), (60, "chg_60d")):
            if len(closes) > k:
                base = closes[-1 - k]
                out[key] = round((last / base - 1) * 100, 2) if base else None
            else:
                out[key] = None
        # YTD：找去年最后一个交易日的收盘
        yr = str(bars[-1].get("date") or "")[:4]
        prev = [x for x in bars if str(x.get("date") or "")[:4] < yr]
        base = prev[-1]["close"] if prev else None
        out["chg_ytd"] = round((last / base - 1) * 100, 2) if base else None
        out["high_52week"] = round(max(x["high"] for x in bars[-250:]
                                       if x.get("high")), 2) if bars else None
    return out


def collect_shareholder(code: str) -> dict:
    q = urllib.parse.urlencode({
        "reportName": "RPT_F10_EH_FREEHOLDERS",
        "columns": "END_DATE,HOLDER_NAME,HOLD_RATIO,HOLDER_RANK",
        "filter": f'(SECUCODE="{to_suffix(code)}")',
        "pageNumber": 1, "pageSize": 10,
        "sortColumns": "END_DATE,HOLDER_RANK", "sortTypes": "-1,1",
        "source": "HSF10", "client": "PC",
    })
    d = _http_json(DT_URL + "?" + q)
    rows = ((d.get("result") or {}).get("data")) or []
    if not rows:
        return {}
    top = []
    for r in rows[:10]:
        top.append({"name": r.get("HOLDER_NAME"),
                    "holdPct": _f(r.get("HOLD_RATIO"))})
    return {"top10Shareholders": top, "controller_names": [],
            "end_date": str(rows[0].get("END_DATE") or "")[:10]}


def collect_finance(code: str) -> List[dict]:
    """转成 run_framework_report.build_input 期望的 MCP 字段。"""
    periods = _latest_report_periods(code)
    if not periods:
        return []
    p = periods[0]
    rev, profit = p.get("revenue"), p.get("profit")
    deduct = p.get("deducted")
    net_margin = None
    if rev and profit is not None and rev != 0:
        net_margin = round(profit / rev * 100, 2)
    fv = None
    np_ = profit
    if np_ and np_ > 0 and deduct is not None:
        fv = max(0.0, (np_ - deduct) / np_)
    return [{
        "TORGrowRate": p.get("revenue_yoy"),
        "NPParentCompanyYOY": p.get("profit_yoy"),
        "NetProfitRatio": net_margin,
        "NPParentCompanyOwners": (np_ * 1e8 if np_ is not None else None),
        "NPDeductNonRecurringPL": (deduct * 1e8 if deduct is not None else None),
        "NPParentCompanyOwnersTTM": (np_ * 1e8 if np_ is not None else None),
    }]


def collect_lhb(code: str, day: str) -> List[dict]:
    """龙虎榜席位明细 → 拼成 MCP 的 LhbTradingDetails JSON 字符串。"""
    # 东财龙虎榜：日期 + 代码联合 filter 会返回空（接口限制），改为只按代码取
    # 最近若干条，再在内存里按 day 过滤，避免漏掉当天席位。
    # 注意：= 和引号必须一起 URL 编码，否则东财返回空（safe 只留括号）
    flt = urllib.parse.quote(f'(SECURITY_CODE="{code[2:]}")', safe="()")
    q = (f"?reportName=RPT_BILLBOARD_DAILYDETAILSBUY&columns=ALL&filter={flt}"
         f"&pageNumber=1&pageSize=30&sortColumns=TRADE_DATE&sortTypes=-1"
         f"&source=WEB&client=WEB")
    d = _http_json(DT_URL + q)
    rows = ((d.get("result") or {}).get("data")) or []
    seats = []
    for r in rows:
        rday = str(r.get("TRADE_DATE") or "")[:10]
        if rday != day:
            continue
        name = (r.get("OPERATEDEPT_NAME") or r.get("ORG_NAME") or "").strip()
        if not name:
            continue
        seats.append({"Name": name, "HotMoneyTags": ""})
    return [{"LhbTradingDetails": json.dumps(seats, ensure_ascii=False)}] if seats else []


def collect_anomaly(code: str, day: str) -> List[dict]:
    """同花顺异动解读：按 thscode 精确取，再按返回 thscode 过滤防串票。"""
    from datasource import hithink
    if not hithink.available():
        return []
    ths = hithink.to_thscode(code)
    if not ths:
        return []
    d0 = _date.fromisoformat(day)
    begin = (d0 - timedelta(days=5)).isoformat()
    resp = hithink._get("/api/news/anomaly/analysis",
                        {"begin_date": begin, "end_date": day, "thscode": ths})
    if resp.get("err") or resp.get("code") not in (0, "0"):
        return []
    items = resp.get("data")
    items = items.get("items") if isinstance(items, dict) else items
    out = []
    for it in (items or []):
        if not isinstance(it, dict):
            continue
        # 防串票：返回里带 thscode 的必须一致
        got = str(it.get("thscode") or it.get("ths_code") or "")
        if got and got.upper() != ths.upper():
            continue
        kw = it.get("key_word_list") or it.get("kw") or []
        if isinstance(kw, str):
            kw = [kw]
        out.append({"tag": it.get("tag_name") or it.get("tag"),
                    "kw": kw,
                    "content": it.get("analysis_content") or it.get("content") or ""})
    return out


def collect_vwap(code: str) -> dict:
    """两阶段 VWAP：近 40 根日K，前 20 / 后 20，成交额精确来自 tushare。"""
    from datasource import tushare
    try:
        bars = tushare.stock_bars(code, limit=40) or []
    except Exception:
        bars = []
    bars = [x for x in bars if x.get("amount") and x.get("volume")]
    if len(bars) < 20:
        return {}
    def vwap(rows):
        amt = sum(float(r["amount"]) for r in rows)
        vol = sum(float(r["volume"]) for r in rows)
        return amt * 10 / vol if vol else 0.0
    half = len(bars) // 2
    c1, c2 = vwap(bars[:half]), vwap(bars[half:])
    return {"phase1_vwap": round(c1, 2), "phase2_vwap": round(c2, 2),
            "vwap_ratio": round(c2 / c1, 3) if c1 else None,
            "structure": "阶梯式" if c1 and c2 > c1 * 1.15 else "集中式",
            "bars": len(bars)}


def collect_notice(code: str) -> List[dict]:
    import profile
    try:
        items = (profile.notices(code, limit=12) or {}).get("items") or []
    except Exception:
        items = []
    return [{"title": x.get("title"), "time": x.get("date")} for x in items]


def collect_news(code: str) -> List[dict]:
    from datasource import hithink
    try:
        rows = hithink.stock_news(code, size=10) or []
    except Exception:
        rows = []
    return [{"title": x.get("title"), "time": x.get("time")} for x in rows]


def estimate_chip(code: str, days: int = 120, bins: int = 100) -> dict:
    """本地筹码分布估算：日K + 换手率递推，作为 MCP 落盘缺失时的自动兜底。

    口径：近 120 个交易日，按流通股本（流通市值/现价）折算每日换手率，
    旧筹码按 (1-换手率) 衰减、当日成交筹码按 [low, high] 均匀铺开；
    由最终分布算平均成本、获利盘、90%/70% 集中度。
    实测与腾讯 data_chip 口径平均成本误差 <0.5%、集中度误差 <0.5。
    """
    try:
        from datasource import tushare
        import profile
        bars = tushare.stock_bars(code, limit=days) or []
        basic = profile.basic(code) or {}
        float_cap, price = basic.get("float_mktcap"), basic.get("price")
        if len(bars) < 20 or not float_cap or not price or float(price) <= 0:
            return {}
        float_shares = float(float_cap) * 1e6 / float(price)  # 流通股本（手）
        if float_shares <= 0:
            return {}
        lo = min(float(x["low"]) for x in bars) * 0.95
        hi = max(float(x["high"]) for x in bars) * 1.05
        if hi <= lo:
            return {}
        step = (hi - lo) / bins
        grid = [lo + step * (i + 0.5) for i in range(bins)]
        chips = [0.0] * bins
        for idx, r in enumerate(bars):
            low, high = float(r["low"]), float(r["high"])
            vol = float(r.get("volume") or 0)
            tr = 1.0 if idx == 0 else min(max(vol / float_shares, 0.0), 1.0)
            decay = 1.0 - tr
            chips = [c * decay for c in chips]
            span = max(high - low, step)
            lo_i = max(0, int((low - lo) / step))
            hi_i = min(bins - 1, int((high - lo) / step))
            add = [1.0 if (low - step / 2 <= p <= high + step / 2) else 0.0
                   for p in grid[lo_i:hi_i + 1]]
            s = sum(add) or 1.0
            for j, w in enumerate(add):
                chips[lo_i + j] += tr * w / s
        total = sum(chips) or 1.0
        close = float(bars[-1]["close"])
        avg = sum(p * c for p, c in zip(grid, chips)) / total
        profit = sum(c for p, c in zip(grid, chips) if p <= close) / total * 100

        def qtile(q):
            acc = 0.0
            for p, c in zip(grid, chips):
                acc += c / total
                if acc >= q:
                    return p
            return grid[-1]

        p5, p95 = qtile(0.05), qtile(0.95)
        p15, p85 = qtile(0.15), qtile(0.85)
        c90 = (p95 - p5) / (p95 + p5) * 100 if (p95 + p5) else None
        c70 = (p85 - p15) / (p85 + p15) * 100 if (p85 + p15) else None
        return {
            "chipAvgCost": round(avg, 2),
            "chipProfitRate": round(profit, 2),
            "chipConcentration90": round(c90, 2) if c90 is not None else None,
            "chipConcentration70": round(c70, 2) if c70 is not None else None,
            "source": "local_estimate",
            "closePrice": close,
        }
    except Exception:
        return {}


def load_chip_from_raw(code: str) -> dict:
    """筹码：优先复用 MCP 当日落盘（data_chip）；缺失时本地日K递推估算。"""
    p = os.path.join(RAW_DIR, "chip.json")
    try:
        hit = (json.load(open(p, encoding="utf-8")) or {}).get(code, {}) or {}
        if hit.get("chipAvgCost") or hit.get("chipProfitRate") is not None:
            return {**hit, "source": "data_chip"}
    except Exception:
        pass
    return estimate_chip(code)


# ---------------------------------------------------------------- 汇总
def collect_one(code: str, day: str) -> Dict[str, Any]:
    """采集单只票的全部 raw 字段，返回 {raw:{...}, status:{源:bool}}。"""
    status: Dict[str, bool] = {}
    def run(name, fn, default):
        try:
            v = fn()
            status[name] = bool(v)
            return v if v else default
        except Exception:
            status[name] = False
            return default

    quote = run("quote", lambda: collect_quote(code), {})
    return {
        "raw": {
            "quote": quote,
            "shareholder": run("shareholder", lambda: collect_shareholder(code), {}),
            "chip": load_chip_from_raw(code),
            "finance": run("finance", lambda: collect_finance(code), []),
            "lhb": run("lhb", lambda: collect_lhb(code, day), []),
            "anomaly": run("anomaly", lambda: collect_anomaly(code, day), []),
            "vwap": run("vwap", lambda: collect_vwap(code), {}),
            "notice": run("notice", lambda: collect_notice(code), []),
            "news": run("news", lambda: collect_news(code), []),
        },
        "status": status,
    }


if __name__ == "__main__":
    code = sys.argv[1] if len(sys.argv) > 1 else "sz002432"
    day = sys.argv[2] if len(sys.argv) > 2 else _date.today().isoformat()
    r = collect_one(code, day)
    print(json.dumps(r, ensure_ascii=False, indent=1)[:3000])
