"""T+1 收盘后发布「昨天的」股票历史页（16:10，交易日过滤由调度器执行）。

时间墙：公开页永远不包含当日个股名单与当日 K 线。
  - T 日 EOD：存档 T 日数据，并渲染「截至 T-1」的股票页到待发布区；
  - T+1 日 16:10：本任务渲染「截至 T」的股票页并发布，会员/应用侧领先一个交易日。

用法：python -m jobs.publish_static_site [--force]
失败只记日志并返回 0，不影响调度器其他任务。
"""
from __future__ import annotations

import os
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import site_publish as pub
import site_render as sr
from scheduler.calendar import CN_TZ, is_trading_day, prev_trading_day

try:
    import jobs.build_static_site as builder
except ImportError:
    import build_static_site as builder  # 直接执行目录内脚本时


def log(msg: str) -> None:
    print(f"[静态页发布] {msg}", flush=True)


def main(argv=None) -> int:
    argv = argv or []
    force = "--force" in argv
    try:
        now = datetime.now(CN_TZ)
        if not force and (not is_trading_day(now.date()) or now.hour * 60 + now.minute < 16 * 60 + 10):
            log(f"未到发布时点（{now:%Y-%m-%d %H:%M}，需交易日 16:10 后），跳过")
            return 0
        asof = prev_trading_day(now.date()).isoformat()
        if not force and asof not in pub.archive_dates():
            log(f"归档缺少 {asof}（上一交易日 EOD 未完成），跳过以免发布不完整数据")
            return 0
        builder.render_stock_pages(asof, publish_now=True)
        pub.build_sitemaps()
        pub.write_robots()
        log(f"已公开股票历史页（数据截至 {asof}），sitemap 已刷新")
        return 0
    except Exception as e:
        log(f"发布失败：{type(e).__name__}: {e}")
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
