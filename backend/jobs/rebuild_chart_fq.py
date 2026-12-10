"""重建「复权口径断层」的个股图表缓存（断崖式割裂）。

背景
----
腾讯 qfq 是相对最新交易日的前复权：除权除息后上游会把全部历史价按新因子
重算。若 charts/{code}.json 只在尾部追加了新 bar、老 bar 仍是旧口径，就会
在除权日出现断崖（仲景食品 2026-09-11 收 24.81 → 09-14 开 17.00，而真实
qfq 是 17.11 → 17.00）。缓存判活只看日期，因此一直没被发现。

本脚本用腾讯 qfq 全量重算并原子写回，支持两种定位方式：
  * 本地启发式（默认）：engines.chart.fq_break_date，零联网、只抓超涨跌停
    的大比例除权；
  * --precise：逐只对比缓存与现 qfq 的价格比例，能抓到小比例除权（更慢）。

用法
----
    python -m jobs.rebuild_chart_fq --dry-run
    python -m jobs.rebuild_chart_fq --only sz300908
    python -m jobs.rebuild_chart_fq              # 重建全部启发式命中
    python -m jobs.rebuild_chart_fq --precise    # 精确对比模式
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import env_loader  # noqa: E402
env_loader.load_env()

from data_paths import DATA_DIR  # noqa: E402
from engines.chart import chart_payload, fq_break_date  # noqa: E402
from engines.stage import compute_series  # noqa: E402
from engines.pivot import scan  # noqa: E402
from datasource.tencent import TencentSource  # noqa: E402
from datasource.base import clean_qfq_bars  # noqa: E402

CHARTS = os.path.join(DATA_DIR, "snapshot", "charts")
KLINE_LIMIT = 420


def _scan_local() -> list[tuple[str, str, str]]:
    """零联网：用 fq_break_date 找缓存里的断层，返回 [(code, name, date)]"""
    out = []
    for fn in sorted(os.listdir(CHARTS)):
        if not fn.endswith(".json") or fn.startswith("_"):
            continue
        code = fn[:-5]
        if code.startswith(("pt", "sh000", "sz399")):
            continue
        try:
            d = json.load(open(os.path.join(CHARTS, fn), encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(d, dict) or not d.get("bars"):
            continue
        hit = fq_break_date(d.get("dates"), d["bars"], code=code)
        if hit:
            out.append((code, d.get("name") or code, hit))
    return out


def _scan_precise(src: TencentSource) -> list[tuple[str, str, str]]:
    """联网：逐只对比缓存与现 qfq 的价格比例，能抓小比例除权"""
    import statistics
    out = []
    codes = []
    for fn in sorted(os.listdir(CHARTS)):
        if fn.endswith(".json") and not fn.startswith("_"):
            c = fn[:-5]
            if not c.startswith(("pt", "sh000", "sz399")):
                codes.append(c)
    for i in range(0, len(codes), 40):
        got = src.fetch_kline(codes[i:i + 40], limit=KLINE_LIMIT)
        for code, bars in got.items():
            p = os.path.join(CHARTS, f"{code}.json")
            if not os.path.exists(p) or len(bars) < 60:
                continue
            try:
                d = json.load(open(p, encoding="utf-8"))
            except Exception:
                continue
            q = {b["date"]: b["close"] for b in bars}
            ratio = []
            for dt, bar in zip(d.get("dates") or [], d.get("bars") or []):
                v = q.get(dt)
                if v and bar[1]:
                    ratio.append((dt, v / bar[1]))
            if len(ratio) < 40:
                continue
            k = int(len(ratio) * 0.6)
            em = statistics.median(r for _, r in ratio[:k])
            lm = statistics.median(r for _, r in ratio[k:])
            if abs(em - lm) > 0.02 and (abs(em - 1) > 0.02 or abs(lm - 1) > 0.02):
                # 找比例切换日（缓存里第一次匹配新基准的日期）
                sw = next((dt for dt, r in ratio if abs(r - lm) < 0.01), "?")
                out.append((code, d.get("name") or code, sw))
    return out


def rebuild(src: TencentSource, bench: dict[str, float], code: str,
            name: str, dry_run: bool = False) -> bool:
    rows, source = clean_qfq_bars(code, KLINE_LIMIT, src.fetch_kline, verbose=True)
    if len(rows) < 60:
        print(f"  [warn] {code} 抓取失败或数据不足（{len(rows)} 根）")
        return False
    if source == "unclean":
        print(f"  [warn] {code} 腾讯与 Tushare 均检出断层，跳过写回")
        return False
    series = compute_series(rows, bench, keep=len(rows))
    if not series:
        print(f"  [warn] {code} 阶段序列为空")
        return False
    pivots, sigs = scan(rows, series)
    d = chart_payload(code, name, rows, series, pivots, sigs)
    if fq_break_date(d["dates"], d["bars"], code=code):
        print(f"  [warn] {code} 重建后仍检出断层，跳过写回")
        return False
    if dry_run:
        print(f"  [dry] {code} {name} 源={source} {len(rows)} 根 → {len(d['dates'])} 根，"
              f"末日 {d['dates'][-1]} 收 {d['last']['close']}")
        return True
    p = os.path.join(CHARTS, f"{code}.json")
    if os.path.exists(p):
        bak = p + ".bak-fq-" + datetime.now().strftime("%Y%m%d-%H%M%S")
        shutil.copy2(p, bak)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, p)
    print(f"  [ok] {code} {name} 源={source} 写入 {len(d['dates'])} 根，末日 {d['dates'][-1]} 收 {d['last']['close']}")
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--only", help="只处理指定代码（逗号分隔）")
    ap.add_argument("--precise", action="store_true", help="用腾讯 qfq 精确对比找全部漂移")
    args = ap.parse_args()

    src = TencentSource(verbose=False)
    try:
        if args.only:
            targets = []
            for c in args.only.split(","):
                c = c.strip()
                if not c:
                    continue
                p = os.path.join(CHARTS, f"{c}.json")
                name = c
                if os.path.exists(p):
                    try:
                        name = (json.load(open(p, encoding="utf-8")) or {}).get("name") or c
                    except Exception:
                        pass
                targets.append((c, name, "指定"))
        elif args.precise:
            targets = _scan_precise(src)
        else:
            targets = _scan_local()
        print(f"待重建 {len(targets)} 只" + ("（dry-run）" if args.dry_run else ""))
        bench_rows = (src.fetch_kline(["sh000300"], limit=KLINE_LIMIT) or {}).get("sh000300") or []
        bench = {r["date"]: r["close"] for r in bench_rows}
        ok = fail = 0
        for code, name, hit in targets:
            print(f"  → {code} {name} 断层日 {hit}")
            if rebuild(src, bench, code, name, args.dry_run):
                ok += 1
            else:
                fail += 1
        print(f"[done] 成功 {ok} · 失败 {fail}")
    finally:
        src.close()


if __name__ == "__main__":
    main()
