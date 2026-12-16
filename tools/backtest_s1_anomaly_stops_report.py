# -*- coding: utf-8 -*-
"""异动∩S1 + 现行止盈止损策略 5年回测 可视化报告（内嵌 echarts 自包含 HTML）。"""
import json
import os
from string import Template

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
BACKEND = os.path.join(ROOT, "backend")
SRC = os.path.join(BACKEND, "data", "reports", "backtest_s1_anomaly_stops.json")
OUT = os.path.join(BACKEND, "data", "reports", "异动S1_止盈止损_5年回测.html")
ECHARTS = os.path.join(ROOT, ".tmp", "baseline", "prototype", "echarts.min.js")

d = json.load(open(SRC, encoding="utf-8"))
meta = d["meta"]
S = d["strategies"]
TAGS = ["放量上攻", "放量下跌", "高位放量滞涨"]
STRATS = ["two_rules", "two_rules_time", "stops_price", "hold_12m"]
labels = [meta["strategy_labels"][s] for s in STRATS]
tot = {s: S[s]["合计"] if False else None for s in []}  # noqa - placeholder removed below
tot = {s: S[s]["合计"] for s in STRATS}
ctrl = d["control_s1_all"]


def sg(v, nd=2):
    if v is None:
        return "-"
    return ("+" if v > 0 else "") + f"{v:.{nd}f}"


# 图1：四策略均值 + 胜率
g1_avg = [tot[s]["avg_ret"] for s in STRATS]
g1_win = [tot[s]["win_rate"] for s in STRATS]
g1_n = [tot[s]["n"] for s in STRATS]

# 图2：主口径平仓原因收益分解
rr = tot["two_rules"]["by_reason_ret"]
reason_names = list(rr.keys())
reason_avgs = [rr[k]["avg_ret"] for k in reason_names]
reason_ns = [rr[k]["n"] for k in reason_names]

# 图3：异动标签 × 主口径 vs 固定持有
g3_main = [S["two_rules"][t]["avg_ret"] for t in TAGS]
g3_hold = [S["hold_12m"][t]["avg_ret"] for t in TAGS]

# 图4：逐年
years = sorted(tot["two_rules"]["by_year"])
g4_main = [tot["two_rules"]["by_year"][y]["avg_ret"] for y in years]
g4_hold = [tot["hold_12m"]["by_year"][y]["avg_ret"] for y in years]
g4_main_win = [tot["two_rules"]["by_year"][y]["win_rate"] for y in years]

# 明细表
rows = []
for s in STRATS:
    for t in ["合计"] + TAGS:
        x = S[s][t]
        if x.get("n", 0) == 0:
            continue
        rows.append([
            meta["strategy_labels"][s], t, x["n"], sg(x["avg_ret"]),
            sg(x["win_rate"], 1), sg(x.get("avg_excess")), x["avg_hold_days"],
            sg(x.get("profit_factor")),
        ])

json_dump = json.dumps
TPL = Template(r"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>异动∩S1 + 止盈止损 · 5年回测</title>
<style>
:root{--bg:#0b0f16;--panel:#141b26;--panel2:#1b2431;--line:#2a3646;--txt:#e6edf3;--sub:#8b9bb0;
--cyan:#22d3ee;--blue:#4f8cff;--purple:#a78bfa;--amber:#fbbf24;--up:#ff5c5c;--down:#26c281;}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--txt);font-family:"Microsoft YaHei","PingFang SC",system-ui,sans-serif;
padding:28px 32px;line-height:1.6;font-size:14px}
.wrap{max-width:1280px;margin:0 auto}
h1{font-size:26px;font-weight:700;background:linear-gradient(90deg,var(--cyan),var(--purple));
-webkit-background-clip:text;-webkit-text-fill-color:transparent}
.sub{color:var(--sub);font-size:12.5px;margin:8px 0 22px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:18px 20px;margin-bottom:16px}
.card h3{font-size:15px;margin-bottom:12px;display:flex;align-items:center;gap:8px}
.card h3::before{content:"";width:3px;height:14px;background:var(--cyan);border-radius:2px}
.grid4{display:grid;grid-template-columns:repeat(4,1fr);gap:14px;margin-bottom:18px}
.kpi{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px 18px}
.kpi .lbl{color:var(--sub);font-size:12px;margin-bottom:6px}
.kpi .val{font-size:26px;font-weight:700}
.kpi .note{color:var(--sub);font-size:11.5px;margin-top:4px}
.red{color:var(--up)} .green{color:var(--down)} .cyan{color:var(--cyan)} .amber{color:var(--amber)}
.hero{background:linear-gradient(135deg,#141b26,#1b2431);border:1px solid var(--line);border-left:3px solid var(--amber);
border-radius:12px;padding:18px 22px;margin-bottom:18px}
.hero b{color:var(--amber)}
.chart{height:340px}
table{width:100%;border-collapse:collapse;font-size:12.5px}
th,td{padding:8px 10px;text-align:right;border-bottom:1px solid var(--line)}
th{color:var(--sub);font-weight:500;background:var(--panel2)}
td:first-child,th:first-child,td:nth-child(2),th:nth-child(2){text-align:left}
tr:hover td{background:rgba(79,140,255,.06)}
.foot{color:var(--sub);font-size:11.5px;line-height:1.8;margin-top:10px}
</style></head><body><div class="wrap">
<h1>异动 ∩ S1 阶段 · 现行止盈止损策略 5年回测</h1>
<div class="sub">窗口 $window · 全A股 $universe 只 · 事件 $nevents 个 · 买入=异动日∩S1当日收盘 · 生成 $gen</div>

<div class="grid4">
  <div class="kpi"><div class="lbl">主口径：均值收益/笔</div><div class="val $main_cls">$main_avg%</div><div class="note">$main_n 笔 · 胜率 $main_win% · 盈亏比 $main_pf</div></div>
  <div class="kpi"><div class="lbl">对照：固定持有12月</div><div class="val red">$hold_avg%</div><div class="note">$hold_n 笔 · 胜率 $hold_win%</div></div>
  <div class="kpi"><div class="lbl">止盈平仓（峰值回撤）</div><div class="val red">$tp_avg%</div><div class="note">$tp_n 笔 · 占比 $tp_share%</div></div>
  <div class="kpi"><div class="lbl">止损平仓（成本-8%）</div><div class="val green">$sl_avg%</div><div class="note">$sl_n 笔 · 占比 $sl_share%</div></div>
</div>

<div class="hero">
<b>核心结论：</b>现行止盈止损策略用在 S1 慢牛筑底上，收益几乎被抹平——主口径 $main_n 笔交易均值仅 <b>$main_avg%</b>、胜率 $main_win%、盈亏比 $main_pf（≈1，等于白干）；
而同样信号<b>不做止盈止损、固定持有12个月</b>均值是 <b>$hold_avg%</b>。原因是止盈笔平均 <b>$tp_avg%</b>（$tp_n 笔）与止损笔平均 <b>$sl_avg%</b>（$sl_n 笔）数量几乎对半、刚好互相抵消。
S1 是需要时间兑现的筑底期，8 个点的回撤/成本止损太紧，把真正能长大的票全洗了出去。
</div>

<div class="sec" style="font-size:15px;margin:18px 0 10px;color:var(--cyan)">一、四套平仓策略对比</div>
<div class="card"><div id="c1" class="chart"></div></div>

<div class="sec" style="font-size:15px;margin:18px 0 10px;color:var(--cyan)">二、主口径平仓原因 · 收益分解（关键）</div>
<div class="card"><div id="c2" class="chart"></div></div>

<div class="sec" style="font-size:15px;margin:18px 0 10px;color:var(--cyan)">三、异动标签对比 · 主口径 vs 固定持有12月</div>
<div class="card"><div id="c3" class="chart"></div></div>

<div class="sec" style="font-size:15px;margin:18px 0 10px;color:var(--cyan)">四、逐年收益 · 主口径 vs 固定持有12月</div>
<div class="card"><div id="c4" class="chart"></div></div>

<div class="sec" style="font-size:15px;margin:18px 0 10px;color:var(--cyan)">五、完整明细表</div>
<div class="card"><table>
<thead><tr><th>平仓策略</th><th>异动标签</th><th>笔数</th><th>均值%</th><th>胜率%</th><th>超额%</th><th>持有天</th><th>盈亏比</th></tr></thead>
<tbody>$rows</tbody></table></div>

<div class="card"><div class="foot">
<b>口径说明：</b><br>
• 买入：量比≥2 且（涨幅≥3% / 跌幅≤−3% / 高位放量滞涨），且当日处于温斯坦 S1 阶段（状态筛选）；当日收盘价成交。<br>
• 主口径 two_rules：成本亏损 $costdd% 止损 + 峰值收益率回撤 $peakdd 个百分点止盈（浮盈需先超 $peakmin% 才启用）——复刻 autotrade.check_and_sell 两条核心规则。<br>
• 完整 autotrade：再加时间止损（持有满 $timed 天收益<$timeg%）。<br>
• stops 价格口径：成本底线 $costdd% + 滚动止盈=持仓期最高收盘×(1−$traildd)——复刻 stops.compute_one，不含枢轴破位线。<br>
• 持仓去重：同一只股票买入后至该笔平仓期间不再开新仓；四套策略各自独立去重（故笔数不同）。<br>
• 基准：每笔交易买入日至卖出日沪深300同期涨幅；无手续费滑点；仅当前上市股票（含幸存者偏差）；2026年数据截至12月中旬。<br>
• 历史回测不代表未来，<b>不构成买卖建议</b>。
</div></div>
</div>
<script>$echarts</script>
<script>
var C={backgroundColor:'transparent',textStyle:{color:'#e6edf3'}};
var ax={axisLine:{lineStyle:{color:'#2a3646'}},axisLabel:{color:'#8b9bb0'},splitLine:{lineStyle:{color:'#1b2431'}}};
var legend={textStyle:{color:'#8b9bb0'},top:0};
function col(v){return v>=0?'#ff5c5c':'#26c281';}

var c1=echarts.init(document.getElementById('c1'));
c1.setOption(Object.assign({},C,{
 tooltip:{trigger:'axis',axisPointer:{type:'shadow'}},legend:Object.assign({},legend,{data:['均值收益%','胜率%']}),
 grid:{left:60,right:60,top:40,bottom:70},
 xAxis:Object.assign({type:'category',data:$g1labels,axisLabel:{color:'#8b9bb0',interval:0,width:110,overflow:'break'}},ax),
 yAxis:[Object.assign({type:'value',name:'均值%'},ax),Object.assign({type:'value',name:'胜率%'},ax)],
 series:[
  {name:'均值收益%',type:'bar',barWidth:32,data:$g1avg.map(function(v){return {value:v,itemStyle:{color:col(v)}};}),
   label:{show:true,position:'top',color:'#e6edf3',formatter:function(p){return (p.value>0?'+':'')+p.value.toFixed(2)+'%';}}},
  {name:'胜率%',type:'line',yAxisIndex:1,data:$g1win,lineStyle:{color:'#a78bfa',width:2},itemStyle:{color:'#a78bfa'},symbolSize:8}
 ]}));

var c2=echarts.init(document.getElementById('c2'));
c2.setOption(Object.assign({},C,{
 tooltip:{trigger:'axis',axisPointer:{type:'shadow'},formatter:function(ps){var s=ps[0].name;ps.forEach(function(p){s+='<br/>'+p.seriesName+': '+p.value+'%';});return s;}},
 grid:{left:60,right:40,top:30,bottom:50},
 xAxis:Object.assign({type:'category',data:$reasons},ax),
 yAxis:Object.assign({type:'value',name:'平均收益%'},ax),
 series:[{name:'平均收益%',type:'bar',barWidth:60,
  data:$reasonavgs.map(function(v){return {value:v,itemStyle:{color:col(v)}};}),
  label:{show:true,position:'top',color:'#e6edf3',formatter:function(p){return (p.value>0?'+':'')+p.value.toFixed(2)+'%';}}},
  {name:'笔数',type:'line',data:$reasonns,lineStyle:{color:'#22d3ee',width:2},itemStyle:{color:'#22d3ee'},symbolSize:8,yAxisIndex:0}]}));

var c3=echarts.init(document.getElementById('c3'));
c3.setOption(Object.assign({},C,{
 tooltip:{trigger:'axis'},legend:Object.assign({},legend,{data:['主口径(止损)','固定持有12月']}),
 grid:{left:60,right:40,top:40,bottom:50},
 xAxis:Object.assign({type:'category',data:$tags},ax),
 yAxis:Object.assign({type:'value',name:'均值%'},ax),
 series:[
  {name:'主口径(止损)',type:'bar',data:$g3main.map(function(v){return {value:v,itemStyle:{color:col(v)}};}),label:{show:true,position:'top',color:'#e6edf3',formatter:function(p){return (p.value>0?'+':'')+p.value.toFixed(2)+'%';}}},
  {name:'固定持有12月',type:'bar',data:$g3hold.map(function(v){return {value:v,itemStyle:{color:'#4f8cff'}};}),label:{show:true,position:'top',color:'#e6edf3',formatter:function(p){return (p.value>0?'+':'')+p.value.toFixed(2)+'%';}}}
 ]}));

var c4=echarts.init(document.getElementById('c4'));
c4.setOption(Object.assign({},C,{
 tooltip:{trigger:'axis'},legend:Object.assign({},legend,{data:['主口径(止损)','固定持有12月','主口径胜率%']}),
 grid:{left:60,right:60,top:40,bottom:50},
 xAxis:Object.assign({type:'category',data:$years},ax),
 yAxis:[Object.assign({type:'value',name:'均值%'},ax),Object.assign({type:'value',name:'胜率%'},ax)],
 series:[
  {name:'主口径(止损)',type:'bar',data:$g4main.map(function(v){return {value:v,itemStyle:{color:col(v)}};})},
  {name:'固定持有12月',type:'bar',data:$g4hold.map(function(v){return {value:v,itemStyle:{color:'#4f8cff'}};})},
  {name:'主口径胜率%',type:'line',yAxisIndex:1,data:$g4win,lineStyle:{color:'#fbbf24',width:2},itemStyle:{color:'#fbbf24'},symbolSize:7}
 ]}));
</script></body></html>""")

tp_n = rr.get("峰值回撤止盈", {}).get("n", 0)
sl_n = rr.get("成本止损", {}).get("n", 0)
main_n = tot["two_rules"]["n"]
html = TPL.substitute(
    window=meta["window"], universe=meta["universe"], nevents=meta["stat"]["anom_events"],
    gen=meta["generated_at"],
    main_cls=("red" if tot["two_rules"]["avg_ret"] >= 0 else "green"),
    main_avg=sg(tot["two_rules"]["avg_ret"]), main_n=main_n,
    main_win=tot["two_rules"]["win_rate"],
    main_pf=tot["two_rules"].get("profit_factor"),
    hold_avg=sg(tot["hold_12m"]["avg_ret"]), hold_n=tot["hold_12m"]["n"], hold_win=tot["hold_12m"]["win_rate"],
    tp_avg=sg(rr.get("峰值回撤止盈", {}).get("avg_ret")), tp_n=tp_n,
    tp_share=round(tp_n / main_n * 100, 1),
    sl_avg=sg(rr.get("成本止损", {}).get("avg_ret")), sl_n=sl_n,
    sl_share=round(sl_n / main_n * 100, 1),
    g1labels=json_dump(labels, ensure_ascii=False), g1avg=json_dump(g1_avg), g1win=json_dump(g1_win),
    reasons=json_dump(reason_names, ensure_ascii=False), reasonavgs=json_dump(reason_avgs),
    reasonns=json_dump(reason_ns),
    tags=json_dump(TAGS, ensure_ascii=False), g3main=json_dump(g3_main), g3hold=json_dump(g3_hold),
    years=json_dump(years), g4main=json_dump(g4_main), g4hold=json_dump(g4_hold), g4win=json_dump(g4_main_win),
    rows="".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows),
    echarts=open(ECHARTS, encoding="utf-8").read(),
    costdd=8, peakdd=8, peakmin=8, timed=10, timeg=3, traildd="0.08",
)
os.makedirs(os.path.dirname(OUT), exist_ok=True)
with open(OUT, "w", encoding="utf-8") as f:
    f.write(html)
print("报告已生成:", OUT)
