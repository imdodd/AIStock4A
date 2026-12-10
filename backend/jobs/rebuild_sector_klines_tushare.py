"""用 Tushare 申万官方指数（sw_daily）整段重建 124 个板块日 K。

事故背景（2026-12-03 复发）：
  静态种子 sector_klines_seed.json 的口径与申万官方指数/东财 BK 不一致
  （乘用车：种子 3100 vs 申万 12613；工程机械：种子 1970 vs 申万 19191）。
  fetch_sector_klines 按日期把东财增量 merge 进种子历史，序列上出现
  11-17 / 11-18 的量纲断层，阶段判定被整体带偏（S2 变 S4）。

为什么不能用「剔除污染段」修：
  污染的是长历史（约 690 根），正确段只有最近十来根；现有校验规定
  「剔除后不足 60 根就保留原样」，于是只告警不修，断层永久留库。
  本任务改为整段换成同一权威源，从根上消除跨源拼接。

数据口径：申万二级行业指数 sw_daily，OHLCV 全序列同源；
  写盘前用 outlier_indexes 校验无断层；写盘前先备份 klines.json。

用法（backend/ 目录）：
  python -m jobs.rebuild_sector_klines_tushare --dry-run
  python -m jobs.rebuild_sector_klines_tushare
  python -m jobs.rebuild_sector_klines_tushare --only pt01801095,pt01801077
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

# 必须先 load_env，否则 ASTOCK_DATA_DIR 未注入会读到 backend/data 冻结夹具
from env_loader import load_env  # noqa: E402
load_env()

from data_paths import DATA_DIR  # noqa: E402

RAW = os.path.join(DATA_DIR, "raw")
KLINE_FILE = os.path.join(RAW, "klines.json")
META_FILE = os.path.join(RAW, "sectors_meta.json")
LOG_DIR = os.path.join(DATA_DIR, "logs")
START_DEFAULT = "20220101"
MIN_BARS = 60


def log(msg: str, fh=None) -> None:
    line = f"[{datetime.now():%H:%M:%S}] {msg}"
    print(line, flush=True)
    if fh:
        fh.write(line + "\n")
        fh.flush()


def _read(path: str, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _atomic_write(payload: dict) -> None:
    tmp = KLINE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, KLINE_FILE)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="用 Tushare sw_daily 整段重建板块日 K")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--only", default="", help="逗号分隔的 pt 代码")
    ap.add_argument("--limit", type=int, default=900, help="每板块保留根数")
    ap.add_argument("--start", default=START_DEFAULT)
    args = ap.parse_args(argv)

    os.makedirs(LOG_DIR, exist_ok=True)
    fh = open(os.path.join(LOG_DIR, f"rebuild-sector-tushare-{datetime.now():%Y-%m-%d}.log"),
              "a", encoding="utf-8")
    meta = _read(META_FILE) or {}
    raw = _read(KLINE_FILE) or {}
    if not meta:
        log("[FAIL] sectors_meta.json 为空", fh)
        fh.close()
        return 1

    from datasource import tushare
    from datasource.tushare import _bars
    from jobs.repair_sector_kline_scale import outlier_indexes

    if not tushare.available():
        log("[FAIL] 未配置 TUSHARE_TOKEN", fh)
        fh.close()
        return 1

    only = {x.strip() for x in args.only.split(",") if x.strip()}
    codes = [c for c in meta if not only or c in only]
    end = datetime.now().strftime("%Y%m%d")
    done, failed, stripped = 0, 0, []
    t0 = time.time()

    for code in codes:
        digits = re.sub(r"\D", "", code)
        sw = digits[-6:] + ".SI" if len(digits) >= 6 else ""
        if not sw:
            failed += 1
            continue
        try:
            rows = tushare.call("sw_daily", {"ts_code": sw,
                                             "start_date": args.start, "end_date": end})
        except Exception as e:  # noqa: BLE001
            log(f"   {code}←{sw} 失败 {type(e).__name__}: {str(e)[:100]}", fh)
            failed += 1
            continue
        bars = _bars(rows)
        bars = [b for b in bars if b.get("date") and b.get("close")]
        bars.sort(key=lambda b: b["date"])
        bars = bars[-args.limit:]
        if len(bars) < MIN_BARS:
            log(f"   {code}←{sw} 仅 {len(bars)} 根(<{MIN_BARS})，跳过", fh)
            failed += 1
            continue
        bad = outlier_indexes(bars)
        if bad:
            log(f"   [WARN] {code}←{sw} 重建后仍有跳空 {len(bad)} 根，跳过不写", fh)
            failed += 1
            continue
        old = raw.get(code)
        old_nodes = (old.get("nodes") if isinstance(old, dict) else old) or []
        log(f"   {code} {meta[code].get('name')} ← {sw}: {len(old_nodes)} → {len(bars)} 根 "
            f"(末 {bars[-1]['date']} {bars[-1]['close']})", fh)
        raw[code] = {"nodes": bars} if isinstance(old, dict) else bars
        done += 1

    log(f"重建 {done}/{len(codes)} · 失败/跳过 {failed} · 耗时 {time.time()-t0:.1f}s", fh)
    if args.dry_run or not done:
        log("未写盘", fh)
        fh.close()
        return 1 if failed else 0

    bak = KLINE_FILE + ".bak-tushare-" + datetime.now().strftime("%Y%m%d-%H%M%S")
    shutil.copy2(KLINE_FILE, bak)
    _atomic_write(raw)
    log(f"已备份 {bak} 并写入 {KLINE_FILE}", fh)
    fh.close()
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
