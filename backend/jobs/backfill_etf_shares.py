"""一次性回补国家队 ETF 的历史份额基线（日 K 反推，粗口径）。

为什么需要这个脚本
    份额只能本地一天一条攒，5 日 / 20 日累计要等 6 / 21 个交易日才出得来。
    日 K 里有「成交量(手) + 换手率(%)」，份额 = 成交量 × 100 ÷ 换手率，
    可以立刻补出历史序列——代价是 8 次 push2his 请求（一次性，不进日常链路）
    和约 0.3% 的相对误差（换手率只有两位小数）。

口径边界
    只补本地没有的日子，绝不覆盖实时快照（clist）的记录；写进去的行标
    src="kline"，前端会显示「≈」，信号判定也不把粗略行当精确值用。

用法
    cd backend
    ..\\.venv\\Scripts\\python.exe -m jobs.backfill_etf_shares            # 默认 25 个交易日
    ..\\.venv\\Scripts\\python.exe -m jobs.backfill_etf_shares --days 60
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datasource import etfwatch  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description="用日 K 反推补出宽基 ETF 历史份额基线")
    ap.add_argument("--days", type=int, default=25, help="回补交易日数（默认 25）")
    ap.add_argument("--pause", type=float, default=1.2, help="逐只请求间隔秒数（默认 1.2）")
    args = ap.parse_args()

    print(f"回补 {len(etfwatch.POOL)} 只宽基 ETF、{args.days} 个交易日的份额基线")
    print(f"落盘：{etfwatch.STORE}")
    r = etfwatch.backfill_kline(days=args.days, pause=args.pause)
    print(f"成功 {r['ok']}/{len(etfwatch.POOL)} 只，本地共 {r['days']} 个交易日")
    if r["fail"]:
        print("失败：" + "；".join(r["fail"]))
        print("（多半是 push2his 熔断，隔 10 分钟再跑，已写入的部分不会丢）")
    s = etfwatch.summary()
    print(f"\n数据日 {s.get('date')} · 累计 {s.get('days')} 天 · "
          f"{'粗略' if s.get('src') == 'kline' else '精确'}口径")
    t = s.get("totals") or {}
    for k, label in (("net", "今日净申购"), ("net5", "近5日"), ("net20", "近20日")):
        v = t.get(k)
        print(f"  {label:8s} {'—' if v is None else f'{v / 1e8:+.1f} 亿'}")
    for sig in s.get("signals") or []:
        print(f"  信号：{sig['text']}")
    print(f"\n首 3 天：{json.dumps(sorted((s.get('series') or []), key=lambda x: x['date'])[:3], ensure_ascii=False)}")
    return 0 if not r["fail"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
