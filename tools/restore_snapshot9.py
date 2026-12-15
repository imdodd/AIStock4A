"""从 12-14 持仓截图恢复 9 只持仓到 owner=default。

背景：云端切 files 模式时公共清单被某登录用户清空；realized/backup 已轮转丢失，
      只有 12-14 截图里这 9 只的成本/数量是准确的。用户选择只恢复这 9 只。

策略：**追加**而非覆盖 —— 只补这 9 只里 default 当前没有的代码，
      已有的（比如今晚新建的仓）一律不动，避免二次破坏。

用法：
    cd ~/AIStock4A/backend
    python3 ../tools/restore_snapshot9.py          # 预演
    python3 ../tools/restore_snapshot9.py --apply  # 落库
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import replace
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND = os.path.join(ROOT, "backend")
sys.path.insert(0, BACKEND)

# 12-14 截图识别结果：代码, 名称, 成本, 数量
SNAPSHOT = [
    ("sh600177", "雅戈尔",   9.80,  5000),
    ("sh603998", "方盛制药", 11.63,  4900),
    ("sh600079", "ST人福",   22.35,  2400),
    ("sh600320", "振华重工", 4.58,  13000),
    ("sh600398", "海澜之家", 7.12,   7200),
    ("sz000895", "双汇发展", 27.94,  2000),
    ("sh601668", "中国建筑", 4.84,   1200),
    ("sz002567", "唐人神",   4.24,  12000),
    ("sh600704", "物产中大", 5.23,   9800),
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="不指定则只预演")
    ap.add_argument("--db", help="sqlite 路径，默认取环境配置")
    args = ap.parse_args()

    from db import conn as conn_mod
    from db.repository import SqliteRepository
    from auth import current_owner

    cfg = replace(conn_mod.load_config(), owner="default")
    if args.db:
        cfg = replace(cfg, path=args.db)

    # 读当前 default 持仓（在 owner 上下文内）
    tok = current_owner.set("default")
    repo = SqliteRepository(cfg)
    try:
        existing = {r["code"] for r in repo.list_rows_insertion("holdings") if r.get("code")}
    finally:
        current_owner.reset(tok)

    to_add = [(c, n, cost, qty) for c, n, cost, qty in SNAPSHOT if c not in existing]
    to_skip = [(c, n) for c, n, _, _ in SNAPSHOT if c in existing]

    print("=== 恢复预演（owner=default）===")
    print("当前 default 已有 %d 只" % len(existing))
    print("\n将追加 %d 只：" % len(to_add))
    for c, n, cost, qty in to_add:
        print("  %-10s %-8s cost=%-7s qty=%s" % (c, n, cost, qty))
    if to_skip:
        print("\n跳过（已存在，不动）：")
        for c, n in to_skip:
            print("  %-10s %s" % (c, n))

    if not args.apply:
        print("\n[预演] 未写库。确认无误后加 --apply")
        return 0

    # 在线备份
    if os.path.exists(cfg.path) and cfg.path != ":memory:":
        bak = cfg.path + "." + datetime.now().strftime("%Y%m%d-%H%M%S") + ".bak"
        try:
            s = sqlite3_connect(cfg.path)
            d = sqlite3_connect(bak)
            s.backup(d)
            d.close()
            s.close()
            print("\n[备份] 库已备份到 %s" % bak)
        except Exception as exc:
            print("\n[备份] 失败但不中断：%s: %s" % (type(exc).__name__, exc))

    # 追加写入（用 put_row 单条写，保留已有行）
    tok = current_owner.set("default")
    try:
        now = datetime.now().isoformat(timespec="seconds")
        for c, n, cost, qty in to_add:
            row = {"code": c, "name": n, "cost": cost, "quantity": float(qty),
                   "added_at": "2026-12-14", "note": None, "group": None}
            repo.put_row("holdings", {"code": c}, row)
            print("  + %s %s" % (c, n))
    finally:
        current_owner.reset(tok)

    got = [r["code"] for r in repo.list_rows_insertion("holdings") if r.get("code")]
    print("\n[完成] owner=default 现有 %d 只：" % len(got))
    print("  " + ",".join(got))
    return 0


def sqlite3_connect(path: str):
    import sqlite3
    return sqlite3.connect(path)


if __name__ == "__main__":
    sys.exit(main())
