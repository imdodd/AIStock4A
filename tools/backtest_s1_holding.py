#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""S1 阶段买入 + 固定持有期 5 年回测。

策略：识别每只股票从非 S1 阶段进入 S1（温斯坦 stage 1 筑底期）的时点，
以进入当日收盘价买入，分别持有 3/6/9/12 个月（按 60/120/180/250 交易日），
到期收盘卖出。统计各持有期绝对收益、相对沪深300超额收益、胜率、盈亏比、逐年表现。

阶段判定口径完全复刻 backend/engines/stage.py 的判定树（SLOPE_UP=0.3 等默认参数），
"进入S1"定义为大阶段 stage 由非1切换为1，且连续 CONFIRM_DAYS 个交易日成立（ confirming）。

用法：
  python tools/backtest_s1_holding.py            # 全市场，4个持有期
  python tools/backtest_s1_holding.py --limit 300   # 调试：前300只
  python tools/backtest_s1_holding.py --sub-mode    # 细分态：仅 sub=='S1'（更严格的纯筑底）
输出：backend/data/reports/backtest_s1_holding.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import deque
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
BACKEND = os.path.join(ROOT, "backend")
sys.path.insert(0, BACKEND)
sys.path.insert(0, HERE)

import backtest_pullback as bt  # noqa: E402  复用缓存加载

# ---- 路径 ----
REPORT_PATH = os.path.join(BACKEND, "data", "reports", "backtest_s1_holding.json")

# ---- 窗口 ----
BT_START = "2021-12-16"
BT_END = "2026-12-15"
BENCH_TS = "000300.SH"

# ---- 阶段参数（对齐 stage.py）----
SLOPE_UP, SLOPE_FLAT = 0.3, -0.3
DIST52_NEAR, DEV_NEAR = -8.0, -7.0
SLOPE_LOOKBACK, YEAR_LINE = 25, 250
SUB_TO_STAGE = {
    "S2标准": 2, "S2发展": 2, "S2回调": 2, "S2突破": 2, "S2尝试": 2,
    "S1末": 1, "S1末临界": 1, "S1": 1, "S3": 3, "S4": 4,
}
CONFIRM_DAYS = 3  # 连续N日成立才确认切换（与 UI confirmed_sub 一致）

# ---- 持有期 ----
HOLD_PERIODS = [
    ("3个月", 60),
    ("6个月", 120),
    ("9个月", 180),
    ("12个月", 250),
]


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def prefix_sma(vals, n):
    """返回与 vals 等长的列表，前 n-1 项为 None，其余为 n 日 SMA（前缀和优化）。"""
    m = len(vals)
    out = [None] * m
    ps = [0.0] * (m + 1)
    for i in range(m):
        ps[i + 1] = ps[i] + vals[i]
    for i in range(n - 1, m):
        out[i] = (ps[i + 1] - ps[i + 1 - n]) / n
    return out


def rolling_max(vals, n):
    """与 vals 等长的 n 日滚动最大值（deque 单调队列，O(m)）。"""
    m = len(vals)
    out = [None] * m
    dq = deque()
    for i, v in enumerate(vals):
        while dq and vals[dq[-1]] <= v:
            dq.pop()
        dq.append(i)
        while dq and dq[0] <= i - n:
            dq.popleft()
        out[i] = vals[dq[0]]
    return out


def compute_stages(dates, closes, bench):
    """逐日复刻 stage.py 判定树，返回 stage 列表（1/2/3/4）与 sub 列表。
    前 YEAR_LINE+SLOPE_LOOKBACK 日因指标不足为 None。"""
    m = len(closes)
    ma30 = prefix_sma(closes, 30)
    ma60 = prefix_sma(closes, 60)
    ma120 = prefix_sma(closes, 120)
    ma250 = prefix_sma(closes, YEAR_LINE)
    hi52 = rolling_max(closes, YEAR_LINE)
    bvals = [bench.get(d) for d in dates]

    stages = [None] * m
    subs = [None] * m
    for i in range(m):
        p = closes[i]
        m30, m60, m120, m250 = ma30[i], ma60[i], ma120[i], ma250[i]
        if None in (m30, m60, m120, m250) or i < 60 or ma250[i - SLOPE_LOOKBACK] is None:
            continue
        slope_5w = (m250 / ma250[i - SLOPE_LOOKBACK] - 1) * 100
        dev30 = (p / m30 - 1) * 100
        dev60 = (p / m60 - 1) * 100
        dev250 = (p / m250 - 1) * 100
        chg20 = (p / closes[i - 20] - 1) * 100
        chg60 = (p / closes[i - 60] - 1) * 100
        b0, b60 = bvals[i], bvals[i - 60]
        rs60 = (chg60 - (b0 / b60 - 1) * 100) if (b0 and b60) else 0.0
        dist52 = (p / hi52[i] - 1) * 100
        align = m30 > m60 > m120 > m250

        if p > m250:
            if slope_5w > SLOPE_UP:
                if align and rs60 > 0:
                    sub = "S2标准"
                elif p >= m30 and p >= m60:
                    sub = "S2发展"
                else:
                    sub = "S2回调"
            elif slope_5w >= SLOPE_FLAT:
                if dist52 >= DIST52_NEAR and dev30 > 0 and dev60 > 0:
                    sub = "S2突破"
                elif dev30 < 0 and dev60 < 0:
                    sub = "S3"
                else:
                    sub = "S1末临界"
            else:
                if dev30 > 0 and dev60 > 0 and chg20 > 0:
                    sub = "S2尝试"
                else:
                    sub = "S3"
        else:
            if p > m120:
                sub = "S1末" if (dev250 > DEV_NEAR and chg20 > 0) else "S1"
            else:
                sub = "S4"
        subs[i] = sub
        stages[i] = SUB_TO_STAGE[sub]
    return stages, subs


def find_s1_entries(stages, subs, sub_mode=False):
    """识别进入S1的索引：stage 由非1→1，连续 CONFIRM_DAYS 日成立。
    sub_mode=True 时：仅 sub=='S1'（纯筑底细分态）视为进入。"""
    m = len(stages)
    entries = []
    i = 1
    while i < m:
        s = stages[i]
        prev = stages[i - 1]
        if sub_mode:
            is_s1 = subs[i] == "S1"
            was_s1 = subs[i - 1] == "S1"
        else:
            is_s1 = s == 1
            was_s1 = prev == 1
        if is_s1 and not was_s1 and s is not None:
            # 确认：连续 N 日都维持进入态
            seq = range(i, min(i + CONFIRM_DAYS, m))
            ok = all((subs[k] == "S1" if sub_mode else stages[k] == 1) for k in seq)
            if ok and (i + CONFIRM_DAYS - 1) < m:
                entries.append(i + CONFIRM_DAYS - 1)  # 买入日=确认日
                i += CONFIRM_DAYS
                continue
        i += 1
    return entries


def summarize(rets, benches):
    if not rets:
        return {"n": 0}
    n = len(rets)
    wins = [r for r in rets if r > 0]
    losses = [r for r in rets if r <= 0]
    excess = [r - b for r, b in zip(rets, benches)]
    return {
        "n": n,
        "win_rate": round(len(wins) / n * 100, 2),
        "avg_ret": round(sum(rets) / n, 2),
        "median_ret": round(sorted(rets)[n // 2], 2),
        "avg_excess": round(sum(excess) / n, 2),
        "excess_win": round(sum(1 for e in excess if e > 0) / n * 100, 2),
        "profit_factor": round(sum(wins) / abs(sum(losses)), 3) if losses and sum(losses) else None,
        "avg_win": round(sum(wins) / len(wins), 2) if wins else 0,
        "avg_loss": round(sum(losses) / len(losses), 2) if losses else 0,
    }


def run(limit=None, sub_mode=False):
    bt.log("载入数据并复权...")
    store, bench = bt.load_data()
    codes = sorted(store)
    if limit:
        codes = codes[:limit]
    bt.log(f"共 {len(codes)} 只 · 指数 {len(bench)} 点")

    # 每个持有期：[(ret, bench_ret, year, code, buy_date, sell_date)]
    bucket = {name: [] for name, _ in HOLD_PERIODS}

    t0 = time.time()
    for ci, code in enumerate(codes):
        rows = store[code]
        if len(rows) < 320:
            continue
        dates = [r[0] for r in rows]
        closes = [r[4] for r in rows]
        stages, subs = compute_stages(dates, closes, bench)
        entries = find_s1_entries(stages, subs, sub_mode=sub_mode)
        for bi in entries:
            buy_date = dates[bi]
            if buy_date < bt.BT_START or buy_date > bt.BT_END:
                continue
            buy_price = closes[bi]
            if buy_price <= 0:
                continue
            b0 = bench.get(buy_date)
            for name, hd in HOLD_PERIODS:
                si = bi + hd
                if si >= len(rows):
                    continue
                sell_date = dates[si]
                sell_price = closes[si]
                ret = (sell_price / buy_price - 1) * 100
                b1 = bench.get(sell_date)
                bret = (b1 / b0 - 1) * 100 if (b0 and b1) else None
                if bret is None:
                    continue
                bucket[name].append((ret, bret, buy_date[:4], code, buy_date, sell_date))
        if (ci + 1) % 1000 == 0:
            bt.log(f"  {ci+1}/{len(codes)} 只 · 耗时 {int(time.time()-t0)}s")

    result = {}
    for name, hd in HOLD_PERIODS:
        data = bucket[name]
        rets = [x[0] for x in data]
        benches = [x[1] for x in data]
        s = summarize(rets, benches)
        # 逐年
        by_year = {}
        for ret, bret, y, *_ in data:
            by_year.setdefault(y, []).append((ret, bret))
        s["by_year"] = {
            y: {"n": len(v), "avg_ret": round(sum(a for a, _ in v) / len(v), 2),
                "avg_excess": round(sum(a - b for a, b in v) / len(v), 2),
                "win_rate": round(sum(1 for a, _ in v if a > 0) / len(v) * 100, 1)}
            for y, v in sorted(by_year.items())
        }
        s["hold_days"] = hd
        # 明细样本（前200）
        s["samples"] = [
            {"code": x[3], "buy": x[4], "sell": x[5], "ret": round(x[0], 2),
             "bench": round(x[1], 2)} for x in data[:200]
        ]
        result[name] = s
        bt.log(f"{name}({hd}日): {s['n']}笔 · 均值{s['avg_ret']}% · "
               f"胜率{s['win_rate']}% · 超额{s['avg_excess']}%")

    report = {
        "meta": {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "window": f"{BT_START} ~ {BT_END}",
            "universe": len(codes),
            "entry": "大阶段stage由非1→1，连续3日确认" if not sub_mode else "细分态sub=='S1'（纯筑底），连续3日确认",
            "buy_price": "进入S1确认日收盘价",
            "exit": "持有60/120/180/250交易日后收盘卖出（≈3/6/9/12个月）",
            "sub_mode": sub_mode,
            "confirm_days": CONFIRM_DAYS,
            "bench": "沪深300同期涨幅",
            "cost": "无手续费、无滑点",
        },
        "periods": result,
    }
    os.makedirs(os.path.dirname(REPORT_PATH), exist_ok=True)
    out = REPORT_PATH if not sub_mode else REPORT_PATH.replace(".json", "_sub.json")
    tmp = out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    os.replace(tmp, out)
    bt.log(f"报告已写入 {out}")
    return report


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=None, help="调试：只跑前N只")
    ap.add_argument("--sub-mode", action="store_true", help="仅用细分态S1（纯筑底）")
    a = ap.parse_args()
    run(a.limit, a.sub_mode)
