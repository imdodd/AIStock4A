"""买点评测 · 输入组装与报告渲染

从采集器产出的 raw 数据组装 framework.py / risk_analysis.py 的输入，
并按用户确认的最终模板输出 markdown 报告。

本模块只做纯数据变换，不联网、不落盘。原来放在 tools/run_framework_report.py
里的 build_input / render_report 移到这里，供每日自动评测任务直接复用，
避免生产任务依赖 tools 下的实验脚本。
"""
from __future__ import annotations

import json
from typing import Any, Dict


def _to_float(v, default=None):
    try:
        return float(v) if v not in (None, "", "-") else default
    except (TypeError, ValueError):
        return default


def build_input(code: str, raw: Dict[str, dict]) -> Dict[str, Any]:
    """把按数据源分组的 raw 数据组装成评测输入。

    raw 结构：{"quote": {code: {...}}, "shareholder": {code: {...}}, ...}
    """
    quote = raw["quote"].get(code, {})
    sh = raw["shareholder"].get(code, {})
    chip = raw["chip"].get(code, {})
    fin_rows = raw["finance"].get(code, [])
    fin = fin_rows[0] if fin_rows else {}
    vwap = raw["vwap"].get(code, {})
    anomaly_list = raw["anomaly"].get(code, [])
    anomaly = anomaly_list[0] if anomaly_list else {}

    # 财务派生字段
    rev_yoy = _to_float(fin.get("TORGrowRate"))
    profit_yoy = _to_float(fin.get("NPParentCompanyYOY"))
    net_margin = _to_float(fin.get("NetProfitRatio"))
    profit_ttm = _to_float(fin.get("NPParentCompanyOwnersTTM"))
    # 公允价值收益占比：用 (净利-扣非净利)/净利 近似（无直接字段时）
    np = _to_float(fin.get("NPParentCompanyOwners"))
    deduct = _to_float(fin.get("NPDeductNonRecurringPL"))
    fv_ratio = None
    if np and np > 0 and deduct is not None:
        fv_ratio = max(0.0, (np - deduct) / np)

    # 龙虎榜席位解析
    lhb_rows = raw["lhb"].get(code, [])
    has_hotmoney, has_institution, hotmoney_names = False, False, []
    if lhb_rows:
        detail_str = lhb_rows[0].get("LhbTradingDetails") or "[]"
        try:
            seats = json.loads(detail_str)
        except (ValueError, TypeError):
            seats = []
        for s in seats:
            name = str(s.get("Name") or "")
            tag = str(s.get("HotMoneyTags") or "")
            if "机构专用" in name:
                has_institution = True
            if tag:
                has_hotmoney = True
                if tag not in hotmoney_names:
                    hotmoney_names.append(tag)

    # 公告自降温标记
    notice_flags = []
    for n in raw["notice"].get(code, []):
        notice_flags.append(str(n.get("title") or ""))

    # 新闻标题
    news_titles = [str(n.get("title") or "") for n in raw["news"].get(code, [])]

    return {
        "code": code,
        "name": quote.get("name", code),
        "quote": {
            "price": _to_float(quote.get("price")),
            "circulating_market_cap": _to_float(quote.get("circulating_market_cap")),
            "pe_ratio": _to_float(quote.get("pe_ratio")),
            "turnover_rate": _to_float(quote.get("turnover_rate")),
            "chg_5d": _to_float(quote.get("chg_5d")),
            "chg_20d": _to_float(quote.get("chg_20d")),
            "chg_60d": _to_float(quote.get("chg_60d")),
            "chg_ytd": _to_float(quote.get("chg_ytd")),
            "high_52week": _to_float(quote.get("high_52week")),
        },
        "shareholder": {"top10": sh.get("top10Shareholders") or [],
                        "controller_names": sh.get("controller_names") or []},
        "finance": {"revenue_yoy": rev_yoy, "profit_yoy": profit_yoy,
                    "net_margin": net_margin, "fv_ratio": fv_ratio,
                    "profit_ttm": profit_ttm},
        "chip": chip,
        "chip_structure": {"structure": vwap.get("structure"),
                           "vwap_ratio": vwap.get("vwap_ratio"),
                           "phase1_vwap": vwap.get("phase1_vwap"),
                           "phase2_vwap": vwap.get("phase2_vwap")},
        "anomaly": {"tag_name": anomaly.get("tag"), "keyword_list": anomaly.get("kw") or [],
                    "analysis_content": anomaly.get("content") or ""},
        "news_titles": news_titles,
        "notice_flags": notice_flags,
        "_lhb": {"has_hotmoney": has_hotmoney, "has_institution": has_institution,
                 "hotmoney_names": hotmoney_names},
    }


def render_report(code: str, data: Dict[str, Any], fr: dict, risk: dict) -> str:
    """用户确认的最终模板：结论层 + 评测过程层四块。"""
    c = fr["conclusion"]
    t = fr["trace"]
    name = data["name"]
    framework_cn = {"institution": "机构定价", "manipulator": "控盘/题材",
                    "hybrid": "混合"}.get(c["base_framework"], c["base_framework"])
    regime_cn = "情绪接管" if c["current_regime"] == "sentiment" else "常态"
    risk_cn = {"high": "高", "mid": "中", "low": "低"}.get(risk["risk_level"], risk["risk_level"])

    lines = [f"# {name}（{code}）框架评测", "", "## 一、结论层", "",
             "| 项目 | 结果 |", "|---|---|",
             f"| **定价框架** | `{c['base_framework']}`（{framework_cn}）｜综合得分 **{c['score']:.3f}** |",
             f"| **当前状态** | `{c['current_regime']}`（{regime_cn}） |",
             f"| **上涨理由** | {c['hype_reason']}｜题材：{'/'.join(c['hype_tags'][:3])} |",
             f"| **风险等级** | `{risk['risk_level']}`（{risk_cn}）｜风险分 **{risk['risk_score']}/100** |",
             "", "## 二、评测过程层", "", "**① 股东分类明细**", "",
             "| 股东 | 持股% | 命中关键词 | 理由 |", "|---|---|---|---|"]
    for h in t["shareholder_detail"]:
        reason = {"institutional": "机构", "industry": "产业资本", "private": "私募",
                  "controller": "实控人/平台", "individual": "自然人",
                  "excluded": "排除出定价力量"}.get(h["kind"], h["kind"])
        lines.append(f"| {h['name']} | {h['pct']} | {h['keyword']} | {reason} |")

    lines += ["", "**② 评估维度**", "", "| 维度 | 数值 |", "|---|---|"]
    metrics = t.get("shareholder_metrics") or {}
    inst = metrics.get("inst_ratio")
    ctrl = metrics.get("controller_ratio")
    pub = metrics.get("public_count", 0)
    sh_cell = (f"机构占比{inst:.0%}、控盘方{ctrl:.0%}、公募{pub}家"
               if inst is not None and ctrl is not None else "无股东数据")
    lines.append(f"| 股东名册 | {sh_cell} |")
    q = data["quote"]
    lines.append(f"| 市值 | {q['circulating_market_cap']:.0f}亿 |" if q["circulating_market_cap"] else "| 市值 | — |")
    lines.append(f"| 估值 | PE {q['pe_ratio']}{'（估值锚失效）' if t.get('valuation_anchor_invalid') else ''} |"
                 if q["pe_ratio"] is not None else "| 估值 | — |")
    cs = data["chip_structure"]
    chipdata = data["chip"]
    lines.append(f"| 筹码结构 | 获利{chipdata.get('chipProfitRate')}%、集中度{chipdata.get('chipConcentration90')}、VWAP {cs.get('structure')}({cs.get('vwap_ratio')}) |")

    he = t["hype_evidence"]
    lines += ["", "**③ 上涨理由**", ""]
    if he.get("tag"):
        lines.append(f"同花顺异动解读：`tag={he['tag']}`，关键词 {'/'.join(he['keywords'][:5])}")
    else:
        lines.append("同花顺异动解读：无（当日无涨停异动解读）")
    if he.get("content"):
        content = he["content"].replace("\n", " ")
        lines.append(f"解读要点：{content[:350]}")
    lines.append(f"成色判定：**{c['hype_reason']}**")

    lines += ["", "**④ 风险提示**", "", "| 信号 | 当前值 | 告警阈值 |", "|---|---|---|"]
    for f in risk["flags"]:
        lines.append(f"| {f['信号']} | {f['当前值']} | {f['告警阈值']} |")
    lines += ["", "以上为数据分析，不构成买卖建议。", ""]
    return "\n".join(lines)
