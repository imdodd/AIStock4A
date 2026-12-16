#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""A档买点后「1周内回踩均线买入」策略回测（全A股 × 近5年）。

问题：出现A档买点后，不追高，等 5/10/20 日线回踩再买，按现行止盈止损，
      与原始「买点当日买入」对比，结果如何？

口径（2026-12-16 与用户确认）：
  · 股票池：全A股（沪深北，约 5582 只）
  · 回测窗口：近5年 2021-12-16 ~ 2026-12-15；数据从 2020-06 起，留 250 日均线预热
  · 买点：完整复刻 engines/stage.py 判定树 + engines/pivot.py scan，A档=质量分≥80
          （close>前60日高 且 量≥1.3×MA50 且 阶段∈S2家族 且 首次触发）
  · 入场：买点日 T 之后 5 个交易日内，收盘价 ≤ MA(N) 的首日，以当日 MA(N) 价买入
          N ∈ {5, 10, 20}；窗口内未回踩则该信号放弃
  · 成交：按均线价成交（理想化，无费用，与 autotrade 模拟记账一致）
  · 平仓：两套止盈止损分别模拟
        A) autotrade.py：成本止损8% / 峰值回撤8%(峰值需>8%才启动) / 时间止损10自然日且收益<3%
        B) stops.py：成本底线8% / 滚动止盈(持仓期最高收盘×0.92) / 平台破位(买入前60日最低收盘)
           注：stops 原用「买点突破前高」作枢轴，但回踩买入价必然低于该前高、会当日误触发，
               故改用「买入前60日最低收盘」作为关键破位线（见报告口径说明）
  · 同一时刻只持有一笔：持仓期间的后续买点信号跳过（复刻 autotrade「已持有跳过」）
  · 数据未触发止损的持仓，按最后一根K线收盘价强制平仓（标记「持有到期」）

用法：
  python tools/backtest_pullback.py fetch       # 拉取并缓存全市场前复权数据（约18分钟，可断点续传）
  python tools/backtest_pullback.py run         # 运行回测，产出 data/reports/backtest_pullback.json
  python tools/backtest_pullback.py run --limit 300   # 调试：只跑前300只
"""
from __future__ import annotations

import argparse
import gzip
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

from datasource import tushare  # noqa: E402

# ---- 路径 ----
CACHE_DIR = os.path.join(BACKEND, "data", "cache", "backtest")
RAW_PATH = os.path.join(CACHE_DIR, "bars.json.gz")
IDX_PATH = os.path.join(CACHE_DIR, "bench.json.gz")
PROGRESS_PATH = os.path.join(CACHE_DIR, "fetch_progress.json")
REPORT_PATH = os.path.join(BACKEND, "data", "reports", "backtest_pullback.json")

# ---- 窗口 ----
FETCH_START = "20200601"
FETCH_END = "20261215"
BT_START = "2021-12-16"       # 近5年回测窗口起
BT_END = "2026-12-15"
BENCH_TS = "000300.SH"
BENCH_CODE = "sh000300"

# ---- 策略常量（对齐 autotrade_config 默认 + stops.py）----
COST_DD = 0.08                # 成本止损 8%
TRAIL_DD = 0.08               # 滚动回撤 8%
PEAK_TRAIL_MIN_GAIN = 8.0     # 峰值回撤止盈启动门槛（百分点）
TIME_STOP_DAYS = 10           # 时间止损：持有自然日
TIME_STOP_MIN_GAIN = 3.0      # 时间止损收益门槛
ENTRY_WINDOWS = (5, 10, 20)   # 三种回踩均线
HOLD_LOOKBACK = 60            # 平台破位线 = 买入前60日最低收盘
PRICE_MODE = "ma"             # 成交价口径：ma=均线价 / close=收盘价（由命令行设置）


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def ts2code(ts: str) -> str:
    return tushare.ts_to_code(ts)


# ================================================================ 数据拉取
SAVE_EVERY = 100000  # 段落中途不落盘（全量重写大字典很贵）；每段结束统一保存一次


def _save_raw(store: dict) -> None:
    tmp = RAW_PATH + ".tmp"
    # compresslevel=1：压缩更快，牺牲少量体积，避免大字典全量压缩拖慢拉取
    with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=1) as f:
        json.dump(store, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, RAW_PATH)


def _infer_done(store: dict) -> set[str]:
    """从缓存实际数据反推已完成交易日，避免进度文件与数据不同步导致漏拉/重复。"""
    done: set[str] = set()
    for rows in store.values():
        for r in rows:
            done.add(r[0].replace("-", ""))
    return done


def _fetch_one_day(d: str) -> list:
    """拉单个交易日全市场行情 + 复权因子，返回该日各股票 K 线行。"""
    rows = tushare.call("daily", {"trade_date": d})
    adjs = {str(r["ts_code"]): float(r.get("adj_factor") or 1)
            for r in tushare.call("adj_factor", {"trade_date": d})}
    out = []
    for r in rows:
        ts = str(r.get("ts_code") or "")
        o, h, l, c, v = (r.get("open"), r.get("high"), r.get("low"),
                         r.get("close"), r.get("vol"))
        if None in (o, h, l, c, v):
            continue
        out.append((
            ts2code(ts),
            [f"{d[:4]}-{d[4:6]}-{d[6:]}", float(o), float(h), float(l),
             float(c), float(v), adjs.get(ts, 1.0), ts]))
    return out


def fetch(max_days: int | None = None) -> None:
    os.makedirs(CACHE_DIR, exist_ok=True)
    days = tushare.call("trade_cal", {
        "start_date": FETCH_START, "end_date": FETCH_END, "is_open": "1"})
    days = sorted({str(r["cal_date"]) for r in days if r.get("is_open") == 1})
    log(f"交易日 {len(days)} 个：{days[0]} ~ {days[-1]}")

    # 载缓存
    store: dict[str, list] = {}
    if os.path.exists(RAW_PATH):
        try:
            with gzip.open(RAW_PATH, "rt", encoding="utf-8") as f:
                store = json.load(f)
            log(f"断点缓存：已有 {len(store)} 只")
        except Exception as e:
            log(f"缓存读取失败，重新开始：{type(e).__name__}: {e}")

    done = _infer_done(store)
    if done:
        log(f"从缓存推断已完成 {len(done)}/{len(days)} 交易日")
    todo = [d for d in days if d not in done]
    if max_days:
        todo = todo[:max_days]
        log(f"本次限拉 {len(todo)} 个交易日（--max-days {max_days}）")
    if not todo:
        log("无新增交易日")
    else:
        t0 = time.time()
        unsaved = 0
        from concurrent.futures import ThreadPoolExecutor, as_completed
        # 并发拉取，控制并发数避免 tushare 限流
        with ThreadPoolExecutor(max_workers=6) as ex:
            futs = {ex.submit(_fetch_one_day, d): d for d in todo}
            for fut in as_completed(futs):
                d = futs[fut]
                try:
                    for code, row in fut.result():
                        store.setdefault(code, []).append(row)
                except Exception as e:
                    log(f"[warn] {d} 拉取失败：{type(e).__name__}: {str(e)[:80]}")
                    continue
                done.add(d)
                unsaved += 1
                if unsaved >= SAVE_EVERY:
                    _save_raw(store)
                    log(f"进度 {len(done)}/{len(days)} 交易日 · {len(store)} 只 · "
                        f"耗时 {int(time.time()-t0)}s")
                    unsaved = 0
        _save_raw(store)
        json.dump({"done": sorted(done)}, open(PROGRESS_PATH, "w", encoding="utf-8"))
        log(f"本段落盘：{len(done)}/{len(days)} 交易日 · {len(store)} 只 · "
            f"段耗时 {int(time.time()-t0)}s")

    # 指数基准（一次请求，很快）
    idx = tushare.call("index_daily", {"ts_code": BENCH_TS,
                                       "start_date": FETCH_START, "end_date": FETCH_END})
    bench = {f"{str(r['trade_date'])[:4]}-{str(r['trade_date'])[4:6]}-{str(r['trade_date'])[6:]}":
             float(r["close"]) for r in idx if r.get("trade_date") and r.get("close")}
    with gzip.open(IDX_PATH, "wt", encoding="utf-8") as f:
        json.dump(bench, f, ensure_ascii=False, separators=(",", ":"))
    remain = len(days) - len(_infer_done(store))
    log(f"段落完成：指数 {len(bench)} 点 · 剩余 {remain} 交易日")


def load_data():
    if not os.path.exists(RAW_PATH) or not os.path.exists(IDX_PATH):
        raise RuntimeError("缓存不存在，先运行 fetch")
    with gzip.open(RAW_PATH, "rt", encoding="utf-8") as f:
        store = json.load(f)
    with gzip.open(IDX_PATH, "rt", encoding="utf-8") as f:
        bench = json.load(f)
    # 前复权：以每只股票最后一根K线的 adj 为基准
    for code, rows in store.items():
        rows.sort(key=lambda r: r[0])
        if not rows:
            continue
        last_adj = rows[-1][6] or 1.0
        for r in rows:
            fac = (r[6] or 1.0) / last_adj
            r[1] *= fac; r[2] *= fac; r[3] *= fac; r[4] *= fac
    return store, bench


# ================================================================ 指标（O(n) 优化）
def _prefix(vals):
    ps = [0.0]
    for v in vals:
        ps.append(ps[-1] + v)
    return ps


def _sma(ps, w, i):
    """区间 [i-w+1, i] 均值，i 从 0 起；不足返回 None。"""
    if i + 1 < w:
        return None
    return (ps[i + 1] - ps[i + 1 - w]) / w


def _rolling_max(vals, w, inclusive=True, prev=False):
    """滑动窗口最大值。inclusive: 含 i；prev: 窗口为 [i-w, i-1]（用于前60日高）。"""
    out = [None] * len(vals)
    dq = deque()
    n = len(vals)
    for i in range(n):
        if prev:
            hi = i - 1
            lo = i - w
        else:
            hi = i
            lo = i - w + 1
        while dq and dq[0] < lo:
            dq.popleft()
        if hi >= 0 and hi < n:
            while dq and vals[dq[-1]] <= vals[hi]:
                dq.pop()
            dq.append(hi)
        if lo >= 0 and dq:
            out[i] = vals[dq[0]]
    return out


def _rolling_min_prev(vals, w):
    """窗口 [i-w, i-1] 最小值。"""
    out = [None] * len(vals)
    dq = deque()
    for i in range(len(vals)):
        hi, lo = i - 1, i - w
        while dq and dq[0] < lo:
            dq.popleft()
        if hi >= 0:
            while dq and vals[dq[-1]] >= vals[hi]:
                dq.pop()
            dq.append(hi)
        if lo >= 0 and dq:
            out[i] = vals[dq[0]]
    return out


def _atr_bars(rows, i, n=20):
    if i < n:
        return None
    s = 0.0
    for k in range(i - n + 1, i + 1):
        h, l, pc = rows[k][2], rows[k][3], rows[k - 1][4]
        s += max(h - l, abs(h - pc), abs(l - pc))
    return s / n


def _clamp(x, lo=0.0, hi=1.0):
    return max(lo, min(hi, x))


S2_SET = ("S2标准", "S2发展", "S2回调", "S2突破", "S2尝试")
SUB_TO_STAGE = {"S2标准": 2, "S2发展": 2, "S2回调": 2, "S2突破": 2, "S2尝试": 2,
                "S1末": 1, "S1末临界": 1, "S1": 1, "S3": 3, "S4": 4}
SLOPE_UP, SLOPE_FLAT = 0.3, -0.3
DIST52_NEAR, DEV_NEAR = -8.0, -7.0


def find_buy_signals(rows, bench):
    """复刻 stage.compute_series + pivot.scan，返回 A档买点列表。

    rows: [date,o,h,l,c,v,adj,ts]；bench: {date: close}
    返回 [{idx, date, price, pivot, atr, quality, grade, status}]
    """
    n = len(rows)
    if n < 280:
        return []
    dates = [r[0] for r in rows]
    closes = [r[4] for r in rows]
    vols = [r[5] for r in rows]
    ps_c = _prefix(closes)
    ps_v = _prefix(vols)
    ma30 = [_sma(ps_c, 30, i) for i in range(n)]
    ma60 = [_sma(ps_c, 60, i) for i in range(n)]
    ma120 = [_sma(ps_c, 120, i) for i in range(n)]
    ma250 = [_sma(ps_c, 250, i) for i in range(n)]
    vma50 = [_sma(ps_v, 50, i) for i in range(n)]
    ph = _rolling_max(closes, 60, prev=True)      # 前60日最高收盘（不含当日）
    hi52 = _rolling_max(closes, 250, inclusive=True)

    def sma_at(arr, w, i):
        if i + 1 < w:
            return None
        return arr[i]

    out = []
    prev_hit = False
    for i in range(274, n):  # ma250_prev 需 i-25>=249 → i>=274
        m30, m60, m120, m250 = ma30[i], ma60[i], ma120[i], ma250[i]
        if None in (m30, m60, m120, m250):
            continue
        m250_prev = ma250[i - 25]
        if m250_prev is None:
            continue
        p = closes[i]
        slope = (m250 / m250_prev - 1) * 100
        dev30, dev60, dev250 = (p / m30 - 1) * 100, (p / m60 - 1) * 100, (p / m250 - 1) * 100
        chg20 = (p / closes[i - 20] - 1) * 100
        chg60 = (p / closes[i - 60] - 1) * 100
        b0, b60 = bench.get(dates[i]), bench.get(dates[i - 60])
        rs60 = (chg60 - (b0 / b60 - 1) * 100) if (b0 and b60) else 0.0
        h52 = hi52[i] or p
        dist52 = (p / h52 - 1) * 100
        align = m30 > m60 > m120 > m250

        if p > m250:
            if slope > SLOPE_UP:
                sub = "S2标准" if (align and rs60 > 0) else (
                    "S2发展" if (p >= m30 and p >= m60) else "S2回调")
            elif slope >= SLOPE_FLAT:
                if dist52 >= DIST52_NEAR and dev30 > 0 and dev60 > 0:
                    sub = "S2突破"
                elif dev30 < 0 and dev60 < 0:
                    sub = "S3"
                else:
                    sub = "S1末临界"
            else:
                sub = "S2尝试" if (dev30 > 0 and dev60 > 0 and chg20 > 0) else "S3"
        else:
            if p > m120:
                sub = "S1末" if (dev250 > DEV_NEAR and chg20 > 0) else "S1"
            else:
                sub = "S4"

        hit = (ph[i] is not None and p > ph[i] and vma50[i] and
               vols[i] >= 1.3 * vma50[i])
        if hit and not prev_hit and sub in S2_SET:
            # ---- 质量分（对齐 pivot.score_quality）----
            r = rows[i]
            rng = max(r[2] - r[3], 1e-9)
            close_pos = _clamp((r[4] - r[3]) / rng) * 20
            ratio = vols[i] / vma50[i]
            vol_score = (0 if ratio <= 1 else
                         ((ratio - 1) / 0.3 * 10) if ratio <= 1.3 else
                         10 + _clamp((ratio - 1.3) / 0.7) * 10)
            seg = closes[max(0, i - 60):i]
            amp = (max(rows[k][2] for k in range(max(0, i - 60), i)) -
                   min(rows[k][3] for k in range(max(0, i - 60), i))) / (sum(seg) / len(seg))
            amp_score = _clamp((0.30 - amp) / 0.30) * 20
            flat_days = sum(1 for x in seg if abs(x / m60 - 1) <= 0.08)
            flat_score = (flat_days / len(seg)) * 20
            base_score = amp_score * 0.6 + flat_score * 0.4
            chg = (p / closes[i - 1] - 1) * 100
            heat = _clamp(chg / 5) * 10 + _clamp(rs60 / 15) * 10
            struct = (4 if m30 > m60 else 0) + (3 if m60 > m120 else 0) + \
                     (2 if p > m120 else 0) + (1 if slope > 0 else 0)
            atr = _atr_bars(rows, i, 20) or 0
            atr_ratio = atr / p
            risk = 5 * (1 - min(abs(dist52), 40) / 40) + 5 * (1 - min(atr_ratio, 0.08) / 0.08)
            quality = round(close_pos + vol_score + base_score + heat + struct + risk)
            grade = "A" if quality >= 80 else ("B" if quality >= 65 else
                                               ("C" if quality >= 50 else "D"))
            if grade == "A":
                status = "confirmed"
                for k in range(1, 4):
                    if i + k < n and closes[i + k] < ph[i]:
                        status = "false_break"
                        break
                out.append({"idx": i, "date": dates[i], "price": round(p, 2),
                            "pivot": round(ph[i], 2), "atr": round(atr, 3),
                            "quality": quality, "grade": grade, "status": status})
        prev_hit = hit
    return out


# ================================================================ 交易模拟
def _exit_autotrade(closes, dates, buy_i, cost):
    """复刻 autotrade.check_and_sell。返回 (exit_i, reason, sell_price)。"""
    peak = 0.0
    buy_date = datetime.strptime(dates[buy_i], "%Y-%m-%d").date()
    for i in range(buy_i, len(closes)):
        price = closes[i]
        rate = (price - cost) / cost * 100
        hit_cost = price <= cost * (1 - COST_DD)
        hit_peak = peak > PEAK_TRAIL_MIN_GAIN and rate <= peak - COST_DD * 100
        cur_date = datetime.strptime(dates[i], "%Y-%m-%d").date()
        age = (cur_date - buy_date).days
        hit_time = TIME_STOP_DAYS > 0 and age >= TIME_STOP_DAYS and rate < TIME_STOP_MIN_GAIN
        # 买入当日不判定（EOD 建仓当天不检查退出）
        if i > buy_i and (hit_cost or hit_peak or hit_time):
            reason = "成本止损" if hit_cost else ("峰值回撤" if hit_peak else "时间止损")
            return i, reason, price
        peak = max(peak, rate)
    return len(closes) - 1, "持有到期", closes[-1]


def _exit_stops(closes, dates, buy_i, cost, pivot_stop):
    """复刻 stops.compute_one。返回 (exit_i, reason, sell_price)。"""
    cost_stop = cost * (1 - COST_DD)
    peak = closes[buy_i]
    for i in range(buy_i, len(closes)):
        price = closes[i]
        peak = max(peak, price)
        trail_stop = peak * (1 - TRAIL_DD)
        cands = {"成本底线": cost_stop, "滚动止盈": trail_stop, "平台破位": pivot_stop}
        triggered = [k for k, v in cands.items() if price <= v]
        if i > buy_i and triggered:
            triggered.sort(key=lambda k: -cands[k])
            return i, triggered[0], price
    return len(closes) - 1, "持有到期", closes[-1]


def simulate(store, bench, strategy, limit=None, sig_cache=None):
    """strategy: 'auto' | 'stops'。返回全部交易列表。

    sig_cache: 预计算的 {code: signals}，避免 8 组回测重复扫全市场。
    """
    result = []
    codes = sorted(store)
    if limit:
        codes = codes[:limit]
    t0 = time.time()
    for ci, code in enumerate(codes):
        rows = store[code]
        if len(rows) < 280:
            continue
        dates = [r[0] for r in rows]
        closes = [r[4] for r in rows]
        sigs = sig_cache.get(code) if sig_cache is not None else find_buy_signals(rows, bench)
        held_until = -1
        for s in sigs:
            ti = s["idx"]
            if dates[ti] < BT_START or dates[ti] > BT_END:
                continue
            if ti <= held_until:
                continue  # 同一时刻只持一笔
            # 找 5 个交易日内首次收盘跌破 MA(N)
            for N in ENTRY_WINDOWS:
                buy_i = None
                buy_price = None
                for k in range(ti + 1, min(ti + 6, len(rows))):
                    if k < N - 1:
                        continue
                    ma = sum(closes[k - N + 1:k + 1]) / N
                    if closes[k] <= ma:
                        buy_i = k
                        # ma：按均线价成交（理想化）; close：按当日收盘价成交（真实可成交）
                        buy_price = ma if PRICE_MODE == "ma" else closes[k]
                        break
                if buy_i is None:
                    continue
                # 平台破位线：买入前60日最低收盘
                lo = max(0, buy_i - HOLD_LOOKBACK)
                pivot_stop = min(closes[lo:buy_i]) if buy_i > lo else min(closes[:buy_i + 1])
                if strategy == "auto":
                    ex_i, reason, sell = _exit_autotrade(closes, dates, buy_i, buy_price)
                else:
                    ex_i, reason, sell = _exit_stops(closes, dates, buy_i, buy_price, pivot_stop)
                ret = (sell - buy_price) / buy_price * 100
                hold_days = (datetime.strptime(dates[ex_i], "%Y-%m-%d") -
                             datetime.strptime(dates[buy_i], "%Y-%m-%d")).days
                result.append({
                    "code": code, "name": rows[0][7] if len(rows[0]) > 7 else "",
                    "sig_date": dates[ti], "quality": s["quality"],
                    "buy_date": dates[buy_i], "buy_price": round(buy_price, 3),
                    "ma": N, "sell_date": dates[ex_i], "sell_price": round(sell, 3),
                    "reason": reason, "ret": round(ret, 2), "hold_days": hold_days,
                    "status": s["status"],
                })
                held_until = ex_i
                break  # 一笔交易只选一个均线（先到先得：5日优先于10/20）
        if (ci + 1) % 500 == 0:
            log(f"  {strategy} {ci+1}/{len(codes)} 只 · 累计 {len(result)} 笔 · {int(time.time()-t0)}s")
    return result


def summarize(trades):
    if not trades:
        return {"n": 0}
    rets = [t["ret"] for t in trades]
    wins = [r for r in rets if r > 0]
    losses = [r for r in rets if r <= 0]
    n = len(rets)
    # 按买点日排序的资金曲线（等权单利，每笔1单位）
    ordered = sorted(trades, key=lambda t: t["buy_date"])
    equity, peak, max_dd = 0.0, 0.0, 0.0
    for t in ordered:
        equity += t["ret"] / 100.0
        peak = max(peak, equity)
        max_dd = min(max_dd, equity - peak)
    by_reason = {}
    for t in trades:
        by_reason[t["reason"]] = by_reason.get(t["reason"], 0) + 1
    by_year = {}
    for t in trades:
        y = t["buy_date"][:4]
        by_year.setdefault(y, []).append(t["ret"])
    return {
        "n": n,
        "win_rate": round(len(wins) / n * 100, 2),
        "avg_ret": round(sum(rets) / n, 3),
        "median_ret": round(sorted(rets)[n // 2], 3),
        "sum_ret": round(sum(rets), 2),
        "avg_win": round(sum(wins) / len(wins), 3) if wins else 0,
        "avg_loss": round(sum(losses) / len(losses), 3) if losses else 0,
        "profit_factor": round((sum(wins) / abs(sum(losses))), 3) if losses and sum(losses) else None,
        "max_win": round(max(rets), 2),
        "max_loss": round(min(rets), 2),
        "avg_hold_days": round(sum(t["hold_days"] for t in trades) / n, 1),
        "max_drawdown": round(max_dd * 100, 2),
        "equity_curve_end": round(equity * 100, 2),
        "by_reason": by_reason,
        "by_year": {y: {"n": len(v), "win_rate": round(sum(1 for r in v if r > 0) / len(v) * 100, 1),
                        "avg_ret": round(sum(v) / len(v), 2)} for y, v in sorted(by_year.items())},
    }


def run(limit=None):
    log("载入数据并复权...")
    store, bench = load_data()
    log(f"共 {len(store)} 只 · 指数 {len(bench)} 点")

    # 预计算买点信号一次，8 组回测共用（全市场扫描是最贵的一步）
    codes = sorted(store)
    if limit:
        codes = codes[:limit]
    log(f"预计算 A 档买点信号（{len(codes)} 只）...")
    sig_cache = {}
    sc_t0 = time.time()
    for ci, code in enumerate(codes):
        rows = store[code]
        if len(rows) >= 280:
            sig_cache[code] = find_buy_signals(rows, bench)
        if (ci + 1) % 1000 == 0:
            log(f"  信号 {ci+1}/{len(codes)} · {int(time.time()-sc_t0)}s")
    tot_sig = sum(len(v) for v in sig_cache.values())
    log(f"信号缓存完成：{tot_sig} 个 A 档买点 · {int(time.time()-sc_t0)}s")

    # 对照组：买点当日收盘价买入（追高，不等待回踩）
    log("模拟对照组：买点当日买入...")
    base_trades = {}
    for strategy in ("auto", "stops"):
        t = simulate_base(store, bench, strategy, limit, sig_cache=sig_cache)
        base_trades[strategy] = t
        log(f"  当日买入 {strategy}: {len(t)} 笔")

    grid = {}
    for entry in ENTRY_WINDOWS:
        for strategy in ("auto", "stops"):
            log(f"回踩MA{entry} × {strategy} ...")
            trades = simulate(store, bench, strategy, limit, only_ma=entry, sig_cache=sig_cache)
            grid[f"ma{entry}_{strategy}"] = {
                "summary": summarize(trades),
                "trades": trades[:400],  # 明细截断，避免报告过大
            }
            s = grid[f"ma{entry}_{strategy}"]["summary"]
            log(f"  → {s.get('n',0)} 笔 · 胜率 {s.get('win_rate','-')}% · "
                f"均值 {s.get('avg_ret','-')}%")

    report = {
        "meta": {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "window": f"{BT_START} ~ {BT_END}",
            "fetch_range": f"{FETCH_START} ~ {FETCH_END}",
            "universe": len(store),
            "entry_rule": f"买点后5交易日内收盘≤MA(N)，按{'MA(N)均线价' if PRICE_MODE=='ma' else '当日收盘价'}成交",
            "price_mode": PRICE_MODE,
            "cost": f"无手续费，{'理想化按均线价成交' if PRICE_MODE=='ma' else '按当日收盘价成交（真实可成交）'}",
            "stop_auto": f"成本{int(COST_DD*100)}% / 峰值回撤{int(COST_DD*100)}pp(峰值>{PEAK_TRAIL_MIN_GAIN:g}%) / 时间{TIME_STOP_DAYS}日<{TIME_STOP_MIN_GAIN:g}%",
            "stop_stops": f"成本底线{int(COST_DD*100)}% / 滚动止盈{int(TRAIL_DD*100)}% / 平台破位(买入前60日最低收盘)",
            "limit": limit,
        },
        "baseline": {k: {"summary": summarize(v), "trades": v[:200]}
                     for k, v in base_trades.items()},
        "grid": grid,
    }
    os.makedirs(os.path.dirname(REPORT_PATH), exist_ok=True)
    tmp = REPORT_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    os.replace(tmp, REPORT_PATH)
    log(f"报告已写入 {REPORT_PATH}")
    return report


def simulate_base(store, bench, strategy, limit=None, sig_cache=None):
    """对照组：买点当日收盘价买入，其余与 simulate 相同。"""
    result = []
    codes = sorted(store)
    if limit:
        codes = codes[:limit]
    for code in codes:
        rows = store[code]
        if len(rows) < 280:
            continue
        dates = [r[0] for r in rows]
        closes = [r[4] for r in rows]
        sigs = sig_cache.get(code) if sig_cache is not None else find_buy_signals(rows, bench)
        held_until = -1
        for s in sigs:
            ti = s["idx"]
            if dates[ti] < BT_START or dates[ti] > BT_END or ti <= held_until:
                continue
            buy_price = closes[ti]
            lo = max(0, ti - HOLD_LOOKBACK)
            pivot_stop = min(closes[lo:ti]) if ti > lo else closes[ti]
            if strategy == "auto":
                ex_i, reason, sell = _exit_autotrade(closes, dates, ti, buy_price)
            else:
                ex_i, reason, sell = _exit_stops(closes, dates, ti, buy_price, pivot_stop)
            ret = (sell - buy_price) / buy_price * 100
            hold_days = (datetime.strptime(dates[ex_i], "%Y-%m-%d") -
                         datetime.strptime(dates[ti], "%Y-%m-%d")).days
            result.append({"code": code, "sig_date": dates[ti], "buy_date": dates[ti],
                           "buy_price": round(buy_price, 3), "ma": 0,
                           "sell_date": dates[ex_i], "sell_price": round(sell, 3),
                           "reason": reason, "ret": round(ret, 2), "hold_days": hold_days,
                           "status": s["status"], "quality": s["quality"]})
            held_until = ex_i
    return result


# 给 simulate 加 only_ma 参数（包装）
_orig_simulate = simulate
def simulate(store, bench, strategy, limit=None, only_ma=None, sig_cache=None):
    global ENTRY_WINDOWS
    old = ENTRY_WINDOWS
    if only_ma is not None:
        ENTRY_WINDOWS = (only_ma,)
    try:
        return _orig_simulate(store, bench, strategy, limit, sig_cache=sig_cache)
    finally:
        ENTRY_WINDOWS = old


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["fetch", "run"])
    ap.add_argument("--limit", type=int, default=None, help="调试：只跑前N只")
    ap.add_argument("--max-days", type=int, default=None,
                    help="fetch：本次最多拉N个交易日（分段避免超时，可重复调用续传）")
    ap.add_argument("--price", choices=["ma", "close"], default="ma",
                    help="run：成交价口径 ma=均线价 / close=收盘价")
    a = ap.parse_args()
    if a.cmd == "fetch":
        fetch(a.max_days)
    else:
        globals()["PRICE_MODE"] = a.price
        globals()["REPORT_PATH"] = REPORT_PATH.replace(".json", f"_{a.price}.json")
        run(a.limit)
