#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""异动信号 ∩ S1阶段状态 买入 + 固定持有期 5年回测。

口径（复刻 frontend 异动页 + backend/screener.py）：
  异动 = 量比>=2（当日量/前5日均量）且满足以下之一：
    - 放量上攻     涨幅 >= 3%
    - 放量下跌     涨幅 <= -3%
    - 高位放量滞涨 |涨幅| < 1.5% 且 距52周高 >= -10%
  S1状态 = 当日温斯坦大阶段 stage==1（含 S1/S1末/S1末临界）——是"处于"，非"进入"。
  买入 = 异动日与S1状态同时成立的当日收盘价；持有 60/120/180/250 交易日收盘卖出。
  持仓去重：同一只股票买入后 DEDUP 个交易日内不再产生新信号（贴近实盘"同一时刻只持一笔"）。
  对照：① S1全部状态日（不加异动过滤，同样去重）；② 沪深300同期涨幅（算超额）。

用法：
  python tools/backtest_s1_anomaly_holding.py             # 全市场
  python tools/backtest_s1_anomaly_holding.py --limit 300 # 调试
输出：backend/data/reports/backtest_s1_anomaly_holding.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
BACKEND = os.path.join(ROOT, "backend")
sys.path.insert(0, BACKEND)
sys.path.insert(0, HERE)

import backtest_pullback as bt          # noqa: E402  复用缓存加载/日志
import backtest_s1_holding as s1        # noqa: E402  复用阶段引擎/持有期/汇总

REPORT_PATH = os.path.join(BACKEND, "data", "reports", "backtest_s1_anomaly_holding.json")
VR_MIN = 2.0
HOLD = s1.HOLD_PERIODS                  # [("3个月",60),("6个月",120),("9个月",180),("12个月",250)]
DEDUP = 250                             # 持仓去重窗口（取最长持有期）
TAGS = ["放量上攻", "放量下跌", "高位放量滞涨"]


def log(msg: str) -> None:
    bt.log(msg)


def classify_anomaly(chg, vr, dist52):
    """复刻 screener._classify：返回异动标签或 None。"""
    if chg is None or vr is None or vr < VR_MIN:
        return None
    if chg <= -3:
        return "放量下跌"
    if chg >= 3:
        return "放量上攻"
    if abs(chg) < 1.5 and dist52 is not None and dist52 >= -10:
        return "高位放量滞涨"
    return None


def dedup_signals(signals, window=DEDUP):
    """signals: [(idx, tag)] 按 idx 升序；买入后 window 日内不再取新信号。"""
    out, last = [], -10 ** 9
    for i, tag in signals:
        if i - last >= window:
            out.append((i, tag))
            last = i
    return out


def summarize_bucket(bucket):
    result = {}
    for name, hd in HOLD:
        data = bucket.get(name, [])
        if not data:
            result[name] = {"n": 0, "hold_days": hd}
            continue
        rets = [x[0] for x in data]
        benches = [x[1] for x in data]
        st = s1.summarize(rets, benches)
        by_year = {}
        for ret, bret, y, *_ in data:
            by_year.setdefault(y, []).append((ret, bret))
        st["by_year"] = {
            y: {"n": len(v),
                "avg_ret": round(sum(a for a, _ in v) / len(v), 2),
                "avg_excess": round(sum(a - b for a, b in v) / len(v), 2),
                "win_rate": round(sum(1 for a, _ in v if a > 0) / len(v) * 100, 1)}
            for y, v in sorted(by_year.items())
        }
        st["hold_days"] = hd
        st["samples"] = [
            {"code": x[3], "buy": x[4], "sell": x[5],
             "ret": round(x[0], 2), "bench": round(x[1], 2)}
            for x in data[:150]
        ]
        result[name] = st
    return result


def run(limit=None):
    log("载入数据并复权...")
    store, bench = bt.load_data()
    codes = sorted(store)
    if limit:
        codes = codes[:limit]
    log(f"共 {len(codes)} 只 · 指数 {len(bench)} 点")

    # 每类一个 bucket：anomaly(合计+三标签) / 事件独立 / 对照S1全部日
    buckets = {"合计": {n: [] for n, _ in HOLD}}
    for t in TAGS:
        buckets[t] = {n: [] for n, _ in HOLD}
    buckets["事件独立"] = {n: [] for n, _ in HOLD}
    ctrl = {n: [] for n, _ in HOLD}

    def record(idx, tag, target):
        buy_date = dates[idx]
        if buy_date < s1.BT_START or buy_date > s1.BT_END:
            return
        bp = closes[idx]
        if bp <= 0:
            return
        b0 = bench.get(buy_date)
        for name, hd in HOLD:
            si = idx + hd
            if si >= len(rows):
                continue
            sell_date, sp = dates[si], closes[si]
            ret = (sp / bp - 1) * 100
            b1 = bench.get(sell_date)
            bret = (b1 / b0 - 1) * 100 if (b0 and b1) else None
            if bret is None:
                continue
            rec = (ret, bret, buy_date[:4], code, buy_date, sell_date)
            target[name].append(rec)
            if tag == "__CTRL__":
                ctrl[name].append(rec)

    t0 = time.time()
    stat = {"s1_days": 0, "anom_events": 0, "anom_dedup": 0}
    for ci, code in enumerate(codes):
        rows = store[code]
        if len(rows) < 320:
            continue
        dates = [r[0] for r in rows]
        closes = [r[4] for r in rows]
        vols = [r[5] for r in rows]
        stages, subs = s1.compute_stages(dates, closes, bench)
        hi52 = s1.rolling_max(closes, 250)

        # 前5日均量前缀和：mean(v[i-5:i])
        pv = [0.0]
        for v in vols:
            pv.append(pv[-1] + (v or 0))

        anom_signals = []   # [(i, tag)]
        ctrl_signals = []   # [(i, tag)] — 对照用S1全部日
        for i in range(1, len(rows)):
            if stages[i] != 1:
                continue
            stat["s1_days"] += 1
            ctrl_signals.append((i, "__CTRL__"))
            if i < 5:
                continue
            prev5 = (pv[i] - pv[i - 5]) / 5
            if prev5 <= 0:
                continue
            vr = (vols[i] or 0) / prev5
            chg = (closes[i] / closes[i - 1] - 1) * 100
            dist52 = (closes[i] / hi52[i] - 1) * 100 if hi52[i] else None
            tag = classify_anomaly(chg, vr, dist52)
            if tag:
                anom_signals.append((i, tag))
                stat["anom_events"] += 1

        anom_d = dedup_signals(anom_signals)
        ctrl_d = dedup_signals(ctrl_signals)
        stat["anom_dedup"] += len(anom_d)

        # 异动（去重）→ 合计 + 分标签
        for i, tag in anom_d:
            record(i, tag, buckets["合计"])
            record(i, tag, buckets[tag])
        # 异动（事件独立，不去重）
        for i, tag in anom_signals:
            record(i, tag, buckets["事件独立"])
        # 对照：S1全部日（去重）
        for i, _ in ctrl_d:
            record(i, "__CTRL__", buckets["合计"])

        if (ci + 1) % 1000 == 0:
            log(f"  {ci+1}/{len(codes)} 只 · 耗时 {int(time.time()-t0)}s")

    report = {
        "meta": {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "window": f"{s1.BT_START} ~ {s1.BT_END}",
            "universe": len(codes),
            "anomaly_rule": "量比>=2(当日量/前5日均量) 且 (涨幅>=3% 或 涨幅<=-3% 或 |涨幅|<1.5%且距52周高>=-10%)",
            "s1_rule": "当日温斯坦大阶段stage==1（S1/S1末/S1末临界），状态筛选非进入事件",
            "entry": "异动日∩S1状态 当日收盘价",
            "exit": "持有60/120/180/250交易日收盘卖出（≈3/6/9/12个月）",
            "dedup_days": DEDUP,
            "bench": "沪深300同期涨幅",
            "cost": "无手续费、无滑点",
            "stat": stat,
        },
        "anomaly": {k: summarize_bucket(v) for k, v in buckets.items()},
        "control_s1_all": summarize_bucket(ctrl),
    }
    os.makedirs(os.path.dirname(REPORT_PATH), exist_ok=True)
    tmp = REPORT_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    os.replace(tmp, REPORT_PATH)
    log(f"报告已写入 {REPORT_PATH}")

    # 控制台摘要
    log("=== 异动∩S1（去重）===")
    for name, hd in HOLD:
        s = report["anomaly"]["合计"][name]
        log(f"  {name}({hd}日): {s.get('n',0)}笔 · 均值{s.get('avg_ret','-')}% · "
            f"胜率{s.get('win_rate','-')}% · 超额{s.get('avg_excess','-')}%")
    log("=== 对照：S1全部日（去重）===")
    for name, hd in HOLD:
        s = report["control_s1_all"][name]
        log(f"  {name}({hd}日): {s.get('n',0)}笔 · 均值{s.get('avg_ret','-')}% · "
            f"胜率{s.get('win_rate','-')}% · 超额{s.get('avg_excess','-')}%")
    return report


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=None, help="调试：只跑前N只")
    a = ap.parse_args()
    run(a.limit)
