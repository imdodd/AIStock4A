#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""异动信号 ∩ S1阶段状态 买入 + 现行止盈止损策略 5年回测。

事件定义（与 backtest_s1_anomaly_holding.py 完全一致）：
  异动 = 量比>=2（当日量/前5日均量）且满足以下之一：
    - 放量上攻     涨幅 >= 3%
    - 放量下跌     涨幅 <= -3%
    - 高位放量滞涨 |涨幅| < 1.5% 且 距52周高 >= -10%
  S1状态 = 当日温斯坦大阶段 stage==1（含 S1/S1末/S1末临界）——"处于"非"进入"。
  买入 = 异动日与S1状态同时成立的当日收盘价。

平仓口径（复刻生产代码）：
  ① two_rules   成本亏损8% + 峰值收益率回撤8个百分点（峰值需>8%才启用）
                —— 复刻 autotrade.check_and_sell 的两条核心规则（用户点名口径）
  ② two_rules_time 在①基础上加时间止损（持有满10自然日收益<3%）
                —— 完整 autotrade 策略
  ③ stops_price 成本底线8% + 滚动止盈=持仓期最高收盘价×(1-8%)
                —— 复刻 stops.compute_one 的价格回撤口径（另一常见理解）
  ④ hold_12m    固定持有250交易日收盘卖出 —— 上一轮基准，用于对比止损是否提升

持仓去重：同一只股票买入后直到该笔平仓，期间不再产生新信号（贴近实盘"同一时刻只持一笔"）。
对照：S1全部状态日（不加异动过滤）用主口径①同样回测，看异动过滤增量。
基准：每笔交易同期沪深300涨幅，算超额收益与单笔跑赢概率。

用法：
  python tools/backtest_s1_anomaly_stops.py             # 全市场
  python tools/backtest_s1_anomaly_stops.py --limit 300 # 调试
输出：backend/data/reports/backtest_s1_anomaly_stops.json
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

import backtest_pullback as bt                    # noqa: E402  缓存加载/日志/summarize
import backtest_s1_holding as s1                  # noqa: E402  阶段引擎
from backtest_s1_anomaly_holding import (         # noqa: E402  异动识别（复用已验证逻辑）
    classify_anomaly, TAGS, VR_MIN,
)

REPORT_PATH = os.path.join(BACKEND, "data", "reports", "backtest_s1_anomaly_stops.json")

# ---- 生产参数（autotrade_config.py / stops.py 默认值）----
COST_DD_PP = 8.0           # 成本亏损 8 个百分点
PEAK_DD_PP = 8.0           # 峰值收益率回撤 8 个百分点
PEAK_MIN_GAIN = 8.0        # 峰值收益率 > 8% 才启用峰值回撤止盈
TIME_STOP_DAYS = 10        # 时间止损：持有满 10 自然日
TIME_STOP_MIN_GAIN = 3.0   # 时间止损门槛：收益 < 3%
TRAIL_PRICE_DD = 0.08      # stops.py 价格回撤 8%
HOLD_12M = 250             # 固定持有 12 个月 ≈ 250 交易日

STRATS = ["two_rules", "two_rules_time", "stops_price", "hold_12m"]
STRAT_LABEL = {
    "two_rules": "成本-8% + 峰值回撤8pp（主口径）",
    "two_rules_time": "两条规则 + 时间止损（完整autotrade）",
    "stops_price": "成本-8% + 最高价回撤8%（stops价格口径）",
    "hold_12m": "固定持有12个月（基准）",
}


def log(msg: str) -> None:
    bt.log(msg)


def _exit_two_rules(closes, dts, buy_i, cost, with_time=False):
    """复刻 autotrade.check_and_sell 两条核心规则（可选加时间止损）。
    返回 (exit_i, reason, sell_price)。买入当日不判定。"""
    peak = 0.0
    for i in range(buy_i + 1, len(closes)):
        price = closes[i]
        rate = (price / cost - 1) * 100
        hit_cost = price <= cost * (1 - COST_DD_PP / 100)
        hit_peak = peak > PEAK_MIN_GAIN and rate <= peak - PEAK_DD_PP
        hit_time = (with_time and (dts[i] - dts[buy_i]).days >= TIME_STOP_DAYS
                    and rate < TIME_STOP_MIN_GAIN)
        if hit_cost or hit_peak or hit_time:
            reason = "成本止损" if hit_cost else ("峰值回撤止盈" if hit_peak else "时间止损")
            return i, reason, price
        peak = max(peak, rate)
    return len(closes) - 1, "持有到期", closes[-1]


def _exit_stops_price(closes, dts, buy_i, cost):
    """复刻 stops.compute_one：成本底线 + 滚动止盈（价格回撤8%）。
    不含 pivot 破位线（用户点名只要这两条）。返回同上。"""
    cost_stop = cost * (1 - TRAIL_PRICE_DD)
    peak = closes[buy_i]
    for i in range(buy_i + 1, len(closes)):
        price = closes[i]
        peak = max(peak, price)
        trail_stop = peak * (1 - TRAIL_PRICE_DD)
        cands = {"成本底线": cost_stop, "滚动止盈": trail_stop}
        triggered = [k for k, v in cands.items() if price <= v]
        if triggered:
            triggered.sort(key=lambda k: -cands[k])
            return i, triggered[0], price
    return len(closes) - 1, "持有到期", closes[-1]


def make_exit(strat):
    if strat == "two_rules":
        return lambda c, d, b, cost: _exit_two_rules(c, d, b, cost, False)
    if strat == "two_rules_time":
        return lambda c, d, b, cost: _exit_two_rules(c, d, b, cost, True)
    if strat == "stops_price":
        return _exit_stops_price
    if strat == "hold_12m":
        return lambda c, d, b, cost: (
            min(b + HOLD_12M, len(c) - 1), "持有到期",
            c[min(b + HOLD_12M, len(c) - 1)])
    raise ValueError(strat)


def enrich(trades):
    """在 bt.summarize 基础上补充沪深300基准、超额、逐年超额。"""
    s = bt.summarize(trades)
    if not trades:
        return s
    # 平仓原因的收益分解（解释"止损为何吃掉收益"）
    by_reason = {}
    for t in trades:
        by_reason.setdefault(t["reason"], []).append(t["ret"])
    s["by_reason_ret"] = {
        r: {"n": len(v), "avg_ret": round(sum(v) / len(v), 2),
            "win_rate": round(sum(1 for x in v if x > 0) / len(v) * 100, 1)}
        for r, v in sorted(by_reason.items())
    }
    pairs = [(t["ret"], t["bench"]) for t in trades if t.get("bench") is not None]
    if pairs:
        rets = [a for a, _ in pairs]
        benches = [b for _, b in pairs]
        s["avg_bench"] = round(sum(benches) / len(benches), 3)
        s["avg_excess"] = round(sum(a - b for a, b in pairs) / len(pairs), 3)
        s["excess_win"] = round(sum(1 for a, b in pairs if a > b) / len(pairs) * 100, 1)
    # 逐年：收益 + 超额 + 胜率 + 样本
    by = {}
    for t in trades:
        y = t["buy_date"][:4]
        by.setdefault(y, []).append(t)
    s["by_year"] = {
        y: {
            "n": len(v),
            "avg_ret": round(sum(t["ret"] for t in v) / len(v), 2),
            "win_rate": round(sum(1 for t in v if t["ret"] > 0) / len(v) * 100, 1),
            "avg_excess": (round(sum(t["ret"] - t["bench"] for t in v
                                     if t.get("bench") is not None) /
                                 max(1, sum(1 for t in v if t.get("bench") is not None)), 2)
                           if any(t.get("bench") is not None for t in v) else None),
        }
        for y, v in sorted(by.items())
    }
    return s


def run(limit=None):
    log("载入数据并复权...")
    store, bench = bt.load_data()
    codes = sorted(store)
    if limit:
        codes = codes[:limit]
    log(f"共 {len(codes)} 只 · 指数 {len(bench)} 点")

    exits = {st: make_exit(st) for st in STRATS}
    # 结果容器：strategy -> tag -> trades
    res = {st: {t: [] for t in TAGS + ["合计"]} for st in STRATS}
    ctrl = []   # S1全部日（不加异动过滤）主口径

    t0 = time.time()
    stat = {"s1_days": 0, "anom_events": 0, "anom_trades": 0}
    for ci, code in enumerate(codes):
        rows = store[code]
        if len(rows) < 320:
            continue
        dates = [r[0] for r in rows]
        closes = [r[4] for r in rows]
        vols = [r[5] for r in rows]
        dts = [datetime.strptime(d, "%Y-%m-%d").date() for d in dates]
        stages, _subs = s1.compute_stages(dates, closes, bench)
        hi52 = s1.rolling_max(closes, 250)

        pv = [0.0]
        for v in vols:
            pv.append(pv[-1] + (v or 0))

        anom_signals = []   # [(i, tag)]
        ctrl_signals = []   # [i] — 对照S1全部日
        for i in range(1, len(rows)):
            if stages[i] != 1:
                continue
            stat["s1_days"] += 1
            ctrl_signals.append(i)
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

        def make_trade(buy_i, tag, strat):
            """返回 (trade, ex_i)；无效返回 (None, buy_i+1)。"""
            buy_date = dates[buy_i]
            if buy_date < s1.BT_START or buy_date > s1.BT_END:
                return None, buy_i + 1
            cost = closes[buy_i]
            if cost <= 0:
                return None, buy_i + 1
            ex_i, reason, sell = exits[strat](closes, dts, buy_i, cost)
            ret = (sell / cost - 1) * 100
            b0, b1 = bench.get(buy_date), bench.get(dates[ex_i])
            bret = (b1 / b0 - 1) * 100 if (b0 and b1) else None
            hold_days = (dts[ex_i] - dts[buy_i]).days
            tr = {
                "code": code, "tag": tag, "buy_date": buy_date,
                "sell_date": dates[ex_i], "reason": reason,
                "ret": round(ret, 2), "bench": round(bret, 2) if bret is not None else None,
                "hold_days": hold_days,
            }
            return tr, ex_i

        # 各策略独立持仓去重（买满到平仓期间不再开新仓）
        for strat in STRATS:
            held_until = -1
            for i, tag in anom_signals:
                if i <= held_until:
                    continue
                tr, ex_i = make_trade(i, tag, strat)
                if tr is None:
                    continue
                res[strat]["合计"].append(tr)
                res[strat][tag].append(tr)
                held_until = ex_i
            stat["anom_trades"] += len(res[strat]["合计"])

        # 对照：S1全部日 + 主口径
        held_until = -1
        for i in ctrl_signals:
            if i <= held_until:
                continue
            tr, ex_i = make_trade(i, "__CTRL__", "two_rules")
            if tr is None:
                continue
            ctrl.append(tr)
            held_until = ex_i

        if (ci + 1) % 1000 == 0:
            log(f"  {ci+1}/{len(codes)} 只 · 耗时 {int(time.time()-t0)}s")

    report = {
        "meta": {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "window": f"{s1.BT_START} ~ {s1.BT_END}",
            "universe": len(codes),
            "anomaly_rule": "量比>=2(当日量/前5日均量) 且 (涨幅>=3% 或 涨幅<=-3% 或 |涨幅|<1.5%且距52周高>=-10%)",
            "s1_rule": "当日温斯坦大阶段stage==1（S1/S1末/S1末临界），状态筛选",
            "entry": "异动日∩S1状态 当日收盘价",
            "exits": {
                "two_rules": f"成本亏损{COST_DD_PP:g}% + 峰值收益率回撤{PEAK_DD_PP:g}pp（峰值>{PEAK_MIN_GAIN:g}%才启用），复刻autotrade两条核心规则",
                "two_rules_time": f"在two_rules基础上加时间止损（持有满{TIME_STOP_DAYS}自然日收益<{TIME_STOP_MIN_GAIN:g}%）",
                "stops_price": f"成本底线{TRAIL_PRICE_DD*100:g}% + 滚动止盈=持仓期最高收盘×(1-{TRAIL_PRICE_DD:.2f})，复刻stops.compute_one（不含pivot）",
                "hold_12m": f"固定持有{HOLD_12M}交易日收盘卖出",
            },
            "dedup": "同一只股票买入后至平仓期间不再产生新信号（持仓期去重）",
            "bench": "沪深300同期涨幅（买入日至卖出日）",
            "cost": "无手续费、无滑点",
            "stat": stat,
            "strategy_labels": STRAT_LABEL,
        },
        "strategies": {
            st: {tag: enrich(res[st][tag]) for tag in TAGS + ["合计"]}
            for st in STRATS
        },
        "control_s1_all": enrich(ctrl),
        "samples": {
            f"{st}_{tag}": res[st][tag][:200]
            for st in STRATS for tag in ["合计", "放量上攻"]
        },
    }
    os.makedirs(os.path.dirname(REPORT_PATH), exist_ok=True)
    tmp = REPORT_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    os.replace(tmp, REPORT_PATH)
    log(f"报告已写入 {REPORT_PATH}")

    log("=== 异动∩S1（合计，持仓去重）===")
    for st in STRATS:
        s = report["strategies"][st]["合计"]
        log(f"  {STRAT_LABEL[st]}: {s.get('n',0)}笔 · 均值{s.get('avg_ret','-')}% · "
            f"胜率{s.get('win_rate','-')}% · 持有{s.get('avg_hold_days','-')}天 · "
            f"超额{s.get('avg_excess','-')}%")
        log(f"    平仓原因: {s.get('by_reason',{})}")
    s = report["control_s1_all"]
    log(f"  对照S1全部日(主口径): {s.get('n',0)}笔 · 均值{s.get('avg_ret','-')}% · "
        f"胜率{s.get('win_rate','-')}% · 超额{s.get('avg_excess','-')}%")
    return report


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=None, help="调试：只跑前N只")
    a = ap.parse_args()
    run(a.limit)
