#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""独立验证脚本（不改动现有策略/回测代码）：
能否从 S1 阶段中挑出比 S2 阶段更合适的买点？

方法：
1. 同一持有期口径(60/120/250交易日)公平对比 S1进入 vs S2进入 的整体表现
2. S1 事件逐维度特征扫描：细分态、前序阶段、筑底时长、距年线偏离、
   距52周高点、20/60日动量、年线斜率、量比、相对强度等，分桶看12个月收益
3. 组合条件筛选，看 S1 子集能否超过 S2 基准
4. 逐年稳健性核验（防过拟合到2024普涨）

用法：python tools/probe_s1_vs_s2.py [--limit N]
输出：backend/data/reports/probe_s1_vs_s2.json（不入库）
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import defaultdict
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
BACKEND = os.path.join(ROOT, "backend")
sys.path.insert(0, BACKEND)
sys.path.insert(0, HERE)

import backtest_pullback as bt  # noqa: E402
from backtest_s1_holding import compute_stages, prefix_sma, rolling_max  # noqa: E402

REPORT_PATH = os.path.join(BACKEND, "data", "reports", "probe_s1_vs_s2.json")
BT_START, BT_END = "2021-12-16", "2026-12-15"
CONFIRM = 3
HOLDS = [("3月", 60), ("6月", 120), ("12月", 250)]


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def find_entries(stages, subs, target):
    """stage 由非target→target，连续CONFIRM日确认。
    返回 (确认日索引, 切换起点索引)。"""
    m, out = len(stages), []
    i = 1
    while i < m:
        if (stages[i] == target and stages[i - 1] != target and stages[i] is not None):
            seq = range(i, min(i + CONFIRM, m))
            if all(stages[k] == target for k in seq) and i + CONFIRM - 1 < m:
                out.append((i + CONFIRM - 1, i))
                i += CONFIRM
                continue
        i += 1
    return out


def stat(rets):
    if not rets:
        return {"n": 0, "avg": 0, "med": 0, "win": 0, "pf": None}
    n = len(rets)
    wins = [r for r in rets if r > 0]
    losses = [r for r in rets if r <= 0]
    return {
        "n": n,
        "avg": round(sum(rets) / n, 2),
        "med": round(sorted(rets)[n // 2], 2),
        "win": round(len(wins) / n * 100, 1),
        "pf": round(sum(wins) / abs(sum(losses)), 2) if losses and sum(losses) else None,
    }


def build_events(store, bench, codes, limit=None):
    """为每个 S1/S2 进入事件计算特征与各持有期收益。"""
    events = []
    t0 = time.time()
    for ci, code in enumerate(codes):
        rows = store[code]
        if len(rows) < 320:
            continue
        dates = [r[0] for r in rows]
        closes = [r[4] for r in rows]
        vols = [r[5] for r in rows]
        stages, subs = compute_stages(dates, closes, bench)

        ma30 = prefix_sma(closes, 30)
        ma60 = prefix_sma(closes, 60)
        ma120 = prefix_sma(closes, 120)
        ma250 = prefix_sma(closes, 250)
        hi52 = rolling_max(closes, 250)
        vol50 = prefix_sma(vols, 50)

        for target in (1, 2):
            for bi, si in find_entries(stages, subs, target):
                d = dates[bi]
                if d < BT_START or d > BT_END:
                    continue
                p = closes[bi]
                if p <= 0 or ma250[bi] is None or ma60[bi] is None:
                    continue
                # 特征
                dev250 = (p / ma250[bi] - 1) * 100
                dev60 = (p / ma60[bi] - 1) * 100
                dist52 = (p / hi52[bi] - 1) * 100
                chg20 = (p / closes[bi - 20] - 1) * 100
                chg60 = (p / closes[bi - 60] - 1) * 100
                slope = (ma250[bi] / ma250[bi - 25] - 1) * 100
                vr = vols[bi] / vol50[bi] if vol50[bi] else 1.0
                # 前序阶段与持续时长（以切换起点 si 为界）
                prev_stage = stages[si - 1] if si > 0 else None
                j = si - 1
                while j >= 0 and stages[j] == prev_stage:
                    j -= 1
                prev_dwell = si - 1 - j
                # 当前阶段已持续天数（从切换起点算，含确认日）
                cur_dwell = bi - si + 1
                # S1段内最低点相对当前（筑底回撤）
                seg_lo = min(closes[si:bi + 1])
                off_low = (p / seg_lo - 1) * 100

                ev = {
                    "code": code, "date": d, "target": target,
                    "sub": subs[bi], "prev": prev_stage,
                    "dev250": round(dev250, 1), "dev60": round(dev60, 1),
                    "dist52": round(dist52, 1),
                    "chg20": round(chg20, 1), "chg60": round(chg60, 1),
                    "slope": round(slope, 2), "vr": round(vr, 2),
                    "prev_dwell": prev_dwell, "cur_dwell": cur_dwell,
                    "off_low": round(off_low, 1), "year": d[:4],
                }
                for name, hd in HOLDS:
                    si = bi + hd
                    if si < len(rows):
                        ev["r_" + name] = round((closes[si] / p - 1) * 100, 2)
                    else:
                        ev["r_" + name] = None
                events.append(ev)
        if (ci + 1) % 1500 == 0:
            log(f"  {ci+1}/{len(codes)} 只 · 事件 {len(events)} · {int(time.time()-t0)}s")
    return events


def bucket_report(events, target, field, key, order=None):
    """按字段分组，统计12月收益。key=取特征值的函数。"""
    groups = defaultdict(list)
    for e in events:
        if e["target"] != target or e["r_12月"] is None:
            continue
        groups[key(e)].append(e["r_12月"])
    out = []
    items = sorted(groups.items(), key=lambda x: (str(x[0]) if order is None else order.index(x[0]) if x[0] in order else 99))
    for label, rets in items:
        s = stat(rets)
        s["label"] = str(label)
        out.append(s)
    return out


def qcuts(vals, qs=(0.25, 0.5, 0.75)):
    s = sorted(vals)
    if not s:
        return []
    return [s[int(len(s) * q)] for q in qs]


def main(limit=None):
    log("载入数据...")
    store, bench = bt.load_data()
    codes = sorted(store)
    if limit:
        codes = codes[:limit]
    log(f"共 {len(codes)} 只")
    events = build_events(store, bench, codes, limit)

    report = {"meta": {"generated_at": datetime.now().isoformat(timespec="seconds"),
                       "window": f"{BT_START} ~ {BT_END}", "universe": len(codes),
                       "confirm": CONFIRM, "holds": HOLDS},
              "events_count": len(events)}

    # ---- 1. S1 vs S2 整体公平对比 ----
    log("=== S1 vs S2 整体对比（相同持有期口径）===")
    overall = {}
    for target, tname in [(1, "S1进入"), (2, "S2进入")]:
        overall[tname] = {}
        for name, _ in HOLDS:
            rets = [e["r_" + name] for e in events if e["target"] == target and e["r_" + name] is not None]
            overall[tname][name] = stat(rets)
        log(f"  {tname}: " + " | ".join(f"{n} {overall[tname][n]['avg']:+.2f}%(胜{overall[tname][n]['win']}%,n={overall[tname][n]['n']})" for n, _, in HOLDS))
    report["overall"] = overall

    s1ev = [e for e in events if e["target"] == 1]
    s2ev = [e for e in events if e["target"] == 2]

    # ---- 2. S1 特征扫描（12个月）----
    log("=== S1 特征分桶（12个月收益）===")
    scans = {}
    # 细分态
    scans["细分态"] = bucket_report(events, 1, "sub", lambda e: e["sub"],
                                   order=["S1", "S1末", "S1末临界"])
    # 前序阶段
    scans["前序阶段"] = bucket_report(events, 1, "prev", lambda e: {2: "S2回落", 3: "S3顶部", 4: "S4下跌"}.get(e["prev"], str(e["prev"])),
                                    order=["S4下跌", "S3顶部", "S2回落"])
    # 距年线偏离：分桶
    devs = [e["dev250"] for e in s1ev if e["r_12月"] is not None]
    c = qcuts(devs)
    scans["距年线偏离%"] = bucket_report(events, 1, "dev250",
        lambda e: "≤%.0f" % c[0] if e["dev250"] <= c[0] else
                  "%.0f~%.0f" % (c[0], c[1]) if e["dev250"] <= c[1] else
                  "%.0f~%.0f" % (c[1], c[2]) if e["dev250"] <= c[2] else ">%.0f" % c[2])
    # 距52周高点
    d52 = [e["dist52"] for e in s1ev if e["r_12月"] is not None]
    c52 = qcuts(d52)
    scans["距52周高%"] = bucket_report(events, 1, "dist52",
        lambda e: "≤%.0f" % c52[0] if e["dist52"] <= c52[0] else
                  "%.0f~%.0f" % (c52[0], c52[1]) if e["dist52"] <= c52[1] else
                  "%.0f~%.0f" % (c52[1], c52[2]) if e["dist52"] <= c52[2] else ">%.0f" % c52[2])
    # 20日动量
    c20 = qcuts([e["chg20"] for e in s1ev if e["r_12月"] is not None])
    scans["20日动量%"] = bucket_report(events, 1, "chg20",
        lambda e: "≤%.0f" % c20[0] if e["chg20"] <= c20[0] else
                  "%.0f~%.0f" % (c20[0], c20[1]) if e["chg20"] <= c20[1] else
                  "%.0f~%.0f" % (c20[1], c20[2]) if e["chg20"] <= c20[2] else ">%.0f" % c20[2])
    # 量比
    cv = qcuts([e["vr"] for e in s1ev if e["r_12月"] is not None])
    scans["量比"] = bucket_report(events, 1, "vr",
        lambda e: "≤%.2f" % cv[0] if e["vr"] <= cv[0] else
                  "%.2f~%.2f" % (cv[0], cv[1]) if e["vr"] <= cv[1] else
                  "%.2f~%.2f" % (cv[1], cv[2]) if e["vr"] <= cv[2] else ">%.2f" % cv[2])
    # 前序阶段持续（跌了多久）
    cp = qcuts([e["prev_dwell"] for e in s1ev if e["r_12月"] is not None])
    scans["前阶段持续日"] = bucket_report(events, 1, "prev_dwell",
        lambda e: "≤%d" % cp[0] if e["prev_dwell"] <= cp[0] else
                  "%d~%d" % (cp[0], cp[1]) if e["prev_dwell"] <= cp[1] else
                  "%d~%d" % (cp[1], cp[2]) if e["prev_dwell"] <= cp[2] else ">%d" % cp[2])
    # S1已持续（筑底多久）
    cc = qcuts([e["cur_dwell"] for e in s1ev if e["r_12月"] is not None])
    scans["S1已持续日"] = bucket_report(events, 1, "cur_dwell",
        lambda e: "≤%d" % cc[0] if e["cur_dwell"] <= cc[0] else
                  "%d~%d" % (cc[0], cc[1]) if e["cur_dwell"] <= cc[1] else
                  "%d~%d" % (cc[1], cc[2]) if e["cur_dwell"] <= cc[2] else ">%d" % cc[2])
    # 距S1段内低点
    co = qcuts([e["off_low"] for e in s1ev if e["r_12月"] is not None])
    scans["距段内低点%"] = bucket_report(events, 1, "off_low",
        lambda e: "≤%.1f" % co[0] if e["off_low"] <= co[0] else
                  "%.1f~%.1f" % (co[0], co[1]) if e["off_low"] <= co[1] else
                  "%.1f~%.1f" % (co[1], co[2]) if e["off_low"] <= co[2] else ">%.1f" % co[2])

    for name, buckets in scans.items():
        log(f"  [{name}] " + " | ".join(f"{b['label']}:{b['avg']:+.1f}%(n={b['n']})" for b in buckets))
    report["scans"] = scans

    # ---- 3. 组合条件筛选：在S1中找最优子集 ----
    log("=== S1 组合条件筛选（目标：超过 S2 基准）===")
    s2base = overall["S2进入"]["12月"]
    log(f"  S2基准: {s2base['avg']:+.2f}% 胜率{s2base['win']}% n={s2base['n']}")
    combos = {
        "纯S1": lambda e: e["sub"] == "S1",
        "纯S1+从S4来": lambda e: e["sub"] == "S1" and e["prev"] == 4,
        "纯S1+缩量(量比<0.8)": lambda e: e["sub"] == "S1" and e["vr"] < 0.8,
        "纯S1+接近年线(dev250>-7)": lambda e: e["sub"] == "S1" and e["dev250"] > -7,
        "纯S1+20日转正": lambda e: e["sub"] == "S1" and e["chg20"] > 0,
        "纯S1+筑底>20日": lambda e: e["sub"] == "S1" and e["cur_dwell"] > 20,
        "S1末+20日转正": lambda e: e["sub"] == "S1末" and e["chg20"] > 0,
        "S1末临界": lambda e: e["sub"] == "S1末临界",
        "从S4来+缩量": lambda e: e["prev"] == 4 and e["vr"] < 0.8,
        "从S4来+筑底>20日": lambda e: e["prev"] == 4 and e["cur_dwell"] > 20,
        "年线上行+接近年线": lambda e: e["slope"] > 0.3 and e["dev250"] > -7,
        "纯S1+从S4来+缩量": lambda e: e["sub"] == "S1" and e["prev"] == 4 and e["vr"] < 0.8,
        "纯S1+从S4来+筑底>20": lambda e: e["sub"] == "S1" and e["prev"] == 4 and e["cur_dwell"] > 20,
    }
    combo_res = {}
    for name, fn in combos.items():
        sub = [e for e in s1ev if e["r_12月"] is not None and fn(e)]
        s = stat([e["r_12月"] for e in sub])
        s["beat_s2"] = s["n"] >= 100 and s["avg"] > s2base["avg"]
        # 逐年
        byy = defaultdict(list)
        for e in sub:
            byy[e["year"]].append(e["r_12月"])
        s["by_year"] = {y: round(sum(v) / len(v), 1) for y, v in sorted(byy.items())}
        combo_res[name] = s
        log(f"  {name}: {s['avg']:+.2f}% 胜{s['win']}% n={s['n']} {'★跑赢S2' if s['beat_s2'] else ''}")
    report["combos"] = combo_res

    # ---- 4. 逐年稳健性（12个月持有，S1整体 vs S2整体 vs 最优子集）----
    log("=== 逐年稳健性（12个月）===")
    byyear = {}
    for target, tname in [(1, "S1"), (2, "S2")]:
        g = defaultdict(list)
        for e in events:
            if e["target"] == target and e["r_12月"] is not None:
                g[e["year"]].append(e["r_12月"])
        byyear[tname] = {y: stat(v) for y, v in sorted(g.items())}
        log(f"  {tname}: " + " | ".join(f"{y} {byyear[tname][y]['avg']:+.1f}%" for y in byyear[tname]))
    report["by_year"] = byyear

    # ---- 5. 事件明细（供复盘，截断）----
    report["events"] = events[:5000]

    os.makedirs(os.path.dirname(REPORT_PATH), exist_ok=True)
    tmp = REPORT_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    os.replace(tmp, REPORT_PATH)
    log(f"验证报告已写入 {REPORT_PATH}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=None)
    a = ap.parse_args()
    main(a.limit)
