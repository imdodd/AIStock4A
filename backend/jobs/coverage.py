"""逐只覆盖率口径 + 停牌名单（EOD ①⑥ 与下游守卫的唯一实现）。

背景（2026-12-30 / 12-31 连续两日「15:30 无买点」事故复盘时发现的缺口）：
  旧链路把「最新交易日」直接当成「每只股票都已有当日日 K」：
    · fetch_daily 用交易日历把目标日推进后，不逐只核对个股末根；
    · fetch_members 的 as_of 取板块内 max（一只到 T 整个板块就算 T），
      下次补跑命中 [cached] 永不重算缺的成员；
    · build_focus_pool 取各行业 max 当 signals_as_of。
  结果个别股票仍停在 T-1 时，补跑也会以为已经齐了。

口径（2027-01-01 用户确认）：
  · 硬条件：剔除全天停牌后 100% 逐只到目标交易日才算齐（missing 必须为空）；
  · 阈值 EOD_COVERAGE_ALERT（默认 0.99）只作等待窗口内的告警/日志线，不用于放行；
  · 覆盖不达标时整批停手等下次 5 分钟重试，不用部分数据产关注池 / 发通知；

例外（2027-01-01 下午用户拍板「少数长尾股别拖住整批」）：
  · 单只股票连续 2 次（本轮批量 + 本轮单独补抓 1 次）仍拿不到当日日 K →
    标记为 skipped，从分母剔除、不参与当日信号；但只允许跳过「少数」：
    绝对只数 ≤ EOD_SKIP_MAX（默认 20）且比例 ≤ EOD_SKIP_MAX_RATIO（默认 0.02）
    才放行；超过任一上限（只数 > 20 或比例 > 2%）视为源头性延迟，
    仍整批停手等下次 5 分钟重试。
  · skipped 只对本轮放行，不等于放弃当日：下一轮仍会再抓，补到了就更新 K 线。
  · 停牌名单以 Tushare suspend_d 为准：suspend_type=S 且 suspend_timing 为空
    （全天停牌）才剔除；盘中临停（timing 非空）当天仍有日 K，不剔除；复牌 R 不剔除；
  · suspend_d 不可用时不剔除任何股票（保守判定），停牌股会算成 missing → 继续等。
"""
from __future__ import annotations

import json
import os
from datetime import date, datetime

from data_paths import DATA_DIR

RAW = os.path.join(DATA_DIR, "raw")
SNAP = os.path.join(DATA_DIR, "snapshot")
COVERAGE_FILE = os.path.join(RAW, "coverage.json")            # ① 股票池（指数+自选+持仓+信号池）
SUSPEND_DIR = os.path.join(RAW, "suspend")                    # 每日停牌名单缓存
MARKET_COVERAGE_FILE = os.path.join(SNAP, "members", "_coverage.json")   # ⑥ 全市场成分股
DEFAULT_ALERT_RATIO = 0.99
# 个别个股连续 2 次取不到最新日 K 时允许跳过（放行）的上限：
# 绝对只数 ≤ 20 且比例 ≤ 2%（两者同时满足才算少数），任一项超限视为源头性延迟继续等。
DEFAULT_SKIP_MAX_COUNT = 20
DEFAULT_SKIP_MAX_RATIO = 0.02
# 末根距今超过这么多自然日（且不在当日停牌名单）→ 视为退市/长期无成交（inactive），
# 不计入分母；否则历史信号池里遗留的退市股会让覆盖率永远到不了 100%。
INACTIVE_GAP_DAYS = 14


def as6(code: str) -> str:
    """'sh600000' / '600000.SH' → '600000'（停牌名单统一用 6 位数字比对）。"""
    s = str(code or "").strip().lower()
    if "." in s:
        s = s.split(".", 1)[0]
    for p in ("sh", "sz", "bj"):
        if s.startswith(p) and len(s) == 8:
            return s[2:]
    return s


def alert_ratio() -> float:
    """等待期告警线（只用于日志/告警提示，不参与是否放行的硬判定）。"""
    raw = (os.environ.get("EOD_COVERAGE_ALERT") or "").strip()
    try:
        v = float(raw) if raw else DEFAULT_ALERT_RATIO
    except ValueError:
        v = DEFAULT_ALERT_RATIO
    return min(1.0, max(0.0, v))


def skip_limits() -> tuple[int, float]:
    """允许跳过（不再等）的个别长尾股上限：(max_count, max_ratio)。

    环境变量 EOD_SKIP_MAX / EOD_SKIP_MAX_RATIO 可覆盖；非法值回退默认 20 / 0.02。
    """
    raw_c = (os.environ.get("EOD_SKIP_MAX") or "").strip()
    raw_r = (os.environ.get("EOD_SKIP_MAX_RATIO") or "").strip()
    try:
        mc = max(0, int(raw_c)) if raw_c else DEFAULT_SKIP_MAX_COUNT
    except ValueError:
        mc = DEFAULT_SKIP_MAX_COUNT
    try:
        mr = min(1.0, max(0.0, float(raw_r))) if raw_r else DEFAULT_SKIP_MAX_RATIO
    except ValueError:
        mr = DEFAULT_SKIP_MAX_RATIO
    return mc, mr


def _write_json(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def _read_json(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


# ------------------------------------------------------------------ 停牌名单
def suspend_full_day(day: str, *, refresh: bool = False, fetch=None) -> tuple[set[str], bool]:
    """当日全天停牌股票（6 位代码集合）与接口是否可用。

    结果缓存到 raw/suspend/{day}.json；只有成功取回才落盘（失败不缓存，
    下次重试会重新请求）。接口失败/异常时返回 ``(set(), False)``，
    调用方不得把「没有名单」当成「没有停牌」。
    """
    day = str(day or "")[:10]
    if not day:
        return set(), False
    path = os.path.join(SUSPEND_DIR, f"{day}.json")
    if not refresh:
        d = _read_json(path)
        if d and d.get("date") == day:
            return set(d.get("full_day") or []), bool(d.get("available"))
    try:
        if fetch is not None:
            rows = fetch(day)
        else:
            from datasource import tushare
            rows = tushare.suspend_records(day)
        full: set[str] = set()
        for r in rows or []:
            if str(r.get("suspend_type") or "").strip().upper() != "S":
                continue
            if str(r.get("suspend_timing") or "").strip():
                continue                       # 盘中临时停牌：当天仍有日 K，不剔除
            code = as6(str(r.get("ts_code") or ""))
            if code:
                full.add(code)
        _write_json(path, {"date": day, "available": True, "full_day": sorted(full),
                           "source": "tushare.suspend_d",
                           "fetched_at": datetime.now().isoformat(timespec="seconds")})
        return full, True
    except Exception:                          # noqa: BLE001 接口失败 → 保守不剔除
        return set(), False


# ------------------------------------------------------------------ 覆盖度计算
def compute(last_dates: dict, target: str, *, suspended: set[str] | None = None,
            ignore: set[str] | None = None, max_gap_days: int | None = None,
            skipped: set[str] | None = None,
            skip_max_count: int | None = None,
            skip_max_ratio: float | None = None) -> dict:
    """逐只核对末根日期，返回覆盖率报告。

    参数：
      last_dates  代码 → 末根日期字符串；None = 无历史（新股/无数据，不计入分母）；
                  空串 "" = 曾有权重股但本次源未返回（按缺失计入分母）
      target      目标交易日 YYYY-MM-DD
      suspended   当日全天停牌 6 位代码集合（从分母剔除，不算缺失）
      ignore      不计入分母的代码（次新股不足窗口、北交所不支持等）
      max_gap_days 末根距今超过该自然日数（且非当日停牌）→ 退市/长期无成交，不计入分母
      skipped     已确认连续 2 次取不到当日 K 的代码：只在「少数」时接受跳过

    返回：ok = 剔除停牌/无历史/长期无成交后，missing 为空（未被接受的 skipped
    仍算 missing）。跳过的股票列在 skipped，从 eligible/ratio 中剔除。
    """
    suspended = {as6(c) for c in (suspended or set())}
    ignore = set(ignore or set())
    gap = INACTIVE_GAP_DAYS if max_gap_days is None else int(max_gap_days)
    try:
        t_dt = date.fromisoformat(str(target)[:10])
    except ValueError:
        t_dt = None
    eligible, on_target, missing, no_history, suspended_out, inactive = [], [], [], [], [], []
    for code, d in last_dates.items():
        if code in ignore:
            continue
        if d is None:
            no_history.append(code)
            continue
        if as6(code) in suspended:
            suspended_out.append(code)
            continue
        if d and t_dt is not None:
            try:
                if (t_dt - date.fromisoformat(str(d)[:10])).days > gap:
                    inactive.append(code)      # 退市 / 长期无成交：不要求当日有 K
                    continue
            except ValueError:
                pass
        eligible.append(code)
        if d and d >= target:
            on_target.append(code)
        else:
            missing.append(code)

    # 少数长尾股跳过：连续 2 次取不到（skipped 传入）且数量/比例都在上限内才接受；
    # 超限 = 源头性延迟（像 12-28 整批晚 52 分钟），一律不跳、整批继续等下次。
    skip_set = set(skipped or ())
    want_skip = sorted(c for c in missing if c in skip_set)
    mc, mr = skip_limits()
    if skip_max_count is not None:
        mc = max(0, int(skip_max_count))
    if skip_max_ratio is not None:
        mr = min(1.0, max(0.0, float(skip_max_ratio)))
    skipped_out: list[str] = []
    skip_rejected = False
    if want_skip:
        base = len(eligible)
        within = len(want_skip) <= mc and (not base or (len(want_skip) / base) <= mr)
        if within and base > len(want_skip):
            skipped_out = want_skip
            _skip = set(want_skip)
            missing = [c for c in missing if c not in _skip]
            eligible = [c for c in eligible if c not in _skip]
        else:
            skip_rejected = True

    oldest = None
    if eligible:
        vals = [last_dates[c] for c in eligible if last_dates[c]]
        oldest = min(vals) if vals else None
    ratio = round(len(on_target) / len(eligible), 4) if eligible else 1.0
    ok = not missing
    return {
        "target": target,
        "ok": ok,
        "total": len(eligible) + len(skipped_out) + len(suspended_out) + len(no_history) + len(inactive),
        "eligible": len(eligible),
        "on_target": len(on_target),
        "missing": sorted(missing),
        "suspended": sorted(suspended_out),
        "no_history": sorted(no_history),
        "inactive": sorted(inactive),
        "skipped": sorted(skipped_out),
        "skipped_count": len(skipped_out),
        "skip_rejected": skip_rejected,
        "skip_limits": {"max_count": mc, "max_ratio": mr},
        "ratio": ratio,
        "oldest": oldest,
        "below_alert": bool(ratio < alert_ratio()),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
    }


# ------------------------------------------------------------------ ① 股票池覆盖率
def write_pool(payload: dict) -> None:
    _write_json(COVERAGE_FILE, payload)


def load_pool() -> dict | None:
    return _read_json(COVERAGE_FILE)


def pool_ok(day: str) -> bool:
    d = load_pool()
    return bool(d and str(d.get("date") or "")[:10] == str(day)[:10] and d.get("ok"))


# ------------------------------------------------------------------ ⑥ 全市场覆盖率
def write_market(payload: dict) -> None:
    _write_json(MARKET_COVERAGE_FILE, payload)


def load_market() -> dict | None:
    return _read_json(MARKET_COVERAGE_FILE)


def market_ok(day: str) -> bool:
    d = load_market()
    return bool(d and str(d.get("date") or "")[:10] == str(day)[:10] and d.get("ok"))


__all__ = [
    "COVERAGE_FILE", "SUSPEND_DIR", "MARKET_COVERAGE_FILE", "DEFAULT_ALERT_RATIO",
    "DEFAULT_SKIP_MAX_COUNT", "DEFAULT_SKIP_MAX_RATIO",
    "as6", "alert_ratio", "skip_limits", "suspend_full_day", "compute",
    "write_pool", "load_pool", "pool_ok", "write_market", "load_market", "market_ok",
]
