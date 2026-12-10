"""市场小作文每日整理：读当天采集 inbox，去重、分真伪、按热度排序出早报。

做什么：
    rumor_collect 每半小时把传闻落进 inbox/rumors/{day}-{HHMM}.json，
    本 job 盘后/次日早上把这些副本汇总成一份可读早报：
      * 同一传闻跨轮次去重（标题相似 + URL 归一）；
      * 分三档：未证实传闻 / 已辟谣或回应 / 已证实事实（后者降为「消息面事实」不占传闻位）；
      * 五类归档 + 热度排序，热度 Top3 单列；
      * 输出 JSON（结构化，供后续 API/前端）+ Markdown（早报正文，供转发）。

为什么不直接写 news：小作文是情绪面，和事实层严格分开，避免把传闻混进资讯流。

用法（在 backend/ 目录下）：
    python -m jobs.rumor_digest --date 2026-12-10            # 整理并落盘
    python -m jobs.rumor_digest --date 2026-12-10 --dry-run  # 只打印不落盘
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import env_loader  # noqa: E402
env_loader.load_env()

from data_paths import DATA_DIR  # noqa: E402
from jobs.rumor_collect import CATEGORY_CN, INBOX  # noqa: E402

CN_TZ = timezone(timedelta(hours=8))
OUT_DIR = os.path.join(DATA_DIR, "snapshot", "rumors")
HEAT_ORDER = {"high": 3, "mid": 2, "low": 1}

# 辟谣/回应信号：出现这些词说明官方或公司已否认，归「已辟谣」而非「未证实传闻」
DEBUNK_RE = re.compile(r"辟谣|不属实|不实|回应.*传闻|澄清|否认|传闻.*不实|消息不实|假消息")
# 已证实事实信号：官方发布/落地类，降为「消息面事实」，不占传闻位
FACT_RE = re.compile(r"落地|正式|加息25基点|加息25个基点|提交10-?Q|全票通过|公布.*决议|正式通过")


def _norm_url(u: str) -> str:
    try:
        p = urlsplit((u or "").strip())
        return (p.netloc.lower().removeprefix("www.") + p.path.rstrip("/")).strip("/")
    except Exception:
        return (u or "").strip().lower()


def _norm_title(t: str) -> str:
    return "".join(ch for ch in (t or "").lower() if ch.isalnum())


def _same(a: dict, b: dict) -> bool:
    ta, tb = _norm_title(a.get("title")), _norm_title(b.get("title"))
    if not ta or not tb:
        return False
    if ta == tb or ta in tb or tb in ta:
        return True
    ua, ub = _norm_url(a.get("url")), _norm_url(b.get("url"))
    if ua and ub and ua == ub:
        return True
    return difflib.SequenceMatcher(None, ta, tb).ratio() >= 0.82


def _status(it: dict) -> str:
    """三档：debunked（已辟谣）/ fact（已证实事实）/ rumor（未证实传闻）。"""
    text = " ".join(str(it.get(k) or "") for k in ("title", "summary"))
    if DEBUNK_RE.search(text):
        return "debunked"
    if FACT_RE.search(text) and not DEBUNK_RE.search(text):
        return "fact"
    return "rumor"


def _read_inbox(day: str) -> tuple[list[dict], int, int]:
    """读当天所有采集副本，返回 (items, 文件数, 无 patch 数)。"""
    files = sorted(
        f for f in (os.path.join(INBOX, n) for n in os.listdir(INBOX))
        if os.path.isfile(f) and os.path.basename(f).startswith(day + "-")
    ) if os.path.isdir(INBOX) else []
    items: list[dict] = []
    empty = 0
    for f in files:
        try:
            d = json.load(open(f, encoding="utf-8"))
        except Exception:
            empty += 1
            continue
        patch = d.get("patch") or {}
        its = patch.get("items") or []
        if not its:
            empty += 1
            continue
        for it in its:
            if isinstance(it, dict):
                it.setdefault("_round", os.path.basename(f)[11:15])  # HHMM
                items.append(it)
    return items, len(files), empty


def digest(day: str, dry_run: bool = False) -> dict:
    raw, files, empty = _read_inbox(day)
    # 去重：按热度降序保留最强的一条（互动证据最具体）
    raw.sort(key=lambda x: (HEAT_ORDER.get(x.get("heat"), 0), len(str(x.get("heat_evidence") or ""))),
             reverse=True)
    uniq: list[dict] = []
    for it in raw:
        if any(_same(it, u) for u in uniq):
            continue
        row = dict(it)
        row["status"] = _status(row)
        uniq.append(row)

    rumors = [x for x in uniq if x["status"] == "rumor"]
    debunked = [x for x in uniq if x["status"] == "debunked"]
    facts = [x for x in uniq if x["status"] == "fact"]

    # 传闻按热度 + 类目排；同一类内保持热度序
    rumors.sort(key=lambda x: HEAT_ORDER.get(x.get("heat"), 0), reverse=True)
    by_cat: dict[str, list[dict]] = defaultdict(list)
    for it in rumors:
        by_cat[it.get("category") or "regulator"].append(it)

    top3 = []
    seen = set()
    for it in rumors:
        k = _norm_title(it.get("title"))
        if k in seen:
            continue
        seen.add(k)
        top3.append(it)
        if len(top3) == 3:
            break

    out = {
        "date": day,
        "generated_at": datetime.now(CN_TZ).isoformat(timespec="seconds"),
        "source": "rumor_collect inbox",
        "rounds": files,
        "empty_rounds": empty,
        "counts": {
            "raw": len(raw), "unique": len(uniq),
            "rumors": len(rumors), "debunked": len(debunked), "facts": len(facts),
        },
        "top3": [
            {"title": x.get("title"), "heat": x.get("heat"),
             "heat_evidence": x.get("heat_evidence"), "related": x.get("related"),
             "category": x.get("category"), "url": x.get("url")}
            for x in top3
        ],
        "categories": {
            CATEGORY_CN.get(k, k): [
                {"title": x.get("title"), "heat": x.get("heat"),
                 "heat_evidence": x.get("heat_evidence"), "summary": x.get("summary"),
                 "related": x.get("related"), "source": x.get("source"),
                 "time": x.get("time"), "url": x.get("url"), "unverified": True}
                for x in v
            ]
            for k, v in by_cat.items() if v
        },
        "debunked": [
            {"title": x.get("title"), "source": x.get("source"), "url": x.get("url"),
             "time": x.get("time"), "summary": x.get("summary")}
            for x in debunked
        ],
        "facts": [
            {"title": x.get("title"), "source": x.get("source"), "url": x.get("url")}
            for x in facts
        ],
        "disclaimer": "以上为公开渠道流传的传闻/小作文转述，均未经证实，仅供观察市场情绪，不构成买卖建议。",
    }

    if not dry_run:
        os.makedirs(OUT_DIR, exist_ok=True)
        tmp = os.path.join(OUT_DIR, f"{day}.json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=1)
        os.replace(tmp, os.path.join(OUT_DIR, f"{day}.json"))
        md = _render_md(out)
        mdtmp = os.path.join(OUT_DIR, f"{day}.md.tmp")
        with open(mdtmp, "w", encoding="utf-8") as f:
            f.write(md)
        os.replace(mdtmp, os.path.join(OUT_DIR, f"{day}.md"))
    return out


def _render_md(out: dict) -> str:
    day = out["date"]
    dt = datetime.strptime(day, "%Y-%m-%d")
    day_cn = f"{dt.year}年{dt.month}月{dt.day}日"
    c = out["counts"]
    lines = [
        f"# 市场小作文早报 · {day_cn}", "",
        f"> 采集 {out['rounds']} 轮 · 原始 {c['raw']} 条 → 去重后未证实传闻 {c['rumors']} 条 · "
        f"已辟谣 {c['debunked']} 条 · 消息面事实 {c['facts']} 条", "",
        "## 热度 Top 3", "",
    ]
    if out["top3"]:
        for i, x in enumerate(out["top3"], 1):
            lines += [
                f"**{i}. {x['title']}** `[{x['heat']}]`",
                f"- 热度依据：{x['heat_evidence'] or '无'}",
                f"- 涉及：{x['related'] or '—'}　来源：[{x.get('source') or '原文'}]({x.get('url') or '#'})",
                "",
            ]
    else:
        lines += ["_本轮无高热传闻_", ""]
    for cat, items in out["categories"].items():
        lines += [f"## {cat}（{len(items)}）", ""]
        for x in items:
            lines += [
                f"- **{x['title']}** `[{x['heat']}]` — {x['summary'] or '—'}",
                f"  热度：{x['heat_evidence'] or '无'}｜涉及：{x['related'] or '—'}｜"
                f"[{x.get('source') or '原文'}]({x.get('url') or '#'})",
                "",
            ]
    if out["debunked"]:
        lines += ["## 已辟谣 / 官方回应", ""]
        for x in out["debunked"]:
            lines.append(f"- {x['title']} — [{x.get('source') or '原文'}]({x.get('url') or '#'})")
        lines.append("")
    lines += ["---", "", out["disclaimer"], ""]
    return "\n".join(lines)


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="市场小作文每日整理（去重/分类/热度早报）")
    ap.add_argument("--date", default=None, help="YYYY-MM-DD，默认北京时间今天")
    ap.add_argument("--dry-run", action="store_true", help="只打印摘要，不落盘")
    a = ap.parse_args()
    day = a.date or datetime.now(CN_TZ).strftime("%Y-%m-%d")
    out = digest(day, dry_run=a.dry_run)
    print(json.dumps({"date": day, "counts": out["counts"], "top3": [x["title"] for x in out["top3"]],
                      "categories": {k: len(v) for k, v in out["categories"].items()},
                      "dry_run": a.dry_run}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
