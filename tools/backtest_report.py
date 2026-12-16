#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 backtest_pullback.json 渲染成自包含 HTML 报告（内嵌 echarts）。

用法：python tools/backtest_report.py
输出：backend/data/reports/backtest_pullback.html
"""
from __future__ import annotations

import json
import os
import argparse

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
BACKEND = os.path.join(ROOT, "backend")
REPORT_JSON = os.path.join(BACKEND, "data", "reports", "backtest_pullback_ma.json")
OUT_HTML = os.path.join(BACKEND, "data", "reports", "回踩均线买入_5年回测报告.html")
ECHARTS = os.path.join(ROOT, ".tmp", "baseline", "prototype", "echarts.min.js")

# 8 组：基准当日 + MA5/10/20 × 两套止损
GROUPS = [
    ("base_auto",   "当日追高 · 自动交易止损", "base", "auto"),
    ("base_stops",  "当日追高 · 动态止损",     "base", "stops"),
    ("ma5_auto",    "MA5回踩 · 自动交易止损",  "ma5", "auto"),
    ("ma5_stops",   "MA5回踩 · 动态止损",      "ma5", "stops"),
    ("ma10_auto",   "MA10回踩 · 自动交易止损", "ma10", "auto"),
    ("ma10_stops",  "MA10回踩 · 动态止损",     "ma10", "stops"),
    ("ma20_auto",   "MA20回踩 · 自动交易止损", "ma20", "auto"),
    ("ma20_stops",  "MA20回踩 · 动态止损",     "ma20", "stops"),
]


def get_summary(data, key, group):
    if group == "base":
        return data["baseline"].get("auto" if key.endswith("auto") else "stops", {}).get("summary", {})
    return data["grid"].get(key, {}).get("summary", {})


def main(report_json=None, out_html=None):
    report_json = report_json or REPORT_JSON
    out_html = out_html or OUT_HTML
    with open(report_json, encoding="utf-8") as f:
        data = json.load(f)
    with open(ECHARTS, encoding="utf-8") as f:
        echarts_js = f.read()

    rows = []
    for key, label, group, strategy in GROUPS:
        s = get_summary(data, key, group)
        rows.append({
            "key": key, "label": label,
            "n": s.get("n", 0), "win": s.get("win_rate", 0),
            "avg": s.get("avg_ret", 0), "median": s.get("median_ret", 0),
            "pf": s.get("profit_factor"), "hold": s.get("avg_hold_days", 0),
            "mdd": s.get("max_drawdown", 0), "sum": s.get("sum_ret", 0),
            "reasons": s.get("by_reason", {}), "by_year": s.get("by_year", {}),
        })

    labels = [r["label"] for r in rows]
    wins = [r["win"] for r in rows]
    avgs = [r["avg"] for r in rows]
    pfs = [r["pf"] or 0 for r in rows]
    mdds = [r["mdd"] for r in rows]
    holds = [r["hold"] for r in rows]
    ns = [r["n"] for r in rows]

    meta = data.get("meta", {})
    pm = meta.get("price_mode", "ma")
    pm_label = "均线价成交（理想化）" if pm == "ma" else "收盘价成交（真实可成交）"
    # 年份轴（取任一组）
    years = sorted({y for r in rows for y in r["by_year"]})

    table_rows = "\n".join(
        f"<tr class='{'base' if r['key'].startswith('base') else ''}'>"
        f"<td class='lbl'>{r['label']}</td><td>{r['n']}</td>"
        f"<td class='{'pos' if r['win']>=50 else 'neg'}'>{r['win']:.1f}%</td>"
        f"<td class='{'pos' if r['avg']>0 else 'neg'}'>{r['avg']:+.2f}%</td>"
        f"<td class='{'pos' if r['median']>0 else 'neg'}'>{r['median']:+.2f}%</td>"
        f"<td>{r['pf'] if r['pf'] else '—'}</td>"
        f"<td>{r['hold']:.0f}天</td>"
        f"<td class='neg'>{r['mdd']:.1f}%</td></tr>"
        for r in rows)

    payload = {
        "labels": labels, "wins": wins, "avgs": avgs, "pfs": pfs,
        "mdds": mdds, "holds": holds, "ns": ns, "years": years,
        "byYear": {r["key"]: r["by_year"] for r in rows},
        "reasons": {r["key"]: r["reasons"] for r in rows},
    }

    html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>A档买点回踩均线买入 · 5年回测报告</title>
<style>
:root{{--bg:#0d1117;--panel:#161b22;--bd:#30363d;--tx:#e6edf3;--mut:#8b949e;
--cyan:#39c5cf;--blue:#4f9cf9;--purple:#a371f7;--amber:#e3b341;--red:#f85149;--green:#3fb950}}
*{{box-sizing:border-box;margin:0;padding:0}}
body{{background:var(--bg);color:var(--tx);font-family:-apple-system,"Microsoft YaHei",sans-serif;padding:28px;line-height:1.5}}
.wrap{{max-width:1180px;margin:0 auto}}
h1{{font-size:24px;font-weight:700;letter-spacing:.5px}}
h1 span{{color:var(--cyan)}}
.sub{{color:var(--mut);font-size:13px;margin:8px 0 22px}}
.cards{{display:grid;grid-template-columns:repeat(4,1fr);gap:14px;margin-bottom:22px}}
.card{{background:var(--panel);border:1px solid var(--bd);border-radius:10px;padding:16px}}
.card .k{{color:var(--mut);font-size:12px}}
.card .v{{font-size:26px;font-weight:700;margin-top:6px}}
.card .d{{font-size:11px;color:var(--mut);margin-top:4px}}
.panel{{background:var(--panel);border:1px solid var(--bd);border-radius:10px;padding:18px;margin-bottom:20px}}
.panel h2{{font-size:15px;margin-bottom:14px;color:var(--cyan)}}
table{{width:100%;border-collapse:collapse;font-size:13px}}
th,td{{padding:9px 8px;text-align:center;border-bottom:1px solid var(--bd)}}
th{{color:var(--mut);font-weight:500;font-size:12px}}
td.lbl{{text-align:left;font-weight:600}}
tr.base{{background:rgba(79,156,249,.06)}}
.pos{{color:var(--green)}} .neg{{color:var(--red)}}
.chart{{width:100%;height:360px}}
.grid2{{display:grid;grid-template-columns:1fr 1fr;gap:20px}}
.note{{color:var(--mut);font-size:12px;line-height:1.8}}
.note b{{color:var(--amber)}}
</style></head><body><div class="wrap">
<h1>A档买点<span>「回踩均线买入」</span> · 5年回测报告</h1>
<div class="sub">窗口 {meta.get('window','')} · 全A股 {meta.get('universe','')} 只 · 生成于 {meta.get('generated_at','')} · 成交口径：<b style="color:var(--amber)">{pm_label}</b> · 无手续费</div>
<div class="cards" id="cards"></div>
<div class="panel"><h2>核心对比表 · 8组策略</h2>
<table><thead><tr><th style="text-align:left">策略</th><th>交易数</th><th>胜率</th><th>平均收益</th><th>中位收益</th><th>盈亏比</th><th>平均持有</th><th>最大回撤</th></tr></thead>
<tbody>{table_rows}</tbody></table></div>
<div class="panel"><h2>胜率 & 平均收益对比</h2><div id="c1" class="chart"></div></div>
<div class="grid2">
<div class="panel"><h2>盈亏比 & 最大回撤</h2><div id="c2" class="chart"></div></div>
<div class="panel"><h2>平均持有天数 & 交易数</h2><div id="c3" class="chart"></div></div>
</div>
<div class="panel"><h2>逐年平均收益（%）</h2><div id="c4" class="chart"></div></div>
<div class="panel"><h2>口径说明</h2><div class="note">
<b>买点：</b>完整复刻系统引擎——前60日新高 + 量≥1.3×MA50 + 温斯坦S2阶段 + 质量分≥80（A档），假突破标记保留。<br>
<b>入场：</b>买点后5个交易日内，收盘价首次跌破 MA5/MA10/MA20，以{pm_label}成交；窗口内未回踩则该信号放弃。对照组为买点当日收盘追高。<br>
<b>止损A（自动交易）：</b>{meta.get('stop_auto','')}。<br>
<b>止损B（动态止损）：</b>{meta.get('stop_stops','')}。<br>
<b>平台破位线：</b>原 stops.py 用「买点突破前高」作枢轴，但回踩买入价必然低于该前高、会当日误触发；故改用「买入前60日最低收盘」作为关键破位线，更贴合回踩买入场景。<br>
<b>持仓约束：</b>同一只股票同一时刻只持一笔，持有期内后续信号跳过；未触发止损的持仓按数据末端收盘强制平仓。<br>
<b>统计：</b>胜率=盈利笔数/总笔数；盈亏比=平均盈利/平均亏损绝对值。<b>「最大回撤」</b>为按买点日排序、每笔等权 1 单位累加的收益曲线回撤，仅用于组间相对比较，<b>不是真实账户资金曲线的回撤</b>；因样本交易数多，绝对值会很大，勿作绝对风控指标。无手续费、无滑点，理想化。<br>
<b>风险提示：</b>历史回测不代表未来收益，样本受幸存者偏差（仅当前上市股票）与参数拟合影响，不构成买卖建议。
</div></div>
</div>
<script>{echarts_js}</script>
<script>
const D={json.dumps(payload, ensure_ascii=False)};
const C={{bg:'transparent',tx:'#e6edf3',mut:'#8b949e',bd:'#30363d',cyan:'#39c5cf',blue:'#4f9cf9',purple:'#a371f7',amber:'#e3b341',red:'#f85149',green:'#3fb950'}};
// 顶部卡片：MA5/10/20 回踩 vs 当日追高（自动交易止损）平均收益
const idx={{base:0,ma5:2,ma10:4,ma20:6}};
const cards=[
 {{k:'当日追高 · 平均收益',v:D.avgs[idx.base].toFixed(2)+'%',d:'自动交易止损 · 胜率 '+D.wins[idx.base].toFixed(1)+'%'}},
 {{k:'MA5回踩 · 平均收益',v:D.avgs[idx.ma5].toFixed(2)+'%',d:'胜率 '+D.wins[idx.ma5].toFixed(1)+'% · '+D.ns[idx.ma5]+'笔'}},
 {{k:'MA10回踩 · 平均收益',v:D.avgs[idx.ma10].toFixed(2)+'%',d:'胜率 '+D.wins[idx.ma10].toFixed(1)+'% · '+D.ns[idx.ma10]+'笔'}},
 {{k:'MA20回踩 · 平均收益',v:D.avgs[idx.ma20].toFixed(2)+'%',d:'胜率 '+D.wins[idx.ma20].toFixed(1)+'% · '+D.ns[idx.ma20]+'笔'}},
];
document.getElementById('cards').innerHTML=cards.map(c=>`<div class="card"><div class="k">${{c.k}}</div><div class="v" style="color:${{parseFloat(c.v)>=0?C.green:C.red}}">${{c.v}}</div><div class="d">${{c.d}}</div></div>`).join('');
function baseOpt(){{return {{backgroundColor:C.bg,textStyle:{{color:C.tx}},tooltip:{{trigger:'axis',backgroundColor:'#1c2128',borderColor:C.bd,textStyle:{{color:C.tx}}}},legend:{{textStyle:{{color:C.mut}},top:0}},grid:{{left:50,right:24,top:40,bottom:70}},xAxis:{{axisLabel:{{color:C.mut,rotate:24,fontSize:10}},axisLine:{{lineStyle:{{color:C.bd}}}}}},yAxis:{{axisLabel:{{color:C.mut}},splitLine:{{lineStyle:{{color:C.bd,type:'dashed'}}}}}}}};}}
// 图1：胜率 + 平均收益（双轴柱）
let o=baseOpt();o.legend.data=['胜率%','平均收益%'];o.xAxis.type='category';o.xAxis.data=D.labels;
o.yAxis=[{{type:'value',name:'胜率%'}},{{type:'value',name:'平均收益%'}}];
o.series=[{{name:'胜率%',type:'bar',data:D.wins,itemStyle:{{color:C.blue}}}},
{{name:'平均收益%',type:'bar',yAxisIndex:1,data:D.avgs,itemStyle:{{color:function(p){{return p.value>=0?C.green:C.red}}}}}}];
echarts.init(document.getElementById('c1')).setOption(o);
// 图2：盈亏比 + 最大回撤
o=baseOpt();o.legend.data=['盈亏比','最大回撤%(绝对值)'];o.xAxis.type='category';o.xAxis.data=D.labels;
o.series=[{{name:'盈亏比',type:'bar',data:D.pfs,itemStyle:{{color:C.purple}}}},
{{name:'最大回撤%',type:'bar',data:D.mdds.map(Math.abs),itemStyle:{{color:C.red}}}}];
echarts.init(document.getElementById('c2')).setOption(o);
// 图3：持有天数 + 交易数
o=baseOpt();o.legend.data=['平均持有天','交易数'];o.xAxis.type='category';o.xAxis.data=D.labels;
o.series=[{{name:'平均持有天',type:'bar',data:D.holds,itemStyle:{{color:C.amber}}}},
{{name:'交易数',type:'line',data:D.ns,itemStyle:{{color:C.cyan}},yAxisIndex:0}}];
echarts.init(document.getElementById('c3')).setOption(o);
// 图4：逐年平均收益（4条线：当日/MA5/MA10/MA20，自动交易止损）
o=baseOpt();o.legend.data=['当日追高','MA5回踩','MA10回踩','MA20回踩'];o.xAxis.type='category';o.xAxis.data=D.years;
const lineKeys=['base_auto','ma5_auto','ma10_auto','ma20_auto'];
const lcols=[C.blue,C.cyan,C.purple,C.amber];
o.series=lineKeys.map((k,i)=>{{let by=D.byYear[k]||{{}};return {{name:o.legend.data[i],type:'line',data:D.years.map(y=>by[y]?by[y].avg_ret:null),connectNulls:true,smooth:true,itemStyle:{{color:lcols[i]}},lineStyle:{{width:2}}}};}});
echarts.init(document.getElementById('c4')).setOption(o);
</script></body></html>"""

    os.makedirs(os.path.dirname(out_html), exist_ok=True)
    with open(out_html, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"报告已生成：{out_html}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", default=None, help="输入回测 json")
    ap.add_argument("--out", default=None, help="输出 html")
    a = ap.parse_args()
    main(a.input, a.out)
