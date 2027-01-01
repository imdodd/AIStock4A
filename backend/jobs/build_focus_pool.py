"""全市场关注池（每日盘后汇总，替代旧的 62 只固定信号池）

做什么：
    EOD 第 ⑥ 步 jobs/fetch_members.py 已经对东财 BK 全量成分股（去重约 5109 只）
    跑过温斯坦阶段 + 利弗莫尔关键点算法，结果落在 data/snapshot/members/*.json，
    但以前只有「板块 → 成分股」下钻能看，关注页读的仍是 build_snapshot.py 对
    data/raw/klines.json 里 62 只历史股票算的 signals.json。

    本任务把 members 快照里的信号汇总、筛选、排序成「今天值得关注的股票」，
    写 data/snapshot/focus_pool.json，由 /api/signals 与 /api/focus/pool 消费。
    不再额外抓全市场行情：只对入选的几十只补一次精确信号字段与图表缓存。

口径（用户 2026-11-08 确认，2026-12-26 增加可选档位）：
    买点  近 10 个交易日 + 阶段 S1/S2 + A/B 档 + 质量分降序，默认取 Top 60
    卖点  近 10 个交易日（卖点无质量分/档位，且多在 S4），
          按「持仓或自选优先 → 信号日 → 破位幅度」取 Top 20
    合计默认 80 只。「近 10 个交易日」用沪深300 本地日 K 的交易日历，不是自然日。

    用户在关注页可选 60 / 80 / 100 只买点（focus_config.CHOICES），因此本任务
    一次性按最大档 100 生成并预热图表缓存：前 60 只写 items（下游每日邮件、
    自动交易、买点评测、搜索索引仍只读 items，口径一点不变），第 61~100 只写
    items_ext，由 /api/signals 与 /api/focus/pool 按用户档位追加展示。

用法（在 backend/ 目录下）：
    python -m jobs.build_focus_pool                 # 汇总 + 预热图表缓存
    python -m jobs.build_focus_pool --no-warm       # 只汇总，不抓行情（离线调试）
    python -m jobs.build_focus_pool --buy 80 --sell 30

产出：
    data/snapshot/focus_pool.json   （items + items_ext）
    data/snapshot/charts/{code}.json   （仅补缺失/落后的，不覆盖已有的前复权快照）
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

from data_paths import DATA_PATH
HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

from engines.stage import compute_series, STAGE_NAME          # noqa: E402
from engines.pivot import scan                                # noqa: E402
from engines.chart import chart_payload                       # noqa: E402
from datasource.tencent import TencentSource                  # noqa: E402

RAW = DATA_PATH /"raw"
SNAP = DATA_PATH /"snapshot"
MEMBERS = SNAP / "members"
CHARTS = SNAP / "charts"
OUT = SNAP / "focus_pool.json"
BENCH = "sh000300"

WINDOW_DAYS = 10
BUY_STAGES = {1, 2}
BUY_GRADES = {"A", "B"}
import focus_config                                   # noqa: E402  档位唯一真源
BUY_LIMIT = focus_config.DEFAULT                      # 默认入选（写 items）
MAX_BUY_LIMIT = focus_config.MAX                      # 含扩展候选一起预热（写 items_ext）
SELL_LIMIT = 20
KLINE_LIMIT = 420


def log(msg: str):
    print(msg, flush=True)


def window_start() -> str | None:
    """近 N 个交易日的起始日（含当天共 N 个），取沪深300 本地日 K 的日期轴。

    用交易日历而不是自然日，是为了避免长假后把两三周前的老信号误判成「近期」。
    """
    try:
        d = json.load(open(RAW / "klines.json", encoding="utf-8"))
        ds = sorted({n["date"] for n in d[BENCH]["nodes"] if n.get("date")})
        if len(ds) >= WINDOW_DAYS:
            return ds[-WINDOW_DAYS]
        return ds[0] if ds else None
    except Exception as e:
        log(f"[warn] 交易日历读取失败（{e}），退回不过滤日期")
        return None


def market_date() -> str | None:
    try:
        return (json.load(open(SNAP / "market.json", encoding="utf-8")) or {}).get("date")
    except Exception:
        return None


def _current_sector_codes() -> set[str] | None:
    """sectors.json 里当前有效的行业代码集合（读不到返回 None，不过滤）。"""
    try:
        rows = json.load(open(SNAP / "sectors.json", encoding="utf-8"))
        codes = {str(s.get("code")) for s in rows if isinstance(s, dict) and s.get("code")}
        return codes or None
    except Exception:
        return None


def members_as_of() -> str | None:
    """members 快照里最旧的信号交易日（保守口径）。

    2027-01-01 逐只覆盖口径：以前取 max（有一个行业到 T 就算 T），个别行业
    还停在 T-1 也会被当成「今日齐了」；现在取 min，任何一个行业没到目标日
    都会让 signals_as_of 落后，下游守卫与 focus_retry 不会误判。
    只统计当前 sectors.json 里的行业，忽略已下线行业的残留旧条目。
    """
    try:
        idx = json.load(open(MEMBERS / "_index.json", encoding="utf-8"))
        cur = _current_sector_codes()
        if cur:
            idx = {k: v for k, v in idx.items() if k in cur}
        ds = [v.get("as_of") for v in idx.values() if isinstance(v, dict) and v.get("as_of")]
        return min(ds) if ds else None
    except Exception:
        return None


def coverage_summary(target: str | None) -> dict:
    """当日逐只覆盖率摘要：优先 members/_coverage.json；缺失时回退 _index.json。

    返回值至少含 ok / target / source；覆盖不达标时 build() 拒绝写 focus_pool.json。
    """
    if not target:
        return {"ok": True, "target": None, "source": "no_calendar"}
    try:
        cov = json.load(open(MEMBERS / "_coverage.json", encoding="utf-8"))
        if isinstance(cov, dict) and str(cov.get("date") or "")[:10] == target:
            keys = ("ok", "sectors_total", "sectors_covered", "sectors_missing",
                    "stocks_eligible", "stocks_on_target", "stocks_missing_count",
                    "stocks_skipped_count", "ratio", "suspend_ok")
            out = {k: cov.get(k) for k in keys if k in cov}
            out["ok"] = bool(cov.get("ok"))
            out["target"] = target
            out["source"] = "members/_coverage.json"
            return out
    except Exception:
        pass
    # 回退：旧数据没有 _coverage.json 时，按「所有行业 as_of 都到 target 且没有
    # covered=False 的行业」保守判定（min 口径，不是 max）。
    try:
        idx = json.load(open(MEMBERS / "_index.json", encoding="utf-8"))
        cur = _current_sector_codes()
        if cur:
            idx = {k: v for k, v in idx.items() if k in cur}
        ent = {k: v for k, v in idx.items() if isinstance(v, dict) and v.get("as_of")}
        if not ent:
            return {"ok": False, "target": target, "source": "members/_index.json"}
        bad = [k for k, v in ent.items()
               if str(v.get("as_of")) < target or v.get("covered") is False
               or (v.get("coverage_target") and v.get("covered") is not True)]
        return {"ok": not bad, "target": target, "source": "members/_index.json",
                "sectors_total": len(ent), "sectors_covered": len(ent) - len(bad),
                "sectors_missing": bad[:50]}
    except Exception:
        return {"ok": False, "target": target, "source": "none"}


def related_codes() -> set[str]:
    """持仓 + 自选：卖点排序时优先，保证「自己手里的票破位」一定看得见。"""
    out: set[str] = set()
    try:
        import watchstore
        out |= {c for c, _ in watchstore.items()}
    except Exception:
        pass
    try:
        import store
        out |= set(store.codes())
    except Exception:
        pass
    try:
        from config import universe
        out |= {c for c, _ in universe.watch_items()} | set(universe.hold_codes())
    except Exception:
        pass
    return out


def collect() -> tuple[dict[str, dict], int]:
    """扫 124 个行业快照 → 按 code 去重（同一只股票可能挂在多个行业下）。

    返回 (code → 主记录, members 原始行数)。主记录取信号日最新的一条，
    industries 保留它出现的全部行业名，供前端展示归属。
    """
    bag: dict[str, list[tuple[str, dict]]] = {}
    total_rows = 0
    for f in sorted(MEMBERS.glob("pt*.json")):
        try:
            d = json.load(open(f, encoding="utf-8"))
        except Exception:
            continue
        ind = d.get("name") or f.stem
        for m in d.get("members") or []:
            code = m.get("code")
            if not code:
                continue
            total_rows += 1
            bag.setdefault(code, []).append((ind, m))

    out: dict[str, dict] = {}
    for code, entries in bag.items():
        entries.sort(key=lambda e: (e[1].get("sig_date") or "",
                                    e[1].get("quality") or 0), reverse=True)
        row = dict(entries[0][1])
        seen, inds = set(), []
        for ind, _ in entries:
            if ind and ind not in seen:
                seen.add(ind)
                inds.append(ind)
        row["industries"] = inds
        out[code] = row
    return out, total_rows


def break_pct(m: dict) -> float:
    """卖点破位幅度：现价相对 60 日最低收盘关键点的偏离（负值越深破得越狠）"""
    p, c = m.get("pivot"), m.get("close")
    if not p or not c:
        return 0.0
    return c / p - 1


def pick(by_code: dict[str, dict], cut: str | None, related: set[str],
         buy_limit: int, sell_limit: int) -> dict:
    buys, sells = [], []
    for m in by_code.values():
        # 当日 K 未到（连续 2 次取不到、已按上限 skipped）的股票不参与当日信号，
        # 避免拿 T-1 的旧 K 伪装成当日候选；它们的 K 线页面照常展示。
        if m.get("stale"):
            continue
        sig, dt = m.get("sig"), m.get("sig_date") or ""
        if not sig or not dt or (cut and dt < cut):
            continue
        if sig == "buy" and m.get("stage") in BUY_STAGES and m.get("grade") in BUY_GRADES:
            buys.append(m)
        elif sig == "sell":
            sells.append(m)

    # 买点：质量分主序，同分按信号日、RS60；卖点：相关标的优先，其次新鲜度、破位深度
    buys.sort(key=lambda m: (m.get("sig_date") or "", m.get("rs60") or -999), reverse=True)
    buys.sort(key=lambda m: m.get("quality") or 0, reverse=True)
    sells.sort(key=lambda m: (m.get("sig_date") or "", -abs(break_pct(m))), reverse=True)
    sells.sort(key=lambda m: 1 if m.get("code") in related else 0, reverse=True)
    return {
        "buys": buys[:buy_limit], "sells": sells[:sell_limit],
        "buy_candidates": len(buys), "sell_candidates": len(sells),
    }


def to_row(m: dict, related: set[str]) -> dict:
    """字段对齐前端 signalRows() / renderSignalTable() 的 13 列。

    price / vol_ratio 由 enrich() 用真实信号回填；抓不到时留空显示「—」，不编数。
    """
    code = m["code"]
    inds = m.get("industries") or []
    return {
        "code": code,
        "name": m.get("name") or code,
        "type": m.get("sig"),
        "date": m.get("sig_date"),
        "stage": m.get("stage"),
        "stage_name": STAGE_NAME.get(m.get("stage")),
        "sub": m.get("sub"),
        "pivot": m.get("pivot"),
        "price": None,
        "vol_ratio": None,
        "quality": m.get("quality"),
        "grade": m.get("grade"),
        "stop": m.get("stop"),
        "close": m.get("close"),
        "chg": m.get("chg"),
        "rs60": m.get("rs60"),
        "dist52": m.get("dist52"),
        "dev250": m.get("dev250"),
        "slope_5w": m.get("slope_5w"),
        "industry": inds[0] if inds else None,
        "industries": inds,
        "related": code in related,
        "n_sig": 1,                       # 新池按股票去重，不再展示历史 ×N 角标
        "sig_dates": [m.get("sig_date")],
        "source": "focus_pool",
    }


def _need_chart(code: str, as_of: str | None) -> bool:
    p = CHARTS / f"{code}.json"
    if not p.exists():
        return True
    try:
        d = json.load(open(p, encoding="utf-8"))
        dates = d.get("dates") or []
        if not dates or (as_of and dates[-1] < as_of):
            return True
        # 日期最新也可能埋着复权断层：除权后上游 qfq 整体重算历史，
        # 缓存只追加尾部会造成「断崖式割裂」，必须整段重建。
        from engines.chart import fq_break_date
        return bool(fq_break_date(dates, d.get("bars") or [], code=code))
    except Exception:
        return True


def enrich(items: list[dict], as_of: str | None) -> tuple[int, int]:
    """对入选股票批量抓一次日 K：回填精确信号字段 + 补齐图表缓存。

    fetch_kline 内部并发（60 只约 1 秒），单只失败不影响其它；
    已有且最新的图表缓存不覆盖，避免用新浪不复权数据盖掉旧的前复权快照。
    """
    codes = [x["code"] for x in items]
    if not codes:
        return 0, 0
    src = TencentSource(verbose=False)
    try:
        bench_rows = src.fetch_kline([BENCH], limit=KLINE_LIMIT).get(BENCH) or []
        bench = {r["date"]: r["close"] for r in bench_rows}
        bars = src.fetch_kline(codes, limit=KLINE_LIMIT)
    finally:
        src.close()

    names = {x["code"]: x["name"] for x in items}
    sig_idx: dict[str, dict[str, dict]] = {}
    last_idx: dict[str, dict] = {}     # 与 charts/<code>.json 的 last 完全同源
    CHARTS.mkdir(parents=True, exist_ok=True)
    for code, rows in bars.items():
        if not rows or len(rows) < 270:
            continue
        try:
            series = compute_series(rows, bench, keep=len(rows))
            if not series:
                continue
            pivots, sigs = scan(rows, series)
            sig_idx[code] = {s["date"]: s for s in sigs}
            # 腾讯 qfq 在除权切换日会返回「前段旧因子 + 后段新因子」的拼接数据，
            # 检出断层就跳过本次图表覆盖与阶段回填，交给 jobs/rebuild_chart_fq 重建。
            from engines.chart import fq_break_date as _fq_break
            if _fq_break([r["date"] for r in rows],
                         [[r.get("open"), r.get("close"), r.get("low"), r.get("high")]
                          for r in rows], code=code):
                log(f"  [warn] {code} 上游复权断层，跳过图表覆盖与阶段回填")
                continue
            d = chart_payload(code, names.get(code) or code, rows, series, pivots, sigs)
            if d.get("last"):
                last_idx[code] = d["last"]
            if _need_chart(code, as_of):
                tmp = CHARTS / f"{code}.json.tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(d, f, ensure_ascii=False, separators=(",", ":"))
                os.replace(tmp, CHARTS / f"{code}.json")
        except Exception as e:
            log(f"  [warn] {code} 图表/信号重算失败：{type(e).__name__}: {e}")

    filled = 0
    for it in items:
        s = (sig_idx.get(it["code"]) or {}).get(it["date"])
        last = last_idx.get(it["code"])
        if not s and not last:
            continue
        if s:
            for k in ("price", "vol_ratio", "quality", "grade", "stop", "pivot", "status"):
                if s.get(k) is not None:
                    it[k] = s[k]
        # 阶段/细分态/当日涨幅/收盘价统一取自详情图表同一份 last，
        # 避免关注列表来自 members 快照、详情来自 klines 缓存而互相打架。
        if last:
            for k in ("stage", "sub", "chg", "close", "confirmed"):
                if last.get(k) is not None:
                    it[k] = last[k]
            if last.get("stage") is not None:
                it["stage_name"] = STAGE_NAME.get(last["stage"])
        filled += 1
    return filled, len(bars)


def build(no_warm: bool = False, buy_limit: int = BUY_LIMIT,
          sell_limit: int = SELL_LIMIT, max_buy: int = MAX_BUY_LIMIT) -> dict:
    """一次算出到 max_buy 为止的全部买点候选，再按 buy_limit 切成 items / items_ext。

    enrich 必须覆盖两份：扩展候选同样要有精确触发价、量比和图表缓存，用户把档位
    调到 100 时，后 40 只点开不能是空白图。切分放在回填重排之后，避免回填的精确
    质量分把 60/80/100 的边界搞乱。
    """
    t0 = time.time()
    max_buy = max(buy_limit, max_buy)
    cut = window_start()
    as_of = market_date()
    sig_as_of = members_as_of()
    # 新鲜度守卫（2026-12-30 / 12-31 连续两日线上事故）：
    #   ⑥ 的成分股快照若仍停在 T-1（15:30 指数日K未落定 → 全部 cached 跳过），
    #   ⑦ 绝不能用 T-1 信号写一份 date=今天 的关注池：那样前端与 ⑩ 都会把
    #   「信号还在昨天」误报成「今日无买点」。宁可拒绝写入（exit 2，保留旧池）
    #   并交给 focus_retry 自动补跑，也不能假装今天有数据。
    target = None
    try:
        from scheduler import calendar as cal
        target = cal.expected_eod_date().isoformat()
    except Exception as e:                    # noqa: BLE001
        log(f"[warn] 交易日历不可用（{type(e).__name__}: {e}），跳过关注池新鲜度守卫")
    if target and (not sig_as_of or sig_as_of < target):
        raise RuntimeError(
            f"成分股信号截至 {sig_as_of or '未知'}，落后于交易日历目标 {target}；"
            f"拒绝写入 focus_pool.json（先落定日K并重跑 jobs.fetch_members --all）")
    cov = coverage_summary(target) if target else {"ok": True, "target": None}
    if target and not cov.get("ok"):
        _bad = ",".join(str(x) for x in (cov.get("sectors_missing") or [])[:8])
        raise RuntimeError(
            f"成分股逐只覆盖未达标（{cov.get('stocks_on_target', '-')}/{cov.get('stocks_eligible', '-')}"
            f" 到 {target}，未达标行业 {cov.get('sectors_total', '-')}-{cov.get('sectors_covered', '-')}"
            f"{('：' + _bad) if _bad else ''}）；拒绝写入 focus_pool.json，"
            f"等 ⑥ 逐只补齐后再汇总")
    related = related_codes()
    by_code, rows_total = collect()
    if not by_code:
        raise RuntimeError("members 快照为空，先跑 python -m jobs.fetch_members --all --force")

    picked = pick(by_code, cut, related, max_buy, sell_limit)
    buys_all, sells = picked["buys"], picked["sells"]
    all_rows = [to_row(m, related) for m in buys_all + sells]
    log(f"[关注池] 成分股快照 {rows_total} 行 → 去重 {len(by_code)} 只 · "
        f"近 {WINDOW_DAYS} 个交易日自 {cut} · 信号截至 {sig_as_of}（大盘 {as_of}）")
    log(f"[关注池] 候选：买点 {picked['buy_candidates']} 只 / "
        f"卖点 {picked['sell_candidates']} 只 → 默认入选 买点 {min(buy_limit, len(buys_all))} + "
        f"卖点 {len(sells)} · 扩展候选买点 {max(0, len(buys_all) - buy_limit)} 只")

    warmed = {"quotes": 0, "matched": 0}
    if not no_warm and all_rows:
        try:
            matched, quotes = enrich(all_rows, as_of)
            warmed = {"quotes": quotes, "matched": matched}
            log(f"[关注池] 行情回填 {matched}/{len(all_rows)} 只 · 取到 K 线 {quotes} 只")
            # 回填的是本次重算的精确质量分（与右侧图表同源，实测与 members 差 -1~+3 分）。
            # 按它重排买点，保证「质量分排序」和列表里显示的分数是同一个数；卖点顺序不动。
            buy_rows = sorted((x for x in all_rows if x["type"] == "buy"),
                              key=lambda x: x.get("quality") or 0, reverse=True)
            sell_rows = [x for x in all_rows if x["type"] == "sell"]
            all_rows[:] = buy_rows + sell_rows
        except Exception as e:
            log(f"[warn] 行情回填整批失败（不影响列表）：{type(e).__name__}: {e}")

    buy_rows = [x for x in all_rows if x["type"] == "buy"]
    sell_rows = [x for x in all_rows if x["type"] == "sell"]
    items = buy_rows[:buy_limit] + sell_rows
    ext_items = buy_rows[buy_limit:]

    rules = {
        "window": f"近 {WINDOW_DAYS} 个交易日（沪深300 交易日历，自 {cut}）",
        "buy": f"买点：阶段 S1/S2 + A/B 档 + 质量分降序，Top {buy_limit}"
               f"（用户可选 {' / '.join(str(c) for c in focus_config.CHOICES)}，候选已预热到 {max_buy}）",
        "sell": f"卖点：持仓/自选优先 → 信号日 → 破位幅度，Top {sell_limit}（卖点无质量分/档位）",
        "engine": "温斯坦 9 细分态 + 利弗莫尔前 60 日关键点（量≥1.3×MA50，100 分质量分）",
        "source": "东财申万 BK 全量成分股 → members 阶段快照",
    }
    now = datetime.now().isoformat(timespec="seconds")
    out = {
        "date": as_of,
        "generated_at": now,
        "signals_as_of": sig_as_of,
        "universe": len(by_code),
        "scanned_rows": rows_total,
        "window_from": cut,
        "rules": rules,
        "counts": {
            "buy_candidates": picked["buy_candidates"],
            "sell_candidates": picked["sell_candidates"],
            "buy": len(buy_rows[:buy_limit]), "sell": len(sell_rows),
            "buy_ext": len(ext_items), "picked": len(items),
        },
        "warmed": warmed,
        "meta": {
            "date": as_of, "signals_as_of": sig_as_of, "universe": len(by_code),
            "picked": len(items), "buy": len(buy_rows[:buy_limit]), "sell": len(sell_rows),
            "window_from": cut, "window_days": WINDOW_DAYS, "generated_at": now,
            "buy_limit": buy_limit, "buy_limit_choices": list(focus_config.CHOICES),
            "buy_ext": len(ext_items), "rules": rules,
            "coverage": cov,
        },
        "items": items,
        "items_ext": ext_items,
    }
    SNAP.mkdir(parents=True, exist_ok=True)
    tmp = OUT.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, OUT)
    log(f"[关注池] → {OUT.name}（{os.path.getsize(OUT) / 1024:.1f} KB，"
        f"耗时 {time.time() - t0:.1f}s）")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="汇总全市场关注池")
    ap.add_argument("--no-warm", action="store_true", help="不抓行情、不预热图表缓存")
    ap.add_argument("--buy", type=int, default=BUY_LIMIT, help="买点默认入选上限")
    ap.add_argument("--max-buy", type=int, default=MAX_BUY_LIMIT, help="含扩展候选的买点生成上限")
    ap.add_argument("--sell", type=int, default=SELL_LIMIT, help="卖点入选上限")
    a = ap.parse_args(argv)
    try:
        r = build(no_warm=a.no_warm, buy_limit=a.buy, sell_limit=a.sell,
                  max_buy=a.max_buy)
    except RuntimeError as e:
        print(f"[FAIL] {e}", flush=True)
        return 2
    print(json.dumps(r["counts"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
