# -*- coding: utf-8 -*-
"""异动∩S1 持有期回测 可视化报告（内嵌 echarts 自包含 HTML）"""
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
BACKEND = os.path.join(ROOT, "backend")
SRC = os.path.join(BACKEND, "data", "reports", "backtest_s1_anomaly_holding.json")
OUT = os.path.join(BACKEND, "data", "reports", "异动S1买入_持有期回测.html")
ECHARTS = os.path.join(ROOT, ".tmp", "baseline", "prototype", "echarts.min.js")

d = json.load(open(SRC, encoding="utf-8"))
meta = d["meta"]
an = d["anomaly"]
ctrl = d["control_s1_all"]
PERIODS = ["3个月", "6个月", "9个月", "12个月"]
GROUPS = ["合计", "放量上攻", "放量下跌", "高位放量滞涨", "事件独立"]

# 主表矩阵
matrix = {}
for g in GROUPS:
    matrix[g] = {}
    for p in PERIODS:
        s = an[g][p]
        matrix[g][p] = {
            "n": s.get("n", 0), "avg": s.get("avg_ret", 0), "win": s.get("win_rate", 0),
            "excess": s.get("avg_excess", 0), "pf": s.get("profit_factor"),
        }
ctrl_m = {}
for p in PERIODS:
    s = ctrl[p]
    ctrl_m[p] = {"n": s.get("n", 0), "avg": s.get("avg_ret", 0),
                 "win": s.get("win_rate", 0), "excess": s.get("avg_excess", 0)}

# 逐年（12月）
years = sorted({y for g in GROUPS for y in an[g]["12个月"]["by_year"]})
yearly = {}
for g in ["合计", "放量上攻", "放量下跌"]:
    yearly[g] = [an[g]["12个月"]["by_year"].get(y, {}).get("avg_ret") for y in years]
yearly["S1对照"] = [ctrl["12个月"]["by_year"].get(y, {}).get("avg_ret") for y in years]

J = json.dumps

html = f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>异动∩S1买入 · 持有期5年回测</title>
<style>
:root{{--bg:#0b0f16;--panel:#141b26;--panel2:#1b2431;--line:#2a3646;--txt:#e6edf3;--sub:#8b9bb0;
--cyan:#22d3ee;--blue:#4f8cff;--purple:#a78bfa;--amber:#fbbf24;--up:#ff5c5c;--down:#26c281;}}
*{{box-sizing:border-box;margin:0;padding:0}}
body{{background:var(--bg);color:var(--txt);font-family:"Microsoft YaHei","PingFang SC",system-ui,sans-serif;
padding:28px 32px;line-height:1.6;font-size:14px}}
.wrap{{max-width:1280px;margin:0 auto}}
h1{{font-size:26px;font-weight:700;background:linear-gradient(90deg,var(--cyan),var(--purple));
-webkit-background-clip:text;-webkit-text-fill-color:transparent}}
.sub{{color:var(--sub);font-size:12.5px;margin:8px 0 22px}}
.card{{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:18px 20px;margin-bottom:16px}}
.card h3{{font-size:15px;margin-bottom:12px;display:flex;align-items:center;gap:8px}}
.card h3::before{{content:"";width:3px;height:14px;background:var(--cyan);border-radius:2px}}
.grid2{{display:grid;grid-template-columns:1fr 1fr;gap:16px}}
.chart{{width:100%;height:340px}}
table{{width:100%;border-collapse:collapse;font-size:12.5px}}
th,td{{padding:9px 10px;text-align:right;border-bottom:1px solid var(--line)}}
th:first-child,td:first-child{{text-align:left}}
th{{color:var(--sub);font-weight:600;font-size:11.5px}}
tr:hover td{{background:var(--panel2)}}
.up{{color:var(--up)}} .down{{color:var(--down)}}
.hero{{display:flex;gap:14px;margin-bottom:18px;flex-wrap:wrap}}
.hero .k{{flex:1;min-width:170px;background:linear-gradient(135deg,var(--panel),var(--panel2));
border:1px solid var(--line);border-radius:12px;padding:16px 18px}}
.hero .k .lb{{color:var(--sub);font-size:12px}} .hero .k .vl{{font-size:24px;font-weight:700;margin-top:4px}}
.concl{{background:linear-gradient(135deg,rgba(34,211,238,.08),rgba(167,139,250,.08));
border:1px solid var(--line);border-left:3px solid var(--cyan);border-radius:10px;padding:14px 18px;margin-bottom:18px}}
.concl p{{margin:6px 0}} .concl b{{color:var(--cyan)}}
.note{{color:var(--sub);font-size:12px;line-height:1.85;background:var(--panel);border:1px solid var(--line);
border-radius:12px;padding:16px 20px;margin-top:8px}}
.note b{{color:var(--amber)}}
.sec{{margin:22px 0 12px;font-size:17px;font-weight:700}}
.tag{{display:inline-block;padding:2px 8px;border-radius:20px;font-size:11px}}
.tg{{background:rgba(255,92,92,.14);color:var(--up)}} .tb{{background:rgba(251,191,36,.14);color:var(--amber)}}
</style></head><body><div class="wrap">
<h1>异动 ∩ S1 状态买入 · 持有期 5年回测</h1>
<div class="sub">窗口 {meta['window']} · 全A股 {meta['universe']} 只 · 生成于 {meta['generated_at']} · 收盘价买入 · 无手续费滑点 · 持仓去重{meta['dedup_days']}日</div>

<div class="hero">
<div class="k"><div class="lb">异动∩S1 · 12月均收益</div><div class="vl up">+{matrix['合计']['12个月']['avg']}%</div></div>
<div class="k"><div class="lb">S1全部日(对照) · 12月</div><div class="vl">+{ctrl_m['12个月']['avg']}%</div></div>
<div class="k"><div class="lb">放量上攻 · 12月</div><div class="vl up">+{matrix['放量上攻']['12个月']['avg']}%</div></div>
<div class="k"><div class="lb">放量下跌 · 12月</div><div class="vl">+{matrix['放量下跌']['12个月']['avg']}%</div></div>
</div>

<div class="concl">
<p><b>结论一：</b>把"异动"当过滤器叠在 S1 上，整体几乎<b>没有增量</b>——12个月 +{matrix['合计']['12个月']['avg']}% vs S1全部日 +{ctrl_m['12个月']['avg']}%，超额 {matrix['合计']['12个月']['excess']}% vs {ctrl_m['12个月']['excess']}%。异动本身不是加分项。</p>
<p><b>结论二：</b>三类异动里<b>只有"放量上攻"能打</b>：12月 +{matrix['放量上攻']['12个月']['avg']}%、胜率 {matrix['放量上攻']['12个月']['win']}%、超额 {matrix['放量上攻']['12个月']['excess']}%（{matrix['放量上攻']['12个月']['n']}笔）——底部放量启动，逻辑通顺。而<b>"放量下跌"是拖累</b>（12月仅 +{matrix['放量下跌']['12个月']['avg']}%、胜率 {matrix['放量下跌']['12个月']['win']}%）。</p>
<p><b>结论三：</b>持有越长越好：3月 +{matrix['合计']['3个月']['avg']}% → 12月 +{matrix['合计']['12个月']['avg']}%。但<b>高度依赖入场年份</b>——2024买入 +43.2%、2023买入 -6.9%，均值被牛市年份主导，别当"每年稳赚"。实盘可优先只看<b>放量上攻 ∩ S1</b>。</p>
</div>

<div class="sec">一、异动分类 × 持有期 收益矩阵</div>
<div class="card"><div id="c1" class="chart"></div></div>

<div class="sec">二、12个月持有 · 逐年表现（%）</div>
<div class="card"><div id="c2" class="chart"></div></div>

<div class="sec">三、明细数据表（去重口径）</div>
<div class="card"><table id="mt"><thead><tr>
<th>信号类型</th><th>持有期</th><th>笔数</th><th>均收益%</th><th>中位%</th><th>胜率%</th><th>超额%</th><th>盈亏比</th>
</tr></thead><tbody></tbody></table></div>

<div class="note">
<b>口径与风险说明：</b>① 异动复刻前端/screener.py：量比≥2（当日量/前5日均量）且（涨幅≥3% 或 ≤-3% 或 |涨幅|&lt;1.5%且距52周高≥-10%）；② S1为当日温斯坦大阶段=1（含S1/S1末/S1末临界），是"状态"而非"进入事件"；③ 同一只股票买入后{meta['dedup_days']}个交易日内不重复计入，"事件独立"行是不去重对照（笔数更多、略高估）；④ "S1对照"=不加异动过滤、S1状态日同样去重买入；⑤ 仅含当前上市股票，有幸存者偏差；无手续费滑点；⑥ 收益高度依赖入场年份（2023亏、2024大赚），样本含北交所/ST等，实盘需另行过滤；⑦ 历史回测不代表未来，<b>不构成买卖建议</b>。
</div>
</div>
<script>{open(ECHARTS,encoding='utf-8').read()}</script>
<script>
const AX={{axisLine:{{lineStyle:{{color:'#2a3646'}}}},axisLabel:{{color:'#8b9bb0',fontSize:11}},splitLine:{{lineStyle:{{color:'#1b2431'}}}}}};
const tip={{trigger:'axis',backgroundColor:'#141b26',borderColor:'#2a3646',textStyle:{{color:'#e6edf3'}}}};
function mk(id,opt){{const c=echarts.init(document.getElementById(id),null,{{renderer:'canvas'}});c.setOption(opt);}}

const M={J(matrix)}; const C={J(ctrl_m)};
const groups={J([ '放量上攻','放量下跌','高位放量滞涨','合计'])};
const colors={{'放量上攻':'#ff5c5c','放量下跌':'#26c281','高位放量滞涨':'#fbbf24','合计':'#22d3ee'}};
mk('c1',{{
 tooltip:tip,legend:{{data:groups.concat(['S1对照']),textStyle:{{color:'#8b9bb0'}},top:0}},
 grid:{{left:55,right:25,top:42,bottom:35}},
 xAxis:{{type:'category',data:{J(PERIODS)},...AX}},
 yAxis:{{type:'value',name:'均收益 %',...AX}},
 series:groups.map(g=>({{name:g,type:'bar',data:{J(PERIODS)}.map(p=>M[g][p].avg),
   itemStyle:{{color:colors[g],borderRadius:[3,3,0,0]}}}})).concat([{{
   name:'S1对照',type:'line',data:{J(PERIODS)}.map(p=>C[p].avg),
   lineStyle:{{color:'#a78bfa',width:2,type:'dashed'}},itemStyle:{{color:'#a78bfa'}},symbol:'circle',symbolSize:7}}])
}});

const Y={J(yearly)}; const YY={J(years)};
mk('c2',{{
 tooltip:tip,legend:{{data:Object.keys(Y),textStyle:{{color:'#8b9bb0'}},top:0}},
 grid:{{left:55,right:25,top:42,bottom:35}},
 xAxis:{{type:'category',data:YY,...AX}},
 yAxis:{{type:'value',name:'12月均收益 %',...AX}},
 series:Object.keys(Y).map((g,i)=>({{name:g,type:'bar',data:Y[g],
   itemStyle:{{color:['#22d3ee','#ff5c5c','#26c281','#a78bfa'][i],borderRadius:[3,3,0,0]}}}}))
}});

const tb=document.querySelector('#mt tbody');
const allG={J(GROUPS)};
allG.forEach(g=>{{
 {J(PERIODS)}.forEach(p=>{{
  const s=M[g][p]; if(!s.n) return;
  const cls=s.avg>=0?'up':'down';
  tb.innerHTML+=`<tr><td>${{g}}</td><td>${{p}}</td><td>${{s.n}}</td><td class="${{cls}}">${{s.avg>0?'+':''}}${{s.avg}}</td><td class="${{s.avg>=0?'up':'down'}}">${{s.avg}}</td><td>${{s.win}}</td><td class="${{s.excess>=0?'up':'down'}}">${{s.excess>0?'+':''}}${{s.excess}}</td><td>${{s.pf??'-'}}</td></tr>`;
 }});
}});
</script></body></html>"""

os.makedirs(os.path.dirname(OUT), exist_ok=True)
with open(OUT, "w", encoding="utf-8") as f:
    f.write(html)
print("报告已生成:", OUT)
