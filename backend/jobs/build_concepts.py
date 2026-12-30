"""构建概念/题材快照：清单 + 概念成分股反查索引 + 活跃概念日 K。

用法（在 backend/ 目录）：
  python -m jobs.build_concepts                  # 默认：清单 + Top60 活跃概念 + 反查表
  python -m jobs.build_concepts --top 120        # 扩大活跃概念覆盖
  python -m jobs.build_concepts --full           # 全量扫 576 个概念成分股（约 2~4 分钟）
  python -m jobs.build_concepts --force          # 强制刷新上游缓存

设计原则：
  · 与申万行业 EOD 完全隔离：不覆盖 sectors_meta / klines.json / charts；
  · 全程原子写，任一上游失败只打 [warn]，绝不中断主 EOD；
  · 盘中只写清单与缓存，概念日 K 已过滤未收盘半根。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from datasource import concept  # noqa: E402
from data_paths import DATA_DIR  # noqa: E402


def _build_index_from_cache(items: list[dict]) -> dict:
    """只用已落盘的 members/*.json 聚合反查表，零网络请求。"""
    memdir = os.path.join(concept.CACHE, "members")
    stock2bk: dict[str, list[str]] = {}
    scanned = 0
    bks = {x["bk"] for x in items}
    for bk in sorted(bks):
        p = os.path.join(memdir, f"{bk}.json")
        d = concept._read(p)
        if not isinstance(d, dict) or not d.get("items"):
            continue
        for x in d["items"]:
            stock2bk.setdefault(x["code"], []).append(bk)
        scanned += 1
    rank = {x["bk"]: (x.get("chg") if x.get("chg") is not None else -999) for x in items}
    for code, bks_of in stock2bk.items():
        stock2bk[code] = sorted(set(bks_of), key=lambda b: -rank.get(b, -999))
    return {
        "_ts": time.time(), "updated_at": concept._now(),
        "source": "eastmoney:t:3 + cached members",
        "scanned": scanned, "total": len(items),
        "stock_count": len(stock2bk), "stock2bk": stock2bk,
        "bk_info": {x["bk"]: {"name": x["name"], "kind": x["kind"], "chg": x.get("chg")}
                    for x in items},
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--top", type=int, default=60, help="活跃概念个数（按涨幅绝对值+成交额）")
    ap.add_argument("--full", action="store_true", help="全量扫描所有概念成分股")
    ap.add_argument("--force", action="store_true", help="强制刷新上游缓存")
    args = ap.parse_args(argv)

    lst = concept.concept_list(refresh=args.force)
    items = lst.get("items") or []
    if not items:
        print("[concept] [warn] 概念清单为空，跳过本次构建")
        return 1
    chain = [x for x in items if x.get("kind") == "industry_chain"]
    # 活跃度 = 涨跌幅绝对值 + 成交额权重，优先覆盖真正有资金参与的概念
    def _hot(x):
        return abs(x.get("chg") or 0) * 2 + min(5.0, (x.get("amount_yi") or 0) / 100.0)
    top = sorted(chain or items, key=_hot, reverse=True)[:max(1, args.top)]
    print(f"[concept] 清单 {len(items)} 个（产业链 {len(chain)}），本次重点 {len(top)} 个")

    ok_mem, ok_kline = 0, 0
    for i, c in enumerate(top, 1):
        bk = c["bk"]
        try:
            m = concept.concept_members(bk, refresh=args.force)
            if m.get("items"):
                ok_mem += 1
        except Exception as e:
            print(f"[concept] [warn] {bk} 成分股失败：{type(e).__name__}: {e}")
        try:
            k = concept.concept_kline(bk, refresh=args.force)
            if k.get("nodes"):
                ok_kline += 1
        except Exception as e:
            print(f"[concept] [warn] {bk} 日K失败：{type(e).__name__}: {e}")
        if i % 20 == 0:
            time.sleep(0.3)

    if args.full:
        idx = concept.build_index(refresh=args.force)
    else:
        idx = _build_index_from_cache(items)
        concept._write(concept.index_path(), idx)
    print(f"[concept] 完成：成分股 {ok_mem}/{len(top)}，日K {ok_kline}/{len(top)}，"
          f"反查覆盖 {idx.get('stock_count', 0)} 只 / 扫描 {idx.get('scanned', 0)} 概念")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
