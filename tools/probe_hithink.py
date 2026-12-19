"""同花顺资讯接口独立探针（只读，不进业务链，不写业务数据）。

目的：用真实 API Key 实测「资讯事件」公开接口的字段能否对接本项目
fetch_news.RawItem 契约（title / url必须http / source / time 四项非空），
产出字段映射表与契约通过率，为「是否接入」提供实测依据。

安全约束：
  - Key 只从环境变量 HITHINK_FINANCE_API_KEY 或 .secrets/hithink.json 读取；
  - 本脚本绝不打印 Key，报告与响应摘要都不含 Key；
  - 原始响应体不落盘（避免大结果/敏感文本），只落地字段名与样本条数。

用法：
  python tools/probe_hithink.py                 # 探测全部接口
  python tools/probe_hithink.py --only flash,stock_timeline
  python tools/probe_hithink.py --delay 1.0     # 请求间隔秒（默认0.6，防秒限）
  python tools/probe_hithink.py --code 300033.SZ  # 指定测试标的（默认600519.SH）

依赖：仅标准库 urllib / json / datetime。退出码 0=探测完成，2=缺 key。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 先加载仓库 .env（与服务入口 main.py 同款），确保 ASTOCK_DATA_DIR 一致；
# 真实环境变量优先，load_env 不会覆盖已有值。
sys.path.insert(0, os.path.join(ROOT, "backend"))
try:
    import env_loader
    env_loader.load_env()
except Exception:                          # 无 env_loader 时退回仅环境变量
    pass


def _data_dir() -> str:
    """与 backend/data_paths.py 同规则：跟随 ASTOCK_DATA_DIR，默认 backend/data。

    配置页把 key 写进 DATA_DIR/.secrets/，探针必须读同一处，否则会出现
    「页面显示已保存、探针却报缺 key」的错位。
    """
    raw = (os.environ.get("ASTOCK_DATA_DIR") or "").strip()
    base = os.path.join(ROOT, "backend")
    return os.path.abspath(raw if os.path.isabs(raw) else os.path.join(base, raw)) \
        if raw else os.path.join(base, "data")


SECRET_FILE = os.path.join(_data_dir(), ".secrets", "hithink.json")
REPORT = os.path.join(_data_dir(), "reports", "hithink_probe.json")
BASE = "https://fuyao.aicubes.cn"

TIMEOUT = 15
UA = {"User-Agent": "Mozilla/5.0 (compatible; AStockProbe/1.0)",
      "Accept": "application/json"}


def _key() -> str:
    # 文件优先：配置页 /api/config/save 与 tools/set_hithink_key.py 写入同一文件，
    # 保存后即时生效；环境变量只作兜底。与 datasource.hithink.key() 保持一致。
    try:
        with open(SECRET_FILE, encoding="utf-8") as f:
            file_key = str((json.load(f) or {}).get("api_key") or "").strip()
    except Exception:
        file_key = ""
    if file_key:
        return file_key
    return (os.environ.get("HITHINK_FINANCE_API_KEY") or "").strip()


def _key_source() -> str:
    """只标注来源类别，绝不回显 key 值。"""
    try:
        with open(SECRET_FILE, encoding="utf-8") as f:
            if str((json.load(f) or {}).get("api_key") or "").strip():
                return "配置文件（配置页 / 命令行工具）"
    except Exception:
        pass
    return "环境变量" if os.environ.get("HITHINK_FINANCE_API_KEY") else "未配置"


def _get(path: str, params: dict) -> dict:
    """单次 GET，返回 {http, code, message, request_id, data, err}。不重试。"""
    url = BASE + path + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={**UA, "X-api-key": KEY})
    out = {"http": None, "code": None, "message": "", "request_id": "",
           "data": None, "err": ""}
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            out["http"] = r.status
            body = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        out["http"] = e.code
        body = e.read().decode("utf-8", "replace")
    except Exception as e:
        out["err"] = f"{type(e).__name__}: {e}"
        return out
    try:
        d = json.loads(body)
    except Exception:
        out["err"] = "响应非 JSON"
        return out
    out["code"] = d.get("code")
    out["message"] = str(d.get("message") or "")
    out["request_id"] = str(d.get("request_id") or "")
    out["data"] = d.get("data")
    return out


def _items(data) -> list:
    if isinstance(data, dict):
        for k in ("items", "list", "records"):
            v = data.get(k)
            if isinstance(v, list):
                return v
    return []


def _first(item: dict, *names):
    """按候选字段名取第一个非空值。"""
    for n in names:
        v = item.get(n)
        if v not in (None, "", 0):
            return v
    return None


def _valid(item: dict) -> tuple[bool, list]:
    """对齐 news_update.valid_item 的四条红线，返回 (通过, 缺失项)。"""
    missing = []
    if not str(item.get("title") or "").strip():
        missing.append("title")
    u = str(item.get("url") or "")
    if not u.startswith(("http://", "https://")):
        missing.append("url(http)")
    if not str(item.get("source") or "").strip():
        missing.append("source")
    if not str(item.get("time") or "").strip():
        missing.append("time")
    return (not missing), missing


def _report_item(sample: dict, mapping: dict, source_name: str) -> dict:
    """把同花顺一条样本按映射规则拼成 RawItem，跑红线校验，返回诊断。"""
    fields = sorted(sample.keys()) if isinstance(sample, dict) else []
    mapped = {}
    for target, candidates in mapping.items():
        mapped[target] = _first(sample, *candidates) if isinstance(sample, dict) else None
    # source 允许由探针补固定值（真实接入时 provider 也会这么做）
    if not mapped.get("source"):
        mapped["source"] = source_name
    ok, missing = _valid(mapped)
    # 不回显标题/摘要原文，只回显字段类型，避免大文本与敏感内容
    shape = {k: (type(v).__name__ if v is not None else "null") for k, v in mapped.items()}
    return {"ok": ok, "missing": missing, "mapped_field_types": shape,
            "source_fields": fields}


def _summarize_resp(name: str, label: str, resp: dict, mapping: dict,
                    source_name: str, note: str = "") -> dict:
    items = _items(resp.get("data"))
    row = {
        "接口": name, "说明": label,
        "http": resp["http"], "code": resp["code"],
        "message": resp["message"], "err": resp["err"],
        "样本条数": len(items),
        "契约": None, "备注": note,
    }
    if resp["code"] == 4001 or resp["http"] == 429:
        row["备注"] = (row["备注"] + " | 触发限流：" + resp["message"]).strip(" |")
    if items and isinstance(items[0], dict):
        row["契约"] = _report_item(items[0], mapping, source_name)
    else:
        row["契约"] = {"ok": None, "missing": [], "message": "无样本，未校验"}
    return row


# 每个接口的字段映射：RawItem字段 -> 同花顺候选字段名（按优先级）
MAP_FLASH = {"title": ("title",), "url": ("encoded_url", "url"),
             "source": ("source",), "time": ("create_time_ms", "time"),
             "raw_summary": ("summary",)}
MAP_TIMELINE = {"title": ("title",), "url": ("jump_url", "url"),
                "source": ("source",), "time": ("publish_time_ms", "date"),
                "raw_summary": ("summary",)}
MAP_NOTICE = {"title": ("title",), "url": ("pc_url", "url"),
              "source": ("source",), "time": ("date", "time"),
              "raw_summary": ("summary",)}
MAP_ANOMALY = {"title": ("tag_name", "title"), "url": ("link_url", "url"),
               "source": ("source",), "time": ("create_time", "first_publish_time"),
               "raw_summary": ("analysis_content",)}
MAP_TOPIC = {"title": ("title", "name"), "url": ("url", "link_url", "jump_url"),
             "source": ("source",),
             "time": ("source_created_at", "source_updated_at", "create_time", "publish_time", "date"),
             "raw_summary": ("summary", "description")}


def probe_all(code: str, only: set[str] | None, delay: float) -> dict:
    rows: list[dict] = []
    ctx: dict = {}

    def run(key: str, name: str, label: str, path: str, params: dict,
            mapping: dict, source_name: str, note: str = ""):
        if only and key not in only:
            rows.append({"接口": name, "说明": label, "状态": "跳过"})
            return
        r = _get(path, params)
        rows.append(_summarize_resp(name, label, r, mapping, source_name, note))
        ctx[key] = r
        if delay:
            time.sleep(delay)

    end = dt.date.today()
    begin = end - dt.timedelta(days=3)

    # 1) 标的检索：验证 key 有效 + 代码格式
    run("ticker", "标的检索", "GET /api/meta/tickers/search", "/api/meta/tickers/search",
        {"q": code.split(".")[0], "limit": 3}, {}, "同花顺")

    # 2) 快讯列表（A股栏目 21103）
    run("flash", "快讯列表", "GET /api/news/flash/list (A股)", "/api/news/flash/list",
        {"tag_id": 21103, "seq": "0"}, MAP_FLASH, "同花顺快讯")

    # 3) 快讯刷新：用快讯列表首条的 seq + create_time_ms
    flash_items = _items((ctx.get("flash") or {}).get("data"))
    if flash_items and isinstance(flash_items[0], dict):
        f0 = flash_items[0]
        rp = {"tag_id": 21103, "seq": str(f0.get("seq") or "0"),
              "create_time_ms": f0.get("create_time_ms") or 0}
        run("flash_refresh", "快讯刷新", "GET /api/news/flash/refresh",
            "/api/news/flash/refresh", rp, MAP_FLASH, "同花顺快讯",
            "依赖快讯列表首条的 seq/create_time_ms")
    else:
        rows.append({"接口": "快讯刷新", "状态": "跳过（无可用游标）"})

    # 4) 个股分时新闻（核心：按 thscode 精确取）
    run("stock_timeline", "个股分时新闻", "GET /api/news/stock/timeline-list",
        "/api/news/stock/timeline-list", {"thscode": code, "offset": "first", "size": 10},
        MAP_TIMELINE, "同花顺资讯",
        "验证按代码取能否解决 evidence.news() 按名字搜混同名公司")

    # 5) 公告列表
    run("notice", "公告列表", "GET /api/news/notice/list", "/api/news/notice/list",
        {"thscode": code, "ctime": "0", "limit": 5, "classify": "all"},
        MAP_NOTICE, "同花顺公告")

    # 6) 公告详情与解读：用公告列表首条 seq
    notice_items = _items((ctx.get("notice") or {}).get("data"))
    if notice_items and isinstance(notice_items[0], dict):
        seq = notice_items[0].get("seq")
        run("notice_detail", "公告详情解读", "GET /api/news/notice/detail",
            "/api/news/notice/detail", {"seq": str(seq)}, MAP_NOTICE, "同花顺公告",
            "验证结构化解读 summary.items[].title/content")
    else:
        rows.append({"接口": "公告详情解读", "状态": "跳过（无 seq）"})

    # 7) 异动解读（日期范围，限定个股）
    run("anomaly", "异动解读", "GET /api/news/anomaly/analysis",
        "/api/news/anomaly/analysis",
        {"begin_date": begin.isoformat(), "end_date": end.isoformat(), "thscode": code},
        MAP_ANOMALY, "同花顺异动解读",
        "验证 analysis_content/key_word_list 能否喂给 news_judge")

    # 8) 热门深度专题
    run("topic", "热门专题", "GET /api/news/topic/hot-list", "/api/news/topic/hot-list",
        {}, MAP_TOPIC, "同花顺专题")

    # 9) 资讯详情：用快讯首条 encoded_url 文件名做 encoded_seq
    if flash_items and isinstance(flash_items[0], dict):
        eu = str(flash_items[0].get("encoded_url") or "")
        m = re.search(r"/([^/]+)\.shtml", eu)
        if m:
            run("article", "资讯详情", "GET /api/news/article/detail",
                "/api/news/article/detail", {"encoded_seq": m.group(1), "client_type": "pc"},
                MAP_TOPIC, "同花顺资讯", "encoded_seq 取自快讯 encoded_url 文件名；client_type=pc 为实测必需参数")

    # 汇总
    checked = [r for r in rows if isinstance(r.get("契约"), dict)
               and r["契约"].get("ok") is not None]
    passed = sum(1 for r in checked if r["契约"]["ok"])
    rate = round(passed / len(checked) * 100, 1) if checked else None
    return {
        "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "base": BASE, "test_code": code, "key_source": _key_source(),
        "key_masked": _mask(KEY), "delay": delay,
        "contract": "fetch_news.RawItem / news_update.valid_item 四条红线",
        "contract_pass": f"{passed}/{len(checked)}" if checked else "无样本",
        "contract_pass_rate": rate,
        "rows": rows,
        "disclaimer": "本探针只读探测，不写业务数据；结果为接口实测，不构成买卖建议。",
    }


def _mask(key: str) -> str:
    return (key[:4] + "*" * (len(key) - 8) + key[-4:]) if len(key) > 8 else "*" * len(key)


def main() -> int:
    global KEY
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="同花顺资讯接口独立探针（只读）")
    ap.add_argument("--only", default=None, help="逗号分隔，只测指定项（如 flash,stock_timeline）")
    ap.add_argument("--delay", type=float, default=0.6, help="请求间隔秒，默认0.6")
    ap.add_argument("--code", default="600519.SH", help="测试标的同花顺代码，默认600519.SH")
    a = ap.parse_args()

    KEY = _key()
    if not KEY:
        print(json.dumps({"ok": False,
                          "error": "未找到同花顺 API Key。请在配置页（右上角齿轮 → Key 配置）填写并保存，"
                                   "或运行 python tools/set_hithink_key.py 输入，或设环境变量 HITHINK_FINANCE_API_KEY。"},
                         ensure_ascii=False))
        return 2

    only = {x.strip() for x in a.only.split(",")} if a.only else None
    print(f"[探测] key={_mask(KEY)} 标的={a.code} 间隔={a.delay}s（key 不会写入报告）")
    report = probe_all(a.code, only, a.delay)

    os.makedirs(os.path.dirname(REPORT), exist_ok=True)
    with open(REPORT, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)

    # 控制台只打印摘要表（不含 key、不含原文）
    print(f"\n{'接口':<14}{'HTTP':>6}{'code':>7}{'样本':>6}  契约校验")
    print("-" * 62)
    for r in report["rows"]:
        if r.get("状态") == "跳过" or "状态" in r:
            print(f"{r.get('接口',''):<14}{'—':>6}{'—':>7}{'—':>6}  {r.get('状态','')}")
            continue
        c = r.get("契约") or {}
        verdict = ("通过" if c.get("ok") else
                   ("缺:" + ",".join(c.get("missing") or []) if c.get("ok") is None else "待校验"))
        if c.get("message"):
            verdict = c["message"]
        print(f"{r['接口']:<14}{str(r.get('http') or ''):>6}{str(r.get('code') or ''):>7}"
              f"{str(r.get('样本条数') or 0):>6}  {verdict}")
    print("-" * 62)
    print(f"契约通过率: {report['contract_pass']} ({report['contract_pass_rate']}%)")
    print(f"报告已写入: {REPORT}")
    print("提示：字段映射与缺失项见报告 JSON；原始响应与 key 均未落盘。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
