"""EOD ⑩ 盘后买点推送：按用户订阅发邮件 / Webhook。

数据源：snapshot/focus_pool.json 当日 buy 信号 + reports/framework_traces/{code}_{day}.json。
只读取现成结果，不额外抓接口；按 (day, owner, channel) 去重，失败只记日志不阻断 EOD。

用法：
    python -m jobs.send_daily_notify --dry-run
    python -m jobs.send_daily_notify --date 2026-12-25
    python -m jobs.send_daily_notify --force
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import date as _date, datetime

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import env_loader  # noqa: E402
env_loader.load_env()

from data_paths import DATA_DIR  # noqa: E402
import mailer  # noqa: E402
from db.conn import connect  # noqa: E402
from scheduler.calendar import is_trading_day  # noqa: E402

SNAP = os.path.join(DATA_DIR, "snapshot")
TRACES = os.path.join(DATA_DIR, "reports", "framework_traces")


def _load_json(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:                                     # noqa: BLE001
        return None


def buy_rows(day: str) -> list[dict]:
    """当天出现买点的股票，合并已落盘的买点评测摘要。"""
    pool = _load_json(os.path.join(SNAP, "focus_pool.json"))
    items = (pool or {}).get("items") if isinstance(pool, dict) else None
    if items is None:
        legacy = _load_json(os.path.join(SNAP, "signals.json"))
        items = legacy if isinstance(legacy, list) else []
    out = []
    for r in items or []:
        if not isinstance(r, dict) or r.get("type") != "buy":
            continue
        if str(r.get("date") or "")[:10] != day:
            continue
        code = r.get("code")
        if not code:
            continue
        row = dict(r)
        trace = _load_json(os.path.join(TRACES, f"{code}_{day}.json")) or {}
        if trace.get("framework"):
            row["framework"] = trace["framework"]
        if trace.get("risk"):
            row["risk"] = trace["risk"]
        if trace.get("input"):
            row["input"] = trace["input"]
        out.append(row)
    return out


def _subscribers() -> list[dict]:
    with connect() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM notify_subscriptions WHERE email_on=1 OR webhook_on=1").fetchall()]


def _sent(day: str, owner: str, channel: str) -> bool:
    with connect() as c:
        r = c.execute("SELECT 1 FROM notify_log WHERE day=? AND owner=? AND channel=? AND status='sent'",
                      (day, owner, channel)).fetchone()
    return bool(r)


def _mark(day: str, owner: str, channel: str, status: str, detail: str = "") -> None:
    with connect() as c:
        c.execute(
            "INSERT INTO notify_log(day,owner,channel,status,detail,created_at) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(day,owner,channel) DO UPDATE SET status=excluded.status, "
            "detail=excluded.detail, created_at=excluded.created_at",
            (day, owner, channel, status, detail[:300], datetime.now().isoformat(timespec="seconds")),
        )


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=_date.today().isoformat())
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="忽略当日去重日志重新发送")
    ap.add_argument("--only", default="", help="只发给指定 owner（调试用）")
    args = ap.parse_args(argv)
    day = args.date

    # 非交易日一律不发送邮件 / Webhook（自动 EOD 由调度器守卫，这里再守住
    # 手工执行、--force 与外部直接调用；主动点击的「发送测试邮件」不受影响）
    if not is_trading_day(day):
        print(f"[notify] {day} 非交易日，不发送邮件 / Webhook")
        return 0

    # 关注池新鲜度守卫（2026-12-30 / 12-31 连续两日事故）：关注池信号仍停在
    # 昨天时，buy_rows(day) 必然过滤出 0 条买点，绝不能据此发「今日无买点」。
    # 直接跳过（不记发送去重，也不发），等 focus_retry 把 ⑥⑦ 补齐后再发。
    pool = _load_json(os.path.join(SNAP, "focus_pool.json"))
    if isinstance(pool, dict) and pool.get("items") is not None:
        meta = pool.get("meta") or {}
        sig_as_of = str(meta.get("signals_as_of") or "")[:10]
        if sig_as_of < day:
            print(f"[notify] {day} 关注池信号截至 {sig_as_of or '未知'}，尚未更新到当日；"
                  f"不发送『今日无买点』（待 ⑥⑦ 补跑完成后再发）")
            return 0
        # 逐只覆盖口径：池子写明 coverage.ok=False（个别股票/行业仍停在 T-1）时同样拦截，
        # 不把「覆盖未齐导致的漏选」说成「今日无买点」。旧池没有 coverage 字段时按缺省放行。
        cov = meta.get("coverage") if isinstance(meta.get("coverage"), dict) else None
        if cov and cov.get("ok") is False:
            print(f"[notify] {day} 关注池逐只覆盖未达标"
                  f"（{cov.get('stocks_on_target', '-')}/{cov.get('stocks_eligible', '-')}，"
                  f"未达标行业 {len(cov.get('sectors_missing') or [])} 个）；"
                  f"不发送『今日无买点』（待 ⑥⑦ 逐只补齐后再发）")
            return 0
        # 少数长尾股连续 2 次取不到当日 K：已按上限 skipped，正常发送，
        # 但日志里写明数量，避免把「跳过的票没进买点」误当成算法漏选。
        if cov and cov.get("stocks_skipped_count"):
            print(f"[notify] 今日有 {cov.get('stocks_skipped_count')} 只个股数据未齐已跳过"
                  f"（不参与当日买点，其余个股正常）")

    rows = buy_rows(day)
    title, html_body, text_body = mailer.render_daily(day, rows)
    print(f"[notify] {day} 买点 {len(rows)} 只 · {title}")
    for r in rows:
        print(f"  · {r.get('code')} {r.get('name') or ''} chg={r.get('chg')} {mailer._summary(r)}")
    if args.dry_run:
        print("[notify] dry-run，不发送")
        return 0

    try:
        subs = _subscribers()
    except sqlite3.Error as e:
        print(f"[notify] 读取订阅失败（服务是否重启并执行过建表？）：{e}")
        return 1
    if args.only:
        subs = [s for s in subs if s.get("owner") == args.only]
    print(f"[notify] 订阅用户 {len(subs)} 个")

    ok = fail = 0
    for s in subs:
        owner = s.get("owner") or "default"
        if s.get("email_on") and mailer.valid_email(s.get("email")):
            if not (args.force or not _sent(day, owner, "email")):
                print(f"  [skip] {owner} 邮件今日已发送")
            elif not mailer.smtp_ready():
                print(f"  [warn] {owner} 发件箱 SMTP 未配置，跳过邮件")
                fail += 1
            else:
                style = s.get("mail_style") or "standard"
                if style not in mailer.MAIL_STYLES:
                    style = "standard"
                st, hb, tb = mailer.render_daily(day, rows, style=style)
                try:
                    mailer.send_email(s["email"], st, hb, tb)
                    _mark(day, owner, "email", "sent")
                    ok += 1
                    print(f"  [ok] {owner} 邮件({style}) → {s['email']}")
                except Exception as e:                    # noqa: BLE001
                    _mark(day, owner, "email", "fail", f"{type(e).__name__}: {e}")
                    fail += 1
                    print(f"  [fail] {owner} 邮件：{type(e).__name__}: {e}")
        if s.get("webhook_on") and mailer.valid_webhook(s.get("webhook")):
            if not (args.force or not _sent(day, owner, "webhook")):
                print(f"  [skip] {owner} Webhook 今日已发送")
            else:
                try:
                    mailer.send_webhook(s["webhook"], s.get("webhook_type") or "feishu",
                                        day, rows, s.get("webhook_secret") or "")
                    _mark(day, owner, "webhook", "sent")
                    ok += 1
                    print(f"  [ok] {owner} Webhook → {s.get('webhook_type')}")
                except Exception as e:                    # noqa: BLE001
                    _mark(day, owner, "webhook", "fail", f"{type(e).__name__}: {e}")
                    fail += 1
                    print(f"  [fail] {owner} Webhook：{type(e).__name__}: {e}")
    print(f"[notify] 完成：成功 {ok} · 失败 {fail}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
