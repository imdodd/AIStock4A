"""盘后末根 K 线收盘价复核（防盘中快照残留）

背景：抓取链路的增量判断只看日期（bars[-1]["date"] < 最新交易日 才抓）。
如果盘中跑过一次刷新，当日「盘中价」会写进 raw/klines.json 与
snapshot/charts/{code}.json；盘后看到日期已最新就直接跳过，盘中价永久留下，
表现为前复权末根收盘偏高、与不复权末根不重合（不复权缓存多为盘后单独抓的定稿价）。
行业下钻现场生成的成分股只写 charts/ 缓存、不进 klines.json，同样会残留盘中价，
因此核对范围必须覆盖 charts/ 全部 qfq 主缓存，而不只是 raw 里的代码。

本 job 用腾讯批量行情 qt.gtimg.cn 一次拿当日定稿收盘价（每批 60 只、零 K 线
请求、不走东财出口），核对末根并修正：
    1. raw/klines.json 末根 close / low / high
    2. snapshot/charts/{code}.json 用修好的原始 K 线整段重算（与 build_snapshot 同口径，
       ma / bands / pivots / signals / last 全部自洽，不留下半截脏数据）
    3. 对应的 _bfq / _hfq 缓存末根按真实收盘 / 后复权比例同步修正

用法：
    python -m jobs.verify_close                 # 只检查，打印偏差清单
    python -m jobs.verify_close --fix           # 检查并修正（EOD 末尾调用）
    python -m jobs.verify_close --only a,b      # 只处理指定代码
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
from datetime import datetime

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import env_loader  # noqa: E402
env_loader.load_env()

from config import universe
from data_paths import DATA_DIR
from datasource.base import normalize_nodes
from engines.stage import compute_series
from engines.pivot import scan
from engines.chart import chart_payload

RAW = os.path.join(DATA_DIR, "raw")
SNAP = os.path.join(DATA_DIR, "snapshot")
CHARTS = os.path.join(SNAP, "charts")
KLINE_FILE = os.path.join(RAW, "klines.json")
QUOTE_URL = "https://qt.gtimg.cn/q="
CHUNK = 60
# 现价与收盘价都只保留 2 位，允许 1 分钱的舍入误差；真实残留偏差普遍 1%~5%
ABS_TOL = 0.011
REL_TOL = 0.002


def log(msg):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def load_store() -> dict:
    try:
        return json.load(open(KLINE_FILE, encoding="utf-8"))
    except Exception as e:
        log(f"[error] 读取 klines.json 失败：{e}")
        return {}


def nodes_of(store: dict, code: str) -> list:
    v = store.get(code)
    return (v.get("nodes") if isinstance(v, dict) else v) or []


def market_date(store: dict) -> str | None:
    """与 build_snapshot 同口径：取指数末根日期。"""
    ds = [str(nodes[-1].get("date")) for c in universe.INDEX_META
          if (nodes := nodes_of(store, c))]
    if ds:
        return max(ds)
    try:
        return (json.load(open(os.path.join(SNAP, "market.json"), encoding="utf-8")) or {}).get("date")
    except Exception:
        return None


def stock_codes(store: dict, only: set[str] | None = None) -> list[str]:
    out = []
    for c in store:
        if str(c).startswith(("pt", "sh000", "sz399")):
            continue
        if only and c not in only:
            continue
        out.append(c)
    return sorted(out)


def chart_cache_codes(only: set[str] | None = None) -> list[str]:
    """charts/ 下所有 qfq 主缓存代码。

    行业下钻点到的成分股由 _build_chart 现场抓 K 线后只写 charts/ 缓存，
    不进 raw/klines.json；这类缓存同样会在盘后留下盘中价，必须一并核对。
    """
    if not os.path.isdir(CHARTS):
        return []
    out = []
    for fn in sorted(os.listdir(CHARTS)):
        if not fn.endswith(".json") or fn.startswith("_"):
            continue
        code = fn[:-5]
        if code.endswith(("_bfq", "_hfq")):
            continue
        if str(code).startswith(("pt", "sh000", "sz399")):
            continue
        if only and code not in only:
            continue
        out.append(code)
    return out


def fetch_quotes(codes: list[str], date: str | None) -> dict:
    """腾讯批量行情：一次 60 只，返回 {code: {close, open, high, low}}。"""
    want = (date or "").replace("-", "")
    out: dict[str, dict] = {}
    for i in range(0, len(codes), CHUNK):
        batch = codes[i:i + CHUNK]
        try:
            req = urllib.request.Request(QUOTE_URL + ",".join(batch),
                                         headers={"User-Agent": "Mozilla/5.0"})
            txt = urllib.request.urlopen(req, timeout=12).read().decode("gbk", "replace")
        except Exception as e:
            log(f"  [warn] 行情批量 {i // CHUNK + 1} 失败：{type(e).__name__}: {e}")
            continue
        for line in txt.strip().split("\n"):
            p = line.split("~")
            if len(p) < 35:
                continue
            pre = "sh" if "sh" in p[0] else ("sz" if "sz" in p[0] else None)
            if not pre or not p[2].strip():
                continue
            stamp = str(p[30]).replace("-", "").replace(":", "").replace(" ", "")[:8]
            if want and stamp and stamp != want:
                continue
            try:
                close = float(p[3])
            except (TypeError, ValueError):
                continue
            if close <= 0:
                continue

            def f(idx):
                try:
                    return float(p[idx])
                except (TypeError, ValueError, IndexError):
                    return None

            out[pre + p[2].strip()] = dict(close=close, open=f(5), high=f(33), low=f(34))
        time.sleep(0.04)
    return out


def _dev(cur: float, real: float) -> bool:
    return abs(cur - real) > max(ABS_TOL, real * REL_TOL)


def raw_deviations(store: dict, quotes: dict, date: str, only=None) -> list[dict]:
    out = []
    for code in stock_codes(store, only):
        q = quotes.get(code)
        if not q:
            continue
        nodes = nodes_of(store, code)
        if not nodes:
            continue
        last = nodes[-1]
        if str(last.get("date")) != date:
            continue
        c = last.get("close")
        if c in (None, ""):
            c = last.get("last")
        try:
            c = float(c)
        except (TypeError, ValueError):
            continue
        if c > 0 and _dev(c, q["close"]):
            out.append(dict(code=code, cur=c, real=q["close"], where="raw"))
    return out


def chart_deviations(quotes: dict, date: str, only=None) -> list[dict]:
    if not os.path.isdir(CHARTS):
        return []
    out = []
    for fn in sorted(os.listdir(CHARTS)):
        if not fn.endswith(".json") or fn.startswith("_"):
            continue
        code = fn[:-5]
        if code.endswith(("_bfq", "_hfq")) or only and code not in only:
            continue
        q = quotes.get(code)
        if not q:
            continue
        try:
            d = json.load(open(os.path.join(CHARTS, fn), encoding="utf-8"))
        except Exception:
            continue
        dates, bars = d.get("dates") or [], d.get("bars") or []
        if not dates or not bars or dates[-1] != date:
            continue
        c = bars[-1][1] if len(bars[-1]) > 1 else None    # [open, close, low, high]
        if c and _dev(float(c), q["close"]):
            out.append(dict(code=code, cur=float(c), real=q["close"],
                            where="chart", name=d.get("name") or code))
    return out


def fix_raw(store: dict, quotes: dict, date: str, codes: set[str]) -> int:
    n = 0
    for code in codes:
        q = quotes.get(code)
        nodes = nodes_of(store, code)
        if not q or not nodes or str(nodes[-1].get("date")) != date:
            continue
        last = nodes[-1]
        try:
            low = float(last.get("low") or 0)
            high = float(last.get("high") or 0)
        except (TypeError, ValueError):
            low = high = 0
        real = q["close"]
        last["close"] = real
        # 盘中快照的 low/high 也可能残留：至少保证 low <= close <= high
        if low <= 0 or low > real:
            last["low"] = min(low, real) if low > 0 else real
        if high <= 0 or high < real:
            last["high"] = max(high, real)
        n += 1
    if n:
        tmp = KLINE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(store, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, KLINE_FILE)
    return n


def patch_chart_last(code: str, q: dict, date: str) -> bool:
    """兜底：现场拿不到完整日 K 时，用批量行情的当日定稿 OHLC 就地修末根。

    少数标的（多为 ETF）批量行情有报价、K 线接口却无数据，Tushare 也覆盖不到，
    无法整段重算 ma/pivots；此时只修末根 OHLC 与 last.close。series 尾部均线
    的末点偏差极小（一根 / 30~250），这类缓存本就是行业下钻的临时产物，
    优先保证收盘价不残留盘中价。
    """
    p = os.path.join(CHARTS, code + ".json")
    try:
        d = json.load(open(p, encoding="utf-8")) or {}
    except Exception:
        return False
    dates, bars = d.get("dates") or [], d.get("bars") or []
    try:
        real = float(q.get("close") or 0)
    except (TypeError, ValueError):
        return False
    if not dates or not bars or dates[-1] != date or real <= 0:
        return False
    b = list(bars[-1])
    if len(b) < 4:
        return False
    prec = 3 if real < 10 else 2
    try:
        op = float(q.get("open") if q.get("open") is not None else b[0])
        lo = float(q.get("low") if q.get("low") is not None else b[2])
        hi = float(q.get("high") if q.get("high") is not None else b[3])
    except (TypeError, ValueError):
        return False
    lo = min(lo, real, op) if lo > 0 else min(real, op)
    hi = max(hi, real, op) if hi > 0 else max(real, op)
    bars[-1] = [round(op, prec), round(real, prec), round(lo, prec), round(hi, prec)]
    d["bars"] = bars
    last = d.get("last") or {}
    last["close"] = real
    d["last"] = last
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(d, fh, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, p)
    return True


def rebuild_chart(store: dict, code: str, bench: dict,
                  quotes: dict | None = None, date: str | None = None) -> bool:
    """整段重算 qfq 图表缓存（与 build_snapshot.process / _build_chart 同口径）。

    raw/klines.json 里没有该标的时（行业下钻现场生成、只写 charts/ 缓存），
    用行情接口现场补完整 qfq 日 K 再算——缓存自身只保留 series 尾部 250 根，
    不足以重算 250 日均线，不能拿缓存 bars 反解来算，否则 compute_series 返回空。
    """
    rows = normalize_nodes(nodes_of(store, code))
    p = os.path.join(CHARTS, code + ".json")
    name = code
    if len(rows) < 60:
        try:
            from datasource.base import clean_fq_bars
            from datasource.tencent import TencentSource
            src = TencentSource()
            bars, qsrc = clean_fq_bars(code, 420, src.fetch_kline, fq="qfq", verbose=True)
            if bars and qsrc != "unclean":
                rows = normalize_nodes(bars)
                time.sleep(0.05)   # 少量补抓，避免集中打行情接口
        except Exception as e:                                   # noqa: BLE001
            log(f"  [warn] {code} 现场取 K 线失败：{type(e).__name__}: {e}")
        if len(rows) < 60:
            q0 = (quotes or {}).get(code) or {}
            if date and patch_chart_last(code, q0, date):
                log(f"  [warn] {code} 现场取 K 线不可用，已用当日定稿 OHLC 就地修正末根（不整段重算）")
                return True
            log(f"  [warn] {code} 现场取 K 线不可用，且无当日定稿行情可就地修正")
            return False
    # 无论 K 线来自 raw 还是现场补抓，末根收盘一律以批量行情的定稿价为准
    q = (quotes or {}).get(code) or {}
    real = q.get("close") if date else None
    if real and rows:
        last = dict(rows[-1])
        last["close"] = real
        if last["low"] <= 0 or last["low"] > real:
            last["low"] = min(last["low"], real) if last["low"] > 0 else real
        if last["high"] <= 0 or last["high"] < real:
            last["high"] = max(last["high"], real)
        rows[-1] = last
    if len(rows) < 60:
        return False
    series = compute_series(rows, bench, keep=len(rows))
    if not series:
        return False
    pivots, sigs = scan(rows, series)
    try:
        name = (json.load(open(p, encoding="utf-8")) or {}).get("name") or name
    except Exception:
        pass
    d = chart_payload(code, name, rows, series, pivots, sigs)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, p)
    return True


def fix_fq_siblings(quotes: dict, date: str, codes: set[str]) -> int:
    """同步修正 _bfq / _hfq 末根，避免切换口径时又对不上。"""
    n = 0
    for code in codes:
        q = quotes.get(code)
        if not q:
            continue
        qp = os.path.join(CHARTS, code + ".json")
        for suf in ("_bfq", "_hfq"):
            p = os.path.join(CHARTS, code + suf + ".json")
            if not os.path.exists(p):
                continue
            try:
                d = json.load(open(p, encoding="utf-8"))
            except Exception:
                continue
            dates, bars = d.get("dates") or [], d.get("bars") or []
            if not dates or not bars or dates[-1] != date:
                continue
            real = q["close"]
            if suf == "_hfq":
                # 后复权与前复权只差一个恒定基准比例，用同日两缓存反推
                try:
                    qc = json.load(open(qp, encoding="utf-8"))["bars"][-1][1]
                    hc = bars[-1][1]
                    if qc and hc:
                        real = real * (hc / qc)
                except Exception:
                    continue
            if not _dev(float(bars[-1][1]), real):
                continue
            b = list(bars[-1])
            b[1] = round(real, 2)
            if len(b) > 2 and b[2] and float(b[2]) > real:
                b[2] = round(real, 2)
            if len(b) > 3 and b[3] and float(b[3]) < real:
                b[3] = round(real, 2)
            bars[-1] = b
            d["bars"] = bars
            if isinstance(d.get("last"), dict):
                d["last"]["close"] = real
            tmp = p + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, separators=(",", ":"))
            os.replace(tmp, p)
            n += 1
    return n


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="盘后末根 K 线收盘价复核")
    ap.add_argument("--fix", action="store_true", help="修正偏差（默认只检查）")
    ap.add_argument("--only", default="", help="只处理指定代码，逗号分隔")
    args = ap.parse_args(argv)
    only = {c.strip() for c in args.only.split(",") if c.strip()} or None

    store = load_store()
    date = market_date(store)
    if not date:
        log("[error] 无法确定最新交易日，跳过复核")
        return 1
    codes = stock_codes(store, only)
    cached = chart_cache_codes(only)
    quote_codes = sorted(set(codes) | set(cached))
    only_chart = len(set(cached) - set(codes))
    log(f"末根收盘价复核 · 交易日 {date} · raw {len(codes)} 只 · 图表缓存 {len(cached)} 只"
        f"（仅缓存 {only_chart} 只）· 待核对 {len(quote_codes)} 只")
    quotes = fetch_quotes(quote_codes, date)
    log(f"批量行情取回 {len(quotes)} 只当日定稿收盘价")

    a = raw_deviations(store, quotes, date, only)
    b = chart_deviations(quotes, date, only)
    merged = {}
    for x in a + b:
        merged.setdefault(x["code"], x)
    log(f"偏差：raw {len(a)} 只 · charts {len(b)} 只 · 合计 {len(merged)} 只")
    for x in list(merged.values())[:25]:
        log(f"  {x['code']} {x.get('name', '')} 缓存 {x['cur']} → 真实 {x['real']}"
            f" ({(x['cur'] / x['real'] - 1) * 100:+.2f}%)")
    if len(merged) > 25:
        log(f"  … 其余 {len(merged) - 25} 只")
    if not merged:
        log("末根全部与当日定稿收盘一致")
        return 0
    if not args.fix:
        log("仅检查模式，未修改文件；加 --fix 执行修正")
        return 1

    n_raw = fix_raw(store, quotes, date, set(merged))
    # 先修 _bfq/_hfq：后复权比例要从「修复前」的 qfq/hfq 同日价比反推，
    # 若先重建 qfq 主缓存，比例会被抹平，后复权末根就永远修不动。
    n_fq = fix_fq_siblings(quotes, date, set(merged))
    bench = {r["date"]: r["close"] for r in normalize_nodes(nodes_of(store, "sh000300"))}
    ok = fail = 0
    for code in merged:
        if rebuild_chart(store, code, bench, quotes, date):
            ok += 1
        else:
            fail += 1
    log(f"[done] raw 修正 {n_raw} 只 · 图表缓存重建 {ok} 只（失败 {fail}）· 复权缓存修正 {n_fq} 个")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
