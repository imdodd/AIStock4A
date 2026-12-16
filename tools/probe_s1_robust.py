#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""独立稳健性验证（不改现有代码）：
在 probe_s1_vs_s2 基础上，检验 S1 候选买点子集是否在【多年份、多持有期】
稳定跑赢 S2，而非仅靠 2024 牛市拉高均值。

输出：backend/data/reports/probe_s1_robust.json
"""
from __future__ import annotations

import json
import os
import sys
from collections import defaultdict
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
BACKEND = os.path.join(ROOT, "backend")
sys.path.insert(0, BACKEND)
sys.path.insert(0, HERE)

import backtest_pullback as bt  # noqa: E402
from probe_s1_vs_s2 import build_events, HOLDS, stat  # noqa: E402

REPORT_PATH = os.path.join(BACKEND, "data", "reports", "probe_s1_robust.json")


def main():
    log = lambda m: print(f"[{datetime.now().strftime('%H:%M:%S')}] {m}", flush=True)
    log("载入数据...")
    store, bench = bt.load_data()
    codes = sorted(store)
    events = build_events(store, bench, codes)
    log(f"事件总数 {len(events)}")

    s1ev = [e for e in events if e["target"] == 1]
    s2ev = [e for e in events if e["target"] == 2]
    years = sorted({e["year"] for e in events})

    # 候选子集
    combos = {
        "S2基准(全部)": lambda e: False,  # 用 s2ev 单独处理
        "S1整体": lambda e: True,
        "纯S1": lambda e: e["sub"] == "S1",
        "纯S1+缩量<0.8": lambda e: e["sub"] == "S1" and e["vr"] < 0.8,
        "纯S1+20日转正": lambda e: e["sub"] == "S1" and e["chg20"] > 0,
        "纯S1+从S4来": lambda e: e["sub"] == "S1" and e["prev"] == 4,
        "纯S1+深跌(距年线≤-6)": lambda e: e["sub"] == "S1" and e["dev250"] <= -6,
        "纯S1+放量>1.5": lambda e: e["sub"] == "S1" and e["vr"] > 1.5,
        "S1末临界": lambda e: e["sub"] == "S1末临界",
        "纯S1+缩量+深跌": lambda e: e["sub"] == "S1" and e["vr"] < 0.8 and e["dev250"] <= -6,
        "纯S1+20日转正+深跌": lambda e: e["sub"] == "S1" and e["chg20"] > 0 and e["dev250"] <= -6,
    }

    # 计算每个组合在每年、每持有期的均值
    def series_of(evs, fn, name, hold):
        sub = s2ev if name == "S2基准(全部)" else [e for e in evs if fn(e)]
        byy = defaultdict(list)
        for e in sub:
            v = e.get("r_" + hold)
            if v is not None:
                byy[e["year"]].append(v)
        return {y: (sum(v) / len(v), len(v)) for y, v in byy.items()}

    result = {}
    for name, fn in combos.items():
        result[name] = {}
        for hold, _ in HOLDS:
            sy = series_of(s1ev, fn, name, hold)
            result[name][hold] = {
                "by_year": {y: round(v[0], 1) for y, v in sy.items()},
                "n_by_year": {y: v[1] for y, v in sy.items()},
                "overall": stat([e["r_" + hold] for e in (s2ev if name == "S2基准(全部)" else [e for e in s1ev if fn(e)]) if e.get("r_" + hold) is not None]),
            }

    # 逐年跑赢S2的年份数（12月持有）
    log("=== 12个月持有：各组合逐年收益 与 跑赢S2年份数 ===")
    s2by = result["S2基准(全部)"]["12月"]["by_year"]
    robust = {}
    for name in combos:
        if name == "S2基准(全部)":
            continue
        by = result[name]["12月"]["by_year"]
        wins = [y for y in years if y in by and y in s2by and by[y] > s2by[y]]
        pos = [y for y in years if y in by and by[y] > 0]
        o = result[name]["12月"]["overall"]
        robust[name] = {
            "beat_s2_years": len(wins), "total_years": len([y for y in years if y in by]),
            "positive_years": len(pos), "avg": o["avg"], "win": o["win"], "n": o["n"],
            "years_beat": wins,
        }
        log(f"  {name:<22} 均值{o['avg']:+6.2f}% 胜率{o['win']:>5}% n={o['n']:>6} | "
            f"跑赢S2 {len(wins)}/{robust[name]['total_years']}年 正收益{len(pos)}/{robust[name]['total_years']}年")

    log("=== 逐年12月收益明细 ===")
    hdr = "年份".ljust(6) + "".join(n[:10].ljust(12) for n in combos)
    log(hdr)
    for y in years:
        line = y.ljust(6)
        for name in combos:
            by = result[name]["12月"]["by_year"]
            v = by.get(y)
            line += (f"{v:+.1f}%" if v is not None else "-").ljust(12)
        log(line)

    # 3月/6月最优（稳健口径：跑赢年份多 + 均值高）
    log("=== 3月/6月持有：各组合是否跑赢S2 ===")
    for hold in ["3月", "6月"]:
        s2o = result["S2基准(全部)"][hold]["overall"]
        log(f"  [{hold}] S2基准 {s2o['avg']:+.2f}%")
        for name in combos:
            if name == "S2基准(全部)":
                continue
            o = result[name][hold]["overall"]
            flag = "★" if o["avg"] > s2o["avg"] else " "
            log(f"    {flag}{name:<22} {o['avg']:+6.2f}% 胜{o['win']}% n={o['n']}")

    report = {
        "meta": {"generated_at": datetime.now().isoformat(timespec="seconds"),
                 "window": f"{bt.BT_START} ~ {bt.BT_END}", "universe": len(codes),
                 "note": "稳健性验证：多年份多持有期对比S1子集 vs S2基准"},
        "s2_by_year_12": s2by,
        "robust_12": robust,
        "detail": result,
    }
    os.makedirs(os.path.dirname(REPORT_PATH), exist_ok=True)
    with open(REPORT_PATH, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    log(f"稳健性报告已写入 {REPORT_PATH}")


if __name__ == "__main__":
    main()
