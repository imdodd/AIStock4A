"""EOD 步骤 ⑧：把当日持仓盈亏写进每日历史（一天一条）。

读的是同一次 EOD ② 步骤 build_snapshot.py 刚产出的收盘快照，不额外抓行情：
    data/snapshot/holdings.json   price / chg / cost / quantity / pnl
    data/snapshot/market.json     data_date
同一交易日重跑会覆盖当天记录，历史保留最近 120 条。

手动补录：cd server && python -m jobs.snapshot_pnl
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # backend/
if HERE not in sys.path:
    sys.path.insert(0, HERE)

# CLI 自己先加载 .env：data_paths 在导入期就锁定 ASTOCK_DATA_DIR，
# 手工补录时若晚一步，就会写到 backend/data 的冻结夹具里。
import env_loader  # noqa: E402
env_loader.load_env()

from data_paths import DATA_DIR  # noqa: E402

import pnl  # noqa: E402
import storage_runtime  # noqa: E402

# db 档必须安装读写接线：pnl.record 写文件后要整表同步回 SQLite，
# 否则服务侧（STORAGE_READ=db）读到的还是旧历史，盈亏日历会整月空白。
storage_runtime.install_from_env()

SNAP = os.path.join(DATA_DIR, "snapshot")


def snapshot_rows() -> list[dict]:
    p = os.path.join(SNAP, "holdings.json")
    if not os.path.exists(p):
        raise RuntimeError("缺少 data/snapshot/holdings.json，先跑 python -m jobs.build_snapshot")
    with open(p, encoding="utf-8") as f:
        rows = json.load(f)
    if not isinstance(rows, list):
        raise RuntimeError("holdings.json 结构不是列表")
    return rows


def snapshot_date() -> tuple[str, str | None]:
    """返回 (记账目标交易日, market.json 的实际数据日)。

    不能直接拿 market.json["date"] 记账：指数源盘后滞后时它会停在上一交易日
    （2026-12-30 15:30 事故：market.date=12-29、expected_trade_date=12-30），
    于是把 12-29 的盈亏覆盖写进 12-29，12-30 整天空白且无任何报错。
    目标日取真实交易日历与快照预期日的上界，并对实际数据日做守卫。
    """
    expected = None
    try:
        from scheduler import calendar as cal
        expected = cal.expected_eod_date().isoformat()
    except Exception:
        pass
    mdate, exp_field = None, None
    try:
        with open(os.path.join(SNAP, "market.json"), encoding="utf-8") as f:
            d = json.load(f) or {}
        mdate, exp_field = d.get("date"), d.get("expected_trade_date")
    except Exception:
        pass
    target = max([x for x in (expected, exp_field, mdate) if x], default=None) \
        or datetime.now().strftime("%Y-%m-%d")
    return target, mdate


def main() -> dict:
    rows = snapshot_rows()
    day, mdate = snapshot_date()
    if mdate and mdate < day:
        raise RuntimeError(
            f"收盘快照滞后：market.date={mdate} < 目标交易日={day}，"
            f"拒绝记账以避免把 {mdate} 的盈亏覆盖写进历史；"
            "先补跑 python -m jobs.fetch_daily 与 python -m jobs.build_snapshot")
    rec = pnl.record(rows, date=day)
    print(f"[持仓盈亏] {rec['date']} 今日 {rec['day_pnl']:+,.2f} 元 · "
          f"持仓 {rec['total_pnl']:+,.2f} 元 · "
          f"累计 {rec['all_total']:+,.2f} 元（含已实现 {rec['realized_pnl']:+,.2f}）· "
          f"覆盖 {rec['covered']}/{rec['total']} 只")
    print(json.dumps(rec, ensure_ascii=False))
    return rec


if __name__ == "__main__":
    main()
