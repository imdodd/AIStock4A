"""从清仓台账 + 写入日志重建被误删的持仓，写入 owner=default。

背景：files 模式下所有用户共用一份 holdings.json，任何登录用户都能删公共清单；
      删持仓时会往 realized.json 结转一条带 cost/quantity/group/buy_date 的记录，
      据此可以把被删的持仓还原出来。

前置：必须先把 .env 的 STORAGE_READ 改成 db 并重启一次（让 bootstrap 把文件数据
      灌进库），否则本脚本写的 default 分区会在切换模式时被文件覆盖。

用法（任意目录均可）：
    cd ~/AIStock4A/backend
    python3 ../tools/restore_holdings.py                       # 预演：只打印，不写
    python3 ../tools/restore_holdings.py --apply               # 落库：覆盖 default 的 holdings
    python3 ../tools/restore_holdings.py --codes sh600177,sh603998   # 手动指定代码
    python3 ../tools/restore_holdings.py --min-count 18        # 指定从日志取哪一批
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from dataclasses import replace
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND = os.path.join(ROOT, "backend")
sys.path.insert(0, BACKEND)

from data_paths import DATA_DIR  # noqa: E402

PORT = os.path.join(DATA_DIR, "portfolio")
LOG = os.path.join(PORT, "holdings.log")
REALIZED = os.path.join(PORT, "realized.json")


def pick_from_log(path: str, min_count: int | None = None):
    """取清空前最完整的持仓快照。

    默认自动取日志里出现过的最大 write 行数对应的最后一条 —— 那才是删除
    开始前最完整的一批。固定阈值会取到"已经删掉几只之后"的快照，导致漏股。
    min_count 显式给出时，退化为取最后一条 write >= 该行数且代码数吻合的快照。
    """
    if not os.path.exists(path):
        return None
    parsed = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            m = re.match(r"(\S+)\s+write\s+(\d+)\s+rows:\s*(.*)", line.strip())
            if not m:
                continue
            ts, n = m.group(1), int(m.group(2))
            codes = [c.strip() for c in m.group(3).split(",") if c.strip()]
            if len(codes) == n and codes:
                parsed.append((ts, n, codes))
    if not parsed:
        return None
    if min_count is None:
        peak = max(n for _, n, _ in parsed)
        return next((x for x in reversed(parsed) if x[1] == peak), None)
    return next((x for x in reversed(parsed) if x[1] >= min_count), None)


def realized_index(path: str) -> dict:
    """按 code 建索引，同一只取 recorded_at 最新的一条。"""
    out: dict = {}
    if not os.path.exists(path):
        return out
    for r in json.load(open(path, encoding="utf-8")):
        c = r.get("code")
        if not c:
            continue
        if c not in out or (r.get("recorded_at") or "") > (out[c].get("recorded_at") or ""):
            out[c] = r
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="不指定则只预演")
    ap.add_argument("--min-count", type=int, default=None,
                    help="显式指定最小行数；默认自动取日志里出现过的最大批次")
    ap.add_argument("--codes", help="逗号分隔，手动指定；不给则从日志自动取")
    ap.add_argument("--db", help="sqlite 路径，默认取 ASTOCK_DB_PATH/环境配置")
    args = ap.parse_args()

    picked = pick_from_log(LOG, args.min_count)
    if args.codes:
        codes = [c.strip() for c in args.codes.split(",") if c.strip()]
        src = "--codes（手动）"
    elif picked:
        ts, n, codes = picked
        src = f"日志 {ts} write {n} rows"
    else:
        print("没找到可用的持仓清单，请用 --codes 手动指定")
        return 2

    idx = realized_index(REALIZED)
    rows, missing = [], []
    for c in codes:
        e = idx.get(c, {})
        cost, qty = e.get("cost"), e.get("quantity")
        if cost is None or qty is None:
            missing.append(c)
        rows.append({
            "code": c,
            "name": e.get("name") or c,
            "cost": cost,
            "quantity": qty,
            "added_at": e.get("buy_date"),
            "note": None,
            "group": e.get("group"),
        })

    print(f"清单来源: {src}  共 {len(rows)} 只")
    for r in rows:
        print("  {code:<10} {name:<10} cost={cost} qty={quantity} group={group} buy={added_at}".format(**r))
    if missing:
        print(f"\n⚠ {len(missing)} 只在台账里缺成本/数量，恢复后需手工补：{','.join(missing)}")
    if not args.apply:
        print("\n[预演] 未写库。确认无误后加 --apply")
        return 0

    from db import conn as conn_mod
    from db.repository import SqliteRepository
    from auth import current_owner

    cfg = replace(conn_mod.load_config(), owner="default")
    if args.db:
        cfg = replace(cfg, path=args.db)
    repo = SqliteRepository(cfg)

    if os.path.exists(cfg.path) and cfg.path != ":memory:":
        bak = cfg.path + "." + datetime.now().strftime("%Y%m%d-%H%M%S") + ".bak"
        try:
            s = sqlite3.connect(cfg.path)
            d = sqlite3.connect(bak)
            s.backup(d)
            d.close()
            s.close()
            print(f"[备份] 已在线备份库到 {bak}")
        except Exception as exc:
            print(f"[备份] 失败但不中断：{type(exc).__name__}: {exc}")

    tok = current_owner.set("default")
    try:
        now = datetime.now().isoformat(timespec="seconds")
        repo.replace_all("holdings", [({"code": r["code"]}, r, now) for r in rows])
    finally:
        current_owner.reset(tok)

    got = [r["code"] for r in repo.list_rows_insertion("holdings")]
    print(f"\n[完成] owner=default 现有 {len(got)} 只：{','.join(got)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
