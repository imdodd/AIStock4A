"""首板低吸 · 明日关注池（盘后从涨停池派生，零额外网络请求）。

数据源：evidence.zt_pool(day) 的当日缓存——已是东财涨停池整池一次取回的结果。
筛选（只做排除，不做优选——盘后特征 IC 全 <0.06，选不出必涨）：
  1. lbc == 1 首板（连板不进池，本节策略只做首板次日低吸）
  2. 剔除一字板 / 秒板：首封 ≤09:31 且零炸板 → +3% 挂单根本买不到
  3. 剔除 ST / 退市 / 北交所（Tushare 回测样本本身不含 ST）
  4. 炸板过多（zbc ≥3）降级标注——封不住，回测里炸板次数多的组 EV 更差

落盘：{DATA_DIR}/dragon/watchlist-{date}.json，不覆盖任何现有文件。
"""
from __future__ import annotations

import json
import os
import time
from collections import Counter
from datetime import datetime

from data_paths import DATA_DIR
from datasource import evidence

WATCH_DIR = os.path.join(DATA_DIR, "dragon")


def _next_trade_day(day: str) -> str | None:
    """T 日的下一个交易日（关注池的实际使用日）。日历异常时返回 None，不影响主流程。"""
    try:
        from scheduler.calendar import next_trading_day
        return next_trading_day(day).isoformat()
    except Exception:
        return None


def _dump(path: str, obj: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _fbt_hhmm(v) -> str:
    """首封时间整数 HHMMSS → 'HH:MM'。"""
    s = str(int(v or 0)).zfill(6)
    return f"{s[:2]}:{s[2:4]}" if len(s) >= 4 else "--:--"


def _is_bad_name(name: str) -> bool:
    n = (name or "").upper()
    return ("ST" in n) or ("退" in n) or ("PT" in n)


def _norm_day(day: str) -> str:
    """把非交易日归一到最近交易日。

    东财涨停池接口在非交易日会返回上一交易日的数据，直接按 today 落盘会把
    「周日的池子」标成周日、内容却是周五的，T+1 也会算错。这里统一先归一。
    """
    try:
        from scheduler.calendar import is_trading_day, last_trading_day
        if not is_trading_day(day):
            return last_trading_day(day).isoformat()
    except Exception:
        pass
    return day


def build(date: str | None = None, use_cache: bool = True) -> dict:
    """从涨停池构建明日关注池。date 为涨停日（T 日），关注池供 T+1 使用。"""
    day = _norm_day((date or datetime.now().strftime("%Y-%m-%d")).strip())
    path = os.path.join(WATCH_DIR, f"watchlist-{day}.json")
    if use_cache and os.path.exists(path):
        try:
            cached = json.load(open(path, encoding="utf-8"))
            # 老缓存可能没有 t1 字段（前端要用它取 T+1 的 5min），读时补齐，不必重建
            if "t1" not in cached:
                cached["t1"] = _next_trade_day(day)
            return cached
        except Exception:
            pass

    pool = evidence.zt_pool(day)
    items, excluded = [], {"yizi": 0, "lianban": 0, "st": 0, "bj": 0}
    for code, v in pool.items():
        name = v.get("name") or ""
        lbc = int(v.get("lbc") or 0)
        fbt = int(v.get("fbt") or 0)
        zbc = int(v.get("zbc") or 0)

        if code.startswith("bj"):
            excluded["bj"] += 1
            continue
        if _is_bad_name(name):
            excluded["st"] += 1
            continue
        if lbc != 1:
            excluded["lianban"] += 1
            continue
        # 秒板 / 一字板：首封 ≤09:31 且无炸板 → 买不到
        fbt_hm = _fbt_hhmm(fbt)
        if fbt and fbt <= 93100 and zbc == 0:
            excluded["yizi"] += 1
            continue

        notes = []
        if zbc >= 3:
            notes.append(f"炸板{zbc}次，封板不牢")
        if not fbt:
            notes.append("首封时间缺失")
        items.append({
            "code": code,
            "name": name,
            "industry": v.get("hybk") or "",
            "first_seal": fbt_hm,
            "zbc": zbc,
            "fund": v.get("fund"),
            "turnover_hint": None,  # 涨停池无换手率字段，前端从行情快照补
            "note": "；".join(notes) if notes else "",
            "downgraded": zbc >= 3,
        })

    items.sort(key=lambda x: (x["downgraded"], x["code"]))
    out = {
        "date": day,
        "t1": _next_trade_day(day),
        "for_date": "T+1 低吸关注",
        "source": "evidence.zt_pool（当日涨停池缓存，零额外东财请求）",
        "rule": "首板 + 剔除一字/秒板 + 剔 ST/北交所；只排除不优选。炸板≥3 降级标注。",
        "count": len(items),
        "excluded": excluded,
        "pool_total": len(pool),
        "items": items,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    _dump(path, out)
    return out


def load(date: str | None = None) -> dict | None:
    day = _norm_day((date or datetime.now().strftime("%Y-%m-%d")).strip())
    p = os.path.join(WATCH_DIR, f"watchlist-{day}.json")
    if not os.path.exists(p):
        return None
    try:
        d = json.load(open(p, encoding="utf-8"))
    except Exception:
        return None
    if isinstance(d, dict) and "t1" not in d:
        d["t1"] = _next_trade_day(day)
    return d


# ---------------- 手动剔除：只留符合自己规则的票 ----------------
# 为什么不把删掉的票直接塞进 watchlist json 的 items 里删掉：
#   build() 会整份重写该文件（换池子、重跑涨停池、缓存缺失都会触发），
#   删掉的票下次重建必然复活。所以剔除名单单独一个 sidecar：
#   watchlist-excl-{date}.json，只存代码 + 名称快照，重建池子不受影响。
# 剔除的实际后果是「不参与」：不进 judge_all、不进 live_scan、不在列表里，
# 也就不会再被东财 5min 或腾讯快照轮询到——这才是删它的意义（省请求、少误盯）。
# 名单按「涨停日」存，T 日删的票不影响别的池子。

def _excl_path(day: str) -> str:
    return os.path.join(WATCH_DIR, f"watchlist-excl-{day}.json")


def _load_excl_raw(day: str) -> dict:
    p = _excl_path(day)
    if not os.path.exists(p):
        return {}
    try:
        d = json.load(open(p, encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def load_excluded(day: str | None = None) -> list[str]:
    """被手动删掉的代码列表（小写）。"""
    d0 = _norm_day((day or datetime.now().strftime("%Y-%m-%d")).strip())
    return [str(c).lower() for c in (_load_excl_raw(d0).get("codes") or []) if c]


def set_excluded(day: str | None, codes: list[str], remove: bool = True) -> dict:
    """删 / 恢复。返回写盘后的名单对象。

    名称快照只在删的时候记一次：池子重建后 items 里还在，但换到历史日回看时
    靠它才能把「已删」列表显示成人看得懂的名字，而不是一串代码。
    """
    d0 = _norm_day((day or datetime.now().strftime("%Y-%m-%d")).strip())
    cur = _load_excl_raw(d0)
    want = {str(c).strip().lower() for c in (codes or []) if str(c).strip()}
    keep = [c for c in (cur.get("codes") or []) if c not in want]
    snap = dict(cur.get("items") or {})
    if remove:
        keep = keep + [c for c in sorted(want) if c not in keep]
        pool = (load(d0) or {}).get("items") or []
        for it in pool:
            c = it.get("code")
            if c in want:
                snap[c] = {k: it.get(k) for k in
                           ("code", "name", "industry", "first_seal", "zbc")}
    else:
        for c in want:
            snap.pop(c, None)
    out = {
        "date": d0,
        "codes": keep,
        "items": snap,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    _dump(_excl_path(d0), out)
    return out


def active_items(d: dict | None, day: str | None = None) -> list[dict]:
    """池子里还留着的票（去掉手动删掉的）。判定与盯盘都只认这一份。"""
    d = d or {}
    ex = set(load_excluded(day or d.get("date")))
    return [it for it in (d.get("items") or [])
            if it.get("code") and it.get("code") not in ex]


# ---------------- 阶段徽标（温斯坦 S1~S4）：只读日K图表缓存 ----------------
# 为什么不在这里现场算：compute_series 要 250+ 根日K，40~50 只票逐只抓东财就是
# 几十次请求，会把「打开明日关注」从一个零网络操作变成一次抓数任务。
# 这里只读 snapshot/charts 里已经有的缓存（持仓、焦点池、看过详情的票都有），
# 缺的留空，由前端「补阶段 N 只」按需补算——每次最多补 limit 只，不一次性打爆。
CHART_DIR = os.path.join(DATA_DIR, "snapshot", "charts")
STAGE_NAME = {1: "Stage 1 筑底", 2: "Stage 2 上升", 3: "Stage 3 顶部", 4: "Stage 4 下跌"}
_STAGE_MEM: dict[str, tuple[float, dict | None]] = {}
_STAGE_TTL = 300.0


def stage_of(code: str, use_mem: bool = True) -> dict | None:
    """读某只票的日K缓存，取出当前阶段。没有缓存返回 None（绝不触发网络）。"""
    c = str(code or "").strip().lower()
    if not c:
        return None
    now = time.time()
    if use_mem:
        hit = _STAGE_MEM.get(c)
        if hit and now - hit[0] < _STAGE_TTL:
            return hit[1]
    out = None
    try:
        with open(os.path.join(CHART_DIR, f"{c}.json"), encoding="utf-8") as f:
            d = json.load(f)
        last = d.get("last") or {}
        st = last.get("stage")
        if st:
            st = int(st)
            out = {
                "stage": st, "stage_name": STAGE_NAME.get(st),
                "sub": last.get("sub") or f"S{st}",
                # 徽标口径：连续 3 日同态才算确认，否则回退上一个稳定态
                "sub_confirmed": last.get("confirmed") or last.get("sub"),
                "stage_as_of": (d.get("dates") or [None])[-1],
                "rs60": last.get("rs60"), "dist52": last.get("dist52"),
            }
    except Exception:
        out = None
    _STAGE_MEM[c] = (now, out)
    return out


def drop_stage_cache(codes: list[str] | None = None) -> None:
    """补算完要清掉负缓存，否则 5 分钟内还当它是「没缓存」。"""
    if not codes:
        _STAGE_MEM.clear()
        return
    for c in codes:
        _STAGE_MEM.pop(str(c or "").strip().lower(), None)


def _with_stage(items: list[dict]) -> list[dict]:
    """给列表条目挂上阶段字段（不改动落盘的那份 dict）。"""
    out = []
    for it in items or []:
        row = dict(it)
        st = stage_of(it.get("code"))
        if st:
            row.update(st)
        else:
            row.update(stage=None, stage_name=None, sub=None,
                       sub_confirmed=None, stage_as_of=None)
        out.append(row)
    return out


def stage_missing(date: str | None = None) -> list[str]:
    """当前池里还没有阶段徽标的代码（前端「补阶段」按钮的点数）。"""
    d = load(date) or build(date)
    return [it["code"] for it in active_items(d)
            if it.get("code") and stage_of(it["code"]) is None]


def view(date: str | None = None, build_pool: bool = False) -> dict:
    """给前端的视图：items 只含保留的票，另带 removed（已删）用于恢复。

    落盘文件本身保持全池不动——删过票又后悔时，恢复只要从 excluded 里摘掉即可，
    不用重新请求涨停池。
    """
    d = build(date) if build_pool else (load(date) or build(date))
    day = d.get("date") or date
    raw = _load_excl_raw(_norm_day((day or datetime.now().strftime("%Y-%m-%d")).strip()))
    ex = [str(c).lower() for c in (raw.get("codes") or []) if c]
    exset = set(ex)
    by_code = {it.get("code"): it for it in (d.get("items") or [])}
    snap = raw.get("items") or {}
    items = [it for it in (d.get("items") or []) if it.get("code") not in exset]
    removed = []
    for c in ex:
        it = by_code.get(c) or snap.get(c) or {"code": c}
        removed.append({
            "code": c, "name": it.get("name") or c,
            "industry": it.get("industry") or "",
            "first_seal": it.get("first_seal"), "zbc": it.get("zbc"),
        })
    out = dict(d)
    out["items"] = _with_stage(items)
    out["count"] = len(items)
    out["count_all"] = len(d.get("items") or [])
    out["removed"] = removed
    out["removed_count"] = len(removed)
    out["stage_missing"] = [r["code"] for r in out["items"] if r.get("stage") is None]
    # 判定已算过时，元信息里的只数/分布要跟着剔除去重算：
    # 否则删到只剩 21 只、提示还写着「46 只」，看的人会以为统计坏了。
    # 这里只重排已有结论，不重新请求 5min。
    vm = d.get("verdict_meta") or None
    if vm:
        keep_codes = [it.get("code") for it in items]
        vd = d.get("verdicts") or {}
        cnt = Counter(_sig_of(vd, c) for c in keep_codes)
        done = bool(vm.get("computed_at"))
        vm = dict(vm)
        vm.update({
            "total": len(keep_codes),
            # 还没开盘（waiting）时没有结论可算，judged 必须留在 0
            "judged": (len(keep_codes) - int(cnt.get("pending", 0))) if done else 0,
            "pending": int(cnt.get("pending", 0)) if done else len(keep_codes),
            "summary": {k: (int(cnt.get(k, 0)) if done
                            else (len(keep_codes) if k == "pending" else 0))
                        for k in ("buy", "watch", "chase", "abandon", "pending")},
            "note": (f"T+1（{d.get('t1')}）10:00 时点判定 · {len(keep_codes)} 只" if done
                     else f"T+1（{d.get('t1') or '未知'}）还没开盘 · {len(keep_codes)} 只待验证，"
                          f"等那天 10:00 后再点「刷新判定」"),
        })
        out["verdict_meta"] = vm
    return out


def latest(n: int = 20) -> list[str]:
    if not os.path.isdir(WATCH_DIR):
        return []
    prefix = "watchlist-"
    names = [p[len(prefix):-5] for p in os.listdir(WATCH_DIR)
             if p.startswith(prefix) and p.endswith(".json")]
    return sorted(names, reverse=True)[:n]


def default_date() -> str:
    """不指定日期时用哪天：优先最近一个有内容的池子，否则取最近交易日。

    周末/节假日点进「明日关注」时，today 的池子是空的（涨停池当日无数据），
    直接返回 today 会让人以为功能坏了，所以跳过空池。
    """
    for d in latest(30):
        f = load(d)
        if f and f.get("count"):
            return d
    try:
        from scheduler.calendar import last_trading_day
        return last_trading_day().isoformat()
    except Exception:
        return datetime.now().strftime("%Y-%m-%d")


# 判定结果 schema：判定口径变化时 +1，老缓存自动作废重算
VERDICT_SCHEMA = 1


def _sig_of(verdicts: dict, code: str) -> str:
    """某只票归到哪一档；没有结果或异常值一律算 pending。"""
    v = (verdicts or {}).get(code) or {}
    s = v.get("signal")
    return s if s in ("buy", "watch", "chase", "abandon") else "pending"


def _verdict_one(code: str, t1: str, as_of: str) -> tuple[str, dict]:
    """单只票跑一次 5min 判定，只留列表要用的精简字段（不带 bars）。"""
    try:
        from engine_m5 import analyze
        j = analyze(code, t1, as_of)
    except Exception as e:
        return code, {"signal": "pending", "label": "判定异常", "color": "gray",
                      "as_of": as_of, "reason": f"{type(e).__name__}: {e}"[:120]}
    bars = j.get("bars") or []
    if not bars:
        return code, {"signal": "pending", "label": "无 5min 数据", "color": "gray",
                      "as_of": as_of,
                      "reason": (j.get("error") or "停牌 / 非交易日 / 东财未更新")[:120]}
    m = j.get("metrics") or {}
    return code, {
        "signal": j.get("signal") or "watch",
        "label": j.get("label") or "观察",
        "color": j.get("color") or "gray",
        "as_of": j.get("as_of") or as_of,
        "bars": j.get("bars_used"),
        "early_ret": m.get("early_ret"),
        "early_drop": m.get("early_drop"),
        "pos_pc": m.get("pos_pc"),
        "up_dn": m.get("up_dn"),
        "reason": ((j.get("reasons") or [""])[0] or "")[:140],
    }


def judge_all(date: str | None = None, as_of: str = "10:00",
              refresh: bool = False, workers: int = 6,
              codes: list[str] | None = None) -> dict:
    """给关注池里每只票批量跑 T+1 的 5min 判定，结果落回 watchlist json。

    为什么落盘：几十只票每只一次东财 5min 请求，前端逐只点要几十秒且会限流。
    这里并发（默认 6）跑一次写进 `verdicts`，之后列表接口零网络秒出。
    T+1 还没到（或周末看最新池）时不发请求，统一标 pending，避免空跑。

    codes 给定则只算这几只、结果 merge 进已有 verdicts（前端按 50 只分批调用，
    池子里装上 200+ 只时也能边算边看进度，而不是干等两分钟）；
    不传 codes 则整池重算。meta 里的统计永远按全池算，不按这一批。
    """
    import time as _time
    from collections import Counter
    from concurrent.futures import ThreadPoolExecutor

    day = _norm_day((date or datetime.now().strftime("%Y-%m-%d")).strip())
    path = os.path.join(WATCH_DIR, f"watchlist-{day}.json")
    d = load(day) or build(day)
    # 手动删掉的票不参与判定：删它的目的就是少拉几十次东财 5min
    items = active_items(d, day)
    all_codes = [it.get("code") for it in items if it.get("code")]
    t1 = d.get("t1")
    today = datetime.now().strftime("%Y-%m-%d")
    as_of = (as_of or "10:00").strip()

    meta = d.get("verdict_meta") or {}
    fresh = (meta.get("schema") == VERDICT_SCHEMA and meta.get("as_of") == as_of
             and meta.get("t1") == t1 and meta.get("computed_at"))
    if fresh and not refresh:
        # 删过票以后 total 会对不上，但判定本身没变——只按剩下的池子重算统计，
        # 不重新请求 5min（否则删一只就要把全池再拉一遍，正好跟删的初衷相反）
        if int(meta.get("total") or 0) == len(all_codes):
            return d
        verdicts = d.get("verdicts") or {}
        cnt = Counter(_sig_of(verdicts, c) for c in all_codes)
        summary = {k: int(cnt.get(k, 0)) for k in ("buy", "watch", "chase", "abandon", "pending")}
        d["verdict_meta"] = dict(meta, total=len(all_codes),
                                 judged=len(all_codes) - summary["pending"],
                                 pending=summary["pending"], summary=summary,
                                 note=f"T+1（{t1}）10:00 时点判定 · {len(all_codes)} 只")
        _dump(path, d)
        return d

    # T+1 还没到：不请求东财，直接标记等待（周末看最新池就是这种状态）
    if not t1 or t1 > today:
        d["verdicts"] = {}
        d["verdict_meta"] = {
            "schema": VERDICT_SCHEMA, "t1": t1, "as_of": as_of,
            "computed_at": None, "state": "waiting",
            "total": len(all_codes), "judged": 0, "pending": len(all_codes), "elapsed": 0,
            "summary": {"buy": 0, "watch": 0, "chase": 0, "abandon": 0,
                        "pending": len(all_codes)},
            "note": f"T+1（{t1 or '未知'}）还没开盘，等那天 10:00 后再点「刷新判定」",
        }
        _dump(path, d)
        return d

    t0 = _time.time()
    subset = [c for c in (codes or []) if c]
    target = [c for c in subset if c in set(all_codes)] if subset else all_codes
    # 分批调用时保留已算好的，避免每批都从头覆盖（否则前面批次的标签会闪回「未判定」）
    verdicts: dict[str, dict] = dict(d.get("verdicts") or {}) if subset else {}
    if target:
        with ThreadPoolExecutor(max_workers=max(1, min(workers, 8))) as ex:
            for code, v in ex.map(lambda c: _verdict_one(c, t1, as_of), target):
                verdicts[code] = v

    # 统计永远按全池算：分批时也能看到「还差多少只」
    cnt = Counter(_sig_of(verdicts, c) for c in all_codes)
    summary = {k: int(cnt.get(k, 0)) for k in ("buy", "watch", "chase", "abandon", "pending")}
    d["verdicts"] = verdicts
    d["verdict_meta"] = {
        "schema": VERDICT_SCHEMA, "t1": t1, "as_of": as_of,
        "computed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "state": "partial" if summary["pending"] else "done",
        "total": len(all_codes), "judged": len(all_codes) - summary["pending"],
        "pending": summary["pending"], "elapsed": round(_time.time() - t0, 1),
        "summary": summary,
        "note": f"T+1（{t1}）10:00 时点判定 · {len(all_codes)} 只",
    }
    _dump(path, d)
    return d


# ---------------- 盘中盯盘：轮询扫描（不落盘） ----------------
# 为什么不复用 judge_all：
#   judge_all 是把「10:00 时点」的结论写进 watchlist json 的 verdicts，
#   那是复盘缓存；盘中每 30 秒刷一次会把复盘结论覆盖成半天的中间态，
#   第二天回看 11-27 的池子就不是当天 10:00 的真实判定了。
#   所以盘中单独一条路径：判定只在内存里缓存，落盘的永远是盘后那一份。
LIVE_SCHEMA = 1
_LIVE_JUDGE: dict[str, tuple[float, dict]] = {}   # key → (写入时刻, {code: verdict})
_JUDGE_TTL_LIVE = 120.0       # 10:00 前：时点已对齐到 5min 边界，同一根 K 内只拉一次
_JUDGE_TTL_LOCKED = 1800.0    # 10:00 后判定锁定，当天不再变，只刷现价
_LOCK_AT = "10:00"            # 回测定标时点
_FIRST_BAR = "09:35"          # 当日第一根 5min K 的收盘时刻


def _align_5m(hhmm: str) -> str:
    """把 HH:MM 向下对齐到 5min K 线结束时刻（09:37 → 09:35）。

    5min K 的时间戳标的是「收盘时刻」，所以 09:37 能看到的最后一根就是 09:35。
    对齐以后同一根 K 内 as_of 不变，判定缓存才真正命中——
    否则 09:36/09:37/09:38 各一个 key，每 30 秒轮询都得把全池重拉一遍。
    """
    try:
        h, m = int(hhmm[:2]), int(hhmm[3:5])
    except (TypeError, ValueError):
        return hhmm
    return f"{h:02d}:{(m // 5) * 5:02d}"


def _prune_cache(cache: dict, keep: int = 40) -> None:
    """10:00 前每个分钟一个缓存 key，不清会一直涨。只留最近 keep 个。"""
    if len(cache) <= keep:
        return
    for k in sorted(cache, key=lambda x: cache[x][0])[:len(cache) - keep]:
        cache.pop(k, None)


def _live_one(code: str, t1: str, as_of: str) -> tuple[str, dict]:
    """单只票盘中判定：比 _verdict_one 多带最新一根 K 的价格与当日涨幅。"""
    try:
        from engine_m5 import analyze
        j = analyze(code, t1, as_of)
    except Exception as e:
        return code, {"signal": "pending", "label": "判定异常", "color": "gray",
                      "reason": f"{type(e).__name__}: {e}"[:120], "bars_used": 0}
    bars = j.get("bars") or []
    if not bars:
        return code, {"signal": "pending", "label": "无 5min 数据", "color": "gray",
                      "reason": (j.get("error") or "停牌 / 非交易日 / 东财未更新")[:120],
                      "bars_used": 0}
    m = j.get("metrics") or {}
    last = bars[-1]
    pc = j.get("prev_close")
    return code, {
        "signal": j.get("signal") or "watch",
        "label": j.get("label") or "观察",
        "color": j.get("color") or "gray",
        "bars_used": j.get("bars_used"),
        "early_ret": m.get("early_ret"), "early_drop": m.get("early_drop"),
        "pos_pc": m.get("pos_pc"), "up_dn": m.get("up_dn"),
        "hang_price": m.get("hang_price"), "gap_exempt": bool(j.get("gap_exempt")),
        "reason": ((j.get("reasons") or [""])[0] or "")[:160],
        "last": last.get("c"), "bar_time": last.get("time"),
        "day_chg": round((last["c"] / pc - 1) * 100, 2) if (pc and last.get("c")) else None,
    }


def live_scan(date: str | None = None, as_of: str | None = None) -> dict:
    """盘中轮询扫描：关注池逐只跑 5min 判定，只回「可挂单 / 观察」两类。

    判定时点 as_of 怎么取（这是本功能最要紧的一条）：
      · T+1 已过（看历史池）→ 固定 10:00，就是回测口径，用于复盘；
      · T+1 是今天且 <10:00 → 取当前时刻，只做早盘预警（不足 5 根算 warming，不进信号流）；
      · T+1 是今天且 ≥10:00 → 锁定 10:00，之后行情再变也不改判，只更新现价。
    目的：同一只票一天之内不会「10:05 可挂单、10:20 又放弃」来回翻脸——
    回测定标的就是 10:00，改判时点等于换了策略。

    现价单独取腾讯快照（一次 60 只、一个请求），让「判定」与「现价」解耦：
    判定一天算一次，现价每轮都新。
    """
    import time as _time
    from concurrent.futures import ThreadPoolExecutor

    try:
        from scheduler.calendar import session_state
        phase = session_state()
    except Exception:
        phase = ""

    day = _norm_day((date or datetime.now().strftime("%Y-%m-%d")).strip())
    d = load(day) or build(day)
    # 只扫还留着的票：盯盘每 30 秒一轮，删掉的票留着就是白拉 5min
    items = active_items(d, day)
    codes = [it["code"] for it in items]
    by_code = {it["code"]: it for it in items}
    t1 = d.get("t1")
    today = datetime.now().strftime("%Y-%m-%d")
    now = datetime.now().strftime("%H:%M")
    base = {"date": day, "t1": t1, "phase": phase, "now": now,
            "scanned_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "pool_total": d.get("pool_total"), "count": len(items),
            "removed_count": len(load_excluded(day))}
    zero = {"buy": 0, "watch": 0, "chase": 0, "abandon": 0, "pending": 0, "scanned": 0}

    if not items:
        note = "关注池是空的——先在左栏点「建关注池」从当日涨停池派生。"
        if base["removed_count"]:
            note = f"池子里的票都被手动删掉了（{base['removed_count']} 只），盯盘没东西可扫；到「已删」里恢复几只再看。"
        return {**base, "state": "empty", "as_of": None, "signals": [], "warming": [],
                "counts": zero, "elapsed": 0, "note": note}

    if not t1 or t1 > today:
        return {**base, "state": "waiting", "as_of": None, "signals": [], "warming": [],
                "counts": zero, "elapsed": 0,
                "note": f"T+1（{t1 or '未知'}）还没到。那天 09:35 起自动扫描，10:00 出正式判定。"}

    if as_of:
        eff = _align_5m(str(as_of).strip())
        locked = eff >= _LOCK_AT
    elif t1 < today:
        eff, locked = _LOCK_AT, True          # 历史池：复盘口径
    elif now >= _LOCK_AT:
        eff, locked = _LOCK_AT, True          # 今天 10:00 后：锁定
    else:
        eff, locked = _align_5m(now), False    # 今天 10:00 前：对齐到 5min 边界，随盘走

    if t1 == today and phase == "盘前":
        return {**base, "state": "pre", "as_of": eff, "signals": [], "warming": [],
                "counts": zero, "elapsed": 0,
                "note": f"当前{phase}。09:30 开盘后自动开始扫，09:35 出第一根 5min K。"}
    if t1 == today and not locked and eff < _FIRST_BAR:
        return {**base, "state": "pre", "as_of": eff, "signals": [], "warming": [],
                "counts": zero, "elapsed": 0,
                "note": f"已开盘，等第一根 5min K（{_FIRST_BAR}）出来；之后每 5 分钟更新一次。"}

    # ---- 判定：按 (t1, as_of) 缓存，10:00 后锁定时长很长 ----
    jkey = f"v{LIVE_SCHEMA}:{t1}:{eff}"
    t0 = _time.time()
    hit = _LIVE_JUDGE.get(jkey)
    ttl = _JUDGE_TTL_LOCKED if locked else _JUDGE_TTL_LIVE
    if hit and t0 - hit[0] < ttl:
        verdicts = hit[1]
        elapsed = 0.0
    else:
        verdicts: dict[str, dict] = {}
        if codes:
            with ThreadPoolExecutor(max_workers=6) as ex:
                for code, v in ex.map(lambda c: _live_one(c, t1, eff), codes):
                    verdicts[code] = v
        _LIVE_JUDGE[jkey] = (_time.time(), verdicts)
        _prune_cache(_LIVE_JUDGE)
        elapsed = round(_time.time() - t0, 1)

    # ---- 现价：只在 T+1 是今天时取腾讯快照（历史日快照返的是今天的行情，会串） ----
    quotes: dict[str, dict] = {}
    if t1 == today:
        try:
            from datasource.tencent import TencentSource
            quotes = {str(k).lower(): v for k, v in (TencentSource().snapshots(codes) or {}).items()}
        except Exception:
            quotes = {}

    signals: list[dict] = []
    warming: list[dict] = []
    counts = dict(zero)
    counts["scanned"] = len(codes)
    for code in codes:
        v = verdicts.get(code) or {}
        s = v.get("signal")
        if s not in ("buy", "watch", "chase", "abandon", "pending"):
            s = "pending"
        counts[s] += 1
        if s not in ("buy", "watch"):
            continue
        it = by_code.get(code) or {}
        row = {
            "code": code, "name": it.get("name") or code,
            "industry": it.get("industry") or "",
            "signal": s, "label": v.get("label") or ("可挂单" if s == "buy" else "观察"),
            "color": v.get("color") or ("green" if s == "buy" else "gray"),
            "early_ret": v.get("early_ret"), "early_drop": v.get("early_drop"),
            "pos_pc": v.get("pos_pc"), "up_dn": v.get("up_dn"),
            "hang_price": v.get("hang_price"), "bars_used": v.get("bars_used") or 0,
            "reason": v.get("reason") or "", "gap_exempt": v.get("gap_exempt"),
        }
        q = quotes.get(code) or {}
        if q.get("price"):
            row["price"], row["chg"] = q.get("price"), q.get("chg")
            row["price_kind"] = "live"
        else:
            # 历史池 / 快照缺失：用当日最后一根 5min 的收盘，前端要标成「收盘」而不是「现价」
            row["price"], row["chg"] = v.get("last"), v.get("day_chg")
            row["price_kind"] = "close"
        # 锁定 10:00 判定后，现价若已经从判定位置掉下去，标出落差（百分点），
        # 否则用户会照着「可挂单」的旧标签往下跌里挂单。只在真·实时行情下算，
        # 历史复盘时「收盘 vs 10:00」是事后已知结果，标「走弱」没有意义。
        if row["price_kind"] == "live" and locked and row["chg"] is not None and row["pos_pc"] is not None:
            row["drift"] = round(row["chg"] - row["pos_pc"], 2)
            row["weaken"] = row["drift"] <= -1.5
        else:
            row["drift"] = None
            row["weaken"] = False
        (warming if row["bars_used"] < 5 else signals).append(row)

    # 可挂单排前面，同档按「相对昨收站得多高」降序
    def _ord(r):
        return (0 if r["signal"] == "buy" else 1,
                -(r["pos_pc"] if r["pos_pc"] is not None else -99))
    signals.sort(key=_ord)
    warming.sort(key=_ord)

    if locked:
        state = "ok"
        if t1 < today:
            note = f"{t1} 10:00 复盘口径 · 扫描 {len(codes)} 只，命中 {len(signals)} 只"
        else:
            note = (f"10:00 判定已锁定 · 现价实时刷新 · 命中 {len(signals)} 只"
                    f"（放弃 {counts['abandon']} / 追高 {counts['chase']}）")
    else:
        state = "warming"
        n = max((r["bars_used"] for r in warming), default=0)
        note = (f"开盘 {eff}，只有 {n} 根 5min K，先看早盘位置；"
                f"10:00 满 30 分钟后出正式判定")

    return {**base, "state": state, "as_of": eff, "signals": signals,
            "warming": warming, "counts": counts, "elapsed": elapsed, "note": note}


__all__ = ["build", "load", "latest", "default_date", "judge_all", "live_scan",
           "view", "active_items", "load_excluded", "set_excluded",
           "stage_of", "stage_missing", "drop_stage_cache"]
