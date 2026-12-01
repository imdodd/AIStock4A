"""回补个股日 K 换手率（东财 f61 → klines.json nodes[].turnover）。

背景：
  K 线主链路走腾讯源，只有 6 个字段（date/o/c/h/l/volume），
  没有换手率也没有成交额。个股 K 线图的 tooltip 要显示换手率，
  唯一可靠来源是东财 push2his kline 的 f61（实测与擒龙 turnover 完全一致：
  拓维信息 2026-11-27 f61=8.00）。

策略：
  1. 只处理个股（跳过 pt 板块 / 指数），逐只请求东财，取近 N 根 f61；
  2. 按日期并集写入 nodes[].turnover，**只填空缺、不覆盖已有值**；
  3. 逐只之间留 pause——历史教训是 push2his 连发会被 TCP 层掐断；
  4. 原子写 + 备份；--check 只读统计覆盖率，退出码 1 表示有大量缺失；
  5. 单只失败记 error 后继续，不影响其它标的，也不中断整批。

用法（backend/ 目录）：
  python -m jobs.backfill_turnover --check
  python -m jobs.backfill_turnover --only sz002261
  python -m jobs.backfill_turnover                    # 全量回补 250 根
  python -m jobs.backfill_turnover --days 60 --pause 1.2
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from data_paths import DATA_DIR  # noqa: E402

RAW = os.path.join(DATA_DIR, "raw")
KLINE = os.path.join(RAW, "klines.json")
KLINE_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
CLIST_URL = "https://push2.eastmoney.com/api/qt/clist/get"


def _secid(code: str) -> str:
    """sh→1. / sz→0. / bj→0.；东财 secid 口径。"""
    c = str(code).lower()
    if c.startswith("sh"):
        return "1." + c[2:]
    if c.startswith("sz"):
        return "0." + c[2:]
    if c.startswith("bj"):
        return "0." + c[2:]
    return "0." + c


def _is_index(code: str) -> bool:
    c = str(code).lower()
    return (c.startswith("pt") or c.startswith("sh000") or c.startswith("sz399")
            or c.startswith("bj899"))


def _http_text(url: str, timeout: int = 15) -> str:
    """优先复用项目统一的 nethttp（带 host 级熔断），失败再退回 urllib。"""
    try:
        from datasource import nethttp
        return nethttp.http_text(url, timeout=timeout)
    except Exception:
        import urllib.request
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        return urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "ignore")


def fetch_turnover(code: str, days: int = 250) -> dict[str, float]:
    """取近 days 根日线的换手率 → {date: turn%}。失败返回空 dict。"""
    q = (f"?secid={_secid(code)}&klt=101&fqt=0&lmt={int(days)}&end=20500101"
         "&fields1=f1,f2,f3,f4,f5,f6"
         "&fields2=f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61")
    txt = _http_text(KLINE_URL + q)
    d = json.loads(txt)
    out: dict[str, float] = {}
    for line in ((d.get("data") or {}).get("klines") or []):
        p = line.split(",")
        if len(p) < 11:
            continue
        try:
            turn = float(p[10])
        except (TypeError, ValueError):
            continue
        if turn > 0:
            out[p[0]] = round(turn, 2)
    return out


def fill_bars(code: str, bars: list[dict], days: int = 250) -> int:
    """给现场抓来的日 K 原地补换手率（按日期对齐，只填空缺）。

    供「现场抓 K 线」与「周期 K 在线补长历史」两条路径共用：
    腾讯/新浪日 K 都只有 6 个字段、没有换手率，只能从东财 f61 取。
    整段失败静默返回 0——换手率是锦上添花，绝不能让 K 线开不出来。
    指数/板块跳过，不浪费东财请求。

    返回补上的根数。
    """
    if _is_index(code) or not bars:
        return 0
    try:
        turns = fetch_turnover(code, days=days)
    except Exception:
        return 0
    if not turns:
        return 0
    n = 0
    for b in bars:
        if b.get("turnover") is None and b.get("date") in turns:
            b["turnover"] = turns[b["date"]]
            n += 1
    return n


def fetch_latest_turnover(codes: list[str]) -> dict[str, float]:
    """一次 clist 请求批量取当日换手率 → {本地code: turn%}。

    日更走这条：1 次请求覆盖全部标的，而不是逐只请求 push2his。
    f8 是换手率，与日线 f61 同口径（实测美的集团 0.71 两边一致）。
    clist 返回的代码无市场前缀，按传入代码反查补回。
    """
    if not codes:
        return {}
    by_num: dict[str, str] = {}
    fs = []
    for c in codes:
        num = str(c)[2:] if str(c)[:2].lower() in ("sh", "sz", "bj") else str(c)
        by_num[num] = c
        # clist 精确列表必须带 i: 前缀，否则 rc=102 返回空。
        # 实测 "i:0.000333,i:1.603259" 正常，"0.000333,1.603259" 空。
        fs.append("i:" + _secid(c))
    out: dict[str, float] = {}
    # clist 的 fs 支持逗号分隔的精确 secid 列表；单次上限 100，超了分批
    for i in range(0, len(fs), 100):
        chunk = fs[i:i + 100]
        q = ("?pn=1&pz=100&po=1&np=1&fltt=2&invt=2&fid=f3"
             "&fs=" + ",".join(chunk) + "&fields=f12,f14,f8")
        try:
            d = json.loads(_http_text(CLIST_URL + q))
        except Exception:
            continue
        for r in ((d.get("data") or {}).get("diff") or []):
            num = str(r.get("f12") or "")
            code = by_num.get(num)
            if not code:
                continue
            try:
                v = float(r.get("f8"))
            except (TypeError, ValueError):
                continue
            if v > 0:
                out[code] = round(v, 2)
    return out


def update_today(store: dict, latest_date: str | None = None,
                 only_codes: list[str] | None = None,
                 force: bool = False) -> dict:
    """EOD 增量：一次 clist 补当日换手率到 klines.json（不落盘，由调用方保存）。

    返回 {"filled": 根数, "codes": 命中标的数, "errors": [...]}。
    失败不抛异常，不影响 EOD 主流程。
    """
    codes = only_codes or [c for c in store if not _is_index(c)]
    turns = fetch_latest_turnover(codes)
    filled = 0
    hit_codes = 0
    for code in codes:
        v = turns.get(code)
        if v is None:
            continue
        entry = store.get(code)
        nodes = (entry.get("nodes") if isinstance(entry, dict) else entry) or []
        if not nodes:
            continue
        # 找最后一根（或指定日期那根）
        node = nodes[-1]
        if latest_date and node.get("date") != latest_date:
            continue
        if not force and node.get("turnover") is not None:
            continue
        node["turnover"] = v
        filled += 1
        hit_codes += 1
    return {"filled": filled, "codes": hit_codes, "errors": [], "fetched": len(turns)}


def load_store() -> dict:
    if not os.path.exists(KLINE):
        return {}
    with open(KLINE, encoding="utf-8") as f:
        return json.load(f)


def coverage(store: dict) -> dict:
    """统计换手率覆盖率。"""
    stocks = [c for c in store if not _is_index(c)]
    total_bars = filled = 0
    full = []
    for c in stocks:
        nodes = (store[c].get("nodes") if isinstance(store[c], dict) else store[c]) or []
        if not nodes:
            continue
        have = sum(1 for n in nodes if n.get("turnover") is not None)
        total_bars += len(nodes)
        filled += have
        if have == len(nodes):
            full.append(c)
    return {"stocks": len(stocks), "full": len(full),
            "bars": total_bars, "filled": filled,
            "pct": round(filled / total_bars * 100, 1) if total_bars else 0.0}


def save_store(store: dict) -> str:
    os.makedirs(RAW, exist_ok=True)
    bak = KLINE + ".bak-turnover-" + datetime.now().strftime("%Y%m%d-%H%M%S")
    with open(KLINE, "rb") as src, open(bak, "wb") as dst:
        dst.write(src.read())
    tmp = KLINE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(store, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, KLINE)
    return bak


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="回补个股日K换手率（东财 f61）")
    ap.add_argument("--days", type=int, default=250, help="每只抓取根数（默认250）")
    ap.add_argument("--pause", type=float, default=1.0, help="每只之间的间隔秒（防限流）")
    ap.add_argument("--only", default="", help="只处理指定代码，逗号分隔")
    ap.add_argument("--check", action="store_true", help="只读统计覆盖率")
    ap.add_argument("--force", action="store_true", help="覆盖已有换手率（默认只填空缺）")
    args = ap.parse_args(argv)

    os.environ.setdefault("ASTOCK_OPS_SNAPSHOT", "0")
    store = load_store()
    if not store:
        print(f"[turnover] 未找到 {KLINE}")
        return 1

    cov = coverage(store)
    print(f"[turnover] 当前覆盖：{cov['stocks']} 只个股 · 完整 {cov['full']} 只 · "
          f"{cov['filled']}/{cov['bars']} 根 ({cov['pct']}%)")
    if args.check:
        return 0 if cov["pct"] >= 95 else 1

    codes = ([c.strip() for c in args.only.split(",") if c.strip()] if args.only
             else [c for c in store if not _is_index(c)])
    changed, newly_filled, errors = 0, 0, []
    for i, code in enumerate(codes, 1):
        entry = store.get(code)
        if not entry:
            errors.append(f"{code}:不在klines.json")
            continue
        nodes = entry.get("nodes") if isinstance(entry, dict) else entry
        if not nodes:
            errors.append(f"{code}:无K线")
            continue
        # 已有换手率且非 force → 跳过整只，省请求
        if not args.force and all(n.get("turnover") is not None for n in nodes):
            continue
        try:
            turns = fetch_turnover(code, args.days)
        except Exception as e:
            errors.append(f"{code}:{type(e).__name__}")
            time.sleep(args.pause * 2)
            continue
        if not turns:
            errors.append(f"{code}:空结果")
            time.sleep(args.pause * 2)
            continue
        hit = 0
        for n in nodes:
            v = turns.get(n.get("date"))
            if v is None:
                continue
            if not args.force and n.get("turnover") is not None:
                continue
            n["turnover"] = v
            hit += 1
        if hit:
            changed += 1
            newly_filled += hit
        if i % 10 == 0 or i == len(codes):
            print(f"[turnover] {i}/{len(codes)} · 已更新 {changed} 只 / {newly_filled} 根")
        if args.pause > 0:
            time.sleep(args.pause)

    bak = save_store(store) if changed else ""
    cov2 = coverage(store)
    print(f"[turnover] 完成：更新 {changed} 只 / {newly_filled} 根 · "
          f"覆盖率 {cov['pct']}% → {cov2['pct']}%")
    if errors:
        print(f"[turnover] 失败 {len(errors)} 只：{', '.join(errors[:12])}"
              + (f" …共{len(errors)}只" if len(errors) > 12 else ""))
    if bak:
        print(f"[turnover] 备份：{bak}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
