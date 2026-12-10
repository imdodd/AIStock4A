"""自动交易公共逻辑：关注池 A 档买点 → 模拟建仓；持仓 → 触发式模拟清仓。

这里全是「记账」，不接任何券商下单接口。两处复用点抽出来避免重复：
  1. 收盘价解析（focus_pool 的 close/price；holdings 快照的 price）——数据源字段不一
  2. 清仓结转（pnl.record_realized + store.remove，db 档自动同步）
  3. 峰值收益率的持久化（独立 peaks.json，不动 holdings 表结构）

峰值口径：收益率 = (现价 − 成本) / 成本 × 100（百分点）。
  触发条件二：当前收益率 ≤ 历史峰值 − 阈值（百分点）。
  首次出现的持仓无历史峰值 → 用当天收益率建峰，本次不触发（避免刚开启就全清）。
"""
from __future__ import annotations

import json
import os
from datetime import datetime

from data_paths import DATA_DIR

import autotrade_config
import pnl
import store

DIR = os.path.join(DATA_DIR, "portfolio")
PEAKS_PATH = os.path.join(DIR, "autotrade_peaks.json")
LOG_PATH = os.path.join(DIR, "autotrade.log")
SNAP = os.path.join(DATA_DIR, "snapshot")


# ---------------------------------------------------------------- 工具
def _num(v):
    try:
        if v is None or isinstance(v, bool):
            return None
        x = float(v)
        return x if x == x and abs(x) != float("inf") else None
    except (TypeError, ValueError):
        return None


def _atomic_json(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def log(msg: str) -> None:
    line = f"{datetime.now().isoformat(timespec='seconds')} {msg}"
    try:
        os.makedirs(DIR, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)


def market_date() -> str:
    """以 market.json 的日期为准，避免周末/节假日用自然日建错分组。"""
    try:
        with open(os.path.join(SNAP, "market.json"), encoding="utf-8") as f:
            d = json.load(f).get("date")
        if d:
            return str(d)[:10]
    except Exception:
        pass
    return datetime.now().strftime("%Y-%m-%d")


def group_for(day: str) -> str:
    """12-10 买点：用 MM-DD，跨月不重名。"""
    return f"{day[5:7]}-{day[8:10]}买点"


# ---------------------------------------------------------------- 收盘价
def focus_close(item: dict) -> float | None:
    """关注池买点的收盘价：close 优先，price 兜底（个别票 price 回填为空）。"""
    for k in ("close", "price"):
        v = _num(item.get(k))
        if v and v > 0:
            return v
    return None


def snapshot_price_map() -> dict[str, float]:
    """data/snapshot/holdings.json 的现价表（EOD ② 刚产出的收盘快照）。"""
    p = os.path.join(SNAP, "holdings.json")
    if not os.path.exists(p):
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            rows = json.load(f)
    except Exception:
        return {}
    out = {}
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict):
            continue
        v = _num(r.get("price"))
        if v and v > 0 and r.get("code"):
            out[str(r["code"])] = v
    return out


# ---------------------------------------------------------------- 峰值
def load_peaks() -> dict[str, float]:
    if not os.path.exists(PEAKS_PATH):
        return {}
    try:
        with open(PEAKS_PATH, encoding="utf-8") as f:
            d = json.load(f)
        return {str(k): float(v) for k, v in d.items() if isinstance(d, dict)
                and _num(v) is not None}
    except Exception:
        return {}


def save_peaks(peaks: dict[str, float]) -> None:
    _atomic_json(PEAKS_PATH, peaks)


# ---------------------------------------------------------------- 建仓
def buy_a_grade(day: str | None = None, dry_run: bool = False) -> dict:
    """当天关注池 A 档买点 → 按收盘价整手建仓；已持有跳过。"""
    cfg = autotrade_config.load()
    day = day or market_date()
    group = group_for(day)
    fp = os.path.join(SNAP, "focus_pool.json")
    if not os.path.exists(fp):
        return {"ok": False, "reason": "缺少 focus_pool.json，先跑 EOD ⑦"}
    try:
        with open(fp, encoding="utf-8") as f:
            pool = json.load(f)
    except Exception as e:
        return {"ok": False, "reason": f"关注池读取失败：{type(e).__name__}"}

    picks = [x for x in (pool.get("items") or [])
             if isinstance(x, dict) and x.get("type") == "buy"
             and str(x.get("date") or "")[:10] == day
             and str(x.get("grade") or "").upper() == "A"]
    held = set(store.codes())
    amount = float(cfg["amount_per_stock"])
    made, skipped = [], []

    for it in picks:
        code = store.norm_code(str(it.get("code") or ""))
        price = focus_close(it)
        if not code or not price:
            skipped.append({"code": code, "reason": "代码或收盘价缺失"})
            continue
        if code in held:
            skipped.append({"code": code, "reason": "已持有，跳过"})
            continue
        qty = int(amount / price // 100) * 100       # A 股一手 100 股
        if qty < 100:
            skipped.append({"code": code, "reason": f"单价 {price} 买不到一手"})
            continue
        row = {"code": code, "name": it.get("name") or code,
               "close": price, "quantity": qty, "cost": price,
               "amount": round(qty * price, 2), "group": group}
        if dry_run:
            made.append({**row, "dry_run": True})
            continue
        store.add(code, name=row["name"], cost=price, quantity=float(qty), group=group)
        made.append(row)
        held.add(code)

    if not dry_run and made:
        # 峰值：新仓第一天收益率 0，先建峰，后续由 sell 阶段滚动更新
        peaks = load_peaks()
        for r in made:
            peaks[r["code"]] = 0.0
        save_peaks(peaks)
        log(f"[自动建仓] {day} 分组={group} 新建 {len(made)} 只，跳过 {len(skipped)} 只；"
            f"金额 {sum(r['amount'] for r in made):,.0f} 元")
    return {"ok": True, "date": day, "group": group, "enabled": bool(cfg["enabled"]),
            "made": made, "skipped": skipped}


# ---------------------------------------------------------------- 止损
def check_and_sell(day: str | None = None, dry_run: bool = False) -> dict:
    """全部持仓的止损检查：成本 −pct 或 峰值回撤 pct 个百分点。"""
    cfg = autotrade_config.load()
    day = day or market_date()
    thr = float(cfg["stop_loss_pct"])
    prices = snapshot_price_map()
    peaks = load_peaks()
    rows = store.load()
    sold, kept, no_price = [], [], []

    for r in rows:
        code = str(r.get("code") or "")
        price = prices.get(code)
        if price is None:
            no_price.append(code)
            continue
        cost = _num(r.get("cost"))
        qty = _num(r.get("quantity"))
        if not cost or cost <= 0 or not qty or qty <= 0:
            no_price.append(code)          # 没有成本/数量，算不出收益率，不动
            continue
        rate = (price - cost) / cost * 100.0
        prev_peak = peaks.get(code)
        hit_cost = price <= cost * (1 - thr / 100.0)
        hit_peak = prev_peak is not None and rate <= prev_peak - thr
        if hit_cost or hit_peak:
            item = {"code": code, "name": r.get("name") or code, "price": price,
                    "cost": cost, "quantity": qty, "rate": round(rate, 2),
                    "peak": prev_peak, "reason": "成本止损" if hit_cost else "峰值回撤"}
            if not dry_run:
                pnl.record_realized(code, item["name"], price, cost, qty,
                                    date=day, buy_date=str(r.get("added_at") or "")[:10],
                                    group=r.get("group"))
                store.remove(code)
                peaks.pop(code, None)
            sold.append(item)
        else:
            # 峰值只在未触发时滚动；首次出现用当天收益率建峰
            peaks[code] = max(prev_peak if prev_peak is not None else rate, rate)
            kept.append({"code": code, "rate": round(rate, 2), "peak": round(peaks[code], 2)})

    if not dry_run:
        save_peaks(peaks)
        if sold:
            log(f"[自动止损] {day} 阈值={thr}% 清仓 {len(sold)} 只：" +
                "，".join(f"{x['code']}({x['reason']} {x['rate']:+.1f}%)" for x in sold))
    return {"ok": True, "date": day, "threshold": thr, "enabled": bool(cfg["enabled"]),
            "sold": sold, "kept": kept, "no_price": no_price}
