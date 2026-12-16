#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 S1 持有期回测 json 渲染成自包含 HTML（内嵌 echarts，暗色科技风）。

用法：python tools/backtest_s1_report.py
输出：backend/data/reports/S1阶段买入_持有期回测.html
"""
from __future__ import annotations

import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
BACKEND = os.path.join(ROOT, "backend")
J_MAIN = os.path.join(BACKEND, "data", "reports", "backtest_s1_holding.json")
J_SUB = os.path.join(BACKEND, "data", "reports", "backtest_s1_holding_sub.json")
OUT = os.path.join(BACKEND, "data", "reports", "S1阶段买入_持有期回测.html")
ECHARTS = os.path.join(ROOT, ".tmp", "baseline", "prototype", "echarts.min.js")

PERIODS = ["3个月", "6个月", "9个月", "12个月"]


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def main():
    d1 = load(J_MAIN)
    d2 = load(J_SUB)
    with open(ECHARTS, encoding="utf-8") as f:
        echarts_js = f.read()

    def series(d):
        p = d["periods"]
        return {
            "n": [p[k]["n"] for k in PERIODS],
            "avg": [p[k]["avg_ret"] for k in PERIODS],
            "median": [p[k]["median_ret"] for k in PERIODS],
            "win": [p[k]["win_rate"] for k in PERIODS],
            "excess": [p[k]["avg_excess"] for k in PERIODS],
            "ewin": [p[k]["excess_win"] for k in PERIODS],
            "pf": [p[k]["profit_factor"] or 0 for k in PERIODS],
        }

    s1, s2 = series(d1), series(d2)
    years = sorted({y for k in PERIODS for y in d1["periods"][k]["by_year"]})
    by_year_12_main = [d1["periods"]["12个月"]["by_year"].get(y, {}).get("avg_ret") for y in years]
    by_year_12_sub = [d2["periods"]["12个月"]["by_year"].get(y, {}).get("avg_ret") for y in years]
    by_year_excess = [d1["periods"]["12个月"]["by_year"].get(y, {}).get("avg_excess") for y in years]

    # 核心对比表
    def rows_of(d):
        p = d["periods"]
        out = []
        for k in PERIODS:
            s = p[k]
            out.append(f"<tr><td class='lbl'>{k}（{s['hold_days']}日）</td><td>{s['n']:,}</td>"
                       f"<td class='{'pos' if s['avg_ret']>0 else 'neg'}'>{s['avg_ret']:+.2f}%</td>"
                       f"<td class='{'pos' if s['median_ret']>0 else 'neg'}'>{s['median_ret']:+.2f}%</td>"
                       f"<td>{s['win_rate']}%</td>"
                       f"<td class='{'pos' if s['avg_excess']>0 else 'neg'}'>{s['avg_excess']:+.2f}%</td>"
                       f"<td>{s['excess_win']}%</td><td>{s['profit_factor']}</td></tr>")
        return "\n".join(out)

    payload = {
        "periods": PERIODS,
        "s1": s1, "s2": s2,
        "years": years,
        "byYear12Main": by_year_12_main,
        "byYear12Sub": by_year_12_sub,
        "byYearExcess": by_year_excess,
    }
    meta = d1["meta"]

    html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>S1阶段买入 · 持有期5年回测</title>
<style>
:root{{--bg:#0d1117;--panel:#161b22;--bd:#30363d;--tx:#e6edf3;--mut:#8b949e;
--cyan:#39c5cf;--blue:#4f9cf9;--purple:#a371f7;--amber:#e3b341;--red:#f85149;--green:#3fb950}}
*{{box-sizing:border-box;margin:0;padding:0}}
body{{background:var(--bg);color:var(--tx);font-family:-apple-system,"Microsoft YaHei",sans-serif;padding:28px;line-height:1.5}}
.wrap{{max-width:1180px;margin:0 auto}}
h1{{font-size:24px;font-weight:700;letter-spacing:.5px}}
h1 span{{color:var(--cyan)}}
.sub{{color:var(--mut);font-size:13px;margin:8px 0 22px}}
.strip{{display:grid;grid-template-columns:repeat(4,1fr);gap:14px;margin-bottom:22px}}
.kpi{{background:linear-gradient(135deg,#161b22,#1c2333);border:1px solid var(--bd);border-radius:12px;padding:18px}}
.kpi .k{{color:var(--mut);font-size:12px}}
.kpi .v{{font-size:30px;font-weight:800;margin-top:6px;color:var(--green)}}
.kpi .d{{font-size:11px;color:var(--mut);margin-top:4px}}
.panel{{background:var(--panel);border:1px solid var(--bd);border-radius:10px;padding:18px;margin-bottom:20px}}
.panel h2{{font-size:15px;margin-bottom:14px;color:var(--cyan)}}
table{{width:100%;border-collapse:collapse;font-size:13px}}
th,td{{padding:9px 8px;text-align:center;border-bottom:1px solid var(--bd)}}
th{{color:var(--mut);font-weight:500;font-size:12px}}
td.lbl{{text-align:left;font-weight:600}}
.pos{{color:var(--green)}} .neg{{color:var(--red)}}
.chart{{width:100%;height:340px}}
.grid2{{display:grid;grid-template-columns:1fr 1fr;gap:20px}}
.note{{color:var(--mut);font-size:12px;line-height:1.9}}
.note b{{color:var(--amber)}}
.tag{{display:inline-block;background:rgba(163,113,247,.15);color:var(--purple);padding:2px 9px;border-radius:6px;font-size:11px;margin-left:8px}}
</style></head><body><div class="wrap">
<h1>S1 阶段买入 <span>· 持有期收益回测</span></h1>
<div class="sub">窗口 {meta['window']} · 全A股 {meta['universe']:,} 只 · 生成于 {meta['generated_at']} · 买入={meta['buy_price']} · 基准=沪深300</div>

<div class="strip">
<div class="kpi"><div class="k">3个月平均收益</div><div class="v">{s1['avg'][0]:+.2f}%</div><div class="d">胜率 {s1['win'][0]}% · 超额 {s1['excess'][0]:+.2f}%</div></div>
<div class="kpi"><div class="k">6个月平均收益</div><div class="v">{s1['avg'][1]:+.2f}%</div><div class="d">胜率 {s1['win'][1]}% · 超额 {s1['excess'][1]:+.2f}%</div></div>
<div class="kpi"><div class="k">9个月平均收益</div><div class="v">{s1['avg'][2]:+.2f}%</div><div class="d">胜率 {s1['win'][2]}% · 超额 {s1['excess'][2]:+.2f}%</div></div>
<div class="kpi"><div class="k">12个月平均收益</div><div class="v">{s1['avg'][3]:+.2f}%</div><div class="d">胜率 {s1['win'][3]}% · 超额 {s1['excess'][3]:+.2f}%</div></div>
</div>

<div class="panel"><h2>大阶段进入S1 · 核心指标<span class="tag">主口径</span></h2>
<table><thead><tr><th style="text-align:left">持有期</th><th>样本数</th><th>平均收益</th><th>中位收益</th><th>胜率</th><th>超额收益</th><th>超额胜率</th><th>盈亏比</th></tr></thead>
<tbody>{rows_of(d1)}</tbody></table></div>

<div class="panel"><h2>纯S1细分态 · 核心指标<span class="tag">更严格筑底</span></h2>
<table><thead><tr><th style="text-align:left">持有期</th><th>样本数</th><th>平均收益</th><th>中位收益</th><th>胜率</th><th>超额收益</th><th>超额胜率</th><th>盈亏比</th></tr></thead>
<tbody>{rows_of(d2)}</tbody></table></div>

<div class="grid2">
<div class="panel"><h2>平均收益 & 超额收益（大阶段口径）</h2><div id="c1" class="chart"></div></div>
<div class="panel"><h2>胜率 & 盈亏比（大阶段口径）</h2><div id="c2" class="chart"></div></div>
</div>

<div class="panel"><h2>两种口径对比 · 平均收益</h2><div id="c3" class="chart"></div></div>

<div class="panel"><h2>逐年收益差异（12个月持有）<span class="tag">入场时点决定成败</span></h2><div id="c4" class="chart"></div></div>

<div class="panel"><h2>口径与风险说明</h2><div class="note">
<b>阶段判定：</b>完整复刻系统温斯坦阶段引擎（stage.py）——MA250 + 5周斜率 + 均线排列 + 相对强度判定树，前250+25日作预热。大阶段口径=stage由非1切换为1；纯S1口径=细分态sub为"S1"（price&lt;MA250 且 price&lt;MA120 的深度筑底）。<br>
<b>入场信号：</b>阶段切换连续 {meta['confirm_days']} 个交易日确认，以确认日收盘价买入；持有期内是否重复计入同一只股票的多次信号——本回测按<b>事件独立统计</b>（每次进入S1都单独计算持有期收益），未做持仓去重，样本量较大。<br>
<b>持有期：</b>3/6/9/12个月按 60/120/180/250 个交易日计；到期日收盘价卖出。样本要求的持有期数据必须完整，末期买入因数据不足被剔除。<br>
<b>超额收益：</b>同期沪深300涨幅为基准，超额=个股收益−基准收益；超额胜率=跑赢基准的样本占比。<br>
<b>逐年差异：</b>12个月持有收益高度依赖买入年份（如2023入场亏、2024入场大赚），这是固定持有期策略的典型特征，均值会掩盖年份间的巨大分化。<br>
<b>风险提示：</b>样本仅含当前仍上市股票（幸存者偏差），无手续费/滑点，历史回测不代表未来收益；收益含市场beta与2024年普涨贡献，超额已部分剥离但仍受风格暴露影响。<b>不构成买卖建议。</b>
</div></div>
</div>
<script>{echarts_js}</script>
<script>
const D={json.dumps(payload, ensure_ascii=False)};
const C={{green:'#3fb950',red:'#f85149',cyan:'#39c5cf',blue:'#4f9cf9',purple:'#a371f7',amber:'#e3b341'}};
function baseOpt(){{return {{backgroundColor:'transparent',textStyle:{{color:'#8b949e'}},
tooltip:{{trigger:'axis',backgroundColor:'#161b22',borderColor:'#30363d',textStyle:{{color:'#e6edf3'}}}},
legend:{{data:[],textStyle:{{color:'#8b949e'}},top:0}},
grid:{{left:'12%',right:'8%',bottom:'12%',top:'18%'}},
xAxis:{{type:'category',data:[],axisLine:{{lineStyle:{{color:'#30363d'}}}}}},
yAxis:{{type:'value',axisLine:{{lineStyle:{{color:'#30363d'}}}},splitLine:{{lineStyle:{{color:'#21262d'}}}}}}}};}}
// 图1
let o=baseOpt();o.legend.data=['平均收益%','超额收益%'];o.xAxis.data=D.periods;
o.series=[{{name:'平均收益%',type:'bar',data:D.s1.avg,itemStyle:{{color:C.green}}}},
{{name:'超额收益%',type:'line',data:D.s1.excess,itemStyle:{{color:C.amber}},yAxisIndex:0}}];
echarts.init(document.getElementById('c1')).setOption(o);
// 图2
o=baseOpt();o.legend.data=['胜率%','盈亏比'];o.xAxis.data=D.periods;
o.series=[{{name:'胜率%',type:'bar',data:D.s1.win,itemStyle:{{color:C.cyan}}}},
{{name:'盈亏比',type:'line',data:D.s1.pf,itemStyle:{{color:C.purple}}}}];
echarts.init(document.getElementById('c2')).setOption(o);
// 图3
o=baseOpt();o.legend.data=['大阶段进入S1','纯S1细分态'];o.xAxis.data=D.periods;
o.series=[{{name:'大阶段进入S1',type:'bar',data:D.s1.avg,itemStyle:{{color:C.blue}}}},
{{name:'纯S1细分态',type:'bar',data:D.s2.avg,itemStyle:{{color:C.purple}}}}];
echarts.init(document.getElementById('c3')).setOption(o);
// 图4
o=baseOpt();o.legend.data=['大阶段收益%','纯S1收益%','超额%'];o.xAxis.data=D.years;
o.series=[{{name:'大阶段收益%',type:'bar',data:D.byYear12Main,itemStyle:{{color:C.blue}}}},
{{name:'纯S1收益%',type:'bar',data:D.byYear12Sub,itemStyle:{{color:C.purple}}}},
{{name:'超额%',type:'line',data:D.byYearExcess,itemStyle:{{color:C.amber}}}}];
echarts.init(document.getElementById('c4')).setOption(o);
</script></body></html>"""

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"报告已生成：{OUT}")


if __name__ == "__main__":
    main()
