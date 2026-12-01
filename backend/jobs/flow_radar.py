"""板块资金雷达 · 盘后落盘任务（15:50，避开 EOD 15:30 与擒龙 15:45 的并发）。

用法：
    python -m jobs.flow_radar                # 交易日取最近，线上模式（资金流三级回落）
    python -m jobs.flow_radar --date 2026-11-30
    python -m jobs.flow_radar --offline      # 只读磁盘缓存，零网络，用于重建/测试
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

from engines import flow_radar  # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="交易日 YYYY-MM-DD，缺省取最近交易日")
    ap.add_argument("--offline", action="store_true", help="只读磁盘资金流缓存，零网络")
    args = ap.parse_args(argv)

    try:
        d = flow_radar.build(args.date, live=not args.offline, verbose=True)
    except Exception as e:  # noqa: BLE001
        print(f"! 资金雷达构建失败：{type(e).__name__}: {e}", flush=True)
        return 1
    if not d.get("count"):
        print("! 资金雷达无有效板块，未产出", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
