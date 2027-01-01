"""每日自动抓取（替代手工调 MCP + ingest_raw）

流程：
    1. 先抓 5 个指数 → 用最新交易日作为本次 target_date（自动跳过周末/节假日）
    2. 全量标的（指数 + 124 行业 + 自选 + 持仓 + 信号池）逐批抓取
       · 库里没有的 → 全量 500 根
       · 已有但落后 → 增量 60 根
       · 已是最新 → 跳过
    3. 按日期并集合并进 data/raw/klines.json（分段/增量抓取必需，不能整体覆盖）
    4. 抓市场情绪 → data/raw/sentiment.json

用法：
    python -m jobs.fetch_daily                 # 正常每日增量
    python -m jobs.fetch_daily --force         # 忽略最新判断，全部重抓最近 60 根
    python -m jobs.fetch_daily --only sh000001,sh000688
    python -m jobs.fetch_daily --limit 500 --no-sentiment
    python -m jobs.fetch_daily --sentiment-only  # 只补抓市场情绪（EOD ①′ 用）
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import env_loader  # noqa: E402
env_loader.load_env()

from config import universe
from datasource import get_source
from jobs import coverage

from data_paths import DATA_DIR
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RAW = os.path.join(DATA_DIR, "raw")
KLINE_FILE = os.path.join(RAW, "klines.json")
SENTIMENT_FILE = os.path.join(RAW, "sentiment.json")
LOG_DIR = os.path.join(DATA_DIR, "logs")

FULL_LIMIT = 500   # 新标的：一次拿够 276+ 根计算窗口
INC_LIMIT = 60     # 已有标的：只补最近缺口


def log(msg, fh=None):
    line = f"[{datetime.now():%H:%M:%S}] {msg}"
    print(line, flush=True)
    if fh:
        fh.write(line + "\n")
        fh.flush()


def load_store() -> dict[str, list[dict]]:
    """读取现有 K 线，并就地做一次格式迁移（旧数据字段是 last，新格式是 close）"""
    if not os.path.exists(KLINE_FILE):
        return {}
    from datasource.base import normalize_nodes
    try:
        raw = json.load(open(KLINE_FILE, encoding="utf-8"))
    except Exception:
        return {}
    store = {}
    for code, v in raw.items():
        nodes = v.get("nodes") if isinstance(v, dict) else v
        bars = normalize_nodes(nodes or [])
        if bars:
            store[code] = bars
    return store


def merge(store: dict, incoming: dict) -> int:
    """按日期并集合并，返回新增或更新的标的数"""
    changed = 0
    for code, bars in incoming.items():
        if not bars:
            continue
        if code not in store:
            store[code] = bars
            changed += 1
            continue
        byd = {b["date"]: b for b in store[code]}
        before = len(byd)
        for b in bars:
            byd[b["date"]] = b
        if len(byd) != before:
            store[code] = [byd[d] for d in sorted(byd)]
            changed += 1
    return changed


def save_store(store: dict):
    os.makedirs(RAW, exist_ok=True)
    payload = {c: {"nodes": bars} for c, bars in store.items()}
    tmp = KLINE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, KLINE_FILE)


def market_date_of(store: dict) -> str | None:
    """零联网取最新交易日：与 build_snapshot 同口径，看指数末根。"""
    ds = [store[c][-1]["date"] for c in universe.INDEX_META if store.get(c)]
    return max(ds) if ds else None


def current_sentiment_date() -> str | None:
    try:
        return (json.load(open(SENTIMENT_FILE, encoding="utf-8")) or {}).get("date")
    except Exception:
        return None


def fetch_sentiment_with_retry(src, market_date: str | None, fh) -> tuple[bool, dict | None]:
    """抓市场情绪：校验 qdate 必须等于最新交易日，失败有限重试，绝不写入落后数据。

    东财接口熔断时旧实现只打一条日志就放过，sentiment.json 会停在前一交易日，
    build_snapshot 再把它原样写进 market.json，前端「市场统计」就悄悄显示昨天的数。
    """
    for attempt in range(1, 4):
        try:
            s = src.fetch_sentiment()
            if market_date and s.get("date") != market_date:
                raise RuntimeError(f"情绪日期 {s.get('date')} 与最新交易日 {market_date} 不一致")
            s["fetched_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            json.dump(s, open(SENTIMENT_FILE, "w", encoding="utf-8"),
                      ensure_ascii=False, indent=1)
            log(f"   上涨 {s['up']} / 下跌 {s['down']} / 涨停 {s['limit_up']} / "
                f"跌停 {s['limit_down']} → {SENTIMENT_FILE}", fh)
            return True, s
        except Exception as e:
            log(f"   [warn] 情绪抓取第 {attempt}/3 次失败：{type(e).__name__}: {e}", fh)
            if attempt < 3:
                time.sleep(2)
    log("   [error] 情绪抓取未成功，保留原有 sentiment.json（快照将标记数据滞后）", fh)
    return False, None


def _pool_coverage(store: dict, codes: list[str], market_date: str, fh,
                   skipped: set[str] | None = None) -> dict:
    """逐只核对股票池当日日 K 覆盖（指数由 EOD 门口单独把关，不计入本口径）。

    旧链路「用日历把 market_date 推上去」之后不逐只核对：个别股票仍停在 T-1
    也会被当成齐了。现在写 raw/coverage.json：剔除全天停牌后 100% 到目标日才放行；
    连续 2 次未取到的长尾股（skipped）仅在 ≤EOD_SKIP_MAX 只且 ≤比例上限时跳过。
    全天停牌按 Tushare suspend_d 剔除（盘中临停不剔），名单不可用时保守不剔。
    """
    stocks = [c for c in codes if c not in universe.INDEX_META
              and not str(c).startswith(("pt", "bj"))]
    ignore = {c for c in codes if str(c).startswith("bj")}
    last_dates = {}
    for c in stocks:
        bars = store.get(c) or []
        last_dates[c] = str(bars[-1].get("date") or "") if bars else None
    suspended, suspend_ok = set(), True
    if any(d is not None and (not d or d < market_date) for d in last_dates.values()):
        suspended, suspend_ok = coverage.suspend_full_day(market_date)
        log(f"   停牌名单（{market_date} 全天）：{len(suspended)} 只 · Tushare "
            f"{'可用' if suspend_ok else '不可用（保守不剔除）'}", fh)
    payload = coverage.compute(last_dates, market_date, suspended=suspended, ignore=ignore,
                               skipped=skipped)
    payload.update({"date": market_date, "scope": "pool", "suspend_ok": suspend_ok,
                    "suspend_source": "tushare.suspend_d"})
    coverage.write_pool(payload)
    return payload


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="每日行情抓取")
    ap.add_argument("--force", action="store_true", help="忽略最新判断，全部重抓")
    ap.add_argument("--only", default="", help="只抓指定代码，逗号分隔")
    ap.add_argument("--limit", type=int, default=0, help="覆盖抓取根数")
    ap.add_argument("--no-sentiment", action="store_true", help="跳过市场情绪")
    ap.add_argument("--sentiment-only", action="store_true",
                    help="只补抓市场情绪（不抓 K 线；已是最新交易日则秒退）")
    ap.add_argument("--no-pool", action="store_true", help="不含历史信号股池")
    args = ap.parse_args(argv)

    os.makedirs(LOG_DIR, exist_ok=True)
    log_path = os.path.join(LOG_DIR, f"fetch-{datetime.now():%Y-%m-%d}.log")
    fh = open(log_path, "a", encoding="utf-8")
    t0 = time.time()

    log("=" * 66, fh)
    log("每日抓取开始", fh)

    store = load_store()
    log(f"本地已有 {len(store)} 个标的", fh)

    codes = [c.strip() for c in args.only.split(",") if c.strip()] if args.only \
        else universe.all_codes(include_pool=not args.no_pool)
    # 双保险：即便调用方显式 --only 传了 pt 板块，也不许走腾讯源写进 klines.json。
    # 板块 K 线只由 fetch_sector_klines 从东财 BK 源更新，避免量纲断层复发。
    pt_codes = [c for c in codes if str(c).lower().startswith("pt")]
    if pt_codes:
        log(f"  跳过 {len(pt_codes)} 个 pt 板块（仅允许东财 BK 源更新）", fh)
        codes = [c for c in codes if c not in pt_codes]
    log(f"本次待更新标的 {len(codes)} 个", fh)

    src = get_source()
    try:
        # ---- 情绪补抓模式：EOD 在 ① 之后单独调一次，堵住东财熔断导致的日期滞后
        if args.sentiment_only:
            md = market_date_of(store)
            # 两边都停在旧日时不能用「相等」判最新（2026-12-30 事故）：
            # 指数未落当日 → sentiment.json 也留在 12-29 → ①′ 误判「已是最新」秒退。
            # 以真实交易日历为下界，确保当日情绪能被补抓进来。
            try:
                from scheduler import calendar as cal
                ed = cal.expected_eod_date().isoformat()
                if ed > (md or ""):
                    log(f"   指数日期 {md} 落后于交易日历 {ed}，情绪目标日推进至 {ed}", fh)
                    md = ed
            except Exception:
                pass
            log(f"仅补抓市场情绪 · 最新交易日 = {md}", fh)
            if md and current_sentiment_date() == md:
                log(f"   情绪已是最新交易日 {md}，跳过", fh)
                return 0
            ok, _ = fetch_sentiment_with_retry(src, md, fh)
            return 0 if ok else 1

        # ---- 第一步：先抓指数，确定最新交易日
        index_codes = list(universe.INDEX_META)
        log("① 抓取指数确定最新交易日 …", fh)
        # 阶段计算依赖 MA250（250 根）+ slope 回看，至少需要 276 根。
        # 全新安装时本地指数为空或只有 60 根，若仍按增量抓 60，compute_series
        # 永远算不出序列，build_snapshot 会把四大指数整块丢弃。
        # 因此对历史不足的指数改抓全量 500 根，够窗口的才走增量。
        need_full = [c for c in index_codes if len(store.get(c) or []) < 276]
        if need_full:
            log(f"   指数历史不足（{len(need_full)} 个），全量抓 {FULL_LIMIT} 根…", fh)
        idx_data = {}
        if need_full:
            idx_data.update(src.fetch_kline(need_full, limit=FULL_LIMIT) or {})
        rest = [c for c in index_codes if c not in need_full]
        if rest:
            idx_data.update(src.fetch_kline(rest, limit=INC_LIMIT) or {})
        merge(store, idx_data)
        missing_idx = [c for c in index_codes if not idx_data.get(c)]
        if missing_idx:
            log(f"   [warn] 指数未取回 {len(missing_idx)}/{len(index_codes)}：{','.join(missing_idx)}", fh)
        market_date = max((bars[-1]["date"] for bars in idx_data.values()), default=None)
        if not market_date:
            # 绝不静默回退到全库旧日期：否则个股与情绪都停在上一交易日，整站看似正常实则滞后
            log("   [error] 指数全部未取到，拒绝沿用本地旧日期继续推进", fh)
            return 1
        # 盘后指数源偶尔晚于个股/情绪落当日（2026-12-30 15:30 实证：腾讯指数 day
        # 仍是 12-29、东财情绪已出 12-30）。若只认指数末根，110 只标的会被全判
        # 「已最新跳过」，当日情绪又被日期守卫拒写，①′ 因两边同为 12-29 秒退，
        # 整日行情断档。以真实交易日历为下界推进目标日，指数滞后不再拖垮全市场。
        try:
            from scheduler import calendar as cal
            expected_date = cal.expected_eod_date().isoformat()
            if expected_date > market_date:
                log(f"   [warn] 指数末根 {market_date} 落后于交易日历 {expected_date}，"
                    f"按 {expected_date} 推进增量与情绪校验", fh)
                market_date = expected_date
        except Exception as e:  # noqa: BLE001
            log(f"   [warn] 交易日历校验不可用，沿用指数末根 {market_date}：{e}", fh)
        log(f"   最新交易日 = {market_date}", fh)

        # ---- 第二步：其余标的按需更新
        todo_full, todo_inc, skip = [], [], []
        for c in codes:
            if c in index_codes:
                continue
            bars = store.get(c)
            if not bars:
                todo_full.append(c)
            elif args.force or not market_date or bars[-1]["date"] < market_date:
                todo_inc.append(c)
            else:
                skip.append(c)
        log(f"② 待抓取：新标的 {len(todo_full)} · 增量 {len(todo_inc)} · 已最新跳过 {len(skip)}", fh)

        new_count = 0
        if todo_full:
            log(f"   全量抓取 {len(todo_full)} 个（{FULL_LIMIT} 根）…", fh)
            got = src.fetch_kline(todo_full, limit=args.limit or FULL_LIMIT)
            new_count += merge(store, got)
            log(f"   成功 {len(got)}/{len(todo_full)}", fh)
            missing = [c for c in todo_full if c not in got]
            if missing:
                log(f"   [warn] 未拿到：{','.join(missing[:12])}"
                    f"{' …共%d个' % len(missing) if len(missing) > 12 else ''}", fh)

        if todo_inc:
            log(f"   增量抓取 {len(todo_inc)} 个（{args.limit or INC_LIMIT} 根）…", fh)
            got = src.fetch_kline(todo_inc, limit=args.limit or INC_LIMIT)
            new_count += merge(store, got)
            log(f"   成功 {len(got)}/{len(todo_inc)}", fh)
            missing = [c for c in todo_inc if c not in got]
            if missing:
                log(f"   [warn] 未拿到：{','.join(missing[:12])}"
                    f"{' …共%d个' % len(missing) if len(missing) > 12 else ''}", fh)

        # ---- 第 2 次尝试（个别长尾股别拖住整批）：首轮仍停在目标日之前的已有
        # 历史个股（停牌/源未更新/漏返回），单独再补抓 1 次；仍缺的记入 skipped
        # 候选，交给逐只覆盖按上限（默认 ≤20 只且 ≤2%）决定能否跳过放行。
        pool_mode = not (args.only or args.no_pool)
        retry_still: set[str] = set()
        if pool_mode:
            def _ld(c: str) -> str:
                b = store.get(c) or []
                return str(b[-1].get("date") or "")[:10] if b else ""
            lag = [c for c in codes if c not in index_codes
                   and not str(c).startswith(("pt", "bj"))
                   and store.get(c) and _ld(c) < market_date]
            if lag:
                log(f"   第 2 次补抓 {len(lag)} 只未到 {market_date} 的个股……", fh)
                got2 = src.fetch_kline(lag, limit=args.limit or INC_LIMIT)
                new_count += merge(store, got2)
                retry_still = {c for c in lag if _ld(c) < market_date}
                log(f"   补抓后仍缺 {len(retry_still)} 只"
                    + (f"：{','.join(sorted(retry_still)[:12])}"
                       f"{' …' if len(retry_still) > 12 else ''}" if retry_still else ""), fh)

        # ---- 换手率增量（2026-11-28）：一次 clist 请求补当日 f8 到最新K线 ----
        # 腾讯源没有换手率字段，图表 tooltip 的换手率靠这份数据。
        # 失败只记日志、不中断 EOD；缺的那天前端会自动跳过不显示。
        try:
            from jobs import backfill_turnover as bt
            tr = bt.update_today(store, latest_date=market_date)
            log(f"   换手率增量：一次 clist 取回 {tr['fetched']} 只，写入 {tr['filled']} 根", fh)
        except Exception as e:
            log(f"   [warn] 换手率增量失败：{type(e).__name__}: {e}（不影响主流程）", fh)

        save_store(store)
        usable = sum(1 for v in store.values() if len(v) >= 276)
        log(f"③ 已写入 {KLINE_FILE}（{os.path.getsize(KLINE_FILE)/1048576:.1f} MB）"
            f" 标的 {len(store)} · 可用(≥276根) {usable} · 本次变更 {new_count}", fh)

        # ---- 逐只覆盖率（2027-01-01）：剔除全天停牌后必须 100% 到目标日才放行。
        # 不齐就整批停手 return 3（EOD 识别为「数据未齐」，等下次 5 分钟重试）。
        if args.only or args.no_pool:
            log("   部分抓取 / --no-pool，跳过股票池逐只覆盖率判定", fh)
        else:
            cov = _pool_coverage(store, codes, market_date, fh, skipped=retry_still)
            if cov.get("skipped"):
                log(f"   [SKIP] 连续 2 次未取到 {market_date} 日 K，按上限跳过 "
                    f"{cov['skipped_count']} 只：{','.join(cov['skipped'][:12])}"
                    f"（不计入分母、不参与当日信号；下轮仍会再抓）", fh)
            if not cov["ok"]:
                miss = cov["missing"]
                tag = "[ALERT] " if cov.get("below_alert") else ""
                extra = ""
                if cov.get("skip_rejected"):
                    lim = cov.get("skip_limits") or {}
                    extra = (f"；连续 2 次未取到 {len(miss)} 只，超过跳过上限"
                             f"（≤{lim.get('max_count')} 只且 ≤{lim.get('max_ratio', 0):.0%}），不放行")
                log(f"   {tag}[FAIL] 股票池日K覆盖未齐：{cov['on_target']}/{cov['eligible']}"
                    f"（全天停牌剔除 {len(cov['suspended'])} 只，缺 {len(miss)} 只："
                    f"{','.join(miss[:12])}{' …' if len(miss) > 12 else ''}）"
                    f"{'' if cov.get('suspend_ok') else '；停牌名单不可用，未剔除任何股票'}；"
                    f"覆盖率 {cov['ratio']:.2%}，整批停手等下次重试{extra}", fh)
                return 3
            log(f"   逐只覆盖达标：{cov['on_target']}/{cov['eligible']} 到 {market_date}"
                f"（全天停牌剔除 {len(cov['suspended'])} 只，无历史 {len(cov['no_history'])} 只"
                + (f"，跳过 {cov['skipped_count']} 只" if cov.get("skipped") else "") + "）", fh)

        # ---- 第三步：市场情绪
        sentiment_ok = False
        if not args.no_sentiment:
            log("④ 抓取市场情绪 …", fh)
            sentiment_ok, _ = fetch_sentiment_with_retry(src, market_date, fh)

        cost = time.time() - t0
        log(f"完成，耗时 {cost:.1f}s · 接口调用 {src.client.call_count if hasattr(src, 'client') else '-'} 次", fh)
        return 0 if (new_count or sentiment_ok) else 1
    finally:
        src.close()
        fh.close()


if __name__ == "__main__":
    sys.exit(main())
