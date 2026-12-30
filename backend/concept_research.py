"""概念档案与「今天为什么涨」：LLM 叙述 + 强制证据绑定 + 规则化降级。

核心约束（2026-12-30 对齐口径）：
  · 允许 LLM 生成「概念来源与发展 / 今日上涨原因 / 未来与兑现条件 / 风险与证伪清单」，
    但每一段必须挂可核验的证据字段（`basis`），且字段必须真实存在于证据包；
  · 校验不通过或模型不可用时，自动降级为纯规则数据摘要，绝不让无凭据的叙述落盘；
  · 与个股研究档案一致：按交易日缓存 + 结构哈希，不因盘中波动反复重写。

证据包来自 datasource.concept.evidence()；模型通道复用 ai.config() / ai._http_stream()，
不新增任何密钥读取逻辑。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime

from data_paths import DATA_DIR, safe_slug

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in __import__("sys").path:
    __import__("sys").path.insert(0, HERE)

from datasource import concept  # noqa: E402

OUT_DIR = os.path.join(DATA_DIR, "concepts", "research")
DISCLAIMER = "以上仅为公开信息分析，不构成投资建议。"

SYSTEM = """你是 A 股概念/题材研究助手。只基于【证据包】写概念档案与当日上涨原因。

【输出格式】严格输出一个 JSON 对象，不要 markdown、不要解释文字：
{"origin":{"text":"","basis":[]},"today":{"text":"","basis":[],"confidence":"high|medium|low"},"future":{"text":"","basis":[],"invalidation":""},"risks":{"text":"","basis":[]}}

【硬性规则】
1. basis 只能填【证据包】里真实存在的字段路径，例如 "concept.name"、"concept.chg"、
   "concept.main_yi"、"stage.sub"、"temperature.parts.up_ratio_pct"、
   "members.near_limit_up[0].name"、"news[0].title"、"stock.rs_vs_concept"。
   不确定就留空数组，绝不编字段路径。
2. text 中每句当天事实后必须标 [依据:字段路径]，所用路径必须在 basis 中出现；
   行业常识、通用产业链逻辑标 [知识]，不得冒充当天事实。
3. 证据包没有的当天数字、公告、新闻、政策一律不写；确实缺就写「当日数据未取到」，
   再用 [知识] 讲一般判断方法。禁止编造具体涨幅、订单、研报观点。
4. today（今天为什么涨）只写可核验事实的归纳，按证据强弱给 confidence：
   有资金+广度+消息三类证据才 high，两类 medium，一类 low，无证据留空 basis。
5. future 的 invalidation 必须写「如果观测到 X 则说明逻辑证伪」的可核验条件；
   没有数值锚点时写「需人工确认」，禁止编数字。
6. 不给买卖建议：不出现「建议买入/卖出/加仓/减仓/目标价/该买该卖」。
   中文、大白话、句子短。"""

SECTION_KEYS = ("origin", "today", "future", "risks")
DISCLAIMER_RE = re.compile(r"不构成(?:买卖|投资)?(?:建议|意见)")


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


def _resolve(ev: dict, path: str):
    """按点分路径取证据包里的真实值，允许一层 [n] 下标。"""
    cur = ev
    for part in str(path or "").split("."):
        m = re.fullmatch(r"([A-Za-z0-9_]+)(?:\[(\d+)\])?", part)
        if not m:
            return None
        key, idx = m.group(1), m.group(2)
        if not isinstance(cur, dict) or key not in cur:
            return None
        cur = cur[key]
        if idx is not None:
            if not isinstance(cur, list) or int(idx) >= len(cur):
                return None
            cur = cur[int(idx)]
    return cur


def _valid_basis(ev: dict, basis) -> tuple[list[str], list[str]]:
    ok, bad = [], []
    for p in (basis or []):
        if not isinstance(p, str):
            continue
        v = _resolve(ev, p.strip())
        if v is None or v == "" or v == [] or v == {}:
            bad.append(p.strip())
        elif p.strip() not in ok:
            ok.append(p.strip())
    return ok, bad


def _ev_hash(ev: dict) -> str:
    """结构性事实指纹：只由「当日 + 结构性事实」决定，分钟级行情抖动不触发重写。

    与 research._stable_hash 同口径：同一交易日只需生成一次档案；
    盘尾想更新可点抽屉的「↻ 重新生成」显式刷新。
    """
    c = ev.get("concept") or {}
    st = ev.get("stage") or {}
    payload = {
        "date": ev.get("date"),
        "bk": c.get("bk"), "name": c.get("name"), "kind": c.get("kind"),
        "stage_sub": st.get("sub"),
        "leaders": [x.get("code") for x in (ev.get("members", {}).get("leaders") or [])[:6]],
        "news": [x.get("title") for x in (ev.get("news") or [])[:6]],
        "stock_code": (ev.get("stock") or {}).get("code"),
    }
    return hashlib.md5(json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                  default=str).encode("utf-8")).hexdigest()[:16]


def _n(v, suffix="", digits=2):
    try:
        return f"{float(v):.{digits}f}{suffix}"
    except Exception:
        return "未取到"


def rule_report(ev: dict) -> dict:
    """纯规则版四段：只用证据包里的真实数字，模型不可用也不编故事。"""
    c = ev.get("concept") or {}
    st = ev.get("stage") or {}
    tp = ev.get("temperature") or {}
    mem = ev.get("members") or {}
    parts = tp.get("parts") or {}
    near = mem.get("near_limit_up") or []
    leaders = mem.get("leaders") or []
    news = ev.get("news") or []
    name = c.get("name") or ev.get("bk")

    origin_txt = (f"{name}（{c.get('bk')}）按东财概念口径归入「{c.get('kind')}」类，"
                  f"成分股 {mem.get('total', '未取到')} 只 [依据:concept.bk] "
                  f"[依据:concept.kind] [依据:members.total]。"
                  "概念来源、发展与产业链沿革的模型叙述未生成（当前为数据摘要版）。")
    origin_basis = [p for p in ("concept.bk", "concept.kind", "members.total") if _resolve(ev, p) is not None]

    today_bits = [f"概念当日涨跌 {_n(c.get('chg'), '%')} [依据:concept.chg]",
                  f"主力净额 {_n(c.get('main_yi'), '亿')} [依据:concept.main_yi]",
                  f"上涨 {c.get('up_count', '—')} / 下跌 {c.get('down_count', '—')} [依据:concept.up_count]"]
    if near:
        today_bits.append("接近涨停：" + "、".join(x.get("name") or x.get("code")
                                              for x in near[:4]) + " [依据:members.near_limit_up]")
    if news:
        today_bits.append("相关资讯：" + news[0].get("title", "") + " [依据:news[0].title]")
    today_basis = [p for p in ("concept.chg", "concept.main_yi", "concept.up_count",
                               "concept.down_count", "members.near_limit_up", "news[0].title")
                   if _resolve(ev, p) is not None]
    conf = "high" if sum(bool(_resolve(ev, p)) for p in
                         ("concept.main_yi", "members.near_limit_up", "news[0].title")) >= 2 else (
        "medium" if len(today_basis) >= 3 else "low")

    future_txt = (f"概念阶段 {st.get('sub') or '未取到'}、60 日相对大盘 RS60 {_n(st.get('rs60'))} "
                  f"[依据:stage.sub] [依据:stage.rs60]；温度计 {tp.get('label') or '未取到'}"
                  f"（评分 {parts.get('score', '—')}）[依据:temperature.label]。"
                  "未来展望与兑现条件的模型叙述未生成（当前为数据摘要版）。")
    future_basis = [p for p in ("stage.sub", "stage.rs60", "temperature.label",
                                "temperature.parts.score") if _resolve(ev, p) is not None]

    risks_txt = (f"上涨家数占比 {_n(parts.get('up_ratio_pct'), '%', 1)} "
                 f"[依据:temperature.parts.up_ratio_pct]，"
                 f"主力净占比 {_n(c.get('main_pct'), '%')} [依据:concept.main_pct]，"
                 f"龙头 {c.get('leader') or '未取到'} [依据:concept.leader]。"
                 "风险项与证伪清单的模型叙述未生成（当前为数据摘要版）。")
    risks_basis = [p for p in ("temperature.parts.up_ratio_pct", "concept.main_pct",
                               "concept.leader") if _resolve(ev, p) is not None]

    return {
        "origin": {"text": origin_txt, "basis": origin_basis},
        "today": {"text": "；".join(today_bits) + "。", "basis": today_basis, "confidence": conf},
        "future": {"text": future_txt, "basis": future_basis, "invalidation": "需人工确认"},
        "risks": {"text": risks_txt, "basis": risks_basis},
    }


def _sanitize(ev: dict, raw: dict) -> tuple[dict, list[str]]:
    """逐段校验 basis 与 [依据:...] 标注；无有效凭据则退回规则段。"""
    rule = rule_report(ev)
    out, bad_all = {}, []
    for key in SECTION_KEYS:
        sec = raw.get(key) if isinstance(raw, dict) else None
        if not isinstance(sec, dict) or not str(sec.get("text") or "").strip():
            out[key] = rule[key]
            continue
        text = str(sec["text"]).strip()
        ok, bad = _valid_basis(ev, sec.get("basis"))
        # 文本内 [依据:path] 也必须能在证据包里解析出来
        cites = re.findall(r"\[依据:([^\]]+)\]", text)
        bad_cites = []
        for cite in cites:
            p = cite.strip()
            if not _resolve(ev, p):
                bad_cites.append(p)
                text = text.replace(f"[依据:{cite}]", "")
        bad.extend(bad_cites)
        bad_all.extend(bad)
        # 该段必须有至少一条真实依据，否则拒绝采用 LLM 文本
        if not ok or not _valid_basis(ev, cites)[0]:
            out[key] = rule[key]
            out[key]["_fallback"] = "依据校验未通过，已降级为规则摘要"
            continue
        if not DISCLAIMER_RE.search(text):
            text = text.rstrip() + "\n" + DISCLAIMER
        out[key] = {**sec, "text": text, "basis": ok}
        if key == "today":
            out[key]["confidence"] = sec.get("confidence") if sec.get("confidence") in (
                "high", "medium", "low") else "low"
        if key == "future" and not str(sec.get("invalidation") or "").strip():
            out[key]["invalidation"] = "需人工确认"
    return out, sorted(set(bad_all))


def _call_llm(ev: dict, code: str | None) -> dict | None:
    try:
        import ai
        cfg = ai.config()
        if not cfg:
            return None
        block = {
            "bk": ev["bk"], "date": ev.get("date"),
            "concept": ev.get("concept"), "stage": ev.get("stage"),
            "temperature": ev.get("temperature"), "members": ev.get("members"),
            "stock": ev.get("stock"), "news": ev.get("news"),
        }
        if code:
            block["focus_code"] = code
        msgs = [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content":
                "【证据包】\n" + json.dumps(block, ensure_ascii=False, separators=(",", ":"))
                + "\n\n请输出概念档案四段 JSON，basis 只允许使用上面的真实字段路径。"},
        ]
        text = "".join(ai._http_stream(cfg, msgs)).strip()
        if not text:
            return None
        m = re.search(r"\{[\s\S]*\}", text)
        return json.loads(m.group(0)) if m else None
    except Exception:
        return None


def report_path(bk: str, day: str) -> str:
    return os.path.join(OUT_DIR, f"{bk}_{day}.json")


def generate(bk: str, code: str | None = None, refresh: bool = False) -> dict:
    """返回概念档案（含证据包）；强制证据绑定，无凭据不落盘叙述。"""
    bk = safe_slug(bk, "概念代码").upper()
    ev = concept.evidence(bk, code=code)
    if ev.get("error"):
        return {"bk": bk, "error": ev["error"], "mode": "error",
                "sections": {}, "evidence": ev}
    day = ev.get("date") or datetime.now().strftime("%Y-%m-%d")
    eh = _ev_hash(ev)
    p = report_path(bk, day)
    old = _read(p)
    if not refresh and old and old.get("ev_hash") == eh:
        # 按需补上本次请求的目标股上下文（同一概念档案本身不因焦点股重写）
        return {**old, "evidence": ev}
    if ev.get("concept", {}).get("kind") == "market_status":
        return {"bk": bk, "date": day, "ev_hash": eh, "mode": "rule",
                "reason": "交易状态标签类概念不生成叙述档案",
                "sections": rule_report(ev), "evidence": ev,
                "sources": ev.get("sources"), "generated_at": _now()}

    raw = _call_llm(ev, code)
    if raw:
        sections, bad = _sanitize(ev, raw)
        # 四段全部被拒（模型完全没挂凭据）→ 整体降级
        if all(s.get("_fallback") for s in sections.values()):
            sections = rule_report(ev)
            mode, reason = "rule", "模型输出缺少可核验依据，已降级"
        else:
            mode, reason = "llm", ("部分无效依据已剔除：" + ",".join(bad[:6])) if bad else None
    else:
        sections, mode, reason = rule_report(ev), "rule", "模型通道不可用，数据摘要版"

    obj = {"bk": bk, "name": ev["concept"].get("name"), "date": day,
           "ev_hash": eh, "mode": mode, "reason": reason,
           "generated_at": _now(), "sections": sections,
           "sources": ev.get("sources"), "invalid_basis": None}
    _write(p, obj)
    return {**obj, "evidence": ev}


__all__ = ["generate", "rule_report", "_sanitize",
           "_valid_basis", "_resolve", "_ev_hash", "report_path", "DISCLAIMER"]
