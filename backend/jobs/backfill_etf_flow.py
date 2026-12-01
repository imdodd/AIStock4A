"""一次性回补宽基 ETF 的二级资金流历史（f62 主力 / f66 超大单）。

为什么需要
    卡片的主信号已经从「一级份额申赎」改成「二级主力净额」，而二级序列只能
    本地一天一条攒。好在东财 fflow/daykline 单只一次就能给 120 个交易日，
    8 只宽基 = 8 次请求，一次性，不进日常链路。

与份额回补的区别
    份额序列落 etf_national.json（份额在这套数据源里近似常数，已降级为参考）；
    二级序列落 etf_flow.json，是页面上真正在用的那一列。两者互不覆盖。

用法
    cd backend
    ..\\.venv\\Scripts\\python.exe -m jobs.backfill_etf_flow              # 默认 120 日
    ..\\.venv\\Scripts\\python.exe -m jobs.backfill_etf_flow --days 60
"""
from __future__ import annotations

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from datasource import etfwatch  # noqa: E402
from datasource.sectorflow import FFLOW_URL, _get  # noqa: E402

# f51 日期 / f52 主力净额 / f56 超大单净额
F2 = "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63"


def main() -> int:
    ap = argparse.ArgumentParser(description="回补宽基 ETF 二级资金流历史")
    ap.add_argument("--days", type=int, default=120, help="回补交易日数（默认 120）")
    ap.add_argument("--pause", type=float, default=1.2, help="逐只请求间隔秒数")
    args = ap.parse_args()

    print(f"回补 {len(etfwatch.POOL)} 只宽基 ETF、{args.days} 个交易日的二级资金流")
    print(f"落盘：{etfwatch.FLOW_STORE}")

    st = etfwatch._load_flow()
    ok, fail, n_days = 0, [], set()
    for p in etfwatch.POOL:
        q = (f"?lmt={args.days}&klt=101&secid={p['secid']}"
             f"&fields1=f1,f2,f3,f7&fields2={F2}")
        try:
            d = _get(FFLOW_URL + q, timeout=20).get("data") or {}
        except Exception as e:  # noqa: BLE001
            fail.append(f"{p['code']}: {type(e).__name__}")
            print(f"  {p['code']} {p['name']} 失败 {type(e).__name__}")
            time.sleep(args.pause * 2)
            continue
        ks = d.get("klines") or []
        got = 0
        for line in ks:
            f = line.split(",")
            if len(f) < 6:
                continue
            day = f[0]
            m = etfwatch._n(f[1])
            s = etfwatch._n(f[5])
            if not day or m is None:
                continue
            cell = st["days"].get(day) or {}
            cell[p["code"]] = {"m": m, "s": s}
            st["days"][day] = cell
            n_days.add(day)
            got += 1
        print(f"  {p['code']} {p['name']} 取得 {got} 条"
              f"（{ks[0].split(',')[0] if ks else '—'} ~ {ks[-1].split(',')[0] if ks else '—'}）")
        ok += 1
        time.sleep(args.pause)

    etfwatch._save_flow(st)
    print(f"\n成功 {ok}/{len(etfwatch.POOL)} 只，覆盖 {len(n_days)} 个交易日")
    if fail:
        print("失败：" + "；".join(fail))
        print("（多半是 push2his 熔断，隔 10 分钟再跑，已写入的部分不会丢）")

    s = etfwatch.summary()
    t = s.get("totals") or {}
    print(f"\n数据日 {s.get('date')} · 二级序列 {s.get('flow_days')} 天")
    print(f"  今日二级主力 {((t.get('flow') or 0) / 1e8):+.1f} 亿"
          f" · 超大单 {((t.get('super') or 0) / 1e8):+.1f} 亿"
          f" · 5 日累计 {(t.get('flow5') or 0) / 1e8:+.1f} 亿")
    for sig in s.get("signals") or []:
        print(f"  信号：{sig['text']}")
    return 0 if not fail else 1


if __name__ == "__main__":
    raise SystemExit(main())
