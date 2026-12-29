"""EOD 尾部挂点：把当天落盘结果渲染为公开静态页的待发布产物。

只读取现成产物，不联网、不重算指标、不修改任何现有数据文件格式：
  - snapshot/market.json、sectors.json → 每日市场级快照页（当天可公开）
  - focus_pool.json、screener/<date>.json、framework_traces → 不可变归档
  - archive + snapshot/charts → 股票永久页（严格只含 T-1 及更早）
  - docs/guides、docs/posts → 术语页与文章页

用法：python -m jobs.build_static_site [--date YYYY-MM-DD]
失败只记日志并返回 0，绝不影响 EOD 主流程退出码。
"""
from __future__ import annotations

import os
import sys
from datetime import datetime
from pathlib import Path

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import site_publish as pub
import site_render as sr
from data_paths import DATA_DIR
from scheduler.calendar import prev_trading_day

SNAP = os.path.join(DATA_DIR, "snapshot")
CHARTS = os.path.join(SNAP, "charts")
FW_DIR = os.path.join(DATA_DIR, "reports", "framework_traces")
SCREENER_DIR = os.path.join(DATA_DIR, "screener")
NEWS_DIR = os.path.join(DATA_DIR, "news")
DOCS_GUIDES = os.path.join(ROOT, "docs", "guides")
DOCS_MANUAL = os.path.join(ROOT, "docs", "manual")
DOCS_POSTS = os.path.join(ROOT, "docs", "posts")
MAX_STOCKS = 1500


def log(msg: str) -> None:
    print(f"[静态页] {msg}", flush=True)


def _load_json(path: str, default=None):
    return pub.read_json(Path(path), default)


def _market_ctx(date: str | None = None) -> dict:
    m = _load_json(os.path.join(SNAP, "market.json"), {}) or {}
    day = date or m.get("date") or ""
    sectors = _load_json(os.path.join(SNAP, "sectors.json"), []) or []
    if isinstance(sectors, dict):
        sectors = sectors.get("items") or sectors.get("data") or []
    sc = _load_json(os.path.join(SCREENER_DIR, f"{day}.json"), {}) or {}
    cur = sc.get("current") or {}
    stats = cur.get("stats") or sc.get("stats") or {}
    sig = _load_json(os.path.join(SNAP, "focus_pool.json"), {}) or {}
    if isinstance(sig, dict):
        sig_count = len(sig.get("items") or sig.get("data") or [])
    else:
        sig_count = len(sig)
    return {
        "date": day, "market": m, "sectors": sectors,
        "screener_stats": stats, "signals_count": sig_count,
        "position": m.get("position") or m.get("position_band") or "0–10%",
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def archive_today(date: str) -> dict:
    """把当天个股名单与关键字段存成不可变归档；已有则不覆盖。"""
    fp = _load_json(os.path.join(SNAP, "focus_pool.json"), {}) or {}
    items = fp.get("items") if isinstance(fp, dict) else fp
    focus = []
    for x in (items or [])[:200]:
        if isinstance(x, dict) and x.get("code"):
            focus.append({
                "code": x["code"], "name": x.get("name"), "date": x.get("date") or date,
                "type": x.get("type") or "buy", "stage": x.get("stage"),
                "sub": x.get("sub"), "pivot": x.get("pivot"), "price": x.get("price"),
                "close": x.get("close"), "chg": x.get("chg"), "vol_ratio": x.get("vol_ratio"),
                "quality": x.get("quality"), "grade": x.get("grade"), "stop": x.get("stop"),
                "rs60": x.get("rs60"), "dev250": x.get("dev250"), "dist52": x.get("dist52"),
                "slope_5w": x.get("slope_5w"), "industry": x.get("industry"),
            })
    sc = _load_json(os.path.join(SCREENER_DIR, f"{date}.json"), {}) or {}
    ac = sc.get("current") or {}
    anomaly = []
    for x in (ac.get("items") or [])[:300]:
        if isinstance(x, dict) and x.get("code"):
            anomaly.append({
                "code": x["code"], "name": x.get("name"), "date": date,
                "price": x.get("price"), "chg": x.get("chg"),
                "vol_ratio": x.get("vol_ratio"), "stage": x.get("stage"),
                "sub": x.get("sub"), "industry": x.get("industry"),
            })
    obj = {"date": date, "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
           "focus": focus, "anomaly": anomaly,
           "screener_stats": ac.get("stats") or sc.get("stats") or {},
           "signals_count": len(focus)}
    pub.save_archive(date, obj)
    return obj


def _archive_records(asof: str) -> dict[str, list[dict]]:
    """汇总截至 asof 的归档记录，按股票代码分组，日期升序。"""
    out: dict[str, list[dict]] = {}
    for d in pub.archive_dates():
        if d > asof:
            continue
        obj = pub.read_json(pub.archive_path(d), {}) or {}
        for grp in ("focus", "anomaly"):
            for x in (obj.get(grp) or []):
                c = x.get("code")
                if not c:
                    continue
                rec = dict(x)
                rec["date"] = rec.get("date") or d
                rec["kind"] = "focus" if grp == "focus" else "anomaly"
                out.setdefault(c, []).append(rec)
    for v in out.values():
        v.sort(key=lambda r: r.get("date") or "")
    return out


def _clip_chart(chart: dict, asof: str) -> dict:
    """严格按允许日裁剪图表与阶段带，杜绝公开页出现当日 K 线。"""
    dates = chart.get("dates") or []
    idx = [i for i, d in enumerate(dates) if str(d) <= asof]
    if not idx:
        return {}
    end = idx[-1]
    keep = lambda arr: (arr[:end + 1] if isinstance(arr, list) and len(arr) >= end + 1 else [])
    return {
        "dates": keep(dates), "bars": keep(chart.get("bars")),
        "ma250": keep(chart.get("ma250")), "pivot_line": keep(chart.get("pivot_line")),
        "bands": [b for b in (chart.get("bands") or [])
                  if isinstance(b, dict) and int(b.get("from_idx") or 0) <= end],
        "pivots": [p for p in (chart.get("pivots") or [])
                   if isinstance(p, dict) and str(p.get("date") or "") <= asof],
        "signals": [s for s in (chart.get("signals") or [])
                    if isinstance(s, dict) and str(s.get("date") or "") <= asof],
    }


def _framework_for(code: str, asof: str) -> dict:
    try:
        cands = [p for p in os.listdir(FW_DIR)
                 if p.startswith(code + "_") and p.endswith(".json")
                 and p[len(code) + 1:-5] <= asof]
    except OSError:
        return {}
    if not cands:
        return {}
    return _load_json(os.path.join(FW_DIR, sorted(cands)[-1]), {}) or {}


def _news_for(code: str, asof: str) -> list[dict]:
    """从已落盘的日资讯中取提及该股的条目，不联网。"""
    try:
        days = sorted(d for d in os.listdir(NEWS_DIR)
                      if len(d) == 10 and d[4] == "-" and d <= asof and d.endswith(".json"))[-3:]
    except OSError:
        return []
    out = []
    for d in days:
        obj = _load_json(os.path.join(NEWS_DIR, d), {}) or {}
        for it in (obj.get("items") or []):
            hits = (it.get("stocks") or []) if isinstance(it, dict) else []
            if any(isinstance(h, dict) and h.get("code") == code for h in hits):
                out.append({"title": it.get("title"), "url": it.get("url"),
                            "source": it.get("source"), "time": it.get("time")})
    return out[:3]


def _timeline(code: str, records: list[dict], chart: dict, asof: str) -> list[dict]:
    seen = set()
    rows = []
    for r in records:
        if r.get("kind") == "focus" and r.get("date", "") <= asof:
            key = (r["date"], r.get("type") or "buy", r.get("sub"))
            if key in seen:
                continue
            seen.add(key)
            rows.append(r)
    for s in (chart.get("signals") or []):
        d = str(s.get("date") or "")
        if not d or d > asof:
            continue
        key = (d, s.get("type") or "buy", s.get("sub"))
        if key in seen:
            continue
        seen.add(key)
        rows.append({"date": d, "type": s.get("type"), "sub": s.get("sub"),
                     "stage": s.get("stage"), "pivot": s.get("pivot"),
                     "price": s.get("price"), "vol_ratio": s.get("vol_ratio"),
                     "quality": s.get("quality"), "grade": s.get("grade")})
    rows.sort(key=lambda r: r.get("date") or "", reverse=True)
    return rows


def render_stock_pages(asof: str, publish_now: bool = False) -> int:
    """构建截至 asof 的股票永久页；publish_now=True 时同步发布到 public。"""
    records = _archive_records(asof)
    codes = set(records.keys())
    try:
        for fn in os.listdir(CHARTS):
            if fn.endswith(".json") and not fn.startswith("."):
                c = fn[:-5]
                ch = _load_json(os.path.join(CHARTS, fn), {}) or {}
                if any(str(d) <= asof for d in (ch.get("dates") or [])):
                    codes.add(c)
    except OSError:
        pass
    # 优先有归档/信号的股票，控制总页数
    ranked = sorted(codes, key=lambda c: (-len(records.get(c) or []), c))[:MAX_STOCKS]
    names = _load_json(os.path.join(SNAP, "stock_names.json"), {}) or {}
    if isinstance(names, dict):
        names = names.get("items") or names.get("names") or names
    name_map = {x.get("code"): x.get("name") for x in names if isinstance(x, dict) and x.get("code")} \
        if isinstance(names, list) else (names if isinstance(names, dict) else {})
    written = 0
    for code in ranked:
        chart = _clip_chart(_load_json(os.path.join(CHARTS, f"{code}.json"), {}) or {}, asof)
        if not chart:
            continue
        recs = records.get(code) or []
        focus = [r for r in recs if r.get("kind") == "focus"]
        sig = focus[-1] if focus else (recs[-1] if recs else {})
        name = sig.get("name") or name_map.get(code) or code
        ctx = {
            "code": code, "name": name, "asof": asof,
            "lastmod": datetime.now().strftime("%Y-%m-%d"),
            "signal": sig, "chart": chart, "bands": chart.get("bands") or [],
            "framework": _framework_for(code, asof),
            "news": _news_for(code, asof),
            "timeline": _timeline(code, recs, chart, asof),
        }
        pub.write_atomic(pub.STAGE / "stock" / code / "index.html", sr.render_stock(ctx))
        written += 1
    if publish_now:
        pub.publish_sections(("stock",))
    log(f"股票永久页 {written} 个（数据截至 {asof}）")
    return written


def collect_doc_entries() -> list[dict]:
    """只扫描白名单文档目录，汇总 front matter 供左侧菜单与上下篇使用。"""
    sources = ((DOCS_GUIDES, "guide", "guide", "指标与口径"),
               (DOCS_MANUAL, "manual", "manual", "功能使用手册"),
               (DOCS_POSTS, "posts", "post", "方法论文章"))
    entries = []
    for folder, sec, kind, default_group in sources:
        if not os.path.isdir(folder):
            continue
        for fn in sorted(os.listdir(folder)):
            if not fn.endswith(".md") or fn.startswith("."):
                continue
            slug = fn[:-3]
            text = open(os.path.join(folder, fn), encoding="utf-8").read()
            meta, content = sr._front_matter(text)
            entries.append({
                "section": sec, "slug": slug, "kind": kind, "meta": meta,
                "content": content,
                "group": meta.get("group") or default_group,
                "order": meta.get("order") or 99,
                "title": meta.get("title") or slug,
                "desc": meta.get("description") or "",
                "nav_title": meta.get("nav_title") or (meta.get("title") or slug).split("：")[0][:22],
                "url": f"/{sec}/{slug}/",
            })
    groups = list(sr.GUIDE_GROUPS) + sorted({e["group"] for e in entries} - set(sr.GUIDE_GROUPS))
    entries.sort(key=lambda e: (groups.index(e["group"]) if e["group"] in groups else len(groups),
                                int(e["order"]) if str(e["order"]).isdigit() else 99, e["slug"]))
    return entries


def render_docs(publish_now: bool = True) -> int:
    """渲染术语 / 手册 / 文章 Markdown 源，注入统一左侧菜单并生成目录页。"""
    entries = collect_doc_entries()
    for i, e in enumerate(entries):
        prev = ((entries[i - 1]["url"], entries[i - 1]["title"][:26]) if i > 0 else None,
                (entries[i + 1]["url"], entries[i + 1]["title"][:26]) if i < len(entries) - 1 else None)
        html = sr.render_doc(e["meta"], e["content"], e["kind"], e["slug"],
                             menu_html=sr.doc_menu(entries, f'{e["section"]}/{e["slug"]}'),
                             group_name=e["group"], prev_next=prev)
        pub.write_atomic(pub.STAGE / e["section"] / e["slug"] / "index.html", html)
    pub.write_atomic(pub.STAGE / "guide" / "index.html", sr.render_guide_index(entries))
    if publish_now:
        pub.publish_sections(("guide", "manual", "posts"))
    return len(entries)


def main(argv=None) -> int:
    argv = argv or []
    try:
        date = None
        if "--date" in argv:
            date = argv[argv.index("--date") + 1]
        ctx = _market_ctx(date)
        day = ctx["date"]
        if not day:
            log("market.json 缺失或没有数据日，跳过")
            return 0
        archive_today(day)
        # SVG 保留作兼容与 Pillow 缺失时的降级
        pub.write_atomic(pub.STAGE / "og" / "daily.svg", sr.render_og_svg(ctx))
        png = sr.render_og_png(ctx)
        if png:
            # X / 微信 / 雪球等平台不支持 SVG 分享图；按日期命名避免平台缓存旧图
            pub.write_bytes_atomic(pub.STAGE / "og" / "daily.png", png)
            pub.write_bytes_atomic(pub.STAGE / "og" / f"daily-{day}.png", png)
            sr.DEFAULT_OG_IMAGE = "/og/daily.png"
            ctx["og_image"] = f"/og/daily-{day}.png"
        else:
            sr.DEFAULT_OG_IMAGE = "/og/daily.svg"
            ctx["og_image"] = "/og/daily.svg"
        pub.write_atomic(pub.STAGE / "daily" / day / "index.html", sr.render_daily(ctx))
        pub.publish_sections(("daily", "og"))
        asof = prev_trading_day(day).isoformat()
        render_stock_pages(asof)
        n_doc = render_docs()
        pub.write_robots()
        pub.build_sitemaps()
        log(f"日快照 {day} 已公开；文章/术语 {n_doc} 篇；股票页待 T+1 收盘后发布")
        return 0
    except Exception as e:
        log(f"生成失败（不影响 EOD）：{type(e).__name__}: {e}")
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
