"""东财「概念/题材」数据层（与申万行业并列，互不覆盖）。

口径（2026-12-30 定）：
  · 概念主键 = 东财 BKxxxx，清单走 `fs=m:90+t:3`，成分股走 `fs=b:BKxxxx+f:!50`；
    申万二级行业是静态主营分类（一股一业），概念是市场叙事与资金标签（一股多概念），
    两者并列展示，绝不混用主键。
  · 概念按性质分三类：industry_chain（产业链/题材，默认展示）、
    style_factor（风格/指数/权重标签）、market_status（昨日连板等交易状态标签，默认折叠）。
  · 概念日 K 统一过滤未收盘的半根：只保留 date <= expected_eod_date()，
    盘中不会把当日未定稿数据写进历史。
  · 全部走 datasource.nethttp.http_json（动态代理 + 按 host/family 熔断），
    缓存落在 DATA_DIR/cache/concepts/ 与 DATA_DIR/concepts/，原子写。
  · 清单 / 成分股东财 clist 不可用（熔断、断连、返回空）时自动切 Tushare DC
    同源兜底（dc_index / dc_member + daily / moneyflow / moneyflow_ind_dc），
    保持 BKxxxx 主键与字段口径一致；概念日 K 仍走东财 push2his。

对外主要入口：
  concept_list() / concept_members(bk) / concept_kline(bk) / stock_concepts(code)
  build_index() / evidence(bk, code=None)
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timedelta

from data_paths import DATA_DIR, safe_slug

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(HERE)
if ROOT not in __import__("sys").path:
    __import__("sys").path.insert(0, ROOT)

from datasource import nethttp, sectorflow  # noqa: E402

CLIST_URL = "https://push2.eastmoney.com/api/qt/clist/get"
KLINE_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
CACHE = os.path.join(DATA_DIR, "cache", "concepts")
CONCEPT_DIR = os.path.join(DATA_DIR, "concepts")

LIST_TTL = 1800              # 概念清单 30min（6 次 clist，盘中保持当日涨幅新鲜）
MEMBER_TTL = 900             # 成分股盘中 15min
KLINE_TTL = 900
INDEX_TTL = 1800
REQ_SLEEP = 0.16             # 东财串行节流（与 sectorflow 同域，避免触发封禁）

LIST_FIELDS = "f12,f14,f3,f62,f184,f66,f72,f6,f8,f104,f105,f128,f136"
MEMBER_FIELDS = "f12,f13,f14,f2,f3,f6,f8,f10,f20,f62"

# 交易状态 / 风格因子标签：不是可讲的产业链概念，默认不作为主展示对象
_STATUS_PAT = re.compile(
    r"昨日|今日|首板|连板|涨停|跌停|打板|炸板|百日新高|新高|反转股|破净|破发|"
    r"低市盈率|低市净率|高市盈率|高送转|预盈|预增|预亏|扭亏|业绩|"
    r"融资融券|沪股通|深股通|北上|MSCI|富时|标普|GDR|AH股|REITs|"
    r"重仓|持股|机构|券商金股|做市商|期权|期货|风格|价值股|成长股|"
    r"大盘|中盘|小盘|权重|上证|深证|沪深|中证|科创50|创业板|茅指数|宁组合|"
    r"行业龙头|超级品牌|题材股|周期股|稀缺资源|次新|ST股|标准普尔"
)
_STYLE_PAT = re.compile(
    r"中字头|中特估|央企|国企|地方国资|红利|高股息|一带一路|专精特新|"
    r"HS300|央视\d+|上证\d+|深证\d+|中证\d+|沪深\d+|"
    r"^[A-Za-z]{2,}\d+_?$|.*_$|指数|成分股|样本股")


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _read(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _write(path: str, obj) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
    except Exception:
        pass


def _fresh(obj, ttl: int) -> bool:
    if not isinstance(obj, dict):
        return False
    try:
        return (time.time() - float(obj.get("_ts") or 0)) < ttl
    except Exception:
        return False


def _num(v):
    if isinstance(v, (int, float)):
        return float(v)
    try:
        s = str(v).strip()
        return float(s) if s and s != "-" else None
    except Exception:
        return None


def _yi(v):
    """元 → 亿元（保留 2 位），无值返回 None。"""
    n = _num(v)
    return round(n / 1e8, 2) if n is not None else None


def norm_code(f12, f13=None) -> str | None:
    """东财六位代码 + 市场标识 → 本系统 sh/sz/bj 前缀代码。"""
    s = str(f12 or "").strip()
    if not re.fullmatch(r"\d{6}", s):
        return None
    if s[0] == "6" or (str(f13) == "1" and s[0] != "8"):
        return "sh" + s
    if s[0] in ("4", "8") or s.startswith("920"):
        return "bj" + s
    return "sz" + s


def classify(name: str) -> str:
    n = str(name or "")
    if _STATUS_PAT.search(n):
        return "market_status"
    if _STYLE_PAT.search(n):
        return "style_factor"
    return "industry_chain"


def _get(url: str, family: str = "clist", timeout: int = 10) -> dict:
    if sectorflow.family_blocked("push2.eastmoney.com", family) or \
            sectorflow.family_blocked("push2his.eastmoney.com", family):
        return {}
    try:
        return nethttp.http_json(url, timeout=timeout, retry=1) or {}
    except Exception as e:
        nethttp.trip("push2.eastmoney.com", f"concept {family} {type(e).__name__}: {e}",
                     300, family=family)
        return {}


# ---------------------------------------------------------------- Tushare DC 同源兜底
# 东财 clist（push2.eastmoney.com）断连/熔断时的备源：dc_index / dc_member 同为东财
# 概念口径（BKxxxx.DC），字段经映射后与 clist 结构一致，上层缓存与证据包无感。
_ts_call_hook = None          # 测试可注入假上游，保持离线
_TS_DAY_QUOTES: dict[str, tuple[float, dict]] = {}
_TS_DAY_FLOWS: dict[str, tuple[float, dict]] = {}
_TS_WARNED: set[str] = set()


def _ts_call(api: str, params: dict | None = None) -> list[dict]:
    """调用 Tushare；瞬时断连重试一次，未配置凭据或持续异常时降级为空。"""
    if _ts_call_hook is not None:
        return _ts_call_hook(api, params or {})
    try:
        from datasource import tushare
        if not tushare.available():
            return []
        try:
            return tushare.call(api, params or {})
        except Exception as e:  # noqa: BLE001
            if any(k in (type(e).__name__ + str(e)) for k in ("Disconnected", "Remote end closed", "timed out")):
                time.sleep(0.4)
                return tushare.call(api, params or {})
            raise
    except Exception as e:  # noqa: BLE001
        if api not in _TS_WARNED:
            _TS_WARNED.add(api)
            print(f"[concept] [warn] tushare {api} 兜底失败：{type(e).__name__}: {e}")
        return []


def _ts_quote_day(max_back: int = 7) -> str:
    """最近一个有全市场收盘 daily 行情的交易日（盘中 dc_member 会抢先给当日无行情快照）。"""
    base = datetime.now()
    for back in range(max_back):
        d8 = (base - timedelta(days=back)).strftime("%Y%m%d")
        hit = _TS_DAY_QUOTES.get(d8)
        quotes = hit[1] if hit and time.time() - hit[0] < 900 else {}
        if not quotes:
            quotes = {str(r.get("ts_code") or "").upper(): r
                      for r in _ts_call("daily", {"trade_date": d8})}
            if quotes:
                _TS_DAY_QUOTES[d8] = (time.time(), quotes)
        if quotes:
            return d8
    return ""


def _ts_list_from_tushare() -> list[dict]:
    """东财概念清单不可用 → dc_index + moneyflow_ind_dc 同源补齐（对齐收盘交易日）。"""
    asof = _ts_quote_day()
    if not asof:
        return []
    idx_rows = _ts_call("dc_index", {"trade_date": asof})
    flow_rows = _ts_call("moneyflow_ind_dc", {"trade_date": asof})
    if not idx_rows:
        return []
    flows = {str(r.get("ts_code") or "").upper(): r for r in flow_rows}
    out = []
    for r in idx_rows:
        bk = str(r.get("ts_code") or "").upper().replace(".DC", "")
        name = str(r.get("name") or "").strip()
        if not re.fullmatch(r"BK\d{4}", bk) or not name:
            continue
        if str(r.get("idx_type") or "") != "概念板块":
            continue
        f = flows.get(bk + ".DC") or {}
        out.append({
            "bk": bk, "name": name, "kind": classify(name),
            "chg": _num(r.get("pct_change")) if r.get("pct_change") is not None else _num(f.get("pct_change")),
            "main_yi": _yi(f.get("net_amount")),
            "main_pct": _num(f.get("net_amount_rate")),
            "super_yi": _yi(f.get("buy_elg_amount")),
            "big_yi": _yi(f.get("buy_lg_amount")),
            "amount_yi": None,
            "turnover": _num(r.get("turnover_rate")),
            "up_count": int(_num(r.get("up_num")) or 0),
            "down_count": int(_num(r.get("down_num")) or 0),
            "leader": str(r.get("leading") or "").strip() or None,
            "leader_chg": _num(r.get("leading_pct")),
            "src": "tushare:dc_index",
        })
    return out


def _ts_day_quotes(asof: str) -> tuple[dict, dict]:
    """按交易日分别缓存全市场 daily / moneyflow，供全部概念复用；单边失败不连坐。"""
    quotes = {}
    hit = _TS_DAY_QUOTES.get(asof)
    if hit and time.time() - hit[0] < 900:
        quotes = hit[1]
    if not quotes:
        quotes = {str(r.get("ts_code") or "").upper(): r
                  for r in _ts_call("daily", {"trade_date": asof})}
        if quotes:
            _TS_DAY_QUOTES[asof] = (time.time(), quotes)
    flows = {}
    hit = _TS_DAY_FLOWS.get(asof)
    if hit and time.time() - hit[0] < 900:
        flows = hit[1]
    if not flows:
        flows = {str(r.get("ts_code") or "").upper(): r
                 for r in _ts_call("moneyflow", {"trade_date": asof})}
        if flows:
            _TS_DAY_FLOWS[asof] = (time.time(), flows)
    return quotes, flows


def _ts_members_from_tushare(bk: str) -> list[dict]:
    """东财成分股不可用 → dc_member + 收盘日行情/资金，映射回 clist 结构。"""
    asof = _ts_quote_day()
    if not asof:
        return []
    rows = _ts_call("dc_member", {"ts_code": bk + ".DC", "trade_date": asof})
    if not rows:
        return []
    quotes, flows = _ts_day_quotes(asof)
    out = {}
    for r in rows:
        ts_code = str(r.get("con_code") or "").upper()
        num, _, mkt = ts_code.partition(".")
        code = norm_code(num, {"SH": "1", "SZ": "0", "BJ": "0"}.get(mkt)) \
            if re.fullmatch(r"\d{6}", num) else None
        if not code:
            continue
        q, f = quotes.get(ts_code) or {}, flows.get(ts_code) or {}
        amount_k, main_w = q.get("amount"), f.get("net_mf_amount")
        out[code] = {
            "code": code,
            "name": str(r.get("name") or "").strip(),
            "price": q.get("close"),
            "chg": q.get("pct_chg"),
            "amount_yi": round(float(amount_k) / 1e5, 2) if amount_k is not None else None,
            "turnover": None,
            "vol_ratio": None,
            "mktcap_yi": None,
            "main_yi": round(float(main_w) / 1e4, 2) if main_w is not None else None,
            "src": "tushare:dc_member",
        }
    return list(out.values())


def _last_closed_date() -> str | None:
    """已收盘的最新预期交易日；盘中返回上一交易日，避免当日半根污染。"""
    try:
        from scheduler import calendar as cal
        return cal.expected_eod_date().isoformat()
    except Exception:
        return None


# ---------------------------------------------------------------- 概念清单
def _fetch_list() -> list[dict]:
    rows = {}
    for pn in range(1, 9):
        q = (f"?pn={pn}&pz=100&po=1&np=1&fltt=2&invt=2&fid=f3"
             f"&fs=m:90+t:3&fields={LIST_FIELDS}")
        data = (_get(CLIST_URL + q, family="clist").get("data") or {})
        diff = data.get("diff") or []
        for x in diff:
            bk = str(x.get("f12") or "").strip()
            if not re.fullmatch(r"BK\d{4}", bk):
                continue
            rows[bk] = {
                "bk": bk,
                "name": str(x.get("f14") or "").strip(),
                "kind": classify(x.get("f14")),
                "chg": _num(x.get("f3")),
                "main_yi": _yi(x.get("f62")),
                "main_pct": _num(x.get("f184")),
                "super_yi": _yi(x.get("f66")),
                "big_yi": _yi(x.get("f72")),
                "amount_yi": _yi(x.get("f6")),
                "turnover": _num(x.get("f8")),
                "up_count": int(_num(x.get("f104")) or 0),
                "down_count": int(_num(x.get("f105")) or 0),
                "leader": str(x.get("f128") or "").strip() or None,
                "leader_chg": _num(x.get("f136")),
                "src": "eastmoney:t:3",
            }
        if not diff or len(rows) >= int(data.get("total") or 0):
            break
        time.sleep(REQ_SLEEP)
    if len(rows) < 300:                     # 东财正常为 576 个概念，残缺即视为不可用
        ts_items = _ts_list_from_tushare()
        if len(ts_items) > len(rows):
            print(f"[concept] 东财清单不可用，已切 Tushare DC 兜底（{len(ts_items)} 个概念）")
            return ts_items
    if not rows:
        raise RuntimeError("东财概念清单(t:3)与 Tushare DC 均返回空")
    return list(rows.values())


def concept_list(refresh: bool = False) -> dict:
    p = os.path.join(CACHE, "list.json")
    old = _read(p)
    if not refresh and _fresh(old, LIST_TTL) and old.get("items"):
        return old
    try:
        items = _fetch_list()
        src = ("tushare:dc_index" if items and items[0].get("src") == "tushare:dc_index"
               else "eastmoney:t:3")
        obj = {"_ts": time.time(), "updated_at": _now(), "source": src,
               "count": len(items), "items": items}
        _write(p, obj)
        return obj
    except Exception:
        return old or {"_ts": 0, "updated_at": None, "source": "eastmoney:t:3",
                       "count": 0, "items": []}


# ---------------------------------------------------------------- 成分股
def _fetch_members(bk: str) -> list[dict]:
    rows = {}
    for pn in range(1, 9):
        q = (f"?pn={pn}&pz=100&po=1&np=1&fltt=2&invt=2&fid=f3"
             f"&fs=b:{bk}+f:!50&fields={MEMBER_FIELDS}")
        data = (_get(CLIST_URL + q, family="clist").get("data") or {})
        diff = data.get("diff") or []
        for x in diff:
            code = norm_code(x.get("f12"), x.get("f13"))
            if not code:
                continue
            rows[code] = {
                "code": code,
                "name": str(x.get("f14") or "").strip(),
                "price": _num(x.get("f2")),
                "chg": _num(x.get("f3")),
                "amount_yi": _yi(x.get("f6")),
                "turnover": _num(x.get("f8")),
                "vol_ratio": _num(x.get("f10")),
                "mktcap_yi": _yi(x.get("f20")),
                "main_yi": _yi(x.get("f62")),
            }
        if not diff or len(rows) >= int(data.get("total") or 0):
            break
        time.sleep(REQ_SLEEP)
    if not rows:
        ts_items = _ts_members_from_tushare(bk)
        if ts_items:
            return ts_items
        raise RuntimeError(f"东财概念成分股 {bk} 与 Tushare DC 均返回空")
    return list(rows.values())


def concept_members(bk: str, refresh: bool = False) -> dict:
    bk = safe_slug(bk, "概念代码").upper()
    if not re.fullmatch(r"BK\d{4}", bk):
        raise ValueError(f"概念代码格式不合法：{bk}")
    p = os.path.join(CACHE, "members", f"{bk}.json")
    old = _read(p)
    if not refresh and _fresh(old, MEMBER_TTL) and old.get("items"):
        return old
    try:
        items = _fetch_members(bk)
        src = ("tushare:dc_member" if any(x.get("src") == "tushare:dc_member" for x in items)
               else "eastmoney:clist")
        obj = {"_ts": time.time(), "updated_at": _now(), "bk": bk,
               "source": src, "count": len(items), "items": items}
        _write(p, obj)
        return obj
    except Exception:
        return old or {"_ts": 0, "updated_at": None, "bk": bk,
                       "source": "eastmoney:clist", "count": 0, "items": []}


# ---------------------------------------------------------------- 概念日 K
def _fetch_kline(bk: str, limit: int = 400) -> list[dict]:
    q = (f"?secid=90.{bk}&fields1=f1,f2,f3,f4,f5,f6"
         f"&fields2=f51,f52,f53,f54,f55,f56,f57,f58&klt=101&fqt=0"
         f"&end=20500101&lmt={max(60, min(limit, 600))}")
    d = _get(KLINE_URL + q, family="kline") or {}
    klines = ((d.get("data") or {}).get("klines") or [])
    cutoff = _last_closed_date()
    nodes = []
    for line in klines:
        p = str(line).split(",")
        if len(p) < 6:
            continue
        day = p[0]
        if cutoff and day > cutoff:       # 过滤盘中未收盘半根
            continue
        o, c, h, l, v = (_num(x) for x in p[1:6])
        if None in (o, c, h, l):
            continue
        nodes.append({"date": day, "open": o, "close": c, "high": h,
                      "low": l, "volume": v or 0.0,
                      "amount": _num(p[6]) if len(p) > 6 else None})
    nodes.sort(key=lambda x: x["date"])
    if not nodes:
        raise RuntimeError(f"概念日K {bk} 返回空")
    return nodes


def concept_kline(bk: str, limit: int = 400, refresh: bool = False) -> dict:
    bk = safe_slug(bk, "概念代码").upper()
    if not re.fullmatch(r"BK\d{4}", bk):
        raise ValueError(f"概念代码格式不合法：{bk}")
    p = os.path.join(CACHE, "kline", f"{bk}.json")
    old = _read(p)
    cutoff = _last_closed_date()
    if not refresh and _fresh(old, KLINE_TTL) and old.get("nodes"):
        # 即使缓存里曾混入当日未收盘半根（如盘中写过盘），读时也再过滤一次
        if cutoff:
            return dict(old, nodes=[x for x in old["nodes"] if x["date"] <= cutoff])
        return old
    try:
        nodes = _fetch_kline(bk, limit=limit)
        obj = {"_ts": time.time(), "updated_at": _now(), "bk": bk,
               "source": "eastmoney:90.BK", "count": len(nodes), "nodes": nodes}
        _write(p, obj)
        return obj
    except Exception:
        return old or {"_ts": 0, "updated_at": None, "bk": bk,
                       "source": "eastmoney:90.BK", "count": 0, "nodes": []}


# ---------------------------------------------------------------- 反查索引
def index_path() -> str:
    return os.path.join(CACHE, "index.json")


def load_index() -> dict:
    return _read(index_path()) or {"_ts": 0, "updated_at": None,
                                   "stock2bk": {}, "bk_info": {}}


def build_index(limit: int | None = None, refresh: bool = False) -> dict:
    """扫全部概念的成分股，生成 code → [bk,...] 反查表；支持断点续跑。

    默认全量（576 个概念 × 1~2 次 clist，串行约 2~4 分钟），只在 EOD / --force
    时运行；盘中请求只读缓存，绝不会因打开抽屉打 576 次上游。
    """
    lst = concept_list(refresh=refresh)
    items = [x for x in (lst.get("items") or []) if re.fullmatch(r"BK\d{4}", x.get("bk") or "")]
    old = load_index()
    if not refresh and _fresh(old, INDEX_TTL) and old.get("stock2bk"):
        return old
    stock2bk: dict[str, list[str]] = {}
    bk_info = {x["bk"]: {"name": x["name"], "kind": x["kind"], "chg": x.get("chg")}
               for x in items}
    done = 0
    for c in items[:limit] if limit else items:
        bk = c["bk"]
        mem = concept_members(bk, refresh=refresh)
        if not mem.get("items"):
            continue
        for row in mem["items"]:
            stock2bk.setdefault(row["code"], []).append(bk)
        done += 1
        if done % 25 == 0:
            time.sleep(REQ_SLEEP * 2)
    # 反查表按当日概念涨幅降序，便于「所属概念」优先展示最强的
    rank = {x["bk"]: x.get("chg") if x.get("chg") is not None else -999 for x in items}
    for code in stock2bk:
        stock2bk[code] = sorted(set(stock2bk[code]), key=lambda b: -rank.get(b, -999))
    obj = {"_ts": time.time(), "updated_at": _now(), "source": "eastmoney:t:3 + clist",
           "scanned": done, "total": len(items), "stock_count": len(stock2bk),
           "stock2bk": stock2bk, "bk_info": bk_info}
    if stock2bk or not old.get("stock2bk"):
        _write(index_path(), obj)
        return obj
    return old


def stock_concepts(code: str, refresh: bool = False) -> list[dict]:
    """个股所属概念概要（带当日涨幅、分类），只读本地反查表；无索引则扫缓存兜底。"""
    code = safe_slug(code, "股票代码").lower()
    idx = load_index()
    bks = (idx.get("stock2bk") or {}).get(code)
    if not bks:
        bks = []
        memdir = os.path.join(CACHE, "members")
        if os.path.isdir(memdir):
            for fn in os.listdir(memdir):
                if not fn.endswith(".json"):
                    continue
                d = _read(os.path.join(memdir, fn))
                if any(x.get("code") == code for x in (d or {}).get("items") or []):
                    bks.append(d["bk"])
    if not bks:
        return []
    by_bk = {x["bk"]: x for x in (concept_list(refresh=refresh).get("items") or [])}
    return [by_bk[b] for b in bks if b in by_bk]


# ---------------------------------------------------------------- 基准 / 证据包
def _bench_map() -> dict[str, float]:
    """大盘基准（sh000001）收盘映射，供概念与个股 RS60 计算。

    实例目录无 klines.json 时回落到随代码入仓的默认目录（只取指数基准，
    不读持仓等隐私）；确实没有基准时返回空，_stage_of 会拒绝做假 RS 判定。
    """
    from data_paths import DEFAULT_DATA_DIR
    raw = {}
    for p in (os.path.join(DATA_DIR, "raw", "klines.json"),
              os.path.join(DEFAULT_DATA_DIR, "raw", "klines.json")):
        raw = _read(p) or {}
        if raw.get("sh000001"):
            break
    v = raw.get("sh000001")
    nodes = (v.get("nodes") if isinstance(v, dict) else v) or []
    return {x["date"]: x["close"] for x in nodes if isinstance(x, dict) and x.get("date")}


def _stage_of(nodes: list[dict], bench: dict[str, float]) -> dict:
    """复用系统原生温斯坦阶段引擎给概念定阶段。"""
    if not bench:
        return {"sub": "大盘基准缺失", "stage": None, "rs60": None,
                "chg20": None, "chg60": None, "ma250_slope": None,
                "basis": "concept_kline.nodes（缺少 sh000001 基准，拒绝假 RS 判定）"}
    if len(nodes) < 260:
        return {"sub": "数据不足", "stage": None, "rs60": None,
                "chg20": None, "chg60": None, "ma250_slope": None,
                "basis": "concept_kline.nodes"}
    try:
        from engines.stage import compute_series
        s = compute_series(nodes, bench, keep=len(nodes))
        if not s:
            return {"sub": "数据不足", "stage": None, "rs60": None,
                    "chg20": None, "chg60": None, "ma250_slope": None,
                    "basis": "concept_kline.nodes"}
        last = s[-1]
        return {
            "date": last.get("date"),
            "sub": last.get("sub"),
            "stage": last.get("stage"),
            "rs60": round(last["rs60"], 2) if last.get("rs60") is not None else None,
            "chg20": round(last["chg20"], 2) if last.get("chg20") is not None else None,
            "chg60": round(last["chg60"], 2) if last.get("chg60") is not None else None,
            "ma250_slope": round(last["slope_5w"], 2) if last.get("slope_5w") is not None else None,
            "dist52": round(last["dist52"], 2) if last.get("dist52") is not None else None,
            "basis": "concept_kline.nodes + engines.stage.compute_series",
        }
    except Exception:
        return {"sub": "计算失败", "stage": None, "rs60": None,
                "chg20": None, "chg60": None, "ma250_slope": None,
                "basis": "concept_kline.nodes"}


def _temperature(c: dict, mem: dict, st: dict) -> dict:
    """叙事温度计：仅由当日可核验数字合成，给出分项与阈值，不编造情绪。"""
    chg = c.get("chg") or 0.0
    up = c.get("up_count") or 0
    down = c.get("down_count") or 0
    tot = max(1, up + down)
    up_ratio = round(up / tot * 100, 1)
    items = mem.get("items") or []
    big = sum(1 for x in items if (x.get("chg") or 0) >= 9.8)
    main = c.get("main_yi")
    parts = {
        "concept_chg_pct": chg,
        "up_ratio_pct": up_ratio,
        "near_limit_up_count": big,
        "main_net_yi": main,
        "rs60": st.get("rs60"),
        "stage": st.get("sub"),
    }
    score = 0
    score += 2 if chg >= 3 else (1 if chg >= 1 else (0 if chg > -1 else -1))
    score += 2 if up_ratio >= 75 else (1 if up_ratio >= 55 else (-1 if up_ratio < 35 else 0))
    score += 2 if big >= 3 else (1 if big >= 1 else 0)
    score += 1 if (main or 0) > 0 else (-1 if (main or 0) < 0 else 0)
    label = "高潮" if score >= 6 else ("发酵" if score >= 3 else
                                     ("引入/观察" if score >= 0 else "退潮"))
    return {"score": score, "label": label, "parts": parts,
            "basis": "concept_list(f3,f62,f104,f105) + concept_members(f3)"}


def _related_news(c: dict, mem: dict, day: str | None=None) -> list[dict]:
    """从本地已落盘资讯中按概念名 / 成分股名匹配，绝不联网补编。"""
    try:
        from news import load as news_load
        d = news_load(day) or {}
        rows = d.get("items") or d.get("news") or []
        if not rows:
            return []
        keys = [c.get("name") or ""] + [x.get("name") or "" for x in (mem.get("items") or [])[:12]]
        keys = [k for k in keys if len(k) >= 3]
        out = []
        for n in rows:
            txt = f"{n.get('title') or ''} {n.get('summary') or ''}"
            hit = [k for k in keys if k in txt]
            if hit:
                out.append({"date": n.get("date"), "title": n.get("title"),
                            "hit": hit[:3], "source": "local_news"})
            if len(out) >= 8:
                break
        return out
    except Exception:
        return []


def evidence(bk: str, code: str | None = None, day: str | None = None) -> dict:
    """给概念档案与「今天为什么涨」用的结构化证据包（字段路径即依据）。"""
    bk = safe_slug(bk, "概念代码").upper()
    lst = concept_list()
    c = next((x for x in (lst.get("items") or []) if x.get("bk") == bk), None)
    if not c:
        return {"bk": bk, "error": "概念清单中未找到该 BK 代码",
                "sources": {"concept_list": False}}
    mem = concept_members(bk)
    kl = concept_kline(bk)
    nodes = kl.get("nodes") or []
    bench = _bench_map()
    st = _stage_of(nodes, bench)
    temp = _temperature(c, mem, st)
    items = [x for x in (mem.get("items") or []) if x.get("chg") is not None]
    items.sort(key=lambda x: -x["chg"])
    top = items[:12]
    bottom = items[-5:] if len(items) > 12 else []
    near_lu = [x for x in items if x["chg"] >= 9.8]

    stock = None
    if code:
        code = safe_slug(code, "股票代码").lower()
        pos = next((i + 1 for i, x in enumerate(items) if x["code"] == code), None)
        row = next((x for x in items if x["code"] == code), None)
        if row:
            # 概念内相对强弱：个股涨幅 − 概念涨幅；再扣大盘当日涨幅
            c_chg = c.get("chg")
            b_chg = None
            if nodes and len(nodes) >= 2:
                b_chg = round((nodes[-1]["close"] / nodes[-2]["close"] - 1) * 100, 2)
            m_chg = None
            if bench and len(nodes) >= 2:
                d0, d1 = nodes[-2]["date"], nodes[-1]["date"]
                if bench.get(d0) and bench.get(d1):
                    m_chg = round((bench[d1] / bench[d0] - 1) * 100, 2)
            stock = {**row, "rank": pos, "total": len(items),
                     "rs_vs_concept": round(row["chg"] - c_chg, 2) if c_chg is not None else None,
                     "rs_vs_market": round(row["chg"] - m_chg, 2) if m_chg is not None else None,
                     "concept_chg": c_chg, "market_chg": m_chg}
        else:
            stock = {"code": code, "in_members": False, "rank": None, "total": len(items)}

    return {
        "bk": bk, "date": day or (nodes[-1]["date"] if nodes else None),
        "fetched_at": _now(),
        "concept": {k: c.get(k) for k in ("bk", "name", "kind", "chg", "main_yi",
                                          "main_pct", "super_yi", "big_yi", "amount_yi",
                                          "turnover", "up_count", "down_count",
                                          "leader", "leader_chg", "src")},
        "stage": st,
        "temperature": temp,
        "members": {"total": len(items), "up_count": sum(1 for x in items if x["chg"] > 0),
                    "down_count": sum(1 for x in items if x["chg"] < 0),
                    "near_limit_up": near_lu[:12], "leaders": top, "laggards": bottom,
                    "basis": "concept_members.items"},
        "stock": stock,
        "news": _related_news(c, mem, day),
        "sources": {
            "concept_list": bool(c), "concept_members": bool(items),
            "concept_kline": bool(nodes), "bench": bool(bench),
            "stock_index": bool(stock and stock.get("in_members", True)),
        },
    }


__all__ = ["concept_list", "concept_members", "concept_kline", "stock_concepts",
           "build_index", "load_index", "evidence", "classify", "norm_code"]
