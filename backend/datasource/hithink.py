"""同花顺金融数据 API 数据源（资讯兜底源，已接入 fetch_news 的 none 档）。

设计定位
    与 tushare.py 同层的可选源：有 key 才可用，无 key 时 available() 返回 False，
    jobs.fetch_news 的 none 档固定源会自动跳过，现有链路零影响。

凭据读取（与 config_api._state / tools/probe_hithink.py 一致）
    1. data/.secrets/hithink.json 的 api_key —— 配置页写入，文件优先（保存即生效）；
    2. 环境变量 HITHINK_FINANCE_API_KEY —— 兜底。
    两者都不打印、不写日志、不进 Git。

已接入范围（2026-12-19 探针实测契约 4/4 通过后）
    - news()：快讯列表 + 热门专题，字段映射来自实测报告，在 fetch_news 的 none 档
      排在东财/新浪之后作兜底（按主题词本地过滤，走 make_item 统一契约）。
    - stock_news()：个股分时新闻，按 thscode 精确取（to_thscode 做代码转换），
      只在 /api/stock/news 供前端个股详情展示，不过判断层、不写 news.json，
      与宏观资讯链路完全隔离。无 key / 取数失败静默返回空。
    - 公告列表：契约实测通过，暂无展示场景，未接。
    - 行情类（涨停池 / 个股资金流 / ETF 份额 / 板块资金排行与历史 / 板块日K）：
      字段与权限均未实测，**不接**，接了会静默取错数。
    - **大盘申万资金流（datasource.sectorflow）永不接同花顺**：同花顺概念分类与
      本地申万二级 124 个行业不是一套口径，混用会导致板块对不上。
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from data_paths import DATA_DIR   # 跟随 ASTOCK_DATA_DIR：配置页写哪，探针/数据源就读哪

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SECRET_FILE = os.path.join(DATA_DIR, ".secrets", "hithink.json")
BASE = "https://fuyao.aicubes.cn"
TIMEOUT = 15
UA = {"User-Agent": "Mozilla/5.0 (compatible; AStockDataSource/1.0)",
      "Accept": "application/json"}

# 与 fallback.RateLimiter 同款：同花顺公开接口有秒级限流（429 / code=4001），
# 探针默认 0.6s 间隔；这里给业务调用留 60 秒 90 次的保守上限。
try:
    from datasource.fallback import RateLimiter
    _LIMITER = RateLimiter(max_calls=90, window=60.0)
except Exception:                                  # pragma: no cover
    _LIMITER = None

# 接口路径（来源：探针 tools/probe_hithink.py，实测前不启用业务调用）
ENDPOINTS = {
    "ticker_search": "/api/meta/tickers/search",
    "flash_list": "/api/news/flash/list",
    "flash_refresh": "/api/news/flash/refresh",
    "stock_timeline": "/api/news/stock/timeline-list",
    "notice_list": "/api/news/notice/list",
    "notice_detail": "/api/news/notice/detail",
    "anomaly": "/api/news/anomaly/analysis",
    "topic": "/api/news/topic/hot-list",
    "article": "/api/news/article/detail",
}

# RawItem 字段候选映射（title / url 必须 http / source / time 四项非空）
# 来源：探针脚本同名常量；实测报告出来后以此为准校准。
RAW_MAPS: dict[str, dict[str, tuple[str, ...]]] = {
    "flash":     {"title": ("title",), "url": ("encoded_url", "url"),
                  "source": ("source",), "time": ("create_time_ms", "time"),
                  "raw_summary": ("summary",)},
    "timeline":  {"title": ("title",), "url": ("jump_url", "url"),
                  "source": ("source",), "time": ("publish_time_ms", "date"),
                  "raw_summary": ("summary",)},
    "notice":    {"title": ("title",), "url": ("pc_url", "url"),
                  "source": ("source",), "time": ("date", "time"),
                  "raw_summary": ("summary",)},
    "anomaly":   {"title": ("tag_name", "title"), "url": ("link_url", "url"),
                  "source": ("source",), "time": ("create_time", "first_publish_time"),
                  "raw_summary": ("analysis_content",)},
    # 实测（2026-12-19）：热门专题时间字段是 source_created_at/source_updated_at，
    # 原猜的 create_time/publish_time/date 全不存在 → 四红线缺 time。
    "topic":     {"title": ("title", "name"), "url": ("url", "link_url", "jump_url"),
                  "source": ("source",),
                  "time": ("source_created_at", "source_updated_at", "create_time", "publish_time", "date"),
                  "raw_summary": ("summary", "description")},
}

# RawItem 四红线：与 jobs/news_update.valid_item() 保持一致
RAW_FIELDS = ("title", "url", "source", "time")


def key() -> str:
    """返回当前生效的 key（文件优先、环境变量兜底），永不打印。"""
    try:
        with open(SECRET_FILE, encoding="utf-8") as f:
            file_key = str((json.load(f) or {}).get("api_key") or "").strip()
    except Exception:
        file_key = ""
    if file_key:
        return file_key
    return (os.environ.get("HITHINK_FINANCE_API_KEY") or "").strip()


def available() -> bool:
    """无 key 返回 False：挂进 Provider 链时由 first_ok 自动跳过。"""
    return bool(key())


def _get(path: str, params: dict | None = None, *, timeout: int = TIMEOUT) -> dict:
    """单次 GET，返回 {http, code, message, request_id, data, err}。

    供未来业务 Provider 与探针共用；本模块当前不被业务链调用。
    """
    k = key()
    if not k:
        return {"http": None, "code": None, "message": "NO_KEY", "request_id": "",
                "data": None, "err": "未配置同花顺 API Key"}
    if _LIMITER is not None:
        _LIMITER.wait()
    url = BASE + path + ("?" + urllib.parse.urlencode(params or {}) if params else "")
    req = urllib.request.Request(url, headers={**UA, "X-api-key": k})
    out: dict[str, Any] = {"http": None, "code": None, "message": "", "request_id": "",
                           "data": None, "err": ""}
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            out["http"] = r.status
            body = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        out["http"] = e.code
        body = e.read().decode("utf-8", "replace")
    except Exception as e:                          # noqa: BLE001
        out["err"] = f"{type(e).__name__}: {e}"
        return out
    try:
        obj = json.loads(body)
        if isinstance(obj, dict):
            out["code"] = obj.get("code")
            out["message"] = str(obj.get("message") or "")
            out["request_id"] = str(obj.get("request_id") or "")
            out["data"] = obj.get("data")
        else:
            out["err"] = "响应不是 JSON 对象"
    except Exception as e:                          # noqa: BLE001
        out["err"] = f"JSON 解析失败: {type(e).__name__}: {e}"
    # 429 / code=4001：交给调用方记退避；这里只透传，不静默吞掉
    return out


def to_raw_item(sample: dict, kind: str, source_name: str) -> dict | None:
    """把同花顺一条资讯样本映射成 RawItem；四红线不全返回 None。

    `kind` 取 RAW_MAPS 的键（flash/timeline/notice/anomaly/topic）。
    实测通过后才会被业务 Provider 调用。
    """
    mapping = RAW_MAPS.get(kind) or {}
    row: dict[str, Any] = {}
    for target, candidates in mapping.items():
        row[target] = next((sample[c] for c in candidates
                            if isinstance(sample, dict) and sample.get(c) not in (None, "", 0)),
                           None)
    if not row.get("source"):
        row["source"] = source_name
    if not str(row.get("title") or "").strip():
        return None
    u = str(row.get("url") or "")
    if not u.startswith(("http://", "https://")):
        return None
    if not str(row.get("source") or "").strip() or not str(row.get("time") or "").strip():
        return None
    return {k: row[k] for k in (*RAW_FIELDS, "raw_summary") if k in row}


def _items(data: Any) -> list[dict]:
    """兼容 list 与 {items: [...]} 两种返回包装（异动解读实测用 items 包装）。"""
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for key in ("items", "list", "data"):
            v = data.get(key)
            if isinstance(v, list):
                return [x for x in v if isinstance(x, dict)]
    return []


def news(kinds: tuple[str, ...] = ("flash", "topic"), limit: int = 20) -> list[dict]:
    """取实测通过的资讯接口，返回 RawItem 契约候选（不含 provider/query 字段）。

    只接受 flash / topic —— 其余接口未接业务链；单接口失败只跳过，不抛给上层
    （由 fetch_news 记错误）。无 key 直接返回空列表，调用方无需先判 available。
    """
    if not available():
        return []
    limit = max(1, int(limit))
    out: list[dict] = []
    for kind in kinds:
        if kind not in ("flash", "topic"):
            continue
        if kind == "flash":
            path, params, src = (ENDPOINTS["flash_list"],
                                 {"tag_id": 21103, "seq": "0"}, "同花顺快讯")
        else:
            path, params, src = ENDPOINTS["topic"], {}, "同花顺专题"
        resp = _get(path, params)
        if resp.get("err") or resp.get("code") not in (0, "0"):
            continue
        for sample in _items(resp.get("data")):
            row = to_raw_item(sample, kind, src)
            if row:
                out.append(row)
        if len(out) >= limit:      # 每个接口取完再判，避免快讯把专题候选挤掉
            break
    return out[:limit]


def to_thscode(code: str) -> str:
    """本项目代码（sh600968 / sz000039 / 600968 / 600968.SH）→ 同花顺 600968.SH。

    - sh/sz 前缀：按前缀定市场；
    - 纯 6 位数字：6/9 开头沪市，其余深市；
    - 已是 600968.SH 形式：原样返回。
    无法识别时返回空串，调用方据此跳过，不猜代码。
    """
    s = str(code or "").strip().lower()
    if not s:
        return ""
    if s.endswith((".sh", ".sz", ".bj")):
        return s[:-3].upper() + s[-3:].upper()
    digits = s[2:] if s[:2] in ("sh", "sz", "bj") else s
    if not digits.isdigit() or len(digits) != 6:
        return ""
    if digits[0] in ("6", "9"):
        return digits + ".SH"
    if digits[0] in ("8", "4"):
        return digits + ".BJ"
    return digits + ".SZ"


def _fmt_time(v: Any) -> str:
    """毫秒时间戳 / 秒时间戳 / 时间字符串 → YYYY-MM-DD HH:MM；失败返回原值字符串。"""
    from datetime import datetime, timezone, timedelta
    if isinstance(v, (int, float)) and v > 0:
        try:
            ts = v / 1000 if v > 1e11 else v
            return datetime.fromtimestamp(ts, timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
        except Exception:
            pass
    return str(v or "")


def stock_news(code: str, size: int = 10) -> list[dict]:
    """按股票代码取个股分时新闻，返回展示用 dict（title/url/source/time/summary）。

    只服务前端个股详情，字段映射用实测通过的 timeline 契约；time 转成可读时间，
    summary 截断到 160 字。无 key / 代码无法识别 / 取数失败一律返回空列表，
    不抛错、不污染宏观资讯链路。
    """
    ths = to_thscode(code)
    if not ths or not available():
        return []
    resp = _get(ENDPOINTS["stock_timeline"],
                {"thscode": ths, "offset": "first", "size": max(1, min(30, int(size)))})
    if resp.get("err") or resp.get("code") not in (0, "0"):
        return []
    out: list[dict] = []
    for sample in _items(resp.get("data")):
        row = to_raw_item(sample, "timeline", "同花顺个股新闻")
        if not row:
            continue
        out.append({
            "title": str(row["title"]).strip(),
            "url": str(row["url"]).strip(),
            "source": str(row.get("source") or "同花顺").strip(),
            "time": _fmt_time(row.get("time")),
            "summary": str(row.get("raw_summary") or "").strip()[:160],
        })
    return out


__all__ = ["key", "available", "_get", "news", "stock_news", "to_thscode",
           "ENDPOINTS", "RAW_MAPS", "to_raw_item", "BASE", "SECRET_FILE"]
