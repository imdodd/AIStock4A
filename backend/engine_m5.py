"""首板低吸 · 盘中 5 分钟承接判定引擎。

口径来自 .tmp/ 下三份回测（近 1 年 221 笔有效 5min 样本）：
  · em_mins_probe.py        早盘价格特征 IC
  · timing_analysis.py      决策时点对比（定在 10:00）
  · vol_ratio_analysis.py   量价配合四象限

判定规则（都用 T+1 09:30~10:00 的 5min K 线，无前视）：
  early_ret  早盘 30min 涨幅 = (10:00 价 / 开盘价 - 1) * 100
  early_drop 早盘最深回撤（正数，越大越深）= (开盘 - 区间最低) / 开盘 * 100
  up_dn      买盘量比 = 阳线成交量之和 / 阴线成交量之和（截尾 20）
  open_gap   开盘相对昨收 = (开盘 / 昨收 - 1) * 100
  pos_pc     10:00 相对昨收 = (10:00 价 / 昨收 - 1) * 100

  可挂单   +0.81 ≤ early_ret ≤ +3.40  且 early_drop ≤ 2.4  且 up_dn ≥ 1.5
  放弃     early_ret < -1.95   或  early_drop > 4.4   或  (early_ret < 0 且 up_dn < 1.5)
  追高别碰 early_ret > +3.45   或  up_dn > 9.6
  其余     观察（不满足任一硬条件，给理由让用户自己定）

  高开回补豁免（2026-11-29 加，回测 221 笔 5min 样本）：
    高开 ≥ +2% 的票，回落到平盘附近时 early_ret 会被记成 -4%，但那只是补缺口。
    同批样本里，early_ret < -1.95% 但 10:00 仍守在昨收 -1% 以内的 13 笔：
    T+3 平均 +1.25%、胜率 54%；破昨收 1% 以上的 41 笔：-7.22%、胜率 12%。
    所以满足 open_gap ≥ 2 且 pos_pc ≥ -1 时，放弃降级为观察，不喊杀跌。

  深V反弹（原「诱多」，措辞已改）：前 30min 跌、之后又反弹，且 up_dn < 1.5。
    实证：这类 14 笔 T+3 平均 -1.25%，反而好于没反弹的 -6.56%——「诱多」缺乏依据，
    且 after_ret 用的是收盘后的数据，只能作复盘提示，不能当买卖结论。
  收盘风控：当日收盘涨幅 ≤0 → 次日开盘走（前端展示提示，不在本引擎判定）。

数据源：腾讯 ifzq mkline m5 优先（公开接口、近 10 个交易日），东财 push2his kline klt=5 兜底。
失败时返回空 bars 而非抛错；东财熔断时仍能靠腾讯完成当日与近 10 日判定。
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime

from data_paths import DATA_DIR
from datasource import nethttp, tushare

KLINE_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
TENCENT_M5_URL = "https://ifzq.gtimg.cn/appstock/app/kline/mkline"
UA = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"),
    "Referer": "https://quote.eastmoney.com/",
}

# 内存缓存：当日 30 秒，历史日 10 分钟（进程内即可，不落盘——当日数据会变）
# schema 版本变更时整体失效，避免代码升级后命中旧结构缓存（如 prev_close 缺失）
_CACHE_SCHEMA = 3   # v3：腾讯优先双源；旧空结果不再复用
_CACHE: dict[str, tuple[float, dict]] = {}
_CACHE_TTL_LIVE = 30.0
_CACHE_TTL_HIST = 600.0

# 判定阈值（回测定标，勿随手改）
RET_LO, RET_HI = 0.81, 3.40
RET_ABANDON = -1.95
RET_CHASE = 3.45
DROP_OK = 2.4
DROP_ABANDON = 4.4
UPDN_OK = 1.5
UPDN_CHASE = 9.6


def secid(code: str) -> str:
    """腾讯风格代码 → 东财 secid（sh→1.，其余→0.）。"""
    c = str(code).lower()
    return ("1." if c.startswith("sh") else "0.") + c[2:]


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _tencent_time(ts: str) -> str:
    """腾讯 'YYYYMMDDHHMM' → 引擎统一用的 'HH:MM'。"""
    s = str(ts or "").strip()
    return f"{s[8:10]}:{s[10:12]}" if len(s) >= 12 else s[-5:]


def _tencent_m5(code: str, day: str, timeout: int) -> tuple[list[dict], float | None]:
    """腾讯分钟线：拉最近约 10 个交易日，本地按日期过滤。

    端点不支持 beg/end（带日期会返回 0 根），所以一次拉回再筛。
    返回 (bars, prev_close)；任一环节异常都抛给 fetch_bars 走东财兜底。
    """
    cc = str(code or "").strip().lower()
    d8 = day.replace("-", "")
    url = f"{TENCENT_M5_URL}?param={cc},m5,,,1000"
    d = nethttp.http_json(url, timeout=timeout, retry=0, headers=UA)
    if int(d.get("code") or 0) != 0:
        raise RuntimeError(f"腾讯返回 code={d.get('code')} msg={d.get('msg') or ''}")
    node = ((d.get("data") or {}).get(cc)) or {}
    rows = node.get("m5") or []
    if not rows:
        raise RuntimeError("腾讯 m5 为空")

    all_days = sorted({str(r[0])[:8] for r in rows if len(r) >= 6})
    bars = []
    for r in rows:
        if len(r) < 6:
            continue
        ts = str(r[0] or "")
        if not ts.startswith(d8):
            continue
        op, cl, hi, lo, vol = _f(r[1]), _f(r[2]), _f(r[3]), _f(r[4]), _f(r[5])
        if None in (op, cl, hi, lo):
            continue
        # 腾讯第 8 列是换手率×100，不是成交额；当前引擎不用 a，置空避免冒充金额
        bars.append({"time": _tencent_time(ts), "o": op, "c": cl,
                     "h": hi, "l": lo, "v": vol or 0.0, "a": None})
    if not bars:
        rng = f"{all_days[0]}~{all_days[-1]}" if all_days else "无覆盖"
        raise RuntimeError(f"腾讯 m5 无 {day} 数据（覆盖 {rng}）")
    bars.sort(key=lambda b: b["time"])

    # prec 只对「最新交易日」有效；历史日要用前一交易日 15:00 收盘价当昨收
    prev_close = None
    prev_days = [x for x in all_days if x < d8]
    if prev_days:
        last_rows = [r for r in rows if len(r) >= 6 and str(r[0])[:8] == prev_days[-1]]
        last_rows.sort(key=lambda r: str(r[0]))
        prev_close = _f(last_rows[-1][2])
    elif all_days and d8 == all_days[-1]:
        qt = ((node.get("qt") or {}).get(cc)) or []
        prev_close = _f(node.get("prec")) or (_f(qt[4]) if len(qt) > 4 else None)
    return bars, prev_close


def fetch_bars(code: str, date: str | None = None, timeout: int = 8) -> dict:
    """取当日（或指定日）5min K 线：腾讯优先，东财兜底。

    返回 {code, date, bars:[{time,o,c,h,l,v,a}], prev_close, source, error}
    bars 按时间升序；失败时 bars 为空并带 error，不抛异常。
    """
    code = str(code or "").strip().lower()
    day = (date or datetime.now().strftime("%Y-%m-%d")).strip()
    d8 = day.replace("-", "")
    key = f"v{_CACHE_SCHEMA}:{code}:{d8}"
    now = time.time()
    hit = _CACHE.get(key)
    ttl = _CACHE_TTL_HIST if day < datetime.now().strftime("%Y-%m-%d") else _CACHE_TTL_LIVE
    if hit and now - hit[0] < ttl:
        return hit[1]

    out = {"code": code, "date": day, "bars": [], "prev_close": None,
           "source": "tencent-m5", "error": None}

    # ---- 主源：腾讯（东财 kline 熔断时仍能出数）----
    try:
        bars, prev_close = _tencent_m5(code, day, timeout)
        out.update(bars=bars, prev_close=prev_close, source="tencent-m5", error=None)
        _CACHE[key] = (time.time(), out)
        return out
    except Exception as e:
        tx_err = f"{type(e).__name__}: {e}"

    # ---- 兜底：东财（支持任意历史日，字段含成交额）----
    try:
        q = (f"?secid={secid(code)}&klt=5&fqt=0&beg={d8}&end={d8}&lmt=60"
             f"&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57,f58")
        raw = nethttp.http_text(KLINE_URL + q, timeout=timeout, retry=0, headers=UA)
        d = json.loads(raw)
        data = d.get("data") or {}
        bars = []
        for line in (data.get("klines") or []):
            p = line.split(",")
            if len(p) < 7:
                continue
            bars.append({
                "time": p[0][-5:],           # 'HH:MM'
                "o": _f(p[1]), "c": _f(p[2]), "h": _f(p[3]), "l": _f(p[4]),
                "v": _f(p[5]) or 0.0, "a": _f(p[6]) or 0.0,
            })
        out.update(bars=bars, prev_close=_f(data.get("preKPrice")),
                   source="eastmoney", error=None)
        if not bars:
            out["error"] = (f"腾讯不可用（{tx_err}）；"
                            f"东财当日无 5min 数据（停牌 / 非交易日 / 未更新）")
    except Exception as e:
        out.update(source="eastmoney",
                   error=f"腾讯不可用（{tx_err}）；东财 {type(e).__name__}: {e}")

    # ---- 第三级：tushare stk_mins（腾讯/东财都拿不到时的统一兜底）----
    if not out.get("bars"):
        try:
            tbars, tprev = tushare.m5_bars(code, day)
            if tbars:
                out.update(bars=tbars, prev_close=tprev,
                           source="tushare-stk_mins", error=None)
        except Exception as e:  # noqa: BLE001
            out["error"] = (out.get("error") or "") + f"；tushare {type(e).__name__}: {e}"

    _CACHE[key] = (time.time(), out)
    return out


def judge(bars: list[dict], prev_close: float | None = None, as_of: str | None = None) -> dict:
    """对 5min bars 做承接判定。

    as_of: 'HH:MM' 决策时点，默认 '10:00'。只用到 ≤as_of 的 bar，无未来数据。
    返回 {signal, label, color, metrics:{...}, reasons:[...], bars_used, as_of}
    signal ∈ buy | abandon | chase | watch
    """
    if not bars:
        return {"signal": "watch", "label": "数据不足", "color": "gray",
                "metrics": {}, "reasons": ["无 5min K 线，无法判定"],
                "bars_used": 0, "as_of": as_of or "10:00"}

    as_of = as_of or "10:00"
    valid = [b for b in bars if all(b.get(k) is not None for k in ("o", "c", "h", "l"))]
    early = [b for b in valid if b["time"] <= as_of]
    if not early:
        return {"signal": "watch", "label": "数据不足", "color": "gray",
                "metrics": {}, "reasons": [f"{as_of} 前尚无 5min K 线"],
                "bars_used": 0, "as_of": as_of}
    # 09:35 只有 1 根，回撤/量比统计上不稳；此时只允许最硬的一条排除
    # （早盘跌超阈值），其余一律观察，避免用一根 K 线判生死。
    thin = len(early) < 5

    op = early[0]["o"]
    if not op or op <= 0:
        return {"signal": "watch", "label": "数据不足", "color": "gray",
                "metrics": {}, "reasons": ["开盘价异常"],
                "bars_used": len(early), "as_of": as_of}

    last = early[-1]["c"]
    early_ret = (last / op - 1) * 100
    lo = min(b["l"] for b in early)
    early_drop = max(0.0, (op - lo) / op * 100)
    # 两个「相对昨收」的位置：判断是真走弱，还是高开回补缺口
    gap_pct = (op / prev_close - 1) * 100 if prev_close else None
    pos_pc = (last / prev_close - 1) * 100 if prev_close else None
    low_pc = (lo / prev_close - 1) * 100 if prev_close else None

    up_vol = sum(b["v"] for b in early if b["c"] > b["o"])
    dn_vol = sum(b["v"] for b in early if b["c"] < b["o"])
    updn = min(up_vol / dn_vol, 20.0) if dn_vol > 0 else (20.0 if up_vol > 0 else 1.0)

    # 10:30 之后的反弹（诱多检测）
    late = [b for b in valid if b["time"] > as_of]
    after_ret = (late[-1]["c"] / last - 1) * 100 if late else None

    m = {
        "open": round(op, 3),
        "last": round(last, 3),
        "early_ret": round(early_ret, 2),
        "early_drop": round(early_drop, 2),
        "up_dn": round(updn, 2),
        "up_vol": round(up_vol),
        "dn_vol": round(dn_vol),
        "after_ret": round(after_ret, 2) if after_ret is not None else None,
        # 相对昨收的两个位置：高开多少、10:00 站在哪
        "open_gap": round(gap_pct, 2) if gap_pct is not None else None,
        "pos_pc": round(pos_pc, 2) if pos_pc is not None else None,
        "low_pc": round(low_pc, 2) if low_pc is not None else None,
        # 挂单价 = 涨停日收盘价 ×1.03 = T+1 前收盘价 ×1.03（回测口径）
        "hang_price": round(prev_close * 1.03, 3) if prev_close else None,
    }

    reasons: list[str] = []
    signal, label, color = "watch", "观察", "gray"

    if thin and not (early_ret < RET_ABANDON):
        # 只有 1~4 根 K：不作买卖结论，只给预警。
        # 量比在只有 1 根时没有意义（分母为 0 会被兜成 20），置空让前端显示 ——
        mt = dict(m)
        mt["up_dn"] = None
        reasons.append(f"{as_of} 前仅 {len(early)} 根 5min K，指标不稳，"
                       f"首段涨幅 {early_ret:+.2f}%。等 10:00 看满 30 分钟再定。")
        return {"signal": "watch", "label": f"预警 · 仅 {len(early)} 根", "color": "gray",
                "metrics": mt, "reasons": reasons, "bars_used": len(early),
                "as_of": as_of, "trap": False}

    # 硬排除优先
    by_ret = False          # 只有「早盘涨幅」这条触发的放弃，才允许高开回补豁免
    if early_ret < RET_ABANDON:
        signal, label, color = "abandon", "放弃 · 早盘杀跌", "red"
        by_ret = True
        reasons.append(f"早盘 {early_ret:+.2f}% < {RET_ABANDON}%，历史同档三天后平均亏 5.15%")
    elif early_drop > DROP_ABANDON:
        signal, label, color = "abandon", "放弃 · 回撤过深", "red"
        reasons.append(f"回撤 {early_drop:.2f}% > {DROP_ABANDON}%，接盘形态")
    elif early_ret < 0 and updn < UPDN_OK:
        signal, label, color = "abandon", "放弃 · 跌且无量", "red"
        reasons.append(f"早盘 {early_ret:+.2f}% 且买盘量比 {updn:.2f}<{UPDN_OK}，78 笔同形态平均亏 5.15%")
    elif early_ret > RET_CHASE:
        signal, label, color = "chase", "追高别碰", "amber"
        reasons.append(f"早盘 {early_ret:+.2f}% > {RET_CHASE}%，冲太猛，+3% 挂单价买不进")
    elif updn > UPDN_CHASE:
        signal, label, color = "chase", "追高别碰", "amber"
        reasons.append(f"买盘量比 {updn:.2f}>{UPDN_CHASE}，异常放量非正常承接")
    elif RET_LO <= early_ret <= RET_HI and early_drop <= DROP_OK and updn >= UPDN_OK:
        signal, label, color = "buy", "可挂单", "green"
        reasons.append(f"早盘 {early_ret:+.2f}% 温和上涨 · 回撤 {early_drop:.2f}% 浅 · 买盘量比 {updn:.2f} 够")
    else:
        # 观察档说清楚差在哪
        miss = []
        if not (RET_LO <= early_ret <= RET_HI):
            miss.append(f"涨幅 {early_ret:+.2f}% 不在 +{RET_LO}~+{RET_HI}% 区间")
        if early_drop > DROP_OK:
            miss.append(f"回撤 {early_drop:.2f}% 深于 {DROP_OK}%")
        if updn < UPDN_OK:
            miss.append(f"买盘量比 {updn:.2f}<{UPDN_OK}")
        reasons.append("；".join(miss) or "未满足全部硬条件")

    # 高开回补豁免：高开 ≥2% 的票跌回昨收附近，early_ret 是负数但并非走弱。
    # 回测 221 笔 5min 样本：early_ret < -1.95 且 pos_pc ≥ -1 的 13 笔 T+3 +1.25%/胜率 54%，
    # 破昨收 1% 以上的 41 笔 -7.22%/胜率 12%——同一档里这两个群体差 8.5 个百分点，不能混判。
    gap_exempt = False
    if (by_ret and gap_pct is not None and pos_pc is not None
            and gap_pct >= 2.0 and pos_pc >= -1.0):
        gap_exempt = True
        signal, label, color = "watch", "观察 · 高开回补", "gray"
        reasons = [
            f"开盘高开 {gap_pct:+.2f}%，10:00 回到 {pos_pc:+.2f}%（相对昨收）——"
            f"相对开盘 {early_ret:+.2f}% 是补缺口，不是单边走弱",
            f"早盘最低 {low_pc:+.2f}%（昨收口径）· 同形态 13 笔 T+3 平均 +1.25%、胜率 54%",
        ]
        if updn < UPDN_OK:
            ratio = (1 / updn) if updn > 0 else 0
            reasons.append(f"但买盘量比 {updn:.2f} 偏弱（阴线量是阳线的 {ratio:.1f} 倍），"
                           f"只算观察不算买点；真要挂就小仓位，跌破昨收 1% 无条件走")

    # 深V反弹（原「诱多」）：前 30min 跌、之后又反弹。
    # 实证上这类反而比没反弹的好（14 笔 -1.25% vs 40 笔 -6.56%），所以不再叫「诱多」，
    # 而且 after_ret 取自收盘后的数据，只能当复盘提示，不能当买卖结论。
    trap = (early_ret < 0 and after_ret is not None and after_ret > 1.0
            and updn < UPDN_OK and not gap_exempt)
    if trap:
        label += " · 深V反弹"
        color = "amber" if color == "gray" else color
        reasons.append(f"10:00 之后又反弹 {after_ret:+.2f}%（事后数据）：同类 14 笔 T+3 平均 -1.25%，"
                       f"好于没反弹的 -6.56%，但仍不构成买点")

    return {"signal": signal, "label": label, "color": color,
            "metrics": m, "reasons": reasons,
            "bars_used": len(early), "as_of": as_of, "trap": trap,
            "gap_exempt": gap_exempt}


def close_risk(day_bars: list[dict], prev_close: float | None = None) -> dict:
    """收盘风控：当日相对前收盘涨幅 ≤0 → 提示次日开盘走。

    口径与回测 fb_exit_strategy.py 的 pct1 一致（相对前收盘，不是相对开盘）。
    """
    if not day_bars:
        return {"trigger": False, "text": "无当日数据"}
    valid = [b for b in day_bars if b.get("c") is not None]
    if not valid or not prev_close:
        return {"trigger": False, "text": "无有效 K 线或前收盘价"}
    close = valid[-1]["c"]
    chg = (close / prev_close - 1) * 100
    if chg <= 0:
        return {"trigger": True, "chg": round(chg, 2),
                "text": f"当日收盘 {chg:+.2f}% ≤0，按回测规则次日开盘走（5% 分位亏损从 −13.8% 收窄到 −10.9%）"}
    return {"trigger": False, "chg": round(chg, 2),
            "text": f"当日收盘 {chg:+.2f}% >0，可持有到 T+3"}


def analyze(code: str, date: str | None = None, as_of: str | None = None) -> dict:
    """一步到位：取数 + 判定 + 收盘风控。供 API 直接调用。"""
    d = fetch_bars(code, date)
    j = judge(d["bars"], d["prev_close"], as_of)
    j["code"] = code
    j["date"] = d["date"]
    j["source"] = d["source"]
    j["error"] = d["error"]
    j["prev_close"] = d["prev_close"]
    j["risk"] = (close_risk(d["bars"], d["prev_close"]) if as_of in (None, "15:00")
                 else {"trigger": False, "pending": True,
                       "text": "收盘风控在 15:00 时点算：当日相对前收盘涨幅 ≤0 → 次日开盘走"})
    # 前端画图要的完整 bars
    j["bars"] = d["bars"]
    return j
