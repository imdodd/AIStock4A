"""行业成分股阶段快照（板块 → 个股的下钻数据）

做什么：
    对每个申万二级行业，取其成分股 → 抓日 K → 跑温斯坦 9 细分态 → 汇总成
    「这个行业里哪些股票处在哪个阶段」，供前端「点行业 → 看成分股」使用。

为什么单独一个任务：
    行业级阶段只看板块指数，回答不了「这个行业里买哪只」。
    温斯坦方法的标准动作是「先选强势行业，再在强势行业里选强势股」，
    这一步就是把行业拆成个股。

数据源（2026-11-08 切换）：
    成分股  datasource/eastmoney_members.py → 东财申万 496 个 BK 的全量成分股，
            按 flow_sector_map.json 反查汇总到本地 124 个 pt（exact + 细分 parent），
            覆盖科创板/北交所/次新股；无候选行业才回退腾讯 pt 板块。
    日 K    datasource/tencent.py（腾讯公开接口，无需授权，可无人值守跑）。
            北交所 bj* 腾讯目前只回 1 根 K 线，无法算 MA250，直接计入
            insufficient 并跳过请求，不写空数据。

用法（在 server/ 目录下）：
    python -m jobs.fetch_members --all               # 全部 124 个行业
    python -m jobs.fetch_members --stages 1,2        # 只跑 S1/S2 家族（复盘重点）
    python -m jobs.fetch_members --sectors pt01801081,pt01801015
    python -m jobs.fetch_members --all --force       # 忽略当日缓存强制重算

产出：
    data/snapshot/members/{ptcode}.json   每个行业的成分股阶段明细
    data/snapshot/members/_index.json     行业级索引（行数、分布、更新时间）
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datasource.tencent import TencentSource
from engines.stage import compute_series, confirmed_sub, STAGE_NAME
from engines.pivot import scan

from data_paths import DATA_DIR
from jobs import coverage as cov_mod
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RAW = os.path.join(DATA_DIR, "raw")
SNAP = os.path.join(DATA_DIR, "snapshot")
MEMBERS = os.path.join(SNAP, "members")

# 算 MA250 需要 250 根 + 斜率回看 25 根，420 根留有足够余量
KLINE_LIMIT = 420
BENCH = "sh000300"


def load_bench(src: TencentSource) -> dict[str, float]:
    """沪深300 收盘序列，作为 RS60 的基准与 ⑥ 断点续跑的 as_of 锚点。

    优先复用 ① 落盘的 raw/klines.json（同源、零网络）：15:30 腾讯/新浪指数
    日 K 落定偶发晚于个股与情绪，若 ⑥ 二次实时请求只拿到 T-1，则 as_of
    落后 → 全部行业命中 [cached] 跳过 → ⑦ 汇总出的关注池仍停在昨天
    （2026-12-30 线上「大盘已 12-30、关注池 signals_as_of 仍 12-29」即此链）。
    仅当本地缺失或落后于交易日历应落定日时，才回退实时抓取补齐。
    """
    out: dict[str, float] = {}
    try:
        raw = json.load(open(os.path.join(RAW, "klines.json"), encoding="utf-8"))
        for r in ((raw.get(BENCH) or {}).get("nodes") or []):
            if r.get("date") and r.get("close") is not None:
                out[r["date"]] = float(r["close"])
    except Exception:
        pass
    try:
        from scheduler import calendar as cal
        expected = cal.expected_eod_date().isoformat()
    except Exception:
        expected = ""
    if out and (not expected or max(out) >= expected):
        return out
    got = src.fetch_kline([BENCH], limit=KLINE_LIMIT)
    for r in (got.get(BENCH) or []):
        if r.get("date") and r.get("close") is not None:
            out[r["date"]] = float(r["close"])
    if not out:
        print("[warn] 沪深300 基准抓取失败，RS60 将退化为个股 60 日涨幅")
    return out


def analyze(rows, bench) -> dict | None:
    """单只股票：算阶段 + 最近一笔关键点信号"""
    if not rows or len(rows) < 270:
        return None
    series = compute_series(rows, bench, keep=len(rows))
    if not series:
        return None
    last = series[-1]
    _, sigs = scan(rows, series)
    sig = sigs[-1] if sigs else None
    prev_close = series[-2]["close"] if len(series) > 1 else last["close"]
    return {
        "close": round(last["close"], 2),
        "chg": round((last["close"] / prev_close - 1) * 100, 2),
        "stage": last["stage"],
        "sub": last["sub"],
        "sub_confirmed": confirmed_sub(series, 3),
        "rs60": last["rs60"],
        "dev30": last["dev30"],
        "dev250": last["dev250"],
        "slope_5w": last["slope_5w"],
        "dist52": last["dist52"],
        "chg20": last["chg20"],
        "ma250": last["ma250"],
        # 最近一笔关键点动作（买点/卖点），超过 40 个交易日就不再提示
        "sig": (sig["type"] if sig and _recent(sig["date"], last["date"], 40) else None),
        "sig_date": (sig["date"] if sig and _recent(sig["date"], last["date"], 40) else None),
        "pivot": (sig["pivot"] if sig else None),
        "stop": (sig.get("stop") if sig else None),
        "quality": (sig.get("quality") if sig else None),
        "grade": (sig.get("grade") if sig else None),
    }


def _recent(d1: str, d2: str, days: int) -> bool:
    """粗略判断 d1 是否在 d2 之前 days 个自然日内（同一交易日历下够用）"""
    try:
        from datetime import date
        y1, m1, dd1 = (int(x) for x in d1.split("-"))
        y2, m2, dd2 = (int(x) for x in d2.split("-"))
        return (date(y2, m2, dd2) - date(y1, m1, dd1)).days <= days * 1.5
    except Exception:
        return False


def build_sector(ptcode: str, meta: dict, src: TencentSource, bench, force=False,
                 target=None, suspended=None, suspend_ok=True) -> dict | None:
    """单行业成分股阶段快照 + 逐只覆盖度（covered / as_of / missing）。

    as_of 不再取板块内 max（一只到 T 整个板块就算齐），而是逐只核对：剔除全天
    停牌、次新/无历史后，全部应到股票都到 target 才算 covered；未达标时
    as_of 退回应到股票的最小末根日期，保证下游与补跑不会把它当「今日齐了」。
    """
    suspended = set(suspended or ())
    out_path = os.path.join(MEMBERS, f"{ptcode}.json")
    old = None
    if os.path.exists(out_path):
        try:
            old = json.load(open(out_path, encoding="utf-8"))
        except Exception:
            old = None
    # 断点续跑：只有「已到目标交易日 + 逐只覆盖达标」的快照才对同日重跑命中缓存。
    # 旧格式（无 covered/coverage_target）或未达标（有 missing）的一律重算，
    # 否则补跑命中 [cached] 后缺失成员永远不会被补齐（target 方案风险之三）。
    if not force and target and isinstance(old, dict):
        if (old.get("analyzed", 0) > 0 and old.get("covered") is True
                and old.get("coverage_target") == target and old.get("as_of") == target
                and not (old.get("skipped_count") or 0)):
            print(f"  [cached] 已是 {target} 且逐只覆盖达标，跳过")
            return old

    # 成分股以「东财 BK 全量」为准：腾讯 pt 板块没有科创板/北交所，
    # 且半导体只给 59 只（东财 188 只）。东财源失败才回退腾讯，保证不写空快照。
    members, member_source = [], "eastmoney"
    try:
        from datasource.eastmoney_members import sector_members as em_members
        members = em_members(ptcode)
    except Exception as e:                                    # 快照缺失/损坏
        print(f"  [warn] {ptcode} 东财成分股源失败：{e}")
    if not members:
        members = src.sector_members(ptcode)
        member_source = "tencent"
    if not members:
        print(f"  [skip] {meta.get('name', ptcode)}：接口无成分股")
        return None

    # 北交所 K 线源暂不支持（实测只回 1 根），不浪费请求，直接计入未分析
    unsupported = [m["code"] for m in members if m["code"].startswith("bj")]
    codes = [m["code"] for m in members if not m["code"].startswith("bj")]
    bars = src.fetch_kline(codes, limit=KLINE_LIMIT)
    if not bars:
        # 整批取不到：打印真实原因，不要写空快照覆盖掉旧数据。
        # 以前写死"多为接口限流"，DNS 失败/网络断连/上游空数据都报同一句，
        # 排查时会被误导去治限流而放过真正的网络问题。
        from datasource import tencent as _tx
        diag = _tx.last_kline_diag or {}
        tx = diag.get("tx") or "无记录"
        sina = diag.get("sina") or "无记录"
        mode = "新浪兜底" if diag.get("sina_only") else "腾讯主源"
        print(f"  [fail] {meta.get('name', ptcode)}：K 线一只都没取到（{len(codes)} 只，"
              f"{mode}）；腾讯={tx}；新浪={sina}。保留旧快照不覆盖。")
        return None

    unsupported_set = set(unsupported)
    old_codes = set()
    if isinstance(old, dict):
        try:
            old_codes = {str(m.get("code")) for m in (old.get("members") or []) if m.get("code")}
        except Exception:
            old_codes = set()

    # 第 2 次尝试：首轮仍停在 target 之前的成分股（拿到旧 K，或老股本次未返回）
    # 单独再补抓 1 次；仍缺的交给 compute 按上限决定能否跳过（默认 ≤20 只且 ≤2%），
    # 别让一两只长尾股把整个行业卡成未达标、进而拖住整批 EOD。
    if target:
        retry_codes = []
        for c in codes:
            b = bars.get(c)
            ld = str(b[-1].get("date") or "")[:10] if b else ""
            if (ld and ld < target) or (not b and c in old_codes):
                retry_codes.append(c)
        if retry_codes:
            try:
                got2 = src.fetch_kline(retry_codes, limit=KLINE_LIMIT) or {}
            except Exception:                # noqa: BLE001 补抓失败按未补齐处理
                got2 = {}
            patched = 0
            for c, nb in got2.items():
                if not nb:
                    continue
                ob = bars.get(c)
                if not ob or str(nb[-1].get("date") or "") >= str(ob[-1].get("date") or ""):
                    bars[c] = nb
                    patched += 1
            print(f"      第 2 次补抓 {len(retry_codes)} 只未到 {target} 的成员，更新 {patched} 只")

    rows_out, dist = [], {1: 0, 2: 0, 3: 0, 4: 0}
    insufficient = list(unsupported)
    ignore = set(unsupported)
    last_dates: dict[str, str | None] = {}
    for m in members:
        c = m["code"]
        if c in unsupported_set:
            last_dates[c] = None
            continue
        b = bars.get(c)
        r = analyze(b, bench)
        if r:
            dist[r["stage"]] += 1
            ld = str(b[-1].get("date") or "")
            row = dict(m, **r)
            if target and ld[:10] < target:
                row["stale"] = True           # 当日 K 未到：保留展示，但不参与当日信号
            rows_out.append(row)
            last_dates[c] = ld
            continue
        insufficient.append(c)
        if c in old_codes and (not b or len(b) < 270):
            # 旧快照算得出来的老股本次源没返回（或返回不足 270 根）→ 应到而未到，
            # 算缺失（缺失进 missing，不能当「无历史」从分母放过）
            last_dates[c] = ""
        else:
            # 无历史 / 不足 270 根（次新）/ 北交所不支持：不进分母
            last_dates[c] = None
            ignore.add(c)

    # 逐只覆盖度（2027-01-01 口径）：剔除全天停牌后 100% 到 target 才算 covered；
    # 连续 2 次未取到的长尾股仅在少数（≤20 只且 ≤2%）时按 skipped 放行。
    if target:
        skip_cand = {c for c, ld in last_dates.items()
                     if ld is not None and not (ld and ld[:10] >= target)}
        cov = cov_mod.compute(last_dates, target, suspended=suspended, ignore=ignore,
                              skipped=skip_cand)
        covered = bool(cov["ok"])
        as_of = target if covered else (cov.get("oldest") or target)
    else:                                      # 日历不可用：退回旧的末根最大值口径
        cov = {"ok": True, "eligible": None, "on_target": None, "ratio": None,
               "missing": [], "suspended": [], "no_history": [], "oldest": None,
               "skipped": [], "skip_rejected": False}
        covered = True
        as_of = max((r["date"] for b in bars.values() if b for r in b), default=None)

    # 默认排序：阶段优先（S2 → S1 → S3 → S4），同阶段按 RS60 降序
    rows_out.sort(key=lambda x: (x["stage"] not in (2, 1), x["stage"], -(x["rs60"] or -999)))

    payload = {
        "code": ptcode,
        "name": meta.get("name") or ptcode,
        "sector_stage": meta.get("stage"),
        "sector_sub": meta.get("sub"),
        "as_of": as_of,
        "coverage_target": target,
        "covered": covered,
        "eligible": cov.get("eligible"),
        "on_target": cov.get("on_target"),
        "covered_ratio": cov.get("ratio"),
        "missing": (cov.get("missing") or [])[:50],
        "missing_count": len(cov.get("missing") or []),
        "skipped": (cov.get("skipped") or [])[:50],
        "skipped_count": len(cov.get("skipped") or []),
        "skip_rejected": bool(cov.get("skip_rejected")),
        "suspended_count": len(cov.get("suspended") or []),
        "suspend_ok": bool(suspend_ok),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "member_source": member_source,
        "total": len(members),
        "analyzed": len(rows_out),
        "insufficient": len(insufficient),
        "unsupported_board": len(unsupported),
        "dist": {str(k): v for k, v in dist.items()},
        "members": rows_out,
    }
    # 原子写入 + 重试：Windows 上偶发文件被另一进程占用会抛 OSError 22，
    # 以前直接写目标文件会截断旧快照，还会让整个 124 行业的循环直接退出。
    os.makedirs(MEMBERS, exist_ok=True)
    tmp_path = out_path + ".tmp"
    for attempt in range(3):
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp_path, out_path)
            break
        except OSError as e:
            if attempt == 2:
                print(f"  [fail] {ptcode} 写入失败，保留旧快照：{e}")
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
                return None
            time.sleep(0.3 * (attempt + 1))
    return payload


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true", help="全部行业")
    ap.add_argument("--stages", default="", help="只跑指定阶段，如 1,2")
    ap.add_argument("--sectors", default="", help="指定行业代码，逗号分隔")
    ap.add_argument("--force", action="store_true", help="忽略当日缓存")
    args = ap.parse_args()

    sectors = json.load(open(os.path.join(SNAP, "sectors.json"), encoding="utf-8"))
    by_code = {s["code"]: s for s in sectors}

    if args.sectors:
        targets = [c.strip() for c in args.sectors.split(",") if c.strip()]
    elif args.stages:
        want = {int(x) for x in args.stages.split(",") if x.strip().isdigit()}
        targets = [s["code"] for s in sectors if s.get("stage") in want]
    elif args.all:
        targets = [s["code"] for s in sectors]
    else:
        # 默认只跑有交易价值的：S1 / S2 家族
        targets = [s["code"] for s in sectors if s.get("stage") in (1, 2)]

    print(f"[members] 目标行业 {len(targets)} 个")
    src = TencentSource(verbose=True)
    bench = load_bench(src)
    print(f"  基准沪深300：{len(bench)} 个交易日")

    as_of = max(bench) if bench else None
    # 新鲜度守卫（2026-12-30 / 12-31 连续两日线上事故）：
    #   15:30 抓数时沪深300 当日日K 常未落定（12-28 直到 16:22 才落定），
    #   若 bench 末根停在 T-1，as_of 就落后 → 下方 build_sector 全部命中
    #   [cached] 已是 T-1 → ⑦ 用 T-1 信号装当日壳 → ⑩ 按当日过滤后发
    #   「今日无买点」。宁可显式失败（exit 2）交给 focus_retry 自动补跑，
    #   也不静默产出旧信号、更不改写 _index.json。
    target = None
    try:
        from scheduler import calendar as cal
        target = cal.expected_eod_date().isoformat()
    except Exception as e:                    # noqa: BLE001
        print(f"  [warn] 交易日历不可用（{type(e).__name__}: {e}），跳过新鲜度守卫")
    if target and (not as_of or as_of < target):
        print(f"[FAIL] 沪深300 基准末根 {as_of or '缺失'} 落后于交易日历目标 {target}："
              f"当日日K未落定，跳过本次成分股重算，保留旧快照（不改写 _index.json）；"
              f"落定后重跑 fetch_members --all 与 build_focus_pool")
        return 2

    # 当日全天停牌名单（Tushare suspend_d，一次调用覆盖全市场）。
    # 失败 → 不剔除任何股票（保守）：停牌股会进 missing、覆盖率不达标，继续等下次重试。
    suspended, suspend_ok = set(), True
    if target:
        suspended, suspend_ok = cov_mod.suspend_full_day(target)
        print(f"  停牌名单（{target} 全天）：{len(suspended)} 只 · Tushare "
              f"{'可用' if suspend_ok else '不可用（保守不剔除，停牌股会算缺失）'}")

    index = {}
    idx_path = os.path.join(MEMBERS, "_index.json")
    if os.path.exists(idx_path):
        try:
            index = json.load(open(idx_path, encoding="utf-8"))
        except Exception:
            index = {}
    if args.all and isinstance(index, dict):
        # 全量运行顺手清掉已不在 sectors.json 里的历史行业残留：
        # 下游 members_as_of 取 min，残留旧 as_of 会把整体信号日永远拖在旧日期。
        _keep = {s["code"] for s in sectors}
        index = {k: v for k, v in index.items() if k in _keep}

    t0 = time.time()
    ok = 0
    for n, code in enumerate(targets, 1):
        meta = by_code.get(code, {})
        print(f"[{n}/{len(targets)}] {meta.get('name', code)} ({code}) stage={meta.get('stage')}")
        try:
            p = build_sector(code, meta, src, bench, args.force, target,
                             suspended=suspended, suspend_ok=suspend_ok)
        except Exception as e:                # 单个行业异常不能拖垮整批
            print(f"      [error] {code} 计算异常，跳过：{type(e).__name__}: {e}")
            p = None
        if not p:
            continue
        ok += 1
        index[code] = {
            "name": p["name"], "sector_stage": p["sector_stage"], "sector_sub": p["sector_sub"],
            "as_of": p["as_of"], "covered": bool(p.get("covered")),
            "coverage_target": p.get("coverage_target"),
            "eligible": p.get("eligible"), "on_target": p.get("on_target"),
            "covered_ratio": p.get("covered_ratio"),
            "missing_count": p.get("missing_count", 0),
            "skipped_count": p.get("skipped_count", 0),
            "total": p["total"], "analyzed": p["analyzed"],
            "member_source": p.get("member_source"),
            "unsupported_board": p.get("unsupported_board", 0),
            "dist": p["dist"], "updated": p["generated_at"],
        }
        print(f"     成分 {p['total']}（{p.get('member_source')}）· 可分析 {p['analyzed']}"
              f" · 无历史/不支持 {p['insufficient']} · 覆盖 {p.get('on_target')}/{p.get('eligible')}"
              f" · 分布 {p['dist']}")

    os.makedirs(MEMBERS, exist_ok=True)
    with open(idx_path, "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, separators=(",", ":"))

    # 全市场逐只覆盖总览（只有 --all 才写，子集运行不算总账）
    rc = 0
    if target:
        def _sec_ready(c: str) -> bool:
            e = index.get(c) or {}
            return bool(e.get("covered")) and e.get("coverage_target") == target \
                and e.get("as_of") == target

        if args.all:
            sectors_missing = [s["code"] for s in sectors if not _sec_ready(s["code"])]
            elig = sum(int((index.get(c) or {}).get("eligible") or 0)
                       for c in targets if (index.get(c) or {}).get("coverage_target") == target)
            on_t = sum(int((index.get(c) or {}).get("on_target") or 0)
                       for c in targets if (index.get(c) or {}).get("coverage_target") == target)
            miss_stocks: list[str] = []
            skip_stocks: list[str] = []
            for c in targets:
                try:
                    p = json.load(open(os.path.join(MEMBERS, f"{c}.json"), encoding="utf-8"))
                    if p.get("coverage_target") == target:
                        miss_stocks.extend(p.get("missing") or [])
                        skip_stocks.extend(p.get("skipped") or [])
                except Exception:
                    pass
            cov_ok = not sectors_missing
            market = {
                "date": target, "scope": "market", "ok": cov_ok,
                "sectors_total": len(sectors), "sectors_covered": len(sectors) - len(sectors_missing),
                "sectors_missing": sectors_missing[:50],
                "stocks_eligible": elig, "stocks_on_target": on_t,
                "stocks_missing": sorted(miss_stocks)[:100],
                "stocks_missing_count": len(miss_stocks),
                "stocks_skipped": sorted(set(skip_stocks))[:100],
                "stocks_skipped_count": len(set(skip_stocks)),
                "ratio": round(on_t / elig, 4) if elig else 1.0,
                "suspend_ok": bool(suspend_ok), "suspended_count": len(suspended),
                "generated_at": datetime.now().isoformat(timespec="seconds"),
            }
            cov_mod.write_market(market)
            rc = 0 if cov_ok else 3
            print(f"[done] {ok}/{len(targets)} 个行业，用时 {time.time() - t0:.1f}s · "
                  f"逐只覆盖 {on_t}/{elig}（{market['ratio']:.2%}）· 未达标行业 {len(sectors_missing)} 个"
                  + ("" if cov_ok else " → 覆盖率未达 100%，整批停手等下次重试"))
            if sectors_missing:
                first = sectors_missing[:8]
                print(f"  未达标行业：{','.join(first)}{' …' if len(sectors_missing) > 8 else ''}")
            if skip_stocks:
                _sk = sorted(set(skip_stocks))
                print(f"  已按上限跳过 {len(_sk)} 只连续 2 次未取到 {target} 日 K 的个股"
                      f"（不计入分母、不参与当日信号）：{','.join(_sk[:10])}"
                      f"{' …' if len(_sk) > 10 else ''}")
        else:
            bad = [c for c in targets if not _sec_ready(c)]
            rc = 0 if not bad else 3
            print(f"[done] {ok}/{len(targets)} 个行业，用时 {time.time() - t0:.1f}s（子集运行，不写总账）"
                  + ("" if not bad else f" · 未达标 {len(bad)} 个"))
    else:
        print(f"[done] {ok}/{len(targets)} 个行业，用时 {time.time() - t0:.1f}s")
    return rc


if __name__ == "__main__":
    sys.exit(main())
